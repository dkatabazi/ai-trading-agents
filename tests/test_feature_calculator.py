from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext

import pytest

from src.market_intelligence.feature_calculator import (
    FeatureCalculator,
    FeatureStatus,
)
from src.market_intelligence.instruments import (
    INSTRUMENTS,
    Instrument,
    InstrumentCatalogue,
    InstrumentCategory,
)
from src.market_intelligence.market_data_service import (
    MarketDataResult,
    RetrievalStatus,
)
from src.market_intelligence.providers import DataStatus, MarketCandle, Timeframe


UTC = timezone.utc
BASE_TIME = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
INSTRUMENT = INSTRUMENTS[0]
TIMEFRAME = Timeframe.MINUTE_5


def candle(
    timestamp=BASE_TIME,
    *,
    symbol=INSTRUMENT.symbol,
    timeframe=TIMEFRAME,
    open_price=Decimal("10"),
    high=Decimal("12"),
    low=Decimal("9"),
    close=Decimal("11"),
    data_status=DataStatus.HISTORICAL,
):
    return MarketCandle(
        symbol=symbol,
        timeframe=timeframe,
        timestamp=timestamp,
        open=open_price,
        high=high,
        low=low,
        close=close,
        volume=None,
        source="fixture",
        data_status=data_status,
    )


def make_result(candles, status=RetrievalStatus.SUCCESS):
    return MarketDataResult(
        candles=tuple(candles),
        source="fixture",
        status=status,
        retrieved_at=BASE_TIME,
    )


def candles_from_closes(closes, *, start=BASE_TIME, data_status=DataStatus.HISTORICAL):
    result = []
    previous_close = Decimal(str(closes[0]))

    for index, value in enumerate(closes):
        close = Decimal(str(value))
        result.append(
            candle(
                timestamp=start + timedelta(minutes=5 * index),
                open_price=previous_close,
                high=max(previous_close, close),
                low=min(previous_close, close),
                close=close,
                data_status=data_status,
            )
        )
        previous_close = close

    return tuple(result)


def calculate(candles, status=RetrievalStatus.SUCCESS):
    return FeatureCalculator().calculate(
        make_result(candles, status),
        instrument=INSTRUMENT,
        timeframe=TIMEFRAME,
    )


def test_rsi_requires_fifteen_closing_prices():
    result = calculate(candles_from_closes(range(100, 114)))

    assert result.rsi.value is None
    assert result.rsi.status is FeatureStatus.INSUFFICIENT_HISTORY
    assert result.rsi.required_candles == 15
    assert result.rsi.available_candles == 14


def test_rsi_of_flat_sequence_is_fifty():
    result = calculate(candles_from_closes([Decimal("10")] * 15))

    assert result.rsi.value == Decimal("50")
    assert result.rsi.status is FeatureStatus.AVAILABLE


def test_rsi_of_all_gains_is_one_hundred():
    result = calculate(candles_from_closes(range(100, 115)))

    assert result.rsi.value == Decimal("100")


def test_rsi_of_all_losses_is_zero():
    result = calculate(candles_from_closes(range(115, 100, -1)))

    assert result.rsi.value == Decimal("0")


def test_rsi_uses_wilder_smoothing_after_initial_period():
    closes = [100]
    closes.extend(range(101, 108))
    closes.extend(range(106, 99, -1))
    closes.append(101)

    result = calculate(candles_from_closes(closes))

    assert result.rsi.value == Decimal(
        "53.57142857142857142857142857"
    )


def test_rsi_applies_wilder_smoothing_to_multiple_post_seed_changes():
    closes = [100]
    closes.extend(range(101, 108))
    closes.extend(range(106, 99, -1))
    closes.extend([101, 102, 101])

    result = calculate(candles_from_closes(closes))

    assert result.rsi.value == Decimal("52.82434402332361516034985421")


def test_one_candle_produces_decimal_wick_features_with_insufficient_rsi():
    source_candle = candle(
        open_price=Decimal("10"),
        high=Decimal("15"),
        low=Decimal("8"),
        close=Decimal("12"),
    )

    result = calculate([source_candle])

    assert result.rsi.value is None
    assert result.rsi.status is FeatureStatus.INSUFFICIENT_HISTORY
    assert result.wick.status is FeatureStatus.AVAILABLE
    assert result.wick.upper_wick == Decimal("3")
    assert result.wick.lower_wick == Decimal("2")
    assert result.wick.body == Decimal("2")
    assert result.wick.candle_range == Decimal("7")
    assert result.wick.upper_wick_ratio == Decimal(3) / Decimal(7)
    assert result.wick.lower_wick_ratio == Decimal(2) / Decimal(7)
    assert result.wick.body_ratio == Decimal(2) / Decimal(7)


def test_zero_range_candle_has_no_wick_ratios():
    result = calculate([
        candle(
            open_price=Decimal("10"),
            high=Decimal("10"),
            low=Decimal("10"),
            close=Decimal("10"),
        )
    ])

    assert result.wick.status is FeatureStatus.UNDEFINED
    assert result.wick.upper_wick == Decimal("0")
    assert result.wick.lower_wick == Decimal("0")
    assert result.wick.body == Decimal("0")
    assert result.wick.candle_range == Decimal("0")
    assert result.wick.upper_wick_ratio is None
    assert result.wick.lower_wick_ratio is None
    assert result.wick.body_ratio is None


