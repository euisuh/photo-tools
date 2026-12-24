"""Compare root inventories and sample SHA-256 hashes without changing media."""

import argparse
import hashlib
import json
from datetime import datetime
from html import escape
from pathlib import Path
import os
import random
from . import __version__, config
from .metadata import directory_fd
from .regroup import rd
from .sync import cached_sha, digest, inventory, protected
from .union import base_of


def leaf(sha, size):
    return hashlib.sha256(f"{sha} {size}".encode()).digest()


def levels(pairs):
    level = [leaf(sha, size) for sha, size in sorted(set(pairs))] or [hashlib.sha256().digest()]
    tree = [level]
    while len(level) > 1:
        level = [hashlib.sha256(level[i] + level[min(i + 1, len(level) - 1)]).digest() for i in range(0, len(level), 2)]
        tree.append(level)
    return tree


def merkle_root(pairs):
    """Hex Merkle root over the sorted, de-duplicated (sha256, size) pairs: equal roots = equal content sets."""
    return levels(pairs)[-1][0].hex()


def merkle_path(pairs, sha, size):
    """Inclusion path [(side, hex sibling)] from one (sha256, size) leaf to the root; ValueError if absent."""
    tree, leaves = levels(pairs), sorted(set(pairs))
    if (sha, size) not in leaves:
        raise ValueError("file is not in this content set")
    i = leaves.index((sha, size))
    path = []
    for level in tree[:-1]:
        j = min(i ^ 1, len(level) - 1)
        path.append(("L" if j < i else "R", level[j].hex()))
        i //= 2
    return path


def merkle_check(sha, size, path, root):
    """True if the path links the (sha256, size) leaf to `root`; needs no drive."""
    node = leaf(sha, size)
    for side, sibling in path:
        sibling = bytes.fromhex(sibling)
        node = hashlib.sha256(sibling + node if side == "L" else node + sibling).digest()
    return node.hex() == root


ATTESTATIONS = "attestations.log"
GENESIS = "0" * 64


def entry_hash(entry):
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def attest(parent, record):
    """Append a hash-chained line (prev, root, drive, uuid, date) to attestations.log in directory fd `parent`."""
    prev = GENESIS
    try:
        fd = os.open(ATTESTATIONS, os.O_RDONLY, dir_fd=parent)
        with os.fdopen(fd, encoding="utf-8") as stream:
            lines = stream.read().splitlines()
        prev = json.loads(lines[-1])["hash"] if lines else GENESIS
    except FileNotFoundError:
        pass
    entry = {"prev": prev, **{k: record[k] for k in ("root", "drive", "uuid", "date")}}
    entry["hash"] = entry_hash(entry)
    fd = os.open(ATTESTATIONS, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666, dir_fd=parent)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")


def chain_check(path):
    """Return (entries, error): error is None when every line links to the previous hash and hashes correctly."""
    prev, count = GENESIS, 0
    for number, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        entry = json.loads(line)
        if entry.get("prev") != prev or entry.get("hash") != entry_hash(entry):
            return count, f"line {number} breaks the chain"
        prev, count = entry["hash"], count + 1
    return count, None


