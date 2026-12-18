
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from app import app as compatibility_app, market_intelligence_orchestrator
from src.market_intelligence.api import app
from src.market_intelligence.feature_calculator import FeatureCalculator
from src.market_intelligence.instruments import (
    INSTRUMENTS,
    Instrument,
    InstrumentCatalogue,
    InstrumentCategory,
)
from src.market_intelligence.market_data_service import MarketDataService
from src.market_intelligence.orchestration import (
    MarketFeatureRequest,
    MarketIntelligenceOrchestrator,
)
from src.market_intelligence.persistence import (
    SQLiteSimulationHistory,
    SimulationHistoryError,
)
from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    MarketDataProvider,
    Timeframe,
)

client = TestClient(app)


@pytest.fixture
def isolated_history_store(tmp_path):
    previous_store = app.state.simulation_history_store
    store = SQLiteSimulationHistory(tmp_path / "api-history.sqlite3")
    app.state.simulation_history_store = store
    yield store
    app.state.rate_limit_buckets.clear()
    app.state.simulation_history_store = previous_store


def valid_proposal():
    return {
        "src": "entry_ai",
        "decision": {
            "side": "BUY",
            "rsi": 60,
            "trap_wick": False,
            "entry": 100,
            "sl": 99,
            "tp": 102
        },
        "constraints": {
            "min_rr": 1.5
        }
    }


def test_health_endpoint():
    with TestClient(app) as lifecycle_client:
        response = lifecycle_client.get("/health")
        paper_engine = lifecycle_client.app.state.paper_trading_engine
        paper_account = lifecycle_client.app.state.paper_account_store.get_account()

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert paper_engine.store.get_account().account_id == paper_account.account_id
    assert paper_account.cash_balance == Decimal("10000.00")
    assert lifecycle_client.app.state.recoverable_paper_cycles == ()


def test_app_entrypoint_reexports_modular_application():
    assert compatibility_app is app
    assert (
        compatibility_app.state.market_intelligence_orchestrator
        is market_intelligence_orchestrator
    )
    assert isinstance(
        compatibility_app.state.simulation_history_store,
        SQLiteSimulationHistory,
    )


@pytest.mark.parametrize("symbol", ("EUR/USD", "XAU/USD"))
@pytest.mark.parametrize(
    "timeframe",
    (Timeframe.MINUTE_1, Timeframe.MINUTE_5),
)
def test_entrypoint_serves_synthetic_market_features(symbol, timeframe):
    entrypoint_client = TestClient(compatibility_app)
    now = datetime.now(UTC)
    response = entrypoint_client.get(
        "/market/features",
        params={
            "symbol": symbol,
            "timeframe": timeframe.value,
            "start": (now - timedelta(hours=3)).isoformat(),
            "end": now.isoformat(),
            "limit": 20,
        },
    )

    assert response.status_code == 200
    message = response.json()
    assert message["v"] == 2
    assert message["act"] == "INFORM"
    assert message["obj"] == "market_features"
    assert message["decision"]["symbol"] == symbol
    assert message["decision"]["timeframe"] == timeframe.value
    assert message["decision"]["status"] == "READY"
    assert message["decision"]["as_of"] is not None
    assert datetime.fromisoformat(
        message["decision"]["as_of"]
    ).utcoffset() is not None

    rsi = message["decision"]["rsi"]
    assert rsi["status"] == "available"
    assert Decimal("0") <= Decimal(rsi["value"]) <= Decimal("100")
    wick = message["decision"]["wick"]
    assert wick["status"] == "available"
    for ratio_field in (
        "upper_wick_ratio",
        "lower_wick_ratio",
        "body_ratio",
    ):
        assert Decimal("0") <= Decimal(wick[ratio_field]) <= Decimal("1")

    evidence = message["evidence"][0]
    assert evidence["source"] == "synthetic"
    assert 15 <= evidence["candle_count"] <= 20
    assert evidence["data_statuses"] == [
        "historical"
    ] * evidence["candle_count"]
    assert all(
        status not in {"live", "delayed"}
        for status in evidence["data_statuses"]
    )

    with TestClient(compatibility_app) as lifecycle_client:
        health_response = lifecycle_client.get("/health")
    assert health_response.status_code == 200
    assert health_response.json() == {"ok": True}


@pytest.mark.parametrize("symbol", ("EUR/USD", "XAU/USD"))
def test_entrypoint_serves_synthetic_simulation_analysis(
    symbol,
    isolated_history_store,
):
    entrypoint_client = TestClient(compatibility_app)
    compatibility_app.state.simulation_history_store = isolated_history_store
    now = datetime.now(UTC)
    start = now - timedelta(hours=2)
    completed_candles = tuple(
        candle
        for candle in compatibility_app.state.market_data_provider.get_historical_candles(
            symbol=symbol,
            timeframe=Timeframe.MINUTE_1,
            start=start,
            end=now,
            limit=20,
        )
        if candle.timestamp + timedelta(minutes=1) <= now
    )
    latest_close = completed_candles[-1].close
    tick = Decimal("0.01") if symbol == "XAU/USD" else Decimal("0.0001")
    response = entrypoint_client.post(
        "/market/simulations/analyze",
        json={
            "symbol": symbol,
            "timeframe": Timeframe.MINUTE_1.value,
            "start": start.isoformat(),
            "end": now.isoformat(),
            "limit": 20,
            "proposal": {
                "decision": {
                    "side": "BUY",
                    "entry": str(latest_close),
                    "sl": str(latest_close - tick),
                    "tp": str(latest_close + tick * Decimal("1.5")),
                },
                "constraints": {"min_rr": "1.5"},
            },
        },
    )

    assert response.status_code == 200
    result = response.json()
    assert result["request_id"]
    assert result["instrument"] == symbol
    assert result["timeframe"] == Timeframe.MINUTE_1.value
    assert result["data"]["source"] == "synthetic"
    assert result["data"]["retrieval_status"] == "success"
    assert result["data"]["candle_statuses"] == ["historical"] * len(completed_candles)
    assert result["feature_readiness"] == "ready"
    assert [agent["agent"] for agent in result["agent_assessments"]] == [
        "trend_ai",
        "trap_ai",
        "risk_ai",
    ]
    assert isinstance(result["decision"]["approved"], bool)
    assert result["decision"]["simulation_only"] is True
    assert result["simulation_only"] is True


