"""Validated contracts for collaborative, simulation-only trading cycles."""

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


_CYCLE_NAMESPACE = UUID("08d8f91b-3c46-4cc5-8f0a-1efb55eb3dab")


class TradeSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class CollectiveAction(str, Enum):
    NO_TRADE = "no_trade"
    PROPOSE = "propose"


class SpecialistFinding(BaseModel):
    """One deterministic agent's evidence for a shared cycle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str = Field(min_length=1, max_length=64)
    direction: int = Field(ge=-1, le=1)
    confidence: Decimal = Field(ge=Decimal(0), le=Decimal(1))
    evidence: tuple[str, ...] = Field(min_length=1)
    critical_warning: bool = False

    @field_validator("confidence")
    @classmethod
    def confidence_must_be_finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("confidence must be finite")
        return value


class ProposedTrade(BaseModel):
    """A hypothetical proposal; it contains no broker or execution fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    side: TradeSide
    entry: Decimal = Field(gt=Decimal(0))
    stop_loss: Decimal = Field(gt=Decimal(0))
    take_profit: Decimal = Field(gt=Decimal(0))
    units: Decimal = Field(gt=Decimal(0))

    @field_validator("entry", "stop_loss", "take_profit", "units")
    @classmethod
    def financial_values_must_be_finite(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("financial values must be finite")
        return value

    @model_validator(mode="after")
    def prices_must_match_side(self):
        if self.side is TradeSide.BUY:
            valid = self.stop_loss < self.entry < self.take_profit
        else:
            valid = self.take_profit < self.entry < self.stop_loss
        if not valid:
            raise ValueError("stop and target must be on the correct side of entry")
        return self


class TeamDecision(BaseModel):
    """Exactly one collective outcome for a validated candle cycle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    cycle_id: UUID
    team_id: str = Field(min_length=1, max_length=64)
    symbol: str = Field(min_length=3, max_length=32)
    timeframe: str = Field(min_length=2, max_length=8)
    candle_timestamp: datetime
    action: CollectiveAction
    findings: tuple[SpecialistFinding, ...] = Field(min_length=1)
    proposal: ProposedTrade | None = None
    rationale: str = Field(min_length=1, max_length=2000)
    challenge_summary: str = Field(min_length=1, max_length=2000)
    market_source: str | None = Field(default=None, min_length=1, max_length=64)
    market_snapshot_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    market_close: Decimal | None = Field(default=None, gt=Decimal(0))
    market_candle_range: Decimal | None = Field(default=None, gt=Decimal(0))
    atr_14: Decimal | None = Field(default=None, gt=Decimal(0))

    @field_validator("candle_timestamp")
    @classmethod
    def candle_time_is_aware_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("candle_timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_validator("market_close", "market_candle_range", "atr_14")
    @classmethod
    def market_values_must_be_finite(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and not value.is_finite():
            raise ValueError("market values must be finite")
        return value

    @model_validator(mode="after")
    def enforce_one_safe_action(self):
        if (self.action is CollectiveAction.PROPOSE) != (self.proposal is not None):
            raise ValueError("propose requires one proposal; no_trade requires none")
        if self.action is CollectiveAction.PROPOSE and any(
            finding.critical_warning for finding in self.findings
        ):
            raise ValueError("critical specialist warnings require no_trade")
        return self


def stable_cycle_id(
    *, team_id: str, symbol: str, timeframe: str, candle_timestamp: datetime
) -> UUID:
    """Return one deterministic id for a team/instrument/timeframe/candle key."""
    if not team_id or not symbol or not timeframe:
        raise ValueError("team, symbol, and timeframe are required")
    if candle_timestamp.tzinfo is None or candle_timestamp.utcoffset() is None:
        raise ValueError("candle_timestamp must be timezone-aware")
    canonical_time = candle_timestamp.astimezone(timezone.utc).isoformat()
    return uuid5(
        _CYCLE_NAMESPACE,
        f"{team_id.strip()}|{symbol.strip().upper()}|{timeframe.strip()}|{canonical_time}",
    )
