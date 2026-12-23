"""Ingest: original names, printed results, RECOPY on stale db rows, --delete-source, grouping."""

import contextlib
from datetime import datetime, timezone
import errno
import hashlib
import io
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch

from phototools import db, ingest, regroup, sync
from tests.test_orient_fix import JPEG

STAMP = 1_714_730_400  # 2024-05-03


class Ingest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.vols = self.base / "Volumes"
        self.root = self.vols / "WD" / "98_photo"
        (self.root / "_index").mkdir(parents=True)
        (self.root / "_index/VOLUME_ID").write_text("name=master\nuuid=m-uuid\n")
        self.src = self.base / "card"
        self.src.mkdir()
        self.dbp = self.base / "home/index/photos.db"
        self.conf = self.base / "config.toml"
        self.conf.write_text(f'[discovery]\nvolumes_dir = "{self.vols}"\n[paths]\nindex_db = "{self.dbp}"\n'
                             '[grouping]\ngap_hours = 12\ndistance_km = 50\nmin_cluster_files = 8\nmax_span_days = 7\n'
                             '[approved_volumes]\nmaster = "m-uuid"\nt7 = "t-uuid"\n')

    def put(self, base, rel, data, mtime=STAMP):
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        os.utime(p, (mtime, mtime))
        return p

    def run_ingest(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = ingest.main([str(self.src), "--config", str(self.conf), "--no-exif", *args])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def test_interrupted_copy_stays_outside_visible_archive(self):
        payload = b"x" * 100_000
        self.put(self.src, "a.jpg", payload)

        def interrupted(source, target, length):
            target.write(source.read(10))
            raise OSError("interrupted copy")

        with patch("shutil.copyfileobj", interrupted):
            self.assertEqual(self.run_ingest("--apply")[0], 1)
        self.assertEqual(sync.inventory(self.root), {})
        self.assertEqual(self.run_ingest("--apply")[0], 0)
        self.assertEqual({rel: p.read_bytes() for rel, p in sync.inventory(self.root).items()},
                         {"2024/2024-Q2 Dump/a.jpg": payload})
        self.assertEqual([p.read_bytes() for p in (self.root / "_index/quarantine").iterdir()], [payload[:10]])

    @unittest.skipUnless(sys.platform == "darwin", "macOS exclusive rename")
    def test_publish_without_hardlinks_uses_exclusive_rename(self):
        source = self.put(self.src, "a.jpg", b"whole photo")
        destination = self.root / "2024/2024-Q2 Dump/a.jpg"
        with patch("phototools.union.os.link", side_effect=OSError(errno.ENOTSUP, "no hard links")):
            self.assertEqual(self.run_ingest("--apply")[0], 0)
        self.assertEqual(destination.read_bytes(), source.read_bytes())
        self.assertEqual(list((self.root / "_index/ingest_tmp").iterdir()), [])

    def test_delete_source_keeps_file_when_destination_directory_fsync_fails(self):
        source = self.put(self.src, "a.jpg", b"photo")
        real_fsync = os.fsync
        directories = []

        def fsync(fd):
            ino = os.fstat(fd).st_ino
            if self.root.stat().st_ino == ino:
                directories.append(ino)
                self.assertTrue(source.exists())
                raise OSError("destination directory fsync failed")
            real_fsync(fd)

        with patch.object(ingest.os, "fsync", side_effect=fsync):
            code, output = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1)
        self.assertEqual(len(directories), 1)
        self.assertIn("destination directory fsync failed", output)
        self.assertEqual(source.read_bytes(), b"photo")
        self.assertEqual(next(self.root.rglob("a.jpg")).read_bytes(), b"photo")

    def test_source_replaced_during_proof_drive_validation_is_kept(self):
        source = self.put(self.src, "a.jpg", b"original")
        original = ingest.config.require_approved

        def replace_source(cfg, name, ident):
            if (self.root / "2024/2024-Q2 Dump/a.jpg").exists():
                self.put(self.src, "replacement", b"unrelated").replace(source)
            return original(cfg, name, ident)

        with patch.object(ingest.config, "require_approved", replace_source):
            code, output = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1)
        self.assertIn("source changed", output)
        self.assertEqual(source.read_bytes(), b"unrelated")

    def test_disappearing_proof_during_uuid_validation_keeps_source(self):
        source = self.put(self.src, "a.jpg", b"original")
        self.assertEqual(self.run_ingest("--apply")[0], 0)
        proof = self.root / "2024/2024-Q2 Dump/a.jpg"
        validate = ingest.config.require_approved

        def disappear(cfg, name, ident):
            if proof.exists() and validate_again:
                validate_again.pop()
                if not validate_again:
                    proof.unlink()
            return validate(cfg, name, ident)

        validate_again = [None] * 3  # discovery, destination lock, final proof check
        with patch.object(ingest.config, "require_approved", disappear):
            code, output = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1, output)
        self.assertFalse(proof.exists())
        self.assertEqual(source.read_bytes(), b"original")

    @unittest.skipUnless(shutil.which("exiftool"), "exiftool not installed")
    def test_batched_exif_uses_original_and_local_video_and_mtime(self):
        photo = self.put(self.src, "photo.jpg", JPEG)
        subprocess.run(["exiftool", "-overwrite_original", "-DateTimeOriginal=2024:01:01 08:05:00",
                        "-CreateDate=2023:12:31 23:05:00", str(photo)], check=True, capture_output=True)

        def atom(tag, payload):
            return struct.pack(">I4s", len(payload) + 8, tag) + payload

        # QuickTime movie header creation time in seconds from the 1904 epoch.
        epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
        utc = datetime(2023, 12, 31, 23, tzinfo=timezone.utc)
        seconds = int((utc - epoch).total_seconds())
        header = struct.pack(">5I", 0, seconds, seconds, 600, 600) + bytes(80)
        self.put(self.src, "video.mov", atom(b"ftyp", b"qt  " + bytes(4) + b"qt  ")
                 + atom(b"moov", atom(b"mvhd", header)))
        self.put(self.src, "no-exif.jpg", b"no exif", utc.timestamp())
        result = subprocess.run([sys.executable, "-m", "phototools.ingest", str(self.src),
                                 "--config", str(self.conf), "--apply"],
                                env={**os.environ, "TZ": "Asia/Seoul"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with contextlib.closing(sqlite3.connect(self.dbp)) as connection:
            self.assertEqual(connection.execute("SELECT rel_nfc, taken_local FROM file ORDER BY rel_nfc").fetchall(), [
                ("2024/2024-Q1 Dump/no-exif.jpg", "2024-01-01T08:00:00"),
                ("2024/2024-Q1 Dump/photo.jpg", "2024-01-01T08:05:00"),
                ("2024/2024-Q1 Dump/video.mov", "2024-01-01T08:00:00"),
            ])

    def test_original_name_collisions_and_printed_results(self):
        self.put(self.src, "IMG_1.jpg", b"one")
        self.put(self.src, "sub/IMG_1.jpg", b"two")  # same name, different content -> _2
        self.put(self.root, "2024/2024-Q2 Dump/IMG_1.jpg", b"one")  # already there, same content
        code, out = self.run_ingest()
        self.assertIn("would copy: 1", out)
        self.assertIn(f"WOULD COPY  {self.src}/sub/IMG_1.jpg -> 2024/2024-Q2 Dump/IMG_1_2.jpg", out)
        self.assertIn(f"SKIP    {self.src}/IMG_1.jpg == {self.root}/2024/2024-Q2 Dump/IMG_1.jpg", out)
        code, out = self.run_ingest("--apply")
        self.assertEqual(code, 0)
        self.assertIn("copied: 1", out)
        self.assertIn("skipped duplicate: 1", out)
        self.assertEqual((self.root / "2024/2024-Q2 Dump/IMG_1_2.jpg").read_bytes(), b"two")
        self.assertIn("copied 1, skipped_dupe 1", out)

    def test_stale_db_row_is_recopied_not_skipped(self):
        self.put(self.src, "a.jpg", b"AAA")
        self.run_ingest("--apply")
        lib = self.root / "2024/2024-Q2 Dump/a.jpg"
        os.rename(lib, self.base / "moved-away.jpg")  # db row now points at nothing
        code, out = self.run_ingest("--apply")
        self.assertIn("RECOPY ", out)
        self.assertIn("no longer exists", out)
        self.assertEqual(lib.read_bytes(), b"AAA")
        lib.write_bytes(b"XYZ")  # same path, different content now
        code, out = self.run_ingest("--apply")
        self.assertIn("different content now", out)

    def test_delete_source_deletes_only_proven(self):
        self.put(self.src, "d1/new.jpg", b"new")              # copied + verified -> deleted
        self.put(self.src, "d2/dup.jpg", b"dup")              # duplicate re-hashed in library -> deleted
        self.put(self.root, "2024/2024-Q2 Dump/dup.jpg", b"dup")
        self.put(self.src, "d3/stale.jpg", b"stale")          # db says in library, file gone -> kept
        self.put(self.src, "d3/notes.txt", b"not media")      # non-media -> kept
        self.put(self.src, "d4/locked.jpg", b"locked").chmod(0)  # unreadable -> kept
        self.addCleanup(lambda: (self.src / "d4/locked.jpg").chmod(0o644))
        con = db.connect(self.dbp)
        con.execute("INSERT INTO file(root,rel_nfc,size,sha256) VALUES(?,?,?,?)",
                    (str(self.root), "gone.jpg", 5, hashlib.sha256(b"stale").hexdigest()))
        con.commit()
        con.close()
        code, out = self.run_ingest("--delete-source")  # dry run: lists, deletes nothing
        self.assertIn(f"WOULD DELETE {self.src}/d1/new.jpg", out)
        self.assertTrue((self.src / "d1/new.jpg").exists())
        code, out = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1)  # stale + unreadable left behind
        self.assertFalse((self.src / "d1/new.jpg").exists())
        self.assertFalse((self.src / "d2/dup.jpg").exists())
        self.assertFalse((self.src / "d1").exists())  # became empty -> removed
        self.assertFalse((self.src / "d2").exists())
        self.assertTrue((self.src / "d3/stale.jpg").exists())
        self.assertTrue((self.src / "d3/notes.txt").exists())
        self.assertTrue((self.src / "d4/locked.jpg").exists())
        self.assertIn("deleted 2", out)
        self.assertIn("KEPT    " + str(self.src / "d3/stale.jpg"), out)
        self.assertIn("ERROR   " + str(self.src / "d4/locked.jpg"), out)

    def test_delete_source_refused_inside_a_volume(self):
        inside = self.root / "incoming"
        self.put(inside, "a.jpg", b"a")
        out = io.StringIO()
        with contextlib.redirect_stderr(out), self.assertRaises(SystemExit) as e:
            ingest.main([str(inside), "--config", str(self.conf), "--no-exif", "--apply", "--delete-source"])
        self.assertEqual(e.exception.code, 1)
        self.assertIn("inside a photo volume", out.getvalue())
        self.assertTrue((inside / "a.jpg").exists())
        with self.assertRaises(ValueError):
            ingest.refuse_delete_source(Path("/"), {"roots": {}})

    def test_unprefixed_burst_groups_and_prefixed_legacy_unchanged(self):
        con = db.connect(self.dbp)
        legacy = [(str(self.root), f"2020/2020-Q1 Dump/20200101_10{i:02}00__L{i}.jpg", 1, f"{i:064x}",
                   f"2020-01-01T01:{i:02}:00+00:00") for i in range(8)]
        con.executemany("INSERT INTO file(root,rel_nfc,size,sha256,taken_utc) VALUES(?,?,?,?,?)", legacy)
        con.execute("INSERT INTO file(root,rel_nfc,size,sha256,taken_utc) VALUES(?,?,?,?,?)",  # legacy, no prefix
                    (str(self.root), "2020/2020-Q1 Dump/holiday.jpg", 1, "f" * 64, "2020-01-01T01:30:00+00:00"))
        con.commit()
        con.close()
        cfg = {"roots": {"master": self.root}, "paths": {"index_db": self.dbp},
               "grouping": {"gap_hours": 12, "distance_km": 50, "min_cluster_files": 8, "max_span_days": 7}}
        before = [[r["rel_nfc"] for r in c] for c in regroup.clusters(cfg)]
        self.assertEqual(before, [[r[1] for r in legacy]])  # old rule: prefixed only
        for i in range(8):  # one burst, unprefixed camera names
            self.put(self.src, f"DSC_{i}.jpg", bytes([i]) * 9, STAMP + 60 * i)
        self.assertEqual(self.run_ingest("--apply")[0], 0)
        found = regroup.clusters(cfg)
        self.assertEqual([[r["rel_nfc"] for r in c] for c in found][0], before[0])  # legacy group unchanged
        burst = [c for c in found if "DSC_0.jpg" in c[0]["rel_nfc"]]
        self.assertEqual(len(burst), 1)
        self.assertEqual(len(burst[0]), 8)
        self.assertEqual(regroup.name_for(burst[0], set())[1][:10], "2024-05-03")
        self.assertEqual(regroup.name_for(found[0], set())[1][:10], "2020-01-01")  # prefix date, as before


    # Codex review of 7b206b8
    def test_h1_source_containing_another_volume_is_refused(self):
        t7 = self.base / "Volumes" / "T7" / "98_photo"
        (t7 / "_index").mkdir(parents=True)
        (t7 / "_index/VOLUME_ID").write_text("name=t7\nuuid=t-uuid\n")
        only = self.put(t7, "2024/only.jpg", b"only copy")
        self.src = self.base / "Volumes" / "T7"  # contains t7's library
        for extra in ((), ("--apply", "--delete-source")):
            code, out = self.run_ingest(*extra)
            self.assertEqual(code, 1)
            self.assertIn("overlaps photo volume", out)
        self.assertEqual(only.read_bytes(), b"only copy")
        self.assertFalse(list(self.root.rglob("*.jpg")))

    def test_h1_source_file_is_never_its_own_proof(self):
        src = self.put(self.src, "a.jpg", b"A")
        con = sqlite3.connect(":memory:")
        con.execute("CREATE TABLE file(root TEXT, rel_nfc TEXT, sha256 TEXT)")
        con.execute("INSERT INTO file VALUES(?,?,?)", (str(self.src), "a.jpg", hashlib.sha256(b"A").hexdigest()))
        where, why, _ = ingest.library_copy(con, hashlib.sha256(b"A").hexdigest(), {}, True, src)
        self.assertIsNone(where)
        self.assertIn("source file itself", why)

    def test_h2_library_copy_rechecked_right_before_delete(self):
        self.put(self.src, "a.jpg", b"dup")
        lib = self.put(self.root, "2024/2024-Q2 Dump/a.jpg", b"dup")
        real = ingest.library_copy

        def then_changes(*a, **k):
            result = real(*a, **k)
            lib.write_bytes(b"changed later")  # library copy altered after it was proven
            return result
        con = db.connect(self.dbp)
        con.execute("INSERT INTO file(root,rel_nfc,size,sha256) VALUES(?,?,?,?)",
                    (str(self.root), "2024/2024-Q2 Dump/a.jpg", 3, hashlib.sha256(b"dup").hexdigest()))
        con.commit()
        con.close()
        from unittest.mock import patch
        with patch.object(ingest, "library_copy", then_changes):
            code, out = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1)
        self.assertTrue((self.src / "a.jpg").exists())
        self.assertIn("library copy changed or missing", out)

    def test_h2_hard_link_to_source_is_not_a_library_copy(self):
        src = self.put(self.src, "a.jpg", b"linked")
        lib = self.root / "2024/2024-Q2 Dump/a.jpg"
        lib.parent.mkdir(parents=True)
        os.link(src, lib)  # same inode: deleting the source would leave one name of one file
        con = db.connect(self.dbp)
        con.execute("INSERT INTO file(root,rel_nfc,size,sha256) VALUES(?,?,?,?)",
                    (str(self.root), "2024/2024-Q2 Dump/a.jpg", 6, hashlib.sha256(b"linked").hexdigest()))
        con.commit()
        con.close()
        code, out = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1)
        self.assertTrue(src.exists())
        self.assertIn("source file itself", out)

    def test_wrong_uuid_rejects_destination_and_duplicate_proof(self):
        src = self.put(self.src, "a.jpg", b"dup")
        identity = self.root / "_index/VOLUME_ID"
        identity.write_text("name=master\nuuid=wrong\n")
        for flags in ((), ("--apply", "--delete-source")):
            code, out = self.run_ingest(*flags)
            self.assertEqual(code, 1, out)
            self.assertIn("unapproved identity", out)
        self.assertFalse(self.dbp.exists())
        self.assertFalse(list(self.root.rglob("*.jpg")))

        identity.write_text("name=master\nuuid=m-uuid\n")
        backup = self.vols / "T7" / "98_photo"
        lib = self.put(backup, "2024/a.jpg", b"dup")
        ident = backup / "_index/VOLUME_ID"
        ident.parent.mkdir()
        ident.write_text("name=t7\nuuid=wrong\n")
        with contextlib.closing(db.connect(self.dbp)) as con, con:
            con.execute("INSERT INTO file(root,rel_nfc,size,sha256) VALUES(?,?,?,?)",
                        (str(backup), "2024/a.jpg", 3, hashlib.sha256(b"dup").hexdigest()))
        code, out = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1, out)
        self.assertIn("unapproved identity", out)
        self.assertEqual(src.read_bytes(), lib.read_bytes())
        self.assertFalse(list(self.root.rglob("*.jpg")))

    def test_delete_source_rechecks_proof_volume_uuid(self):
        from unittest.mock import patch
        src = self.put(self.src, "a.jpg", b"dup")
        self.assertEqual(self.run_ingest("--apply")[0], 0)
        identity = self.root / "_index/VOLUME_ID"
        real = ingest.library_copy

        def swap_identity(*args):
            result = real(*args)
            identity.write_text("name=master\nuuid=wrong\n")
            return result

        with patch.object(ingest, "library_copy", swap_identity):
            code, out = self.run_ingest("--apply", "--delete-source")
        self.assertEqual(code, 1, out)
        self.assertIn("unapproved identity", out)
        self.assertEqual(src.read_bytes(), b"dup")


