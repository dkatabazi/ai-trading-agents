"""Deterministic, read-only synthetic candles for educational simulations."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import random

from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    Timeframe,
)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_SUPPORTED_INSTRUMENTS = {
    "EUR/USD": (110_000, 5),
    "XAU/USD": (200_000, 2),
}
_SUPPORTED_INTERVALS = {
    Timeframe.MINUTE_1: 60,
    Timeframe.MINUTE_5: 5 * 60,
    Timeframe.MINUTE_15: 15 * 60,
    Timeframe.HOUR_1: 60 * 60,
    Timeframe.HOUR_4: 4 * 60 * 60,
}


class SyntheticMarketDataProvider:
    """Generate reproducible synthetic candles without external data access.

    The seed, instrument, timeframe, and candle timestamp determine each
    candle, so overlapping requests reproduce the same values.
    """

    provider_code = "synthetic"
    provides_continuous_data = True

    def __init__(self, seed: int = 42) -> None:
        if type(seed) is not int:
            raise ValueError("seed must be an integer")
        self._seed = seed

    @property
    def supported_timeframes(self) -> frozenset[Timeframe]:
        """Return the candle intervals supported by this provider."""
        return frozenset(_SUPPORTED_INTERVALS)

    def get_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        limit: int | None = None,
    ) -> tuple[MarketCandle, ...]:
        """Return aligned synthetic candles in the inclusive UTC range.

        If ``limit`` is supplied, the newest candles in the range are kept
        and returned oldest-first. No candle is generated outside the range.
        """
        if not isinstance(symbol, str):
            raise ValueError("symbol must be a supported instrument")
        canonical_symbol = symbol.strip().upper()
        try:
            base_ticks, decimal_places = _SUPPORTED_INSTRUMENTS[canonical_symbol]
        except KeyError:
            raise ValueError(
                f"unsupported synthetic instrument: {symbol}"
            ) from None

        try:
            normalized_timeframe = Timeframe(timeframe)
        except (TypeError, ValueError):
            raise ValueError(f"unsupported timeframe: {timeframe}") from None
        try:
            interval_seconds = _SUPPORTED_INTERVALS[normalized_timeframe]
        except KeyError:
            raise ValueError(
                f"unsupported synthetic timeframe: {normalized_timeframe.value}"
            ) from None

        start_utc = self._normalize_datetime(start, "start")
        end_utc = self._normalize_datetime(end, "end")
        if end_utc < start_utc:
            raise ValueError("end must be on or after start")
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("limit must be a positive integer")

        interval_microseconds = interval_seconds * 1_000_000
        start_index = self._ceil_interval_index(
            start_utc,
            interval_microseconds,
        )
        end_index = self._interval_index(end_utc, interval_microseconds)
        if end_index < start_index:
            return ()

        if limit is not None:
            start_index = max(start_index, end_index - limit + 1)

        return tuple(
            self._make_candle(
                symbol=canonical_symbol,
                timeframe=normalized_timeframe,
                timestamp=_EPOCH + timedelta(
                    microseconds=index * interval_microseconds
                ),
                base_ticks=base_ticks,
                decimal_places=decimal_places,
            )
            for index in range(start_index, end_index + 1)
        )

    def _make_candle(
        self,
        *,
        symbol: str,
        timeframe: Timeframe,
        timestamp: datetime,
        base_ticks: int,
        decimal_places: int,
    ) -> MarketCandle:
        key = (
            f"{self._seed}:{symbol}:{timeframe.value}:"
            f"{timestamp.isoformat()}"
        ).encode("ascii")
        candle_seed = int.from_bytes(hashlib.sha256(key).digest(), "big")
        rng = random.Random(candle_seed)

        open_ticks = base_ticks + rng.randint(-500, 500)
        body_ticks = rng.randint(-100, 100)
        if body_ticks == 0:
            body_ticks = 1
        close_ticks = open_ticks + body_ticks
        upper_wick_ticks = rng.randint(1, 50)
        lower_wick_ticks = rng.randint(1, 50)
        high_ticks = max(open_ticks, close_ticks) + upper_wick_ticks
        low_ticks = min(open_ticks, close_ticks) - lower_wick_ticks

        return MarketCandle(
            symbol=symbol,
            timeframe=timeframe,
            timestamp=timestamp,
            open=self._ticks_to_decimal(open_ticks, decimal_places),
            high=self._ticks_to_decimal(high_ticks, decimal_places),
            low=self._ticks_to_decimal(low_ticks, decimal_places),
            close=self._ticks_to_decimal(close_ticks, decimal_places),
            volume=None,
            source=self.provider_code,
            data_status=DataStatus.HISTORICAL,
        )

    @staticmethod
    def _normalize_datetime(value: datetime, field: str) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError(f"{field} must be a datetime")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field} must be timezone-aware")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _interval_index(value: datetime, interval_microseconds: int) -> int:
        delta = value - _EPOCH
        elapsed_microseconds = (
            (delta.days * 86_400 + delta.seconds) * 1_000_000
            + delta.microseconds
        )
        return elapsed_microseconds // interval_microseconds

    @classmethod
    def _ceil_interval_index(
        cls,
        value: datetime,
        interval_microseconds: int,
    ) -> int:
        floor_index = cls._interval_index(value, interval_microseconds)
        floor_timestamp = _EPOCH + timedelta(
            microseconds=floor_index * interval_microseconds
        )
        return floor_index if floor_timestamp == value else floor_index + 1

    @staticmethod
    def _ticks_to_decimal(ticks: int, decimal_places: int) -> Decimal:
        scale = 10 ** decimal_places
        whole, fraction = divmod(abs(ticks), scale)
        sign = "-" if ticks < 0 else ""
        return Decimal(
            f"{sign}{whole}.{fraction:0{decimal_places}d}"
        )
