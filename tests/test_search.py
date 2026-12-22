import contextlib
import sqlite3
import subprocess
from heapq import nsmallest
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from phototools import db, scene, search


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


class SceneClassification(unittest.TestCase):
    def test_root_path_and_content_bound_checkpoints(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.closing(sqlite3.connect(":memory:")) as con:
            root = Path(directory).resolve()
            con.executescript(db.SCHEMA)
            path = root / "a.jpg"
            path.write_text("first")
            con.executemany("INSERT INTO file (id, root, rel_nfc, kind) VALUES(?,?,?,'photo')",
                            [(1, str(root), "a.jpg"), (2, str(root / "other"), "a.jpg"),
                             (3, str(root), "../a.jpg")])
            con.commit()
            seen = []

            def load(path):
                data = path.read_text()
                seen.append(data)
                if data == "first":
                    raise OSError("decode error")
                return data

            def predict(photos):
                return [[(f"scene:{content}", "high")] for content in photos]

            self.assertEqual(scene.classify(con, root, load, predict, 2), (0, 2))
            self.assertEqual(con.execute("SELECT * FROM scene_checkpoint").fetchall(), [])
            path.write_text("fixed")
            self.assertEqual(scene.classify(con, root, load, predict, 2), (1, 1))
            self.assertEqual(scene.classify(con, root, load, predict, 2), (0, 1))
            path.write_text("other")
            self.assertEqual(scene.classify(con, root, load, predict, 2), (1, 1))
            self.assertEqual(seen, ["first", "fixed", "other"])
            self.assertEqual(con.execute("SELECT file_id, tag FROM tag").fetchall(), [(1, "scene:other")])

    def test_png_resize_and_decoder_pixel_limits(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "large.png"
            with Image.new("RGBA", (1000, 500)) as photo:
                photo.save(path)
            with scene.open_photo(path, Image) as photo:
                self.assertEqual((photo.mode, photo.size), ("RGB", (448, 224)))
            with patch.object(Image, "MAX_IMAGE_PIXELS", 100), self.assertRaises(ValueError):
                scene.open_photo(path, Image)
            with patch("phototools.scene.MAX_PIXELS", 100), self.assertRaisesRegex(ValueError, "exceeds"):
                scene.open_photo(path, Image)

    def test_heic_timeout_is_skipped(self):
        import subprocess
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            root = Path(directory).resolve()
            (root / "a.heic").touch()
            image = SimpleNamespace(DecompressionBombError=ValueError, DecompressionBombWarning=Warning)
            with patch("phototools.scene.subprocess.run", side_effect=subprocess.TimeoutExpired("sips", 15)) as run:
                self.assertEqual(list(search.scores(root, self.fail, lambda path: scene.open_photo(path, image), 1)), [])
                self.assertEqual(run.call_args.kwargs["timeout"], 15)
