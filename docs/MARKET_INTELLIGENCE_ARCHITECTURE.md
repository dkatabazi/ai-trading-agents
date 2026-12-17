# Market Intelligence Architecture

## 1. Project overview

The Market Intelligence subsystem is a small Python modular monolith for
retrieving normalized market candles, calculating provider-independent
features, and evaluating simulation proposals. Its market-data path is
read-only. Its voting components produce simulation decisions only; they do
not place orders or connect to a broker.

The design separates provider access, data validation, feature calculation,
orchestration, feature-to-agent adaptation, voting, and HTTP presentation.
This keeps the domain code testable with mocked providers and avoids coupling
calculation rules to FastAPI.

There is no project-level README in the repository at the time of writing.
Existing related documentation is in
[API_BEHAVIOUR.md](./API_BEHAVIOUR.md) and
[MARKET_DATA_PROVIDERS.md](./MARKET_DATA_PROVIDERS.md).

## 2. Architecture overview

| Component | Responsibility |
|---|---|
| `MarketDataProvider` | A read-only structural protocol. Providers declare a non-empty `supported_timeframes` collection, a boolean `provides_continuous_data`, and a `provider_code`; `get_historical_candles(...)` returns normalized `MarketCandle` values. The configured implementation is synthetic; no network provider is implemented. |
| `MarketDataService` | Validates provider capabilities, instrument, timeframe, time range and limit; calls the provider; validates and normalizes candles, ordering, duplicates and claimed continuity; computes retrieval status; and returns `MarketDataResult` with source and retrieval time. |
| `FeatureCalculator` | Calculates RSI(14) using Wilder smoothing and wick/body/range features using Decimal arithmetic. It preserves retrieval and data-quality metadata and does not mutate candles. |
| `MarketIntelligenceOrchestrator` | Validates a `MarketFeatureRequest` against its injected `InstrumentCatalogue`, retrieves candles through `MarketDataService`, then calculates a `FeatureSet`. It requires the service and calculator to use the same catalogue instance. |
| `FeatureAgentAdapter` | Maps a `FeatureSet` and a proposal into `AgentFeatureInputs`. It assigns readiness, maps RSI and a side-aware adverse wick, and keeps proposed risk levels separate. It does not invoke voters. |
| `FeatureDecisionCoordinator` | Validates readiness and proposals, invokes the three feature-flow voters, validates their votes, and returns a strict `FeatureDecisionResult`. It is separate from the legacy `DecisionAI`. |
| API layer | `src/market_intelligence/api.py` exposes `/health`, `/run`, and `/market/features`. The feature endpoint calls the orchestrator and serializes its calculated data as UAL v2. It does not call `FeatureAgentAdapter` or `FeatureDecisionCoordinator`. |

The compatibility entry point [app.py](../app.py) re-exports the FastAPI
application. Instrument definitions, supported timeframes, and the catalogue
are in [instruments.py](../src/market_intelligence/instruments.py).

## 3. Component interaction

### Component diagram

```mermaid
flowchart LR
    Client --> API["FastAPI API"]
    API -->|GET /market/features| Orchestrator["MarketIntelligenceOrchestrator"]
    Orchestrator --> Catalogue["InstrumentCatalogue"]
    Orchestrator --> Service["MarketDataService"]
    Service --> Provider["MarketDataProvider protocol"]
    Provider -->|MarketCandle sequence| Service
    Service -->|MarketDataResult| Calculator["FeatureCalculator"]
    Calculator -->|FeatureSet| Orchestrator
    Orchestrator -->|FeatureSet| API
    API -->|UAL v2 INFORM| Client

    Features["FeatureSet"] -. "separate caller supplies features and proposal" .-> Adapter["FeatureAgentAdapter"]
    Proposal["Simulation proposal"] -.-> Adapter
    Adapter -->|AgentFeatureInputs| Coordinator["FeatureDecisionCoordinator"]
    Coordinator --> TrendAI
    Coordinator --> TrapAI
    Coordinator --> RiskAI
    Coordinator -->|FeatureDecisionResult| DecisionCaller["Feature-flow caller"]
```

The lower decision flow is a set of independently usable components, not a
continuation of `GET /market/features`. No current API route connects the
adapter or coordinator to an HTTP decision request. `/run` instead uses the
legacy voting path described below.

### Market-feature request sequence

