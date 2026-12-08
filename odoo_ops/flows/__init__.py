"""One module per flow type. Each exposes ``databases(flow, opts)`` and ``run(ctx, flow, opts)``."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Options:
    """``start`` options; each flow type reads the ones it accepts."""

    only: list[str] = field(default_factory=list)
    except_: list[str] = field(default_factory=list)
    no_maintenance: bool = False
    to: list[str] = field(default_factory=list)
    stdout: bool = False
    ignore_max_age: bool = False

    def select(self, keys: list[str], what: str) -> list[str]:
        from ..context import FlowError

        unknown = [k for k in [*self.only, *self.except_] if k not in keys]
        if unknown:
            raise FlowError(f"unknown {what}: {', '.join(unknown)} (known: {', '.join(keys) or 'none'})")
        selected = [k for k in keys if not self.only or k in self.only]
        return [k for k in selected if k not in self.except_]

    def as_args(self) -> list[str]:
        args: list[str] = []
        for o in self.only:
            args += ["--only", o]
        for e in self.except_:
            args += ["--except", e]
        for t in self.to:
            args += ["--to", t]
        if self.no_maintenance:
            args.append("--no-maintenance")
        if self.stdout:
            args.append("--stdout")
        if self.ignore_max_age:
            args.append("--ignore-max-age")
        return args

    def is_default(self) -> bool:
        return not self.as_args()
