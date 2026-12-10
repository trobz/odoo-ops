"""Load and validate ``~/ops/config.yml``.

The config is strict: unknown keys are rejected, so a typo (``exlude``) fails
when the file is loaded instead of silently dumping a database it should not.
Every cross-reference (``neutralize:``, ``backup:``) is resolved here, so
``list`` and ``--dry-run`` already report a broken config.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = Path("~/ops/config.yml")
FLOW_TYPES = ("backup-dump", "backup-retention", "backup-transfer", "restore", "neutralize", "metrics")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
DURATION_RE = re.compile(r"^\s*(\d+)\s*(s|sec|m|min|h|d|w)?\s*$")
DURATION_UNITS = {None: 1, "s": 1, "sec": 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}


class ConfigError(Exception):
    """The config file is missing, malformed or inconsistent."""


def parse_duration(value: Any, where: str) -> int:
    """Return a duration in seconds: ``90``, ``90s``, ``5min``, ``2h``, ``90d``, ``1w``."""
    if isinstance(value, bool):
        raise ConfigError(f"{where}: expected a duration, got {value!r}")
    if isinstance(value, int):
        return value
    m = DURATION_RE.match(str(value))
    if not m:
        raise ConfigError(f"{where}: invalid duration {value!r} (examples: 90s, 5min, 2h, 90d)")
    return int(m.group(1)) * DURATION_UNITS[m.group(2)]


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Schedule:
    on_calendar: str
    randomized_delay: str | None = None
    persistent: bool = True


@dataclass
class Destination:
    host: str
    user: str
    identity: Path | None = None
    port: int | None = None
    name: str = "{database}_latest.pgdump"  # latest mode
    path: str = ""  # latest: dir on the destination ("" = rrsync root); offsite: required


class _DateToken:
    """Format ``{date}`` as YYYYMMDD, or ``{date:<strftime>}`` when a format spec is given."""

    def __init__(self, value: date) -> None:
        self._value = value

    def __format__(self, spec: str) -> str:
        return self._value.strftime(spec or "%Y%m%d")


def resolve_database(template: str, today: date | None = None) -> str:
    """Expand ``{date}`` (YYYYMMDD) or ``{date:<strftime>}`` in a target database name."""
    if "{" not in template and "}" not in template:
        return template
    try:
        return template.format(date=_DateToken(today or date.today()))
    except (KeyError, IndexError, ValueError) as e:
        raise ConfigError(f"invalid database template {template!r}: {e}") from None


@dataclass
class Target:
    database: str
    name: str = ""  # restore: tenant name (maintenance flag, --only)
    dump: str = ""  # restore: file in ~/ops/dumps/
    sql: list[str] = field(default_factory=list)  # neutralize: files in ~/ops/<env>/
    accept_partial: bool = False  # neutralize: odoo-db state `partial` passes too

    @property
    def key(self) -> str:
        return self.name or self.database

    def resolve_database(self, today: date | None = None) -> str:
        return resolve_database(self.database, today)


UPGRADE_TYPES = ("click-odoo-update", "emoi")


@dataclass
class Upgrade:
    type: str = "click-odoo-update"
    baseline_addons: Path | None = None


@dataclass
class Collector:
    kind: str  # flows | backups | odoo-db | queries
    backup: str = ""  # backups: flow name
    commands: list[str] = field(default_factory=list)  # odoo-db
    path: str = ""  # queries: dir in ~/ops/<env>/


@dataclass
class PgConnection:
    host: str = ""
    port: int | None = None
    user: str = ""

    def as_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.host:
            env["PGHOST"] = self.host
        if self.port is not None:
            env["PGPORT"] = str(self.port)
        if self.user:
            env["PGUSER"] = self.user
        return env


@dataclass
class Flow:
    instance: Instance
    name: str
    type: str
    description: str = ""
    schedule: Schedule | None = None
    environment: str | None = None
    pg: PgConnection | None = None
    # backup-dump
    databases: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    directory: Path | None = None  # backup-dump; backup-retention without `backup`
    pg_bin_dir: Path | None = None  # backup-dump: odoo-db dump --pg-bin-dir (default: odoo-db's choice)
    subscriptions: bool | None = None  # backup-dump: odoo-db dump --[no-]subscriptions (default: odoo-db's)
    # backup-retention
    keep: dict[str, int] = field(default_factory=dict)
    delete: bool = False
    subdirectories: bool = True
    # backup-transfer
    mode: str = "latest"
    backup: str = ""  # backup-transfer, backup-retention: a backup-dump flow
    max_age: int | None = None
    filestore: Path | None = None
    destinations: list[Destination] = field(default_factory=list)
    # restore / neutralize
    neutralize: str = ""
    maintenance: bool = False
    upgrade: Upgrade | None = None
    jobs: int = 4
    targets: list[Target] = field(default_factory=list)
    # metrics
    textfile_dir: Path | None = None
    collect: list[Collector] = field(default_factory=list)

    @property
    def ref(self) -> str:
        return f"{self.instance.name}/{self.name}"

    @property
    def unit(self) -> str:
        return f"odoo-ops-{self.instance.name}-{self.name}"

    @property
    def config(self) -> Config:
        return self.instance.config

    def env_dir(self) -> Path:
        if not self.environment:
            raise ConfigError(f"flow {self.ref}: needs an `environment`")
        return self.config.base_dir / self.environment

    def resolve_ref(self, ref: str) -> Flow:
        return self.config.flow(ref, default_instance=self.instance.name)

    def pg_env(self) -> dict[str, str]:
        env = self.instance.pg.as_env() if self.instance.pg else {}
        if self.pg:
            env.update(self.pg.as_env())
        return env


@dataclass
class Instance:
    config: Config
    name: str
    role: str
    home: Path
    pg: PgConnection | None = None
    flows: list[Flow] = field(default_factory=list)


@dataclass
class Maintenance:
    dir: Path = Path("/run/odoo")
    reload: list[str] = field(default_factory=lambda: ["sudo", "nginx", "-s", "reload"])


@dataclass
class Config:
    path: Path
    base_dir: Path
    log_retention: int = 90 * 86400
    maintenance: Maintenance = field(default_factory=Maintenance)
    instances: list[Instance] = field(default_factory=list)

    @property
    def dumps_dir(self) -> Path:
        return self.base_dir / "dumps"

    @property
    def logs_dir(self) -> Path:
        return self.base_dir / "logs"

    def all_flows(self) -> list[Flow]:
        return [f for i in self.instances for f in i.flows]

    def flow(self, ref: str, default_instance: str | None = None) -> Flow:
        """Find a flow by ``name`` (unique on the host) or ``instance/name``."""
        if "/" in ref:
            inst, _, name = ref.partition("/")
            for f in self.all_flows():
                if f.instance.name == inst and f.name == name:
                    return f
            raise ConfigError(f"no flow {ref!r}")
        if default_instance is not None:
            for f in self.all_flows():
                if f.instance.name == default_instance and f.name == ref:
                    return f
            raise ConfigError(f"no flow {ref!r} in instance {default_instance!r}")
        matches = [f for f in self.all_flows() if f.name == ref]
        if not matches:
            raise ConfigError(f"no flow {ref!r}")
        if len(matches) > 1:
            candidates = ", ".join(f.ref for f in matches)
            raise ConfigError(f"flow name {ref!r} is ambiguous, use one of: {candidates}")
        return matches[0]


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _expand(value: str, base: Path | None = None) -> Path:
    p = Path(os.path.expanduser(str(value)))
    if base is not None and not p.is_absolute():
        p = base / p
    return p


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping")
    return value


def _list(value: Any, where: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ConfigError(f"{where}: expected a list")
    return value


def _str_list(value: Any, where: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    items = _list(value, where)
    if not all(isinstance(v, str) for v in items):
        raise ConfigError(f"{where}: expected a list of strings")
    return items


def _check_keys(data: dict[str, Any], allowed: set[str], where: str, required: tuple[str, ...] = ()) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ConfigError(f"{where}: unknown key(s): {', '.join(unknown)}")
    missing = [k for k in required if data.get(k) in (None, "")]
    if missing:
        raise ConfigError(f"{where}: missing key(s): {', '.join(missing)}")


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not NAME_RE.match(value):
        raise ConfigError(f"{where}: invalid name {value!r} (letters, digits, '.', '_', '-')")
    return value


COMMON_KEYS = {"name", "type", "description", "schedule", "pg"}
FLOW_KEYS = {
    "backup-dump": COMMON_KEYS | {"databases", "exclude", "directory", "pg_bin_dir", "subscriptions"},
    "backup-retention": COMMON_KEYS | {"backup", "directory", "subdirectories", "keep", "delete"},
    "backup-transfer": COMMON_KEYS | {"mode", "backup", "databases", "max_age", "filestore", "destinations"},
    "restore": COMMON_KEYS
    | {
        "neutralize",
        "maintenance",
        "upgrade",
        "upgrade_type",
        "jobs",
        "max_age",
        "targets",
        "environment",
    },
    "neutralize": COMMON_KEYS | {"environment", "targets"},
    "metrics": COMMON_KEYS | {"textfile_dir", "collect", "environment"},
}
KEEP_KEYS = ("minutely", "hourly", "daily", "weekly", "monthly", "yearly")


def _bool(data: dict, key: str, where: str, default: bool) -> bool:
    value = data.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}.{key}: expected true or false")
    return value


def _retention(flow: Flow, data: dict, where: str) -> None:
    if ("backup" in data) == ("directory" in data):
        raise ConfigError(f"{where}: exactly one of `backup` (a backup-dump flow) or `directory`")
    if "backup" in data:
        flow.backup = str(data["backup"])
        if "subdirectories" in data:
            raise ConfigError(f"{where}.subdirectories: only with `directory`")
    else:
        flow.directory = _expand(str(data["directory"]))
        flow.subdirectories = _bool(data, "subdirectories", where, True)
    keep = _mapping(data.get("keep"), f"{where}.keep")
    _check_keys(keep, set(KEEP_KEYS), f"{where}.keep")
    if not keep:
        raise ConfigError(f"{where}.keep: at least one count (" + ", ".join(KEEP_KEYS) + ")")
    for k, v in keep.items():
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ConfigError(f"{where}.keep.{k}: expected a count (0 or more)")
    # every count written out: backup-warden's own defaults (72 hourly, yearly
    # forever, ...) must never apply to a period the config left out
    flow.keep = {k: int(keep.get(k, 0)) for k in KEEP_KEYS}
    flow.delete = _bool(data, "delete", where, False)


def _pg(data: Any, where: str) -> PgConnection | None:
    if data is None:
        return None
    d = _mapping(data, where)
    _check_keys(d, {"host", "port", "user"}, where)
    port: int | None = None
    if d.get("port") is not None:
        if isinstance(d["port"], bool) or not isinstance(d["port"], int) or d["port"] <= 0:
            raise ConfigError(f"{where}.port: expected a positive integer")
        port = d["port"]
    return PgConnection(
        host=str(d["host"]) if d.get("host") else "",
        port=port,
        user=str(d["user"]) if d.get("user") else "",
    )


def _schedule(data: Any, where: str) -> Schedule | None:
    if data is None:
        return None
    data = _mapping(data, where)
    _check_keys(data, {"on_calendar", "randomized_delay", "persistent"}, where, required=("on_calendar",))
    delay = data.get("randomized_delay")
    if delay is not None:
        parse_duration(delay, f"{where}.randomized_delay")
    return Schedule(
        on_calendar=str(data["on_calendar"]),
        randomized_delay=None if delay is None else str(delay),
        persistent=bool(data.get("persistent", True)),
    )


def _destination(data: Any, where: str, mode: str) -> Destination:
    data = _mapping(data, where)
    allowed = {"host", "user", "identity", "port"} | ({"name", "path"} if mode == "latest" else {"path"})
    required = ("host", "user", "path") if mode == "offsite" else ("host", "user")
    _check_keys(data, allowed, where, required=required)
    dest = Destination(host=str(data["host"]), user=str(data["user"]))
    if data.get("identity"):
        dest.identity = _expand(data["identity"])
    if data.get("port") is not None:
        dest.port = int(data["port"])
    if "name" in data:
        dest.name = str(data["name"])
        if "/" in dest.name:
            raise ConfigError(f"{where}.name: a file name, not a path")
    if "path" in data:
        dest.path = str(data["path"])
    return dest


def _collector(item: Any, where: str) -> Collector:
    if isinstance(item, str):
        if item != "flows":
            raise ConfigError(f"{where}: unknown collector {item!r}")
        return Collector(kind="flows")
    item = _mapping(item, where)
    if len(item) != 1:
        raise ConfigError(f"{where}: one collector per item")
    kind, value = next(iter(item.items()))
    if kind == "backups":
        return Collector(kind="backups", backup=str(value))
    if kind == "odoo-db":
        value = _mapping(value, f"{where}.odoo-db")
        _check_keys(value, {"commands"}, f"{where}.odoo-db", required=("commands",))
        return Collector(kind="odoo-db", commands=_str_list(value["commands"], f"{where}.odoo-db.commands"))
    if kind == "queries":
        return Collector(kind="queries", path=str(value))
    raise ConfigError(f"{where}: unknown collector {kind!r}")


def _flow(instance: Instance, data: Any, where: str) -> Flow:  # noqa: C901
    data = _mapping(data, where)
    ftype = data.get("type")
    if ftype not in FLOW_TYPES:
        raise ConfigError(f"{where}: `type` must be one of {', '.join(FLOW_TYPES)}, got {ftype!r}")
    name = _name(data.get("name"), f"{where}.name")
    where = f"flow {instance.name}/{name}"
    _check_keys(data, FLOW_KEYS[ftype], where)
    flow = Flow(
        instance=instance,
        name=name,
        type=ftype,
        description=str(data.get("description") or ""),
        schedule=_schedule(data.get("schedule"), f"{where}.schedule"),
        environment=data.get("environment"),
        pg=_pg(data.get("pg"), f"{where}.pg"),
    )
    if ftype == "backup-dump":
        flow.databases = _str_list(data.get("databases"), f"{where}.databases")
        flow.exclude = _str_list(data.get("exclude"), f"{where}.exclude")
        flow.directory = _expand(str(data.get("directory") or instance.home / "backup"))
        if data.get("pg_bin_dir") is not None:
            flow.pg_bin_dir = _expand(str(data["pg_bin_dir"]))
        if data.get("subscriptions") is not None:
            flow.subscriptions = _bool(data, "subscriptions", where, False)
    elif ftype == "backup-retention":
        _retention(flow, data, where)
    elif ftype == "backup-transfer":
        flow.mode = str(data.get("mode") or "latest")
        if flow.mode not in ("latest", "offsite"):
            raise ConfigError(f"{where}.mode: `latest` or `offsite`, got {flow.mode!r}")
        _check_keys(data, FLOW_KEYS[ftype], where, required=("backup", "destinations"))
        flow.backup = str(data["backup"])
        flow.databases = _str_list(data.get("databases"), f"{where}.databases")
        if flow.mode == "latest":
            if "filestore" in data:
                raise ConfigError(f"{where}.filestore: only for mode `offsite`")
            flow.max_age = parse_duration(data["max_age"], f"{where}.max_age") if data.get("max_age") else None
        else:
            if "max_age" in data:
                raise ConfigError(f"{where}.max_age: only for mode `latest`")
            flow.filestore = _expand(data["filestore"]) if data.get("filestore") else None
        flow.destinations = [
            _destination(d, f"{where}.destinations[{i}]", flow.mode)
            for i, d in enumerate(_list(data["destinations"], f"{where}.destinations"))
        ]
        if not flow.destinations:
            raise ConfigError(f"{where}.destinations: at least one destination")
    elif ftype == "neutralize":
        _check_keys(data, FLOW_KEYS[ftype], where, required=("environment", "targets"))
        for i, t in enumerate(_list(data["targets"], f"{where}.targets")):
            t = _mapping(t, f"{where}.targets[{i}]")
            _check_keys(t, {"database", "sql", "accept_partial"}, f"{where}.targets[{i}]", required=("database", "sql"))
            accept_partial = t.get("accept_partial", False)
            if not isinstance(accept_partial, bool):
                raise ConfigError(f"{where}.targets[{i}].accept_partial: expected true or false")
            db = str(t["database"])
            resolve_database(db)
            flow.targets.append(
                Target(
                    database=db,
                    sql=_str_list(t["sql"], f"{where}.targets[{i}]"),
                    accept_partial=accept_partial,
                )
            )
    elif ftype == "restore":
        _check_keys(data, FLOW_KEYS[ftype], where, required=("neutralize", "targets"))
        flow.neutralize = str(data["neutralize"])
        flow.maintenance = bool(data.get("maintenance", False))
        flow.jobs = int(data.get("jobs", 4))
        flow.max_age = parse_duration(data["max_age"], f"{where}.max_age") if data.get("max_age") else None
        upgrade = data.get("upgrade", False)
        upgrade_type_raw = data.get("upgrade_type")
        upgrade_type = str(upgrade_type_raw) if upgrade_type_raw is not None else "click-odoo-update"
        if upgrade_type not in UPGRADE_TYPES:
            raise ConfigError(f"{where}.upgrade_type: must be one of {', '.join(UPGRADE_TYPES)}, got {upgrade_type!r}")
        if upgrade is True:
            flow.upgrade = Upgrade(type=upgrade_type)
        elif isinstance(upgrade, dict):
            _check_keys(upgrade, {"baseline_addons"}, f"{where}.upgrade")
            baseline = _expand(upgrade["baseline_addons"]) if upgrade.get("baseline_addons") else None
            if upgrade_type != "click-odoo-update" and baseline is not None:
                raise ConfigError(f"{where}.upgrade.baseline_addons: only for upgrade_type `click-odoo-update`")
            flow.upgrade = Upgrade(type=upgrade_type, baseline_addons=baseline)
        elif upgrade in (False, None):
            if upgrade_type_raw is not None:
                raise ConfigError(f"{where}.upgrade_type: requires `upgrade` to be enabled")
        else:
            raise ConfigError(f"{where}.upgrade: true, false or a mapping")
        for i, t in enumerate(_list(data["targets"], f"{where}.targets")):
            t = _mapping(t, f"{where}.targets[{i}]")
            tw = f"{where}.targets[{i}]"
            _check_keys(t, {"name", "database", "dump"}, tw, required=("database", "dump"))
            db = str(t["database"])
            resolve_database(db)
            flow.targets.append(
                Target(
                    database=db,
                    name=_name(t["name"], f"{tw}.name") if t.get("name") else "",
                    dump=str(t["dump"]),
                )
            )
    elif ftype == "metrics":
        _check_keys(data, FLOW_KEYS[ftype], where, required=("textfile_dir", "collect"))
        flow.textfile_dir = _expand(data["textfile_dir"])
        flow.collect = [
            _collector(c, f"{where}.collect[{i}]") for i, c in enumerate(_list(data["collect"], f"{where}.collect"))
        ]
    if ftype in ("restore", "neutralize") and not flow.targets:
        raise ConfigError(f"{where}.targets: at least one target")
    if ftype in ("restore", "neutralize"):
        keys = [t.key for t in flow.targets]
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        if dupes:
            raise ConfigError(f"{where}.targets: duplicate target(s): {', '.join(dupes)}")
    return flow


def _link(config: Config) -> None:  # noqa: C901
    """Resolve and check every reference between flows."""
    for flow in config.all_flows():
        where = f"flow {flow.ref}"
        if flow.type in ("backup-transfer", "backup-retention") and flow.backup:
            ref = flow.resolve_ref(flow.backup)
            if ref.type != "backup-dump":
                raise ConfigError(f"{where}.backup: {ref.ref} is a {ref.type} flow, not a backup-dump flow")
        elif flow.type == "restore" and flow.neutralize != "none":
            ref = flow.resolve_ref(flow.neutralize)
            if ref.type != "neutralize":
                raise ConfigError(f"{where}.neutralize: {ref.ref} is a {ref.type} flow, not a neutralize flow")
            covered = {t.database for t in ref.targets}
            missing = [t.database for t in flow.targets if t.database not in covered]
            if missing:
                raise ConfigError(
                    f"{where}: neutralize flow {ref.ref} has no target for database(s) {', '.join(missing)}"
                )
        elif flow.type == "metrics":
            for c in flow.collect:
                if c.kind == "backups":
                    ref = flow.resolve_ref(c.backup)
                    if ref.type != "backup-dump":
                        raise ConfigError(f"{where}.collect: {ref.ref} is a {ref.type} flow, not a backup-dump flow")
                if c.kind == "queries" and not flow.environment:
                    raise ConfigError(f"{where}: the `queries` collector needs an `environment`")


def config_path(path: str | Path | None = None) -> Path:
    if path is None:
        path = os.environ.get("ODOO_OPS_CONFIG") or DEFAULT_CONFIG
    return _expand(str(path))


def load(path: str | Path | None = None) -> Config:
    path = config_path(path)
    try:
        raw = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"{path}: not found") from None
    except yaml.YAMLError as e:
        raise ConfigError(f"{path}: invalid YAML: {e}") from None
    return parse(raw, path)


def parse(raw: Any, path: Path) -> Config:
    raw = _mapping(raw, str(path))
    _check_keys(raw, {"instances", "log_retention", "maintenance"}, str(path), required=("instances",))
    config = Config(path=path, base_dir=path.parent)
    if raw.get("log_retention") is not None:
        config.log_retention = parse_duration(raw["log_retention"], "log_retention")
    maint = _mapping(raw.get("maintenance"), "maintenance")
    _check_keys(maint, {"dir", "reload"}, "maintenance")
    if maint.get("dir"):
        config.maintenance.dir = _expand(maint["dir"])
    if "reload" in maint:
        reload = maint["reload"]
        config.maintenance.reload = reload.split() if isinstance(reload, str) else _str_list(reload, "maintenance")

    for iname, idata in _mapping(raw["instances"], "instances").items():
        iname = _name(iname, "instances")
        idata = _mapping(idata, f"instances.{iname}")
        _check_keys(idata, {"flows", "role", "home", "pg"}, f"instances.{iname}")
        instance = Instance(
            config=config,
            name=iname,
            role=str(idata.get("role") or iname),
            home=_expand(idata.get("home") or f"~/{iname}"),
            pg=_pg(idata.get("pg"), f"instances.{iname}.pg"),
        )
        for i, fdata in enumerate(_list(idata.get("flows"), f"instances.{iname}.flows")):
            flow = _flow(instance, fdata, f"instances.{iname}.flows[{i}]")
            if any(f.name == flow.name for f in instance.flows):
                raise ConfigError(f"instances.{iname}: duplicate flow name {flow.name!r}")
            instance.flows.append(flow)
        config.instances.append(instance)
    _link(config)
    return config
