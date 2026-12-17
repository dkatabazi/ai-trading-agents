# Platform Operations and Reliability

## Application lifecycle and health

`uvicorn app:app` validates environment settings, verifies SQLite connectivity
and the history schema during FastAPI startup, then starts optional maintenance.
Startup fails explicitly if settings are invalid or the configured database is
unavailable. Shutdown stops and awaits maintenance before reporting the
application as stopped.

- `GET /health` preserves its healthy response, `{"ok": true}`. It returns
  `503` if SQLite is unavailable or the application is not ready.
- `GET /health/operations` provides API availability, database connectivity,
  lifecycle status, process uptime, the last successfully persisted analysis,
  up to ten provider failures from the last 24 hours, and retention status.
  The endpoint returns `200` with a `degraded` status when SQLite is down so
  operators can still inspect the failure.
- Every response includes `X-Request-ID`. A syntactically valid incoming
  `X-Request-ID` is preserved; otherwise the server generates a UUID.
- HTTP request, provider, startup/shutdown, and maintenance events are logged
  as structured JSON. Failure responses do not include internal exception or
  filesystem details.

The dashboard refreshes its system-status panel every 15 seconds. The
simulation and feature API response contracts are unchanged.

## Configuration

Settings are read and validated at application startup:

| Environment variable | Default | Description |
| --- | --- | --- |
| `MARKET_INTELLIGENCE_ENVIRONMENT` | required | `development`, `test`, or `production`; startup fails if unset or invalid |
| `MARKET_INTELLIGENCE_SQLITE_PATH` | `.local/simulation_history.sqlite3` | SQLite history file path |
| `MARKET_INTELLIGENCE_SQLITE_BUSY_TIMEOUT_SECONDS` | `5` | Maximum wait for SQLite locks before returning a sanitized storage error |
| `MARKET_INTELLIGENCE_RETENTION_DAYS` | unset | Positive integer retention period. Unset means no automatic record deletion |
| `MARKET_INTELLIGENCE_MAINTENANCE_INTERVAL_SECONDS` | `3600` | Positive interval between cleanup runs when retention is enabled |
| `MARKET_INTELLIGENCE_BACKUP_DIRECTORY` | unset outside production | Independently mounted destination for scheduled SQLite snapshots; required in production |
| `MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY` | unset outside production | Existing, separately mounted replica destination; required in production and must not overlap the database or local backup directory |
| `MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS` | `86400` when a destination is configured | Positive interval between verified backups |
| `MARKET_INTELLIGENCE_BACKUP_RETENTION_COUNT` | `7` | Positive number of successful snapshots to retain; the newest verified snapshot is never pruned |
| `MARKET_INTELLIGENCE_AUTH_ENABLED` | `false` | Require role-based bearer API keys; must be `true` in production |
| `MARKET_INTELLIGENCE_API_KEYS` | unset | JSON object mapping 32–256 character API keys to `reader`, `analyst`, or `operator` roles |
| `MARKET_INTELLIGENCE_API_KEYS_FILE` | unset | Read the same JSON object from a mounted secret file; mutually exclusive with `API_KEYS` |
| `MARKET_INTELLIGENCE_RATE_LIMIT_PER_MINUTE` | `120` | Per-client-IP fixed-window request cap |
| `MARKET_INTELLIGENCE_MAX_REQUEST_BYTES` | `1048576` | Maximum body size accepted by each API route; chunked bodies are bounded while buffering |
| `MARKET_INTELLIGENCE_CORS_ORIGINS` | Local Vite origins outside production | JSON array of exact HTTP(S) origins; production requires an explicit list and HTTPS origins |

Malformed numbers, non-positive values, and an in-memory SQLite path are
rejected at startup. Database cleanup uses one transaction, requires an explicit positive retention
value, and runs sequentially so cleanup jobs cannot overlap. Scheduled backups
run immediately after startup and then at the configured interval. The backup
destination must be separate from the live database directory. Only a snapshot
that passes disposable restore verification is sent to the configured replica.
The application reads the replica back and checks byte equality and SQLite
integrity before reporting replication success. A replication failure preserves
local known-good snapshots and skips local retention pruning for that run.
Backup and replication failures and retention errors are reported in operations
health without exposing file paths, credentials, or exception messages.

