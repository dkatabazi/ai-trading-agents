# Candidate Market-Data Providers

Licensing and limits change. Before a provider is enabled, verify the provider's current plan terms and obtain any required commercial license.

## Application provider boundary

The Python contract lives in `src/market_intelligence/providers.py`. It defines
an immutable `MarketCandle`, the normalized `Timeframe` and `DataStatus` values,
and a structural `MarketDataProvider` protocol. Each provider declares a
non-empty `supported_timeframes` collection, a boolean
`provides_continuous_data` capability, a non-empty `provider_code`, and only
the `get_historical_candles` read operation.

Each candle requires a symbol, timeframe, timezone-aware timestamp, OHLC
prices, optional volume, source identifier, and data status (`live`, `delayed`,
or `historical`). Values are normalized to `Decimal`; non-finite prices or
volume, negative volume, and inconsistent OHLC ranges are rejected. Timestamps
are normalized to UTC.

The application entry point configures
`src/market_intelligence/synthetic_provider.py`, a deterministic, read-only
provider for educational simulation. It supports EUR/USD and XAU/USD on the
1-minute and 5-minute timeframes and marks every candle with source
`synthetic` and status `historical`. It does not retrieve live market data or
make network requests. Its generated values are not suitable for financial
decisions.

The synthetic provider claims continuous data, so consecutive returned
candles must be exactly one requested timeframe apart. The service rejects
out-of-order and duplicate timestamps for every provider, and rejects missing
or overlapping intervals for providers that make this continuity claim.
Providers whose valid data can be sparse must declare
`provides_continuous_data = False`.

No external market-data adapter or network client is configured. A future
adapter would need to implement the full protocol, return candles matching
the requested symbol, timeframe, and inclusive UTC interval, declare its
timeframe and continuity capabilities, and comply with applicable licensing
terms. This boundary is read-only and has no trading or order methods.

## Market data service

`src/market_intelligence/market_data_service.py` coordinates requests using an
injected `MarketDataProvider` and the instrument/timeframe catalogues. It
rejects unknown or disabled instruments, unsupported timeframes, invalid time
ranges, and malformed, mismatched, future-dated, or out-of-range provider
candles. It verifies that the response count does not exceed the request,
chronological ordering, and unique timestamps. For continuous providers,
consecutive timestamps must have exactly the requested timeframe interval.
Returned timestamps are UTC. Results include the candles, provider source,
retrieval status (`success`, `empty`, or `stale`), and UTC retrieval time.
`stale_after` is configurable; by default data is stale when
the latest `live` or `delayed` candle is more than five minutes older than
retrieval time. Historical candles are preserved and are not marked stale
solely due to age. Empty responses remain empty; the service never fills in
or invents prices.

The service is independent of FastAPI and does not configure providers,
integrate network services, connect to brokers, or execute orders.

## Market instrument catalogue

`src/market_intelligence/instruments.py` contains the supported catalogue:
EUR/USD, GBP/USD, USD/JPY, USD/CHF, USD/CAD, AUD/USD, NZD/USD, and XAU/USD.
Each immutable instrument records its display name, category, base and quote
currencies, and enabled status. `get_instrument_by_symbol()` performs
case-insensitive lookup and raises `KeyError` for unknown symbols;
`list_enabled_instruments()` returns enabled entries.

The catalogue reuses the provider module's supported candle `Timeframe` enum
and exposes the supported timeframe tuple. `RefreshInterval` validates
positive integer seconds and defaults to 15 seconds. These are configuration
and domain definitions only: the catalogue contains no market prices and
starts no external data connection.

## Comparison

| Provider | Free-tier shape | XAU/USD | Historical candles | Live/public-dashboard consideration |
|---|---|---|---|---|
| Twelve Data | Commonly documented as up to 8 requests/minute and 800 credits/requests per day on free; exact endpoint pricing applies | Available through supported symbols | Intraday and daily OHLC; broad multi-year coverage varies by plan and symbol | Free terms are commonly suited to non-commercial use; public/commercial redistribution requires written-plan/term review |
| Alpha Vantage | 5 requests/minute and 25 requests/day in the free plan | Supported through FX endpoints or aliases | Daily and intraday Forex OHLC with plan-specific depth and limits | Free keys are for personal/non-commercial use; attribution and public redistribution restrictions apply |
| Finnhub | 60 API calls/minute on the common free tier | Forex/XAU availability depends on exchange and symbol mapping | Intraday/daily candle endpoints with plan and exchange-dependent history | Free plan commonly excludes commercial use and redistribution; paid terms may be required |
| OANDA | Practice/live access is account-specific, not a general public data tier | Forex and supported CFD instruments; symbol availability varies | Historical candle endpoint for supported instruments and timeframes | Retail practice/live API data is intended for account-holder use, not broad public redistribution |

## Assessment

- **Twelve Data:** strongest first candidate for broad XAU/USD and Forex normalization with a usable documented free tier. Candidate for prototype only until public-commercial terms are confirmed.
- **Alpha Vantage:** suitable for low-volume historical research; the 25-request/day limit is likely too restrictive for a continuously scanning platform.
- **Finnhub:** attractive request throughput for a small prototype, but XAU and Forex symbol coverage, history depth, and plan restrictions must be validated against the exact instruments.
- **OANDA:** potentially useful where account-holder data is appropriate, but not a general public dashboard or redistribution source.

## Required validation before integration

1. Confirm exact provider symbol syntax for `XAU/USD` and the selected major Forex pairs.
2. Inspect current official terms and document permitted public display, caching, delay, and commercial use.
3. Verify actual historical depths for each needed timeframe.
4. Test live candle timestamps, corrections, missing bars, and volume semantics.
5. Calculate request volume against exact free-tier endpoint pricing.

## Official references

- [Twelve Data documentation](https://twelvedata.com/documentation)
- [Twelve Data terms](https://twelvedata.com/terms)
- [Alpha Vantage documentation](https://www.alphavantage.co/documentation)
- [Alpha Vantage terms](https://www.alphavantage.co/terms_of_service)
- [Finnhub documentation](https://finnhub.io/docs/api)
- [Finnhub Forex candles](https://finnhub.io/docs/api/forex-candles)
- [OANDA v20 REST API](https://developer.oanda.com/rest-live-v20/introduction)
