
from decimal import Decimal

import pytest

from src.market_intelligence.agents import (
    DecisionAI,
    RiskAI,
    TrapAI,
    TrendAI,
)
from src.market_intelligence.messages import ual2_make


_MISSING = object()


def proposal(decision=_MISSING, constraints=_MISSING):
    result = {}

    if decision is not _MISSING:
        result["decision"] = decision

    if constraints is not _MISSING:
        result["constraints"] = constraints

    return result


def test_trend_ai_accepts_buy_with_rsi_above_50():
    result = TrendAI().vote(
        proposal({"side": "BUY", "rsi": 60})
    )
    assert result["vote"] == 1


def test_trend_ai_rejects_buy_with_rsi_below_50():
    result = TrendAI().vote(
        proposal({"side": "BUY", "rsi": 40})
    )
    assert result["vote"] == 0


def test_trend_ai_accepts_sell_with_rsi_below_50():
    result = TrendAI().vote(
        proposal({"side": "SELL", "rsi": 40})
    )
    assert result["vote"] == 1


def test_trend_ai_rejects_invalid_rsi():
    result = TrendAI().vote(
        proposal({"side": "BUY", "rsi": 150})
    )
    assert result["vote"] == 0


def test_trend_ai_rejects_invalid_side():
    result = TrendAI().vote(
        proposal({"side": "HOLD", "rsi": 60})
    )
    assert result["vote"] == 0


def test_trend_ai_uses_defaults_when_decision_missing():
    result = TrendAI().vote(proposal())
    assert result["vote"] == 1


def test_voting_agents_reject_explicit_non_dictionary_decisions():
    for decision in (None, "invalid", [], 42):
        submitted = proposal(decision=decision)

        assert TrendAI().vote(submitted)["vote"] == 0
        assert TrapAI().vote(submitted)["vote"] == 0
        assert RiskAI().vote(submitted)["vote"] == 0


def test_trap_ai_rejects_trap_wick():
    result = TrapAI().vote(
        proposal({"trap_wick": True})
    )
    assert result["vote"] == 0


def test_trap_ai_accepts_no_trap():
    result = TrapAI().vote(
        proposal({"trap_wick": False})
    )
    assert result["vote"] == 1


def test_trap_ai_rejects_invalid_trap_value():
    result = TrapAI().vote(
        proposal({"trap_wick": "false"})
    )
    assert result["vote"] == 0


def test_trap_ai_uses_default_when_decision_missing():
    result = TrapAI().vote(proposal())
    assert result["vote"] == 1


def test_risk_ai_calculates_reward_risk_ratio():
    result = RiskAI().vote(
        proposal(
            {"entry": 100, "sl": 99, "tp": 102},
            {"min_rr": 1.5}
        )
    )

    assert result["vote"] == 1
    assert result["rr"] == 2.0


def test_risk_ai_calculates_reward_risk_ratio_for_sell():
    result = RiskAI().vote(
        proposal(
            {"side": "SELL", "entry": 100, "sl": 101, "tp": 98},
            {"min_rr": 1.5}
        )
    )

    assert result["vote"] == 1
    assert result["rr"] == 2.0


@pytest.mark.parametrize(
    ("target", "caller_minimum", "expected_vote"),
    [
        (100.5, 0.01, 0),
        (102, 100, 1),
    ],
)
def test_risk_ai_uses_server_minimum_rr_not_caller_value(
    target, caller_minimum, expected_vote
):
    result = RiskAI().vote(
        proposal(
            {"entry": 100, "sl": 99, "tp": target},
            {"min_rr": caller_minimum},
        )
    )

    assert result["vote"] == expected_vote


@pytest.mark.parametrize(
    ("side", "entry", "sl", "tp"),
    [
        ("BUY", 100, 101, 102),
        ("BUY", 100, 99, 98),
        ("SELL", 100, 99, 98),
        ("SELL", 100, 101, 102),
    ],
)
def test_risk_ai_rejects_directionally_invalid_stop_or_target(
    side,
    entry,
    sl,
    tp,
):
    result = RiskAI().vote(
        proposal(
            {"side": side, "entry": entry, "sl": sl, "tp": tp},
            {"min_rr": 1.5}
        )
    )

    assert result["vote"] == 0


@pytest.mark.parametrize(
    ("side", "decision"),
    [
        ("BUY", {"side": "BUY", "sl": 99, "tp": 102}),
        ("BUY", {"side": "BUY", "entry": 100, "tp": 102}),
        ("BUY", {"side": "BUY", "entry": 100, "sl": 99}),
        ("SELL", {"side": "SELL", "sl": 101, "tp": 98}),
        ("SELL", {"side": "SELL", "entry": 100, "tp": 98}),
        ("SELL", {"side": "SELL", "entry": 100, "sl": 101}),
    ],
)
def test_risk_ai_rejects_missing_entry_stop_or_target(side, decision):
    result = RiskAI().vote(proposal(decision, {"min_rr": 1.5}))

    assert result["vote"] == 0


