from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock

import pytest

from src.market_intelligence.instruments import (
    INSTRUMENTS,
    Instrument,
    InstrumentCatalogue,
    InstrumentCategory,
)
from src.market_intelligence.market_data_service import (
    InvalidMarketDataError,
    MarketDataLimitError,
    MarketDataService,
    RetrievalStatus,
    UnsupportedTimeframeError,
)
from src.market_intelligence.providers import (
    DataStatus,
    MarketCandle,
    MarketDataProvider,
    Timeframe,
)


UTC = timezone.utc
NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)
START = NOW - timedelta(hours=2)
END = NOW


def candle(**overrides):
    values = {
        "symbol": "EUR/USD",
        "timeframe": Timeframe.MINUTE_5,
        "timestamp": NOW - timedelta(minutes=5),
        "open": Decimal("1.1"),
        "high": Decimal("1.2"),
        "low": Decimal("1.0"),
        "close": Decimal("1.15"),
        "volume": Decimal("100"),
        "source": "mock-provider",
        "data_status": DataStatus.LIVE,
    }
    values.update(overrides)
    return MarketCandle(**values)


def make_provider(response):
    provider = Mock(spec=MarketDataProvider)
    provider.provider_code = "mock-provider"
    provider.provides_continuous_data = False
    provider.supported_timeframes = tuple(Timeframe)
    provider.get_historical_candles.return_value = response
    return provider


def make_service(provider, **kwargs):
    return MarketDataService(
        provider=provider,
        stale_after=timedelta(minutes=5),
        clock=lambda: NOW,
        **kwargs,
    )


def test_service_retrieves_valid_candles_with_structured_metadata():
    expected = candle()
    provider = make_provider([expected])
    service = make_service(provider)

    result = service.get_historical_candles(
        "eur/usd",
        "5m",
        START,
        END,
        limit=10,
    )

    assert result.candles == (expected,)
    assert result.source == "mock-provider"
    assert result.status == RetrievalStatus.SUCCESS
    assert result.retrieved_at == NOW
    provider.get_historical_candles.assert_called_once_with(
        symbol="EUR/USD",
        timeframe=Timeframe.MINUTE_5,
        start=START,
        end=END,
        limit=10,
    )


def test_service_accepts_a_catalogue_instrument_instance():
    provider = make_provider([candle()])
    result = make_service(provider).get_historical_candles(
        INSTRUMENTS[0],
        Timeframe.MINUTE_5,
        START,
        END,
    )

    assert result.status == RetrievalStatus.SUCCESS


def test_service_marks_empty_response_without_inventing_candles():
    provider = make_provider([])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert result.candles == ()
    assert result.source == "mock-provider"
    assert result.status == RetrievalStatus.EMPTY
    assert result.retrieved_at == NOW


def test_service_excludes_a_still_forming_candle():
    forming = candle(timestamp=NOW - timedelta(minutes=1))
    provider = make_provider([forming])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert result.candles == ()
    assert result.status is RetrievalStatus.EMPTY


def test_service_includes_candle_that_completes_exactly_at_retrieval_time():
    completed = candle(timestamp=NOW - timedelta(minutes=5))
    provider = make_provider([completed])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert result.candles == (completed,)
    assert result.status is RetrievalStatus.SUCCESS


def test_service_excludes_hourly_bar_until_its_full_duration_has_elapsed():
    forming = candle(
        timeframe=Timeframe.HOUR_1,
        timestamp=NOW - timedelta(minutes=30),
    )
    provider = make_provider([forming])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.HOUR_1, START, END
    )

    assert result.candles == ()
    assert result.status is RetrievalStatus.EMPTY


@pytest.mark.parametrize(
    ("retrieved_at", "expected_status"),
    [
        (datetime(2026, 12, 6, 22, 2, tzinfo=UTC), RetrievalStatus.SUCCESS),
        (datetime(2026, 12, 6, 22, 11, tzinfo=UTC), RetrievalStatus.STALE),
        (datetime(2026, 3, 8, 21, 2, tzinfo=UTC), RetrievalStatus.SUCCESS),
    ],
)
def test_freshness_pauses_during_weekend_market_closure(
    retrieved_at, expected_status
):
    if retrieved_at.month == 3:
        # Friday 16:55 EST; Sunday reopen is 17:00 EDT after the DST change.
        last_candle = candle(timestamp=datetime(2026, 3, 6, 21, 55, tzinfo=UTC))
    else:
        # Friday 16:55 New York; this completes at the Friday market close.
        last_candle = candle(timestamp=datetime(2026, 12, 4, 21, 55, tzinfo=UTC))
    provider = make_provider([last_candle])
    service = MarketDataService(
        provider,
        stale_after=timedelta(minutes=5),
        clock=lambda: retrieved_at,
    )

    result = service.get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_5,
        last_candle.timestamp,
        retrieved_at,
    )

    assert result.status is expected_status