def test_run_returns_three_ual_v2_vote_messages():
    response = client.post(
        "/run",
        json={"proposal": valid_proposal()}
    )

    assert response.status_code == 200

    data = response.json()
    assert len(data["votes"]) == 3

    for vote in data["votes"]:
        assert vote["v"] == 2
        assert vote["act"] == "VOTE"

    assert {
        vote["src"] for vote in data["votes"]
    } == {"trend_ai", "trap_ai", "risk_ai"}


def test_run_approves_simulation_when_two_or_more_agents_vote_yes():
    response = client.post(
        "/run",
        json={"proposal": valid_proposal()}
    )

    assert response.status_code == 200

    result = response.json()["result"]

    assert result["act"] == "INFORM"
    assert result["obj"] == "simulation_approval"
    assert result["dst"] == "simulation_only"
    assert result["decision"]["simulation_only"] is True
    assert result["decision"]["approved_votes"] >= 2

    assert result["act"] != "EXEC"


def test_run_approves_directionally_valid_sell_simulation():
    proposal = valid_proposal()
    proposal["decision"].update({
        "side": "SELL",
        "rsi": 40,
        "trap_wick": False,
        "entry": 100,
        "sl": 101,
        "tp": 98,
    })

    response = client.post("/run", json={"proposal": proposal})

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["act"] == "INFORM"
    assert result["decision"]["simulation_only"] is True
    assert result["decision"]["approved_votes"] == 3


def test_run_rejects_simulation_when_risk_ai_rejects_reward_risk():
    proposal = valid_proposal()
    proposal["decision"]["tp"] = 100.5

    response = client.post("/run", json={"proposal": proposal})

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["act"] == "ERROR"
    assert body["result"]["decision"]["approved"] is False
    assert body["result"]["decision"]["reason"] == "risk_ai_rejected"
    assert [
        vote["decision"]["vote"] for vote in body["votes"]
    ] == [1, 1, 0]


def test_run_rejects_simulation_when_fewer_than_two_agents_vote_yes():
    proposal = valid_proposal()
    proposal["decision"].update({
        "side": "SELL",
        "rsi": 60,
        "trap_wick": True,
        "entry": 100,
        "sl": 101,
        "tp": 97
    })

    response = client.post(
        "/run",
        json={"proposal": proposal}
    )

    assert response.status_code == 200

    result = response.json()["result"]

    assert result["act"] == "ERROR"
    assert result["obj"] == "simulation_rejected"
    assert result["decision"]["approved"] is False


def test_missing_decision_uses_safe_defaults():
    response = client.post(
        "/run",
        json={"proposal": {}}
    )

    assert response.status_code == 200

    body = response.json()
    result = body["result"]

    assert result["act"] == "ERROR"
    assert result["decision"]["approved"] is False
    assert result["decision"]["reason"] == "invalid_or_incomplete_proposal"
    assert [vote["decision"]["vote"] for vote in body["votes"]] == [1, 1, 0]


def test_invalid_rsi_rejects_trend_vote():
    proposal = valid_proposal()
    proposal["decision"]["rsi"] = 150

    response = client.post(
        "/run",
        json={"proposal": proposal}
    )

    assert response.status_code == 200

    votes = response.json()["votes"]
    trend_vote = next(v for v in votes if v["src"] == "trend_ai")

    assert trend_vote["decision"]["vote"] == 0


def test_invalid_side_rejects_trend_vote():
    proposal = valid_proposal()
    proposal["decision"]["side"] = "HOLD"

    response = client.post(
        "/run",
        json={"proposal": proposal}
    )

    votes = response.json()["votes"]
    trend_vote = next(v for v in votes if v["src"] == "trend_ai")

    assert trend_vote["decision"]["vote"] == 0


def test_invalid_trap_wick_rejects_trap_vote():
    proposal = valid_proposal()
    proposal["decision"]["trap_wick"] = "false"

    response = client.post(
        "/run",
        json={"proposal": proposal}
    )

    votes = response.json()["votes"]
    trap_vote = next(v for v in votes if v["src"] == "trap_ai")

    assert trap_vote["decision"]["vote"] == 0


def test_invalid_prices_reject_risk_vote():
    proposal = valid_proposal()
    proposal["decision"]["entry"] = "invalid"

    response = client.post(
        "/run",
        json={"proposal": proposal}
    )

    votes = response.json()["votes"]
    risk_vote = next(v for v in votes if v["src"] == "risk_ai")

    assert risk_vote["decision"]["vote"] == 0


def test_null_decision_rejects_simulation():
    response = client.post(
        "/run",
        json={"proposal": {"decision": None}}
    )

    assert response.status_code == 200
    result = response.json()["result"]

    assert result["act"] == "ERROR"
    assert result["obj"] == "simulation_rejected"
    assert result["decision"]["approved"] is False
    assert all(vote["decision"]["vote"] == 0 for vote in response.json()["votes"])


