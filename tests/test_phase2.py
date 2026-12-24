import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import unicodedata

from phototools import cli, config, db, ingest, sync, verify

HERE = Path(__file__).resolve().parents[1]


class Phase2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.roots = {name: self.base / name for name in ('master', 'euisuh', 't7')}
        for name, root in self.roots.items():
            (root / '_index').mkdir(parents=True)  # volumes are identified by VOLUME_ID
            (root / '_index' / 'VOLUME_ID').write_text(f'name={name}\nuuid={name}-uuid\n')
        self.source = self.base / 'source'
        self.source.mkdir()
        self.database = self.base / 'index' / 'photos.db'
        self.cfg = self.base / 'config.toml'
        self.cfg.write_text('[roots]\n' + ''.join(f'{k} = "{v}"\n' for k, v in self.roots.items())
                            + "[approved_volumes]\n" + "".join(f'{k} = "{k}-uuid"\n' for k in self.roots)
                            + f'[paths]\nindex_db = "{self.database}"\n')
        self.stamp = datetime(2024, 5, 3, 10, tzinfo=timezone.utc).timestamp()

    def file(self, root, rel, content=b'photo'):
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        os.utime(path, (self.stamp, self.stamp))
        return path

    def run_main(self, main, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = main(['--config', str(self.cfg), *args])
        return result, output.getvalue()

    def test_ingest_naming_dedupe_no_overwrite_dry_run(self):
        self.file(self.source, 'a.jpg')
        self.file(self.source, 'second.jpg')
        rel = '2024/2024-Q2 Dump/a.jpg'  # original name kept; a different file already holds it
        existing = self.file(self.roots['master'], rel, b'existing')
        before = sorted(self.base.rglob('*'))
        _, output = self.run_main(ingest.main, [str(self.source), '--no-exif'])
        self.assertIn('would copy 1, skipped_dupe 1', output)
        self.assertEqual(before, sorted(self.base.rglob('*')))
        self.assertFalse(self.database.exists())
        _, output = self.run_main(ingest.main, [str(self.source), '--no-exif', '--apply'])
        dest = self.roots['master'] / rel.replace('a.jpg', 'a_2.jpg')
        self.assertEqual(dest.read_bytes(), b'photo')
        self.assertEqual(dest.stat().st_mtime, self.stamp)
        self.assertEqual(existing.read_bytes(), b'existing')
        self.assertTrue((self.source / 'a.jpg').exists())
        with sqlite3.connect(self.database) as connection:
            row = connection.execute('SELECT rel_nfc,sha256 FROM file').fetchone()
        self.assertEqual(row, (dest.relative_to(self.roots['master']).as_posix(), sync.digest(dest)))
        _, output = self.run_main(ingest.main, [str(self.source), '--no-exif', '--apply'])
        self.assertIn('copied 0, skipped_dupe 2', output)

    def test_ingest_exif_date_and_nfc(self):
        path = self.file(self.source, unicodedata.normalize('NFD', '서울.jpg'))
        result = subprocess.CompletedProcess([], 0, json.dumps([{"SourceFile": str(path),
                                                                  "CreateDate": "2023:12:31 23:59:00"}]), "")
        with patch('phototools.ingest.subprocess.run', return_value=result):
            self.run_main(ingest.main, [str(self.source), '--apply'])
        dest = self.roots['master'] / '2023/2023-Q4 Dump/서울.jpg'
        self.assertEqual(dest.read_bytes(), path.read_bytes())
        with sqlite3.connect(self.database) as connection:
            rel = connection.execute('SELECT rel_nfc FROM file').fetchone()[0]
        self.assertEqual(rel, config.nfc(rel))

    def test_ingest_dedupes_hash_from_other_root(self):
        self.file(self.source, 'a.jpg')
        connection = db.connect(self.database)
        self.file(self.roots['t7'], 'old.jpg')  # a duplicate must exist on disk now, not only in the db
        connection.execute('INSERT INTO file(root,rel_nfc,sha256) VALUES(?,?,?)',
                           (str(self.roots['t7']), 'old.jpg', sync.digest(self.source / 'a.jpg')))
        connection.commit()
        connection.close()
        _, output = self.run_main(ingest.main, [str(self.source), '--apply', '--no-exif'])
        self.assertIn('copied 0, skipped_dupe 1', output)
        self.assertEqual([p for p in self.roots['master'].iterdir() if p.name != '_index'], [])

    def test_sha_lookup_has_an_index_and_sync_reuses_directory_listing(self):
        connection = db.connect(self.database)
        try:
            plan = connection.execute("EXPLAIN QUERY PLAN SELECT rel_nfc FROM file WHERE sha256=?",
                                      ("fake",)).fetchone()
            self.assertIn("USING INDEX file_sha256", plan[3])
        finally:
            connection.close()
        source, target = self.roots["master"], self.roots["t7"]
        for i in range(8):
            self.file(source, f"trip/{i}.jpg")
        self.file(target, "trip/existing.jpg")
        real, lists = Path.iterdir, []

        def track(path):
            if path == target / "trip":
                lists.append(path)
            return real(path)

        with patch.object(Path, "iterdir", track), contextlib.redirect_stdout(io.StringIO()):
            sync.sync(source, target, apply=True)
        self.assertEqual(len(lists), 1)
        self.assertEqual(len(list((target / "trip").glob("*.jpg"))), 9)

    def test_sync_missing_conflict_extra_and_idempotence(self):
        source, target = self.roots['master'], self.roots['euisuh']
        self.file(source, '2024/x.jpg')
        self.file(source, 'conflict.jpg', b'new')
        conflict = self.file(target, 'conflict.jpg', b'old original')
        extra = self.file(target, 'extra.txt', b'extra')
        _, output = self.run_main(sync.main, ['--from', 'master', '--to', 'euisuh'])
        self.assertIn('would copy 1, conflict 1, extra 1', output)
        self.assertFalse((target / '2024').exists())
        code, output = self.run_main(sync.main, ['--to', 'euisuh', '--apply'])
        self.assertEqual(code, 0)
        self.assertIn('conflict: conflict.jpg', output)
        self.assertEqual((target / '2024/x.jpg').read_bytes(), b'photo')
        self.assertEqual(conflict.read_bytes(), b'old original')
        self.assertEqual(extra.read_bytes(), b'extra')
        _, output = self.run_main(sync.main, ['--to', 'euisuh'])
        self.assertIn('would copy 0', output)

    def test_protected_entries_skipped(self):
        forbidden = ['backup.sparsebundle/a.jpg', 'clip.h265', '_index/a.jpg',
                     '._a.jpg', '.DS_Store', '._dir/a.jpg', 'dir.h265/a.jpg']
        for rel in forbidden:
            self.file(self.source, rel)
            self.file(self.roots['master'], rel)
        self.run_main(ingest.main, [str(self.source), '--apply', '--no-exif'])
        self.run_main(sync.main, ['--to', 'euisuh', '--apply'])
        self.assertEqual([p for p in self.roots['euisuh'].iterdir() if p.name != '_index'], [])
        self.assertEqual(len(sync.inventory(self.roots['master'])), 0)

    def test_sync_nfc_mtime_tolerance_and_symlink_conflict(self):
        source, target = self.roots['master'], self.roots['euisuh']
        a = self.file(source, '서울/a.jpg')
        b = self.file(target, unicodedata.normalize('NFD', '서울') + '/a.jpg')
        os.utime(b, (self.stamp + 2, self.stamp + 2))
        self.file(source, '서울/b.txt')
        self.file(source, 'blocked/a.jpg')
        (target / 'blocked').symlink_to(self.source, target_is_directory=True)
        _, output = self.run_main(sync.main, ['--to', 'euisuh', '--apply'])
        self.assertIn('copied 1, conflict 1', output)
        self.assertTrue((b.parent / 'b.txt').exists())
        self.assertFalse((self.source / 'a.jpg').exists())
        self.assertEqual(a.read_bytes(), b.read_bytes())
        os.utime(b, (self.stamp + 3, self.stamp + 3))
        _, output = self.run_main(sync.main, ['--to', 'euisuh'])
        self.assertIn('conflict 2', output)

    def test_verify_hash_missing_extra_differs_and_html_escape(self):
        source, target = self.roots['master'], self.roots['euisuh']
        self.file(source, '<flipped>.jpg', b'abc')
        self.file(target, '<flipped>.jpg', b'axc')
        self.file(source, 'missing.jpg')
        self.file(target, 'extra.jpg')
        self.file(source, 'different.jpg', b'short')
        self.file(target, 'different.jpg', b'longer')
        report = self.base / 'reports' / 'verify.html'
        args = ['--roots', 'master,euisuh', '--seed', '42', '--sample', '200', '--out', str(report)]
        code, output = self.run_main(verify.main, args)
        self.assertEqual(code, 1)
        self.assertIn('missing 1', output)
        self.assertIn('extra 1', output)
        self.assertIn('differs 1', output)
        self.assertIn('hash-mismatch 2', output)
        self.assertFalse(report.parent.exists())
        code, _ = self.run_main(verify.main, [*args, '--apply'])
        self.assertEqual(code, 1)
        html = report.read_text()
        self.assertIn('&lt;flipped&gt;.jpg', html)
        self.assertNotIn('<flipped>', html)

    def test_verify_rejects_unapproved_selected_volume(self):
        (self.roots["t7"] / "_index/VOLUME_ID").write_text("name=t7\nuuid=wrong\n")
        error = io.StringIO()
        with contextlib.redirect_stderr(error), self.assertRaises(SystemExit) as exit_status:
            self.run_main(verify.main, ["--roots", "master,t7", "--apply"])
        self.assertEqual(exit_status.exception.code, 1)
        self.assertIn("unapproved identity", error.getvalue())
        self.assertFalse((self.base / "reports").exists())

    def test_verify_default_reports_can_run_twice(self):
        for _ in range(2):
            code, _ = self.run_main(verify.main, ["--roots", "master,t7", "--apply"])
            self.assertEqual(code, 0)
        self.assertEqual(len(list((self.base / "reports").glob("verify_*.html"))), 2)

    def test_reserved_metadata_paths_are_case_insensitive(self):
        self.file(self.source, "_INDEX/hidden.jpg")
        self.file(self.source, "nested/.ds_store")
        self.assertEqual(sync.inventory(self.source), {})
        with self.assertRaisesRegex(ValueError, "Protected relative path"):
            sync.target_path(self.source, "nested/_Index/hidden.jpg")
        with self.assertRaisesRegex(ValueError, "Unsafe relative path"):
            config.source_path(self.source, "_INDEX/hidden.jpg")
        self.assertEqual(list(config.media_files(self.source)), [])

    def test_verify_fails_on_empty_backup_without_sampling(self):
        self.file(self.roots['master'], 'missing.jpg')
        code, output = self.run_main(verify.main, ['--roots', 'master,euisuh', '--sample', '0'])
        self.assertEqual(code, 1)
        self.assertIn('missing 1', output)
        self.assertIn('hash-mismatch 0', output)

    def test_verify_rejects_size_mismatch_without_hash_sampling(self):
        self.file(self.roots["master"], "short.jpg", b"original")
        self.file(self.roots["euisuh"], "short.jpg", b"short")
        self.file(self.roots["master"], "timestamp.jpg")
        path = self.file(self.roots["euisuh"], "timestamp.jpg")
        os.utime(path, (self.stamp + 20, self.stamp + 20))
        args = ["--roots", "master,euisuh", "--sample", "0"]
        code, output = self.run_main(verify.main, args)
        self.assertEqual(code, 1)
        self.assertIn("size-mismatch 1", output)
        self.file(self.roots["euisuh"], "short.jpg", b"original")
        code, output = self.run_main(verify.main, args)
        self.assertEqual(code, 0)
        self.assertIn("differs 1", output)

    def test_verify_three_second_mtime_difference_is_informational(self):
        self.file(self.roots["master"], "a.jpg")
        path = self.file(self.roots["euisuh"], "a.jpg")
        os.utime(path, (self.stamp + 3, self.stamp + 3))
        code, output = self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0"])
        self.assertEqual(code, 0)
        self.assertIn("differs 1", output)

    def test_verify_proof_roots_match_only_for_equal_content(self):
        self.file(self.roots["master"], "a.jpg", b"a")
        self.file(self.roots["euisuh"], "moved.jpg", b"a")
        _, output = self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0", "--proof"])
        roots = [line.split()[-1] for line in output.splitlines() if line.startswith("proof ")]
        self.assertEqual(len(roots), 2)
        self.assertEqual(roots[0], roots[1])
        self.file(self.roots["euisuh"], "moved.jpg", b"b")
        _, output = self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0", "--proof"])
        roots = [line.split()[-1] for line in output.splitlines() if line.startswith("proof ")]
        self.assertNotEqual(roots[0], roots[1])

    def test_verify_swapped_contents_fail(self):
        for root, pair in ((self.roots["master"], (b"aa", b"bb")), (self.roots["euisuh"], (b"bb", b"aa"))):
            self.file(root, "a.jpg", pair[0])
            self.file(root, "b.jpg", pair[1])
        code, output = self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "50"])
        self.assertIn("hash-mismatch 2", output)
        self.assertEqual(code, 1)

    def test_verify_proof_is_written_to_report_and_json(self):
        self.file(self.roots["master"], "a.jpg", b"a")
        self.file(self.roots["euisuh"], "a.jpg", b"a")
        report = self.base / "reports" / "v.html"
        _, output = self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0", "--proof",
                                                "--out", str(report), "--apply"])
        root = next(line.split()[-1] for line in output.splitlines() if line.startswith("proof master"))
        self.assertIn(f"master: {root}", report.read_text())
        proof = json.loads(next(report.parent.glob("proof_master_*.json")).read_text())
        self.assertEqual((proof["root"], proof["files"], proof["bytes"]), (root, 1, 1))
        self.assertIn("tool_version", proof)
        self.assertEqual((proof["unique_files"], proof["unique_bytes"], proof["hashed"]), (1, 1, 1))
        log = report.parent / "attestations.log"
        self.assertEqual(self.run_main(cli.main, ["prove", "--chain", str(log)])[1].strip(), "chain ok: 2 entries")
        lines = log.read_text().splitlines()
        log.write_text(lines[0].replace(root, "0" * 64) + "\n" + lines[1] + "\n")
        self.assertEqual(self.run_main(cli.main, ["prove", "--chain", str(log)])[0], 1)

    def test_verify_proof_leaves_no_orphans_and_counts_unique(self):
        self.file(self.roots["master"], "a.jpg", b"aa")
        self.file(self.roots["euisuh"], "a.jpg", b"aa")
        self.file(self.roots["euisuh"], "dup.jpg", b"aa")
        self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0", "--out", str(self.base / "r0.html"), "--apply"])
        report = self.base / "r1.html"
        report.write_text("existing")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0", "--proof", "--out", str(report), "--apply"])
        self.assertEqual(list(self.base.glob("proof_*.json")), [])  # O_EXCL refused the report; no orphan proofs
        report = self.base / "reports" / "r2.html"
        self.run_main(verify.main, ["--roots", "master,euisuh", "--sample", "0", "--proof", "--out", str(report), "--apply"])
        proofs = {json.loads(p.read_text())["drive"]: json.loads(p.read_text()) for p in report.parent.glob("proof_*.json")}
        self.assertEqual((proofs["euisuh"]["files"], proofs["euisuh"]["unique_files"]), (2, 1))
        self.assertEqual(proofs["master"]["root"], proofs["euisuh"]["root"])
        self.assertIn("uuid", proofs["master"])

    def test_prove_inclusion_path_checks_without_drive(self):
        for i in range(5):
            self.file(self.roots["master"], f"{i}.jpg", f"photo{i}".encode())
        argv = ["--config", str(self.cfg), "prove", "--root", "master", "--file", "3.jpg"]
        _, output = self.run_main(cli.main, argv)
        data = json.loads(output)
        proof, record = self.base / "p.json", self.base / "record.json"
        proof.write_text(output)
        record.write_text(json.dumps({"root": data["root"]}))
        check = ["prove", "--check", str(proof), "--against", str(record)]
        code, output = self.run_main(cli.main, check)
        self.assertEqual((code, output.strip()), (0, "proof ok"))
        forged = dict(data, sha256="0" * 64)
        proof.write_text(json.dumps(forged))
        self.assertEqual(self.run_main(cli.main, check)[0], 1)
        # self-consistent forgery: new leaf, recomputed root; only the trusted record exposes it
        pairs = [("0" * 64, 1)]
        fake = {"root": verify.merkle_root(pairs), "sha256": "0" * 64, "size": 1, "path": verify.merkle_path(pairs, "0" * 64, 1)}
        proof.write_text(json.dumps(fake))
        self.assertEqual(self.run_main(cli.main, check)[0], 1)
        with self.assertRaises(SystemExit):
            self.run_main(cli.main, ["prove", "--check", str(proof)])
        pairs = [(f"{i:064x}", i + 1) for i in range(7)]
        root = verify.merkle_root(pairs)
        for sha, size in pairs:
            self.assertTrue(verify.merkle_check(sha, size, verify.merkle_path(pairs, sha, size), root))
        with self.assertRaises(ValueError):
            verify.merkle_path(pairs, "f" * 64, 1)

    def test_verify_seed_and_two_second_buckets(self):
        for i in range(5):
            self.file(self.roots['master'], f'{i}.jpg')
            self.file(self.roots['euisuh'], f'{i}.jpg')
        path = self.roots['euisuh'] / '0.jpg'
        os.utime(path, (self.stamp + 1, self.stamp + 1))
        with contextlib.redirect_stdout(io.StringIO()):
            first = verify.verify(dict(list(self.roots.items())[:2]), 2, 9)
            second = verify.verify(dict(list(self.roots.items())[:2]), 2, 9)
        self.assertEqual(first, second)
        self.assertIn('differs 0', first[0])
        self.assertEqual(first[1], 0)

    def test_shell_wrappers_and_yearly_order_stop_on_failure(self):
        for script in ('ingest', 'sync', 'verify_monthly'):
            result = subprocess.run([str(HERE / 'scripts' / f'{script}.sh'), '--help'],
                                    capture_output=True, text=True, cwd=self.base)
            self.assertEqual(result.returncode, 0, result.stderr)
        binary = self.base / 'bin'
        binary.mkdir()
        log = self.base / 'calls.txt'
        fake = binary / 'python3'
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n'
                        'case "$*" in *" index "*) exit 7 ;; esac\n')
        fake.chmod(0o755)
        env = dict(os.environ, PATH=f'{binary}:{os.environ["PATH"]}', CALL_LOG=str(log))
        command = [str(HERE / 'scripts/enrich_yearly.sh'), '--config', str(self.cfg)]
        dry = subprocess.run(command, env=env, cwd=self.base, capture_output=True, text=True)
        self.assertEqual(dry.returncode, 0)
        self.assertEqual(dry.stdout.count('would run:'), 4)
        self.assertFalse(log.exists())
        result = subprocess.run([*command, '--apply'], env=env, cwd=self.base)
        self.assertEqual(result.returncode, 7)
        calls = log.read_text().splitlines()
        self.assertEqual(len(calls), 2)
        self.assertIn(' dump --root master --jsonl reports/enrich_master.jsonl', calls[0])
        self.assertIn(' index --root master --jsonl reports/enrich_master.jsonl', calls[1])
        self.assertIn(str(self.cfg), calls[0])

    def test_launchd_examples_parse_and_stay_dry(self):
        examples = list((HERE / 'scheduling').glob('*.plist.example'))
        self.assertEqual(len(examples), 2)
        for path in examples:
            with path.open('rb') as stream:
                example = plistlib.load(stream)
            self.assertNotIn('--apply', example['ProgramArguments'])
            self.assertIn('--config', example['ProgramArguments'])

    def test_new_code_has_no_destructive_operations(self):
        banned = ['--' + 'delete', 'os.' + 'remove', 'un' + 'link', 'rm' + 'tree', 'shutil.' + 'move']
        paths = [HERE / 'phototools' / f'{name}.py' for name in ('ingest', 'sync', 'verify')]
        paths += list((HERE / 'scripts').glob('*.sh'))
        paths += list((HERE / 'scheduling').glob('*.plist.example'))
        paths += [Path(__file__)]
        for path in paths:
            text = path.read_text()
            if path.name == 'ingest.py':  # the one proven-safe source deletion (opt-in flag)
                source_removal = 'os.' + 'un' + 'link(path.name, dir_fd=parent)'
                self.assertEqual(text.count(source_removal), 1)
                text = text.replace(source_removal, '').replace('--' + 'delete-source', '').replace('delete_source', '')
            for term in banned:
                self.assertNotIn(term, text, str(path))


if __name__ == '__main__':
    unittest.main()
