from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import src.market_intelligence.api as api_module
from src.market_intelligence.agent_adapter import FeatureAgentAdapter
from src.market_intelligence.feature_calculator import FeatureCalculator
from src.market_intelligence.feature_decision import FeatureDecisionCoordinator
from src.market_intelligence.instruments import INSTRUMENTS, InstrumentCatalogue
from src.market_intelligence.market_data_service import MarketDataService
from src.market_intelligence.orchestration import MarketIntelligenceOrchestrator
from src.market_intelligence.paper_account import PaperAccountStore
from src.market_intelligence.paper_trading_engine import PaperTradingEngine
from src.market_intelligence.providers import DataStatus, MarketCandle, MarketDataProvider, Timeframe
from src.market_intelligence.team_cycle import TeamCycleProducer


FIXED_NOW = datetime(2026, 12, 17, 14, 30, tzinfo=timezone.utc)


def _configure_cycle(monkeypatch, tmp_path, *, provider_error=None, candles_count=20):
    state = api_module.app.state._state
    keys = ("market_intelligence_orchestrator", "team_cycle_producer", "settings")
    previous_state = {key: (key in state, state.get(key)) for key in keys}
    catalogue = InstrumentCatalogue(INSTRUMENTS)
    provider = Mock(spec=MarketDataProvider)
    provider.provider_code = "fixture-provider"
    provider.provides_continuous_data = False
    provider.supported_timeframes = tuple(Timeframe)
    if provider_error is not None:
        provider.get_historical_candles.side_effect = provider_error
    else:
        base = FIXED_NOW.replace(second=0, microsecond=0)
        intervals = {
            Timeframe.MINUTE_1: timedelta(minutes=1),
            Timeframe.MINUTE_5: timedelta(minutes=5),
            Timeframe.MINUTE_15: timedelta(minutes=15),
            Timeframe.HOUR_1: timedelta(hours=1),
            Timeframe.HOUR_4: timedelta(hours=4),
            Timeframe.DAY_1: timedelta(days=1),
        }
        timeframe_holder = {"value": Timeframe.MINUTE_1}

        def candle_response(*, symbol, timeframe, start, end, limit):
            timeframe_holder["value"] = timeframe
            interval = intervals[timeframe]
            current_floor = base
            latest_open = current_floor - interval
            return tuple(MarketCandle(
                symbol=symbol, timeframe=timeframe,
                timestamp=latest_open - interval * (candles_count - index - 1),
                open=Decimal("1.10") + Decimal(index - 1) * Decimal("0.0001"),
                high=Decimal("1.10") + Decimal(index) * Decimal("0.0001") + Decimal("0.00005"),
                low=Decimal("1.10") + Decimal(index - 1) * Decimal("0.0001") - Decimal("0.00005"),
                close=Decimal("1.10") + Decimal(index) * Decimal("0.0001"),
                volume=Decimal(100), source="fixture-provider",
                data_status=DataStatus.HISTORICAL,
            ) for index in range(candles_count))

        provider.get_historical_candles.side_effect = candle_response
    service = MarketDataService(
        provider=provider, catalogue=catalogue, clock=lambda: FIXED_NOW,
    )
    orchestrator = MarketIntelligenceOrchestrator(
        service, FeatureCalculator(catalogue), catalogue,
    )
    store = PaperAccountStore(tmp_path / "team-api.sqlite3")
    store.create_account()
    engine = PaperTradingEngine(store)
    adapter = FeatureAgentAdapter(minimum_adverse_wick_ratio=Decimal("0.5"))
    coordinator = FeatureDecisionCoordinator()
    producer = TeamCycleProducer(adapter=adapter, coordinator=coordinator, engine=engine)
    monkeypatch.setattr(api_module, "datetime", type(
        "FrozenDateTime", (datetime,), {"now": classmethod(lambda cls, tz=None: FIXED_NOW)}
    ))
    state["market_intelligence_orchestrator"] = orchestrator
    state["team_cycle_producer"] = producer
    state["settings"] = None
    return provider, store, previous_state


