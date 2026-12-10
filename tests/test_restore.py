import json
import os
import time

import pytest

from odoo_ops import config, runlog

from .conftest import staging_host


def _setup(host, **overrides):
    host.write_config(staging_host(host, **overrides))


def test_dry_run_prints_the_plan_and_does_nothing(host):
    _setup(host)
    result = host.cli("--dry-run", "start", "restore-staging", "--only", "alpha")
    assert result.exit_code == 0, result.output
    out = result.output
    assert "flow odoo-acme18-staging/restore-staging (restore), 1 of 2 targets" in out
    assert "check    flows holding alpha_staging: none" in out
    assert "alpha_staging.pgdump: present" in out
    assert "check    neutralize flow odoo-acme18-staging/neutralize-staging covers alpha_staging: yes" in out
    assert "odoo-db restore" in out
    assert "--role odoo-acme18-staging --force --no-handover --no-input --jobs 4" in out
    assert "# replaces alpha_staging: 380 MB" in out
    assert "odoo-db handover alpha_staging --role odoo-acme18-staging" in out
    assert "beta" not in out
    assert "dry run: nothing was done" in out
    # Only read-only commands ran
    names = {c[0] for c in host.calls()}
    assert names <= {"psql", "odoo-addons-path"}
    assert not any("pg_terminate_backend" in " ".join(c) for c in host.calls())
    assert not (host.root / "run-odoo").exists()
    assert not (host.ops / "logs").exists()


def test_dry_run_fails_on_missing_dump(host):
    _setup(host)
    (host.ops / "dumps" / "beta_staging.pgdump").unlink()
    result = host.cli("--dry-run", "start", "restore-staging", "--only", "beta")
    assert result.exit_code == 1
    assert "beta_staging.pgdump: missing" in result.output
    assert "a check failed" in result.output


def test_dry_run_json(host):
    _setup(host)
    result = host.cli("--dry-run", "--output-format", "json", "start", "restore-staging", "--only", "beta")
    assert result.exit_code == 0, result.output
    plan = json.loads(result.output)
    assert plan["ok"] is True
    kinds = [a["kind"] for a in plan["actions"]]
    assert kinds[0] == "check"
    assert "touch" in kinds
    assert "remove" in kinds


def _seq(host):
    out = []
    for c in host.calls():
        if c[0] == "odoo-db":
            out.append(f"odoo-db {c[1] if c[1] != '--output-format' else c[3]}")
        elif c[0] == "psql":
            joined = " ".join(c)
            if "pg_terminate_backend" in joined:
                out.append("terminate")
            elif "-1" in c:
                out.append("neutralize-sql")
        elif c[0] == "click-odoo-update":
            out.append("hashes" if "--only-compute-hashes" in c else "update")
        elif c[0] in ("sudo", "vacuumdb"):
            out.append(c[0])
    return out


def test_restore_runs_every_step_in_order(host):
    _setup(host)
    result = host.cli("start", "--foreground", "restore-staging", "--only", "alpha")
    assert result.exit_code == 0, result.output
    assert _seq(host) == [
        "sudo",  # maintenance on: reload
        "terminate",
        "odoo-db restore",
        "neutralize-sql",
        "odoo-db check-sensitive-information",
        "hashes",  # baseline code
        "update",
        "neutralize-sql",
        "odoo-db check-sensitive-information",
        "hashes",  # our code
        "vacuumdb",
        "odoo-db handover",
        "sudo",  # maintenance off: reload
    ]
    hashes = [c for c in host.calls() if c[0] == "click-odoo-update"]
    assert "odoo-acme18-production" in " ".join(hashes[0])
    assert "--ignore-core-addons" in hashes[1]
    assert not (host.root / "run-odoo" / "alpha.maintenance").exists()
    cfg = config.load(host.config_path)
    runs = runlog.runs(cfg.flow("restore-staging"))
    assert len(runs) == 1
    assert runs[0].result == "ok"
    text = runs[0].path.read_text()
    assert "options: --only alpha" in text
    assert runs[0].path.parent == host.ops / "logs" / "odoo-acme18-staging" / "restore-staging"


def test_partial_neutralization_stops_before_handover_and_goes_on(host, monkeypatch):
    _setup(host)
    monkeypatch.setenv("FAKE_STATE", "partial")
    result = host.cli("start", "--foreground", "restore-staging")
    assert result.exit_code == 1
    assert "alpha_staging is partial after neutralization" in result.output
    assert "restore failed for alpha, beta" in result.output
    seq = _seq(host)
    assert "odoo-db handover" not in seq
    assert seq.count("odoo-db restore") == 2  # the second target still ran
    assert seq.count("sudo") == 4  # maintenance on and off for both
    assert not list((host.root / "run-odoo").glob("*.maintenance"))


