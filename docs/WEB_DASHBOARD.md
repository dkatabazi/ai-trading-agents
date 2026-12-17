# Web Dashboard Foundation

The React dashboard in `frontend/` consumes the FastAPI `/health`,
`/market/features`, and `/market/simulations/analyze` endpoints. It lets users
select EUR/USD or XAU/USD and the provider-supported `1m` or `5m` timeframe.
Displayed feature values and simulated agent assessments come from the API; the
browser does not recalculate features or synthesize market values.

The configured application returns deterministic synthetic candles with
`source: synthetic` and `data_status: historical`. This is educational,
simulation-only data and is not a live feed. The milestone has no chart because
the feature endpoint does not return candle OHLC series, so there is no
candlestick chart. The simulation form requires user-entered hypothetical
entry, stop, and target prices. It displays the three agent assessments and the
coordinator's simulated decision. Results are saved in local SQLite and listed
in the dashboard's paginated history section; selecting a row retrieves its
full stored result from the history API. No background jobs are used.

## Local development

Use two terminals from the repository root.

Terminal 1 — activate the existing Python environment and start FastAPI:

```sh
source .venv/bin/activate
export MARKET_INTELLIGENCE_ENVIRONMENT=development
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Terminal 2 — install frontend dependencies once, then start Vite:

```sh
npm --prefix frontend install
npm --prefix frontend run dev
```

Open the local address printed by Vite (normally `http://127.0.0.1:5173`).
Vite proxies `/health` and `/market` requests to the local backend at
`http://127.0.0.1:8000`. Stop each process with Ctrl+C in its terminal.

## Checks

Run frontend component tests and create a production bundle:

```sh
npm --prefix frontend test
npm --prefix frontend run build
```

Run backend tests from the activated Python environment:

```sh
python -m pytest -q
```

The frontend validates UAL v2 feature response identity, simulation response
identity, selected instrument/timeframe, synthetic source, historical statuses,
retrieval metadata, and feature-value shapes. Loading, empty, API-error, and
unavailable-health states are presented without inventing measurements.

## Scope and next integration points

This is a local development dashboard, not a deployed service. The feature API
supplies summary values rather than candles. Simulation history is stored
locally without hypothetical entry/stop/target prices; the result is therefore
not sufficient to reproduce the original proposal. It has no user account or
session integration; local development keeps API authentication disabled for
dashboard compatibility. The API supports environment-configured bearer roles,
which must be enabled for deployments, but the static dashboard has no safe
place to store or send a privileged API key. Do not treat synthetic output as
suitable for financial decisions. No broker, account, live data, or order
execution integration is present. See `docs/PLATFORM_OPERATIONS.md` for API
security settings and `docs/SIMULATION_HISTORY.md` for database configuration
and retention details.
