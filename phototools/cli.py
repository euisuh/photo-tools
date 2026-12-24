"""Command line interface for photo archives."""

import argparse
from html import escape
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess
from . import __version__, config, db, exif, geo, group, hashing, ingest, regroup, rules, search, sync, verify
from .metadata import atomic_output


def report(connection, out, roots=()):
    out = config.safe_output(out, roots)
    folders = {}
    rows = connection.execute("""SELECT f.* FROM file f WHERE EXISTS
        (SELECT 1 FROM tag t WHERE t.file_id=f.id AND t.tag='status:needs-review')""")
    for row in rows:
        key = (row["root"], str(PurePosixPath(row["rel_nfc"]).parent))
        entry = folders.setdefault(key, {"count": 0, "countries": set()})
        entry["count"] += 1
        entry["countries"].update(t[0][8:] for t in connection.execute(
            "SELECT tag FROM tag WHERE file_id=? AND tag LIKE 'country:%'", (row["id"],)))
    items = []
    for (root, folder), entry in sorted(folders.items()):
        country = ", ".join(sorted(entry["countries"])) or "?"
        items.append(f"<li>{escape(root)} / {escape(folder)}: {entry['count']} — suggested country: {escape(country)}</li>")
    out.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(out) as stream:
        stream.write('<!doctype html><html lang="en"><meta charset="utf-8"><title>Needs review</title>'
                   '<h1>Needs review</h1><ul>' + "".join(items) + '</ul></html>')
    return len(folders)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage and verify photo archives")
    parser.add_argument("--config", default="config.toml", help="config.toml path (relative paths inside it resolve from its folder)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    for module in (sync, ingest, regroup, verify, search):
        name = module.__name__.rsplit(".", 1)[-1]
        description = module.__doc__.splitlines()[0]
        command = commands.add_parser(name, help=description, description=description)
        module.arguments(command)
        command.set_defaults(run=module.run, command_parser=command)
    prove = commands.add_parser("prove", help="Merkle inclusion proof for one file (or --check a saved proof)")
    verify.prove_arguments(prove)
    prove.set_defaults(run=verify.prove_run, command_parser=prove)
    helps = {"index": "load EXIF JSONL into photos.db", "dump": "read EXIF with exiftool into _index/exif.jsonl",
             "tag": "propose place/date tags from folders, GPS and neighbours", "group": "print event-group proposals (JSON lines) for photos outside dated folders",
             "hash": "fill missing SHA-256 values in photos.db", "report": "HTML list of folders tagged needs-review"}
    for name, text in helps.items():
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("--root", default="master", help="Configured root name")
        if name in ("index", "dump"):
            command.add_argument("--jsonl", help="EXIF JSONL path (dump defaults to root/_index/exif.jsonl)")
        if name == "dump":
            command.add_argument("--batch", type=int, default=500)
        if name == "report":
            command.add_argument("--out", help="HTML output (defaults beside index DB)")
    rehome = commands.add_parser("rehome-root", help="point photos.db rows at the volumes' current mount paths")
    rehome.add_argument("--apply", action="store_true")
    rehome.add_argument("--from", dest="old", help="explicit old root path (when it cannot be identified)")
    rehome.add_argument("--to", dest="name", help="volume name for --from")
    for name, text in (("ledger-delete", "quarantine duplicates on the master and log tombstones (plan: path,keeper[,sha256,reason])"),
                       ("ledger-replace", "log in-place edits already made on the master (plan: path,old_sha256,new_sha256)")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--plan", required=True, help="plan CSV")
        command.add_argument("--apply", action="store_true", help="execute on the master (default: dry run)")
    rv = commands.add_parser("orient-review", help="read-only HTML contact sheet of pre-2010 orientation candidates")
    rv.add_argument("--orient-dir", default="~/Documents/photo-tools/orient")
    rv.add_argument("--out", default="~/Documents/photo-tools/reports/orient_review_pre2010.html")
    rv.add_argument("--min", type=float, default=0.5, dest="lo")
    rv.add_argument("--max", type=float, default=0.9, dest="hi")
    oa = commands.add_parser("orient-apply", help="edit the EXIF Orientation tag on the master from orient_decisions.csv (dry run unless --apply)")
    oa.add_argument("--decisions", help="orient_decisions.csv exported by the review sheet")
    oa.add_argument("--undo", action="store_true", help="restore the quarantined originals listed in _index/orient_journal.csv")
    oa.add_argument("--apply", action="store_true", help="execute on the master (default: dry run)")
    restore = commands.add_parser("ledger-restore", help="undo a ledger-delete")
    restore.add_argument("--path", required=True)
    restore.add_argument("--sha256", required=True)
    restore.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if hasattr(args, "run"):
        return args.run(args, args.command_parser)
    try:
        cfg = config.load(args.config)
        if args.command == "rehome-root":
            moves, unmapped = db.stale_roots(cfg["paths"]["index_db"], cfg["roots"], cfg["volume_ids"],
                                             cfg["root_hints"], {args.old: args.name} if args.old else None)
            for old in unmapped:
                print(f"left alone (not mounted or not identifiable): {old}")
            db.rehome(cfg["paths"]["index_db"], moves, cfg["roots"], cfg["volume_ids"], args.apply)
            return 0
        if args.command == "orient-review":
            from . import orient_fix
            orient_fix.review(cfg, Path(args.orient_dir).expanduser(), Path(args.out).expanduser(), args.lo, args.hi)
            return 0
        if args.command == "orient-apply":
            from . import orient_fix
            if args.apply:
                db.require_current_roots(cfg)
            if args.undo:
                return 1 if orient_fix.undo(cfg, args.apply) else 0
            if not args.decisions:
                parser.error("orient-apply needs --decisions (or --undo)")
            return 1 if orient_fix.apply(cfg, args.decisions, args.apply) else 0
        if args.command.startswith("ledger-"):
            from . import ledger
            if args.command == "ledger-restore":
                return ledger.restore(cfg, args.path, args.sha256, args.apply)
            return 1 if getattr(ledger, args.command[7:])(cfg, args.plan, args.apply) else 0
        db.require_current_roots(cfg)
        roots = list(cfg["roots"].values())
        root = cfg["roots"][args.root]
        if args.command == "dump":
            out = args.jsonl or root / "_index" / "exif.jsonl"
            print(exif.dump(root, out, args.batch, roots=roots))
            return 0
        connection = db.connect(cfg["paths"]["index_db"], roots)
        db.remember_roots(connection, cfg["roots"], cfg["volume_ids"])
        try:
            if args.command == "index":
                records = []
                if args.jsonl:
                    with Path(args.jsonl).open(encoding="utf-8") as stream:
                        records = [exif.normalize(json.loads(line), root) for line in stream]
                print(db.index(connection, root, records, cfg.get("mtime_tolerance", {}).get(args.root, 0)))
            elif args.command == "hash":
                print(hashing.fill(connection, root, cfg.get("hash", {}).get("chunk_mb", 8)))
            elif args.command == "tag":
                places = rules.load_places(cfg["paths"]["places_csv"])
                city_path = cfg["paths"]["geonames"]
                cities = geo.load_cities(city_path) if city_path.exists() else None
                records = [dict(r) for r in connection.execute("SELECT * FROM file WHERE root=?", (str(root),))]
                # First pass supplies direct GPS tags; second pass can inherit them.
                for record in records:
                    record.update(rel=record["rel_nfc"], cities=cities, neighbour_hours=cfg["tagging"]["neighbour_hours"])
                    record["tags"] = rules.tags_for(record, rules.folder_hints(record["rel"], places), [])
                neighbours = rules.GPSNeighbours(records)
                with connection:
                    for record in records:
                        tags = rules.tags_for(record, rules.folder_hints(record["rel"], places), neighbours)
                        db.save_tags(connection, record["id"], tags)
                print(len(records))
            elif args.command == "group":
                records = []
                for row in connection.execute("SELECT * FROM file WHERE root=? AND taken_utc IS NOT NULL", (str(root),)):
                    record = dict(row)
                    parents = PurePosixPath(record["rel_nfc"]).parts[:-1]
                    if any(re.match(r"^\d{4}-\d{2}-\d{2}\s+\S", part) for part in parents):
                        continue
                    record["tags"] = [tuple(t) for t in connection.execute("SELECT tag,conf,src FROM tag WHERE file_id=?", (record["id"],))]
                    records.append(record)
                setting = cfg["grouping"]
                for batch in group.cluster(records, setting["gap_hours"], setting["distance_km"]):
                    print(json.dumps(group.propose(batch, setting["min_cluster_files"]), ensure_ascii=False))
            else:
                print(report(connection, args.out or cfg["paths"]["index_db"].parent / "review.html", roots))
        finally:
            connection.close()
    except (OSError, RuntimeError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"phototools: {error}\n")
    return 0