```mermaid
sequenceDiagram
    actor Client
    participant API as FastAPI API
    participant Orchestrator as MarketIntelligenceOrchestrator
    participant Catalogue as InstrumentCatalogue
    participant Service as MarketDataService
    participant Provider as MarketDataProvider
    participant Calculator as FeatureCalculator

    Client->>API: GET /market/features?symbol=...&timeframe=...&start=...&end=...
    API->>API: Validate query values and timezone-aware range
    API->>Orchestrator: get_features(MarketFeatureRequest)
    Orchestrator->>Catalogue: get_by_symbol(symbol)
    Orchestrator->>Service: get_historical_candles(instrument, timeframe, range, limit)
    Service->>Provider: get_historical_candles(...)
    Provider-->>Service: MarketCandle sequence
    Service->>Service: Validate candles and determine SUCCESS / EMPTY / STALE
    Service-->>Orchestrator: MarketDataResult
    Orchestrator->>Calculator: calculate(result, instrument, timeframe)
    Calculator-->>Orchestrator: FeatureSet
    Orchestrator-->>API: FeatureSet
    API->>API: Map readiness and serialize Decimal values
    API-->>Client: UAL v2 INFORM
```

Provider errors do not become successful feature responses: the route returns
an HTTP error instead. The adapter and decision coordinator are not called in
this sequence.

## 4. Data contracts

### Market candles and retrieval results

`MarketCandle` is a frozen dataclass in
[providers.py](../src/market_intelligence/providers.py), with fields:

- `symbol: str`
- `timeframe: Timeframe`
- `timestamp: datetime`
- `open`, `high`, `low`, `close: Decimal`
- `volume: Decimal | None`
- `source: str`
- `data_status: DataStatus`

The supported `DataStatus` values are `LIVE`, `DELAYED`, and `HISTORICAL`.
Construction validates finite prices and volume, non-negative volume,
consistent OHLC bounds, supported timeframe and status, and a timezone-aware
timestamp. Timestamps are normalized to UTC.

`MarketDataProvider` also requires a non-empty `provider_code`, a non-empty
`supported_timeframes` collection, and a boolean `provides_continuous_data`
declaration. The service rejects configuration missing these capabilities.
Every provider response must be ordered chronologically with unique candle
timestamps. If continuity is declared, consecutive returned timestamps must
be exactly one timeframe apart. `volume` is optional; the remaining candle
fields are required.

`MarketDataResult` is defined in
[market_data_service.py](../src/market_intelligence/market_data_service.py):

- `candles: tuple[MarketCandle, ...]`
- `source: str`
- `status: RetrievalStatus`
- `retrieved_at: datetime`

`RetrievalStatus` is `SUCCESS`, `EMPTY`, or `STALE`.

### FeatureSet

The frozen feature DTOs are in
[feature_calculator.py](../src/market_intelligence/feature_calculator.py):

- `FeatureSet`: `symbol`, `timeframe`, `as_of`, `retrieved_at`, `rsi`, `wick`,
  and `quality`.
- `FeatureValue`: `value: Decimal | None`, `status`, `required_candles`, and
  `available_candles`.
- `WickFeatures`: upper/lower wick, body, candle range, the three corresponding
  ratios, and status. Values and ratios are `Decimal | None`.
- `DataQuality`: retrieval status, provider source, candle count, and the
  original candles' `DataStatus` values.

RSI uses period 14 and requires 15 closing prices. Fewer candles produce
`value=None` with `INSUFFICIENT_HISTORY`; flat, all-gain, and all-loss series
produce RSI 50, 100, and 0 respectively. Further price changes are included
using Wilder smoothing. Wick features use the latest candle and can be
available with just one candle. A zero-range candle has undefined ratios
(`None`). Decimal calculations use a local 28-digit, half-even context.

`as_of` is the latest candle timestamp (or `None` for no candles).
`retrieved_at` is the service retrieval time; the two timestamps have
different meanings.

### FeatureReadiness and AgentFeatureInputs

Both are in [agent_adapter.py](../src/market_intelligence/agent_adapter.py).
`FeatureReadiness` has `READY`, `STALE`, `EMPTY`, `INSUFFICIENT_HISTORY`, and
`UNDEFINED` values. Its serialized enum values are lowercase; the feature API
uses the uppercase enum member name for the top-level status.

`AgentFeatureInputs` contains:

- `readiness: FeatureReadiness`
- `trend_proposal: dict[str, Any] | None`
- `trap_proposal: dict[str, Any] | None`
- `risk_proposal: dict[str, Any] | None`

