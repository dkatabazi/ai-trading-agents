"""Read-only market-data types and provider contract."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from collections.abc import Collection
from typing import Protocol, Sequence, runtime_checkable


class Timeframe(str, Enum):
    """Supported normalized candle intervals."""

    MINUTE_1 = "1m"
    MINUTE_5 = "5m"
    MINUTE_15 = "15m"
    HOUR_1 = "1h"
    HOUR_4 = "4h"
    DAY_1 = "1d"


class DataStatus(str, Enum):
    """Freshness category reported by a market-data source."""

    LIVE = "live"
    DELAYED = "delayed"
    HISTORICAL = "historical"


def _to_finite_decimal(value: int | float | Decimal, field: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{field} must be a finite number")

    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a finite number") from None

    if not number.is_finite():
        raise ValueError(f"{field} must be a finite number")

    return number


@dataclass(frozen=True)
class MarketCandle:
    """A normalized, immutable OHLCV market-data candle."""

    symbol: str
    timeframe: Timeframe
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    source: str
    data_status: DataStatus

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("source must be a non-empty string")

        try:
            object.__setattr__(self, "timeframe", Timeframe(self.timeframe))
        except (TypeError, ValueError):
            raise ValueError("timeframe must be a supported interval") from None

        try:
            object.__setattr__(self, "data_status", DataStatus(self.data_status))
        except (TypeError, ValueError):
            raise ValueError(
                "data_status must be live, delayed, or historical"
            ) from None

        if not isinstance(self.timestamp, datetime):
            raise ValueError("timestamp must be a datetime")
        if (
            self.timestamp.tzinfo is None
            or self.timestamp.utcoffset() is None
        ):
            raise ValueError("timestamp must be timezone-aware")
        object.__setattr__(
            self,
            "timestamp",
            self.timestamp.astimezone(timezone.utc)
        )

        for field in ("open", "high", "low", "close"):
            object.__setattr__(
                self,
                field,
                _to_finite_decimal(getattr(self, field), field)
            )

        if self.volume is not None:
            volume = _to_finite_decimal(self.volume, "volume")
            if volume < 0:
                raise ValueError("volume must not be negative")
            object.__setattr__(self, "volume", volume)

        if self.low > min(self.open, self.close):
            raise ValueError("low must be no greater than open or close")
        if self.high < max(self.open, self.close):
            raise ValueError("high must be no less than open or close")
        if self.low > self.high:
            raise ValueError("low must not be greater than high")


@runtime_checkable
class MarketDataProvider(Protocol):
    """Read-only interface implemented by historical market-data adapters.

    Implementations should return normalized candles matching the requested
    symbol and timeframe within the inclusive, timezone-aware UTC interval.
    Providers that set ``provides_continuous_data`` to True also promise that
    consecutive returned candles have no missing timeframe intervals.
    """

    provider_code: str
    supported_timeframes: Collection[Timeframe]
    provides_continuous_data: bool

    def get_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        limit: int | None = None,
    ) -> Sequence[MarketCandle]:
        """Return historical candles without changing external state."""
        ...
