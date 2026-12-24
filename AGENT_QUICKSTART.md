# Photo library: agent quick start

Operating procedures, written for an AI agent that runs the commands and reports results (a person can follow them as well). The drive names and mount points below are the author's setup; see `docs/LAYOUT.md` for how volumes are identified and `docs/GROUPING.md` for the grouping rules.

## Drives

| Name | Usual mount | FS | Role |
| --- | --- | --- | --- |
| master | `/Volumes/<master volume>/98_photo` | APFS | index authority (`photos.db`, tags, auto-grouping) |
| t7 | `/Volumes/<t7 volume>/98_photo` | exFAT | SSD, where the user mostly adds new media |
| euisuh | `/Volumes/<euisuh volume>/98_photo` | exFAT | HDD, may hang on directory reads |

Any subset may be plugged in. Drives are found by `98_photo/_index/VOLUME_ID` (`name=`, `uuid=`), not by mount name: renaming a drive is fine. The tools refuse to run if two drives claim the same name or uuid, a `98_photo` has no valid `VOLUME_ID`, or a `[roots]` hint in `config.toml` points at a drive whose `VOLUME_ID` names another volume.

## Where the tools live

- Live install: `~/Documents/photo-tools` (git repo, branch `main`). Run everything from there (or `pipx install` the repo and use `phototools`). Python 3.11+; the core uses the standard library only, `search` needs optional torch, Pillow and transformers.
- Copy on each drive: `<98_photo>/_index/photo-tools/` (same code, `git archive` of the commit named in its `VERSION` file). It is self-sufficient: its `config.toml` needs no drive paths. If `~/Documents/photo-tools` is missing (another Mac), copy that folder to e.g. `~/Documents/photo-tools` and run from there; the union sync continues from the state on the drives. `[paths].index_db` must point outside every drive (the tools refuse otherwise). For indexing/ingest on a new Mac, first copy the master's `_index/photos.db` to that `index_db` path, or ingest cannot detect duplicates.
- exFAT has no exec bit: call scripts as `sh scripts/<name>.sh`.

## Rules (never break)

- Never delete or overwrite media. Deletions never propagate. Never use `rsync --delete`.
- Never touch `*.sparsebundle`, `*.h265`, `._*`, `.DS_Store`.
- Everything is a dry run until `--apply`. Read the dry run, then apply.
- Never write inside a drive except `_index/` (tool metadata) and files the sync itself copies.
- Same path with different content: both versions are kept (`name__from-<drive>-<sha8>.ext`). Never resolve by overwriting.

## Add new media (any drive)

The user can put new photos or videos on any drive, usually T7. Then:

1. Verify each intended drive's `VOLUME_ID` name and UUID and record the pair under `[approved_volumes]` in the local config. Run `sh scripts/sync.sh --union` or select a subset with `--volumes master,t7`. Read the dry-run summary and `reports/union_<ts>.html`. The run updates the on-drive hash cache and the local HTML report. Add `--rehash` to bypass all cached hashes.
2. If the plan only adds files and renames, rerun with `--apply`.
3. Each volume ends with the union of all files. A drive that is not plugged in catches up on the next union run.
4. New files copied onto the master land in `_index/pending_index.csv`. Refresh the index (index refresh): `python3 -m phototools dump`, `index`, `hash`, `tag`, then `sh scripts/regroup.sh mark-indexed`.
5. Optional grouping of dumps: `sh scripts/regroup.sh plan`, show the report, then `apply` after approval.

Ingesting from a card or phone: `sh scripts/ingest.sh SRC --root t7` (or `master`), dry run, then `--apply`. Afterwards run the union sync above. Do not ingest the same card to two roots; sync copies it.
Ingest requires an approved name and UUID for every discovered photo drive, including drives used to prove duplicates. If approval fails, check the drive label and `[approved_volumes]` before retrying.
Ingest refuses a source inside any `98_photo` (so not `T7/98_photo/New`). Intake folder for files already on a drive: use a sibling of `98_photo` on the same volume, e.g. `/Volumes/T7/Intake`, and run `ingest.sh /Volumes/T7/Intake --root t7`. Without `--delete-source` the Intake folder keeps its files (delete them by hand once verified); with it, only re-hashed duplicates are removed. Files dropped directly into `98_photo/New` are covered by `sync.sh --union` instead (they are copied to the other drives as they are, but not renamed into a Dump).
Adding on T7 alone, then plugging in the master: `sync.sh --union` copies the new files to the master and lists them in `_index/pending_index.csv`; then the index refresh. Nothing diverges because ingest only wrote new files and a t7 row in photos.db.

