"""Volume discovery by VOLUME_ID, drive renames, photos.db rehome, state on the drives.
Temp dirs only: a fake volumes dir stands in for /Volumes."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from phototools import cli, ingest, regroup, sync, union

A, B, C = b"A" * 64, b"B" * 64, b"C" * 64


class Volumes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.vols = self.base / "Volumes"
        self.mount = {"master": "MASTER", "t7": "T7"}
        for name, mount in self.mount.items():
            self.drive(mount, name)
        self.home = self.base / "home"
        self.conf = self.config(self.home)

    def drive(self, mount, name, uuid=None):
        idx = self.vols / mount / "98_photo" / "_index"
        idx.mkdir(parents=True, exist_ok=True)
        (idx / "VOLUME_ID").write_text(f"name={name}\nuuid={uuid or name + '-uuid'}\ncreated=2026-12-07\n")
        return idx.parent

    def config(self, home, extra=""):
        home.mkdir(parents=True, exist_ok=True)
        conf = home / "config.toml"
        conf.write_text(f'[discovery]\nvolumes_dir = "{self.vols}"\n[paths]\nindex_db = "{home}/index/photos.db"\n' + '\n[approved_volumes]\nmaster = "master-uuid"\nt7 = "t7-uuid"\n' + extra)
        return conf

    def root(self, name):
        return self.vols / self.mount[name] / "98_photo"

    def rename(self, name, mount):
        os.rename(self.vols / self.mount[name], self.vols / mount)
        self.mount[name] = mount

    def put(self, name, rel, data):
        p = self.root(name) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def call(self, main, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(["--config", str(self.conf), *args]) if main is not ingest.main \
                    else main([*args, "--config", str(self.conf)])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue() + err.getvalue()

    def union(self, *extra):
        return self.call(sync.main, "--union", "--apply", "--timeout", "5", *extra)

    def test_same_mount_path_with_different_uuid_is_refused(self):
        root = self.root("master")
        self.put("master", "a.jpg", A)
        self.assertEqual(self.call(cli.main, "index")[0], 0)
        (root / "_index/VOLUME_ID").write_text("name=master\nuuid=replacement\n")
        code, output = self.call(cli.main, "index")
        self.assertEqual(code, 1)
        self.assertIn("mounted drive uuid is replacement", output)

    # B: renames
    def test_drive_renames_between_runs(self):
        self.put("t7", "2025/a.jpg", A)
        self.assertEqual(self.union()[0], 0)
        self.assertTrue((self.root("master") / "2025/a.jpg").exists())
        self.rename("t7", "T7 renamed")  # mount name changes; VOLUME_ID does not
        self.put("t7", "2025/b.jpg", B)
        code, out = self.union()
        self.assertEqual(code, 0, out)
        self.assertEqual((self.root("master") / "2025/b.jpg").read_bytes(), B)
        self.rename("master", "WD2")
        self.assertEqual(self.call(regroup.main, "status")[0], None)
        src = self.base / "card"
        src.mkdir()
        (src / "c.jpg").write_bytes(C)
        code, out = self.call(ingest.main, str(src), "--root", "master", "--no-exif", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("copied 1", out)
        self.rename("master", "WD3")  # photos.db now holds master rows under WD2's path
        code, out = self.call(ingest.main, str(src), "--root", "master", "--no-exif")
        self.assertEqual(code, 1)
        self.assertIn("rehome-root", out)  # refuses instead of re-ingesting under a new root
        self.assertEqual(self.call(cli.main, "rehome-root", "--apply")[0], 0)
        code, out = self.call(ingest.main, str(src), "--root", "master", "--no-exif")
        self.assertIn("would copy 0, skipped_dupe 1", out)
        code, out = self.union()
        self.assertEqual(code, 0, out)
        self.assertTrue(any(p.name.endswith("c.jpg") for p in (self.root("t7")).rglob("*.jpg")))

    # B: refusals
    def test_unknown_and_changed_identity_refused_before_copy(self):
        self.put("master", "private.jpg", A)
        foreign = self.drive("Foreign", "foreign")
        code, out = self.union()
        self.assertEqual(code, 1)
        self.assertIn("unapproved identity", out)
        self.assertFalse((foreign / "private.jpg").exists())
        self.drive("T7", "t7", uuid="replacement")
        code, out = self.union("--volumes", "master,t7")
        self.assertEqual(code, 1)
        self.assertIn("unapproved identity", out)
        self.assertFalse((self.root("t7") / "private.jpg").exists())

    def test_duplicate_name_refused(self):
        self.drive("Other", "t7", uuid="other-uuid")
        code, out = self.union()
        self.assertEqual(code, 1)
        self.assertIn("two mounted volumes claim name=t7", out)

    def test_duplicate_uuid_refused(self):
        self.drive("Clone", "euisuh", uuid="t7-uuid")
        code, out = self.union()
        self.assertEqual(code, 1)
        self.assertIn("share uuid=t7-uuid", out)

    def test_missing_or_unparseable_volume_id_refused(self):
        (self.vols / "Bare" / "98_photo").mkdir(parents=True)
        code, out = self.union()
        self.assertEqual((code, "VOLUME_ID is missing" in out), (1, True))
        idx = self.vols / "Bare" / "98_photo" / "_index"
        idx.mkdir()
        (idx / "VOLUME_ID").write_text("garbage\n")
        code, out = self.union()
        self.assertEqual((code, "unparseable" in out), (1, True))

    def test_hint_disagreeing_with_volume_id_refused(self):
        self.conf = self.config(self.home, f'[roots]\neuisuh = "{self.root("t7")}"\n')
        code, out = self.union()
        self.assertEqual(code, 1)
        self.assertIn("[roots] euisuh", out)
        self.assertIn("name=t7", out)

    # B: photos.db rehome
    def test_rehome_root_dry_run_then_apply(self):
        old = "/nonexistent-old-mount/MASTER/98_photo"  # never a real path
        db_path = self.home / "index/photos.db"
        db_path.parent.mkdir(parents=True)
        con = sqlite3.connect(db_path)  # legacy db: no volume table
        con.executescript("CREATE TABLE file(id INTEGER PRIMARY KEY, root TEXT, rel_nfc TEXT, size INT, mtime INT,"
                          " sha256 TEXT, taken_utc TEXT, tz TEXT, lat REAL, lon REAL, model TEXT, w INT, h INT,"
                          " kind TEXT, UNIQUE(root,rel_nfc));")
        con.executemany("INSERT INTO file(root,rel_nfc,size) VALUES(?,?,?)", [(old, f"{i}.jpg", 1) for i in range(3)])
        con.commit()
        con.close()
        code, out = self.call(cli.main, "index")
        self.assertEqual(code, 1)
        self.assertIn("--from OLD --to master", out)  # no hint, no uuid record: explicit mapping needed
        self.conf = self.config(self.home, f'[roots]\nmaster = "{old}"\n')  # the old config path is the hint
        code, out = self.call(cli.main, "index")
        self.assertEqual(code, 1)
        self.assertIn("rehome-root", out)
        code, out = self.call(cli.main, "rehome-root")
        self.assertIn(f"would rehome 3 rows of master: {old} -> {self.root('master')}", out)
        roots = lambda: {r[0] for r in sqlite3.connect(db_path).execute("SELECT root FROM file")}
        self.assertEqual(roots(), {old})  # dry run changed nothing
        self.assertEqual(self.call(cli.main, "rehome-root", "--apply")[0], 0)
        self.assertEqual(roots(), {str(self.root("master"))})
        self.assertEqual(self.call(cli.main, "index")[0], 0)
        self.rename("master", "WD9")  # now identified by the recorded uuid, no hint needed
        self.conf = self.config(self.home)
        self.assertIn("rehome-root", self.call(cli.main, "report")[1])
        self.assertEqual(self.call(cli.main, "rehome-root", "--apply")[0], 0)
        self.assertEqual(self.call(cli.main, "report")[0], 0)

    def test_rehome_explicit_from(self):
        db_path = self.home / "index/photos.db"
        db_path.parent.mkdir(parents=True)
        con = sqlite3.connect(db_path)
        con.executescript("CREATE TABLE file(id INTEGER PRIMARY KEY, root TEXT, rel_nfc TEXT, size INT, UNIQUE(root,rel_nfc));")
        con.execute("INSERT INTO file(root,rel_nfc,size) VALUES('/gone/98_photo','a.jpg',1)")
        con.commit()
        con.close()
        self.assertEqual(self.call(cli.main, "rehome-root", "--from", "/gone/98_photo", "--to", "master", "--apply")[0], 0)
        self.assertEqual(sqlite3.connect(db_path).execute("SELECT root FROM file").fetchone()[0], str(self.root("master")))

    # A: state on the drives
    def test_interrupted_first_run_continues_on_a_fresh_machine(self):
        for i in range(4):
            self.put("master", f"d/{i}.jpg", bytes([65 + i]) * 64)
        real_digest, n = union.digest, []

        def dies(path, tick=None):
            n.append(path)
            if len(n) == 3:
                raise KeyboardInterrupt  # power cut while hashing (dry run)
            return real_digest(path, tick)

        with patch.object(union, "digest", dies), self.assertRaises(KeyboardInterrupt):
            self.call(sync.main, "--union", "--timeout", "5")
        cache = (self.root("master") / "_index/union/cache.csv").read_text().splitlines()
        self.assertEqual(len(cache), 3)  # header + 2 hashes, saved on the drive
        real_copy, calls = shutil.copyfileobj, []

        def flaky(src, dst, *a, **k):
            calls.append(dst)
            if len(calls) == 2:
                dst.write(src.read()[:10])
                raise OSError("unplugged")
            return real_copy(src, dst, *a, **k)

        with patch("shutil.copyfileobj", flaky):
            code, out = self.union()
        self.assertEqual(code, 1, out)
        partial = self.root("t7") / "d/1.jpg"
        self.assertEqual(partial.stat().st_size, 10)
        # Another Mac: only the drives move over (rename keeps inodes, like replugging a drive).
        new_vols = self.base / "Volumes2"
        new_vols.mkdir()
        for mount in self.mount.values():
            os.rename(self.vols / mount, new_vols / mount)
        shutil.rmtree(self.home)
        self.vols = new_vols
        self.conf = self.config(self.base / "home2")
        with patch.object(union, "digest", wraps=union.digest) as d:
            code, out = self.union()
        self.assertEqual(code, 0, out)
        hashed = [c.args[0] for c in d.call_args_list]
        self.assertFalse([p for p in hashed if self.root("master") in p.parents])  # cache on drive reused
        self.assertEqual(len(list((self.root("t7") / "_index/quarantine").iterdir())), 1)
        for i in range(4):
            self.assertEqual((self.root("t7") / f"d/{i}.jpg").read_bytes(), bytes([65 + i]) * 64)
        plan = json.loads((self.root("t7") / "_index/union/plan.json").read_text())
        self.assertTrue(plan["complete"])
        self.assertTrue(list((self.root("master") / "_index/union/reports").glob("union_*.html")))


    # Codex review of 7b206b8
    def test_h3_hint_never_maps_rows_across_drive_uuids(self):
        old = "/nonexistent-old-mount/T7/98_photo"
        db_path = self.home / "index/photos.db"
        db_path.parent.mkdir(parents=True)
        con = sqlite3.connect(db_path)
        con.executescript("CREATE TABLE file(id INTEGER PRIMARY KEY, root TEXT, rel_nfc TEXT, size INT, UNIQUE(root,rel_nfc));"
                          "CREATE TABLE volume(root TEXT PRIMARY KEY, name TEXT, uuid TEXT);")
        con.execute("INSERT INTO file(root,rel_nfc,size) VALUES(?,?,?)", (old, "a.jpg", 1))
        con.execute("INSERT INTO volume VALUES(?,?,?)", (old, "euisuh", "e-uuid"))  # a drive not plugged now
        con.commit()
        con.close()
        self.conf = self.config(self.home, f'[roots]\nmaster = "{old}"\n')  # wrong hint: that path was euisuh
        for args in (("report",), ("rehome-root", "--apply"), ("rehome-root", "--from", old, "--to", "master", "--apply")):
            code, out = self.call(cli.main, *args)
            self.assertEqual(code, 1, args)
            self.assertIn("belong to drive uuid e-uuid", out)
        self.assertEqual(sqlite3.connect(db_path).execute("SELECT root FROM file").fetchone()[0], old)

    def test_l6_rehome_dry_run_never_creates_a_db(self):
        code, out = self.call(cli.main, "rehome-root")
        self.assertEqual(code, 0)
        self.assertFalse((self.home / "index/photos.db").exists())

    def test_l5_report_dir_resolving_into_a_volume_is_refused(self):
        self.put("t7", "a.jpg", A)
        (self.home / "reports").symlink_to(self.root("master") / "_index")
        before = sorted(self.vols.rglob("*"))
        code, out = self.call(sync.main, "--union", "--timeout", "5")
        self.assertEqual(code, 1)
        self.assertIn("inside volume", out)
        self.assertEqual(before, sorted(self.vols.rglob("*")))


if __name__ == "__main__":
    unittest.main()
