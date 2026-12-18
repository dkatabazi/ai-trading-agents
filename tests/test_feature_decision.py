from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from time import sleep

import pytest

from src.market_intelligence.agent_adapter import (
    AgentFeatureInputs,
    FeatureAgentAdapter,
    FeatureReadiness,
)
from src.market_intelligence.feature_calculator import (
    DataQuality,
    FeatureSet,
    FeatureStatus,
    FeatureValue,
    WickFeatures,
)
from src.market_intelligence.feature_decision import (
    FeatureDecisionCoordinator,
)
from src.market_intelligence.instruments import INSTRUMENTS
from src.market_intelligence.market_data_service import RetrievalStatus
from src.market_intelligence.providers import DataStatus, Timeframe

_UNSET = object()


def make_inputs():
    return AgentFeatureInputs(
        readiness=FeatureReadiness.READY,
        trend_proposal={
            "decision": {"side": "BUY", "rsi": Decimal("60")}
        },
        trap_proposal={"decision": {"side": "BUY", "trap_wick": False}},
        risk_proposal={
            "decision": {
                "side": "BUY",
                "entry": 100,
                "sl": 99,
                "tp": 102,
            },
            "constraints": {"min_rr": 1.5},
        },
    )


def make_ready_features():
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    return FeatureSet(
        symbol=INSTRUMENTS[0].symbol,
        timeframe=Timeframe.MINUTE_5,
        as_of=now - timedelta(minutes=5),
        retrieved_at=now,
        rsi=FeatureValue(
            value=Decimal("60"),
            status=FeatureStatus.AVAILABLE,
            required_candles=15,
            available_candles=20,
        ),
        wick=WickFeatures(
            upper_wick=Decimal("0.2"),
            lower_wick=Decimal("0.6"),
            body=Decimal("0.2"),
            candle_range=Decimal("1"),
            upper_wick_ratio=Decimal("0.2"),
            lower_wick_ratio=Decimal("0.6"),
            body_ratio=Decimal("0.2"),
            status=FeatureStatus.AVAILABLE,
        ),
        quality=DataQuality(
            retrieval_status=RetrievalStatus.SUCCESS,
            source="fixture",
            candle_count=20,
            data_statuses=(DataStatus.HISTORICAL,) * 20,
        ),
    )


class StubVoter:
    def __init__(self, name, result):
        self.name = name
        self.result = result
        self.calls = []

    def vote(self, proposal):
        self.calls.append(proposal)
        return self.result


def make_coordinator(
    *,
    trend_result=_UNSET,
    trap_result=_UNSET,
    risk_result=_UNSET,
    trend_name="trend_ai",
    trap_name="trap_ai",
    risk_name="risk_ai",
):
    trend = StubVoter(
        trend_name,
        {"vote": 1} if trend_result is _UNSET else trend_result,
    )
    trap = StubVoter(
        trap_name,
        {"vote": 0} if trap_result is _UNSET else trap_result,
    )
    risk = StubVoter(
        risk_name,
        {"vote": 1} if risk_result is _UNSET else risk_result,
    )
    coordinator = FeatureDecisionCoordinator(
        trend_ai=trend,
        trap_ai=trap,
        risk_ai=risk,
    )
    return coordinator, (trend, trap, risk)


@pytest.mark.parametrize(
    "readiness",
    [
        FeatureReadiness.STALE,
        FeatureReadiness.EMPTY,
        FeatureReadiness.INSUFFICIENT_HISTORY,
        FeatureReadiness.UNDEFINED,
    ],
)
def test_non_ready_features_reject_without_invoking_voters(readiness):
    coordinator, voters = make_coordinator()

    result = coordinator.decide(replace(make_inputs(), readiness=readiness))

    assert result.approved is False
    assert result.reason == f"features_not_ready:{readiness.value}"
    assert result.voter_results == ()
    assert all(voter.calls == [] for voter in voters)


@pytest.mark.parametrize(
    "missing_proposal",
    ["trend_proposal", "trap_proposal", "risk_proposal"],
)
def test_missing_required_proposal_rejects_without_invoking_voters(
    missing_proposal,
):
    coordinator, voters = make_coordinator()
    inputs = replace(make_inputs(), **{missing_proposal: None})

    result = coordinator.decide(inputs)

    assert result.approved is False
    assert result.reason == "missing_or_malformed_proposal"
    assert result.voter_results == ()
    assert all(voter.calls == [] for voter in voters)


