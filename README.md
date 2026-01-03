# Gren Package Installer Audit

This repo runs a script that discovers all Gren packages, creates a fresh Gren
project for each package, and attempts to install it. Results are written to
disk as a list of successes and per-package error logs.

## Requirements

- `gren`
- `uv` (or Python 3.10+)

## Run

Fetch the package list from the Gren package site and run the audit:

```sh
uv run run.py --use-url --overwrite
```

Outputs:

- `output/successful.txt` for successful packages
- `output/errors/` for per-package error logs

The `output/` directory is committed to git so it can be shared directly with
the Gren compiler/package authors.

## Notes

- `projects/` holds the per-package Gren projects and is intentionally not
  committed.
