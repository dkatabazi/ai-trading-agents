from datetime import datetime

import pytest

from src.market_intelligence.messages import ual2_make


def test_ual2_make_preserves_v2_message_fields():
    message = ual2_make(
        src="trend_ai",
        dst="simulation_team",
        act="VOTE",
        obj="simulation_review",
        conf=0.8,
        goal="evaluate_simulation_proposal",
        constraints={"min_rr": 1.5},
        evidence=["example"],
        rule={"name": "demo"},
        decision={"vote": 1},
        trace=["evaluate", "vote"]
    )

    assert set(message) == {
        "v", "id", "src", "dst", "act", "obj", "conf", "goal",
        "constraints", "evidence", "rule", "decision", "trace", "ts"
    }
    assert message["v"] == 2
    assert len(message["id"]) == 10
    assert message["src"] == "trend_ai"
    assert message["act"] == "VOTE"
    assert message["constraints"] == {"min_rr": 1.5}
    assert message["decision"] == {"vote": 1}
    assert datetime.fromisoformat(message["ts"]).utcoffset() is not None


def test_ual2_make_uses_existing_default_fields():
    message = ual2_make(src="example")

    assert message["act"] == "INFORM"
    assert message["constraints"] == {}
    assert message["evidence"] == []
    assert message["rule"] == {}
    assert message["decision"] == {}
    assert message["trace"] == []


def test_ual2_make_rejects_invalid_action():
    with pytest.raises(ValueError, match="bad act"):
        ual2_make(src="test", act="INVALID")
