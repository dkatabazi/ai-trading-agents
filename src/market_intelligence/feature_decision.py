"""Strict, simulation-only decision coordination for feature-backed votes."""

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from src.market_intelligence.agent_adapter import (
    AgentFeatureInputs,
    FeatureReadiness,
)
from src.market_intelligence.agents import (
    RiskAI,
    TrapAI,
    TrendAI,
    validated_risk_inputs,
)


class ProposalVoter(Protocol):
    name: str

    def vote(self, proposal: dict[str, Any]) -> Any:
        """Return a voter result containing a binary vote."""
        ...


@dataclass(frozen=True)
class VoterResult:
    source: str
    result: Any


@dataclass(frozen=True)
class FeatureDecisionResult:
    approved: bool
    reason: str
    voter_results: tuple[VoterResult, ...]


class FeatureDecisionCoordinator:
    """Run feature-backed voters and apply a strict approval gate.

    This coordinator is separate from ``DecisionAI`` so legacy vote-counting
    behavior remains unchanged.
    """

    REQUIRED_SOURCES = frozenset({"trend_ai", "trap_ai", "risk_ai"})

    def __init__(
        self,
        *,
        trend_ai: ProposalVoter | None = None,
        trap_ai: ProposalVoter | None = None,
        risk_ai: ProposalVoter | None = None,
    ) -> None:
        self._voters = (
            trend_ai if trend_ai is not None else TrendAI(),
            trap_ai if trap_ai is not None else TrapAI(),
            risk_ai if risk_ai is not None else RiskAI(),
        )

    def decide(self, inputs: AgentFeatureInputs) -> FeatureDecisionResult:
        """Reject unavailable inputs or evaluate all three voters exactly once."""
        if not isinstance(inputs, AgentFeatureInputs):
            raise TypeError("inputs must be AgentFeatureInputs")

        if inputs.readiness is not FeatureReadiness.READY:
            return self._reject(
                f"features_not_ready:{inputs.readiness.value}",
            )

        proposals = (
            inputs.trend_proposal,
            inputs.trap_proposal,
            inputs.risk_proposal,
        )
        if not self._proposals_are_complete(proposals):
            return self._reject("missing_or_malformed_proposal")

        voter_results = tuple(
            VoterResult(
                source=voter.name,
                result=voter.vote(proposal),
            )
            for voter, proposal in zip(self._voters, proposals)
        )

        sources = tuple(result.source for result in voter_results)
        if len(set(sources)) != len(sources):
            return self._reject("duplicate_voter_sources", voter_results)
        if set(sources) != self.REQUIRED_SOURCES:
            return self._reject("missing_or_unexpected_voter_sources", voter_results)

        votes: dict[str, int] = {}
        for voter_result in voter_results:
            result = voter_result.result
            if not isinstance(result, Mapping):
                return self._reject("unavailable_vote", voter_results)
            if "vote" not in result:
                return self._reject("missing_vote", voter_results)

            vote = result["vote"]
            if vote is None:
                return self._reject("unavailable_vote", voter_results)
            if type(vote) is not int or vote not in (0, 1):
                return self._reject("malformed_vote", voter_results)

            votes[voter_result.source] = vote

        if votes["risk_ai"] != 1:
            return self._reject("risk_ai_rejected", voter_results)

        yes_votes = sum(votes.values())
        if yes_votes < 2:
            return self._reject(
                f"insufficient_yes_votes:{yes_votes}/3",
                voter_results,
            )

        return FeatureDecisionResult(
            approved=True,
            reason=f"approved:{yes_votes}/3_votes;risk_ai_approved",
            voter_results=voter_results,
        )

    @staticmethod
    def _proposals_are_complete(
        proposals: tuple[
            dict[str, Any] | None,
            dict[str, Any] | None,
            dict[str, Any] | None,
        ],
    ) -> bool:
        trend_proposal, trap_proposal, risk_proposal = proposals
        if not isinstance(trend_proposal, dict):
            return False

        if not isinstance(trap_proposal, dict):
            return False
        if not isinstance(risk_proposal, dict):
            return False

        trend_decision = trend_proposal.get("decision")
        trap_decision = trap_proposal.get("decision")
        risk_decision = risk_proposal.get("decision")
        if not isinstance(trend_decision, dict):
            return False
        if not isinstance(trap_decision, dict):
            return False
        if not isinstance(risk_decision, dict):
            return False

        rsi = trend_decision.get("rsi")

        return (
            trend_decision.get("side") in ("BUY", "SELL")
            and isinstance(rsi, Decimal)
            and rsi.is_finite()
            and Decimal(0) <= rsi <= Decimal(100)
            and trap_decision.get("side") == trend_decision.get("side")
            and type(trap_decision.get("trap_wick")) is bool
            and risk_decision.get("side") == trend_decision.get("side")
            and validated_risk_inputs(risk_proposal) is not None
            and all(field in risk_decision for field in ("entry", "sl", "tp"))
        )

    @staticmethod
    def _reject(
        reason: str,
        voter_results: tuple[VoterResult, ...] = (),
    ) -> FeatureDecisionResult:
        return FeatureDecisionResult(
            approved=False,
            reason=reason,
            voter_results=voter_results,
        )
