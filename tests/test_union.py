"""Union sync acceptance tests (DESIGN.md section 7) on temporary volumes only."""

import contextlib
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
from unittest.mock import patch

from phototools import cli, db, ingest, ledger, regroup, sync, union

# Keep volume discovery away from the real /Volumes (also under `discover -s tests`).
os.environ.setdefault("PHOTO_TOOLS_VOLUMES_DIR", tempfile.mkdtemp(prefix="no-volumes-"))

HERE = Path(__file__).resolve().parents[1]
NAMES = {"master": "m", "euisuh": "e", "t7": "t"}
A, B, N = b"A" * 64, b"B" * 64, b"N" * 50
STAMP = 1_700_000_000


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Union(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.r = {}
        for name, short in NAMES.items():
            root = self.base / short / "98_photo"
            (root / "_index").mkdir(parents=True)
            (root / "_index" / "VOLUME_ID").write_text(f"name={name}\nuuid={short * 8}-0000\n")
            self.r[name] = root
        self.cfg = {"roots": dict(self.r), "approved_volumes": {n: f"{s * 8}-0000" for n, s in NAMES.items()}, "paths": {"index_db": self.base / "local" / "index" / "photos.db"}}

    # helpers
    def put(self, vol, rel, data, mtime=STAMP):
        p = self.r[vol] / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (mtime, mtime))
        return p

    def mv(self, vol, old, new):
        (self.r[vol] / new).parent.mkdir(parents=True, exist_ok=True)
        os.rename(self.r[vol] / old, self.r[vol] / new)

    def tree(self, vol):
        return {unicodedata.normalize("NFC", rel): sha(p.read_bytes()) for rel, p in sync.inventory(self.r[vol]).items()}

    def run_union(self, vols, apply=True, timeout=5, rehash=False):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = union.union(self.cfg, vols, apply, timeout, rehash)
        result["stdout"] = out.getvalue()
        return result

    def assert_union(self, vols, before, same_layout=True):
        """Nothing lost: every sha seen before is on every volume; layouts equal modulo conflict copies."""
        layouts = []
        for v in vols:
            t = self.tree(v)
            self.assertTrue(before <= set(t.values()), f"{v} lost content")
            layouts.append({(union.fold(union.base_of(rel, s)), s) for rel, s in t.items()})
        if same_layout:
            for other in layouts[1:]:
                self.assertEqual(layouts[0], other)

    def shas(self, *vols):
        return set().union(*(self.tree(v).values() for v in vols))

    def ledger(self, vol):
        return regroup.rd(self.r[vol], "ledger")

    def baseline(self, vols, files):
        for v in vols:
            for rel, data in files.items():
                self.put(v, rel, data)
        self.assertEqual(self.run_union(vols)["actions"], [])

    def test_union_rejects_symlinked_metadata(self):
        victim = self.base / "unrelated"
        victim.mkdir()
        cache = victim / "cache.csv"
        cache.write_bytes(b"untouched")
        root = self.r["master"]
        metadata = root / "_index/union"
        metadata.mkdir()
        link = metadata / "cache.csv"
        link.symlink_to(cache)
        with self.assertRaisesRegex(ValueError, "at least two reachable"):
            self.run_union(["master", "t7"], apply=False)
        link.unlink()
        metadata.rmdir()
        metadata.symlink_to(victim, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "at least two reachable"):
            self.run_union(["master", "t7"], apply=True)
        self.assertEqual(cache.read_bytes(), b"untouched")

    def test_metadata_hardlinks_cannot_overwrite_media(self):
        media = self.put("master", "a.jpg", A)
        work = self.r["master"] / "_index/union"
        work.mkdir()
        for metadata, write in (
            (work / "cache.csv", lambda: self.run_union(None, apply=False)),
            (work / "journal.jsonl", lambda: union.metadata_open(work / "journal.jsonl", "a")),
            (work / "plan.json", lambda: union.save(work / "plan.json", {})),
            (work.parent / "changes.csv", lambda: regroup.wr(self.r["master"], "ledger", [])),
        ):
            with self.subTest(metadata=metadata.name):
                os.link(media, metadata)
                with self.assertRaisesRegex(OSError, "single-link"):
                    write()
                self.assertEqual(media.read_bytes(), A)
                metadata.unlink()
        for temp in (work / "plan.tmp", work.parent / "changes.tmp"):
            os.link(media, temp)
        union.save(work / "plan.json", {"complete": True})
        regroup.wr(self.r["master"], "ledger", [])
        self.assertEqual(media.read_bytes(), A)

    def test_union_and_ledger_use_same_writer_lock(self):
        media = self.put("master", "a.jpg", A)
        plan = self.base / "delete.csv"
        plan.write_text("path,keeper\na.jpg,b.jpg\n")
        with union.writer_lock(self.r["master"]):
            for write in (lambda: self.run_union(None), lambda: ledger.delete(self.cfg, plan, True),
                          lambda: regroup.detect(self.cfg)):
                with self.assertRaisesRegex(OSError, "archive writer"):
                    write()
        self.assertEqual(media.read_bytes(), A)
        self.assertFalse((self.r["t7"] / "a.jpg").exists())

    def test_writer_lock_recovers_after_child_exits(self):
        root = self.r["master"]
        result = subprocess.run([sys.executable, "-c",
                                 "import os, sys; from phototools.metadata import writer_lock\n"
                                 "with writer_lock(sys.argv[1]): os._exit(86)", str(root)], timeout=10)
        self.assertEqual(result.returncode, 86)
        lock = root / "_index/orient.lock"
        pid = lock.read_text()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), union.writer_lock(root):
            self.assertEqual(lock.read_text(), str(os.getpid()))
        self.assertIn(f"recorded PID {pid!r}", output.getvalue())
        self.assertFalse(lock.exists())

    def test_first_sync_queues_verified_t7_import_and_preserves_capture_time(self):
        card = self.base / "card"
        card.mkdir()
        (card / "original.jpg").write_bytes(A)
        os.utime(card / "original.jpg", (STAMP, STAMP))
        database = self.cfg["paths"]["index_db"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ingest.ingest(card, self.r["t7"], database, True, True, cfg=self.cfg), 0)
        rel, = self.tree("t7")
        self.put("master", "pre-existing.jpg", B)
        self.run_union(["master", "t7"])
        self.assertEqual([(r["op"], r["rel"], r["sha256"]) for r in regroup.rd(self.r["master"], "pending")],
                         [("new", rel, sha(A))])
        with contextlib.closing(db.connect(database)) as con:
            rows = con.execute("SELECT root,sha256,taken_local FROM file WHERE rel_nfc=? ORDER BY root", (rel,)).fetchall()
            self.assertEqual([row["root"] for row in rows], [str(self.r[v]) for v in ("master", "t7")])
            self.assertTrue(rows[0]["taken_local"])
            self.assertEqual(tuple(rows[0])[1:], tuple(rows[1])[1:])
            db.index(con, self.r["master"])
            self.assertEqual(con.execute("SELECT taken_local FROM file WHERE root=? AND rel_nfc=?",
                                         (str(self.r["master"]), rel)).fetchone()[0], rows[1]["taken_local"])
        self.run_union(["master", "t7"])
        self.assertEqual(len(regroup.rd(self.r["master"], "pending")), 1)

    def test_capture_time_does_not_follow_changed_content(self):
        rel = "trip/original.jpg"
        self.put("t7", rel, B)
        with contextlib.closing(db.connect(self.cfg["paths"]["index_db"])) as con, con:
            con.execute("INSERT INTO file(root,rel_nfc,sha256,taken_local) VALUES(?,?,?,?)",
                        (str(self.r["t7"]), rel, sha(A), "2023-11-14T12:00:00"))
        self.run_union(["master", "t7"])
        with contextlib.closing(db.connect(self.cfg["paths"]["index_db"])) as con:
            self.assertIsNone(con.execute("SELECT taken_local FROM file WHERE root=?",
                                          (str(self.r["master"]),)).fetchone())

    def test_metadata_copy_tolerates_exfat_timestamp_rounding(self):
        for v, mtime in (("master", STAMP + 1), ("euisuh", STAMP)):
            metadata = self.r[v] / "_index/tags.csv"
            metadata.write_bytes(A)
            os.utime(metadata, (mtime, mtime))
        with patch.object(union, "copy_metadata", wraps=union.copy_metadata) as copy:
            self.run_union(["master", "euisuh"])
        self.assertFalse(any(call.args[0].name == "tags.csv" for call in copy.call_args_list))

    def test_same_inode_size_and_mtime_edit_changes_cached_hash(self):
        self.baseline(["master", "t7"], {"a.jpg": A})
        path = self.r["master"] / "a.jpg"
        before = path.stat()
        path.write_bytes(B)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns))
        dry = self.run_union(["master", "t7"], apply=False)
        self.assertEqual(dry["found"]["master"]["modified"], ["a.jpg"])
        self.assertEqual(dry["found"]["master"]["sha"]["a.jpg"], sha(B))

    def test_explicit_rehash_bypasses_matching_cache(self):
        self.baseline(["master", "t7"], {"a.jpg": A})
        with patch.object(union, "digest", wraps=union.digest) as digest:
            self.run_union(["master", "t7"], apply=False, rehash=True)
        self.assertEqual(digest.call_count, 2)

    def test_cache_reset_refuses_symlink_created_after_commit(self):
        victim = self.base / "unrelated.csv"
        victim.write_bytes(b"untouched")
        cache = self.r["master"] / "_index/union/cache.csv"
        commit = union.commit

        def swap_cache(*args):
            commit(*args)
            cache.unlink()
            cache.symlink_to(victim)

        with patch.object(union, "commit", side_effect=swap_cache), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        self.assertEqual(victim.read_bytes(), b"untouched")

    def test_replay_move_chain_checks_final_placement(self):
        self.baseline(["master", "euisuh", "t7"], {"a.jpg": A})
        for old, new in (("a.jpg", "b.jpg"), ("b.jpg", "c.jpg")):
            self.mv("master", old, new)
            self.run_union(["master", "euisuh"])
        vols = ["master", "t7"]
        self.run_union(vols)
        self.assertEqual(self.tree("t7"), {"c.jpg": sha(A)})
        self.assertEqual([r["t7"] for r in self.ledger("t7")], ["done", "done"])
        self.assertEqual(self.run_union(vols)["actions"], [])

    def test_delete_refuses_path_alias_and_hardlink_keeper(self):
        original = self.put("master", "a.jpg", A)
        os.link(original, original.with_name("hardlink.jpg"))
        for keeper in ("./a.jpg", "hardlink.jpg"):
            with self.subTest(keeper=keeper):
                plan = self.csv_plan("path,keeper", ("a.jpg", keeper))
                self.assertEqual(self.quiet(ledger.delete, plan, True), 1)
        self.assertTrue(original.is_file())
        self.assertEqual(self.ledger("master"), [])

    # 1
    def test_legacy_sync_refuses_after_partial_union(self):
        original, moved = "trip/a.jpg", "album/a.jpg"
        vols = list(self.r)
        self.put("master", original, A)
        self.run_union(vols)
        self.mv("t7", original, moved)
        self.run_union(["t7", "euisuh"])
        ledger_before = (self.r["t7"] / "_index/changes.csv").read_bytes()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
            cli.main(["sync", "--config", self.conf(), "--to", "t7", "--apply"])
        self.assertEqual(stopped.exception.code, 1)
        self.assertIn("--union --volumes master,t7", err.getvalue())
        self.assertEqual((self.r["t7"] / "_index/changes.csv").read_bytes(), ledger_before)
        self.run_union(vols)
        for name in vols:
            self.assertEqual(self.tree(name), {moved: sha(A)})

    def test_custom_drive_replays_moves_and_persists_acknowledgements(self):
        name = "offsite archive"
        root = self.base / "offsite" / "98_photo"
        (root / "_index").mkdir(parents=True)
        (root / "_index/VOLUME_ID").write_text(f"name={name}\nuuid=custom-uuid\n")
        self.cfg["roots"][name] = self.r[name] = root
        self.cfg["approved_volumes"][name] = "custom-uuid"
        self.put("master", "a.jpg", A)
        self.run_union(["master", "t7", name])
        self.mv(name, "a.jpg", "b.jpg")
        self.run_union(["master", name])
        self.run_union(["t7", name])
        self.assertEqual(self.tree("t7"), {"b.jpg": sha(A)})
        self.assertEqual(self.ledger("t7")[0][name], "done")
        self.assertEqual(self.ledger("t7")[0]["master"], "done")
        self.assertEqual(self.ledger("t7")[0]["t7"], "done")

    def test_01_new_on_t7_and_master_reach_every_volume(self):
        self.put("t7", "2025/2025-Q1 Dump/a.jpg", A)
        self.put("master", "2025/2025-Q1 Dump/b.jpg", B)
        before = self.shas("master", "t7")
        res = self.run_union(["master", "t7"])
        self.assertIn("warning: master", res["stdout"])  # first run: cache miss warning
        self.assert_union(["master", "t7"], before)
        self.assertEqual(self.tree("euisuh"), {})
        self.assertFalse((self.r["euisuh"] / "_index" / "state.csv").exists())
        self.run_union(["master", "euisuh"])
        self.assert_union(["master", "euisuh", "t7"], before)
        self.assertEqual(self.run_union(["master", "euisuh", "t7"])["actions"], [])

    # 2
    def test_02_same_path_different_content_keeps_both(self):
        self.put("master", "x/p.jpg", A)
        self.put("t7", "x/p.jpg", B)  # same size, same mtime
        res = self.run_union(["master", "t7"])
        self.assertEqual(res["path_conflicts"], {"x/p.jpg"})
        self.assertEqual(self.tree("master"), {"x/p.jpg": sha(A), f"x/p__from-t7-{sha(B)[:8]}.jpg": sha(B)})
        self.assertEqual(self.tree("t7"), {"x/p.jpg": sha(B), f"x/p__from-master-{sha(A)[:8]}.jpg": sha(A)})
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])
        self.run_union(["euisuh", "t7"])  # third volume: no third copy of either version
        self.assertEqual(self.run_union(["master", "euisuh", "t7"])["actions"], [])
        self.assertEqual(len(self.tree("euisuh")), 2)

    def test_02b_modified_in_place_keeps_both_versions(self):
        self.baseline(["master", "t7"], {"x/p.jpg": A})
        self.put("master", "x/p.jpg", B, STAMP + 100)
        res = self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master"), {"x/p.jpg": sha(B), f"x/p__from-t7-{sha(A)[:8]}.jpg": sha(A)})
        self.assertEqual(self.tree("t7"), {"x/p.jpg": sha(A), f"x/p__from-master-{sha(B)[:8]}.jpg": sha(B)})
        self.assertEqual(res["found"]["master"]["modified"], ["x/p.jpg"])
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    # 3
    def test_03_rename_on_t7_propagates(self):
        self.baseline(["master", "t7"], {"2020/Dump/a.jpg": A})
        self.put("euisuh", "2020/Dump/a.jpg", A)
        self.mv("t7", "2020/Dump/a.jpg", "2020/trip/a.jpg")
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master"), {"2020/trip/a.jpg": sha(A)})
        [row] = self.ledger("master")
        self.assertEqual((row["origin"], row["master"], row["t7"], row["euisuh"]), ("t7", "done", "done", ""))
        self.run_union(["master", "euisuh"])
        self.assertEqual(self.tree("euisuh"), {"2020/trip/a.jpg": sha(A)})
        self.assertEqual(self.ledger("euisuh")[0]["euisuh"], "done")
        self.assertEqual(self.run_union(["master", "euisuh", "t7"])["actions"], [])

    # 4
    def test_04_conflicting_moves_keep_each_placement(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.mv("master", "Dump/a.jpg", "p/a.jpg")
        self.mv("t7", "Dump/a.jpg", "q/a.jpg")
        res = self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master"), {"p/a.jpg": sha(A)})
        self.assertEqual(self.tree("t7"), {"q/a.jpg": sha(A)})
        self.assertEqual(len(res["move_conflicts"]), 2)  # one per (row, volume)
        cells = {r["origin"]: r for r in self.ledger("t7")}
        self.assertEqual((cells["master"]["t7"], cells["t7"]["master"]), ("conflict", "conflict"))
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])
        # a third volume follows master, even when t7's move is older
        for v in ("master", "t7"):
            rows = self.ledger(v)
            for r in rows:
                if r["origin"] == "t7":
                    r["ts"] = "2000-01-01T00:00:00"
            regroup.wr(self.r[v], "ledger", rows)
        self.put("euisuh", "Dump/a.jpg", A)
        self.run_union(["master", "euisuh", "t7"])
        self.assertEqual(self.tree("euisuh"), {"p/a.jpg": sha(A)})

    # 5
    def test_05_move_while_other_adds_into_old_folder(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.mv("master", "Dump/a.jpg", "trip/a.jpg")
        self.put("t7", "Dump/n.jpg", N)
        res = self.run_union(["master", "t7"])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"trip/a.jpg": sha(A), "Dump/n.jpg": sha(N)})
        self.assertTrue(any("Dump" in s for s in res["splits"]))

    # 6
    def test_06_delete_is_restored_not_propagated(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A, "Dump/b.jpg": B})
        os.remove(self.r["t7"] / "Dump/a.jpg")
        res = self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7")["Dump/a.jpg"], sha(A))
        self.assertEqual(self.tree("master")["Dump/a.jpg"], sha(A))
        self.assertEqual(res["summary"]["t7"]["restored"], 1)
        self.assertEqual([r["rel"] for r in regroup.rd(self.r["t7"], "deleted")], ["Dump/a.jpg"])

    # 7
    def test_07_duplicate_placements_kept_everywhere(self):
        self.put("master", "x/a.jpg", A)
        self.put("t7", "y/a.jpg", A)
        res = self.run_union(["master", "t7"])
        self.assertEqual(res["duplicates"], [sha(A)])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"x/a.jpg": sha(A), "y/a.jpg": sha(A)})

    # 8
    def test_copy_planner_normalizes_duplicate_placements_once_per_pass(self):
        count = 100
        content = sha(A)
        stats = {f"folder-{i}/a.jpg": (len(A), None, None, content, None) for i in range(count)}
        views = {"master": union.View(stats), "t7": union.View({})}
        out = {"actions": [], "path_conflicts": set(), "unplaced": []}
        with patch.object(union, "base_of", wraps=union.base_of) as normalize:
            union.plan_copies(list(views), views, [], out)
        self.assertEqual(len(out["actions"]), count)
        self.assertEqual(out["duplicates"], [content])
        self.assertLessEqual(normalize.call_count, count * 4)

    def test_resume_rejects_move_to_same_entry(self):
        path = self.put("master", "trip/café.jpg", A)
        root = self.r["master"]
        ident = {"master": {"uuid": self.cfg["approved_volumes"]["master"]}}
        for src in ("trip/./café.jpg", unicodedata.normalize("NFD", "trip/café.jpg"),
                    "TRIP/café.jpg", "trip/CAFÉ.JPG"):
            if src != src.lower() and not (root / src).exists():
                continue
            action = {"vol": "master", "kind": "move", "rel": "trip/café.jpg", "src_rel": src,
                      "size": len(A), "sha": sha(A), "status": "pending"}
            union.save_plans(self.r, ident, {"volumes": ["master"], "created": "", "complete": False,
                                             "actions": [action]})
            journal = union.udir(root) / "journal.jsonl"
            journal.write_text(json.dumps({"rel": action["rel"], "sha": sha(A), "ino": path.stat().st_ino,
                                           **ident["master"]}) + "\n")
            for apply in (False, True):
                with self.subTest(src=src, apply=apply), self.assertRaisesRegex(ValueError, "same directory entry"):
                    union.resume({"master": root}, ident, apply, [])
                self.assertEqual(path.read_bytes(), A)

    def test_08_interrupted_copy_then_resume(self):
        self.put("master", "d/a.jpg", A)
        self.put("master", "d/b.jpg", B)
        real, calls = shutil.copyfileobj, []

        def flaky(src, dst, *a, **k):
            calls.append(dst)
            if len(calls) == 2:
                dst.write(src.read()[:10])
                raise OSError("unplugged")
            return real(src, dst, *a, **k)

        with patch("shutil.copyfileobj", flaky), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        plan = json.loads((self.r["t7"] / "_index/union/plan.json").read_text())  # on the drive
        self.assertEqual([a["status"] for a in plan["actions"]], ["done", "pending"])
        self.assertEqual((self.r["t7"] / "d/b.jpg").stat().st_size, 10)
        self.assertFalse((self.r["t7"] / "_index/state.csv").exists())
        self.assertFalse((self.r["master"] / "_index/state.csv").exists())
        # dry run after the crash hides the partial file instead of planning to spread it
        dry = self.run_union(["master", "t7"], apply=False)
        self.assertTrue(any("partial file" in n for n in dry["notes"]))
        self.assertEqual([(a["vol"], a["rel"]) for a in dry["actions"]], [("t7", "d/b.jpg")])
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"d/a.jpg": sha(A), "d/b.jpg": sha(B)})
        [q] = (self.r["t7"] / "_index/quarantine").iterdir()
        self.assertEqual(q.read_bytes(), B[:10])
        self.assertTrue((self.r["t7"] / "_index/state.csv").exists())
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_08b_interrupted_after_replay_rename_logs_no_duplicate_move(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.mv("master", "Dump/a.jpg", "trip/a.jpg")
        self.put("master", "Dump/b.jpg", B)
        with patch("shutil.copyfileobj", side_effect=OSError("unplugged")), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        self.assertTrue((self.r["t7"] / "trip/a.jpg").exists())  # rename happened, metadata not written
        self.run_union(["master", "t7"])
        [row] = self.ledger("t7")
        self.assertEqual((row["origin"], row["t7"]), ("master", "done"))
        self.assertEqual(self.tree("t7"), {"trip/a.jpg": sha(A), "Dump/b.jpg": sha(B)})

    # 9
    def test_09_dry_run_writes_only_hash_cache_on_volumes(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.put("t7", "Dump/n.jpg", N)
        self.mv("master", "Dump/a.jpg", "trip/a.jpg")

        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
                    for v in self.r.values() for p in v.rglob("*")}
        before = snapshot()
        res = self.run_union(["master", "euisuh", "t7"], apply=False)
        self.assertGreater(len(res["actions"]), 0)
        after = snapshot()
        changed = {p.relative_to(self.base).as_posix() for p in before.keys() | after.keys()
                   if before.get(p, "x") != after.get(p, "x")}
        self.assertTrue(changed)
        self.assertTrue(all(c.endswith(("_index/union/cache.csv", "_index/union")) for c in changed), changed)
        self.assertFalse(list(self.base.rglob("union_plan*")))  # no plan anywhere from a dry run
        self.assertEqual(len(list((self.base / "local/reports").glob("union_*.html"))), 1)

    # 10
    def test_10_protected_entries_never_copied_kakao_is(self):
        for rel in ("._a.jpg", "d/foo.h265", "d/x.sparsebundle/band.jpg", "d/.DS_Store",
                    "d/KakaoTalk_1.jpg", "카카오톡 받은 파일/b.jpg"):
            self.put("t7", rel, rel.encode())
        self.run_union(["master", "t7"])
        self.assertEqual(sorted(self.tree("master")), ["d/KakaoTalk_1.jpg", "카카오톡 받은 파일/b.jpg"])
        self.assertFalse((self.r["master"] / "._a.jpg").exists())
        self.assertFalse((self.r["master"] / "d/foo.h265").exists())

    # 11
    def test_11_nfd_and_case(self):
        nfd = unicodedata.normalize("NFD", "2020/경주/a.jpg")
        self.put("t7", nfd, A)
        self.put("master", "2020/경주/a.jpg", A)
        self.put("t7", "x/A.JPG", B)
        self.put("master", "x/a.jpg", N)
        res = self.run_union(["master", "t7"])
        self.assertEqual(sorted(res["path_conflicts"]), ["x/A.JPG", "x/a.jpg"])
        self.assertEqual(self.tree("master"), {"2020/경주/a.jpg": sha(A), "x/a.jpg": sha(N),
                                               f"x/A__from-t7-{sha(B)[:8]}.JPG": sha(B)})
        self.assertEqual(len(list((self.r["t7"] / nfd).parent.iterdir())), 1)
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    # 12
    def test_12_two_of_three_then_all(self):
        self.baseline(["master", "euisuh", "t7"], {"Dump/a.jpg": A})
        self.put("euisuh", "Dump/n.jpg", N)
        self.mv("euisuh", "Dump/a.jpg", "trip/a.jpg")
        self.run_union(["euisuh", "t7"])
        self.assertEqual(self.tree("t7"), {"trip/a.jpg": sha(A), "Dump/n.jpg": sha(N)})
        self.assertEqual(self.ledger("euisuh"), self.ledger("t7"))
        [row] = self.ledger("t7")
        self.assertEqual((row["origin"], row["euisuh"], row["t7"], row["master"]), ("euisuh", "done", "done", ""))
        self.assertEqual(self.tree("master"), {"Dump/a.jpg": sha(A)})  # unplugged: untouched
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master"), {"trip/a.jpg": sha(A), "Dump/n.jpg": sha(N)})
        self.assertEqual(self.ledger("master")[0]["master"], "done")
        self.assertEqual([r["rel"] for r in regroup.rd(self.r["master"], "pending")], ["Dump/n.jpg"])
        self.assertEqual(self.run_union(["master", "euisuh", "t7"])["actions"], [])

    # 13
    def test_13_ledger_merge_and_old_format_migration(self):
        head = "seq,ts,op,old_rel,new_rel,sha256,size,euisuh,t7\n"
        rows = [f"{i},2026-12-08T14:15:12,move,Dump/{i}.jpg,G/{i}.jpg,{sha(bytes([i]))},1,done,done\n" for i in (1, 2, 3)]
        (self.r["master"] / "_index/changes.csv").write_text(head + "".join(rows))
        stale = [rows[0].replace("done,done", ",,"), "2,2026-12-08T14:15:12,move,Dump/2.jpg,OTHER/2.jpg,x,1,,\n"]
        (self.r["euisuh"] / "_index/changes.csv").write_text(head + "".join(stale))
        old = regroup.rd(self.r["master"], "ledger")
        self.assertEqual({(r["origin"], r["master"]) for r in old}, {("master", "done")})
        res = self.run_union(["master", "euisuh"])
        self.assertTrue(any("master:2 differs on euisuh" in n for n in res["notes"]))
        m = (self.r["master"] / "_index/changes.csv").read_text()
        self.assertEqual(m, (self.r["euisuh"] / "_index/changes.csv").read_text())
        self.assertTrue(m.startswith("seq,ts,origin,op,old_rel,new_rel,sha256,size,master,euisuh,t7\n"))
        merged = self.ledger("euisuh")
        self.assertEqual([(r["origin"], r["seq"], r["new_rel"], r["euisuh"]) for r in merged],
                         [("master", "1", "G/1.jpg", "done"), ("master", "2", "G/2.jpg", "done"),
                          ("master", "3", "G/3.jpg", "done")])

    # extras: guard, cache, CLI, no destructive calls
    def test_hung_volume_is_skipped(self):
        real, release = union.probe, threading.Event()
        self.addCleanup(release.set)

        def probe(name, root, tick):
            if name == "euisuh":
                release.wait()  # simulates a mount that never answers
            return real(name, root, tick)

        self.put("t7", "a.jpg", A)
        with patch.object(union, "probe", probe):
            res = self.run_union(None, timeout=0.5)
        self.assertIn("skip euisuh: euisuh: no response", res["stdout"])
        self.assertEqual(self.tree("master"), {"a.jpg": sha(A)})

    def test_timed_out_scan_keeps_its_writer_lock_until_exit(self):
        self.put("euisuh", "stalled.jpg", B)
        self.put("master", "a.jpg", A)
        real, release = union.digest, threading.Event()
        lock = self.r["euisuh"] / "_index/orient.lock"

        def digest(path, tick=None):
            if path.name == "stalled.jpg":
                release.wait(5)
            return real(path, tick)

        try:
            with patch.object(union, "digest", digest):
                result = self.run_union(None, timeout=0.5)
                self.assertIn("skip euisuh", result["stdout"])
                self.assertEqual(self.tree("t7"), {"a.jpg": sha(A)})
                with self.assertRaisesRegex(OSError, "archive writer"):
                    with union.writer_lock(self.r["euisuh"]):
                        self.fail("abandoned scan still owns the lock")
        finally:
            release.set()
            deadline = time.monotonic() + 2
            while lock.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertFalse(lock.exists())

    def test_rerun_uses_state_as_exact_key_sha_cache(self):
        self.baseline(["master", "t7"], {"a.jpg": A, "b.jpg": B})
        with patch.object(union, "digest", wraps=union.digest) as d:
            res = self.run_union(["master", "t7"])
        self.assertEqual((d.call_count, res["actions"]), (0, []))
        self.assertNotIn("warning", res["stdout"])
        os.utime(self.r["t7"] / "a.jpg", (STAMP + 1.5, STAMP + 1.5))  # any mtime change: re-hash that file
        with patch.object(union, "digest", wraps=union.digest) as d:
            self.run_union(["master", "t7"])
        self.assertEqual(d.call_count, 1)

    def test_interrupted_hashing_resumes_from_local_cache(self):
        for i in range(5):
            self.put("master", f"{i}.jpg", bytes([i]) * 10)
        real, n = union.digest, []

        def dies(path, tick=None):
            n.append(path)
            if len(n) == 4:
                raise KeyboardInterrupt
            return real(path, tick)

        with patch.object(union, "digest", dies), self.assertRaises(KeyboardInterrupt):
            self.run_union(["master", "t7"], apply=False)
        with patch.object(union, "digest", wraps=real) as d:
            self.run_union(["master", "t7"], apply=False)
        self.assertEqual(d.call_count, 2)  # 3 hashes survived the crash

    def test_cli_union_dry_run_and_old_cli(self):
        conf = self.base / "config.toml"
        conf.write_text("[roots]\n" + "".join(f'{k} = "{v}"\n' for k, v in self.r.items())
                        + "[approved_volumes]\n" + "".join(f'{k} = "{v}"\n' for k, v in self.cfg["approved_volumes"].items())
                        + f'[paths]\nindex_db = "{self.cfg["paths"]["index_db"]}"\n')
        self.put("t7", "a.jpg", A)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(sync.main(["--config", str(conf), "--union", "--volumes", "master,t7"]), 0)
        self.assertIn("union master: would copy 1", out.getvalue())
        self.assertEqual(self.tree("master"), {})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            sync.main(["--config", str(conf)])
        self.assertEqual(e.exception.code, 2)

    def test_union_code_has_no_destructive_operations(self):
        banned = ["--" + "delete", "os." + "remove", "un" + "link", "rm" + "tree", "shutil." + "move"]
        for name in ("union", "sync"):
            text = (HERE / "phototools" / f"{name}.py").read_text()
            if name == "union":  # the single verified-move unlink in finish_move
                self.assertEqual(text.count("os.unlink(old)"), 1)
                text = text.replace("os.unlink(old)", "")
            for term in banned:
                self.assertFalse(term in text, f"{term} in {name}.py")


    # regressions for the Codex review (P1-a .. P2-b)
    def test_p1a_partial_tracking_survives_runs_without_that_volume(self):
        self.put("master", "d/a.jpg", A)
        self.put("master", "d/b.jpg", B)
        real, calls = shutil.copyfileobj, []

        def flaky(src, dst, *a, **k):
            calls.append(dst)
            if len(calls) == 2:
                dst.write(src.read()[:10])
                raise OSError("unplugged")
            return real(src, dst, *a, **k)

        with patch("shutil.copyfileobj", flaky), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        self.run_union(["master", "euisuh"])  # t7 offline: its plan part stays on t7, untouched
        plan = json.loads((self.r["t7"] / "_index/union/plan.json").read_text())
        self.assertEqual([(a["rel"], a["status"]) for a in plan["actions"]], [("d/a.jpg", "done"), ("d/b.jpg", "pending")])
        self.run_union(["master", "euisuh"])  # and across a second run
        dry = self.run_union(["master", "t7"], apply=False)
        self.assertEqual([(a["vol"], a["rel"]) for a in dry["actions"]], [("t7", "d/b.jpg")])
        self.run_union(["master", "euisuh", "t7"])
        for v in ("master", "euisuh", "t7"):
            self.assertEqual(self.tree(v), {"d/a.jpg": sha(A), "d/b.jpg": sha(B)})
        self.assertEqual(len(list((self.r["t7"] / "_index/quarantine").iterdir())), 1)

    def test_p1b_ledger_written_before_state(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.mv("master", "Dump/a.jpg", "trip/a.jpg")
        real = union.wr

        def crash_on_state(root, key, rows, *args):
            if key == "state":
                raise OSError("power loss")
            return real(root, key, rows, *args)

        with patch.object(union, "wr", crash_on_state), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        for v in ("master", "t7"):
            [row] = self.ledger(v)
            self.assertEqual((row["new_rel"], row["t7"]), ("trip/a.jpg", "done"))
        self.run_union(["master", "t7"])
        self.assertEqual(len(self.ledger("master")), 1)  # re-detected move recognised, not logged twice
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_p1c_replaced_bytes_with_near_or_preserved_mtime_are_rehashed(self):
        self.baseline(["master", "t7"], {"a.jpg": A, "b.jpg": B})
        p = self.r["t7"] / "a.jpg"
        p.write_bytes(N[:64].ljust(64, b"n"))  # same size, in place, mtime 1 s later
        os.utime(p, (STAMP + 1, STAMP + 1))
        tmp = self.r["t7"] / "b.tmp"  # editor-style replace (new inode), mtime_ns restored exactly
        tmp.write_bytes(b"C" * 64)
        st = (self.r["t7"] / "b.jpg").stat()
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.rename(tmp, self.r["t7"] / "b.jpg")
        res = self.run_union(["master", "t7"])
        self.assertEqual(res["found"]["t7"]["modified"], ["a.jpg", "b.jpg"])
        self.assertEqual(len(self.tree("master")), 4)  # both versions of both files kept

    def test_r2_legacy_state_rows_are_never_trusted(self):
        files = {f"{i:02}.jpg": bytes([i]) * 10 for i in range(25)}
        for rel, data in files.items():
            self.put("t7", rel, data)
        stale = dict(files, **{"07.jpg": b"Z" * 10})  # one unsampled-style same-size edit
        regroup.wr(self.r["t7"], "state", [{"rel": r, "size": 10, "mtime": STAMP, "sha256": sha(d)}
                                          for r, d in stale.items()])
        with patch.object(union, "PROGRESS_SECONDS", 0), \
                patch.object(union, "digest", wraps=union.digest) as d:
            res = self.run_union(["master", "t7"])
        self.assertEqual(d.call_count, 25 + 25)  # every legacy row re-hashed (+ apply verification)
        self.assertEqual(res["found"]["t7"]["modified"], ["07.jpg"])
        self.assertIn("hashing t7: 25/25 files", res["stdout"])
        self.assertIn("ETA", res["stdout"])
        rows = {r["rel"]: r for r in regroup.rd(self.r["t7"], "state")}
        self.assertEqual(rows["07.jpg"]["sha256"], sha(files["07.jpg"]))

    def test_p1d_move_never_replaces_destination(self):
        src, dst = self.put("t7", "a.jpg", A), self.put("t7", "b.jpg", B)
        with self.assertRaises(FileExistsError):
            union.move_exclusive(src, dst, sha(A))
        with patch("os.link", side_effect=OSError(45, "Operation not supported")), self.assertRaises(FileExistsError):
            union.move_exclusive(src, dst, sha(A))  # exFAT path: exclusive copy
        self.assertEqual((src.read_bytes(), dst.read_bytes()), (A, B))
        with patch("os.link", side_effect=OSError(45, "Operation not supported")):
            union.move_exclusive(src, self.r["t7"] / "c/a.jpg", sha(A))
        self.assertEqual(((self.r["t7"] / "c/a.jpg").read_bytes(), src.exists()), (A, False))

    def test_p1d_destination_appearing_between_plan_and_move(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.mv("master", "Dump/a.jpg", "trip/a.jpg")
        real = union.digest

        def racing(path, tick=None):
            if path.name == "a.jpg" and "Dump" in str(path) and "t" in path.parts[-4]:
                self.put("t7", "trip/a.jpg", B)  # someone writes the destination right after the check
            return real(path, tick)

        with patch.object(union, "digest", racing), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        self.assertEqual((self.r["t7"] / "trip/a.jpg").read_bytes(), B)
        self.assertEqual((self.r["t7"] / "Dump/a.jpg").read_bytes(), A)

    def test_p2a_local_artifacts_inside_a_volume_are_refused(self):
        self.put("t7", "a.jpg", A)
        self.cfg["paths"]["index_db"] = self.r["master"] / "_index" / "photos.db"
        before = sorted(self.base.rglob("*"))
        with self.assertRaises(ValueError):
            self.run_union(["master", "t7"], apply=False)
        self.assertEqual(before, sorted(self.base.rglob("*")))

    def test_p2b_occupied_conflict_name_gets_next_name_and_unplaced_fails(self):
        self.put("master", "x/p.jpg", A)
        self.put("master", f"x/p__from-t7-{sha(B)[:8]}.jpg", N)  # occupied by other content
        self.put("t7", "x/p.jpg", B)
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master")[f"x/p__from-t7-{sha(B)[:8]}-2.jpg"], sha(B))
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])
        self.put("t7", "y/a:b.jpg", A + b"!")  # cannot exist on exFAT: never silently dropped
        conf = self.base / "config.toml"
        conf.write_text("[roots]\n" + "".join(f'{k} = "{v}"\n' for k, v in self.r.items())
                        + "[approved_volumes]\n" + "".join(f'{k} = "{v}"\n' for k, v in self.cfg["approved_volumes"].items())
                        + f'[paths]\nindex_db = "{self.cfg["paths"]["index_db"]}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sync.main(["--config", str(conf), "--union", "--volumes", "master,t7", "--apply"])
        self.assertEqual(code, 1)
        self.assertIn("unplaced: master: y/a:b.jpg", out.getvalue())


    # second Codex pass
    def test_r1_unjournaled_file_at_pending_destination_is_left_alone(self):
        self.put("master", "d/b.jpg", B)
        legit = self.put("t7", "d/b.jpg", b"short")  # appeared after the plan; size <= planned
        work = self.r["t7"] / "_index/union"
        work.mkdir(parents=True)
        (work / "plan.json").write_text(json.dumps({"uuid": "tttttttt-0000", "created": "x", "complete": False, "actions": [
            {"kind": "copy", "vol": "t7", "src_vol": "master", "src_rel": "d/b.jpg", "rel": "d/b.jpg",
             "sha": sha(B), "size": len(B), "status": "pending", "uuid": "tttttttt-0000"}]}))
        dry = self.run_union(["master", "t7"], apply=False)
        self.assertIn(("t7", f"d/b__from-master-{sha(B)[:8]}.jpg"), [(a["vol"], a["rel"]) for a in dry["actions"]])
        self.run_union(["master", "t7"])
        self.assertEqual(legit.read_bytes(), b"short")  # not moved, not hidden
        self.assertFalse((self.r["t7"] / "_index/quarantine").exists())
        self.assertEqual(self.tree("t7")[f"d/b__from-master-{sha(B)[:8]}.jpg"], sha(B))
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_r1_journaled_partial_is_quarantined(self):
        self.put("master", "d/b.jpg", B)
        with patch("shutil.copyfileobj", side_effect=OSError("unplugged")), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        recs = [json.loads(l) for l in (self.r["t7"] / "_index/union/journal.jsonl").read_text().splitlines()]
        self.assertTrue(all(set(r) <= {"uuid", "rel", "sha", "ino", "start"} for r in recs))  # no paths, no hosts
        self.assertEqual({r["uuid"] for r in recs}, {"tttttttt-0000"})
        self.assertEqual([("start" in r, "ino" in r) for r in recs], [(True, False), (False, True)])
        self.run_union(["master", "t7"])
        self.assertEqual(len(list((self.r["t7"] / "_index/quarantine").iterdir())), 1)
        self.assertEqual(self.tree("t7"), {"d/b.jpg": sha(B)})

    def test_r3_copy_writes_through_the_exclusive_fd(self):
        src, dst = self.put("master", "a.jpg", A), self.r["t7"] / "x/a.jpg"
        opened, real_open = [], Path.open

        def spy(path, mode="r", *a, **k):
            if path == dst:
                opened.append(mode)
            return real_open(path, mode, *a, **k)

        with patch.object(Path, "open", spy), patch("shutil.copy2", side_effect=AssertionError("reopens by path")):
            sync.copy_new(src, dst)
        self.assertEqual((opened, dst.read_bytes(), dst.stat().st_mtime), (["xb"], A, STAMP))
        with self.assertRaises(FileExistsError):
            sync.copy_new(self.put("master", "b.jpg", B), dst)
        self.assertEqual(dst.read_bytes(), A)

    def test_r4_artifact_boundary_resolves_dotdot_and_symlinks(self):
        self.put("t7", "a.jpg", A)
        (self.base / "local").mkdir()
        link = self.base / "link"
        link.symlink_to(self.r["master"] / "_index")
        before = sorted(self.base.rglob("*"))
        for db in (self.base / "local" / ".." / "m" / "98_photo" / "_index" / "photos.db", link / "photos.db"):
            self.cfg["paths"]["index_db"] = db
            with self.assertRaises(ValueError):
                self.run_union(["master", "t7"], apply=False)
        self.assertEqual(before, sorted(self.base.rglob("*")))


    # third Codex pass
    def test_r5_move_rehashes_after_link_and_keeps_both_on_mismatch(self):
        self.baseline(["master", "t7"], {"Dump/a.jpg": A})
        self.mv("master", "Dump/a.jpg", "trip/a.jpg")
        real_link = os.link

        def racing_link(old, new):
            real_link(old, new)
            if "/t/" in str(new):
                Path(new).write_bytes(B)  # a writer hits the shared inode right after the link
        with patch("os.link", racing_link):
            res = self.run_union(["master", "t7"])
        self.assertTrue(any("changed during sync" in u for u in res["unplaced"]))
        self.assertEqual((self.r["t7"] / "Dump/a.jpg").read_bytes(), B)  # source not removed
        self.assertEqual((self.r["t7"] / "trip/a.jpg").read_bytes(), B)
        state = {r["rel"] for r in regroup.rd(self.r["t7"], "state")}
        self.assertFalse(state & {"Dump/a.jpg", "trip/a.jpg"})  # nothing cached
        self.assertEqual(self.ledger("t7")[0]["t7"], "")
        self.assertEqual(self.tree("master")["trip/a.jpg"], sha(A))
        with patch.object(union, "digest", wraps=union.digest) as d:
            self.run_union(["master", "t7"])
        self.assertTrue(any("trip/a.jpg" in str(c.args[0]) for c in d.call_args_list))  # re-hashed
        self.assertEqual(sha(A) in self.tree("t7").values(), True)  # A converges back onto t7

    def test_r5_exfat_copy_path_also_rehashes(self):
        src, dst = self.put("t7", "a.jpg", A), self.r["t7"] / "b/a.jpg"
        with patch("os.link", side_effect=OSError(45, "Operation not supported")), \
                self.assertRaises(union.Changed):
            union.move_exclusive(src, dst, sha(B))  # planned sha is not what is on disk
        self.assertEqual((src.read_bytes(), dst.read_bytes()), (A, A))

    def test_r6_start_marker_alone_is_no_ownership(self):
        self.put("master", "d/b.jpg", B)
        empty = self.put("t7", "d/b.jpg", b"")
        work = self.r["t7"] / "_index/union"
        work.mkdir(parents=True)
        (work / "plan.json").write_text(json.dumps({"uuid": "tttttttt-0000", "created": "x", "complete": False, "actions": [
            {"kind": "copy", "vol": "t7", "src_vol": "master", "src_rel": "d/b.jpg", "rel": "d/b.jpg",
             "sha": sha(B), "size": len(B), "status": "pending", "uuid": "tttttttt-0000"}]}))
        (work / "journal.jsonl").write_text(json.dumps({"uuid": "tttttttt-0000", "rel": "d/b.jpg", "sha": sha(B), "start": True}) + "\n")
        self.run_union(["master", "t7"])
        self.assertTrue(empty.exists())
        self.assertEqual(empty.read_bytes(), b"")
        self.assertFalse((self.r["t7"] / "_index/quarantine").exists())
        self.assertEqual(self.tree("t7")[f"d/b__from-master-{sha(B)[:8]}.jpg"], sha(B))


    # Codex review of 7b206b8
    def test_m4_entries_of_another_drive_uuid_are_ignored(self):
        self.put("master", "d/b.jpg", B)
        partial = self.put("t7", "d/b.jpg", b"short")
        work = self.r["t7"] / "_index/union"
        work.mkdir(parents=True)
        action = {"kind": "copy", "vol": "t7", "src_vol": "master", "src_rel": "d/b.jpg", "rel": "d/b.jpg",
                  "sha": sha(B), "size": len(B), "status": "pending"}
        rec = {"rel": "d/b.jpg", "sha": sha(B), "ino": partial.stat().st_ino}
        for plan_uuid, rec_uuid in (("cloned-uuid", "cloned-uuid"), ("tttttttt-0000", "cloned-uuid")):
            (work / "plan.json").write_text(json.dumps({"uuid": plan_uuid, "created": "x", "complete": False,
                                                        "actions": [dict(action, uuid=plan_uuid)]}))
            (work / "journal.jsonl").write_text(json.dumps(dict(rec, uuid=rec_uuid)) + "\n")
            res = self.run_union(["master", "t7"], apply=False)
            self.assertTrue(any("another drive uuid" in n or "written for drive uuid" in n for n in res["notes"]), res["notes"])
            self.assertFalse(any("partial file" in n for n in res["notes"]))
        self.run_union(["master", "t7"])
        self.assertEqual(partial.read_bytes(), b"short")  # never quarantined on a foreign proof
        self.assertFalse((self.r["t7"] / "_index/quarantine").exists())


    def test_copy_retries_after_source_with_stale_cache_is_corrupt(self):
        self.baseline(["master", "t7"], {"photo.jpg": A})
        path = self.r["master"] / "photo.jpg"
        stamp = path.stat()
        path.write_bytes(bytes([A[0] ^ 1]) + A[1:])
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        # Simulate a media fault invisible to the OS metadata cache key, including ctime.
        [row] = regroup.rd(self.r["master"], "state")
        row["ctime_ns"] = path.stat().st_ctime_ns
        regroup.wr(self.r["master"], "state", [row])
        result = self.run_union(["master", "t7", "euisuh"])
        [action] = result["actions"]
        self.assertEqual((action["status"], action["src_vol"]), ("done", "t7"))
        self.assertEqual(self.tree("euisuh"), {"photo.jpg": sha(A)})
        self.assertEqual(regroup.rd(self.r["master"], "state"), [])
        self.assertEqual(len(self.quarantined("euisuh")), 1)

    def test_corrupt_only_source_leaves_unrelated_copy_and_invalidates_cache(self):
        self.baseline(["master", "t7"], {"bad.jpg": A})
        (self.r["t7"] / "bad.jpg").unlink()
        path = self.r["master"] / "bad.jpg"
        path.write_bytes(bytes([A[0] ^ 1]) + A[1:])
        stamp = path.stat()
        [cached] = regroup.rd(self.r["master"], "state")
        cached.update(mtime_ns=stamp.st_mtime_ns, ctime_ns=stamp.st_ctime_ns)
        regroup.wr(self.r["master"], "state", [cached])
        self.put("master", "good.jpg", B)
        result = self.run_union(["master", "t7"])
        self.assertEqual([a["status"] for a in result["actions"]], ["changed", "done"])
        self.assertIn("no source matches", result["unplaced"][0])
        self.assertEqual(self.tree("t7"), {"good.jpg": sha(B)})
        self.assertEqual([r["rel"] for r in regroup.rd(self.r["master"], "state")], ["good.jpg"])

    def test_verify_accepts_synchronized_path_conflict(self):
        self.put("master", "photo.jpg", A)
        self.put("t7", "photo.jpg", B)
        self.run_union(["master", "t7"])
        code, report = self.run_cli("verify", "--roots", "master,t7", "--sample", "10")
        self.assertEqual(code, 0, report)
        self.assertIn("missing-content 0", report)

    def test_move_keeps_original_when_destination_directory_sync_fails(self):
        source = self.put("master", "original.jpg", A)
        target = source.parent / "album" / "photo.jpg"
        with patch.object(os, "fsync", side_effect=OSError("no directory sync")):
            with self.assertRaisesRegex(OSError, "no directory sync"):
                union.move_exclusive(source, target)
        self.assertEqual(source.read_bytes(), A)
        self.assertEqual(target.read_bytes(), A)

    # ledger: delete / replace / restore tombstones
    def csv_plan(self, head, *rows):
        plan = self.base / "plan.csv"
        plan.write_text(head + "\n" + "".join(",".join(r) + "\n" for r in rows))
        return plan

    def quiet(self, fn, *a):
        with contextlib.redirect_stdout(io.StringIO()):
            return fn(self.cfg, *a)

    def raw_delete(self, vol, path, keeper, data):
        """Ledger row only (no file operation), as if minted on a drive that is not here."""
        rows = self.ledger(vol)
        ledger.add_row(rows, "delete", path, keeper, sha(data), len(data), "", reason="exact-dup")
        regroup.wr(self.r[vol], "ledger", rows)

    def quarantined(self, vol):
        q = self.r[vol] / "_index/quarantine"
        return sorted(f.name for f in q.iterdir()) if q.exists() else []

    def test_delete_row_removes_dup_on_all_drives(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        self.raw_delete("master", "d/p2.jpg", "d/p1.jpg", A)
        res = self.run_union(["master", "t7"], apply=False)
        self.assertEqual(sorted(a["kind"] for a in res["actions"]), ["retire", "retire"])
        self.assertEqual(self.tree("t7"), {"d/p1.jpg": sha(A), "d/p2.jpg": sha(A)})  # dry run touches nothing
        self.run_union(["master", "t7"])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"d/p1.jpg": sha(A)})
            self.assertEqual(self.quarantined(v), [f"{sha(A)[:8]}_p2.jpg"])
        [row] = self.ledger("t7")
        self.assertEqual((row["master"], row["t7"], row["reason"]), ("done", "done", "exact-dup"))

    def test_tombstone_never_resurrected(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        plan = self.csv_plan("path,keeper", ("d/p2.jpg", "d/p1.jpg"))
        self.quiet(ledger.delete, plan, True)  # master only
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A)})
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"d/p1.jpg": sha(A)})
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A)})
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_late_drive_replays_tombstone(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        self.raw_delete("master", "d/p2.jpg", "d/p1.jpg", A)
        self.run_union(["master", "t7"])
        self.put("euisuh", "d/p1.jpg", A)
        self.put("euisuh", "d/p2.jpg", A)
        self.run_union(["master", "euisuh"])
        for v in ("master", "euisuh", "t7"):
            self.assertEqual(self.tree(v), {"d/p1.jpg": sha(A)})
        self.assertEqual(self.ledger("euisuh")[0]["euisuh"], "done")
        self.assertEqual(self.quarantined("euisuh"), [f"{sha(A)[:8]}_p2.jpg"])

    def test_delete_rejects_duplicate_normalized_paths_as_a_batch(self):
        rel = "trip/Café.jpg"
        self.put("master", rel, A)
        self.put("master", "keeper.jpg", A)
        alias = unicodedata.normalize("NFD", "trip/./CAFÉ.JPG")
        plan = self.csv_plan("path,keeper", (rel, "keeper.jpg"), (alias, "keeper.jpg"))
        with self.assertRaisesRegex(ValueError, "Duplicate normalized paths"):
            self.quiet(ledger.delete, plan, True)
        self.assertEqual(self.ledger("master"), [])
        self.assertEqual(self.tree("master"), {rel: sha(A), "keeper.jpg": sha(A)})

    def test_delete_refuses_tombstoned_keeper_still_on_disk(self):
        self.put("master", "a.jpg", A)
        self.put("master", "keeper.jpg", A)
        rows = []
        ledger.add_row(rows, "delete", "keeper.jpg", "other.jpg", sha(A), len(A), "")
        regroup.wr(self.r["master"], "ledger", rows)
        code, output = self.run_cli("ledger-delete", "--plan",
                                    str(self.csv_plan("path,keeper", ("a.jpg", "keeper.jpg"))), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("keeper is itself pending deletion", output)
        self.assertEqual(self.tree("master"), {"a.jpg": sha(A), "keeper.jpg": sha(A)})
        self.assertEqual(len(self.ledger("master")), 1)

    def test_delete_refused_without_keeper(self):
        self.baseline(["master", "t7"], {"d/p2.jpg": A})
        self.raw_delete("master", "d/p2.jpg", "d/p1.jpg", A)
        res = self.run_union(["master", "t7"])
        self.assertEqual(res["actions"], [])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"d/p2.jpg": sha(A)})
            self.assertEqual(self.quarantined(v), [])
        self.assertEqual(self.ledger("t7")[0]["t7"], "conflict")  # (the origin's own cell always reads done)
        self.assertEqual(len(res["move_conflicts"]), 2)
        code, _ = self.run_cli("sync", "--union", "--volumes", "master,t7")
        self.assertEqual(code, 1)
        self.put("master", "d/p1.jpg", A)  # keeper appears: the conflict is retried, not sticky
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"d/p1.jpg": sha(A)})

    def test_delete_refused_when_keeper_hash_differs(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        self.raw_delete("master", "d/p2.jpg", "d/p1.jpg", A)
        real = union.plan_retires

        def corrupt(views, retire, ledger_rows, out, dead):
            real(views, retire, ledger_rows, out, dead)
            for a in out["actions"]:
                if a["kind"] == "retire" and a["vol"] == "t7":
                    (self.r["t7"] / a["keeper"]).write_bytes(B)  # same size, other bytes

        with patch.object(union, "plan_retires", corrupt):
            res = self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"d/p1.jpg": sha(B), "d/p2.jpg": sha(A)})
        self.assertEqual(self.quarantined("t7"), [])
        self.assertTrue(any("keeper" in u for u in res["unplaced"]), res["unplaced"])

    def test_delete_leaves_different_content_at_path(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        self.put("t7", "d/p2.jpg", B, STAMP + 50)  # edited since: not the tombstoned bytes
        self.raw_delete("master", "d/p2.jpg", "d/p1.jpg", A)
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7")["d/p2.jpg"], sha(B))
        self.assertEqual(self.quarantined("t7"), [])
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A), "d/p2.jpg": sha(B)})

    def test_clock_rollback_does_not_revive_delete(self):
        rows = []
        delete = ledger.add_row(rows, "delete", "p.jpg", "keeper.jpg", sha(A), len(A), "done")
        restore = ledger.add_row(rows, "restore", "p.jpg", "p.jpg", sha(A), len(A), "done")
        delete.update(seq=5, ts="2026-12-24T10:00:00")
        restore.update(seq=6, ts="2026-12-24T05:00:00")
        merged, _ = union.merge_ledgers([("t7", [delete]), ("master", [restore, delete])])
        self.assertEqual([row["op"] for row in merged], ["delete", "restore"])
        self.assertEqual(union.tombstones(merged), {})
        self.assertEqual(union.tombstones(list(reversed(merged))), {})

    def test_low_space_refuses_apply_before_saving_plans(self):
        self.put("master", "a.jpg", A)
        stat = shutil.disk_usage(self.base)
        with patch.object(union.shutil, "disk_usage",
                          side_effect=lambda root: stat._replace(free=len(A)) if root == self.r["t7"] else stat):
            self.assertEqual([a["kind"] for a in self.run_union(["master", "t7"], False)["actions"]], ["copy"])
            with self.assertRaisesRegex(OSError, "Insufficient space.*t7"):
                self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {})
        for vol in ("master", "t7"):
            self.assertFalse((self.r[vol] / "_index/union/plan.json").exists())
            self.assertFalse((self.r[vol] / "_index/union/journal.jsonl").exists())

    def test_edit_then_rename_replays_without_resurrecting_old_path(self):
        old, new = "x/p.jpg", "y/p.jpg"
        self.baseline(["master", "t7"], {old: A})
        self.put("master", old, B)
        plan = self.csv_plan("path,old_sha256,new_sha256", (old, sha(A), sha(B)))
        self.quiet(ledger.replace, plan, True)
        self.mv("master", old, new)
        self.assertEqual([a["kind"] for a in self.run_union(["master", "t7"])["actions"]], ["replace", "move"])
        for vol in ("master", "t7"):
            self.assertEqual(self.tree(vol), {new: sha(B)})
        self.assertEqual(self.quarantined("t7"), [f"{sha(A)[:8]}_p.jpg"])
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_offline_drive_replays_edit_rename_undo_and_rename(self):
        old, intermediate, new = "x/p.jpg", "y/p.jpg", "z/p.jpg"
        names = ["master", "t7", "euisuh"]
        self.baseline(names, {old: A})
        self.put("master", old, B)
        self.quiet(ledger.replace, self.csv_plan("path,old_sha256,new_sha256", (old, sha(A), sha(B))), True)
        for source, target in ((old, intermediate), (intermediate, old), (old, new)):
            self.mv("master", source, target)
            self.run_union(["master", "euisuh"])
        result = self.run_union(names)
        self.assertEqual(result["move_conflicts"], [])
        for name in names:
            self.assertEqual(self.tree(name), {new: sha(B)})
        self.assertEqual(self.run_union(names)["actions"], [])

    def test_offline_drive_replays_replacement_chain_across_rename(self):
        old, new = "x/p.jpg", "y/p.jpg"
        names = ["master", "t7", "euisuh"]
        self.baseline(names, {old: A})
        for rel, before, after in ((old, A, B), (new, B, N)):
            self.put("master", rel, after)
            plan = self.csv_plan("path,old_sha256,new_sha256", (rel, sha(before), sha(after)))
            self.quiet(ledger.replace, plan, True)
            if rel == old:
                self.mv("master", old, new)
                self.run_union(["master", "euisuh"])
        result = self.run_union(names)
        self.assertEqual(result["move_conflicts"], [])
        for name in names:
            self.assertEqual(self.tree(name), {new: sha(N)})
        self.assertEqual(self.quarantined("t7"), [f"{sha(A)[:8]}_p.jpg"])
        self.assertCountEqual(self.quarantined("euisuh"), [f"{sha(A)[:8]}_p.jpg", f"{sha(B)[:8]}_p.jpg"])
        self.assertEqual(self.run_union(names)["actions"], [])

    def test_offline_drive_replays_replacement_across_backup_rename(self):
        old, new = "x/p.jpg", "y/p.jpg"
        names = ["master", "t7", "euisuh"]
        self.baseline(names, {old: A})
        self.put("master", old, B)
        with patch.object(ledger, "now", return_value="2026-12-24T10:00:00Z"):
            self.quiet(ledger.replace, self.csv_plan("path,old_sha256,new_sha256", (old, sha(A), sha(B))), True)
        self.run_union(["master", "t7"])
        self.mv("t7", old, new)
        with patch.object(union, "now", return_value="2026-12-24T05:00:00Z"):
            self.run_union(["master", "t7"])
        self.put("master", new, N)
        with patch.object(ledger, "now", return_value="2026-12-24T01:00:00Z"):
            self.quiet(ledger.replace, self.csv_plan("path,old_sha256,new_sha256", (new, sha(B), sha(N))), True)
        self.run_union(names)
        for name in names:
            self.assertEqual(self.tree(name), {new: sha(N)})
        self.assertEqual(self.run_union(names)["actions"], [])

    def test_restore_uses_delete_receipt_and_keeps_other_quarantine_copy(self):
        path = "d/p.jpg"
        self.put("master", path, A)
        self.put("master", "keeper.jpg", A)
        q = self.r["master"] / "_index/quarantine" / f"{sha(A)[:8]}_p.jpg"
        q.parent.mkdir()
        q.write_bytes(A)
        self.quiet(ledger.delete, self.csv_plan("path,keeper", (path, "keeper.jpg")), True)
        self.quiet(ledger.restore, path, sha(A).upper(), True)
        self.assertEqual(self.quarantined("master"), [q.name])
        self.assertEqual(self.tree("master")[path], sha(A))

    def test_restore_can_resume_on_either_side_of_the_move(self):
        for after_move in (False, True):
            with self.subTest(after_move=after_move):
                old = f"d/{after_move}.jpg"
                self.put("master", old, A)
                self.put("master", "keeper.jpg", A)
                self.quiet(ledger.delete, self.csv_plan("path,keeper", (old, "keeper.jpg")), True)
                move = ledger.move_exclusive

                def crash(source, dest, digest):
                    if after_move:
                        move(source, dest, digest)
                    raise OSError("injected restore interruption")

                with patch.object(ledger, "move_exclusive", side_effect=crash):
                    with self.assertRaisesRegex(OSError, "injected restore interruption"):
                        self.quiet(ledger.restore, old, sha(A), True)
                self.assertNotIn((union.fold(old), sha(A)), union.tombstones(self.ledger("master")))
                self.quiet(ledger.restore, old, sha(A), True)
                self.assertEqual(self.tree("master")[old], sha(A))
                rows = [r for r in self.ledger("master") if r["op"] == "restore" and r["old_rel"] == old]
                self.assertEqual([r["master"] for r in rows], ["done"])
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master"), self.tree("t7"))

    def test_seeded_ledger_histories_converge_after_partial_sync_and_crash(self):
        for seed in range(6):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                old, new, keeper = (f"{seed}/{name}.jpg" for name in ("old", "new", "keeper"))
                original = rng.randbytes(64)
                edited = rng.randbytes(64)
                names = ["master", "t7", "euisuh"]
                self.baseline(names, {old: original, keeper: original})
                backup = rng.choice(names[1:])
                with patch.object(ledger, "now", return_value="2026-12-24T10:00:00Z") as clock:
                    self.quiet(ledger.delete, self.csv_plan("path,keeper", (old, keeper)), True)
                    self.run_union(["master", backup])
                    clock.return_value = "2026-12-24T05:00:00Z"
                    self.quiet(ledger.restore, old, sha(original), True)
                    if rng.choice((True, False)):
                        self.run_union(["master", backup])
                    self.put("master", old, edited)
                    plan = self.csv_plan("path,old_sha256,new_sha256", (old, sha(original), sha(edited)))
                    clock.return_value = "2026-12-24T01:00:00Z"
                    self.quiet(ledger.replace, plan, True)
                self.mv("master", old, new)
                rng.shuffle(names)
                with patch.object(union, "copy_new", side_effect=OSError("injected interruption")):
                    with self.assertRaisesRegex(OSError, "injected interruption"):
                        self.run_union(names)
                self.run_union(names)
                for vol in names:
                    self.assertEqual(self.tree(vol)[new], sha(edited))
                    self.assertEqual(self.tree(vol)[keeper], sha(original))
                    self.assertNotIn(old, self.tree(vol))
                    self.assertEqual(self.tree(vol), self.tree("master"))
                self.assertEqual(self.run_union(names)["actions"], [])

    def test_replace_old_to_new_keeps_old_in_quarantine(self):
        self.baseline(["master", "t7"], {"x/p.jpg": A})
        self.put("master", "x/p.jpg", B, STAMP + 100)  # the in-place edit
        plan = self.csv_plan("path,old_sha256,new_sha256", ("x/p.jpg", sha(A), sha(B)))
        self.quiet(ledger.replace, plan, False)
        self.assertEqual(len(self.ledger("master")), 0)  # dry run writes nothing
        self.quiet(ledger.replace, plan, True)
        res = self.run_union(["master", "t7"])
        self.assertEqual([a["kind"] for a in res["actions"]], ["replace"])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"x/p.jpg": sha(B)})  # no __from- copy anywhere
        self.assertEqual(self.quarantined("t7"), [f"{sha(A)[:8]}_p.jpg"])
        self.assertEqual(self.ledger("t7")[0]["t7"], "done")
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_replace_stale_drive_not_republished(self):
        self.baseline(["master", "t7"], {"x/p.jpg": A})
        self.put("master", "x/p.jpg", B, STAMP + 100)
        self.quiet(ledger.replace, self.csv_plan("path,old_sha256,new_sha256", ("x/p.jpg", sha(A), sha(B))), True)
        self.run_union(["master", "euisuh"])  # euisuh never saw the edit and holds nothing
        self.put("euisuh", "x/q.jpg", N)
        self.put("euisuh", "x/p.jpg", A)  # a stale copy turns up on another drive
        self.run_union(["master", "euisuh"])
        self.assertEqual(self.tree("master"), {"x/p.jpg": sha(B), "x/q.jpg": sha(N)})
        self.assertEqual(self.tree("euisuh"), self.tree("master"))
        self.assertEqual(self.quarantined("master"), [])

    def test_replace_crash_between_quarantine_and_copy(self):
        self.baseline(["master", "t7"], {"x/p.jpg": A})
        self.put("master", "x/p.jpg", B, STAMP + 100)
        self.quiet(ledger.replace, self.csv_plan("path,old_sha256,new_sha256", ("x/p.jpg", sha(A), sha(B))), True)
        real = union.copy_new

        def boom(src, dst, on_open=None):
            raise OSError("unplugged")

        with patch.object(union, "copy_new", boom), self.assertRaises(OSError):
            self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {})  # old is quarantined, new not yet there
        self.assertEqual(self.quarantined("t7"), [f"{sha(A)[:8]}_p.jpg"])
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"x/p.jpg": sha(B)})
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_ledger_new_columns_roundtrip_and_old_header_migration(self):
        head = "seq,ts,origin,op,old_rel,new_rel,sha256,size,master,euisuh,t7\n"
        (self.r["master"] / "_index/changes.csv").write_text(head + f"1,2026-12-01T00:00:00,master,move,a,b,{sha(A)},1,done,,\n")
        rows = self.ledger("master")
        self.assertEqual((rows[0]["new_sha256"], rows[0]["reason"]), ("", ""))
        regroup.wr(self.r["master"], "ledger", rows)  # nothing new in it: header stays the old one
        self.assertEqual((self.r["master"] / "_index/changes.csv").read_text().splitlines()[0], head.strip())
        ledger.add_row(rows, "replace", "a", "a", sha(A), 1, "done", sha(B), "in-place edit")
        regroup.wr(self.r["master"], "ledger", rows)
        text = (self.r["master"] / "_index/changes.csv").read_text()
        self.assertTrue(text.splitlines()[0].endswith(",t7,new_sha256,reason"))
        back = self.ledger("master")
        self.assertEqual((back[1]["op"], back[1]["new_sha256"], back[1]["reason"]), ("replace", sha(B), "in-place edit"))
        self.assertEqual(back[0]["new_sha256"], "")
        (self.r["euisuh"] / "_index/changes.csv").write_text(head)  # old-format drive merges with the new one
        self.put("master", "a", A)
        self.put("euisuh", "a", A)
        self.run_union(["master", "euisuh"])
        self.assertEqual(len(self.ledger("euisuh")), 2)

    def test_restore_voids_tombstone(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        self.quiet(ledger.delete, self.csv_plan("path,keeper", ("d/p2.jpg", "d/p1.jpg")), True)
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"d/p1.jpg": sha(A)})
        self.quiet(ledger.restore, "d/p2.jpg", sha(A), True)
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A), "d/p2.jpg": sha(A)})
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), self.tree("master"))
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_retire_idempotent_second_run_no_actions(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        self.raw_delete("master", "d/p2.jpg", "d/p1.jpg", A)
        self.run_union(["master", "t7"])
        for _ in range(2):
            self.assertEqual(self.run_union(["master", "t7"])["actions"], [])
        self.assertEqual(self.quarantined("t7"), [f"{sha(A)[:8]}_p2.jpg"])

    # review fixes: chains, move-then-retire, conflict names, extra columns
    def test_replace_chain_resolves_to_current_version(self):
        self.baseline(["master", "t7"], {"x/p.jpg": A})
        for i, data in enumerate((B, N)):
            old = (A, B)[i]
            self.put("master", "x/p.jpg", data, STAMP + 100 * (i + 1))
            self.quiet(ledger.replace, self.csv_plan("path,old_sha256,new_sha256", ("x/p.jpg", sha(old), sha(data))), True)
        self.run_union(["master", "t7"])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"x/p.jpg": sha(N)})
        self.assertEqual(self.quarantined("t7"), [f"{sha(A)[:8]}_p.jpg"])
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])
        self.put("euisuh", "x/p.jpg", B)  # a drive that stopped at the middle version
        self.run_union(["master", "euisuh"])
        self.assertEqual(self.tree("euisuh"), {"x/p.jpg": sha(N)})
        self.assertEqual(self.quarantined("euisuh"), [f"{sha(B)[:8]}_p.jpg"])

    def test_confirmed_replacement_can_return_to_an_earlier_version(self):
        rel = "x/p.jpg"
        self.baseline(["master", "t7", "euisuh"], {rel: A})
        for old, new in ((A, B), (B, A), (A, B)):
            self.put("master", rel, new)
            replace_plan = self.csv_plan("path,old_sha256,new_sha256", (rel, sha(old), sha(new)))
            self.quiet(ledger.replace, replace_plan, True)
            self.run_union(["master", "t7"])
            self.assertEqual(self.tree("t7"), {rel: sha(new)})
        self.run_union(["master", "euisuh"])
        self.assertEqual(self.tree("euisuh"), {rel: sha(B)})
        self.assertEqual(self.run_union(["master", "t7", "euisuh"])["actions"], [])

    def test_conflicting_replacement_origins_cannot_form_a_cycle(self):
        rel = "x/p.jpg"
        self.put("master", rel, A)
        self.put("t7", rel, B)
        rows = []
        ledger.add_row(rows, "replace", rel, rel, sha(B), len(A), "done", sha(A))
        row = ledger.add_row(rows, "replace", rel, rel, sha(A), len(B), "", sha(B))
        row.update(origin="t7", t7="done")
        regroup.wr(self.r["master"], "ledger", rows[:1])
        regroup.wr(self.r["t7"], "ledger", rows[1:])
        with self.assertRaisesRegex(ValueError, "replacement cycle"):
            self.run_union(["master", "t7"])
        self.assertEqual(self.tree("master"), {rel: sha(A)})
        self.assertEqual(self.tree("t7"), {rel: sha(B)})
        self.assertEqual(self.quarantined("t7"), [])

    def test_retire_of_a_pending_move_destination(self):
        self.baseline(["master", "t7"], {"d/p.jpg": A, "d/k.jpg": A})
        self.mv("master", "d/p.jpg", "d/q.jpg")
        self.raw_delete("master", "d/q.jpg", "d/k.jpg", A)
        self.run_union(["master", "t7"])
        for v in ("master", "t7"):
            self.assertEqual(self.tree(v), {"d/k.jpg": sha(A)})
        self.assertEqual(self.run_union(["master", "t7"])["actions"], [])

    def test_tombstone_on_generated_conflict_name_is_honoured(self):
        self.put("master", "x/p.jpg", A)
        self.put("t7", "x/p.jpg", B)
        self.raw_delete("master", f"x/p__from-master-{sha(A)[:8]}.jpg", "x/p.jpg", A)
        self.run_union(["master", "t7"])
        self.assertEqual(self.tree("t7"), {"x/p.jpg": sha(B)})

    def test_unknown_ledger_columns_survive_read_write(self):
        head = "seq,ts,origin,op,old_rel,new_rel,sha256,size,master,euisuh,t7,future\n"
        (self.r["master"] / "_index/changes.csv").write_text(head + f"1,2026-12-01T00:00:00,master,move,a,b,{sha(A)},1,done,,,x1\n")
        rows = self.ledger("master")
        ledger.add_row(rows, "replace", "a", "a", sha(A), 1, "done", sha(B), "in-place edit")
        regroup.wr(self.r["master"], "ledger", rows)
        lines = (self.r["master"] / "_index/changes.csv").read_text().splitlines()
        self.assertTrue(lines[0].endswith(",t7,new_sha256,reason,future"), lines[0])
        self.assertEqual([r["future"] for r in self.ledger("master")], ["x1", ""])

    # ledger CLI
    def conf(self):
        conf = self.base / "config.toml"
        conf.write_text("[roots]\n" + "".join(f'{k} = "{v}"\n' for k, v in self.r.items())
                        + "[approved_volumes]\n" + "".join(f'{k} = "{v}"\n' for k, v in self.cfg["approved_volumes"].items())
                        + f'[paths]\nindex_db = "{self.cfg["paths"]["index_db"]}"\n')
        return str(conf)

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = cli.main(["--config", self.conf(), *args])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_cli_ledger_delete_dry_run_then_apply(self):
        self.baseline(["master", "t7"], {"d/p1.jpg": A, "d/p2.jpg": A})
        plan = self.csv_plan("path,keeper,reason", ("d/p2.jpg", "d/p1.jpg", "exact-dup"))
        code, text = self.run_cli("ledger-delete", "--plan", str(plan))
        self.assertEqual(code, 0)
        self.assertIn("WOULD DELETE d/p2.jpg", text)
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A), "d/p2.jpg": sha(A)})
        self.assertEqual(self.ledger("master"), [])
        code, text = self.run_cli("ledger-delete", "--plan", str(plan), "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A)})
        self.assertEqual(self.quarantined("master"), [f"{sha(A)[:8]}_p2.jpg"])
        [row] = self.ledger("master")
        self.assertEqual((row["op"], row["old_rel"], row["new_rel"], row["sha256"], row["master"], row["t7"], row["reason"]),
                         ("delete", "d/p2.jpg", "d/p1.jpg", sha(A), "done", "", "exact-dup"))
        self.assertEqual(self.tree("t7"), {"d/p1.jpg": sha(A), "d/p2.jpg": sha(A)})  # other drives follow via union
        code, text = self.run_cli("ledger-delete", "--plan", str(plan), "--apply")  # rerun is safe
        self.assertEqual(code, 1)
        self.assertEqual(len(self.ledger("master")), 1)

    def test_cli_ledger_delete_refuses_bad_keeper(self):
        self.put("master", "d/p1.jpg", B)
        self.put("master", "d/p2.jpg", A)
        self.put("master", "d/p3.jpg", A)
        plan = self.csv_plan("path,keeper", ("d/p2.jpg", "d/p1.jpg"), ("d/p3.jpg", "d/p3.jpg"), ("d/p3.jpg", "d/nope.jpg"))
        code, text = self.run_cli("ledger-delete", "--plan", str(plan), "--apply")
        self.assertEqual(code, 1)
        self.assertEqual(text.count("SKIP"), 3)
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(B), "d/p2.jpg": sha(A), "d/p3.jpg": sha(A)})
        self.assertEqual(self.ledger("master"), [])

    def test_quarantine_size_line_and_unreadable_tree(self):
        self.put("master", "d/p1.jpg", A)
        self.put("t7", "d/p1.jpg", A)
        q = self.r["t7"] / "_index/quarantine/x"
        q.mkdir(parents=True)
        (q / "f").write_bytes(b"12345")
        self.assertEqual(union.quarantine_size(q.parent), 5)
        self.assertIsNone(union.quarantine_size(q.parent / "missing"))
        self.assertIn("quarantine t7: 0.00 GB in", self.run_union(["master", "t7"], apply=False)["stdout"])
        with patch.object(union, "quarantine_size", return_value=None):
            self.assertIn("quarantine t7: size unknown in", self.run_union(["master", "t7"])["stdout"])

    def test_cli_ledger_delete_skips_planned_sha_mismatch(self):
        self.put("master", "d/p1.jpg", A)
        self.put("master", "d/p2.jpg", A)
        plan = self.csv_plan("path,keeper,sha256", ("d/p2.jpg", "d/p1.jpg", sha(B)))
        code, text = self.run_cli("ledger-delete", "--plan", str(plan), "--apply")
        self.assertEqual(code, 1)
        self.assertIn("SKIP    d/p2.jpg: keeper or planned sha256 differs", text)
        self.assertEqual(self.tree("master"), {"d/p1.jpg": sha(A), "d/p2.jpg": sha(A)})

    def test_cli_ledger_replace_and_restore(self):
        self.put("master", "x/p.jpg", B)
        plan = self.csv_plan("path,old_sha256,new_sha256", ("x/p.jpg", sha(A), sha(B)), ("x/p.jpg", sha(A), sha(N)))
        code, text = self.run_cli("ledger-replace", "--plan", str(plan), "--apply")
        self.assertEqual(code, 1)  # second row: file does not hash to new_sha256
        [row] = self.ledger("master")
        self.assertEqual((row["op"], row["sha256"], row["new_sha256"], row["master"]), ("replace", sha(A), sha(B), "done"))
        code, text = self.run_cli("ledger-replace", "--plan", str(plan), "--apply")
        self.assertIn("already in ledger", text)
        self.assertEqual(len(self.ledger("master")), 1)
        self.put("master", "d/p1.jpg", A)
        self.put("master", "d/p2.jpg", A)
        self.run_cli("ledger-delete", "--plan", str(self.csv_plan("path,keeper", ("d/p2.jpg", "d/p1.jpg"))), "--apply")
        code, text = self.run_cli("ledger-restore", "--path", "d/p2.jpg", "--sha256", sha(A))
        self.assertIn("WOULD RESTORE", text)
        self.assertNotIn("d/p2.jpg", self.tree("master"))
        self.run_cli("ledger-restore", "--path", "d/p2.jpg", "--sha256", sha(A), "--apply")
        self.assertEqual(self.tree("master")["d/p2.jpg"], sha(A))
        self.assertEqual(self.ledger("master")[-1]["op"], "restore")


if __name__ == "__main__":
    unittest.main()
