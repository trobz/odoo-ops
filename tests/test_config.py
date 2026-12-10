from pathlib import Path

import pytest

from odoo_ops import config
from odoo_ops.config import ConfigError, parse_duration

from .conftest import production_host, staging_host


def load(host, data):
    host.write_config(data)
    return config.load(host.config_path)


def test_staging_host_loads(host):
    cfg = load(host, staging_host(host))
    restore = cfg.flow("restore-staging")
    assert restore.ref == "odoo-acme18-staging/restore-staging"
    assert restore.unit == "odoo-ops-odoo-acme18-staging-restore-staging"
    assert restore.instance.role == "odoo-acme18-staging"
    assert restore.schedule is not None
    assert restore.schedule.persistent is False
    assert [t.key for t in restore.targets] == ["alpha", "beta"]
    assert cfg.base_dir == host.ops
    assert cfg.log_retention == 90 * 86400


def test_production_defaults(host):
    cfg = load(host, production_host(host))
    backup = cfg.flow("backup")
    assert backup.directory == host.home / "odoo-acme18-production" / "backup"
    transfer = cfg.flow("transfer-staging")
    assert transfer.max_age == 7200
    assert transfer.destinations[0].identity == host.home / ".ssh/t"
    assert transfer.destinations[1].name == "{database}_latest.pgdump"


def test_unknown_keys_are_rejected(host):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"][0]["exlude"] = ["x"]
    with pytest.raises(ConfigError, match=r"unknown key.*exlude"):
        load(host, data)


def test_unknown_top_level_key(host):
    data = production_host(host)
    data["log_rentention"] = "30d"
    with pytest.raises(ConfigError, match="log_rentention"):
        load(host, data)


def test_restore_target_must_be_covered_by_neutralize(host):
    data = staging_host(host)
    data["instances"]["odoo-acme18-staging"]["flows"][0]["targets"].pop()
    with pytest.raises(ConfigError, match=r"no target for database.*beta_staging"):
        load(host, data)


def test_neutralize_is_required(host):
    data = staging_host(host)
    del data["instances"]["odoo-acme18-staging"]["flows"][1]["neutralize"]
    with pytest.raises(ConfigError, match=r"missing key.*neutralize"):
        load(host, data)


def test_neutralize_none_is_explicit(host):
    data = staging_host(host, neutralize="none")
    cfg = load(host, data)
    assert cfg.flow("restore-staging").neutralize == "none"


def test_reference_must_have_the_right_type(host):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"][1]["backup"] = "metrics"
    with pytest.raises(ConfigError, match="not a backup-dump flow"):
        load(host, data)


def test_flow_names_unique_per_instance_and_ambiguous_on_host(host):
    data = production_host(host)
    data["instances"]["odoo-acme18-hotfix"] = {"flows": [{"name": "backup", "type": "backup-dump"}]}
    cfg = load(host, data)
    with pytest.raises(ConfigError, match=r"ambiguous.*odoo-acme18-hotfix/backup"):
        cfg.flow("backup")
    assert cfg.flow("odoo-acme18-hotfix/backup").instance.name == "odoo-acme18-hotfix"
    # a reference inside an instance resolves in that instance
    assert cfg.flow("transfer-staging").resolve_ref("backup").instance.name == "odoo-acme18-production"

    data["instances"]["odoo-acme18-hotfix"]["flows"].append({"name": "backup", "type": "backup-dump"})
    with pytest.raises(ConfigError, match="duplicate flow name"):
        load(host, data)


def test_mode_specific_fields(host):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"][2]["max_age"] = "2h"
    with pytest.raises(ConfigError, match="only for mode `latest`"):
        load(host, data)


def test_offsite_destination_needs_a_path(host):
    data = production_host(host)
    del data["instances"]["odoo-acme18-production"]["flows"][2]["destinations"][0]["path"]
    with pytest.raises(ConfigError, match=r"missing key.*path"):
        load(host, data)


def test_missing_file(tmp_path: Path):
    with pytest.raises(ConfigError, match="not found"):
        config.load(tmp_path / "nope.yml")


@pytest.mark.parametrize(
    ("value", "seconds"), [(90, 90), ("90s", 90), ("5min", 300), ("2h", 7200), ("90d", 7776000), ("1w", 604800)]
)
def test_parse_duration(value, seconds):
    assert parse_duration(value, "x") == seconds


def test_parse_duration_invalid():
    with pytest.raises(ConfigError):
        parse_duration("soon", "x")


