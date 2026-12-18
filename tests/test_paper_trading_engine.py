from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.market_intelligence.paper_account import CycleStatus, PaperAccountStore
from src.market_intelligence.paper_trading_engine import PaperTradingEngine
from src.market_intelligence.paper_trading_engine import PaperTradingConfig
from src.market_intelligence.providers import DataStatus, MarketCandle, Timeframe
from src.market_intelligence.trading_contracts import (
    CollectiveAction, ProposedTrade, SpecialistFinding, TeamDecision, TradeSide,
    stable_cycle_id,
)


STAMP = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


def _decision(side=TradeSide.BUY, *, stamp=STAMP, target=Decimal("1.12")):
    entry = Decimal("1.10")
    stop = Decimal("1.09") if side is TradeSide.BUY else Decimal("1.11")
    target = target if side is TradeSide.BUY else Decimal("1.08")
    return TeamDecision(
        cycle_id=stable_cycle_id(team_id="team", symbol="EUR/USD", timeframe="1h", candle_timestamp=stamp),
        team_id="team", symbol="EUR/USD", timeframe="1h", candle_timestamp=stamp,
        action=CollectiveAction.PROPOSE,
        findings=(SpecialistFinding(agent="trend", direction=1 if side is TradeSide.BUY else -1,
            confidence=Decimal("0.8"), evidence=("trend agrees",)),),
        proposal=ProposedTrade(side=side, entry=entry, stop_loss=stop,
            take_profit=target, units=Decimal("999999")),
        rationale="simulation proposal", challenge_summary="RiskAI review required",
        market_close=entry, market_candle_range=Decimal("0.01"),
        atr_14=Decimal("0.01"), market_source="fixture",
        market_snapshot_sha256="a" * 64,
    )


def _candle(stamp, *, low, high, close="1.10", opened="1.10"):
    return MarketCandle(
        symbol="EUR/USD", timeframe=Timeframe.HOUR_1, timestamp=stamp,
        open=Decimal(opened), high=Decimal(high), low=Decimal(low), close=Decimal(close),
        volume=Decimal(1), source="twelve_data", data_status=DataStatus.LIVE,
    )


def test_opens_risk_sized_buy_and_duplicate_cycle_is_idempotent(tmp_path):
    store = PaperAccountStore(tmp_path / "sim.sqlite3")
    store.create_account()
    engine = PaperTradingEngine(store)

    first = engine.process_decision(_decision())
    retry = engine.process_decision(_decision())

    assert first.cycle.status is CycleStatus.POSITION_OPENED
    assert first.position is not None
    assert first.position.units < Decimal("999999")
    assert first.position.entry_price > Decimal("1.10")
    assert retry.position == first.position
    assert len(store.list_entries()) == 3  # funding, reserve, opening commission
    assert store.assert_ledger_reconciles()


def test_restart_recovers_open_position_and_risk_approved_cycle(tmp_path):
    database = tmp_path / "sim.sqlite3"
    first_store = PaperAccountStore(database)
    first_store.create_account()
    opened = PaperTradingEngine(first_store).process_decision(_decision())

    restarted_store = PaperAccountStore(database)
    recovered = restarted_store.recoverable_cycles()

    assert [cycle.cycle_id for cycle in recovered] == [opened.cycle.cycle_id]
    assert recovered[0].status is CycleStatus.POSITION_OPENED
    assert PaperTradingEngine(restarted_store).get_position_for_cycle(opened.cycle.cycle_id) == opened.position


def test_buy_stop_and_target_same_candle_conservatively_closes_at_stop(tmp_path):
    store = PaperAccountStore(tmp_path / "sim.sqlite3")
    store.create_account()
    engine = PaperTradingEngine(store)
    opened = engine.process_decision(_decision())
    completed = STAMP + timedelta(hours=1)
    results = engine.process_completed_candles(
        [_candle(completed, low="1.08", high="1.13")],
        retrieved_at=completed + timedelta(hours=1),
    )

    closed = engine.get_position_for_cycle(opened.cycle.cycle_id)
    assert results[-1].status == "closed"
    assert closed.close_reason == "stop_loss"
    assert closed.close_price < Decimal("1.09")
    assert store.get_cycle(opened.cycle.cycle_id).status is CycleStatus.POSITION_CLOSED
    assert store.assert_ledger_reconciles()


def test_forming_candle_is_ignored_then_take_profit_closes_sell(tmp_path):
    store = PaperAccountStore(tmp_path / "sim.sqlite3")
    store.create_account()
    engine = PaperTradingEngine(store)
    decision = _decision(TradeSide.SELL, target=Decimal("1.12"))
    opened = engine.process_decision(decision)
    completed = STAMP + timedelta(hours=1)
    candle = _candle(completed, low="1.07", high="1.09", close="1.08", opened="1.085")

    assert engine.process_completed_candles([candle], retrieved_at=completed + timedelta(minutes=59)) == ()
    assert engine.get_position_for_cycle(opened.cycle.cycle_id).status == "open"
    engine.process_completed_candles([candle], retrieved_at=completed + timedelta(hours=1))

    closed = engine.get_position_for_cycle(opened.cycle.cycle_id)
    assert closed.status == "closed"
    assert closed.close_reason == "take_profit"
    assert closed.realized_pnl > 0


def test_insufficient_balance_rejects_without_creating_position(tmp_path):
    store = PaperAccountStore(tmp_path / "sim.sqlite3")
    store.create_account(initial_balance=Decimal("1"))

    result = PaperTradingEngine(store).process_decision(_decision())

    assert result.cycle.status is CycleStatus.RISK_REJECTED
    assert result.position is None
    assert store.get_account().cash_balance == Decimal("1")
    assert store.assert_ledger_reconciles()


def test_max_drawdown_liquidates_and_freezes_account(tmp_path):
    store = PaperAccountStore(tmp_path / "sim.sqlite3")
    store.create_account()
    engine = PaperTradingEngine(store, config=PaperTradingConfig(
        max_drawdown_fraction=Decimal("0.00001")
    ))
    opened = engine.process_decision(_decision())
    completed = STAMP + timedelta(hours=1)
    engine.process_completed_candles(
        [_candle(completed, low="1.099", high="1.101", close="1.099")],
        retrieved_at=completed + timedelta(hours=1),
    )

    position = engine.get_position_for_cycle(opened.cycle.cycle_id)
    assert position.status == "closed"
    assert position.close_reason == "max_drawdown_liquidation"
    assert store.get_account().status == "frozen"
    assert store.assert_ledger_reconciles()
