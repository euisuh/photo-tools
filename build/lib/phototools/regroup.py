"""Auto-group Dump photos, log every move in a ledger, replay moves on backups.

Master is the only place files are moved. `detect` compares the master with
_index/state.csv and writes moves/new/gone rows; `replay` applies logged moves on a
backup after verifying SHA-256. Nothing here deletes media or uses rsync --delete.
"""

import argparse
import csv
import hashlib
import html
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from . import config, db
from .exif import timestamp
from .group import cluster
from .metadata import atomic_output, copy_metadata, metadata_open, writer_lock
from .sync import check_root, digest, inventory, target_path

IDX = "_index"
FILES = {
    "ledger": ("changes.csv", ["seq", "ts", "origin", "op", "old_rel", "new_rel", "sha256", "size",
                               "master", "euisuh", "t7", "new_sha256", "reason"]),
    "state": ("state.csv", ["rel", "size", "mtime", "sha256", "mtime_ns", "ino", "ctime_ns"]),
    "groups": ("groups.csv", ["folder", "auto_name", "state", "n", "created"]),
    "pending": ("pending_index.csv", ["ts", "op", "rel", "sha256"]),
    "deleted": ("deleted_seen.csv", ["ts", "rel", "sha256"]),
}
DUMP = re.compile(r"(^|/)\d{4}-Q\d( Pa)? Dump/")
TITLED = re.compile(r"^\d{4}-\d{2}-\d{2}\s+\S")
SKIP = re.compile(r"kakao|카카오", re.I)
NAME = re.compile(r"^(\d{4})(\d\d)(\d\d)_\d{6}__")
LEGACY_CELLS = ("master", "euisuh", "t7")


def move_exclusive(old, new, sha=None):
    from .union import move_exclusive as move  # lazy: union imports this module
    move(old, new, sha)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rd(root, key, volumes=()):
    path = root / IDX / FILES[key][0]
    try:
        with metadata_open(path, "r", newline="") as f:
            rows = [{k: v for k, v in r.items() if k is not None} for r in csv.DictReader(f)]
    except FileNotFoundError:
        return []
    if key == "ledger":  # pre-union rows have no origin/master cell: they were minted on master
        for r in rows:
            r["origin"] = r.get("origin") or "master"
            r["new_sha256"], r["reason"] = r.get("new_sha256") or "", r.get("reason") or ""
            for c in (*LEGACY_CELLS, *volumes):
                r[c] = r.get(c) or ""
            if r["origin"] in r and r["op"] != "restore":
                r[r["origin"]] = "done"
    return rows


def wr(root, key, rows, volumes=()):
    name, head = FILES[key]
    path = root / IDX / name
    if key == "ledger" and not any(r.get("new_sha256") or r.get("reason") for r in rows):
        head = head[:-2]  # no delete/replace data yet: keep the old header so old tool copies still work
    extra = dict.fromkeys([*volumes, *(k for r in rows for k in r)])
    head = head + [k for k in extra if k not in FILES[key][1]]
    with atomic_output(path, newline="") as f:  # columns this tool does not know are preserved
        w = csv.DictWriter(f, head, extrasaction="ignore")  # trimmed new_sha256/reason are empty
        w.writeheader()
        w.writerows(rows)


def stat_row(path):
    st = path.stat()
    return st.st_size, int(st.st_mtime)


def init_state(cfg, force=False):
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master):
        config.require_approved(cfg, "master", config.volume_id(master))
        return _init_state(cfg, master, force)


def _init_state(cfg, master, force):
    if rd(master, "state") and not force:
        raise ValueError("state.csv exists; use --force to rebuild")
    con = sqlite3.connect(cfg["paths"]["index_db"])
    known = {r[0]: (r[1], r[2], r[3]) for r in con.execute(
        "SELECT rel_nfc,size,sha256,mtime FROM file WHERE root=? AND sha256 IS NOT NULL", (str(master),))}
    rows, hashed = [], 0
    for rel, path in inventory(master).items():
        size, mtime = stat_row(path)
        k = known.get(rel)
        if k and k[0] == size and config.same_mtime(k[2] or 0, mtime):
            sha = k[1]
        else:
            sha, hashed = digest(path), hashed + 1
        rows.append({"rel": rel, "size": size, "mtime": mtime, "sha256": sha})
    wr(master, "state", rows)
    print(f"state.csv: {len(rows)} files ({hashed} hashed)")


