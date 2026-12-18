import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import App from "./App.jsx";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function featureResponse({
  status = "READY",
  retrieval = "success",
  symbol = "EUR/USD",
  timeframe = "4h",
} = {}) {
  return {
    v: 2,
    act: "INFORM",
    obj: "market_features",
    decision: {
      symbol,
      timeframe,
      status,
      as_of: "2026-12-02T10:00:00+00:00",
      rsi: {
        value: status === "READY" ? "55" : null,
        status: status === "READY" ? "available" : "insufficient_history",
        required_candles: 15,
        available_candles: status === "READY" ? 30 : 4,
      },
      wick: {
        upper_wick_ratio: status === "READY" ? "0.2" : null,
        lower_wick_ratio: status === "READY" ? "0.3" : null,
        body_ratio: status === "READY" ? "0.5" : null,
        status: status === "READY" ? "available" : "insufficient_history",
      },
    },
    evidence: [{
      retrieval_status: retrieval,
      source: "synthetic",
      candle_count: retrieval === "empty" ? 0 : 30,
      data_statuses: retrieval === "empty" ? [] : Array(30).fill("historical"),
      retrieved_at: "2026-12-02T10:00:01+00:00",
    }],
  };
}

function simulationResponse({ source = "synthetic", approved = true, timeframe = "4h" } = {}) {
  return {
    request_id: "test-request",
    instrument: "EUR/USD",
    timeframe,
    data: {
      source,
      timestamp: "2026-12-02T10:00:00+00:00",
      retrieved_at: "2026-12-02T10:00:01+00:00",
      retrieval_status: "success",
      candle_count: 30,
      candle_statuses: Array(30).fill("historical"),
    },
    feature_readiness: "ready",
    features: {
      symbol: "EUR/USD",
      timeframe,
      status: "READY",
    },
    agent_assessments: [
      { agent: "trend_ai", status: "evaluated", vote: 1, assessment: { note: "trend agrees" } },
      { agent: "trap_ai", status: "evaluated", vote: 1, assessment: { note: "no trap" } },
      { agent: "risk_ai", status: "evaluated", vote: 1, assessment: { rr: 2 } },
    ],
    decision: {
      approved,
      reason: approved ? "approved:3/3_votes;risk_ai_approved" : "risk_ai_rejected",
      simulation_only: true,
    },
    explanation: approved ? "No trade was executed." : "The simulation was rejected.",
    simulation_only: true,
  };
}

function storedSimulationResponse() {
  return {
    ...simulationResponse(),
    requested_at: "2026-12-02T10:01:00+00:00",
    requested_range: {
      start: "2026-12-02T09:30:00+00:00",
      end: "2026-12-02T10:00:00+00:00",
    },
  };
}

function teamCycleResponse() {
  return {
    cycle_id: "0da74b9d-45a0-56ac-90a0-f37e59f22f4a",
    cycle_status: "position_opened",
    instrument: "EUR/USD",
    timeframe: "4h",
    data: {
      source: "twelve_data",
      retrieval_status: "success",
      retrieved_at: "2026-12-17T10:00:01+00:00",
      candle_timestamp: "2026-12-17T06:00:00+00:00",
      candle_count: 20,
      candle_statuses: Array(20).fill("historical"),
      snapshot_sha256: "a".repeat(64),
    },
    team_decision: { action: "propose", rationale: "Team gates passed.", findings: [] },
    agent_assessments: ["trend_ai", "trap_ai", "risk_ai"].map((agent) => ({
      agent, status: "evaluated", vote: 1, confidence: "0.8",
      evidence: ["vote=1", "evidence retained"], critical_warning: false,
      assessment: { note: "Assessment retained" },
    })),
    risk_assessment: { approved: true, reason: "risk_ai_approved", minimum_reward_risk: "1.5" },
    coordination: { approved: true, reason: "approved:3/3_votes;risk_ai_approved" },
    paper_engine: {
      status: "position_opened",
      risk_assessment: { approved: true },
      position: { side: "BUY", units: "1000", entry_price: "1.1", status: "open" },
      managed_positions: [],
      account: { currency: "USD", status: "active", equity: "10000", cash_balance: "9999", available_balance: "9000", realized_pnl: "0", unrealized_pnl: "0" },
    },
    simulation_only: true,
  };
}

