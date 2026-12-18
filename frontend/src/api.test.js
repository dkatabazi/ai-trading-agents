import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, createTeamCycle, fetchSimulationById, fetchSimulationHistory, formatDataSource } from "./api.js";

const historyEnvelope = (overrides = {}) => ({
  request_id: "e7ef74bd-7e75-47a8-b812-a105edc62a81",
  requested_at: "2026-12-17T10:00:00+00:00",
  requested_range: {
    start: "2026-12-17T09:00:00+00:00",
    end: "2026-12-17T10:00:00+00:00",
  },
  instrument: "EUR/USD",
  timeframe: "1h",
  data: {
    source: "synthetic",
    timestamp: "2026-12-17T10:00:00+00:00",
    retrieved_at: "2026-12-17T10:00:01+00:00",
    retrieval_status: "success",
    candle_count: 1,
    candle_statuses: ["historical"],
  },
  feature_readiness: "ready",
  features: { symbol: "EUR/USD", timeframe: "1h", status: "READY" },
  agent_assessments: [],
  decision: { approved: false, simulation_only: true, reason: "rejected" },
  explanation: "Saved analysis.",
  simulation_only: true,
  ...overrides,
});

function mockHistoryResponse(items) {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
    ok: true,
    json: async () => ({ items, limit: 10, offset: 0, total: items.length }),
  }));
}

afterEach(() => vi.unstubAllGlobals());

describe("fetchSimulationHistory", () => {
  it("accepts a synthetic simulation history record", async () => {
    mockHistoryResponse([historyEnvelope()]);

    const result = await fetchSimulationHistory();

    expect(result.items).toHaveLength(1);
    expect(result.items[0].data.source).toBe("synthetic");
  });

  it("accepts a Twelve Data analysis history record with an outlook decision", async () => {
    mockHistoryResponse([historyEnvelope({
      data: {
        source: "twelve_data",
        timestamp: "2026-12-17T10:00:00+00:00",
        retrieved_at: "2026-12-17T10:00:01+00:00",
        retrieval_status: "success",
        candle_count: 1,
        candle_statuses: ["historical"],
        candles: [{ timestamp: "2026-12-17T10:00:00+00:00" }],
      },
      features: { provider: "twelve_data", assessment: { outlook: "neutral" } },
      decision: { outlook: "neutral", simulation_only: true },
    })]);

    const result = await fetchSimulationHistory();

    expect(result.items).toHaveLength(1);
    expect(result.items[0].data.source).toBe("twelve_data");
    expect(result.items[0].decision.outlook).toBe("neutral");
  });

  it("isolates a malformed record while returning valid mixed history records", async () => {
    const synthetic = historyEnvelope();
    const providerRecord = historyEnvelope({
      request_id: "a432b742-a884-4b87-ae75-e104cb0d56cb",
      data: { ...historyEnvelope().data, source: "twelve_data" },
      decision: { outlook: "neutral", simulation_only: true },
    });
    mockHistoryResponse([synthetic, { request_id: "bad-record" }, providerRecord]);

    const result = await fetchSimulationHistory();

    expect(result.items.map((item) => item.data.source)).toEqual([
      "synthetic",
      "twelve_data",
    ]);
    expect(result.total).toBe(2);
  });

  it("accepts backend-supported live and delayed candle statuses", async () => {
    mockHistoryResponse([
      historyEnvelope({ data: { ...historyEnvelope().data, candle_statuses: ["live"] } }),
      historyEnvelope({
        request_id: "a432b742-a884-4b87-ae75-e104cb0d56cb",
        data: { ...historyEnvelope().data, candle_statuses: ["delayed"] },
      }),
    ]);
    const result = await fetchSimulationHistory();
    expect(result.items).toHaveLength(2);
    expect(result.items.map((item) => item.data.candle_statuses[0])).toEqual(["live", "delayed"]);
  });

  it("rejects unsupported candle statuses and preserves an empty page total", async () => {
    mockHistoryResponse([historyEnvelope({
      data: { ...historyEnvelope().data, candle_statuses: ["mystery"] },
    })]);
    const result = await fetchSimulationHistory();
    expect(result.items).toEqual([]);
    expect(result.total).toBe(0);
  });

  it.each([
    ["synthetic", "Synthetic data"],
    ["twelve_data", "Twelve Data"],
    [null, "Source unavailable"],
    ["future_provider", "Unknown source (future_provider)"],
  ])("labels source %s honestly", (source, label) => {
    expect(formatDataSource(source)).toBe(label);
  });

  it("still rejects malformed individual history details", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ request_id: "bad-record" }),
    }));

    await expect(fetchSimulationById("bad-record")).rejects.toBeInstanceOf(ApiError);
  });
});

describe("createTeamCycle", () => {
  const responseBody = (overrides = {}) => ({
    cycle_id: "0da74b9d-45a0-56ac-90a0-f37e59f22f4a",
    cycle_status: "position_opened",
    instrument: "EUR/USD",
    timeframe: "1h",
    data: {
      source: "twelve_data",
      retrieval_status: "success",
      retrieved_at: "2026-12-17T10:00:01+00:00",
      candle_timestamp: "2026-12-17T09:00:00+00:00",
      candle_count: 20,
      candle_statuses: Array(20).fill("historical"),
      snapshot_sha256: "a".repeat(64),
    },
    team_decision: { action: "propose", rationale: "gates passed", findings: [] },
    agent_assessments: [
      { agent: "trend_ai", status: "evaluated" },
      { agent: "trap_ai", status: "evaluated" },
      { agent: "risk_ai", status: "evaluated" },
    ],
    risk_assessment: { approved: true, reason: "risk_ai_approved" },
    paper_engine: { status: "position_opened", account: { equity: "10000" } },
    simulation_only: true,
    ...overrides,
  });

  it("requests a server-derived cycle and preserves provider provenance", async () => {
    const response = responseBody();
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => response });
    vi.stubGlobal("fetch", fetchMock);

    const result = await createTeamCycle({ symbol: "EUR/USD", timeframe: "1h" });

    expect(result.data.source).toBe("twelve_data");
    expect(fetchMock).toHaveBeenCalledWith("/market/team/cycles", expect.objectContaining({
      method: "POST",
      body: JSON.stringify({ symbol: "EUR/USD", timeframe: "1h" }),
    }));
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).not.toHaveProperty("decision");
  });

  it("accepts an unavailable no-data result without inventing a cycle", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      ok: true,
      json: async () => responseBody({
        cycle_id: null,
        cycle_status: "unavailable",
        data: {
          source: "twelve_data", retrieval_status: "empty",
          retrieved_at: "2026-12-17T10:00:01+00:00", candle_count: 0,
          candle_statuses: [],
        },
        team_decision: { action: "no_trade", rationale: "no candles", findings: [] },
        agent_assessments: [],
        risk_assessment: { approved: false, reason: "not_run:no_completed_candles" },
        paper_engine: null,
      }),
    }));

    const result = await createTeamCycle({ symbol: "EUR/USD", timeframe: "1h" });

    expect(result.cycle_id).toBeNull();
    expect(result.cycle_status).toBe("unavailable");
  });

  it("rejects an invalid or misleading team-cycle result", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      ok: true,
      json: async () => responseBody({ simulation_only: false }),
    }));

    await expect(createTeamCycle({ symbol: "EUR/USD", timeframe: "1h" }))
      .rejects.toBeInstanceOf(ApiError);
  });
});
