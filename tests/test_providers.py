from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    MarketDataProvider,
    Timeframe,
)


UTC = timezone.utc
START = datetime(2026, 1, 1, tzinfo=UTC)
END = START + timedelta(days=1)


def candle(**overrides):
    values = {
        "symbol": "EUR/USD",
        "timeframe": Timeframe.HOUR_1,
        "timestamp": START,
        "open": 1.1,
        "high": 1.2,
        "low": 1.0,
        "close": 1.15,
        "volume": 100,
        "source": "fixture",
        "data_status": DataStatus.HISTORICAL,
    }
    values.update(overrides)
    return MarketCandle(**values)


def test_market_candle_normalizes_numbers_and_timestamp():
    local_timestamp = datetime(
        2026, 1, 1, 3, tzinfo=timezone(timedelta(hours=3))
    )
    result = candle(timestamp=local_timestamp)

    assert result.symbol == "EUR/USD"
    assert result.timeframe is Timeframe.HOUR_1
    assert result.timestamp == START
    assert result.timestamp.tzinfo is UTC
    assert result.open == Decimal("1.1")
    assert result.volume == Decimal("100")
    assert result.data_status is DataStatus.HISTORICAL


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("open", float("nan")),
        ("high", float("inf")),
        ("low", float("-inf")),
        ("close", "1.15"),
        ("volume", float("nan")),
        ("volume", -1),
        ("open", True),
    ],
)
def test_market_candle_rejects_invalid_numeric_values(field, value):
    with pytest.raises(ValueError):
        candle(**{field: value})


@pytest.mark.parametrize(
    "values",
    [
        {"low": 1.12},
        {"high": 1.14},
        {"low": 1.3, "high": 1.2},
    ],
)
def test_market_candle_rejects_inconsistent_ohlc(values):
    with pytest.raises(ValueError):
        candle(**values)


def test_market_candle_rejects_naive_timestamp():
    with pytest.raises(ValueError, match="timezone-aware"):
        candle(timestamp=datetime(2026, 1, 1))


def test_market_candle_rejects_unknown_status():
    with pytest.raises(ValueError, match="data_status"):
        candle(data_status="unknown")


class FixtureProvider:
    provider_code = "fixture"
    provides_continuous_data = False
    supported_timeframes = tuple(Timeframe)

    def __init__(self, candles):
        self.candles = candles

    def get_historical_candles(
        self,
        symbol,
        timeframe,
        start,
        end,
        limit=None,
    ):
        matches = [
            item for item in self.candles
            if item.symbol == symbol
            and item.timeframe == timeframe
            and start <= item.timestamp <= end
        ]
        return matches[:limit] if limit is not None else matches


def test_market_data_provider_contract_is_read_only_and_returns_candles():
    expected = candle()
    provider = FixtureProvider([expected])

    assert isinstance(provider, MarketDataProvider)
    assert provider.provider_code == "fixture"
    assert provider.get_historical_candles(
        "EUR/USD",
        Timeframe.HOUR_1,
        START,
        END,
    ) == [expected]
    assert not hasattr(provider, "place_order")
