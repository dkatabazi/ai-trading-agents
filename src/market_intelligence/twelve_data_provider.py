"""Read-only historical market-data adapter for Twelve Data."""

import json
import os
import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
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
_MAX_ERROR_BODY_BYTES = 64 * 1024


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
        configured_key = (
            api_key if api_key is not None else os.getenv("MARKET_DATA_API_KEY")
        )
        if not isinstance(configured_key, str):
            raise ValueError("MARKET_DATA_API_KEY is not configured")
        self._api_key = configured_key.strip()
        if not self._api_key:
            raise ValueError("MARKET_DATA_API_KEY is not configured")
        if any(unicodedata.category(character) == "Cc" for character in self._api_key):
            raise ValueError("MARKET_DATA_API_KEY contains invalid characters")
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
            "order": "asc",
        }
        if limit is not None:
            params["outputsize"] = str(limit)
        try:
            request = Request(
                f"{_BASE_URL}?{urlencode(params)}",
                headers={
                    "Authorization": f"apikey {self._api_key}",
                    "Accept": "application/json",
                },
                method="GET",
            )
            with urlopen(request, timeout=self._timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            error_body, body_truncated = self._read_http_error_body(error)
            if self._is_no_data_error(error, error_body, self._api_key):
                return ()
            details = self._http_error_details(
                error, error_body, body_truncated, self._api_key
            )
            raise TwelveDataProviderError(details) from None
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
        except ValueError:
            raise TwelveDataProviderError(
                "Twelve Data request could not be prepared"
            ) from None

        if not isinstance(payload, dict):
            raise TwelveDataProviderError(
                "Twelve Data returned an unexpected response"
            )

        if payload.get("status") == "error" or "code" in payload:
            message = payload.get("message")
            if isinstance(message, str) and message.strip():
                safe_message = self._sanitize_diagnostic_text(
                    message.strip(), self._api_key
                )[:250]
            else:
                safe_message = "the provider reported an API error"
            raise TwelveDataProviderError(
                f"Twelve Data API error: {safe_message}"
            )

        self._validate_response_metadata(
            payload,
            requested_symbol=instrument.symbol,
            requested_timeframe=requested_timeframe,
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
    def _read_http_error_body(error: HTTPError) -> tuple[bytes, bool]:
        """Read and bound an HTTP error body once, regardless of stream seekability."""
        try:
            raw_body = error.read(_MAX_ERROR_BODY_BYTES + 1)
        except Exception:
            return b"", False
        if isinstance(raw_body, str):
            raw_body = raw_body.encode("utf-8", errors="replace")
        elif not isinstance(raw_body, bytes):
            return b"", False
        truncated = len(raw_body) > _MAX_ERROR_BODY_BYTES
        return raw_body[:_MAX_ERROR_BODY_BYTES], truncated

    @staticmethod
    def _is_no_data_error(
        error: HTTPError,
        body: bytes,
        api_key: str,
    ) -> bool:
        """Recognize only Twelve Data's explicit no-data response."""
        if error.code != 400:
            return False
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except Exception:
            return False
        if not isinstance(payload, dict):
            return False
        message = payload.get("message")
        if not isinstance(message, str):
            return False
        status = payload.get("status")
        if status is not None and status != "error":
            return False
        code = payload.get("code")
        if code is not None and str(code) != "400":
            return False
        values = payload.get("values")
        if values not in (None, []):
            return False
        safe_message = TwelveDataProvider._sanitize_diagnostic_text(message, api_key)
        normalized = " ".join(safe_message.lower().split())
        return normalized in {
            "no data is available.",
            "no data is available",
            "no data is available for the requested date range.",
            "no data is available for the requested date range",
            "no data is available for the specified date range.",
            "no data is available for the specified date range",
        }

    @staticmethod
    def _validate_response_metadata(
        payload: dict[str, object],
        *,
        requested_symbol: str,
        requested_timeframe: Timeframe,
    ) -> None:
        """Check provider metadata when present; absent metadata stays unknown.

        Twelve Data has returned valid time-series payloads without a ``meta``
        object. In that case candle interpretation remains tied to the exact
        request parameters; this adapter does not fabricate response metadata.
        """
        if "meta" not in payload:
            return
        metadata = payload["meta"]
        if not isinstance(metadata, dict):
            raise TwelveDataProviderError(
                "Twelve Data returned malformed response metadata"
            )
        response_symbol = metadata.get("symbol")
        if response_symbol is not None:
            if (
                not isinstance(response_symbol, str)
                or response_symbol.strip().upper() != requested_symbol.upper()
            ):
                raise TwelveDataProviderError(
                    "Twelve Data response symbol did not match the request"
                )
        response_interval = metadata.get("interval")
        if response_interval is not None:
            expected_interval = _INTERVALS[requested_timeframe]
            if (
                not isinstance(response_interval, str)
                or response_interval.strip().lower() != expected_interval.lower()
            ):
                raise TwelveDataProviderError(
                    "Twelve Data response interval did not match the request"
                )

    @staticmethod
    def _http_error_details(
        error: HTTPError,
        body: bytes,
        truncated: bool,
        api_key: str,
    ) -> str:
        """Return bounded provider diagnostics with credentials redacted."""
        body_text = body.decode("utf-8", errors="replace")
        safe_body_text = TwelveDataProvider._sanitize_diagnostic_text(
            body_text,
            api_key,
        )

        headers = getattr(error, "headers", None)
        if headers is None:
            headers = getattr(error, "hdrs", None)
        content_type = TwelveDataProvider._safe_header_value(
            headers,
            "Content-Type",
            api_key,
        )
        declared_length = TwelveDataProvider._safe_header_value(
            headers,
            "Content-Length",
            api_key,
        )
        if declared_length is not None and declared_length.isdecimal():
            body_length = declared_length
        elif truncated:
            body_length = f">={len(body)}"
        else:
            body_length = str(len(body))

        try:
            payload = json.loads(body_text)
        except (TypeError, ValueError):
            payload = None

        details = [
            f"HTTP status {error.code}",
            f"content_type={content_type or 'unknown'}",
            f"body_length={body_length}",
            f"body_text={safe_body_text!r}",
        ]
        if isinstance(payload, dict):
            for field in ("code", "status", "message"):
                value = payload.get(field)
                if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                    text = TwelveDataProvider._sanitize_diagnostic_text(
                        str(value).strip(),
                        api_key,
                    )
                    if not text:
                        continue
                    details.append(f"{field}={text[:250]}")

        return "Twelve Data returned " + ", ".join(details)

    @staticmethod
    def _safe_header_value(headers: object, name: str, api_key: str) -> str | None:
        """Read only a named response header and sanitize it before use."""
        if headers is None or not hasattr(headers, "get"):
            return None
        try:
            value = headers.get(name)
        except Exception:
            return None
        if value is None:
            return None
        return TwelveDataProvider._sanitize_diagnostic_text(
            str(value).strip()[:200],
            api_key,
        )

    @staticmethod
    def _sanitize_diagnostic_text(value: str, api_key: str) -> str:
        """Redact API keys, authorization values, and URL credentials."""
        text = value.replace(api_key, "[redacted]")
        text = re.sub(
            r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?)"
            r"(?:bearer|basic|apikey)?\s*[^\s\"',;}]+"
            r"(?:\s+[^\s\"',;}]+)?",
            r"\1[redacted]",
            text,
        )
        text = re.sub(
            r"(?i)([?&](?:apikey|api_key|access_token|token|authorization)=)"
            r"[^&\s\"']+",
            r"\1[redacted]",
            text,
        )
        return re.sub(
            r"(?i)(https?://)[^/@\s]+:[^/@\s]+@",
            r"\1[redacted]@",
            text,
        )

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
