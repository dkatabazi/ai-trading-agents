"""Helpers for constructing UAL v2 messages."""

from datetime import datetime, timedelta, timezone
import uuid


# Uganda time (UTC+3)
TZ = timezone(timedelta(hours=3))

ACTS = {
    "PING", "ACK", "QUERY", "INFORM",
    "PROPOSE", "VOTE", "EXEC", "ERROR"
}


def ts_now():
    return datetime.now(TZ).isoformat(timespec="seconds")


def make_id():
    return uuid.uuid4().hex[:10]


def ual2_make(
    src,
    dst="*",
    act="INFORM",
    obj="general",
    conf=1.0,
    goal="",
    constraints=None,
    evidence=None,
    rule=None,
    decision=None,
    trace=None
):
    if act not in ACTS:
        raise ValueError(f"bad act: {act}")

    return {
        "v": 2,
        "id": make_id(),
        "src": src,
        "dst": dst,
        "act": act,
        "obj": obj,
        "conf": float(conf),
        "goal": goal,
        "constraints": constraints or {},
        "evidence": evidence or [],
        "rule": rule or {},
        "decision": decision or {},
        "trace": trace or [],
        "ts": ts_now()
    }
