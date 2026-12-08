"""User systemd units: ``odoo-ops-<instance>-<flow>.service`` and ``.timer``.

Every unit odoo-ops writes carries ``X-OdooOps-Config=<config path>`` in its
``[Unit]`` section; ``install`` only ever touches units marked with its own
config, so the units deployed by Ansible are left alone.
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import Config, Flow
from .context import Context, FlowError

MARK = "X-OdooOps-Config"
PATH_ENV = "%h/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "systemd" / "user"


def executable() -> str:
    """Absolute path of the odoo-ops executable, for ExecStart."""
    argv0 = Path(sys.argv[0])
    if argv0.name == "odoo-ops" and argv0.exists():
        return str(argv0.resolve())
    return shutil.which("odoo-ops") or str(argv0.resolve())


def service_unit(flow: Flow, exe: str) -> str:
    return (
        "[Unit]\n"
        f"Description=odoo-ops {flow.ref} ({flow.type})\n"
        f"{MARK}={flow.config.path}\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"Environment=PATH={PATH_ENV}\n"
        f"ExecStart={exe} --config {flow.config.path} start --foreground {flow.ref}\n"
    )


def timer_unit(flow: Flow) -> str:
    assert flow.schedule is not None  # noqa: S101
    s = flow.schedule
    lines = [
        "[Unit]",
        f"Description=odoo-ops {flow.ref} ({flow.type}) timer",
        f"{MARK}={flow.config.path}",
        "",
        "[Timer]",
        f"OnCalendar={s.on_calendar}",
        f"Persistent={'true' if s.persistent else 'false'}",
    ]
    if s.randomized_delay:
        lines.append(f"RandomizedDelaySec={s.randomized_delay}")
    lines += ["", "[Install]", "WantedBy=timers.target"]
    return "\n".join(lines) + "\n"


def wanted_units(config: Config, exe: str) -> dict[str, str]:
    units: dict[str, str] = {}
    for flow in config.all_flows():
        if flow.schedule is None:
            continue
        units[f"{flow.unit}.service"] = service_unit(flow, exe)
        units[f"{flow.unit}.timer"] = timer_unit(flow)
    return units


def marked_units(config: Config) -> dict[str, Path]:
    """Units already written by odoo-ops for this config."""
    d = unit_dir()
    found: dict[str, Path] = {}
    if not d.is_dir():
        return found
    mark = f"{MARK}={config.path}"
    for p in d.glob("odoo-ops-*"):
        if p.suffix in (".service", ".timer") and p.is_file() and mark in p.read_text().splitlines():
            found[p.name] = p
    return found


def systemctl(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603
            ["systemctl", "--user", *args],  # noqa: S607
            check=check,
            capture_output=capture,
            text=True,
        )
    except FileNotFoundError:
        raise FlowError("systemctl not found") from None
    except subprocess.CalledProcessError as e:
        raise FlowError(f"systemctl --user {' '.join(args)} failed: {(e.stderr or '').strip()}") from None


def linger_enabled() -> bool:
    """Whether linger is on for the current user.

    Reads the ``Linger=yes`` line rather than passing ``--value``, which
    loginctl only knows from systemd 230 (Ubuntu 16.04 has 229 and rejects it).
    """
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    try:
        out = subprocess.run(  # noqa: S603
            ["loginctl", "show-user", user, "--property=Linger"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return False
    return "Linger=yes" in out.stdout.split()


def install(ctx: Context, config: Config) -> bool:
    """Write and enable the units of scheduled flows, remove stale ones. Returns True if anything changed."""
    linger = linger_enabled()
    user = os.environ.get("USER", "")
    ctx.check(
        "linger",
        linger,
        "on" if linger else f"off: run `sudo loginctl enable-linger {user}` (timers only fire with it)",
    )
    for flow in config.all_flows():
        if flow.type == "backup-dump" and flow.schedule is not None and flow.directory is not None:
            ctx.mkdir(flow.directory)
    wanted = wanted_units(config, executable())
    existing = marked_units(config)
    written = _write_units(ctx, config, wanted, existing)
    removed = _remove_stale(ctx, wanted, existing)
    if written or removed:
        ctx.note("systemctl", "daemon-reload")
        if not ctx.dry_run:
            systemctl("daemon-reload")
    enabled = _enable_timers(ctx, wanted, written)
    return bool(written or removed or enabled)


def _write_units(ctx: Context, config: Config, wanted: dict[str, str], existing: dict[str, Path]) -> list[str]:
    written = []
    for name, content in wanted.items():
        path = unit_dir() / name
        current = path.read_text() if path.exists() else None
        if current == content:
            continue
        if current is not None and name not in existing:
            raise FlowError(f"{path} exists and was not written by odoo-ops for {config.path}: not touching it")
        ctx.write(path, content, note="changed" if current is not None else "new")
        if ctx.dry_run:
            diff = difflib.unified_diff(
                (current or "").splitlines(keepends=True),
                content.splitlines(keepends=True),
                fromfile=str(path) if current is not None else "/dev/null",
                tofile=str(path),
            )
            for line in "".join(diff).rstrip("\n").splitlines():
                ctx.line("             " + line)
        written.append(name)
    return written


def _remove_stale(ctx: Context, wanted: dict[str, str], existing: dict[str, Path]) -> list[str]:
    stale = sorted((n for n in existing if n not in wanted), key=lambda n: not n.endswith(".timer"))
    for name in stale:
        if name.endswith(".timer"):
            ctx.note("systemctl", f"disable --now {name}")
            if not ctx.dry_run:
                systemctl("disable", "--now", name, check=False)
        ctx.remove(existing[name], note="flow removed or no schedule any more")
    return stale


def _enable_timers(ctx: Context, wanted: dict[str, str], written: list[str]) -> list[str]:
    started = []
    for name in (n for n in wanted if n.endswith(".timer")):
        enabled = timer_enabled(name)
        if name not in written and enabled:
            continue
        ctx.note("systemctl", f"enable {name}, restart {name}")
        if not ctx.dry_run:
            systemctl("enable", name)
            systemctl("restart", name)
        started.append(name)
    return started


def timer_enabled(name: str) -> bool:
    try:
        out = systemctl("is-enabled", name, check=False)
    except FlowError:
        return False
    return out.stdout.strip() == "enabled"


@dataclass
class TimerState:
    installed: bool
    enabled: bool
    next_run: str


NEXT_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})")


def timer_state(flow: Flow) -> TimerState:
    name = f"{flow.unit}.timer"
    if not (unit_dir() / name).exists():
        return TimerState(False, False, "")
    try:
        out = systemctl(
            "show",
            name,
            "--property=UnitFileState,NextElapseUSecRealtime",
            check=False,
        ).stdout
    except FlowError:
        return TimerState(True, False, "")
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    m = NEXT_RE.search(props.get("NextElapseUSecRealtime", ""))
    return TimerState(True, props.get("UnitFileState") == "enabled", m.group(1) if m else "")


def service_installed(flow: Flow) -> bool:
    return (unit_dir() / f"{flow.unit}.service").exists()


def active_units(flow: Flow) -> list[str]:
    """The flow's service and transient run units that are running."""
    try:
        out = systemctl(
            "list-units", "--plain", "--no-legend", "--state=active,activating", f"{flow.unit}*.service", check=False
        ).stdout
    except FlowError:
        return []
    units = []
    for line in out.splitlines():
        name = line.split()[0] if line.split() else ""
        if name == f"{flow.unit}.service" or name.startswith(f"{flow.unit}-run-"):
            units.append(name)
    return units


def unit_active(name: str) -> bool:
    try:
        out = systemctl("is-active", name, check=False).stdout.strip()
    except FlowError:
        return False
    return out in ("active", "activating", "reloading")
