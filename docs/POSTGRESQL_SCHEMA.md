# PostgreSQL Schema Proposal

This document is an unimplemented PostgreSQL proposal for a future market-data
schema. It is not used by the application. Simulation outcome persistence is
implemented separately with standard-library SQLite; see
`docs/SIMULATION_HISTORY.md`. The proposal below separates application
instruments from provider aliases and retains source/audit information for
every candle.

```sql
CREATE TABLE market_instruments (
    instrument_id BIGSERIAL PRIMARY KEY,
    symbol TEXT NOT NULL UNIQUE,
    asset_class TEXT NOT NULL CHECK (asset_class IN ('metal', 'forex')),
    base_currency TEXT NOT NULL,
    quote_currency TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE data_sources (
    data_source_id BIGSERIAL PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    base_url TEXT,
    license_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK (license_status IN ('unverified', 'approved', 'restricted', 'disabled')),
    terms_url TEXT,
    is_active BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE provider_instrument_aliases (
    alias_id BIGSERIAL PRIMARY KEY,
    instrument_id BIGINT NOT NULL REFERENCES market_instruments(instrument_id) ON DELETE CASCADE,
    data_source_id BIGINT NOT NULL REFERENCES data_sources(data_source_id) ON DELETE CASCADE,
    provider_symbol TEXT NOT NULL,
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (data_source_id, provider_symbol)
);

CREATE TABLE candle_timeframes (
    timeframe_id SMALLINT PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    seconds BIGINT NOT NULL CHECK (seconds > 0)
);

CREATE TABLE historical_candles (
    candle_id BIGSERIAL PRIMARY KEY,
    instrument_id BIGINT NOT NULL REFERENCES market_instruments(instrument_id) ON DELETE CASCADE,
    data_source_id BIGINT NOT NULL REFERENCES data_sources(data_source_id),
    timeframe_id SMALLINT NOT NULL REFERENCES candle_timeframes(timeframe_id),
    candle_time TIMESTAMPTZ NOT NULL,
    open NUMERIC(20, 10) NOT NULL,
    high NUMERIC(20, 10) NOT NULL,
    low NUMERIC(20, 10) NOT NULL,
    close NUMERIC(20, 10) NOT NULL,
    volume NUMERIC(20, 6),
    observed_at TIMESTAMPTZ NOT NULL,
    source_status TEXT NOT NULL DEFAULT 'final'
        CHECK (source_status IN ('partial', 'final', 'corrected')),
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (instrument_id, data_source_id, timeframe_id, candle_time)
);

CREATE UNIQUE INDEX uq_primary_alias
    ON provider_instrument_aliases (instrument_id, data_source_id)
    WHERE is_primary;

CREATE INDEX idx_candles_history
    ON historical_candles (instrument_id, timeframe_id, candle_time DESC);

CREATE INDEX idx_candles_source_time
    ON historical_candles (data_source_id, candle_time DESC);
```

Seed rows would include `XAU/USD`, major Forex pairs, and a provider-neutral set of timeframes. Provider API keys are not represented in the database and should remain in environment-based secret storage.

The schema must also consider data corrections: repeated ingestion may update OHLC values while preserving provider/source and observed times. Implementing that as an upsert and audit strategy is a later phase decision.
