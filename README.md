# odoo-ops

Run the ops flows of an Odoo host — backup dumps, retention and transfers,
restore, neutralize and metrics — declared in one config file, on top of
[`odoo-db`](https://github.com/trobz/odoo-db).

- `odoo-ops list` shows every flow with its last and next run.
- `odoo-ops start <flow>` runs one, in a systemd unit, and follows its log.
- `odoo-ops install` turns every flow with a `schedule` into a user systemd
  timer.

Everything lives under `~/ops/` of the `odoo` user:

```
~/ops/
├── config.yml        # the flows of every instance of the host
├── dumps/            # dumps in transit, inbound or outbound
├── logs/             # one file per run: <instance>/<flow>/<YYYY-MM-DD-HH-MM-SS>.log
└── <environment>/    # one clone per environment: neutralization SQL, metrics queries
```

## Installation

```bash
uv tool install odoo-ops
```

`odoo-db`, `psql`, `pg_restore`, `vacuumdb`, `rsync`, `backup-warden` and
`odoo-addons-path` must be on `PATH`.

## Config

```yaml
log_retention: 90d                 # run logs kept in ~/ops/logs/
maintenance:                       # used by restore flows with `maintenance: true`
  dir: /run/odoo                   # <dir>/<target>.maintenance
  reload: sudo nginx -s reload

instances:
  odoo-acme18-production:          # instance name = PostgreSQL role = ~/<instance>/
    flows:
      - name: backup
        type: backup-dump
        databases: []              # empty = every database owned by the instance role
        exclude: []
        # directory: ~/odoo-acme18-production/backup   (default)
        # pg_bin_dir: /usr/lib/postgresql/14/bin   (default: the server's major version, when installed)
        # subscriptions: false   (default: left out with pg_dump 10+, needed behind PgBouncer)
        schedule: {on_calendar: hourly, randomized_delay: 5min}

      - name: retention
        type: backup-retention     # backup-warden on the dumps of a backup-dump flow
        backup: backup             # or `directory:` (e.g. copies on a backup host)
        keep: {hourly: 24, daily: 6, weekly: 4}   # periods left out keep 0
        delete: true               # without it, only reports what it would delete
        schedule: {on_calendar: "*:30"}

      - name: transfer-staging
        type: backup-transfer
        mode: latest               # newest dump of each database, under a stable name
        backup: backup
        max_age: 2h                # refuse older dumps: the backup is broken
        destinations:
          - {host: staging.example.com, user: odoo, identity: ~/.ssh/odoo-ops-transfer}
        schedule: {on_calendar: "00:45"}

      - name: offsite
        type: backup-transfer
        mode: offsite              # every dump + dated filestore snapshots, never deletes
        backup: backup
        filestore: ~/odoo-acme18-production/data/filestore
        destinations:
          - {host: backup.example.com, user: backup-acme, path: backups/acme18}
        schedule: {on_calendar: "01:30"}

      - name: metrics
        type: metrics
        textfile_dir: /var/lib/prometheus/node-exporter
        collect:
          - flows
          - backups: backup
          - odoo-db: {commands: [list, crons, jobs]}
        schedule: {on_calendar: "*:0/10"}

  odoo-acme18-staging:
    flows:
      - name: neutralize-staging
        type: neutralize
        environment: acme18-staging          # ~/ops/acme18-staging/
        targets:
          - {database: alpha_staging, sql: neutralize_alpha_staging.sql}
          - database: beta_staging
            sql: neutralize_beta_staging.sql
            # beta re-enables its mail crons on purpose (mail only reaches a catcher)
            accept_partial: true
        schedule: {on_calendar: daily}

      - name: restore-staging
        type: restore
        neutralize: neutralize-staging       # required: a neutralize flow, or `none`
        maintenance: true
        max_age: 6h                          # refuse older dumps: their transfer stopped
        upgrade:
          baseline_addons: ~/odoo-acme18-production   # hashes of the code the dump comes from
        targets:
          - {name: alpha, database: alpha_staging, dump: alpha_production_latest.pgdump}
          - {name: beta, database: beta_staging, dump: beta_production_latest.pgdump}
        schedule: {on_calendar: "Fri 02:00", persistent: false}
```

Flow names are unique within an instance. Use `<instance>/<flow>` on the
command line when two instances of the host have a flow of the same name, and
in `backup:` / `neutralize:` to reference a flow of another instance.

## Commands

```bash
odoo-ops list                                   # alias: ls; --output-format json|prometheus
odoo-ops --dry-run start restore-staging --only alpha
odoo-ops start restore-staging --except beta    # Ctrl-C detaches, the run goes on
odoo-ops start --foreground backup              # inline, without systemd
odoo-ops status backup
odoo-ops logs restore-staging [--list | --run N | --follow]
odoo-ops stop restore-staging
odoo-ops --dry-run install                      # unit files as a diff
odoo-ops install
```

`--dry-run` prints every action a command would take. Its `check` lines run for
real (they only read), so a dry run also tells whether the real run could start.

## Restore steps

A dump older than the flow's `max_age` fails its target before maintenance
goes on: the copy keeps its current data, and the run fails instead of
restoring old data unnoticed. `start --ignore-max-age` restores it anyway, as
it sends one with a `latest` `backup-transfer`.

Per target: maintenance on, `odoo-db restore --no-handover`, the neutralize
flow's steps, `click-odoo-update` (hashes of the baseline code, update, the
neutralize steps again, hashes of the instance code), `vacuumdb`,
`odoo-db handover`, maintenance off. A neutralization that `odoo-db
check-sensitive-information` does not report as `neutralized` stops the target
before the handover, so Odoo never lists a copy that is not neutralized.
A neutralize target with `accept_partial: true` also lets `partial` through
(never `not_neutralized`): use it for a copy that keeps some surfaces live on
purpose, and say why in a comment next to it.

Restore flows need `odoo-db restore --no-handover --no-input` and `odoo-db
handover`.
