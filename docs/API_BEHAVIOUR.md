# Existing API Behaviour

The repository is organized as a small modular monolith. UAL v2 message helpers are in `src/market_intelligence/messages.py`, agent logic is in `src/market_intelligence/agents.py`, FastAPI routes are in `src/market_intelligence/api.py`, and `app.py` re-exports the application for `uvicorn app:app`. These routes are not a real trading interface and do not create broker orders.

## `GET /health`

Returns:

```json
{"ok": true}
```

No authentication or request body is required for this minimal readiness probe.
Other API routes require role-based bearer credentials only when
`MARKET_INTELLIGENCE_AUTH_ENABLED=true`; authentication is disabled by default
for local dashboard development. Enable it before any non-local deployment.

The response retains this shape when healthy. SQLite readiness is checked for
each health request; unavailable storage returns HTTP `503` with
`{"detail":{"ok":false}}`. `GET /health/operations` provides the detailed
system status, uptime, last successfully persisted analysis, and recent
provider failures while remaining available with a degraded status when
SQLite is unavailable. All responses include an `X-Request-ID` response
header for request correlation.

The application validates operational configuration and checks the database
schema during startup, then stops its optional maintenance task gracefully on
shutdown. See [PLATFORM_OPERATIONS.md](PLATFORM_OPERATIONS.md) for all settings,
retention behavior, API roles, request-size limits, and production deployment
security requirements. Each API route rejects bodies over
`MARKET_INTELLIGENCE_MAX_REQUEST_BYTES`, including chunked requests, before
FastAPI parses the body.

## `GET /market/features`

Returns read-only features calculated from deterministic synthetic candles
configured by the `app.py` application entry point. The supported symbols are
`EUR/USD` and `XAU/USD`; the configured synthetic provider supports the `1m`
and `5m` timeframes. Other values in the shared timeframe enum are not served
by this provider.

Required query parameters are `symbol`, `timeframe`, `start`, and `end`.
`start` and `end` must be timezone-aware ISO 8601 datetimes, and `end` must not
precede `start`. The optional `limit` must be a positive integer.
The application caps requests at 1,000 candle intervals and a 30-day elapsed
date range by default. Both bounds are configurable through
`MarketDataService(max_candles=..., max_date_range=...)`. Oversized requests
return `422` before the provider is called.

The shared `Timeframe` enum contains `1m`, `5m`, `15m`, `1h`, `4h`, and `1d`,
but the configured synthetic provider supports only `1m` and `5m`. Other
enum-valid timeframes return `422` before provider execution.

A successful request returns a UAL v2 `INFORM` message (`v: 2`,
`obj: "market_features"`). The `decision` contains the symbol, timeframe,
`as_of`, RSI and wick features, and a readiness status. The `evidence` array
reports retrieval status, source, candle count, candle data statuses, and
`retrieved_at`. `as_of` is the latest candle timestamp and is distinct from
retrieval time. Decimal feature values are strings; unavailable measurements
are `null`.

The response has this shape (additional UAL v2 metadata fields are included):

```json
{
  "v": 2,
  "act": "INFORM",
  "obj": "market_features",
  "decision": {
    "symbol": "EUR/USD",
    "timeframe": "1m",
    "status": "INSUFFICIENT_HISTORY",
    "as_of": "2026-12-02T10:14:00+00:00",
    "rsi": {
      "value": null,
      "status": "insufficient_history",
      "required_candles": 15,
      "available_candles": 1
    },
    "wick": {
      "upper_wick": "0.01",
      "lower_wick": "0.02",
      "body": "0.12",
      "range": "0.15",
      "upper_wick_ratio": "0.08",
      "lower_wick_ratio": "0.17",
      "body_ratio": "0.80",
      "status": "available"
    }
  },
  "evidence": [{
    "retrieval_status": "success",
    "source": "synthetic",
    "candle_count": 1,
    "data_statuses": ["historical"],
    "retrieved_at": "2026-12-02T10:14:05+00:00"
  }]
}
```

The configured data is deterministic educational simulation data, identified
by source `synthetic` and candle status `historical`. It is not a live market
feed and is not suitable for financial decisions.

Readiness is one of `READY`, `STALE`, `EMPTY`, `INSUFFICIENT_HISTORY`, or
`UNDEFINED`. These data/readiness outcomes are returned in the response with
HTTP `200`; unavailable features are not presented as valid values. The
default synthetic provider returns historical candles, so its normal responses
are not classified as stale by age.

Error status codes are `404` for an unknown instrument, `403` for a disabled
instrument, `422` for invalid query parameters, `503` if the orchestrator is
not configured, `504` for a provider timeout, and `502` for provider failures
or invalid provider data. This endpoint does not invoke voters, create
proposals, or execute orders.

## `POST /market/simulations/analyze`

