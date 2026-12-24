import contextlib
import sqlite3
import subprocess
from heapq import nsmallest
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from phototools import db, regroup, scene, search, union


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

        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()):
            root = Path(directory).resolve()
            (root / "a.heic").touch()
            image = SimpleNamespace(DecompressionBombError=ValueError, DecompressionBombWarning=Warning)
            with patch("phototools.scene.subprocess.run", side_effect=subprocess.TimeoutExpired("sips", 15)) as run:
                self.assertEqual(list(search.scores(root, self.fail, lambda path: scene.open_photo(path, image), 1)), [])
                self.assertEqual(run.call_args.kwargs["timeout"], 15)


class EmbeddingCache(unittest.TestCase):
    def test_second_run_loads_nothing_and_new_photo_loads_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "a.jpg").write_text("a")
            (root / "b.jpg").write_text("b")
            loads = []

            def load(path):
                loads.append(path.name)
                return path.read_text()

            def compare(images):
                return [[1.0, 0.0] if image == "a" else [0.0, 1.0] for image in images]

            def run(cache):
                return sorted(search.scores(root, compare, load, 4, cache, lambda vec: vec[0]))

            cache = search.Cache(root.parent / (root.name + ".sqlite"), "m", 2)
            first = run(cache)
            self.assertEqual(sorted(loads), ["a.jpg", "b.jpg"])
            loads.clear()
            self.assertEqual(run(cache), first)
            self.assertEqual(loads, [])
            self.assertEqual(first[0], (-1.0, "a.jpg"))
            (root / "c.jpg").write_text("c")
            run(cache)
            self.assertEqual(loads, ["c.jpg"])
            cache.close()


