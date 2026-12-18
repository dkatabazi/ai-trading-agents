"""Deterministic, Decimal-only simulated position lifecycle."""

from dataclasses import dataclass
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
import json
import sqlite3
from threading import RLock
from typing import Iterable, Mapping
from uuid import UUID, uuid5

from src.market_intelligence.agents import RiskAI, SERVER_MIN_RISK_REWARD
from src.market_intelligence.instruments import get_instrument_by_symbol
from src.market_intelligence.market_data_service import timeframe_duration
from src.market_intelligence.paper_account import (
    CycleStatus,
    LedgerKind,
    PaperAccountError,
    PaperAccountStore,
    PaperPosition,
    TradingCycle,
    _timestamp,
)
from src.market_intelligence.providers import MarketCandle, Timeframe
from src.market_intelligence.trading_contracts import (
    CollectiveAction,
    ProposedTrade,
    TeamDecision,
    TradeSide,
)


_POSITION_NAMESPACE = UUID("574774b9-7b8c-4b8b-8d34-2b222af24772")


@dataclass(frozen=True)
class PaperTradingConfig:
    """Explicit, conservative paper-account assumptions (all configurable)."""

    risk_fraction: Decimal = Decimal("0.005")
    max_drawdown_fraction: Decimal = Decimal("0.10")
    max_leverage: Decimal = Decimal("5")
    spread_bps: Decimal = Decimal("2")
    commission_bps: Decimal = Decimal("0.5")
    slippage_bps: Decimal = Decimal("1")
    minimum_units: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        for field in (
            "risk_fraction", "max_drawdown_fraction", "max_leverage",
            "spread_bps", "commission_bps", "slippage_bps", "minimum_units",
        ):
            value = getattr(self, field)
            if not isinstance(value, Decimal) or not value.is_finite():
                raise ValueError(f"{field} must be a finite Decimal")
        if not Decimal(0) < self.risk_fraction <= Decimal("0.02"):
            raise ValueError("risk_fraction must be in (0, 0.02]")
        if not Decimal(0) < self.max_drawdown_fraction <= Decimal("0.20"):
            raise ValueError("max_drawdown_fraction must be in (0, 0.20]")
        if self.max_leverage < 1 or self.max_leverage > 10:
            raise ValueError("max_leverage must be between 1 and 10")
        if min(self.spread_bps, self.commission_bps, self.slippage_bps) < 0:
            raise ValueError("transaction-cost assumptions must not be negative")
        if self.minimum_units <= 0:
            raise ValueError("minimum_units must be positive")


@dataclass(frozen=True)
class CycleExecutionResult:
    cycle: TradingCycle
    risk_assessment: Mapping[str, object] | None
    position: PaperPosition | None


