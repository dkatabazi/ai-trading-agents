export const TIMEFRAME_SECONDS = Object.freeze({
  "1m": 60,
  "5m": 300,
  "15m": 900,
  "1h": 3600,
  "4h": 14400,
  "1d": 86400,
});

export function convertCandlesToChartData(candles = []) {
  if (!Array.isArray(candles)) throw new TypeError("Candles must be an array.");
  const mapped = candles.map((candle) => {
    const time = Math.floor(Date.parse(candle.timestamp) / 1000);
    const prices = ["open", "high", "low", "close"].map((key) => Number(candle[key]));
    if (!Number.isFinite(time) || prices.some((price) => !Number.isFinite(price)) ||
        prices[1] < Math.max(prices[0], prices[3], prices[2]) ||
        prices[2] > Math.min(prices[0], prices[3], prices[1])) {
      throw new TypeError("A market candle is invalid.");
    }
    return { time, open: prices[0], high: prices[1], low: prices[2], close: prices[3], volume: candle.volume == null ? null : Number(candle.volume) };
  });
  mapped.sort((a, b) => a.time - b.time);
  return mapped.filter((candle, index) => index === 0 || candle.time > mapped[index - 1].time);
}

export function movingAverage(candles, period = 20) {
  if (!Number.isInteger(period) || period < 1) throw new TypeError("Period must be a positive integer.");
  return candles.flatMap((candle, index) => index + 1 < period ? [] : [{
    time: candle.time,
    value: candles.slice(index + 1 - period, index + 1).reduce((sum, item) => sum + item.close, 0) / period,
  }]);
}

export function mergeCandlePages(current, older) {
  const byTime = new Map();
  for (const candle of [...older, ...current]) byTime.set(candle.timestamp, candle);
  return [...byTime.values()].sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp));
}

function alignToCandle(timestamp, candleData, timeframe) {
  const target = Math.floor(Date.parse(timestamp) / 1000);
  if (!Number.isFinite(target) || !candleData.length) return null;
  let closest = null;
  for (const candle of candleData) {
    const difference = Math.abs(candle.time - target);
    if (!closest || difference < closest.difference) closest = { time: candle.time, difference };
  }
  return closest.difference <= (TIMEFRAME_SECONDS[timeframe] ?? 0) ? closest.time : null;
}

export function mapPaperHistoryMarkers(cycles = [], positions = [], candleData = [], timeframe = "1h") {
  const markers = [];
  const seen = new Set();
  const add = (identity, timestamp, marker) => {
    if (seen.has(identity)) return;
    const time = alignToCandle(timestamp, candleData, timeframe);
    if (time === null) return;
    seen.add(identity);
    markers.push({ time, ...marker });
  };

  for (const cycle of cycles) {
    const decision = cycle?.decision;
    const action = decision?.action;
    const side = decision?.proposal?.side;
    if (action === "no_trade") {
      add(`cycle:${cycle.cycle_id}:decision`, cycle.candle_timestamp, {
        position: "aboveBar", color: "#aab6c5", shape: "circle", text: "AI NO TRADE",
      });
    } else if (action === "propose" && ["BUY", "SELL"].includes(side)) {
      add(`cycle:${cycle.cycle_id}:decision`, cycle.candle_timestamp, {
        position: side === "BUY" ? "belowBar" : "aboveBar",
        color: side === "BUY" ? "#56a6ef" : "#bd83e8",
        shape: side === "BUY" ? "arrowUp" : "arrowDown", text: `AI ${side}`,
      });
    }
  }

  for (const position of positions) {
    if (!position?.position_id || !["BUY", "SELL"].includes(position.side)) continue;
    add(`position:${position.position_id}:entry`, position.opened_at, {
      position: position.side === "BUY" ? "belowBar" : "aboveBar",
      color: "#42c9a5", shape: "circle", text: `PAPER ENTRY ${position.side}`,
    });
    const exitEvent = position.events?.find((event) => event.action === "closed");
    const exitTimestamp = exitEvent?.candle_timestamp ?? position.closed_at;
    if (position.status !== "open" && exitTimestamp) {
      const reason = exitEvent?.details?.reason ?? position.close_reason ?? "closed";
      const outcome = position.outcome === "win" ? "WIN" : position.outcome === "loss" ? "LOSS" : "BREAKEVEN";
      add(`position:${position.position_id}:exit`, exitTimestamp, {
        position: position.side === "BUY" ? "aboveBar" : "belowBar",
        color: outcome === "WIN" ? "#42c9a5" : outcome === "LOSS" ? "#ed6674" : "#aab6c5",
        shape: "square", text: `PAPER ${outcome} · ${String(reason).replaceAll("_", " ").toUpperCase()}`,
      });
    }
  }
  return markers.sort((a, b) => a.time - b.time || a.text.localeCompare(b.text));
}