def detect(cfg, apply=True):
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master, enabled=apply):
        if apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _detect(cfg, master, apply)


def _detect(cfg, master, apply):
    state = {r["rel"]: r for r in rd(master, "state")}
    if not state:
        raise ValueError("no state.csv; run `init` first")
    cur = inventory(master)
    gone = sorted(r for r in state if r not in cur)
    new = sorted(r for r in cur if r not in state)
    changed = []
    for rel in cur.keys() & state.keys():
        size, mtime = stat_row(cur[rel])
        if size != int(state[rel]["size"]) or not config.same_mtime(mtime, int(state[rel]["mtime"])):
            changed.append(rel)
    sha = {rel: digest(cur[rel]) for rel in new + sorted(changed)}
    pool = {}
    for rel in gone:
        pool.setdefault(state[rel]["sha256"], []).append(rel)
    moves, fresh = [], []
    for rel in new:
        if pool.get(sha[rel]):
            moves.append((pool[sha[rel]].pop(0), rel))
        else:
            fresh.append(rel)
    lost = sorted(r for l in pool.values() for r in l)
    mod = [r for r in changed if sha[r] != state[r]["sha256"]]
    print(f"detect: moved {len(moves)}, new {len(fresh)}, modified {len(mod)}, gone {len(lost)}")
    for rel in lost[:20]:
        print(f"gone (not propagated): {rel}")
    if not apply:
        return
    ts = now()
    volumes = cfg.get("approved_volumes", {})
    ledger = rd(master, "ledger", volumes)
    seq = max([int(r["seq"]) for r in ledger if r["origin"] == "master"] + [0])
    for old, rel in moves:
        seq += 1
        ledger.append({"seq": seq, "ts": ts, "origin": "master", "op": "move", "old_rel": old, "new_rel": rel,
                       "sha256": sha[rel], "size": cur[rel].stat().st_size, "master": "done"})
    pending = rd(master, "pending") + [{"ts": ts, "op": "new", "rel": r, "sha256": sha[r]} for r in fresh] \
        + [{"ts": ts, "op": "modified", "rel": r, "sha256": sha[r]} for r in mod]
    deleted = rd(master, "deleted") + [{"ts": ts, "rel": r, "sha256": state[r]["sha256"]} for r in lost]
    for old, _ in moves:
        state.pop(old)
    for rel in lost:
        state.pop(rel)
    for rel in new + mod:
        size, mtime = stat_row(cur[rel])
        state[rel] = {"rel": rel, "size": size, "mtime": mtime, "sha256": sha[rel]}
    groups = rd(master, "groups")
    record_moves(cfg, master, moves, groups)
    wr(master, "ledger", ledger, volumes)
    wr(master, "pending", pending)
    wr(master, "deleted", deleted)
    wr(master, "groups", groups)
    wr(master, "state", list(state.values()))


def record_moves(cfg, master, moves, groups):
    """Master-side bookkeeping for moves: adopt renamed auto groups, follow moves in photos.db."""
    for old, rel in moves:
        a, b = str(Path(old).parent), str(Path(rel).parent)
        for g in groups:
            if g["folder"] == a and a != b:
                g["folder"], g["state"] = b, "adopted"
    if moves and Path(cfg["paths"]["index_db"]).exists():
        con = sqlite3.connect(cfg["paths"]["index_db"])
        try:
            has_tags = con.execute("SELECT 1 FROM sqlite_master WHERE name='tag'").fetchone()
            with con:
                for old, rel in moves:
                    if old == rel:
                        continue
                    params = (str(master), rel, str(master), old)
                    stale = ("SELECT id FROM file WHERE root=? AND rel_nfc=? "
                             "AND EXISTS (SELECT 1 FROM file WHERE root=? AND rel_nfc=?)")
                    if has_tags:
                        con.execute(f"DELETE FROM tag WHERE file_id IN ({stale})", params)
                    con.execute(f"DELETE FROM file WHERE id IN ({stale})", params)
                    con.execute("UPDATE file SET rel_nfc=? WHERE root=? AND rel_nfc=?", (rel, str(master), old))
        finally:
            con.close()


