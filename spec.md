# photo-tools spec (Phase 0 tags + Phase 1 index)
Target: Python 3.11+ stdlib only (tomllib, sqlite3, csv, json, hashlib, math, unicodedata, pathlib, subprocess, argparse, unittest). Must run on macOS and Windows (pathlib everywhere, no shell, no scipy/numpy). External binary allowed: `exiftool` only (called via subprocess, optional at test time: tests use JSON fixtures).
Layout (all new, in this dir): README.md, config.toml, places.csv, phototools/{__init__,config,geo,exif,rules,db,group,hashing,cli}.py, tests/, fixtures/.
Hard rules (put them in README.md "Rules" section too): never write to photo roots in these tools except the `_index/` dir; never delete or overwrite media; no rsync --delete; h265 files and *.sparsebundle are never touched; all relpaths NFC-normalized for keys; euisuh is exFAT (2 s mtime granularity: compare mtime within 2 s).

## config.toml (all adjustable)
[roots] master="/Volumes/MASTER/98_photo"  euisuh="/Volumes/euisuh/98_photo"  t7=""
[paths] index_db="~/Documents/photo-tools/index/photos.db"  places_csv="places.csv"  geonames="data/cities15000.txt"
[grouping] gap_hours=8  distance_km=50  min_cluster_files=15
[tagging] neighbour_hours=3  auto_apply_confidence="high"  needs_review_below="medium"
[hash] chunk_mb=8

## db schema (sqlite, file `photos.db`)
file(id INTEGER PK, root TEXT, rel_nfc TEXT, size INT, mtime INT, sha256 TEXT NULL, taken_utc TEXT NULL, tz TEXT NULL, lat REAL NULL, lon REAL NULL, model TEXT NULL, w INT, h INT, kind TEXT, UNIQUE(root,rel_nfc))
tag(file_id INT, tag TEXT, conf TEXT CHECK(conf IN('high','medium','low')), src TEXT, PRIMARY KEY(file_id,tag,src))
event(folder_rel TEXT PRIMARY KEY, start_utc, end_utc, country, place, title, n INT)
Tags are `namespace:value` lowercase ASCII slugs: country, place, kind, origin, device, status, scene(Phase 3 only, src=ml).

## rules (rules.py): function `tags_for(record, folder_hints, neighbours) -> list[(tag,conf,src)]`
- kind: ext jpg/jpeg/heic/png/... -> kind:photo; mov/mp4/... -> kind:video; arw/dng/cr2... -> kind:raw. Filename starts `Screenshot`/`스크린샷`/`WIN_` or any parent folder name ends with `Screenshots` -> kind:screenshot (high). PNG with no camera model -> kind:screenshot (medium).
- origin: any path part containing token ` Pa ` or ending ` Pa` or starting `Pa ` -> origin:pa (high). Filename stem prefix KakaoTalk_ -> origin:kakaotalk; WhatsApp -> origin:whatsapp; SNOW_/beauty_ -> origin:snow; `merge` in stem -> origin:merge-export (high).
- device: slugified EXIF Model -> device:iphone-15-pro (high).
- country/place: GPS -> nearest city in geonames grid (high, src=gps). Else folder-name tokens in places.csv (medium, src=folder). Else inherit from a GPS-tagged neighbour within `neighbour_hours` in same folder (medium, src=nbr). If none above low, or gps and folder disagree -> status:needs-review. Never default to korea.
- status: path starts QUARANTINE_PA_DUPES/ -> status:quarantine-dupe; `_Non-media/` -> status:non-media; `_Unsorted/` -> status:unsorted; top folder 0000 -> status:no-date.
Example: record {rel:"2025/2025-03-02 카타르 도하/IMG_1.HEIC", lat:25.28, lon:51.52, model:"iPhone 15 Pro"} with places.csv row `카타르,qatar,` -> country:qatar(high,gps) place:doha(high,gps) device:iphone-15-pro(high) kind:photo(high); no needs-review.
Example: rel "2024-Q2 Dump/Screenshot_20240401.png" no gps -> kind:screenshot(high), status:needs-review (no country).

## geo.py
`load_cities(path)` parses GeoNames tab file (cols: 1 name, 4 lat, 5 lon, 8 country_code, 14 population); `nearest(lat,lon) -> (city, cc, km)` using a 1-degree grid bucket search expanding rings, haversine. Include ISO2->country-slug map for ~60 common countries (kr->korea, qa->qatar, jp->japan, fr->france, us->usa, vn->vietnam, in->india, gb->uk ...), others use lowercase `cc`.

## group.py
`cluster(files, gap_hours, distance_km) -> list[list[file]]` sorted by taken_utc; new cluster when time gap > gap_hours or haversine to previous GPS point > distance_km. `propose(cluster, min_files) -> {name, dump:bool}`: clusters < min_files -> dump=True, name `YYYY-Qn Dump` (or `YYYY-Qn Pa Dump` if all origin:pa); else name `YYYY-MM-DD <place-or-?> ?`. Pure functions; no moving. Existing titled folders are never regrouped (input excludes them).

## exif.py / hashing.py / cli.py
exif.dump(root, out_jsonl, batch=500): runs `exiftool -fast2 -n -json -r -ext ...` on file batches (arg-file via -@), appends one JSON object per line; resumable (skip rels already present). hashing.fill(db, root): SHA-256 of files with sha256 NULL, resumable, commits every 200 files, stops on first OSError. cli: `python -m phototools index|dump|tag|group|hash|report` subcommands; `report` writes a local HTML list of needs-review folders (count per folder, suggested country).
Docs: the phase 0/1 reference (now `docs/REFERENCE.md`) covers purpose, a directory map of every script, how to run each step, the rules above, the Phase 3 note (optional CLIP via open_clip, runs offline, writes scene: tags src=ml, kept separate) and how to adjust config.toml.
