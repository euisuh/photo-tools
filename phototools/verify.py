"""Compare root inventories and sample SHA-256 hashes without changing media."""

import argparse
from datetime import datetime
from html import escape
from pathlib import Path
import random
from . import config
from .sync import digest, inventory, protected


def verify(roots, sample=200, seed=None):
    if len(roots) < 2 or sample < 0:
        raise ValueError("Need at least two roots and a nonnegative sample")
    inventories = [(name, inventory(root)) for name, root in roots.items()]
    base_name, base = inventories[0]
    selected = random.Random(seed).sample(sorted(base), min(sample, len(base)))
    hashes = {rel: digest(base[rel]) for rel in selected}
    rows = []
    mismatch = 0
    for name, files in inventories[1:]:
        details = {"missing": sorted(base.keys() - files.keys()),
                   "extra": sorted(files.keys() - base.keys()), "differs": [], "size-mismatch": [], "hash-mismatch": []}
        mismatch += len(details["missing"])
        for rel in sorted(base.keys() & files.keys()):
            first, second = base[rel].stat(), files[rel].stat()
            if (first.st_size, first.st_mtime // 2) != (second.st_size, second.st_mtime // 2):
                details["differs"].append(rel)
            if first.st_size != second.st_size:
                details["size-mismatch"].append(rel)
                mismatch += 1
            if rel in hashes and hashes[rel] != digest(files[rel]):
                details["hash-mismatch"].append(rel)
                mismatch += 1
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
        report, code = verify(roots, args.sample, args.seed)
        if args.apply:
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("x", encoding="utf-8") as stream:
                stream.write(report)
            print(f"report: {out}")
        else:
            print(f"would write report: {out}")
        return code
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"verify: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
