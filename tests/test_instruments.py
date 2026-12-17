import pytest

from src.market_intelligence.instruments import (
    DEFAULT_REFRESH_INTERVAL,
    INSTRUMENTS,
    Instrument,
    InstrumentCatalogue,
    InstrumentCategory,
    RefreshInterval,
    SUPPORTED_TIMEFRAMES,
    get_instrument_by_symbol,
    list_enabled_instruments,
)
from src.market_intelligence.providers import Timeframe


def test_catalogue_contains_all_supported_instruments():
    assert [instrument.symbol for instrument in INSTRUMENTS] == [
        "EUR/USD",
        "GBP/USD",
        "USD/JPY",
        "USD/CHF",
        "USD/CAD",
        "AUD/USD",
        "NZD/USD",
        "XAU/USD",
    ]

    for instrument in INSTRUMENTS:
        assert instrument.display_name
        assert instrument.base_currency
        assert instrument.quote_currency
        assert instrument.enabled is True

    metal = get_instrument_by_symbol("XAU/USD")
    assert metal.category is InstrumentCategory.METAL
    assert metal.base_currency == "XAU"
    assert metal.quote_currency == "USD"

    assert all(
        instrument.category is InstrumentCategory.FOREX
        for instrument in INSTRUMENTS
        if instrument.symbol != "XAU/USD"
    )


def test_lookup_is_case_insensitive_and_unknown_symbol_raises():
    assert get_instrument_by_symbol(" eur/usd ") == INSTRUMENTS[0]

    with pytest.raises(KeyError, match="unknown instrument"):
        get_instrument_by_symbol("BTC/USD")


def test_instrument_catalogue_rejects_duplicate_symbols():
    instrument = INSTRUMENTS[0]
    duplicate = Instrument(
        "eur/usd",
        "Duplicate Euro / US Dollar",
        InstrumentCategory.FOREX,
        "EUR",
        "USD",
    )

    with pytest.raises(ValueError, match="duplicate instrument symbol"):
        InstrumentCatalogue([instrument, duplicate])


def test_list_enabled_instruments_excludes_disabled_entries():
    disabled = Instrument(
        "EUR/USD",
        "Euro / US Dollar",
        InstrumentCategory.FOREX,
        "EUR",
        "USD",
        enabled=False,
    )
    catalogue = InstrumentCatalogue([disabled, INSTRUMENTS[1]])

    assert catalogue.list_enabled() == (INSTRUMENTS[1],)
    assert len(list_enabled_instruments()) == len(INSTRUMENTS)


def test_supported_timeframes_match_provider_timeframe_enum():
    assert SUPPORTED_TIMEFRAMES == (
        Timeframe.MINUTE_1,
        Timeframe.MINUTE_5,
        Timeframe.MINUTE_15,
        Timeframe.HOUR_1,
        Timeframe.HOUR_4,
        Timeframe.DAY_1,
    )
    assert tuple(timeframe.value for timeframe in SUPPORTED_TIMEFRAMES) == (
        "1m", "5m", "15m", "1h", "4h", "1d"
    )


def test_refresh_interval_defaults_to_fifteen_seconds_and_is_configurable():
    assert DEFAULT_REFRESH_INTERVAL.seconds == 15
    assert RefreshInterval(seconds=30).seconds == 30


@pytest.mark.parametrize("seconds", [0, -1, 1.5, True, "15"])
def test_refresh_interval_rejects_invalid_values(seconds):
    with pytest.raises(ValueError, match="positive integer"):
        RefreshInterval(seconds=seconds)
