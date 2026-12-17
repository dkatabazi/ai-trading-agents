from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.market_intelligence.providers import (
    DataStatus,
    MarketDataProvider,
    Timeframe,
)
from src.market_intelligence.synthetic_provider import (
    SyntheticMarketDataProvider,
)


UTC = timezone.utc
START = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
INSTRUMENTS = ("EUR/USD", "XAU/USD")
TIMEFRAMES = (
    Timeframe.MINUTE_1,
    Timeframe.MINUTE_5,
    Timeframe.MINUTE_15,
    Timeframe.HOUR_1,
    Timeframe.HOUR_4,
)


@pytest.mark.parametrize("symbol", INSTRUMENTS)
@pytest.mark.parametrize("timeframe", TIMEFRAMES)
def test_provider_supports_instruments_and_m1_m5(symbol, timeframe):
    interval = timedelta(seconds={
        Timeframe.MINUTE_1: 60,
        Timeframe.MINUTE_5: 300,
        Timeframe.MINUTE_15: 900,
        Timeframe.HOUR_1: 3600,
        Timeframe.HOUR_4: 14400,
    }[timeframe])
    provider = SyntheticMarketDataProvider()

    candles = provider.get_historical_candles(
        symbol,
        timeframe,
        START,
        START + interval * 3,
    )

    assert isinstance(provider, MarketDataProvider)
    assert len(candles) == 4
    assert all(candle.symbol == symbol for candle in candles)
    assert all(candle.timeframe is timeframe for candle in candles)
    assert all(candle.source == "synthetic" for candle in candles)
    assert all(
        candle.data_status is DataStatus.HISTORICAL
        for candle in candles
    )
    assert provider.provides_continuous_data is True
    assert provider.supported_timeframes == frozenset(TIMEFRAMES)


def test_same_seed_and_request_produce_identical_candles():
    request = (
        "EUR/USD",
        Timeframe.MINUTE_1,
        START,
        START + timedelta(minutes=5),
    )

    first = SyntheticMarketDataProvider(seed=7).get_historical_candles(*request)
    second = SyntheticMarketDataProvider(seed=7).get_historical_candles(*request)

    assert first == second


def test_overlapping_requests_reproduce_candles_for_shared_timestamps():
    provider = SyntheticMarketDataProvider()
    first = provider.get_historical_candles(
        "XAU/USD",
        Timeframe.MINUTE_5,
        START,
        START + timedelta(minutes=10),
    )
    second = provider.get_historical_candles(
        "XAU/USD",
        Timeframe.MINUTE_5,
        START + timedelta(minutes=5),
        START + timedelta(minutes=15),
    )

    assert first[1:] == second[:-1]


@pytest.mark.parametrize("symbol", INSTRUMENTS)
@pytest.mark.parametrize("timeframe", TIMEFRAMES)
def test_candles_have_decimal_prices_valid_ohlc_and_utc_order(
    symbol,
    timeframe,
):
    interval = timedelta(seconds={
        Timeframe.MINUTE_1: 60,
        Timeframe.MINUTE_5: 300,
        Timeframe.MINUTE_15: 900,
        Timeframe.HOUR_1: 3600,
        Timeframe.HOUR_4: 14400,
    }[timeframe])
    candles = SyntheticMarketDataProvider().get_historical_candles(
        symbol,
        timeframe,
        START,
        START + interval * 4,
    )

    assert all(
        all(
            isinstance(value, Decimal) and value.is_finite()
            for value in (candle.open, candle.high, candle.low, candle.close)
        )
        for candle in candles
    )
    assert all(
        candle.low <= min(candle.open, candle.close)
        and candle.high >= max(candle.open, candle.close)
        and candle.low <= candle.high
        for candle in candles
    )
    assert all(candle.timestamp.tzinfo is UTC for candle in candles)
    assert [candle.timestamp for candle in candles] == sorted(
        candle.timestamp for candle in candles
    )
    assert all(candle.volume is None for candle in candles)


@pytest.mark.parametrize(
    ("timeframe", "interval"),
    [
        (Timeframe.MINUTE_1, timedelta(minutes=1)),
        (Timeframe.MINUTE_5, timedelta(minutes=5)),
    ],
)
def test_limit_keeps_newest_candles_in_oldest_first_order(timeframe, interval):
    candles = SyntheticMarketDataProvider().get_historical_candles(
        "EUR/USD",
        timeframe,
        START,
        START + interval * 5,
        limit=2,
    )

    assert len(candles) == 2
    assert [candle.timestamp for candle in candles] == [
        START + interval * 4,
        START + interval * 5,
    ]


def test_no_aligned_candles_in_requested_range_returns_empty_tuple():
    candles = SyntheticMarketDataProvider().get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_1,
        START + timedelta(seconds=10),
        START + timedelta(seconds=50),
    )

    assert candles == ()


@pytest.mark.parametrize(
    ("symbol", "timeframe", "start", "end", "limit"),
    [
        ("GBP/USD", Timeframe.MINUTE_1, START, START, None),
        ("EUR/USD", Timeframe.DAY_1, START, START, None),
        ("EUR/USD", Timeframe.MINUTE_1, datetime(2026, 12, 2), START, None),
        (
            "EUR/USD",
            Timeframe.MINUTE_1,
            START + timedelta(minutes=1),
            START,
            None,
        ),
        ("EUR/USD", Timeframe.MINUTE_1, START, START, 0),
        ("EUR/USD", Timeframe.MINUTE_1, START, START, True),
    ],
)
def test_provider_rejects_unsupported_or_invalid_requests(
    symbol,
    timeframe,
    start,
    end,
    limit,
):
    with pytest.raises(ValueError):
        SyntheticMarketDataProvider().get_historical_candles(
            symbol,
            timeframe,
            start,
            end,
            limit=limit,
        )
