"""Resumable EXIF extraction. exiftool is invoked read-only, without a shell."""

import json
import re
from pathlib import Path
import subprocess
import tempfile
from datetime import datetime, timezone
from .config import EXTS, media_files, nfc, safe_output
from .metadata import metadata_open


def timestamp(value):
    if not value:
        return None
    value = str(value)
    if len(value) >= 10 and value[4] == ":":
        value = value[:10].replace(":", "-") + value[10:]
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:  # e.g. "0000:00:00 00:00:00"; treat as no date
        return None


def capture_time(raw):
    date = raw.get("SubSecDateTimeOriginal") or raw.get("DateTimeOriginal") or raw.get("CreateDate")
    taken = timestamp(date)
    if taken and taken.tzinfo is None and raw.get("OffsetTimeOriginal"):
        taken = timestamp(str(date) + raw["OffsetTimeOriginal"])
    return taken


def normalize(raw, root):
    source = Path(raw["SourceFile"])
    root = Path(root).resolve()
    source = source if source.is_absolute() else root / source
    rel = source.resolve().relative_to(root)
    taken = capture_time(raw)
    # filename prefix YYYYMMDD_HHMMSS__ is the curated date; a wrong camera clock was corrected there (file moved), so trust it over EXIF when they differ by >1 day
    m = re.match(r"(\d{8})_(\d{6})__", source.name)
    if m and taken:
        try:
            curated = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
        else:
            if abs((taken.replace(tzinfo=None) - curated).total_seconds()) > 86400 * 1.5:
                taken = curated
    # shortcut: naive EXIF dates have unknown timezone; no UTC inference until supplied.
    utc = taken.astimezone(timezone.utc).isoformat() if taken and taken.tzinfo else None
    return {"rel": nfc(rel.as_posix()), "taken_utc": utc,
            "tz": str(taken.utcoffset()) if taken and taken.tzinfo else None,
            "lat": raw.get("GPSLatitude"), "lon": raw.get("GPSLongitude"),
            "model": raw.get("Model"), "w": raw.get("ImageWidth"), "h": raw.get("ImageHeight")}


def dump(root, out_jsonl, batch=500, *, roots=()):
    if batch < 1:
        raise ValueError("batch must be positive")
    root = Path(root).resolve()
    out = Path(out_jsonl).expanduser().absolute()
    if any(path.is_symlink() for path in (out, *out.parents)):
        raise ValueError(f"Symlinked EXIF output: {out}")
    safe_output(out, [root, *roots])
    done = set()
    try:
        with metadata_open(out, "r") as stream:
            for line in stream:
                raw = json.loads(line)
                done.add(normalize(raw, root)["rel"])
    except FileNotFoundError:
        pass
    pending = [p for p in media_files(root) if nfc(p.relative_to(root).as_posix()) not in done]
    if not pending:
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    for offset in range(0, len(pending), batch):
        paths = pending[offset:offset + batch]
        command = ["-fast2", "-n", "-r"]
        for ext in sorted(EXTS):
            command.extend(["-ext", ext])
        records = read_batch(paths, command)
        allowed = {nfc(p.relative_to(root).as_posix()) for p in paths}
        for raw in records:
            if normalize(raw, root)["rel"] not in allowed:  # per-file Error records are kept, not fatal
                raise ValueError("Unexpected or failed EXIF record")
        with metadata_open(out, "a") as stream:
            for raw in records:
                stream.write(json.dumps(raw, ensure_ascii=False) + "\n")
                count += 1
    return count


def read_batch(paths, options):
    if not paths:
        return []
    if any("\n" in str(p) or "\r" in str(p) for p in paths):
        raise ValueError("Exiftool arg-files cannot represent newline filenames")
    with tempfile.TemporaryDirectory() as directory:
        args = Path(directory) / "files.args"
        args.write_text("\n".join(str(p) for p in paths) + "\n", encoding="utf-8")
        command = ["exiftool", "-json", "-charset", "filename=UTF8", *options, "-@", str(args)]
        try:
            result = subprocess.run(command, check=False, capture_output=True, text=True, encoding="utf-8")
        except FileNotFoundError:
            raise RuntimeError("exiftool not found: install it (brew install exiftool)") from None
    if getattr(result, "returncode", 0) not in (0, 1) or not result.stdout.strip():
        raise RuntimeError(f"exiftool failed: {result.returncode} {result.stderr[:300]}")
    return json.loads(result.stdout)
