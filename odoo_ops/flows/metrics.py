"""``metrics``: Prometheus text files for the host's textfile collector.

A collector that fails writes no series and sets
``odoo_ops_metrics_collector_success{collector=…}`` to 0: a failure is never a
zero. The file is written to a temporary name and renamed.
"""

from __future__ import annotations

import csv
import io
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field

from .. import pg, runlog, systemd
from ..config import Collector, Flow
from ..context import Context, FlowError
from . import Options
from . import backup as backup_flow

SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(.+)$")


def label_value(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def labels(**kv: object) -> str:
    return ",".join(f'{k}="{label_value(v)}"' for k, v in kv.items())


@dataclass
class Family:
    name: str
    help: str = ""
    type: str = "gauge"
    samples: list[str] = field(default_factory=list)


class Metrics:
    """Prometheus families, merged so each one is written once, as one group."""

    def __init__(self) -> None:
        self.families: dict[str, Family] = {}

    def family(self, name: str, help_: str = "", type_: str = "gauge") -> Family:
        fam = self.families.setdefault(name, Family(name, help_, type_))
        if help_ and not fam.help:
            fam.help = help_
        return fam

    def add(self, name: str, value: float | int | str | None, help_: str = "", **kv: object) -> None:
        lbl = labels(**kv)
        self.family(name, help_).samples.append(f"{name}{{{lbl}}} {value}" if lbl else f"{name} {value}")

    def merge_text(self, text: str, **extra: object) -> None:
        """Merge Prometheus text (from odoo-db), adding ``extra`` labels to every sample."""
        current: Family | None = None
        extra_lbl = labels(**extra)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("# HELP ") or line.startswith("# TYPE "):
                parts = line.split(None, 3)
                if len(parts) < 3:
                    continue
                current = self.family(parts[2])
                if parts[1] == "HELP" and not current.help:
                    current.help = parts[3] if len(parts) > 3 else ""
                elif parts[1] == "TYPE":
                    current.type = parts[3] if len(parts) > 3 else "gauge"
                continue
            if line.startswith("#"):
                continue
            m = SAMPLE_RE.match(line)
            if not m:
                continue
            name, lbl, value = m.groups()
            inner = (lbl or "{}")[1:-1]
            merged = ",".join(x for x in (extra_lbl, inner) if x)
            fam = current if current is not None and name.startswith(current.name) else self.family(name)
            fam.samples.append(f"{name}{{{merged}}} {value}")

    def render(self) -> str:
        out = []
        for fam in self.families.values():
            if fam.help:
                out.append(f"# HELP {fam.name} {fam.help}")
            out.append(f"# TYPE {fam.name} {fam.type}")
            out.extend(fam.samples)
        return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# Collectors
# ---------------------------------------------------------------------------


def flow_metrics(m: Metrics, flows: list[Flow]) -> None:
    """Per flow: last run, last success, duration, result, scheduled (also ``list --output-format prometheus``)."""
    for f in flows:
        kv = {"odoo_instance": f.instance.name, "flow": f.name, "type": f.type}
        runs = runlog.runs(f)
        last = next((r for r in runs if r.result is not None), None)
        success = next((r for r in runs if r.result == "ok"), None)
        if last is not None:
            m.add(
                "odoo_ops_flow_last_run_timestamp_seconds", int(last.started.timestamp()), "Start of the last run", **kv
            )
            m.add("odoo_ops_flow_last_duration_seconds", last.duration, "Duration of the last run", **kv)
            m.add("odoo_ops_flow_last_result", int(last.result == "ok"), "Result of the last run: 1 ok, 0 failed", **kv)
        if success is not None:
            m.add(
                "odoo_ops_flow_last_success_timestamp_seconds",
                int(success.started.timestamp()),
                "Start of the last successful run",
                **kv,
            )
        m.add(
            "odoo_ops_flow_running",
            int(any(r.result is None for r in runs[:1]) and runlog.is_running(f)),
            "1 while a run is going on",
            **kv,
        )
        if f.schedule is not None:
            m.add(
                "odoo_ops_flow_scheduled",
                int(systemd.timer_state(f).enabled),
                "Timer installed and enabled",
                **kv,
            )


def _backups(ctx: Context, flow: Flow, c: Collector, m: Metrics) -> None:
    bflow = flow.resolve_ref(c.backup)
    for database in backup_flow.backed_up_databases(bflow):
        dumps = backup_flow.dumps(bflow, database)
        kv = {"odoo_instance": bflow.instance.name, "flow": bflow.name, "database": database}
        m.add("odoo_ops_backup_count", len(dumps), "Number of dumps kept", **kv)
        m.add("odoo_ops_backup_total_size_bytes", sum(p.stat().st_size for p in dumps), "Size of the dumps kept", **kv)
        if dumps:
            st = dumps[0].stat()
            m.add("odoo_ops_backup_newest_timestamp_seconds", int(st.st_mtime), "Time of the newest dump", **kv)
            m.add("odoo_ops_backup_newest_size_bytes", st.st_size, "Size of the newest dump", **kv)


def _databases(ctx: Context, flow: Flow, opts: Options) -> list[str]:
    dbs = pg.owned_databases(ctx, flow.instance.role)
    if opts.only:
        dbs = [d for d in dbs if d in opts.only]
    return dbs


def _odoo_db(ctx: Context, flow: Flow, c: Collector, m: Metrics, opts: Options) -> None:
    dbs: list[str] | None = None
    for command in c.commands:
        args = shlex.split(command)
        base = ["odoo-db", "--output-format", "prometheus", *args[:1]]
        if args[0] == "list":
            m.merge_text(ctx.run([*base, *args[1:]], read_only=True, capture=True), odoo_instance=flow.instance.name)
            continue
        if dbs is None:
            dbs = _databases(ctx, flow, opts)
        for database in dbs:
            out = ctx.run([*base, database, *args[1:]], read_only=True, capture=True)
            m.merge_text(out, odoo_instance=flow.instance.name)


def _queries(ctx: Context, flow: Flow, c: Collector, m: Metrics, opts: Options) -> None:
    qdir = flow.env_dir() / c.path
    files = sorted(qdir.glob("*.sql")) if qdir.is_dir() else []
    ctx.check(f"queries in {qdir}", bool(files), f"{len(files)} files")
    dbs = _databases(ctx, flow, opts)
    env = {"PGOPTIONS": "-c default_transaction_read_only=on -c statement_timeout=60s"}
    for path in files:
        name = "odoo_ops_query_" + re.sub(r"[^a-zA-Z0-9_]", "_", path.stem)
        for database in dbs:
            out = ctx.run(
                ["psql", "-X", "--csv", "-v", "ON_ERROR_STOP=1", "-d", database, "-f", path],
                read_only=True,
                capture=True,
                env=env,
            )
            rows = list(csv.reader(io.StringIO(out)))
            if not rows:
                continue
            header, *data = rows
            for row in data:
                kv = {
                    "odoo_instance": flow.instance.name,
                    "database": database,
                    **dict(zip(header[:-1], row[:-1], strict=False)),
                }
                m.add(name, row[-1], f"Query {path.name}", **kv)


def collect(ctx: Context, flow: Flow, opts: Options) -> tuple[Metrics, list[str]]:
    m = Metrics()
    failed = []
    for c in flow.collect:
        part = Metrics()
        run: Callable[[], None]
        if c.kind == "flows":
            run = lambda part=part: flow_metrics(part, flow.instance.flows)
        elif c.kind == "backups":
            run = lambda part=part, c=c: _backups(ctx, flow, c, part)
        elif c.kind == "odoo-db":
            run = lambda part=part, c=c: _odoo_db(ctx, flow, c, part, opts)
        else:
            run = lambda part=part, c=c: _queries(ctx, flow, c, part, opts)
        ok = True
        try:
            run()
        except FlowError as e:
            ctx.line(f"error: collector {c.kind}: {e}")
            ok = False
            failed.append(c.kind)
        if ok:
            for fam in part.families.values():
                target = m.family(fam.name, fam.help, fam.type)
                target.samples.extend(fam.samples)
        m.add(
            "odoo_ops_metrics_collector_success",
            int(ok),
            "1 when the collector succeeded",
            odoo_instance=flow.instance.name,
            flow=flow.name,
            collector=c.kind,
        )
    return m, failed


def run(ctx: Context, flow: Flow, opts: Options) -> None:
    m, failed = collect(ctx, flow, opts)
    text = m.render()
    if opts.stdout:
        ctx.line(text.rstrip("\n"))
    else:
        assert flow.textfile_dir is not None  # noqa: S101
        ctx.write(flow.textfile_dir / f"odoo_ops_{flow.instance.name}_{flow.name}.prom", text)
    if failed:
        raise FlowError(f"collector(s) failed: {', '.join(failed)}")