@pytest.mark.parametrize(
    ("side", "decision"),
    [
        (
            "BUY",
            {"side": "BUY", "entry": float("nan"), "sl": 99, "tp": 102},
        ),
        (
            "BUY",
            {"side": "BUY", "entry": 100, "sl": float("inf"), "tp": 102},
        ),
        (
            "BUY",
            {"side": "BUY", "entry": 100, "sl": 99, "tp": float("-inf")},
        ),
        (
            "SELL",
            {"side": "SELL", "entry": float("inf"), "sl": 101, "tp": 98},
        ),
        (
            "SELL",
            {"side": "SELL", "entry": 100, "sl": float("nan"), "tp": 98},
        ),
        (
            "SELL",
            {"side": "SELL", "entry": 100, "sl": 101, "tp": float("-inf")},
        ),
    ],
)
def test_risk_ai_rejects_non_finite_prices(side, decision):
    result = RiskAI().vote(proposal(decision, {"min_rr": 1.5}))

    assert result["vote"] == 0


def test_risk_ai_uses_decimal_precision_when_comparing_reward_risk():
    result = RiskAI().vote(
        proposal(
            {
                "side": "BUY",
                "entry": Decimal("1.0000000000000000000000000001"),
                "sl": Decimal("1"),
                "tp": Decimal("1.0000000000000000000000000003"),
            },
            {"min_rr": Decimal("1.5")},
        )
    )

    assert result["vote"] == 1
    assert result["rr"] == 2.0


@pytest.mark.parametrize(
    ("side", "entry", "sl", "tp"),
    [
        (
            "BUY",
            Decimal("1"),
            Decimal("0"),
            Decimal("2.4999999999999999999999999999"),
        ),
        (
            "SELL",
            Decimal("1"),
            Decimal("2"),
            Decimal("-0.4999999999999999999999999999"),
        ),
    ],
)
def test_risk_ai_does_not_round_subthreshold_ratio_up_to_yes(
    side,
    entry,
    sl,
    tp,
):
    result = RiskAI().vote(
        proposal(
            {"side": side, "entry": entry, "sl": sl, "tp": tp},
            {"min_rr": Decimal("1.5")},
        )
    )

    assert result["rr"] == 1.5
    assert result["vote"] == 0


@pytest.mark.parametrize(
    ("side", "entry", "sl", "tp"),
    [
        ("BUY", Decimal("1"), Decimal("0"), Decimal("2.5")),
        ("SELL", Decimal("1"), Decimal("2"), Decimal("-0.5")),
    ],
)
def test_risk_ai_approves_exact_reward_risk_threshold(side, entry, sl, tp):
    result = RiskAI().vote(
        proposal(
            {"side": side, "entry": entry, "sl": sl, "tp": tp},
            {"min_rr": Decimal("1.5")},
        )
    )

    assert result["rr"] == 1.5
    assert result["vote"] == 1


def test_risk_ai_rejects_decimal_arithmetic_overflow():
    result = RiskAI().vote(
        proposal(
            {
                "side": "BUY",
                "entry": Decimal("1e9999999"),
                "sl": Decimal("1e9999998"),
                "tp": Decimal("1e10000000"),
            },
            {"min_rr": Decimal("1.5")},
        )
    )

    assert result["vote"] == 0


def test_risk_ai_rejects_inadequate_ratio():
    result = RiskAI().vote(
        proposal(
            {"entry": 100, "sl": 99, "tp": 101},
            {"min_rr": 1.5}
        )
    )

    assert result["vote"] == 0


def test_risk_ai_rejects_zero_risk():
    result = RiskAI().vote(
        proposal(
            {"entry": 100, "sl": 100, "tp": 102}
        )
    )

    assert result["vote"] == 0


def test_risk_ai_rejects_invalid_price():
    result = RiskAI().vote(
        proposal(
            {"entry": "invalid", "sl": 99, "tp": 102}
        )
    )

    assert result["vote"] == 0


def test_risk_ai_rejects_invalid_minimum_rr():
    result = RiskAI().vote(
        proposal(
            {"entry": 100, "sl": 99, "tp": 102},
            {"min_rr": float("nan")}
        )
    )

    assert result["vote"] == 0


def test_risk_ai_uses_default_minimum_rr_when_constraints_are_missing():
    result = RiskAI().vote(
        proposal({"entry": 100, "sl": 99, "tp": 102})
    )

    assert result["vote"] == 1


def test_risk_ai_rejects_explicit_non_dictionary_constraints():
    for constraints in (None, "invalid", [], 42):
        result = RiskAI().vote(
            proposal(
                {"entry": 100, "sl": 99, "tp": 102},
                constraints
            )
        )

        assert result["vote"] == 0


def test_decision_ai_approves_two_valid_votes():
    votes = [
        {"decision": {"vote": 1, "max_size": 0.02}},
        {"decision": {"vote": 1, "max_size": 0.01}},
        {"decision": {"vote": 0}}
    ]

    result = DecisionAI().decide(
        votes,
        proposal({"side": "BUY"})
    )

    assert result["approved"] is True
    assert result["final"]["size"] == 0.01
    assert result["final"]["approved_votes"] == 2
    assert result["final"]["simulation_only"] is True


def test_decision_ai_rejects_fewer_than_two_votes():
    votes = [
        {"decision": {"vote": 1}},
        {"decision": {"vote": 0}},
        {"decision": {"vote": 0}}
    ]

    result = DecisionAI().decide(votes, proposal())

    assert result["approved"] is False


def test_decision_ai_ignores_malformed_votes():
    votes = [
        {"decision": {"vote": 1}},
        {"decision": None},
        {"decision": {"vote": "yes"}}
    ]

    result = DecisionAI().decide(votes, proposal())

    assert result["approved"] is False
