"""Configuration, normalized keys and shared filesystem boundaries."""

import os
from pathlib import Path
import re
import threading
import time
import tomllib
import unicodedata

from .metadata import metadata_open

PHOTO_EXTS = {"jpg", "jpeg", "heic", "heif", "png", "gif", "tif", "tiff", "webp", "bmp"}
VIDEO_EXTS = {"mov", "mp4", "m4v", "avi", "mts", "m2ts", "3gp"}
RAW_EXTS = {"arw", "dng", "cr2", "cr3", "nef", "nrw", "orf", "raf", "rw2", "pef"}
EXTS = PHOTO_EXTS | VIDEO_EXTS | RAW_EXTS


def nfc(value):
    return unicodedata.normalize("NFC", str(value))


def slug(value):
    value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def guarded(fn, timeout, what, on_timeout=None):
    """Run fn(tick) in a daemon thread; give up when it stops calling tick for `timeout` s.
    A volume blocked in a kernel read cannot be interrupted, only abandoned."""
    beat, box = [time.monotonic()], {}
    cancelled = threading.Event()

    def tick():
        if cancelled.is_set():
            raise TimeoutError(f"{what}: operation abandoned")
        beat[0] = time.monotonic()

    def run():
        try:
            box["value"] = fn(tick)
        except BaseException as error:  # handed to the caller below
            box["error"] = error

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    while worker.is_alive():
        worker.join(0.2)
        if worker.is_alive() and time.monotonic() - beat[0] > timeout:
            cancelled.set()
            if on_timeout:
                on_timeout(worker)
            raise TimeoutError(f"{what}: no response for {timeout:g}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


class NotConnected(ValueError, KeyError):
    def __str__(self):
        return self.args[0]


class Roots(dict):
    """Logical volume name -> mounted root. A missing name is a clear error, not a bare KeyError."""
    def __missing__(self, name):
        raise NotConnected(f"volume {name!r} is not connected (no mounted 98_photo/_index/VOLUME_ID with name={name})")


def volume_id(root):
    ident = Path(root) / "_index" / "VOLUME_ID"
    try:
        with metadata_open(ident.absolute(), "r") as stream:
            fields = {k.strip(): v.strip() for k, v in
                      (line.split("=", 1) for line in stream if "=" in line)}
    except FileNotFoundError:
        raise ValueError(f"{ident} is missing; every photo volume needs one (name=, uuid=)") from None
    if not fields.get("name") or not fields.get("uuid"):
        raise ValueError(f"{ident} is unparseable: needs name= and uuid= lines")
    return fields



def require_approved(cfg, name, ident):
    if (not name or any(c in name for c in '/\\,:*?"<>|') or name != name.strip()
            or any(ord(c) < 32 for c in name)
            or name in {"seq", "ts", "origin", "op", "old_rel", "new_rel", "sha256", "size",
                        "new_sha256", "reason"}):
        raise ValueError(f"Invalid ledger volume name: {name!r}")
    if ident["name"] != name or cfg.get("approved_volumes", {}).get(name) != ident["uuid"]:
        raise ValueError(f"Volume {name!r} has an unapproved identity. Check its name and UUID against [approved_volumes].")

def discover(volumes_dir, photo_dir, hints, timeout=20):
    """Find photo volumes by their _index/VOLUME_ID, never by mount name. Candidates are
    <volumes_dir>/*/<photo_dir> plus the configured [roots] hints. Refuses duplicate names or
    uuids, a candidate without a valid VOLUME_ID, and a hint whose VOLUME_ID names another volume.
    A candidate that does not answer within `timeout` s is skipped with a message."""
    candidates = []  # (path, hint key or None)
    base = Path(volumes_dir)
    if base.is_dir():
        candidates += [(m / photo_dir, None) for m in sorted(base.iterdir())]
    candidates += [(Path(v).expanduser(), k) for k, v in hints.items() if v]
    found = {}  # resolved root -> VOLUME_ID fields
    for path, key in candidates:
        try:
            ident = guarded(lambda tick, p=path: volume_id(p) if p.is_dir() else None, timeout, str(path))
        except TimeoutError as error:
            print(f"skip {path}: {error}")
            continue
        if ident is None:
            continue  # unplugged hint, or a drive without a photo folder
        if key and ident["name"] != key:
            raise ValueError(f"[roots] {key} = {path} but its VOLUME_ID says name={ident['name']}")
        found[path.resolve()] = ident
    roots, ids = Roots(), {}
    for root, ident in found.items():
        name = ident["name"]
        if name in roots:
            raise ValueError(f"two mounted volumes claim name={name}: {roots[name]} and {root}")
        twin = next((n for n, i in ids.items() if i["uuid"] == ident["uuid"]), None)
        if twin:
            raise ValueError(f"two mounted volumes share uuid={ident['uuid']}: {roots[twin]} and {root}")
        roots[name], ids[name] = root, ident
    return roots, ids


def load(path="config.toml"):
    """Config with volumes discovered by VOLUME_ID. [roots] entries are optional hints.
    [discovery] volumes_dir (default $PHOTO_TOOLS_VOLUMES_DIR or /Volumes), photo_dir, timeout."""
    path = Path(path).expanduser().resolve()
    with path.open("rb") as stream:
        cfg = tomllib.load(stream)
    for key, value in cfg["paths"].items():
        p = Path(value).expanduser()
        cfg["paths"][key] = p if p.is_absolute() else path.parent / p
    d = cfg.get("discovery", {})
    cfg["root_hints"] = dict(cfg.get("roots", {}))
    cfg["roots"], cfg["volume_ids"] = discover(
        d.get("volumes_dir") or os.environ.get("PHOTO_TOOLS_VOLUMES_DIR", "/Volumes"),
        d.get("photo_dir", "98_photo"), cfg["root_hints"], d.get("timeout", 20))
    return cfg


def protected(path):
    return any(p.casefold() in {"_index", ".ds_store"} or p.startswith("._")
               or p.lower().endswith((".sparsebundle", ".h265")) for p in Path(path).parts)


def safe_output(path, roots=()):
    """Allow local artifacts; inside photo roots only _index is writable."""
    # Canonicalize macOS system aliases without accepting user-supplied symlinks.
    path = Path(path).expanduser().absolute()
    for alias in (Path("/tmp"), Path("/var")):
        if path.is_relative_to(alias):
            path = alias.resolve() / path.relative_to(alias)
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("Symlinked output path")
    path = path.resolve()
    if (any(p.casefold().endswith((".sparsebundle", ".h265")) for p in path.parts)
            or any(a.casefold() == "_index" and b.casefold() in {"quarantine", "quarantine_receipts"}
                   for a, b in zip(path.parts, path.parts[1:]))):
        raise ValueError("Protected output path")
    for root in roots:
        root = Path(root).resolve()
        if path.is_relative_to(root) and not path.is_relative_to(root / "_index"):
            raise ValueError("Photo-root writes must stay in _index")
    return path


def media_files(root):
    root = Path(root).resolve()
    for directory, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not protected(d)
                         and not (Path(directory) / d).is_symlink())
        for name in sorted(names):
            path = Path(directory) / name
            if not protected(name) and not path.is_symlink() and path.is_file() and path.suffix.lower()[1:] in EXTS:
                yield path