@pytest.mark.parametrize(
    ("proposal_field", "proposal"),
    [
        ("trend_proposal", {"decision": {"side": "BUY"}}),
        (
            "trap_proposal",
            {"decision": {"side": "BUY"}},
        ),
        (
            "risk_proposal",
            {"decision": {"entry": 100, "sl": 99}},
        ),
    ],
)
def test_missing_required_proposal_fields_reject_without_invoking_voters(
    proposal_field,
    proposal,
):
    coordinator, voters = make_coordinator()
    inputs = replace(
        make_inputs(),
        **{proposal_field: proposal},
    )

    result = coordinator.decide(inputs)

    assert result.approved is False
    assert result.reason == "missing_or_malformed_proposal"
    assert result.voter_results == ()
    assert all(voter.calls == [] for voter in voters)


@pytest.mark.parametrize(
    "risk_proposal",
    [
        {
            "decision": {
                "side": "BUY",
                "entry": "NaN",
                "sl": 99,
                "tp": 102,
            }
        },
        {
            "decision": {
                "side": "BUY",
                "entry": 100,
                "sl": 101,
                "tp": 102,
            }
        },
        {
            "decision": {
                "side": "BUY",
                "entry": 100,
                "sl": 99,
                "tp": 102,
            },
            "constraints": None,
        },
        {
            "decision": {
                "entry": 100,
                "sl": 99,
                "tp": 102,
            }
        },
        {
            "decision": {
                "side": "SELL",
                "entry": 100,
                "sl": 99,
                "tp": 102,
            }
        },
    ],
)
def test_invalid_risk_proposal_rejects_before_invoking_voters(risk_proposal):
    coordinator, voters = make_coordinator(
        trend_result={"vote": 1},
        trap_result={"vote": 1},
        risk_result={"vote": 1},
    )
    inputs = replace(
        make_inputs(),
        risk_proposal=risk_proposal,
    )

    result = coordinator.decide(inputs)

    assert result.approved is False
    assert result.reason == "missing_or_malformed_proposal"
    assert result.voter_results == ()
    assert all(voter.calls == [] for voter in voters)


def test_each_voter_is_invoked_once_and_results_are_preserved():
    coordinator, voters = make_coordinator(
        trend_result={"vote": 1, "note": "trend"},
        trap_result={"vote": 0, "note": "wick"},
        risk_result={"vote": 1, "rr": 2.0, "max_size": 0.02},
    )

    result = coordinator.decide(make_inputs())

    assert result.approved is True
    assert result.reason == "approved:2/3_votes;risk_ai_approved"
    assert tuple(voter.name for voter in voters) == tuple(
        vote.source for vote in result.voter_results
    )
    assert tuple(vote.result for vote in result.voter_results) == (
        {"vote": 1, "note": "trend"},
        {"vote": 0, "note": "wick"},
        {"vote": 1, "rr": 2.0, "max_size": 0.02},
    )
    assert all(len(voter.calls) == 1 for voter in voters)


def test_adapter_and_real_voters_approve_a_valid_feature_backed_proposal():
    inputs = FeatureAgentAdapter(
        minimum_adverse_wick_ratio=Decimal("0.5"),
    ).adapt(
        {
            "decision": {
                "side": "BUY",
                "entry": Decimal("100"),
                "sl": Decimal("99"),
                "tp": Decimal("102"),
            },
            "constraints": {"min_rr": Decimal("1.5")},
        },
        make_ready_features(),
    )

    result = FeatureDecisionCoordinator().decide(inputs)

    assert result.approved is True
    assert result.reason == "approved:3/3_votes;risk_ai_approved"
    assert {vote.source for vote in result.voter_results} == {
        "trend_ai",
        "trap_ai",
        "risk_ai",
    }


def test_duplicate_voter_sources_reject_after_preserving_results():
    coordinator, voters = make_coordinator(
        trend_name="risk_ai",
    )

    result = coordinator.decide(make_inputs())

    assert result.approved is False
    assert result.reason == "duplicate_voter_sources"
    assert len(result.voter_results) == 3
    assert all(len(voter.calls) == 1 for voter in voters)


