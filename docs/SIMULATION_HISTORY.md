# SQLite Simulation History

The application stores completed simulation-analysis outcomes in SQLite using
Python's standard-library `sqlite3` module. This layer is isolated in
`src/market_intelligence/persistence.py`; agent and feature-calculation
classes do not access the database. The FastAPI route persists the completed
result after the existing market-intelligence pipeline and before returning
it.

## Database configuration

Set `MARKET_INTELLIGENCE_SQLITE_PATH` to choose a database file. By default,
the app uses `.local/simulation_history.sqlite3` relative to the process
working directory. The containing directory and schema are created
automatically. Keep this local database out of source control and use normal
file-level backup practices if history must be retained.

The supported production Compose topology mounts a named persistent volume at
`/data` and configures the database at
`/data/simulation_history.sqlite3`. This is a single-host, single-process
SQLite deployment; do not share the database volume between replicas or place
it on a network filesystem. Set `MARKET_INTELLIGENCE_BACKUP_DIRECTORY` to a
protected host directory mounted read/write at `/backups`. The container runs
as UID `10001`, which needs write permission to that directory. Production also
requires `MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY`, mounted read/write at
`/replica` from a separate failure domain. The local and replica directories
must not overlap the database directory or each other. Do not remove the Compose
volume with `docker compose down --volumes`.

`SQLiteSimulationHistory.backup_to(path)` creates a consistent snapshot using
SQLite's online backup API. It writes and integrity-checks a temporary
database in the destination directory before publishing it, so an incomplete
backup is not exposed as a complete snapshot. It refuses to overwrite an
existing file by default; `overwrite=True` is required to intentionally
replace one.

The application scheduler calls this method, restores each new snapshot into a
disposable database under the backup mount, and verifies its schema and
integrity before marking the backup successful. Automated verification never
targets or overwrites the live database. Status and failure codes are
atomically recorded in `backup-status.json`; raw exception messages, database
paths, and credentials are not recorded.

Scheduled backups run immediately after application startup and then at the
configured interval. Production requires
`MARKET_INTELLIGENCE_BACKUP_DIRECTORY` to point to a separately mounted
destination. Configure `MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS` (default
86400 seconds when a destination is configured) and
`MARKET_INTELLIGENCE_BACKUP_RETENTION_COUNT` (default 7, minimum 1). Retention
runs only after successful snapshot and restore verification, and always
preserves the newly verified snapshot. If pruning fails, older snapshots may
remain; the latest verified snapshot is not deleted.

After local disposable-restore verification, the scheduler sends the snapshot
through a provider-neutral replication interface. The built-in filesystem
adapter writes to a separately mounted directory, reads the published object
back, and checks its SHA-256 equality and SQLite integrity before reporting
replication success. A cloud or remote-storage gateway can be mounted there;
the application has no cloud SDK or provider credentials. Production requires
`MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY` to name this mount (Compose
binds the externally provisioned host path from
`MARKET_INTELLIGENCE_BACKUP_REPLICA_HOST_DIRECTORY` to `/replica`). The
operator must ensure the host path is truly in a different failure domain;
the application cannot establish that from a path alone. Failed replication
does not invalidate the verified local backup and suppresses local pruning so
previous known-good files remain available. Replication status and sanitized
timestamps/failure codes appear under `backup.replication` in
`GET /health/operations`.

Restore verification needs additional free space on the backup filesystem
for approximately one database-sized disposable copy. Capacity failures mark
the attempt failed and leave earlier verified snapshots and the live database
untouched. SQLite snapshot publication is atomic. If the process is interrupted,
partial snapshot files and disposable verification directories are removed
before the next backup attempt. The backup filesystem still needs access
controls and host-level protection. The replica filesystem also needs
appropriate access controls, durability, and separate failure-domain placement.

## Schema migrations

The schema version is stored in SQLite's `PRAGMA user_version`. Migrations run
in ascending order inside one exclusive transaction during store
initialization, which happens at application startup. A failed migration rolls
back its DDL and version update; startup fails rather than serving with a
partially migrated schema. Versions newer than this application supports are
rejected.

| Version | Change |
| --- | --- |
| 1 | Create the `simulation_history` table, or recognize the existing unversioned table |
| 2 | Create the newest-first history index |

Existing unversioned databases from the earlier application are upgraded
in-place. The migrations use `IF NOT EXISTS`, validate the expected table
columns, and do not rewrite or delete history records.

Run an explicit pre-deployment migration/readiness check with the same
environment and application version as the service:

```sh
export MARKET_INTELLIGENCE_SQLITE_PATH=/var/lib/market-intelligence/simulation_history.sqlite3
python -c 'import os; from src.market_intelligence.persistence import SQLiteSimulationHistory; store = SQLiteSimulationHistory(os.environ["MARKET_INTELLIGENCE_SQLITE_PATH"]); store.check_ready(); print("database schema is current")'
```

Constructing the store applies pending migrations. Keep a verified backup
before upgrading persistent data.

## Backup and restore procedure

Create a new, non-existing backup file while the application is running:

