"""Transactional USD virtual-account and append-only ledger primitives."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import json
import re
import sqlite3
from pathlib import Path
from typing import Mapping
from uuid import UUID, uuid4

from src.market_intelligence.persistence import SQLiteSimulationHistory
from src.market_intelligence.trading_contracts import stable_cycle_id


class PaperAccountError(RuntimeError):
    """A virtual-account operation failed without partially applying."""


class LedgerKind(str, Enum):
    INITIAL_FUNDING = "initial_funding"
    CAPITAL_CONTRIBUTION = "capital_contribution"
    REALIZED_PNL = "realized_pnl"
    COMMISSION = "commission"
    SPREAD = "spread"
    SLIPPAGE = "slippage"
    RESERVED = "reserved"
    RELEASED = "released"


class CycleStatus(str, Enum):
    PENDING = "pending"
    ANALYZING = "analyzing"
    DECIDED = "decided"
    RISK_APPROVED = "risk_approved"
    RISK_REJECTED = "risk_rejected"
    NO_TRADE = "no_trade"
    POSITION_OPENED = "position_opened"
    POSITION_CLOSED = "position_closed"
    FAILED = "failed"


@dataclass(frozen=True)
class PaperAccount:
    account_id: str
    currency: str
    initial_balance: Decimal
    cash_balance: Decimal
    available_balance: Decimal
    equity: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    reserved_margin: Decimal
    peak_equity: Decimal
    current_drawdown: Decimal
    maximum_drawdown: Decimal
    status: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class LedgerEntry:
    entry_id: str
    account_id: str
    idempotency_key: str
    kind: LedgerKind
    amount: Decimal
    balance_after: Decimal
    reference: str | None
    metadata: Mapping[str, object]
    created_at: datetime


@dataclass(frozen=True)
class TradingCycle:
    cycle_id: UUID
    team_id: str
    symbol: str
    timeframe: str
    candle_timestamp: datetime
    status: CycleStatus
    decision: Mapping[str, object] | None
    risk_assessment: Mapping[str, object] | None
    failure_code: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PaperPosition:
    position_id: str
    account_id: str
    cycle_id: str
    symbol: str
    timeframe: str
    side: str
    status: str
    units: Decimal
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    open_commission: Decimal
    total_commission: Decimal
    spread_cost: Decimal
    slippage_cost: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    max_adverse_excursion: Decimal
    max_favourable_excursion: Decimal
    opened_at: datetime
    closed_at: datetime | None
    close_price: Decimal | None
    close_reason: str | None
    last_candle_timestamp: datetime


def _money(value: Decimal, name: str, *, positive: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _timestamp(value: datetime | None = None) -> str:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("timestamps must be timezone-aware")
    return current.astimezone(timezone.utc).isoformat()


class PaperAccountStore:
    """Store a persistent account and immutable money-movement ledger.

    Account creation is idempotent: an existing account is returned unchanged,
    even if the caller supplies a different initial balance. Funding after
    creation must be an explicit ledger contribution.
    """

    DEFAULT_ACCOUNT_ID = "collaborative-team-usd"
    DEFAULT_INITIAL_BALANCE = Decimal("10000.00")
    _CYCLE_TRANSITIONS = {
        CycleStatus.PENDING: {CycleStatus.ANALYZING, CycleStatus.FAILED},
        CycleStatus.ANALYZING: {
            CycleStatus.DECIDED, CycleStatus.NO_TRADE, CycleStatus.FAILED,
        },
        CycleStatus.DECIDED: {
            CycleStatus.RISK_APPROVED, CycleStatus.RISK_REJECTED,
            CycleStatus.NO_TRADE, CycleStatus.FAILED,
        },
        CycleStatus.RISK_APPROVED: {
            CycleStatus.POSITION_OPENED, CycleStatus.NO_TRADE, CycleStatus.FAILED,
        },
        CycleStatus.POSITION_OPENED: {
            CycleStatus.POSITION_CLOSED, CycleStatus.FAILED,
        },
        CycleStatus.RISK_REJECTED: set(),
        CycleStatus.NO_TRADE: set(),
        CycleStatus.POSITION_CLOSED: set(),
        CycleStatus.FAILED: set(),
    }

    def __init__(self, database_path: str | Path) -> None:
        self._database_path = Path(database_path)
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def transaction(self):
        """Expose one immediate transaction for atomic engine state changes."""
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def _initialize(self) -> None:
        SQLiteSimulationHistory(self._database_path).initialize()

    def create_account(
        self,
        *,
        account_id: str = DEFAULT_ACCOUNT_ID,
        initial_balance: Decimal = DEFAULT_INITIAL_BALANCE,
        created_at: datetime | None = None,
    ) -> PaperAccount:
        """Create once with USD funding, or return the unchanged account."""
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("account_id is required")
        initial_balance = _money(initial_balance, "initial_balance", positive=True)
        now = _timestamp(created_at)
        account_id = account_id.strip()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT * FROM paper_accounts WHERE account_id = ?",
                    (account_id,),
                ).fetchone()
                if existing is not None:
                    connection.commit()
                    return self._account(existing)
                balance = str(initial_balance)
                connection.execute(
                    """INSERT INTO paper_accounts (
                        account_id,currency,initial_balance,cash_balance,
                        available_balance,equity,realized_pnl,unrealized_pnl,
                        reserved_margin,peak_equity,current_drawdown,maximum_drawdown,status,
                        created_at,updated_at
                    ) VALUES (?,'USD',?,?,?,?,?,?,?,?,?,?,'active',?,?)""",
                    (
                        account_id, balance, balance, balance, balance,
                        "0", "0", "0", balance, "0", "0", now, now,
                    ),
                )
                connection.execute(
                    """INSERT INTO paper_ledger_entries (
                        entry_id,account_id,idempotency_key,kind,amount,
                        balance_after,reference,metadata_json,created_at
                    ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        f"initial:{account_id}", account_id,
                        f"initial-funding:{account_id}",
                        LedgerKind.INITIAL_FUNDING.value, balance, balance,
                        "account_creation", "{}", now,
                    ),
                )
                self._snapshot_account(connection, account_id, now)
                connection.commit()
                return self.get_account(account_id)
            except Exception as error:
                connection.rollback()
                if isinstance(error, (ValueError, PaperAccountError)):
                    raise
                raise PaperAccountError("virtual account could not be created") from error

    def get_account(self, account_id: str = DEFAULT_ACCOUNT_ID) -> PaperAccount:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM paper_accounts WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        if row is None:
            raise KeyError("virtual account was not found")
        return self._account(row)

    def create_cycle(
        self,
        *,
        team_id: str,
        symbol: str,
        timeframe: str,
        candle_timestamp: datetime,
    ) -> TradingCycle:
        """Create or return the deterministic team/candle cycle record."""
        cycle_id = stable_cycle_id(
            team_id=team_id,
            symbol=symbol,
            timeframe=timeframe,
            candle_timestamp=candle_timestamp,
        )
        timestamp = _timestamp(candle_timestamp)
        now = _timestamp()
        team_id = team_id.strip()
        symbol = symbol.strip().upper()
        timeframe = timeframe.strip()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute(
                    "SELECT * FROM team_cycles WHERE cycle_id=? OR "
                    "(team_id=? AND symbol=? AND timeframe=? AND candle_timestamp=?)",
                    (str(cycle_id), team_id, symbol, timeframe, timestamp),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        """INSERT INTO team_cycles (
                            cycle_id,team_id,symbol,timeframe,candle_timestamp,
                            status,decision_json,risk_json,failure_code,created_at,updated_at
                        ) VALUES (?,?,?,?,?,'pending',NULL,NULL,NULL,?,?)""",
                        (
                            str(cycle_id), team_id, symbol, timeframe, timestamp,
                            now, now,
                        ),
                    )
                    self._insert_cycle_event(
                        connection, str(cycle_id), None, CycleStatus.PENDING,
                        "cycle_created", {}, now,
                    )
                    existing = connection.execute(
                        "SELECT * FROM team_cycles WHERE cycle_id=?",
                        (str(cycle_id),),
                    ).fetchone()
                elif existing["cycle_id"] != str(cycle_id):
                    raise PaperAccountError("cycle identity conflicts with its natural key")
                connection.commit()
                return self._cycle(existing)
            except Exception as error:
                connection.rollback()
                if isinstance(error, (ValueError, PaperAccountError)):
                    raise
                raise PaperAccountError("decision cycle could not be created") from error

    def get_cycle(self, cycle_id: str | UUID) -> TradingCycle | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM team_cycles WHERE cycle_id=?", (str(cycle_id),)
            ).fetchone()
        return self._cycle(row) if row is not None else None

    def list_cycles(
        self, *, limit: int = 50, offset: int = 0,
        symbol: str | None = None, timeframe: str | None = None,
        start: datetime | None = None, end: datetime | None = None,
    ) -> dict[str, object]:
        """Read durable team decisions, newest candle first, with bounded filters."""
        clauses: list[str] = []
        values: list[object] = []
        if symbol is not None:
            clauses.append("symbol=?")
            values.append(symbol.strip().upper())
        if timeframe is not None:
            clauses.append("timeframe=?")
            values.append(timeframe.strip())
        if start is not None:
            clauses.append("candle_timestamp>=?")
            values.append(_timestamp(start))
        if end is not None:
            clauses.append("candle_timestamp<=?")
            values.append(_timestamp(end))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with closing(self._connect()) as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM team_cycles" + where, values
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM team_cycles" + where +
                " ORDER BY candle_timestamp DESC,cycle_id LIMIT ? OFFSET ?",
                [*values, limit, offset],
            ).fetchall()
        return {"items": tuple(self._cycle(row) for row in rows), "total": total,
                "limit": limit, "offset": offset}

    def list_positions(
        self, *, limit: int = 50, offset: int = 0,
        symbol: str | None = None, timeframe: str | None = None,
        status: str | None = None, start: datetime | None = None,
        end: datetime | None = None,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> dict[str, object]:
        """Read durable paper positions filtered by their open time."""
        clauses = ["account_id=?"]
        values: list[object] = [account_id]
        if symbol is not None:
            clauses.append("symbol=?")
            values.append(symbol.strip().upper())
        if timeframe is not None:
            clauses.append("timeframe=?")
            values.append(timeframe.strip())
        if status is not None:
            clauses.append("status=?")
            values.append(status)
        if start is not None:
            clauses.append("opened_at>=?")
            values.append(_timestamp(start))
        if end is not None:
            clauses.append("opened_at<=?")
            values.append(_timestamp(end))
        where = " WHERE " + " AND ".join(clauses)
        with closing(self._connect()) as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM paper_positions" + where, values
            ).fetchone()[0]
            rows = connection.execute(
                "SELECT * FROM paper_positions" + where +
                " ORDER BY opened_at DESC,position_id LIMIT ? OFFSET ?",
                [*values, limit, offset],
            ).fetchall()
        return {"items": tuple(self._position(row) for row in rows), "total": total,
                "limit": limit, "offset": offset}

    def cycle_events(self, cycle_id: str | UUID) -> tuple[dict[str, object], ...]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM paper_cycle_events WHERE cycle_id=? ORDER BY created_at,event_id",
                (str(cycle_id),),
            ).fetchall()
        return tuple({
            "event_id": row["event_id"], "from_status": row["from_status"],
            "to_status": row["to_status"], "event_type": row["event_type"],
            "details": json.loads(row["details_json"]),
            "created_at": row["created_at"],
        } for row in rows)

    def position_events(self, position_id: str) -> tuple[dict[str, object], ...]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM paper_position_candle_events WHERE position_id=? "
                "ORDER BY candle_timestamp,event_id", (position_id,),
            ).fetchall()
        return tuple({
            "event_id": row["event_id"], "candle_timestamp": row["candle_timestamp"],
            "action": row["action"], "details": json.loads(row["details_json"]),
            "created_at": row["created_at"],
        } for row in rows)

    def transition_cycle(
        self,
        cycle_id: str | UUID,
        status: CycleStatus,
        *,
        event_type: str,
        decision: Mapping[str, object] | None = None,
        risk_assessment: Mapping[str, object] | None = None,
        failure_code: str | None = None,
    ) -> TradingCycle:
        """Apply one audited lifecycle transition; exact retries are idempotent."""
        if not isinstance(status, CycleStatus):
            raise ValueError("status must be a CycleStatus")
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", event_type):
            raise ValueError("event_type must be a safe identifier")
        if failure_code is not None and not re.fullmatch(
            r"[a-z][a-z0-9_]{1,63}", failure_code
        ):
            raise ValueError("failure_code must be a safe identifier")
        decision_json = self._json_mapping(decision)
        risk_json = self._json_mapping(risk_assessment)
        now = _timestamp()
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM team_cycles WHERE cycle_id=?", (str(cycle_id),)
                ).fetchone()
                if row is None:
                    raise PaperAccountError("decision cycle was not found")
                current = CycleStatus(row["status"])
                if current is status:
                    if (
                        (decision_json is not None and row["decision_json"] != decision_json)
                        or (risk_json is not None and row["risk_json"] != risk_json)
                        or (failure_code is not None and row["failure_code"] != failure_code)
                    ):
                        raise PaperAccountError(
                            "cycle retry conflicts with its persisted outcome"
                        )
                    connection.commit()
                    return self._cycle(row)
                if status not in self._CYCLE_TRANSITIONS[current]:
                    raise PaperAccountError("invalid decision-cycle transition")
                connection.execute(
                    """UPDATE team_cycles SET status=?,decision_json=?,risk_json=?,
                        failure_code=?,updated_at=? WHERE cycle_id=?""",
                    (
                        status.value,
                        decision_json if decision_json is not None else row["decision_json"],
                        risk_json if risk_json is not None else row["risk_json"],
                        failure_code,
                        now,
                        str(cycle_id),
                    ),
                )
                self._insert_cycle_event(
                    connection,
                    str(cycle_id),
                    current,
                    status,
                    event_type,
                    {"failure_code": failure_code},
                    now,
                )
                updated = connection.execute(
                    "SELECT * FROM team_cycles WHERE cycle_id=?", (str(cycle_id),)
                ).fetchone()
                connection.commit()
                return self._cycle(updated)
            except Exception as error:
                connection.rollback()
                if isinstance(error, (ValueError, PaperAccountError)):
                    raise
                raise PaperAccountError("decision cycle transition failed") from error

    def _update_cycle_in_transaction(
        self, connection: sqlite3.Connection, row: sqlite3.Row,
        status: CycleStatus, *, event_type: str,
        decision: Mapping[str, object] | None, risk: Mapping[str, object] | None,
        now: str,
    ) -> None:
        current = CycleStatus(row["status"])
        if current is status:
            return
        if status not in self._CYCLE_TRANSITIONS[current]:
            raise PaperAccountError("invalid decision-cycle transition")
        decision_json = self._json_mapping(decision)
        risk_json = self._json_mapping(risk)
        connection.execute(
            "UPDATE team_cycles SET status=?,decision_json=COALESCE(?,decision_json),"
            "risk_json=COALESCE(?,risk_json),updated_at=? WHERE cycle_id=?",
            (status.value, decision_json, risk_json, now, row["cycle_id"]),
        )
        self._insert_cycle_event(
            connection, row["cycle_id"], current, status, event_type, {}, now
        )

    @staticmethod
    def _position(row: sqlite3.Row) -> PaperPosition:
        return PaperPosition(
            position_id=row["position_id"], account_id=row["account_id"],
            cycle_id=row["cycle_id"], symbol=row["symbol"],
            timeframe=row["timeframe"], side=row["side"], status=row["status"],
            units=Decimal(row["units"]), entry_price=Decimal(row["entry_price"]),
            stop_loss=Decimal(row["stop_loss"]), take_profit=Decimal(row["take_profit"]),
            open_commission=Decimal(row["open_commission"]),
            total_commission=Decimal(row["total_commission"]),
            spread_cost=Decimal(row["spread_cost"]),
            slippage_cost=Decimal(row["slippage_cost"]),
            realized_pnl=Decimal(row["realized_pnl"]),
            unrealized_pnl=Decimal(row["unrealized_pnl"]),
            max_adverse_excursion=Decimal(row["max_adverse_excursion"]),
            max_favourable_excursion=Decimal(row["max_favourable_excursion"]),
            opened_at=datetime.fromisoformat(row["opened_at"]),
            closed_at=datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None,
            close_price=Decimal(row["close_price"]) if row["close_price"] else None,
            close_reason=row["close_reason"],
            last_candle_timestamp=datetime.fromisoformat(row["last_candle_timestamp"]),
        )

    def _mark_account_in_transaction(
        self, connection: sqlite3.Connection, account_id: str,
        unrealized_pnl: Decimal, now: str,
        max_drawdown_fraction: Decimal = Decimal("0.10"),
    ) -> None:
        row = connection.execute(
            "SELECT * FROM paper_accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        if row is None:
            raise PaperAccountError("virtual account was not found")
        equity = Decimal(row["cash_balance"]) + unrealized_pnl
        peak = max(Decimal(row["peak_equity"]), equity)
        drawdown = peak - equity
        maximum = max(Decimal(row["maximum_drawdown"]), drawdown)
        status = row["status"]
        if drawdown >= Decimal(row["initial_balance"]):
            status = "busted"
        elif peak > 0 and drawdown / peak >= max_drawdown_fraction:
            status = "frozen"
        connection.execute(
            "UPDATE paper_accounts SET equity=?,unrealized_pnl=?,peak_equity=?,"
            "current_drawdown=?,maximum_drawdown=?,status=?,updated_at=? WHERE account_id=?",
            (str(equity), str(unrealized_pnl), str(peak), str(drawdown),
             str(maximum), status, now, account_id),
        )
        self._snapshot_account(connection, account_id, now)

    def recoverable_cycles(self, *, limit: int = 100) -> tuple[TradingCycle, ...]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """SELECT * FROM team_cycles
                WHERE status IN ('pending','analyzing','decided','risk_approved','position_opened')
                ORDER BY created_at,cycle_id LIMIT ?""",
                (limit,),
            ).fetchall()
        return tuple(self._cycle(row) for row in rows)

    @staticmethod
    def _json_mapping(value: Mapping[str, object] | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError("cycle state must be a mapping")
        try:
            return json.dumps(dict(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            raise ValueError("cycle state must contain JSON-safe values") from None

    @staticmethod
    def _insert_cycle_event(
        connection: sqlite3.Connection,
        cycle_id: str,
        previous: CycleStatus | None,
        current: CycleStatus,
        event_type: str,
        details: Mapping[str, object],
        occurred_at: str,
    ) -> None:
        connection.execute(
            """INSERT INTO paper_cycle_events (
                event_id,cycle_id,from_status,to_status,event_type,details_json,created_at
            ) VALUES (?,?,?,?,?,?,?)""",
            (
                str(uuid4()), cycle_id, previous.value if previous else None,
                current.value, event_type,
                json.dumps(dict(details), sort_keys=True, separators=(",", ":")),
                occurred_at,
            ),
        )

    @staticmethod
    def _cycle(row: sqlite3.Row) -> TradingCycle:
        return TradingCycle(
            cycle_id=UUID(row["cycle_id"]), team_id=row["team_id"],
            symbol=row["symbol"], timeframe=row["timeframe"],
            candle_timestamp=datetime.fromisoformat(row["candle_timestamp"]),
            status=CycleStatus(row["status"]),
            decision=json.loads(row["decision_json"]) if row["decision_json"] else None,
            risk_assessment=json.loads(row["risk_json"]) if row["risk_json"] else None,
            failure_code=row["failure_code"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def post_entry(
        self,
        *,
        account_id: str,
        entry_id: str,
        idempotency_key: str,
        kind: LedgerKind,
        amount: Decimal,
        reference: str | None = None,
        metadata: Mapping[str, object] | None = None,
        created_at: datetime | None = None,
    ) -> LedgerEntry:
        """Atomically append one ledger event and update its account balance."""
        now = _timestamp(created_at)
        with self.transaction() as connection:
            return self._post_entry_in_transaction(
                connection,
                account_id=account_id,
                entry_id=entry_id,
                idempotency_key=idempotency_key,
                kind=kind,
                amount=amount,
                reference=reference,
                metadata=metadata,
                created_at=now,
            )

    def _post_entry_in_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        account_id: str,
        entry_id: str,
        idempotency_key: str,
        kind: LedgerKind,
        amount: Decimal,
        reference: str | None = None,
        metadata: Mapping[str, object] | None = None,
        created_at: str | None = None,
    ) -> LedgerEntry:
        """Append an entry inside the caller's all-or-nothing transaction."""
        amount = _money(amount, "amount")
        if not entry_id.strip() or not idempotency_key.strip():
            raise ValueError("entry_id and idempotency_key are required")
        if not isinstance(kind, LedgerKind):
            raise ValueError("kind must be a supported LedgerKind")
        metadata_json = json.dumps(dict(metadata or {}), allow_nan=False, sort_keys=True)
        now = created_at or _timestamp()
        existing = connection.execute(
            "SELECT * FROM paper_ledger_entries WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if existing is not None:
            if (
                existing["account_id"] != account_id
                or existing["entry_id"] != entry_id
                or existing["kind"] != kind.value
                or Decimal(existing["amount"]) != amount
                or existing["reference"] != reference
                or existing["metadata_json"] != metadata_json
            ):
                raise PaperAccountError("idempotency key was reused for another entry")
            return self._ledger_entry(existing)

        account = connection.execute(
            "SELECT * FROM paper_accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
        if account is None:
            raise PaperAccountError("virtual account was not found")
        if account["status"] != "active":
            raise PaperAccountError("virtual account is not active")
        old_balance = Decimal(account["cash_balance"])
        old_available = Decimal(account["available_balance"])
        old_reserved = Decimal(account["reserved_margin"])
        new_balance, new_available, new_reserved = old_balance, old_available, old_reserved
        if kind is LedgerKind.RESERVED:
            if amount <= 0 or amount > old_available:
                raise PaperAccountError("reservation exceeds available balance")
            new_available -= amount
            new_reserved += amount
        elif kind is LedgerKind.RELEASED:
            if amount <= 0 or amount > old_reserved:
                raise PaperAccountError("release exceeds reserved balance")
            new_available += amount
            new_reserved -= amount
        else:
            new_balance += amount
            new_available += amount
            if new_balance < 0 or new_available < 0:
                raise PaperAccountError("ledger entry would overdraw available cash")
        realized_pnl = Decimal(account["realized_pnl"])
        if kind in {
            LedgerKind.REALIZED_PNL, LedgerKind.COMMISSION,
            LedgerKind.SPREAD, LedgerKind.SLIPPAGE,
        }:
            realized_pnl += amount
        unrealized_pnl = Decimal(account["unrealized_pnl"])
        equity = new_balance + unrealized_pnl
        peak_equity = max(Decimal(account["peak_equity"]), equity)
        current_drawdown = peak_equity - equity
        maximum_drawdown = max(Decimal(account["maximum_drawdown"]), current_drawdown)
        connection.execute(
            """UPDATE paper_accounts SET cash_balance=?,available_balance=?,
                equity=?,realized_pnl=?,reserved_margin=?,peak_equity=?,
                current_drawdown=?,maximum_drawdown=?,updated_at=? WHERE account_id=?""",
            (
                str(new_balance), str(new_available), str(equity),
                str(realized_pnl), str(new_reserved), str(peak_equity),
                str(current_drawdown), str(maximum_drawdown), now, account_id,
            ),
        )
        connection.execute(
            """INSERT INTO paper_ledger_entries (
                entry_id,account_id,idempotency_key,kind,amount,balance_after,
                reference,metadata_json,created_at
            ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                entry_id, account_id, idempotency_key, kind.value,
                str(amount), str(new_balance), reference, metadata_json, now,
            ),
        )
        self._snapshot_account(connection, account_id, now)
        row = connection.execute(
            "SELECT * FROM paper_ledger_entries WHERE entry_id=?", (entry_id,)
        ).fetchone()
        return self._ledger_entry(row)

    def list_entries(self, account_id: str = DEFAULT_ACCOUNT_ID) -> tuple[LedgerEntry, ...]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM paper_ledger_entries WHERE account_id=? ORDER BY rowid",
                (account_id,),
            ).fetchall()
        return tuple(self._ledger_entry(row) for row in rows)

    def assert_ledger_reconciles(
        self, account_id: str = DEFAULT_ACCOUNT_ID
    ) -> bool:
        """Raise if cash, reserved capital, or realized P/L diverge from ledger."""
        with closing(self._connect()) as connection:
            account = connection.execute(
                "SELECT * FROM paper_accounts WHERE account_id=?", (account_id,)
            ).fetchone()
            rows = connection.execute(
                "SELECT * FROM paper_ledger_entries WHERE account_id=? ORDER BY rowid",
                (account_id,),
            ).fetchall()
            latest_snapshot = connection.execute(
                "SELECT * FROM paper_account_snapshots WHERE account_id=? "
                "ORDER BY captured_at DESC,rowid DESC LIMIT 1",
                (account_id,),
            ).fetchone()
        if account is None:
            raise PaperAccountError("virtual account was not found")
        cash = Decimal(0)
        reserved = Decimal(0)
        realized = Decimal(0)
        for row in rows:
            amount = Decimal(row["amount"])
            kind = LedgerKind(row["kind"])
            if kind is LedgerKind.RESERVED:
                reserved += amount
            elif kind is LedgerKind.RELEASED:
                reserved -= amount
            else:
                cash += amount
            if kind in {
                LedgerKind.REALIZED_PNL,
                LedgerKind.COMMISSION,
                LedgerKind.SPREAD,
                LedgerKind.SLIPPAGE,
            }:
                realized += amount
            if Decimal(row["balance_after"]) != cash:
                raise PaperAccountError("ledger balance trail does not reconcile")
        if (
            cash != Decimal(account["cash_balance"])
            or reserved != Decimal(account["reserved_margin"])
            or cash - reserved != Decimal(account["available_balance"])
            or realized != Decimal(account["realized_pnl"])
        ):
            raise PaperAccountError("virtual account does not reconcile to its ledger")
        if latest_snapshot is None or any(
            Decimal(latest_snapshot[field]) != Decimal(account[field])
            for field in (
                "cash_balance", "available_balance", "equity", "realized_pnl",
                "unrealized_pnl", "reserved_margin", "current_drawdown",
                "maximum_drawdown",
            )
        ):
            raise PaperAccountError("latest account snapshot does not reconcile")
        return True

    def list_snapshots(self, account_id: str = DEFAULT_ACCOUNT_ID) -> tuple[dict[str, object], ...]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM paper_account_snapshots WHERE account_id=? "
                "ORDER BY captured_at,rowid",
                (account_id,),
            ).fetchall()
        return tuple(dict(row) for row in rows)

    @staticmethod
    def _snapshot_account(
        connection: sqlite3.Connection, account_id: str, captured_at: str
    ) -> None:
        account = connection.execute(
            "SELECT * FROM paper_accounts WHERE account_id=?", (account_id,)
        ).fetchone()
        connection.execute(
            """INSERT INTO paper_account_snapshots (
                snapshot_id,account_id,currency,cash_balance,available_balance,
                equity,realized_pnl,unrealized_pnl,reserved_margin,
                current_drawdown,maximum_drawdown,status,captured_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                str(uuid4()), account_id, account["currency"],
                account["cash_balance"], account["available_balance"],
                account["equity"], account["realized_pnl"],
                account["unrealized_pnl"], account["reserved_margin"],
                account["current_drawdown"], account["maximum_drawdown"],
                account["status"], captured_at,
            ),
        )

    @staticmethod
    def _account(row: sqlite3.Row) -> PaperAccount:
        return PaperAccount(
            account_id=row["account_id"], currency=row["currency"],
            initial_balance=Decimal(row["initial_balance"]),
            cash_balance=Decimal(row["cash_balance"]),
            available_balance=Decimal(row["available_balance"]),
            equity=Decimal(row["equity"]),
            realized_pnl=Decimal(row["realized_pnl"]),
            unrealized_pnl=Decimal(row["unrealized_pnl"]),
            reserved_margin=Decimal(row["reserved_margin"]),
            peak_equity=Decimal(row["peak_equity"]),
            current_drawdown=Decimal(row["current_drawdown"]),
            maximum_drawdown=Decimal(row["maximum_drawdown"]),
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _ledger_entry(row: sqlite3.Row) -> LedgerEntry:
        return LedgerEntry(
            entry_id=row["entry_id"], account_id=row["account_id"],
            idempotency_key=row["idempotency_key"], kind=LedgerKind(row["kind"]),
            amount=Decimal(row["amount"]),
            balance_after=Decimal(row["balance_after"]),
            reference=row["reference"], metadata=json.loads(row["metadata_json"]),
            created_at=datetime.fromisoformat(row["created_at"]),
        )