def pre2010_time(base, cutoff):
    """ISO time from a `YYYYMMDD_HHMMSS__` name when its year is before cutoff, else None."""
    m = NAME.match(base)
    if not m or int(m[1]) >= cutoff:
        return None
    try:
        return datetime.strptime(base[:15], "%Y%m%d_%H%M%S").isoformat()
    except ValueError:
        return None


def clusters(cfg):
    g = cfg["grouping"]
    master = str(cfg["roots"]["master"])
    con = sqlite3.connect(cfg["paths"]["index_db"])
    con.row_factory = sqlite3.Row
    local = "taken_local" if "taken_local" in {r[1] for r in con.execute("PRAGMA table_info(file)")} else "NULL"
    recs = []
    cutoff = g.get("pre2010_cutoff_year", 2010)
    use_name = g.get("pre2010_use_filename_time", True)
    for r in con.execute(f"SELECT id,rel_nfc,taken_utc,{local} AS taken_local,lat,lon FROM file WHERE root=? "
                         "AND (taken_utc IS NOT NULL OR taken_local IS NOT NULL OR rel_nfc LIKE '%Dump/%') AND sha256 IS NOT NULL", (master,)):
        base = r["rel_nfc"].rsplit("/", 1)[-1]
        # Eligible: legacy `YYYYMMDD_HHMMSS__` name with an EXIF time (unchanged rule), or a file
        # ingested under its original name (ingest recorded taken_local).
        prefixed = NAME.match(base) and r["taken_utc"]
        # Pre-cutoff exception: scans/old cameras have no GPS and no indexed time, so use the
        # filename prefix time (written from EXIF originally).
        name_time = pre2010_time(base, cutoff) if use_name and not r["taken_utc"] and not r["taken_local"] else None
        if (DUMP.search(r["rel_nfc"]) and not SKIP.search(r["rel_nfc"])
                and not any(TITLED.match(part) for part in Path(r["rel_nfc"]).parts[:-1])
                and (prefixed or r["taken_local"] or name_time)):
            d = dict(r)
            t = timestamp(r["taken_utc"]) if r["taken_utc"] else timestamp(r["taken_local"] or name_time)
            # one naive time scale for clustering: UTC when known, else camera-local wall time
            # ponytail: mixing the two in one burst can be off by the tz offset (< gap_hours); fine for 12 h gaps
            d["taken_utc"] = (t.astimezone(timezone.utc).replace(tzinfo=None) if t.tzinfo else t).isoformat()
            d["places"] = sorted({t[0][6:] for t in con.execute(
                "SELECT tag FROM tag WHERE file_id=? AND tag LIKE 'place:%'", (r["id"],))})
            recs.append(d)
    out = []
    for c in cluster(recs, g["gap_hours"], g["distance_km"]):
        part = []
        for r in sorted(c, key=lambda r: (timestamp(r["taken_utc"]), r["rel_nfc"])):
            if part and (timestamp(r["taken_utc"]) - timestamp(part[0]["taken_utc"])).days >= g["max_span_days"]:
                out.append(part)
                part = []
            part.append(r)
        out.append(part)
    pre_min = g.get("pre2010_min_cluster_files", g["min_cluster_files"])
    return [c for c in out if len(c) >= (pre_min if int(c[0]["taken_utc"][:4]) < cutoff else g["min_cluster_files"])]


def name_for(c, taken):
    base = c[0]["rel_nfc"].rsplit("/", 1)[-1]
    m = NAME.match(base)
    y, m, d = m.groups() if m else c[0]["taken_local"][:10].split("-") if c[0]["taken_local"] \
        else c[0]["taken_utc"][:10].split("-")
    places = sorted({p for r in c for p in r["places"]})
    place = f"{places[0].replace('/', '-')} " if len(places) == 1 else ""
    h = hashlib.sha1(c[0]["rel_nfc"].encode()).hexdigest()
    n = 4
    while True:
        name = f"{y}-{m}-{d} {place}그룹 {h[:n]}"
        if name not in taken:
            return y, name
        n += 1