def test_accept_partial_is_per_target(host, monkeypatch):
    data = staging_host(host)
    data["instances"]["odoo-acme18-staging"]["flows"][0]["targets"][0]["accept_partial"] = True
    host.write_config(data)
    monkeypatch.setenv("FAKE_STATE", "partial")
    result = host.cli("start", "--foreground", "neutralize-staging")
    assert result.exit_code == 1
    assert "alpha_staging is partial" in result.output  # noted, not an error
    assert "error: [alpha_staging]" not in result.output
    assert "neutralize failed for beta_staging" in result.output

    monkeypatch.setenv("FAKE_STATE", "not_neutralized")
    result = host.cli("start", "--foreground", "neutralize-staging", "--only", "alpha_staging")
    assert result.exit_code == 1
    assert "alpha_staging is not neutralized" in result.output


def test_accept_partial_must_be_a_boolean(host):
    data = staging_host(host)
    data["instances"]["odoo-acme18-staging"]["flows"][0]["targets"][0]["accept_partial"] = "yes"
    host.write_config(data)
    with pytest.raises(config.ConfigError, match="accept_partial"):
        config.load(host.config_path)


def test_failed_restore_turns_maintenance_off(host, monkeypatch):
    _setup(host)
    monkeypatch.setenv("FAKE_FAIL", "odoo-db restore")
    result = host.cli("start", "--foreground", "restore-staging", "--only", "beta")
    assert result.exit_code == 1
    assert "remove" in result.output
    assert not (host.root / "run-odoo" / "beta.maintenance").exists()


def test_neutralize_none_skips_neutralization(host):
    _setup(host, neutralize="none", upgrade=False, maintenance=False)
    result = host.cli("start", "--foreground", "restore-staging", "--only", "beta")
    assert result.exit_code == 0, result.output
    assert _seq(host) == ["terminate", "odoo-db restore", "vacuumdb", "odoo-db handover"]


def test_no_maintenance_option(host):
    _setup(host, upgrade=False)
    result = host.cli("start", "--foreground", "restore-staging", "--only", "beta", "--no-maintenance")
    assert result.exit_code == 0, result.output
    assert "sudo" not in _seq(host)


def _age_dump(host, db, seconds):
    p = host.ops / "dumps" / f"{db}.pgdump"
    t = time.time() - seconds
    os.utime(p, (t, t))


def test_stale_dump_fails_its_target_before_maintenance(host):
    _setup(host, max_age="6h", upgrade=False)
    _age_dump(host, "beta_staging", 2 * 86400)
    result = host.cli("start", "--foreground", "restore-staging")
    assert result.exit_code == 1
    assert "beta_staging.pgdump: present" in result.output
    assert "older than max_age 6h00" in result.output
    assert "restore failed for beta" in result.output
    # alpha is restored; beta is not touched, not even put in maintenance
    restored = [c[c.index("--db") + 1] for c in host.calls() if c[:2] == ["odoo-db", "restore"]]
    assert restored == ["alpha_staging"]
    assert "beta.maintenance" not in result.output


def test_fresh_dump_passes_max_age(host):
    _setup(host, max_age="6h", upgrade=False)
    result = host.cli("--dry-run", "start", "restore-staging", "--only", "alpha")
    assert result.exit_code == 0, result.output
    assert "min old" in result.output
    assert "older than max_age" not in result.output


def test_ignore_max_age_restores_a_stale_dump(host):
    _setup(host, max_age="6h", upgrade=False)
    _age_dump(host, "beta_staging", 2 * 86400)
    result = host.cli("start", "--foreground", "restore-staging", "--only", "beta", "--ignore-max-age")
    assert result.exit_code == 0, result.output
    assert "older than max_age 6h00 (--ignore-max-age)" in result.output
    assert any(c[:2] == ["odoo-db", "restore"] for c in host.calls())


def test_restore_without_max_age_takes_any_dump(host):
    _setup(host, upgrade=False)
    _age_dump(host, "beta_staging", 30 * 86400)
    result = host.cli("start", "--foreground", "restore-staging", "--only", "beta")
    assert result.exit_code == 0, result.output


def test_restore_max_age_must_be_a_duration(host):
    _setup(host, max_age="soon")
    with pytest.raises(config.ConfigError, match="max_age: invalid duration"):
        config.load(host.config_path)


def test_ignore_max_age_is_not_an_option_of_neutralize(host):
    _setup(host)
    result = host.cli("start", "neutralize-staging", "--ignore-max-age")
    assert result.exit_code == 1
    assert "--ignore-max-age: not an option of a neutralize flow" in result.output


