import os, sqlite3, tempfile, unittest
from pathlib import Path
from phototools import db, regroup


def make(tmp):
    cfg = {"roots": {"master": Path(tmp, "m"), "euisuh": Path(tmp, "e")},
           "paths": {"index_db": Path(tmp, "x", "i", "photos.db")},
           "grouping": {"gap_hours": 12, "distance_km": 50, "min_cluster_files": 3, "max_span_days": 7}}
    for r in cfg["roots"].values():
        r.mkdir()
    cfg["paths"]["index_db"].parent.mkdir(parents=True)
    return cfg


def put(root, rel, data):
    p = Path(root, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


class Regroup(unittest.TestCase):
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