@pytest.mark.parametrize(
    "proposal",
    [
        {
            "decision": {
                "side": "BUY",
                "rsi": 60,
                "trap_wick": False,
                "entry": 100,
                "sl": 99,
            }
        },
        {
            "decision": {
                "side": "BUY",
                "rsi": 60,
                "trap_wick": False,
                "entry": 100,
                "sl": 99,
                "tp": 102,
            },
            "constraints": None,
        },
        {
            "decision": {
                "side": "BUY",
                "rsi": "NaN",
                "trap_wick": False,
                "entry": 100,
                "sl": 99,
                "tp": 102,
            }
        },
        {
            "decision": {
                "side": "BUY",
                "rsi": 60,
                "trap_wick": False,
                "entry": 100,
                "sl": 101,
                "tp": 102,
            }
        },
        {
            "decision": {
                "side": "BUY",
                "rsi": 60,
                "trap_wick": False,
                "entry": 100,
                "sl": 99,
                "tp": 102,
            },
            "constraints": {"min_rr": "NaN"},
        },
    ],
)
def test_run_rejects_invalid_or_incomplete_proposals(proposal):
    response = client.post("/run", json={"proposal": proposal})

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["act"] == "ERROR"
    assert body["result"]["decision"]["approved"] is False
    assert (
        body["result"]["decision"]["reason"]
        == "invalid_or_incomplete_proposal"
    )
    assert all(vote["decision"]["vote"] == 0 for vote in body["votes"])
    assert all(
        vote["decision"]["note"] == "invalid_or_incomplete_proposal"
        for vote in body["votes"]
    )


def test_invalid_request_body_returns_validation_error():
    response = client.post("/run", json={})

    assert response.status_code == 422


UTC = timezone.utc
MARKET_NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
MARKET_INSTRUMENT = INSTRUMENTS[0]
MARKET_TIMEFRAME = Timeframe.MINUTE_5


def market_candle(timestamp, index=0, data_status=DataStatus.HISTORICAL):
    close = Decimal(index + 1)
    return MarketCandle(
        symbol=MARKET_INSTRUMENT.symbol,
        timeframe=MARKET_TIMEFRAME,
        timestamp=timestamp,
        open=close - Decimal("0.1"),
        high=close + Decimal("0.2"),
        low=close - Decimal("0.3"),
        close=close,
        volume=Decimal("100"),
        source="mock-provider",
        data_status=data_status,
    )


def configured_orchestrator(
    response,
    *,
    provider_error=None,
    catalogue=None,
    max_candles=MarketDataService.DEFAULT_MAX_CANDLES,
    max_date_range=MarketDataService.DEFAULT_MAX_DATE_RANGE,
    supported_timeframes=None,
):
    catalogue = catalogue or InstrumentCatalogue(INSTRUMENTS)
    provider = Mock(spec=MarketDataProvider)
    provider.provider_code = "mock-provider"
    provider.provides_continuous_data = False
    provider.supported_timeframes = tuple(Timeframe)
    if supported_timeframes is not None:
        provider.supported_timeframes = supported_timeframes
    if provider_error is not None:
        provider.get_historical_candles.side_effect = provider_error
    else:
        provider.get_historical_candles.return_value = response
    service = MarketDataService(
        provider=provider,
        catalogue=catalogue,
        clock=lambda: MARKET_NOW,
        max_candles=max_candles,
        max_date_range=max_date_range,
    )
    orchestrator = MarketIntelligenceOrchestrator(
        market_data_service=service,
        feature_calculator=FeatureCalculator(catalogue=catalogue),
        catalogue=catalogue,
    )
    return orchestrator, provider


def market_feature_params(**overrides):
    params = {
        "symbol": MARKET_INSTRUMENT.symbol,
        "timeframe": MARKET_TIMEFRAME.value,
        "start": (MARKET_NOW - timedelta(days=1)).isoformat(),
        "end": MARKET_NOW.isoformat(),
    }
    params.update(overrides)
    return params


def simulation_analysis_request(
    *,
    symbol=MARKET_INSTRUMENT.symbol,
    timeframe=MARKET_TIMEFRAME.value,
    proposal=None,
):
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "start": (MARKET_NOW - timedelta(days=1)).isoformat(),
        "end": MARKET_NOW.isoformat(),
        "limit": 15,
        "proposal": proposal or {
            "decision": {
                "side": "BUY",
                "entry": "15",
                "sl": "14",
                "tp": "16.5",
            },
            "constraints": {"min_rr": "1.5"},
        },
    }


def configured_synthetic_orchestrator(candles, **kwargs):
    synthetic_candles = tuple(
        replace(candle, source="synthetic")
        for candle in candles
    )
    orchestrator, provider = configured_orchestrator(
        synthetic_candles,
        supported_timeframes=(
            Timeframe.MINUTE_1,
            Timeframe.MINUTE_5,
        ),
        **kwargs,
    )
    provider.provider_code = "synthetic"
    provider.get_historical_candles.return_value = synthetic_candles
    return orchestrator, provider


def test_simulation_analysis_returns_feature_backed_agent_assessments(monkeypatch):
    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, provider = configured_synthetic_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(),
    )

    assert response.status_code == 200
    result = response.json()
    assert result["request_id"]
    assert result["instrument"] == MARKET_INSTRUMENT.symbol
    assert result["timeframe"] == MARKET_TIMEFRAME.value
    assert result["data"]["source"] == "synthetic"
    assert result["data"]["retrieval_status"] == "success"
    assert result["data"]["candle_statuses"] == ["historical"] * 15
    assert result["feature_readiness"] == "ready"
    assert [agent["agent"] for agent in result["agent_assessments"]] == [
        "trend_ai",
        "trap_ai",
        "risk_ai",
    ]
    assert [agent["vote"] for agent in result["agent_assessments"]] == [1, 1, 1]
    assert result["decision"] == {
        "approved": True,
        "reason": "approved:3/3_votes;risk_ai_approved",
        "simulation_only": True,
    }
    assert result["simulation_only"] is True
    assert "No trade was executed" in result["explanation"]
    provider.get_historical_candles.assert_called_once()