def verify(roots, sample=200, seed=None, proof=False, proofs=None):
    if len(roots) < 2 or sample < 0:
        raise ValueError("Need at least two roots and a nonnegative sample")
    inventories = [(name, inventory(root)) for name, root in roots.items()]
    base_name, base = inventories[0]
    hashes, sampled, changed, sizes = {}, {}, {}, {}
    for name, files in inventories:
        selected = set(random.Random(seed).sample(sorted(files), min(sample, len(files))))
        state = {r["rel"]: r for r in rd(roots[name], "state")}
        hashes[name], sampled[name], changed[name], sizes[name] = {}, {}, [], {}
        for rel, path in files.items():
            st = path.stat()
            cached = cached_sha(state.get(rel), st)
            current = cached is not None
            if rel in selected or not current or proof:  # --proof reads every file: a stat-keyed cache can't see bit rot
                value = digest(path)
                if rel in selected:
                    sampled[name][rel] = value
                if current and value != cached:
                    changed[name].append(rel)
            else:
                value = cached
            hashes[name][rel] = value
            sizes[name][rel] = st.st_size
    rows = []
    if proof:
        rows.append("<h2>Proof</h2><p>Merkle root over each drive's (sha256, size) set; content set, duplicates collapsed.</p><ul>")
        for name, found in hashes.items():
            unique = {(sha, sizes[name][rel]) for rel, sha in found.items()}
            root_hash = merkle_root(unique)
            print(f"proof {name}: {root_hash}")
            rows.append(f"<li>{escape(name)}: {root_hash}</li>")
            if proofs is not None:
                proofs[name] = {"root": root_hash, "files": len(found), "bytes": sum(sizes[name].values()),
                                "unique_files": len(unique), "unique_bytes": sum(size for _, size in unique),
                                "hashed": len(found),  # every file is re-read for --proof
                                "tool_version": __version__}
        rows.append("</ul>")
    mismatch = sum(len(paths) for paths in changed.values())
    print(f"cached content mismatches: {mismatch}")
    base_hashes = hashes[base_name]
    base_shas = set(base_hashes.values())
    rows.append("<h2>Cached content mismatches</h2><ul>" + "".join(
        f"<li>{escape(name)} / {escape(rel)}</li>" for name, paths in changed.items() for rel in sorted(paths)) + "</ul>")
    for name, files in inventories[1:]:
        other = hashes[name]
        shas = set(other.values())
        details = {"missing-content": sorted(base_shas - shas), "extra-content": sorted(shas - base_shas),
                   "missing": sorted(base.keys() - files.keys()), "extra": sorted(files.keys() - base.keys()),
                   "differs": [], "size-mismatch": [], "hash-mismatch": []}
        mismatch += len(base_shas ^ shas)  # hash/size mismatches are added once they are computed below
        base_placements = {(base_of(rel, sha), sha) for rel, sha in base_hashes.items()}
        other_placements = {(base_of(rel, sha), sha) for rel, sha in other.items()}
        details["missing"] = [rel for rel in details["missing"]
                              if (base_of(rel, base_hashes[rel]), base_hashes[rel]) not in other_placements]
        details["extra"] = [rel for rel in details["extra"]
                            if (base_of(rel, other[rel]), other[rel]) not in base_placements]
        for rel in sorted(base.keys() & files.keys()):
            first, second = base[rel].stat(), files[rel].stat()
            if first.st_size != second.st_size or not config.same_mtime(first.st_mtime, second.st_mtime):
                details["differs"].append(rel)
            if first.st_size != second.st_size:
                details["size-mismatch"].append(rel)
            if (rel in sampled[base_name] or rel in sampled[name]) and base_hashes[rel] != other[rel]:
                details["hash-mismatch"].append(rel)
        # same path, different content is only accepted when union kept both versions on both drives
        mismatch += sum(1 for rel in set(details["hash-mismatch"]) | set(details["size-mismatch"])
                        if (base_of(rel, base_hashes[rel]), base_hashes[rel]) not in other_placements
                        or (base_of(rel, other[rel]), other[rel]) not in base_placements)
        heading = f"{name} compared with {base_name}"
        rows.append(f"<h2>{escape(heading)}</h2>")
        for kind, paths in details.items():
            print(f"{heading}: {kind} {len(paths)}")
            rows.append(f"<h3>{escape(kind)} {len(paths)}</h3><ul>"
                        + "".join(f"<li>{escape(rel)}</li>" for rel in paths) + "</ul>")
    report = ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Photo verification</title>'
              '<h1>Photo verification</h1>' + "".join(rows) + '</html>')
    return report, int(mismatch > 0)


