const TIMEFRAME_SECONDS = {
  "1m": 60,
  "5m": 300,
  "15m": 900,
  "1h": 3600,
  "4h": 14400,
};

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function requestJson(url, options) {
  let response;
  try {
    response = await fetch(url, options);
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    throw new ApiError("The API could not be reached. Check that the backend is running.");
  }

  if (!response.ok) {
    let detail = `Request failed (${response.status}).`;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // Keep the status-based message for non-JSON error responses.
    }
    throw new ApiError(detail, response.status);
  }

  try {
    return await response.json();
  } catch {
    throw new ApiError("The API returned an invalid response.");
  }
}

export async function fetchHealth(signal) {
  const body = await requestJson("/health/operations", { signal });
  if (
    !["healthy", "degraded"].includes(body?.status) ||
    typeof body?.api?.available !== "boolean" ||
    typeof body?.database?.connected !== "boolean" ||
    !Array.isArray(body?.recent_provider_failures) ||
    typeof body?.uptime_seconds !== "number"
  ) {
    throw new ApiError("The API health check was invalid.");
  }
  return body;
}

function isFeatureResponse(body, symbol, timeframe) {
  const decision = body?.decision;
  const evidence = body?.evidence;
  const metadata = evidence?.[0];
  const readiness = [
    "READY",
    "STALE",
    "EMPTY",
    "INSUFFICIENT_HISTORY",
    "UNDEFINED",
  ];
  const readyValuesAreValid =
    decision?.status !== "READY" ||
    (decision?.rsi?.status === "available" &&
      finiteDecimalInRange(decision.rsi.value, 0, 100) &&
      decision?.wick?.status === "available" &&
      finiteDecimalInRange(decision.wick.upper_wick_ratio, 0, 1) &&
      finiteDecimalInRange(decision.wick.lower_wick_ratio, 0, 1) &&
      finiteDecimalInRange(decision.wick.body_ratio, 0, 1));
  return (
    body?.v === 2 &&
    body?.act === "INFORM" &&
    body?.obj === "market_features" &&
    decision?.symbol === symbol &&
    decision?.timeframe === timeframe &&
    readiness.includes(decision?.status) &&
    typeof decision?.rsi?.status === "string" &&
    typeof decision?.wick?.status === "string" &&
    (decision?.rsi?.value === null || typeof decision?.rsi?.value === "string") &&
    [
      decision?.wick?.upper_wick_ratio,
      decision?.wick?.lower_wick_ratio,
      decision?.wick?.body_ratio,
    ].every((value) => value === null || typeof value === "string") &&
    Array.isArray(evidence) &&
    evidence.length > 0 &&
    ["synthetic", "twelve_data"].includes(metadata?.source) &&
    ["success", "empty", "stale"].includes(metadata?.retrieval_status) &&
    Number.isInteger(metadata?.candle_count) &&
    metadata.candle_count >= 0 &&
    typeof metadata?.retrieved_at === "string" &&
    Number.isFinite(Date.parse(metadata.retrieved_at)) &&
    Array.isArray(metadata?.data_statuses) &&
    metadata.data_statuses.length === metadata.candle_count &&
    metadata.data_statuses.every((status) => status === "historical") &&
    readyValuesAreValid
  );
}

function finiteDecimalInRange(value, minimum, maximum) {
  if (typeof value !== "string" || value.trim() === "") return false;
  const number = Number(value);
  return Number.isFinite(number) && number >= minimum && number <= maximum;
}

export async function fetchMarketFeatures({ symbol, timeframe, signal }) {
  const intervalSeconds = TIMEFRAME_SECONDS[timeframe];
  if (!["EUR/USD", "XAU/USD"].includes(symbol) || !intervalSeconds) {
    throw new ApiError("Choose a supported instrument and timeframe.");
  }

  const end = new Date();
  const start = new Date(end.getTime() - intervalSeconds * 30 * 1000);
  const params = new URLSearchParams({
    symbol,
    timeframe,
    start: start.toISOString(),
    end: end.toISOString(),
    limit: "30",
  });
  const body = await requestJson(`/market/features?${params}`, { signal });
  if (!isFeatureResponse(body, symbol, timeframe)) {
    throw new ApiError("The API returned unexpected market-feature data.");
  }
  return body;
}

