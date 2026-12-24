# Changelog

## Unreleased

- `phototools --version`.
- `phototools verify --proof` prints a Merkle root of each drive's (sha256, size) set; equal roots mean equal content.
- `search`: cache moved off the photo drive, keyed by checkpoint fingerprint and vector length; reuses `state.csv` hashes instead of re-reading every photo.
- `verify` exits 1 when files swap content or differ in size under the same path; `--proof` is recorded in the report and in `proof_<drive>_<ts>.json`.
- `phototools prove --root R --file REL` emits a Merkle inclusion path; `prove --check` verifies it offline.
- `search`: `--cache` under the photo root is rejected; the checkpoint fingerprint covers weight bytes, mtime and `preprocessor_config.json`; photo hashes are cached without `state.csv`; a cache write error no longer aborts a search.
- A missing `exiftool` gives an install hint.
- Quarantine size report runs after apply and tolerates unreadable trees.

## 0.1.0

Initial release.
