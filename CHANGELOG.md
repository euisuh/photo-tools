# Changelog

## 0.2.0 (2026-12-24)

- Fix: a source checkout (`PYTHONPATH`, `scripts/*.sh`) no longer crashes without installed metadata; the version is `phototools.__version__`.
- `prove --check` now requires `--against` a trusted `proof_*.json` and fails when the proof's root differs.
- `verify --proof` re-reads every file instead of using the stat-keyed cache; proof JSON adds `uuid`, `unique_files`, `unique_bytes`, `hashed`.
- `verify --proof --apply` writes the report first, proofs through `O_EXCL`, and appends a hash-chained `attestations.log`; `prove --chain` checks it.
- `search`: a cache read error or one undecodable batch no longer drops the whole search.
- Help text for every subcommand; styled union report; package metadata; `ruff check` in CI; no-install source smoke test in CI.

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
