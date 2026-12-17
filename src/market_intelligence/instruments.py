"""Supported market instruments and refresh configuration."""

from dataclasses import dataclass
from enum import Enum
from typing import Iterable

from src.market_intelligence.providers import Timeframe


class InstrumentCategory(str, Enum):
    FOREX = "forex"
    METAL = "metal"


@dataclass(frozen=True)
class Instrument:
    symbol: str
    display_name: str
    category: InstrumentCategory
    base_currency: str
    quote_currency: str
    enabled: bool = True

    def __post_init__(self) -> None:
        if (
            not isinstance(self.symbol, str)
            or self.symbol.count("/") != 1
        ):
            raise ValueError("symbol must use BASE/QUOTE format")

        base, quote = (
            currency.strip().upper()
            for currency in self.symbol.split("/", maxsplit=1)
        )
        if not base or not quote:
            raise ValueError("symbol must use non-empty BASE/QUOTE values")
        object.__setattr__(self, "symbol", f"{base}/{quote}")

        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise ValueError("display_name must be a non-empty string")
        if not isinstance(self.base_currency, str) or not self.base_currency.strip():
            raise ValueError("base_currency must be a non-empty string")
        if not isinstance(self.quote_currency, str) or not self.quote_currency.strip():
            raise ValueError("quote_currency must be a non-empty string")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a boolean")

        try:
            object.__setattr__(
                self,
                "category",
                InstrumentCategory(self.category)
            )
        except (TypeError, ValueError):
            raise ValueError("category must be forex or metal") from None

        if self.base_currency.strip().upper() != base:
            raise ValueError("base_currency must match the symbol")
        if self.quote_currency.strip().upper() != quote:
            raise ValueError("quote_currency must match the symbol")

        object.__setattr__(self, "base_currency", base)
        object.__setattr__(self, "quote_currency", quote)


class InstrumentCatalogue:
    """Validated collection of supported instruments keyed by symbol."""

    def __init__(self, instruments: Iterable[Instrument]) -> None:
        self._instruments: dict[str, Instrument] = {}

        for instrument in instruments:
            if instrument.symbol in self._instruments:
                raise ValueError(f"duplicate instrument symbol: {instrument.symbol}")
            self._instruments[instrument.symbol] = instrument

    def get_by_symbol(self, symbol: str) -> Instrument:
        """Return an instrument by canonical symbol, ignoring case/whitespace."""
        if not isinstance(symbol, str):
            raise KeyError(symbol)

        canonical_symbol = symbol.strip().upper()
        try:
            return self._instruments[canonical_symbol]
        except KeyError:
            raise KeyError(f"unknown instrument symbol: {symbol}") from None

    def list_enabled(self) -> tuple[Instrument, ...]:
        """Return enabled instruments in catalogue order."""
        return tuple(
            instrument
            for instrument in self._instruments.values()
            if instrument.enabled
        )


@dataclass(frozen=True)
class RefreshInterval:
    """Validated refresh interval in seconds."""

    seconds: int = 15

    def __post_init__(self) -> None:
        if type(self.seconds) is not int or self.seconds <= 0:
            raise ValueError("refresh interval must be a positive integer")


DEFAULT_REFRESH_INTERVAL = RefreshInterval()

SUPPORTED_TIMEFRAMES = (
    Timeframe.MINUTE_1,
    Timeframe.MINUTE_5,
    Timeframe.MINUTE_15,
    Timeframe.HOUR_1,
    Timeframe.HOUR_4,
    Timeframe.DAY_1,
)


INSTRUMENTS = (
    Instrument(
        "EUR/USD", "Euro / US Dollar", InstrumentCategory.FOREX, "EUR", "USD"
    ),
    Instrument(
        "GBP/USD", "British Pound / US Dollar", InstrumentCategory.FOREX,
        "GBP", "USD"
    ),
    Instrument(
        "USD/JPY", "US Dollar / Japanese Yen", InstrumentCategory.FOREX,
        "USD", "JPY"
    ),
    Instrument(
        "USD/CHF", "US Dollar / Swiss Franc", InstrumentCategory.FOREX,
        "USD", "CHF"
    ),
    Instrument(
        "USD/CAD", "US Dollar / Canadian Dollar", InstrumentCategory.FOREX,
        "USD", "CAD"
    ),
    Instrument(
        "AUD/USD", "Australian Dollar / US Dollar", InstrumentCategory.FOREX,
        "AUD", "USD"
    ),
    Instrument(
        "NZD/USD", "New Zealand Dollar / US Dollar", InstrumentCategory.FOREX,
        "NZD", "USD"
    ),
    Instrument(
        "XAU/USD", "Gold / US Dollar", InstrumentCategory.METAL, "XAU", "USD"
    ),
)

_CATALOGUE = InstrumentCatalogue(INSTRUMENTS)


def get_instrument_by_symbol(symbol: str) -> Instrument:
    """Find a supported instrument by symbol or raise ``KeyError``."""
    return _CATALOGUE.get_by_symbol(symbol)


def list_enabled_instruments() -> tuple[Instrument, ...]:
    """List the currently enabled supported instruments."""
    return _CATALOGUE.list_enabled()
