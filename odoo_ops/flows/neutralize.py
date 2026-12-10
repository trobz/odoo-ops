"""``neutralize``: per database, run its SQL files in one transaction, then verify.

The verification reads ``odoo-db check-sensitive-information``'s JSON: its
``state`` must be ``neutralized``. ``partial`` and ``not_neutralized`` fail,
except ``partial`` on a target with ``accept_partial: true``: a copy that keeps
some surfaces live on purpose (crons re-enabled to test them against a mail
catcher, say). The flag never accepts ``not_neutralized``.
"""

from __future__ import annotations

from pathlib import Path

from .. import pg
from ..config import Flow, Target
from ..context import Context, FlowError
from . import Options


def sql_files(flow: Flow, target: Target) -> list[Path]:
    base = flow.env_dir()
    return [p if (p := Path(s).expanduser()).is_absolute() else base / p for s in target.sql]


def target_for(flow: Flow, database: str) -> Target:
    for t in flow.targets:
        if t.database == database or t.resolve_database() == database:
            return t
    raise FlowError(f"neutralize flow {flow.ref} has no target for {database}")


def check_files(ctx: Context, flow: Flow, target: Target) -> None:
    for path in sql_files(flow, target):
        ctx.check(str(path), path.is_file(), "present" if path.is_file() else "missing")


def neutralize_database(ctx: Context, flow: Flow, database: str, *, target: Target | None = None) -> None:
    """The steps of a neutralize flow on one database (also run inside a restore)."""
    target = target or target_for(flow, database)
    ctx.note("flow", f"{flow.ref} on {database}")
    with ctx.nested():
        check_files(ctx, flow, target)
        cmd: list[str | Path] = ["psql", "-X", "-1", "-v", "ON_ERROR_STOP=1", "-d", database]
        for path in sql_files(flow, target):
            cmd += ["-f", path]
        ctx.run(cmd)
        state = pg.neutralization_state(ctx, database)
        if state == "partial" and target.accept_partial:
            ctx.note("accept", f"{database} is partial", "accept_partial is set for this target")
        elif state != "neutralized":
            raise FlowError(f"{database} is {state.replace('_', ' ')} after neutralization (odoo-db state {state!r})")


def run(ctx: Context, flow: Flow, opts: Options) -> None:
    resolved = [(t.resolve_database(), t) for t in flow.targets]
    keys = opts.select([db for db, _ in resolved], "target")
    selected_targets = [(db, t) for db, t in resolved if db in keys]
    failed = []
    for i, (database, target) in enumerate(selected_targets, 1):
        ctx.header(f"[{database}] {i} of {len(selected_targets)}")
        try:
            neutralize_database(ctx, flow, database, target=target)
        except FlowError as e:
            ctx.line(f"error: [{database}] {e}")
            failed.append(database)
    if failed:
        raise FlowError(f"neutralize failed for {', '.join(failed)}")
