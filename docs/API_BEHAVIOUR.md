# API Behaviour

This API is a proposal-analysis prototype. It is simulation-only: it has no broker
credentials, broker client, order-routing code, or live execution path.

## GET /health

Returns a health response with explicit safety metadata:

```json
{"ok": true, "mode": "simulation_only", "order_execution": false}
```

## POST /run

Request body:

```json
{
  "proposal": {
    "v": 2,
    "src": "entry_ai",
    "act": "PROPOSE",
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

All decision fields are mandatory. The server rejects missing, malformed, non-finite,
non-positive, or directionally inconsistent values with HTTP 422. BUY requires
`sl < entry < tp`; SELL requires `tp < entry < sl`. RSI must be in [0, 100].
The envelope rejects unknown fields.

## Agent policy

- TrendAI evaluates RSI against the requested side.
- TrapAI is a mandatory veto when a trap flag is present.
- RiskAI enforces a server-owned minimum reward/risk of 1.5. Client-supplied
  `constraints.min_rr` is ignored.
- DecisionAI requires exactly one positive vote from each of TrendAI, TrapAI and
  RiskAI. Missing, duplicate, malformed or negative votes cannot be outvoted.

## Result semantics

The response includes three UAL v2 `VOTE` messages. An approved proposal returns
an `INFORM` message with object `simulation_assessment` and
`execution: NOT_EXECUTED`. A rejected proposal returns `ERROR`.

There is deliberately no `EXEC` action, broker destination, order size, or order
submission in this application. Approval means only that the proposal passed these
educational checks; it is not investment advice or a recommendation to trade.
