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

from . import config
from .config import PHOTO_EXTS, nfc
from .scene import DECODE_ERRORS, MAX_BATCH, feat, open_photo
from .regroup import rd
from .sync import cached_sha, check_root, digest, inventory


DEFAULT_CACHE = Path("~/.cache/photo-tools/embeddings.sqlite")


EDGE = 1 << 20


def fingerprint(model_path):
    """Identify a checkpoint by content, not folder name: config.json, preprocessor_config.json, and per weight
    file the name, size, mtime and the first and last 1 MiB (a safetensors header holds the tensor offsets)."""
    value = hashlib.sha256()
    for name in ("config.json", "preprocessor_config.json"):
        path = model_path / name
        value.update(path.read_bytes() if path.is_file() else b"\0missing")
        value.update(b"\0")
    for weight in sorted(model_path.glob("*.safetensors")) + sorted(model_path.glob("*.bin")):
        st = weight.stat()
        value.update(f"\0{weight.name}\0{st.st_size}\0{st.st_mtime_ns}\0".encode())
        with weight.open("rb") as stream:
            value.update(stream.read(EDGE))
            if st.st_size > EDGE:
                stream.seek(max(EDGE, st.st_size - EDGE))
                value.update(stream.read(EDGE))
    return value.hexdigest()


class Cache:
    """sha256 -> embedding, per model fingerprint, in a local SQLite file. Rows of another length are ignored.
    A second table remembers each photo's sha256 under its stat key, so a root without state.csv is read once."""

    def __init__(self, path, model, dim):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.model, self.dim = model, dim
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("CREATE TABLE IF NOT EXISTS shas (root TEXT, rel TEXT, size INTEGER, mtime_ns INTEGER, "
                        "ino INTEGER, ctime_ns INTEGER, sha TEXT, PRIMARY KEY (root, rel))")
        self.db.execute("CREATE TABLE IF NOT EXISTS emb2 (sha TEXT, model TEXT, dim INTEGER, vec BLOB, "
                        "PRIMARY KEY (sha, model))")

    def get(self, sha):
        row = self.db.execute("SELECT vec FROM emb2 WHERE sha=? AND model=? AND dim=?",
                              (sha, self.model, self.dim)).fetchone()
        return array("f", row[0]).tolist() if row and len(row[0]) == 4 * self.dim else None

    def sha(self, root, rel, st):
        """The sha256 stored for this photo, only if its stat key still matches `st`."""
        row = self.db.execute("SELECT size, mtime_ns, ino, ctime_ns, sha FROM shas WHERE root=? AND rel=?",
                              (str(root), rel)).fetchone()
        return cached_sha(dict(zip(("size", "mtime_ns", "ino", "ctime_ns", "sha256"), row)) if row else None, st)

    def put_shas(self, root, items):
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO shas VALUES (?,?,?,?,?,?,?)", (
                (str(root), rel, st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns, sha) for rel, st, sha in items))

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
        found, todo, hashed = [], [], []
        for path in chunk:
            rel = nfc(path.relative_to(root).as_posix())
            try:
                sha = None
                if cache:  # reuse a stat-keyed hash (state.csv, then the cache); read the file only on a miss
                    st = path.stat()
                    sha = cached_sha(state.get(rel), st) or cache.sha(root, rel, st)
                    if not sha:
                        sha = digest(path)
                        hashed.append((rel, st, sha))
                vec = cache.get(sha) if cache else None
                if vec is None:
                    todo.append((rel, sha, load(path)))
                else:
                    found.append((rel, rank(vec)))
            except DECODE_ERRORS as error:
                print(f"skip {path}: {error}", file=sys.stderr)
            except sqlite3.Error as error:  # a failed cache read must not drop the results so far
                print(f"search: embedding cache disabled: {error}", file=sys.stderr)
                cache = None
                try:
                    todo.append((rel, None, load(path)))
                except DECODE_ERRORS as error:
                    print(f"skip {path}: {error}", file=sys.stderr)
        vectors = []
        if todo:
            try:
                vectors = compare([image for _, _, image in todo])
            except RuntimeError:  # one odd image (CMYK, 16-bit, empty decode): retry singly, skip the bad ones
                kept = []
                for item in todo:
                    try:
                        vectors.extend(compare([item[2]]))
                        kept.append(item)
                    except RuntimeError as error:
                        print(f"skip {item[0]}: {error}", file=sys.stderr)
                todo = kept
        if cache:
            try:
                cache.put_shas(root, hashed)
                cache.put_many((sha, vec) for (_, sha, _), vec in zip(todo, vectors, strict=True))
            except sqlite3.Error as error:  # keep the finished results; just stop caching
                print(f"search: embedding cache disabled: {error}", file=sys.stderr)
                cache = None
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
        cache_path = config.safe_output(args.cache, [root])
        if cache_path.is_relative_to(root.resolve()) or any(p.casefold() == "_index" for p in cache_path.parts):
            raise ValueError(f"--cache must be outside the photo root: {cache_path}")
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
            cache = open_cache(cache_path, fingerprint(model_path), len(query_vec))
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