The adapter sets all three proposals to `None` unless retrieval and required
features are ready. When ready, TrendAI receives side and calculated RSI;
TrapAI receives side and a derived `trap_wick` boolean; RiskAI receives the
proposal's `entry`, `sl`, `tp`, and constraints. The adapter does not invent
the wick threshold: its constructor requires an explicit finite `Decimal`
threshold greater than 0 and no greater than 1.

### Decision results

The feature-flow result types in
[feature_decision.py](../src/market_intelligence/feature_decision.py) are:

- `VoterResult(source: str, result: Any)`, preserving a voter's result.
- `FeatureDecisionResult(approved: bool, reason: str,
  voter_results: tuple[VoterResult, ...])`.

These are Python results, not an HTTP response type. The current API does not
serialize them.

### UAL v2 feature response

The API constructs messages with `ual2_make` from
[messages.py](../src/market_intelligence/messages.py). The complete message
fields are `v`, `id`, `src`, `dst`, `act`, `obj`, `conf`, `goal`,
`constraints`, `evidence`, `rule`, `decision`, `trace`, and `ts`.

For `/market/features`, the message uses `act="INFORM"` and
`obj="market_features"`. `decision` contains:

- `symbol`, `timeframe`, top-level `status`, and `as_of`.
- `rsi`: `value`, `status`, `required_candles`, `available_candles`.
- `wick`: `upper_wick`, `lower_wick`, `body`, `range`, both wick ratios,
  `body_ratio`, and `status`.

Decimal fields are strings when present and `null` when unavailable. The
single `evidence` item contains `retrieval_status`, `source`, `candle_count`,
`data_statuses`, and `retrieved_at`. The message timestamp `ts` is separately
generated by the UAL helper (in its configured Uganda timezone). The response
does not include the original candle series.

## 5. Data quality and error handling

### Retrieval and feature statuses

`MarketDataService` assigns:

- `SUCCESS` when candles are returned and no stale live/delayed data is found.
- `EMPTY` when the provider returns no candles.
- `STALE` when the newest `LIVE` or `DELAYED` candle is more than
  `stale_after` old relative to `retrieved_at`. The default threshold is five
  minutes; a candle exactly at the threshold is not stale. `HISTORICAL` candles
  are not stale solely because their timestamps are old.

The calculator preserves retrieval status as `DataQuality.retrieval_status`.
For `STALE`, it returns no RSI or wick measurements and marks them stale. For
`EMPTY`, it returns no measurements and marks the feature data insufficient.
For a successful retrieval with too few closes, RSI is unavailable with
`INSUFFICIENT_HISTORY`, while one-candle wick calculations may still be
available.

The adapter maps retrieval/feature conditions to readiness as follows:

| Condition | Readiness |
|---|---|
| Stale retrieval or stale feature | `STALE` |
| Empty retrieval | `EMPTY` |
| RSI or required feature history insufficient | `INSUFFICIENT_HISTORY` |
| Successful retrieval and required values available and valid | `READY` |
| Undefined status, absent object/value, invalid value, or unrecognized retrieval status | `UNDEFINED` |

The feature API applies the corresponding checks when constructing its
top-level status. Neither the adapter nor the decision coordinator turns
non-ready inputs into a vote: the adapter makes the proposals unavailable and
the coordinator rejects every readiness other than `READY` without invoking
voters.

### Validation, preservation, and HTTP errors

The service validates candle type, symbol, timeframe, inclusive request range,
future timestamps, candle fields, response count, strict chronological ordering
and duplicate timestamps. Providers that declare
`provides_continuous_data=True` must return
consecutive candles exactly one timeframe apart; missing or overlapping
intervals are rejected. The synthetic provider makes this claim. Providers
whose history may be sparse declare `False`. The calculator independently
rejects mixed symbols or timeframes, duplicate timestamps, and out-of-order
candles. The service and calculator do not sort or rewrite historical values;
`MarketCandle` instances are immutable and timestamps are normalized to UTC.
Malformed provider data raises `InvalidMarketDataError` and cannot become a
successful feature result. The calculator carries the result's
`retrieved_at`, source, retrieval status, candle count, and data statuses
forward.

The current `/market/features` mappings are:

| Condition | HTTP status |
|---|---:|
| Missing or invalid query parameters; naive timestamps; reversed range | 422 |
| Unknown instrument | 404 |
| Disabled instrument | 403 |
| No configured orchestrator/provider | 503 |
| Provider `TimeoutError` | 504 |
| Invalid provider candle data | 502 |
| Other exceptions during retrieval/calculation | 502 |

