"""Simulation-only proposal voters and decision logic."""

import math
from decimal import (
    Context,
    Decimal,
    DecimalException,
    InvalidOperation,
    ROUND_HALF_EVEN,
    localcontext,
)
from fractions import Fraction
from typing import Any, Dict, List

SERVER_MIN_RISK_REWARD = Decimal("1.5")


def finite_number(value):
    """Accept finite numbers but reject booleans and invalid values."""
    if isinstance(value, bool):
        return None

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None

    return number if math.isfinite(number) else None


def finite_decimal(value):
    """Convert supported numeric input to a finite Decimal without float math."""
    if isinstance(value, bool):
        return None

    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None

    return number if number.is_finite() else None


def validated_risk_inputs(
    proposal: object,
) -> tuple[str, Decimal, Decimal, Decimal, Decimal] | None:
    """Return normalized, directionally valid risk inputs or None."""
    if not isinstance(proposal, dict):
        return None

    decision = proposal.get("decision", {})
    constraints = proposal.get("constraints", {})
    if not isinstance(decision, dict) or not isinstance(constraints, dict):
        return None

    side = decision.get("side", "BUY")
    if not all(field in decision for field in ("entry", "sl", "tp")):
        return None

    entry = finite_decimal(decision["entry"])
    stop = finite_decimal(decision["sl"])
    target = finite_decimal(decision["tp"])
    caller_minimum = finite_decimal(constraints.get("min_rr", 1.5))
    if (
        side not in ("BUY", "SELL")
        or entry is None
        or stop is None
        or target is None
        or caller_minimum is None
        or caller_minimum <= 0
    ):
        return None

    direction_is_valid = (
        stop < entry < target
        if side == "BUY"
        else target < entry < stop
    )
    if not direction_is_valid:
        return None

    return side, entry, stop, target, SERVER_MIN_RISK_REWARD


class TrendAI:
    name = "trend_ai"

    def vote(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        decision = proposal.get("decision", {})

        if not isinstance(decision, dict):
            return {"vote": 0, "note": "invalid_decision"}

        rsi = finite_number(decision.get("rsi", 50))
        side = decision.get("side", "BUY")

        if rsi is None or not 0 <= rsi <= 100:
            return {"vote": 0, "note": "invalid_rsi"}

        if side not in ("BUY", "SELL"):
            return {"vote": 0, "note": "invalid_side"}

        agree = (
            (side == "BUY" and rsi >= 50)
            or (side == "SELL" and rsi <= 50)
        )

        return {
            "vote": int(agree),
            "note": f"side={side}, rsi={rsi}"
        }


class TrapAI:
    name = "trap_ai"

    def vote(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        decision = proposal.get("decision", {})

        if not isinstance(decision, dict):
            return {"vote": 0, "note": "invalid_decision"}

        trap = decision.get("trap_wick", False)

        if not isinstance(trap, bool):
            return {"vote": 0, "note": "invalid_trap_wick"}

        return {
            "vote": int(not trap),
            "note": "trap_wick" if trap else "no_trap"
        }


class RiskAI:
    name = "risk_ai"

    def vote(self, proposal: Dict[str, Any]) -> Dict[str, Any]:
        risk_inputs = validated_risk_inputs(proposal)
        if risk_inputs is None:
            return {"vote": 0, "rr": 0.0, "max_size": 0.0}
        side, entry, sl, tp, min_rr = risk_inputs

        try:
            with localcontext(
                Context(prec=28, rounding=ROUND_HALF_EVEN)
            ):
                risk = abs(entry - sl)
                reward = abs(tp - entry)
                rr = reward / risk
                if not rr.is_finite():
                    return {"vote": 0, "rr": 0.0, "max_size": 0.0}
                display_rr = float(round(rr, 2))
                if not math.isfinite(display_rr):
                    return {"vote": 0, "rr": 0.0, "max_size": 0.0}

            exact_entry = Fraction(entry)
            exact_stop = Fraction(sl)
            exact_target = Fraction(tp)
            exact_min_rr = Fraction(min_rr)
            exact_risk = abs(exact_entry - exact_stop)
            exact_reward = abs(exact_target - exact_entry)
            approved = exact_reward >= exact_min_rr * exact_risk
            max_size = 0.02 if exact_risk <= Fraction(10) else 0.01
        except DecimalException:
            return {"vote": 0, "rr": 0.0, "max_size": 0.0}

        return {
            "vote": int(approved),
            "rr": display_rr,
            "max_size": max_size
        }


class DecisionAI:
    """Approves or rejects simulations by counting agent votes."""

    name = "decision_ai"

    def decide(
        self,
        votes: List[Dict[str, Any]],
        proposal: Dict[str, Any]
    ) -> Dict[str, Any]:
        yes = 0
        sizes = []

        for message in votes:
            if not isinstance(message, dict):
                continue

            decision = message.get("decision")

            if not isinstance(decision, dict):
                continue

            vote = decision.get("vote")

            if type(vote) is not int or vote not in (0, 1):
                continue

            if vote == 1:
                yes += 1

                size = finite_number(decision.get("max_size", 0.02))

                if size is not None and size > 0:
                    sizes.append(size)

        if yes >= 2:
            size = min(sizes) if sizes else 0.01

            final = dict(proposal.get("decision") or {})
            final["size"] = size
            final["approved_votes"] = yes
            final["simulation_only"] = True

            return {
                "approved": True,
                "final": final
            }

        return {
            "approved": False,
            "reason": f"{yes}/3 votes approved"
        }
