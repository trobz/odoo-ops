"""``backup-retention``: apply a ``backup-warden`` policy to a directory of dumps.

Separate from ``backup-dump`` so the same policy engine serves a production
host (the dumps of its ``backup-dump`` flow) and a backup host (the copies an
``offsite`` ``backup-transfer`` sent there, which production may add to but
never delete).

``backup-warden`` keeps the newest N dumps of each period, so a backup that
stopped leaves its last dumps in place. ``.part`` files are excluded from
deletion; a dump in progress still takes the newest slot of its period, so
run retention away from the dumps.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from ..config import Flow
from ..context import Context
from . import Options
from . import backup as backup_flow


def directory(flow: Flow) -> Path:
    if flow.backup:
        return backup_flow.directory(flow.resolve_ref(flow.backup))
    assert flow.directory is not None  # noqa: S101
    return flow.directory


def subdirectories(flow: Flow) -> bool:
    return True if flow.backup else flow.subdirectories


# The stamp odoo-ops writes at the end of a name: a dump's
# ``YYYY-MM-DD-HH-MM-SS`` before its extension, or a filestore snapshot's
# ``YYYY-MM-DD``. Anchored at the end so a date inside a database name
# (``onesky_production_20260616_2026-12-09-10-05-38.pgdump``) is not taken
# for the dump's date, which backup-warden's default pattern (first date-like
# run in the name) does. Groups in the order backup-warden reads them.
TIMESTAMP_PATTERN = (
    r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})"
    r"(?:-(?P<hour>\d{2})-(?P<minute>\d{2})-(?P<second>\d{2}))?"
    r"(?:\.[A-Za-z0-9.]+)?$"
)


def warden_ini(flow: Flow) -> str:
    """The backup-warden config: one rotation per database directory.

    backup-warden applies a section to every path matching ``<section>*``, and
    treats a matching directory as a backup when its name holds a date. With
    ``<dir>/*/`` the database directories themselves never match (``<dir>/x``
    is not ``<dir>/*/*``), so backup-warden walks into each of them and rotates
    its dumps; with ``<dir>/*`` a directory named after a dated database
    (``onesky_production_20260616``) was taken as a single backup and its
    dumps were never rotated. Option keys are the attribute names
    (``exclude_list``, ``timestamp_pattern``): ConfigParser does not map
    ``exclude-list``, which backup-warden then ignores.
    """
    d = directory(flow)
    section = f"{d}/*/" if subdirectories(flow) else str(d)
    lines = ["[main]", f"path = {d}", "source = local", "", f"[{section}]"]
    lines += [f"{k} = {v}" for k, v in flow.keep.items()]
    lines.append(f"timestamp_pattern = {TIMESTAMP_PATTERN}")
    lines.append("exclude_list = *.part")
    return "\n".join(lines) + "\n"


def run(ctx: Context, flow: Flow, opts: Options) -> None:
    d = directory(flow)
    ctx.check(f"directory {d}", d.is_dir(), "present" if d.is_dir() else "missing")
    fd, name = tempfile.mkstemp(prefix=f"odoo-ops-{flow.instance.name}-{flow.name}-", suffix=".ini")
    ini = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(warden_ini(flow))
        # no --no-update-check: backup-warden refuses it next to --config,
        # and has no ini setting for it
        cmd: list[str | Path] = ["backup-warden", "--config", ini]
        note = "keep " + ", ".join(f"{k} {v}" for k, v in flow.keep.items() if v)
        if ctx.dry_run:
            # Without --delete backup-warden only reports: run it for real to
            # show which dumps a real run would delete.
            ctx.run([*cmd, "--print-deleted"], note=note + " (what would be deleted)", read_only=True)
            return
        if flow.delete:
            cmd.append("--delete")
        else:
            note += " (report only: delete is off)"
        ctx.run(cmd, note=note)
    finally:
        ini.unlink(missing_ok=True)
