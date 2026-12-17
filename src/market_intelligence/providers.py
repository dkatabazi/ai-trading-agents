"""Provider contracts and strict normalization for read-only market data.

This module intentionally contains no HTTP client, API key, or broker integration.
Provider adapters should normalize their payloads into Candle instances before use.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Protocol, Sequence


class Timeframe(str, Enum):
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"


@dataclass(frozen=True, slots=True)
class Instrument:
    symbol: str

    def __post_init__(self) -> None:
        normalized = self.symbol.strip().upper().replace("-", "/")
        if normalized.count("/") != 1:
            raise ValueError("symbol must use BASE/QUOTE notation")
        base, quote = normalized.split("/")
        if not base or not quote or not base.isalnum() or not quote.isalnum():
            raise ValueError("symbol must contain alphanumeric BASE and QUOTE")
        object.__setattr__(self, "symbol", f"{base}/{quote}")


@dataclass(frozen=True, slots=True)
class Candle:
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None

    def __post_init__(self) -> None:
        ts = self.timestamp
        if ts.tzinfo is None or ts.utcoffset() is None:
            raise ValueError("candle timestamp must be timezone-aware")
        object.__setattr__(self, "timestamp", ts.astimezone(timezone.utc))
        for field in ("open", "high", "low", "close"):
            value = _as_decimal(getattr(self, field), field)
            if value <= 0:
                raise ValueError(f"{field} must be positive")
            object.__setattr__(self, field, value)
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("high must be >= open, close and low")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("low must be <= open, close and high")
        if self.volume is not None:
            volume = _as_decimal(self.volume, "volume")
            if volume < 0:
                raise ValueError("volume cannot be negative")
            object.__setattr__(self, "volume", volume)


def _as_decimal(value: Decimal | int | float | str, field: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be numeric")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be numeric") from None
    if not result.is_finite():
        raise ValueError(f"{field} must be finite")
    return result


def validate_candle_series(
    candles: Sequence[Candle],
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    max_gap_seconds: int | None = None,
) -> tuple[Candle, ...]:
    """Validate unique chronological candles and optional range/gap constraints."""
    if start is not None and (start.tzinfo is None or start.utcoffset() is None):
        raise ValueError("start must be timezone-aware")
    if end is not None and (end.tzinfo is None or end.utcoffset() is None):
        raise ValueError("end must be timezone-aware")
    start_utc = start.astimezone(timezone.utc) if start else None
    end_utc = end.astimezone(timezone.utc) if end else None
    if start_utc and end_utc and start_utc >= end_utc:
        raise ValueError("start must be earlier than end")
    if max_gap_seconds is not None and max_gap_seconds <= 0:
        raise ValueError("max_gap_seconds must be positive")

    result = tuple(candles)
    previous: datetime | None = None
    for candle in result:
        if not isinstance(candle, Candle):
            raise ValueError("all items must be Candle instances")
        if start_utc and candle.timestamp < start_utc:
            raise ValueError("candle precedes requested start")
        if end_utc and candle.timestamp >= end_utc:
            raise ValueError("candle is outside requested end")
        if previous is not None:
            delta = (candle.timestamp - previous).total_seconds()
            if delta <= 0:
                raise ValueError("candles must be strictly chronological and unique")
            if max_gap_seconds is not None and delta > max_gap_seconds:
                raise ValueError("candle series contains a gap above the configured maximum")
        previous = candle.timestamp
    return result


class MarketDataProvider(Protocol):
    provider_code: str

    def get_candles(
        self,
        instrument: Instrument,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        limit: int | None = None,
    ) -> Sequence[Candle]:
        """Return normalized candles in the requested UTC interval."""
