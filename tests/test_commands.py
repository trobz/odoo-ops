import json
import os
import time
from datetime import datetime, timedelta

from odoo_ops import config, runlog

from .conftest import production_host, staging_host


def unit_dir(host):
    return host.home / ".config/systemd/user"


def test_install_writes_marked_units_and_is_idempotent(host):
    host.write_config(staging_host(host))
    result = host.cli("install")
    assert result.exit_code == 0, result.output
    assert result.output.strip().endswith("changed")
    service = unit_dir(host) / "odoo-ops-odoo-acme18-staging-restore-staging.service"
    timer = unit_dir(host) / "odoo-ops-odoo-acme18-staging-restore-staging.timer"
    text = service.read_text()
    assert f"X-OdooOps-Config={host.config_path}" in text
    assert "Type=oneshot" in text
    assert "start --foreground odoo-acme18-staging/restore-staging" in text
    ttext = timer.read_text()
    assert "OnCalendar=Fri 02:00" in ttext
    assert "Persistent=false" in ttext
    assert any(c[:3] == ["systemctl", "--user", "daemon-reload"] for c in host.calls())

    host.clear_calls()
    # Timers report "disabled" in the fake, so only enabling is repeated; no write, no reload.
    again = host.cli("install")
    assert again.exit_code == 0
    assert "write" not in again.output
    assert not any("daemon-reload" in c for c in host.calls())


def test_install_removes_units_of_flows_that_lost_their_schedule(host):
    data = staging_host(host)
    host.write_config(data)
    assert host.cli("install").exit_code == 0
    del data["instances"]["odoo-acme18-staging"]["flows"][1]["schedule"]
    host.write_config(data)
    result = host.cli("install")
    assert result.exit_code == 0, result.output
    assert not (unit_dir(host) / "odoo-ops-odoo-acme18-staging-restore-staging.timer").exists()
    assert not (unit_dir(host) / "odoo-ops-odoo-acme18-staging-restore-staging.service").exists()
    assert (unit_dir(host) / "odoo-ops-odoo-acme18-staging-neutralize-staging.timer").exists()


def test_install_never_touches_foreign_units(host):
    host.write_config(staging_host(host))
    unit_dir(host).mkdir(parents=True)
    foreign = unit_dir(host) / "odoo-ops-odoo-acme18-staging-restore-staging.timer"
    foreign.write_text("[Timer]\nOnCalendar=daily\n")
    other = unit_dir(host) / "backup-odoo-acme18-staging.timer"
    other.write_text("[Timer]\n")
    result = host.cli("install")
    assert result.exit_code == 1
    assert "was not written by odoo-ops" in result.output
    assert foreign.read_text() == "[Timer]\nOnCalendar=daily\n"
    assert other.exists()


def test_install_dry_run_writes_nothing(host):
    host.write_config(staging_host(host))
    result = host.cli("--dry-run", "install")
    assert result.exit_code == 0, result.output
    assert "+OnCalendar=Fri 02:00" in result.output
    assert not unit_dir(host).exists()
    assert not any(c[0] == "systemctl" and "daemon-reload" in c for c in host.calls())


def test_install_requires_linger(host, monkeypatch):
    host.write_config(staging_host(host))
    monkeypatch.setenv("FAKE_LINGER", "no")
    result = host.cli("install")
    assert result.exit_code == 1
    assert "sudo loginctl enable-linger odoo" in result.output


def test_list_text_json_prometheus(host):
    host.write_config(staging_host(host))
    assert host.cli("start", "--foreground", "neutralize-staging").exit_code == 0
    text = host.cli("list")
    assert text.exit_code == 0, text.output
    lines = text.output.splitlines()
    assert lines[0].split() == [
        "INSTANCE",
        "NAME",
        "TYPE",
        "TARGETS",
        "SCHEDULE",
        "LAST",
        "RUN",
        "RESULT",
        "NEXT",
        "RUN",
    ]
    assert "neutralize-staging" in lines[1]
    assert " ok " in lines[1]
    assert "not installed" in lines[2]

    rows = json.loads(host.cli("--output-format", "json", "ls").output)
    assert rows[0]["result"] == "ok"
    assert rows[1]["next_run"] == "not installed"

    prom = host.cli("--output-format", "prometheus", "list").output
    assert 'odoo_ops_flow_last_result{odoo_instance="odoo-acme18-staging",flow="neutralize-staging"' in prom
    assert "odoo_ops_flow_scheduled" in prom


