# Reference: tagging and inventory tools (phases 0 and 1)

This is the original reference for the tag, index, hash and report commands. For an overview start at the top-level `README.md`; for ingest, sync and grouping see `AGENT_QUICKSTART.md`.

Python 3.11+ standard-library tools for photo tagging, inventory, ingest, grouping
and multi-drive union sync.

The sections below describe the original Phase 0/1 tag and inventory tools; the
"no command moves media or syncs drives" statements there predate `ingest`,
`regroup` and `sync` and apply only to those original commands.

Only EXIF extraction needs the separately installed `exiftool` binary. Run
commands from this directory; no Python dependencies to install.

## Directory map

| Path | Purpose |
| --- | --- |
| `../spec.md` | Behavior and SQLite schema |
| `../config.toml` | Root paths, artifact paths, thresholds |
| `../places.csv` | About 100 seed rows (Korean and English place words): folder token, country slug, optional place slug |
| `phototools/__init__.py` | Package marker |
| `phototools/__main__.py` | `python3 -m phototools` entry point |
| `phototools/config.py` | TOML loading, paths, NFC keys, protected traversal |
| `phototools/geo.py` | GeoNames loader, degree buckets, haversine, country map |
| `phototools/exif.py` | Batched, resumable EXIF JSONL extraction and normalization |
| `phototools/rules.py` | Pure tag rules and CSV folder hints |
| `phototools/db.py` | SQLite schema, inventory upsert, tag storage |
| `phototools/group.py` | Pure cluster and naming proposals |
| `phototools/hashing.py` | Resumable SHA-256 backfill |
| `phototools/cli.py` | CLI subcommands (`phototools --help` lists them) and HTML review report |
| `../fixtures/geonames.txt` | Thirty small GeoNames-format city rows; not a full dataset |
| `../fixtures/exif.json` | EXIF JSON array for both spec examples |
| `../tests/test_phototools.py` | Stdlib tests; create fake media only inside temp dirs |

## Rules

- Never write to photo roots except their `_index/` directory. Local inventory,
  JSONL and report files may live outside photo roots. CLI checks outputs against
  every configured root; direct library callers must pass all photo roots to
  `db.connect`, `config.safe_output`, and `cli.report`.
- Never delete or overwrite media. No `rsync --delete`. No EXIF write flags.
- H265 (`*.h265`) files and `*.sparsebundle` directories are never touched.
  Traversal skips sparsebundles, `_index`, and symlinks. Hashing rejects protected
  paths and path traversal, including stale database entries.
- All relative-path keys are NFC-normalized. Actual decomposed filenames remain
  unchanged. NFC collisions are errors, never silently combined.
- Set the volume's `[mtime_tolerance]` value to `2` for exFAT indexing.
  The default is exact integer-mtime comparison.
- GPS wins over folder hints, then same-folder GPS neighbours within the configured
  time window. GPS/folder disagreements and absent locations need review. Never
  default to Korea. Tags are lowercase ASCII namespace slugs.
- Existing date-and-title folders (`YYYY-MM-DD title`) are excluded by `group`.
  All library grouping functions expect callers to exclude titled folders first.
  Grouping prints proposals; it never moves files.

## Configure

Add trusted drive names and UUIDs to `[approved_volumes]` before running sync.
`[roots]` entries are optional discovery hints keyed by approved volume name. `[paths]` controls the DB, seed CSV,
and an already available GeoNames file. Relative artifact/data paths resolve
against the TOML's directory; `~` expands. Default DB is
`~/Documents/photo-tools/index/photos.db`. No command downloads GeoNames.

Change `[grouping]` for time gaps, GPS distance splits, and minimum event size.
Change `[tagging].neighbour_hours` for location inheritance. Confidence settings
`auto_apply_confidence` and `needs_review_below` record the policy for future
application tooling: these tools retain every proposal and never auto-apply tags
to media. The current rules produce high/medium proposals; absent locations and
conflicts always get `status:needs-review`. `[hash].chunk_mb` controls memory per
hash read.

