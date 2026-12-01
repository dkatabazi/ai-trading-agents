# Candidate Market-Data Providers

Licensing and limits change. Before a provider is enabled, verify the provider's current plan terms and obtain any required commercial license.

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
