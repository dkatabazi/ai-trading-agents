# Market Data Provider Interface

This interface defines the provider boundary for future market-data collection. It is a provider abstraction only: no provider SDK or network integration is included.

## Domain values

- `InstrumentSymbol`: canonical instrument key, for example `XAU/USD`, `EUR/USD`, or `USD/JPY`.
- `Timeframe`: one of the supported normalized candle intervals, beginning with `1m`, `5m`, `15m`, `1h`, `4h`, and `1d`.
- `Candle`: timestamp, open, high, low, close, and optional volume.
- `CandlePage`: an instrument/timeframe result plus provider metadata and a next-page cursor.

## Interface

Implementations should expose two read-only operations:

```python
class MarketDataProvider(Protocol):
    provider_code: str

    def resolve_instrument(self, symbol: InstrumentSymbol) -> InstrumentDescriptor:
        """Resolve a canonical symbol to provider-specific identifiers."""

    def get_candles(
        self,
        instrument: InstrumentDescriptor,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        limit: int | None = None,
    ) -> CandlePage:
        """Return normalized candles within the requested UTC interval."""

    def close(self) -> None:
        """Release HTTP sessions or other provider resources."""
```

## Normalization rules

- All timestamps are timezone-aware UTC datetimes.
- The application canonicalizes XAU/USD and Forex symbols in the notation `<BASE>/<QUOTE>`.
- Provider symbol aliases are stored separately and never become database primary keys.
- OHLC values are decimal values, not floating-point values.
- Volume is optional because some Forex providers do not expose reliable volume.
- Duplicate provider candles are identified by instrument, timeframe, provider, and candle timestamp.
- Provider responses must include observed-at time and source status metadata for freshness checks.
- Pagination, retry, and rate-limit behavior remain provider-adapter responsibilities.

## Initial scope

The first scanner foundation should support XAU/USD and major Forex pairs. Provider selection must precede instrument resolution because provider symbol conventions differ.
