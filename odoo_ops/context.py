"""Run context: every action a flow takes goes through it.

One code path serves both a real run and ``--dry-run``: an action is printed
as ``<kind> <detail>``, then taken only for real. ``check`` actions only read,
so they run in a dry run too, and a failed check fails the dry run.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO


class FlowError(Exception):
    """A step failed: the flow (or the current target) stops."""


def fmt_cmd(cmd: Sequence[str | os.PathLike[str]]) -> str:
    return shlex.join(str(c) for c in cmd)


def human_age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}min"
    if seconds < 86400:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}"
    return f"{seconds // 86400}d{(seconds % 86400) // 3600}h"


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


@dataclass
class Action:
    kind: str
    detail: str
    depth: int = 0
    ok: bool | None = None
    note: str = ""

    def as_dict(self) -> dict[str, object]:
        d: dict[str, object] = {"kind": self.kind, "detail": self.detail, "depth": self.depth}
        if self.ok is not None:
            d["ok"] = self.ok
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class Context:
    dry_run: bool = False
    echo: bool = True  # print lines to stdout
    log: IO[str] | None = None  # run log file
    actions: list[Action] = field(default_factory=list)
    depth: int = 0
    env: dict[str, str] | None = None
    printer: Callable[[str], None] | None = None

    # -- output -------------------------------------------------------------

    def line(self, text: str) -> None:
        if self.echo:
            (self.printer or _stdout)(text)
        if self.log is not None:
            self.log.write(text + "\n")
            self.log.flush()

    def _emit(self, action: Action) -> None:
        self.actions.append(action)
        pad = "  " * (self.depth + 1)
        text = f"{pad}{action.kind:<8} {action.detail}"
        if action.note:
            text += f"\n{pad}{'':<8}   # {action.note}"
        self.line(text)

    def header(self, text: str) -> None:
        self.line(("  " * self.depth) + text)

    @contextmanager
    def nested(self) -> Generator[None]:
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1

    # -- actions ------------------------------------------------------------

    def check(self, label: str, ok: bool, detail: str = "") -> None:
        """Report a check that was already evaluated; a failed one raises."""
        text = f"{label}: {detail}" if detail else label
        self._emit(Action("check", text, self.depth, ok=ok))
        if not ok:
            raise FlowError(f"check failed: {text}")

    def note(self, kind: str, detail: str, note: str = "") -> None:
        """An action taken by odoo-ops itself (touch, remove, write, flow…)."""
        self._emit(Action(kind, detail, self.depth, note=note))

    def run(
        self,
        cmd: Sequence[str | os.PathLike[str]],
        *,
        note: str = "",
        read_only: bool = False,
        capture: bool = False,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
        kind: str = "run",
    ) -> str:
        """Run a command, streaming its output to the run log.

        In a dry run only ``read_only`` commands run. Returns stdout when
        ``capture`` is set (stdout then is not echoed), else "".
        """
        self._emit(Action(kind, fmt_cmd(cmd), self.depth, note=note))
        if self.dry_run and not read_only:
            return ""
        full_env = {**os.environ, **(self.env or {}), **(env or {})}
        try:
            if capture:
                proc = subprocess.run(  # noqa: S603
                    [str(c) for c in cmd],
                    env=full_env,
                    input=input_text,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.stderr and not self.dry_run:
                    self._passthrough(proc.stderr)
                if proc.returncode != 0:
                    if proc.stderr and self.dry_run:
                        self._passthrough(proc.stderr)
                    raise FlowError(f"{fmt_cmd(cmd)} exited with code {proc.returncode}")
                return proc.stdout
            with subprocess.Popen(  # noqa: S603
                [str(c) for c in cmd],
                env=full_env,
                stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            ) as proc:
                if input_text is not None and proc.stdin is not None:
                    proc.stdin.write(input_text)
                    proc.stdin.close()
                assert proc.stdout is not None  # noqa: S101
                for out in proc.stdout:
                    self._passthrough(out)
                rc = proc.wait()
        except FileNotFoundError:
            raise FlowError(f"command not found: {cmd[0]}") from None
        if rc != 0:
            raise FlowError(f"{fmt_cmd(cmd)} exited with code {rc}")
        return ""

    def _passthrough(self, text: str) -> None:
        pad = "  " * (self.depth + 1) + " " * 9 + "| "
        for out in text.rstrip("\n").splitlines():
            self.line(pad + out)

    def touch(self, path: Path) -> None:
        self.note("touch", str(path))
        if not self.dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

    def remove(self, path: Path, note: str = "") -> None:
        self.note("remove", str(path), note)
        if not self.dry_run:
            path.unlink(missing_ok=True)

    def rename(self, src: Path, dst: Path) -> None:
        self.note("rename", f"{src} -> {dst.name}")
        if not self.dry_run:
            src.rename(dst)

    def mkdir(self, path: Path) -> None:
        if path.is_dir():
            return
        self.note("mkdir", str(path))
        if not self.dry_run:
            path.mkdir(parents=True, exist_ok=True)

    def write(self, path: Path, content: str, note: str = "") -> None:
        """Write a file atomically (temporary file + rename)."""
        self.note("write", str(path), note)
        if not self.dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.tmp")
            tmp.write_text(content)
            tmp.replace(path)


def _stdout(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