def fixed_market_price_candles(source="synthetic"):
    return tuple(
        replace(
            market_candle(
                MARKET_NOW - timedelta(minutes=5 * (15 - index)), index
            ),
            open=Decimal("100"),
            high=Decimal("101"),
            low=Decimal("99"),
            close=Decimal("100"),
            source=source,
        )
        for index in range(15)
    )


def post_risk_analysis(monkeypatch, *, entry, stop, target, source="synthetic"):
    candles = fixed_market_price_candles(source)
    orchestrator, provider = configured_synthetic_orchestrator(candles)
    provider.provider_code = source
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    payload = simulation_analysis_request(
        proposal={
            "decision": {
                "side": "BUY",
                "entry": str(entry),
                "sl": str(stop),
                "tp": str(target),
            },
            "constraints": {"min_rr": "0.01"},
        }
    )
    return client.post("/market/simulations/analyze", json=payload)


def test_analysis_price_risk_boundaries_are_inclusive(monkeypatch):
    # Last close=100, last candle range=2, ATR(14)=2; both caps are reached.
    response = post_risk_analysis(
        monkeypatch,
        entry=102,
        stop=98,
        target=108,
    )

    assert response.status_code == 200, response.text
    assert response.json()["decision"]["approved"] is True


@pytest.mark.parametrize(
    ("entry", "stop", "target", "expected_detail"),
    [
        (Decimal("102.0001"), Decimal("98.0001"), Decimal("108.0001"),
         "entry_outside_latest_candle_tolerance"),
        (Decimal("100"), Decimal("95.9999"), Decimal("106"),
         "stop_distance_exceeds_two_atr"),
    ],
)
def test_analysis_rejects_prices_just_outside_server_limits(
    monkeypatch, entry, stop, target, expected_detail
):
    response = post_risk_analysis(
        monkeypatch, entry=entry, stop=stop, target=target
    )

    assert response.status_code == 422
    assert response.json()["detail"] == expected_detail


def test_analysis_rejects_rr_below_server_minimum_even_if_caller_lowers_it(
    monkeypatch,
):
    response = post_risk_analysis(
        monkeypatch,
        entry=Decimal("100"),
        stop=Decimal("99"),
        target=Decimal("100.5"),
    )

    assert response.status_code == 200
    assert response.json()["decision"]["approved"] is False
    assert response.json()["agent_assessments"][2]["vote"] == 0


def test_health_simulation_timestamp_tracks_persisted_rejected_result(monkeypatch):
    response = post_risk_analysis(
        monkeypatch,
        entry=Decimal("100"),
        stop=Decimal("99"),
        target=Decimal("100.5"),
    )
    assert response.status_code == 200
    assert response.json()["decision"]["approved"] is False

    health = client.get("/health/operations")

    assert health.status_code == 200
    assert health.json()["last_successful_simulation_at"] == app.state.last_successful_simulation_at
    assert health.json()["last_successful_simulation_at"] is not None


def test_analysis_accepts_twelve_data_source_without_changing_to_synthetic(
    monkeypatch,
):
    response = post_risk_analysis(
        monkeypatch,
        entry=Decimal("100"),
        stop=Decimal("99"),
        target=Decimal("101.5"),
        source="twelve_data",
    )

    assert response.status_code == 200
    assert response.json()["data"]["source"] == "twelve_data"
    assert response.json()["feature_readiness"] == "ready"


def test_simulation_analysis_persists_result_without_proposal_prices(
    monkeypatch,
    isolated_history_store,
):
    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, _ = configured_synthetic_orchestrator(candles)
    store = isolated_history_store
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    request_body = simulation_analysis_request()

    response = client.post(
        "/market/simulations/analyze",
        json=request_body,
    )

    assert response.status_code == 200
    result = response.json()
    persisted = client.get(
        f"/market/simulations/{result['request_id']}"
    )
    assert persisted.status_code == 200
    record = persisted.json()
    assert record["request_id"] == result["request_id"]
    assert record["requested_range"] == {
        "start": request_body["start"],
        "end": request_body["end"],
    }
    assert record["requested_at"]
    assert record["data"] == result["data"]
    assert record["agent_assessments"] == result["agent_assessments"]
    assert record["decision"] == result["decision"]
    assert "proposal" not in record
    page = client.get("/market/simulations", params={"limit": 1})
    assert page.status_code == 200
    assert page.json()["total"] == 1
    assert page.json()["items"][0]["request_id"] == result["request_id"]


def test_simulation_history_list_supports_pagination_and_detail_ids(
    monkeypatch,
    isolated_history_store,
):
    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, _ = configured_synthetic_orchestrator(candles)
    store = isolated_history_store
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    ids = []
    for _ in range(3):
        response = client.post(
            "/market/simulations/analyze",
            json=simulation_analysis_request(),
        )
        assert response.status_code == 200
        ids.append(response.json()["request_id"])

    first_page = client.get(
        "/market/simulations",
        params={"limit": 2, "offset": 0},
    )
    second_page = client.get(
        "/market/simulations",
        params={"limit": 2, "offset": 2},
    )
    assert first_page.status_code == 200
    assert second_page.status_code == 200
    assert first_page.json()["total"] == 3
    assert len(first_page.json()["items"]) == 2
    assert len(second_page.json()["items"]) == 1
    assert first_page.json()["items"][0]["request_id"] in ids

    assert client.get("/market/simulations/not-a-uuid").status_code == 404
    assert client.get(f"/market/simulations/{ids[0]}").status_code == 200


