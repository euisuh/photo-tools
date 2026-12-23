"""Benchmark reproducible archive crash recovery using temporary archives."""

import argparse
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

from phototools import cli, ingest, ledger, sync, union
from .run import HERE, contents, populate

CRASH = 86
PHOTO = "complete synthetic photo"
OLD, NEW = "trip/a.jpg", "album/a.jpg"
PORTABLE = ("partial-copy", "same-mtime-corruption")
SCENARIOS = (*PORTABLE, "move-before-unlink", "ingest-partial", "ledger-commit", "ledger-delete", "ledger-restore")
KEEPER = "trip/keeper.jpg"
INGESTED = "2023/2023-Q4 Dump/a.jpg"  # populate uses a fixed November 2023 timestamp


def ingest_args(config):
    return ["--config", str(config), "--apply", "--no-exif", str(Path(config).parent / "card")]


def crash_apply(scenario, config, call):
    if scenario == "ingest-partial":
        def interrupt(source, target, length):
            target.write(source.read(4))
            target.flush()
            os.fsync(target.fileno())
            os._exit(CRASH)

        with patch.object(shutil, "copyfileobj", interrupt):
            return ingest.main(ingest_args(config))

    if scenario in ("ledger-delete", "ledger-restore"):
        def interrupt(*args):
            os._exit(CRASH)

        if scenario == "ledger-delete":
            with patch.object(union, "finish_move", interrupt):
                return cli.main(["--config", config, scenario, "--plan",
                                 str(Path(config).with_name("delete.csv")), "--apply"])
        sha = union.digest(Path(config).parent / "volumes/master/98_photo" / KEEPER)
        with patch.object(ledger, "move_exclusive", interrupt):
            return cli.main(["--config", config, scenario, "--path", OLD, "--sha256", sha, "--apply"])

    if scenario == "ledger-commit":
        remaining = int(call)
        write = union.wr

        def interrupt(*args):
            nonlocal remaining
            write(*args)
            remaining -= 1
            if remaining == 0:
                os._exit(CRASH)

        with patch.object(union, "wr", interrupt):
            return sync.main(["--config", config, "--union", "--apply"])

    if scenario == "journal-fsync":
        remaining = int(call)
        journal_fds = set()
        open_metadata, fsync = union.metadata_open, os.fsync

        def track_journal(path, mode, *args, **kwargs):
            stream = open_metadata(path, mode, *args, **kwargs)
            if path.name == "journal.jsonl" and mode == "a":
                journal_fds.add(stream.fileno())
            return stream

        def interrupt(fd):
            nonlocal remaining
            fsync(fd)
            if fd in journal_fds:
                remaining -= 1
                if remaining == 0:
                    os._exit(CRASH)

        with patch.object(union, "metadata_open", track_journal), patch.object(os, "fsync", interrupt):
            return sync.main(["--config", config, "--union", "--apply"])

    def partial_copy(source, target, on_open=None, *, source_hash=None):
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


