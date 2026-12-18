import json
from io import BytesIO
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError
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


class NonSeekableResponse:
    def __init__(self, body):
        self.body = body
        self.read_calls = 0

    def read(self, size=-1):
        self.read_calls += 1
        if size < 0:
            result, self.body = self.body, b""
            return result
        result, self.body = self.body[:size], self.body[size:]
        return result

    def close(self):
        self.body = b""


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


def error_message(monkeypatch, body, *, content_type="application/json", headers=None):
    body_bytes = body.encode("utf-8") if isinstance(body, str) else body
    response_headers = {
        "Content-Type": content_type,
        "Content-Length": str(len(body_bytes)),
        **(headers or {}),
    }
    provider_error = HTTPError(
        url="https://api.twelvedata.com/time_series",
        code=400,
        msg="Bad Request",
        hdrs=response_headers,
        fp=BytesIO(body_bytes),
    )

    def raise_http_error(request, timeout):
        raise provider_error

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        raise_http_error,
    )

    with pytest.raises(TwelveDataProviderError) as error:
        TwelveDataProvider(api_key="secret-test-key").get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_1,
            START,
            START,
        )
    return str(error.value)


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


def test_provider_strips_api_key_once_and_rejects_empty_and_control_characters():
    provider = TwelveDataProvider(api_key="  test-key\r\n")
    assert provider._api_key == "test-key"

    for invalid_key in ("   ", "key\nextra", "key\x00part", "key\x7fpart"):
        with pytest.raises(ValueError):
            TwelveDataProvider(api_key=invalid_key)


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
    assert query["order"] == ["asc"]
    assert "apikey" not in query


def test_limit_keeps_newest_candles(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["request"] = request
        return FakeResponse(sample_payload())

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        fake_urlopen,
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
    query = parse_qs(urlparse(captured["request"].full_url).query)
    assert query["outputsize"] == ["1"]
    assert query["start_date"] == ["2026-12-02 08:00:00"]
    assert query["end_date"] == ["2026-12-02 08:01:00"]
    assert query["order"] == ["asc"]


@pytest.mark.parametrize(
    ("parameter", "expected"),
    [
        ("start_date", "2026-12-02 08:00:00"),
        ("end_date", "2026-12-02 08:01:00"),
    ],
)
def test_date_parameter_format_independently(monkeypatch, parameter, expected):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        return FakeResponse(sample_payload())

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen", fake_urlopen
    )
    TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_1, START, START + timedelta(minutes=1)
    )
    assert parse_qs(urlparse(captured["url"]).query)[parameter] == [expected]


@pytest.mark.parametrize(
    ("timeframe", "expected"),
    [(Timeframe.MINUTE_1, "1min"), (Timeframe.HOUR_1, "1h")],
)
def test_interval_parameter_independently(monkeypatch, timeframe, expected):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        payload = sample_payload()
        payload["meta"]["interval"] = expected
        return FakeResponse(payload)

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen", fake_urlopen
    )
    TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD", timeframe, START, START + timedelta(minutes=1)
    )
    assert parse_qs(urlparse(captured["url"]).query)["interval"] == [expected]


def test_order_parameter_independently(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        return FakeResponse(sample_payload())

    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen", fake_urlopen
    )
    TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_1, START, START + timedelta(minutes=1)
    )
    assert parse_qs(urlparse(captured["url"]).query)["order"] == ["asc"]


def test_http_400_parses_provider_error_without_leaking_credentials(monkeypatch):
    key = "secret-test-key"
    body = json.dumps({
            "code": 400,
            "message": f"Invalid outputsize; key={key}",
            "status": "error",
            "Authorization": "Bearer authorization-test-secret",
        })
    message = error_message(
        monkeypatch,
        body,
        headers={"Authorization": "Bearer header-test-secret"},
    )
    assert "HTTP status 400" in message
    assert "code=400" in message
    assert "status=error" in message
    assert "Invalid outputsize" in message
    assert key not in message
    assert "authorization-test-secret" not in message
    assert "header-test-secret" not in message
    assert "content_type=application/json" in message
    assert f"body_length={len(body.encode('utf-8'))}" in message


@pytest.mark.parametrize(
    ("body", "content_type", "expected"),
    [
        ("Invalid interval requested", "text/plain; charset=utf-8", "Invalid interval requested"),
        ("<html><body>Bad interval</body></html>", "text/html", "Bad interval"),
        ("", "text/plain", "body_text=''"),
        ('{"message":', "application/json", "body_text='{"),
        ('["unexpected", "JSON"]', "application/json", "unexpected"),
    ],
)
def test_http_400_includes_nonstandard_response_bodies(
    monkeypatch, body, content_type, expected
):
    message = error_message(monkeypatch, body, content_type=content_type)

    assert "HTTP status 400" in message
    assert f"content_type={content_type}" in message
    assert "body_length=" in message
    assert "body_text=" in message
    assert expected in message


