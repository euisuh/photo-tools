"""Author ledger rows for deletes, in-place replaces and restores. Master only; dry run unless `apply`.

`delete`: quarantine the placement on the master (never unlink) after proving a keeper copy with the
same sha256, and log a tombstone (path + sha256). `replace`: log an in-place edit (old sha -> new sha
at the same path) the caller already made. `restore`: undo a delete. Every other drive follows at its
next union sync (see union.py: tombstones, replace); a drive plugged in later gets the row then.
Plan CSVs: delete `path,keeper[,sha256][,reason]`; replace `path,old_sha256,new_sha256`.
"""

import csv
import json
import os
from pathlib import PurePosixPath
import re
from . import config
from .metadata import directory_fd, metadata_open, writer_lock
from .regroup import IDX, now, rd, wr
from .sync import check_root, digest, target_path
from .union import copy_name, fold, move_exclusive, quarantine, quarantine_receipt, tombstones

HEX = re.compile(r"^[0-9a-f]{64}$")


def read_plan(path, need):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if rows and not set(need) <= set(rows[0]):
        raise ValueError(f"{path}: needs columns {', '.join(need)}")
    return [{k: (v or "").strip() for k, v in r.items() if k} for r in rows]


def add_row(ledger, op, old, new, sha, size, cell, new_sha="", reason=""):
    seq = max([int(r["seq"]) for r in ledger if r["origin"] == "master"] + [0]) + 1
    row = {"seq": seq, "ts": now(), "origin": "master", "op": op, "old_rel": old, "new_rel": new, "sha256": sha,
           "size": size, "master": cell, "new_sha256": new_sha, "reason": reason}
    ledger.append(row)
    return row


def delete(cfg, plan, apply=False):
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master, enabled=apply):
        if apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _delete(master, plan, apply)


def _delete(master, plan, apply):
    ledger = rd(master, "ledger")
    dead = tombstones(ledger)
    rows = read_plan(plan, ("path", "keeper"))
    paths = {fold(str(PurePosixPath(r["path"]))) for r in rows}
    todo, bad = [], 0
    for r in rows:
        p, k = (str(PurePosixPath(r[key])) for key in ("path", "keeper"))
        try:
            pf, kf = target_path(master, p), target_path(master, k)
            if not pf.is_file() or not kf.is_file():
                raise ValueError("path or keeper is not a file on the master")
            if fold(k) in paths or pf.samefile(kf):
                raise ValueError("keeper is the path itself or is also being deleted")
            sha = digest(pf)
            if digest(kf) != sha or r.get("sha256", sha).lower() not in ("", sha):
                raise ValueError("keeper or planned sha256 differs from the file")
            if (fold(k), sha) in dead:
                raise ValueError("keeper is itself pending deletion")
        except (ValueError, OSError) as error:
            print(f"SKIP    {p}: {error}")
            bad += 1
            continue
        todo.append((p, k, sha, pf.stat().st_size, r.get("reason") or "duplicate"))
    if len(paths) != len(rows):
        raise ValueError("Duplicate normalized paths in delete plan")
    for p, k, sha, _, _ in todo:
        old = dead.get((fold(p), sha))
        print(f"{'DELETE' if apply else 'WOULD DELETE':<7} {p} (sha {sha[:8]}, keeper {k})"
              + (" [already in ledger]" if old and old["op"] == "delete" else ""))
    if apply and todo:
        mine = []
        for p, k, sha, size, why in todo:  # ledger first: a crash leaves the row, a rerun finishes the move
            row = dead.get((fold(p), sha))
            mine.append(row if row and row["op"] == "delete" else add_row(ledger, "delete", p, k, sha, size, "", reason=why))
        wr(master, "ledger", ledger)
        notes, completed = [], []
        try:
            for (p, k, sha, size, why), row in zip(todo, mine):
                try:
                    pf, kf = target_path(master, p), target_path(master, k)
                    if pf.samefile(kf) or digest(pf) != sha or digest(kf) != sha:
                        raise ValueError("changed since check; left alone")
                except (OSError, ValueError) as error:
                    print(f"SKIP    {p}: {error}")
                    bad += 1
                    continue
                quarantine(master, p, notes, sha, delete_row=row)
                row["master"] = "done"
                completed.append((p, sha))
        finally:
            wr(master, "ledger", ledger)
            gone = {p for p, _ in completed}
            state = rd(master, "state")
            if gone and state:
                wr(master, "state", [s for s in state if s["rel"] not in gone])
            if completed:
                wr(master, "deleted", rd(master, "deleted") + [
                    {"ts": now(), "rel": p, "sha256": sha} for p, sha in completed])
        print("\n".join(notes))
    count = len(completed) if apply and todo else len(todo)
    print(f"ledger-delete: {'quarantined' if apply else 'would quarantine'} {count}, skipped {bad}"
          + ("" if apply else " (dry run; --apply to execute on the master, other drives follow via union sync)"))
    return bad