Evaluates a user-supplied hypothetical proposal against validated features
retrieved by the same `MarketIntelligenceOrchestrator`. It then reuses
`FeatureAgentAdapter` and `FeatureDecisionCoordinator` to run TrendAI, TrapAI,
and RiskAI. The endpoint accepts only the configured EUR/USD and XAU/USD
instruments and provider-supported `1m` and `5m` intervals. `start` and `end`
must be timezone-aware; `end` must not precede `start`. The optional positive
`limit`, candle-count cap, and maximum date range follow the same validation as
`GET /market/features`.

The proposal requires a BUY or SELL side and finite, directionally valid
`entry`, `sl`, and `tp` values. `constraints` may be omitted; if present it
must be an object and `min_rr`, if supplied, must be finite and positive.
Send prices and thresholds as decimal strings to preserve their exact decimal
values. The adapter derives RSI and the adverse-wick assessment from backend
features; caller-supplied feature values are not used.

Example request:

```json
{
  "symbol": "EUR/USD",
  "timeframe": "1m",
  "start": "2026-12-02T10:00:00+00:00",
  "end": "2026-12-02T10:30:00+00:00",
  "limit": 30,
  "proposal": {
    "decision": {
      "side": "BUY",
      "entry": "100",
      "sl": "99",
      "tp": "102"
    },
    "constraints": {"min_rr": "1.5"}
  }
}
```

Successful analysis requests return HTTP `200` with this response structure:

```json
{
  "request_id": "generated-uuid",
  "instrument": "EUR/USD",
  "timeframe": "1m",
  "data": {
    "source": "synthetic",
    "timestamp": "2026-12-02T10:29:00+00:00",
    "retrieved_at": "2026-12-02T10:30:00+00:00",
    "retrieval_status": "success",
    "candle_count": 30,
    "candle_statuses": ["historical", "historical", "..."]
  },
  "feature_readiness": "ready",
  "features": {"status": "READY"},
  "agent_assessments": [
    {"agent": "trend_ai", "status": "evaluated", "vote": 1, "assessment": {}},
    {"agent": "trap_ai", "status": "evaluated", "vote": 1, "assessment": {}},
    {"agent": "risk_ai", "status": "evaluated", "vote": 1, "assessment": {}}
  ],
  "decision": {
    "approved": true,
    "reason": "approved:3/3_votes;risk_ai_approved",
    "simulation_only": true
  },
  "explanation": "No trade was executed.",
  "simulation_only": true
}
```

`features` contains the same calculated feature values/readiness as the feature
endpoint; `data.timestamp` is the latest candle timestamp, while
`data.retrieved_at` records retrieval time. Each agent assessment reports
`not_evaluated` with a null vote when inputs are unavailable or untrusted.
The response excerpt abbreviates the per-candle `candle_statuses` array.
Empty, stale, insufficient-history, or otherwise unavailable feature data
returns a structured HTTP `200` rejection; none can be approved. A successful
response is still only an educational simulation result: no trade is created,
sent, or executed.

Invalid request bodies, proposal prices, timeframes, and configured size/date
limits return `422`; unknown instruments return `404`; disabled instruments
return `403`; missing application configuration returns `503`; provider
timeouts return `504`; provider failures or malformed candle data return
`502`. Unexpected provider sources or non-historical candle statuses fail
closed and cannot produce approval.

Every completed analysis and provider failure is persisted to SQLite before
the endpoint returns. The UUID in `request_id` is the permanent history ID.
Analysis does not store the submitted hypothetical entry, stop, target, or
minimum reward/risk values. It stores the requested time range, synthetic
feature summary, agent assessments, decision, and a sanitized failure or
rejection explanation. The analysis response contract remains unchanged.

## `GET /market/simulations`

Returns simulation history newest-first. `limit` defaults to 20 and must be
between 1 and 100; `offset` defaults to 0 and must be non-negative.

```json
{
  "items": [
    {
      "request_id": "generated-uuid",
      "requested_at": "2026-12-02T10:30:01+00:00",
      "instrument": "EUR/USD",
      "timeframe": "1m",
      "requested_range": {
        "start": "2026-12-02T10:00:00+00:00",
        "end": "2026-12-02T10:30:00+00:00"
      },
      "data": {
        "source": "synthetic",
        "retrieval_status": "success"
      },
      "feature_readiness": "ready",
      "features": {},
      "agent_assessments": [],
      "decision": {
        "approved": true,
        "reason": "approved:3/3_votes;risk_ai_approved",
        "simulation_only": true
      },
      "explanation": "No trade was executed.",
      "simulation_only": true
    }
  ],
  "limit": 20,
  "offset": 0,
  "total": 1
}
```

Each item has the same result fields as the analysis response plus the request
timestamp and requested date range. Invalid pagination returns `422`. If
SQLite is unavailable, the endpoint returns `503` with a generic message that
does not expose filesystem or SQL details.

## `GET /market/simulations/{simulation_id}`

