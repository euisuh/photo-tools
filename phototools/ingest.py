"""Copy new media into dated Dump folders under their original names; skip proven duplicates.

A source file is a duplicate only when a library file with the same SHA-256 re-hashes equal on
disk right now; a stale photos.db row on a MOUNTED volume (file gone or changed) means the source is
copied again (RECOPY). A row on a volume that is not plugged in is "known but unverifiable": the
source is skipped and marked UNVERIFIED (never copied, never deleted). `--delete-source` (with --apply) removes only sources proven safe: copied and the copy
re-hashed equal, or skipped against a library file re-hashed equal now.
"""

import argparse
from collections import defaultdict
from datetime import datetime
import os
from pathlib import Path
import sqlite3
from stat import S_ISREG
import subprocess
from . import config, db, exif
from .metadata import directory_fd, writer_lock
from .orient_fix import free_name
from .union import move_exclusive
from .sync import check_root, copy_new, digest, inventory, protected, target_path


def file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def same_file(a, b):
    try:
        return Path(a).resolve() == Path(b).resolve() or os.path.samefile(a, b)
    except OSError:
        return False


def library_copy(con, sha, fresh, apply, source, mounted=None, cache=None, legacy=None):
    """(path, None, None) when a library file with this sha, other than `source` itself, re-hashes
    equal on disk now. Else (None, reason, unverified): `reason` is why a row on a mounted volume
    is stale; `unverified` names a row on a volume that is not mounted (cannot be checked now).
    `mounted` = resolved root strings that are plugged in (None: all rows are checkable).
    In a dry run a copy planned in this run counts as (rel, None, None)."""
    if sha in fresh:  # copied earlier in this run
        rel, dest = fresh[sha]
        if not apply:
            return f"{rel} (copied in this run)", None, None
        return (dest, None, None) if digest(dest) == sha and not same_file(dest, source) else (None, f"{dest} changed", None)
    reasons, unverified = [], None
    candidates = legacy.get(sha, ()) if legacy is not None else (
        con.execute("SELECT root, rel_nfc FROM file WHERE sha256=?", (sha,)) if con else ())
    for root, rel in candidates:
        if mounted is not None and str(Path(root).resolve()) not in mounted:
            unverified = unverified or f"{root}/{rel}"
            continue
        try:
            path = config.source_path(root, rel, cache)
            if same_file(path, source):
                reasons.append(f"{root}/{rel} is the source file itself")
            elif digest(path) == sha:
                return path, None, None
            else:
                reasons.append(f"{root}/{rel} has different content now")
        except (OSError, ValueError):
            reasons.append(f"{root}/{rel} no longer exists")
    return None, "; ".join(reasons) or None, unverified


def refuse_delete_source(source, cfg):
    source = Path(source).resolve()
    roots = [Path(r).resolve() for r in cfg["roots"].values()] + \
        [Path(h).expanduser().resolve() for h in cfg.get("root_hints", {}).values() if h]
    if any(source == r or source.is_relative_to(r) for r in roots):
        raise ValueError(f"--delete-source refused: {source} is inside a photo volume")
    if source == Path(source.anchor) or source == Path.home().resolve() or os.path.ismount(source):
        raise ValueError(f"--delete-source refused: {source} is a filesystem, home or volume root")


def ingest(source, root, database, apply=False, no_exif=False, delete_source=False, *, cfg):
    source, root = check_root(source), check_root(root)
    mounted = {Path(r).resolve(): name for name, r in cfg["roots"].items()}
    if root not in mounted:
        raise ValueError(f"Ingest destination is not a configured volume: {root}")
    volumes = [*mounted, *(h for h in cfg.get("root_hints", {}).values() if h)]
    for v in (root, *volumes):  # any photo volume, not just the target: library files are never "source"
        v, s = Path(v).expanduser().resolve(), source.resolve()
        if s == v or s.is_relative_to(v) or v.is_relative_to(s):
            raise ValueError(f"Ingest source {source} overlaps photo volume {v}; refusing before any copy")
    for volume, name in mounted.items():
        config.require_approved(cfg, name, config.volume_id(volume))
    lock_roots = mounted if delete_source else (root,)
    with writer_lock(*lock_roots, enabled=apply):
        if apply:
            config.require_approved(cfg, mounted[root], config.volume_id(root))
        return _ingest(source, root, database, apply, no_exif, delete_source, mounted, cfg)