@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        ({"limit": 0}, 422),
        ({"limit": 101}, 422),
        ({"offset": -1}, 422),
    ],
)
def test_simulation_history_validates_pagination(
    isolated_history_store,
    params,
    expected_status,
):
    app.state.simulation_history_store = isolated_history_store

    response = client.get("/market/simulations", params=params)

    assert response.status_code == expected_status


def test_simulation_history_database_errors_are_sanitized(
    monkeypatch,
    isolated_history_store,
):
    class BrokenHistoryStore:
        def save(self, *args, **kwargs):
            raise SimulationHistoryError("internal /private/database/path")

    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, _ = configured_synthetic_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    app.state.simulation_history_store = BrokenHistoryStore()

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(),
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "simulation history is not available"
    }
    assert "/private/database/path" not in response.text


def test_simulation_history_read_errors_are_sanitized(
    isolated_history_store,
):
    class BrokenHistoryStore:
        def list(self, **kwargs):
            raise SimulationHistoryError("internal /private/database/path")

        def get(self, simulation_id):
            raise SimulationHistoryError("internal /private/database/path")

    app.state.simulation_history_store = BrokenHistoryStore()

    list_response = client.get("/market/simulations")
    detail_response = client.get(
        "/market/simulations/12345678-1234-5678-1234-567812345678"
    )

    assert list_response.status_code == 503
    assert detail_response.status_code == 503
    assert list_response.json() == {
        "detail": "simulation history is not available"
    }
    assert detail_response.json() == {
        "detail": "simulation history is not available"
    }
    assert "/private/database/path" not in list_response.text
    assert "/private/database/path" not in detail_response.text


@pytest.mark.parametrize(
    ("candles", "expected_readiness", "expected_reason"),
    [
        ([], "empty", "features_not_ready:empty"),
        (
            [
                market_candle(
                    MARKET_NOW - timedelta(minutes=5 * (2 - index)),
                    index,
                )
                for index in range(3)
            ],
            "insufficient_history",
            "features_not_ready:insufficient_history",
        ),
        (
            [market_candle(
                MARKET_NOW - timedelta(minutes=16),
                data_status=DataStatus.LIVE,
            )],
            "stale",
            "features_not_ready:stale",
        ),
    ],
)
def test_simulation_analysis_rejects_empty_or_stale_data_without_votes(
    monkeypatch,
    candles,
    expected_readiness,
    expected_reason,
):
    orchestrator, _ = configured_synthetic_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(),
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["feature_readiness"] == expected_readiness
    assert result["decision"]["approved"] is False
    assert result["decision"]["reason"] == expected_reason
    assert all(
        agent["status"] == "not_evaluated"
        and agent["vote"] is None
        for agent in result["agent_assessments"]
    )


def test_simulation_readiness_rejects_arbitrary_old_historical_window(monkeypatch):
    old_end = MARKET_NOW - timedelta(days=3)
    candles = tuple(
        market_candle(
            old_end - timedelta(minutes=5 * (15 - index)), index
        )
        for index in range(15)
    )
    orchestrator, _ = configured_synthetic_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    request = simulation_analysis_request()
    request["start"] = (old_end - timedelta(hours=2)).isoformat()
    request["end"] = old_end.isoformat()

    response = client.post("/market/simulations/analyze", json=request)

    assert response.status_code == 200
    result = response.json()
    assert result["feature_readiness"] == "stale"
    assert result["decision"]["approved"] is False
    assert all(agent["status"] == "not_evaluated" for agent in result["agent_assessments"])


@pytest.mark.parametrize(
    ("request_overrides", "expected_status"),
    [
        ({"symbol": "BTC/USD"}, 404),
        ({"timeframe": "15m"}, 422),
        (
            {
                "proposal": {
                    "decision": {
                        "side": "BUY",
                        "entry": "100",
                        "sl": "101",
                        "tp": "102",
                    }
                }
            },
            422,
        ),
        (
            {
                "proposal": {
                    "decision": {
                        "side": "BUY",
                        "entry": "100",
                        "sl": "99",
                        "tp": "102",
                    },
                    "constraints": None,
                }
            },
            422,
        ),
    ],
)
def test_simulation_analysis_rejects_invalid_requests_before_provider_call(
    monkeypatch,
    request_overrides,
    expected_status,
):
    orchestrator, provider = configured_synthetic_orchestrator([])
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(**request_overrides),
    )

    assert response.status_code == expected_status
    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    ("provider_error", "expected_status"),
    [
        (TimeoutError("provider timed out"), 504),
        (RuntimeError("provider failed"), 502),
    ],
)
def test_simulation_analysis_propagates_provider_failures(
    monkeypatch,
    isolated_history_store,
    provider_error,
    expected_status,
):
    orchestrator, provider = configured_synthetic_orchestrator(
        [],
        provider_error=provider_error,
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    store = isolated_history_store

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(),
    )

    assert response.status_code == expected_status
    provider.get_historical_candles.assert_called_once()
    history = client.get("/market/simulations").json()
    assert history["total"] == 1
    assert history["items"][0]["data"]["retrieval_status"] == "unavailable"
    assert history["items"][0]["decision"]["approved"] is False


def test_simulation_analysis_rejects_malformed_provider_data(monkeypatch):
    malformed_candle = replace(
        market_candle(MARKET_NOW - timedelta(minutes=5)),
        symbol="XAU/USD",
        source="synthetic",
    )
    orchestrator, provider = configured_synthetic_orchestrator(
        [malformed_candle],
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(),
    )

    assert response.status_code == 502
    assert response.json()["detail"] == "market data provider returned invalid data"
    provider.get_historical_candles.assert_called_once()