def plan(cfg, apply=False):
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master, enabled=apply):
        if apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _plan(cfg, master, apply)


def _plan(cfg, master, apply):
    if apply:
        _detect(cfg, master, True)
    found = clusters(cfg)
    taken, groups, items, moved, missing = set(), rd(master, "groups"), [], 0, 0
    for c in found:
        y, name = name_for(c, taken)
        folder = f"{y}/{name}"
        if target_path(master, folder).exists() and not any(g["folder"] == folder for g in groups):
            taken.add(name)
            y, name = name_for(c, taken)
            folder = f"{y}/{name}"
        taken.add(name)
        items.append((folder, c))
        if apply:
            dest = target_path(master, folder)
            dest.mkdir(parents=True, exist_ok=True)
            count = 0
            for r in c:
                src = target_path(master, r["rel_nfc"])
                if not src.is_file():
                    print(f"SKIP    {r['rel_nfc']}: source missing")
                    missing += 1
                    continue
                name_part = Path(r["rel_nfc"]).name
                basename = Path(name_part)
                number = 1
                while True:
                    try:
                        move_exclusive(src, dest / name_part)
                    except FileExistsError:
                        number += 1
                        name_part = f"{basename.stem}_{number}{basename.suffix}"
                    else:
                        count += 1
                        break
            moved += count
            if count:
                groups.append({"folder": folder, "auto_name": name, "state": "applied", "n": count, "created": now()})
    total = sum(len(c) for _, c in items)
    print(f"{'applied' if apply else 'plan'}: {len(items)} groups, {total} files{f', moved {moved}' if apply else ''}")
    if apply:
        wr(master, "groups", groups)
        _detect(cfg, master, True)
    else:
        out = config.safe_output(Path(cfg["paths"]["index_db"]).parent.parent / "reports" / "regroup_plan.html",
                                 cfg["roots"].values())
        out.parent.mkdir(exist_ok=True)
        rows = "".join(f"<tr><td>{html.escape(f)}</td><td>{len(c)}</td><td>{c[0]['taken_utc'][:16]}</td>"
                       f"<td>{c[-1]['taken_utc'][:16]}</td></tr>" for f, c in items)
        with atomic_output(out) as stream:
            stream.write('<!doctype html><meta charset="utf-8"><title>Regroup plan</title>'
                       f'<h1>{len(items)} groups, {total} files</h1><table border=1 cellpadding=4>'
                       f'<tr><th>folder<th>files<th>first<th>last</tr>{rows}</table>')
        print(f"review page: {out}")
    return int(missing > 0)


def replay(cfg, name, apply=False):
    if name == "master":
        raise ValueError("Replay destination must be a backup volume")
    master = check_root(cfg["roots"]["master"])
    try:
        tgt = check_root(cfg["roots"][name])
    except (KeyError, ValueError):
        print(f"replay {name}: not connected")
        return
    if master == tgt or master.is_relative_to(tgt) or tgt.is_relative_to(master):
        raise ValueError("Replay roots must not overlap")
    with writer_lock(master, tgt, enabled=apply):
        for volume, root in (("master", master), (name, tgt)):
            config.require_approved(cfg, volume, config.volume_id(root))
        return _replay(master, tgt, name, apply, cfg.get("approved_volumes", {}))


