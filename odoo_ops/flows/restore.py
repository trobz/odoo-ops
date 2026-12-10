"""``restore``: refresh databases from dumps, neutralized before Odoo can list them.

Per target: maintenance on, ``odoo-db restore`` without handover, the steps of
its neutralize flow, upgrade, those steps again, vacuum, ``odoo-db handover``,
maintenance off. A failed target does not stop the next ones; it fails the run.
The database of a failed target stays restored but not handed over: Odoo does
not list it, and starting the flow again restores over it.
"""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from .. import pg
from ..config import Flow, Target
from ..context import Context, FlowError, human_age, human_size
from . import Options
from . import neutralize as neutralize_flow


def dump_path(flow: Flow, target: Target) -> Path:
    p = Path(target.dump).expanduser()
    return p if p.is_absolute() else flow.config.dumps_dir / p


def neutralize_ref(flow: Flow) -> Flow | None:
    return None if flow.neutralize == "none" else flow.resolve_ref(flow.neutralize)


def maintenance_flag(flow: Flow, target: Target) -> Path:
    return flow.config.maintenance.dir / f"{target.key}.maintenance"


def selected(flow: Flow, opts: Options) -> list[Target]:
    keys = opts.select([t.key for t in flow.targets], "target")
    return [t for t in flow.targets if t.key in keys]


def run(ctx: Context, flow: Flow, opts: Options) -> None:
    targets = selected(flow, opts)
    failed = []
    for i, target in enumerate(targets, 1):
        database = target.resolve_database()
        ctx.header(f"[{target.key}] {i} of {len(targets)}, database {database}")
        try:
            restore_target(ctx, flow, target, opts, database=database)
        except FlowError as e:
            ctx.line(f"error: [{target.key}] {e}")
            failed.append(target.key)
    if failed:
        raise FlowError(f"restore failed for {', '.join(failed)}")


def _checks(
    ctx: Context, flow: Flow, target: Target, neutralize: Flow | None, opts: Options, database: str
) -> tuple[Path, Target | None]:
    dump = dump_path(flow, target)
    if not dump.is_file():
        ctx.check(f"dump {dump}", False, "missing")
    st = dump.stat()
    when = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
    age = time.time() - st.st_mtime
    detail = f"present, {human_size(st.st_size)}, {when}, {human_age(age)} old"
    if flow.max_age is not None and age > flow.max_age:
        # A stale dump means its transfer stopped: refuse it rather than
        # restore old data without anyone noticing.
        if not opts.ignore_max_age:
            ctx.check(f"dump {dump}", False, f"{detail}, older than max_age {human_age(flow.max_age)}")
        detail += f", older than max_age {human_age(flow.max_age)} (--ignore-max-age)"
    ctx.check(f"dump {dump}", True, detail)
    ntarget: Target | None = None
    if neutralize is not None:
        covered = any(t.database == target.database for t in neutralize.targets)
        ctx.check(f"neutralize flow {neutralize.ref} covers {database}", covered, "yes" if covered else "no")
        ntarget = neutralize_flow.target_for(neutralize, target.database)
        neutralize_flow.check_files(ctx, neutralize, ntarget)
    else:
        ctx.note("check", f"neutralize: none, {database} is restored as it is in the dump")
    return dump, ntarget


def _addons_path(ctx: Context, directory: Path) -> str:
    return ctx.run(["odoo-addons-path", directory], read_only=True, capture=True, kind="check").strip()


def _click_odoo_update(ctx: Context, flow: Flow, database: str, addons_dir: Path, *extra: str) -> None:
    home = flow.instance.home
    addons = _addons_path(ctx, addons_dir) or f"$(odoo-addons-path {addons_dir})"
    ctx.run([
        home / ".venv/bin/click-odoo-update",
        "-c",
        home / "config/odoo.conf",
        "--database",
        database,
        f"--addons-path={addons}",
        *extra,
    ])


def _upgrade(ctx: Context, flow: Flow, database: str, neutralize: Flow | None, ntarget: Target | None) -> None:
    assert flow.upgrade is not None  # noqa: S101
    home = flow.instance.home
    if flow.upgrade.type == "emoi":
        ctx.run(["emoi", "--work-dir", home, "upgrade", "-d", database, "-s"])
        if neutralize is not None:
            # Again: the upgrade may have switched something back on.
            neutralize_flow.neutralize_database(ctx, neutralize, database, target=ntarget)
        return
    if flow.upgrade.baseline_addons is not None:
        # Hashes of the code the dump comes from, so that the update only
        # upgrades the modules that changed between that code and ours.
        _click_odoo_update(ctx, flow, database, flow.upgrade.baseline_addons, "--only-compute-hashes")
    _click_odoo_update(ctx, flow, database, home, "--ignore-core-addons")
    if neutralize is not None:
        # Again: the upgrade may have switched something back on.
        neutralize_flow.neutralize_database(ctx, neutralize, database, target=ntarget)
    # Hashes of our code, for the next deploy.
    _click_odoo_update(ctx, flow, database, home, "--only-compute-hashes")


def restore_target(ctx: Context, flow: Flow, target: Target, opts: Options, *, database: str | None = None) -> None:
    db = database or target.resolve_database()
    neutralize = neutralize_ref(flow)
    dump, ntarget = _checks(ctx, flow, target, neutralize, opts, db)
    role = flow.instance.role
    maintenance = flow.maintenance and not opts.no_maintenance
    flag = maintenance_flag(flow, target)
    if maintenance:
        ctx.touch(flag)
        ctx.run(flow.config.maintenance.reload)
    try:
        size = pg.database_size(ctx, db)
        replaces = f"replaces {db}: {human_size(size)}" if size is not None else f"creates {db}"
        pg.terminate_sessions(ctx, db)
        ctx.run(
            [
                "odoo-db",
                "restore",
                dump,
                "--db",
                db,
                "--role",
                role,
                "--force",
                "--no-handover",
                "--no-input",
                "--jobs",
                str(flow.jobs),
            ],
            note=replaces,
        )
        if neutralize is not None:
            neutralize_flow.neutralize_database(ctx, neutralize, db, target=ntarget)
        if flow.upgrade is not None:
            _upgrade(ctx, flow, db, neutralize, ntarget)
        ctx.run(["vacuumdb", "-d", db, "--analyze", "--jobs", "2"])
        ctx.run(["odoo-db", "handover", db, "--role", role])
    except BaseException:
        if maintenance:
            # Keep the original error: a failing reload is only reported.
            try:
                _maintenance_off(ctx, flow, flag)
            except FlowError as e:
                ctx.line(f"error: {e}")
        raise
    if maintenance:
        _maintenance_off(ctx, flow, flag)


def _maintenance_off(ctx: Context, flow: Flow, flag: Path) -> None:
    ctx.remove(flag)
    try:
        ctx.run(flow.config.maintenance.reload)
    except FlowError as e:
        raise FlowError(f"maintenance flag removed but the reload failed: {e}") from None
