"""Run synthetic archive fixtures with photo-tools or an external sync adapter."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unicodedata

HERE = Path(__file__).resolve().parent
STAMP = 1_700_000_000


def populate(root, files):
    root.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        os.utime(path, (STAMP, STAMP))


def contents(root):
    files = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if "_index" in rel.parts or not path.is_file():
            continue
        key = unicodedata.normalize("NFC", rel.as_posix())
        if key in files:
            raise AssertionError(f"duplicate normalized path in {root}: {key}")
        files[key] = path.read_text(encoding="utf-8")
    return files


def run_case(name, case, adapter):
    with tempfile.TemporaryDirectory(prefix="preservation-") as folder:
        base = Path(folder).resolve()
        mounts = base / "volumes"
        roots = {name: mounts / name / "98_photo" for name in case["volumes"]}
        approved = []
        for volume, root in roots.items():
            populate(root, case["volumes"][volume])
            uuid = f"synthetic-{volume}"
            ident = "missing UUID" if volume == case.get("invalid_identity") else f"name={volume}\nuuid={uuid}\n"
            (root / "_index").mkdir()
            (root / "_index" / "VOLUME_ID").write_text(ident, encoding="utf-8")
            if volume not in case.get("unapproved", []):
                approved.append(f'{volume} = "{uuid}"\n')
        if "offline" in case:
            populate(base / "offline", case["offline"])
        config = base / "config.toml"
        config.write_text(f'[discovery]\nvolumes_dir = "{mounts}"\n[paths]\n'
                          f'index_db = "{base}/index/photos.db"\n[approved_volumes]\n'
                          + "".join(approved), encoding="utf-8")
        before = {volume: contents(root) for volume, root in roots.items()}
        command = [*adapter, str(base), name] if adapter else [
            sys.executable, "-m", "phototools.sync", "--config", str(config), "--union", "--apply"]
        result = subprocess.run(command, cwd=HERE.parents[1], capture_output=True, text=True, timeout=60)
        after = {volume: contents(root) for volume, root in roots.items()}
        if case.get("refuse"):
            if result.returncode != 1 or after != before:
                raise AssertionError(f"expected refusal without media changes\n{result.stdout}{result.stderr}\n{after}")
        elif result.returncode:
            raise AssertionError(f"expected success\n{result.stdout}{result.stderr}")
        if "expected" in case and after != case["expected"]:
            raise AssertionError(f"unexpected media layout: {after}")
        originals = {data for files in before.values() for data in files.values()}
        for volume in case.get("preserve_on", []):
            if set(after[volume].values()) != originals:
                raise AssertionError(f"{volume} lost content or gained unexpected content: {after[volume]}")
        if "offline" in case and contents(base / "offline") != case["offline"]:
            raise AssertionError("offline media changed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", nargs=argparse.REMAINDER, help="Command receiving workspace and case name")
    args = parser.parse_args()
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    failed = 0
    for name, case in cases.items():
        try:
            run_case(name, case, args.adapter)
        except (AssertionError, OSError, subprocess.TimeoutExpired) as error:
            print(f"FAIL {name}: {error}")
            failed += 1
        else:
            print(f"PASS {name}")
    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
