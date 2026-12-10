"""``backup-dump``: ``odoo-db dump`` each database.

Each dump is written to ``<file>.part`` and renamed once ``odoo-db dump``
succeeded, so a dump in progress never looks like a finished one to a
``backup-transfer`` or ``backup-retention`` flow listing the directory.
Retention is a flow of its own (``backup-retention``).
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from .. import pg
from ..config import Flow
from ..context import Context, FlowError
from . import Options

DUMP_STAMP = "%Y-%m-%d-%H-%M-%S"
DUMP_SUFFIX = ".pgdump"


def directory(flow: Flow) -> Path:
    assert flow.directory is not None  # noqa: S101
    return flow.directory


def databases(ctx: Context, flow: Flow, opts: Options | None = None) -> list[str]:
    dbs = flow.databases or pg.owned_databases(ctx, flow.instance.role)
    dbs = [d for d in dbs if d not in flow.exclude]
    if opts is not None and opts.only:
        unknown = [d for d in opts.only if d not in dbs]
        if unknown:
            raise FlowError(f"not a database of {flow.ref}: {', '.join(unknown)}")
        dbs = [d for d in dbs if d in opts.only]
    return dbs


def dumps(flow: Flow, database: str) -> list[Path]:
    """Complete dumps of a database, newest first (``.part`` files excluded)."""
    d = directory(flow) / database
    if not d.is_dir():
        return []
    files = [p for p in d.glob(f"{database}_*{DUMP_SUFFIX}") if p.is_file()]
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def backed_up_databases(flow: Flow) -> list[str]:
    """Databases with a sub-directory in the backup directory (no PostgreSQL needed)."""
    d = directory(flow)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.iterdir() if p.is_dir())


def dump_command(flow: Flow, database: str, part: Path) -> list[str | os.PathLike[str]]:
    """``odoo-db dump`` of one database, with the flow's client options when set.

    Left unset, odoo-db picks the pg_dump of the server's major version and
    leaves subscriptions out with pg_dump 10+ (needed behind PgBouncer).
    """
    cmd: list[str | os.PathLike[str]] = ["odoo-db", "dump", database, "--file", part, "--force"]
    if flow.pg_bin_dir is not None:
        cmd += ["--pg-bin-dir", flow.pg_bin_dir]
    if flow.subscriptions is not None:
        cmd.append("--subscriptions" if flow.subscriptions else "--no-subscriptions")
    return cmd


def run(ctx: Context, flow: Flow, opts: Options) -> None:
    dbs = databases(ctx, flow, opts)
    ctx.check("databases to dump", bool(dbs), ", ".join(dbs) or "none")
    failed = []
    for database in dbs:
        target_dir = directory(flow) / database
        ctx.mkdir(target_dir)
        final = target_dir / f"{database}_{datetime.now().strftime(DUMP_STAMP)}{DUMP_SUFFIX}"
        part = final.with_name(final.name + ".part")
        try:
            ctx.run(dump_command(flow, database, part))
            ctx.rename(part, final)
        except FlowError as e:
            ctx.line(f"error: {e}")
            if part.exists():
                ctx.remove(part, note="incomplete dump")
            failed.append(database)
    if failed:
        raise FlowError(f"dump failed for {', '.join(failed)}")
