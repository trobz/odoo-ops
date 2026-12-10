import os
import re
import time
from fnmatch import fnmatch

import pytest

from odoo_ops import config
from odoo_ops.flows import retention, transfer

from .conftest import production_host


def _setup(host, monkeypatch, dbs="alpha_production,beta_production"):
    host.write_config(production_host(host))
    monkeypatch.setenv("FAKE_DBS", dbs)
    return host.home / "odoo-acme18-production" / "backup"


def test_backup_dumps_through_part_files(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch)
    result = host.cli("start", "--foreground", "backup")
    assert result.exit_code == 0, result.output
    for db in ("alpha_production", "beta_production"):
        files = list((backup_dir / db).iterdir())
        assert len(files) == 1
        assert files[0].name.startswith(f"{db}_")
        assert files[0].suffix == ".pgdump"
    dumps = [c for c in host.calls() if c[:2] == ["odoo-db", "dump"]]
    assert [c[2] for c in dumps] == ["alpha_production", "beta_production"]
    assert all(c[4].endswith(".pgdump.part") for c in dumps)
    # retention is a flow of its own
    assert not any(c[0] == "backup-warden" for c in host.calls())


def test_backup_failure_removes_part(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch)
    monkeypatch.setenv("FAKE_FAIL", "dump beta_production")
    result = host.cli("start", "--foreground", "backup")
    assert result.exit_code == 1
    assert "dump failed for beta_production" in result.output
    assert not list((backup_dir / "beta_production").glob("*"))
    assert len(list((backup_dir / "alpha_production").glob("*.pgdump"))) == 1


def test_retention_runs_backup_warden_on_the_backup_directory(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch)
    backup_dir.mkdir(parents=True)
    result = host.cli("start", "--foreground", "retention")
    assert result.exit_code == 0, result.output
    warden = [c for c in host.calls() if c[0] == "backup-warden"]
    assert len(warden) == 1
    assert "--delete" in warden[0]
    assert "--no-update-check" not in warden[0]  # refused by backup-warden next to --config
    assert "keep hourly 24, daily 6, weekly 4" in result.output
    assert not any(c[:2] == ["odoo-db", "dump"] for c in host.calls())


def test_retention_dry_run_shows_what_would_be_deleted(host, monkeypatch):
    _setup(host, monkeypatch).mkdir(parents=True)
    result = host.cli("--dry-run", "start", "retention")
    assert result.exit_code == 0, result.output
    warden = [c for c in host.calls() if c[0] == "backup-warden"]
    assert len(warden) == 1
    assert "--print-deleted" in warden[0]
    assert "--delete" not in warden[0]


def test_retention_without_delete_only_reports(host, monkeypatch):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"][-1]["delete"] = False
    host.write_config(data)
    (host.home / "odoo-acme18-production" / "backup").mkdir(parents=True)
    result = host.cli("start", "--foreground", "retention")
    assert result.exit_code == 0, result.output
    warden = [c for c in host.calls() if c[0] == "backup-warden"]
    assert "--delete" not in warden[0]
    assert "report only" in result.output


def test_retention_missing_directory_fails(host, monkeypatch):
    _setup(host, monkeypatch)
    result = host.cli("start", "--foreground", "retention")
    assert result.exit_code == 1
    assert "missing" in result.output
    assert not any(c[0] == "backup-warden" for c in host.calls())


def test_warden_ini_writes_every_count_and_excludes_part_files(host):
    host.write_config(production_host(host))
    cfg = config.load(host.config_path)
    ini = retention.warden_ini(cfg.flow("retention"))
    d = host.home / "odoo-acme18-production" / "backup"
    assert f"[{d}/*/]" in ini  # one rotation per database directory
    # periods the config left out are 0, never backup-warden's own defaults
    for line in ("minutely = 0", "hourly = 24", "daily = 6", "weekly = 4", "monthly = 0", "yearly = 0"):
        assert line in ini
    # backup-warden reads option keys by attribute name: `exclude-list` is ignored
    assert "exclude_list = *.part" in ini
    assert f"timestamp_pattern = {retention.TIMESTAMP_PATTERN}" in ini