Failures are not converted into `INFORM` messages with successful-looking
features. The route logs provider-data and general request failures and raises
an HTTP error.

## 6. Decision architecture

### Voter responsibilities

The existing voters in [agents.py](../src/market_intelligence/agents.py) are
used by both the legacy `/run` path and, when explicitly supplied, the feature
decision coordinator:

- `TrendAI.vote(proposal)` reads `decision.side` and RSI. It votes YES for BUY
  with RSI at least 50 or SELL with RSI at most 50. Its legacy input defaults
  are not used to bypass the feature coordinator's validation.
- `TrapAI.vote(proposal)` reads the boolean `decision.trap_wick`; it votes NO
  when the flag is true.
- `RiskAI.vote(proposal)` reads `entry`, `sl`, `tp`, and `constraints.min_rr`.
  It requires finite, directionally valid prices (BUY: `sl < entry < tp`;
  SELL: `tp < entry < sl`) and compares the exact Decimal reward/risk ratio to
  the minimum. The existing voter also returns a demo `max_size` suggestion;
  this is not an order size sent to a broker.

### Feature adapter

`FeatureAgentAdapter` requires both available RSI and the side-relevant wick
ratio before generating any voter proposals. Its adverse-wick policy is:

- BUY: use `upper_wick_ratio`.
- SELL: use `lower_wick_ratio`.

The adapter sets `trap_wick` when the selected ratio is greater than or equal
to `minimum_adverse_wick_ratio`. The threshold is supplied by the caller; the
repository does not define a universal default. RSI and wick-derived inputs
are kept separate from RiskAI's proposed entry, stop loss, take profit, and
constraints.

### FeatureDecisionCoordinator

`FeatureDecisionCoordinator.decide(inputs)` rejects non-`READY` inputs or
incomplete/malformed proposals, including invalid RiskAI inputs, before
invoking voters. When all required proposals are valid, it invokes TrendAI,
TrapAI, and RiskAI once each. It rejects duplicate or unexpected voter
sources, missing results, missing/unavailable votes, and votes that are not
exact integer `0` or `1` values (booleans are rejected). Voter exceptions
propagate; they are not converted into approval.

Approval requires **RiskAI vote 1** and **at least two YES votes out of three**.
The result preserves all voter results when voters have run and provides an
explanatory reason. `STALE`, `EMPTY`, `INSUFFICIENT_HISTORY`, and `UNDEFINED`
cannot produce an approved result because they are rejected before voting.

### Legacy DecisionAI

`DecisionAI.decide(votes, proposal)` remains a separate legacy path. It counts
at least two valid positive votes and does not impose the feature coordinator's
mandatory RiskAI rule on its own. The `/run` API boundary additionally requires
a YES from RiskAI before using the `DecisionAI` result. It does not fetch
market data. A complete,
validated explicit decision is required for approval. An omitted
`decision` field retains the existing safe voter defaults in the vote messages,
but the API rejects the incomplete proposal rather than approving it. An
explicitly malformed or incomplete decision or invalid constraints are also
rejected before voting; below-threshold risk proposals also cannot be approved.
The feature coordinator is not wired into `/run` or `/market/features`.

## 7. API contract

### `GET /market/features`

Implemented by `market_features` in
[api.py](../src/market_intelligence/api.py). Required query parameters:

- `symbol`: catalogue symbol, e.g. `EUR/USD`.
- `timeframe`: one of `1m`, `5m`, `15m`, `1h`, `4h`, or `1d`.
- `start`, `end`: ISO 8601 datetimes with timezones; `end` must be on or after
  `start`.

Optional:

- `limit`: positive integer; omitted means no provider limit is passed.

The route obtains a `MarketIntelligenceOrchestrator` from
`app.state.market_intelligence_orchestrator` through
`get_market_intelligence_orchestrator`. The compatibility entry point
[`app.py`](../app.py) configures the deterministic synthetic provider, service,
calculator and orchestrator for EUR/USD and XAU/USD. It supports `1m` and
`5m`; other enum timeframes return `422` before provider execution. Importing
the modular API alone without an orchestrator still returns `503`.

On success, the response is the UAL v2 `INFORM` feature message described
above. It preserves timestamps as ISO strings, emits Decimal values as strings,
and includes retrieval source/status/count/data statuses and retrieval time.
Unavailable values remain `null`; they are not substituted with fabricated
indicator values.

### Existing endpoints

