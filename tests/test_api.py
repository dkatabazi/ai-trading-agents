from fastapi.testclient import TestClient

from app import ExecAI, RiskAI, TrapAI, TrendAI, app, ual2_make

client = TestClient(app)


def proposal(side="BUY", rsi=60, trap=False, entry=100, sl=99, tp=102):
    return {
        "v": 2,
        "src": "entry_ai",
        "act": "PROPOSE",
        "decision": {
            "side": side,
            "rsi": rsi,
            "trap_wick": trap,
            "entry": entry,
            "sl": sl,
            "tp": tp,
        },
    }


def test_health_is_simulation_only():
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["order_execution"] is False


def test_valid_proposal_returns_three_votes_and_simulation_assessment():
    response = client.post("/run", json={"proposal": proposal()})
    assert response.status_code == 200
    body = response.json()
    assert [v["src"] for v in body["votes"]] == ["trend_ai", "trap_ai", "risk_ai"]
    assert all(v["act"] == "VOTE" for v in body["votes"])
    assert body["result"]["act"] == "INFORM"
    assert body["result"]["decision"]["status"] == "SIMULATION_APPROVED"
    assert body["result"]["decision"]["execution"] == "NOT_EXECUTED"


def test_sell_proposal_with_correct_levels_is_valid():
    response = client.post("/run", json={"proposal": proposal("SELL", 40, False, 100, 101, 97)})
    assert response.status_code == 200
    assert response.json()["result"]["act"] == "INFORM"


def test_trap_is_a_mandatory_veto():
    response = client.post("/run", json={"proposal": proposal(trap=True)})
    body = response.json()
    assert body["result"]["act"] == "ERROR"
    assert "trap_ai" in body["result"]["decision"]["reason"]


def test_trend_disagreement_rejects():
    response = client.post("/run", json={"proposal": proposal(side="BUY", rsi=40)})
    assert response.json()["result"]["act"] == "ERROR"


def test_server_minimum_rr_cannot_be_overridden_by_caller():
    p = proposal(tp=100.5)
    p["constraints"] = {"min_rr": 0.01}
    response = client.post("/run", json={"proposal": p})
    assert response.status_code == 200
    assert response.json()["result"]["act"] == "ERROR"


def test_wrong_side_buy_levels_rejected():
    response = client.post("/run", json={"proposal": proposal(sl=101, tp=102)})
    assert response.status_code == 422


def test_wrong_side_sell_levels_rejected():
    response = client.post("/run", json={"proposal": proposal("SELL", 40, False, 100, 99, 97)})
    assert response.status_code == 422


def test_empty_or_missing_decision_is_rejected_not_approved():
    for body in ({"proposal": {}}, {"proposal": {"v": 2, "act": "PROPOSE", "src": "x"}}):
        response = client.post("/run", json=body)
        assert response.status_code == 422


def test_invalid_side_is_rejected():
    p = proposal()
    p["decision"]["side"] = "HOLD"
    assert client.post("/run", json={"proposal": p}).status_code == 422


def test_rsi_out_of_range_is_rejected():
    p = proposal(rsi=101)
    assert client.post("/run", json={"proposal": p}).status_code == 422


def test_nan_and_infinity_are_rejected():
    for value in ("NaN", "Infinity", "-Infinity"):
        p = proposal(entry=value)
        assert client.post("/run", json={"proposal": p}).status_code == 422


def test_boolean_is_not_accepted_as_price():
    p = proposal(entry=True)
    assert client.post("/run", json={"proposal": p}).status_code == 422


def test_zero_and_negative_prices_are_rejected():
    for entry in (0, -1):
        p = proposal(entry=entry, sl=entry - 1, tp=entry + 2)
        assert client.post("/run", json={"proposal": p}).status_code == 422


def test_non_object_proposal_is_rejected():
    assert client.post("/run", json={"proposal": []}).status_code == 422


def test_invalid_envelope_is_rejected():
    assert client.post("/run", json={}).status_code == 422


def test_extra_envelope_fields_are_rejected():
    assert client.post("/run", json={"proposal": proposal(), "unexpected": True}).status_code == 422


def test_ual2_rejects_unknown_actions_and_invalid_confidence():
    try:
        ual2_make("agent", act="INVALID")
    except ValueError as error:
        assert str(error) == "bad act: INVALID"
    else:
        raise AssertionError("Unknown UAL action should raise ValueError")

    try:
        ual2_make("agent", conf=float("nan"))
    except ValueError:
        pass
    else:
        raise AssertionError("Non-finite confidence should be rejected")


def test_agents_require_explicit_validated_input():
    p = {"decision": {"side": "BUY", "rsi": 60, "trap_wick": False,
                      "entry": 100, "sl": 99, "tp": 102}}
    assert TrendAI().vote(p)["vote"] == 1
    assert TrapAI().vote(p)["vote"] == 1
    assert RiskAI().vote(p)["vote"] == 1


def test_exec_ai_rejects_missing_or_duplicate_votes():
    p = {"decision": {"side": "BUY"}}
    assert ExecAI().decide([], p)["approved"] is False
    votes = [
        {"src": "trend_ai", "decision": {"vote": 1}},
        {"src": "trend_ai", "decision": {"vote": 1}},
        {"src": "risk_ai", "decision": {"vote": 1}},
    ]
    assert ExecAI().decide(votes, p)["approved"] is False


def test_exec_ai_vetoes_any_required_agent_no_vote():
    p = {"decision": {"side": "BUY"}}
    votes = [
        {"src": "trend_ai", "decision": {"vote": 1}},
        {"src": "trap_ai", "decision": {"vote": 0}},
        {"src": "risk_ai", "decision": {"vote": 1}},
    ]
    assert ExecAI().decide(votes, p)["approved"] is False
