import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";

const chartMocks = vi.hoisted(() => {
  const series = { setData: vi.fn(), createPriceLine: vi.fn() };
  const timeScale = {
    fitContent: vi.fn(), getVisibleRange: vi.fn(() => null), setVisibleRange: vi.fn(), subscribeVisibleLogicalRangeChange: vi.fn(), unsubscribeVisibleLogicalRangeChange: vi.fn(),
  };
  const chart = {
    addSeries: vi.fn(() => series), remove: vi.fn(), applyOptions: vi.fn(),
    addPane: vi.fn(() => ({ setStretchFactor: vi.fn(), addSeries: vi.fn(() => series) })),
    subscribeCrosshairMove: vi.fn(), unsubscribeCrosshairMove: vi.fn(), timeScale: vi.fn(() => timeScale),
    priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
  };
  return { chart, series, timeScale, createChart: vi.fn(() => chart), createSeriesMarkers: vi.fn(() => ({ detach: vi.fn() })) };
});

vi.mock("lightweight-charts", () => ({
  CandlestickSeries: "candles", HistogramSeries: "volume", LineSeries: "line", ColorType: { Solid: 0 },
  createChart: chartMocks.createChart, createSeriesMarkers: chartMocks.createSeriesMarkers,
}));

import CandleChart from "./CandleChart.jsx";

const response = {
  source: "twelve_data", retrieval_status: "success", retrieved_at: "2026-01-01T02:00:00Z",
  candles: Array.from({ length: 21 }, (_, index) => ({
    timestamp: new Date(Date.UTC(2026, 0, 1, index)).toISOString(), open: "1.1", high: "1.3", low: "1.0", close: "1.2", volume: "10", data_status: "historical",
  })),
};

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  chartMocks.createChart.mockClear();
  chartMocks.chart.remove.mockClear();
});

describe("interactive candle chart", () => {
  it("shows loading and error states without creating a chart", () => {
    const { rerender } = render(<CandleChart state="loading" symbol="EUR/USD" timeframe="1h" />);
    expect(screen.getByRole("status")).toHaveTextContent("Loading provider candles");
    rerender(<CandleChart state="error" message="provider unavailable" symbol="EUR/USD" timeframe="1h" />);
    expect(screen.getByRole("alert")).toHaveTextContent("provider unavailable");
    expect(chartMocks.createChart).not.toHaveBeenCalled();
  });

  it("creates the interactive chart and cleans chart subscriptions and resize observer", () => {
    const disconnect = vi.fn();
    vi.stubGlobal("ResizeObserver", class { observe = vi.fn(); disconnect = disconnect; constructor(callback) { this.callback = callback; } });
    const view = render(<CandleChart data={response} state="loaded" symbol="EUR/USD" timeframe="1h" />);
    expect(screen.getByTestId("lightweight-chart")).toBeInTheDocument();
    expect(screen.getByText(/Twelve Data · retrieval success/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Charts by TradingView" })).toHaveAttribute("href", "https://www.tradingview.com/");
    expect(screen.getByRole("link", { name: "Apache 2.0 license" })).toHaveAttribute("href", "https://www.apache.org/licenses/LICENSE-2.0");
    expect(chartMocks.createChart).toHaveBeenCalledOnce();
    expect(chartMocks.chart.addSeries).toHaveBeenCalledTimes(2);
    expect(chartMocks.chart.addPane).toHaveBeenCalledOnce();
    view.unmount();
    expect(chartMocks.chart.remove).toHaveBeenCalledOnce();
    expect(chartMocks.chart.unsubscribeCrosshairMove).toHaveBeenCalledOnce();
    expect(chartMocks.timeScale.unsubscribeVisibleLogicalRangeChange).toHaveBeenCalledOnce();
    expect(disconnect).toHaveBeenCalledOnce();
  });
});
