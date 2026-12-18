from datetime import datetime, timezone
from decimal import Decimal
import sqlite3

import pytest

from src.market_intelligence.paper_account import (
    CycleStatus,
    LedgerKind,
    PaperAccountError,
    PaperAccountStore,
)


def test_new_usd_account_has_default_capital_and_audited_funding(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")

    account = store.create_account()

    assert account.currency == "USD"
    assert account.initial_balance == Decimal("10000.00")
    assert account.available_balance == account.equity == Decimal("10000.00")
    entries = store.list_entries()
    assert len(entries) == 1
    assert entries[0].kind is LedgerKind.INITIAL_FUNDING
    assert entries[0].amount == account.initial_balance


def test_account_creation_cannot_silently_reset_or_replenish_capital(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    first = store.create_account()
    store.post_entry(
        account_id=first.account_id,
        entry_id="fee-1",
        idempotency_key="fee-1",
        kind=LedgerKind.COMMISSION,
        amount=Decimal("-10"),
    )

    repeated = store.create_account(initial_balance=Decimal("50000"))

    assert repeated.cash_balance == Decimal("9990.00")
    assert repeated.initial_balance == Decimal("10000.00")
    assert len(store.list_entries()) == 2


def test_ledger_update_is_atomic_idempotent_and_uses_decimal(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    account = store.create_account()
    entry = store.post_entry(
        account_id=account.account_id,
        entry_id="close-1",
        idempotency_key="cycle-position-close",
        kind=LedgerKind.REALIZED_PNL,
        amount=Decimal("12.35"),
        reference="position-1",
        metadata={"reason": "take_profit"},
    )
    duplicate = store.post_entry(
        account_id=account.account_id,
        entry_id="close-1",
        idempotency_key="cycle-position-close",
        kind=LedgerKind.REALIZED_PNL,
        amount=Decimal("12.35"),
        reference="position-1",
        metadata={"reason": "take_profit"},
    )

    updated = store.get_account()
    assert duplicate == entry
    assert updated.cash_balance == Decimal("10012.35")
    assert updated.realized_pnl == Decimal("12.35")
    assert len(store.list_entries()) == 2
    assert store.assert_ledger_reconciles()
    assert len(store.list_snapshots()) == 2


def test_reused_idempotency_key_with_different_entry_is_rejected(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    account = store.create_account()
    store.post_entry(
        account_id=account.account_id,
        entry_id="entry-1",
        idempotency_key="stable-key",
        kind=LedgerKind.COMMISSION,
        amount=Decimal("-1"),
    )

    with pytest.raises(PaperAccountError, match="reused"):
        store.post_entry(
            account_id=account.account_id,
            entry_id="entry-2",
            idempotency_key="stable-key",
            kind=LedgerKind.COMMISSION,
            amount=Decimal("-2"),
        )
    assert store.get_account().cash_balance == Decimal("9999.00")


def test_overdraw_rolls_back_without_ledger_or_balance_change(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    account = store.create_account()

    with pytest.raises(PaperAccountError, match="overdraw"):
        store.post_entry(
            account_id=account.account_id,
            entry_id="overspend",
            idempotency_key="overspend",
            kind=LedgerKind.COMMISSION,
            amount=Decimal("-10001"),
        )

    assert store.get_account().cash_balance == Decimal("10000.00")
    assert len(store.list_entries()) == 1


def test_reservations_change_available_margin_not_equity(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    account = store.create_account()
    store.post_entry(
        account_id=account.account_id,
        entry_id="reserve-1",
        idempotency_key="reserve-1",
        kind=LedgerKind.RESERVED,
        amount=Decimal("250"),
    )

    reserved = store.get_account()
    assert reserved.cash_balance == Decimal("10000.00")
    assert reserved.available_balance == Decimal("9750.00")
    assert reserved.reserved_margin == Decimal("250")
    assert reserved.equity == Decimal("10000.00")
    assert store.assert_ledger_reconciles()


def test_cycle_creation_and_transitions_are_durable_and_idempotent(tmp_path):
    database = tmp_path / "simulation.sqlite3"
    store = PaperAccountStore(database)
    timestamp = datetime(2026, 12, 17, 13, tzinfo=timezone.utc)
    cycle = store.create_cycle(
        team_id="team-a", symbol="eur/usd", timeframe="1h",
        candle_timestamp=timestamp,
    )
    same_cycle = store.create_cycle(
        team_id="team-a", symbol="EUR/USD", timeframe="1h",
        candle_timestamp=timestamp,
    )
    assert cycle.cycle_id == same_cycle.cycle_id

    store.transition_cycle(cycle.cycle_id, CycleStatus.ANALYZING, event_type="analysis_started")
    decision = {"action": "propose", "direction": "BUY"}
    decided = store.transition_cycle(
        cycle.cycle_id, CycleStatus.DECIDED,
        event_type="decision_saved", decision=decision,
    )
    retried = store.transition_cycle(
        cycle.cycle_id, CycleStatus.DECIDED,
        event_type="decision_saved", decision=decision,
    )
    assert retried == decided

    reopened = PaperAccountStore(database)
    recovered = reopened.recoverable_cycles()
    assert len(recovered) == 1
    assert recovered[0].cycle_id == cycle.cycle_id
    assert recovered[0].status is CycleStatus.DECIDED
    assert recovered[0].decision == decision

    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM paper_cycle_events WHERE cycle_id=?",
            (str(cycle.cycle_id),),
        ).fetchone() == (3,)


def test_cycle_transition_conflicts_and_invalid_transitions_reject(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    cycle = store.create_cycle(
        team_id="team-a", symbol="EUR/USD", timeframe="1h",
        candle_timestamp=datetime(2026, 12, 17, 13, tzinfo=timezone.utc),
    )
    with pytest.raises(PaperAccountError, match="invalid"):
        store.transition_cycle(cycle.cycle_id, CycleStatus.POSITION_OPENED, event_type="bad")

    store.transition_cycle(cycle.cycle_id, CycleStatus.ANALYZING, event_type="start")
    decision = {"action": "no_trade"}
    store.transition_cycle(
        cycle.cycle_id, CycleStatus.DECIDED,
        event_type="decision_saved", decision=decision,
    )
    with pytest.raises(PaperAccountError, match="conflicts"):
        store.transition_cycle(
            cycle.cycle_id, CycleStatus.DECIDED,
            event_type="retry", decision={"action": "propose"},
        )


def test_cycle_identity_is_unique_by_team_instrument_timeframe_and_candle(tmp_path):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    stamp = datetime(2026, 12, 17, 13, tzinfo=timezone.utc)
    first = store.create_cycle(
        team_id="team-a", symbol="EUR/USD", timeframe="1h", candle_timestamp=stamp
    )
    assert first.cycle_id == store.create_cycle(
        team_id="team-a", symbol="EUR/USD", timeframe="1h", candle_timestamp=stamp
    ).cycle_id
    assert first.cycle_id != store.create_cycle(
        team_id="team-a", symbol="EUR/USD", timeframe="4h", candle_timestamp=stamp
    ).cycle_id


def test_ledger_rows_are_append_only(tmp_path):
    database = tmp_path / "simulation.sqlite3"
    store = PaperAccountStore(database)
    store.create_account()

    with sqlite3.connect(database) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute(
                "UPDATE paper_ledger_entries SET amount='0' WHERE rowid=1"
            )
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM paper_ledger_entries")


@pytest.mark.parametrize("balance", [Decimal("0"), Decimal("NaN"), Decimal("Infinity")])
def test_initial_account_balance_must_be_positive_finite_decimal(tmp_path, balance):
    store = PaperAccountStore(tmp_path / "simulation.sqlite3")
    with pytest.raises(ValueError):
        store.create_account(initial_balance=balance)
