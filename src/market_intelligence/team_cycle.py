"""Trusted, provider-backed team decision-cycle production."""

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json

from src.market_intelligence.agent_adapter import (
    AgentFeatureInputs, FeatureAgentAdapter, FeatureReadiness,
)
from src.market_intelligence.feature_calculator import FeatureSet
from src.market_intelligence.feature_decision import FeatureDecisionCoordinator, FeatureDecisionResult
from src.market_intelligence.market_data_service import MarketDataResult, RetrievalStatus
from src.market_intelligence.paper_trading_engine import CycleExecutionResult, PaperTradingEngine
from src.market_intelligence.trading_contracts import (
    CollectiveAction, ProposedTrade, SpecialistFinding, TeamDecision, TradeSide,
    stable_cycle_id,
)

_AGENT_NAMES = ("trend_ai", "trap_ai", "risk_ai")


@dataclass(frozen=True)
class TeamCycleResult:
    decision: TeamDecision | None
    market_data: MarketDataResult
    assessments: tuple[dict[str, object], ...]
    coordination: FeatureDecisionResult | None
    execution: CycleExecutionResult | None
    managed_positions: tuple[object, ...] = ()


class TeamCycleProducer:
    """Derive one deterministic collective decision from one validated snapshot."""

    def __init__(self, *, adapter: FeatureAgentAdapter,
                 coordinator: FeatureDecisionCoordinator,
                 engine: PaperTradingEngine,
                 team_id: str = "collaborative-team") -> None:
        if not team_id.strip():
            raise ValueError("team_id is required")
        self.adapter = adapter
        self.coordinator = coordinator
        self.engine = engine
        self.team_id = team_id.strip()

    def run(self, *, symbol: str, timeframe: str,
            market_data: MarketDataResult, features: FeatureSet) -> TeamCycleResult:
        self._validate_snapshot(symbol, timeframe, market_data, features)
        if not market_data.candles:
            return TeamCycleResult(None, market_data, (), None, None)

        candle = market_data.candles[-1]
        market_context = self._market_context(market_data)
        managed_positions = ()
        if market_data.status is RetrievalStatus.SUCCESS:
            managed_positions = self.engine.process_completed_candles(
                market_data.candles, retrieved_at=market_data.retrieved_at
            )

        selected_side = (
            "SELL" if features.rsi.value is not None and features.rsi.value < Decimal("50")
            else "BUY"
        )
        readiness = self.adapter.readiness(features, side=selected_side)
        candidate = self._candidate(features, readiness)
        coordination = None
        if candidate is not None:
            inputs = self.adapter.adapt({
                "decision": {
                    "side": candidate.side.value, "entry": candidate.entry,
                    "sl": candidate.stop_loss, "tp": candidate.take_profit,
                }, "constraints": {},
            }, features)
            coordination = self.coordinator.decide(inputs)
        else:
            not_ready = (readiness if readiness is not FeatureReadiness.READY
                         else FeatureReadiness.UNDEFINED)
            coordination = self.coordinator.decide(AgentFeatureInputs(
                readiness=not_ready, trend_proposal=None,
                trap_proposal=None, risk_proposal=None,
            ))

        approved = bool(candidate is not None and coordination.approved)
        findings, assessments = self._findings_and_assessments(
            coordination, features, candidate, readiness
        )
        rationale = (
            "The server-derived proposal passed feature readiness and all required agent gates."
            if approved else
            (coordination.reason if candidate is not None else
             (f"feature_readiness:{readiness.value}"
              if readiness is not FeatureReadiness.READY
              else "directional_evidence_unavailable"))
        )
        challenge = (
            "TrapAI reported no critical warning and RiskAI approved the server-derived proposal."
            if approved else
            "The coordinator recorded a no-trade outcome; no agent or caller can override RiskAI."
        )
        decision = TeamDecision(
            cycle_id=stable_cycle_id(
                team_id=self.team_id, symbol=symbol, timeframe=timeframe,
                candle_timestamp=candle.timestamp,
            ),
            team_id=self.team_id, symbol=symbol, timeframe=timeframe,
            candle_timestamp=candle.timestamp,
            action=CollectiveAction.PROPOSE if approved else CollectiveAction.NO_TRADE,
            findings=findings, proposal=candidate if approved else None,
            rationale=rationale, challenge_summary=challenge,
            market_source=market_data.source,
            market_snapshot_sha256=str(market_context["snapshot_sha256"]),
            market_close=(features.latest_close if features.latest_close and features.latest_close > 0 else None),
            market_candle_range=(features.wick.candle_range
                                 if features.wick and features.wick.candle_range
                                 and features.wick.candle_range > 0 else None),
            atr_14=(features.atr_14 if features.atr_14 and features.atr_14 > 0 else None),
        )
        execution = self.engine.process_decision(
            decision, market_context=market_context
        )
        return TeamCycleResult(
            decision, market_data, assessments, coordination, execution,
            tuple(managed_positions),
        )

    @staticmethod
    def _candidate(features: FeatureSet,
                   readiness: FeatureReadiness) -> ProposedTrade | None:
        if readiness is not FeatureReadiness.READY:
            return None
        close, atr, rsi = features.latest_close, features.atr_14, features.rsi.value
        if close is None or atr is None or atr <= 0 or rsi is None or rsi == Decimal("50"):
            return None
        side = TradeSide.BUY if rsi > Decimal("50") else TradeSide.SELL
        stop_distance, target_distance = atr, atr * Decimal("1.5")
        if side is TradeSide.BUY:
            stop, target = close - stop_distance, close + target_distance
        else:
            stop, target = close + stop_distance, close - target_distance
        if min(close, stop, target) <= 0:
            return None
        return ProposedTrade(
            side=side, entry=close, stop_loss=stop, take_profit=target,
            # Engine sizing ignores this contract placeholder and uses account risk.
            units=Decimal(1),
        )

    @staticmethod
    def _findings_and_assessments(coordination, features, proposal, readiness):
        outcomes = {item.source: item.result for item in coordination.voter_results}
        if proposal is None or not outcomes:
            evidence = (f"not_evaluated:{coordination.reason}; readiness={readiness.value}",)
            findings = tuple(SpecialistFinding(
                agent=name, direction=0, confidence=Decimal(0), evidence=evidence
            ) for name in _AGENT_NAMES)
            assessments = tuple({
                "agent": name, "status": "not_evaluated", "vote": None,
                "confidence": "0", "evidence": list(evidence),
                "critical_warning": False,
                "assessment": {"reason": coordination.reason},
            } for name in _AGENT_NAMES)
            return findings, assessments

        rsi = features.rsi.value or Decimal(50)
        wick = (features.wick.upper_wick_ratio if proposal.side is TradeSide.BUY
                else features.wick.lower_wick_ratio) or Decimal(0)
        side_direction = 1 if proposal.side is TradeSide.BUY else -1
        findings, assessments = [], []
        for name in _AGENT_NAMES:
            outcome = outcomes.get(name)
            if not isinstance(outcome, dict):
                outcome = {"vote": None, "_error_code": "agent_failure"}
            vote = outcome.get("vote")
            valid_vote = vote if type(vote) is int and vote in (0, 1) else None
            if name == "trend_ai":
                confidence = min(Decimal(1), abs(rsi - Decimal(50)) / Decimal(50))
            elif name == "trap_ai":
                confidence = min(Decimal(1), wick)
            else:
                rr = abs(proposal.take_profit - proposal.entry) / abs(
                    proposal.entry - proposal.stop_loss
                )
                confidence = min(Decimal(1), rr / Decimal(3))
            direction = (side_direction if valid_vote == 1 else
                         -side_direction if valid_vote == 0 else 0)
            critical = bool(
                (name == "trap_ai" and (
                    outcome.get("critical_warning") is True
                    or wick >= FeatureAgentAdapter.CRITICAL_ADVERSE_WICK_RATIO
                ))
                or (name == "risk_ai" and valid_vote == 0)
            )
            parts = [f"vote={valid_vote}" if valid_vote is not None else
                     str(outcome.get("_error_code", "vote_unavailable"))]
            for key in ("note", "rr"):
                if key in outcome:
                    parts.append(f"{key}={outcome[key]}")
            if critical:
                parts.append("critical_warning=true")
            confidence_method = {
                "trend_ai": "abs(rsi-50)/50",
                "trap_ai": "selected_adverse_wick_ratio",
                "risk_ai": "min(reward_risk/3,1)",
            }[name]
            parts.append(f"confidence_method={confidence_method}")
            if name == "risk_ai":
                parts.append("risk_ai_max_size_ignored:unit_semantics_undefined")
            evidence = tuple(parts)
            findings.append(SpecialistFinding(
                agent=name, direction=direction, confidence=confidence,
                evidence=evidence, critical_warning=critical,
            ))
            assessments.append({
                "agent": name,
                "status": "evaluated" if valid_vote is not None else "failed",
                "vote": valid_vote, "confidence": str(confidence),
                "confidence_method": confidence_method,
                "evidence": list(evidence), "critical_warning": critical,
                "assessment": {key: value for key, value in outcome.items()
                               if not key.startswith("_") and key != "max_size"},
            })
        return tuple(findings), tuple(assessments)

    @staticmethod
    def _validate_snapshot(symbol, timeframe, market_data, features):
        if not isinstance(market_data, MarketDataResult) or not isinstance(features, FeatureSet):
            raise TypeError("validated market data and features are required")
        requested_timeframe = getattr(timeframe, "value", timeframe)
        if features.symbol != symbol or features.timeframe.value != requested_timeframe:
            raise ValueError("features do not match the requested instrument and timeframe")
        if (features.quality.source != market_data.source or
                features.quality.retrieval_status is not market_data.status):
            raise ValueError("feature provenance does not match market-data retrieval")
        if features.quality.candle_count != len(market_data.candles):
            raise ValueError("feature candle count does not match market data")
        if market_data.candles and features.as_of != market_data.candles[-1].timestamp:
            raise ValueError("features are not calculated from the latest retrieved candle")

    @staticmethod
    def _market_context(market_data):
        candles = [{
            "timestamp": candle.timestamp.isoformat(),
            "open": str(candle.open), "high": str(candle.high),
            "low": str(candle.low), "close": str(candle.close),
            "volume": str(candle.volume) if candle.volume is not None else None,
            "source": candle.source, "data_status": candle.data_status.value,
        } for candle in market_data.candles]
        encoded = json.dumps(candles, sort_keys=True, separators=(",", ":")).encode()
        return {
            "source": market_data.source,
            "retrieval_status": market_data.status.value,
            "retrieved_at": market_data.retrieved_at.isoformat(),
            "candle_timestamp": candles[-1]["timestamp"] if candles else None,
            "candle_count": len(candles),
            "snapshot_sha256": hashlib.sha256(encoded).hexdigest(),
        }