def test_warden_section_walks_into_database_directories(host):
    """backup-warden applies a section to paths matching ``<section>*``.

    A database directory must not match (or a dated name like
    ``x_20260616`` is taken as one backup), the dumps inside it must.
    """
    host.write_config(production_host(host))
    ini = retention.warden_ini(config.load(host.config_path).flow("retention"))
    d = host.home / "odoo-acme18-production" / "backup"
    section = next(line[1:-1] for line in ini.splitlines() if line.startswith("[") and line != "[main]")
    db_dir = d / "onesky_production_20260616"
    assert not fnmatch(str(db_dir), f"{section}*")
    assert fnmatch(str(db_dir / "onesky_production_20260616_2026-12-09-10-05-38.pgdump"), f"{section}*")


@pytest.mark.parametrize(
    ("name", "stamp"),
    [
        ("onesky_production_20260616_2026-12-09-10-05-38.pgdump", (2026, 12, 9, 10, 5, 38)),
        ("tfa_2026-12-08-16-00-05.pgdump", (2026, 12, 8, 16, 0, 5)),
        ("tfa_2026-12-08-16-00-05.pgdump.part", (2026, 12, 8, 16, 0, 5)),
        ("2026-12-09", (2026, 12, 9, None, None, None)),  # an offsite filestore snapshot
    ],
)
def test_timestamp_pattern_takes_the_trailing_stamp(name, stamp):
    m = re.search(retention.TIMESTAMP_PATTERN, name, re.VERBOSE)
    assert m is not None
    assert tuple(int(g) if g else None for g in m.groups()) == stamp


def test_warden_ini_for_a_directory_without_subdirectories(host):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"].append({
        "name": "retention-filestore",
        "type": "backup-retention",
        "directory": "~/copies/filestore",
        "subdirectories": False,
        "keep": {"daily": 8},
    })
    host.write_config(data)
    flow = config.load(host.config_path).flow("retention-filestore")
    ini = retention.warden_ini(flow)
    assert f"[{host.home / 'copies/filestore'}]" in ini
    assert flow.delete is False


def _dump(backup_dir, db, stamp, age=0, part=False):
    d = backup_dir / db
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{db}_{stamp}.pgdump{'.part' if part else ''}"
    p.write_bytes(b"PGDMP")
    t = time.time() - age
    os.utime(p, (t, t))
    return p


def test_transfer_latest_sends_newest_complete_dump(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch, dbs="alpha_production")
    _dump(backup_dir, "alpha_production", "2026-12-03-12-00-00", age=7000)
    newest = _dump(backup_dir, "alpha_production", "2026-12-03-13-00-00", age=60)
    _dump(backup_dir, "alpha_production", "2026-12-03-14-00-00", age=0, part=True)
    result = host.cli("start", "--foreground", "transfer-staging")
    assert result.exit_code == 0, result.output
    rsyncs = [c for c in host.calls() if c[0] == "rsync"]
    assert len(rsyncs) == 2
    assert rsyncs[0][-2] == str(newest)
    assert rsyncs[0][-1] == "odoo@staging.example:alpha_production_latest.pgdump"
    assert "ssh -o BatchMode=yes -p 2222 -i" in rsyncs[0][rsyncs[0].index("-e") + 1]
    assert "StrictHostKeyChecking" not in " ".join(rsyncs[0])
    # private on arrival, also when the file is already there
    assert {"--perms", "--chmod=F600"} <= set(rsyncs[0])
    assert any(c[:2] == ["pg_restore", "-l"] for c in host.calls())


def test_transfer_refuses_stale_dump(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch, dbs="alpha_production")
    _dump(backup_dir, "alpha_production", "2026-12-01-00-00-00", age=3 * 86400)
    result = host.cli("start", "--foreground", "transfer-staging")
    assert result.exit_code == 1
    assert "older than max_age 2h00" in result.output
    assert not any(c[0] == "rsync" for c in host.calls())


