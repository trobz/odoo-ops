"""Run logs in ``~/ops/logs/<instance>/<flow>/<YYYY-MM-DD-HH-MM-SS>.log``, and locks.

A run log is the record of a run: its first line says the run started, its
last line (``result: ok|failed``) how it ended. ``list``, ``status`` and the
``flows`` metrics collector read them; a log without a result line whose flow
lock is held is a run still going on.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

from .config import Config, Flow

STAMP = "%Y-%m-%d-%H-%M-%S"
RESULT_RE = re.compile(r"^result: (ok|failed) duration: ([0-9.]+)s")


def flow_log_dir(flow: Flow) -> Path:
    return flow.config.logs_dir / flow.instance.name / flow.name


@dataclass
class Run:
    path: Path
    started: datetime
    result: str | None  # ok | failed | None (running or interrupted)
    duration: float | None

    @property
    def finished(self) -> float | None:
        if self.duration is None:
            return None
        return self.started.timestamp() + self.duration


def _last_line(path: Path) -> str:
    with path.open("rb") as f:
        try:
            f.seek(-4096, os.SEEK_END)
        except OSError:
            f.seek(0)
        lines = f.read().decode(errors="replace").splitlines()
    return lines[-1] if lines else ""


def runs(flow: Flow) -> list[Run]:
    """Runs of a flow, newest first."""
    out = []
    d = flow_log_dir(flow)
    if not d.is_dir():
        return []
    for p in d.glob("*.log"):
        try:
            started = datetime.strptime(p.stem, STAMP)
        except ValueError:
            continue
        m = RESULT_RE.match(_last_line(p))
        out.append(Run(p, started, m.group(1) if m else None, float(m.group(2)) if m else None))
    out.sort(key=lambda r: r.started, reverse=True)
    return out


def last_success(flow: Flow) -> Run | None:
    return next((r for r in runs(flow) if r.result == "ok"), None)


def new_log(flow: Flow) -> tuple[Path, IO[str]]:
    d = flow_log_dir(flow)
    d.mkdir(parents=True, exist_ok=True)
    while True:
        path = d / f"{datetime.now().strftime(STAMP)}.log"
        try:
            return path, path.open("x")
        except FileExistsError:
            time.sleep(1)


def prune(flow: Flow, keep: Path | None = None) -> list[Path]:
    """Delete run logs older than ``log_retention``; never the current one."""
    limit = time.time() - flow.config.log_retention
    removed = []
    for r in runs(flow):
        if r.path != keep and r.started.timestamp() < limit:
            r.path.unlink(missing_ok=True)
            removed.append(r.path)
    return removed


# ---------------------------------------------------------------------------
# Locks: one per running flow, one per database a running flow holds.
# ---------------------------------------------------------------------------


def lock_dir(config: Config) -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) / "odoo-ops" if runtime else config.base_dir / ".locks"
    base.mkdir(parents=True, exist_ok=True)
    return base


class Locked(Exception):
    def __init__(self, what: str, holder: str):
        super().__init__(f"{what} is held by {holder or 'another run'}")
        self.what = what
        self.holder = holder


def _lock_path(config: Config, kind: str, name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    return lock_dir(config) / f"{kind}-{safe}.lock"


def holder(config: Config, kind: str, name: str) -> str | None:
    """Who holds a lock right now, or None. Only reads: takes and releases it."""
    path = _lock_path(config, kind, name)
    if not path.exists():
        return None
    with path.open("a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            return f.read().strip() or "another run"
        fcntl.flock(f, fcntl.LOCK_UN)
        return None


class Locks:
    """Locks held for the duration of a run."""

    def __init__(self, config: Config, owner: str):
        self.config = config
        self.owner = owner
        self._files: list[IO[str]] = []

    def take(self, kind: str, name: str) -> None:
        path = _lock_path(self.config, kind, name)
        f = path.open("a+")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            who = f.read().strip()
            f.close()
            raise Locked(f"{kind} {name}", who) from None
        f.seek(0)
        f.truncate()
        f.write(f"{self.owner} (pid {os.getpid()})")
        f.flush()
        self._files.append(f)

    def release(self) -> None:
        for f in self._files:
            with contextlib.suppress(OSError):
                fcntl.flock(f, fcntl.LOCK_UN)
            f.close()
        self._files.clear()

    def __enter__(self) -> Locks:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def is_running(flow: Flow) -> bool:
    return holder(flow.config, "flow", flow.ref) is not None


def iter_lines(path: Path, follow: bool, stop: Callable[[], bool] | None = None) -> Iterator[str]:
    """Yield the lines of a log; with ``follow``, wait for new ones until the result line."""
    with path.open() as f:
        while True:
            line = f.readline()
            if line:
                yield line.rstrip("\n")
                if follow and RESULT_RE.match(line):
                    return
                continue
            if not follow or (stop is not None and stop()):
                return
            time.sleep(0.3)
