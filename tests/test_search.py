import contextlib
from heapq import nsmallest
import io
from pathlib import Path
import tempfile
import unittest

from phototools import search


class SemanticSearch(unittest.TestCase):
    def test_batches_rank_photos_skip_bad_files_and_ignore_protected_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "_index").mkdir()
            for path in ("a.jpg", "b.jpg", "c.jpg", "bad.jpg", "movie.mp4", "_index/private.jpg"):
                (root / path).touch()
            (root / "link.jpg").symlink_to(root / "a.jpg")
            batches = []

            def load(path):
                if path.name == "bad.jpg":
                    raise OSError("bad image")
                return {"a.jpg": 0.2, "b.jpg": 0.7, "c.jpg": 0.7}[path.name]

            def compare(images):
                batches.append(images)
                return images

            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                results = nsmallest(2, search.scores(root, compare, load, batch=2))
            self.assertEqual(results, [(-0.7, "b.jpg"), (-0.7, "c.jpg")])
            self.assertEqual(batches, [[0.2, 0.7], [0.7]])
            self.assertIn("bad.jpg", errors.getvalue())
