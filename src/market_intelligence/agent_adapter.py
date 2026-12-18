"""Adapt calculated market features to simulation-only agent proposals."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from src.market_intelligence.feature_calculator import (
    FeatureSet,
    FeatureStatus,
)
from src.market_intelligence.market_data_service import (
    RetrievalStatus,
    elapsed_market_time,
    timeframe_duration,
)


class FeatureReadiness(str, Enum):
    READY = "ready"
    STALE = "stale"
    EMPTY = "empty"
    INSUFFICIENT_HISTORY = "insufficient_history"
    UNDEFINED = "undefined"


@dataclass(frozen=True)
class AgentFeatureInputs:
    """Feature-derived proposal inputs for the existing simulation voters.

    All proposals are ``None`` unless every required feature is available.
    """

    readiness: FeatureReadiness
    trend_proposal: dict[str, Any] | None
    trap_proposal: dict[str, Any] | None
    risk_proposal: dict[str, Any] | None


class FeatureAgentAdapter:
    """Map available features to existing voters without invoking them."""

    CRITICAL_ADVERSE_WICK_RATIO = Decimal("0.75")

    def __init__(self, *, minimum_adverse_wick_ratio: Decimal) -> None:
        if (
            not isinstance(minimum_adverse_wick_ratio, Decimal)
            or not minimum_adverse_wick_ratio.is_finite()
            or not Decimal(0) < minimum_adverse_wick_ratio <= Decimal(1)
        ):
            raise ValueError(
                "minimum_adverse_wick_ratio must be a finite Decimal "
                "greater than 0 and no greater than 1"
            )

        self._minimum_adverse_wick_ratio = minimum_adverse_wick_ratio

    def adapt(
        self,
        proposal: Mapping[str, Any],
        features: FeatureSet,
    ) -> AgentFeatureInputs:
        """Create isolated voter proposals when required features are ready.

        The trap boolean is derived from the adverse wick for the requested
        side. Any caller-supplied ``trap_wick`` or RSI value is ignored.
        """
        if not isinstance(proposal, Mapping):
            raise TypeError("proposal must be a mapping")
        if not isinstance(features, FeatureSet):
            raise TypeError("features must be a FeatureSet")

        decision = proposal.get("decision")
        if not isinstance(decision, Mapping):
            return self._unavailable(FeatureReadiness.UNDEFINED)

        side = decision.get("side")
        if side not in ("BUY", "SELL"):
            return self._unavailable(FeatureReadiness.UNDEFINED)

        readiness = self._get_readiness(features, side)
        if readiness is not FeatureReadiness.READY:
            return self._unavailable(readiness)

        rsi = features.rsi.value
        wick_ratio = (
            features.wick.upper_wick_ratio
            if side == "BUY"
            else features.wick.lower_wick_ratio
        )
        if not isinstance(rsi, Decimal) or not isinstance(wick_ratio, Decimal):
            return self._unavailable(FeatureReadiness.UNDEFINED)
        trap_wick = wick_ratio >= self._minimum_adverse_wick_ratio

        trend_proposal = {
            "decision": {
                "side": side,
                "rsi": rsi,
            }
        }
        trap_proposal = {
            "decision": {
                "side": side,
                "trap_wick": trap_wick,
                "critical_warning": (
                    wick_ratio >= self.CRITICAL_ADVERSE_WICK_RATIO
                ),
            }
        }
        risk_decision = {
            "side": side,
            **{
                field: decision[field]
                for field in ("entry", "sl", "tp")
                if field in decision
            },
        }
        risk_proposal = {
            "decision": risk_decision,
            "constraints": proposal.get("constraints", {}),
        }

        return AgentFeatureInputs(
            readiness=FeatureReadiness.READY,
            trend_proposal=trend_proposal,
            trap_proposal=trap_proposal,
            risk_proposal=risk_proposal,
        )

    def readiness(self, features: FeatureSet, *, side: str = "BUY") -> FeatureReadiness:
        """Expose the adapter's existing readiness gate for cycle producers."""
        if side not in ("BUY", "SELL"):
            return FeatureReadiness.UNDEFINED
        return self._get_readiness(features, side)

    @staticmethod
    def _get_readiness(
        features: FeatureSet,
        side: str,
    ) -> FeatureReadiness:
        if (
            features.quality is None
            or features.rsi is None
            or features.wick is None
        ):
            return FeatureReadiness.UNDEFINED

        retrieval_status = features.quality.retrieval_status
        if retrieval_status is RetrievalStatus.STALE:
            return FeatureReadiness.STALE
        if retrieval_status is RetrievalStatus.EMPTY:
            return FeatureReadiness.EMPTY
        if retrieval_status is not RetrievalStatus.SUCCESS:
            return FeatureReadiness.UNDEFINED

        if features.as_of is None:
            return FeatureReadiness.UNDEFINED
        interval = timeframe_duration(features.timeframe)
        candle_completed_at = features.as_of + interval
        if candle_completed_at > features.retrieved_at:
            return FeatureReadiness.STALE
        if elapsed_market_time(
            candle_completed_at, features.retrieved_at
        ) > interval + timedelta(minutes=5):
            return FeatureReadiness.STALE

        feature_statuses = (features.rsi.status, features.wick.status)
        if FeatureStatus.STALE in feature_statuses:
            return FeatureReadiness.STALE
        if FeatureStatus.INSUFFICIENT_HISTORY in feature_statuses:
            return FeatureReadiness.INSUFFICIENT_HISTORY
        if any(status is not FeatureStatus.AVAILABLE for status in feature_statuses):
            return FeatureReadiness.UNDEFINED

        rsi_value = features.rsi.value
        if (
            not isinstance(rsi_value, Decimal)
            or not rsi_value.is_finite()
            or not Decimal(0) <= rsi_value <= Decimal(100)
        ):
            return FeatureReadiness.UNDEFINED

        wick_ratio = (
            features.wick.upper_wick_ratio
            if side == "BUY"
            else features.wick.lower_wick_ratio
        )
        if (
            not isinstance(wick_ratio, Decimal)
            or not wick_ratio.is_finite()
            or not Decimal(0) <= wick_ratio <= Decimal(1)
        ):
            return FeatureReadiness.UNDEFINED

        return FeatureReadiness.READY

    @staticmethod
    def _unavailable(readiness: FeatureReadiness) -> AgentFeatureInputs:
        return AgentFeatureInputs(
            readiness=readiness,
            trend_proposal=None,
            trap_proposal=None,
            risk_proposal=None,
        )
