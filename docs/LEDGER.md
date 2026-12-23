# Volume ledger format

Each photo volume has an `_index/VOLUME_ID` with its configured `name` and
`uuid`. Its `_index/changes.csv` is a UTF-8 CSV with a header. A ledger row is
identified by `(origin, seq)`. The origin is the volume that recorded it, and
`seq` is an integer that increases within that origin. Legacy rows without an
origin belong to `master`. Paths use NFC, are relative to the photo root, and
use `/` separators. Placement matching in union replay also folds case.

| Field | Meaning |
| --- | --- |
| `ts` | UTC timestamp (`YYYY-MM-DDTHH:MM:SSZ` on new rows). Older timestamps may be local wall times. |
| `origin`, `seq` | Stable event identity |
| `op` | `move`, `delete`, `replace`, or `restore` |
| `old_rel`, `new_rel` | Original and destination paths. For a delete, `new_rel` records the keeper. |
| `sha256`, `size` | Content identity and recorded size in bytes |
| `new_sha256`, `reason` | Replacement hash and optional explanation. Legacy rows may omit these columns. |
| Volume-name columns | Replay acknowledgements, merged as `done` > `absent` > `conflict` > empty |

Union merges duplicate event identities. If operation, paths or hashes
disagree, the origin volume's row wins. Otherwise the longest available
ledger wins, with volume name breaking ties. Acknowledgements from copies
with matching event content merge independently.

Replay advances each origin in sequence order. It chooses the next event
by comparing the timestamp strings of the available origin heads, then
their origin names. An earlier wall time on a later sequence never advances
that event ahead of its own predecessor. The timestamps give a deterministic
order between origins. Clock skew and legacy local times can affect that
order. Rival moves from the same placement prefer the master, then earlier
ledger order.

A move transfers a matching hash to a free destination. A delete suppresses
a specific path and hash. Union quarantines that copy only when it can verify
a keeper on the same volume. A replace suppresses the old hash and calls for
a verified copy of the new version. A later restore clears the matching
tombstone. Replay considers replacements and moves in ledger order before
planning copies of surviving placements. Conflicting files can remain visible
at distinct paths.

On apply, `_index/union/plan.json` and `journal.jsonl` record per-volume recovery
state. Recovery uses the volume UUID, journaled destination inode, size, and
hash to distinguish interrupted work from unrelated files. The ledger is
committed before the refreshed `_index/state.csv`. A drive that was unplugged
can merge and replay outstanding changes when it returns.

`tests.test_union` includes seeded histories with clock rollback, partial mounts,
and an injected copy failure. The tests check convergence, preservation of
content, and that a further sync has no actions.

Union queues incoming master copies in `pending_index.csv` even on the first
sync. When an ingested copy has a recorded capture time, union can carry it
to the master inventory after verifying matching content.