```sh
python -c 'import os; from src.market_intelligence.persistence import SQLiteSimulationHistory; store = SQLiteSimulationHistory(os.environ["MARKET_INTELLIGENCE_SQLITE_PATH"]); store.backup_to("/secure/backups/simulation_history.sqlite3")'
```

If intentionally replacing an existing backup, specify that explicitly:

```sh
python -c 'import os; from src.market_intelligence.persistence import SQLiteSimulationHistory; store = SQLiteSimulationHistory(os.environ["MARKET_INTELLIGENCE_SQLITE_PATH"]); store.backup_to("/secure/backups/simulation_history.sqlite3", overwrite=True)'
```

For a manual production restore, stop the application and ensure no process
has the database open.
The restore operation checks SQLite integrity, schema version, and required
history schema, copies the backup to a staging file, applies any supported
migrations there, and only then publishes it. Existing database files require
explicit `overwrite=True`; a database with WAL/SHM sidecars is rejected:

```sh
python -c 'import os; from src.market_intelligence.persistence import SQLiteSimulationHistory; store = SQLiteSimulationHistory(os.environ["MARKET_INTELLIGENCE_SQLITE_PATH"], initialize=False); store.restore_from("/secure/backups/simulation_history.sqlite3", overwrite=True); store.check_ready(); print("database restore verified")'
```

Before production restore, preserve the current database with a separate
backup, test the restore against a disposable path, and verify expected history
records. The operation is atomic on the destination filesystem. Automated
verification uses `restore_from` only with a temporary disposable database.

For the Compose deployment, provision both mounted storage destinations with
write access for UID `10001` before starting the service. Scheduled local and
replica backups are written and verified automatically. An operator-triggered
pre-upgrade snapshot can still be created with:

```sh
BACKUP_FILE="/backups/simulation-history-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
docker compose exec -T api python -c \
  'import sys; from src.market_intelligence.persistence import SQLiteSimulationHistory; SQLiteSimulationHistory("/data/simulation_history.sqlite3").backup_to(sys.argv[1])' \
  "$BACKUP_FILE"
```

For a Compose restore, stop the API first and run the restore in a one-off
container against the same persistent volume. The backup must already be
available under `/backups`; preserve the current database separately before
overwriting it:

```sh
docker compose stop api
docker compose run --rm --no-deps api python -c \
  'from src.market_intelligence.persistence import SQLiteSimulationHistory; store = SQLiteSimulationHistory("/data/simulation_history.sqlite3", initialize=False); store.restore_from("/backups/simulation-history-<timestamp>.sqlite3", overwrite=True); store.check_ready()'
docker compose up -d api
docker compose ps
```

Check the `api` health status and application logs after restart. A failed
restore or migration must be treated as a failed deployment; do not remove the
preserved pre-upgrade backup until the restored history has been verified.

SQLite connections wait up to five seconds by default for a busy database;
configure `MARKET_INTELLIGENCE_SQLITE_BUSY_TIMEOUT_SECONDS` to change this
bounded wait. Expired history is never removed by default. To enable automatic
cleanup, explicitly set `MARKET_INTELLIGENCE_RETENTION_DAYS` to a positive
integer. Cleanup runs at the positive
`MARKET_INTELLIGENCE_MAINTENANCE_INTERVAL_SECONDS` interval (one hour by
default), deletes records in a transaction, and does not overlap a preceding
cleanup. See [PLATFORM_OPERATIONS.md](PLATFORM_OPERATIONS.md) for startup
validation and deployment requirements.

## Stored fields

`simulation_history` has a unique UUID primary key, request timestamp,
instrument, timeframe, requested start/end, source and retrieval status,
feature readiness and values, data metadata, individual agent assessments,
combined decision, explanation, and a simulation-only marker. Parameterized
SQL and transaction-scoped writes are used; history queries sort newest-first
and apply a bounded `LIMIT`/`OFFSET`.

The submitted proposal's hypothetical entry, stop, target, and minimum
reward/risk values are **not stored**. They are unnecessary to inspect the
result and are excluded to avoid retaining unnecessary user input. The stored
feature summary and agent outcomes are sufficient to understand the recorded
decision, but not to reproduce the original proposal evaluation. Provider
timeouts and malformed provider results are recorded as unavailable,
rejected, simulation-only outcomes without exposing internal exception
details. Invalid requests rejected before data retrieval are not recorded.

## API

- `GET /market/simulations?limit=20&offset=0` returns a newest-first page and
  total count. `limit` must be 1–100.
- `GET /market/simulations/{simulation_id}` returns one record; malformed or
  unknown UUIDs return `404`.
- `POST /market/simulations/analyze` persists the result and returns its
  `request_id`, which can be used to retrieve the history item.

Storage or retrieval failures return a generic `503` response. Internal
filesystem paths, SQL statements, and database exceptions are not included in
API error responses. Existing `/health`, `/run`, and `/market/features`
contracts are not changed by persistence.

## Scope and limitations

The database contains educational simulation records only. It has no user
accounts, credentials, broker data, live financial data, order records, or
execution functionality. There are no schema migration tools in this
system beyond the ordered SQLite migrations described above.

`docs/POSTGRESQL_SCHEMA.md` remains a separate, unimplemented proposal for a
future market-data schema. It is not used by this SQLite history feature.