def test_service_rejects_out_of_order_provider_candles():
    provider = make_provider([
        candle(timestamp=NOW - timedelta(minutes=5)),
        candle(timestamp=NOW - timedelta(minutes=10)),
    ])

    with pytest.raises(InvalidMarketDataError, match="chronologically ordered"):
        make_service(provider).get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_5,
            START,
            END,
        )


def test_service_rejects_duplicate_provider_candle_timestamps():
    repeated = NOW - timedelta(minutes=5)
    provider = make_provider([
        candle(timestamp=repeated),
        candle(timestamp=repeated),
    ])

    with pytest.raises(InvalidMarketDataError, match="duplicate"):
        make_service(provider).get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_5,
            START,
            END,
        )


def test_service_rejects_missing_intervals_for_continuous_provider():
    provider = make_provider([
        candle(timestamp=NOW - timedelta(minutes=15)),
        candle(timestamp=NOW - timedelta(minutes=5)),
    ])
    provider.provides_continuous_data = True

    with pytest.raises(InvalidMarketDataError, match="omitted"):
        make_service(provider).get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_5,
            START,
            END,
        )


def test_service_allows_gaps_when_provider_does_not_claim_continuous_data():
    provider = make_provider([
        candle(timestamp=NOW - timedelta(minutes=15)),
        candle(timestamp=NOW - timedelta(minutes=5)),
    ])

    result = make_service(provider).get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_5,
        START,
        END,
    )

    assert len(result.candles) == 2
    assert result.status == RetrievalStatus.SUCCESS


def test_service_marks_oldest_latest_data_stale():
    provider = make_provider([
        candle(timestamp=NOW - timedelta(minutes=16))
    ])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert len(result.candles) == 1
    assert result.status == RetrievalStatus.STALE


def test_service_marks_old_delayed_data_stale():
    provider = make_provider([
        candle(
            timestamp=NOW - timedelta(minutes=16),
            data_status=DataStatus.DELAYED,
        )
    ])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert len(result.candles) == 1
    assert result.status == RetrievalStatus.STALE


def test_service_does_not_mark_recent_delayed_data_stale():
    provider = make_provider([
        candle(
            timestamp=NOW - timedelta(minutes=5),
            data_status=DataStatus.DELAYED,
        )
    ])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert result.status == RetrievalStatus.SUCCESS


def test_service_preserves_old_historical_candles_but_marks_them_stale():
    historical_timestamp = NOW - timedelta(days=180)
    historical_candle = candle(
        timestamp=historical_timestamp,
        data_status=DataStatus.HISTORICAL,
    )
    provider = make_provider([historical_candle])
    service = make_service(provider)
    start = historical_timestamp - timedelta(hours=1)
    end = historical_timestamp + timedelta(hours=1)

    result = service.get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_5,
        start,
        end,
    )

    assert result.candles == (historical_candle,)
    assert result.status == RetrievalStatus.STALE


def test_stale_live_candle_marks_mixed_historical_response_stale():
    historical_timestamp = NOW - timedelta(days=180)
    historical_candle = candle(
        timestamp=historical_timestamp,
        open=Decimal("1.11"),
        high=Decimal("1.21"),
        low=Decimal("1.01"),
        close=Decimal("1.16"),
        data_status=DataStatus.HISTORICAL,
    )
    live_candle = candle(timestamp=NOW - timedelta(minutes=16))
    provider = make_provider([historical_candle, live_candle])
    start = historical_timestamp - timedelta(hours=1)

    result = make_service(
        provider,
        max_candles=100_000,
        max_date_range=timedelta(days=365),
    ).get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_5,
        start,
        NOW,
    )

    assert result.candles[0] == historical_candle
    assert result.candles[0].timestamp == historical_timestamp
    assert result.candles[0].open == Decimal("1.11")
    assert result.candles[0].high == Decimal("1.21")
    assert result.candles[0].low == Decimal("1.01")
    assert result.candles[0].close == Decimal("1.16")
    assert result.status == RetrievalStatus.STALE