class PaperTradingEngine:
    """Open and manage at most one position in the team's shared account."""

    def __init__(
        self,
        store: PaperAccountStore,
        *,
        config: PaperTradingConfig | None = None,
        risk_ai: RiskAI | None = None,
    ) -> None:
        self.store = store
        self.config = config or PaperTradingConfig()
        self._risk_ai = risk_ai or RiskAI()
        self._cycle_lock = RLock()

    def process_decision(
        self, decision: TeamDecision, *,
        market_context: Mapping[str, object] | None = None,
    ) -> CycleExecutionResult:
        # One application instance serializes identical decision-cycle attempts;
        # SQLite uniqueness/transactions remain the cross-instance authority.
        with self._cycle_lock:
            return self._process_decision(decision, market_context=market_context)

    def _process_decision(
        self, decision: TeamDecision, *,
        market_context: Mapping[str, object] | None = None,
    ) -> CycleExecutionResult:
        """Persist one decision and, after RiskAI, open at most one position."""
        if not isinstance(decision, TeamDecision):
            raise TypeError("decision must be TeamDecision")
        cycle = self.store.create_cycle(
            team_id=decision.team_id,
            symbol=decision.symbol,
            timeframe=decision.timeframe,
            candle_timestamp=decision.candle_timestamp,
        )
        if cycle.cycle_id != decision.cycle_id:
            raise PaperAccountError("decision cycle ID does not match its natural key")

        if cycle.status is CycleStatus.POSITION_OPENED:
            return CycleExecutionResult(
                self.store.get_cycle(cycle.cycle_id),
                cycle.risk_assessment,
                self.get_position_for_cycle(cycle.cycle_id),
            )
        if cycle.status in {
            CycleStatus.POSITION_CLOSED, CycleStatus.NO_TRADE,
            CycleStatus.RISK_REJECTED, CycleStatus.FAILED,
        }:
            if cycle.decision != decision.model_dump(mode="json"):
                raise PaperAccountError("retry conflicts with the persisted cycle decision")
            return CycleExecutionResult(cycle, cycle.risk_assessment, None)
        persisted_decision = decision.model_dump(mode="json")
        if cycle.status is CycleStatus.PENDING:
            cycle = self.store.transition_cycle(
                cycle.cycle_id, CycleStatus.ANALYZING, event_type="analysis_started"
            )
        if cycle.status is CycleStatus.ANALYZING:
            cycle = self.store.transition_cycle(
                cycle.cycle_id,
                CycleStatus.DECIDED,
                event_type="collective_decision_saved",
                decision=persisted_decision,
            )
        elif cycle.decision != persisted_decision:
            raise PaperAccountError("retry conflicts with the persisted cycle decision")

        if decision.action is CollectiveAction.NO_TRADE:
            no_trade_risk = {
                "approved": False,
                "authority": "team_coordinator",
                "reason": decision.rationale,
                "market_data": dict(market_context or {}),
            }
            cycle = self.store.transition_cycle(
                cycle.cycle_id, CycleStatus.NO_TRADE,
                event_type="no_trade_recorded", risk_assessment=no_trade_risk,
            )
            return CycleExecutionResult(cycle, no_trade_risk, None)

        if (
            decision.market_close is None
            or decision.market_candle_range is None
            or decision.atr_14 is None
            or decision.proposal.entry != decision.market_close
            or abs(decision.proposal.entry - decision.market_close) > decision.market_candle_range
            or abs(decision.proposal.entry - decision.proposal.stop_loss) > Decimal(2) * decision.atr_14
        ):
            risk = {
                "approved": False, "authority": "server_risk_policy",
                "reason": "market_price_risk_validation_failed",
                "minimum_reward_risk": str(SERVER_MIN_RISK_REWARD),
                "market_data": dict(market_context or {}),
            }
            cycle = self.store.transition_cycle(
                cycle.cycle_id, CycleStatus.RISK_REJECTED,
                event_type="market_price_risk_rejected",
                risk_assessment=risk,
            )
            return CycleExecutionResult(cycle, risk, None)

        risk = self._assess_risk(decision.proposal)
        risk["market_data"] = dict(market_context or {})
        if not risk["approved"]:
            cycle = self.store.transition_cycle(
                cycle.cycle_id,
                CycleStatus.RISK_REJECTED,
                event_type="risk_ai_rejected",
                risk_assessment=risk,
            )
            return CycleExecutionResult(cycle, risk, None)

        cycle, position = self._open_position_atomically(decision, risk)
        return CycleExecutionResult(cycle, risk, position)

    def _assess_risk(self, proposal: ProposedTrade) -> dict[str, object]:
        risk_vote = self._risk_ai.vote({
            "decision": {
                "side": proposal.side.value,
                "entry": proposal.entry,
                "sl": proposal.stop_loss,
                "tp": proposal.take_profit,
            },
            "constraints": {},
        })
        rr = abs(proposal.take_profit - proposal.entry) / abs(
            proposal.entry - proposal.stop_loss
        )
        approved = risk_vote.get("vote") == 1 and rr >= SERVER_MIN_RISK_REWARD
        if not approved:
            return {
                "approved": False,
                "authority": "risk_ai",
                "reason": "risk_ai_rejected",
                "minimum_reward_risk": str(SERVER_MIN_RISK_REWARD),
                "reward_risk": str(rr),
            }
        return {
            "approved": True,
            "authority": "risk_ai",
            "reason": "risk_ai_approved",
            "minimum_reward_risk": str(SERVER_MIN_RISK_REWARD),
            "reward_risk": str(rr),
        }

    def _open_position_atomically(
        self, decision: TeamDecision, risk: Mapping[str, object]
    ) -> tuple[TradingCycle, PaperPosition]:
        proposal = decision.proposal
        position_id = str(uuid5(_POSITION_NAMESPACE, str(decision.cycle_id)))
        account_id = self.store.DEFAULT_ACCOUNT_ID
        now = _timestamp()
        opened_at = _timestamp(
            decision.candle_timestamp + timeframe_duration(Timeframe(decision.timeframe))
        )
        with self.store.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM paper_positions WHERE cycle_id=?",
                (str(decision.cycle_id),),
            ).fetchone()
            if existing is not None:
                cycle_row = connection.execute(
                    "SELECT * FROM team_cycles WHERE cycle_id=?",
                    (str(decision.cycle_id),),
                ).fetchone()
                return self.store._cycle(cycle_row), self.store._position(existing)
            account = connection.execute(
                "SELECT * FROM paper_accounts WHERE account_id=?", (account_id,)
            ).fetchone()
            if account is None:
                raise PaperAccountError("shared virtual account has not been created")
            if account["status"] != "active":
                return self._reject_risk_inside_transaction(
                    connection, decision.cycle_id, risk,
                    "virtual_account_not_active", now,
                )
            open_position = connection.execute(
                "SELECT 1 FROM paper_positions WHERE account_id=? AND status='open'",
                (account_id,),
            ).fetchone()
            if open_position is not None:
                return self._reject_risk_inside_transaction(
                    connection, decision.cycle_id, risk,
                    "shared_account_position_limit", now,
                )
            sizing = self._size_position(decision.symbol, proposal, account)
            if not sizing["approved"]:
                return self._reject_risk_inside_transaction(
                    connection, decision.cycle_id, sizing, str(sizing["reason"]), now
                )
            units = sizing["units"]
            fill_entry = sizing["entry_fill"]
            margin = sizing["reserved_margin"]
            commission = sizing["open_commission"]
            spread_cost = sizing["open_spread_cost"]
            slippage_cost = sizing["open_slippage_cost"]
            row = connection.execute(
                "SELECT * FROM team_cycles WHERE cycle_id=?",
                (str(decision.cycle_id),),
            ).fetchone()
            if row is None:
                raise PaperAccountError("decision cycle was not found")
            current_status = CycleStatus(row["status"])
            if current_status not in {CycleStatus.DECIDED, CycleStatus.RISK_APPROVED}:
                raise PaperAccountError("cycle is not risk-approved for simulated opening")
            if current_status is CycleStatus.DECIDED:
                self.store._update_cycle_in_transaction(
                    connection,
                    row,
                    CycleStatus.RISK_APPROVED,
                    event_type="risk_ai_approved",
                    decision=decision.model_dump(mode="json"),
                    risk=risk | {key: str(value) for key, value in sizing.items()
                                 if isinstance(value, Decimal)},
                    now=now,
                )
            connection.execute(
                """INSERT INTO paper_positions (
                    position_id,account_id,cycle_id,symbol,timeframe,side,status,
                    units,entry_price,stop_loss,take_profit,open_commission,
                    total_commission,spread_cost,slippage_cost,realized_pnl,
                    unrealized_pnl,max_adverse_excursion,max_favourable_excursion,
                    opened_at,closed_at,close_price,close_reason,last_candle_timestamp
                ) VALUES (?,?,?,?,?,?,'open',?,?,?,?,?,?,?,?,'0','0','0','0',?,NULL,NULL,NULL,?)""",
                (
                    position_id, account_id, str(decision.cycle_id), decision.symbol,
                    decision.timeframe, proposal.side.value, str(units),
                    str(fill_entry), str(proposal.stop_loss), str(proposal.take_profit),
                    str(commission), str(commission), str(spread_cost),
                    str(slippage_cost), opened_at, _timestamp(decision.candle_timestamp),
                ),
            )
            self.store._post_entry_in_transaction(
                connection,
                account_id=account_id,
                entry_id=f"{position_id}:reserve",
                idempotency_key=f"{position_id}:reserve",
                kind=LedgerKind.RESERVED,
                amount=margin,
                reference=position_id,
                metadata={"cycle_id": str(decision.cycle_id)},
                created_at=now,
            )
            if commission:
                self.store._post_entry_in_transaction(
                    connection,
                    account_id=account_id,
                    entry_id=f"{position_id}:open-commission",
                    idempotency_key=f"{position_id}:open-commission",
                    kind=LedgerKind.COMMISSION,
                    amount=-commission,
                    reference=position_id,
                    metadata={"phase": "open"},
                    created_at=now,
                )
            row = connection.execute(
                "SELECT * FROM paper_positions WHERE position_id=?", (position_id,)
            ).fetchone()
            self.store._update_cycle_in_transaction(
                connection,
                connection.execute(
                    "SELECT * FROM team_cycles WHERE cycle_id=?",
                    (str(decision.cycle_id),),
                ).fetchone(),
                CycleStatus.POSITION_OPENED,
                event_type="paper_position_opened",
                decision=decision.model_dump(mode="json"),
                risk=risk | {key: str(value) for key, value in sizing.items()
                             if isinstance(value, Decimal)},
                now=now,
            )
            cycle_row = connection.execute(
                "SELECT * FROM team_cycles WHERE cycle_id=?",
                (str(decision.cycle_id),),
            ).fetchone()
            return self.store._cycle(cycle_row), self.store._position(row)

    def _size_position(
        self, symbol: str, proposal: ProposedTrade, account: sqlite3.Row
    ) -> dict[str, object]:
        try:
            instrument = get_instrument_by_symbol(symbol)
        except KeyError:
            return {"approved": False, "reason": "unsupported_instrument"}
        # The shared account is USD denominated. Avoid pretending to convert
        # quote-currency P&L when no audited FX conversion is available.
        if instrument.quote_currency != "USD":
            return {"approved": False, "reason": "unsupported_quote_currency"}
        reference = proposal.entry
        half_spread = reference * self.config.spread_bps / Decimal("20000")
        slippage = reference * self.config.slippage_bps / Decimal("10000")
        sign = Decimal(1) if proposal.side is TradeSide.BUY else Decimal(-1)
        entry_fill = reference + sign * (half_spread + slippage)
        distance = abs(proposal.entry - proposal.stop_loss)
        round_trip_cost_per_unit = (
            distance + self.config.spread_bps * reference / Decimal("10000")
            + self.config.slippage_bps * reference / Decimal("5000")
            + self.config.commission_bps * reference / Decimal("5000")
        )
        equity = Decimal(account["equity"])
        risk_budget = equity * self.config.risk_fraction
        available = Decimal(account["available_balance"])
        units_by_risk = risk_budget / round_trip_cost_per_unit
        per_unit_capital = (
            entry_fill / self.config.max_leverage
            + entry_fill * self.config.commission_bps / Decimal("10000")
        )
        units_by_margin = available / per_unit_capital
        units = min(units_by_risk, units_by_margin).quantize(
            self.config.minimum_units, rounding=ROUND_DOWN
        )
        if units < self.config.minimum_units:
            return {"approved": False, "reason": "insufficient_balance_or_minimum_size"}
        notional = units * entry_fill
        margin = notional / self.config.max_leverage
        commission = notional * self.config.commission_bps / Decimal("10000")
        spread_cost = units * half_spread
        slippage_cost = units * slippage
        if margin + commission > available:
            return {"approved": False, "reason": "insufficient_balance"}
        return {
            "approved": True, "reason": "risk_limits_satisfied", "units": units,
            "entry_fill": entry_fill, "reserved_margin": margin,
            "open_commission": commission, "open_spread_cost": spread_cost,
            "open_slippage_cost": slippage_cost,
            "risk_budget": risk_budget, "estimated_risk_per_unit": round_trip_cost_per_unit,
        }

    def _reject_risk_inside_transaction(
        self,
        connection: sqlite3.Connection,
        cycle_id: UUID,
        risk: Mapping[str, object],
        reason: str,
        now: str,
    ) -> tuple[TradingCycle, PaperPosition | None]:
        row = connection.execute(
            "SELECT * FROM team_cycles WHERE cycle_id=?", (str(cycle_id),)
        ).fetchone()
        if row is None:
            raise PaperAccountError("decision cycle was not found")
        risk_details = dict(risk)
        risk_details.update({"approved": False, "reason": reason})
        self.store._update_cycle_in_transaction(
            connection, row, CycleStatus.RISK_REJECTED,
            event_type="paper_risk_rejected",
            decision=json.loads(row["decision_json"] or "{}"),
            risk=risk_details, now=now,
        )
        cycle_row = connection.execute(
            "SELECT * FROM team_cycles WHERE cycle_id=?", (str(cycle_id),)
        ).fetchone()
        return self.store._cycle(cycle_row), None

    def get_position_for_cycle(self, cycle_id: str | UUID) -> PaperPosition | None:
        with closing(self.store._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM paper_positions WHERE cycle_id=?", (str(cycle_id),)
            ).fetchone()
        return self.store._position(row) if row is not None else None

    def process_completed_candles(
        self, candles: Iterable[MarketCandle], *, retrieved_at: datetime
    ) -> tuple[PaperPosition, ...]:
        """Manage open positions using completed candles only; stop wins ambiguity."""
        if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
            raise ValueError("retrieved_at must be timezone-aware")
        candidates = tuple(candles)
        if any(not isinstance(candle, MarketCandle) for candle in candidates):
            raise ValueError("candles must contain MarketCandle records")
        ordered = sorted(candidates, key=lambda item: item.timestamp)
        changed: list[PaperPosition] = []
        for candle in ordered:
            if candle.timestamp + timeframe_duration(candle.timeframe) > retrieved_at:
                continue
            with self.store.transaction() as connection:
                rows = connection.execute(
                    "SELECT * FROM paper_positions WHERE account_id=? AND status='open'",
                    (self.store.DEFAULT_ACCOUNT_ID,),
                ).fetchall()
                for row in rows:
                    if row["symbol"] != candle.symbol or row["timeframe"] != candle.timeframe.value:
                        continue
                    if candle.timestamp <= datetime.fromisoformat(row["last_candle_timestamp"]):
                        continue
                    position = self.store._position(row)
                    buy = position.side == TradeSide.BUY.value
                    favorable = (
                        (candle.high - position.entry_price) * position.units
                        if buy else (position.entry_price - candle.low) * position.units
                    )
                    adverse = (
                        (position.entry_price - candle.low) * position.units
                        if buy else (candle.high - position.entry_price) * position.units
                    )
                    favorable = max(Decimal(0), favorable)
                    adverse = max(Decimal(0), adverse)
                    connection.execute(
                        "UPDATE paper_positions SET max_adverse_excursion=?,"
                        "max_favourable_excursion=? WHERE position_id=?",
                        (str(max(position.max_adverse_excursion, adverse)),
                         str(max(position.max_favourable_excursion, favorable)),
                         position.position_id),
                    )
                    stop_hit = candle.low <= position.stop_loss if buy else candle.high >= position.stop_loss
                    target_hit = candle.high >= position.take_profit if buy else candle.low <= position.take_profit
                    reason = "stop_loss" if stop_hit else "take_profit" if target_hit else None
                    if reason:
                        # If both boundaries fall inside an OHLC candle, use the
                        # adverse stop. A gap through a stop fills at candle open.
                        raw = position.stop_loss if reason == "stop_loss" else position.take_profit
                        if reason == "stop_loss":
                            raw = min(raw, candle.open) if buy else max(raw, candle.open)
                        direction = Decimal(-1) if buy else Decimal(1)
                        close_price = raw + direction * (
                            raw * self.config.spread_bps / Decimal("20000")
                            + raw * self.config.slippage_bps / Decimal("10000")
                        )
                        self._close_inside_transaction(
                            connection, row, position, close_price, reason,
                            candle.timestamp,
                        )
                        changed.append(self.store._position(connection.execute(
                            "SELECT * FROM paper_positions WHERE position_id=?",
                            (position.position_id,),
                        ).fetchone()))
                    else:
                        close_price = candle.close + (Decimal(-1) if buy else Decimal(1)) * (
                            candle.close * self.config.spread_bps / Decimal("20000")
                            + candle.close * self.config.slippage_bps / Decimal("10000")
                        )
                        pnl = (close_price - position.entry_price) * position.units
                        if not buy:
                            pnl = -pnl
                        account = connection.execute(
                            "SELECT * FROM paper_accounts WHERE account_id=?",
                            (position.account_id,),
                        ).fetchone()
                        projected_equity = Decimal(account["cash_balance"]) + pnl
                        peak = max(Decimal(account["peak_equity"]), projected_equity)
                        if peak > 0 and (peak - projected_equity) / peak >= self.config.max_drawdown_fraction:
                            self._close_inside_transaction(
                                connection, row, position, close_price,
                                "max_drawdown_liquidation", candle.timestamp,
                            )
                            changed.append(self.store._position(connection.execute(
                                "SELECT * FROM paper_positions WHERE position_id=?",
                                (position.position_id,),
                            ).fetchone()))
                            continue
                        connection.execute(
                            "UPDATE paper_positions SET unrealized_pnl=?,last_candle_timestamp=? WHERE position_id=?",
                            (str(pnl), _timestamp(candle.timestamp), position.position_id),
                        )
                        connection.execute(
                            "INSERT INTO paper_position_candle_events VALUES (?,?,?,?,?,?)",
                            (f"{position.position_id}:{_timestamp(candle.timestamp)}",
                             position.position_id, _timestamp(candle.timestamp), "marked",
                             json.dumps({"close": str(candle.close), "unrealized_pnl": str(pnl)}),
                             _timestamp(retrieved_at)),
                        )
                        total = sum((Decimal(item["unrealized_pnl"]) for item in connection.execute(
                            "SELECT unrealized_pnl FROM paper_positions WHERE account_id=? AND status='open'",
                            (position.account_id,),
                        )), Decimal(0))
                        self.store._mark_account_in_transaction(
                            connection, position.account_id, total, _timestamp(retrieved_at),
                            self.config.max_drawdown_fraction,
                        )
                        changed.append(self.store._position(connection.execute(
                            "SELECT * FROM paper_positions WHERE position_id=?",
                            (position.position_id,),
                        ).fetchone()))
        return tuple(changed)

    def _close_inside_transaction(
        self, connection: sqlite3.Connection, row: sqlite3.Row,
        position: PaperPosition, close_price: Decimal, reason: str,
        candle_timestamp: datetime,
    ) -> None:
        now = _timestamp()
        buy = position.side == TradeSide.BUY.value
        gross = (close_price - position.entry_price) * position.units
        if not buy:
            gross = -gross
        margin = position.entry_price * position.units / self.config.max_leverage
        commission = close_price * position.units * self.config.commission_bps / Decimal("10000")
        self.store._post_entry_in_transaction(
            connection, account_id=position.account_id,
            entry_id=f"{position.position_id}:pnl", idempotency_key=f"{position.position_id}:pnl",
            kind=LedgerKind.REALIZED_PNL, amount=gross, reference=position.position_id,
            metadata={"close_reason": reason}, created_at=now,
        )
        self.store._post_entry_in_transaction(
            connection, account_id=position.account_id,
            entry_id=f"{position.position_id}:close-commission",
            idempotency_key=f"{position.position_id}:close-commission",
            kind=LedgerKind.COMMISSION, amount=-commission,
            reference=position.position_id, metadata={"phase": "close"}, created_at=now,
        )
        self.store._post_entry_in_transaction(
            connection, account_id=position.account_id,
            entry_id=f"{position.position_id}:release", idempotency_key=f"{position.position_id}:release",
            kind=LedgerKind.RELEASED, amount=margin, reference=position.position_id,
            metadata={"close_reason": reason}, created_at=now,
        )
        net = gross - commission - position.open_commission
        connection.execute(
            "UPDATE paper_positions SET status='closed',closed_at=?,close_price=?,close_reason=?,"
            "realized_pnl=?,unrealized_pnl='0',total_commission=?,last_candle_timestamp=? WHERE position_id=?",
            (now, str(close_price), reason, str(net),
             str(position.total_commission + commission), _timestamp(candle_timestamp), position.position_id),
        )
        connection.execute(
            "INSERT INTO paper_position_candle_events VALUES (?,?,?,?,?,?)",
            (f"{position.position_id}:{_timestamp(candle_timestamp)}", position.position_id,
             _timestamp(candle_timestamp), "closed", json.dumps({"reason": reason,
             "close_price": str(close_price), "gross_pnl": str(gross), "commission": str(commission)}), now),
        )
        self.store._mark_account_in_transaction(
            connection, position.account_id, Decimal(0), now,
            self.config.max_drawdown_fraction,
        )
        cycle_row = connection.execute(
            "SELECT * FROM team_cycles WHERE cycle_id=?", (position.cycle_id,)
        ).fetchone()
        self.store._update_cycle_in_transaction(
            connection, cycle_row, CycleStatus.POSITION_CLOSED,
            event_type="paper_position_closed", decision=None,
            risk=cycle_row["risk_json"] and json.loads(cycle_row["risk_json"]), now=now,
        )