`geo.load_cities(path)` returns a city index with `nearest(lat, lon)` returning
`(city_slug, lowercase_country_code, km)`. Degree buckets are visited in expanding
rings; safe latitude bounds prune distant candidates, including across the
dateline and near poles. `rules.tags_for(record, folder_hints, neighbours)` accepts
`record['cities']` for that index. CLI wires it automatically. Missing GeoNames
means no GPS lookup; folder/neighbour evidence can still be used. EXIF dates with
explicit offsets are converted to UTC; offset-free dates retain unknown timezone
and no `taken_utc`, so they are not grouped or used for timed inheritance.

## Run each step

Set root paths deliberately before scanning. Commands below describe real-drive
use; tests never access those drives. `--config` precedes the subcommand.

```sh
python3 -m phototools --help
python3 -m phototools --config config.toml dump --root master
python3 -m phototools --config config.toml index --root master --jsonl /path/to/root/_index/exif.jsonl
python3 -m phototools --config config.toml tag --root master
python3 -m phototools --config config.toml group --root master
python3 -m phototools --config config.toml hash --root master
python3 -m phototools --config config.toml report --root master
```

`dump` defaults to `root/_index/exif.jsonl`; override with `--jsonl`. It invokes
`exiftool -fast2 -n -json -r -ext ... -@ <argfile>` on batches (default 500,
adjust with `--batch`). Arg-files live in a temporary directory and are removed
after the subprocess. Completed JSONL records are its resume ledger. A second
unchanged run does zero extraction. Newline filenames are rejected because
arg-files cannot represent them. Invalid/truncated JSONL fails explicitly; repair
the artifact before resuming. A changed source requires a fresh EXIF dump artifact.

`index` scans media stats and optionally imports JSONL EXIF. Reindexing preserves
hashes for unchanged files, clears hashes/tags for changed files, and never removes
missing rows automatically. `tag` replaces deterministic proposals while preserving
`src=ml` tags. `group` prints JSON proposals; it does not populate the `event` table
with invented accepted events. Small clusters yield `YYYY-Qn Dump`, or
`YYYY-Qn Pa Dump` when every member has `origin:pa`; larger clusters yield
`YYYY-MM-DD <place-or-?> ?`.

`hash` processes only NULL hashes, commits every 200 files and on completion,
stops at the first `OSError`, and commits completed work before propagating that
error. An unchanged second run hashes zero files. `report` writes `review.html`
beside the DB by default (`--out` overrides); it lists needs-review folder counts
and suggested countries, escaping all HTML text. CLI commands print work counts
except `group`, which prints proposals.

For a local trial, copy the config to a temporary directory, point roots at a fake
tree, DB at its `_index/photos.db`, GeoNames at `../fixtures/geonames.txt` using an
absolute path, and places at this directory's `places.csv`. Tests demonstrate this.

## Tests and later phases

```sh
python3 -m unittest discover -v
python3 -m phototools --help
```

Tests mock exiftool, use the small fixtures, check resume/NFC/protected paths, and
audit writes during an end-to-end library run. No project lint/typecheck commands
or third-party tooling are configured.

## Offline semantic search

Install optional dependencies in a separate Python environment with
`python -m pip install torch Pillow transformers`. Place a complete CLIP model
snapshot such as `openai/clip-vit-base-patch32` on disk (`hf download openai/clip-vit-base-patch32 --local-dir ~/models/clip-b32`, about 600 MB) before running search.
Pass the snapshot directory to `--model`. Model and processor loads use local
files only. The query, photos, and scores stay on the machine.

