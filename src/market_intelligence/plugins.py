"""Versioned plugin contracts and a guarded registry for simulation workflows.

This module describes and validates adapters. It never imports code from a
plugin package or executes uploaded files. Third-party agent execution must be
provided through the host's isolated-process transport adapter.
"""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import logging
import re
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.market_intelligence.providers import Timeframe
from src.market_intelligence.trading_contracts import SpecialistFinding


PLUGIN_API_VERSION = "1.0"
CORE_VERSION = "0.1.0"
_logger = logging.getLogger(__name__)
_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
_VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+$")
_AGENT_PERMISSIONS = frozenset(
    {"market_data.read", "features.read", "assessment.submit"}
)
_CONNECTOR_PERMISSIONS = {
    "market_data": frozenset({"market_data.read"}),
    "account_information": frozenset({"account.read"}),
    "simulated_execution": frozenset({"simulation.submit"}),
}
_REQUIRED_AGENT_OUTPUTS = frozenset({"direction", "confidence", "evidence"})


class PluginCategory(str, Enum):
    AI_AGENT = "ai_agent"
    MARKET_DATA = "market_data"
    ACCOUNT_INFORMATION = "account_information"
    SIMULATED_EXECUTION = "simulated_execution"


class PluginManifest(BaseModel):
    """Portable plugin identity, compatibility, capability and permission data."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plugin_id: str
    name: str = Field(min_length=1, max_length=120)
    category: PluginCategory
    version: str
    api_version: str = PLUGIN_API_VERSION
    core_compatibility: str = "0.1.x"
    publisher: Literal["first_party", "third_party"] = "first_party"
    isolation: Literal["trusted_process", "isolated_process"] = "trusted_process"
    capabilities: tuple[str, ...] = ()
    required_inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()

    @field_validator("plugin_id")
    @classmethod
    def valid_plugin_id(cls, value: str) -> str:
        if not _ID_PATTERN.fullmatch(value):
            raise ValueError("plugin_id must be a stable lowercase identifier")
        return value

    @field_validator("version")
    @classmethod
    def valid_semver(cls, value: str) -> str:
        if not _VERSION_PATTERN.fullmatch(value):
            raise ValueError("version must use MAJOR.MINOR.PATCH")
        return value

    @field_validator("category")
    @classmethod
    def supported_category(cls, value: PluginCategory) -> PluginCategory:
        return value


class AgentAssessmentOutput(BaseModel):
    """Untrusted plugin output validated before it enters deliberation."""

    model_config = ConfigDict(extra="forbid")

    direction: int = Field(ge=-1, le=1)
    confidence: Decimal = Field(ge=Decimal(0), le=Decimal(1))
    evidence: tuple[str, ...] = Field(min_length=1)
    critical_warning: bool = False

    @field_validator("confidence")
    @classmethod
    def finite_confidence(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("confidence must be finite")
        return value


@dataclass(frozen=True)
class AgentContext:
    cycle_id: str
    symbol: str
    timeframe: Timeframe
    candle_timestamp: datetime
    inputs: Mapping[str, object]


@dataclass(frozen=True)
class PluginRun:
    plugin_id: str
    status: str
    finding: SpecialistFinding | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class PluginAuditEvent:
    occurred_at: datetime
    actor: str
    action: str
    plugin_id: str
    version: str


@runtime_checkable
class AgentPlugin(Protocol):
    manifest: PluginManifest

    async def assess(self, context: AgentContext) -> Mapping[str, Any]:
        """Return a structured, untrusted assessment for one cycle."""
        ...


@runtime_checkable
class IsolatedAgentTransport(Protocol):
    async def request_assessment(
        self, plugin_id: str, payload: Mapping[str, object]
    ) -> Mapping[str, Any]:
        """Exchange JSON-compatible data with an externally isolated process."""
        ...


class IsolatedAgentAdapter:
    """Host-owned IPC adapter; third-party code itself is never imported here."""

    def __init__(self, manifest: PluginManifest, transport: IsolatedAgentTransport):
        self.manifest = manifest
        self._transport = transport

    async def assess(self, context: AgentContext) -> Mapping[str, Any]:
        return await self._transport.request_assessment(
            self.manifest.plugin_id,
            {
                "cycle_id": context.cycle_id,
                "symbol": context.symbol,
                "timeframe": context.timeframe.value,
                "candle_timestamp": context.candle_timestamp.isoformat(),
                "inputs": dict(context.inputs),
            },
        )


@dataclass
class _RegistryEntry:
    manifest: PluginManifest
    implementation: AgentPlugin
    enabled: bool = False
    healthy: bool | None = None


class AgentPluginRegistry:
    """Manage trusted agent adapters without loading plugin code dynamically."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 2.0,
        core_version: str = CORE_VERSION,
        audit_sink: Callable[[PluginAuditEvent], None] | None = None,
    ) -> None:
        if isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._timeout = timeout_seconds
        self._core_version = core_version
        self._audit_sink = audit_sink
        self._entries: dict[str, _RegistryEntry] = {}
        self._audit_events: list[PluginAuditEvent] = []

    @property
    def audit_events(self) -> tuple[PluginAuditEvent, ...]:
        return tuple(self._audit_events)

    def validate(self, manifest: PluginManifest) -> None:
        """Validate compatibility, allowed permissions and declared outputs."""
        if not isinstance(manifest, PluginManifest):
            raise TypeError("manifest must be PluginManifest")
        if manifest.api_version != PLUGIN_API_VERSION:
            raise ValueError("plugin API version is incompatible")
        match = re.fullmatch(r"(\d+)\.(\d+)\.x", manifest.core_compatibility)
        core = tuple(int(part) for part in self._core_version.split("."))
        if not match or tuple(int(part) for part in match.groups()) != core[:2]:
            raise ValueError("plugin core compatibility is incompatible")
        if manifest.category != PluginCategory.AI_AGENT:
            raise ValueError("agent registry accepts AI agent plugins only")
        if manifest.publisher not in {"first_party", "third_party"}:
            raise ValueError("publisher must be first_party or third_party")
        if manifest.isolation not in {"trusted_process", "isolated_process"}:
            raise ValueError("unsupported plugin isolation boundary")
        if manifest.publisher == "third_party" and manifest.isolation != "isolated_process":
            raise ValueError("third-party agents require isolated-process execution")
        if not manifest.capabilities or not manifest.required_inputs or not manifest.permissions:
            raise ValueError(
                "agent manifest must declare capabilities, required inputs, and permissions"
            )
        if not set(manifest.permissions) <= _AGENT_PERMISSIONS:
            raise ValueError("agent plugin requests a protected permission")
        if not set(manifest.outputs) >= _REQUIRED_AGENT_OUTPUTS:
            raise ValueError("agent plugin must declare all required outputs")
        if len(set(manifest.dependencies)) != len(manifest.dependencies):
            raise ValueError("plugin dependencies must be unique")

    def register(
        self, manifest: PluginManifest, implementation: AgentPlugin, *, actor: str
    ) -> None:
        self.validate(manifest)
        if not callable(getattr(implementation, "assess", None)):
            raise ValueError("agent plugin must implement assess")
        if getattr(implementation, "manifest", None) != manifest:
            raise ValueError("implementation manifest does not match registration")
        if manifest.publisher == "third_party" and not isinstance(
            implementation, IsolatedAgentAdapter
        ):
            raise ValueError("third-party code must use the host isolated-process adapter")
        if manifest.plugin_id in self._entries:
            raise ValueError("plugin is already registered")
        self._record(actor, "register", manifest)
        self._entries[manifest.plugin_id] = _RegistryEntry(manifest, implementation)

    def enable(self, plugin_id: str, *, actor: str) -> None:
        entry = self._entry(plugin_id)
        self.validate(entry.manifest)
        for dependency in entry.manifest.dependencies:
            required = self._entries.get(dependency)
            if required is None or not required.enabled:
                raise ValueError("plugin dependency is unavailable")
        self._record(actor, "enable", entry.manifest)
        entry.enabled = True
        entry.healthy = True

    def disable(self, plugin_id: str, *, actor: str) -> None:
        entry = self._entry(plugin_id)
        self._record(actor, "disable", entry.manifest)
        entry.enabled = False

    def remove(self, plugin_id: str, *, actor: str) -> None:
        entry = self._entry(plugin_id)
        if entry.enabled:
            raise ValueError("disable plugin before removal")
        if any(
            other.enabled and plugin_id in other.manifest.dependencies
            for other in self._entries.values()
        ):
            raise ValueError("enabled plugins depend on this plugin")
        self._record(actor, "remove", entry.manifest)
        del self._entries[plugin_id]

    def health(self, plugin_id: str) -> str:
        entry = self._entry(plugin_id)
        if not entry.enabled:
            return "disabled"
        return "healthy" if entry.healthy else "unhealthy"

    async def assess_enabled(self, context: AgentContext) -> tuple[PluginRun, ...]:
        """Isolate plugin failures; successful outputs alone enter deliberation."""
        runs = await asyncio.gather(*(
            self._assess_one(entry, context)
            for entry in tuple(self._entries.values())
            if entry.enabled
        ))
        return tuple(runs)

    async def _assess_one(
        self, entry: _RegistryEntry, context: AgentContext
    ) -> PluginRun:
        missing = set(entry.manifest.required_inputs) - set(context.inputs)
        if missing:
            entry.healthy = False
            return PluginRun(entry.manifest.plugin_id, "unavailable", error_code="missing_input")
        try:
            raw = await asyncio.wait_for(
                entry.implementation.assess(context), timeout=self._timeout
            )
            if not isinstance(raw, Mapping):
                raise ValueError("malformed output")
            if not set(raw) <= set(entry.manifest.outputs):
                raise ValueError("undeclared output")
            output = AgentAssessmentOutput.model_validate(raw)
            finding = SpecialistFinding(
                agent=entry.manifest.plugin_id,
                direction=output.direction,
                confidence=output.confidence,
                evidence=output.evidence,
                critical_warning=output.critical_warning,
            )
        except asyncio.TimeoutError:
            entry.healthy = False
            _logger.warning(
                "Agent plugin timed out", extra={"plugin_id": entry.manifest.plugin_id}
            )
            return PluginRun(entry.manifest.plugin_id, "unavailable", error_code="timeout")
        except Exception as error:
            entry.healthy = False
            _logger.warning(
                "Agent plugin failed output validation or execution",
                extra={
                    "plugin_id": entry.manifest.plugin_id,
                    "error_type": type(error).__name__,
                },
            )
            return PluginRun(
                entry.manifest.plugin_id, "unavailable", error_code="invalid_output"
            )
        entry.healthy = True
        return PluginRun(entry.manifest.plugin_id, "available", finding=finding)

    def _entry(self, plugin_id: str) -> _RegistryEntry:
        try:
            return self._entries[plugin_id]
        except KeyError:
            raise KeyError("plugin is not registered") from None

    def _record(self, actor: str, action: str, manifest: PluginManifest) -> None:
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("actor is required for plugin audit events")
        event = PluginAuditEvent(
            occurred_at=datetime.now(timezone.utc),
            actor=actor.strip(),
            action=action,
            plugin_id=manifest.plugin_id,
            version=manifest.version,
        )
        if self._audit_sink is not None:
            self._audit_sink(event)
        self._audit_events.append(event)