def test_empty_result_preserves_status_and_reports_insufficient_history():
    result = calculate([], status=RetrievalStatus.EMPTY)

    assert result.as_of is None
    assert result.rsi.value is None
    assert result.rsi.status is FeatureStatus.INSUFFICIENT_HISTORY
    assert result.wick.status is FeatureStatus.INSUFFICIENT_HISTORY
    assert result.quality.retrieval_status is RetrievalStatus.EMPTY
    assert result.quality.candle_count == 0
    assert result.quality.data_statuses == ()
    assert result.wick.upper_wick is None
    assert result.wick.lower_wick is None
    assert result.wick.body is None
    assert result.wick.candle_range is None


def test_data_statuses_and_stale_retrieval_status_are_preserved():
    candles = [
        candle(
            timestamp=BASE_TIME - timedelta(days=180),
            data_status=DataStatus.HISTORICAL,
        ),
        candle(
            timestamp=BASE_TIME - timedelta(minutes=5),
            data_status=DataStatus.DELAYED,
        ),
    ]

    result = calculate(candles, status=RetrievalStatus.STALE)

    assert result.quality.retrieval_status is RetrievalStatus.STALE
    assert result.quality.data_statuses == (
        DataStatus.HISTORICAL,
        DataStatus.DELAYED,
    )
    assert result.as_of == candles[-1].timestamp
    assert result.retrieved_at == BASE_TIME
    assert result.as_of != result.retrieved_at
    assert result.rsi.value is None
    assert result.rsi.status is FeatureStatus.STALE
    assert result.wick.status is FeatureStatus.STALE
    assert result.wick.upper_wick is None
    assert result.wick.lower_wick is None
    assert result.wick.body is None
    assert result.wick.candle_range is None


def test_empty_result_with_candles_is_rejected():
    with pytest.raises(ValueError, match="EMPTY retrieval result"):
        calculate([candle()], status=RetrievalStatus.EMPTY)


def test_custom_catalogue_can_supply_an_enabled_instrument():
    instrument = Instrument(
        symbol="TST/USD",
        display_name="Test / US Dollar",
        category=InstrumentCategory.FOREX,
        base_currency="TST",
        quote_currency="USD",
    )
    calculator = FeatureCalculator(
        catalogue=InstrumentCatalogue([instrument])
    )

    result = calculator.calculate(
        make_result([]),
        instrument=instrument,
        timeframe=TIMEFRAME,
    )

    assert result.symbol == "TST/USD"


def test_disabled_supplied_instrument_is_rejected():
    disabled_instrument = Instrument(
        symbol=INSTRUMENT.symbol,
        display_name=INSTRUMENT.display_name,
        category=INSTRUMENT.category,
        base_currency=INSTRUMENT.base_currency,
        quote_currency=INSTRUMENT.quote_currency,
        enabled=False,
    )

    with pytest.raises(ValueError, match="instrument is disabled"):
        FeatureCalculator().calculate(
            make_result([]),
            instrument=disabled_instrument,
            timeframe=TIMEFRAME,
        )


def test_instrument_disabled_in_custom_catalogue_is_rejected():
    disabled_instrument = Instrument(
        symbol="TST/USD",
        display_name="Test / US Dollar",
        category=InstrumentCategory.FOREX,
        base_currency="TST",
        quote_currency="USD",
        enabled=False,
    )

    with pytest.raises(ValueError, match="instrument is disabled"):
        FeatureCalculator(
            catalogue=InstrumentCatalogue([disabled_instrument])
        ).calculate(
            make_result([]),
            instrument=disabled_instrument,
            timeframe=TIMEFRAME,
        )


def test_feature_arithmetic_is_independent_of_ambient_decimal_precision():
    candles = list(candles_from_closes(range(100, 115)))
    candles[-1] = candle(
        timestamp=candles[-1].timestamp,
        open_price=Decimal("100000"),
        high=Decimal("100000"),
        low=Decimal("1"),
        close=Decimal("99999"),
    )

    expected = calculate(candles)
    with localcontext() as context:
        context.prec = 3
        actual = calculate(candles)

    assert actual == expected
    assert actual.wick.lower_wick == Decimal("99998")
    assert actual.wick.candle_range == Decimal("99999")


@pytest.mark.parametrize(
    ("candles", "message"),
    [
        (
            [
                candle(),
                candle(
                    timestamp=BASE_TIME + timedelta(minutes=5),
                    symbol="GBP/USD",
                ),
            ],
            "mixed symbols",
        ),
        (
            [
                candle(),
                candle(
                    timestamp=BASE_TIME + timedelta(minutes=5),
                    timeframe=Timeframe.HOUR_1,
                ),
            ],
            "mixed timeframes",
        ),
        (
            [candle(), candle()],
            "duplicate candle timestamps",
        ),
        (
            [
                candle(timestamp=BASE_TIME + timedelta(minutes=5)),
                candle(),
            ],
            "timestamp order",
        ),
    ],
)
def test_calculator_rejects_mixed_or_unordered_candles(candles, message):
    with pytest.raises(ValueError, match=message):
        calculate(candles)


def test_calculation_does_not_mutate_or_rewrite_original_candles():
    original = list(candles_from_closes(range(100, 115)))
    original_objects = tuple(original)
    original_values = tuple(
        (
            item.timestamp,
            item.open,
            item.high,
            item.low,
            item.close,
            item.data_status,
        )
        for item in original
    )

    calculate(original)

    assert tuple(original) == original_objects
    assert all(
        actual is expected
        for actual, expected in zip(original, original_objects)
    )
    assert tuple(
        (
            item.timestamp,
            item.open,
            item.high,
            item.low,
            item.close,
            item.data_status,
        )
        for item in original
    ) == original_values
