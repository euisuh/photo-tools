"""Compare root inventories and sample SHA-256 hashes without changing media."""

import argparse
import hashlib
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


def merkle_root(pairs):
    """Hex Merkle root over the sorted, de-duplicated (sha256, size) pairs: equal roots = equal content sets."""
    level = [hashlib.sha256(f"{sha} {size}".encode()).digest() for sha, size in sorted(set(pairs))] or [hashlib.sha256().digest()]
    while len(level) > 1:
        level = [hashlib.sha256(level[i] + level[min(i + 1, len(level) - 1)]).digest() for i in range(0, len(level), 2)]
    return level[0].hex()


def verify(roots, sample=200, seed=None, proof=False):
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
        for name, found in hashes.items():
            print(f"proof {name}: {merkle_root((sha, sizes[name][rel]) for rel, sha in found.items())}")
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
        mismatch += len(base_shas ^ shas)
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
    parser.add_argument("--proof", action="store_true", help="print a Merkle root of each drive's (sha256, size) set")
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
        report, code = verify(roots, args.sample, args.seed, args.proof)
        if args.apply:
            out.parent.mkdir(parents=True, exist_ok=True)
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


if __name__ == "__main__":
    raise SystemExit(main())
