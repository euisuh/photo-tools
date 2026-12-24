"""Rank photos against a text query using a local CLIP checkpoint."""

import argparse
from array import array
from heapq import nsmallest
from itertools import islice
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from .config import PHOTO_EXTS, nfc
from .scene import DECODE_ERRORS, MAX_BATCH, feat, open_photo
from .regroup import rd
from .sync import cached_sha, check_root, digest, inventory


DEFAULT_CACHE = Path("~/.cache/photo-tools/embeddings.sqlite")


def fingerprint(model_path):
    """Identify a checkpoint by content, not folder name: config.json plus weight file names and sizes."""
    value = hashlib.sha256()
    value.update((model_path / "config.json").read_bytes())
    for weight in sorted(model_path.glob("*.safetensors")) + sorted(model_path.glob("*.bin")):
        value.update(f"\0{weight.name}\0{weight.stat().st_size}".encode())
    return value.hexdigest()


class Cache:
    """sha256 -> embedding, per model fingerprint, in a local SQLite file. Rows of another length are ignored."""

    def __init__(self, path, model, dim):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.model, self.dim = model, dim
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS emb2 (sha TEXT, model TEXT, dim INTEGER, vec BLOB, "
                        "PRIMARY KEY (sha, model))")

    def get(self, sha):
        row = self.db.execute("SELECT vec FROM emb2 WHERE sha=? AND model=? AND dim=?",
                              (sha, self.model, self.dim)).fetchone()
        return array("f", row[0]).tolist() if row and len(row[0]) == 4 * self.dim else None

    def put_many(self, items):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO emb2 VALUES (?,?,?,?)", (
                (sha, self.model, len(vec), array("f", vec).tobytes()) for sha, vec in items))

    def close(self):
        self.db.close()


def open_cache(path, model, dim):
    """The cache, or None (with a warning) when it can't be opened; search then just runs uncached."""
    try:
        return Cache(path.expanduser(), model, dim)
    except (OSError, sqlite3.Error) as error:
        print(f"search: embedding cache disabled: {error}", file=sys.stderr)
        return None


def dot(vec, query):
    return sum(a * b for a, b in zip(vec, query, strict=True))


def scores(root, compare, load, batch, cache=None, rank=lambda value: value):
    """Yield (-score, rel). With a cache, compare() returns embeddings and only unseen shas are loaded."""
    paths = (path for rel, path in inventory(root).items() if path.suffix.lower()[1:] in PHOTO_EXTS)
    state = {r["rel"]: r for r in rd(root, "state")} if cache else {}
    while chunk := list(islice(paths, batch)):
        found, todo = [], []
        for path in chunk:
            rel = nfc(path.relative_to(root).as_posix())
            try:
                sha = None
                if cache:  # reuse the drive's stat-keyed hash; read the file only on a miss
                    sha = cached_sha(state.get(rel), path.stat()) or digest(path)
                vec = cache.get(sha) if cache else None
                if vec is None:
                    todo.append((rel, sha, load(path)))
                else:
                    found.append((rel, rank(vec)))
            except DECODE_ERRORS as error:
                print(f"skip {path}: {error}", file=sys.stderr)
        if todo:
            vectors = compare([image for _, _, image in todo])
            if cache:
                cache.put_many((sha, vec) for (_, sha, _), vec in zip(todo, vectors, strict=True))
            for (rel, _, _), vec in zip(todo, vectors, strict=True):
                found.append((rel, rank(vec)))
        for rel, score in found:
            yield -score, rel


def arguments(parser):
    parser.add_argument("query")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True, help="Local CLIP checkpoint directory")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--batch", type=int, default=16)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE,
                        help="local embedding cache (never written under --root); default %(default)s")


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
            cache = open_cache(args.cache, fingerprint(model_path), len(query_vec))
            try:
                results = nsmallest(args.limit, scores(root, compare, lambda path: open_photo(path, Image), args.batch,
                                                       cache, lambda vec: dot(vec, query_vec)))
            finally:
                if cache:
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
