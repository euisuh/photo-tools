# Photo-preservation fixtures

Run from the repository root with Python 3.11 or newer.

```sh
python3 fixtures/preservation/run.py
```

The runner creates temporary archives from [cases.json](cases.json) and checks
exit status and byte preservation. The corpus covers Unicode-equivalent names,
unproven partial copies, equal-size files with identical timestamps, disconnected
media, unexpected drives, and malformed volume metadata. Files contain short
UTF-8 payloads and have fixed mtimes. Run the corpus on each operating system
or filesystem you support to exercise its native path behavior. The repository's
unit tests separately simulate interrupted copies and exFAT's link restrictions.

## Crash-recovery benchmark

Run from the repository root on macOS or Linux with Python 3.11 or newer.

```sh
python3 -m fixtures.preservation.faults
python3 -m fixtures.preservation.faults move-before-unlink
python3 -m fixtures.preservation.faults --seed 2026 --seed 42
```

`partial-copy` exits the writer after the journal owns a four-byte partial
file. `move-before-unlink` exits after creating the second name and before
removing the first. `ingest-partial` interrupts a staged card copy, runs union
before ingest recovery, then checks quarantine and full publication.
`ledger-commit` sweeps all eight CSV write positions during a two-drive move
commit, using a fresh archive for each position. `ledger-delete` exits after
writing the quarantine receipt and recovers through union sync.
`ledger-restore` exits after writing the restore row, retries the restore,
then syncs it to the backup. The runner leaves crash locks in place and times
normal recovery. It checks paths and bytes on both drives and verifies that
a second union apply has no work. Times include Python startup and the full apply
command. Use the same filesystem and Python version when comparing runs.
Set `TMPDIR` to a writable scratch location on the filesystem you want to
exercise. The repository's GitHub Actions recovery jobs run on macOS and Linux.
Each job summary records the host, Python version, filesystem information and
scenario results. These results cover the runner filesystems shown in the
summary. Hardware removal and power loss require separate testing.

With `--seed`, the runner exercises a delete, a restore, an edit and a rename
while one of three drives misses intermediate syncs. Each seed selects the
online backup, fixture paths and bytes, and a crash position during journal
fsync or ledger commit. Recovery must preserve the original bytes in
quarantine, keep the distinct live placements, and leave the retired placement
absent on all drives. The second apply must be a no-op. Repeat `--seed` for
more histories.

## Use with another backup tool

```sh
python3 fixtures/preservation/run.py --adapter /absolute/path/to/adapter
```

The runner appends the temporary workspace path and case name to the adapter
command. The workspace contains `volumes/<name>/98_photo` for each connected
drive. Each drive has `_index/VOLUME_ID` metadata. The generated `config.toml`
lists approved names and IDs. The disconnected case keeps its unmounted media
in `offline/` beside `volumes/`.

The adapter runs the tool's apply workflow using those roots and approvals.
Exit with 0 for success and 1 for a deliberate refusal. It may translate the
metadata into the backup tool's native format under `_index/`. The runner
ignores metadata, NFC-normalizes paths for comparison, and checks conflict
cases by content so tools can use their own conflict filenames. Expected
refusals must keep all original media in place. Each case runs in a fresh
workspace.


## Compare recovery with another tool

```sh
python3 -m fixtures.preservation.faults --adapter /absolute/path/to/adapter
python3 -m fixtures.preservation.faults same-mtime-corruption --adapter /absolute/path/to/adapter
```

The runner appends the workspace path, scenario and phase to the adapter command.
Use the generated volume roots and config described above. Each phase runs in
the same temporary workspace, so the adapter can retain native metadata.

- `partial-copy` calls the adapter with `interrupt` first. Interrupt a real
  transfer after it has published four bytes at `volumes/t7/98_photo/trip/a.jpg`
  and exit with status 86. During `recover`, retry normally and exit 0.
  The runner checks both drives' paths and bytes and repeats recovery.
- `same-mtime-corruption` calls `seed` first. Replicate the photo on both
  drives and exit 0. The runner flips a byte on the master, restores its mtime
  and mounts an empty third drive. During `recover`, preserve the original
  bytes on the healthy backup and deliver them to the third drive. Exit 0.

Use the same host and filesystem for timing comparisons. The corruption scenario
holds size and mtime constant. The filesystem can still update ctime. The unit
suite separately simulates corruption invisible to all cache metadata.
