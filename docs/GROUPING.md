# Grouping rules

`regroup` turns files in dump folders into event folders. Values below are the defaults in `config.toml` under `[grouping]`.

## Which files are considered

- Files inside `YYYY-Qn Dump` or `YYYY-Qn Pa Dump` folders only. A `YYYY-MM-DD title` folder protects every file below it, including files in nested Dump folders.
- The file needs a capture time: the time ingest recorded in `photos.db` (EXIF CreateDate, else file modification time, in camera-local time), or for older files a `YYYYMMDD_HHMMSS__` filename prefix together with an EXIF time.
- Paths containing `kakao` or `카카오` (KakaoTalk saves) are skipped.
- Files from before `pre2010_cutoff_year` (2010) usually have no GPS and no indexed time. With `pre2010_use_filename_time = true` they are grouped by the time in a `YYYYMMDD_HHMMSS__` filename prefix.

## How clusters are formed

1. Sort by time.
2. Start a new cluster when the gap to the previous file exceeds `gap_hours` (12), or when two consecutive files that both have GPS are more than `distance_km` (50) apart. A file without GPS never breaks a cluster.
3. Cut a cluster that spans `max_span_days` (7) days or more.
4. Keep clusters with at least `min_cluster_files` (8) files (`pre2010_min_cluster_files` for pre-cutoff years; default the same). Smaller clusters stay in the dump.

Times are UTC when the EXIF carried an offset and camera-local otherwise. A burst that mixes the two can be off by the timezone offset, which is small next to the 12 hour gap.

## Names and safety

The folder is `YYYY/YYYY-MM-DD [place ]그룹 xxxx`: the date of the first photo, a place when all tagged places in the cluster agree, the word 그룹 (group) and a short hash of the first path to keep names unique. Rename the folder to adopt it; it is then never regrouped.

`plan` writes an HTML report and changes nothing. `apply` moves the files on the master, appends `move` rows to the ledger and the other drives replay them at the next union sync. `undo --from-seq N --apply` reverses moves from a ledger sequence number. Undo keeps files whose SHA-256 differs from the ledger and exits with status 1 if any eligible move has a hash mismatch. Moves use an exclusive rename that cannot replace an existing path.

When a group contains matching filenames, the later files get the first available numeric suffix before the extension, such as `IMG_0001_2.HEIC`. If an indexed source is missing during apply, the command reports it, counts only the files it moved, and exits with status 1.
