from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.market_intelligence.providers import Candle, Instrument, Timeframe, validate_candle_series


def candle(at, o="100", h="102", l="99", c="101", volume=None):
    return Candle(at, Decimal(o), Decimal(h), Decimal(l), Decimal(c),
                  Decimal(volume) if volume is not None else None)


def test_symbol_is_canonicalized():
    assert Instrument(" xau-usd ").symbol == "XAU/USD"


@pytest.mark.parametrize("symbol", ["XAU", "/USD", "XAU/", "XAU/USD/EUR", ""])
def test_invalid_symbol_rejected(symbol):
    with pytest.raises(ValueError):
        Instrument(symbol)


def test_timeframe_enum():
    assert Timeframe.H1.value == "1h"


def test_candle_timestamp_normalized_to_utc():
    local = timezone(timedelta(hours=3))
    item = candle(datetime(2026, 1, 1, 12, tzinfo=local))
    assert item.timestamp.hour == 9
    assert item.timestamp.utcoffset() == timedelta(0)


def test_naive_timestamp_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        candle(datetime(2026, 1, 1))


@pytest.mark.parametrize("values", [
    ("0", "102", "99", "101"),
    ("100", "99", "98", "99"),
    ("100", "102", "101", "101"),
    ("100", "102", "99", "0"),
])
def test_invalid_ohlc_rejected(values):
    with pytest.raises(ValueError):
        candle(datetime(2026, 1, 1, tzinfo=timezone.utc), *values)


def test_non_finite_prices_rejected():
    with pytest.raises(ValueError):
        candle(datetime(2026, 1, 1, tzinfo=timezone.utc), "NaN", "102", "99", "101")


def test_negative_volume_rejected():
    with pytest.raises(ValueError):
        candle(datetime(2026, 1, 1, tzinfo=timezone.utc), volume="-1")


def test_valid_series_and_range():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    items = [candle(start), candle(start + timedelta(minutes=1))]
    assert len(validate_candle_series(items, start=start, end=start + timedelta(minutes=2))) == 2


def test_duplicate_and_out_of_order_candles_rejected():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="chronological"):
        validate_candle_series([candle(start), candle(start)])
    with pytest.raises(ValueError, match="chronological"):
        validate_candle_series([candle(start + timedelta(minutes=1)), candle(start)])


def test_out_of_range_and_gap_rejected():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="precedes"):
        validate_candle_series([candle(start - timedelta(seconds=1))], start=start)
    with pytest.raises(ValueError, match="gap"):
        validate_candle_series(
            [candle(start), candle(start + timedelta(minutes=5))],
            max_gap_seconds=60,
        )


def test_invalid_range_and_gap_configuration_rejected():
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="earlier"):
        validate_candle_series([], start=start, end=start)
    with pytest.raises(ValueError, match="positive"):
        validate_candle_series([], max_gap_seconds=0)
