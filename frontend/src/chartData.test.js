import { describe, expect, it } from "vitest";
import { convertCandlesToChartData, mergeCandlePages, movingAverage, TIMEFRAME_SECONDS } from "./chartData.js";

const candle = (timestamp, close = "1.2") => ({ timestamp, open: "1.1", high: "1.3", low: "1.0", close, volume: "12" });

describe("chart data conversion", () => {
  it("converts UTC OHLC values and orders candles chronologically", () => {
    const result = convertCandlesToChartData([candle("2026-01-01T01:00:00Z"), candle("2026-01-01T00:00:00Z")]);
    expect(result.map(({ time }) => time)).toEqual([1767225600, 1767229200]);
    expect(result[0]).toMatchObject({ open: 1.1, high: 1.3, low: 1, close: 1.2, volume: 12 });
  });

  it("deduplicates overlapping history pages and computes an SMA only from closes", () => {
    const older = [candle("2026-01-01T00:00:00Z")];
    const current = [candle("2026-01-01T00:00:00Z", "1.25"), candle("2026-01-01T01:00:00Z", "1.2")];
    expect(mergeCandlePages(current, older)).toHaveLength(2);
    expect(mergeCandlePages(current, older)[0].close).toBe("1.25");
    expect(movingAverage(convertCandlesToChartData(current), 2)).toEqual([{ time: 1767229200, value: 1.225 }]);
  });

  it("rejects malformed OHLC and exposes the supported timeframe intervals", () => {
    expect(() => convertCandlesToChartData([{ ...candle("2026-01-01T00:00:00Z"), high: "0.9" }])).toThrow("invalid");
    expect(TIMEFRAME_SECONDS).toMatchObject({ "1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400 });
  });
});