def test_fresh_live_candle_keeps_mixed_historical_response_successful():
    historical_timestamp = NOW - timedelta(days=180)
    historical_candle = candle(
        timestamp=historical_timestamp,
        open=Decimal("1.11"),
        high=Decimal("1.21"),
        low=Decimal("1.01"),
        close=Decimal("1.16"),
        data_status=DataStatus.HISTORICAL,
    )
    live_candle = candle(timestamp=NOW - timedelta(minutes=5))
    provider = make_provider([historical_candle, live_candle])
    start = historical_timestamp - timedelta(hours=1)

    result = make_service(
        provider,
        max_candles=100_000,
        max_date_range=timedelta(days=365),
    ).get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_5,
        start,
        NOW,
    )

    assert result.candles[0] == historical_candle
    assert result.candles[0].timestamp == historical_timestamp
    assert result.candles[0].open == Decimal("1.11")
    assert result.candles[0].high == Decimal("1.21")
    assert result.candles[0].low == Decimal("1.01")
    assert result.candles[0].close == Decimal("1.16")
    assert result.status == RetrievalStatus.SUCCESS


def test_live_candle_at_staleness_threshold_is_not_stale():
    threshold_candle = candle(timestamp=NOW - timedelta(minutes=15))
    provider = make_provider([threshold_candle])

    result = make_service(provider).get_historical_candles(
        "EUR/USD",
        Timeframe.MINUTE_5,
        START,
        NOW,
    )

    assert result.candles == (threshold_candle,)
    assert result.status == RetrievalStatus.SUCCESS


def test_service_normalizes_candle_timestamps_to_utc():
    local_timestamp = (NOW - timedelta(minutes=5)).astimezone(
        timezone(timedelta(hours=3))
    )
    provider = make_provider([candle(timestamp=local_timestamp)])

    result = make_service(provider).get_historical_candles(
        "EUR/USD", Timeframe.MINUTE_5, START, END
    )

    assert result.candles[0].timestamp.tzinfo is UTC
    assert result.candles[0].timestamp == NOW - timedelta(minutes=5)


def test_service_rejects_unknown_instrument_before_provider_call():
    provider = make_provider([])

    with pytest.raises(KeyError, match="unknown instrument"):
        make_service(provider).get_historical_candles(
            "BTC/USD", Timeframe.MINUTE_5, START, END
        )

    provider.get_historical_candles.assert_not_called()


def test_service_rejects_disabled_instrument():
    disabled = Instrument(
        "EUR/USD",
        "Euro / US Dollar",
        InstrumentCategory.FOREX,
        "EUR",
        "USD",
        enabled=False,
    )
    provider = make_provider([])
    service = make_service(
        provider,
        catalogue=InstrumentCatalogue([disabled]),
    )

    with pytest.raises(ValueError, match="disabled"):
        service.get_historical_candles(
            "EUR/USD", Timeframe.MINUTE_5, START, END
        )

    provider.get_historical_candles.assert_not_called()


def test_service_rejects_unsupported_timeframe_before_provider_call():
    provider = make_provider([])

    with pytest.raises(UnsupportedTimeframeError, match="unsupported timeframe"):
        make_service(provider).get_historical_candles(
            "EUR/USD", "2h", START, END
        )

    provider.get_historical_candles.assert_not_called()


def test_service_rejects_timeframe_not_supported_by_provider_before_call():
    provider = make_provider([])
    provider.supported_timeframes = (
        Timeframe.MINUTE_1,
        Timeframe.MINUTE_5,
    )

    with pytest.raises(UnsupportedTimeframeError, match="configured provider"):
        make_service(provider).get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_15,
            START,
            END,
        )

    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    "response",
    [
        [object()],
        [candle(symbol="GBP/USD")],
        [candle(timeframe=Timeframe.HOUR_1)],
        [candle(timestamp=START - timedelta(seconds=1))],
        [candle(timestamp=NOW + timedelta(seconds=1))],
    ],
)
def test_service_rejects_invalid_provider_candle_responses(response):
    provider = make_provider(response)

    with pytest.raises(InvalidMarketDataError):
        make_service(provider).get_historical_candles(
            "EUR/USD", Timeframe.MINUTE_5, START, END
        )