def test_simulation_analysis_rejects_when_risk_agent_votes_no(monkeypatch):
    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, _ = configured_synthetic_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    request_body = simulation_analysis_request(
        proposal={
            "decision": {
                "side": "BUY",
                "entry": "15",
                "sl": "14",
                "tp": "15.4",
            },
            "constraints": {"min_rr": "1.5"},
        }
    )

    response = client.post(
        "/market/simulations/analyze",
        json=request_body,
    )

    assert response.status_code == 200
    result = response.json()
    assert result["decision"]["approved"] is False
    assert result["decision"]["reason"] == "risk_ai_rejected"
    assert [agent["vote"] for agent in result["agent_assessments"]] == [1, 1, 0]


def test_simulation_analysis_requires_configured_adapter(monkeypatch):
    monkeypatch.setattr(
        app.state,
        "feature_agent_adapter",
        None,
        raising=False,
    )

    response = client.post(
        "/market/simulations/analyze",
        json=simulation_analysis_request(),
    )

    assert response.status_code == 503


def test_market_features_returns_ual_v2_inform_with_decimal_strings(monkeypatch):
    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, provider = configured_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params(limit=15))

    assert response.status_code == 200
    message = response.json()
    assert message["v"] == 2
    assert message["act"] == "INFORM"
    assert message["obj"] == "market_features"
    assert message["decision"]["status"] == "READY"
    assert message["decision"]["rsi"]["value"] == "100"
    assert isinstance(message["decision"]["wick"]["upper_wick_ratio"], str)
    assert message["decision"]["as_of"] == candles[-1].timestamp.isoformat()
    assert message["evidence"] == [{
        "retrieval_status": "success",
        "source": "mock-provider",
        "candle_count": 15,
        "data_statuses": ["historical"] * 15,
        "retrieved_at": MARKET_NOW.isoformat(),
    }]
    provider.get_historical_candles.assert_called_once_with(
        symbol=MARKET_INSTRUMENT.symbol,
        timeframe=MARKET_TIMEFRAME,
        start=MARKET_NOW - timedelta(days=1),
        end=MARKET_NOW,
        limit=15,
    )


@pytest.mark.parametrize(
    ("candles", "expected_status"),
    [
        (
            [market_candle(MARKET_NOW - timedelta(minutes=16), data_status=DataStatus.LIVE)],
            "STALE",
        ),
        ([], "EMPTY"),
        (
            [market_candle(MARKET_NOW - timedelta(minutes=5))],
            "INSUFFICIENT_HISTORY",
        ),
    ],
)
def test_market_features_reports_unavailable_readiness_without_valid_rsi(
    monkeypatch,
    candles,
    expected_status,
):
    orchestrator, _ = configured_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params())

    assert response.status_code == 200
    decision = response.json()["decision"]
    assert decision["status"] == expected_status
    assert decision["rsi"]["value"] is None
    if expected_status == "INSUFFICIENT_HISTORY":
        assert decision["wick"]["upper_wick_ratio"] is not None
        assert decision["wick"]["status"] == "available"
    else:
        assert decision["wick"]["upper_wick_ratio"] is None


def test_market_features_does_not_report_out_of_order_provider_data_as_ready(
    monkeypatch,
):
    candles = [
        market_candle(MARKET_NOW - timedelta(minutes=5)),
        market_candle(MARKET_NOW - timedelta(minutes=10)),
    ]
    orchestrator, _ = configured_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params())

    assert response.status_code == 502
    assert response.json()["detail"] == "market data provider returned invalid data"


@pytest.mark.parametrize(
    ("feature_field", "value_field", "invalid_value", "response_field"),
    [
        ("rsi", "value", Decimal("NaN"), "rsi"),
        (
            "wick",
            "upper_wick_ratio",
            Decimal("1.1"),
            "wick",
        ),
    ],
)
def test_market_features_never_serializes_invalid_measurements_as_ready(
    monkeypatch,
    feature_field,
    value_field,
    invalid_value,
    response_field,
):
    candles = tuple(
        market_candle(MARKET_NOW - timedelta(minutes=5 * (15 - index)), index)
        for index in range(15)
    )
    orchestrator, _ = configured_orchestrator(candles)
    valid_features = orchestrator.get_features(
        MarketFeatureRequest(
            symbol=MARKET_INSTRUMENT.symbol,
            timeframe=MARKET_TIMEFRAME,
            start=MARKET_NOW - timedelta(days=1),
            end=MARKET_NOW,
            limit=15,
        )
    )
    feature = getattr(valid_features, feature_field)
    invalid_features = replace(
        valid_features,
        **{
            feature_field: replace(
                feature,
                **{value_field: invalid_value},
            )
        },
    )
    monkeypatch.setattr(
        orchestrator,
        "get_features",
        lambda request: invalid_features,
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params())

    assert response.status_code == 200
    decision = response.json()["decision"]
    assert decision["status"] == "UNDEFINED"
    assert decision[response_field][
        "value" if response_field == "rsi" else "upper_wick_ratio"
    ] is None


def test_market_features_requires_configured_provider(monkeypatch):
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        None,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params())

    assert response.status_code == 503