class CacheSafety(unittest.TestCase):
    def test_state_row_hash_skips_reading_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "a.jpg"
            path.write_text("a")
            st = path.stat()
            (root / "_index").mkdir()
            regroup.wr(root, "state", [union.state_row("a.jpg", "f" * 64, st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)])
            cache = search.Cache(root.parent / (root.name + ".sqlite"), "m", 2)
            with patch.object(search, "digest", side_effect=AssertionError("read the file")):
                self.assertEqual(list(search.scores(root, lambda images: [[1.0, 0.0]] * len(images),
                                                    lambda p: p.name, 4, cache, lambda v: v[0])), [(-1.0, "a.jpg")])
            self.assertIsNotNone(cache.get("f" * 64))
            cache.close()

    def test_vector_length_mismatch_is_reembedded_or_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "c.sqlite"
            old = search.Cache(path, "m", 2)
            old.put_many([("s", [1.0, 0.0])])
            old.close()
            new = search.Cache(path, "m", 3)
            self.assertIsNone(new.get("s"))
            new.close()
        with self.assertRaises(ValueError):
            search.dot([1.0, 0.0], [1.0, 0.0, 0.0])

    def test_fingerprint_tracks_checkpoint_content_not_name(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = Path(directory) / "x" / "clip", Path(directory) / "y" / "clip"
            for folder, config in ((a, "{}"), (b, '{"d":1}')):
                folder.mkdir(parents=True)
                (folder / "config.json").write_text(config)
            self.assertNotEqual(search.fingerprint(a), search.fingerprint(b))

    def test_unwritable_cache_location_runs_uncached(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            locked = Path(directory) / "ro"
            locked.mkdir(mode=0o555)
            try:
                if os.access(locked, os.W_OK):
                    self.skipTest("directory is writable (running as root)")
                self.assertIsNone(search.open_cache(locked / "sub" / "c.sqlite", "m", 2))
            finally:
                locked.chmod(0o755)
            self.assertIn("cache disabled", errors.getvalue())

    def test_fingerprint_differs_for_same_size_different_weights_and_preprocessor(self):
        with tempfile.TemporaryDirectory() as directory:
            a, b = Path(directory) / "a", Path(directory) / "b"
            for folder, weights in ((a, b"x" * 100), (b, b"x" * 50 + b"y" + b"x" * 49)):
                folder.mkdir()
                (folder / "config.json").write_text("{}")
                (folder / "model.safetensors").write_bytes(weights)
            self.assertEqual(search.fingerprint(a), search.fingerprint(a))
            self.assertNotEqual(search.fingerprint(a), search.fingerprint(b))
            before = search.fingerprint(a)
            (a / "preprocessor_config.json").write_text('{"crop_size": 1}')
            self.assertNotEqual(search.fingerprint(a), before)

    def test_big_weight_edges_change_fingerprint(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / "config.json").write_text("{}")
            weights = folder / "m.safetensors"
            weights.write_bytes(b"a" * (3 << 20))
            before = search.fingerprint(folder)
            with weights.open("r+b") as stream:
                stream.seek((3 << 20) - 5)
                stream.write(b"b")
            os.utime(weights, ns=(1, 1))
            self.assertNotEqual(search.fingerprint(folder), before)

    def test_no_state_csv_hashes_each_photo_once(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "photos"
            root.mkdir()
            (root / "a.jpg").write_text("a")
            cache = search.Cache(Path(directory) / "c.sqlite", "m", 2)
            real, calls = search.digest, []

            def counted(path, *args):
                calls.append(path.name)
                return real(path, *args)

            def run():
                return list(search.scores(root, lambda images: [[1.0, 0.0]] * len(images), lambda p: p.name, 4,
                                          cache, lambda vec: vec[0]))

            with patch.object(search, "digest", counted):
                run()
                self.assertEqual(calls, ["a.jpg"])
                run()
                self.assertEqual(calls, ["a.jpg"])
                (root / "a.jpg").write_text("changed!")
                run()
                self.assertEqual(calls, ["a.jpg", "a.jpg"])
            cache.close()

    def test_cache_write_error_keeps_results(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            root = Path(directory).resolve() / "photos"
            root.mkdir()
            (root / "a.jpg").write_text("a")
            cache = search.Cache(Path(directory) / "c.sqlite", "m", 2)
            with patch.object(search.Cache, "put_many", side_effect=sqlite3.OperationalError("disk full")):
                results = list(search.scores(root, lambda images: [[1.0, 0.0]] * len(images), lambda p: p.name, 4,
                                             cache, lambda vec: vec[0]))
            self.assertEqual(results, [(-1.0, "a.jpg")])
            self.assertIn("cache disabled", errors.getvalue())
            cache.close()

    def test_cache_read_error_keeps_results(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            root = Path(directory).resolve() / "photos"
            root.mkdir()
            (root / "a.jpg").write_text("a")
            cache = search.Cache(Path(directory) / "c.sqlite", "m", 2)
            with patch.object(search.Cache, "get", side_effect=sqlite3.OperationalError("locked")):
                results = list(search.scores(root, lambda images: [[1.0, 0.0]] * len(images), lambda p: p.name, 4,
                                             cache, lambda vec: vec[0]))
            self.assertEqual(results, [(-1.0, "a.jpg")])
            self.assertIn("cache disabled", errors.getvalue())
            cache.close()

    def test_one_bad_image_does_not_fail_the_batch(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stderr(io.StringIO()) as errors:
            root = Path(directory).resolve() / "photos"
            root.mkdir()
            for name in ("a.jpg", "b.jpg"):
                (root / name).write_text(name)

            def compare(images):
                if "b.jpg" in images:
                    raise RuntimeError("cmyk")
                return [0.5] * len(images)
            results = list(search.scores(root, compare, lambda p: p.name, 4))
            self.assertEqual(results, [(-0.5, "a.jpg")])
            self.assertIn("b.jpg", errors.getvalue())

    def test_cache_path_under_root_is_rejected_and_nothing_created(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "photos"
            root.mkdir()
            model = Path(directory) / "model"
            model.mkdir()
            for cache in (root / "sub" / "x.sqlite", root / "_index" / "x.sqlite"):
                with contextlib.redirect_stderr(io.StringIO()) as errors, self.assertRaises(SystemExit) as status:
                    search.main(["q", "--root", str(root), "--model", str(model), "--cache", str(cache)])
                self.assertEqual(status.exception.code, 1)
                self.assertIn("search:", errors.getvalue())
                self.assertEqual(list(root.iterdir()), [])