function isSimulationAnalysisResponse(body, symbol, timeframe) {
  const agents = body?.agent_assessments;
  const expectedAgents = ["trend_ai", "trap_ai", "risk_ai"];
  const statuses = body?.data?.candle_statuses;
  const readinessValues = [
    "ready",
    "stale",
    "empty",
    "insufficient_history",
    "undefined",
  ];
  const assessmentsAreSafe =
    body?.decision?.approved !== true ||
    (body?.feature_readiness === "ready" &&
      Array.isArray(agents) &&
      agents.length === expectedAgents.length &&
      agents.every((agent) =>
        agent?.status === "evaluated" &&
        (agent.vote === 0 || agent.vote === 1),
      ) &&
      agents.find((agent) => agent.agent === "risk_ai")?.vote === 1 &&
      agents.reduce((total, agent) => total + agent.vote, 0) >= 2);
  return (
    typeof body?.request_id === "string" &&
    body.request_id.length > 0 &&
    body?.instrument === symbol &&
    body?.timeframe === timeframe &&
    body?.data?.source === "synthetic" &&
    ["success", "empty", "stale"].includes(body?.data?.retrieval_status) &&
    (body?.data?.timestamp === null ||
      (typeof body?.data?.timestamp === "string" &&
        Number.isFinite(Date.parse(body.data.timestamp)))) &&
    typeof body?.data?.retrieved_at === "string" &&
    Number.isFinite(Date.parse(body.data.retrieved_at)) &&
    Number.isInteger(body?.data?.candle_count) &&
    body.data.candle_count >= 0 &&
    Array.isArray(statuses) &&
    statuses.length === body.data.candle_count &&
    statuses.every((status) => status === "historical") &&
    readinessValues.includes(body?.feature_readiness) &&
    body?.features?.symbol === symbol &&
    body?.features?.timeframe === timeframe &&
    ["READY", "STALE", "EMPTY", "INSUFFICIENT_HISTORY", "UNDEFINED"].includes(
      body?.features?.status,
    ) &&
    Array.isArray(agents) &&
    agents.length === expectedAgents.length &&
    expectedAgents.every((agent, index) =>
      agents[index]?.agent === agent &&
      ["evaluated", "not_evaluated"].includes(agents[index]?.status) &&
      (agents[index]?.vote === 0 ||
        agents[index]?.vote === 1 ||
        agents[index]?.vote === null),
    ) &&
    typeof body?.decision?.approved === "boolean" &&
    body?.decision?.simulation_only === true &&
    body?.simulation_only === true &&
    assessmentsAreSafe &&
    typeof body?.decision?.reason === "string" &&
    typeof body?.explanation === "string"
  );
}

export async function fetchSimulationAnalysis({
  symbol,
  timeframe,
  proposal,
  signal,
}) {
  const intervalSeconds = TIMEFRAME_SECONDS[timeframe];
  if (!["EUR/USD", "XAU/USD"].includes(symbol) || !intervalSeconds) {
    throw new ApiError("Choose a supported instrument and timeframe.");
  }
  const end = new Date();
  const start = new Date(end.getTime() - intervalSeconds * 30 * 1000);
  const body = await requestJson("/market/simulations/analyze", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      symbol,
      timeframe,
      start: start.toISOString(),
      end: end.toISOString(),
      limit: 30,
      proposal,
    }),
    signal,
  });
  if (!isSimulationAnalysisResponse(body, symbol, timeframe)) {
    throw new ApiError("The API returned unexpected simulation-analysis data.");
  }
  return body;
}