`phototools search --root ROOT --model CHECKPOINT "boats on a lake"`
returns up to 20 results as JSON lines. `--limit` controls the result count and
`--batch` controls how many photos are scored together. Scoring runs on Apple
Metal when available and otherwise uses the CPU. Embeddings are cached by
sha256 and a checkpoint fingerprint (config.json, preprocessor_config.json, and each weight file's name, size, mtime and first/last 1 MiB) in `~/.cache/photo-tools/embeddings.sqlite`, or the file given by
`--cache`. A `--cache` path under `--root` is rejected; if the cache cannot be opened or a write fails,
search warns and runs uncached. Cached rows of a different vector length are
ignored. A photo is hashed only when its size, mtime, inode and ctime do not
match its row in `ROOT/_index/state.csv` or in the cache's own stat-keyed table (so roots without `state.csv` are read once); later queries embed only uncached photos. Supported formats are the repo's photo extensions, with macOS `sips`
used for HEIC and HEIF. Photos that fail decoding are reported on stderr and
skipped. Similarity scores rank photos for the given query.

## Phase 2 (scripts/, phototools/ingest|sync|verify)

All dry-run by default; `--apply` writes. Never delete or overwrite, no `rsync --delete`; skip `*.sparsebundle`, `*.h265`, `_index`, `._*`, `.DS_Store`.

- `scripts/ingest.sh SRC --root master [--apply]` copies new media into `ROOT/YYYY/YYYY-Qn Dump/` under the original name, skipping hashes with a verified archive copy. A single ExifTool batch reads original capture time or creation time, with QuickTime UTC converted to the host timezone. Missing capture dates use local file mtime. The folder and `taken_local` use the same wall time.
- `phototools sync --to BACKUP [--apply]` is the legacy copy-missing workflow. It refuses volumes with union state or backup-origin ledger entries. Use `phototools sync --union --volumes master,BACKUP` for those volumes. For t7 the sparsebundle is skipped.
- `scripts/sync.sh --union [--rehash] [--apply]` synchronizes approved drives. Before writing new plans, union checks each destination for space for copies, replacements, temporary move or quarantine copies, and a 64 MiB margin. It journals file creation incrementally. `--rehash` bypasses the hash cache for filesystems with coarse timestamps.
- `scripts/verify_monthly.sh` compares selected drives with approved names and UUIDs and hash-samples files. It exits nonzero on a missing baseline file, size mismatch, or sampled hash mismatch. Timestamp differences are informational. `phototools verify --proof` re-reads every file (it never trusts the stat-keyed hash cache, so bit rot shows) and prints a Merkle root per drive over its (sha256, size) set (content set, duplicates collapsed, so drives with different duplicate counts share a root), adds a Proof section to the report, and with `--apply` writes `proof_<drive>_<timestamp>.json` (root, drive UUID, `files`/`bytes` with duplicates, `unique_files`/`unique_bytes` matching the root, tool version) beside the report, and appends a hash-chained line (previous hash, root, drive, uuid, date) to `attestations.log` there. Sign the proof file with `ssh-keygen -Y sign` to keep a dated attestation. `phototools prove --chain attestations.log` checks the chain offline; editing or dropping an earlier line breaks it. `phototools prove --root NAME --file REL` prints a JSON inclusion path for one file, and `phototools prove --check proof.json --against proof_<drive>_<ts>.json` verifies it against the root in that trusted record (a proof alone only matches its own root, so `--against` is required) with no drive mounted. A same-path hash or size mismatch fails verify unless union kept both versions on both drives. Each applied run writes a timestamped HTML report under `reports/` beside the config by default.
- `scripts/enrich_yearly.sh` re-runs dump, index, tag, report. `scheduling/*.plist.example` are launchd examples, not installed.
- `python3 -m phototools.scene --db index/photos.db --root ROOT --model /path/to/clip-checkpoint` writes `scene:*` tags for indexed photos on that root using local model files. It checkpoints successful classifications in SQLite against the resolved root, file identity and SHA-256. Failed decodes are retried on later runs.
- Paths: the master library is `<master>/98_photo`; `_index/` on each drive holds `VOLUME_ID`, a `photos.db` snapshot and `tags.csv`.

## Orientation fixes
Run `python3 -m phototools orient-review` to export reviewed decisions. Use
`python3 -m phototools orient-apply --decisions FILE` to preview them, then add
`--apply` to quarantine originals and record the replacements. Use
`orient-apply --undo [--apply]` to restore the originals. See the quickstart for
the full workflow.

## Grouping and change tracking
`scripts/regroup.sh init|detect|plan|apply|replay|status|mark-indexed|undo`; `sync.sh` runs detect + replay first. Rules: `GROUPING.md`. Procedures: `AGENT_QUICKSTART.md`.

Copy hash checks immediately after writing may read from the OS page cache.
The sampled verification command compares files on a separate run.
