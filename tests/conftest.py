"""Test harness: a fake host.

Every external command odoo-ops runs (odoo-db, psql, rsync, backup-warden,
systemctl, …) is a small fake on PATH that appends its argv to ``calls.log``,
so tests check the exact commands a run takes, without PostgreSQL or systemd.
Behaviour is driven by environment variables:

- ``FAKE_DBS``: databases returned by the "owned by role" query (comma-separated)
- ``FAKE_STATE``: neutralization state returned by check-sensitive-information
- ``FAKE_FAIL``: fail any command whose argv contains this text
- ``FAKE_LINGER``: ``yes`` / ``no``
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from odoo_ops import main as main_mod
from odoo_ops.main import app

FAKE = r"""#!{python}
import json, os, sys
from pathlib import Path
name = Path(sys.argv[0]).name
argv = [name, *sys.argv[1:]]
log = Path(os.environ["FAKE_CALLS"])
with log.open("a") as f:
    f.write(json.dumps(argv) + "\n")
joined = " ".join(argv)
fail = os.environ.get("FAKE_FAIL")
if fail and fail in joined:
    print(f"fake failure: {{joined}}", file=sys.stderr)
    sys.exit(3)
if name == "psql" and "pg_get_userbyid(datdba)" in joined:
    print("\n".join(d for d in os.environ.get("FAKE_DBS", "").split(",") if d))
elif name == "psql" and "pg_database_size" in joined:
    print("398458880")
elif name == "psql" and "--csv" in argv:
    print("category,value\nportal,12\ninternal,3")
elif name == "odoo-db" and "check-sensitive-information" in argv:
    print(json.dumps({{"state": os.environ.get("FAKE_STATE", "neutralized")}}))
elif name == "odoo-db" and "dump" in argv:
    out = Path(argv[argv.index("--file") + 1])
    out.write_bytes(b"PGDMP fake dump")
elif name == "odoo-db" and "prometheus" in argv:
    cmd = argv[3]
    db = argv[4] if len(argv) > 4 else ""
    print(f"# HELP odoo_db_{{cmd}}_total fake\n# TYPE odoo_db_{{cmd}}_total gauge")
    print(f'odoo_db_{{cmd}}_total{{{{db="{{db}}"}}}} 1')
elif name == "odoo-addons-path":
    print(f"{{argv[1]}}/odoo/addons,{{argv[1]}}/addons")
elif name == "loginctl":
    if "--value" in argv:  # not known to systemd < 230 (Ubuntu 16.04)
        print("loginctl: unrecognized option '--value'", file=sys.stderr)
        sys.exit(1)
    print("Linger=" + os.environ.get("FAKE_LINGER", "yes"))
elif name == "systemctl" and "is-enabled" in argv:
    print("disabled")
    sys.exit(1)
elif name == "systemctl" and "show" in argv:
    print("UnitFileState=enabled\nNextElapseUSecRealtime=Fri 2026-12-04 02:00:00 CET")
elif name == "systemctl" and "is-active" in argv:
    print("inactive")
    sys.exit(3)
elif name == "pg_restore":
    print("; Archive created at fake")
else:
    print(f"ok {{name}}")