def test_http_400_diagnostics_are_bounded(monkeypatch):
    message = error_message(monkeypatch, "x" * (70 * 1024), content_type="text/plain")

    assert "body_length=71680" in message
    assert len(message) < 66 * 1024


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


def test_api_error_redacts_embedded_credentials(monkeypatch):
    key = "secret-test-key"
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse({
            "status": "error", "code": 400,
            "message": f"Rejected {key}; Authorization: Bearer header-secret",
        }),
    )
    with pytest.raises(TwelveDataProviderError) as error:
        TwelveDataProvider(api_key=key).get_historical_candles(
            "EUR/USD", Timeframe.MINUTE_1, START, START
        )
    assert key not in str(error.value)
    assert "header-secret" not in str(error.value)


def test_http_no_data_response_returns_empty_result(monkeypatch):
    body = json.dumps({
        "code": 400,
        "message": "No data is available for the requested date range.",
        "status": "error",
    }).encode()
    response_stream = NonSeekableResponse(body)
    provider_error = HTTPError(
        "https://api.twelvedata.com/time_series", 400, "Bad Request",
        {"Content-Type": "application/json"}, response_stream,
    )
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: (_ for _ in ()).throw(provider_error),
    )
    result = TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_1, START, START
    )
    assert result == ()
    assert response_stream.read_calls == 1


@pytest.mark.parametrize(
    "message",
    [
        "No data is available for the requested date range. Invalid symbol.",
        "No data is available; retry with a different interval.",
        "No data is available for the requested date range, but values were returned.",
    ],
)
def test_ambiguous_or_contradictory_no_data_message_remains_error(monkeypatch, message):
    body = json.dumps({"code": 400, "message": message, "status": "error"})
    error_message(monkeypatch, body)


def test_no_data_classifier_rejects_contradictory_success_payload(monkeypatch):
    body = json.dumps({
        "code": 400,
        "message": "No data is available for the requested date range.",
        "status": "success",
        "values": [{"datetime": "2026-12-02 08:00:00"}],
    })
    error_message(monkeypatch, body)


def test_missing_response_metadata_is_accepted_without_inventing_metadata(monkeypatch):
    payload = sample_payload()
    payload.pop("meta")
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse(payload),
    )

    candles = TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_1, START, START + timedelta(minutes=1)
    )

    assert len(candles) == 2
    assert all(candle.symbol == "EUR/USD" for candle in candles)


@pytest.mark.parametrize(
    ("metadata", "message"),
    [
        ({"symbol": "GBP/USD", "interval": "1min"}, "symbol"),
        ({"symbol": "EUR/USD", "interval": "5min"}, "interval"),
    ],
)
def test_mismatched_response_metadata_is_rejected(monkeypatch, metadata, message):
    payload = sample_payload()
    payload["meta"] = metadata
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse(payload),
    )

    with pytest.raises(TwelveDataProviderError, match=message):
        TwelveDataProvider(api_key="test-key").get_historical_candles(
            "EUR/USD", Timeframe.MINUTE_1, START, START + timedelta(minutes=1)
        )


def test_matching_response_metadata_is_accepted(monkeypatch):
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: FakeResponse(sample_payload()),
    )
    candles = TwelveDataProvider(api_key="test-key").get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_1, START, START + timedelta(minutes=1)
    )
    assert len(candles) == 2


def test_other_http_400_remains_provider_error(monkeypatch):
    key = "test-key"
    body = json.dumps({
        "code": 400,
        "message": f"Invalid interval; key={key}; Authorization: Bearer auth-secret",
    }).encode()
    response_stream = NonSeekableResponse(body)
    provider_error = HTTPError(
        "https://api.twelvedata.com/time_series", 400, "Bad Request",
        {"Content-Type": "application/json"}, response_stream,
    )
    monkeypatch.setattr(
        "src.market_intelligence.twelve_data_provider.urlopen",
        lambda request, timeout: (_ for _ in ()).throw(provider_error),
    )
    with pytest.raises(TwelveDataProviderError) as error:
        TwelveDataProvider(api_key="test-key").get_historical_candles(
            "EUR/USD", Timeframe.MINUTE_1, START, START
        )
    assert "Invalid interval" in str(error.value)
    assert key not in str(error.value)
    assert "auth-secret" not in str(error.value)
    assert response_stream.read_calls == 1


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
