"""PostgreSQL helpers, through ``psql`` and ``odoo-db`` like the rest of the flows."""

from __future__ import annotations

import json

from .context import Context, FlowError


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def owned_databases(ctx: Context, role: str) -> list[str]:
    """Databases owned by a role: the default set of a backup flow."""
    out = ctx.run(
        [
            "psql",
            "-d",
            "postgres",
            "-XAtc",
            "SELECT datname FROM pg_database WHERE NOT datistemplate"  # noqa: S608 - quoted by sql_literal
            f" AND pg_catalog.pg_get_userbyid(datdba) = {sql_literal(role)} ORDER BY datname",
        ],
        read_only=True,
        capture=True,
        kind="check",
        note=f"databases owned by {role}",
    )
    return [line for line in out.splitlines() if line.strip()]


def database_size(ctx: Context, database: str) -> int | None:
    """Size of a database in bytes, or None when it does not exist."""
    out = ctx.run(
        [
            "psql",
            "-d",
            "postgres",
            "-XAtc",
            f"SELECT pg_database_size(datname) FROM pg_database WHERE datname = {sql_literal(database)}",  # noqa: S608
        ],
        read_only=True,
        capture=True,
        kind="check",
    )
    out = out.strip()
    return int(out) if out else None


def terminate_sessions(ctx: Context, database: str) -> None:
    ctx.run([
        "psql",
        "-d",
        "postgres",
        "-XAtc",
        "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity"  # noqa: S608 - quoted by sql_literal
        f" WHERE datname = {sql_literal(database)} AND pid <> pg_backend_pid()",
    ])


def neutralization_state(ctx: Context, database: str) -> str:
    """``neutralized``, ``partial`` or ``not_neutralized``, from odoo-db's JSON."""
    out = ctx.run(
        ["odoo-db", "--output-format", "json", "check-sensitive-information", database],
        capture=True,
        note="state must be neutralized",
    )
    if ctx.dry_run:
        return "neutralized"
    try:
        return str(json.loads(out)["state"])
    except (ValueError, KeyError, TypeError):
        raise FlowError(f"cannot read the neutralization state of {database} from odoo-db") from None
