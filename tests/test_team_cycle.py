from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.market_intelligence.agent_adapter import FeatureAgentAdapter
from src.market_intelligence.feature_calculator import FeatureCalculator
from src.market_intelligence.feature_decision import FeatureDecisionCoordinator
from src.market_intelligence.instruments import INSTRUMENTS, InstrumentCatalogue
from src.market_intelligence.market_data_service import MarketDataResult, RetrievalStatus
from src.market_intelligence.paper_account import CycleStatus, PaperAccountStore
from src.market_intelligence.paper_trading_engine import PaperTradingEngine
from src.market_intelligence.providers import DataStatus, MarketCandle, Timeframe
from src.market_intelligence.team_cycle import TeamCycleProducer


def build_market_snapshot(*, stale=False, count=20):
    retrieved_at = datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc)
    interval = timedelta(minutes=5)
    latest = retrieved_at - interval
    candles = tuple(
        MarketCandle(
            symbol="EUR/USD", timeframe=Timeframe.MINUTE_5,
            timestamp=latest - interval * (count - index - 1),
            open=Decimal("1.10") + Decimal(index - 1) * Decimal("0.0001"),
            high=Decimal("1.10") + Decimal(index) * Decimal("0.0001") + Decimal("0.00005"),
            low=Decimal("1.10") + Decimal(index - 1) * Decimal("0.0001") - Decimal("0.00005"),
            close=Decimal("1.10") + Decimal(index) * Decimal("0.0001"),
            volume=Decimal(100), source="fixture-provider",
            data_status=DataStatus.HISTORICAL,
        ) for index in range(count)
    )
    status = RetrievalStatus.STALE if stale else RetrievalStatus.SUCCESS
    market_data = MarketDataResult(candles, "fixture-provider", status, retrieved_at)
    catalogue = InstrumentCatalogue(INSTRUMENTS)
    features = FeatureCalculator(catalogue).calculate(
        market_data, instrument=catalogue.get_by_symbol("EUR/USD"),
        timeframe=Timeframe.MINUTE_5,
    )
    return market_data, features


def make_producer(tmp_path):
    store = PaperAccountStore(tmp_path / "team.sqlite3")
    store.create_account()
    producer = TeamCycleProducer(
        adapter=FeatureAgentAdapter(minimum_adverse_wick_ratio=Decimal("0.5")),
        coordinator=FeatureDecisionCoordinator(),
        engine=PaperTradingEngine(store),
    )
    return producer, store


def test_team_cycle_derives_and_executes_provider_backed_decision_once(tmp_path):
    producer, store = make_producer(tmp_path)
    market_data, features = build_market_snapshot()

    first = producer.run(
        symbol="EUR/USD", timeframe="5m", market_data=market_data, features=features
    )
    retry = producer.run(
        symbol="EUR/USD", timeframe="5m", market_data=market_data, features=features
    )

    assert first.decision.action.value == "propose"
    assert first.decision.market_source == "fixture-provider"
    assert first.decision.market_snapshot_sha256
    assert [item["agent"] for item in first.assessments] == [
        "trend_ai", "trap_ai", "risk_ai"
    ]
    assert all(item["status"] == "evaluated" for item in first.assessments)
    assert first.execution.cycle.status is CycleStatus.POSITION_OPENED
    assert retry.decision.cycle_id == first.decision.cycle_id
    assert retry.execution.position == first.execution.position
    assert len(store.list_entries()) == 3
    assert store.assert_ledger_reconciles()


def test_stale_snapshot_is_durable_no_trade_and_never_opens(tmp_path):
    producer, store = make_producer(tmp_path)
    market_data, features = build_market_snapshot(stale=True)

    result = producer.run(
        symbol="EUR/USD", timeframe="5m", market_data=market_data, features=features
    )

    assert result.decision.action.value == "no_trade"
    assert result.execution.cycle.status is CycleStatus.NO_TRADE
    assert all(item["status"] == "not_evaluated" for item in result.assessments)
    assert result.execution.risk_assessment["market_data"]["source"] == "fixture-provider"
    assert len(store.list_entries()) == 1


def test_insufficient_history_records_no_trade_without_calling_agents(tmp_path):
    producer, store = make_producer(tmp_path)
    market_data, features = build_market_snapshot(count=5)

    result = producer.run(
        symbol="EUR/USD", timeframe="5m", market_data=market_data, features=features
    )

    assert result.decision.action.value == "no_trade"
    assert result.execution.cycle.status is CycleStatus.NO_TRADE
    assert all(item["status"] == "not_evaluated" for item in result.assessments)
    assert len(store.recoverable_cycles()) == 0
