from app import ExecAI, RiskAI, TrapAI, TrendAI, ual2_make


def test_trend_ai_agrees_with_buy_at_rsi_50_or_above():
    assert TrendAI().vote({"decision": {"side": "BUY", "rsi": 50}})["vote"] == 1


def test_trend_ai_disagrees_with_buy_below_rsi_50():
    assert TrendAI().vote({"decision": {"side": "BUY", "rsi": 49}})["vote"] == 0


def test_trend_ai_agrees_with_sell_at_rsi_50_or_below():
    assert TrendAI().vote({"decision": {"side": "SELL", "rsi": 50}})["vote"] == 1


def test_trap_ai_rejects_trap_wicks():
    assert TrapAI().vote({"decision": {"trap_wick": True}})["vote"] == 0


def test_trap_ai_accepts_no_trap_wick():
    assert TrapAI().vote({"decision": {"trap_wick": False}})["vote"] == 1


def test_risk_ai_calculates_reward_to_risk_and_accepts_threshold():
    proposal = {
        "constraints": {"min_rr": 1.5},
        "decision": {"entry": 100, "sl": 99, "tp": 102},
    }

    result = RiskAI().vote(proposal)

    assert result == {"vote": 1, "rr": 2.0, "max_size": 0.02}


def test_risk_ai_rejects_inadequate_reward_to_risk():
    proposal = {
        "constraints": {"min_rr": 2.0},
        "decision": {"entry": 100, "sl": 99, "tp": 101},
    }

    assert RiskAI().vote(proposal)["vote"] == 0


def test_risk_ai_rejects_zero_risk():
    proposal = {
        "constraints": {"min_rr": 1.5},
        "decision": {"entry": 100, "sl": 100, "tp": 102},
    }

    assert RiskAI().vote(proposal)["vote"] == 0


def test_missing_decision_fields_use_safe_defaults():
    assert TrendAI().vote({}) == {"vote": 1, "note": "rsi=50"}
    assert TrapAI().vote({}) == {"vote": 1, "note": "no_trap"}
    assert RiskAI().vote({}) == {"vote": 0, "rr": 0.0, "max_size": 0.02}


def test_exec_ai_uses_empty_decision_fallback():
    votes = [
        {"decision": {"vote": 1}},
        {"decision": {"vote": 1}},
        {},
    ]

    result = ExecAI().decide(votes, {})

    assert result == {
        "exec": True,
        "final": {"size": 0.01, "approved_votes": 2},
    }


def test_exec_ai_uses_minimum_available_size():
    votes = [
        {"decision": {"vote": 1, "max_size": 0.01}},
        {"decision": {"vote": 1, "max_size": 0.02}},
        {"decision": {"vote": 0}},
    ]

    result = ExecAI().decide(votes, {"decision": {"side": "BUY"}})

    assert result["exec"] is True
    assert result["final"] == {
        "side": "BUY",
        "size": 0.01,
        "approved_votes": 2,
    }


def test_ual2_make_rejects_unknown_actions():
    try:
        ual2_make("trend_ai", act="INVALID")
    except ValueError as error:
        assert str(error) as error == "bad act: INVALID"
    else:
        raise AssertionError("Unknown UAL action should raise ValueError")

