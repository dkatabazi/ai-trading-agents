# Existing API Behaviour

The repository is preserved as a small FastAPI application. These routes describe the current implementation in `app.py`; they are not a real trading interface and do not create broker orders.

## `GET /health`

Returns:

```json
{"ok": true}
```

No authentication or request body is required.

## `POST /run`

Accepts a JSON object containing a proposal dictionary:

```json
{
  "proposal": {
    "src": "entry_ai",
    "constraints": {"min_rr": 1.5},
    "decision": {
      "side": "BUY",
      "rsi": 60,
      "trap_wick": false,
      "entry": 100,
      "sl": 99,
      "tp": 102
    }
  }
}
```

The current code requires only that `proposal` is an object. Missing decision fields use demo defaults:

- RSI defaults to `50`
- side defaults to `BUY`
- trap wick defaults to `false`
- entry, stop loss, and take profit default to `0`
- minimum reward/risk defaults to `1.5`

The response contains three UAL v2 `VOTE` messages and an outcome message:

- Approved proposals return an action `EXEC` message to `broker_or_bot`.
- Rejected proposals return an action `ERROR` message.

Two or more positive votes are required. The response's existing `EXEC` label is a protocol result only; this application does not place or transmit an order and has no broker integration.

## Voting rules

- `TrendAI`: BUY agrees when RSI is at least 50; SELL agrees when RSI is at most 50.
- `TrapAI`: disagrees when `trap_wick` is true; otherwise agrees.
- `RiskAI`: agrees when reward/risk is at least `min_rr` and stop distance is positive. It adds a demo `max_size` of `0.02` when stop distance is 10 or less, otherwise `0.01`.
- `ExecAI`: approves with at least two positive votes and uses the smallest size suggested in the votes.
