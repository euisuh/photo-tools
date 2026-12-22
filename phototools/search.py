"""Rank photos against a text query using a local CLIP checkpoint."""

import argparse
from heapq import nsmallest
from itertools import islice
import json
from pathlib import Path
import subprocess
import sys

from .config import PHOTO_EXTS, nfc
from .scene import feat, open_photo
from .sync import check_root, inventory


def scores(root, compare, load, batch):
    paths = (path for rel, path in inventory(root).items() if path.suffix.lower()[1:] in PHOTO_EXTS)
    while chunk := list(islice(paths, batch)):
        photos = []
        for path in chunk:
            try:
                image = load(path)
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                print(f"skip {path}: {error}", file=sys.stderr)
                continue
            photos.append((nfc(path.relative_to(root).as_posix()), image))
        if photos:
            similarities = compare([image for _, image in photos])
            for (rel, _), score in zip(photos, similarities, strict=True):
                yield -score, rel


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True, help="Local CLIP checkpoint directory")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--batch", type=int, default=16)
    args = parser.parse_args(argv)
    if not args.query.strip() or min(args.limit, args.batch) < 1:
        parser.error("query must be nonempty and limit and batch must be positive")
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
                return (features @ text.T).flatten().cpu().tolist()

            results = nsmallest(args.limit, scores(root, compare, lambda path: open_photo(path, Image), args.batch))
    except ImportError:
        parser.exit(1, "search: install the optional torch, Pillow and transformers packages\n")
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"search: {error}\n")
    for negative_score, path in results:
        print(json.dumps({"path": path, "score": -negative_score}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