@pytest.mark.parametrize(
    ("start", "end", "limit"),
    [
        (MARKET_NOW, MARKET_NOW, 11),
        (MARKET_NOW - timedelta(minutes=10), MARKET_NOW, 10),
    ],
)
def test_market_features_rejects_oversized_requests_before_provider_call(
    monkeypatch,
    start,
    end,
    limit,
):
    orchestrator, provider = configured_orchestrator(
        [],
        max_candles=10,
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/features",
        params=market_feature_params(
            timeframe=Timeframe.MINUTE_1.value,
            start=start.isoformat(),
            end=end.isoformat(),
            limit=limit,
        ),
    )

    assert response.status_code == 422
    provider.get_historical_candles.assert_not_called()


def test_market_features_rejects_oversized_date_range_before_provider_call(
    monkeypatch,
):
    orchestrator, provider = configured_orchestrator(
        [],
        max_date_range=timedelta(minutes=10),
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/features",
        params=market_feature_params(
            timeframe=Timeframe.MINUTE_1.value,
            start=(MARKET_NOW - timedelta(minutes=11)).isoformat(),
            end=MARKET_NOW.isoformat(),
            limit=2,
        ),
    )

    assert response.status_code == 422
    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    "timeframe",
    (Timeframe.MINUTE_15, Timeframe.HOUR_1),
)
def test_market_features_rejects_provider_unsupported_timeframe_before_call(
    monkeypatch,
    timeframe,
):
    orchestrator, provider = configured_orchestrator(
        [],
        supported_timeframes=(
            Timeframe.MINUTE_1,
            Timeframe.MINUTE_5,
        ),
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/features",
        params=market_feature_params(timeframe=timeframe.value),
    )

    assert response.status_code == 422
    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize("symbol", ("EUR/USD", "XAU/USD"))
@pytest.mark.parametrize(
    "timeframe",
    (Timeframe.MINUTE_1, Timeframe.MINUTE_5),
)
def test_market_features_uses_configured_synthetic_provider(
    monkeypatch,
    symbol,
    timeframe,
):
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        market_intelligence_orchestrator,
        raising=False,
    )
    now = datetime.now(UTC)
    response = client.get(
        "/market/features",
        params=market_feature_params(
            symbol=symbol,
            timeframe=timeframe.value,
            start=(now - timedelta(hours=2)).isoformat(),
            end=now.isoformat(),
            limit=16,
        ),
    )

    assert response.status_code == 200
    message = response.json()
    assert message["act"] == "INFORM"
    assert message["decision"]["symbol"] == symbol
    assert message["decision"]["status"] == "READY"
    assert message["evidence"][0]["source"] == "synthetic"
    assert 15 <= message["evidence"][0]["candle_count"] <= 16
    assert message["evidence"][0]["data_statuses"] == [
        "historical"
    ] * message["evidence"][0]["candle_count"]
    assert message["evidence"][0]["retrieval_status"] == "success"


@pytest.mark.parametrize(
    ("params", "expected_status"),
    [
        ({"symbol": "BTC/USD"}, 404),
        ({"timeframe": "2h"}, 422),
        ({"start": "2026-12-01T08:00:00"}, 422),
        ({"end": "2026-12-01T07:00:00+00:00"}, 422),
        ({"limit": "0"}, 422),
    ],
)
def test_market_features_validates_request_parameters(
    monkeypatch,
    params,
    expected_status,
):
    orchestrator, _ = configured_orchestrator([])
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/features",
        params=market_feature_params(**params),
    )

    assert response.status_code == expected_status


def test_market_features_rejects_disabled_instrument(monkeypatch):
    disabled = Instrument(
        symbol=MARKET_INSTRUMENT.symbol,
        display_name=MARKET_INSTRUMENT.display_name,
        category=InstrumentCategory.FOREX,
        base_currency="EUR",
        quote_currency="USD",
        enabled=False,
    )
    catalogue = InstrumentCatalogue([disabled])
    orchestrator, provider = configured_orchestrator([], catalogue=catalogue)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params())

    assert response.status_code == 403
    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    ("provider_error", "expected_status"),
    [
        (TimeoutError("provider timed out"), 504),
        (RuntimeError("provider failed"), 502),
        (ValueError("provider rejected response"), 502),
    ],
)
def test_market_features_maps_provider_errors(
    monkeypatch,
    provider_error,
    expected_status,
):
    orchestrator, provider = configured_orchestrator(
        [],
        provider_error=provider_error,
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/features", params=market_feature_params())

    assert response.status_code == expected_status
    provider.get_historical_candles.assert_called_once()


@pytest.mark.parametrize(
    "symbol",
    ("EUR/USD", "XAU/USD"),
)
def test_market_candles_returns_decimal_ohlcv_strings(monkeypatch, symbol):
    candles = tuple(
        replace(
            market_candle(
                MARKET_NOW - timedelta(minutes=5 * (3 - index)),
                index,
            ),
            symbol=symbol,
        )
        for index in range(3)
    )
    orchestrator, provider = configured_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/candles",
        params=market_feature_params(symbol=symbol, limit=3),
    )

    assert response.status_code == 200
    message = response.json()
    assert message["symbol"] == symbol
    assert message["timeframe"] == MARKET_TIMEFRAME.value
    assert message["source"] == "mock-provider"
    assert message["retrieval_status"] == "success"
    assert len(message["candles"]) == 3

    first = message["candles"][0]
    assert first["open"] == "0.9"
    assert first["high"] == "1.2"
    assert first["low"] == "0.7"
    assert first["close"] == "1"
    assert first["volume"] == "100"
    assert first["data_status"] == "historical"
    assert first["timestamp"].endswith("+00:00")
    provider.get_historical_candles.assert_called_once()


def test_market_candles_rejects_unknown_instrument(monkeypatch):
    orchestrator, provider = configured_orchestrator([])
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/candles",
        params=market_feature_params(symbol="BTC/USD"),
    )

    assert response.status_code == 404
    provider.get_historical_candles.assert_not_called()


