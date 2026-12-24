"""One-way, copy-missing synchronization (--to), or multi-volume union (--union, see union.py).
Existing files are never replaced."""

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
from . import config
from .config import protected
from .metadata import writer_lock


def check_root(root):
    root = Path(root).absolute()
    if protected(root) or not root.is_dir() or any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError(f"Unavailable or protected root: {root}")
    return root


def inventory(root, tick=None):
    """rel (NFC) -> Path. `tick` is called per directory so a hung volume can be detected."""
    root = check_root(root)
    files = {}
    def failed(error):
        raise error
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=failed):
        if tick:
            tick()
        dirs[:] = sorted(d for d in dirs if not protected(d) and not (Path(directory) / d).is_symlink())
        for name in sorted(names):
            path = Path(directory) / name
            if protected(name) or path.is_symlink() or not path.is_file():
                continue
            rel = config.nfc(path.relative_to(root).as_posix())
            if rel in files:
                raise ValueError(f"NFC path collision: {rel}")
            files[rel] = path
    return files


def target_path(root, rel, cache=None):
    """Find existing NFD components; refuse symlinks and ambiguous NFC names."""
    key = Path(rel)
    if key.is_absolute() or ".." in key.parts or protected(key):
        raise ValueError(f"Protected relative path: {rel}")
    current = check_root(root)
    for part in key.parts:
        matches = config.matching_names(current, part, cache) if current.is_dir() else []
        if len(matches) > 1:
            raise ValueError(f"NFC path collision: {rel}")
        current = matches[0] if matches else current / part
        if current.is_symlink():
            raise ValueError(f"Symlink target: {rel}")
    return current


def cached_sha(row, st):
    """sha256 stored in a state/cache row, only if size, mtime_ns, inode and ctime_ns all still match `st`."""
    try:
        if row and len(row["sha256"]) == 64 and all(
                row.get(f) and int(row[f]) == getattr(st, "st_" + f) for f in ("size", "mtime_ns", "ino", "ctime_ns")):
            return row["sha256"]
    except (TypeError, ValueError):  # truncated line after a crash
        pass
    return None


def digest(path, tick=None):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        while chunk := stream.read(8 << 20):
            value.update(chunk)
            if tick:
                tick()
        after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise OSError(f"File changed while hashing: {path}")
    return value.hexdigest()


class HashingReader:
    def __init__(self, stream, value):
        self.stream = stream
        self.value = value

    def read(self, size=-1):
        chunk = self.stream.read(size)
        self.value.update(chunk)
        return chunk


def copy_new(source, target, on_open=None, *, source_hash=None):
    """Create target exclusively and write through that same fd; the target is never reopened by
    path, so nothing that appears there can be truncated. Failed copies remain for review.
    `on_open(stat)` runs after the reservation and before any data is written."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as src, target.open("xb") as dst:
        if on_open:
            on_open(os.fstat(dst.fileno()))
        reader = src if source_hash is None else HashingReader(src, source_hash)
        shutil.copyfileobj(reader, dst, 8 << 20)
        dst.flush()
        os.fsync(dst.fileno())
    shutil.copystat(source, target)  # times/mode only; does not open the file


def sync(source, target, apply=False):
    source, target = check_root(source), check_root(target)
    if source == target or source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("Sync roots must not overlap")
    sources, targets = inventory(source), inventory(target)
    copied = conflicts = 0
    directories = {}
    for rel, path in sources.items():
        try:
            dest = target_path(target, rel, directories)
            if dest.exists():
                first, second = path.stat(), dest.stat()
                conflict = not dest.is_file() or first.st_size != second.st_size or not config.same_mtime(first.st_mtime, second.st_mtime)
            else:
                conflict = any(p.exists() and not p.is_dir() for p in dest.parents)
        except ValueError:
            conflict = True
        if conflict:
            print(f"conflict: {rel}")
            conflicts += 1
        elif not dest.exists():
            if apply:
                try:
                    copy_new(path, dest)
                except FileExistsError:
                    print(f"conflict: {rel}")
                    conflicts += 1
                    continue
            copied += 1
    extra = sorted(targets.keys() - sources.keys())
    for rel in extra:
        print(f"extra: {rel}")
    print(f"{'copied' if apply else 'would copy'} {copied}, conflict {conflicts}, extra {len(extra)}")


def arguments(parser):
    parser.add_argument("--config", default=argparse.SUPPRESS)
    parser.add_argument("--from", dest="source", default="master")
    parser.add_argument("--to", help="Approved backup volume")
    parser.add_argument("--union", action="store_true", help="union of all plugged volumes, any direction")
    parser.add_argument("--volumes", help="union: comma list, default every configured volume")
    parser.add_argument("--timeout", type=float, default=60, help="union: seconds without progress before a volume is skipped")
    parser.add_argument("--rehash", action="store_true", help="union: hash all files, ignoring cached hashes")
    parser.add_argument("--apply", action="store_true")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(config="config.toml")
    arguments(parser)
    return run(parser.parse_args(argv), parser)


def run(args, parser):
    if not args.union and not args.to:
        parser.error("--to or --union is required")
    if args.rehash and not args.union:
        parser.error("--rehash requires --union")
    try:
        cfg = config.load(args.config)
        from . import db  # moves are written into photos.db: refuse a db with stale mount paths
        db.require_current_roots(cfg)
        if args.union:
            from . import union
            out = union.union(cfg, args.volumes.split(",") if args.volumes else None, args.apply, args.timeout, args.rehash)
            return int(bool(out["unplaced"] or out["move_conflicts"]))
        from . import regroup  # log master moves, replay them on the backup first
        source, target = (check_root(cfg["roots"][name]) for name in (args.source, args.to))
        if source == target or source.is_relative_to(target) or target.is_relative_to(source):
            raise ValueError("Sync roots must not overlap")
        with writer_lock(source, target, enabled=args.apply):
            for name, root in ((args.source, source), (args.to, target)):
                config.require_approved(cfg, name, config.volume_id(root))
                if os.path.lexists(root / "_index" / "union") or any(
                        r["origin"] != "master" for r in regroup.rd(root, "ledger")):
                    raise ValueError(f"Legacy sync refused for {name}; use --union --volumes master,{args.to}")
            if args.source == "master":
                if (source / "_index" / "state.csv").exists():
                    regroup._detect(cfg, source, args.apply)
                if any(regroup.rd(root, "ledger") for root in (source, target)):
                    if regroup._replay(source, target, args.to, args.apply, cfg.get("approved_volumes", {})):
                        return 1
            sync(source, target, args.apply)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f"sync: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
