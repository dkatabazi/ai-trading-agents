"""FastAPI routes for educational, simulation-only market intelligence."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hmac
import json
import logging
import re
import time
from collections import OrderedDict, deque
from decimal import Decimal
from typing import Any, Dict
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from src.market_intelligence.agent_adapter import (
    AgentFeatureInputs,
    FeatureAgentAdapter,
    FeatureReadiness,
)
from src.market_intelligence.backup import (
    DirectoryBackupReplica,
    SQLiteBackupManager,
)
from src.market_intelligence.agents import (
    DecisionAI,
    RiskAI,
    TrapAI,
    TrendAI,
    finite_decimal,
    finite_number,
    validated_risk_inputs,
)
from src.market_intelligence.feature_calculator import (
    FeatureSet,
    FeatureStatus,
)
from src.market_intelligence.feature_decision import (
    FeatureDecisionCoordinator,
    FeatureDecisionResult,
)
from src.market_intelligence.market_data_service import (
    InvalidMarketDataError,
    MarketDataLimitError,
    RetrievalStatus,
    UnsupportedTimeframeError,
)
from src.market_intelligence.messages import ual2_make
from src.market_intelligence.orchestration import (
    MarketFeatureRequest,
    MarketIntelligenceOrchestrator,
)
from src.market_intelligence.persistence import (
    SQLiteSimulationHistory,
    SimulationHistoryError,
)
from src.market_intelligence.providers import Timeframe
from src.market_intelligence.settings import ApplicationSettings


logger = logging.getLogger(__name__)
_request_id: ContextVar[str] = ContextVar("request_id", default="-")
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ROLE_LEVEL = {"reader": 1, "analyst": 2, "operator": 3}


class BoundedBodyRoute(APIRoute):
    """Reject oversized request bodies before FastAPI parses JSON payloads."""

    def get_route_handler(self):
        original_handler = super().get_route_handler()

        async def bounded_handler(request: Request):
            settings = getattr(request.app.state, "settings", None)
            maximum_bytes = getattr(settings, "max_request_bytes", 1_048_576)
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    declared_size = int(content_length)
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail="invalid Content-Length header",
                    ) from None
                if declared_size < 0:
                    raise HTTPException(
                        status_code=400,
                        detail="invalid Content-Length header",
                    )
                if declared_size > maximum_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail="request body is too large",
                    )
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > maximum_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail="request body is too large",
                    )
                body.extend(chunk)

            buffered_body = bytes(body)
            body_sent = False

            async def replay_body():
                nonlocal body_sent
                if body_sent:
                    return {"type": "http.disconnect"}
                body_sent = True
                return {
                    "type": "http.request",
                    "body": buffered_body,
                    "more_body": False,
                }

            bounded_request = Request(request.scope, receive=replay_body)
            return await original_handler(bounded_request)

        return bounded_handler


def require_role(required_role: str):
    """Create an authorization dependency using configured API key roles."""
    if required_role not in _ROLE_LEVEL:
        raise ValueError("required_role is not supported")

    async def authorize(request: Request) -> None:
        settings = getattr(request.app.state, "settings", None)
        if settings is None or not settings.authentication_enabled:
            return

        authorization = request.headers.get("authorization", "")
        scheme, separator, credential = authorization.partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not credential
            or not credential.isascii()
            or " " in credential
        ):
            raise HTTPException(
                status_code=401,
                detail="valid bearer credentials are required",
                headers={"WWW-Authenticate": "Bearer"},
            )

        granted_role = None
        for configured_credential, role in (settings.api_keys or {}).items():
            if hmac.compare_digest(credential, configured_credential):
                granted_role = role
        if granted_role is None:
            raise HTTPException(
                status_code=401,
                detail="valid bearer credentials are required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if _ROLE_LEVEL[granted_role] < _ROLE_LEVEL[required_role]:
            raise HTTPException(
                status_code=403,
                detail="insufficient permissions",
            )

    return authorize


class _StructuredLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": _request_id.get(),
        }
        for field in (
            "event",
            "method",
            "path",
            "status_code",
            "duration_ms",
            "deleted_records",
        ):
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"), allow_nan=False)


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(_StructuredLogFormatter())
    root_logger = logging.getLogger()
    if not any(
        isinstance(existing.formatter, _StructuredLogFormatter)
        for existing in root_logger.handlers
    ):
        root_logger.addHandler(handler)
    root_logger.setLevel(logging.INFO)


async def _maintenance_loop(
    app: FastAPI,
    store: SQLiteSimulationHistory,
    settings: ApplicationSettings,
    stop_event: asyncio.Event,
) -> None:
    while True:
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=settings.maintenance_interval_seconds,
            )
            return
        except asyncio.TimeoutError:
            pass

        try:
            deleted = await asyncio.to_thread(
                store.delete_expired,
                retention_days=settings.retention_days,
            )
            app.state.last_maintenance_at = datetime.now(timezone.utc).isoformat()
            app.state.last_maintenance_error = None
            logger.info(
                "SQLite retention maintenance completed",
                extra={"event": "maintenance.completed", "deleted_records": deleted},
            )
        except Exception:
            app.state.last_maintenance_at = datetime.now(timezone.utc).isoformat()
            app.state.last_maintenance_error = "maintenance failed"
            logger.exception(
                "SQLite retention maintenance failed",
                extra={"event": "maintenance.failed"},
            )


async def _scheduled_backup_loop(
    backup_manager: SQLiteBackupManager,
    interval_seconds: float,
    stop_event: asyncio.Event,
) -> None:
    while True:
        status = await asyncio.to_thread(backup_manager.run_backup)
        if status["last_status"] == "success":
            logger.info(
                "Scheduled SQLite backup completed",
                extra={"event": "backup.completed"},
            )
        else:
            logger.error(
                "Scheduled SQLite backup failed",
                extra={"event": "backup.failed"},
            )
        replication = status.get("replication", {})
        if (
            replication.get("enabled")
            and replication.get("last_status") != "success"
        ):
            logger.error(
                "Scheduled SQLite backup replication failed",
                extra={"event": "backup.replication_failed"},
            )
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=interval_seconds,
            )
            return
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def _lifespan(application: FastAPI):
    _configure_logging()
    application.state.lifecycle_status = "starting"
    application.state.startup_error = None
    maintenance_task = None
    backup_task = None
    stop_event = asyncio.Event()
    try:
        settings = ApplicationSettings.from_environment()
        store = getattr(application.state, "simulation_history_store", None)
        managed_store = getattr(
            application.state,
            "history_store_managed",
            False,
        )
        if store is None or (
            managed_store
            and isinstance(store, SQLiteSimulationHistory)
            and store.database_path != settings.sqlite_path
        ):
            store = SQLiteSimulationHistory(
                settings.sqlite_path,
                busy_timeout_seconds=settings.sqlite_busy_timeout_seconds,
            )
            application.state.simulation_history_store = store
        if not isinstance(store, SQLiteSimulationHistory):
            raise RuntimeError("simulation history store is not configured")
        store.set_busy_timeout(settings.sqlite_busy_timeout_seconds)
        store.check_ready()
        application.state.settings = settings
        application.state.started_at_monotonic = time.monotonic()
        application.state.lifecycle_status = "ready"
        backup_manager = None
        if settings.backup_directory is not None:
            replica = (
                DirectoryBackupReplica(settings.backup_replica_directory)
                if settings.backup_replica_directory is not None
                else None
            )
            backup_manager = SQLiteBackupManager(
                store,
                settings.backup_directory,
                retention_count=settings.backup_retention_count,
                replica=replica,
            )
        application.state.backup_manager = backup_manager
        if settings.retention_days is not None:
            maintenance_task = asyncio.create_task(
                _maintenance_loop(application, store, settings, stop_event),
                name="sqlite-retention-maintenance",
            )
        if (
            backup_manager is not None
            and settings.backup_interval_seconds is not None
        ):
            backup_task = asyncio.create_task(
                _scheduled_backup_loop(
                    backup_manager,
                    settings.backup_interval_seconds,
                    stop_event,
                ),
                name="sqlite-backup-scheduler",
            )
        logger.info("Application startup completed", extra={"event": "app.started"})
    except Exception as error:
        application.state.lifecycle_status = "failed"
        application.state.startup_error = type(error).__name__
        logger.exception("Application startup failed", extra={"event": "app.startup_failed"})
        raise

    try:
        yield
    finally:
        application.state.lifecycle_status = "stopping"
        stop_event.set()
        if maintenance_task is not None:
            await maintenance_task
        if backup_task is not None:
            await backup_task
        application.state.lifecycle_status = "stopped"
        logger.info("Application shutdown completed", extra={"event": "app.stopped"})


app = FastAPI(
    title="Educational Market Intelligence API",
    lifespan=_lifespan,
)
app.router.route_class = BoundedBodyRoute
app.state.lifecycle_status = "not_started"
app.state.started_at_monotonic = time.monotonic()
app.state.last_successful_simulation_at = None
app.state.recent_provider_failures = deque(maxlen=10)
app.state.last_maintenance_at = None
app.state.last_maintenance_error = None
app.state.backup_manager = None
app.state.rate_limit_buckets = OrderedDict()


def _record_provider_failure(error: BaseException, *, status_code: int) -> None:
    failures = app.state.recent_provider_failures
    failures.append(
        {
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "error": type(error).__name__,
            "status_code": status_code,
        }
    )


class Proposal(BaseModel):
    proposal: Dict[str, Any]


class SimulationAnalysisRequest(BaseModel):
    symbol: str
    timeframe: Timeframe
    start: datetime
    end: datetime
    limit: int | None = Field(default=None, gt=0)
    proposal: dict[str, Any]


def get_market_intelligence_orchestrator(
    request: Request,
) -> MarketIntelligenceOrchestrator | None:
    """Return the host-configured read-only market-data orchestration."""
    return getattr(
        request.app.state,
        "market_intelligence_orchestrator",
        None,
    )


def get_feature_agent_adapter(
    request: Request,
) -> FeatureAgentAdapter | None:
    """Return the host-configured feature-to-agent adapter."""
    return getattr(request.app.state, "feature_agent_adapter", None)


def get_feature_decision_coordinator(
    request: Request,
) -> FeatureDecisionCoordinator | None:
    """Return the host-configured simulation-only decision coordinator."""
    return getattr(request.app.state, "feature_decision_coordinator", None)


def get_simulation_history_store(
    request: Request,
) -> SQLiteSimulationHistory | None:
    """Return the host-configured SQLite simulation history store."""
    return getattr(request.app.state, "simulation_history_store", None)


def _readiness(features: FeatureSet) -> FeatureReadiness:
    quality = features.quality
    if quality.retrieval_status is RetrievalStatus.STALE:
        return FeatureReadiness.STALE
    if quality.retrieval_status is RetrievalStatus.EMPTY:
        return FeatureReadiness.EMPTY

    feature_statuses = (features.rsi.status, features.wick.status)
    if FeatureStatus.STALE in feature_statuses:
        return FeatureReadiness.STALE
    if FeatureStatus.INSUFFICIENT_HISTORY in feature_statuses:
        return FeatureReadiness.INSUFFICIENT_HISTORY
    rsi_value = features.rsi.value
    wick_ratios = (
        features.wick.upper_wick_ratio,
        features.wick.lower_wick_ratio,
    )
    if quality.retrieval_status is not RetrievalStatus.SUCCESS or any(
        status is not FeatureStatus.AVAILABLE for status in feature_statuses
    ):
        return FeatureReadiness.UNDEFINED
    if (
        not isinstance(rsi_value, Decimal)
        or not rsi_value.is_finite()
        or not Decimal(0) <= rsi_value <= Decimal(100)
        or any(
            not isinstance(ratio, Decimal)
            or not ratio.is_finite()
            or not Decimal(0) <= ratio <= Decimal(1)
            for ratio in wick_ratios
        )
    ):
        return FeatureReadiness.UNDEFINED
    return FeatureReadiness.READY


def _decimal_string(
    value: Decimal | None,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
) -> str | None:
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    if minimum is not None and value < minimum:
        return None
    if maximum is not None and value > maximum:
        return None
    return str(value)


def _feature_message(features: FeatureSet) -> dict[str, Any]:
    readiness = _readiness(features)
    return ual2_make(
        src="market_intelligence_api",
        dst="requester",
        act="INFORM",
        obj="market_features",
        conf=1.0,
        goal="report_read_only_market_features",
        decision={
            "symbol": features.symbol,
            "timeframe": features.timeframe.value,
            "status": readiness.name,
            "as_of": features.as_of.isoformat() if features.as_of else None,
            "rsi": {
                "value": _decimal_string(
                    features.rsi.value,
                    minimum=Decimal(0),
                    maximum=Decimal(100),
                ),
                "status": features.rsi.status.value,
                "required_candles": features.rsi.required_candles,
                "available_candles": features.rsi.available_candles,
            },
            "wick": {
                "upper_wick": _decimal_string(features.wick.upper_wick),
                "lower_wick": _decimal_string(features.wick.lower_wick),
                "body": _decimal_string(features.wick.body),
                "range": _decimal_string(features.wick.candle_range),
                "upper_wick_ratio": _decimal_string(
                    features.wick.upper_wick_ratio,
                    minimum=Decimal(0),
                    maximum=Decimal(1),
                ),
                "lower_wick_ratio": _decimal_string(
                    features.wick.lower_wick_ratio,
                    minimum=Decimal(0),
                    maximum=Decimal(1),
                ),
                "body_ratio": _decimal_string(
                    features.wick.body_ratio,
                    minimum=Decimal(0),
                    maximum=Decimal(1),
                ),
                "status": features.wick.status.value,
            },
        },
        evidence=[
            {
                "retrieval_status": features.quality.retrieval_status.value,
                "source": features.quality.source,
                "candle_count": features.quality.candle_count,
                "data_statuses": [
                    status.value for status in features.quality.data_statuses
                ],
                "retrieved_at": features.retrieved_at.isoformat(),
            }
        ],
        trace=["retrieve_market_data", "calculate_features"],
    )


def _simulation_proposal_error(proposal: dict[str, Any]) -> str | None:
    constraints = proposal.get("constraints", {})
    if not isinstance(constraints, dict):
        return "invalid_or_incomplete_proposal"
    minimum_ratio = finite_decimal(constraints.get("min_rr", 1.5))
    if minimum_ratio is None or minimum_ratio <= 0:
        return "invalid_or_incomplete_proposal"

    if "decision" not in proposal:
        return None

    decision = proposal["decision"]
    required_fields = ("side", "rsi", "trap_wick", "entry", "sl", "tp")
    if not isinstance(decision, dict) or any(
        field not in decision for field in required_fields
    ):
        return "invalid_or_incomplete_proposal"

    rsi = finite_number(decision["rsi"])
    if (
        decision["side"] not in ("BUY", "SELL")
        or rsi is None
        or not 0 <= rsi <= 100
        or type(decision["trap_wick"]) is not bool
        or validated_risk_inputs(proposal) is None
    ):
        return "invalid_or_incomplete_proposal"

    return None


def _get_market_features(
    *,
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    limit: int | None,
    orchestrator: MarketIntelligenceOrchestrator | None,
) -> FeatureSet:
    if orchestrator is None:
        raise HTTPException(
            status_code=503,
            detail="market data provider is not configured",
        )

    if start.tzinfo is None or start.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail="start must include a timezone",
        )
    if end.tzinfo is None or end.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail="end must include a timezone",
        )
    if end < start:
        raise HTTPException(
            status_code=422,
            detail="end must be on or after start",
        )

    try:
        instrument = orchestrator.catalogue.get_by_symbol(symbol)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"unknown instrument: {symbol}",
        ) from None
    if not instrument.enabled:
        raise HTTPException(
            status_code=403,
            detail=f"instrument is disabled: {instrument.symbol}",
        )

    feature_request = MarketFeatureRequest(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        limit=limit,
    )
    try:
        return orchestrator.get_features(feature_request)
    except UnsupportedTimeframeError as error:
        raise HTTPException(
            status_code=422,
            detail=str(error),
        ) from error
    except MarketDataLimitError as error:
        raise HTTPException(
            status_code=422,
            detail=str(error),
        ) from error
    except TimeoutError as error:
        _record_provider_failure(error, status_code=504)
        logger.exception(
            "Market data provider timed out",
            extra={"event": "provider.failure", "status_code": 504},
        )
        raise HTTPException(
            status_code=504,
            detail="market data provider timed out",
        ) from error
    except InvalidMarketDataError as error:
        _record_provider_failure(error, status_code=502)
        logger.exception("Market data provider returned invalid data")
        raise HTTPException(
            status_code=502,
            detail="market data provider returned invalid data",
        ) from error
    except Exception as error:
        _record_provider_failure(error, status_code=502)
        logger.exception("Market data feature request failed")
        raise HTTPException(
            status_code=502,
            detail="market data provider request failed",
        ) from error


def _get_market_candles(
    *,
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    limit: int | None,
    orchestrator: MarketIntelligenceOrchestrator | None,
):
    """Retrieve validated candles for the read-only chart endpoint."""
    if orchestrator is None:
        raise HTTPException(
            status_code=503,
            detail="market data provider is not configured",
        )

    if start.tzinfo is None or start.utcoffset() is None:
        raise HTTPException(status_code=422, detail="start must include a timezone")
    if end.tzinfo is None or end.utcoffset() is None:
        raise HTTPException(status_code=422, detail="end must include a timezone")
    if end < start:
        raise HTTPException(status_code=422, detail="end must be on or after start")

    try:
        instrument = orchestrator.catalogue.get_by_symbol(symbol)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"unknown instrument: {symbol}",
        ) from None

    if not instrument.enabled:
        raise HTTPException(
            status_code=403,
            detail=f"instrument is disabled: {instrument.symbol}",
        )

    request = MarketFeatureRequest(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        limit=limit,
    )

    try:
        return orchestrator.get_market_data(request)
    except UnsupportedTimeframeError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except MarketDataLimitError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except TimeoutError as error:
        _record_provider_failure(error, status_code=504)
        logger.exception("Market data provider timed out")
        raise HTTPException(
            status_code=504,
            detail="market data provider timed out",
        ) from error
    except InvalidMarketDataError as error:
        _record_provider_failure(error, status_code=502)
        logger.exception("Market data provider returned invalid data")
        raise HTTPException(
            status_code=502,
            detail="market data provider returned invalid data",
        ) from error
    except Exception as error:
        _record_provider_failure(error, status_code=502)
        logger.exception("Market data candle request failed")
        raise HTTPException(
            status_code=502,
            detail="market data provider request failed",
        ) from error


def _market_candles_message(result, *, symbol: str, timeframe: Timeframe):
    """Serialize validated OHLCV data without converting prices to floats."""
    return {
        "symbol": symbol,
        "timeframe": timeframe.value,
        "source": result.source,
        "retrieval_status": result.status.value,
        "retrieved_at": result.retrieved_at.isoformat(),
        "candles": [
            {
                "timestamp": candle.timestamp.isoformat(),
                "open": _decimal_string(candle.open),
                "high": _decimal_string(candle.high),
                "low": _decimal_string(candle.low),
                "close": _decimal_string(candle.close),
                "volume": _decimal_string(candle.volume),
                "data_status": candle.data_status.value,
            }
            for candle in result.candles
        ],
    }


def _analysis_proposal_error(proposal: dict[str, Any]) -> str | None:
    decision = proposal.get("decision")
    if not isinstance(decision, dict):
        return "invalid_or_incomplete_proposal"
    if decision.get("side") not in ("BUY", "SELL"):
        return "invalid_or_incomplete_proposal"
    if validated_risk_inputs(proposal) is None:
        return "invalid_or_incomplete_proposal"
    return None


def _trusted_simulation_source(features: FeatureSet) -> bool:
    return features.quality.source == "synthetic"


def _historical_candle_statuses(features: FeatureSet) -> bool:
    quality = features.quality
    return (
        quality.candle_count == len(quality.data_statuses)
        and all(
            status.value == "historical"
            for status in quality.data_statuses
        )
    )


def _agent_assessments(
    result: FeatureDecisionResult,
) -> list[dict[str, Any]]:
    by_source = {
        voter_result.source: voter_result.result
        for voter_result in result.voter_results
    }
    assessments = []
    for source in ("trend_ai", "trap_ai", "risk_ai"):
        assessment = by_source.get(source)
        assessments.append(
            {
                "agent": source,
                "status": "evaluated" if isinstance(assessment, dict) else "not_evaluated",
                "vote": assessment.get("vote") if isinstance(assessment, dict) else None,
                "assessment": assessment if isinstance(assessment, dict) else None,
            }
        )
    return assessments


def _unavailable_simulation_result(
    *,
    simulation_id: str,
    symbol: str,
    timeframe: Timeframe,
) -> dict[str, Any]:
    return {
        "request_id": simulation_id,
        "instrument": symbol,
        "timeframe": timeframe.value,
        "data": {
            "source": None,
            "timestamp": None,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "retrieval_status": "unavailable",
            "candle_count": 0,
            "candle_statuses": [],
        },
        "feature_readiness": FeatureReadiness.UNDEFINED.value,
        "features": {
            "symbol": symbol,
            "timeframe": timeframe.value,
            "status": "UNDEFINED",
        },
        "agent_assessments": [
            {
                "agent": source,
                "status": "not_evaluated",
                "vote": None,
                "assessment": None,
            }
            for source in ("trend_ai", "trap_ai", "risk_ai")
        ],
        "decision": {
            "approved": False,
            "reason": "market_data_unavailable",
            "simulation_only": True,
        },
        "explanation": (
            "Simulation analysis could not retrieve valid market data. "
            "No trade was executed."
        ),
        "simulation_only": True,
    }


def _save_simulation_history(
    history_store: SQLiteSimulationHistory,
    result: dict[str, Any],
    request: SimulationAnalysisRequest,
) -> None:
    try:
        history_store.save(
            result,
            requested_start=request.start,
            requested_end=request.end,
        )
    except SimulationHistoryError as error:
        logger.exception("Could not persist simulation analysis")
        raise HTTPException(
            status_code=503,
            detail="simulation history is not available",
        ) from error


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    supplied_id = request.headers.get("X-Request-ID", "")
    correlation_id = (
        supplied_id if _REQUEST_ID_PATTERN.fullmatch(supplied_id) else str(uuid4())
    )
    request.state.request_id = correlation_id
    token = _request_id.set(correlation_id)
    started = time.monotonic()
    try:
        settings = getattr(request.app.state, "settings", None)
        origin = request.headers.get("origin")
        allowed_origins = getattr(settings, "cors_origins", ())
        if request.method == "OPTIONS" and request.headers.get(
            "access-control-request-method"
        ):
            if origin not in allowed_origins:
                response = JSONResponse(
                    status_code=403,
                    content={"detail": "origin is not allowed"},
                )
            else:
                requested_method = request.headers.get(
                    "access-control-request-method", ""
                ).upper()
                if requested_method not in {"GET", "POST"}:
                    response = JSONResponse(
                        status_code=403,
                        content={"detail": "method is not allowed"},
                    )
                else:
                    requested_headers = {
                        header.strip().lower()
                        for header in request.headers.get(
                            "access-control-request-headers", ""
                        ).split(",")
                        if header.strip()
                    }
                    permitted_headers = {
                        "authorization",
                        "content-type",
                        "x-request-id",
                    }
                    if not requested_headers.issubset(permitted_headers):
                        response = JSONResponse(
                            status_code=403,
                            content={"detail": "headers are not allowed"},
                        )
                    else:
                        response = Response(status_code=204)
                        response.headers["Access-Control-Allow-Methods"] = (
                            "GET, POST, OPTIONS"
                        )
                        response.headers["Access-Control-Allow-Headers"] = (
                            "Authorization, Content-Type, X-Request-ID"
                        )
                        response.headers["Access-Control-Max-Age"] = "600"
        else:
            limit = getattr(settings, "requests_per_minute", 120)
            now = int(time.time())
            window = now // 60
            client_host = (
                request.client.host if request.client is not None else "unknown"
            )
            rate_key = (client_host, window)
            buckets = request.app.state.rate_limit_buckets
            if not isinstance(buckets, OrderedDict):
                buckets = OrderedDict(buckets)
                request.app.state.rate_limit_buckets = buckets
            if rate_key not in buckets and len(buckets) >= 8192:
                buckets.popitem(last=False)
            count = buckets.get(rate_key, 0)
            if count >= limit:
                response = JSONResponse(
                    status_code=429,
                    content={"detail": "rate limit exceeded"},
                    headers={"Retry-After": str(60 - now % 60)},
                )
            else:
                buckets[rate_key] = count + 1
                buckets.move_to_end(rate_key)
                try:
                    response = await call_next(request)
                except Exception:
                    logger.exception(
                        "HTTP request raised an unhandled error",
                        extra={
                            "event": "http.request_failed",
                            "method": request.method,
                            "path": request.url.path,
                            "status_code": 500,
                            "duration_ms": round(
                                (time.monotonic() - started) * 1000,
                                2,
                            ),
                        },
                    )
                    response = JSONResponse(
                        status_code=500,
                        content={"detail": "internal server error"},
                        headers={"X-Request-ID": correlation_id},
                    )
        if origin in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers.append("Vary", "Origin")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        duration_ms = round((time.monotonic() - started) * 1000, 2)
        response.headers["X-Request-ID"] = correlation_id
        logger.info(
            "HTTP request completed",
            extra={
                "event": "http.request",
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": duration_ms,
            },
        )
        return response
    finally:
        _request_id.reset(token)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, error: Exception):
    logger.exception(
        "Unhandled application error",
        extra={"event": "http.unhandled_error", "path": request.url.path},
    )
    return JSONResponse(
        status_code=500,
        content={"detail": "internal server error"},
        headers={"X-Request-ID": _request_id.get()},
    )


def _health_database_status() -> tuple[bool, str | None]:
    store = getattr(app.state, "simulation_history_store", None)
    if not isinstance(store, SQLiteSimulationHistory):
        return False, "not_configured"
    try:
        store.check_ready()
    except SimulationHistoryError:
        logger.warning(
            "Health check found SQLite unavailable",
            extra={"event": "health.database_unavailable"},
        )
        return False, "unavailable"
    return True, None


@app.get("/health")
def health():
    database_ready, _ = _health_database_status()
    lifecycle_ready = getattr(app.state, "lifecycle_status", "not_started") == "ready"
    is_healthy = database_ready and lifecycle_ready
    if not is_healthy:
        raise HTTPException(status_code=503, detail={"ok": False})
    return {"ok": True}


@app.get("/health/operations")
def operational_health(
    _: None = Depends(require_role("operator")),
):
    """Return detailed operational status without changing simulation APIs."""
    database_ready, database_error = _health_database_status()
    lifecycle_status = getattr(app.state, "lifecycle_status", "not_started")
    now = datetime.now(timezone.utc)
    failures = list(getattr(app.state, "recent_provider_failures", ()))
    recent_failures = [
        failure
        for failure in failures
        if (now - datetime.fromisoformat(failure["occurred_at"]))
        .total_seconds()
        <= 24 * 60 * 60
    ]
    started_at = getattr(app.state, "started_at_monotonic", time.monotonic())
    retention_days = getattr(
        getattr(app.state, "settings", None),
        "retention_days",
        None,
    )
    return {
        "status": (
            "healthy"
            if database_ready and lifecycle_status == "ready"
            else "degraded"
        ),
        "api": {"available": True},
        "database": {
            "connected": database_ready,
            "error": database_error,
        },
        "last_successful_simulation_at": app.state.last_successful_simulation_at,
        "recent_provider_failures": recent_failures,
        "uptime_seconds": round(max(0.0, time.monotonic() - started_at), 2),
        "lifecycle": lifecycle_status,
        "maintenance": {
            "retention_days": retention_days,
            "last_run_at": app.state.last_maintenance_at,
            "last_error": app.state.last_maintenance_error,
            "enabled": retention_days is not None,
        },
        "backup": (
            app.state.backup_manager.status()
            if isinstance(
                getattr(app.state, "backup_manager", None),
                SQLiteBackupManager,
            )
            else {"enabled": False, "last_status": "disabled"}
        ),
    }


@app.get("/market/candles")
def market_candles(
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    limit: int | None = Query(default=None, gt=0),
    orchestrator: MarketIntelligenceOrchestrator | None = Depends(
        get_market_intelligence_orchestrator
    ),
    _: None = Depends(require_role("reader")),
):
    """Return validated historical OHLCV candles for read-only charting."""
    result = _get_market_candles(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        limit=limit,
        orchestrator=orchestrator,
    )
    return _market_candles_message(
        result,
        symbol=symbol,
        timeframe=timeframe,
    )


@app.get("/market/features")
def market_features(
    symbol: str,
    timeframe: Timeframe,
    start: datetime,
    end: datetime,
    limit: int | None = Query(default=None, gt=0),
    orchestrator: MarketIntelligenceOrchestrator | None = Depends(
        get_market_intelligence_orchestrator
    ),
    _: None = Depends(require_role("reader")),
):
    """Return read-only, calculated market features in a UAL v2 INFORM."""
    features = _get_market_features(
        symbol=symbol,
        timeframe=timeframe,
        start=start,
        end=end,
        limit=limit,
        orchestrator=orchestrator,
    )
    return _feature_message(features)


@app.post("/market/simulations/analyze")
def analyze_simulation(
    analysis_request: SimulationAnalysisRequest,
    orchestrator: MarketIntelligenceOrchestrator | None = Depends(
        get_market_intelligence_orchestrator
    ),
    adapter: FeatureAgentAdapter | None = Depends(get_feature_agent_adapter),
    coordinator: FeatureDecisionCoordinator | None = Depends(
        get_feature_decision_coordinator
    ),
    history_store: SQLiteSimulationHistory | None = Depends(
        get_simulation_history_store
    ),
    _: None = Depends(require_role("analyst")),
):
    """Evaluate an explicit proposal against synthetic features; never execute."""
    if adapter is None or coordinator is None:
        raise HTTPException(
            status_code=503,
            detail="simulation analysis is not configured",
        )
    if history_store is None:
        raise HTTPException(
            status_code=503,
            detail="simulation history is not available",
        )

    proposal_error = _analysis_proposal_error(analysis_request.proposal)
    if proposal_error is not None:
        raise HTTPException(status_code=422, detail=proposal_error)

    simulation_id = str(uuid4())
    try:
        features = _get_market_features(
            symbol=analysis_request.symbol,
            timeframe=analysis_request.timeframe,
            start=analysis_request.start,
            end=analysis_request.end,
            limit=analysis_request.limit,
            orchestrator=orchestrator,
        )
    except HTTPException as error:
        if error.status_code in (502, 504):
            failure_result = _unavailable_simulation_result(
                simulation_id=simulation_id,
                symbol=analysis_request.symbol,
                timeframe=analysis_request.timeframe,
            )
            _save_simulation_history(
                history_store,
                failure_result,
                analysis_request,
            )
        raise
    trusted_source = _trusted_simulation_source(features)
    historical_statuses = _historical_candle_statuses(features)
    provider_reports_stale = (
        features.quality.retrieval_status is RetrievalStatus.STALE
    )
    if trusted_source and (historical_statuses or provider_reports_stale):
        feature_readiness = _readiness(features)
    else:
        feature_readiness = FeatureReadiness.UNDEFINED
    trusted_data = trusted_source and historical_statuses
    if trusted_data:
        feature_inputs = adapter.adapt(analysis_request.proposal, features)
    else:
        feature_inputs = AgentFeatureInputs(
            readiness=feature_readiness,
            trend_proposal=None,
            trap_proposal=None,
            risk_proposal=None,
        )
    result = coordinator.decide(feature_inputs)
    if not trusted_source or (
        not historical_statuses and not provider_reports_stale
    ):
        reason = "synthetic_historical_data_required"
        explanation = (
            "Analysis was rejected because the provider did not return "
            "synthetic historical candles."
        )
    elif result.approved:
        reason = result.reason
        explanation = (
            "The simulation passed the feature-readiness, TrendAI, TrapAI, "
            "RiskAI, and vote-threshold checks. No trade was executed."
        )
    else:
        reason = result.reason
        explanation = (
            f"The simulation was rejected: {result.reason}. "
            "No trade was executed."
        )

    feature_message = _feature_message(features)
    data_evidence = feature_message["evidence"][0]
    analysis_result = {
        "request_id": simulation_id,
        "instrument": features.symbol,
        "timeframe": features.timeframe.value,
        "data": {
            "source": data_evidence["source"],
            "timestamp": feature_message["decision"]["as_of"],
            "retrieved_at": data_evidence["retrieved_at"],
            "retrieval_status": data_evidence["retrieval_status"],
            "candle_count": data_evidence["candle_count"],
            "candle_statuses": data_evidence["data_statuses"],
        },
        "feature_readiness": feature_readiness.value,
        "features": feature_message["decision"],
        "agent_assessments": _agent_assessments(result),
        "decision": {
            "approved": result.approved and trusted_data,
            "reason": reason,
            "simulation_only": True,
        },
        "explanation": explanation,
        "simulation_only": True,
    }
    _save_simulation_history(history_store, analysis_result, analysis_request)
    app.state.last_successful_simulation_at = datetime.now(timezone.utc).isoformat()
    return analysis_result


@app.get("/market/simulations")
def list_simulations(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    history_store: SQLiteSimulationHistory | None = Depends(
        get_simulation_history_store
    ),
    _: None = Depends(require_role("reader")),
):
    """Return a paginated, newest-first page of simulation history."""
    if history_store is None:
        raise HTTPException(
            status_code=503,
            detail="simulation history is not available",
        )
    try:
        return history_store.list(limit=limit, offset=offset)
    except SimulationHistoryError as error:
        logger.exception("Could not retrieve simulation history")
        raise HTTPException(
            status_code=503,
            detail="simulation history is not available",
        ) from error


@app.get("/market/simulations/{simulation_id}")
def get_simulation(
    simulation_id: str,
    history_store: SQLiteSimulationHistory | None = Depends(
        get_simulation_history_store
    ),
    _: None = Depends(require_role("reader")),
):
    """Return one persisted simulation result by its UUID."""
    if history_store is None:
        raise HTTPException(
            status_code=503,
            detail="simulation history is not available",
        )
    try:
        simulation = history_store.get(simulation_id)
    except SimulationHistoryError as error:
        logger.exception("Could not retrieve simulation history item")
        raise HTTPException(
            status_code=503,
            detail="simulation history is not available",
        ) from error
    if simulation is None:
        raise HTTPException(
            status_code=404,
            detail="simulation history item was not found",
        )
    return simulation


@app.post("/run")
def run_team(
    p: Proposal,
    _: None = Depends(require_role("analyst")),
):
    proposal = p.proposal

    voters = [TrendAI(), TrapAI(), RiskAI()]
    decision_agent = DecisionAI()
    votes = []
    decision_missing = "decision" not in proposal
    proposal_error = _simulation_proposal_error(proposal)

    for agent in voters:
        decision = (
            {"vote": 0, "note": proposal_error}
            if proposal_error is not None
            else agent.vote(proposal)
        )

        vote_message = ual2_make(
            src=agent.name,
            dst="simulation_team",
            act="VOTE",
            obj="simulation_review",
            conf=0.8,
            goal="evaluate_simulation_proposal",
            decision=decision,
            trace=["evaluate", "vote"]
        )

        votes.append(vote_message)

    if proposal_error is not None or decision_missing:
        result = {
            "approved": False,
            "reason": proposal_error or "invalid_or_incomplete_proposal",
        }
    else:
        risk_approved = any(
            vote["src"] == "risk_ai"
            and vote["decision"].get("vote") == 1
            for vote in votes
        )
        if not risk_approved:
            result = {
                "approved": False,
                "reason": "risk_ai_rejected",
            }
        else:
            result = decision_agent.decide(votes=votes, proposal=proposal)

    if result["approved"]:
        result_message = ual2_make(
            src="simulation_team",
            dst="simulation_only",
            act="INFORM",
            obj="simulation_approval",
            conf=0.9,
            goal="record_simulation_approval",
            decision=result["final"],
            trace=["count_votes", "approve_simulation"]
        )
    else:
        result_message = ual2_make(
            src="simulation_team",
            dst="simulation_only",
            act="ERROR",
            obj="simulation_rejected",
            conf=0.85,
            goal="record_simulation_rejection",
            decision=result,
            trace=["count_votes", "reject_simulation"]
        )

    return {
        "votes": votes,
        "result": result_message
    }