"""

FAKES = [
    "odoo-db",
    "psql",
    "pg_restore",
    "rsync",
    "backup-warden",
    "vacuumdb",
    "odoo-addons-path",
    "sudo",
    "systemctl",
    "loginctl",
    "systemd-run",
    "journalctl",
]


@dataclass
class Host:
    root: Path
    home: Path
    ops: Path
    calls_file: Path
    runner: CliRunner

    @property
    def config_path(self) -> Path:
        return self.ops / "config.yml"

    def write_config(self, data: dict | str) -> Path:
        text = data if isinstance(data, str) else yaml.safe_dump(data, sort_keys=False)
        self.config_path.write_text(textwrap.dedent(text))
        return self.config_path

    def calls(self) -> list[list[str]]:
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def commands(self) -> list[str]:
        return [shlex.join(c) for c in self.calls()]

    def clear_calls(self) -> None:
        self.calls_file.unlink(missing_ok=True)

    def cli(self, *args: str, env: dict[str, str] | None = None):
        main_mod.state.__init__()  # fresh global state per invocation
        return self.runner.invoke(app, ["--config", str(self.config_path), *args], env=env)


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    home = tmp_path / "home"
    ops = home / "ops"
    (ops / "dumps").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in FAKES:
        p = bindir / name
        p.write_text(FAKE.format(python=sys.executable))
        p.chmod(0o755)
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CALLS", str(calls))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("USER", "odoo")
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("ODOO_OPS_CONFIG", raising=False)
    (tmp_path / "run").mkdir()
    return Host(root=tmp_path, home=home, ops=ops, calls_file=calls, runner=CliRunner())


def staging_host(host: Host, **restore_overrides) -> dict:
    """A multi-tenant staging host: two tenants restored weekly."""
    env = host.ops / "acme18-staging"
    env.mkdir(exist_ok=True)
    for db in ("alpha_staging", "beta_staging"):
        (env / f"neutralize_{db}.sql").write_text("UPDATE ir_mail_server SET active = false;\n")
        (host.ops / "dumps" / f"{db}.pgdump").write_bytes(b"PGDMP")
    inst_home = host.home / "odoo-acme18-staging"
    (inst_home / ".venv/bin").mkdir(parents=True, exist_ok=True)
    cou = inst_home / ".venv/bin/click-odoo-update"
    cou.write_text(FAKE.format(python=sys.executable))
    cou.chmod(0o755)
    restore = {
        "name": "restore-staging",
        "type": "restore",
        "description": "refresh every staging tenant from its production dump",
        "neutralize": "neutralize-staging",
        "maintenance": True,
        "upgrade": {"baseline_addons": str(host.home / "odoo-acme18-production")},
        "targets": [
            {"name": "alpha", "database": "alpha_staging", "dump": "alpha_staging.pgdump"},
            {"name": "beta", "database": "beta_staging", "dump": "beta_staging.pgdump"},
        ],
        "schedule": {"on_calendar": "Fri 02:00", "persistent": False},
        **restore_overrides,
    }
    return {
        "maintenance": {"dir": str(host.root / "run-odoo")},
        "instances": {
            "odoo-acme18-staging": {
                "flows": [
                    {
                        "name": "neutralize-staging",
                        "type": "neutralize",
                        "environment": "acme18-staging",
                        "targets": [
                            {"database": "alpha_staging", "sql": "neutralize_alpha_staging.sql"},
                            {"database": "beta_staging", "sql": "neutralize_beta_staging.sql"},
                        ],
                        "schedule": {"on_calendar": "daily"},
                    },
                    restore,
                ]
            }
        },
    }


def production_host(host: Host) -> dict:
    """A production host: backup, transfer, offsite, metrics, retention."""
    return {
        "instances": {
            "odoo-acme18-production": {
                "flows": [
                    {
                        "name": "backup",
                        "type": "backup-dump",
                        "schedule": {"on_calendar": "hourly", "randomized_delay": "5min"},
                    },
                    {
                        "name": "transfer-staging",
                        "type": "backup-transfer",
                        "mode": "latest",
                        "backup": "backup",
                        "max_age": "2h",
                        "destinations": [
                            {"host": "staging.example", "user": "odoo", "port": 2222, "identity": "~/.ssh/t"},
                            {"host": "hotfix.example", "user": "odoo"},
                        ],
                        "schedule": {"on_calendar": "00:45"},
                    },
                    {
                        "name": "offsite",
                        "type": "backup-transfer",
                        "mode": "offsite",
                        "backup": "backup",
                        "filestore": str(host.home / "odoo-acme18-production/data/filestore"),
                        "destinations": [{"host": "backup.example", "user": "backup-acme", "path": "backups/acme18"}],
                    },
                    {
                        "name": "metrics",
                        "type": "metrics",
                        "textfile_dir": str(host.root / "textfile"),
                        "collect": [
                            "flows",
                            {"backups": "backup"},
                            {"odoo-db": {"commands": ["list", "crons"]}},
                        ],
                    },
                    {
                        "name": "retention",
                        "type": "backup-retention",
                        "backup": "backup",
                        "keep": {"hourly": 24, "daily": 6, "weekly": 4},
                        "delete": True,
                        "schedule": {"on_calendar": "*:30"},
                    },
                ]
            }
        }
    }