- New files keep their original name in `YYYY/YYYY-Qn Dump/` (no `YYYYMMDD_HHMMSS__` prefix any more; existing files are never renamed). Same name, different content: `_2`, `_3`. Same name, same content: skipped as duplicate.
- Output lists every file: `COPIED  src -> rel`, `SKIP    src == <library path>`, `RECOPY  src -> rel (reason)`, then counts. A duplicate counts only if the library file re-hashes equal on disk now. Ingest works with any subset of drives plugged in. A photos.db row on a drive that is mounted but whose file is gone or changed means RECOPY. A row on a drive that is NOT mounted cannot be checked: the source is skipped as `SKIP src == <path>  [UNVERIFIED: volume not mounted]` (nothing copied, nothing deleted). To prove such a duplicate, plug that drive in and rerun.
- `--delete-source` (only with `--apply`; the dry run lists `WOULD DELETE`): deletes a source file only if its copy was re-hashed equal, or it was a duplicate of a library file re-hashed equal now. Non-media, unreadable, recopied (stale library), UNVERIFIED (library copy only on an unplugged drive) and changed files stay; the run then exits 1. Empty source folders are removed (`rmdir` only). Refused when the source is inside a photo drive, or is `/`, home, or a volume root (ingest from `/Volumes/CARD/DCIM`, not `/Volumes/CARD`). Ask the user before using it.
- Grouping uses the taken time ingest records in photos.db (`taken_local`), so unprefixed new files are grouped; legacy prefixed files group exactly as before.

## Scenarios: what the user says, what the agent does

| User says | Agent does |
| --- | --- |
| "I added photos on T7 (or any drive)" | `sync.sh --union` dry run, show the plan, `--apply` after OK; then index refresh and `regroup plan` on the master |
| "I renamed/moved folders on the master" | `regroup.sh detect --apply`, then union sync (dry run, then `--apply`) |
| "I renamed/moved folders on T7 or euisuh" | union sync only; it detects the move on that drive and replays it on the others |
| "Import this folder / card" | `ingest.sh SRC --root t7` dry run, show COPIED/SKIP lines, `--apply`; then union sync. Add `--delete-source` only when the user asks; it deletes only sources whose library copy was re-hashed equal, and keeps the rest |
| "Group my dumps" | `regroup.sh plan`, show `reports/regroup_plan.html`, `regroup.sh apply` after approval |
| "Undo the grouping" | `regroup.sh undo --from-seq N --apply`, then union sync |
| "I renamed a drive" | drives are found by `_index/VOLUME_ID`, not by mount name. If the tools report a stale `photos.db` root, run `python3 -m phototools rehome-root` (dry run), show it, then `--apply` |
| "Check the drives" | `regroup.sh status`, `verify_monthly.sh`, union dry run |
| "Delete these duplicates / files" | Automated (2026-12-16). Write a plan CSV `path,keeper[,sha256,reason]` (paths relative to the master; keeper = the copy that stays, same bytes). `python3 -m phototools ledger-delete --plan plan.csv` (dry run, show it), then with approval `--apply`: the master moves each file into `_index/quarantine/` and logs a `delete` row. Then union sync (dry run, then `--apply`): every plugged drive quarantines the same path after checking sha256 and a keeper copy, and never copies it back. A drive plugged in later catches up at its next union run. Undo: `ledger-restore --path P --sha256 S --apply`, then union sync |
| "I edited a file in place (e.g. rotated via EXIF Orientation)" | After the edit on the master: plan CSV `path,old_sha256,new_sha256`, `python3 -m phototools ledger-replace --plan plan.csv` (dry run), then `--apply`, then union sync: other drives take the new version at the same path, the old one goes to their `_index/quarantine/`, a stale drive never republishes it |
| "Fix sideways photos before 2010" | Automated (2026-12-16), master only. (1) `python3 -m phototools orient-review` (read-only) writes `~/Documents/photo-tools/reports/orient_review_pre2010.html`: scored 0.50-0.90 candidates not yet applied, current display orientation, 3-way choice per tile, Export gives `orient_decisions.csv` (path,sha256,action,rotation). (2) `python3 -m phototools orient-apply --decisions orient_decisions.csv` (dry run, show it), then with approval `--apply`: per file the sha256 must match, the edited copy is built in `_index/orient_tmp/`, the original is renamed (never overwritten, never unlinked) into `_index/quarantine/<sha8>_orient_<name>`, then the copy is renamed into place only if the path is still free; only the EXIF Orientation tag differs (other tags checked; `exiftool -o` keeps MakerNotes and the embedded thumbnail byte for byte). `_index/orient.lock` coordinates sync, regroup, ledger, and orientation writers (check running processes before removing a stale lock); an interrupted run is finished by the next `--apply`, a `replace` ledger row and `_index/orient_journal.csv` row are logged, state.csv/pending_index/photos.db follow. (3) union sync: other drives take the new version. Undo: `orient-apply --undo [--apply]` restores the originals, logs the reverse `replace` plus a `restore` row; an undone file is not re-applied |

Order for a new batch: import or add, union sync, index refresh on the master, optional grouping, union sync again.

