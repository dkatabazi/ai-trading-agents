from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict


TZ = timezone(timedelta(hours=3))
ACTS = {"PING", "ACK", "QUERY", "INFORM", "PROPOSE", "VOTE", "EXEC", "ERROR"}
SERVER_MIN_RR = Decimal("1.5")
MAX_DECIMAL_VALUE = Decimal("1e18")


def ts_now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def make_id() -> str:
    return uuid.uuid4().hex[:10]


def ual2_make(
    src: str,
    dst: str = "*",
    act: str = "INFORM",
    obj: str = "general",
    conf: float = 1.0,
    goal: str = "",
    constraints: dict[str, Any] | None = None,
    evidence: list[Any] | None = None,
    rule: dict[str, Any] | None = None,
    decision: dict[str, Any] | None = None,
    trace: list[Any] | None = None,
) -> dict[str, Any]:
    if act not in ACTS:
        raise ValueError(f"bad act: {act}")
    if not math.isfinite(float(conf)) or not 0 <= float(conf) <= 1:
        raise ValueError("conf must be finite and between 0 and 1")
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
        "ts": ts_now(),
    }


class ProposalEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    proposal: dict[str, Any]


def _decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise HTTPException(status_code=422, detail=f"{field} must be a finite number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise HTTPException(status_code=422, detail=f"{field} must be a finite number") from None
    if not result.is_finite() or abs(result) > MAX_DECIMAL_VALUE:
        raise HTTPException(status_code=422, detail=f"{field} must be a finite, reasonable number")
    return result


def validate_proposal(proposal: Any) -> dict[str, Any]:
    if not isinstance(proposal, dict):
        raise HTTPException(status_code=422, detail="proposal must be an object")
    if proposal.get("v") != 2 or proposal.get("act") != "PROPOSE":
        raise HTTPException(status_code=422, detail="proposal must be a UAL v2 PROPOSE message")
    src = proposal.get("src")
    if not isinstance(src, str) or not src.strip() or len(src) > 80:
        raise HTTPException(status_code=422, detail="proposal.src must be a non-empty string of at most 80 characters")
    decision = proposal.get("decision")
    if not isinstance(decision, dict):
        raise HTTPException(status_code=422, detail="proposal.decision must be an object")

    side = decision.get("side")
    if side not in {"BUY", "SELL"}:
        raise HTTPException(status_code=422, detail="decision.side must be BUY or SELL")

    rsi = _decimal(decision.get("rsi"), "decision.rsi")
    if not Decimal("0") <= rsi <= Decimal("100"):
        raise HTTPException(status_code=422, detail="decision.rsi must be between 0 and 100")

    trap_wick = decision.get("trap_wick")
    if not isinstance(trap_wick, bool):
        raise HTTPException(status_code=422, detail="decision.trap_wick must be a boolean")

    entry = _decimal(decision.get("entry"), "decision.entry")
    sl = _decimal(decision.get("sl"), "decision.sl")
    tp = _decimal(decision.get("tp"), "decision.tp")
    if min(entry, sl, tp) <= 0:
        raise HTTPException(status_code=422, detail="entry, sl and tp must be positive")
    if side == "BUY" and not (sl < entry < tp):
        raise HTTPException(status_code=422, detail="BUY requires stop loss < entry < take profit")
    if side == "SELL" and not (tp < entry < sl):
        raise HTTPException(status_code=422, detail="SELL requires take profit < entry < stop loss")

    # Caller-supplied constraints are intentionally not trusted for risk policy.
    return {
        "src": src,
        "side": side,
        "rsi": float(rsi),
        "trap_wick": trap_wick,
        "entry": entry,
        "sl": sl,
        "tp": tp,
    }


class TrendAI:
    name = "trend_ai"

    def vote(self, proposal: dict[str, Any]) -> dict[str, Any]:
        d = proposal["decision"]
        rsi = float(d["rsi"])
        side = d["side"]
        agree = (side == "BUY" and rsi >= 50) or (side == "SELL" and rsi <= 50)
        return {"vote": int(agree), "note": f"rsi={rsi:g}; side={side}"}


class TrapAI:
    name = "trap_ai"

    def vote(self, proposal: dict[str, Any]) -> dict[str, Any]:
        trap = proposal["decision"]["trap_wick"]
        return {"vote": int(not trap), "note": "trap_detected" if trap else "no_trap_flagged"}


class RiskAI:
    name = "risk_ai"

    def vote(self, proposal: dict[str, Any]) -> dict[str, Any]:
        d = proposal["decision"]
        entry, sl, tp = d["entry"], d["sl"], d["tp"]
        risk = abs(entry - sl)
        reward = abs(tp - entry)
        rr = reward / risk if risk > 0 else Decimal("0")
        approved = risk > 0 and rr >= SERVER_MIN_RR
        return {
            "vote": int(approved),
            "rr": round(float(rr), 4),
            "minimum_rr": float(SERVER_MIN_RR),
            "note": "risk_approved" if approved else "reward_to_risk_below_server_minimum",
        }


class ExecAI:
    """Simulation decision aggregator. It never submits or transmits orders."""

    name = "decision_ai"

    def decide(self, votes: list[dict[str, Any]], proposal: dict[str, Any]) -> dict[str, Any]:
        decisions = [(v.get("decision") or {}) for v in votes]
        by_agent = {v.get("src"): (v.get("decision") or {}) for v in votes}
        required = ("trend_ai", "trap_ai", "risk_ai")
        missing = [name for name in required if name not in by_agent]
        failed = [name for name in required if name in by_agent and by_agent[name].get("vote") != 1]
        if missing or failed or len(votes) != 3:
            reasons = []
            if missing:
                reasons.append("missing votes: " + ", ".join(missing))
            if failed:
                reasons.append("vetoed by: " + ", ".join(failed))
            if len(votes) != 3:
                reasons.append("exactly three agent votes are required")
            return {"approved": False, "reason": "; ".join(reasons) or "required approval not achieved"}
        return {
            "approved": True,
            "status": "SIMULATION_APPROVED",
            "side": proposal["decision"]["side"],
            "approved_votes": 3,
            "execution": "NOT_EXECUTED",
        }


app = FastAPI(
    title="Educational Market Intelligence API",
    version="0.2.0",
    description="Simulation-only multi-agent proposal analysis. No broker connectivity or order execution.",
)


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "mode": "simulation_only", "order_execution": False}


