"""``backup``: ``odoo-db dump`` each database, then apply retention with ``backup-warden``.

Each dump is written to ``<file>.part`` and renamed once ``odoo-db dump``
succeeded, so a dump in progress never looks like a finished one to a
``transfer`` flow listing the directory.
"""

from __future__ import annotations

import os
import tempfile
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


def warden_ini(flow: Flow) -> str:
    d = directory(flow)
    lines = ["[main]", f"path = {d}", "source = local", "", f"[{d}/*]"]
    lines += [f"{k} = {v}" for k, v in flow.retention.items() if k != "delete"]
    return "\n".join(lines) + "\n"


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
            ctx.run(["odoo-db", "dump", database, "--file", part, "--force"])
            ctx.rename(part, final)
        except FlowError as e:
            ctx.line(f"error: {e}")
            if part.exists():
                ctx.remove(part, note="incomplete dump")
            failed.append(database)
    if flow.retention:
        _retention(ctx, flow)
    if failed:
        raise FlowError(f"dump failed for {', '.join(failed)}")


def _retention(ctx: Context, flow: Flow) -> None:
    fd, name = tempfile.mkstemp(prefix=f"odoo-ops-{flow.instance.name}-{flow.name}-", suffix=".ini")
    ini = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(warden_ini(flow))
        cmd: list[str | Path] = ["backup-warden", "--config", ini, "--no-update-check"]
        note = "retention: " + ", ".join(f"{k} {v}" for k, v in flow.retention.items() if k != "delete")
        if ctx.dry_run:
            # Without --delete backup-warden only reports: run it for real to
            # show which dumps a real run would delete.
            ctx.run([*cmd, "--print-deleted"], note=note + " (what would be deleted)", read_only=True)
            return
        if flow.retention.get("delete"):
            cmd.append("--delete")
        ctx.run(cmd, note=note)
    finally:
        ini.unlink(missing_ok=True)
