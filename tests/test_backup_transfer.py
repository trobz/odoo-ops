import os
import time

from .conftest import production_host


def _setup(host, monkeypatch, dbs="alpha_production,beta_production"):
    host.write_config(production_host(host))
    monkeypatch.setenv("FAKE_DBS", dbs)
    return host.home / "odoo-acme18-production" / "backup"


def test_backup_dumps_through_part_files_then_retention(host, monkeypatch):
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
    warden = [c for c in host.calls() if c[0] == "backup-warden"]
    assert len(warden) == 1
    assert "--delete" in warden[0]


def test_backup_failure_removes_part_and_still_applies_retention(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch)
    monkeypatch.setenv("FAKE_FAIL", "dump beta_production")
    result = host.cli("start", "--foreground", "backup")
    assert result.exit_code == 1
    assert "dump failed for beta_production" in result.output
    assert not list((backup_dir / "beta_production").glob("*"))
    assert len(list((backup_dir / "alpha_production").glob("*.pgdump"))) == 1
    assert any(c[0] == "backup-warden" for c in host.calls())


def test_backup_dry_run_shows_what_retention_would_delete(host, monkeypatch):
    _setup(host, monkeypatch)
    result = host.cli("--dry-run", "start", "backup")
    assert result.exit_code == 0, result.output
    warden = [c for c in host.calls() if c[0] == "backup-warden"]
    assert len(warden) == 1
    assert "--print-deleted" in warden[0]
    assert "--delete" not in warden[0]
    assert not any(c[:2] == ["odoo-db", "dump"] for c in host.calls())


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
    assert any(c[:2] == ["pg_restore", "-l"] for c in host.calls())


def test_transfer_refuses_stale_dump(host, monkeypatch):
    backup_dir = _setup(host, monkeypatch, dbs="alpha_production")
    _dump(backup_dir, "alpha_production", "2026-12-01-00-00-00", age=3 * 86400)
    result = host.cli("start", "--foreground", "transfer-staging")
    assert result.exit_code == 1
    assert "older than max_age 2h00" in result.output
    assert not any(c[0] == "rsync" for c in host.calls())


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
