"""orient-review / orient-apply on temporary volumes (real exiftool on a tiny JPEG; skipped without it)."""

import base64
import contextlib
import csv
import hashlib
import io
import json
import os
import stat
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from unittest import mock

from phototools import cli, orient_fix, regroup, union

JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4z"
    "NDL/2wBDAQkJCQwLDBgNDRgyIRwhMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjIyMjL/wAARCAAGAAgDASIAAhEB"
    "AxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS"
    "0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKz"
    "tLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgEC"
    "BAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpj"
    "ZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6"
    "/9oADAMBAAIRAxEAPwDkKKKK8U/TD//Z")

class Crash(BaseException):
    """A kill: not caught by `except Exception` cleanups."""


REL = "2005/2005-06-04 시카고/a.jpg"


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


@unittest.skipUnless(shutil.which("exiftool"), "exiftool not installed")
class OrientFix(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.m = self.base / "m" / "98_photo"
        (self.m / "_index").mkdir(parents=True)
        (self.m / "_index" / "VOLUME_ID").write_text("name=master\nuuid=mmmmmmmm-0000\n")
        self.f = self.m / REL
        self.f.parent.mkdir(parents=True)
        self.f.write_bytes(JPEG)
        self.old = sha(self.f)
        self.db = self.base / "local" / "photos.db"
        self.cfg = {"roots": {"master": self.m}, "paths": {"index_db": self.db},
                    "approved_volumes": {"master": "mmmmmmmm-0000"}}

    def decisions(self, *rows, head="path,sha256,action,rotation"):
        p = self.base / "orient_decisions.csv"
        p.write_text("\n".join([head, *rows]) + "\n", encoding="utf-8")
        return p

    def run_apply(self, p, do=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bad = orient_fix.apply(self.cfg, p, do)
        return bad, out.getvalue()

    def test_recovery_refuses_malformed_paths_and_digests(self):
        protected = self.base / "original.jpg"
        protected.write_bytes(JPEG)
        self.f.unlink()
        row = {"path": REL, "old_sha256": self.old, "new_sha256": "", "status": "started",
               "quarantine": "original.jpg", "rotation": "cw90"}
        qdir, _ = orient_fix.dirs(self.m, create=True)
        for fields in ({"quarantine": str(protected)}, {"quarantine": "../original.jpg"},
                       {"old_sha256": "../../../" + self.old}, {"new_sha256": "invalid"}):
            with self.subTest(fields=fields):
                with mock.patch.object(orient_fix, "journal_rows", return_value=[{**row, **fields}]):
                    self.assertEqual(orient_fix.recover(self.cfg, self.m, True), (0, 1))
        qdir.rmdir()
        qdir.symlink_to(self.base, target_is_directory=True)
        with mock.patch.object(orient_fix, "journal_rows", return_value=[row]):
            self.assertEqual(orient_fix.recover(self.cfg, self.m, True), (0, 1))
        self.assertFalse(self.f.exists())
        self.assertEqual(protected.read_bytes(), JPEG)

    def test_parse_decisions(self):
        s = "a" * 64
        p = self.decisions(f'"{REL}",{s},accept,cw90', f"b.jpg,{s},flip,cw90", f"c.jpg,{s},keep,cw90",
                           f"d.jpg,{s},flip,180", f"e.jpg,{s},maybe,cw90", f"f.jpg,short,accept,cw90")
        rows, errors = orient_fix.read_decisions(p)
        self.assertEqual([(r["path"], r["rotation"]) for r in rows], [(REL, "cw90"), ("b.jpg", "ccw90")])
        self.assertEqual(len(errors), 3)
        with self.assertRaises(ValueError):
            orient_fix.read_decisions(self.decisions("x,y", head="path,foo"))

    def test_sha_mismatch_refused(self):
        bad, text = self.run_apply(self.decisions(f"{REL},{'0' * 64},accept,cw90"))
        self.assertEqual(bad, 1)
        self.assertIn("sha256 differs", text)
        self.assertEqual(sha(self.f), self.old)
        self.assertFalse((self.m / "_index" / "quarantine").exists())

    def test_dry_run_changes_nothing(self):
        bad, text = self.run_apply(self.decisions(f"{REL},{self.old},accept,cw90"), do=False)
        self.assertEqual(bad, 0)
        self.assertIn("WOULD EDIT", text)
        self.assertEqual(sha(self.f), self.old)
        self.assertFalse((self.m / "_index" / "orient_journal.csv").exists())

    def test_apply_quarantines_first_and_logs(self):
        bad, _ = self.run_apply(self.decisions(f"{REL},{self.old},flip,ccw90"))  # flip ccw90 -> cw90 -> tag 6
        self.assertEqual(bad, 0)
        self.assertEqual(orient_fix.tag_of(self.f), "6")
        new = sha(self.f)
        self.assertNotEqual(new, self.old)
        [q] = list((self.m / "_index" / "quarantine").iterdir())
        self.assertEqual(sha(q), self.old)  # original bytes kept
        [led] = regroup.rd(self.m, "ledger")
        self.assertEqual((led["op"], led["old_rel"], led["sha256"], led["new_sha256"], led["master"]), ("replace", REL, self.old, new, "done"))
        self.assertEqual([(r["status"], r["old_sha256"], r["new_sha256"], r["tag_after"]) for r in orient_fix.journal_rows(self.m)],
                         [("started", self.old, "", ""), ("edited", self.old, new, "6"),
                          ("ledgered", self.old, new, "6"), ("done", self.old, new, "6")])
        self.assertIn(("modified", REL, new), [(r["op"], r["rel"], r["sha256"]) for r in regroup.rd(self.m, "pending")])
        # tag-only edit: a second apply with the old sha is refused
        bad, text = self.run_apply(self.decisions(f"{REL},{self.old},accept,cw90"))
        self.assertEqual(bad, 1)

    def test_undo_restores_original_and_logs_reverse(self):
        self.run_apply(self.decisions(f"{REL},{self.old},accept,cw90"))
        new = sha(self.f)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(orient_fix.undo(self.cfg, True), 0)
        self.assertEqual(sha(self.f), self.old)
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "undone")
        led = regroup.rd(self.m, "ledger")
        self.assertEqual([(r["op"], r["sha256"], r["new_sha256"]) for r in led],
                         [("replace", self.old, new), ("replace", new, self.old), ("restore", self.old, "")])
        self.assertEqual({k[1] for k in union.tombstones(led)}, {new})  # only the edited version stays dead: no ping-pong
        # undone content is not re-applied, a second undo does nothing
        bad, text = self.run_apply(self.decisions(f"{REL},{self.old},accept,cw90"))
        self.assertIn("undone", text)
        with contextlib.redirect_stdout(io.StringIO()) as o:
            orient_fix.undo(self.cfg, True)
        self.assertEqual(sha(self.f), self.old)

    # ---- hardening: exclusive quarantine, lock, swap, crash recovery
    def crash_at(self, name):
        def hook(n):
            if n == name:
                raise Crash(n)
        return mock.patch.object(orient_fix, "step", hook)

    def qfile(self):
        return self.m / "_index" / "quarantine" / f"{self.old[:8]}_orient_a.jpg"

    def dec(self, act="accept"):
        return self.decisions(f"{REL},{self.old},{act},cw90")

    def test_existing_quarantine_file_never_overwritten(self):
        self.qfile().parent.mkdir(parents=True)
        self.qfile().write_bytes(b"someone else")
        self.assertEqual(self.run_apply(self.dec())[0], 0)
        self.assertEqual(self.qfile().read_bytes(), b"someone else")  # untouched; ours got the next free name
        names = sorted(p.name for p in self.qfile().parent.iterdir())
        self.assertEqual(len(names), 2)
        self.assertEqual(sha(self.qfile().parent / orient_fix.journal_rows(self.m)[-1]["quarantine"]), self.old)

    def test_existing_matching_quarantine_is_reused(self):
        self.qfile().parent.mkdir(parents=True)
        self.qfile().write_bytes(JPEG)
        self.assertEqual(self.run_apply(self.dec())[0], 0)
        self.assertEqual(orient_fix.tag_of(self.f), "6")
        self.assertEqual(self.qfile().read_bytes(), JPEG)

    def test_lock_blocks_second_writer_and_is_not_auto_broken(self):
        with orient_fix.writer_lock(self.m):
            with self.assertRaises(OSError):
                self.run_apply(self.dec())
            with self.assertRaises(OSError):
                orient_fix.undo(self.cfg, True)
            self.assertTrue((self.m / "_index" / "orient.lock").exists())
            self.assertEqual(sha(self.f), self.old)
            self.assertEqual(self.run_apply(self.dec(), do=False)[0], 0)  # dry run needs no lock

    def test_lock_released_after_run(self):
        self.run_apply(self.dec())
        self.assertFalse((self.m / "_index" / "orient.lock").exists())

    def test_media_changed_before_swap_is_left_alone(self):
        def hook(n):
            if n == "before-swap":
                self.f.write_bytes(JPEG + b"\0")
        with mock.patch.object(orient_fix, "step", hook):
            bad, text = self.run_apply(self.dec())
        self.assertEqual(bad, 1)
        self.assertEqual(self.f.read_bytes(), JPEG + b"\0")
        self.assertEqual(regroup.rd(self.m, "ledger"), [])
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "aborted-conflict")
        self.assertEqual([p.name for p in self.f.parent.iterdir()], ["a.jpg"])  # changed file is back at its path
        self.assertEqual(list((self.m / "_index" / "quarantine").iterdir()), [])

    def test_original_untouched_until_swap(self):
        seen = []
        def hook(n):
            if n == "before-swap":
                seen.append((sha(self.f), sorted(p.name for p in self.f.parent.iterdir())))
        with mock.patch.object(orient_fix, "step", hook):
            self.run_apply(self.dec())
        self.assertEqual(seen, [(self.old, ["a.jpg"])])  # temp is not beside the media
        self.assertEqual(self.run_apply(self.dec("accept"))[0], 1)  # (already edited: sha differs)

    def test_fsync_barriers(self):
        calls = []
        with mock.patch.object(orient_fix, "fsync_file", lambda p: calls.append(("f", Path(p).name))), \
             mock.patch.object(orient_fix, "fsync_dir", lambda p: calls.append(("d", Path(p).name))):
            self.run_apply(self.dec())
        names = [n for _, n in calls]
        self.assertIn(("d", "quarantine"), calls)
        self.assertIn(("d", "_index"), calls)        # changes.csv replaced: its directory is synced too
        self.assertTrue(any(n.endswith(".orient-tmp") for n in names))  # temp file before the swap
        self.assertIn(("d", "2005-06-04 시카고"), calls)           # media dir after the swap
        self.assertIn(("f", "changes.csv"), calls)

    def test_crash_before_swap_recovers_clean(self):
        with self.crash_at("before-swap"), self.assertRaises(Crash):
            self.run_apply(self.dec())
        self.assertEqual(sha(self.f), self.old)
        with contextlib.redirect_stdout(io.StringIO()):
            orient_fix.recover(self.cfg, self.m, True)
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "aborted")
        self.assertEqual([p.name for p in self.f.parent.iterdir()], ["a.jpg"])
        self.assertEqual(self.run_apply(self.dec())[0], 0)  # and the edit can simply be redone
        self.assertEqual(orient_fix.tag_of(self.f), "6")

    def test_crash_after_swap_rerun_writes_ledger(self):
        with self.crash_at("after-swap"), self.assertRaises(Crash):
            self.run_apply(self.dec())
        new = sha(self.f)
        self.assertNotEqual(new, self.old)
        self.assertEqual(regroup.rd(self.m, "ledger"), [])
        bad, text = self.run_apply(self.dec())  # same decisions again: recover first, then the sha mismatch skip
        self.assertIn("RECOVER", text)
        [led] = regroup.rd(self.m, "ledger")
        self.assertEqual((led["sha256"], led["new_sha256"]), (self.old, new))
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "done")
        self.assertIn(("modified", REL), [(r["op"], r["rel"]) for r in regroup.rd(self.m, "pending")])

    def test_crash_after_ledger_does_not_duplicate_rows(self):
        with self.crash_at("after-ledger"), self.assertRaises(Crash):
            self.run_apply(self.dec())
        with contextlib.redirect_stdout(io.StringIO()):
            orient_fix.recover(self.cfg, self.m, True)
        self.assertEqual(len(regroup.rd(self.m, "ledger")), 1)
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "done")

    def undo_quiet(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return orient_fix.undo(self.cfg, True)

    def test_undo_after_crash_before_ledger_needs_no_reverse_rows(self):
        with self.crash_at("after-swap"), self.assertRaises(Crash):
            self.run_apply(self.dec())
        self.assertEqual(self.undo_quiet(), 0)  # journal state "edited"
        self.assertEqual(sha(self.f), self.old)
        self.assertEqual(regroup.rd(self.m, "ledger"), [])

    def test_undo_crash_after_restore_then_resume(self):
        self.run_apply(self.dec())
        new = sha(self.f)
        with self.crash_at("after-restore"), self.assertRaises(Crash):
            self.undo_quiet()
        self.assertEqual(sha(self.f), self.old)
        self.assertEqual(len(regroup.rd(self.m, "ledger")), 1)  # reverse rows missing
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "restored")
        self.assertEqual(self.undo_quiet(), 0)
        led = regroup.rd(self.m, "ledger")
        self.assertEqual([(r["op"], r["sha256"]) for r in led], [("replace", self.old), ("replace", new), ("restore", self.old)])
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "undone")
        self.assertEqual(self.undo_quiet(), 0)
        self.assertEqual(len(regroup.rd(self.m, "ledger")), 3)

    def test_undo_crash_between_reverse_rows_then_resume(self):
        self.run_apply(self.dec())
        with self.crash_at("after-reverse-replace"), self.assertRaises(Crash):
            self.undo_quiet()
        self.assertEqual([r["op"] for r in regroup.rd(self.m, "ledger")], ["replace", "replace"])
        self.assertEqual(self.undo_quiet(), 0)
        self.assertEqual([r["op"] for r in regroup.rd(self.m, "ledger")], ["replace", "replace", "restore"])
        self.assertEqual(sha(self.f), self.old)

    def test_third_writer_after_aside_is_never_replaced(self):
        def hook(n):
            if n == "after-aside":
                self.f.write_bytes(b"third writer")
        with mock.patch.object(orient_fix, "step", hook):
            bad, text = self.run_apply(self.dec())
        self.assertEqual(bad, 1)
        self.assertEqual(self.f.read_bytes(), b"third writer")
        j = orient_fix.journal_rows(self.m)[-1]
        self.assertEqual(j["status"], "conflict")
        self.assertEqual(sha(self.m / "_index" / "quarantine" / j["quarantine"]), self.old)
        [t] = list((self.m / "_index" / "orient_tmp").iterdir())  # the edited copy is kept
        self.assertTrue(t.name.endswith(".orient-tmp"))
        self.assertEqual(regroup.rd(self.m, "ledger"), [])

    def test_crash_after_aside_recovers_by_installing_the_copy(self):
        with self.crash_at("after-aside"), self.assertRaises(Crash):
            self.run_apply(self.dec())
        self.assertFalse(self.f.exists())
        bad, text = self.run_apply(self.dec())
        self.assertIn("install the edited copy", text)
        self.assertEqual(orient_fix.tag_of(self.f), "6")
        self.assertEqual(len(regroup.rd(self.m, "ledger")), 1)
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "done")

    def test_crash_after_aside_without_copy_puts_original_back(self):
        with self.crash_at("after-aside"), self.assertRaises(Crash):
            self.run_apply(self.dec())
        for t in (self.m / "_index" / "orient_tmp").iterdir():
            t.unlink()
        bad, text = self.run_apply(self.decisions("z.jpg," + "0" * 64 + ",keep,cw90"))  # recovery only
        self.assertIn("put the original back", text)
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "aborted")
        self.assertEqual(sha(self.f), self.old)

    def test_dir_fsync_failure_after_swap_is_only_a_warning(self):
        real = os.fsync
        def flaky(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError("fsync on a directory")
            return real(fd)
        with mock.patch("os.fsync", flaky):
            bad, text = self.run_apply(self.dec())
        self.assertEqual(bad, 0)
        self.assertIn("warning: fsync", text)
        self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "done")
        self.assertEqual(regroup.rd(self.m, "ledger")[0]["new_sha256"], sha(self.f))

    def test_works_without_hard_links(self):
        with mock.patch("os.link", side_effect=OSError("no hard links on exFAT")):
            self.assertEqual(self.run_apply(self.dec())[0], 0)
            self.assertEqual(self.undo_quiet(), 0)
        self.assertEqual(sha(self.f), self.old)

    def test_mtime_kept_in_both_directions(self):
        os.utime(self.f, (1_100_000_000, 1_100_000_000))
        self.run_apply(self.dec())
        self.assertEqual(int(self.f.stat().st_mtime), 1_100_000_000)
        self.assertEqual(int(self.qfile().stat().st_mtime), 1_100_000_000)
        self.undo_quiet()
        self.assertEqual(int(self.f.stat().st_mtime), 1_100_000_000)

    def test_apply_finishes_an_interrupted_undo(self):
        for point, last in (("after-restore", "restored"), ("after-reverse-replace", "restored")):
            with self.subTest(point):
                self.setUp()
                self.run_apply(self.dec())
                with self.crash_at(point), self.assertRaises(Crash):
                    self.undo_quiet()
                self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], last)
                bad, text = self.run_apply(self.decisions("x,y,keep,cw90".replace("x,y", "z.jpg," + "0" * 64)))
                self.assertIn("finish the interrupted undo", text)
                self.assertEqual([r["op"] for r in regroup.rd(self.m, "ledger")], ["replace", "replace", "restore"])
                self.assertEqual(orient_fix.journal_rows(self.m)[-1]["status"], "undone")
                self.assertEqual(sha(self.f), self.old)

    def test_review_writes_only_the_sheet(self):
        od = self.base / "orient"
        od.mkdir()
        rows = [(1, REL, 3, 0.7), (2, "2012/x.jpg", 1, 0.7), (3, "2005/y.jpg", 0, 0.7), (4, "2005/z.jpg", 2, 0.95)]
        with (od / "scan.csv").open("w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows(rows)
        (od / "applied.csv").write_text("master,2005/z.jpg,ok,1,3,a,b,\n", encoding="utf-8")
        before = sorted(p.name for p in self.f.parent.iterdir())
        out = self.base / "reports" / "sheet.html"
        with contextlib.redirect_stdout(io.StringIO()):
            n = orient_fix.review(self.cfg, od, out)
        self.assertEqual(n, 1)  # 2012 too new, class 0 not sideways, z applied
        page = out.read_text(encoding="utf-8")
        self.assertIn(self.old, page)
        self.assertIn("cw90", page)
        self.assertEqual(sorted(p.name for p in self.f.parent.iterdir()), before)
        self.assertEqual(sha(self.f), self.old)

    def test_review_follows_regrouped_file(self):
        import sqlite3
        db = sqlite3.connect(self.db) if self.db.parent.mkdir(parents=True) is None else None
        db.execute("create table file(rel_nfc, sha256)")
        db.execute("insert into file values(?,?)", (REL, self.old))
        db.commit()
        od = self.base / "orient"
        od.mkdir()
        (od / "scan.csv").write_text("1,2005/2005-Q3 Dump/a.jpg,1,0.6\n", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(orient_fix.review(self.cfg, od, self.base / "s.html"), 1)
        self.assertIn("시카고", (self.base / "s.html").read_text(encoding="utf-8"))

    def test_cli_dry_run(self):
        conf = self.base / "config.toml"
        conf.write_text(f'[roots]\nmaster = "{self.m}"\n[paths]\nindex_db = "{self.db}"\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--config", str(conf), "orient-apply", "--decisions", str(self.decisions(f"{REL},{self.old},accept,cw90"))])
        self.assertEqual(code, 0)
        self.assertIn("dry run", out.getvalue())


class ReviewExport(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "needs Node to exercise the review page JavaScript")
    def test_first_tile_exports_its_own_path_sha_and_action(self):
        tiles = [{"p": f"photo,{i}.jpg", "s": str(i) * 64, "r": "cw90", "c": 1} for i in range(1, 4)]
        script = orient_fix.PAGE.split("<script>")[1].split("</script>")[0].replace("__PAGE__", "3")
        dom = """
const elements = new Map();
function element() {
    return {children: [], style: {}, appendChild(child) { this.children.push(child); },
            remove() {}, click() {}, set id(id) { elements.set(id, this); }};
}
global.document = {
    body: element(),
    getElementById(id) {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
    },
    createElement: element,
    createTextNode(text) { return text; }
};
global.Blob = class { constructor(parts) { console.log(parts.join("")); } };
global.URL = {createObjectURL() { return "blob:csv"; }};
"""
        setup = "document.getElementById('d').textContent = " + json.dumps(json.dumps(tiles)) + ";"
        select = "document.getElementById('t0').children[3].children[0].onchange();"
        export = "document.getElementById('exp').onclick();"
        result = subprocess.run(["node"], input="\n".join((dom, setup, script, select, export)),
                                capture_output=True, text=True, check=True)
        self.assertEqual(list(csv.reader(result.stdout.lstrip("\ufeff").strip().splitlines())),
                         [["path", "sha256", "action", "rotation"],
                          ["photo,1.jpg", "1" * 64, "accept", "cw90"]])


class MoveAsideRace(unittest.TestCase):
    def test_dest_appearing_after_free_check_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            src, dest = Path(d, "src.jpg"), Path(d, "dest.jpg")
            src.write_bytes(b"ORIGINAL")
            dest.write_bytes(b"THIRD-WRITER")  # appeared in the window after a free-check
            with mock.patch("os.path.lexists", return_value=False):  # the old check-then-rename saw 'free'
                with self.assertRaises(FileExistsError):
                    orient_fix.move_aside(src, dest)
            self.assertEqual(dest.read_bytes(), b"THIRD-WRITER")
            self.assertEqual(src.read_bytes(), b"ORIGINAL")

    def test_move_aside_moves_when_free(self):
        with tempfile.TemporaryDirectory() as d:
            src, dest = Path(d, "src.jpg"), Path(d, "dest.jpg")
            src.write_bytes(b"ORIGINAL")
            orient_fix.move_aside(src, dest)
            self.assertEqual(dest.read_bytes(), b"ORIGINAL")
            self.assertFalse(src.exists())


@unittest.skipUnless(shutil.which("exiftool"), "needs exiftool")
class ThumbnailPointerTags(unittest.TestCase):
    def test_orientation_edit_with_embedded_thumbnail_keeps_other_tags_equal(self):
        with tempfile.TemporaryDirectory() as d:
            a, thumb, b = Path(d, "a.jpg"), Path(d, "t.jpg"), Path(d, "b.jpg")
            a.write_bytes(JPEG)
            thumb.write_bytes(JPEG)
            orient_fix.exiftool(f"-ThumbnailImage<={thumb}", "-overwrite_original", str(a))
            orient_fix.exiftool("-o", str(b), "-Orientation#=6", str(a))
            self.assertEqual(orient_fix.tag_of(b), "6")
            self.assertEqual(orient_fix.other_tags(a), orient_fix.other_tags(b))  # offset pointer moved, payload same

    def test_changed_thumbnail_payload_is_detected(self):
        with tempfile.TemporaryDirectory() as d:
            a, b, thumb = Path(d, "a.jpg"), Path(d, "b.jpg"), Path(d, "t.jpg")
            a.write_bytes(JPEG)
            thumb.write_bytes(JPEG)
            orient_fix.exiftool(f"-ThumbnailImage<={thumb}", "-overwrite_original", str(a))
            b.write_bytes(a.read_bytes())
            orient_fix.exiftool("-ThumbnailImage=", "-overwrite_original", str(b))
            self.assertNotEqual(orient_fix.other_tags(a), orient_fix.other_tags(b))


if __name__ == "__main__":
    unittest.main()
