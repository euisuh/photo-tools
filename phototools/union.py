"""Union sync: every plugged volume ends up holding every placement any of them holds.

Identity is sha256, a path is only a placement. Moves found on any volume go into the
shared ledger with `origin` and are replayed on the others; then missing placements are
copied in every direction. Media is never deleted or overwritten: copies go through
`copy_new` (exclusive reservation), moves through `move_exclusive` (never onto an existing
path), and a different file already at a path makes the incoming copy land at
`<stem>__from-<origin>-<sha8>[-n]<ext>`. A file deleted on one drive comes back, unless the ledger
holds a `delete` tombstone (path + sha256, see ledger.py): then every plugged drive moves that
placement into `_index/quarantine/` (after verifying a keeper copy) and the placement is never
copied again. `replace` rows (path, old sha -> new sha) make a stale drive take the new version;
the old one is quarantined. A `restore` row voids a tombstone.

Run state lives on the drives, so any machine can continue: `<vol>/_index/union/` holds the
hash cache (`cache.csv`), the apply journal (`journal.jsonl`) and that volume's part of the
last apply plan (`plan.json`); no absolute paths or host names. A dry run (default) writes
only the hash cache there, plus a local report. `--apply` saves the plan, verifies every copy
by sha256, and writes per-volume metadata (ledger first, then state.csv, pending/deleted) only
after every action succeeded. A planned file that cannot be placed is listed and fails the run.
"""

from collections import deque
from contextlib import ExitStack
import csv
import ctypes
import hashlib
import html
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import threading
import time
from . import config, db
from .config import guarded
from .metadata import atomic_output, copy_metadata, directory_fd, metadata_open, writer_lock
from .regroup import IDX, FILES, LEGACY_CELLS, now, rd, record_moves, wr
from .sync import cached_sha, check_root, copy_new, digest, inventory, target_path

RANK = {"done": 3, "absent": 2, "conflict": 1}
COPY_NAME = re.compile(r"^(.+)__from-([^/]+?)-([0-9a-f]{8})(?:-\d+)?$")
BAD_NAME = re.compile(r'[\x00-\x1f"*:<>?\\|]|[. ]$')  # exFAT refuses these
MASTER_COPIES = ("groups.csv", "photos.db", "tags.csv")
PROGRESS_SECONDS = 30
SPACE_MARGIN = 64 << 20


def fold(rel):
    return config.nfc(rel).lower()  # exFAT and APFS both fold case


def base_of(rel, sha):
    """`x/p__from-t7-<sha8>[-n].jpg` holding that sha is the conflict copy of `x/p.jpg`."""
    p = PurePosixPath(rel)
    m = COPY_NAME.match(p.stem)
    return str(p.with_name(m[1] + p.suffix)) if m and sha.startswith(m[3]) else rel


def copy_name(rel, origin, sha, n=1):
    p = PurePosixPath(rel)
    return str(p.with_name(f"{p.stem}__from-{origin}-{sha[:8]}{f'-{n}' if n > 1 else ''}{p.suffix}"))


def bad_name(rel):
    return any(BAD_NAME.search(part) for part in PurePosixPath(rel).parts)


def rename_exclusive(old, new):
    rename = ctypes.CDLL(None, use_errno=True).renamex_np
    if rename(os.fsencode(old), os.fsencode(new), 0x4):  # RENAME_EXCL
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), new)


def move_exclusive(old, new, sha=None, on_open=None, *, allow_copy=True, on_ready=None):
    """Move that can never replace `new`: a hard link fails if `new` exists; where links are
    unsupported (exFAT) an exclusive `xb` copy is made instead. The source goes only after
    the destination is proven to hold its bytes."""
    sha = sha or digest(old)
    new.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(old, new)
    except FileExistsError:
        raise
    except OSError:
        if not allow_copy:
            if sys.platform != "darwin":
                raise
            rename_exclusive(old, new)
            return
        copy_new(old, new, on_open)  # FileExistsError if new appeared
    if on_ready is not None:
        on_ready(new)
    finish_move(old, new, sha)


class Changed(OSError):
    """Content differs from the planned sha after the move step: both names are kept."""


def require_distinct_entries(old, new):
    # Hard links are valid recovery destinations. Aliased spellings of one name are not.
    if old == new or (old.is_file() and new.is_file() and old.samefile(new)
                      and old.parent.samefile(new.parent)
                      and (old.name == new.name
                           or not {old.name, new.name} <= set(os.listdir(old.parent)))):
        raise ValueError(f"Move source and destination are the same directory entry: {old} / {new}")


def finish_move(old, new, sha):
    """Drop the source only once the destination re-hashes to the planned sha (a hard link
    shares the inode, so this also catches a write that raced the link)."""
    if not new.is_file() or digest(new) != sha or (not os.path.samefile(old, new) and digest(old) != sha):
        raise Changed(f"changed during sync, both kept: {old} / {new}")
    # Sync new directories up to the common ancestor, including the entry for a newly created parent.
    old, new = old.absolute(), new.absolute()
    for directory in new.parents:
        with directory_fd(directory) as fd:
            os.fsync(fd)
        if old.is_relative_to(directory):
            break
    os.unlink(old)  # verified second name of the same bytes: the only removal in this module


def udir(root):
    return root / IDX / "union"


def probe(name, root, tick):
    root = check_root(root)
    os.listdir(root)
    tick()
    for directory in (root / IDX, udir(root), udir(root) / "reports"):
        if directory.is_symlink():
            raise ValueError(f"Symlinked union metadata: {directory}")
        if directory.is_dir():
            for path in directory.iterdir():
                if path.is_symlink():
                    raise ValueError(f"Symlinked union metadata: {path}")
    fields = config.volume_id(root)  # requires name= and uuid=
    if fields["name"] != name:
        raise ValueError(f"{root / IDX / 'VOLUME_ID'} says name={fields['name']!r}, expected {name!r}")
    return root, fields


def read_metadata(path):
    try:
        with metadata_open(path, "r") as stream:
            return stream.read()
    except FileNotFoundError:
        return ""