@dataclass(frozen=True)
class AccountInformation:
    account_id: str
    currency: str
    balance: Decimal
    equity: Decimal


@runtime_checkable
class AccountInformationProvider(Protocol):
    """Read-only account snapshot interface, separate from market data."""

    def get_account_information(self) -> AccountInformation:
        ...


@runtime_checkable
class SimulatedExecutionProvider(Protocol):
    """Simulated-only execution boundary; no live-order operation exists."""

    async def submit_simulated_order(
        self, decision: object
    ) -> Mapping[str, Any]:
        ...


def validate_connector_manifest(manifest: PluginManifest) -> None:
    """Validate future connector permissions without activating a connector."""
    if not isinstance(manifest, PluginManifest):
        raise TypeError("manifest must be PluginManifest")
    if manifest.api_version != PLUGIN_API_VERSION:
        raise ValueError("plugin API version is incompatible")
    match = re.fullmatch(r"(\d+)\.(\d+)\.x", manifest.core_compatibility)
    core = tuple(int(part) for part in CORE_VERSION.split("."))
    if not match or tuple(int(part) for part in match.groups()) != core[:2]:
        raise ValueError("plugin core compatibility is incompatible")
    allowed = _CONNECTOR_PERMISSIONS.get(manifest.category)
    if allowed is None or not set(manifest.permissions) <= allowed:
        raise ValueError("connector category or permissions are not supported")
    if manifest.publisher not in {"first_party", "third_party"} or manifest.isolation not in {
        "trusted_process", "isolated_process"
    }:
        raise ValueError("connector publisher or isolation is unsupported")
    if manifest.publisher == "third_party" and manifest.isolation != "isolated_process":
        raise ValueError("third-party connectors require process isolation")
