"""Classify indexed photos with a local CLIP checkpoint."""

import argparse
from contextlib import closing
from itertools import islice
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from .config import source_path
from .sync import check_root, digest

LABELS = ["beach","mountain","forest","city street","skyline","indoor room","restaurant food","portrait","group photo",
          "snow","night scene","sunset","museum or gallery","temple or shrine","castle or palace","garden or flowers",
          "boat or sea","car or road","airport or plane","school or classroom","party or event","pet or animal",
          "document or text","screenshot","landscape","baby or child","sports","statue or monument"]
MAX_PIXELS = 64_000_000
MAX_BATCH = 64
THUMBNAIL = (448, 448)
DECODE_ERRORS = (OSError, ValueError, SyntaxError, subprocess.SubprocessError)


def feat(output):
    return output if hasattr(output, "norm") else output.pooler_output


def open_photo(path, image):
    path = Path(path)
    try:
        if path.suffix.lower() in (".heic", ".heif"):
            with tempfile.TemporaryDirectory() as directory:
                converted = Path(directory) / "photo.jpg"
                subprocess.run(["sips", "-s", "format", "jpeg", "-Z", "448", path, "--out", converted],
                               check=True, capture_output=True, timeout=15)
                return open_photo(converted, image)
        with image.open(path) as photo:
            if photo.width * photo.height > MAX_PIXELS:
                raise ValueError(f"Image exceeds {MAX_PIXELS:,} pixels")
            photo.draft("RGB", THUMBNAIL)
            photo.thumbnail(THUMBNAIL)
            return photo.convert("RGB")
    except (image.DecompressionBombError, image.DecompressionBombWarning) as error:
        raise ValueError(str(error)) from error


def identity(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def classify(connection, root, load, predict, batch, limit=0):
    connection.execute("""CREATE TABLE IF NOT EXISTS scene_checkpoint(
        file_id INTEGER PRIMARY KEY, root TEXT, rel_nfc TEXT, device INTEGER, inode INTEGER,
        size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, sha256 TEXT)""")
    rows = connection.execute("""
        SELECT f.id, f.rel_nfc, f.sha256, c.root, c.rel_nfc, c.device, c.inode, c.size, c.mtime_ns, c.ctime_ns, c.sha256
        FROM file f LEFT JOIN scene_checkpoint c ON c.file_id = f.id
        WHERE f.root = ? AND f.kind = 'photo' ORDER BY f.id""", (str(root),)).fetchall()
    directories, done, bad = {}, 0, 0

    def pending():
        nonlocal bad
        for fid, rel, indexed_sha, *checkpoint in rows:
            try:
                path = source_path(root, rel, directories)
                before = identity(path)
                sha = digest(path)
                if indexed_sha and indexed_sha != sha:
                    raise ValueError("content differs from the index; reindex before tagging")
                if checkpoint == [str(root), rel, *before, sha]:
                    continue
                photo = load(path)
                if before != identity(path):
                    raise OSError("file changed during decode")
            except DECODE_ERRORS as error:
                print(f"skip {rel}: {error}")
                bad += 1
                continue
            yield fid, rel, indexed_sha, path, before, sha, photo

    candidates = islice(pending(), limit or None)
    while chunk := list(islice(candidates, batch)):
        ready = []
        for entry, tags in zip(chunk, predict([item[-1] for item in chunk]), strict=True):
            _, rel, _, path, before, sha, _ = entry
            try:
                if identity(path) != before or digest(path) != sha:
                    raise OSError("file changed during classification")
            except OSError as error:
                print(f"skip {rel}: {error}")
                bad += 1
                continue
            ready.append((entry, tags))
        if not ready:
            continue
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            for entry, tags in ready:
                fid, rel, indexed_sha, path, before, sha, _ = entry
                row = connection.execute("SELECT root, rel_nfc, sha256, kind FROM file WHERE id=?", (fid,)).fetchone()
                try:
                    if row is None or tuple(row) != (str(root), rel, indexed_sha, "photo") or identity(path) != before:
                        raise OSError("file or index changed during classification")
                except OSError as error:
                    print(f"skip {rel}: {error}")
                    bad += 1
                    continue
                connection.execute("DELETE FROM tag WHERE file_id=? AND src='ml' AND tag LIKE 'scene:%'", (fid,))
                connection.executemany("INSERT INTO tag(file_id,tag,conf,src) VALUES(?,?,?,'ml')",
                                       [(fid, tag, conf) for tag, conf in tags])
                connection.execute("INSERT OR REPLACE INTO scene_checkpoint VALUES(?,?,?,?,?,?,?,?,?)",
                                   (fid, str(root), rel, *before, sha))
                done += 1
    return done, bad


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True, help="Local CLIP checkpoint directory")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--batch", type=int, default=16)
    args = parser.parse_args(argv)
    if args.limit < 0 or not 1 <= args.batch <= MAX_BATCH:
        parser.error(f"limit must be nonnegative and batch must be 1–{MAX_BATCH}")
    try:
        root = check_root(args.root)
        model_path = args.model.resolve(strict=True)
        if not model_path.is_dir():
            raise ValueError("model must be a local directory")
        import torch
        from PIL import Image
        from transformers import CLIPModel, CLIPProcessor

        device = "mps" if torch.backends.mps.is_available() else "cpu"
        model = CLIPModel.from_pretrained(model_path, local_files_only=True).to(device).eval()
        processor = CLIPProcessor.from_pretrained(model_path, local_files_only=True)
        normalize = torch.nn.functional.normalize
        uri = args.db.resolve(strict=True).as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as connection, torch.inference_mode():
            text = processor(text=[f"a photo of {label}" for label in LABELS],
                             return_tensors="pt", padding=True).to(device)
            features = normalize(feat(model.get_text_features(**text)), dim=-1)

            def predict(images):
                inputs = processor(images=images, return_tensors="pt").to(device)
                photos = normalize(feat(model.get_image_features(**inputs)), dim=-1)
                probabilities = (100 * photos @ features.T).softmax(-1).cpu()
                for row in probabilities:
                    top = row.topk(2)
                    yield [("scene:" + LABELS[k].replace(" or ", "-").replace(" ", "-"),
                            "high" if value >= 0.5 else "medium")
                           for value, k in zip(top.values.tolist(), top.indices.tolist()) if value >= 0.3]

            done, bad = classify(connection, root, lambda path: open_photo(path, Image),
                                 predict, args.batch, args.limit)
    except ImportError:
        parser.exit(1, "scene: install the optional torch, Pillow and transformers packages\n")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"scene: {error}\n")
    print(f"scene: classified {done}, skipped {bad}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
