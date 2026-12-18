import { useEffect, useRef, useState } from "react";
import {
  CandlestickSeries,
  ColorType,
  createChart,
  createSeriesMarkers,
  HistogramSeries,
  LineSeries,
} from "lightweight-charts";
import { convertCandlesToChartData, mapPaperHistoryMarkers, movingAverage } from "./chartData.js";

const PRICE_COLORS = { up: "#2bc48a", down: "#ed6674" };

function assessmentLines(analysis, symbol, timeframe) {
  if (analysis?.instrument !== symbol || analysis?.timeframe !== timeframe) return [];
  const assessment = analysis?.features?.assessment;
  return [
    ["Support", assessment?.support, "#37a9cf"],
    ["Resistance", assessment?.resistance, "#e0a654"],
  ].filter(([, value]) => Number.isFinite(Number(value)) && Number(value) > 0);
}

export default function CandleChart({ data, state, message, symbol, timeframe, onLoadOlder, loadingOlder = false, analysis, historicalCycles = [], paperPositions = [] }) {
  const hostRef = useRef(null);
  const chartRef = useRef(null);
  const candleSeriesRef = useRef(null);
  const olderCallbackRef = useRef(onLoadOlder);
  const olderBusyRef = useRef(false);
  const visibleRangeRef = useRef(null);
  const [ohlc, setOhlc] = useState(null);
  const [chartError, setChartError] = useState("");
  olderCallbackRef.current = onLoadOlder;

  useEffect(() => {
    if (state !== "loaded" || !data?.candles?.length || !hostRef.current) return undefined;
    let chart;
    let series;
    let markerPlugin;
    let observer;
    let onCrosshair;
    let onRange;
    let dataPoints;
    try {
      dataPoints = convertCandlesToChartData(data.candles);
      if (!dataPoints.length) return undefined;
      chart = createChart(hostRef.current, {
        width: Math.max(hostRef.current.clientWidth, 320),
        height: Math.max(hostRef.current.clientHeight, 300),
        layout: { background: { type: ColorType.Solid, color: "#111923" }, textColor: "#aab6c5", attributionLogo: true },
        grid: { vertLines: { color: "#26313d" }, horzLines: { color: "#26313d" } },
        crosshair: { mode: 0 },
        rightPriceScale: { borderColor: "#34404d", scaleMargins: { top: 0.08, bottom: 0.2 } },
        timeScale: { borderColor: "#34404d", timeVisible: true, secondsVisible: false, rightOffset: 3, fixLeftEdge: false },
        handleScroll: { mouseWheel: true, pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false },
        handleScale: { mouseWheel: true, pinch: true, axisPressedMouseMove: true },
      });
      series = chart.addSeries(CandlestickSeries, {
        upColor: PRICE_COLORS.up, downColor: PRICE_COLORS.down,
        borderUpColor: PRICE_COLORS.up, borderDownColor: PRICE_COLORS.down,
        wickUpColor: PRICE_COLORS.up, wickDownColor: PRICE_COLORS.down,
      });
      chartRef.current = chart;
      candleSeriesRef.current = series;
      series.setData(dataPoints);
      const volumeByTime = new Map(data.candles.map((item) => [Math.floor(Date.parse(item.timestamp) / 1000), item.volume]));
      const volumePoints = dataPoints.flatMap((candle) => {
        const raw = volumeByTime.get(candle.time);
        const value = raw == null ? NaN : Number(raw);
        return Number.isFinite(value) && value >= 0 ? [{ time: candle.time, value, color: candle.close >= candle.open ? "rgba(43,196,138,.45)" : "rgba(237,102,116,.45)" }] : [];
      });
      const reliableVolume = volumePoints.length >= Math.max(2, Math.ceil(dataPoints.length * 0.9));
      if (reliableVolume) {
        const pane = chart.addPane();
        pane.setStretchFactor(0.22);
        const volumeSeries = pane.addSeries(HistogramSeries, { priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false });
        volumeSeries.setData(volumePoints);
      }
      if (dataPoints.length >= 20) {
        chart.addSeries(LineSeries, { color: "#83a9f4", lineWidth: 2, title: "SMA 20", priceLineVisible: false, lastValueVisible: false }).setData(movingAverage(dataPoints, 20));
      }
      for (const [title, value, color] of assessmentLines(analysis, symbol, timeframe)) {
        series.createPriceLine({ price: Number(value), color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title });
      }
      const matchingOpenPositions = paperPositions.filter((position) => position.symbol === symbol && position.timeframe === timeframe && position.status === "open");
      for (const paperPosition of matchingOpenPositions) {
        for (const [title, value, color] of [
          ["Paper entry", paperPosition.entry_price, "#86a9ed"],
          ["Paper stop", paperPosition.stop_loss, "#ed6674"],
          ["Paper target", paperPosition.take_profit, "#2bc48a"],
        ]) {
          if (Number.isFinite(Number(value)) && Number(value) > 0) series.createPriceLine({ price: Number(value), color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title: `${title} · ${paperPosition.side}` });
        }
      }
      const markerData = mapPaperHistoryMarkers(
        historicalCycles.filter((cycle) => cycle.instrument === symbol && cycle.timeframe === timeframe),
        paperPositions,
        dataPoints,
        timeframe,
      );
      if (markerData.length) markerPlugin = createSeriesMarkers(series, markerData);
      onCrosshair = (param) => {
        const value = param.seriesData.get(series);
        setOhlc(value ? { open: value.open, high: value.high, low: value.low, close: value.close } : null);
      };
      chart.subscribeCrosshairMove(onCrosshair);
      onRange = (range) => {
        if (range && range.from < 5 && !olderBusyRef.current && olderCallbackRef.current) {
          olderBusyRef.current = true;
          Promise.resolve(olderCallbackRef.current(data.candles[0]?.timestamp)).finally(() => { olderBusyRef.current = false; });
        }
      };
      chart.timeScale().subscribeVisibleLogicalRangeChange(onRange);
      observer = new ResizeObserver(([entry]) => {
        if (entry?.contentRect.width > 0 && entry?.contentRect.height > 0) chart.applyOptions({
          width: Math.floor(entry.contentRect.width), height: Math.floor(entry.contentRect.height),
        });
      });
      observer.observe(hostRef.current);
      if (visibleRangeRef.current) chart.timeScale().setVisibleRange(visibleRangeRef.current);
      else chart.timeScale().fitContent();
      setChartError("");
    } catch {
      chart?.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
      setChartError("The chart could not display this candle response.");
    }
    return () => {
      visibleRangeRef.current = chart?.timeScale().getVisibleRange() ?? visibleRangeRef.current;
      observer?.disconnect();
      if (onCrosshair) chart?.unsubscribeCrosshairMove(onCrosshair);
      if (onRange) chart?.timeScale().unsubscribeVisibleLogicalRangeChange(onRange);
      markerPlugin?.detach();
      chart?.remove();
      chartRef.current = null;
      candleSeriesRef.current = null;
    };
  }, [state, data, symbol, timeframe, analysis, historicalCycles, paperPositions]);

  if (state === "loading") return <div className="chart-state" role="status">Loading provider candles…</div>;
  if (state === "error") return <div className="chart-state chart-error" role="alert">Candles unavailable: {message}</div>;
  if (state === "empty" || !data?.candles?.length) return <div className="chart-state">No provider candles were returned.</div>;
  const source = data.source === "twelve_data" ? "Twelve Data" : data.source === "synthetic" ? "Synthetic data" : data.source;
  return (
    <section className="chart-panel" aria-label={`${symbol} interactive candlestick chart`}>
      <div className="chart-heading">
        <div><span className="eyebrow">PRICE ACTION · {symbol}</span><h3>{timeframe} candlesticks</h3></div>
        <div className="chart-ohlc" aria-live="polite">{ohlc ? <>O {ohlc.open} · H {ohlc.high} · L {ohlc.low} · C {ohlc.close}</> : "Hover chart for OHLC"}</div>
      </div>
      {chartError ? <div className="chart-state chart-error" role="alert">{chartError}</div> : <div className="chart-canvas" ref={hostRef} data-testid="lightweight-chart" />}
      {loadingOlder && <div className="chart-history-loading" role="status">Loading earlier candles…</div>}
      <div className="chart-footer">
        <span>{data.candles.length} candles · {source} · retrieval {data.retrieval_status}</span>
        <span>Latest candle {data.candles.at(-1)?.timestamp ? new Date(data.candles.at(-1).timestamp).toLocaleString() : "unavailable"} · {data.candles.at(-1)?.data_status ?? "status unavailable"}</span>
        <span>Retrieved {data.retrieved_at ? new Date(data.retrieved_at).toLocaleString() : "time unavailable"}</span>
        <span>Scroll left to load history · wheel to zoom · drag to pan</span>
      </div>
      <div className="chart-marker-legend" aria-label="Paper chart markers">
        <span>AI decision markers</span><span>Paper entry / exit markers</span><span>Open paper-position levels only</span>
      </div>
      <div className="chart-attribution"><a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">Charts by TradingView</a> · Lightweight Charts™ · <a href="https://www.apache.org/licenses/LICENSE-2.0" target="_blank" rel="noreferrer">Apache 2.0 license</a></div>
    </section>
  );
}