def matching_names(directory, part, cache=None):
    key = nfc(part)
    if cache is None:
        return [path for path in directory.iterdir() if nfc(path.name) == key]
    if directory not in cache:
        names = {}
        for path in directory.iterdir():
            names.setdefault(nfc(path.name), []).append(path)
        cache[directory] = names
    matches = [path for path in cache[directory].get(key, ()) if os.path.lexists(path)]
    # Cache existing names for the run and probe the exact names used for new writes.
    candidate = directory / part
    return matches or ([candidate] if os.path.lexists(candidate) else [])


def source_path(root, rel, cache=None):
    """Resolve NFC keys to actual (possibly NFD) paths without escaping root."""
    root = Path(root).resolve()
    key = Path(rel)
    if key.is_absolute() or ".." in key.parts or any(part.casefold() == "_index" for part in key.parts):
        raise ValueError("Unsafe relative path")
    current = root
    for part in key.parts:
        matches = matching_names(current, part, cache)
        if len(matches) != 1:
            raise OSError(f"Missing or ambiguous path: {rel}")
        current = matches[0]
        if current.is_symlink() or current.name.lower().endswith(".sparsebundle"):
            raise ValueError("Protected source path")
    if not current.is_file() or not current.resolve().is_relative_to(root) or current.suffix.lower()[1:] not in EXTS:
        raise ValueError("Not an allowed media path")
    return current


def same_mtime(first, second):
    return abs(first - second) <= 2