@pytest.mark.parametrize(
    ("response", "start", "end", "limit"),
    [
        (
            [
                candle(timestamp=NOW - timedelta(minutes=5)),
                candle(timestamp=NOW),
            ],
            START,
            END,
            1,
        ),
        (
            [
                candle(timestamp=NOW - timedelta(seconds=30)),
                candle(timestamp=NOW),
            ],
            NOW - timedelta(seconds=30),
            NOW,
            None,
        ),
    ],
)
def test_service_rejects_provider_results_over_requested_candle_count(
    response,
    start,
    end,
    limit,
):
    provider = make_provider(response)

    with pytest.raises(InvalidMarketDataError, match="more candles"):
        make_service(provider).get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_5,
            start,
            end,
            limit=limit,
        )


@pytest.mark.parametrize(
    ("start", "end", "limit"),
    [
        (datetime(2026, 12, 2), END, None),
        (START, datetime(2026, 12, 2), None),
        (END, START, None),
        (START, END, 0),
        (START, END, True),
    ],
)
def test_service_rejects_invalid_request_parameters(start, end, limit):
    provider = make_provider([])

    with pytest.raises(ValueError):
        make_service(provider).get_historical_candles(
            "EUR/USD", Timeframe.MINUTE_5, start, end, limit=limit
        )

    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize(
    ("start", "end", "limit"),
    [
        (NOW, NOW, 11),
        (NOW - timedelta(minutes=10), NOW, 10),
    ],
)
def test_service_rejects_oversized_requests_before_provider_call(
    start,
    end,
    limit,
):
    provider = make_provider([])
    service = make_service(provider, max_candles=10)

    with pytest.raises(MarketDataLimitError):
        service.get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_1,
            start,
            end,
            limit=limit,
        )

    provider.get_historical_candles.assert_not_called()


def test_service_rejects_date_range_over_configured_maximum_before_provider_call():
    provider = make_provider([])
    service = make_service(
        provider,
        max_candles=100,
        max_date_range=timedelta(minutes=10),
    )

    with pytest.raises(MarketDataLimitError, match="date range"):
        service.get_historical_candles(
            "EUR/USD",
            Timeframe.MINUTE_1,
            NOW - timedelta(minutes=11),
            NOW,
        )

    provider.get_historical_candles.assert_not_called()


@pytest.mark.parametrize("max_candles", [0, -1, True, 1.5])
def test_service_rejects_invalid_max_candles_configuration(max_candles):
    provider = make_provider([])

    with pytest.raises(ValueError, match="max_candles"):
        MarketDataService(provider, max_candles=max_candles)


@pytest.mark.parametrize(
    "max_date_range",
    [timedelta(0), timedelta(seconds=-1), 10],
)
def test_service_rejects_invalid_max_date_range_configuration(max_date_range):
    provider = make_provider([])

    with pytest.raises(ValueError, match="max_date_range"):
        MarketDataService(provider, max_date_range=max_date_range)


def test_service_rejects_invalid_staleness_configuration():
    provider = make_provider([])

    with pytest.raises(ValueError, match="stale_after"):
        MarketDataService(
            provider,
            stale_after=timedelta(seconds=0),
        )


def test_service_requires_provider_capability_declarations():
    class IncompleteProvider:
        provider_code = "incomplete"

        def get_historical_candles(self, *args, **kwargs):
            return ()

    with pytest.raises(ValueError, match="must declare supported_timeframes"):
        MarketDataService(IncompleteProvider())


@pytest.mark.parametrize(
    "capabilities",
    [
        (("supported_timeframes", ()), ("provides_continuous_data", False)),
        (("supported_timeframes", ("2h",)), ("provides_continuous_data", False)),
        (("supported_timeframes", (Timeframe.MINUTE_1,)), ("provides_continuous_data", 1)),
    ],
)
def test_service_rejects_invalid_provider_capability_declarations(capabilities):
    provider = make_provider([])
    for name, value in capabilities:
        setattr(provider, name, value)

    with pytest.raises(ValueError):
        MarketDataService(provider)
