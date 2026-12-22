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