## Production deployment

The repository now provides a platform-neutral Docker Compose deployment.
Its supported topology is **one API container, one Uvicorn worker, and a
durable local SQLite volume on one host**. Compose binds the API only to
`127.0.0.1:8000`, runs it as a non-root user with a read-only root filesystem,
mounts persistent database and backup storage, and includes a readiness
healthcheck. It is deliberately not a horizontally scalable deployment.

Production startup requires `MARKET_INTELLIGENCE_ENVIRONMENT=production`,
authentication enabled with at least one valid API key, an explicit absolute
SQLite path, and an explicit CORS list containing only HTTPS origins (or an
empty list for same-origin/non-browser clients). An unset environment mode is
a startup error. The Compose configuration sets these production safeguards
and reads API keys from a Docker secret file. SQLite migrations run
transactionally at startup; take and verify a backup before updating the
image. Startup fails instead of serving on invalid configuration, unavailable
storage, or a failed migration.

Prepare host-side secrets, a local backup destination, and a replica directory
that is already mounted from a separate failure domain before starting the
service. The application never creates a missing replica directory; replication
fails closed until the external mount is available. Then launch the service:

```sh
sudo install -d -o 10001 -g 10001 -m 0700 /var/backups/market-intelligence
export MARKET_INTELLIGENCE_API_KEYS_FILE=/secure/market-intelligence/api-keys.json
export MARKET_INTELLIGENCE_BACKUP_DIRECTORY=/var/backups/market-intelligence
export MARKET_INTELLIGENCE_BACKUP_REPLICA_HOST_DIRECTORY=/mnt/remote-backups/market-intelligence
export MARKET_INTELLIGENCE_CORS_ORIGINS='[]'
docker compose up --build -d
docker compose ps
curl --fail http://127.0.0.1:8000/health
```

The secret file must contain a JSON object mapping each strong random key to
its role. Keep it outside the repository and readable only by the deployment
operator. Create the local backup directory before starting Compose and grant
the container UID `10001` write access to both mounted destinations. Mount the
replica path from storage in a separate failure domain before starting Compose.
Compose refuses to create a missing replica host path, and the application
fails replication if its configured destination is unavailable. The
application cannot determine whether an existing host path is genuinely remote.
Compose configures daily backups and keeps seven verified local snapshots by
default; override
`MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS` and
`MARKET_INTELLIGENCE_BACKUP_RETENTION_COUNT` to change those policies. The
replica filesystem adapter is provider-neutral: managed filesystem gateways or
mounts can supply the remote storage without a cloud SDK or provider credentials
in the application. Provider-specific authentication belongs in the mount or
gateway configuration, not application logs or health responses. The named
SQLite volume persists across container replacement, but not host loss.
Do not run `docker compose down --volumes`; that command deletes the named
database volume.
Detailed backup, restore, and migration procedures are in
[SIMULATION_HISTORY.md](SIMULATION_HISTORY.md).

Terminate TLS at a maintained host-level reverse proxy or managed edge. Keep
the API port private/loopback-only; route the dashboard and API through the
same HTTPS origin where possible. Configure the edge with modern TLS, automatic
certificate renewal, request-size limits, per-client rate limiting, and HSTS
after verifying the entire site is HTTPS. The application does not trust
forwarded client-IP headers; when traffic passes through a proxy, its
in-process limiter sees the proxy address and acts as an additional aggregate
cap. Do not expose the container port directly to the internet. The static
dashboard has no user login/session integration and must not receive an API key
in a browser bundle; an identity-aware gateway or server-side session layer
is required before exposing protected dashboard features to end users.

Do not increase Uvicorn workers or run multiple API replicas with this
topology: the rate limiter is process-local, and SQLite on a shared/network
filesystem is not a supported multi-instance database. A future scaled
topology must use a supported shared database (the PostgreSQL document is
only a proposal today) and a shared rate-limit backend before enabling
multiple workers/instances.