- `GET /health` continues to return `{"ok": true}`.
- `POST /run` continues to accept `{"proposal": {...}}`, return three UAL v2
  `VOTE` messages and an `INFORM` or `ERROR` outcome message, and use the
  legacy `DecisionAI`. It is simulation-only and is not connected to the
  market-data flow.

## 8. Testing strategy

The tests use `pytest`, deterministic clocks, mocked providers, and the actual
synthetic application composition; they do not depend on external data.

- **Unit contracts and calculations:** `tests/test_providers.py`,
  `tests/test_market_data_service.py`, and
  `tests/test_feature_calculator.py` cover candle validation, retrieval
  statuses, stale thresholds, Wilder RSI, wick arithmetic, Decimal precision,
  insufficient history, and immutability.
- **Orchestration:** `tests/test_market_intelligence.py` covers metadata and
  historical-candle preservation, unknown/disabled instruments, catalogue
  consistency, and provider error propagation.
- **Adapter:** `tests/test_agent_adapter.py` covers readiness, missing values,
  insufficient history, BUY/SELL adverse-wick mapping, and the explicit
  threshold.
- **Feature decision gate:** `tests/test_feature_decision.py` covers non-ready
  inputs, missing and malformed proposals, a real adapter-to-voter approval
  flow, invocation counts, duplicate sources, malformed or unavailable votes,
  RiskAI rejection, and the two-of-three rule.
- **API and message compatibility:** `tests/test_api.py` covers `/health`,
  `/run`, market-feature response serialization, request validation, missing
  provider configuration, instrument errors, provider failures, and the
  synthetic `app:app` integration for both supported timeframes and symbols.
  `tests/test_messages.py` covers the UAL v2 message fields.

Run the full suite from the repository root with the project environment
active:

```sh
source .venv/bin/activate
python -m pytest -q
```

Focused persistence and API validation can be run with
`python -m pytest tests/test_persistence.py tests/test_api.py -q`. The latest
focused run passed **81 tests**. The full suite passed **297 tests**. Both runs
reported one existing Starlette `TestClient` deprecation warning. These are
results from this verification run, not permanent guarantees.

## 9. Limitations and future improvements

- The only concrete provider is deterministic synthetic data. No external
  market-data adapter, network client, or provider credentials are implemented.
  The compatibility entry point configures the orchestrator; the modular API
  requires host configuration.
- The feature API reports calculated features; it does not call
  `FeatureAgentAdapter` or `FeatureDecisionCoordinator`. The separate
  `POST /market/simulations/analyze` route uses both and returns a
  simulation-only decision.
- `/run` remains on the legacy proposal/voting path and does not fetch market
  features. It validates explicit proposals before voting. Feature-backed
  analysis does not alter its contract.
- Simulation-analysis outcomes are stored in local SQLite by
  `SQLiteSimulationHistory`. The submitted hypothetical proposal prices are
  intentionally not persisted; the saved feature summary and agent results
  cannot reproduce the original user proposal.
- The system has no broker connection, live order placement, or live-trading
  capability. It is not a production-readiness or investment-suitability
  claim.
- The PostgreSQL market-data schema remains a proposal and is not used by the
  application. See `docs/SIMULATION_HISTORY.md` for the implemented SQLite
  history store.

Potential future work, not implemented here:

1. Select and implement a licensed, read-only provider adapter.
2. Add host-level configuration and lifecycle management for the provider and
   injected orchestrator.
3. Add operational policies for caching, rate limits, observability, and
   provider-specific timeout/error classification.

## 10. Architecture decisions

- **Dependency injection:** providers, service clocks, catalogues, calculators,
  and coordinator voters can be replaced with mocks or deterministic
  implementations. Provider timeframe and continuity capabilities are
  explicit; the orchestrator enforces that its service and calculator share
  the same catalogue instance.
- **Separation of concerns:** provider contracts and validation are separate
  from feature math; orchestration is separate from FastAPI; feature adaptation
  is separate from voter decisions; API serialization is not an execution
  layer.
- **Fail-closed feature decisions:** unavailable or non-ready features never
  produce proposals, and incomplete proposals or invalid votes cannot be
  approved.
- **Explicit readiness:** retrieval status, feature status, and adapter
  readiness remain distinct so that empty, stale, insufficient, and undefined
  data are not mistaken for valid values.
- **Backward compatibility:** `/health`, `/run`, UAL v2 message fields, and
  legacy `DecisionAI` behavior remain separate from the new read-only feature
  endpoint and feature-backed coordinator.
- **Simulation-only scope:** voter results and approval are educational
  simulation decisions. No component in this flow submits orders or connects
  to a broker.
