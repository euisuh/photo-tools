# Library layout

What the tools expect on disk. The library root on each drive is a folder called `98_photo` (the name is configurable as `[discovery].photo_dir`).

```
98_photo/
  YYYY/
    YYYY-Qn Dump/            unsorted files, original names (ingest puts new media here)
    YYYY-Qn Pa Dump/         same, for files tagged origin:pa
    YYYY-MM-DD [place ]그룹 xxxx/   auto-made event folder (regroup)
    YYYY-MM-DD title/        folder you named yourself; never regrouped
  _index/                    tool metadata, the only place the tools write besides copied media
    VOLUME_ID                name= and uuid= lines; how a drive is recognised
    state.csv                per-drive hash cache (path, size, mtime, sha256)
    changes.csv              ledger: move, delete, replace, restore rows, with the drive they came from
    groups.csv               folders that regroup created
    pending_index.csv        files copied to the master that photos.db has not indexed yet
    deleted_seen.csv         files seen missing (reported, never propagated as deletes)
    union/                   hash cache, apply journal and last plan of the union sync
    quarantine/              files moved out by ledger-delete, ledger-replace, orient-apply
    orient_tmp/, orient_journal.csv                  orientation-fix working state
    orient.lock                                    shared archive writer lock
```

## Volume identity

A drive is found by scanning `<volumes dir>/*/98_photo/_index/VOLUME_ID`, not by its mount name, so renaming a drive in Finder does not matter. The volumes dir is `/Volumes` unless `[discovery].volumes_dir` or `$PHOTO_TOOLS_VOLUMES_DIR` says otherwise. The tools stop if two drives claim the same `name` or `uuid`, or if a `98_photo` has no valid `VOLUME_ID`. A drive that does not answer within `[discovery].timeout` seconds is skipped. Synchronization requires the exact pair in the local `[approved_volumes]` table. The writer holds an exclusive kernel lock on `orient.lock`. Process exit releases it. The next writer reclaims a leftover lock file and logs its recorded PID. Finish older writers before upgrading.

The `master` is the baseline; any number of backup drives can be added under `[roots]` and `[approved_volumes]` (the shipped config lists `t7` and `euisuh` as examples). The master is the index authority: `photos.db` lives outside every drive (`[paths].index_db`) and the tools refuse a path inside a drive.

## Outside the drives

- `index/photos.db` is the SQLite inventory of the master (and, for ingest, rows for the other drives).
- `reports/` holds HTML reports.
- Both are in `.gitignore`.
