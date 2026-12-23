"""Author ledger rows for deletes, in-place replaces and restores. Master only; dry run unless `apply`.

`delete`: quarantine the placement on the master (never unlink) after proving a keeper copy with the
same sha256, and log a tombstone (path + sha256). `replace`: log an in-place edit (old sha -> new sha
at the same path) the caller already made. `restore`: undo a delete. Every other drive follows at its
next union sync (see union.py: tombstones, replace); a drive plugged in later gets the row then.
Plan CSVs: delete `path,keeper[,sha256][,reason]`; replace `path,old_sha256,new_sha256`.
"""

import csv
import os
from pathlib import PurePosixPath
import re
from . import config
from .metadata import directory_fd, writer_lock
from .regroup import IDX, now, rd, wr
from .sync import check_root, digest, target_path
from .union import copy_name, fold, move_exclusive, quarantine, tombstones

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
            if digest(kf) != sha or r.get("sha256", sha) not in ("", sha):
                raise ValueError("keeper or planned sha256 differs from the file")
        except (ValueError, OSError) as error:
            print(f"SKIP    {p}: {error}")
            bad += 1
            continue
        old = dead.get((fold(p), sha))
        print(f"{'DELETE' if apply else 'WOULD DELETE':<7} {p} (sha {sha[:8]}, keeper {k})"
              + (" [already in ledger]" if old and old["op"] == "delete" else ""))
        todo.append((p, k, sha, pf.stat().st_size, r.get("reason") or "duplicate"))
    if apply and todo:
        mine = []
        for p, k, sha, size, why in todo:  # ledger first: a crash leaves the row, a rerun finishes the move
            row = dead.get((fold(p), sha))
            mine.append(row if row and row["op"] == "delete" else add_row(ledger, "delete", p, k, sha, size, "", reason=why))
        wr(master, "ledger", ledger)
        notes = []
        for (p, k, sha, size, why), row in zip(todo, mine):
            pf, kf = target_path(master, p), target_path(master, k)
            if pf.samefile(kf) or digest(pf) != sha or digest(kf) != sha:
                raise OSError(f"changed since check, left alone: {p}")
            quarantine(master, p, notes, sha)
            row["master"] = "done"
        wr(master, "ledger", ledger)
        gone = {p for p, *_ in todo}
        state = rd(master, "state")
        if state:
            wr(master, "state", [s for s in state if s["rel"] not in gone])
        wr(master, "deleted", rd(master, "deleted") + [{"ts": now(), "rel": p, "sha256": sha} for p, _, sha, *_ in todo])
        print("\n".join(notes))
    print(f"ledger-delete: {'quarantined' if apply else 'would quarantine'} {len(todo)}, skipped {bad}"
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
    ledger = rd(master, "ledger")
    row = tombstones(ledger).get((fold(rel), sha))
    qdir = master / IDX / "quarantine"
    if not HEX.fullmatch(sha) or (master / IDX).is_symlink() or qdir.is_symlink():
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
    found = [q for q in sorted(qdir.glob(f"{sha[:8]}_*")) if not q.is_symlink() and q.is_file() and digest(q) == sha] if qdir.is_dir() else []
    if not found:
        raise ValueError(f"{sha[:8]} not in the master's quarantine")
    print(f"{'RESTORE' if apply else 'WOULD RESTORE'} {found[0].name} -> {dest}")
    if apply:
        if not pending:
            pending = add_row(ledger, "restore", rel, dest, sha, found[0].stat().st_size, "")
            wr(master, "ledger", ledger)
        with directory_fd(master / IDX) as index:
            os.fsync(index)
        move_exclusive(found[0], target, sha)
        pending["master"] = "done"
        wr(master, "ledger", ledger)
    return 0
