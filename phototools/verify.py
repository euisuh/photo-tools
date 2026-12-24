"""Compare root inventories and sample SHA-256 hashes without changing media."""

import argparse
import hashlib
from importlib.metadata import version
import json
from datetime import datetime
from html import escape
from pathlib import Path
import os
import random
from . import config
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
            if rel in selected or not current:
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
            root_hash = merkle_root((sha, sizes[name][rel]) for rel, sha in found.items())
            print(f"proof {name}: {root_hash}")
            rows.append(f"<li>{escape(name)}: {root_hash}</li>")
            if proofs is not None:
                proofs[name] = {"root": root_hash, "files": len(found), "bytes": sum(sizes[name].values()),
                                "tool_version": version("photo-tools")}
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
            for name, record in proofs.items():
                stamp = f"{datetime.now():%Y-%m-%dT%H%M%S%f}"
                (out.parent / f"proof_{name}_{stamp}.json").write_text(
                    json.dumps({"drive": name, "date": stamp, **record}, indent=2) + "\n")
            with directory_fd(out.parent) as parent:
                fd = os.open(out.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=parent)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(report)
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


def prove_run(args, parser):
    """Print (or --check) a Merkle inclusion proof for one file, so one root hash can vouch for it years later."""
    try:
        if args.check:
            data = json.loads(args.check.read_text())
            ok = merkle_check(data["sha256"], data["size"], [tuple(step) for step in data["path"]], data["root"])
            print("proof ok" if ok else "proof FAILED")
            return int(not ok)
        if not (args.root and args.file):
            parser.error("--root and --file are required unless --check is given")
        cfg = config.load(args.config)
        root = cfg["roots"][args.root]
        config.require_approved(cfg, args.root, config.volume_id(root))
        rel = config.nfc(args.file)
        files, state = inventory(root), {r["rel"]: r for r in rd(root, "state")}
        if rel not in files:
            raise ValueError(f"not in {args.root}: {rel}")
        pairs = {}
        for name, path in files.items():
            st = path.stat()
            pairs[name] = (cached_sha(state.get(name), st) or digest(path), st.st_size)
        sha, size = pairs[rel]
        print(json.dumps({"root": merkle_root(pairs.values()), "file": rel, "sha256": sha, "size": size,
                          "path": merkle_path(pairs.values(), sha, size)}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"prove: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