def quarantine_stage(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Invalid staged file: {path}")
    quarantine = path.parent.parent / "quarantine"
    if quarantine.is_symlink():
        raise ValueError(f"Symlinked quarantine: {quarantine}")
    move_exclusive(path, free_name(quarantine, f"ingest_{path.name}"))


def _ingest(source, root, database, apply, no_exif, delete_source, mounted, cfg):
    stage = root / "_index" / "ingest_tmp"
    if apply:
        stage.mkdir(exist_ok=True)
        with directory_fd(stage):
            for leftover in stage.iterdir():
                quarantine_stage(leftover)
    mounted_paths = {str(r) for r in mounted}
    database = config.safe_output(database, [source, root])
    if protected(database):
        raise ValueError("Protected DB path")
    files = [p for p in inventory(source).values() if p.suffix.lower()[1:] in config.EXTS]
    dates = {}
    if not no_exif:
        records = exif.read_batch(files, ["-api", "QuickTimeUTC=1", "-SubSecDateTimeOriginal",
                                         "-DateTimeOriginal", "-CreateDate", "-OffsetTimeOriginal"])
        dates = {Path(raw["SourceFile"]): exif.capture_time(raw) for raw in records}
    rcon = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) if database.exists() else None
    copies, skips, errors, proven, kept, planned, fresh = [], [], [], [], [], set(), {}
    directories = {}
    connection = db.connect(database, [source, root]) if apply else None
    try:
        legacy = None
        if rcon and not apply and not any(row[1] == "file_sha256" for row in rcon.execute("PRAGMA index_list(file)")):
            # A dry run against an older DB cannot install the index.
            legacy = defaultdict(list)
            for sha, stored_root, rel in rcon.execute("SELECT sha256, root, rel_nfc FROM file WHERE sha256 IS NOT NULL"):
                legacy[sha].append((stored_root, rel))
        for path in files:
            try:
                source_identity = file_identity(path.lstat())
                sha = digest(path)
            except OSError as error:
                errors.append(f"ERROR   {path}: unreadable ({error})")
                continue
            recopy = None
            if rcon or sha in fresh:
                where, recopy, unverified = library_copy(rcon, sha, fresh, apply, path, mounted_paths, directories, legacy)
                if where:
                    skips.append(f"SKIP    {path} == {where}")
                    proven.append((path, sha, where, source_identity))
                    continue
                if unverified and not recopy:  # known only on an unplugged drive: do not copy, do not delete
                    skips.append(f"SKIP    {path} == {unverified}  [UNVERIFIED: volume not mounted]")
                    kept.append(f"KEPT    {path} (duplicate unverified: library copy is on a volume that is not mounted)")
                    continue
            stat = path.stat()
            date = dates.get(path)
            local = date.replace(tzinfo=None) if date else datetime.fromtimestamp(stat.st_mtime)
            folder = f"{local.year}/{local.year}-Q{(local.month - 1) // 3 + 1} Dump"
            name = config.nfc(path.name)  # original name kept; collisions get _2, _3
            rel, number, duplicate = f"{folder}/{name}", 1, None
            staged = None
            while True:
                dest = target_path(root, rel, directories)
                if rel not in planned and dest.exists():
                    if dest.is_file() and not same_file(dest, path) and digest(dest) == sha:
                        duplicate = f"{root}/{rel}"  # same name, same content: already in the library
                        break
                elif rel not in planned:
                    if apply:
                        if staged is None:
                            staged = stage / sha
                            copy_new(path, staged)
                            if digest(staged) != sha:
                                raise OSError(f"Staged content changed: {path}")
                        try:
                            move_exclusive(staged, dest, sha, allow_copy=False)
                        except FileExistsError:
                            continue  # appeared meanwhile: compare it on the next pass
                    break
                number += 1
                rel = f"{folder}/{Path(name).stem}_{number}{Path(name).suffix}"
            if duplicate:
                if staged is not None:
                    quarantine_stage(staged)
                skips.append(f"SKIP    {path} == {duplicate}")
                proven.append((path, sha, dest, source_identity))
                continue
            if connection:
                with connection:
                    connection.execute("INSERT INTO file(root,rel_nfc,size,mtime,sha256,taken_local) VALUES(?,?,?,?,?,?) "
                                       "ON CONFLICT(root,rel_nfc) DO UPDATE SET size=excluded.size, mtime=excluded.mtime, "
                                       "sha256=excluded.sha256, taken_local=excluded.taken_local",  # corrects a stale row
                                       (str(root), rel, stat.st_size, int(stat.st_mtime), sha, local.isoformat()))
            verb = ("RECOPY " if recopy else "COPIED ") if apply else ("WOULD RECOPY" if recopy else "WOULD COPY ")
            copies.append(f"{verb} {path} -> {rel}" + (f"  ({recopy})" if recopy else ""))
            if recopy:  # the library lost or changed a file: keep the source until someone looks
                kept.append(f"KEPT    {path} (library copy was stale: {recopy})")
            else:
                proven.append((path, sha, dest, source_identity))
            planned.add(rel)
            fresh[sha] = (rel, dest)
    finally:
        if connection:
            connection.close()
        if rcon:
            rcon.close()
    word = "copied" if apply else "would copy"
    print(f"{word}: {len(copies)}", *copies, sep="\n")
    print(f"skipped duplicate: {len(skips)}", *skips, sep="\n")
    for line in errors:
        print(line)
    deleted, left = [], len(errors)
    if delete_source:
        for line in kept:
            print(line)
        left += len(kept)
        for path, sha, lib, source_identity in proven:
            if not apply:
                print(f"WOULD DELETE {path}")
                continue
            # Re-prove right now: the specific library copy and the source both hash to sha,
            # and they are two different files.
            why = None
            try:
                lib = Path(lib)
                proof_root = next(parent for parent in lib.parents if parent in mounted)
                with directory_fd(lib.parent) as proof, directory_fd(path.parent) as parent:
                    before = os.stat(lib.name, dir_fd=proof, follow_symlinks=False)
                    if (not S_ISREG(before.st_mode) or same_file(lib, path) or digest(lib) != sha):
                        why = "library copy changed or missing"
                    elif digest(path) != sha:
                        why = "source changed"
                    else:
                        config.require_approved(cfg, mounted[proof_root], config.volume_id(proof_root))
                        current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        if file_identity(current) != source_identity or not S_ISREG(current.st_mode):
                            why = "source changed"
                        elif file_identity(lib.lstat()) != file_identity(before):
                            why = "library copy changed or missing"
                        elif file_identity(path.lstat()) != source_identity:
                            why = "source changed"
                        else:
                            # Persist the copy and every directory entry that leads to it.
                            with lib.open("rb") as stream:
                                if file_identity(os.fstat(stream.fileno())) != file_identity(before):
                                    raise OSError("library copy changed before fsync")
                                os.fsync(stream.fileno())
                            for directory in lib.parents:
                                with directory_fd(directory) as entry:
                                    os.fsync(entry)
                                if directory == proof_root:
                                    break
                            config.require_approved(cfg, mounted[proof_root], config.volume_id(proof_root))
                            if file_identity(lib.lstat()) != file_identity(before) or file_identity(path.lstat()) != source_identity:
                                raise OSError("library copy or source changed during fsync")
                            os.unlink(path.name, dir_fd=parent)
            except FileNotFoundError as error:
                why = f"library copy or source changed or missing ({error})"
            except StopIteration:
                why = "library copy is outside approved volumes"
            except (OSError, ValueError) as error:
                why = f"unreadable ({error})"
            if why:
                print(f"KEPT    {path} ({why})")
                left += 1
                continue
            deleted.append(path)
            print(f"DELETED {path}")
        dirs = {d for p in deleted for d in p.parents if d != source and d.is_relative_to(source)}
        for d in sorted(dirs, key=lambda d: len(d.parts), reverse=True):
            try:
                d.rmdir()  # only an empty directory; never recursive
                print(f"REMOVED DIR {d}")
            except OSError:
                pass
    print(f"{word} {len(copies)}, skipped_dupe {len(skips)}"
          + (f", deleted {len(deleted)}" if delete_source and apply else "")
          + (f", left behind {left} (failed checks)" if left else ""))
    return 1 if left else 0


def arguments(parser):
    parser.add_argument("source", type=Path)
    parser.add_argument("--root", default="master")
    parser.add_argument("--config", default=argparse.SUPPRESS)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--no-exif", action="store_true")
    parser.add_argument("--delete-source", action="store_true",
                        help="with --apply: delete source files proven to be in the library (re-hashed)")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(config="config.toml")
    arguments(parser)
    return run(parser.parse_args(argv), parser)


def run(args, parser):
    try:
        cfg = config.load(args.config)
        db.require_current_roots(cfg)
        if args.delete_source:
            refuse_delete_source(args.source, cfg)
        code = ingest(args.source, cfg["roots"][args.root], cfg["paths"]["index_db"], args.apply, args.no_exif,
                      args.delete_source, cfg=cfg)
        if args.apply:  # remember which volume each root is, so a later mount rename maps exactly
            connection = db.connect(cfg["paths"]["index_db"], [args.source, *cfg["roots"].values()])
            try:
                db.remember_roots(connection, cfg["roots"], cfg["volume_ids"])
            finally:
                connection.close()
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError, RuntimeError) as error:
        parser.exit(1, f"ingest: {error}\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
