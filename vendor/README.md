# Offline Black/pystyle bundle

This directory contains the complete pure-Python dependency set used by
Shenron.  It is not a virtual environment and does not depend on
`/tmp/shenron-venv` or on packages installed for the current user.

- `site-packages/` is the extracted runtime bundle.  The CLI puts this directory
  first on `sys.path` and removes other site-package directories before importing
  Black or pystyle.
- `wheels/` contains the original wheels for reproducible offline installation.
- `../requirements.txt` pins every direct and transitive dependency and records
  its SHA-256 hash.  The wheels were checked against those hashes when the bundle
  was created.

No network access or `pip install` is needed to run `shenron.py`.  The bundle is
pure Python and is used by the CLI and the CPython 3.11–3.15 VM test matrix.
Optional Black extras are intentionally not included.  The CLI still requires
the host's standard-library `bz2`, `zlib`, and `lzma` modules for compression;
those modules are separate from this pure-Python dependency bundle.

To verify a fresh installation instead of using the extracted tree, run from the
repository root (replace the target with a new empty directory):

```sh
python -m pip install --no-index --find-links=vendor/wheels \
  --require-hashes --target=/tmp/shenron-deps -r requirements.txt
```
