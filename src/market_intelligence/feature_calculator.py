"""Provider-independent calculations over validated market candles."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from enum import Enum

from src.market_intelligence.instruments import (
    SUPPORTED_TIMEFRAMES,
    Instrument,
    InstrumentCatalogue,
    get_instrument_by_symbol,
)
from src.market_intelligence.market_data_service import (
    MarketDataResult,
    RetrievalStatus,
)
from src.market_intelligence.providers import DataStatus, MarketCandle, Timeframe


class FeatureStatus(str, Enum):
    AVAILABLE = "available"
    INSUFFICIENT_HISTORY = "insufficient_history"
    UNDEFINED = "undefined"
    STALE = "stale"


@dataclass(frozen=True)
class FeatureValue:
    value: Decimal | None
    status: FeatureStatus
    required_candles: int
    available_candles: int


@dataclass(frozen=True)
class WickFeatures:
    upper_wick: Decimal | None
    lower_wick: Decimal | None
    body: Decimal | None
    candle_range: Decimal | None
    upper_wick_ratio: Decimal | None
    lower_wick_ratio: Decimal | None
    body_ratio: Decimal | None
    status: FeatureStatus


@dataclass(frozen=True)
class DataQuality:
    retrieval_status: RetrievalStatus
    source: str
    candle_count: int
    data_statuses: tuple[DataStatus, ...]


@dataclass(frozen=True)
class FeatureSet:
    symbol: str
    timeframe: Timeframe
    as_of: datetime | None
    retrieved_at: datetime
    rsi: FeatureValue
    wick: WickFeatures
    quality: DataQuality
    latest_close: Decimal | None = None
    atr_14: Decimal | None = None


class FeatureCalculator:
    """Calculate features in a fixed 28-digit, half-even Decimal context.

    Retrieval status is authoritative: stale results expose no feature values,
    while empty results report insufficient history. The market-data service
    determines freshness and removes incomplete candles before calculation.
    """

    RSI_PERIOD = 14
    RSI_REQUIRED_CANDLES = RSI_PERIOD + 1
    WICK_REQUIRED_CANDLES = 1
    DECIMAL_PRECISION = 28

    def __init__(self, catalogue: InstrumentCatalogue | None = None) -> None:
        self._catalogue = catalogue

    @property
    def catalogue(self) -> InstrumentCatalogue | None:
        """Return the explicitly injected instrument catalogue, if any."""
        return self._catalogue

    def calculate(
        self,
        market_data: MarketDataResult,
        *,
        instrument: Instrument,
        timeframe: Timeframe,
    ) -> FeatureSet:
        """Calculate features for a validated market-data result.

        Candle ordering is validated as supplied. The calculator never sorts
        or mutates the input candles.
        """
        if not isinstance(instrument, Instrument):
            raise TypeError("instrument must be an Instrument")

        try:
            supported_instrument = (
                self._catalogue.get_by_symbol(instrument.symbol)
                if self._catalogue is not None
                else get_instrument_by_symbol(instrument.symbol)
            )
        except KeyError:
            raise ValueError(
                f"unsupported instrument: {instrument.symbol}"
            ) from None

        if not instrument.enabled or not supported_instrument.enabled:
            raise ValueError(f"instrument is disabled: {instrument.symbol}")

        try:
            requested_timeframe = Timeframe(timeframe)
        except (TypeError, ValueError):
            raise ValueError(f"unsupported timeframe: {timeframe}") from None
        if requested_timeframe not in SUPPORTED_TIMEFRAMES:
            raise ValueError(f"unsupported timeframe: {timeframe}")

        candles = market_data.candles
        self._validate_candles(
            candles,
            symbol=supported_instrument.symbol,
            timeframe=requested_timeframe,
        )

        if (
            market_data.status is RetrievalStatus.EMPTY
            and candles
        ):
            raise ValueError("EMPTY retrieval result must not contain candles")

        if market_data.status is RetrievalStatus.STALE:
            rsi = FeatureValue(
                value=None,
                status=FeatureStatus.STALE,
                required_candles=self.RSI_REQUIRED_CANDLES,
                available_candles=len(candles),
            )
            wick = self._unavailable_wick(FeatureStatus.STALE)
        elif market_data.status is RetrievalStatus.EMPTY:
            rsi = FeatureValue(
                value=None,
                status=FeatureStatus.INSUFFICIENT_HISTORY,
                required_candles=self.RSI_REQUIRED_CANDLES,
                available_candles=0,
            )
            wick = self._unavailable_wick(
                FeatureStatus.INSUFFICIENT_HISTORY
            )
        else:
            rsi = self._calculate_rsi(candles)
            wick = self._calculate_wick_features(candles)

        return FeatureSet(
            symbol=supported_instrument.symbol,
            timeframe=requested_timeframe,
            as_of=candles[-1].timestamp if candles else None,
            retrieved_at=market_data.retrieved_at,
            rsi=rsi,
            wick=wick,
            quality=DataQuality(
                retrieval_status=market_data.status,
                source=market_data.source,
                candle_count=len(candles),
                data_statuses=tuple(candle.data_status for candle in candles),
            ),
            latest_close=candles[-1].close if candles else None,
            atr_14=self._calculate_atr_14(candles),
        )

    @staticmethod
    def _calculate_atr_14(candles: tuple[MarketCandle, ...]) -> Decimal | None:
        """Return the mean of the latest 14 true ranges, or None if unavailable."""
        if len(candles) < 15:
            return None
        with localcontext(
            Context(
                prec=FeatureCalculator.DECIMAL_PRECISION,
                rounding=ROUND_HALF_EVEN,
            )
        ):
            true_ranges = []
            for index in range(len(candles) - 14, len(candles)):
                candle = candles[index]
                previous_close = candles[index - 1].close
                true_ranges.append(
                    max(
                        candle.high - candle.low,
                        abs(candle.high - previous_close),
                        abs(candle.low - previous_close),
                    )
                )
            return sum(true_ranges, Decimal(0)) / Decimal(14)

    @staticmethod
    def _unavailable_wick(status: FeatureStatus) -> WickFeatures:
        return WickFeatures(
            upper_wick=None,
            lower_wick=None,
            body=None,
            candle_range=None,
            upper_wick_ratio=None,
            lower_wick_ratio=None,
            body_ratio=None,
            status=status,
        )

    @staticmethod
    def _validate_candles(
        candles: tuple[MarketCandle, ...],
        *,
        symbol: str,
        timeframe: Timeframe,
    ) -> None:
        previous_timestamp = None

        for candle in candles:
            if not isinstance(candle, MarketCandle):
                raise ValueError("all candles must be MarketCandle instances")
            if candle.symbol != symbol:
                raise ValueError(
                    f"mixed symbols: expected {symbol}, got {candle.symbol}"
                )
            if candle.timeframe is not timeframe:
                raise ValueError(
                    "mixed timeframes: expected "
                    f"{timeframe.value}, got {candle.timeframe.value}"
                )

            if previous_timestamp is not None:
                if candle.timestamp == previous_timestamp:
                    raise ValueError("duplicate candle timestamps are not allowed")
                if candle.timestamp < previous_timestamp:
                    raise ValueError("candles must be in timestamp order")

            previous_timestamp = candle.timestamp

    def _calculate_rsi(
        self,
        candles: tuple[MarketCandle, ...],
    ) -> FeatureValue:
        candle_count = len(candles)
        if candle_count < self.RSI_REQUIRED_CANDLES:
            return FeatureValue(
                value=None,
                status=FeatureStatus.INSUFFICIENT_HISTORY,
                required_candles=self.RSI_REQUIRED_CANDLES,
                available_candles=candle_count,
            )

        with localcontext(
            Context(
                prec=self.DECIMAL_PRECISION,
                rounding=ROUND_HALF_EVEN,
            )
        ):
            closes = [candle.close for candle in candles]
            changes = [
                closes[index] - closes[index - 1]
                for index in range(1, len(closes))
            ]
            gains = [max(change, Decimal(0)) for change in changes]
            losses = [max(-change, Decimal(0)) for change in changes]
            period = Decimal(self.RSI_PERIOD)
            average_gain = sum(gains[:self.RSI_PERIOD], Decimal(0)) / period
            average_loss = sum(losses[:self.RSI_PERIOD], Decimal(0)) / period

            for gain, loss in zip(
                gains[self.RSI_PERIOD:],
                losses[self.RSI_PERIOD:],
            ):
                average_gain = (
                    average_gain * Decimal(self.RSI_PERIOD - 1) + gain
                ) / period
                average_loss = (
                    average_loss * Decimal(self.RSI_PERIOD - 1) + loss
                ) / period

            if average_gain == 0 and average_loss == 0:
                rsi = Decimal("50")
            elif average_loss == 0:
                rsi = Decimal("100")
            elif average_gain == 0:
                rsi = Decimal("0")
            else:
                relative_strength = average_gain / average_loss
                rsi = Decimal("100") - (
                    Decimal("100") / (Decimal(1) + relative_strength)
                )

        return FeatureValue(
            value=rsi,
            status=FeatureStatus.AVAILABLE,
            required_candles=self.RSI_REQUIRED_CANDLES,
            available_candles=candle_count,
        )

    @staticmethod
    def _calculate_wick_features(
        candles: tuple[MarketCandle, ...],
    ) -> WickFeatures:
        if not candles:
            return WickFeatures(
                upper_wick=None,
                lower_wick=None,
                body=None,
                candle_range=None,
                upper_wick_ratio=None,
                lower_wick_ratio=None,
                body_ratio=None,
                status=FeatureStatus.INSUFFICIENT_HISTORY,
            )

        candle = candles[-1]
        with localcontext(
            Context(
                prec=FeatureCalculator.DECIMAL_PRECISION,
                rounding=ROUND_HALF_EVEN,
            )
        ):
            upper_wick = candle.high - max(candle.open, candle.close)
            lower_wick = min(candle.open, candle.close) - candle.low
            body = abs(candle.close - candle.open)
            candle_range = candle.high - candle.low

            if candle_range == 0:
                return WickFeatures(
                    upper_wick=upper_wick,
                    lower_wick=lower_wick,
                    body=body,
                    candle_range=candle_range,
                    upper_wick_ratio=None,
                    lower_wick_ratio=None,
                    body_ratio=None,
                    status=FeatureStatus.UNDEFINED,
                )

            upper_wick_ratio = upper_wick / candle_range
            lower_wick_ratio = lower_wick / candle_range
            body_ratio = body / candle_range

        return WickFeatures(
            upper_wick=upper_wick,
            lower_wick=lower_wick,
            body=body,
            candle_range=candle_range,
            upper_wick_ratio=upper_wick_ratio,
            lower_wick_ratio=lower_wick_ratio,
            body_ratio=body_ratio,
            status=FeatureStatus.AVAILABLE,
        )
