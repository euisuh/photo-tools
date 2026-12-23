import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import unicodedata

from phototools import config, db, exif, geo, group, hashing, orient_fix, regroup, rules
from phototools.cli import main, report

HERE = Path(__file__).resolve().parents[1]
FIXTURES = HERE / "fixtures"


class PhotoToolsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.root = self.base / "photos"
        self.root.mkdir()
        self.cities = geo.load_cities(FIXTURES / "geonames.txt")
        self.places = rules.load_places(HERE / "places.csv")

    def file(self, rel, content=b"tiny fixture"):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def connection(self):
        connection = db.connect(self.base / "_index" / "photos.db", [self.root])
        self.addCleanup(connection.close)
        return connection

    def test_rules_spec_examples(self):
        raws = json.loads((FIXTURES / "exif.json").read_text())
        records = [exif.normalize(raw, self.root) for raw in raws]
        record = dict(records[0], cities=self.cities)
        tags = rules.tags_for(record, rules.folder_hints(record["rel"], self.places), [])
        self.assertIn(("country:qatar", "high", "gps"), tags)
        self.assertIn(("place:doha", "high", "gps"), tags)
        self.assertIn(("device:iphone-15-pro", "high", "rule"), tags)
        self.assertIn(("kind:photo", "high", "rule"), tags)
        self.assertNotIn("status:needs-review", [t[0] for t in tags])
        tags = rules.tags_for(records[1], {}, [])
        self.assertIn(("kind:screenshot", "high", "rule"), tags)
        self.assertIn("status:needs-review", [t[0] for t in tags])
        self.assertFalse(any(t[0].startswith("country:") for t in tags))

    def test_folder_conflicts_and_tokens(self):
        hints = rules.folder_hints("2025/카타르 도하/a.jpg", self.places)
        self.assertEqual(hints, {"country": "qatar", "place": "doha"})
        self.assertEqual(rules.folder_hints("2025/서울역/a.jpg", self.places), {"country": "korea", "place": "seoul"})  # Hangul tokens match as substrings (compound folder names)
        tags = rules.tags_for({"rel": "a.jpg"}, hints, [])
        self.assertIn(("country:qatar", "medium", "folder"), tags)
        tags = rules.tags_for({"rel": "a.jpg", "lat": 25.28, "lon": 51.52, "cities": self.cities}, {"country": "korea"}, [])
        self.assertIn("status:needs-review", [t[0] for t in tags])

    def test_kind_origin_status(self):
        cases = [("Pa Trip/a.arw", "origin:pa"), ("Trip Pa/a.mov", "origin:pa"),
                 ("Trip Pa End/a.jpg", "origin:pa"), ("a/KakaoTalk_1.jpg", "origin:kakaotalk"),
                 ("a/WhatsApp1.jpg", "origin:whatsapp"), ("a/SNOW_1.jpg", "origin:snow"),
                 ("a/beauty_1.jpg", "origin:snow"), ("a/merge_1.jpg", "origin:merge-export"),
                 ("QUARANTINE_PA_DUPES/a.jpg", "status:quarantine-dupe"),
                 ("_Non-media/a.jpg", "status:non-media"), ("_Unsorted/a.jpg", "status:unsorted"),
                 ("0000/a.jpg", "status:no-date"), ("a/스크린샷1.jpg", "kind:screenshot"),
                 ("a/WIN_1.jpg", "kind:screenshot"), ("MyScreenshots/a.jpg", "kind:screenshot"),
                 ("a/a.mov", "kind:video"), ("a/a.dng", "kind:raw")]
        for rel, expected in cases:
            with self.subTest(rel=rel):
                self.assertIn(expected, [t[0] for t in rules.tags_for({"rel": rel}, {}, [])])
        self.assertIn(("kind:screenshot", "medium", "rule"), rules.tags_for({"rel": "a.png"}, {}, []))
        self.assertNotIn("origin:pa", [t[0] for t in rules.tags_for({"rel": "Paris/a.jpg"}, {}, [])])

    def test_neighbour_same_folder_time_and_gps_only(self):
        record = {"rel": "folder/a.jpg", "taken_utc": "2025-01-01T12:00:00+00:00"}
        neighbour = {"rel": "folder/b.jpg", "taken_utc": "2025-01-01T09:00:00+00:00",
                     "tags": [("country:qatar", "high", "gps"), ("place:doha", "high", "gps")]}
        self.assertIn(("country:qatar", "medium", "nbr"), rules.tags_for(record, {}, [neighbour]))
        for change in ({"rel": "elsewhere/b.jpg"}, {"taken_utc": "2025-01-01T08:59:59+00:00"},
                       {"tags": [("country:qatar", "medium", "folder")]}):
            tags = rules.tags_for(record, {}, [dict(neighbour, **change)])
            self.assertIn("status:needs-review", [t[0] for t in tags])

    def test_neighbour_index_preserves_ties_and_timezone_boundaries(self):
        def record(path, taken, place):
            return {"rel": path, "taken_utc": taken, "tags": [("place:" + place, "high", "gps")]}

        index = rules.GPSNeighbours([
            record("folder/z.jpg", "2025-01-01T10:00:00Z", "loses-time-tie"),
            record("folder/b.jpg", "2025-01-01T12:00:00+02:00", "loses-offset-tie"),
            record("folder/a.jpg", "2025-01-01T12:00:00Z", "wins"),
            record("folder/naive.jpg", "2025-01-01T11:00:00", "naive"),
            record("other/a.jpg", "2025-01-01T11:00:00Z", "other-folder"),
        ])
        target = {"rel": "folder/query.jpg", "taken_utc": "2025-01-01T11:00:00Z"}
        self.assertIn(("place:wins", "medium", "nbr"), rules.tags_for(target, {}, index))
        target["taken_utc"] = "2025-01-01T12:00:00+02:00"
        self.assertIn(("place:loses-offset-tie", "medium", "nbr"), rules.tags_for(target, {}, index))
        target["taken_utc"] = "2025-01-01T11:00:00"
        self.assertIn(("place:naive", "medium", "nbr"), rules.tags_for(target, {}, index))

    def test_geo_nearest_and_global_edges(self):
        self.assertEqual(len((FIXTURES / "geonames.txt").read_text().splitlines()), 30)
        city, cc, km = self.cities.nearest(25.28, 51.52)
        self.assertEqual((city, cc), ("doha", "qa"))
        self.assertLess(km, 2)
        points = [(89.9, 179.9), (-89.9, -179.9), (0, 180), (25.9, 51.9), (0, 0)]
        all_cities = [c for bucket in self.cities.grid.values() for c in bucket]
        for lat, lon in points:
            expected = min(all_cities, key=lambda c: geo.haversine(lat, lon, c.lat, c.lon))
            self.assertEqual(self.cities.nearest(lat, lon)[0], config.slug(expected.name))
        self.assertLess(geo.haversine(0, 179.9, 0, -179.9), 23)
        self.assertEqual(geo.country_slug("KR"), "korea")
        self.assertEqual(geo.country_slug("ZZ"), "zz")
        with self.assertRaises(ValueError):
            self.cities.nearest(91, 0)
        with self.assertRaises(ValueError):
            geo.Cities([]).nearest(0, 0)

    def test_cluster_gap_distance_and_missing_gps(self):
        def record(hours, lat=None, lon=None):
            return {"taken_utc": (datetime(2025, 4, 1, tzinfo=timezone.utc) + timedelta(hours=hours)).isoformat(), "lat": lat, "lon": lon}
        a, b, c, d = record(0, 25.28, 51.52), record(8), record(9, 37.56, 126.97), record(18)
        self.assertEqual(group.cluster([d, c, b, a], 8, 50), [[a, b], [c], [d]])
        self.assertEqual(len(group.cluster([a, record(8, 25.28, 51.52)], 8, 50)), 1)
        self.assertEqual(group.cluster([], 8, 50), [])

    def test_dump_and_event_names(self):
        batch = [{"taken_utc": "2024-04-01T00:00:00+00:00", "tags": []}]
        self.assertEqual(group.propose(batch, 15), {"name": "2024-Q2 Dump", "dump": True})
        batch[0]["tags"] = [("origin:pa", "high", "rule")]
        self.assertEqual(group.propose(batch, 15)["name"], "2024-Q2 Pa Dump")
        self.assertEqual(group.propose(batch + [{**batch[0], "tags": []}], 15)["name"], "2024-Q2 Dump")
        batch[0]["tags"].append(("place:doha", "high", "gps"))
        self.assertEqual(group.propose(batch, 1), {"name": "2024-04-01 doha ?", "dump": False})

    def test_invalid_curated_filename_keeps_valid_exif_time(self):
        raw = {"SourceFile": str(self.root / "20240230_120000__a.jpg"),
               "DateTimeOriginal": "2024:02:28 10:00:00", "OffsetTimeOriginal": "+09:00"}
        self.assertEqual(exif.normalize(raw, self.root)["taken_utc"], "2024-02-28T01:00:00+00:00")

    def test_exif_dump_resume(self):
        paths = [self.file("a.jpg"), self.file("b.heic")]
        self.file("skip.h265")
        self.file("ignore.sparsebundle/inside.jpg")
        out = self.root / "_index" / "exif.jsonl"
        calls = []
        def fake_run(command, **kwargs):
            calls.append(command)
            self.assertNotIn("shell", kwargs)
            self.assertTrue(all(option in command for option in ("-fast2", "-n", "-json", "-r", "-ext", "-@")))
            args = Path(command[-1]).read_text().splitlines()
            return type("Result", (), {"stdout": json.dumps([{"SourceFile": p} for p in args])})()
        with patch("phototools.exif.subprocess.run", side_effect=fake_run):
            self.assertEqual(exif.dump(self.root, out, batch=1), 2)
            self.assertEqual(exif.dump(self.root, out, batch=1), 0)
            self.assertEqual(len(calls), 2)
            paths.append(self.file("c.png"))
            self.assertEqual(exif.dump(self.root, out), 1)
        self.assertEqual(len(out.read_text().splitlines()), 3)

    def test_exif_dump_refuses_linked_outputs_before_reading(self):
        self.file("a.jpg")
        output = self.root / "_index"
        output.mkdir()
        outside = self.base / "outside"
        outside.mkdir()
        existing = outside / "log.jsonl"
        existing.write_text("unchanged")
        for name, target in (("linked.jsonl", existing), ("dangling.jsonl", outside / "new.jsonl"),
                             ("folder", outside)):
            (output / name).symlink_to(target)
        with patch.object(exif, "read_batch") as read:
            for rel in ("linked.jsonl", "dangling.jsonl", "folder/new.jsonl"):
                with self.subTest(rel=rel), self.assertRaisesRegex(ValueError, "Symlinked EXIF output"):
                    exif.dump(self.root, output / rel)
            read.assert_not_called()
        self.assertEqual(existing.read_text(), "unchanged")
        self.assertFalse((outside / "new.jsonl").exists())

    def test_nfc_hash_resume_and_changed_file(self):
        rel = unicodedata.normalize("NFD", "여행/도하.jpg")
        path = self.file(rel, b"hello")
        connection = self.connection()
        self.assertEqual(db.index(connection, self.root), 1)
        row = connection.execute("SELECT * FROM file").fetchone()
        self.assertEqual(row["rel_nfc"], "여행/도하.jpg")
        self.assertEqual(hashing.fill(connection, self.root), 1)
        self.assertEqual(connection.execute("SELECT sha256 FROM file").fetchone()[0], hashlib.sha256(b"hello").hexdigest())
        with patch("phototools.hashing.source_path", side_effect=AssertionError("Unexpected source read")):
            self.assertEqual(hashing.fill(connection, self.root), 0)
        db.index(connection, self.root)
        self.assertEqual(connection.execute("SELECT count(*) FROM file").fetchone()[0], 1)
        path.write_bytes(b"changed content")
        db.index(connection, self.root)
        self.assertIsNone(connection.execute("SELECT sha256 FROM file").fetchone()[0])

    def test_hash_stops_first_oserror_preserves_progress(self):
        self.file("a.jpg")
        self.file("b.jpg")
        self.file("c.jpg")
        connection = self.connection()
        db.index(connection, self.root)
        original = config.source_path
        calls = []
        def missing(root, rel, cache=None):
            calls.append(rel)
            if rel == "b.jpg":
                raise OSError("fixture failure")
            return original(root, rel, cache)
        with patch("phototools.hashing.source_path", side_effect=missing):
            with self.assertRaisesRegex(OSError, "fixture failure"):
                hashing.fill(connection, self.root)
        self.assertEqual(calls, ["a.jpg", "b.jpg"])
        self.assertEqual(connection.execute("SELECT count(*) FROM file WHERE sha256 IS NOT NULL").fetchone()[0], 1)

    def test_mtime_exfat_and_schema(self):
        self.file("a.jpg")
        connection = self.connection()
        db.index(connection, self.root)
        connection.execute("UPDATE file SET sha256='known',mtime=mtime-2")
        connection.commit()
        db.index(connection, self.root, mtime_tolerance=2)
        self.assertEqual(connection.execute("SELECT sha256 FROM file").fetchone()[0], "known")
        with self.assertRaises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO tag VALUES(1,'country:qatar','invalid','gps')")
        self.assertEqual({r[1] for r in connection.execute("PRAGMA table_info(event)")}, {"folder_rel", "start_utc", "end_utc", "country", "place", "title", "n"})

    def test_write_boundaries_and_media_unchanged(self):
        media = self.file("a.jpg", b"unchanged")
        protected = self.file("archive.sparsebundle/a.jpg", b"protected")
        h265 = self.file("a.h265", b"protected")
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (media, protected, h265)}
        for target in (media, self.root / "report.html", self.root / "data.db"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                config.safe_output(target, [self.root])
        with self.assertRaises(ValueError):
            db.connect(self.root / "data.db", [self.root])
        with self.assertRaises(ValueError):
            exif.dump(self.root, self.root / "exif.jsonl")
        connection = db.connect(self.root / "_index" / "photos.db", [self.root])
        self.addCleanup(connection.close)
        db.index(connection, self.root)
        hashing.fill(connection, self.root)
        db.save_tags(connection, 1, [("status:needs-review", "high", "rule")])
        connection.commit()
        with self.assertRaises(ValueError):
            report(connection, self.root / "report.html", [self.root])
        report(connection, self.root / "_index" / "report.html", [self.root])
        self.assertEqual(list(config.media_files(self.root)), [media])
        for path, expected in before.items():
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), expected)
        with self.assertRaises(ValueError):
            config.source_path(self.root, "../outside.jpg")

    def test_output_rejects_quarantine_and_symlink_aliases(self):
        original = self.file("_index/quarantine/a.jpg", b"preserved")
        alias = self.root.parent / "report.html"
        alias.symlink_to(original)
        for target in (original, alias):
            with self.subTest(target=target), self.assertRaises(ValueError):
                config.safe_output(target, [self.root])
        self.assertEqual(original.read_bytes(), b"preserved")

    def test_media_files_skips_appledouble_and_special_files(self):
        allowed = self.file("album/a.jpg", b"photo")
        self.file("album/._a.jpg", b"sidecar")
        self.file("album/._metadata/hidden.jpg", b"sidecar")
        self.file("private.h265/hidden.jpg", b"protected")
        os.mkfifo(self.root / "album" / "pipe.jpg")
        self.assertEqual(list(config.media_files(self.root)), [allowed])

    def test_cli_all_commands_local_only(self):
        raw = json.loads((FIXTURES / "exif.json").read_text())
        for item in raw:
            self.file(item["SourceFile"])
        metadata = self.base / "exif.jsonl"
        metadata.write_text("".join(json.dumps(item) + "\n" for item in raw))
        cfg = self.base / "config.toml"
        cfg.write_text(f'[roots]\nmaster = "{self.root.as_posix()}"\n' + (HERE / "config.toml").read_text()
                       .replace('index/photos.db', (self.base / '_index/photos.db').as_posix())
                       .replace('places.csv"', (HERE / 'places.csv').as_posix() + '"')
                       .replace('data/cities15000.txt', (FIXTURES / 'geonames.txt').as_posix()))
        (self.root / "_index").mkdir(exist_ok=True)
        (self.root / "_index/VOLUME_ID").write_text("name=master\nuuid=m-uuid\n")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            for command in (["index", "--jsonl", str(metadata)], ["tag"], ["hash"], ["hash"], ["group"], ["report"]):
                self.assertEqual(main(["--config", str(cfg), *command]), 0)
        self.assertIn("\n0\n", output.getvalue())
        self.assertIn("suggested country", (self.base / "_index/review.html").read_text())
        connection = sqlite3.connect(self.base / "_index/photos.db")
        self.addCleanup(connection.close)
        self.assertEqual(connection.execute("SELECT count(*) FROM tag WHERE tag='country:qatar' AND src='gps'").fetchone()[0], 1)

    def test_html_reports_refuse_hardlinked_media(self):
        media = self.root / "a.jpg"
        media.write_bytes(b"original photo")
        index = self.base / "index" / "photos.db"
        cfg = {"roots": {"master": self.root}, "paths": {"index_db": index}}
        connection = db.connect(index)
        self.addCleanup(connection.close)
        report_dir = self.base / "reports"
        report_dir.mkdir()
        out = report_dir / "regroup_plan.html"
        os.link(media, out)
        orient_dir = self.base / "orientation"
        orient_dir.mkdir()
        with patch.object(regroup, "clusters", return_value=[]):
            for write in (lambda: report(connection, out, [self.root]),
                          lambda: orient_fix.review(cfg, orient_dir, out),
                          lambda: regroup.plan(cfg)):
                with self.subTest(write=write), self.assertRaisesRegex(OSError, "single-link"):
                    write()
                self.assertEqual(media.read_bytes(), b"original photo")

    def test_modules_write_only_temp_artifacts(self):
        active = [False]
        writes = []
        from phototools import metadata
        real_open = os.open
        directories, opening = {}, []

        def track_open(path, flags, *args, dir_fd=None):
            full_path = directories[dir_fd] / path if dir_fd is not None else Path(path)
            opening.append(full_path)
            try:
                fd = real_open(path, flags, *args, dir_fd=dir_fd)
            finally:
                opening.pop()
            if flags & os.O_DIRECTORY:
                directories[fd] = full_path
            return fd

        def audit(event, args):
            if not active[0]:
                return
            if event == "open":
                path, mode, flags = args
                if opening:
                    path = opening[-1]
                writing = any(c in (mode or "") for c in "wax+") or flags & (1 | 2 | 64 | 512 | 1024)
                if not writing or isinstance(path, int):
                    return
            elif event in ("os.mkdir", "sqlite3.connect"):
                path = args[0]
            else:
                return
            path = Path(path).resolve()
            if not path.is_relative_to(self.base) and not path.is_relative_to(Path(tempfile.gettempdir()).resolve()):
                raise AssertionError(f"Write escaped temp directory: {path}")
            if path.is_relative_to(self.root) and not path.is_relative_to(self.root / "_index"):
                raise AssertionError(f"Write touched media tree: {path}")
            writes.append(path)
        sys.addaudithook(audit)
        self.file("a.jpg")
        active[0] = True
        try:
            connection = db.connect(self.root / "_index/photos.db", [self.root])
            try:
                db.index(connection, self.root)
                hashing.fill(connection, self.root)
                record = {"rel": "a.jpg", "lat": 25.28, "lon": 51.52, "cities": self.cities}
                db.save_tags(connection, 1, rules.tags_for(record, {}, []))
                connection.commit()
                with patch.object(metadata.os, "open", track_open):
                    report(connection, self.root / "_index/review.html", [self.root])
                    with patch("phototools.exif.subprocess.run", return_value=type("Result", (), {"stdout": json.dumps([{"SourceFile": str(self.root / 'a.jpg')}])})()):
                        exif.dump(self.root, self.root / "_index/exif.jsonl")
                group.propose([{"taken_utc": "2025-01-01T00:00:00Z"}], 15)
            finally:
                connection.close()
        finally:
            active[0] = False
        self.assertTrue(writes)


if __name__ == "__main__":
    unittest.main()