def _replay(master, tgt, name, apply, volumes):
    from .union import merge_ledgers
    ledger, notes = merge_ledgers([(v, rd(root, "ledger", volumes))
                                   for v, root in (("master", master), (name, tgt))], volumes)
    for note in notes:
        print(f"note: {note}")
    moved = absent = conflict = 0
    for r in ledger:
        if r["op"] != "move" or r[name] or r["origin"] == name:
            continue
        try:
            old, new = target_path(tgt, r["old_rel"]), target_path(tgt, r["new_rel"])
        except ValueError:
            print(f"conflict: {r['old_rel']}")
            conflict += 1
            continue
        if new.is_file() and not old.exists():
            if digest(new) == r["sha256"]:
                r[name] = "done"
            else:
                print(f"conflict (hash differs at new path): {r['new_rel']}")
                conflict += 1
        elif not old.exists() and not new.exists():
            r[name] = "absent"  # sync copies it at the new path
            absent += 1
        elif old.is_file() and not new.exists() and digest(old) == r["sha256"]:
            if apply:
                try:
                    move_exclusive(old, new, r["sha256"])
                except FileExistsError:
                    print(f"conflict (appeared at new path): {r['new_rel']}")
                    conflict += 1
                    continue
                try:
                    old.parent.rmdir()
                except OSError:
                    pass
                r[name] = "done"
            moved += 1
        else:
            print(f"conflict: {r['old_rel']} -> {r['new_rel']}")
            conflict += 1
    print(f"replay {name}: {'moved' if apply else 'would move'} {moved}, absent {absent}, conflict {conflict}")
    if apply:
        wr(master, "ledger", ledger, volumes)
        wr(tgt, "ledger", ledger, volumes)
        f = master / IDX / FILES["groups"][0]
        if f.exists():
            copy_metadata(f, tgt / IDX / f.name)
    return int(conflict > 0)


def status(cfg):
    master = check_root(cfg["roots"]["master"])
    ledger = rd(master, "ledger")
    for n in cfg.get("approved_volumes", {}):
        print(f"{n}: {sum(1 for r in ledger if r['op'] == 'move' and not r.get(n))} moves pending")
    print(f"pending index: {len(rd(master, 'pending'))}; gone seen: {len(rd(master, 'deleted'))}")
    g = rd(master, "groups")
    print(f"groups: {len(g)} ({sum(1 for x in g if x['state'] == 'adopted')} adopted by you)")


def undo(cfg, from_seq, apply=False):
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master, enabled=apply):
        if apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _undo(cfg, master, from_seq, apply)


def _undo(cfg, master, from_seq, apply):
    n = conflicts = 0
    for r in reversed([r for r in rd(master, "ledger") if r["op"] == "move" and r["origin"] == "master"
                                    and int(r["seq"]) >= from_seq]):
        new, old = target_path(master, r["new_rel"]), target_path(master, r["old_rel"])
        if new.is_file() and not old.exists():
            if digest(new) != r["sha256"]:
                print(f"undo conflict (hash differs): {r['new_rel']}")
                conflicts += 1
                continue
            n += 1
            if apply:
                move_exclusive(new, old, r["sha256"])
    print(f"undo: {'moved back' if apply else 'would move back'} {n}")
    if apply:
        _detect(cfg, master, True)
    return int(conflicts > 0)


def arguments(p):
    p.add_argument("--config", default=argparse.SUPPRESS)
    p.add_argument("command", choices=("init", "detect", "plan", "apply", "replay", "status", "mark-indexed", "undo"))
    p.add_argument("--to", help="Approved backup volume")
    p.add_argument("--from-seq", type=int)
    p.add_argument("--apply", action="store_true", help="write (detect/replay/undo; `apply` command implies it)")
    p.add_argument("--force", action="store_true")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.set_defaults(config="config.toml")
    arguments(p)
    return run(p.parse_args(argv), p)


def run(a, p):
    try:
        cfg = config.load(a.config)
        db.require_current_roots(cfg)
        if a.command == "init":
            init_state(cfg, a.force)
        elif a.command == "detect":
            detect(cfg, a.apply)
        elif a.command == "plan":
            plan(cfg, False)
        elif a.command == "apply":
            return plan(cfg, True)
        elif a.command == "replay":
            name = a.to or p.error("--to required")
            if name == "master":
                p.error("--to needs a backup volume")
            return replay(cfg, name, a.apply)
        elif a.command == "status":
            status(cfg)
        elif a.command == "mark-indexed":
            master = check_root(cfg["roots"]["master"])
            with writer_lock(master):
                config.require_approved(cfg, "master", config.volume_id(master))
                wr(master, "pending", [])
        elif a.command == "undo":
            return undo(cfg, a.from_seq or p.error("--from-seq required"), a.apply)
    except (OSError, ValueError, KeyError, sqlite3.Error) as e:
        sys.exit(f"regroup: {e}")


if __name__ == "__main__":
    raise SystemExit(main())
