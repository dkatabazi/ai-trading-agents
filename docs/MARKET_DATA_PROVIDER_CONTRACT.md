# Market Data Provider Contract

The executable contract is implemented in `src/market_intelligence/providers.py`.
It is deliberately read-only and has no network client, API key, or broker integration.

## Normalized domain

- Instruments use canonical `BASE/QUOTE` symbols (for example `XAU/USD`).
- Timeframes are `1m`, `5m`, `15m`, `1h`, `4h`, and `1d`.
- OHLC and volume use finite `Decimal` values.
- Candle timestamps must be timezone-aware and are normalized to UTC.
- OHLC values must be positive and satisfy high/low consistency.
- Volume is optional and, when present, cannot be negative.
- Candle series must be strictly chronological and unique; optional range and maximum-gap checks are available.

Adapters should implement the `MarketDataProvider` protocol and return normalized candles.
Provider-specific aliases, retries, rate limits, freshness checks and pagination belong in
adapters, not in the domain contract. No analysis result from this layer can approve a
simulation proposal: decision approval remains a separate, validated process.
