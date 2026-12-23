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
commit, using a fresh archive for each position. The runner waits for the child to exit, verifies the
interrupted layout and clears the stale writer locks in its temporary archive.
It then checks recovered paths and bytes on both drives and verifies that a
second apply has no work. Times include Python startup and the full apply
command. Use the same filesystem and Python version when comparing runs.
Set `TMPDIR` to an empty test location on the filesystem you want to exercise.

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