def replace(cfg, plan, apply=False):
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master, enabled=apply):
        if apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _replace(master, plan, apply)


def _replace(master, plan, apply):
    ledger = rd(master, "ledger")
    dead = tombstones(ledger)
    todo, bad = [], 0
    for r in read_plan(plan, ("path", "old_sha256", "new_sha256")):
        p, old, new = r["path"], r["old_sha256"].lower(), r["new_sha256"].lower()
        try:
            pf = target_path(master, p)
            if not (HEX.match(old) and HEX.match(new)) or old == new:
                raise ValueError("old_sha256 and new_sha256 must be different 64-char hex digests")
            if not pf.is_file() or digest(pf) != new:
                raise ValueError("file on the master is missing or does not hash to new_sha256")
        except (ValueError, OSError) as error:
            print(f"SKIP    {p}: {error}")
            bad += 1
            continue
        row = dead.get((fold(p), old))
        if row and row["op"] == "replace" and row["new_sha256"] == new:
            print(f"SKIP    {p}: already in ledger")
            continue
        print(f"{'REPLACE' if apply else 'WOULD REPLACE':<7} {p} {old[:8]} -> {new[:8]}")
        todo.append((p, old, new, pf.stat().st_size))
    if apply and todo:
        for p, old, new, size in todo:
            add_row(ledger, "replace", p, p, old, size, "done", new, "in-place edit")
        wr(master, "ledger", ledger)
    print(f"ledger-replace: {'recorded' if apply else 'would record'} {len(todo)}, skipped {bad}")
    return bad


def restore(cfg, rel, sha, apply=False):
    """Undo a delete: move the quarantined file back on the master and void the tombstone."""
    master = check_root(cfg["roots"]["master"])
    with writer_lock(master, enabled=apply):
        if apply:
            config.require_approved(cfg, "master", config.volume_id(master))
        return _restore(master, rel, sha, apply)


def _restore(master, rel, sha, apply):
    sha = sha.strip().lower()
    if not HEX.fullmatch(sha):
        raise ValueError("sha256 must be 64 hex chars")
    ledger = rd(master, "ledger")
    row = tombstones(ledger).get((fold(rel), sha))
    qdir = master / IDX / "quarantine"
    if (master / IDX).is_symlink() or qdir.is_symlink():
        raise ValueError("Unsafe quarantine lookup")
    previous = next((r for r in reversed(ledger) if r["origin"] == "master"
                     and fold(r["old_rel"]) == fold(rel) and r["sha256"] == sha), None)
    pending = previous if not row and previous and previous["op"] == "restore" and not previous["master"] else None
    if pending:
        dest = pending["new_rel"]
        target = target_path(master, dest)
        if target.exists():
            if not target.is_file() or digest(target) != sha:
                raise ValueError(f"pending restore destination has different content: {dest}")
            print(f"{'RESTORE' if apply else 'WOULD RESTORE'} {dest} (already published)")
            if apply:
                pending["master"] = "done"
                wr(master, "ledger", ledger)
            return 0
    elif row and row["op"] == "delete":
        dest = rel if not target_path(master, rel).exists() else copy_name(rel, "restore", sha)
        target = target_path(master, dest)
        if target.exists():
            raise FileExistsError(target)
    else:
        raise ValueError(f"no active delete tombstone for {rel} {sha[:8]}")
    delete_row = row
    if pending:
        delete_row = next((r for r in reversed(ledger[:ledger.index(pending)]) if r["op"] == "delete"
                           and fold(r["old_rel"]) == fold(rel) and r["sha256"] == sha), None)
    try:
        if delete_row is None:
            raise FileNotFoundError
        with metadata_open(quarantine_receipt(master, delete_row), "r") as stream:
            proof = json.load(stream)
    except FileNotFoundError:
        raise ValueError(f"No quarantine receipt for {rel}; recover legacy deletes manually") from None
    name = proof.get("name")
    if not isinstance(name, str) or not name.startswith(f"{sha[:8]}_") or PurePosixPath(name).name != name:
        raise ValueError("Invalid quarantine receipt")
    source = qdir / name
    if source.is_symlink() or not source.is_file() or source.stat().st_ino != proof.get("ino") or digest(source) != sha:
        raise ValueError(f"Recorded quarantine copy missing or changed: {name}")
    print(f"{'RESTORE' if apply else 'WOULD RESTORE'} {name} -> {dest}")
    if apply:
        if not pending:
            pending = add_row(ledger, "restore", rel, dest, sha, source.stat().st_size, "")
            wr(master, "ledger", ledger)
        with directory_fd(master / IDX) as index:
            os.fsync(index)
        move_exclusive(source, target, sha)
        pending["master"] = "done"
        wr(master, "ledger", ledger)
    return 0