class PartialMount(unittest.TestCase):
    """Any subset of drives may be plugged in. Rows of an unplugged drive are unverifiable."""

    setUp, put, run_ingest = Ingest.setUp, Ingest.put, Ingest.run_ingest

    def mount(self, *names):
        """Config whose discovery sees only these drives (fresh volumes dir with symlinks-free copies)."""
        vols = self.base / f"vols_{'_'.join(names)}"
        roots = {}
        for n in names:
            r = vols / n / "98_photo"
            (r / "_index").mkdir(parents=True, exist_ok=True)
            (r / "_index/VOLUME_ID").write_text(f"name={n}\nuuid={n}-uuid\n")
            roots[n] = r.resolve()
        conf = self.base / f"conf_{'_'.join(names)}.toml"
        conf.write_text(f'[discovery]\nvolumes_dir = "{vols}"\n[paths]\nindex_db = "{self.dbp}"\n'
                        '[approved_volumes]\nmaster = "master-uuid"\nt7 = "t7-uuid"\n')
        self.conf = conf
        return roots

    def row(self, root, rel, data):
        con = db.connect(self.dbp)
        con.execute("INSERT INTO file(root,rel_nfc,size,sha256) VALUES(?,?,?,?)",
                    (str(root), rel, len(data), hashlib.sha256(data).hexdigest()))
        con.commit()
        con.close()

    def master_row_only(self, data):
        """db knows the file only under a master path that is not mounted in this run."""
        self.row(self.base / "unplugged/WD/98_photo", "2020/2020-Q1 Dump/a.jpg", data)

    def test_t7_only_row_on_unplugged_master_is_skipped_unverified(self):
        roots = self.mount("t7")
        self.put(self.src, "a.jpg", b"AAA")
        self.master_row_only(b"AAA")
        for flags in ((), ("--apply",)):
            code, out = self.run_ingest("--root", "t7", *flags)
            self.assertEqual(code, 0, out)
            self.assertIn("[UNVERIFIED: volume not mounted]", out)
            self.assertNotIn("RECOPY", out)
            self.assertEqual(list(roots["t7"].glob("20*")), [])  # nothing copied into t7's Dump

    def test_mounted_drive_with_missing_file_is_recopied(self):
        roots = self.mount("t7")
        self.put(self.src, "a.jpg", b"AAA")
        self.row(roots["t7"], "2024/2024-Q2 Dump/a.jpg", b"AAA")  # t7 is mounted, file is not there
        self.master_row_only(b"AAA")  # an unplugged copy elsewhere does not excuse the missing one
        code, out = self.run_ingest("--root", "t7", "--apply")
        self.assertIn("RECOPY ", out)
        self.assertEqual((roots["t7"] / "2024/2024-Q2 Dump/a.jpg").read_bytes(), b"AAA")

    def test_delete_source_keeps_unverified_duplicate(self):
        self.mount("t7")
        self.put(self.src, "a.jpg", b"AAA")
        self.master_row_only(b"AAA")
        code, out = self.run_ingest("--root", "t7", "--delete-source")
        self.assertNotIn("WOULD DELETE", out)
        code, out = self.run_ingest("--root", "t7", "--apply", "--delete-source")
        self.assertEqual(code, 1)
        self.assertTrue((self.src / "a.jpg").exists())
        self.assertIn("duplicate unverified", out)

    def test_master_only_ingest_copies(self):
        roots = self.mount("master")
        self.put(self.src, "a.jpg", b"AAA")
        code, out = self.run_ingest("--root", "master", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual((roots["master"] / "2024/2024-Q2 Dump/a.jpg").read_bytes(), b"AAA")

    def test_both_mounted_verified_duplicate_is_skipped_and_deletable(self):
        roots = self.mount("master", "t7")
        self.put(roots["master"], "2020/2020-Q1 Dump/a.jpg", b"AAA")
        self.row(roots["master"], "2020/2020-Q1 Dump/a.jpg", b"AAA")
        self.put(self.src, "a.jpg", b"AAA")
        code, out = self.run_ingest("--root", "t7", "--apply", "--delete-source")
        self.assertEqual(code, 0, out)
        self.assertIn("SKIP    ", out)
        self.assertNotIn("UNVERIFIED", out)
        self.assertFalse((self.src / "a.jpg").exists())  # re-hashed equal on a mounted drive


if __name__ == "__main__":
    unittest.main()