def benchmark(scenario, call=1, adapter=None):
    with tempfile.TemporaryDirectory(prefix="photo-fault-") as folder:
        base = Path(folder).resolve()
        volumes = base / "volumes"
        master, backup = (volumes / name / "98_photo" for name in ("master", "t7"))
        for name, root in (("master", master), ("t7", backup)):
            populate(root, {OLD: PHOTO} if name == "master" and scenario != "ingest-partial" else {})
            (root / "_index").mkdir()
            (root / "_index/VOLUME_ID").write_text(f"name={name}\nuuid=fault-{name}\n", encoding="utf-8")
        config = base / "config.toml"
        config.write_text(f'[discovery]\nvolumes_dir = "{volumes.as_posix()}"\n[paths]\n'
                          f'index_db = "{(base / "photos.db").as_posix()}"\n'
                          '[approved_volumes]\nmaster = "fault-master"\nt7 = "fault-t7"\n', encoding="utf-8")
        apply = [sys.executable, "-m", "phototools.sync", "--config", str(config), "--union", "--apply"]
        if adapter:
            adapter = [*adapter, str(base), scenario]
            apply = [*adapter, "recover"]
        if scenario == "same-mtime-corruption":
            seeded = run_checked([*adapter, "seed"] if adapter else apply)
            if PHOTO not in contents(backup).values():
                raise AssertionError("seed did not produce a healthy backup")
            path = master / OLD
            stamp = path.stat()
            path.write_text("X" + PHOTO[1:], encoding="utf-8")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            fresh = volumes / "fresh" / "98_photo"
            (fresh / "_index").mkdir(parents=True)
            (fresh / "_index/VOLUME_ID").write_text("name=fresh\nuuid=fault-fresh\n", encoding="utf-8")
            with config.open("a", encoding="utf-8") as stream:
                stream.write('fresh = "fault-fresh"\n')
            recovery = run_checked(apply)
            if any(PHOTO not in contents(root).values() for root in (backup, fresh)):
                raise AssertionError("recovery lost the healthy replica or failed to copy it to fresh")
            return seeded, recovery
        if scenario == "ingest-partial":
            populate(base / "card", {"a.jpg": PHOTO})
        if scenario in ("move-before-unlink", "ledger-commit"):
            run_checked(apply)
            (master / NEW).parent.mkdir()
            (master / OLD).rename(master / NEW)
        if scenario in ("ledger-delete", "ledger-restore"):
            populate(master, {KEEPER: PHOTO})
            run_checked(apply)
            delete_plan = base / "delete.csv"
            delete_plan.write_text(f"path,keeper\n{OLD},{KEEPER}\n", encoding="utf-8")
            ledger_cli = [sys.executable, "-m", "phototools", "--config", str(config)]
            if scenario == "ledger-restore":
                run_checked(ledger_cli + ["ledger-delete", "--plan", str(delete_plan), "--apply"])
                run_checked(apply)
        failed = run_checked([*adapter, "interrupt"] if adapter else [sys.executable, "-c",
                              "import sys; from fixtures.preservation.faults import crash_apply; "
                              "sys.exit(crash_apply(*sys.argv[1:]))", scenario, str(config), str(call)], CRASH)
        interrupted = {
            "partial-copy": {OLD: PHOTO[:4]},
            "move-before-unlink": {OLD: PHOTO, NEW: PHOTO},
            "ingest-partial": {},
            "ledger-commit": {NEW: PHOTO},
            "ledger-delete": {OLD: PHOTO, KEEPER: PHOTO},
            "ledger-restore": {KEEPER: PHOTO},
        }[scenario]
        if contents(backup) != interrupted:
            raise AssertionError(f"unexpected interrupted layout: {contents(backup)}")
        recovery = 0
        if scenario == "ledger-delete":
            row, = union.rd(master, "ledger")
            receipt = union.quarantine_receipt(master, row)
            quarantined = master / "_index/quarantine" / json.loads(receipt.read_text())["name"]
            if contents(master) != interrupted or quarantined.read_text() != PHOTO:
                raise AssertionError("delete did not stop after writing its quarantine receipt")
        if scenario == "ledger-restore":
            if contents(master) != interrupted or union.rd(master, "ledger")[-1]["master"]:
                raise AssertionError("restore did not stop before publishing the file")
            recovery += run_checked(ledger_cli + ["ledger-restore", "--path", OLD,
                                                  "--sha256", union.digest(master / KEEPER), "--apply"])
        if scenario == "ingest-partial":
            run_checked(apply)  # union between crash and ingest recovery must see no partial
            if contents(master) or contents(backup):
                raise AssertionError("union exposed the staged partial")
            recovery += run_checked([sys.executable, "-m", "phototools.ingest", *ingest_args(config)])
            staged = list((master / "_index/ingest_tmp").iterdir())
            quarantined = list((master / "_index/quarantine").iterdir())
            if staged or [p.read_text() for p in quarantined] != [PHOTO[:4]]:
                raise AssertionError("ingest did not quarantine its staged partial")
        recovery += run_checked(apply)
        expected = {{"partial-copy": OLD, "ingest-partial": INGESTED}.get(scenario, NEW): PHOTO}
        if scenario in ("ledger-delete", "ledger-restore"):
            expected = {KEEPER: PHOTO}
            if scenario == "ledger-restore":
                expected[OLD] = PHOTO
        if contents(master) != expected or contents(backup) != expected:
            raise AssertionError("recovery did not converge to the expected paths and bytes")
        run_checked(apply)
        for root in () if adapter else (master, backup):
            plan = json.loads((union.udir(root) / "plan.json").read_text(encoding="utf-8"))
            if not plan["complete"] or plan["actions"] or contents(root) != expected:
                raise AssertionError("post-recovery rerun was not a no-op")
        return failed, recovery


