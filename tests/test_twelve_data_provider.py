import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

from src.market_intelligence.providers import DataStatus, MarketDataProvider, Timeframe
from src.market_intelligence.twelve_data_provider import (
    TwelveDataProvider,
    TwelveDataProviderError,
)


UTC = timezone.utc
START = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def sample_payload():
    return {
        "meta": {"symbol": "EUR/USD", "interval": "1min"},
        "values": [
            {
                "datetime": "2026-12-02 08:01:00",
                "open": "1.1002",
                "high": "1.1005",
                "low": "1.1001",
                "close": "1.1004",
            },
            {
                "datetime": "2026-12-02 08:00:00",
                "open": "1.1000",
                "high": "1.1003",
                "low": "1.0998",
                "close": "1.1002",
            },
        ],
    }


def test_provider_implements_contract_and_declares_historical_only():
    provider = TwelveDataProvider(api_key="test-key")

    assert isinstance(provider, MarketDataProvider)
    assert provider.provider_code == "twelve_data"
    assert provider.provides_continuous_data is False
    assert provider.supported_timeframes == frozenset(Timeframe)


def test_provider_reads_environment_key(monkeypatch):
    monkeypatch.setenv("MARKET_DATA_API_KEY", "test-key")

    provider = TwelveDataProvider()

    assert provider.provider_code == "twelve_data"


def test_provider_requires_api_key(monkeypatch):
    monkeypatch.delenv("MARKET_DATA_API_KEY", raising=False)

    with pytest.raises(ValueError, match="MARKET_DATA_API_KEY"):
        TwelveDataProvider()


def test_fetches_and_normalizes_candles_oldest_first(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        captured["timeout"] = timeout
        return FakeResponse(sample_payload())

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        fake_urlopen,
    )

    provider = TwelveDataProvider(api_key="test-key")
    candles = provider.get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_1,
        START,
        START + timedelta(minutes=1),
    )

    assert len(candles) == 2
    assert candles[0].timestamp == START
    assert candles[1].timestamp == START + timedelta(minutes=1)
    assert candles[0].open == Decimal("1.1000")
    assert candles[0].source == "twelve_data"
    assert candles[0].data_status is DataStatus.HISTORICAL
    assert candles[0].volume is None
    assert captured["timeout"] == 15.0

    request = captured["request"]
    assert request.get_header("Authorization") == "apikey test-key"

    query = parse_qs(urlparse(request.full_url).query)
    assert query["symbol"] == ["EUR/USD"]
    assert query["interval"] == ["1min"]
    assert query["timezone"] == ["UTC"]
    assert query["order"] == ["ASC"]
    assert "apikey" not in query


def test_limit_keeps_newest_candles(monkeypatch):
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse(sample_payload()),
    )

    candles = TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_1,
        START,
        START + timedelta(minutes=1),
        limit=1,
    )

    assert len(candles) == 1
    assert candles[0].timestamp == START + timedelta(minutes=1)


def test_api_error_is_reported_without_exposing_key(monkeypatch):
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse({
            "status": "error",
            "code": 401,
            "message": "Invalid API key",
        }),
    )

    with pytest.raises(TwelveDataProviderError) as error:
        TwelveDataProvider(api_key="secret-test-key").get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_1,
            START,
            START,
        )

    assert "secret-test-key" not in str(error.value)


def test_invalid_ohlc_response_is_rejected(monkeypatch):
    payload = sample_payload()
    payload["values"][0]["low"] = "2.0"

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse(payload),
    )

    with pytest.raises(TwelveDataProviderError):
        TwelveDataProvider(api_key="test-key").get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_1,
            START,
            START + timedelta(minutes=1),
        )