@pytest.mark.parametrize(
    ("flow", "message"),
    [
        ({"keep": {"daily": 7}}, "exactly one of"),
        ({"backup": "backup", "directory": "/x", "keep": {"daily": 7}}, "exactly one of"),
        ({"backup": "backup"}, "at least one count"),
        ({"backup": "backup", "keep": {"dayly": 7}}, "unknown key.*dayly"),
        ({"backup": "backup", "keep": {"daily": -1}}, "expected a count"),
        ({"backup": "backup", "keep": {"daily": 7}, "subdirectories": False}, "only with `directory`"),
        ({"directory": "/x", "keep": {"daily": 7}, "delete": "yes"}, "expected true or false"),
        ({"backup": "transfer-staging", "keep": {"daily": 7}}, "not a backup-dump flow"),
    ],
)
def test_backup_retention_validation(host, flow, message):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"][-1] = {"name": "retention", "type": "backup-retention", **flow}
    with pytest.raises(ConfigError, match=message):
        load(host, data)


def test_old_type_names_are_rejected(host):
    data = production_host(host)
    data["instances"]["odoo-acme18-production"]["flows"][0]["type"] = "backup"
    with pytest.raises(ConfigError, match="backup-dump"):
        load(host, data)


def test_backup_dump_client_options(host):
    data = production_host(host)
    cfg = load(host, data)
    assert cfg.flow("backup").pg_bin_dir is None
    assert cfg.flow("backup").subscriptions is None

    flow = data["instances"]["odoo-acme18-production"]["flows"][0]
    flow["pg_bin_dir"] = "/usr/lib/postgresql/14/bin"
    flow["subscriptions"] = True
    cfg = load(host, data)
    assert str(cfg.flow("backup").pg_bin_dir) == "/usr/lib/postgresql/14/bin"
    assert cfg.flow("backup").subscriptions is True

    flow["subscriptions"] = "no"
    with pytest.raises(ConfigError, match=r"subscriptions: expected true or false"):
        load(host, data)


def test_database_date_template(host):
    from datetime import date

    assert config.resolve_database("demeter16_staging_{date}", date(2026, 12, 10)) == "demeter16_staging_20261210"
    assert config.resolve_database("demeter16_staging_{date:%Y-%m-%d}", date(2026, 12, 10)) == (
        "demeter16_staging_2026-12-10"
    )
    assert config.resolve_database("plain_db", date(2026, 12, 10)) == "plain_db"

    data = staging_host(host)
    flows = data["instances"]["odoo-acme18-staging"]["flows"]
    flows[0]["targets"][0]["database"] = "alpha_{unknown}"
    with pytest.raises(ConfigError, match=r"invalid database template"):
        load(host, data)


def test_pg_connection_config(host):
    data = staging_host(host)
    inst = data["instances"]["odoo-acme18-staging"]
    inst["pg"] = {"host": "10.20.14.117", "port": 5432}
    inst["flows"][1]["pg"] = {"user": "openerp", "port": 5433}
    cfg = load(host, data)
    assert cfg.flow("neutralize-staging").pg_env() == {"PGHOST": "10.20.14.117", "PGPORT": "5432"}
    assert cfg.flow("restore-staging").pg_env() == {
        "PGHOST": "10.20.14.117",
        "PGPORT": "5433",
        "PGUSER": "openerp",
    }

    inst["pg"] = {"port": "5432"}
    with pytest.raises(ConfigError, match=r"port: expected a positive integer"):
        load(host, data)


def test_upgrade_type_config(host):
    data = staging_host(host)
    flow = data["instances"]["odoo-acme18-staging"]["flows"][1]
    flow["upgrade"] = True
    flow["upgrade_type"] = "emoi"
    cfg = load(host, data)
    assert cfg.flow("restore-staging").upgrade.type == "emoi"
    assert cfg.flow("restore-staging").upgrade.baseline_addons is None

    flow["upgrade"] = {"baseline_addons": "~/prod"}
    with pytest.raises(ConfigError, match=r"baseline_addons: only for upgrade_type `click-odoo-update`"):
        load(host, data)

    flow["upgrade"] = False
    with pytest.raises(ConfigError, match=r"upgrade_type: requires `upgrade` to be enabled"):
        load(host, data)

    flow["upgrade"] = True
    flow["upgrade_type"] = "nope"
    with pytest.raises(ConfigError, match=r"upgrade_type: must be one of click-odoo-update, emoi"):
        load(host, data)