def test_transfer_ignore_max_age_sends_a_stale_dump(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch, dbs="alpha_production")
    _dump(backup_dir, "alpha_production", "2026-12-01-00-00-00", age=3 * 86400)
    result = host.cli("start", "--foreground", "transfer-staging", "--ignore-max-age")
    assert result.exit_code == 0, result.output
    assert "older than max_age 2h00 (--ignore-max-age)" in result.output
    assert any(c[0] == "rsync" for c in host.calls())


def test_transfer_one_destination_failing_does_not_stop_the_other(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch, dbs="alpha_production")
    _dump(backup_dir, "alpha_production", "2026-12-03-13-00-00", age=60)
    monkeypatch.setenv("FAKE_FAIL", "staging.example")
    result = host.cli("start", "--foreground", "transfer-staging")
    assert result.exit_code == 1
    assert "alpha_production to staging.example" in result.output
    assert len([c for c in host.calls() if c[0] == "rsync"]) == 2


def test_transfer_to_one_destination(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch, dbs="alpha_production")
    _dump(backup_dir, "alpha_production", "2026-12-03-13-00-00", age=60)
    result = host.cli("start", "--foreground", "transfer-staging", "--to", "hotfix.example")
    assert result.exit_code == 0, result.output
    rsyncs = [c for c in host.calls() if c[0] == "rsync"]
    assert len(rsyncs) == 1
    assert rsyncs[0][-1].startswith("odoo@hotfix.example:")


def test_offsite_never_deletes_and_links_snapshots(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch)
    _dump(backup_dir, "alpha_production", "2026-12-03-13-00-00")
    filestore = host.home / "odoo-acme18-production/data/filestore"
    (filestore / "alpha_production/ab").mkdir(parents=True)
    (filestore / "alpha_production/ab/abcdef").write_bytes(b"x")
    result = host.cli("start", "--foreground", "offsite")
    assert result.exit_code == 0, result.output
    first = [c for c in host.calls() if c[0] == "rsync"]
    assert "--ignore-existing" in first[0]
    assert not any("--delete" in a for c in first for a in c)
    assert first[0][-1] == "backup-acme@backup.example:backups/acme18/backup/"
    assert first[1][-1].startswith("backup-acme@backup.example:backups/acme18/filestore/")
    assert not any(a.startswith("--link-dest") for a in first[1])
    # next day: the snapshot hard-links to the previous one
    state = host.ops / "logs/odoo-acme18-production/offsite/.last-snapshot-backup.example"
    state.write_text("2026-12-01\n")
    host.clear_calls()
    assert host.cli("start", "--foreground", "offsite").exit_code == 0
    second = [c for c in host.calls() if c[0] == "rsync"]
    assert "--link-dest=../2026-12-01" in second[1]


def test_offsite_destination_path_keeps_its_leading_slash():
    assert transfer._join("/srv/copies/acme", "backup") == "/srv/copies/acme/backup"
    assert transfer._join("copies/acme/", "backup") == "copies/acme/backup"


def test_backup_passes_client_options(host, monkeypatch):
    data = production_host(host)
    flow = data["instances"]["odoo-acme18-production"]["flows"][0]
    flow["pg_bin_dir"] = "/usr/lib/postgresql/14/bin"
    flow["subscriptions"] = False
    host.write_config(data)
    monkeypatch.setenv("FAKE_DBS", "alpha_production")
    result = host.cli("start", "--foreground", "backup")
    assert result.exit_code == 0, result.output
    (dump,) = [c for c in host.calls() if c[:2] == ["odoo-db", "dump"]]
    assert dump[5:] == ["--force", "--pg-bin-dir", "/usr/lib/postgresql/14/bin", "--no-subscriptions"]


def test_backup_leaves_client_choice_to_odoo_db(host, monkeypatch):
    _setup(host, monkeypatch, dbs="alpha_production")
    result = host.cli("start", "--foreground", "backup")
    assert result.exit_code == 0, result.output
    (dump,) = [c for c in host.calls() if c[:2] == ["odoo-db", "dump"]]
    assert "--pg-bin-dir" not in dump
    assert not any("subscriptions" in a for a in dump)
