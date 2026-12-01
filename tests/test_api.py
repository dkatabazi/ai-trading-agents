from __future__ import annotations

from fastapi.testclient import TestClient

from app import app


client = TestClient(app)


def test_health_endpoint():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_run_returns_three_ual_v2_vote_messages():
    response = client.post(
        "/run",
        json={
            "proposal": {
                "v": 2,
                "src": "entry_ai",
                "act": "PROPOSE",
                "obj": "trade_decision",
                "constraints": {"min_rr": 1.5},
                "decision": {
                    "side": "BUY",
                    "rsi": 60,
                    "trap_wick": False,
                    "entry": 100,
                    "sl": 99,
                    "tp": 102,
                },
            }
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert [vote["src"] for vote in body["votes"]] == [
        "trend_ai",
        "trap_ai",
        "risk_ai",
    ]
    assert all(vote["v"] == 2 for vote in body["votes"])
    assert all(vote["act"] == "VOTE" for vote in body["votes"])


def test_run_approves_when_two_agents_vote_yes():
    response = client.post(
        "/run",
        json={
            "proposal": {
                "src": "entry_ai",
                "constraints": {"min_rr": 1.5},
                "decision": {
                    "side": "BUY",
                    "rsi": 60,
                    "trap_wick": False,
                    "entry": 100,
                    "sl": 99,
                    "tp": 102,
                },
            }
        },
    )

    body = response.json()
    assert body["result"]["act"] == "EXEC"
    assert body["result"]["obj"] == "trade_execution"
    assert body["result"]["dst"] == "broker_or_bot"
    assert body["result"]["decision"]["size"] == 0.02
    assert body["result"]["decision"]["approved_votes"] == 3


def test_run_rejects_when_fewer_than_two_agents_vote_yes():
    response = client.post(
        "/run",
        json={
            "proposal": {
                "src": "entry_ai",
                "constraints": {"min_rr": 1.5},
                "decision": {
                    "side": "SELL",
                    "rsi": 60,
                    "trap_wick": True,
                    "entry": 100,
                    "sl": 101,
                    "tp": 97,
                },
            }
        },
    )

    body = response.json()
    assert body["result"]["act"] == "ERROR"
    assert body["result"]["obj"] == "trade_rejected"
    assert body["result"]["decision"] == {
        "exec": False,
        "reason": "1/3 votes approved",
    }


def test_missing_decision_still_uses_vote_defaults():
    response = client.post("/run", json={"proposal": {}})

    assert response.status_code == 200
    body = response.json()
    assert body["result"]["act"] == "ERROR"


def test_invalid_request_body_returns_validation_error():
    response = client.post("/run", json={})

    assert response.status_code == 422