Monitor `/health` for liveness/readiness. Poll `/health/operations` from a
private monitoring client using an operator credential; alert on degraded
status, database disconnection, provider failures, and maintenance errors.
Also alert when `backup.last_status` is `failed` or `interrupted`, when no
recent `backup.last_success_at` exists, or when `backup.retention_error` is
non-null. Backup status is persisted in `backup-status.json` on the backup
destination and exposed in operations health. Interrupted temporary snapshot
and restore-verification files are cleaned before the next backup attempt.
When replication is enabled, alert unless
`backup.replication.last_status` is `success`, and monitor
`backup.replication.last_success_at` for freshness. Replication failures retain
local snapshots and suppress pruning until a replication succeeds.
Forward structured stdout logs and request IDs to centralized log storage.
The application does not currently export Prometheus metrics. Do not expose
operational health publicly. The deployment remains synthetic-data-only and
does not add broker access, live trading, or order execution.

GitHub Codespaces remains a development environment, not a permanent hosting
solution.

The application continues to use synthetic data only. This milestone adds no
external financial feeds, broker connections, automated trading, or live
execution.

## API security

Local development must explicitly set
`MARKET_INTELLIGENCE_ENVIRONMENT=development`; authentication remains disabled
so the existing dashboard continues to work. Its default CORS allowlist is
limited to the local Vite origins and API responses include
`Cache-Control: no-store` and basic browser-hardening headers. Do not bind
this unauthenticated configuration to a public interface. Production mode
fails closed unless bearer authentication and other production settings are
present.
Credentials are supplied through environment configuration or a mounted secret
file; values are hidden from settings representations and never written to
application logs.
Roles are hierarchical:

- `reader`: market features and persisted simulation-history reads.
- `analyst`: reader access plus `POST /run` and
  `POST /market/simulations/analyze`.
- `operator`: analyst access plus `GET /health/operations`.

`GET /health` remains unauthenticated as a minimal readiness probe; it does not
reveal database error details. `GET /health/operations` requires an operator
when auth is enabled. Requests without valid credentials receive `401` with a
generic detail; insufficient roles receive `403`.

For local development, set the mode explicitly before starting Uvicorn:

```sh
export MARKET_INTELLIGENCE_ENVIRONMENT=development
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

For production, generate role-specific keys with a cryptographically secure
generator (for example, `openssl rand -hex 32`) and provide them through a
secret manager or a mounted JSON secret file. Avoid command-line arguments,
shell history, source files, and `VITE_*` variables for credential values.
The JSON object format is `{"<generated-key>":"analyst"}`; configure separate
reader, analyst, and operator credentials rather than distributing an operator
key.

### API-key rotation

Keys are loaded at process startup. To rotate without an intentional
credential gap, create a new key and update the secret object to contain both
the old and new key mapped to the required role. Deploy/recreate the API,
verify a request with the new key, migrate clients, then remove the old key
from the secret and recreate the API again. Confirm the old key now receives
`401`. Restrict access to secret versions and securely retire the old value.
For the Compose deployment, replace the host secret file and run
`docker compose up -d --force-recreate api` after each secret update. Do not
log or print secret contents during rotation.

Send credentials using `Authorization: Bearer <api-key>`. Never put an
operator key in frontend source or a `VITE_*` build variable: browser bundles
are public. A production dashboard needs a user-facing identity/session
integration or a network-restricted trusted gateway. That identity integration
is not included here.

The fixed-window rate limiter uses the socket peer IP, does not trust
forwarded-IP headers, caps in-memory client buckets, and is local to each
application worker. The supported Compose topology uses one worker; for
multiple workers or instances, add a shared rate-limit service and configure
the trusted-proxy boundary before relying on a global/per-client quota. CORS
only emits allow-origin headers for exact configured origins, allows no
credentials, and rejects wildcard origins and unapproved preflight
methods/headers. Keep `MARKET_INTELLIGENCE_CORS_ORIGINS` narrowly scoped.
