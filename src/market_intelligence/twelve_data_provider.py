"""Read-only historical market-data adapter for Twelve Data."""

import json
import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from collections.abc import Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from src.market_intelligence.instruments import get_instrument_by_symbol
from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    Timeframe,
)


class TwelveDataProviderError(RuntimeError):
    """Raised when Twelve Data cannot provide valid historical candles."""


_INTERVALS = {
    Timeframe.MINUTE_1: "1min",
    Timeframe.MINUTE_5: "5min",
    Timeframe.MINUTE_15: "15min",
    Timeframe.HOUR_1: "1h",
    Timeframe.HOUR_4: "4h",
    Timeframe.DAY_1: "1day",
}

_BASE_URL = "https://api.twelvedata.com/time_series"
_MAX_API_RECORDS = 5000


class TwelveDataProvider:
    """Fetch normalized historical candles using the Twelve Data REST API."""

    provider_code = "twelve_data"
    provides_continuous_data = False
    supported_timeframes = frozenset(_INTERVALS)

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._api_key = api_key or os.getenv("MARKET_DATA_API_KEY")
        if not isinstance(self._api_key, str) or not self._api_key.strip():
            raise ValueError("MARKET_DATA_API_KEY is not configured")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout must be a positive number")
        if timeout <= 0:
            raise ValueError("timeout must be a positive number")
        self._timeout = float(timeout)

    def get_historical_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        limit: int | None = None,
    ) -> Sequence[MarketCandle]:
        """Fetch historical candles and return them oldest-first."""
        instrument = get_instrument_by_symbol(symbol)

        try:
            requested_timeframe = Timeframe(timeframe)
        except (TypeError, ValueError):
            raise ValueError("unsupported timeframe") from None

        if requested_timeframe not in _INTERVALS:
            raise ValueError("unsupported timeframe")

        start_utc = self._as_utc(start, "start")
        end_utc = self._as_utc(end, "end")
        if end_utc < start_utc:
            raise ValueError("end must be on or after start")

        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("limit must be a positive integer")
        if limit is not None and limit > _MAX_API_RECORDS:
            raise ValueError("limit exceeds the Twelve Data API record ceiling")

        params = {
            "symbol": instrument.symbol,
            "interval": _INTERVALS[requested_timeframe],
            "start_date": start_utc.strftime("%Y-%m-%d %H:%M:%S"),
            "end_date": end_utc.strftime("%Y-%m-%d %H:%M:%S"),
            "timezone": "UTC",
            "order": "ASC",
        }
        request = Request(
            f"{_BASE_URL}?{urlencode(params)}",
            headers={
                "Authorization": f"apikey {self._api_key}",
                "Accept": "application/json",
            },
            method="GET",
        )

        try:
            with urlopen(request, timeout=self._timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            raise TwelveDataProviderError(
                f"Twelve Data returned HTTP status {error.code}"
            ) from None
        except URLError:
            raise TwelveDataProviderError(
                "Could not connect to Twelve Data"
            ) from None
        except (TimeoutError, OSError):
            raise TwelveDataProviderError(
                "Twelve Data request failed due to a network error"
            ) from None
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TwelveDataProviderError(
                "Twelve Data returned an invalid JSON response"
            ) from None

        if not isinstance(payload, dict):
            raise TwelveDataProviderError(
                "Twelve Data returned an unexpected response"
            )

        if payload.get("status") == "error" or "code" in payload:
            message = payload.get("message")
            if isinstance(message, str) and message.strip():
                safe_message = message.strip()[:250]
            else:
                safe_message = "the provider reported an API error"
            raise TwelveDataProviderError(
                f"Twelve Data API error: {safe_message}"
            )

        values = payload.get("values")
        if not isinstance(values, list):
            raise TwelveDataProviderError(
                "Twelve Data response did not contain a candle list"
            )

        candles = tuple(
            self._parse_candle(item, instrument.symbol, requested_timeframe)
            for item in values
        )
        candles = tuple(
            sorted(candles, key=lambda candle: candle.timestamp)
        )

        if any(
            candle.timestamp < start_utc or candle.timestamp > end_utc
            for candle in candles
        ):
            raise TwelveDataProviderError(
                "Twelve Data returned candles outside the requested date range"
            )

        timestamps = [candle.timestamp for candle in candles]
        if len(timestamps) != len(set(timestamps)):
            raise TwelveDataProviderError(
                "Twelve Data returned duplicate candle timestamps"
            )

        if limit is not None:
            candles = candles[-limit:]

        if len(candles) > _MAX_API_RECORDS:
            raise TwelveDataProviderError(
                "Twelve Data returned more records than the API ceiling"
            )

        return candles

    @staticmethod
    def _as_utc(value: datetime, field: str) -> datetime:
        if not isinstance(value, datetime):
            raise ValueError(f"{field} must be a datetime")
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"{field} must be timezone-aware")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _parse_candle(
        item: object,
        symbol: str,
        timeframe: Timeframe,
    ) -> MarketCandle:
        if not isinstance(item, dict):
            raise TwelveDataProviderError(
                "Twelve Data returned a malformed candle"
            )

        try:
            timestamp_text = item["datetime"]
            timestamp = datetime.strptime(
                timestamp_text,
                "%Y-%m-%d %H:%M:%S",
            ).replace(tzinfo=timezone.utc)

            prices = {
                field: Decimal(str(item[field]))
                for field in ("open", "high", "low", "close")
            }
            if not all(value.is_finite() for value in prices.values()):
                raise InvalidOperation

            raw_volume = item.get("volume")
            volume = (
                Decimal(str(raw_volume))
                if raw_volume not in (None, "")
                else None
            )
            if volume is not None and not volume.is_finite():
                raise InvalidOperation

            return MarketCandle(
                symbol=symbol,
                timeframe=timeframe,
                timestamp=timestamp,
                open=prices["open"],
                high=prices["high"],
                low=prices["low"],
                close=prices["close"],
                volume=volume,
                source="twelve_data",
                data_status=DataStatus.HISTORICAL,
            )
        except (
            KeyError,
            TypeError,
            ValueError,
            InvalidOperation,
        ):
            raise TwelveDataProviderError(
                "Twelve Data returned a candle with invalid fields"
            ) from None