@pytest.mark.parametrize(
    ("vote_result", "expected_reason"),
    [
        (None, "unavailable_vote"),
        ({}, "missing_vote"),
        ({"vote": None}, "unavailable_vote"),
        ({"vote": True}, "malformed_vote"),
        ({"vote": "1"}, "malformed_vote"),
        ({"vote": 2}, "malformed_vote"),
    ],
)
def test_unavailable_missing_and_malformed_votes_reject(
    vote_result,
    expected_reason,
):
    coordinator, voters = make_coordinator(trap_result=vote_result)

    result = coordinator.decide(make_inputs())

    assert result.approved is False
    assert result.reason == expected_reason
    assert len(result.voter_results) == 3
    assert all(len(voter.calls) == 1 for voter in voters)


def test_risk_ai_rejection_overrides_two_other_yes_votes():
    coordinator, voters = make_coordinator(
        trend_result={"vote": 1},
        trap_result={"vote": 1},
        risk_result={"vote": 0},
    )

    result = coordinator.decide(make_inputs())

    assert result.approved is False
    assert result.reason == "risk_ai_rejected"
    assert len(result.voter_results) == 3
    assert all(len(voter.calls) == 1 for voter in voters)


def test_trap_warning_veto_cannot_be_overridden_by_two_other_votes():
    coordinator, voters = make_coordinator(
        trend_result={"vote": 1},
        trap_result={"vote": 1},
        risk_result={"vote": 1},
    )
    inputs = replace(
        make_inputs(),
        trap_proposal={
            "decision": {
                "side": "BUY",
                "trap_wick": True,
                "critical_warning": True,
            }
        },
    )

    result = coordinator.decide(inputs)

    assert result.approved is False
    assert result.reason == "trap_critical_warning_veto"
    assert len(result.voter_results) == 3
    assert all(len(voter.calls) == 1 for voter in voters)


def test_noncritical_trap_signal_does_not_become_hard_veto():
    coordinator, _ = make_coordinator(
        trend_result={"vote": 1},
        trap_result={"vote": 0},
        risk_result={"vote": 1},
    )
    inputs = replace(
        make_inputs(),
        trap_proposal={
            "decision": {
                "side": "BUY",
                "trap_wick": True,
                "critical_warning": False,
            }
        },
    )

    result = coordinator.decide(inputs)

    assert result.approved is True


def test_one_yes_vote_rejects_even_when_risk_ai_approves():
    coordinator, _ = make_coordinator(
        trend_result={"vote": 0},
        trap_result={"vote": 0},
        risk_result={"vote": 1},
    )

    result = coordinator.decide(make_inputs())

    assert result.approved is False
    assert result.reason == "insufficient_yes_votes:1/3"


def test_agent_exception_isolated_and_fails_cycle_closed():
    class FailedVoter(StubVoter):
        def vote(self, proposal):
            raise RuntimeError("private provider detail must not escape")

    coordinator = FeatureDecisionCoordinator(
        trend_ai=FailedVoter("trend_ai", None),
        trap_ai=StubVoter("trap_ai", {"vote": 1}),
        risk_ai=StubVoter("risk_ai", {"vote": 1}),
    )

    result = coordinator.decide(make_inputs())

    assert not result.approved
    assert result.reason == "agent_failure:trend_ai"
    assert result.voter_results[0].result == {
        "vote": None, "_error_code": "agent_failure"
    }
    assert "private provider detail" not in repr(result)


def test_agent_timeout_is_bounded_and_fails_cycle_closed():
    class SlowVoter(StubVoter):
        def vote(self, proposal):
            sleep(0.05)
            return {"vote": 1}

    coordinator = FeatureDecisionCoordinator(
        trend_ai=SlowVoter("trend_ai", None),
        trap_ai=StubVoter("trap_ai", {"vote": 1}),
        risk_ai=StubVoter("risk_ai", {"vote": 1}),
        voter_timeout_seconds=0.01,
    )

    result = coordinator.decide(make_inputs())

    assert not result.approved
    assert result.reason == "agent_timeout:trend_ai"
