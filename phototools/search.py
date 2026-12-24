"""Rank photos against a text query using a local CLIP checkpoint."""

import argparse
from array import array
from heapq import nsmallest
from itertools import islice
import json
from pathlib import Path
import sqlite3
import sys

from .config import PHOTO_EXTS, nfc
from .scene import DECODE_ERRORS, MAX_BATCH, feat, open_photo
from .sync import check_root, digest, inventory


class Cache:
    """sha256 -> embedding, per model, in root/_index/embeddings.sqlite (moves with the drive)."""

    def __init__(self, path, model):
        path.parent.mkdir(exist_ok=True)
        self.model = model
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS emb (sha TEXT, model TEXT, vec BLOB, PRIMARY KEY (sha, model))")

    def get(self, sha):
        row = self.db.execute("SELECT vec FROM emb WHERE sha=? AND model=?", (sha, self.model)).fetchone()
        return array("f", row[0]).tolist() if row else None

    def put(self, sha, vec):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO emb VALUES (?,?,?)", (sha, self.model, array("f", vec).tobytes()))

    def close(self):
        self.db.close()


def scores(root, compare, load, batch, cache=None, rank=lambda value: value):
    """Yield (-score, rel). With a cache, compare() returns embeddings and only unseen shas are loaded."""
    paths = (path for rel, path in inventory(root).items() if path.suffix.lower()[1:] in PHOTO_EXTS)
    while chunk := list(islice(paths, batch)):
        found, todo = [], []
        for path in chunk:
            rel = nfc(path.relative_to(root).as_posix())
            try:
                sha = digest(path) if cache else None
                vec = cache.get(sha) if cache else None
                if vec is None:
                    todo.append((rel, sha, load(path)))
                else:
                    found.append((rel, rank(vec)))
            except DECODE_ERRORS as error:
                print(f"skip {path}: {error}", file=sys.stderr)
        if todo:
            vectors = compare([image for _, _, image in todo])
            for (rel, sha, _), vec in zip(todo, vectors, strict=True):
                if cache:
                    cache.put(sha, vec)
                found.append((rel, rank(vec)))
        for rel, score in found:
            yield -score, rel


def arguments(parser):
    parser.add_argument("query")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True, help="Local CLIP checkpoint directory")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--batch", type=int, default=16)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    arguments(parser)
    return run(parser.parse_args(argv), parser)


def run(args, parser):
    if not args.query.strip() or args.limit < 1 or not 1 <= args.batch <= MAX_BATCH:
        parser.error(f"query must be nonempty, limit positive and batch 1–{MAX_BATCH}")
    try:
        root = check_root(args.root)
        model_path = args.model.resolve(strict=True)
        if not model_path.is_dir():
            raise ValueError("model must be a local directory")
        import torch
        from PIL import Image
        from transformers import CLIPModel, CLIPProcessor

        device = "mps" if torch.backends.mps.is_available() else "cpu"
        processor = CLIPProcessor.from_pretrained(model_path, local_files_only=True)
        model = CLIPModel.from_pretrained(model_path, local_files_only=True).to(device).eval()
        normalize = torch.nn.functional.normalize
        with torch.inference_mode():
            query = processor(text=[args.query], return_tensors="pt", truncation=True).to(device)
            text = normalize(feat(model.get_text_features(**query)), dim=-1)

            def compare(images):
                inputs = processor(images=images, return_tensors="pt").to(device)
                features = normalize(feat(model.get_image_features(**inputs)), dim=-1)
                return features.cpu().tolist()

            query_vec = text.flatten().cpu().tolist()
            cache = Cache(root / "_index" / "embeddings.sqlite", model_path.name)
            try:
                results = nsmallest(args.limit, scores(root, compare, lambda path: open_photo(path, Image), args.batch,
                                                       cache, lambda vec: sum(a * b for a, b in zip(vec, query_vec))))
            finally:
                cache.close()
    except ImportError:
        parser.exit(1, "search: install the optional torch, Pillow and transformers packages\n")
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"search: {error}\n")
    for negative_score, path in results:
        print(json.dumps({"path": path, "score": -negative_score}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
