from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import ValidationError

from src.market_intelligence.trading_contracts import (
    CollectiveAction,
    ProposedTrade,
    SpecialistFinding,
    TeamDecision,
    TradeSide,
    stable_cycle_id,
)


NOW = datetime(2026, 12, 17, 13, tzinfo=timezone.utc)
FINDING = SpecialistFinding(
    agent="trend_agent",
    direction=1,
    confidence=Decimal("0.8"),
    evidence=("higher closes",),
)


def test_cycle_identity_is_stable_and_scoped_to_the_candle():
    first = stable_cycle_id(
        team_id="main", symbol="eur/usd", timeframe="1h", candle_timestamp=NOW
    )
    same_cycle = stable_cycle_id(
        team_id="main",
        symbol="EUR/USD",
        timeframe="1h",
        candle_timestamp=NOW.astimezone(timezone(timedelta(hours=3))),
    )
    next_cycle = stable_cycle_id(
        team_id="main",
        symbol="EUR/USD",
        timeframe="1h",
        candle_timestamp=NOW + timedelta(hours=1),
    )

    assert first == same_cycle
    assert first != next_cycle
    assert isinstance(first, UUID)


def test_cycle_identity_requires_timezone_aware_candle_time():
    with pytest.raises(ValueError, match="timezone-aware"):
        stable_cycle_id(
            team_id="main",
            symbol="EUR/USD",
            timeframe="1h",
            candle_timestamp=datetime(2026, 12, 17, 13),
        )


@pytest.mark.parametrize(
    ("side", "entry", "stop", "target"),
    [
        (TradeSide.BUY, "1.10", "1.09", "1.12"),
        (TradeSide.SELL, "1.10", "1.11", "1.08"),
    ],
)
def test_trade_proposals_are_decimal_and_directionally_valid(
    side, entry, stop, target
):
    proposal = ProposedTrade(
        side=side,
        entry=Decimal(entry),
        stop_loss=Decimal(stop),
        take_profit=Decimal(target),
        units=Decimal("1000"),
    )
    assert proposal.entry == Decimal(entry)


def test_trade_proposal_rejects_wrong_side_stop():
    with pytest.raises(ValidationError):
        ProposedTrade(
            side=TradeSide.BUY,
            entry=Decimal("1.1"),
            stop_loss=Decimal("1.11"),
            take_profit=Decimal("1.12"),
            units=Decimal("1000"),
        )


def test_collective_proposal_requires_no_critical_warning():
    proposal = ProposedTrade(
        side=TradeSide.BUY,
        entry=Decimal("1.1"),
        stop_loss=Decimal("1.09"),
        take_profit=Decimal("1.12"),
        units=Decimal("1000"),
    )
    critical = SpecialistFinding(
        agent="trap_agent",
        direction=-1,
        confidence=Decimal("0.9"),
        evidence=("failed breakout",),
        critical_warning=True,
    )

    with pytest.raises(ValidationError, match="critical specialist warnings"):
        TeamDecision(
            cycle_id=UUID("9a7da638-75e1-4773-80ce-3e87ebad91d6"),
            team_id="main",
            symbol="EUR/USD",
            timeframe="1h",
            candle_timestamp=NOW,
            action=CollectiveAction.PROPOSE,
            findings=(FINDING, critical),
            proposal=proposal,
            rationale="Trend aligned.",
            challenge_summary="Trap warning was raised.",
        )


def test_collective_no_trade_has_no_proposal():
    result = TeamDecision(
        cycle_id=UUID("9a7da638-75e1-4773-80ce-3e87ebad91d6"),
        team_id="main",
        symbol="EUR/USD",
        timeframe="1h",
        candle_timestamp=NOW,
        action=CollectiveAction.NO_TRADE,
        findings=(FINDING,),
        proposal=None,
        rationale="Insufficient agreement.",
        challenge_summary="The challenge stage found unresolved disagreement.",
    )
    assert result.action is CollectiveAction.NO_TRADE
