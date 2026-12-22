"""Resumable SHA-256 backfill; stop immediately on an unreadable source."""

import hashlib
from pathlib import Path
from .config import source_path


def fill(db, root, chunk_mb=8):
    if chunk_mb < 1:
        raise ValueError("chunk_mb must be positive")
    root = Path(root).resolve()
    count = 0
    directories = {}
    rows = db.execute("SELECT id,rel_nfc FROM file WHERE root=? AND sha256 IS NULL ORDER BY id", (str(root),)).fetchall()
    try:
        for row in rows:
            path = source_path(root, row["rel_nfc"], directories)
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                before = path.stat()
                while block := stream.read(chunk_mb * 1024 * 1024):
                    digest.update(block)
                after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise OSError(f"File changed while hashing: {row['rel_nfc']}")
            db.execute("UPDATE file SET sha256=? WHERE id=?", (digest.hexdigest(), row["id"]))
            count += 1
            if count % 200 == 0:
                db.commit()
    except OSError:
        db.commit()
        raise
    db.commit()
    return count
