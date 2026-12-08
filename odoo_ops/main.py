"""odoo-ops: run the ops flows of an Odoo host, declared in ``~/ops/config.yml``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

import typer

from . import __version__, runlog, runner, systemd
from . import config as config_mod
from .config import Config, ConfigError, Flow
from .context import Context, FlowError, human_size
from .flows import Options, backup, metrics

app = typer.Typer(
    help="Run the ops flows of an Odoo host (backup, transfer, restore, neutralize, metrics).",
    no_args_is_help=True,
    add_completion=False,
)


@dataclass
class State:
    config_path: str | None = None
    dry_run: bool = False
    output_format: str = "text"
    _config: Config | None = None

    @property
    def config(self) -> Config:
        if self._config is None:
            self._config = config_mod.load(self.config_path)
        return self._config


state = State()


def fail(message: str, code: int = 1) -> typer.Exit:
    typer.echo(f"error: {message}", err=True)
    return typer.Exit(code)


def _version(value: bool) -> None:
    if value:
        typer.echo(f"odoo-ops {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    config: Annotated[
        str | None,
        typer.Option("--config", envvar="ODOO_OPS_CONFIG", help="Config file (default: ~/ops/config.yml)."),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print every action the command would take, take none.")
    ] = False,
    output_format: Annotated[str, typer.Option("--output-format", help="text, json or prometheus.")] = "text",
    version: Annotated[
        bool, typer.Option("--version", "-V", callback=_version, is_eager=True, help="Show the version.")
    ] = False,
) -> None:
    if output_format not in ("text", "json", "prometheus"):
        raise fail(f"--output-format: text, json or prometheus, not {output_format!r}", 2)
    state.config_path = config
    state.dry_run = dry_run
    state.output_format = output_format


def _load() -> Config:
    try:
        return state.config
    except ConfigError as e:
        raise fail(str(e), 2) from None


def _flow(ref: str) -> Flow:
    config = _load()
    try:
        return config.flow(ref)
    except ConfigError as e:
        raise fail(str(e), 2) from None


def _when(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else "-"


def _table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [max(len(h), *(len(r[i]) for r in rows)) if rows else len(h) for i, h in enumerate(headers)]
    for r in [headers, *rows]:
        typer.echo("  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())


def _targets(flow: Flow) -> str:
    if flow.type == "backup-dump":
        return f"{len(flow.databases)} dbs" if flow.databases else "all dbs"
    if flow.type == "backup-transfer":
        return f"{len(flow.destinations)} hosts"
    if flow.type == "backup-retention":
        return "1 dir"
    if flow.type == "metrics":
        return f"{len(flow.collect)} coll."
    return str(len(flow.targets))


def _last(flow: Flow) -> tuple[runlog.Run | None, str]:
    runs = runlog.runs(flow)
    if not runs:
        return None, "-"
    last = runs[0]
    if last.result is None:
        return last, "running" if runlog.is_running(flow) else "interrupted"
    return last, last.result


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------


@app.command(name="list")
def list_flows() -> None:
    """List the flows of the config with their last and next run."""
    config = _load()
    flows = config.all_flows()
    if state.output_format == "prometheus":
        m = metrics.Metrics()
        metrics.flow_metrics(m, flows)
        typer.echo(m.render(), nl=False)
        return
    rows = []
    for f in flows:
        last, result = _last(f)
        if f.schedule is None:
            next_run = "-"
        else:
            timer = systemd.timer_state(f)
            next_run = (timer.next_run or "-") if timer.installed else "not installed"
        rows.append({
            "instance": f.instance.name,
            "name": f.name,
            "type": f.type,
            "targets": _targets(f),
            "schedule": f.schedule.on_calendar if f.schedule else "-",
            "last_run": _when(last.started if last else None),
            "result": result,
            "next_run": next_run,
            "description": f.description,
        })
    if state.output_format == "json":
        typer.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        typer.echo(f"no flows in {config.path}")
        return
    headers = ["INSTANCE", "NAME", "TYPE", "TARGETS", "SCHEDULE", "LAST RUN", "RESULT", "NEXT RUN"]
    keys = ["instance", "name", "type", "targets", "schedule", "last_run", "result", "next_run"]
    _table(headers, [[r[k] for k in keys] for r in rows])


app.command(name="ls", hidden=True)(list_flows)


# ---------------------------------------------------------------------------
# start
# ---------------------------------------------------------------------------


@app.command()
def start(
    flow_ref: Annotated[str, typer.Argument(metavar="FLOW", help="Flow name, or INSTANCE/FLOW when ambiguous.")],
    foreground: Annotated[
        bool, typer.Option("--foreground", help="Run inline, without systemd (what the service runs).")
    ] = False,
    only: Annotated[list[str] | None, typer.Option("--only", help="Only this target or database.")] = None,
    except_: Annotated[list[str] | None, typer.Option("--except", help="Skip this target.")] = None,
    no_maintenance: Annotated[bool, typer.Option("--no-maintenance", help="restore: no maintenance mode.")] = False,
    to: Annotated[list[str] | None, typer.Option("--to", help="transfer: only this destination host.")] = None,
    stdout: Annotated[bool, typer.Option("--stdout", help="metrics: print instead of writing the file.")] = False,
    ignore_max_age: Annotated[
        bool, typer.Option("--ignore-max-age", help="restore, transfer: use a dump older than max_age.")
    ] = False,
) -> None:
    """Run a flow now, in a systemd unit, and follow its log."""
    flow = _flow(flow_ref)
    opts = Options(
        only=only or [],
        except_=except_ or [],
        no_maintenance=no_maintenance,
        to=to or [],
        stdout=stdout,
        ignore_max_age=ignore_max_age,
    )
    if state.dry_run:
        raise typer.Exit(runner.dry_run(flow, opts, state.output_format))
    if foreground:
        try:
            raise typer.Exit(runner.foreground(flow, opts))
        except FlowError as e:
            raise fail(str(e)) from None
    try:
        runner.check_options(flow, opts)
    except FlowError as e:
        raise fail(str(e)) from None
    if runlog.is_running(flow):
        raise fail(f"{flow.ref} is already running ({runlog.holder(flow.config, 'flow', flow.ref)})")
    raise typer.Exit(_start_in_systemd(flow, opts))


def _start_in_systemd(flow: Flow, opts: Options) -> int:
    since = time.time() - 1
    if systemd.service_installed(flow) and opts.is_default():
        unit = f"{flow.unit}.service"
        cmd = ["systemctl", "--user", "start", "--no-block", unit]
    else:
        unit = f"{flow.unit}-run-{datetime.now():%Y%m%d%H%M%S}.service"
        cmd = [
            "systemd-run",
            "--user",
            "--quiet",
            "--collect",
            f"--unit={unit}",
            f"--setenv=PATH={os.environ.get('PATH', '')}",
            "--",
            systemd.executable(),
            "--config",
            str(flow.config.path),
            "start",
            "--foreground",
            flow.ref,
            *opts.as_args(),
        ]
    try:
        subprocess.run(cmd, check=True)  # noqa: S603
    except (OSError, subprocess.CalledProcessError) as e:
        typer.echo(f"error: could not start {unit}: {e}", err=True)
        return 1
    typer.echo(f"started {unit} (Ctrl-C detaches, the run goes on)")
    try:
        return _follow_new_run(flow, unit, since)
    except KeyboardInterrupt:
        typer.echo(f"\ndetached: {flow.ref} goes on. `odoo-ops logs --follow {flow.ref}` to follow it again.")
        return 0


def _follow_new_run(flow: Flow, unit: str, since: float) -> int:
    deadline = time.time() + 30
    run = None
    while run is None:
        run = next((r for r in runlog.runs(flow) if r.started.timestamp() >= since), None)
        if run is not None:
            break
        if not systemd.unit_active(unit) and time.time() > since + 3:
            typer.echo(f"error: {unit} ended without a run log:", err=True)
            subprocess.run(["journalctl", "--user", "-u", unit, "-n", "30", "--no-pager"], check=False)  # noqa: S603, S607
            return 1
        if time.time() > deadline:
            typer.echo(f"error: no run log after 30s, see `journalctl --user -u {unit}`", err=True)
            return 1
        time.sleep(0.3)
    for line in runlog.iter_lines(run.path, follow=True, stop=lambda: not systemd.unit_active(unit)):
        typer.echo(line)
    final = next((r for r in runlog.runs(flow) if r.path == run.path), None)
    return 0 if final is not None and final.result == "ok" else 1


# ---------------------------------------------------------------------------
# install / status / logs / stop
# ---------------------------------------------------------------------------


@app.command()
def install() -> None:
    """Write and enable the units of every flow with a schedule; remove those of flows that lost theirs."""
    config = _load()
    ctx = Context(dry_run=state.dry_run)
    try:
        changed = systemd.install(ctx, config)
    except FlowError as e:
        raise fail(str(e)) from None
    if state.dry_run:
        typer.echo("dry run: nothing was done")
    typer.echo("changed" if changed else "unchanged")


@app.command()
def status(flow_ref: Annotated[str, typer.Argument(metavar="FLOW")]) -> None:
    """Last runs with result and duration; for a backup flow, the newest dump per database."""
    flow = _flow(flow_ref)
    typer.echo(f"{flow.ref} ({flow.type}){': ' + flow.description if flow.description else ''}")
    if flow.schedule:
        timer = systemd.timer_state(flow)
        tstate = "not installed" if not timer.installed else ("enabled" if timer.enabled else "disabled")
        typer.echo(f"schedule: {flow.schedule.on_calendar}, timer {tstate}, next run {timer.next_run or '-'}")
    else:
        typer.echo("schedule: none, started by hand")
    typer.echo(f"running: {'yes' if runlog.is_running(flow) else 'no'}")
    runs = runlog.runs(flow)[:10]
    typer.echo("")
    if runs:
        rows = []
        for r in runs:
            result = r.result or ("running" if runlog.is_running(flow) and r is runs[0] else "interrupted")
            rows.append([
                _when(r.started),
                result,
                f"{r.duration:.0f}s" if r.duration is not None else "-",
                str(r.path),
            ])
        _table(["STARTED", "RESULT", "DURATION", "LOG"], rows)
    else:
        typer.echo("no runs yet")
    if flow.type == "backup-dump":
        typer.echo("")
        rows = []
        for database in backup.backed_up_databases(flow):
            dumps = backup.dumps(flow, database)
            newest = dumps[0] if dumps else None
            rows.append([
                database,
                _when(datetime.fromtimestamp(newest.stat().st_mtime)) if newest else "-",
                human_size(newest.stat().st_size) if newest else "-",
                str(len(dumps)),
                human_size(sum(p.stat().st_size for p in dumps)),
            ])
        if rows:
            _table(["DATABASE", "NEWEST DUMP", "SIZE", "DUMPS", "TOTAL"], rows)
        else:
            typer.echo(f"no dumps in {backup.directory(flow)}")


@app.command()
def logs(
    flow_ref: Annotated[str, typer.Argument(metavar="FLOW")],
    list_: Annotated[bool, typer.Option("--list", help="List the runs kept.")] = False,
    run: Annotated[int, typer.Option("--run", help="1 = last run, 2 = the one before, …")] = 1,
    follow: Annotated[bool, typer.Option("--follow", "-f", help="Follow a running run.")] = False,
) -> None:
    """Show the log of a flow's last run (or an older one) from ~/ops/logs/."""
    flow = _flow(flow_ref)
    runs = runlog.runs(flow)
    if list_:
        for i, r in enumerate(runs, 1):
            typer.echo(f"{i:>3}  {_when(r.started)}  {r.result or '-':<7}  {r.path}")
        return
    if not runs:
        raise fail(f"no runs of {flow.ref} in {runlog.flow_log_dir(flow)}")
    if not 1 <= run <= len(runs):
        raise fail(f"--run: between 1 and {len(runs)}")
    chosen = runs[run - 1]
    keep_following = follow and chosen.result is None and runlog.is_running(flow)
    try:
        for line in runlog.iter_lines(chosen.path, follow=keep_following, stop=lambda: not runlog.is_running(flow)):
            typer.echo(line)
    except KeyboardInterrupt:
        typer.echo("")


@app.command()
def stop(flow_ref: Annotated[str, typer.Argument(metavar="FLOW")]) -> None:
    """Stop a running flow."""
    flow = _flow(flow_ref)
    units = systemd.active_units(flow)
    if state.dry_run:
        for u in units:
            typer.echo(f"  systemctl --user stop {u}")
        typer.echo("dry run: nothing was done")
        return
    if units:
        for u in units:
            systemd.systemctl("stop", u, check=False, capture=False)
            typer.echo(f"stopped {u}")
        return
    who = runlog.holder(flow.config, "flow", flow.ref)
    if who:
        raise fail(f"{flow.ref} runs outside systemd ({who}): stop it with kill <pid>")
    typer.echo(f"{flow.ref} is not running")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