function mockFetch(
  featureHandler = () => Promise.resolve({
    ok: true,
    json: async () => featureResponse(),
  }),
  historyHandler = () => Promise.resolve({
    ok: true,
    json: async () => ({ items: [], limit: 10, offset: 0, total: 0 }),
  }),
) {
  const fetchMock = vi.fn((input, options) => {
    if (input === "/health/operations") {
      return Promise.resolve({
        ok: true,
        json: async () => ({
          status: "healthy",
          api: { available: true },
          database: { connected: true },
          last_successful_simulation_at: null,
          recent_provider_failures: [],
          uptime_seconds: 45,
          lifecycle: "ready",
          maintenance: {
            retention_days: null,
            last_run_at: null,
            last_error: null,
            enabled: false,
          },
        }),
      });
    }
    if (input.startsWith("/market/candles?")) {
      const params = new URL(input, "http://localhost").searchParams;
      return Promise.resolve({
        ok: true,
        json: async () => ({
          symbol: params.get("symbol"),
          timeframe: params.get("timeframe"),
          source: "synthetic",
          retrieval_status: "empty",
          retrieved_at: new Date().toISOString(),
          candles: [],
        }),
      });
    }
    if (
      input.startsWith("/market/simulations?") ||
      (input.startsWith("/market/simulations/") &&
        input !== "/market/simulations/analyze")
    ) {
      return historyHandler(input, options);
    }
    return featureHandler(input, options);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("dashboard", () => {
  it("shows API health and backend feature summaries", async () => {
    mockFetch();
    render(<App />);

    expect(await screen.findByText("API online")).toBeInTheDocument();
    expect(screen.getAllByText("EUR/USD").length).toBeGreaterThan(0);
    expect(screen.getAllByText("XAU/USD").length).toBeGreaterThan(0);
    expect(await screen.findByText(/RSI.*14 period/)).toBeInTheDocument();
    expect(screen.getByText("55")).toBeInTheDocument();
    expect(screen.getByText("0.2")).toBeInTheDocument();
    expect(screen.getByText("synthetic")).toBeInTheDocument();
    expect(screen.getByText(/Configured historical feed/)).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "System operations" }));
    expect(await screen.findByText("SQLite database")).toBeInTheDocument();
    expect(screen.getByText("Connected")).toBeInTheDocument();
  });

  it("requests the selected instrument and timeframe from the existing API", async () => {
    const fetchMock = mockFetch((input) => {
      const params = new URL(input, "http://localhost").searchParams;
      return Promise.resolve({
        ok: true,
        json: async () => featureResponse({
          symbol: params.get("symbol"),
          timeframe: params.get("timeframe"),
        }),
      });
    });
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Market intelligence" }));
    await screen.findByText("55");

    await user.selectOptions(screen.getByLabelText("Instrument"), "XAU/USD");
    await user.selectOptions(screen.getByLabelText("Timeframe"), "5m");

    await waitFor(() => {
      const featureCalls = fetchMock.mock.calls
        .map(([url]) => url)
        .filter((url) => url.startsWith("/market/features?"));
      expect(featureCalls.at(-1)).toContain("symbol=XAU%2FUSD");
      expect(featureCalls.at(-1)).toContain("timeframe=5m");
      const candleCalls = fetchMock.mock.calls
        .map(([url]) => url)
        .filter((url) => url.startsWith("/market/candles?"));
      expect(candleCalls.at(-1)).toContain("symbol=XAU%2FUSD");
      expect(candleCalls.at(-1)).toContain("timeframe=5m");
    });
    expect(await screen.findByText("FEATURE READINESS")).toBeInTheDocument();
    expect(
      screen.getByText("XAU/USD"),
    ).toBeInTheDocument();
  });

  it("shows a clear empty-data state and never invents measurements", async () => {
    mockFetch(() => Promise.resolve({
      ok: true,
      json: async () => featureResponse({ status: "EMPTY", retrieval: "empty" }),
    }));
    render(<App />);

    await userEvent.setup().click(screen.getByRole("button", { name: "Market intelligence" }));
    expect(await screen.findByText("No candles available")).toBeInTheDocument();
    expect(screen.getByText("No candles were returned for this interval."))
      .toBeInTheDocument();
    expect(screen.queryByText("55")).not.toBeInTheDocument();
  });

  it("surfaces API errors instead of showing stale feature values", async () => {
    mockFetch(() => Promise.resolve({
      ok: false,
      status: 504,
      json: async () => ({ detail: "market data provider timed out" }),
    }));
    render(<App />);

    await userEvent.setup().click(screen.getByRole("button", { name: "Market intelligence" }));
    expect(await screen.findByText("Market data unavailable")).toBeInTheDocument();
    expect(screen.getAllByText("market data provider timed out")).toHaveLength(2);
  });

  it("shows a backend connection error when health cannot be reached", async () => {
    const fetchMock = vi.fn((input) => {
      if (input === "/health/operations") return Promise.reject(new TypeError("offline"));
      return Promise.resolve({
        ok: true,
        json: async () => featureResponse(),
      });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    await userEvent.setup().click(screen.getByRole("button", { name: "Market intelligence" }));
    expect(await screen.findByText("API unavailable")).toBeInTheDocument();
    expect(await screen.findByText("API offline")).toBeInTheDocument();
  });

  it("shows degraded database and recent provider failure status", async () => {
    vi.stubGlobal("fetch", vi.fn((input) => Promise.resolve({
      ok: true,
      json: async () => input === "/health/operations"
        ? {
          status: "degraded",
          api: { available: true },
          database: { connected: false },
          last_successful_simulation_at: null,
          recent_provider_failures: [{
            occurred_at: "2026-12-02T10:00:00+00:00",
            error: "TimeoutError",
            status_code: 504,
          }],
          uptime_seconds: 90,
          lifecycle: "ready",
          maintenance: {
            retention_days: null,
            last_run_at: null,
            last_error: null,
            enabled: false,
          },
        }
        : input.startsWith("/market/simulations?")
          ? { items: [], limit: 10, offset: 0, total: 0 }
          : featureResponse(),
    })));
    render(<App />);

    await userEvent.setup().click(screen.getByRole("button", { name: "System operations" }));
    expect(await screen.findByText("API degraded")).toBeInTheDocument();
    expect(screen.getByText("SQLite database is unavailable.")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Recent provider failures" }))
      .toHaveTextContent(/TimeoutError.*HTTP 504/);
  });

  it("shows loading while the feature API request is pending", async () => {
    mockFetch(() => new Promise(() => {}));
    render(<App />);

    expect(screen.getByText(/Loading validated feature assessment/)).toBeInTheDocument();
  });

  it("submits user-entered simulation prices and displays agent results", async () => {
    let submittedBody;
    const fetchMock = mockFetch((input, options) => {
      if (input === "/market/simulations/analyze") {
        submittedBody = JSON.parse(options.body);
        const request = JSON.parse(options.body);
        return Promise.resolve({
          ok: true,
          json: async () => simulationResponse({
            timeframe: request.timeframe,
          }),
        });
      }
      return Promise.resolve({
        ok: true,
        json: async () => featureResponse(),
      });
    });
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Simulation lab" }));
    await screen.findByLabelText("Entry price");
    expect(screen.getByText(/minimum reward \/ risk is fixed at 1\.5/i)).toBeInTheDocument();
    expect(screen.queryByLabelText("Minimum reward risk")).not.toBeInTheDocument();

    await user.type(screen.getByLabelText("Entry price"), "100");
    await user.type(screen.getByLabelText("Stop price"), "99");
    await user.type(screen.getByLabelText("Target price"), "102");
    await user.click(screen.getByRole("button", { name: "Run simulation analysis" }));

    expect(await screen.findByText("Approved for simulation")).toBeInTheDocument();
    expect(screen.getByText("trend agrees")).toBeInTheDocument();
    expect(screen.getByText("no trap")).toBeInTheDocument();
    expect(screen.getByText("Reward / risk: 2")).toBeInTheDocument();
    expect(submittedBody.proposal.decision).toEqual({
      side: "BUY",
      entry: "100",
      sl: "99",
      tp: "102",
    });
    expect(
      fetchMock.mock.calls.some(([url, options]) =>
        url === "/market/simulations/analyze" &&
        options.method === "POST",
      ),
    ).toBe(true);
  });

  it("runs an autonomous provider-backed team cycle and displays paper account effects", async () => {
    const fetchMock = mockFetch((input) => {
      if (input === "/market/team/cycles") {
        return Promise.resolve({ ok: true, json: async () => teamCycleResponse() });
      }
      return Promise.resolve({ ok: true, json: async () => featureResponse() });
    });
    const user = userEvent.setup();
    render(<App />);

    await user.click(screen.getByRole("button", { name: "AI agent centre" }));
    await user.click(screen.getByRole("button", { name: "Run provider-backed cycle" }));

    expect(await screen.findByText("Team proposal approved for paper simulation")).toBeInTheDocument();
    expect(screen.getByText(/Twelve Data.*success.*20 candles/)).toBeInTheDocument();
    expect(screen.getByText(/BUY 1000 units/)).toBeInTheDocument();
    expect(screen.getByText(/Equity 10000 USD/)).toBeInTheDocument();
    const call = fetchMock.mock.calls.find(([url]) => url === "/market/team/cycles");
    expect(JSON.parse(call[1].body)).toEqual({ symbol: "EUR/USD", timeframe: "4h" });
  });

  it("shows unknown analysis sources without guessing", async () => {
    mockFetch((input) => {
      if (input === "/market/simulations/analyze") {
        return Promise.resolve({
          ok: true,
          json: async () => simulationResponse({ source: "external" }),
        });
      }
      return Promise.resolve({
        ok: true,
        json: async () => featureResponse(),
      });
    });
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Simulation lab" }));
    await screen.findByLabelText("Entry price");

    await user.type(screen.getByLabelText("Entry price"), "100");
    await user.type(screen.getByLabelText("Stop price"), "99");
    await user.type(screen.getByLabelText("Target price"), "102");
    await user.click(screen.getByRole("button", { name: "Run simulation analysis" }));

    expect(await screen.findByText(/Unknown source \(external\)/)).toBeInTheDocument();
  });

  it.each([
    ["twelve_data", "Twelve Data"],
    [undefined, "Source unavailable"],
  ])("labels an analysis source accurately when source is %s", async (source, label) => {
    mockFetch((input) => {
      if (input === "/market/simulations/analyze") {
        return Promise.resolve({
          ok: true,
          json: async () => {
            const response = simulationResponse();
            if (source === undefined) delete response.data.source;
            else response.data.source = source;
            return response;
          },
        });
      }
      return Promise.resolve({ ok: true, json: async () => featureResponse() });
    });
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Simulation lab" }));
    await user.type(await screen.findByLabelText("Entry price"), "100");
    await user.type(screen.getByLabelText("Stop price"), "99");
    await user.type(screen.getByLabelText("Target price"), "102");
    await user.click(screen.getByRole("button", { name: "Run simulation analysis" }));
    expect(await screen.findByText(new RegExp(label.replace(/[()]/g, "\\$&")))).toBeInTheDocument();
  });

  it("loads paginated simulation history and retrieves a selected item", async () => {
    const stored = storedSimulationResponse();
    const fetchMock = mockFetch(() => Promise.resolve({
      ok: true,
      json: async () => featureResponse(),
    }), (input) => {
      if (input.startsWith("/market/simulations?")) {
        return Promise.resolve({
          ok: true,
          json: async () => ({
            items: [stored],
            limit: 10,
            offset: 0,
            total: 1,
          }),
        });
      }
      if (input === `/market/simulations/${stored.request_id}`) {
        return Promise.resolve({
          ok: true,
          json: async () => stored,
        });
      }
      return Promise.resolve({
        ok: true,
        json: async () => stored,
      });
    });
    const user = userEvent.setup();
    render(<App />);
    await user.click(screen.getByRole("button", { name: "Simulation history" }));

    const historyButton = await screen.findByRole("button", {
      name: /View details/,
    });
    await user.click(historyButton);

    expect(await screen.findByText(/EUR\/USD.*4h/)).toBeInTheDocument();
    expect(screen.getByText("No trade was executed.")).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.some(([url]) => url === "/market/simulations/test-request"),
    ).toBe(true);
  });
});
