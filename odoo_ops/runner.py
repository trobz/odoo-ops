"""Run one flow in this process: the body of ``start --foreground`` and of ``--dry-run``."""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from datetime import datetime
from types import FrameType

from . import __version__, runlog
from .config import Flow
from .context import Context, FlowError
from .flows import Options, backup, metrics, neutralize, restore, retention, transfer

RUNNERS = {
    "backup-dump": backup.run,
    "backup-retention": retention.run,
    "backup-transfer": transfer.run,
    "restore": restore.run,
    "neutralize": neutralize.run,
    "metrics": metrics.run,
}

# Options each flow type accepts (spec §5).
ACCEPTED = {
    "restore": {"only", "except", "no_maintenance", "ignore_max_age"},
    "neutralize": {"only", "except"},
    "backup-dump": {"only"},
    "backup-retention": set(),
    "metrics": {"only", "stdout"},
    "backup-transfer": {"only", "to", "ignore_max_age"},
}


class Stopped(BaseException):
    """SIGTERM (``odoo-ops stop``, ``systemctl stop``): unwinds so cleanup runs."""


def check_options(flow: Flow, opts: Options) -> None:
    given = {
        "only": bool(opts.only),
        "except": bool(opts.except_),
        "no_maintenance": opts.no_maintenance,
        "to": bool(opts.to),
        "stdout": opts.stdout,
        "ignore_max_age": opts.ignore_max_age,
    }
    bad = [k for k, v in given.items() if v and k not in ACCEPTED[flow.type]]
    if bad:
        names = ", ".join("--" + b.replace("_", "-") for b in bad)
        raise FlowError(f"{names}: not an option of a {flow.type} flow")


def held_databases(ctx: Context, flow: Flow, opts: Options) -> list[str]:
    """Databases a run of this flow holds, so no other flow touches them meanwhile."""
    if flow.type == "backup-dump":
        return backup.databases(ctx, flow, opts)
    if flow.type == "restore":
        return [t.resolve_database() for t in restore.selected(flow, opts)]
    if flow.type == "neutralize":
        return opts.select([t.resolve_database() for t in flow.targets], "target")
    return []


def _describe(flow: Flow, opts: Options) -> str:
    text = f"flow {flow.ref} ({flow.type})"
    if flow.environment:
        text += f", environment {flow.environment}"
    if flow.targets:
        n = len(restore.selected(flow, opts)) if flow.type == "restore" else len(flow.targets)
        text += f", {n} of {len(flow.targets)} targets"
    return text


def dry_run(flow: Flow, opts: Options, output_format: str = "text") -> int:
    env = flow.pg_env()
    ctx = Context(dry_run=True, echo=output_format != "json", env=env or None)
    ok = True
    try:
        check_options(flow, opts)
        ctx.header(_describe(flow, opts))
        ctx.line("")
        if env:
            ctx.note("env", " ".join(f"{k}={v}" for k, v in env.items()))
        for database in held_databases(ctx, flow, opts):
            who = runlog.holder(flow.config, "db", database)
            ctx.check(f"flows holding {database}", who is None, who or "none")
        who = runlog.holder(flow.config, "flow", flow.ref)
        ctx.check(f"{flow.ref} already running", who is None, who or "no")
        RUNNERS[flow.type](ctx, flow, opts)
    except FlowError as e:
        ctx.line(f"error: {e}")
        ok = False
    if output_format == "json":
        json.dump({"ok": ok, "actions": [a.as_dict() for a in ctx.actions]}, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        ctx.line("")
        ctx.line("dry run: nothing was done" + ("" if ok else " (a check failed: the real run would fail)"))
    return 0 if ok else 1


def _on_sigterm(signum: int, frame: FrameType | None) -> None:
    raise Stopped()


def foreground(flow: Flow, opts: Options) -> int:  # noqa: C901
    """Run a flow now, in this process, writing its run log. Returns the exit code."""
    check_options(flow, opts)
    locks = runlog.Locks(flow.config, flow.ref)
    try:
        locks.take("flow", flow.ref)
    except runlog.Locked as e:
        sys.stderr.write(f"error: {flow.ref} is already running ({e.holder})\n")
        return 1
    under_systemd = "INVOCATION_ID" in os.environ
    path, log = runlog.new_log(flow)
    env = flow.pg_env()
    ctx = Context(echo=not under_systemd, log=log, env=env or None)
    if under_systemd:
        print(f"odoo-ops: {flow.ref} started, log: {path}", flush=True)
    previous = signal.signal(signal.SIGTERM, _on_sigterm)
    started = time.monotonic()
    result = "failed"
    try:
        user = os.environ.get("USER", "?")
        ctx.header(
            f"odoo-ops {__version__}: {_describe(flow, opts)}"
            f" started {datetime.now():%Y-%m-%d %H:%M:%S} by {user}, pid {os.getpid()}"
        )
        if not opts.is_default():
            ctx.header("options: " + " ".join(opts.as_args()))
        if env:
            ctx.note("env", " ".join(f"{k}={v}" for k, v in env.items()))
        try:
            for database in held_databases(ctx, flow, opts):
                try:
                    locks.take("db", database)
                except runlog.Locked as e:
                    raise FlowError(f"database {database} is held by {e.holder}") from None
            RUNNERS[flow.type](ctx, flow, opts)
            result = "ok"
        except FlowError as e:
            ctx.line(f"error: {e}")
        except Stopped:
            ctx.line("error: stopped")
        except KeyboardInterrupt:
            ctx.line("error: interrupted")
        except Exception as e:  # a bug: still close the run as failed
            ctx.line(f"error: unexpected {type(e).__name__}: {e}")
    finally:
        signal.signal(signal.SIGTERM, previous)
        duration = time.monotonic() - started
        ctx.line(f"result: {result} duration: {duration:.1f}s")
        log.close()
        locks.release()
        for old in runlog.prune(flow, keep=path):
            if not under_systemd:
                print(f"removed old run log {old}")
    if under_systemd:
        print(f"odoo-ops: {flow.ref} {result} in {duration:.0f}s, log: {path}", flush=True)
    return 0 if result == "ok" else 1
