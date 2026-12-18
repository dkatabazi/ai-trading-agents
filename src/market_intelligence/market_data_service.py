"""Provider-independent orchestration for read-only market data."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from collections.abc import Callable, Sequence

from src.market_intelligence.instruments import (
    SUPPORTED_TIMEFRAMES,
    Instrument,
    InstrumentCatalogue,
    get_instrument_by_symbol,
)
from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    MarketDataProvider,
    Timeframe,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_TIMEFRAME_INTERVAL_SECONDS = {
    Timeframe.MINUTE_1: 60,
    Timeframe.MINUTE_5: 5 * 60,
    Timeframe.MINUTE_15: 15 * 60,
    Timeframe.HOUR_1: 60 * 60,
    Timeframe.HOUR_4: 4 * 60 * 60,
    Timeframe.DAY_1: 24 * 60 * 60,
}

def _new_york_market_time_to_utc(day: date, hour: int) -> datetime:
    """Convert 17:00 New York market boundary without a system tz database."""
    first_sunday_march = 1 + (6 - date(day.year, 3, 1).weekday()) % 7
    daylight_start = first_sunday_march + 7
    first_sunday_november = 1 + (6 - date(day.year, 11, 1).weekday()) % 7
    daylight = date(day.year, 3, daylight_start) <= day < date(
        day.year, 11, first_sunday_november
    )
    offset = timezone(timedelta(hours=-4 if daylight else -5))
    return datetime.combine(day, time(hour), tzinfo=offset).astimezone(timezone.utc)


def timeframe_duration(timeframe: Timeframe) -> timedelta:
    """Return the fixed duration used to identify completed candles."""
    return timedelta(seconds=_TIMEFRAME_INTERVAL_SECONDS[Timeframe(timeframe)])


def elapsed_market_time(start: datetime, end: datetime) -> timedelta:
    """Measure elapsed FX/spot-metal trading time, excluding the weekend close.

    The market is treated as closed from Friday 17:00 through Sunday 17:00
    America/New_York time. Daily holiday calendars are not modeled.
    """
    start_utc = _utc_datetime(start, "start")
    end_utc = _utc_datetime(end, "end")
    if end_utc <= start_utc:
        return timedelta(0)

    elapsed = end_utc - start_utc
    first_local_day = start_utc.date() - timedelta(days=2)
    last_local_day = end_utc.date() + timedelta(days=1)
    day = first_local_day
    closed = timedelta(0)
    while day <= last_local_day:
        if day.weekday() == 4:
            reopen_day = day + timedelta(days=2)
            close_utc = _new_york_market_time_to_utc(day, 17)
            reopen_utc = _new_york_market_time_to_utc(reopen_day, 17)
            overlap_start = max(start_utc, close_utc)
            overlap_end = min(end_utc, reopen_utc)
            if overlap_end > overlap_start:
                closed += overlap_end - overlap_start
        day += timedelta(days=1)
    return elapsed - closed


class InvalidMarketDataError(ValueError):
    """Raised when a provider returns candles outside the service contract."""


class MarketDataLimitError(ValueError):
    """Raised when a request exceeds a configured candle or date-range bound."""


class UnsupportedTimeframeError(ValueError):
    """Raised when a timeframe is not supported by the configured provider."""


class RetrievalStatus(str, Enum):
    """Outcome of a market-data retrieval."""

    SUCCESS = "success"
    EMPTY = "empty"
    STALE = "stale"


@dataclass(frozen=True)
class MarketDataResult:
    candles: tuple[MarketCandle, ...]
    source: str
    status: RetrievalStatus
    retrieved_at: datetime


def _utc_datetime(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{field} must be a datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


class MarketDataService:
    """Validate requests and normalize read-only provider results.

    ``stale_after`` applies after the newest candle has completed; historical,
    delayed, and live candles are all classified stale by age. Forming candles
    are excluded. Freshness pauses over the standard Friday-to-Sunday New York
    market closure. Weekday holidays and early closures are not modelled, so a
    valid market holiday gap can be reported as stale.
    ``max_candles`` bounds both an explicit result limit and the timeframe slots
    in the requested interval before the provider is called. ``max_date_range``
    independently bounds the elapsed request interval.
    """

    DEFAULT_MAX_CANDLES = 1000
    DEFAULT_MAX_DATE_RANGE = timedelta(days=30)

    def __init__(
        self,
        provider: MarketDataProvider,
        catalogue: InstrumentCatalogue | None = None,
        stale_after: timedelta = timedelta(minutes=5),
        clock: Callable[[], datetime] | None = None,
        max_candles: int = DEFAULT_MAX_CANDLES,
        max_date_range: timedelta = DEFAULT_MAX_DATE_RANGE,
    ) -> None:
        if not isinstance(provider.provider_code, str) or not provider.provider_code.strip():
            raise ValueError("provider_code must be a non-empty string")
        if not isinstance(stale_after, timedelta) or stale_after <= timedelta(0):
            raise ValueError("stale_after must be a positive timedelta")
        if type(max_candles) is not int or max_candles <= 0:
            raise ValueError("max_candles must be a positive integer")
        if (
            not isinstance(max_date_range, timedelta)
            or max_date_range <= timedelta(0)
        ):
            raise ValueError("max_date_range must be a positive timedelta")

        self._provider = provider
        self._catalogue = catalogue
        self._stale_after = stale_after
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._max_candles = max_candles
        self._max_date_range = max_date_range
        try:
            self._provider_claims_continuous_data = (
                provider.provides_continuous_data
            )
            provider_timeframes = provider.supported_timeframes
        except AttributeError as error:
            raise ValueError(
                "provider must declare supported_timeframes and "
                "provides_continuous_data"
            ) from error
        if not isinstance(self._provider_claims_continuous_data, bool):
            raise ValueError("provider provides_continuous_data must be a boolean")
        try:
            self._supported_timeframes = frozenset(
                Timeframe(timeframe) for timeframe in provider_timeframes
            )
        except (TypeError, ValueError):
            raise ValueError(
                "provider supported_timeframes must contain supported intervals"
            ) from None
        if not self._supported_timeframes:
            raise ValueError("provider supported_timeframes must not be empty")

    @property
    def catalogue(self) -> InstrumentCatalogue | None:
        """Return the explicitly injected instrument catalogue, if any."""
        return self._catalogue

    @property
    def max_candles(self) -> int:
        """Return the maximum candle count accepted per request."""
        return self._max_candles

    @property
    def max_date_range(self) -> timedelta:
        """Return the maximum elapsed date range accepted per request."""
        return self._max_date_range

    def get_historical_candles(
        self,
        instrument: str | Instrument,
        timeframe: Timeframe | str,
        start: datetime,
        end: datetime,
        limit: int | None = None,
    ) -> MarketDataResult:
        """Retrieve and validate historical candles for a supported request."""
        requested_symbol = (
            instrument.symbol if isinstance(instrument, Instrument) else instrument
        )
        if self._catalogue is None:
            supported_instrument = get_instrument_by_symbol(requested_symbol)
        else:
            supported_instrument = self._catalogue.get_by_symbol(requested_symbol)

        if not supported_instrument.enabled:
            raise ValueError(f"instrument is disabled: {supported_instrument.symbol}")

        try:
            requested_timeframe = Timeframe(timeframe)
        except (TypeError, ValueError):
            raise UnsupportedTimeframeError(
                f"unsupported timeframe: {timeframe}"
            ) from None
        if requested_timeframe not in SUPPORTED_TIMEFRAMES:
            raise UnsupportedTimeframeError(
                f"unsupported timeframe: {timeframe}"
            )
        if requested_timeframe not in self._supported_timeframes:
            raise UnsupportedTimeframeError(
                f"timeframe {requested_timeframe.value} is not supported "
                "by the configured provider"
            )

        start_utc = _utc_datetime(start, "start")
        end_utc = _utc_datetime(end, "end")
        if end_utc < start_utc:
            raise ValueError("end must be on or after start")
        if end_utc - start_utc > self._max_date_range:
            raise MarketDataLimitError(
                "requested date range must not exceed "
                f"{self._max_date_range}"
            )
        if limit is not None and (type(limit) is not int or limit <= 0):
            raise ValueError("limit must be a positive integer")
        if limit is not None and limit > self._max_candles:
            raise MarketDataLimitError(
                f"limit must not exceed {self._max_candles}"
            )

        interval_seconds = _TIMEFRAME_INTERVAL_SECONDS[requested_timeframe]
        interval_microseconds = interval_seconds * 1_000_000
        start_microseconds = self._microseconds_since_epoch(start_utc)
        end_microseconds = self._microseconds_since_epoch(end_utc)
        first_index = -(
            (-start_microseconds) // interval_microseconds
        )
        last_index = end_microseconds // interval_microseconds
        requested_candles = max(0, last_index - first_index + 1)
        if requested_candles > self._max_candles:
            raise MarketDataLimitError(
                "requested date range exceeds "
                f"{self._max_candles} candle intervals"
            )

        response = self._provider.get_historical_candles(
            symbol=supported_instrument.symbol,
            timeframe=requested_timeframe,
            start=start_utc,
            end=end_utc,
            limit=limit,
        )
        retrieved_at = _utc_datetime(self._clock(), "clock result")

        if not isinstance(response, Sequence):
            raise InvalidMarketDataError(
                "provider response must be a sequence of MarketCandle values"
            )
        maximum_response_candles = min(
            self._max_candles,
            requested_candles,
            limit if limit is not None else self._max_candles,
        )
        if len(response) > maximum_response_candles:
            raise InvalidMarketDataError(
                "provider returned more candles than the request allows"
            )

        candles = tuple(
            self._validate_candle(
                candle,
                symbol=supported_instrument.symbol,
                timeframe=requested_timeframe,
                start=start_utc,
                end=end_utc,
                retrieved_at=retrieved_at,
            )
            for candle in response
        )
        self._validate_candle_sequence(
            candles,
            timeframe=requested_timeframe,
            require_continuity=self._provider_claims_continuous_data,
        )

        interval = timeframe_duration(requested_timeframe)
        candles = tuple(
            candle
            for candle in candles
            if candle.timestamp + interval <= retrieved_at
        )

        if not candles:
            status = RetrievalStatus.EMPTY
        else:
            newest_candle_close = candles[-1].timestamp + interval
            maximum_age = interval + self._stale_after
            if elapsed_market_time(newest_candle_close, retrieved_at) > maximum_age:
                status = RetrievalStatus.STALE
            else:
                status = RetrievalStatus.SUCCESS

        return MarketDataResult(
            candles=candles,
            source=self._provider.provider_code,
            status=status,
            retrieved_at=retrieved_at,
        )

    @staticmethod
    def _validate_candle_sequence(
        candles: tuple[MarketCandle, ...],
        *,
        timeframe: Timeframe,
        require_continuity: bool,
    ) -> None:
        interval = timedelta(seconds=_TIMEFRAME_INTERVAL_SECONDS[timeframe])
        seen_timestamps: set[datetime] = set()
        previous_timestamp = None

        for candle in candles:
            timestamp = candle.timestamp
            if timestamp in seen_timestamps:
                raise InvalidMarketDataError(
                    "provider returned duplicate candle timestamps"
                )
            if previous_timestamp is not None:
                if timestamp < previous_timestamp:
                    raise InvalidMarketDataError(
                        "provider candles must be chronologically ordered"
                    )
                if require_continuity:
                    elapsed = timestamp - previous_timestamp
                    if elapsed > interval:
                        raise InvalidMarketDataError(
                            "provider claimed continuous data but omitted "
                            "one or more candle intervals"
                        )
                    if elapsed < interval:
                        raise InvalidMarketDataError(
                            "provider claimed continuous data but returned "
                            "overlapping candle intervals"
                        )

            seen_timestamps.add(timestamp)
            previous_timestamp = timestamp

    @staticmethod
    def _microseconds_since_epoch(value: datetime) -> int:
        elapsed = value - _EPOCH
        return (
            (elapsed.days * 86_400 + elapsed.seconds) * 1_000_000
            + elapsed.microseconds
        )

    @staticmethod
    def _validate_candle(
        candle: object,
        *,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        retrieved_at: datetime,
    ) -> MarketCandle:
        if not isinstance(candle, MarketCandle):
            raise InvalidMarketDataError(
                "provider returned a value that is not a MarketCandle"
            )

        try:
            validated = MarketCandle(
                symbol=candle.symbol,
                timeframe=candle.timeframe,
                timestamp=candle.timestamp,
                open=candle.open,
                high=candle.high,
                low=candle.low,
                close=candle.close,
                volume=candle.volume,
                source=candle.source,
                data_status=candle.data_status,
            )
        except (TypeError, ValueError) as error:
            raise InvalidMarketDataError(
                f"provider returned an invalid candle: {error}"
            ) from error

        if validated.symbol != symbol:
            raise InvalidMarketDataError(
                f"provider returned a candle for {validated.symbol}, expected {symbol}"
            )
        if validated.timeframe is not timeframe:
            raise InvalidMarketDataError(
                f"provider returned timeframe {validated.timeframe.value}, "
                f"expected {timeframe.value}"
            )
        if not start <= validated.timestamp <= end:
            raise InvalidMarketDataError(
                "provider returned a candle outside the requested time range"
            )
        if validated.timestamp > retrieved_at:
            raise InvalidMarketDataError(
                "provider returned a candle timestamp in the future"
            )

        return validated