def test_market_candles_rejects_disabled_instrument(monkeypatch):
    disabled = replace(MARKET_INSTRUMENT, enabled=False)
    catalogue = InstrumentCatalogue([disabled])
    orchestrator, provider = configured_orchestrator([], catalogue=catalogue)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/candles", params=market_feature_params())

    assert response.status_code == 403
    provider.get_historical_candles.assert_not_called()


def test_market_candles_rejects_unsupported_timeframe(monkeypatch):
    orchestrator, provider = configured_orchestrator(
        [],
        supported_timeframes=(Timeframe.MINUTE_1,),
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get(
        "/market/candles",
        params=market_feature_params(timeframe=Timeframe.MINUTE_5.value),
    )

    assert response.status_code == 422
    provider.get_historical_candles.assert_not_called()


def test_market_candles_requires_configured_provider(monkeypatch):
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        None,
        raising=False,
    )

    response = client.get("/market/candles", params=market_feature_params())

    assert response.status_code == 503


@pytest.mark.parametrize(
    ("provider_error", "expected_status"),
    [
        (TimeoutError("provider timed out"), 504),
        (RuntimeError("provider failed"), 502),
    ],
)
def test_market_candles_maps_provider_errors(
    monkeypatch,
    provider_error,
    expected_status,
):
    orchestrator, provider = configured_orchestrator(
        [],
        provider_error=provider_error,
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )

    response = client.get("/market/candles", params=market_feature_params())

    assert response.status_code == expected_status
    provider.get_historical_candles.assert_called_once()


def test_market_analysis_saves_candle_snapshot_and_retrieves_it(
    monkeypatch, isolated_history_store
):
    candles = [
        market_candle(MARKET_NOW - timedelta(minutes=5 * (6 - index)), index)
        for index in range(6)
    ]
    orchestrator, _ = configured_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    payload = {
        "symbol": MARKET_INSTRUMENT.symbol,
        "timeframe": MARKET_TIMEFRAME.value,
        "start": (MARKET_NOW - timedelta(hours=1)).isoformat(),
        "end": MARKET_NOW.isoformat(),
        "limit": 6,
    }

    response = client.post("/market/analysis", json=payload)

    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["data"]["candle_count"] == 6
    assert saved["data"]["candles"][-1]["close"] == str(candles[-1].close)
    assert saved["features"]["provider"] == "mock-provider"
    assert saved["features"]["analysis_timestamp"] == MARKET_NOW.isoformat()
    assert len(saved["features"]["snapshot_sha256"]) == 64
    assert saved["features"]["assessment_method"] == "ohlc-descriptive-v1"
    assert {item["agent"] for item in saved["agent_assessments"]} == {
        "trend_ai", "trap_ai", "risk_ai"
    }
    retrieved = client.get(f"/market/simulations/{saved['request_id']}")
    assert retrieved.status_code == 200
    assert retrieved.json() == saved


def test_market_analysis_does_not_assess_stale_historical_candles(
    monkeypatch, isolated_history_store
):
    old_end = MARKET_NOW - timedelta(days=3)
    candles = tuple(
        market_candle(old_end - timedelta(minutes=5 * (6 - index)), index)
        for index in range(6)
    )
    orchestrator, _ = configured_orchestrator(candles)
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    response = client.post(
        "/market/analysis",
        json={
            "symbol": MARKET_INSTRUMENT.symbol,
            "timeframe": MARKET_TIMEFRAME.value,
            "start": (old_end - timedelta(hours=1)).isoformat(),
            "end": old_end.isoformat(),
            "limit": 6,
        },
    )

    assert response.status_code == 200, response.text
    record = response.json()
    assert record["data"]["retrieval_status"] == "stale"
    assert record["feature_readiness"] == "unavailable"
    assert record["decision"]["outlook"] == "unavailable"


@pytest.mark.parametrize("overrides", [
    {"symbol": "bad"},
    {"timeframe": "2m"},
    {"limit": 501},
    {"start": "2026-12-02T07:00:00"},
])
def test_market_analysis_rejects_invalid_requests(overrides, isolated_history_store):
    payload = {
        "symbol": MARKET_INSTRUMENT.symbol,
        "timeframe": MARKET_TIMEFRAME.value,
        "start": (MARKET_NOW - timedelta(hours=1)).isoformat(),
        "end": MARKET_NOW.isoformat(),
        "limit": 6,
    }
    payload.update(overrides)
    response = client.post("/market/analysis", json=payload)
    assert response.status_code == 422


def test_provider_failure_is_logged_and_reported(monkeypatch, caplog):
    orchestrator, _ = configured_orchestrator(
        [],
        provider_error=RuntimeError("provider offline"),
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    app.state.recent_provider_failures.clear()
    with caplog.at_level("ERROR", logger="src.market_intelligence.api"):
        response = client.get(
            "/market/features",
            params=market_feature_params(),
        )
    operations = client.get("/health/operations").json()

    assert response.status_code == 502
    assert app.state.recent_provider_failures[-1]["status_code"] == 502
    assert len(operations["recent_provider_failures"]) == 1
    assert any(
        "Market data feature request failed" in record.message
        for record in caplog.records
    )


def test_market_candles_does_not_expose_provider_value_error_or_log_message(
    monkeypatch, caplog
):
    secret = "credential-bearing-provider-error"
    orchestrator, _ = configured_orchestrator(
        [], provider_error=ValueError(secret)
    )
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        orchestrator,
        raising=False,
    )
    with caplog.at_level("ERROR", logger="src.market_intelligence.api"):
        response = client.get("/market/candles", params=market_feature_params())

    assert response.status_code == 502
    assert secret not in response.text
    assert secret not in caplog.text