def seeded_convergence(seed):
    rng = random.Random(seed)
    names = ["master", "t7", "euisuh"]
    rng.shuffle(names)
    online = rng.choice(["t7", "euisuh"])
    fault, count = rng.choice([("ledger-commit", 12), ("journal-fsync", 8)])
    call = rng.randint(1, count)
    old, new, keeper, retired = (f"{rng.randrange(10000)}/{name}.jpg" for name in
                                 ("old", "new", "keeper", "retired"))
    original, edited = (rng.randbytes(32).hex() for _ in range(2))
    with tempfile.TemporaryDirectory(prefix="photo-convergence-") as folder:
        base = Path(folder).resolve()
        roots = {v: base / "volumes" / v / "98_photo" for v in names}
        master = roots["master"]
        initial = {old: original, keeper: original, retired: original}
        for name, root in roots.items():
            populate(root, initial if name == "master" else {})
            (root / "_index").mkdir()
            (root / "_index/VOLUME_ID").write_text(f"name={name}\nuuid=seed-{name}\n", encoding="utf-8")
        config = base / "config.toml"
        config.write_text(f'[discovery]\nvolumes_dir = "{base / "volumes"}"\n[paths]\n'
                          f'index_db = "{base / "photos.db"}"\n[approved_volumes]\n'
                          + "".join(f'{v} = "seed-{v}"\n' for v in names), encoding="utf-8")
        cli = [sys.executable, "-m", "phototools", "--config", str(config)]
        apply = cli + ["sync", "--union", "--apply"]
        run_checked(apply)
        plan = base / "plan.csv"
        plan.write_text(f"path,keeper\n{old},{keeper}\n{retired},{keeper}\n", encoding="utf-8")
        run_checked(cli + ["ledger-delete", "--plan", str(plan), "--apply"])
        run_checked(apply + ["--volumes", f"master,{online}"])
        before = union.digest(master / keeper)
        run_checked(cli + ["ledger-restore", "--path", old, "--sha256", before, "--apply"])
        run_checked(apply + ["--volumes", f"master,{online}"])
        (master / old).write_text(edited, encoding="utf-8")
        after = union.digest(master / old)
        plan.write_text(f"path,old_sha256,new_sha256\n{old},{before},{after}\n", encoding="utf-8")
        run_checked(cli + ["ledger-replace", "--plan", str(plan), "--apply"])
        (master / new).parent.mkdir(exist_ok=True)
        (master / old).rename(master / new)
        failed = run_checked([sys.executable, "-c",
                              "import sys; from fixtures.preservation.faults import crash_apply; "
                              "sys.exit(crash_apply(*sys.argv[1:]))", fault, str(config), str(call)], CRASH)
        recovery = run_checked(apply)
        run_checked(apply)
        for name, root in roots.items():
            plan_data = json.loads((union.udir(root) / "plan.json").read_text(encoding="utf-8"))
            actual = contents(root)
            if actual != {new: edited, keeper: original} or not plan_data["complete"] or plan_data["actions"]:
                raise AssertionError(f"seed {seed}, {name}: archive did not converge: {actual}, {plan_data}")
            quarantine = root / "_index/quarantine"
            if original not in [p.read_text(encoding="utf-8") for p in quarantine.iterdir()]:
                raise AssertionError(f"seed {seed}, {name}: retired bytes missing from quarantine")
        print(f"PASS seed {seed} ({fault} {call}/{count}): interrupted {failed:.3f}s, recovery {recovery:.3f}s")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS, nargs="?")
    parser.add_argument("--seed", type=int, action="append", help="run the three-drive convergence scenario; repeat for more seeds")
    parser.add_argument("--adapter", nargs=argparse.REMAINDER, help="Command receiving workspace, scenario and phase")
    args = parser.parse_args()
    if args.adapter and (args.seed or args.scenario and args.scenario not in PORTABLE):
        parser.error("external adapters support partial-copy and same-mtime-corruption")
    if args.seed:
        if args.scenario:
            parser.error("choose a scenario or --seed")
        for seed in args.seed:
            seeded_convergence(seed)
        return 0
    scenarios = PORTABLE if args.adapter else SCENARIOS
    for scenario in (args.scenario,) if args.scenario else scenarios:
        # Two drives, two ledger writes and three inventory bookkeeping writes per drive.
        for call in range(1, 9 if scenario == "ledger-commit" else 2):
            initial, recovery = benchmark(scenario, call, args.adapter)
            label = f"{scenario} ({call}/8)" if scenario == "ledger-commit" else scenario
            phase = "seed" if scenario == "same-mtime-corruption" else "interrupted"
            print(f"PASS {label}: {phase} {initial:.3f}s, recovery {recovery:.3f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
