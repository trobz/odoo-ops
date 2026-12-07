# AGENTS.md

> Quick reference for AI coding agents.

## Project


- **Type**: CLI (Typer)

- **Language**: Python 3.10+
- **Package manager**: [uv](https://docs.astral.sh/uv/)

## Entry Points


- `odoo_ops/main.py` — CLI entry point (list, start, install, status, logs, stop)
- `odoo_ops/config.py` — strict loader of `~/ops/config.yml`, cross-references checked at load
- `odoo_ops/runner.py` — one run of a flow: locks, run log, result line, `--dry-run`
- `odoo_ops/flows/` — one module per flow type (backup = backup-dump, retention = backup-retention, transfer = backup-transfer, restore, neutralize, metrics)
- `odoo_ops/systemd.py` — user units, marked with `X-OdooOps-Config`


## Commands

Run `make help` for all commands. Key ones:

```
make install   # Install deps + pre-commit hooks
make check     # Lint, format, type-check
make test      # Run pytest

```

## Key Files

- `Makefile` — Project commands
- `pyproject.toml` — Dependencies and build config
- `ruff.toml` — Linter/formatter rules

- `tests/` — Test suite (pytest): external commands are fakes on PATH that log their argv (`tests/conftest.py`)
