import os, sqlite3, tempfile, unittest
from pathlib import Path
from phototools import db, regroup


def make(tmp):
    cfg = {"roots": {"master": Path(tmp, "m"), "euisuh": Path(tmp, "e")},
           "paths": {"index_db": Path(tmp, "x", "i", "photos.db")},
           "grouping": {"gap_hours": 12, "distance_km": 50, "min_cluster_files": 3, "max_span_days": 7}}
    cfg["approved_volumes"] = {name: f"test-{name}" for name in cfg["roots"]}
    for name, root in cfg["roots"].items():
        (root / "_index").mkdir(parents=True)
        (root / "_index/VOLUME_ID").write_text(f"name={name}\nuuid=test-{name}\n")
    cfg["paths"]["index_db"].parent.mkdir(parents=True)
    return cfg


def put(root, rel, data):
    p = Path(root, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


class Regroup(unittest.TestCase):
    def test_apply_disambiguates_basenames_and_skips_titled_ancestors(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = make(Path(folder).resolve())
            cfg["grouping"]["min_cluster_files"] = 2
            master = cfg["roots"]["master"]
            paths = {
                "2024/2024-Q4 Dump/IMG_0001.HEIC": b"first",
                "2025/2025-Q1 Dump/IMG_0001.HEIC": b"second",
                "2025/2025-Q1 Dump/2025-01-01 Family/IMG_0002.HEIC": b"album",
                "2025/2025-01-01 Holiday/2025-Q1 Dump/IMG_0003.HEIC": b"nested",
            }
            connection = db.connect(cfg["paths"]["index_db"])
            self.addCleanup(connection.close)
            with connection:
                for i, (rel, data) in enumerate(paths.items()):
                    put(master, rel, data)
                    connection.execute("INSERT INTO file(root,rel_nfc,sha256,taken_local) VALUES(?,?,?,?)",
                                       (str(master), rel, regroup.digest(master / rel), f"2025-01-01T00:0{i}:00"))
            regroup.init_state(cfg)
            self.assertEqual(regroup.plan(cfg, True), 0)
            group, = regroup.rd(master, "groups")
            self.assertEqual(group["n"], "2")
            dest = master / group["folder"]
            self.assertEqual({p.name: p.read_bytes() for p in dest.iterdir()},
                             {"IMG_0001.HEIC": b"first", "IMG_0001_2.HEIC": b"second"})
            self.assertEqual(len(regroup.rd(master, "ledger")), 2)
            for rel in list(paths)[2:]:
                self.assertEqual((master / rel).read_bytes(), paths[rel])

    def test_move_reconciles_stale_db_destination_and_tags(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = make(Path(folder).resolve())
            master = cfg["roots"]["master"]
            put(master, "old.jpg", b"photo")
            connection = db.connect(cfg["paths"]["index_db"])
            self.addCleanup(connection.close)
            with connection:
                connection.executemany("INSERT INTO file(id,root,rel_nfc) VALUES (?,?,?)",
                                       [(1, str(master), "old.jpg"), (2, str(master), "new.jpg")])
                db.save_tags(connection, 1, [("state:keep", "high", "test")])
                db.save_tags(connection, 2, [("state:stale", "high", "test")])
            regroup.init_state(cfg)
            (master / "old.jpg").rename(master / "new.jpg")
            regroup.detect(cfg)
            self.assertEqual([tuple(r) for r in connection.execute("SELECT id,rel_nfc FROM file")],
                             [(1, "new.jpg")])
            self.assertEqual([tuple(r) for r in connection.execute("SELECT file_id,tag FROM tag")],
                             [(1, "state:keep")])

    def test_replay_merges_backup_only_rows_before_writing(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = make(Path(folder).resolve())
            master, backup = (cfg["roots"][name] for name in ("master", "euisuh"))
            row = dict(seq=1, ts="2026-01-01", origin="euisuh", op="move",
                       old_rel="old.jpg", new_rel="new.jpg", sha256="a" * 64, size=5, euisuh="done")
            regroup.wr(backup, "ledger", [row])
            self.assertEqual(regroup.replay(cfg, "euisuh", True), 0)
            self.assertEqual(regroup.rd(master, "ledger"), regroup.rd(backup, "ledger"))
            self.assertEqual(regroup.rd(backup, "ledger")[0]["origin"], "euisuh")

    def test_regroup_writer_refuses_unapproved_master(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg = make(Path(folder).resolve())
            cfg["approved_volumes"]["master"] = "different"
            with self.assertRaisesRegex(ValueError, "unapproved identity"):
                regroup.init_state(cfg)
            self.assertFalse((cfg["roots"]["master"] / "_index/state.csv").exists())

    def test_detect_move_replay_undo(self):
        with tempfile.TemporaryDirectory(dir=os.path.realpath("/private/tmp")) as t:
            cfg = make(t)
            m, e = cfg["roots"]["master"], cfg["roots"]["euisuh"]
            sqlite3.connect(cfg["paths"]["index_db"]).executescript(
                "create table file(id,root,rel_nfc,size,sha256,mtime);")
            for root in (m, e):
                put(root, "2020/2020-Q1 Dump/a.jpg", b"AAA")
                put(root, "2020/2020-Q1 Dump/b.jpg", b"BBB")
            regroup.init_state(cfg)
            os.makedirs(m / "2020/2020-01-01 trip")
            os.rename(m / "2020/2020-Q1 Dump/a.jpg", m / "2020/2020-01-01 trip/a.jpg")
            put(m, "2020/2020-Q1 Dump/c.jpg", b"CCC")
            os.remove(m / "2020/2020-Q1 Dump/b.jpg")
            regroup.detect(cfg, True)
            led = regroup.rd(m, "ledger")
            self.assertEqual([(r["old_rel"], r["new_rel"]) for r in led],
                             [("2020/2020-Q1 Dump/a.jpg", "2020/2020-01-01 trip/a.jpg")])
            self.assertEqual([r["rel"] for r in regroup.rd(m, "pending")], ["2020/2020-Q1 Dump/c.jpg"])
            self.assertEqual(len(regroup.rd(m, "deleted")), 1)
            regroup.replay(cfg, "euisuh", False)
            self.assertTrue((e / "2020/2020-Q1 Dump/a.jpg").exists())
            regroup.replay(cfg, "euisuh", True)
            self.assertTrue((e / "2020/2020-01-01 trip/a.jpg").exists())
            self.assertTrue((e / "2020/2020-Q1 Dump/b.jpg").exists())  # gone files never deleted on backup
            self.assertEqual(regroup.rd(m, "ledger")[0]["euisuh"], "done")
            regroup.undo(cfg, 1, True)
            self.assertTrue((m / "2020/2020-Q1 Dump/a.jpg").exists())
            self.assertEqual(len(regroup.rd(m, "ledger")), 2)  # undo logged as a move too

    def test_undo_refuses_changed_file_in_preview_and_apply(self):
        with tempfile.TemporaryDirectory() as t:
            cfg = make(Path(t).resolve())
            master = cfg["roots"]["master"]
            db.connect(cfg["paths"]["index_db"]).close()
            put(master, "dump/a.jpg", b"old")
            regroup.init_state(cfg)
            (master / "dump/a.jpg").rename(master / "a.jpg")
            regroup.detect(cfg, True)
            (master / "a.jpg").write_bytes(b"new")
            for apply in (False, True):
                self.assertEqual(regroup.undo(cfg, 1, apply), 1)
                self.assertEqual((master / "a.jpg").read_bytes(), b"new")
                self.assertFalse((master / "dump/a.jpg").exists())

    def test_replay_hash_mismatch_is_conflict(self):
        with tempfile.TemporaryDirectory(dir=os.path.realpath("/private/tmp")) as t:
            cfg = make(t)
            m, e = cfg["roots"]["master"], cfg["roots"]["euisuh"]
            sqlite3.connect(cfg["paths"]["index_db"]).executescript("create table file(id,root,rel_nfc,size,sha256,mtime);")
            put(m, "d/a.jpg", b"AAA")
            put(e, "d/a.jpg", b"DIFFERENT")
            regroup.init_state(cfg)
            os.makedirs(m / "g")
            os.rename(m / "d/a.jpg", m / "g/a.jpg")
            regroup.detect(cfg, True)
            regroup.replay(cfg, "euisuh", True)
            self.assertTrue((e / "d/a.jpg").exists())
            self.assertFalse((e / "g/a.jpg").exists())
            self.assertEqual(regroup.rd(m, "ledger")[0]["euisuh"], "")

    def _clusters(self, rows, **extra):
        with tempfile.TemporaryDirectory(dir=os.path.realpath("/private/tmp")) as t:
            cfg = make(t)
            cfg["grouping"].update(min_cluster_files=8, **extra)
            con = sqlite3.connect(cfg["paths"]["index_db"])
            con.execute("create table file(id integer primary key,root,rel_nfc,size,sha256,mtime,taken_utc,lat,lon)")
            con.execute("create table tag(file_id,tag)")
            for i, (rel, tu) in enumerate(rows):
                con.execute("insert into file(root,rel_nfc,sha256,taken_utc) values(?,?,?,?)",
                            (str(cfg["roots"]["master"]), rel, f"{i:064x}", tu))
            con.commit()
            return regroup.clusters(cfg)

    def test_pre2010_filename_time_groups(self):
        rows = [(f"2004/2004-Q1 Dump/20040209_01{i:02}00__DSC{i}.jpg", None) for i in range(8)]
        rows += [("2004/2004-Q1 Dump/nameless.jpg", None), ("2004/2004-Q1 Dump/20041399_000000__bad.jpg", None)]
        got = self._clusters(rows)
        self.assertEqual([len(c) for c in got], [8])  # no-time and invalid-name files still skipped
        self.assertEqual(self._clusters(rows, pre2010_use_filename_time=False), [])
        self.assertEqual(self._clusters(rows[:5]), [])
        self.assertEqual([len(c) for c in self._clusters(rows[:5], pre2010_min_cluster_files=5)], [5])

    def test_post2010_without_time_unchanged(self):
        rows = [(f"2012/2012-Q1 Dump/20120209_01{i:02}00__DSC{i}.jpg", None) for i in range(8)]
        self.assertEqual(self._clusters(rows), [])
        self.assertEqual(self._clusters(rows, pre2010_cutoff_year=2013) and 1, 1)  # cutoff is configurable


if __name__ == "__main__":
    unittest.main()
