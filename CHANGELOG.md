# Changelog

## Unreleased

- `phototools --version`.
- `phototools verify --proof` prints a Merkle root of each drive's (sha256, size) set; equal roots mean equal content.
- `search`: cache moved off the photo drive, keyed by checkpoint fingerprint and vector length; reuses `state.csv` hashes instead of re-reading every photo.
- Quarantine size report runs after apply and tolerates unreadable trees.

## 0.1.0

Initial release.