function isHistoryRecord(record) {
  const statuses = record?.data?.candle_statuses;
  const sourceIsValid =
    record?.data?.source === "synthetic" ||
    (record?.data?.source === null &&
      record?.data?.retrieval_status === "unavailable");
  return (
    typeof record?.request_id === "string" &&
    typeof record?.requested_at === "string" &&
    Number.isFinite(Date.parse(record.requested_at)) &&
    typeof record?.requested_range?.start === "string" &&
    typeof record?.requested_range?.end === "string" &&
    ["EUR/USD", "XAU/USD"].includes(record?.instrument) &&
    TIMEFRAME_SECONDS[record?.timeframe] != null &&
    typeof record?.data?.retrieval_status === "string" &&
    sourceIsValid &&
    Number.isInteger(record?.data?.candle_count) &&
    record.data.candle_count >= 0 &&
    Array.isArray(statuses) &&
    statuses.length === record.data.candle_count &&
    statuses.every((status) => status === "historical") &&
    typeof record?.feature_readiness === "string" &&
    Array.isArray(record?.agent_assessments) &&
    typeof record?.decision?.approved === "boolean" &&
    record?.decision?.simulation_only === true &&
    typeof record?.explanation === "string" &&
    record?.simulation_only === true
  );
}

export async function fetchSimulationHistory({ limit = 10, offset = 0, signal } = {}) {
  const params = new URLSearchParams({
    limit: String(limit),
    offset: String(offset),
  });
  const body = await requestJson(`/market/simulations?${params}`, { signal });
  if (
    !Array.isArray(body?.items) ||
    !Number.isInteger(body?.limit) ||
    !Number.isInteger(body?.offset) ||
    !Number.isInteger(body?.total) ||
    body.items.some((item) => !isHistoryRecord(item))
  ) {
    throw new ApiError("The API returned unexpected simulation-history data.");
  }
  return body;
}

export async function fetchSimulationById(simulationId, signal) {
  if (typeof simulationId !== "string" || simulationId.length === 0) {
    throw new ApiError("A valid simulation ID is required.");
  }
  const body = await requestJson(
    `/market/simulations/${encodeURIComponent(simulationId)}`,
    { signal },
  );
  if (!isHistoryRecord(body)) {
    throw new ApiError("The API returned unexpected simulation-history data.");
  }
  return body;
}

export async function fetchMarketCandles(symbol, timeframe, signal) {
  if (
    !["EUR/USD", "XAU/USD"].includes(symbol) ||
    !Object.hasOwn(TIMEFRAME_SECONDS, timeframe)
  ) {
    throw new ApiError("Unsupported chart instrument or timeframe.");
  }

  const end = new Date();
  const start = new Date(
    end.getTime() - TIMEFRAME_SECONDS[timeframe] * 120 * 1000,
  );
  const params = new URLSearchParams({
    symbol,
    timeframe,
    start: start.toISOString(),
    end: end.toISOString(),
    limit: "120",
  });

  const body = await requestJson(`/market/candles?${params}`, { signal });

  const validDecimal = (value) =>
    typeof value === "string" &&
    value.trim() !== "" &&
    Number.isFinite(Number(value));

  const valid =
    body?.symbol === symbol &&
    body?.timeframe === timeframe &&
    ["synthetic", "twelve_data"].includes(body?.source) &&
    ["success", "empty", "stale"].includes(body?.retrieval_status) &&
    typeof body?.retrieved_at === "string" &&
    Number.isFinite(Date.parse(body.retrieved_at)) &&
    Array.isArray(body?.candles) &&
    body.candles.every((candle) =>
      typeof candle.timestamp === "string" &&
      Number.isFinite(Date.parse(candle.timestamp)) &&
      ["historical"].includes(candle.data_status) &&
      ["open", "high", "low", "close"].every((key) =>
        validDecimal(candle[key]),
      ) &&
      (
        candle.volume === null ||
        validDecimal(candle.volume)
      ) &&
      Number(candle.high) >= Math.max(
        Number(candle.open),
        Number(candle.close),
        Number(candle.low),
      ) &&
      Number(candle.low) <= Math.min(
        Number(candle.open),
        Number(candle.close),
        Number(candle.high),
      )
    );

  if (!valid) {
    throw new ApiError("The market candle response was invalid.");
  }

  return body;
}