def _restore_app_state(previous_state):
    state = api_module.app.state._state
    for key, (existed, value) in previous_state.items():
        if existed:
            state[key] = value
        else:
            state.pop(key, None)


@pytest.fixture
def cycle_client(monkeypatch, tmp_path):
    provider, store, previous_state = _configure_cycle(monkeypatch, tmp_path)
    client = TestClient(api_module.app)
    try:
        yield client, provider, store
    finally:
        _restore_app_state(previous_state)


def test_team_cycle_builds_decision_and_position_server_side(cycle_client):
    client, provider, store = cycle_client

    response = client.post("/market/team/cycles", json={
        "symbol": "EUR/USD", "timeframe": "1m",
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cycle_id"]
    assert body["cycle_status"] == "position_opened"
    assert body["data"]["source"] == "fixture-provider"
    assert body["team_decision"]["action"] == "propose"
    assert body["team_decision"]["proposal"]["entry"] == body["team_decision"]["market_close"]
    assert body["risk_assessment"]["approved"] is True
    assert body["paper_engine"]["position"]["status"] == "open"
    assert body["paper_engine"]["account"]["currency"] == "USD"
    assert provider.get_historical_candles.call_count == 1
    assert store.assert_ledger_reconciles()


def test_repeated_team_cycle_request_returns_same_cycle_without_duplicate_ledger(cycle_client):
    client, provider, store = cycle_client
    payload = {"symbol": "EUR/USD", "timeframe": "1m"}

    first = client.post("/market/team/cycles", json=payload)
    entries_after_first = len(store.list_entries())
    second = client.post("/market/team/cycles", json=payload)

    assert first.status_code == second.status_code == 200
    assert first.json()["cycle_id"] == second.json()["cycle_id"]
    assert len(store.list_entries()) == entries_after_first
    assert provider.get_historical_candles.call_count == 2


def test_request_cannot_supply_a_trade_decision(cycle_client):
    client, _, _ = cycle_client

    response = client.post("/market/team/cycles", json={
        "symbol": "EUR/USD", "timeframe": "1m",
        "decision": {"side": "BUY", "entry": "1.1", "stop_loss": "1.0"},
    })

    assert response.status_code == 422


def test_provider_failure_is_not_replaced_with_synthetic_data(monkeypatch, tmp_path):
    provider, _, previous_state = _configure_cycle(
        monkeypatch, tmp_path, provider_error=ValueError("private upstream response")
    )
    try:
        client = TestClient(api_module.app)
        response = client.post("/market/team/cycles", json={
            "symbol": "EUR/USD", "timeframe": "1m",
        })
    finally:
        _restore_app_state(previous_state)

    assert response.status_code == 502
    assert "private upstream response" not in response.text
    assert "synthetic" not in response.text
    assert provider.get_historical_candles.call_count == 1


def test_team_cycle_requires_operator_role(monkeypatch, tmp_path):
    _, _, previous_state = _configure_cycle(monkeypatch, tmp_path)
    from dataclasses import replace
    settings = api_module.ApplicationSettings.from_environment()
    api_module.app.state._state["settings"] = replace(
        settings, authentication_enabled=True,
        api_keys={"reader-token": "reader", "operator-token": "operator"},
    )
    try:
        client = TestClient(api_module.app)
        denied = client.post("/market/team/cycles", json={
            "symbol": "EUR/USD", "timeframe": "1m",
        })
        reader = client.post("/market/team/cycles", json={
            "symbol": "EUR/USD", "timeframe": "1m",
        }, headers={"Authorization": "Bearer reader-token"})
        operator = client.post("/market/team/cycles", json={
            "symbol": "EUR/USD", "timeframe": "1m",
        }, headers={"Authorization": "Bearer operator-token"})
    finally:
        _restore_app_state(previous_state)
    assert denied.status_code == 401
    assert reader.status_code == 403
    assert operator.status_code == 200