def arguments(parser):
    parser.add_argument("--config", default=argparse.SUPPRESS)
    parser.add_argument("--roots", help="Comma-separated roots, first is baseline (default: mounted approved roots)")
    parser.add_argument("--sample", type=int, default=200)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--out", type=Path, help="Default: timestamped HTML under reports beside the config")
    parser.add_argument("--proof", action="store_true", help="print a Merkle root of each drive's (sha256, size) set (content set, duplicates collapsed); "
                        "with --apply also writes proof_<drive>_<timestamp>.json beside the report")
    parser.add_argument("--apply", action="store_true")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.set_defaults(config="config.toml")
    arguments(parser)
    return run(parser.parse_args(argv), parser)


def run(args, parser):
    try:
        cfg = config.load(args.config)
        names = args.roots.split(",") if args.roots else sorted(
            (name for name in cfg.get("approved_volumes", {}) if name in cfg["roots"]),
            key=lambda name: name != "master")
        roots = {name: cfg["roots"][name] for name in names}
        for name, root in roots.items():
            config.require_approved(cfg, name, config.volume_id(root))
        default_out = (Path(args.config).expanduser().resolve().parent / "reports"
                       / f"verify_{datetime.now():%Y-%m-%dT%H%M%S%f}.html")
        out = config.safe_output(args.out or default_out, cfg["roots"].values())
        if protected(out):
            raise ValueError("Protected report path")
        proofs = {}
        report, code = verify(roots, args.sample, args.seed, args.proof, proofs)
        if args.apply:
            out.parent.mkdir(parents=True, exist_ok=True)
            with directory_fd(out.parent) as parent:
                def create(name, text):
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=parent)
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        stream.write(text)
                create(out.name, report)  # report first: a refused report leaves no orphan proofs
                for name, record in proofs.items():
                    stamp = f"{datetime.now():%Y-%m-%dT%H%M%S%f}"
                    entry = {"drive": name, "uuid": config.volume_id(roots[name])["uuid"], "date": stamp, **record}
                    create(f"proof_{name}_{stamp}.json", json.dumps(entry, indent=2) + "\n")
                    attest(parent, entry)
            print(f"report: {out}")
        else:
            print(f"would write report: {out}")
        return code
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"verify: {error}\n")


def prove_arguments(parser):
    parser.add_argument("--root", help="configured root name")
    parser.add_argument("--file", help="relative path of one file in that root")
    parser.add_argument("--check", type=Path, help="verify a JSON proof printed earlier; needs no drive")
    parser.add_argument("--chain", type=Path, help="verify an attestations.log hash chain (written by verify --proof --apply); needs no drive")
    parser.add_argument("--against", type=Path, help="with --check: the trusted proof_<drive>_<ts>.json (ideally signed) whose root the proof must match")


def prove_run(args, parser):
    """Print (or --check) a Merkle inclusion proof for one file, so one root hash can vouch for it years later."""
    try:
        if args.chain:
            count, error = chain_check(args.chain)
            print(f"chain ok: {count} entries" if error is None else f"chain FAILED: {error}")
            return int(error is not None)
        if args.check:
            if not args.against:
                parser.error("--check needs --against proof_<drive>_<ts>.json: a proof alone only matches its own root")
            data = json.loads(args.check.read_text())
            trusted = json.loads(args.against.read_text())["root"]
            ok = data["root"] == trusted and merkle_check(
                data["sha256"], data["size"], [tuple(step) for step in data["path"]], trusted)
            print("proof ok" if ok else "proof FAILED (root differs from --against, or path does not link)")
            return int(not ok)
        if not (args.root and args.file):
            parser.error("--root and --file are required unless --check is given")
        cfg = config.load(args.config)
        root = cfg["roots"][args.root]
        config.require_approved(cfg, args.root, config.volume_id(root))
        rel = config.nfc(args.file)
        files = inventory(root)
        if rel not in files:
            raise ValueError(f"not in {args.root}: {rel}")
        pairs = {}
        for name, path in files.items():
            st = path.stat()
            pairs[name] = (digest(path), st.st_size)  # re-read bytes, never the stat-keyed cache
        sha, size = pairs[rel]
        print(json.dumps({"root": merkle_root(pairs.values()), "file": rel, "sha256": sha, "size": size,
                          "path": merkle_path(pairs.values(), sha, size)}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"prove: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