Returns one persisted history item using the same structure as an item in the
list response. Unknown or malformed IDs return `404`. Database errors return
`503` with the same generic message as the list endpoint.

SQLite is configured by `MARKET_INTELLIGENCE_SQLITE_PATH`; by default the
application creates `.local/simulation_history.sqlite3` relative to its
working directory. The schema is initialized automatically. SQLite lock waits
are bounded by `MARKET_INTELLIGENCE_SQLITE_BUSY_TIMEOUT_SECONDS` (5 seconds by
default). See `docs/SIMULATION_HISTORY.md` for storage and backup notes.

### Local smoke test

From the repository root, activate the existing Python environment that has
the project requirements installed (skip activation if it is already active).
For environments stored in `.venv`, activation is:

```sh
source .venv/bin/activate
```

Start the application from that environment:

```sh
export MARKET_INTELLIGENCE_ENVIRONMENT=development
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

In another terminal, use a recent UTC interval and check health:

```sh
START=$(date -u -d '30 minutes ago' '+%Y-%m-%dT%H:%M:%S+00:00')
END=$(date -u '+%Y-%m-%dT%H:%M:%S+00:00')

curl --include http://127.0.0.1:8000/health
```

Request features for both supported symbols:

```sh
curl --get 'http://127.0.0.1:8000/market/features' \
  --data-urlencode 'symbol=EUR/USD' \
  --data-urlencode 'timeframe=1m' \
  --data-urlencode "start=$START" \
  --data-urlencode "end=$END" \
  --data-urlencode 'limit=20'

curl --get 'http://127.0.0.1:8000/market/features' \
  --data-urlencode 'symbol=XAU/USD' \
  --data-urlencode 'timeframe=5m' \
  --data-urlencode "start=$START" \
  --data-urlencode "end=$END" \
  --data-urlencode 'limit=20'
```

Each successful feature request should return HTTP `200` and a UAL v2
`INFORM` response whose evidence identifies the source as `synthetic` and
candle data statuses as `historical`. Stop the local server with `Ctrl+C` in
the terminal running Uvicorn.

To run simulation analysis, POST a valid request body to
`/market/simulations/analyze`. The endpoint can also be exercised with the
documented proposal example above, adjusting its `start` and `end` values to a
valid recent UTC range. Verify the response's `simulation_only` flag is true
and that data evidence identifies synthetic historical candles.

Inspect persisted outcomes:

```sh
curl 'http://127.0.0.1:8000/market/simulations?limit=10&offset=0'
curl 'http://127.0.0.1:8000/market/simulations/<request_id>'
```

## `POST /run`

Accepts a JSON object containing a proposal dictionary:

```json
{
  "proposal": {
    "src": "entry_ai",
    "constraints": {"min_rr": 1.5},
    "decision": {
      "side": "BUY",
      "rsi": 60,
      "trap_wick": false,
      "entry": 100,
      "sl": 99,
      "tp": 102
    }
  }
}
```

The request requires `proposal` to be an object. If the entire `decision` field
is omitted, the legacy voter defaults remain visible in the vote messages:

- RSI defaults to `50`
- side defaults to `BUY`
- trap wick defaults to `false`
- minimum reward/risk defaults to `1.5`

RiskAI still votes NO if entry, stop loss, or take profit are unavailable.
Because no complete proposal was supplied, the decision gate rejects the
simulation even if defaulted TrendAI and TrapAI votes are YES. If a `decision`
object is explicitly supplied,
it must include `side`, `rsi`, `trap_wick`, `entry`, `sl`, and `tp`; prices must
be finite and directionally valid (`sl < entry < tp` for BUY and
`tp < entry < sl` for SELL). `constraints` may be omitted, but if supplied it
must be an object and `min_rr`, when present, must be finite and positive.
Malformed or incomplete explicit proposals are rejected before any voter is
invoked and return three NO vote messages with an `ERROR` outcome.

The response contains three UAL v2 `VOTE` messages and an outcome message:

- Approved proposals return an action `INFORM` message to `simulation_only`.
- Rejected proposals return an action `ERROR` message.

At least two positive votes are required, and RiskAI must vote YES. Approval
records a simulation result only; no trades are executed or transmitted and
the application has no broker integration.

## Voting rules

- `TrendAI`: BUY agrees when RSI is at least 50; SELL agrees when RSI is at most 50.
- `TrapAI`: disagrees when `trap_wick` is true; otherwise agrees.
- `RiskAI`: validates direction-aware finite prices and agrees when the exact Decimal reward/risk ratio is at least `min_rr`. It adds a demo `max_size` of `0.02` when stop distance is 10 or less, otherwise `0.01`.
- `DecisionAI`: approves a simulation with at least two positive votes and uses the smallest size suggested in the votes. It never executes trades.

## Run the test suite

From the repository root, activate the existing environment if needed and run
the tests:

```sh
source .venv/bin/activate
python -m pytest -q
```