def test_status_and_logs(host):
    host.write_config(staging_host(host))
    assert host.cli("start", "--foreground", "neutralize-staging").exit_code == 0
    status = host.cli("status", "neutralize-staging")
    assert status.exit_code == 0, status.output
    assert "timer not installed" in status.output
    assert "ok" in status.output
    logs = host.cli("logs", "neutralize-staging")
    assert logs.exit_code == 0
    assert logs.output.splitlines()[-1].startswith("result: ok")
    assert "1 " in host.cli("logs", "neutralize-staging", "--list").output
    assert host.cli("logs", "neutralize-staging", "--run", "2").exit_code == 1


def test_log_retention(host):
    data = staging_host(host)
    data["log_retention"] = "30d"
    host.write_config(data)
    cfg = config.load(host.config_path)
    flow = cfg.flow("neutralize-staging")
    d = runlog.flow_log_dir(flow)
    d.mkdir(parents=True)
    old = d / f"{(datetime.now() - timedelta(days=40)).strftime(runlog.STAMP)}.log"
    old.write_text("result: ok duration: 1.0s\n")
    recent = d / f"{(datetime.now() - timedelta(days=10)).strftime(runlog.STAMP)}.log"
    recent.write_text("result: ok duration: 1.0s\n")
    assert host.cli("start", "--foreground", "neutralize-staging").exit_code == 0
    assert not old.exists()
    assert recent.exists()
    assert len(list(d.glob("*.log"))) == 2


def test_metrics_stdout_and_file(host, monkeypatch):
    host.write_config(production_host(host))
    monkeypatch.setenv("FAKE_DBS", "alpha_production")
    backup_dir = host.home / "odoo-acme18-production/backup/alpha_production"
    backup_dir.mkdir(parents=True)
    dump = backup_dir / "alpha_production_2026-12-03-13-00-00.pgdump"
    dump.write_bytes(b"PGDMP1234")
    os.utime(dump, (time.time(), 1_700_000_000))
    assert host.cli("start", "--foreground", "backup", "--only", "alpha_production").exit_code == 0

    out = host.cli("start", "--foreground", "metrics", "--stdout")
    assert out.exit_code == 0, out.output
    assert (
        'odoo_ops_flow_last_result{odoo_instance="odoo-acme18-production",flow="backup",type="backup-dump"} 1'
        in out.output
    )
    assert (
        'odoo_ops_backup_count{odoo_instance="odoo-acme18-production",flow="backup",database="alpha_production"} 2'
        in out.output
    )
    assert 'odoo_db_crons_total{odoo_instance="odoo-acme18-production",db="alpha_production"} 1' in out.output
    assert 'collector="odoo-db"} 1' in out.output
    # each family is written once
    assert out.output.count("# TYPE odoo_ops_backup_count gauge") == 1

    monkeypatch.setenv("FAKE_FAIL", "crons")
    result = host.cli("start", "--foreground", "metrics")
    assert result.exit_code == 1
    prom = (host.root / "textfile" / "odoo_ops_odoo-acme18-production_metrics.prom").read_text()
    assert 'collector="odoo-db"} 0' in prom
    assert "odoo_db_list_total" not in prom  # a failed collector writes no series
    assert "odoo_ops_backup_count" in prom


def test_start_dry_run_never_goes_through_systemd(host):
    host.write_config(staging_host(host))
    result = host.cli("--dry-run", "start", "neutralize-staging")
    assert result.exit_code == 0, result.output
    assert not any(c[0] in ("systemctl", "systemd-run") for c in host.calls())


def test_start_uses_a_transient_unit_when_not_installed(host):
    host.write_config(staging_host(host))
    result = host.cli("start", "neutralize-staging", "--only", "beta_staging")
    # The fake systemd-run runs nothing: start reports that no run log appeared.
    assert result.exit_code == 1
    run = next(c for c in host.calls() if c[0] == "systemd-run")
    assert "--user" in run
    assert any(a.startswith("--unit=odoo-ops-odoo-acme18-staging-neutralize-staging-run-") for a in run)
    assert run[-5:] == ["start", "--foreground", "odoo-acme18-staging/neutralize-staging", "--only", "beta_staging"]


def test_config_error_exit_code(host):
    host.write_config("instances: {x: {flows: [{name: a, type: nope}]}}\n")
    result = host.cli("list")
    assert result.exit_code == 2
    assert "`type` must be one of" in result.output
