"""``backup-transfer``: push dumps to other hosts over ``rsync`` + SSH.

- ``latest``: the newest complete dump of each database, checked with
  ``pg_restore -l`` and refused when older than ``max_age``, under a stable
  name on each destination. rsync writes a temporary file and renames it, so a
  restore on the destination reads either the previous dump or the new one.
- ``offsite``: every dump the backup flow keeps, never deleting nor
  overwriting on the destination (``--ignore-existing``, no ``--delete``), and
  a dated filestore snapshot hard-linked to the previous one (``--link-dest``).

Host key checking is never disabled; ``BatchMode`` makes a missing key fail
instead of prompting.
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from .. import runlog
from ..config import Destination, Flow
from ..context import Context, FlowError, fmt_cmd, human_size
from . import Options
from . import backup as backup_flow


def ssh_command(dest: Destination) -> str:
    cmd = ["ssh", "-o", "BatchMode=yes"]
    if dest.port:
        cmd += ["-p", str(dest.port)]
    if dest.identity:
        cmd += ["-i", str(dest.identity), "-o", "IdentitiesOnly=yes"]
    return fmt_cmd(cmd)


def remote(dest: Destination, path: str) -> str:
    return f"{dest.user}@{dest.host}:{path}"


def _join(*parts: str) -> str:
    joined = "/".join(p.strip("/") for p in parts if p.strip("/"))
    # an absolute destination path stays absolute; a relative one is relative
    # to the remote home (or to the rrsync root)
    return "/" + joined if parts and parts[0].startswith("/") else joined


def destinations(flow: Flow, opts: Options) -> list[Destination]:
    hosts = [d.host for d in flow.destinations]
    unknown = [h for h in opts.to if h not in hosts]
    if unknown:
        raise FlowError(f"unknown destination(s): {', '.join(unknown)} (known: {', '.join(hosts)})")
    return [d for d in flow.destinations if not opts.to or d.host in opts.to]


def run(ctx: Context, flow: Flow, opts: Options) -> None:
    if flow.mode == "offsite":
        run_offsite(ctx, flow, opts)
    else:
        run_latest(ctx, flow, opts)


# ---------------------------------------------------------------------------
# latest
# ---------------------------------------------------------------------------


def _databases(ctx: Context, flow: Flow, backup: Flow, opts: Options) -> list[str]:
    dbs = flow.databases or backup_flow.databases(ctx, backup)
    if opts.only:
        unknown = [d for d in opts.only if d not in dbs]
        if unknown:
            raise FlowError(f"not a database of {flow.ref}: {', '.join(unknown)}")
        dbs = [d for d in dbs if d in opts.only]
    return dbs


def _pick(ctx: Context, flow: Flow, backup: Flow, database: str) -> Path:
    found = backup_flow.dumps(backup, database)
    if not found:
        ctx.check(f"newest dump of {database}", False, f"none in {backup_flow.directory(backup) / database}")
    dump = found[0]
    st = dump.stat()
    age = time.time() - st.st_mtime
    detail = f"{dump.name}, {human_size(st.st_size)}, {_age(age)} old"
    if flow.max_age is not None and age > flow.max_age:
        ctx.check(f"newest dump of {database}", False, f"{detail}, older than max_age {_age(flow.max_age)}")
    ctx.check(f"newest dump of {database}", True, detail)
    ctx.run(["pg_restore", "-l", dump], read_only=True, capture=True, kind="check", note="dump is readable")
    return dump


def _age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}min"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"


def run_latest(ctx: Context, flow: Flow, opts: Options) -> None:
    backup = flow.resolve_ref(flow.backup)
    dests = destinations(flow, opts)
    dbs = _databases(ctx, flow, backup, opts)
    ctx.check("databases to send", bool(dbs), ", ".join(dbs) or "none")
    failed = []
    for database in dbs:
        ctx.header(f"[{database}]")
        try:
            dump = _pick(ctx, flow, backup, database)
        except FlowError as e:
            ctx.line(f"error: [{database}] {e}")
            failed.append(database)
            continue
        for dest in dests:
            name = dest.name.format(database=database)
            try:
                ctx.run([
                    "rsync",
                    "--times",
                    # --perms: without it --chmod only applies to new files,
                    # and a dump already on the destination keeps its mode
                    "--perms",
                    "--chmod=F600",
                    "-e",
                    ssh_command(dest),
                    dump,
                    remote(dest, _join(dest.path, name)),
                ])
            except FlowError as e:
                ctx.line(f"error: [{database}] {dest.host}: {e}")
                failed.append(f"{database} to {dest.host}")
    if failed:
        raise FlowError(f"transfer failed: {', '.join(failed)}")


# ---------------------------------------------------------------------------
# offsite
# ---------------------------------------------------------------------------


def _last_snapshot_file(flow: Flow, dest: Destination) -> Path:
    return runlog.flow_log_dir(flow) / f".last-snapshot-{dest.host}"


def _tree_size(path: Path) -> tuple[int, int]:
    count = size = 0
    for p in path.rglob("*"):
        if p.is_file():
            count += 1
            size += p.stat().st_size
    return count, size


def run_offsite(ctx: Context, flow: Flow, opts: Options) -> None:
    backup = flow.resolve_ref(flow.backup)
    source = backup_flow.directory(backup)
    dests = destinations(flow, opts)
    count, size = _tree_size(source) if source.is_dir() else (0, 0)
    ctx.check(f"dumps in {source}", source.is_dir(), f"{count} files, {human_size(size)}")
    if flow.filestore is not None:
        ok = flow.filestore.is_dir()
        detail = "missing"
        if ok:
            fcount, fsize = _tree_size(flow.filestore)
            detail = f"{fcount} files, {human_size(fsize)}"
        ctx.check(f"filestore {flow.filestore}", ok, detail)
    snapshot = datetime.now().strftime("%Y-%m-%d")
    failed = []
    for dest in dests:
        ctx.header(f"[{dest.host}]")
        try:
            ctx.run([
                "rsync",
                "--archive",
                "--ignore-existing",
                "--exclude=*.part",
                "-e",
                ssh_command(dest),
                f"{source}/",
                remote(dest, _join(dest.path, "backup") + "/"),
            ])
            if flow.filestore is not None:
                state = _last_snapshot_file(flow, dest)
                previous = state.read_text().strip() if state.is_file() else ""
                cmd: list[str | Path] = ["rsync", "--archive", "-e", ssh_command(dest)]
                if previous and previous != snapshot:
                    cmd.append(f"--link-dest=../{previous}")
                cmd += [f"{flow.filestore}/", remote(dest, _join(dest.path, "filestore", snapshot) + "/")]
                ctx.run(cmd, note=f"snapshot {snapshot}" + (f", hard links to {previous}" if previous else ""))
                ctx.write(state, snapshot + "\n", note="last snapshot sent")
        except FlowError as e:
            ctx.line(f"error: {dest.host}: {e}")
            failed.append(dest.host)
    if failed:
        raise FlowError(f"offsite transfer failed for {', '.join(failed)}")
