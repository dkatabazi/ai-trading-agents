import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from src.market_intelligence.plugins import (
    AgentContext,
    AgentPluginRegistry,
    IsolatedAgentAdapter,
    PluginManifest,
    validate_connector_manifest,
)
from src.market_intelligence.providers import Timeframe


def agent_manifest(**overrides):
    values = {
        "plugin_id": "example.trend",
        "name": "Example Trend",
        "category": "ai_agent",
        "version": "1.2.0",
        "capabilities": ("trend_assessment",),
        "required_inputs": ("features",),
        "outputs": ("direction", "confidence", "evidence"),
        "permissions": ("features.read", "assessment.submit"),
    }
    values.update(overrides)
    return PluginManifest(**values)


class StubPlugin:
    def __init__(self, manifest, result=None, *, error=None, delay=0):
        self.manifest = manifest
        self.result = result or {
            "direction": 1,
            "confidence": "0.75",
            "evidence": ["validated feature evidence"],
        }
        self.error = error
        self.delay = delay

    async def assess(self, context):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise RuntimeError(self.error)
        return self.result


class StubTransport:
    async def request_assessment(self, plugin_id, payload):
        return {
            "direction": 0,
            "confidence": "0.5",
            "evidence": [f"isolated response for {plugin_id}"],
        }


def context():
    return AgentContext(
        cycle_id="cycle-1",
        symbol="EUR/USD",
        timeframe=Timeframe.HOUR_1,
        candle_timestamp=datetime(2026, 12, 17, 12, tzinfo=timezone.utc),
        inputs={"features": {"rsi": "55"}},
    )


def test_registry_lifecycle_validation_and_audit_log():
    registry = AgentPluginRegistry()
    manifest = agent_manifest()
    registry.register(manifest, StubPlugin(manifest), actor="owner")
    assert registry.health(manifest.plugin_id) == "disabled"
    registry.enable(manifest.plugin_id, actor="owner")
    assert registry.health(manifest.plugin_id) == "healthy"
    registry.disable(manifest.plugin_id, actor="owner")
    registry.remove(manifest.plugin_id, actor="owner")
    assert [event.action for event in registry.audit_events] == [
        "register", "enable", "disable", "remove"
    ]


def test_registry_rejects_incompatible_or_protected_permissions():
    registry = AgentPluginRegistry()
    with pytest.raises(ValueError, match="incompatible"):
        registry.register(
            agent_manifest(api_version="99.0"),
            StubPlugin(agent_manifest(api_version="99.0")),
            actor="owner",
        )

    unsafe = agent_manifest(permissions=("risk_policy.modify",))
    with pytest.raises(ValueError, match="protected permission"):
        registry.validate(unsafe)


def test_plugin_output_is_validated_and_only_valid_findings_are_returned():
    manifest = agent_manifest()
    registry = AgentPluginRegistry()
    registry.register(manifest, StubPlugin(manifest), actor="owner")
    registry.enable(manifest.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))

    assert len(result) == 1
    assert result[0].status == "available"
    assert result[0].finding.agent == manifest.plugin_id
    assert result[0].finding.confidence == Decimal("0.75")


@pytest.mark.parametrize(
    "output",
    [
        {"direction": 4, "confidence": "0.5", "evidence": ["bad direction"]},
        {"direction": 1, "confidence": "NaN", "evidence": ["bad confidence"]},
        {"direction": 1, "confidence": "0.5", "evidence": []},
        {"direction": 1, "confidence": "0.5", "evidence": ["ok"], "vote": 1},
    ],
)
def test_malformed_or_undeclared_plugin_output_is_isolated(output):
    manifest = agent_manifest()
    registry = AgentPluginRegistry()
    registry.register(manifest, StubPlugin(manifest, output), actor="owner")
    registry.enable(manifest.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))

    assert result[0].status == "unavailable"
    assert result[0].finding is None
    assert registry.health(manifest.plugin_id) == "unhealthy"


def test_plugin_timeout_is_isolated_from_team_cycle():
    manifest = agent_manifest()
    registry = AgentPluginRegistry(timeout_seconds=0.001)
    registry.register(
        manifest, StubPlugin(manifest, delay=0.02), actor="owner"
    )
    registry.enable(manifest.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))

    assert result[0].status == "unavailable"
    assert result[0].error_code == "timeout"


def test_missing_required_input_does_not_raise_or_invalidate_cycle():
    manifest = agent_manifest(required_inputs=("candles",))
    registry = AgentPluginRegistry()
    registry.register(manifest, StubPlugin(manifest), actor="owner")
    registry.enable(manifest.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))

    assert result[0].status == "unavailable"
    assert result[0].error_code == "missing_input"


def test_plugin_exception_is_safely_logged_without_exception_text(caplog):
    manifest = agent_manifest()
    registry = AgentPluginRegistry()
    registry.register(
        manifest, StubPlugin(manifest, error="sensitive-plugin-detail"), actor="owner"
    )
    registry.enable(manifest.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))

    assert result[0].status == "unavailable"
    assert "sensitive-plugin-detail" not in caplog.text


def test_faulty_plugin_does_not_cancel_healthy_plugin_assessment():
    registry = AgentPluginRegistry()
    faulty = agent_manifest(plugin_id="example.faulty")
    healthy = agent_manifest(plugin_id="example.healthy")
    registry.register(
        faulty, StubPlugin(faulty, error="private failure"), actor="owner"
    )
    registry.register(healthy, StubPlugin(healthy), actor="owner")
    registry.enable(faulty.plugin_id, actor="owner")
    registry.enable(healthy.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))

    assert [run.status for run in result] == ["unavailable", "available"]


def test_third_party_agents_require_the_isolated_host_adapter():
    manifest = agent_manifest(
        publisher="third_party", isolation="isolated_process"
    )
    registry = AgentPluginRegistry()
    adapter = IsolatedAgentAdapter(manifest, StubTransport())
    registry.register(manifest, adapter, actor="owner")
    registry.enable(manifest.plugin_id, actor="owner")

    result = asyncio.run(registry.assess_enabled(context()))
    assert result[0].status == "available"
    assert result[0].finding.direction == 0

    unisolated = agent_manifest(publisher="third_party")
    with pytest.raises(ValueError, match="isolated-process"):
        registry.validate(unisolated)


def test_connectivity_manifest_permissions_are_separate_by_category():
    market = PluginManifest(
        plugin_id="vendor.market",
        name="Read-only market adapter",
        category="market_data",
        version="1.0.0",
        permissions=("market_data.read",),
    )
    validate_connector_manifest(market)

    execution = market.model_copy(update={
        "category": "simulated_execution",
        "permissions": ("execution.live",),
    })
    with pytest.raises(ValueError, match="permissions"):
        validate_connector_manifest(execution)
