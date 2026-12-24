# photo-tools

[![ci](https://github.com/euisuh/photo-tools/actions/workflows/ci.yml/badge.svg)](https://github.com/euisuh/photo-tools/actions/workflows/ci.yml)

Command-line tools I use to keep a personal photo library on three external drives in sync and roughly organized. Core commands use the Python standard library. EXIF reading uses `exiftool`.

It is built around my own library, so read the [Status](#status-and-known-issues) section before you try it on yours.

## What it does

- **Ingest** copies new photos and videos from a card or folder into the library, skipping anything already there (matched by SHA-256, re-checked on disk at copy time).
- **Union sync** makes every selected, approved drive hold every file that any of them holds. Files are identified by hash, so a rename or a move on one drive is replayed on the others instead of being copied twice.
- **Auto-grouping** turns unsorted "Dump" folders into event folders using time gaps and GPS distance.
- **Tagging and inventory** index EXIF into a SQLite database and propose tags (country, place, kind of file, device) from GPS, folder names and neighbouring photos.
- **Quarantine instead of delete.** Removing duplicates, replacing a file after an edit, and fixing EXIF orientation all move the old file into `_index/quarantine/` and record the change in a ledger that other drives replay.

## Why not rsync, rclone, Borg or restic

| | identity = hash | renames replayed, not re-copied | offline drives catch up | never deletes | crash recovery benchmarked in CI |
|---|---|---|---|---|---|
| rsync | no (path, size, mtime) | no | no (one pair at a time) | only without `--delete` | no |
| rclone sync | optional checksums | no | no | no (`sync` deletes) | no |
| Borg / restic | yes (chunks) | n/a (snapshots) | no (one repo) | prune removes | no |
| Photo apps | varies | no | no | varies | no |
| photo-tools | yes (SHA-256) | yes | yes (per-drive ledger) | yes (quarantine) | yes |

## The technique

1. Treat a path as a placement, not an identity. The identity of a file is its SHA-256.
2. Every drive carries its own `_index/` folder: a `VOLUME_ID` file, a hash cache, and a CSV ledger of moves, deletes and replacements. Any machine can pick up where the last one stopped, because the state lives on the drives.
3. New photos land in `YYYY/YYYY-Qn Dump/` under their original names. Nothing is sorted at ingest time.
4. Later, `regroup` clusters the dump files into events: a new cluster starts after a gap of more than 12 hours or a GPS jump of more than 50 km, and a cluster is capped at 7 days. Clusters with at least 8 files become folders named `YYYY-MM-DD [place ]그룹 xxxx` (the Korean word means "group"; it marks an auto-made folder that you can rename). Smaller clusters stay in the dump. Details in [docs/GROUPING.md](docs/GROUPING.md).
5. Folders you name yourself (`YYYY-MM-DD title`) are never regrouped.
6. Every write command prints a plan first and only acts with `--apply`.

## Install

Install the CLI with Python 3.11 or newer (macOS is the supported platform; see Status).

```sh
pipx install 'git+https://github.com/euisuh/photo-tools.git@v0.2.0'
phototools --help
```

Copy [config.toml](config.toml) and [places.csv](places.csv) into a local settings
folder. Run `phototools --config /path/to/config.toml sync --union` to preview
sync. Check the installed version with `phototools --version`. Relative paths in the config start at its directory. The `python3 -m phototools`
entry point and standalone modules still work from a checkout. Install `exiftool`
for EXIF reading and orientation edits. To enable offline CLIP search, install
the `search` extra with
`pipx install 'photo-tools[search] @ git+https://github.com/euisuh/photo-tools.git'`.

To develop from a checkout, run these gates from the repository root.

```sh
python3 -m unittest discover -v
python3 fixtures/preservation/run.py
python3 -m fixtures.preservation.faults
python3 -m fixtures.preservation.faults --seed 2026
python3 -m pip wheel --no-deps --wheel-dir /tmp/photo-tools-wheels .
```

The CI recovery job publishes crash timings and the test filesystem for macOS
and Linux. Point `TMPDIR` at a scratch folder on another filesystem to run the
same [recovery benchmark](fixtures/preservation/README.md#crash-recovery-benchmark).

## Quickstart: a dry run on throwaway folders

This builds two fake drives and a fake memory card in a temp directory, so no real photo is involved. A drive is any folder `98_photo` with an `_index/VOLUME_ID` file inside.

```sh
D=$(cd "$(mktemp -d)" && pwd -P)   # real path: the tools refuse symlinked roots, and /var is one on macOS
mkdir -p "$D"/vols/A/98_photo/_index "$D"/vols/B/98_photo/_index "$D"/card
printf 'name=master\nuuid=11111111-1111-1111-1111-111111111111\n' > "$D"/vols/A/98_photo/_index/VOLUME_ID
printf 'name=t7\nuuid=22222222-2222-2222-2222-222222222222\n'     > "$D"/vols/B/98_photo/_index/VOLUME_ID
printf one > "$D"/card/a.jpg; printf two > "$D"/card/b.jpg

# config: relative paths resolve from this folder, so the index database lands in $D/index/, outside the drives
cp config.toml "$D"/config.toml
cat >> "$D"/config.toml <<'EOF'
[approved_volumes]
master = "11111111-1111-1111-1111-111111111111"
t7 = "22222222-2222-2222-2222-222222222222"
EOF
export PHOTO_TOOLS_VOLUMES_DIR="$D"/vols

# 1. dry run: lists what would be copied, writes nothing
phototools --config "$D"/config.toml ingest --root master --no-exif "$D"/card
# 2. copy for real into the master
phototools --config "$D"/config.toml ingest --root master --no-exif --apply "$D"/card
# 3. union sync dry run: reports that drive t7 is missing both files
phototools --config "$D"/config.toml sync --union
# 4. add --apply to copy them
phototools --config "$D"/config.toml sync --union --apply
```

`--no-exif` skips exiftool; without it ingest reads the capture date from EXIF and falls back to the file's modification time. The copied files land in `2026/2026-Q4 Dump/` (the current year and quarter) because the fake files have no EXIF date.

With real drives, leave `PHOTO_TOOLS_VOLUMES_DIR` unset so discovery uses `/Volumes`. On the local config, add each trusted drive's exact name and UUID from its `98_photo/_index/VOLUME_ID` to `[approved_volumes]`. Check the label against the intended physical drive before adding it. Sync, ingest, and verify require approved name and UUID pairs, including on dry runs. Regroup, ledger and orientation writers check approval before changing the archive. Ingest locks the participating drives for `--delete-source` and revalidates the proof volume and both files before removing a card file. `--volumes master,t7` selects a subset for union sync. See [AGENT_QUICKSTART.md](AGENT_QUICKSTART.md) for operating procedures.

The authority volume is named `master`. Add any number of backups by listing
their names and UUIDs in `[approved_volumes]`. Keep each name and UUID stable.
The ledger adds acknowledgement columns for configured drives and preserves
existing columns. Legacy `--to` refuses drives with union metadata or backup-origin
ledger entries. Use `phototools sync --union --volumes master,<backup>`.
See the [ledger format and replay rules](docs/LEDGER.md).

## Safety

Checked against the code and tests:

- Write commands are dry runs unless you pass `--apply` (ingest, sync, regroup, ledger-delete, ledger-replace, orient-apply). An ingest dry run writes nothing. A union-sync dry run writes only a hash cache under `_index/union/` and an HTML report. Union skips volumes with symlinked metadata. Ingest, sync, regroup, ledger, and orientation writers share a per-drive lock. After a writer exits unexpectedly, the next run takes over the stale lock and logs its recorded PID. Finish any writer running an older version before upgrading. Metadata updates use exclusive temporary files and refuse hard-linked destinations.
- Ingest verifies each copy under `_index/ingest_tmp/` before publishing it. A retry moves staging leftovers to `_index/quarantine/`. Publication requires hard links or macOS exclusive rename support on the target filesystem.
- Library media is never overwritten. Copies reserve the destination exclusively; if a different file already sits at the path, the incoming copy gets a distinct name (`name__from-<drive>-<sha8>.ext`) and both are kept. Moves refuse to replace an existing path.
- Union moves remove the old name only after verifying the destination hash and syncing its directory entries. With ingest `--delete-source`, a card file is removed only after the verified library copy and its directory entries have been synced to disk. Deleting and replacing go to `_index/quarantine/`.
- A file deleted by hand on one drive comes back on the next union sync. Deleting on purpose goes through `ledger-delete`, which needs a plan file and a keeper copy with a different file identity.
- Files are moved, though: `regroup` renames folders on the master, and `ledger-delete`, `ledger-replace` and `orient-apply` relocate the old file into quarantine. Each is logged and has an undo (`regroup undo`, `ledger-restore`, `orient-apply --undo`).
- Union sync follows recorded edit and rename history so a returning backup can replay it even if only the final edited version is available. If a restore is interrupted, rerun the same `ledger-restore` command to finish at the recorded destination.
- `*.sparsebundle`, `*.h265`, `._*`, `.DS_Store` and `_index` are skipped.
- Union reuses hashes when size, inode, mtime and ctime match. Use `sync --union --rehash` on filesystems with coarse change timestamps to hash every file.
- Verification fails on missing baseline files, size mismatches, or sampled hash mismatches. Timestamp differences appear in the report.
- The test suite works on temp directories only and does not scan `/Volumes`.

None of this replaces a backup that these tools do not touch.

## Offline photo search

Search a folder with a text query such as “a snowy mountain at sunset.” Install
the optional `torch`, `Pillow` and `transformers` packages and supply a local
CLIP checkpoint directory containing weights, config, and tokenizer files
(`hf download openai/clip-vit-base-patch32 --local-dir ~/models/clip-b32`, about 600 MB).

```sh
phototools search --root /path/to/photos --model /path/to/clip-checkpoint --limit 10 "a snowy mountain at sunset"
```

Search loads the model from disk and prints ranked JSON lines with relative
paths and cosine similarity scores. Image embeddings are cached by sha256 and
checkpoint fingerprint in a local file (`~/.cache/photo-tools/embeddings.sqlite`,
override with `--cache`; a path under the photo root is rejected), never on the photo drive. Files whose size, mtime and
inode match the drive's `_index/state.csv` are not re-read, so the first query
embeds the library and later queries only embed new photos. See [REFERENCE.md](docs/REFERENCE.md#offline-semantic-search)
for model and format details.

## Verification and recovery

`phototools verify` compares SHA-256 sets on approved drives. It reuses current
state rows, hashes unknown or changed files, and re-hashes a sample per drive.
Different placements of the same bytes are informational. Missing or extra
content and sampled cache mismatches fail verification.

If a union copy reveals a stale source hash, it preserves the source bytes,
quarantines the failed copy, and tries another replica. Union reports a file as
unplaced when no verified source remains. The invalidated source is re-hashed on
the next scan.

Reports cannot target quarantine. `ledger-restore` requires the receipt saved
for the exact delete and accepts uppercase or lowercase hashes. Deletes made
before receipts were introduced require manual recovery.

## Preservation fixtures

Run `python3 fixtures/preservation/run.py` for six synthetic archive cases.
Run `python3 -m fixtures.preservation.faults` to time recovery from an interrupted copy or move on temporary archives, or after same-size corruption with a preserved mtime. Add `--seed 2026` to run a reproducible three-drive history with a disconnected backup and a crash during journal fsync or ledger commit.
Other backup projects can run the same checks through a command adapter.
See the [fixture format and adapter contract](fixtures/preservation/README.md).

## Repository layout

| Path | Contents |
| --- | --- |
| `phototools/` | The package: `ingest`, `sync`, `union`, `regroup`, `ledger`, `orient_fix`, `verify`, `search`, plus the tagging and inventory modules (`exif`, `rules`, `geo`, `db`, `group`, `hashing`, `cli`) |
| `scripts/` | Shell wrappers (`ingest.sh`, `sync.sh`, `regroup.sh`, `verify_monthly.sh`, `enrich_yearly.sh`) |
| `scheduling/` | Example launchd plists, not installed by anything |
| `config.toml`, `places.csv` | Thresholds and the folder-name-to-place table |
| `fixtures/`, `tests/` | Small synthetic test data and the unit tests |
| `docs/` | [LAYOUT.md](docs/LAYOUT.md), [GROUPING.md](docs/GROUPING.md), [REFERENCE.md](docs/REFERENCE.md) (tagging commands) |
| `spec.md` | Original behaviour and schema spec for the tagging phase |
| `AGENT_QUICKSTART.md` | Operating procedures, written for an AI agent running the commands |

## Status and known issues

The default settings come from my three-drive library. The test suite uses temporary archives.
- Tested on macOS. Core sync, ingest and verify also run on Linux in the CI recovery job; orientation review (`sips`) and `/Volumes` discovery are macOS-only (set `PHOTO_TOOLS_VOLUMES_DIR` elsewhere). The sync code handles exFAT quirks (2-second mtimes, no exec bit), and the volume discovery looks under `/Volumes`.
- The place table `places.csv`, the group folder suffix `그룹`, the `KakaoTalk` filename handling and the orientation review page are Korean-oriented. The thresholds in `config.toml` are tuned to my photo habits.
- Use `python3 -m phototools orient-review` and `python3 -m phototools orient-apply` for orientation edits.
- Set `[mtime_tolerance]` per volume if indexing a filesystem such as exFAT that needs a two-second tolerance.
- Tests may emit unclosed SQLite connection warnings. The orientation export regression runs when Node.js is on PATH.
- CI runs `ruff check` (default rules); there is no type checking.

## License

MIT. See [LICENSE](LICENSE).