def test_unknown_target(host):
    _setup(host)
    result = host.cli("start", "--foreground", "restore-staging", "--only", "nobody")
    assert result.exit_code == 1
    assert "unknown target: nobody" in result.output


def test_option_of_another_flow_type(host):
    _setup(host)
    result = host.cli("start", "--foreground", "restore-staging", "--to", "x")
    assert result.exit_code == 1
    assert "--to: not an option of a restore flow" in result.output


def test_neutralize_flow_on_its_own(host):
    _setup(host)
    result = host.cli("start", "--foreground", "neutralize-staging", "--except", "beta_staging")
    assert result.exit_code == 0, result.output
    sql = [c for c in host.calls() if c[0] == "psql"]
    assert len(sql) == 1
    assert sql[0][:7] == ["psql", "-X", "-1", "-v", "ON_ERROR_STOP=1", "-d", "alpha_staging"]


def test_database_held_by_another_run(host):
    _setup(host)
    cfg = config.load(host.config_path)
    with runlog.Locks(cfg, "odoo-acme18-staging/other") as locks:
        locks.take("db", "beta_staging")
        dry = host.cli("--dry-run", "start", "neutralize-staging")
        assert dry.exit_code == 1
        assert "flows holding beta_staging: odoo-acme18-staging/other" in dry.output
        real = host.cli("start", "--foreground", "neutralize-staging")
        assert real.exit_code == 1
        assert "database beta_staging is held by odoo-acme18-staging/other" in real.output
    assert not any(c[0] == "psql" and "-1" in c for c in host.calls())


def test_flow_already_running(host):
    _setup(host)
    cfg = config.load(host.config_path)
    flow = cfg.flow("neutralize-staging")
    with runlog.Locks(cfg, flow.ref) as locks:
        locks.take("flow", flow.ref)
        result = host.cli("start", "--foreground", "neutralize-staging")
        assert result.exit_code == 1
        assert "already running" in result.output
        assert runlog.is_running(flow)
    assert not runlog.is_running(flow)


def test_restore_and_neutralize_with_date_template(host):
    from datetime import date

    today = date.today().strftime("%Y%m%d")
    expected_db = f"alpha_staging_{today}"
    data = staging_host(host)
    flows = data["instances"]["odoo-acme18-staging"]["flows"]
    flows[0]["targets"][0]["database"] = "alpha_staging_{date}"
    flows[1]["targets"][0]["database"] = "alpha_staging_{date}"
    host.write_config(data)

    dry = host.cli("--dry-run", "start", "restore-staging", "--only", "alpha")
    assert dry.exit_code == 0, dry.output
    assert f"database {expected_db}" in dry.output
    assert f"--db {expected_db}" in dry.output
    assert f"odoo-db handover {expected_db}" in dry.output

    real = host.cli("start", "--foreground", "restore-staging", "--only", "alpha")
    assert real.exit_code == 0, real.output
    restore_calls = [c for c in host.calls() if c[0] == "odoo-db" and c[1] == "restore"]
    assert restore_calls and "--db" in restore_calls[0]
    assert restore_calls[0][restore_calls[0].index("--db") + 1] == expected_db
    sql_calls = [c for c in host.calls() if c[0] == "psql" and "-1" in c]
    assert sql_calls and expected_db in sql_calls[0]
    handover_calls = [c for c in host.calls() if c[0] == "odoo-db" and c[1] == "handover"]
    assert handover_calls and handover_calls[0][2] == expected_db

    neut = host.cli("start", "--foreground", "neutralize-staging", "--only", expected_db)
    assert neut.exit_code == 0, neut.output


def test_restore_with_pg_connection_env(host):
    data = staging_host(host)
    data["instances"]["odoo-acme18-staging"]["flows"][1]["pg"] = {"host": "10.20.14.117", "user": "openerp"}
    host.write_config(data)
    dry = host.cli("--dry-run", "start", "restore-staging", "--only", "alpha")
    assert dry.exit_code == 0, dry.output
    assert "env      PGHOST=10.20.14.117 PGUSER=openerp" in dry.output


def test_restore_with_emoi_upgrade(host):
    data = staging_host(host)
    flow = data["instances"]["odoo-acme18-staging"]["flows"][1]
    flow["upgrade"] = True
    flow["upgrade_type"] = "emoi"
    host.write_config(data)
    dry = host.cli("--dry-run", "start", "restore-staging", "--only", "alpha")
    assert dry.exit_code == 0, dry.output
    home = host.home / "odoo-acme18-staging"
    assert f"emoi --work-dir {home} upgrade -d alpha_staging -s" in dry.output
    assert "click-odoo-update" not in dry.output
