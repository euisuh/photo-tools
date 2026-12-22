"""Benchmark deterministic union crash recovery using temporary archives."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

from phototools import sync, union
from .run import HERE, contents, populate

CRASH = 86
PHOTO = "complete synthetic photo"
OLD, NEW = "trip/a.jpg", "album/a.jpg"
SCENARIOS = ("partial-copy", "move-before-unlink")


def crash_apply(scenario, config):
    def partial_copy(source, target, on_open=None):
        target.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as original, target.open("xb") as partial:
            on_open(os.fstat(partial.fileno()))
            partial.write(original.read(4))
            partial.flush()
            os.fsync(partial.fileno())
            os._exit(CRASH)

    def before_unlink(*args):
        os._exit(CRASH)

    hook, fault = ("copy_new", partial_copy) if scenario == "partial-copy" else ("finish_move", before_unlink)
    with patch.object(union, hook, fault):
        return sync.main(["--config", config, "--union", "--apply"])


def run_checked(command, expected=0):
    start = perf_counter()
    result = subprocess.run(command, cwd=HERE.parents[1], capture_output=True, text=True, timeout=60)
    if result.returncode != expected:
        raise AssertionError(f"expected exit {expected}, got {result.returncode}\n{result.stdout}{result.stderr}")
    return perf_counter() - start


def benchmark(scenario):
    with tempfile.TemporaryDirectory(prefix="photo-fault-") as folder:
        base = Path(folder).resolve()
        volumes = base / "volumes"
        master, backup = (volumes / name / "98_photo" for name in ("master", "t7"))
        for name, root in (("master", master), ("t7", backup)):
            populate(root, {OLD: PHOTO} if name == "master" else {})
            (root / "_index").mkdir()
            (root / "_index/VOLUME_ID").write_text(f"name={name}\nuuid=fault-{name}\n", encoding="utf-8")
        config = base / "config.toml"
        config.write_text(f'[discovery]\nvolumes_dir = "{volumes.as_posix()}"\n[paths]\n'
                          f'index_db = "{(base / "photos.db").as_posix()}"\n'
                          '[approved_volumes]\nmaster = "fault-master"\nt7 = "fault-t7"\n', encoding="utf-8")
        apply = [sys.executable, "-m", "phototools.sync", "--config", str(config), "--union", "--apply"]
        if scenario == "move-before-unlink":
            run_checked(apply)
            (master / NEW).parent.mkdir()
            (master / OLD).rename(master / NEW)
        failed = run_checked([sys.executable, "-c",
                              "import sys; from fixtures.preservation.faults import crash_apply; "
                              "sys.exit(crash_apply(*sys.argv[1:]))", scenario, str(config)], CRASH)
        interrupted = {OLD: PHOTO[:4]} if scenario == "partial-copy" else {OLD: PHOTO, NEW: PHOTO}
        if contents(backup) != interrupted:
            raise AssertionError(f"unexpected interrupted layout: {contents(backup)}")
        # The child has exited and nobody else can be writing to these temporary archives.
        for root in (master, backup):
            (root / "_index/orient.lock").unlink()
        recovery = run_checked(apply)
        expected = {OLD if scenario == "partial-copy" else NEW: PHOTO}
        if contents(master) != expected or contents(backup) != expected:
            raise AssertionError("recovery did not converge to the expected paths and bytes")
        run_checked(apply)
        for root in (master, backup):
            plan = json.loads((union.udir(root) / "plan.json").read_text(encoding="utf-8"))
            if not plan["complete"] or plan["actions"] or contents(root) != expected:
                raise AssertionError("post-recovery rerun was not a no-op")
        return failed, recovery


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS, nargs="?")
    args = parser.parse_args()
    for scenario in (args.scenario,) if args.scenario else SCENARIOS:
        failed, recovery = benchmark(scenario)
        print(f"PASS {scenario}: interrupted {failed:.3f}s, recovery {recovery:.3f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