@app.post("/run")
def run_team(payload: ProposalEnvelope) -> dict[str, Any]:
    proposal = validate_proposal(payload.proposal)
    normalized = {
        "src": proposal["src"],
        "decision": {
            "side": proposal["side"],
            "rsi": proposal["rsi"],
            "trap_wick": proposal["trap_wick"],
            "entry": proposal["entry"],
            "sl": proposal["sl"],
            "tp": proposal["tp"],
        },
    }

    voters = (TrendAI(), TrapAI(), RiskAI())
    votes = []
    for agent in voters:
        decision = agent.vote(normalized)
        votes.append(
            ual2_make(
                src=agent.name,
                dst="decision_ai",
                act="VOTE",
                obj="proposal_validation",
                conf=1.0,
                goal="evaluate_simulation_proposal",
                decision=decision,
                trace=["validate_input", "evaluate", "vote"],
            )
        )

    outcome = ExecAI().decide(votes=votes, proposal=normalized)
    if outcome["approved"]:
        result = ual2_make(
            src="decision_ai",
            dst=proposal["src"],
            act="INFORM",
            obj="simulation_assessment",
            conf=1.0,
            goal="report_simulation_assessment",
            decision=outcome,
            trace=["all_required_agents_approved", "simulation_only_result"],
        )
    else:
        result = ual2_make(
            src="decision_ai",
            dst=proposal["src"],
            act="ERROR",
            obj="proposal_rejected",
            conf=1.0,
            goal="explain_rejection",
            decision=outcome,
            trace=["required_agent_veto_or_missing_vote", "reject"],
        )
    return {"votes": votes, "result": result}