def state_row(rel, sha, size, mtime_ns, ino, ctime_ns=None):
    return {"rel": rel, "size": size, "mtime": mtime_ns // 10**9, "sha256": sha, "mtime_ns": mtime_ns, "ino": ino, "ctime_ns": ctime_ns}


def quarantine_size(qdir):
    """Bytes under qdir, or None if the tree can't be read (files may vanish mid-walk)."""
    def failed(error):
        raise error
    try:
        total = 0
        for directory, _, names in os.walk(qdir, onerror=failed):
            for name in names:
                try:
                    st = os.lstat(os.path.join(directory, name))
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
        return total
    except OSError:
        return None


def scan(name, root, cache_path, skip, tick, rehash=False):
    """Inventory with sha256. A cached sha (state.csv, then the on-drive resumable cache) is reused
    only on an exact (size, mtime_ns, inode, ctime_ns) match."""
    files = {rel: p for rel, p in inventory(root, tick).items() if fold(rel) not in skip}
    seen = {}
    for rel in files:
        if fold(rel) in seen:
            raise ValueError(f"{name}: case-only path collision: {seen[fold(rel)]} / {rel}")
        seen[fold(rel)] = rel
    prev = {r["rel"]: r for r in rd(root, "state")}
    cache = {}
    try:
        with metadata_open(cache_path, "r", newline="") as stream:
            reader = csv.DictReader(stream)
            legacy = reader.fieldnames != FILES["state"][1]
            if not legacy:
                cache = {r["rel"]: r for r in reader}  # last row wins
    except FileNotFoundError:
        legacy = False
    if legacy:
        with atomic_output(cache_path):
            pass
    stats, todo = {}, []
    for rel, path in files.items():
        st = path.stat()
        tick()
        key, sha = [st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns], None
        for rows in () if rehash else (prev, cache):
            sha = cached_sha(rows.get(rel), st)
            if sha:
                break
        stats[rel] = [*key[:3], sha, key[3]]
        if not sha:
            todo.append(rel)
    total = sum(stats[r][0] for r in todo)
    if len(todo) * 2 > len(files):
        print(f"warning: {name}: {len(todo)} of {len(files)} files ({total / 1e9:.1f} GB) not in sha cache; "
              f"hashing them all (resumable via {cache_path})")
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with metadata_open(cache_path, "a", newline="", buffering=1) as f:
        w = csv.DictWriter(f, FILES["state"][1])
        if f.tell() == 0:
            w.writeheader()
        start = shown = time.monotonic()
        done = 0
        for i, rel in enumerate(todo, 1):
            stats[rel][3] = digest(files[rel], tick)
            tick()
            w.writerow(state_row(rel, stats[rel][3], *stats[rel][:3], stats[rel][4]))
            done += stats[rel][0]
            if time.monotonic() - shown >= PROGRESS_SECONDS or i == len(todo):
                shown = time.monotonic()
                rate = done / max(shown - start, 1e-6)
                print(f"hashing {name}: {i}/{len(todo)} files, {done / 1e9:.1f}/{total / 1e9:.1f} GB, "
                      f"ETA {(total - done) / rate / 60 if rate else 0:.0f} min")
    return {"prev": prev, "stats": stats}


def merge_ledgers(copies, volumes=()):
    """Union of rows by (origin, seq); cells merged done > absent > conflict > ''.
    A row whose content differs between copies keeps the origin volume's (else the longest ledger's)."""
    cells = set(LEGACY_CELLS).union(volumes)
    sizes = {v: len(rows) for v, rows in copies}
    by_key, notes = {}, []
    for v, rows in copies:
        for r in rows:
            by_key.setdefault((r["origin"], int(r["seq"])), []).append((v, r))
    merged = []
    sig = lambda r: (r["op"], r["old_rel"], r["new_rel"], r["sha256"], r["new_sha256"])
    for key, got in by_key.items():
        got.sort(key=lambda g: (g[0] != key[0], -sizes[g[0]], g[0]))
        row = dict(got[0][1])
        for v, r in got[1:]:
            if sig(r) != sig(row):
                notes.append(f"ledger row {key[0]}:{key[1]} differs on {v}; kept {got[0][0]}'s copy")
                continue
            for c in cells:
                if RANK.get(r.get(c), 0) > RANK.get(row.get(c), 0):
                    row[c] = r[c]
        merged.append(row)
    return order_ledger(merged), notes


def order_ledger(rows):
    """Sequence is causal within an origin. Timestamps choose among available heads."""
    origins = {}
    for row in sorted(rows, key=lambda r: int(r["seq"])):
        origins.setdefault(row["origin"], deque()).append(row)
    ordered = []
    while origins:
        origin = min(origins, key=lambda name: (origins[name][0]["ts"], name))
        ordered.append(origins[origin].popleft())
        if not origins[origin]:
            del origins[origin]
    return ordered


def detect(name, scanned, ledger, ts):
    """Diff a volume against its own state.csv. Moves (gone+new with one sha) go to the ledger."""
    prev, stats = scanned["prev"], scanned["stats"]
    cur = {rel: s[3] for rel, s in stats.items()}
    gone, new = sorted(prev.keys() - cur.keys()), sorted(cur.keys() - prev.keys())
    modified = sorted(r for r in cur.keys() & prev.keys() if cur[r] != prev[r]["sha256"])
    # A recorded edit can be followed by a rename before the next scan.
    gone_sha = {fold(rel): prev[rel]["sha256"] for rel in gone}
    for row in ledger:
        path = fold(row["old_rel"])
        if row["op"] == "replace" and row["origin"] == name and row.get(name) == "done":
            if gone_sha.get(path) == row["sha256"]:
                gone_sha[path] = row["new_sha256"]
    pool = {}
    for rel in reversed(gone):
        pool.setdefault(gone_sha[fold(rel)], []).append(rel)
    moves, fresh = [], []
    for rel in new:
        if pool.get(cur[rel]):
            moves.append((pool[cur[rel]].pop(), rel))
        else:
            fresh.append(rel)
    seq = max([int(r["seq"]) for r in ledger if r["origin"] == name] + [0])
    latest = {r["sha256"]: r for r in ledger if r["op"] == "move"}  # ledger is in replay order
    for old, rel in moves:
        # Already the latest ledger move of this sha: an interrupted run (replayed rename, or a
        # crash between ledger and state write). Mark it done here instead of logging it twice.
        last = latest.get(cur[rel])
        if last and (last["old_rel"], last["new_rel"]) == (old, rel):
            last[name] = "done"
            continue
        seq += 1
        row = {"seq": seq, "ts": ts, "origin": name, "op": "move", "old_rel": old, "new_rel": rel,
               "sha256": cur[rel], "size": stats[rel][0], name: "done"}
        ledger.append(row)
        latest[cur[rel]] = row
    lost = sorted(r for rels in pool.values() for r in rels)
    return {"moves": moves, "fresh": fresh, "modified": modified, "lost": lost, "baseline": not prev}


class View:
    """Virtual inventory of one volume: fold(rel) -> [rel, sha, size, mtime_ns, ino, ctime_ns], plus sha -> rels."""

    def __init__(self, stats):
        self.held, self.shas = {}, {}
        for rel, (size, mtime_ns, ino, sha, ctime_ns) in stats.items():
            self.add(rel, sha, size, mtime_ns, ino, ctime_ns)

    def add(self, rel, sha, size, mtime_ns, ino, ctime_ns=None):
        self.held[fold(rel)] = [rel, sha, size, mtime_ns, ino, ctime_ns]
        self.shas.setdefault(sha, set()).add(rel)

    def drop(self, rel):
        old = self.held.pop(fold(rel))
        self.shas[old[1]].discard(old[0])
        return old

    def restat(self, rel, path):
        sha = self.drop(rel)[1]
        st = path.stat()
        self.add(rel, sha, st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)


def replay(vols, views, ledger, out, dead):
    """Plan moves and replacements in ledger order. Deletes wait for the final keeper layout."""
    rank = {id(r): (r["origin"] != "master", i) for i, r in enumerate(ledger)}
    rivals = {}
    for r in ledger:
        if r["op"] == "move":
            rivals.setdefault((r["sha256"], fold(r["old_rel"])), []).append(r)
    # Link verified transitions by placement and content, even when clocks disagree.
    transitions, replacements = {}, {}
    for r in ledger:
        op, sha = r["op"], r["sha256"]
        key = fold(r["old_rel"]), sha
        if op == "replace" and key in dead and dead[key]["op"] == "replace" and r.get(r["origin"]) == "done":
            replacements.setdefault(key, set()).add((fold(r["new_rel"]), r["new_sha256"]))
            if len(replacements[key]) > 1:
                raise ValueError(f"Ambiguous replacement history at {r['old_rel']}")
        if r.get(r["origin"]) == "done" and (op == "move" or op == "replace" and dead.get(key) is r):
            transitions.setdefault(key, []).append(r)
    across_moves, predecessors = {}, {}
    for r in ledger:
        if r["op"] != "replace" or dead.get((fold(r["old_rel"]), r["sha256"])) is not r:
            continue
        chain, seen = [r], {id(r)}
        while True:
            tail = chain[-1]
            sha = tail["new_sha256"] if tail["op"] == "replace" else tail["sha256"]
            candidates = [n for n in transitions.get((fold(tail["new_rel"]), sha), ())
                          if n["origin"] != tail["origin"] or int(n["seq"]) > int(tail["seq"])]
            # A later transition on the same origin can revisit this placement.
            # Keep the first eligible edge from each origin before checking for forks.
            first_by_origin = {}
            for candidate in sorted(candidates, key=lambda n: int(n["seq"])):
                first_by_origin.setdefault(candidate["origin"], candidate)
            candidates = list(first_by_origin.values())
            if not candidates:
                break
            if len(candidates) > 1:
                raise ValueError(f"Ambiguous replacement history at {tail['new_rel']}")
            nxt = candidates[0]
            if id(nxt) in seen:
                raise ValueError(f"Unresolved replacement cycle at {tail['new_rel']}")
            seen.add(id(nxt))
            chain.append(nxt)
        if any(n["op"] == "move" for n in chain):
            for n in chain:
                across_moves[id(n)] = sha
            for first, second in zip(chain, chain[1:]):
                predecessors.setdefault(id(second), []).append(first)

    ordered, visited = [], set()

    def visit(r):
        if id(r) in visited:
            return
        visited.add(id(r))
        for first in predecessors.get(id(r), ()):
            visit(first)
        ordered.append(r)

    for r in ledger:
        visit(r)
    for r in ordered:
        if r["op"] == "replace":
            replay_tombstones(vols, views, [r], out, dead, across_moves.get(id(r)))
        if r["op"] != "move":
            continue
        sha = r["sha256"]
        versions = (sha, across_moves.get(id(r), sha))
        for v in vols:
            if v == r["origin"] or r.get(v) in ("done", "absent"):
                continue
            view = views[v]
            # Same sha moved differently by two volumes: master wins, else the earliest.
            beaten = any(x["origin"] != r["origin"] and x["origin"] != v and x.get(v) not in ("done", "absent") and rank[id(x)] < rank[id(r)]
                         for x in rivals[(sha, fold(r["old_rel"]))])
            o, n = view.held.get(fold(r["old_rel"])), view.held.get(fold(r["new_rel"]))
            if n and n[1] in versions:
                r[v] = "done"
            elif not beaten and o and o[1] in versions and not n and not bad_name(r["new_rel"]):
                view.drop(o[0])
                view.add(r["new_rel"], o[1], *o[2:])
                out["actions"].append({"kind": "move", "vol": v, "row": [r["origin"], int(r["seq"])],
                                       "src_rel": o[0], "rel": r["new_rel"],
                                       "sha": o[1], "size": o[2], "status": "pending"})
                r[v] = "done"  # committed only if apply succeeds
            elif not beaten and not o and not n and not view.shas.get(sha):
                r[v] = "absent"  # never had it: the copy step places it at new_rel
            else:
                r[v] = "conflict"
                out["move_conflicts"].append(f"{v}: {r['origin']}:{r['seq']} {r['old_rel']} -> {r['new_rel']}")


def tombstones(ledger):
    """(fold(path), sha256) -> the delete/replace row that kills that placement. A later `restore`
    row voids it. A confirmed replacement can revive an earlier version from the same origin."""
    dead = {}
    for r in order_ledger(ledger):
        key = (fold(r["old_rel"]), r["sha256"])
        if r["op"] in ("delete", "replace"):
            if r["op"] == "replace" and r.get(r["origin"]) == "done":
                revived = (key[0], r["new_sha256"])
                previous = dead.get(revived)
                if previous and previous["op"] == "replace" and previous["origin"] == r["origin"] and revived != key:
                    del dead[revived]
            dead[key] = r
        elif r["op"] == "restore":
            dead.pop(key, None)
    return dead


def replay_tombstones(vols, views, ledger, out, dead, renamed_sha=None):
    """Plan the given delete/replace rows on every plugged volume. Cell `done` = nothing left to do there;
    `conflict` = refused (retried every run); empty = pending (no source plugged now).
    Replace actions go into out["actions"] now (before plan_copies, so the new version lands at the
    path instead of a __from- copy); retires are returned and planned after plan_copies."""
    live = lambda rel, sha: (fold(rel), sha) not in dead

    def current(row):
        """Newest version of a replace chain at the same path (A->B, B->C gives C)."""
        seen = set()
        while True:
            if row["sha256"] in seen:
                raise ValueError(f"Unresolved replacement cycle at {row['old_rel']}")
            seen.add(row["sha256"])
            nxt = dead.get((fold(row["old_rel"]), row["new_sha256"]))
            if not nxt or nxt["op"] != "replace":
                return row["new_sha256"]
            row = nxt

    retire = []
    for r in ledger:
        if dead.get((fold(r["old_rel"]), r["sha256"])) is not r:
            continue
        path, sha, new = r["old_rel"], r["sha256"], r["new_sha256"]
        if r["op"] == "replace":
            new = renamed_sha or current(r)
        for v in vols:  # no skip on `done`: the state of the drive decides, so a stale file that reappears is handled again
            view = views[v]
            o = view.held.get(fold(path))
            where = f"{v}: {r['origin']}:{r['seq']} {r['op']} {path}"
            if r["op"] == "delete":
                if not o or o[1] != sha:  # gone, or other content at that path: never touched
                    r[v] = "done"
                elif not any(live(x, sha) for w in vols for x in views[w].shas.get(sha, ())):
                    r[v] = "conflict"
                    out["move_conflicts"].append(f"{where}: no keeper copy of {sha[:8]} on any plugged drive; kept")
                else:
                    view.drop(o[0])
                    retire.append(({"kind": "retire", "vol": v, "rel": o[0], "src_rel": o[0], "sha": sha, "size": o[2],
                                    "row": [r["origin"], int(r["seq"])], "status": "pending"}, o))
                    r[v] = "done"  # committed only if apply succeeds
            elif (not o or o[1] == new
                  or o[1] == r["new_sha256"] and (renamed_sha or dead.get((fold(path), o[1])))):
                r[v] = "done"  # (a middle version is the next row's business)  # nothing to replace; the copy step brings the new version if missing
            elif o[1] != sha:
                r[v] = "conflict"
                out["move_conflicts"].append(f"{where}: file has neither the old nor the new content; kept")
            else:
                srcs = sorted(((w, x) for w in vols for x in views[w].shas.get(new, ()) if live(x, new)),
                              key=lambda s: (fold(s[1]) != fold(path), s[0] != "master", s))
                if not srcs:
                    out["notes"].append(f"{where}: new version not on any plugged drive; waits")
                    continue
                w, x = srcs[0]
                size = views[w].held[fold(x)][2]
                view.drop(o[0])
                view.add(o[0], new, size, None, None)
                out["actions"].append({"kind": "replace", "vol": v, "src_vol": w, "src_rel": x, "rel": o[0],
                                       "sha": new, "old_sha": sha, "old_size": o[2], "size": size, "row": [r["origin"], int(r["seq"])],
                                       "status": "pending"})
                r[v] = "done"
    return retire


def plan_retires(views, retire, ledger, out, dead):
    """After plan_copies: pick the keeper each tombstoned placement relies on, on its own drive."""
    rows = {(r["origin"], int(r["seq"])): r for r in ledger}
    early = []  # keeper already on disk: retire first, so a copy of other content may take the freed path
    for a, o in retire:
        view = views[a["vol"]]
        keepers = sorted(x for x in view.shas.get(a["sha"], ()) if (fold(x), a["sha"]) not in dead)
        if not keepers:  # the copy could not be placed: undo the plan for this placement
            rows[tuple(a["row"])][a["vol"]] = "conflict"
            view.add(*o)
            out["move_conflicts"].append(f"{a['vol']}: {a['rel']}: keeper copy could not be placed; kept")
            continue
        on_disk = [x for x in keepers if view.held[fold(x)][3] is not None]
        a["keeper"] = (on_disk or keepers)[0]
        (early if on_disk else out["actions"]).append(a)
    n = next((i for i, a in enumerate(out["actions"]) if a["kind"] == "copy"), len(out["actions"]))
    out["actions"][n:n] = early


def plan_copies(vols, views, ledger, out, dead=()):
    excluded = {(v, fold(r["new_rel"]), r["sha256"]) for r in ledger if r["op"] == "move" for v in vols if r.get(v) == "conflict"}
    placements = {}
    for v in vols:
        for rel, sha, size, *_ in views[v].held.values():
            if (fold(rel), sha) not in dead:  # a tombstoned placement is never a copy source: no resurrection
                placements.setdefault((rel, sha), (v, size))
    bases = {}
    for rel, sha in placements:
        bases.setdefault(sha, set()).add(fold(base_of(rel, sha)))
    out["duplicates"] = sorted(sha for sha, b in bases.items() if len(b) > 1)
    present = {v: {(sha, fold(base_of(rel, sha))) for rel, sha, *_ in views[v].held.values()} for v in vols}
    for (rel, sha), (src, size) in sorted(placements.items()):
        base = base_of(rel, sha)
        key = sha, fold(base)
        for v in vols:
            view = views[v]
            if key in present[v]:
                continue  # placement (or one of its conflict copies) already there
            if (v, fold(rel), sha) in excluded and view.shas.get(sha):
                continue  # move conflict: v keeps its own placement of this sha
            dest, n = rel, 1
            if fold(dest) in view.held:  # same path, different content: keep both
                out["path_conflicts"].add(base)
                dest = copy_name(base, src, sha)
                while fold(dest) in view.held:  # occupied by other content: next deterministic name
                    n += 1
                    dest = copy_name(base, src, sha, n)
            if (fold(dest), sha) in dead:
                continue  # a generated conflict name can be tombstoned too
            if bad_name(dest) or any(fold(str(p)) in view.held for p in PurePosixPath(dest).parents):
                out["unplaced"].append(f"{v}: {dest} (sha {sha[:8]} from {src}) cannot be created: name or parent is a file")
                continue
            view.add(dest, sha, size, None, None)
            present[v].add((sha, fold(base_of(dest, sha))))
            out["actions"].append({"kind": "copy", "vol": v, "src_vol": src, "src_rel": rel, "rel": dest,
                                   "sha": sha, "size": size, "status": "pending"})


def save(path, plan):
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(path) as f:
        json.dump(plan, f, ensure_ascii=False, indent=1)


def quarantine_receipt(root, row):
    identity = [row["origin"], int(row["seq"]), row["old_rel"], row["sha256"]]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return root / IDX / "quarantine_receipts" / f"{key}.json"


def quarantine(root, rel, notes, sha=None, *, delete_row=None):
    """Move a file (partial copy, tombstoned or replaced placement) into _index/quarantine/ (never deleted)."""
    path = target_path(root, rel)
    qdir = root / IDX / "quarantine"
    if (root / IDX).is_symlink() or qdir.is_symlink():
        raise ValueError(f"Symlinked quarantine: {qdir}")
    qdir.mkdir(parents=True, exist_ok=True)
    sha = sha or digest(path)
    dest, n = qdir / f"{sha[:8]}_{path.name}", 1
    while dest.exists():
        n += 1
        dest = qdir / f"{sha[:8]}_{n}_{path.name}"
    if delete_row is None:
        move_exclusive(path, dest, sha)
    else:
        def record(destination):
            proof = quarantine_receipt(root, delete_row)
            save(proof, {"name": destination.name, "ino": destination.stat().st_ino})
            with directory_fd(proof.parent) as fd:
                os.fsync(fd)
        move_exclusive(path, dest, sha, on_ready=record)
    notes.append(f"quarantined {rel} -> {dest}")


def save_plans(roots, idents, plan):
    """Each plugged volume keeps its own part of the plan (actions landing on it), every record
    bound to that drive's uuid so a cloned or foreign drive's entries are never acted on."""
    for v in plan["volumes"]:
        u = idents[v]["uuid"]
        save(udir(roots[v]) / "plan.json", {"uuid": u, "created": plan["created"], "complete": plan["complete"],
                                           "actions": [dict(a, uuid=u) for a in plan["actions"] if a["vol"] == v]})


def read_journal(path, uuid, notes=None):
    """(rel, sha) -> last record of this drive (uuid). Apply appends a record before it creates a
    destination. Records of another uuid are ignored and reported."""
    out, foreign = {}, 0
    for line in read_metadata(path).splitlines():
        try:
            rec = json.loads(line)
            if rec.get("uuid") != uuid:
                foreign += 1
                continue
            out[(rec["rel"], rec["sha"])] = rec
        except (ValueError, KeyError, AttributeError):  # torn last line after a crash
            pass
    if foreign and notes is not None:
        notes.append(f"{path}: ignored {foreign} journal records of another drive uuid")
    return out


def ours(rec, path):
    """The journal proves we created `path` only by the inode recorded after the exclusive
    create; a start marker alone proves nothing."""
    return bool(rec) and "ino" in rec and path.stat().st_ino == rec["ino"]


def resume(roots, idents, apply, notes):
    """Pending actions of an interrupted apply, read from each plugged volume's own plan part and
    journal. A destination the journal proves we created is finished (complete move) or
    quarantined/hidden (partial). Any other file there is left alone and visible: the planner
    gives the incoming file a conflict name. An unplugged volume keeps its plan part on the drive
    until it is plugged again."""
    suspect = {}
    for v, root in roots.items():
        last, uuid = udir(root) / "plan.json", idents[v]["uuid"]
        try:
            with metadata_open(last, "r") as stream:
                old = json.load(stream)
        except FileNotFoundError:
            continue
        if old.get("uuid") != uuid:
            notes.append(f"{v}: ignored {last}: written for drive uuid {old.get('uuid')}, this drive is {uuid}")
            continue
        if not old["complete"]:
            entries = [a for a in old["actions"] if a.get("uuid") == uuid]
            if len(entries) != len(old["actions"]):
                notes.append(f"{v}: ignored {len(old['actions']) - len(entries)} plan entries of another drive uuid")
            suspect.update(resume_volume(v, root, entries,
                                         read_journal(udir(root) / "journal.jsonl", uuid, notes), apply, notes))
    return suspect


def resume_volume(v, root, entries, journal, apply, notes):
    suspect = {}
    for a in entries:
        if a["status"] != "pending":
            continue
        path = target_path(root, a["rel"])
        src = target_path(root, a["src_rel"]) if a["kind"] == "move" else None
        if src:
            require_distinct_entries(src, path)
        if not path.is_file() or not ours(journal.get((a["rel"], a["sha"])), path):
            continue
        size = path.stat().st_size
        if size == a["size"] and digest(path) == a["sha"]:
            if src and src.is_file() and apply:
                finish_move(src, path, a["sha"])
                notes.append(f"{a['vol']}: finished interrupted move {a['src_rel']} -> {a['rel']}")
            continue
        if size > a["size"]:
            continue  # cannot be a partial of ours: left as an ordinary file
        if apply:
            quarantine(root, a["rel"], notes)
        else:
            suspect.setdefault(a["vol"], set()).add(fold(a["rel"]))
            notes.append(f"{a['vol']}: {a['rel']} is a partial file from an interrupted apply; --apply quarantines it")
    return suspect


def refuse(a, view, out, ledger, why):
    """Nothing removed or cached for this placement: the next scan re-hashes whatever is there."""
    a["status"] = "changed"
    if fold(a["rel"]) in view.held:
        view.drop(a["rel"])
    for r in ledger:
        if [r["origin"], int(r["seq"])] == a.get("row"):
            r[a["vol"]] = ""
    out["unplaced"].append(f"{a['vol']}: {a['rel']}: {why}")


def apply_tombstone(roots, a, root, view, note, out, ledger, directories):
    """retire: quarantine P once P and a keeper on the same drive hash to the tombstoned sha.
    replace: verify the new version at its source, quarantine the old one, copy the new one in."""
    path = target_path(root, a["rel"], directories)
    old = a.get("old_sha", a["sha"])
    if not path.is_file() or digest(path) != old:
        return refuse(a, view, out, ledger, "changed since plan; left alone")
    if a["kind"] == "retire":
        keeper = target_path(root, a["keeper"], directories)
        if not keeper.is_file() or digest(keeper) != a["sha"]:
            return refuse(a, view, out, ledger, f"keeper {a['keeper']} missing or changed; left alone")
    else:
        src = target_path(roots[a["src_vol"]], a["src_rel"], directories)
        if not src.is_file() or digest(src) != a["sha"]:
            return refuse(a, view, out, ledger, f"source {a['src_rel']} on {a['src_vol']} missing or changed; left alone")
    note(a, quarantine=True)
    delete_row = next((r for r in ledger if [r["origin"], int(r["seq"])] == a["row"]), None) \
        if a["kind"] == "retire" and a["vol"] == "master" else None
    quarantine(root, a["rel"], out["notes"], old, delete_row=delete_row)
    if a["kind"] == "retire":
        try:
            path.parent.rmdir()  # only succeeds when empty
        except OSError:
            pass
    else:
        note(a, start=True)
        dst = target_path(root, a["rel"], directories)
        try:
            copy_new(src, dst, lambda st: note(a, ino=st.st_ino))
        except FileExistsError:
            if not (dst.is_file() and digest(dst) == a["sha"]):
                a["status"] = "conflict"
                view.drop(a["rel"])
                out["unplaced"].append(f"{a['vol']}: {a['rel']} appeared since plan; not overwritten")
                return
        if digest(dst) != a["sha"]:
            raise OSError(f"copy verification failed on {a['vol']}: {a['rel']}")
        held = view.held.get(fold(a["rel"]))
        if held and held[1] == a["sha"]:
            view.restat(a["rel"], dst)
    a["status"] = "done"


def invalidate_cache(root, rel):
    # Invalidate both sources of cache hits before the next action can fail.
    state = rd(root, "state")
    wr(root, "state", [r for r in state if r["rel"] != rel])
    path = udir(root) / "cache.csv"
    with metadata_open(path, "r", newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if r["rel"] != rel]
    with atomic_output(path, newline="") as stream:
        writer = csv.DictWriter(stream, FILES["state"][1], extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def apply_plan(roots, idents, views, plan, out, ledger):
    journals, directories = {}, {}
    dead = tombstones(ledger)
    invalid = set()

    def note(a, **rec):  # durable, on the destination drive, before the destination exists or gets data
        if a["vol"] not in journals:
            journals[a["vol"]] = metadata_open(udir(roots[a["vol"]]) / "journal.jsonl", "a")
        jf = journals[a["vol"]]
        jf.write(json.dumps({"uuid": idents[a["vol"]]["uuid"], "rel": a["rel"], "sha": a["sha"], **rec},
                            ensure_ascii=False) + "\n")
        jf.flush()
        os.fsync(jf.fileno())

    try:
        for a in plan["actions"]:
            if a["status"] != "pending":
                continue
            root, view = roots[a["vol"]], views[a["vol"]]
            if a["kind"] in ("retire", "replace"):
                apply_tombstone(roots, a, root, view, note, out, ledger, directories)
                continue
            if a["kind"] == "move":
                old, new = target_path(root, a["src_rel"], directories), target_path(root, a["rel"], directories)
                if digest(old) != a["sha"]:
                    raise OSError(f"replay refused on {a['vol']} (changed since plan): {a['src_rel']}")
                note(a, ino=old.stat().st_ino)  # a hard link keeps the source inode
                try:
                    move_exclusive(old, new, a["sha"], lambda st, a=a: note(a, ino=st.st_ino))
                except FileExistsError:
                    raise OSError(f"replay refused on {a['vol']}: {a['rel']} appeared since plan") from None
                except Changed as error:  # nothing removed, nothing cached: next scan re-hashes both
                    a["status"] = "changed"
                    view.drop(a["rel"])
                    for r in ledger:
                        if [r["origin"], int(r["seq"])] == a["row"]:
                            r[a["vol"]] = ""
                    out["unplaced"].append(f"{a['vol']}: {error}")
                    continue
                try:
                    old.parent.rmdir()  # only succeeds when empty
                except OSError:
                    pass
                held = view.held.get(fold(a["rel"]))
                if held and held[1] == a["sha"]:
                    view.restat(a["rel"], new)
            else:
                dst = target_path(root, a["rel"], directories)
                sha = a["sha"]
                planned = (a["src_vol"], a["src_rel"])
                holders = [planned] + [(v, rel) for v in roots for rel in sorted(views[v].shas.get(sha, ()))
                                       if (v, rel) != planned and (fold(rel), sha) not in dead]
                for v, rel in holders:
                    if (v, rel) in invalid or (v == a["vol"] and fold(rel) == fold(a["rel"])):
                        continue
                    src = target_path(roots[v], rel, directories)
                    if not src.is_file():
                        continue
                    source_hash = hashlib.sha256()
                    created = None

                    def opened(st):
                        nonlocal created
                        created = st
                        note(a, ino=st.st_ino)

                    note(a, start=True)
                    try:
                        copy_new(src, dst, opened, source_hash=source_hash)
                    except FileExistsError:
                        if not (dst.is_file() and dst.stat().st_size == a["size"] and digest(dst) == sha):
                            refuse(a, view, out, ledger, "appeared since plan; not overwritten")
                            a["status"] = "conflict"
                            break
                    else:
                        if source_hash.hexdigest() != sha:
                            invalid.add((v, rel))
                            held = views[v].held.get(fold(rel))
                            if held and held[1] == sha:
                                views[v].drop(rel)
                            invalidate_cache(roots[v], rel)
                            if created is None or not os.path.samestat(created, dst.lstat()):
                                refuse(a, view, out, ledger, "failed copy destination changed; left alone")
                                break
                            quarantine(root, a["rel"], out["notes"])
                            out["notes"].append(f"{v}: {rel} did not match cached sha; left source in place")
                            continue
                    if digest(dst) != sha:
                        raise OSError(f"copy verification failed on {a['vol']}: {a['rel']}")
                    a["src_vol"], a["src_rel"] = v, rel
                    view.restat(a["rel"], dst)
                    break
                else:
                    refuse(a, view, out, ledger, "no source matches the planned sha256")
                if a["status"] != "pending":
                    continue
            a["status"] = "done"
    finally:
        for jf in journals.values():
            jf.close()
        save_plans(roots, idents, plan)


def commit(cfg, vols, roots, views, ledger, found, plan, ts):
    """Only after every action succeeded. The ledger goes first on every volume, so a crash
    before state.csv advances re-detects the same moves, which `detect` recognises."""
    done = [a for a in plan["actions"] if a["status"] == "done"]
    final, directories = {}, {}
    for a in done:
        key = a["vol"], fold(a["rel"])
        if a["kind"] == "move":
            final.pop((a["vol"], fold(a["src_rel"])), None)
        if a["kind"] == "retire":
            final.pop(key, None)
        else:
            final[key] = a
    for a in final.values():
        p = target_path(roots[a["vol"]], a["rel"], directories)
        if not p.is_file() or p.stat().st_size != a["size"]:
            raise OSError(f"post-apply check failed on {a['vol']}: {a['rel']}")
    for v in vols:
        wr(roots[v], "ledger", ledger, cfg.get("approved_volumes", {}))
    if "master" in vols:
        master = roots["master"]
        moves = found["master"]["moves"] + [(a["src_rel"], a["rel"]) for a in done
                                            if a["vol"] == "master" and a["kind"] == "move"]
        groups = rd(master, "groups")
        record_moves(cfg, master, moves, groups)
        db.transfer_capture_times(cfg["paths"]["index_db"], roots, views)
        if groups:
            wr(master, "groups", groups)
    for v in vols:
        root, f = roots[v], found[v]
        wr(root, "state", [state_row(*r) for r in sorted(views[v].held.values())])
        copied = [a for a in final.values() if a["vol"] == v and a["kind"] == "copy" and v == "master"]
        pending = [{"ts": ts, "op": "new", "rel": a["rel"], "sha256": a["sha"]} for a in copied]
        if not f["baseline"]:
            pending += [{"ts": ts, "op": op, "rel": r, "sha256": f["sha"][r]}
                        for op, paths in (("new", f["fresh"]), ("modified", f["modified"])) for r in paths]
            pending += [{"ts": ts, "op": "modified", "rel": a["rel"], "sha256": a["sha"]}
                        for a in done if a["vol"] == v and a["kind"] == "replace"]
        if pending or not f["baseline"]:
            wr(root, "pending", rd(root, "pending") + pending)
        if f["baseline"]:
            continue
        wr(root, "deleted", rd(root, "deleted") + [{"ts": ts, "rel": r, "sha256": f["prev_sha"][r]} for r in f["lost"]]
           + [{"ts": ts, "rel": a["rel"], "sha256": a["sha"]} for a in done if a["vol"] == v and a["kind"] == "retire"])
    if "master" in vols:
        for v in vols:
            for name in MASTER_COPIES if v != "master" else ():
                src, dst = roots["master"] / IDX / name, roots[v] / IDX / name
                if src.is_file() and not (dst.is_file() and dst.stat().st_size == src.stat().st_size
                                          and config.same_mtime(dst.stat().st_mtime, src.stat().st_mtime)):
                    copy_metadata(src, dst)


def report(path, vols, out, plan):
    def section(title, items):
        cls = ' class="bad"' if title.startswith("NOT PLACED") and items else ""
        return f"<h2{cls}>{html.escape(title)} ({len(items)})</h2><ul>" + "".join(
            f"<li>{html.escape(str(i))}</li>" for i in items) + "</ul>"
    rows = "".join(f"<tr><td>{html.escape(v)}</td><td>{s['copy']}</td><td>{s['bytes'] / 1e9:.2f}</td>"
                   f"<td>{s['move']}</td><td>{s['retire']}</td><td>{s['replace']}</td><td>{s['restored']}</td></tr>" for v, s in out["summary"].items())
    acts = [f"{a['kind']} {a.get('src_vol', a['vol'])}:{a['src_rel']} -> {a['vol']}:{a['rel']} [{a['status']}]"
            for a in plan["actions"]]
    with atomic_output(path) as stream:
        stream.write('<!doctype html><meta charset="utf-8"><title>Union sync plan</title>'
                        '<style>body{font:15px/1.5 system-ui,sans-serif;margin:2em;max-width:70em}'
                        'table{border-collapse:collapse}th,td{border:1px solid #ccc;padding:4px 10px;text-align:left}'
                        'tr:nth-child(even) td{background:#f4f4f4}.bad{color:#b00020}h2{margin-top:1.5em}</style>'
                        f'<h1>Union sync {html.escape(plan["created"])}: {", ".join(vols)}</h1>'
                        '<table><tr><th>volume<th>copies in<th>GB<th>moves<th>quarantined<th>replaced<th>restored</tr>'
                        f'{rows}</table>' + section("NOT PLACED (run fails until resolved)", out["unplaced"])
                        + section("Same path, different content (both kept)", sorted(out["path_conflicts"]))
                        + section("Move conflicts (left where they are)", out["move_conflicts"])
                        + section("Duplicate placements (kept)", out["duplicates"])
                        + section("Folder split after move", out["splits"])
                        + section("Notes", out["notes"]) + section("Actions", acts))


def local_dirs(cfg):
    """The local index and reports never live under a volume root. The only things written onto
    a volume are its _index metadata: on a dry run just _index/union/cache.csv."""
    work = Path(cfg["paths"]["index_db"]).expanduser().resolve().parent  # '..' and symlinks resolved
    dirs = (work, work.parent / "reports")
    for path in dirs:
        d = path.resolve()
        for name, root in cfg["roots"].items():
            root = Path(root).expanduser().resolve()
            if d == root or d.is_relative_to(root):
                raise ValueError(f"local artifact dir {d} is inside volume {name} ({root}); move index_db off the volume")
    return tuple(config.safe_output(path) for path in dirs)


def union(cfg, names=None, apply=False, timeout=60, rehash=False):
    names = names or list(cfg["roots"])
    _, reports = local_dirs(cfg)
    out = {"actions": [], "move_conflicts": [], "path_conflicts": set(), "unplaced": [], "notes": [], "splits": []}
    roots, idents = {}, {}
    for n in names:
        if n not in cfg["roots"]:
            print(f"skip {n}: not connected")
            out["notes"].append(f"skipped {n}: not connected")
            continue
        try:
            roots[n], idents[n] = guarded(lambda tick, n=n: probe(n, cfg["roots"][n], tick), timeout, n)
        except (OSError, ValueError) as error:
            print(f"skip {n}: {error}")
            out["notes"].append(f"skipped {n}: {error}")
    for a in roots:
        for b in roots:
            if a != b and (roots[a] == roots[b] or roots[a].is_relative_to(roots[b])):
                raise ValueError(f"volumes overlap: {a}, {b}")
    for name, ident in idents.items():
        config.require_approved(cfg, name, ident)
    with ExitStack() as locks:
        held = {}
        for name in sorted(roots, key=roots.get):
            held[name] = locks.enter_context(ExitStack())
            held[name].enter_context(writer_lock(roots[name]))
            config.require_approved(cfg, name, config.volume_id(roots[name]))
        return run_union(cfg, names, apply, timeout, rehash, reports, out, roots, idents, held)


def release_after_scan(lock, worker):
    # A blocked cache write can outlive the timeout. Keep its volume locked until it exits.
    lease = lock.pop_all()

    def release():
        worker.join()
        lease.close()

    threading.Thread(target=release, daemon=True).start()


def run_union(cfg, names, apply, timeout, rehash, reports, out, roots, idents, held):
    suspect = resume(roots, idents, apply, out["notes"])
    scans = {}
    for v in list(roots):
        cache = udir(roots[v]) / "cache.csv"
        try:
            root = roots[v]
            scans[v] = guarded(
                lambda tick, v=v, root=root, cache=cache: scan(v, root, cache, suspect.get(v, set()), tick, rehash),
                timeout, v, on_timeout=lambda worker: release_after_scan(held[v], worker))
        except TimeoutError as error:
            print(f"skip {v}: {error}")
            out["notes"].append(f"skipped {v}: {error}")
            del roots[v]
    vols = sorted(roots, key=lambda n: (n != "master", names.index(n)))
    if len(vols) < 2:
        raise ValueError(f"union needs at least two reachable volumes, have: {', '.join(vols) or 'none'}")

    ts = now()
    volumes = cfg.get("approved_volumes", {})
    ledger, notes = merge_ledgers([(v, rd(roots[v], "ledger", volumes)) for v in vols], volumes)
    out["notes"] += notes
    found = {}
    for v in vols:
        found[v] = detect(v, scans[v], ledger, ts)
        found[v]["prev_sha"] = {r: x["sha256"] for r, x in scans[v]["prev"].items()}
        found[v]["sha"] = {r: s[3] for r, s in scans[v]["stats"].items()}
    views = {v: View(scans[v]["stats"]) for v in vols}
    ledger = order_ledger(ledger)
    dead = tombstones(ledger)
    replay(vols, views, ledger, out, dead)
    retire = replay_tombstones(vols, views, (r for r in ledger if r["op"] == "delete"), out, dead)
    plan_copies(vols, views, ledger, out, dead)
    plan_retires(views, retire, ledger, out, dead)

    moved_from = {fold(str(PurePosixPath(o).parent)) for v in vols for o, _ in found[v]["moves"]}
    moved_from |= {fold(str(PurePosixPath(a["src_rel"]).parent)) for a in out["actions"] if a["kind"] == "move"}
    split = {}
    for a in out["actions"]:
        folder = str(PurePosixPath(a["rel"]).parent)
        if a["kind"] == "copy" and fold(folder) in moved_from:
            split.setdefault((a["vol"], folder), set()).add(a["src_vol"])
    out["splits"] = [f"{v}: folder {f} gets new files from {', '.join(sorted(s))} after a move"
                     for (v, f), s in sorted(split.items())]
    out["summary"] = {}
    for v in vols:
        mine = [a for a in out["actions"] if a["vol"] == v]
        lost = {fold(r) for r in found[v]["lost"]}
        out["summary"][v] = {"copy": sum(a["kind"] == "copy" for a in mine), "move": sum(a["kind"] == "move" for a in mine),
                             "retire": sum(a["kind"] == "retire" for a in mine),
                             "replace": sum(a["kind"] == "replace" for a in mine),
                             "bytes": sum(a["size"] for a in mine if a["kind"] in ("copy", "replace")),
                             "restored": sum(a["kind"] == "copy" and fold(a["rel"]) in lost for a in mine)}
    if apply:
        insufficient = []
        for v in vols:
            # exFAT moves/quarantines can temporarily require a second copy of one file.
            scratch = max((a.get("old_size", a["size"]) for a in out["actions"]
                           if a["vol"] == v and a["kind"] != "copy"), default=0)
            needed = out["summary"][v]["bytes"] + scratch
            if needed or any(a["vol"] == v for a in out["actions"]):
                free = shutil.disk_usage(roots[v]).free
                if free < needed + SPACE_MARGIN:
                    insufficient.append(f"{v}: {free:,} bytes free; need {needed + SPACE_MARGIN:,} bytes")
        if insufficient:
            raise OSError("Insufficient space for union apply: " + "; ".join(insufficient))
    plan = {"created": ts, "volumes": vols, "complete": False, "actions": out["actions"]}
    page = reports / f"union_{ts.replace(':', '')}.html"
    report(page, vols, out, plan)
    for v, s in out["summary"].items():
        print(f"union {v}: {'copied' if apply else 'would copy'} {s['copy']} ({s['bytes'] / 1e9:.2f} GB including replacements), "
              f"{'moved' if apply else 'would move'} {s['move']}, "
              f"{'quarantined' if apply else 'would quarantine'} {s['retire']}, "
              f"{'replaced' if apply else 'would replace'} {s['replace']}, restored {s['restored']}, "
              f"new {len(found[v]['fresh'])}, gone {len(found[v]['lost'])}")
    print(f"conflicts: path {len(out['path_conflicts'])}, move {len(out['move_conflicts'])}; "
          f"duplicates {len(out['duplicates'])}; report: {page}")
    for line in out["notes"][:20]:
        print(f"note: {line}")
    if apply:
        save_plans(roots, idents, plan)
        apply_plan(roots, idents, views, plan, out, ledger)
        commit(cfg, vols, roots, views, ledger, found, plan, ts)
        plan["complete"] = True
        save_plans(roots, idents, plan)
        for v in vols:  # every proof is resolved and state.csv now holds every hash
            for name in ("journal.jsonl", "cache.csv"):
                with atomic_output(udir(roots[v]) / name):
                    pass
        report(page, vols, out, plan)
        if "master" in vols:  # a copy of the report travels with the drives
            (udir(roots["master"]) / "reports").mkdir(parents=True, exist_ok=True)
            copy_metadata(page, udir(roots["master"]) / "reports" / page.name)
    for line in out["unplaced"]:
        print(f"unplaced: {line}")
    for v in vols:
        qdir = roots[v] / IDX / "quarantine"
        if qdir.is_dir():
            size = quarantine_size(qdir)
            shown = "size unknown" if size is None else f"{size / 1e9:.2f} GB"
            print(f"quarantine {v}: {shown} in {qdir} (never auto-deleted; remove by hand once a keeper is verified)")
    out["plan"], out["ledger"], out["found"] = plan, ledger, found
    return out