## Command reference

| Task | Command |
| --- | --- |
| Union sync, dry run | `sh scripts/sync.sh --union [--volumes master,t7,euisuh] [--timeout 60] [--rehash]` |
| Union sync, apply | same, plus `--apply` |
| Legacy one-way copy | `sh scripts/sync.sh --from master --to t7` (volumes without union state or backup-origin ledger rows only) |
| Detect renames/moves on the master | `sh scripts/regroup.sh detect --apply` |
| Status of pending moves | `sh scripts/regroup.sh status` |
| Undo a grouping | `sh scripts/regroup.sh undo --from-seq N --apply` |
| Delete duplicates (tombstone) | `python3 -m phototools ledger-delete --plan plan.csv [--apply]` (master only), then union sync |
| Record an in-place edit | `python3 -m phototools ledger-replace --plan plan.csv [--apply]`, then union sync |
| Orientation review / fix / undo | `python3 -m phototools orient-review`; `orient-apply --decisions orient_decisions.csv [--apply]`; `orient-apply --undo [--apply]`, then union sync |
| Undo a delete | `python3 -m phototools ledger-restore --path P --sha256 S [--apply]`, then union sync |
| Ingest | `sh scripts/ingest.sh SRC --root <master|t7|euisuh>` |
| Ingest and clear the card (user approved) | same, plus `--apply --delete-source` |
| Monthly verify | `sh scripts/verify_monthly.sh` |
| Master mount path changed (photos.db refuses) | `python3 -m phototools rehome-root` (dry run), then `--apply`; if it cannot tell which old path was master: `rehome-root --from OLD --to master` |
| Tests | `python3 -m unittest` (temp dirs only; never scans the real `/Volumes`) |

## What union sync does

- Scans each plugged drive, identifies files by sha256, keeps a per-drive `_index/state.csv` as hash cache.
- Moves/renames found on any drive go into the shared ledger `_index/changes.csv` (column `origin`) and are replayed on the others.
- Ledger ops: `move`, `delete` (tombstone: path + sha256, keeper path, reason), `replace` (path, old sha256 -> new sha256 in `new_sha256`), `restore` (voids a tombstone). Columns `new_sha256`, `reason` are added to the header only once such a row has data. Union replays them on every plugged drive after checking sha256 (and, for delete, a same-sha keeper on that drive). Files are only moved into `_index/quarantine/`, never unlinked: free the space by hand after the user agrees. A tombstoned path+sha is never copied from another drive. A different file at the path is left alone. Replace on a drive holding neither version is `conflict` (kept).
- Copies every file missing on a drive from the others, verifying the sha256 of each copy.
- Same photo at two paths (existing duplicates): both placements are kept and listed.
- Interrupted run: just rerun `--apply`, on this or any Mac. Partial copies are moved to `_index/quarantine/`, never deleted.
- Run state lives on each drive in `_index/union/`: `cache.csv` (hash cache), `journal.jsonl` (proof of which destination files this tool created), `plan.json` (that drive's part of the last apply). No absolute paths or host names. Reports: local `reports/`, plus a copy in the master's `_index/union/reports/` after `--apply`.

## Gotchas

- First union run hashes every file on every drive (about 370 GB each, hours), with progress and ETA. It resumes where it stopped, also on another Mac: the cache is on the drive (`_index/union/cache.csv`).
- photos.db stores the master's absolute mount path. After a drive rename every db-using command refuses with a `rehome-root` message instead of re-indexing under the new path; run it.
- euisuh: a hang is skipped after `--timeout` seconds with "skip euisuh: no response". Do not retry in a loop; tell the user.
- A drive that is not plugged in is simply not part of that run. Files only on it appear on the others at its next union run.
- Union exits nonzero for unresolved ledger conflicts and files it cannot place. Inspect the report for those issues and any path conflicts preserved as separate copies.
- A file removed by hand on one drive is still copied back from another. Deletions propagate only as ledger tombstones (`ledger-delete`).
- Old tool copies (`_index/photo-tools/` on a drive, see its `VERSION`) crash writing a ledger that has `new_sha256`/`reason` data, i.e. after the first `ledger-delete`/`ledger-replace` row. Update every drive's tool copy before the first `--apply`. This version keeps unknown ledger columns when it rewrites a ledger; old copies do not, so refreshing them is mandatory, not optional. Ledgers without such rows stay in the old format.
- A delete tombstone stays active until `ledger-restore`. A confirmed replacement can make an earlier version from the same origin current again. Union refuses unresolved replacement cycles. Ingest does not read the ledger yet, so a card holding a replaced file's old bytes is ingested as new.
- Credentials and 401/403: not relevant here; this is all local.

## Not yet verified

The union sync is covered by 98 unit tests on temp directories and three cross-model code reviews. It has not been run against the real drives. The first real run must be a dry run on `master,t7`, reviewed by the user before `--apply`.
