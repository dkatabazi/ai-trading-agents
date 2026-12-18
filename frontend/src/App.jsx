import { useEffect, useRef, useState } from "react";
import {
  fetchHealth,
  fetchMarketFeatures,
  fetchMarketCandles,
  fetchSimulationAnalysis,
  fetchSimulationById,
  fetchSimulationHistory,
  createMarketAnalysis,
  createTeamCycle,
  formatDataSource,
  fetchTeamDecisionHistory,
  fetchPaperPositionHistory,
  fetchPaperAccount,
} from "./api.js";
import CandleChart from "./CandleChart.jsx";
import { mergeCandlePages } from "./chartData.js";

const INSTRUMENTS = ["EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "USD/CAD", "AUD/USD", "NZD/USD", "XAU/USD"];
const TIMEFRAMES = ["4h", "1h", "15m", "5m", "1m", "1d"];
const NAV_ITEMS = [
  ["overview", "Overview", "⌂"],
  ["markets", "Market intelligence", "◈"],
  ["agents", "AI agent centre", "✳"],
  ["laboratory", "Simulation lab", "⏵"],
  ["history", "Simulation history", "◷"],
  ["operations", "System operations", "▤"],
  ["help", "Settings & help", "⚙"],
];

const PAGE_COPY = {
  overview: ["Your intelligence workspace", "Review market data from the configured provider and explore hypothetical scenarios."],
  markets: ["Market intelligence", "Historical market data and evidence from the configured provider."],
  agents: ["AI team & paper cycles", "Generate server-side decisions from completed provider candles and review simulated account effects."],
  laboratory: ["Simulation laboratory", "Evaluate a hypothetical proposal against validated provider data. No order is placed."],
  history: ["Simulation history", "Browse and inspect previously saved simulation-only analysis."],
  operations: ["System operations", "Service readiness and backup status reported by the application API."],
  help: ["Settings & help", "Understand this platform, its active data source, and its simulation-only boundaries."],
};

function formatTime(value, fallback = "Not available") {
  if (!value) return fallback;
  const date = new Date(value);
  return Number.isNaN(date.valueOf()) ? fallback : date.toLocaleString();
}

function statusLabel(value) {
  if (!value) return "Unknown";
  return String(value).replaceAll("_", " ");
}

function Panel({ children, className = "", ...props }) {
  return <section className={`panel ${className}`} {...props}>{children}</section>;
}

function SectionHeading({ eyebrow, title, action }) {
  return (
    <div className="section-heading">
      <div>
        <span className="eyebrow">{eyebrow}</span>
        <h2>{title}</h2>
      </div>
      {action}
    </div>
  );
}

function StatusPill({ children, tone = "neutral" }) {
  return <span className={`status-pill ${tone}`}><i aria-hidden="true" />{children}</span>;
}

function EmptyState({ title, children, action }) {
  return (
    <div className="empty-state">
      <span className="empty-icon" aria-hidden="true">◇</span>
      <h3>{title}</h3>
      <p>{children}</p>
      {action}
    </div>
  );
}

function FeatureCard({ title, value, detail, tone = "neutral", icon }) {
  return (
    <article className="metric-card">
      <div className="metric-top"><span className="metric-icon">{icon}</span><span className="eyebrow">{title}</span></div>
      <strong className={`metric-value ${tone}`}>{value ?? "—"}</strong>
      <span className="metric-detail">{detail}</span>
    </article>
  );
}

function AgentCard({ name, subtitle, assessment, highlight }) {
  const status = assessment?.status;
  const vote = status === "evaluated"
    ? assessment.vote === 1 ? "AGREES" : "DISAGREES"
    : "NOT EVALUATED";
  const note = assessment?.assessment?.note ??
    (assessment?.assessment?.rr != null
      ? `Reward / risk: ${assessment.assessment.rr}`
      : assessment?.assessment
        ? Object.entries(assessment.assessment).map(([key, value]) => `${statusLabel(key)}: ${value}`).join(" · ")
        : "Run an analysis to see this agent's assessment.");
  return (
    <article className={`agent-panel ${highlight ? "decision-agent" : ""}`}>
      <div className="agent-panel-top">
        <span className="agent-avatar">{name.slice(0, 1)}</span>
        <StatusPill tone={status === "evaluated" ? assessment.vote === 1 ? "good" : "bad" : "neutral"}>{vote}</StatusPill>
      </div>
      <h3>{name}</h3>
      <p className="agent-subtitle">{subtitle}</p>
      <div className="agent-assessment">{note}</div>
      {highlight && <div className="agent-reason">{assessment?.reason ?? "Final coordinator outcome appears after analysis."}</div>}
    </article>
  );
}

function HistoryRows({ page, onSelect }) {
  if (!page?.items?.length) {
    return <EmptyState title="No saved simulations yet">Completed analysis will appear here with its timestamp, instrument and outcome.</EmptyState>;
  }
  return (
    <div className="table-wrap">
      <table>
        <thead><tr><th>Instrument</th><th>Created</th><th>Data</th><th>Outcome</th><th /></tr></thead>
        <tbody>
          {page.items.map((item) => (
            <tr key={item.request_id}>
              <td><strong>{item.instrument}</strong><small>{item.timeframe} interval</small></td>
              <td>{formatTime(item.requested_at)}</td>
          <td><span className="synthetic-tag">{formatDataSource(item.data.source)}</span></td>
              <td>{typeof item.decision.approved === "boolean" ? <StatusPill tone={item.decision.approved ? "good" : "bad"}>{item.decision.approved ? "Approved" : "Rejected"}</StatusPill> : <StatusPill tone="info">{item.decision.outlook ?? "Unavailable"}</StatusPill>}</td>
              <td><button className="text-button" type="button" onClick={() => onSelect(item.request_id)}>View details →</button></td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}


export default function App() {
  const [page, setPage] = useState("overview");
  const [symbol, setSymbol] = useState(INSTRUMENTS[0]);
  const [timeframe, setTimeframe] = useState(TIMEFRAMES[0]);
  const [health, setHealth] = useState("loading");
  const [healthMessage, setHealthMessage] = useState("");
  const [systemStatus, setSystemStatus] = useState(null);
  const [market, setMarket] = useState({ state: "loading", message: "", body: null });
  const [candles, setCandles] = useState({ state: "loading", message: "", body: null });
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [paperHistory, setPaperHistory] = useState({ state: "loading", message: "", cycles: [], positions: [], account: null });
  const [analysis, setAnalysis] = useState({ state: "idle", body: null, message: "" });
  const [teamCycle, setTeamCycle] = useState({ state: "idle", body: null, message: "" });
  const [side, setSide] = useState("BUY");
  const [entry, setEntry] = useState("");
  const [stop, setStop] = useState("");
  const [target, setTarget] = useState("");
  const [simulation, setSimulation] = useState({ state: "idle", message: "", body: null });
  const [history, setHistory] = useState({ state: "loading", message: "", page: null });
  const [historyOffset, setHistoryOffset] = useState(0);
  const [historyRefresh, setHistoryRefresh] = useState(0);
  const [historySelection, setHistorySelection] = useState({ state: "idle", message: "", body: null });
  const simulationController = useRef(null);

  useEffect(() => () => simulationController.current?.abort(), [symbol, timeframe]);

  useEffect(() => {
    let active = true;
    let controller;
    let loading = false;
    async function refreshHealth() {
      if (loading) return;
      loading = true;
      controller = new AbortController();
      try {
        const status = await fetchHealth(controller.signal);
        if (active) {
          setSystemStatus(status);
          setHealth(status.status === "healthy" ? "online" : "degraded");
          setHealthMessage(status.database.connected ? "" : "SQLite database is unavailable.");
        }
      } catch (error) {
        if (active && error.name !== "AbortError") {
          setHealth("offline");
          setHealthMessage(error.message);
          setSystemStatus(null);
        }
      } finally {
        loading = false;
      }
    }
    refreshHealth();
    const timer = window.setInterval(refreshHealth, 15000);
    return () => {
      active = false;
      window.clearInterval(timer);
      controller?.abort();
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setMarket({ state: "loading", message: "", body: null });
    fetchMarketFeatures({ symbol, timeframe, signal: controller.signal })
      .then((body) => {
        const retrieval = body.evidence[0].retrieval_status;
        setMarket({
          state: retrieval === "empty" ? "empty" : "loaded",
          message: retrieval === "empty" ? "No candles were returned for this interval." : "",
          body,
        });
      })
      .catch((error) => {
        if (error.name !== "AbortError") setMarket({ state: "error", message: error.message, body: null });
      });
    return () => controller.abort();
  }, [symbol, timeframe]);

  useEffect(() => {
    const controller = new AbortController();
    setPaperHistory({ state: "loading", message: "", cycles: [], positions: [], account: null });
    Promise.all([
      fetchTeamDecisionHistory({ symbol, timeframe, limit: 100, signal: controller.signal }),
      fetchPaperPositionHistory({ symbol, timeframe, limit: 100, signal: controller.signal }),
      fetchPaperAccount(controller.signal),
    ]).then(([cycles, positions, account]) => {
      setPaperHistory({ state: "loaded", message: "", cycles: cycles.items, positions: positions.items, account });
    }).catch((error) => {
      if (error.name !== "AbortError") setPaperHistory((current) => ({ ...current, state: "error", message: error.message }));
    });
    return () => controller.abort();
  }, [symbol, timeframe, teamCycle.body?.cycle_id]);

  useEffect(() => {
    const controller = new AbortController();
    setCandles({ state: "loading", message: "", body: null });
    fetchMarketCandles(symbol, timeframe, controller.signal)
      .then((body) => setCandles({
        state: body.candles.length ? "loaded" : "empty",
        message: "",
        body,
      }))
      .catch((error) => {
        if (error.name !== "AbortError") {
          setCandles({ state: "error", message: error.message, body: null });
        }
      });
    return () => controller.abort();
  }, [symbol, timeframe]);

  useEffect(() => {
    const controller = new AbortController();
    setHistory({ state: "loading", message: "", page: null });
    fetchSimulationHistory({ limit: 10, offset: historyOffset, signal: controller.signal })
      .then((result) => setHistory({ state: "loaded", message: "", page: result }))
      .catch((error) => {
        if (error.name !== "AbortError") setHistory({ state: "error", message: error.message, page: null });
      });
    return () => controller.abort();
  }, [historyOffset, historyRefresh]);

  async function submitSimulation(event) {
    event.preventDefault();
    const controller = new AbortController();
    simulationController.current?.abort();
    simulationController.current = controller;
    setSimulation({ state: "loading", message: "", body: null });
    try {
      const body = await fetchSimulationAnalysis({
        symbol,
        timeframe,
        signal: controller.signal,
        proposal: {
          decision: { side, entry, sl: stop, tp: target },
        },
      });
      setSimulation({ state: "loaded", message: "", body });
      setHistoryOffset(0);
      setHistoryRefresh((current) => current + 1);
    } catch (error) {
      if (error.name !== "AbortError") setSimulation({ state: "error", message: error.message, body: null });
    }
  }

  async function refreshAnalysis() {
    setAnalysis({ state: "loading", body: null, message: "" });
    try { const body = await createMarketAnalysis({ symbol, timeframe }); setAnalysis({ state: "loaded", body, message: "" }); setHistoryRefresh(v => v + 1); }
    catch (error) { setAnalysis({ state: "error", body: null, message: error.message }); }
  }

  async function runTeamCycle() {
    setTeamCycle({ state: "loading", body: null, message: "" });
    try {
      const body = await createTeamCycle({ symbol, timeframe });
      setTeamCycle({ state: "loaded", body, message: "" });
    } catch (error) {
      setTeamCycle({ state: "error", body: null, message: error.message });
    }
  }

  async function loadOlderCandles(oldestTimestamp) {
    if (!oldestTimestamp || loadingOlder) return;
    setLoadingOlder(true);
    try {
      const page = await fetchMarketCandles(symbol, timeframe, undefined, { end: new Date(Date.parse(oldestTimestamp) - 1).toISOString() });
      if (page.candles.length) {
        const [olderCycles, olderPositions] = await Promise.all([
          fetchTeamDecisionHistory({ symbol, timeframe, start: page.candles[0].timestamp, end: oldestTimestamp, limit: 100 }),
          fetchPaperPositionHistory({ symbol, timeframe, start: page.candles[0].timestamp, end: oldestTimestamp, limit: 100 }),
        ]);
        setPaperHistory((current) => ({
          ...current,
          cycles: [...new Map([...current.cycles, ...olderCycles.items].map((item) => [item.cycle_id, item])).values()],
          positions: [...new Map([...current.positions, ...olderPositions.items].map((item) => [item.position_id, item])).values()],
        }));
      }
      setCandles((current) => {
        if (!current.body || current.body.symbol !== symbol || current.body.timeframe !== timeframe) return current;
        const merged = mergeCandlePages(current.body.candles, page.candles);
        if (merged.length === current.body.candles.length) return current;
        return { ...current, body: { ...current.body, candles: merged } };
      });
    } catch (error) {
      setPaperHistory((current) => ({ ...current, message: error.message || "Older saved paper history is unavailable." }));
    } finally {
      setLoadingOlder(false);
    }
  }

  async function selectHistoryItem(id) {
    setPage("history");
    setHistorySelection({ state: "loading", message: "", body: null });
    try {
      const body = await fetchSimulationById(id);
      setHistorySelection({ state: "loaded", message: "", body });
    } catch (error) {
      setHistorySelection({ state: "error", message: error.message, body: null });
    }
  }

  const marketDecision = market.body?.decision;
  const evidence = market.body?.evidence?.[0];
  const activeCopy = PAGE_COPY[page];
  const backup = systemStatus?.backup;
  const agentAssessments = simulation.body?.agent_assessments;
  const yesVotes = agentAssessments?.filter((item) => item.status === "evaluated" && item.vote === 1).length;

  function goTo(nextPage) {
    setPage(nextPage);
  }

  function renderSimulationForm() {
    return (
      <form className="proposal-form" onSubmit={submitSimulation}>
        <div className="direction-control" role="group" aria-label="Proposal direction">
          {["BUY", "SELL"].map((direction) => (
            <button type="button" key={direction} className={side === direction ? "selected" : ""} onClick={() => setSide(direction)}>{direction}</button>
          ))}
        </div>
        <label>Entry price<input aria-label="Entry price" inputMode="decimal" value={entry} onChange={(event) => setEntry(event.target.value)} placeholder="e.g. 1.0850" required /></label>
        <label>Stop price<input aria-label="Stop price" inputMode="decimal" value={stop} onChange={(event) => setStop(event.target.value)} placeholder="Hypothetical stop" required /></label>
        <label>Target price<input aria-label="Target price" inputMode="decimal" value={target} onChange={(event) => setTarget(event.target.value)} placeholder="Hypothetical target" required /></label>
        <p className="policy-note">Server risk policy: minimum reward / risk is fixed at 1.5 for every simulation.</p>
        <button className="button primary submit-button" type="submit" disabled={simulation.state === "loading"}>
          {simulation.state === "loading" ? "Assessing proposal…" : "Run simulation analysis"}
          <span aria-hidden="true">→</span>
        </button>
      </form>
    );
  }

  function renderSimulationResult() {
    if (simulation.state === "loading") return <div className="inline-state" role="status"><span className="spinner" />Evaluating with the configured historical data provider…</div>;
    if (simulation.state === "error") return <div className="callout danger" role="alert"><strong>Analysis could not be completed</strong><span>{simulation.message}</span></div>;
    if (!simulation.body) return null;
    return (
      <div className="result-block" aria-live="polite">
        <div className={`decision-banner ${simulation.body.decision.approved ? "approved" : "rejected"}`}>
          <div><span className="eyebrow">SIMULATION DECISION</span><h3>{simulation.body.decision.approved ? "Approved for simulation" : "Rejected by simulation checks"}</h3><p>{simulation.body.explanation}</p></div>
          <span className="decision-count">{yesVotes ?? 0}<small> / 3 agree</small></span>
        </div>
        <div className="agent-grid">
          {simulation.body.agent_assessments.map((assessment) => (
            <AgentCard key={assessment.agent} name={assessment.agent.replace("_", " ")} subtitle="Feature-backed voter" assessment={assessment} />
          ))}
          <AgentCard name="DecisionAI" subtitle="Final coordinator gate" highlight assessment={{ status: "evaluated", vote: simulation.body.decision.approved ? 1 : 0, reason: simulation.body.decision.reason, assessment: { note: simulation.body.decision.reason } }} />
        </div>
        <p className="result-meta">{formatDataSource(simulation.body.data.source)} · {simulation.body.data.retrieval_status} · {simulation.body.data.candle_count} candles · {formatTime(simulation.body.data.timestamp, "Candle time unavailable")} · ID {simulation.body.request_id}</p>
      </div>
    );
  }

  function renderMarketDetails(compact = false) {
    const readiness = marketDecision?.status;
    return (
      <>
        <div className="market-controls">
          <button className="button primary" type="button" onClick={refreshAnalysis} disabled={analysis.state === "loading"}>{analysis.state === "loading" ? "Analyzing…" : "Refresh & save analysis"}</button>
          <label>Instrument<select aria-label="Instrument" value={symbol} onChange={(event) => setSymbol(event.target.value)}>{INSTRUMENTS.map((item) => <option key={item}>{item}</option>)}</select></label>
          <label>Timeframe<select aria-label="Timeframe" value={timeframe} onChange={(event) => setTimeframe(event.target.value)}>{TIMEFRAMES.map((item) => <option key={item}>{item}</option>)}</select></label>
          <StatusPill tone="info">{candles.body ? `${formatDataSource(candles.body.source)} · ${candles.body.retrieval_status}` : "Provider source unavailable"}</StatusPill>
        </div>
        <CandleChart key={`${symbol}:${timeframe}`} data={candles.body} state={candles.state} message={candles.message} symbol={symbol} timeframe={timeframe} onLoadOlder={loadOlderCandles} loadingOlder={loadingOlder} analysis={analysis.body} historicalCycles={paperHistory.cycles} paperPositions={paperHistory.positions} />
        {paperHistory.state === "loading" && <div className="inline-state" role="status"><span className="spinner" />Loading saved team decisions and paper positions…</div>}
        {paperHistory.state === "error" && <div className="callout danger" role="alert"><strong>Saved paper history unavailable</strong><span>{paperHistory.message}</span></div>}
        {paperHistory.state === "loaded" && <section className="paper-history-summary" aria-label="Shared paper account and historical positions">
          <div className="paper-history-account"><strong>Shared simulated account · {paperHistory.account.account.status}</strong><span>Cash {paperHistory.account.account.cash_balance} {paperHistory.account.account.currency} · equity {paperHistory.account.account.equity}</span><span>Realized P&amp;L {paperHistory.account.account.realized_pnl} · unrealized P&amp;L {paperHistory.account.account.unrealized_pnl}</span><span>Available {paperHistory.account.account.available_balance} · {paperHistory.account.open_positions_count} open / {paperHistory.account.completed_positions_count} completed paper positions</span></div>
          {!paperHistory.cycles.length && !paperHistory.positions.length ? <p>No saved team decisions or paper positions for this instrument and timeframe.</p> : <div className="paper-position-list">{paperHistory.positions.slice(0, 5).map((position) => <article key={position.position_id}><strong>{position.side} · {position.status} paper position</strong><span>Entry {position.entry_price} · {position.units} units{position.close_price ? ` · exit ${position.close_price}` : ""}</span><span>{position.outcome.toUpperCase()} · realized {position.realized_pnl} · {position.close_reason ?? "open"}</span></article>)}</div>}
          {paperHistory.message && <p role="status">{paperHistory.message}</p>}
        </section>}
        {analysis.state === "error" && <div className="callout danger" role="alert"><strong>Analysis unavailable</strong><span>{analysis.message}</span></div>}
        {analysis.body && <div className="feature-grid">
          <FeatureCard title="Latest price" value={analysis.body.features.assessment.price ?? "Unavailable"} detail={`${analysis.body.instrument} · ${analysis.body.data.source}`} />
          <FeatureCard title="Trend" value={analysis.body.features.assessment.trend.direction} detail={`Strength ${analysis.body.features.assessment.trend.strength_percent ?? "Unavailable"}%`} />
          <FeatureCard title="Outlook" value={analysis.body.decision.outlook} detail={`Confidence ${analysis.body.decision.confidence_percent ?? "Unavailable"}%`} />
          <FeatureCard title="Support / resistance" value={`${analysis.body.features.assessment.support ?? "Unavailable"} / ${analysis.body.features.assessment.resistance ?? "Unavailable"}`} detail={`${analysis.body.data.candle_count} candles · ${formatTime(analysis.body.data.timestamp)}`} />
          <FeatureCard title="Volatility · ATR %" value={analysis.body.features.assessment.volatility.percent ?? "Unavailable"} detail={analysis.body.features.assessment.volatility.method} />
          <FeatureCard title="Momentum" value={analysis.body.features.assessment.momentum.percent ?? "Unavailable"} detail={analysis.body.features.assessment.momentum.method} />
          <FeatureCard title="Structure" value={analysis.body.features.assessment.market_structure.assessment} detail={analysis.body.features.assessment.market_structure.evidence} />
          <FeatureCard title="Breakout / trap" value={`${analysis.body.features.assessment.breakout.status} / ${analysis.body.features.assessment.trap.status}`} detail={analysis.body.features.assessment.risk.evidence} />
        </div>}
        {analysis.body && <section className="feature-explainer" aria-label="Analysis evidence"><div><strong>Evidence and provenance</strong><p>Source: {analysis.body.data.source} · {analysis.body.data.retrieval_status} · Retrieved {formatTime(analysis.body.data.retrieved_at)}. Analysis ID {analysis.body.request_id}.</p><p>{analysis.body.features.assessment.evidence?.join(" ")}</p></div><div><strong>Agent assessments</strong>{analysis.body.agent_assessments.map((item) => <p key={item.agent}><b>{item.agent.replace("_", " ")}</b> · {item.status}: {item.conclusion ?? "Unavailable"}. {item.evidence}</p>)}</div></section>}
        {market.state === "loading" && <div className="inline-state" role="status"><span className="spinner" />Loading validated feature assessment…</div>}
        {market.state === "error" && <div className="callout danger" role="alert"><strong>Market data unavailable</strong><span>{market.message}</span></div>}
        {market.state === "empty" && <EmptyState title="No candles available">{market.message}</EmptyState>}
        {market.body && (
          <>
            <div className={`data-ribbon ${readiness === "READY" ? "ready" : "caution"}`}>
              <div><span className="eyebrow">FEATURE READINESS</span><strong>{statusLabel(readiness)}</strong></div>
              <span>{evidence?.candle_count ?? 0} historical candles · retrieved {formatTime(evidence?.retrieved_at)}</span>
              <StatusPill tone="info">{evidence?.source ?? "source unavailable"}</StatusPill>
            </div>
            <div className="feature-grid">
              <FeatureCard title="RSI · 14 period" value={marketDecision?.rsi?.value ?? "Unavailable"} detail={`${marketDecision?.rsi?.available_candles ?? 0} / ${marketDecision?.rsi?.required_candles ?? 15} closes`} tone="accent" icon="↗" />
              <FeatureCard title="Upper wick ratio" value={marketDecision?.wick?.upper_wick_ratio ?? "Unavailable"} detail="Latest candle · potential resistance" icon="⌃" />
              <FeatureCard title="Lower wick ratio" value={marketDecision?.wick?.lower_wick_ratio ?? "Unavailable"} detail="Latest candle · potential support" icon="⌄" />
              <FeatureCard title="Body ratio" value={marketDecision?.wick?.body_ratio ?? "Unavailable"} detail="Latest candle range composition" icon="▰" />
            </div>
            {!compact && (
              <div className="feature-explainer">
                <div><strong>Momentum assessment</strong><p>RSI uses the backend’s 14-period calculation. It is unavailable until sufficient historical closes are present.</p></div>
                <div><strong>Price-action context</strong><p>The candlestick chart displays the returned historical OHLC series. Wick and body ratios describe the latest returned candle.</p></div>
              </div>
            )}
          </>
        )}
      </>
    );
  }

  function renderRecentActivity() {
    const items = history.page?.items?.slice(0, 3) ?? [];
    if (history.state === "loading") return <div className="inline-state"><span className="spinner" />Loading recent activity…</div>;
    if (history.state === "error") return <div className="callout danger"><strong>History unavailable</strong><span>{history.message}</span></div>;
    if (!items.length) return <EmptyState title="A clean slate">Your completed simulation reviews will appear here.</EmptyState>;
    return <div className="activity-list">{items.map((item) => (
      <button className="activity-row" type="button" key={item.request_id} onClick={() => selectHistoryItem(item.request_id)}>
        <span className="activity-symbol">{item.instrument === "XAU/USD" ? "Au" : "€"}</span>
        <span className="activity-copy"><strong>{item.instrument} <small>{item.timeframe}</small></strong><small>{formatTime(item.requested_at)}</small></span>
              <StatusPill tone={typeof item.decision.approved === "boolean" ? (item.decision.approved ? "good" : "bad") : "info"}>{typeof item.decision.approved === "boolean" ? (item.decision.approved ? "Approved" : "Rejected") : (item.decision.outlook ?? "Analysis saved")}</StatusPill>
      </button>
    ))}</div>;
  }

  function renderContent() {
    if (page === "overview") return (
      <>
        <div className="welcome-hero">
        <div className="hero-copy"><span className="eyebrow">MARKET INTELLIGENCE · EDUCATIONAL</span><h2>Clarity for every<br /><em>simulation.</em></h2><p>Explore provider-sourced market context and review hypothetical scenarios. Source labels appear with each result.</p><div className="hero-actions"><button className="button primary" onClick={() => goTo("laboratory")}>Open simulation lab <span>→</span></button><button className="button secondary" onClick={() => goTo("markets")}>Explore markets</button></div></div>
          <div className="hero-orbit" aria-hidden="true"><div className="orbit orbit-one" /><div className="orbit orbit-two" /><div className="orbit-core"><span>MI</span><small>MARKET<br />SIGNAL</small></div><i className="orbit-point point-one" /><i className="orbit-point point-two" /><i className="orbit-point point-three" /></div>
          <div className="hero-footnote"><span className="pulse-dot" /> Configured historical feed <span className="foot-separator">·</span> Simulation only <span className="foot-separator">·</span> No execution</div>
        </div>
        <div className="instrument-grid">
          {INSTRUMENTS.map((instrument) => (
            <button className={`instrument-card ${symbol === instrument ? "active" : ""}`} type="button" key={instrument} onClick={() => { setSymbol(instrument); goTo("markets"); }}>
              <span className={`instrument-mark ${instrument === "XAU/USD" ? "gold" : ""}`}>{instrument === "XAU/USD" ? "Au" : "€"}</span>
              <span className="instrument-info"><strong>{instrument}</strong><small>{instrument === "XAU/USD" ? "Gold / US Dollar" : "Euro / US Dollar"}</small></span>
              <span className="instrument-state"><i />{symbol === instrument && market.state === "loaded" ? `${evidence?.source ?? "Provider"} · ${statusLabel(marketDecision?.status)}` : "Select to inspect"}<small>{symbol === instrument ? `${evidence?.candle_count ?? "—"} candles · ${timeframe}` : "Select to inspect"}</small></span>
              <span className="card-arrow">↗</span>
            </button>
          ))}
        </div>
        <div className="overview-grid">
          <Panel className="overview-market">
            <SectionHeading eyebrow="LIVE WORKSPACE · SIMULATED" title={`${symbol} market snapshot`} action={<button className="text-button" onClick={() => goTo("markets")}>Full analysis →</button>} />
            {renderMarketDetails(true)}
          </Panel>
          <Panel className="overview-activity">
            <SectionHeading eyebrow="PERSISTED REVIEWS" title="Recent activity" action={<button className="text-button" onClick={() => goTo("history")}>View history →</button>} />
            {renderRecentActivity()}
          </Panel>
        </div>
        <Panel className="quick-links">
          <div><span className="eyebrow">CONTINUE EXPLORING</span><h2>Your workspace, at a glance.</h2><p>Review market features, inspect AI reasoning, or open system operations.</p></div>
          <div className="quick-link-list">{[["agents", "AI agent centre", "Review the last committee"], ["operations", "System operations", "Health, backups and storage"], ["help", "Settings & help", "Platform scope and limitations"]].map(([id, title, sub]) => <button key={id} onClick={() => goTo(id)}><span>{title}<small>{sub}</small></span><b>→</b></button>)}</div>
        </Panel>
      </>
    );

    if (page === "markets") return (
      <Panel className="page-panel">
        <SectionHeading eyebrow="MARKET DATA · READ ONLY" title="Instrument intelligence" action={<StatusPill tone="info">Historical market data</StatusPill>} />
        <p className="page-intro">Historical OHLC candlesticks and backend-calculated indicators for read-only market analysis. Missing provider data remains unavailable.</p>
        {renderMarketDetails()}
      </Panel>
    );

    if (page === "agents") return (
      <>
      <Panel className="page-panel">
        <SectionHeading eyebrow="SERVER-DERIVED PAPER CYCLE" title="Run a team simulation" action={<StatusPill tone="info">No broker orders</StatusPill>} />
        <p className="page-intro">The server retrieves completed candles, constructs a proposal, asks TrendAI, TrapAI and RiskAI, then applies approved results to the shared simulated account. You do not enter a direction or prices.</p>
        <div className="market-controls">
          <label>Instrument<select aria-label="Team-cycle instrument" value={symbol} onChange={(event) => setSymbol(event.target.value)}>{INSTRUMENTS.map((item) => <option key={item}>{item}</option>)}</select></label>
          <label>Timeframe<select aria-label="Team-cycle timeframe" value={timeframe} onChange={(event) => setTimeframe(event.target.value)}>{TIMEFRAMES.map((item) => <option key={item}>{item}</option>)}</select></label>
          <button className="button primary" type="button" onClick={runTeamCycle} disabled={teamCycle.state === "loading"}>{teamCycle.state === "loading" ? "Running team cycle…" : "Run provider-backed cycle"}</button>
        </div>
        {teamCycle.state === "loading" && <div className="inline-state" role="status"><span className="spinner" />Waiting for completed provider candles and specialist assessments…</div>}
        {teamCycle.state === "error" && <div className="callout danger" role="alert"><strong>Team cycle unavailable</strong><span>{teamCycle.message}</span></div>}
        {teamCycle.body && <div className="result-block" aria-live="polite">
          <div className={`decision-banner ${teamCycle.body.team_decision.action === "propose" && teamCycle.body.paper_engine?.position ? "approved" : "rejected"}`}><div><span className="eyebrow">{teamCycle.body.cycle_status.replaceAll("_", " ").toUpperCase()}</span><h3>{teamCycle.body.team_decision.action === "propose" ? "Team proposal approved for paper simulation" : "No position opened"}</h3><p>{teamCycle.body.team_decision.rationale}</p></div><span className="decision-count">{teamCycle.body.risk_assessment.approved ? "RiskAI ✓" : "RiskAI veto"}</span></div>
          <p className="result-meta">{formatDataSource(teamCycle.body.data.source)} · {teamCycle.body.data.retrieval_status} · {teamCycle.body.data.candle_count} candles · {formatTime(teamCycle.body.data.candle_timestamp, "No completed candle")} · Cycle {teamCycle.body.cycle_id ?? "not created"}</p>
          {teamCycle.body.agent_assessments.length > 0 && <div className="agent-grid centre-grid">{teamCycle.body.agent_assessments.map((assessment) => <AgentCard key={assessment.agent} name={assessment.agent.replaceAll("_", " ")} subtitle={`Confidence ${assessment.confidence ?? "0"} · ${assessment.status.replaceAll("_", " ")}`} assessment={{ ...assessment, assessment: assessment.assessment ?? { note: assessment.evidence?.join(" · ") } }} />)}</div>}
          <section className="feature-explainer" aria-label="Paper cycle result"><div><strong>RiskAI and paper engine</strong><p>RiskAI: {teamCycle.body.risk_assessment.reason} · minimum reward / risk {teamCycle.body.risk_assessment.minimum_reward_risk}</p><p>Paper status: {teamCycle.body.paper_engine?.status ?? "not run"}. {teamCycle.body.paper_engine?.position ? `${teamCycle.body.paper_engine.position.side} ${teamCycle.body.paper_engine.position.units} units · entry ${teamCycle.body.paper_engine.position.entry_price}` : "No open position was created by this cycle."}</p></div>{teamCycle.body.paper_engine?.account && <div><strong>Shared virtual account · {teamCycle.body.paper_engine.account.status}</strong><p>Equity {teamCycle.body.paper_engine.account.equity} {teamCycle.body.paper_engine.account.currency} · cash {teamCycle.body.paper_engine.account.cash_balance} · available {teamCycle.body.paper_engine.account.available_balance}</p><p>Realized P&amp;L {teamCycle.body.paper_engine.account.realized_pnl} · unrealized P&amp;L {teamCycle.body.paper_engine.account.unrealized_pnl}</p></div>}</section>
        </div>}
      </Panel>
      <Panel className="page-panel">
        <SectionHeading eyebrow="ANALYSIS COMMITTEE" title="AI agent control centre" action={simulation.body ? <StatusPill tone="info">{simulation.body.instrument} · {simulation.body.timeframe}</StatusPill> : null} />
        <p className="page-intro">Review the separate hypothetical proposal analysis below. It remains evaluation-only and does not create a paper position.</p>
        {simulation.body ? (
          <>
            <div className={`decision-banner ${simulation.body.decision.approved ? "approved" : "rejected"}`}><div><span className="eyebrow">COMMITTEE OUTCOME</span><h3>{simulation.body.decision.approved ? "Approved for simulation" : "Rejected by simulation checks"}</h3><p>{simulation.body.explanation}</p></div><span className="decision-count">{yesVotes}<small> / 3 agree</small></span></div>
            <div className="agent-grid centre-grid">
              {simulation.body.agent_assessments.map((assessment) => <AgentCard key={assessment.agent} name={assessment.agent.replace("_", " ")} subtitle={assessment.agent === "risk_ai" ? "Proposal risk and reward/risk gate" : assessment.agent === "trend_ai" ? "Momentum and directional context" : "Adverse wick / trap assessment"} assessment={assessment} />)}
              <AgentCard name="DecisionAI" subtitle="Final coordinator decision" highlight assessment={{ status: "evaluated", vote: simulation.body.decision.approved ? 1 : 0, reason: simulation.body.decision.reason, assessment: { note: simulation.body.decision.reason } }} />
            </div>
            <p className="result-meta">Agreement count reflects the three feature-backed voters. Risk approval is required by the decision coordinator.</p>
          </>
        ) : <EmptyState title="No committee review yet">Run an analysis in the Simulation Laboratory to populate the TrendAI, TrapAI, RiskAI, and final decision panels.<button className="button primary" onClick={() => goTo("laboratory")}>Go to simulation lab →</button></EmptyState>}
      </Panel>
      </>
    );

    if (page === "laboratory") return (
      <Panel className="page-panel lab-panel">
        <SectionHeading eyebrow="HYPOTHETICAL REVIEW" title="Simulation laboratory" action={<StatusPill tone="info">No orders · no execution</StatusPill>} />
        <p className="page-intro">Submit a hypothetical proposal for backend assessment against validated historical features. All prices below are user-entered scenario inputs.</p>
        <div className="lab-context"><span className="context-symbol">{symbol === "XAU/USD" ? "Au" : "€"}</span><span><strong>{symbol}</strong><small>{timeframe} · {formatDataSource(candles.body?.source)}</small></span><button className="text-button" onClick={() => goTo("markets")}>Change market →</button></div>
        {renderSimulationForm()}
        {renderSimulationResult()}
      </Panel>
    );

    if (page === "history") return (
      <Panel className="page-panel">
        <SectionHeading eyebrow="LOCAL SQLITE RECORDS" title="Simulation history" action={<span className="history-total">{history.page ? `${history.page.total} records` : "—"}</span>} />
        <p className="page-intro">Saved records include provider context, reproducible candle snapshots, assessments and evidence.</p>
        {history.state === "loading" && <div className="inline-state" role="status"><span className="spinner" />Loading saved analysis…</div>}
        {history.state === "error" && <div className="callout danger" role="alert"><strong>History unavailable</strong><span>{history.message}</span></div>}
        {history.state === "loaded" && <HistoryRows page={history.page} onSelect={selectHistoryItem} />}
        {history.page?.total > 0 && <div className="pagination"><button className="button secondary" onClick={() => setHistoryOffset(Math.max(0, historyOffset - 10))} disabled={historyOffset === 0}>← Previous</button><span>{historyOffset + 1}–{Math.min(historyOffset + (history.page?.items.length ?? 0), history.page.total)} of {history.page.total}</span><button className="button secondary" onClick={() => setHistoryOffset(historyOffset + 10)} disabled={historyOffset + (history.page?.items.length ?? 0) >= history.page.total}>Next →</button></div>}
        {historySelection.state === "loading" && <div className="inline-state"><span className="spinner" />Opening saved result…</div>}
        {historySelection.state === "error" && <div className="callout danger" role="alert">{historySelection.message}</div>}
        {historySelection.body && <div className="history-detail"><div className="section-heading"><div><span className="eyebrow">SAVED RESULT</span><h3>{historySelection.body.instrument} · {historySelection.body.timeframe}</h3></div><StatusPill tone={typeof historySelection.body.decision.approved === "boolean" ? (historySelection.body.decision.approved ? "good" : "bad") : "info"}>{typeof historySelection.body.decision.approved === "boolean" ? (historySelection.body.decision.approved ? "Approved" : "Rejected") : (historySelection.body.decision.outlook ?? "Analysis saved")}</StatusPill></div><p>{historySelection.body.explanation}</p><div className="detail-meta"><span>Requested {formatTime(historySelection.body.requested_at)}</span><span>Source {historySelection.body.data.source ?? "unavailable"}</span><span>Readiness {statusLabel(historySelection.body.feature_readiness)}</span><span>{historySelection.body.data.candle_count} saved candles</span></div></div>}
      </Panel>
    );

    if (page === "operations") return (
      <>
        {healthMessage && <div className="callout danger" role="alert"><strong>{health === "offline" ? "API unavailable" : "Service degraded"}</strong><span>{healthMessage}</span></div>}
        <Panel className="page-panel">
          <SectionHeading eyebrow="SERVICE OBSERVABILITY" title="System operations" action={<StatusPill tone={health === "online" ? "good" : health === "degraded" ? "warn" : "bad"}>{systemStatus?.status ?? health}</StatusPill>} />
          <p className="page-intro">Operational state is read from <code>/health/operations</code>. Backup and replication values are reported by the configured backup manager.</p>
          <div className="operations-grid">
            <FeatureCard title="API service" value={systemStatus?.api?.available ? "Available" : "Unavailable"} detail={`Lifecycle · ${systemStatus?.lifecycle ?? "unknown"}`} tone={systemStatus?.api?.available ? "good" : "danger"} icon="⌘" />
            <FeatureCard title="SQLite database" value={systemStatus?.database?.connected ? "Connected" : "Unavailable"} detail="Readiness check" tone={systemStatus?.database?.connected ? "good" : "danger"} icon="▤" />
            <FeatureCard title="Local backup" value={backup?.last_status ?? "Disabled"} detail={backup?.last_success_at ? `Last success · ${formatTime(backup.last_success_at)}` : "No verified backup reported"} tone={backup?.last_status === "success" ? "good" : backup?.enabled ? "warn" : "neutral"} icon="◫" />
            <FeatureCard title="Replica" value={backup?.replication?.last_status ?? "Disabled"} detail={backup?.replication?.last_success_at ? `Last success · ${formatTime(backup.replication.last_success_at)}` : "No replica success reported"} tone={backup?.replication?.last_status === "success" ? "good" : backup?.replication?.enabled ? "warn" : "neutral"} icon="⇄" />
          </div>
          {systemStatus?.recent_provider_failures?.length > 0 && <div className="callout danger"><strong>Recent provider failures</strong><ul aria-label="Recent provider failures">{systemStatus.recent_provider_failures.slice(-5).reverse().map((failure) => <li key={`${failure.occurred_at}-${failure.error}`}>{failure.error} · HTTP {failure.status_code} · {formatTime(failure.occurred_at)}</li>)}</ul></div>}
          {backup?.retention_error && <div className="callout danger"><strong>Backup retention warning</strong><span>{statusLabel(backup.retention_error)}</span></div>}
          {backup?.enabled && backup?.replication?.enabled && backup?.replication?.last_status !== "success" && <div className="callout warning"><strong>Replica needs attention</strong><span>Replication is enabled but has not reported a successful verification. Existing local backups are retained.</span></div>}
          {!systemStatus && <EmptyState title="Operations status unavailable">Start the backend API and refresh this page to inspect service and backup health.</EmptyState>}
        </Panel>
      </>
    );

    return (
      <div className="help-grid">
        <Panel className="page-panel"><SectionHeading eyebrow="ABOUT THIS WORKSPACE" title="A transparent simulation platform" /><p className="page-intro">Market Intelligence combines backend-calculated technical features, deterministic educational market data, and proposal-based agent assessments.</p><div className="help-list"><div><span>01</span><p><strong>Explore context</strong><small>Inspect RSI and latest-candle wick ratios for supported instruments.</small></p></div><div><span>02</span><p><strong>Review reasoning</strong><small>See individual TrendAI, TrapAI and RiskAI outputs alongside the final coordinator decision.</small></p></div><div><span>03</span><p><strong>Keep a record</strong><small>Completed analysis is stored in local SQLite history for later review.</small></p></div></div></Panel>
        <Panel className="page-panel"><SectionHeading eyebrow="DATA & CONFIGURATION" title="Know what you are viewing" /><div className="config-list"><div><span>Market source</span><strong>{formatDataSource(candles.body?.source)}</strong></div><div><span>Supported instruments</span><strong>EUR/USD · GBP/USD · USD/JPY · USD/CHF · USD/CAD · AUD/USD · NZD/USD · XAU/USD</strong></div><div><span>Supported intervals</span><strong>1m · 5m · 15m · 1h · 4h · 1d</strong></div><div><span>Feature indicators</span><strong>RSI (14) · wick/body ratios · ATR (14)</strong></div><div><span>Persistence</span><strong>SQLite · {systemStatus?.database?.connected ? "connected" : "status unavailable"}</strong></div><div><span>Execution</span><strong>Paper simulation only</strong></div></div><div className="callout warning"><strong>Educational use only</strong><span>Displayed values depend on the configured provider and retrieval window. Team activity can update only the shared simulated account. No brokerage connection, broker account access, order submission, or real-money trading is enabled.</span></div></Panel>
      </div>
    );
  }

  return (
    <div className="app-frame">
      <aside className="sidebar">
        <button className="brand" type="button" onClick={() => goTo("overview")} aria-label="Market Intelligence overview"><span className="brand-mark"><span>m</span></span><span className="brand-name">MARKET<span>INTELLIGENCE</span></span></button>
        <div className="sidebar-label">WORKSPACE</div>
        <nav className="primary-nav" aria-label="Main navigation">
          {NAV_ITEMS.map(([id, label, icon]) => <button type="button" key={id} className={page === id ? "active" : ""} aria-current={page === id ? "page" : undefined} onClick={() => goTo(id)}><span className="nav-icon" aria-hidden="true">{icon}</span><span>{label}</span>{id === "history" && history.page?.total > 0 && <small className="nav-count">{history.page.total}</small>}</button>)}
        </nav>
          <div className="sidebar-bottom"><div className="data-mode"><span className="mode-indicator" /><span><strong>Simulation only</strong><small>Paper positions · no broker orders</small></span></div><div className="sidebar-version">EDUCATIONAL PLATFORM <span>·</span> 0.1.0</div></div>
      </aside>
      <main className="main-area">
        <header className="topbar"><div className="breadcrumb"><span>Workspace</span><b>/</b><strong>{NAV_ITEMS.find(([id]) => id === page)?.[1]}</strong></div><div className="topbar-right"><span className="environment-tag"><i />SIMULATION ONLY</span><StatusPill tone={health === "online" ? "good" : health === "degraded" ? "warn" : health === "offline" ? "bad" : "neutral"}>{health === "loading" ? "Checking API" : `API ${health}`}</StatusPill><button className="avatar-button" onClick={() => goTo("help")} aria-label="Open settings and help">MI</button></div></header>
        <div className="page-content">
          <div className="page-title"><div><span className="eyebrow">MARKET INTELLIGENCE PLATFORM</span><h1>{activeCopy[0]}</h1><p>{activeCopy[1]}</p></div>{page === "overview" && <button className="button secondary" onClick={() => goTo("operations")}>System status <span>↗</span></button>}</div>
          {page !== "overview" && page !== "operations" && healthMessage && <div className="callout danger compact-callout" role="alert"><strong>{health === "offline" ? "API unavailable" : "Service degraded"}</strong><span>{healthMessage}</span></div>}
          {renderContent()}
          <footer className="app-footer"><span>Market Intelligence <b>·</b> Educational simulation</span><span>Provider data is labeled; positions are paper-only and no broker orders are sent.</span></footer>
        </div>
      </main>
    </div>
  );
}
