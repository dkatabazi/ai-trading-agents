# Durable shared paper-trading foundation

The versioned SQLite database now includes the shared USD paper account,
append-only ledger, decision-cycle state, simulated positions, candle
processing events, and account snapshots. Application startup initializes the
single account idempotently and exposes `PaperTradingEngine` and recoverable
cycles through application state. A restarted process can inspect persisted
open positions and incomplete cycles without repeating prior ledger effects.

`PaperTradingEngine.process_decision()` accepts a validated `TeamDecision`,
re-runs RiskAI, enforces the server-owned 1.5 reward/risk floor, ignores the
proposal's requested units, and atomically creates one risk-sized paper
position. Cycle and position identifiers are deterministic. At most one
position may be open in the shared account. The default paper assumptions are
0.5% equity risk, 5x maximum leverage, a 10% drawdown freeze, 2 basis points
spread, 0.5 basis points commission, and 1 basis point slippage. These are
simulation assumptions, not calibrated broker quotes.

Completed `MarketCandle` records can be fed to
`process_completed_candles()`. It excludes candles that have not completed by
the supplied retrieval time, ignores already processed candles, closes at
stop or target, treats an ambiguous candle as a stop, records adverse
fills/commission, marks unrealized P&L, and liquidates and freezes the account
at its configured drawdown boundary. The store can verify cash, reservations,
realized P&L, and its latest snapshot against the ledger.

## Current boundaries and limitations

- There is no public API route that turns the current analysis endpoint into a
  paper position. The existing `/market/simulations/analyze` endpoint remains
  evaluation-only. A trusted server-side team-cycle producer must construct
  `TeamDecision` records before invoking the engine.
- Position P&L currently supports instruments quoted in USD. Other quote
  currencies are rejected until an auditable conversion source is added.
- Only one open position is allowed per team account. Financing, swaps,
  partial closes, configurable lot increments, and holiday calendars are not
  modeled.
- No broker order interface or real order placement is connected. The engine
  is simulation-only and does not perform adaptive learning.
