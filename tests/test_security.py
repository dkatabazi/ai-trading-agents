import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app import app, market_intelligence_orchestrator
from src.market_intelligence.agent_adapter import FeatureAgentAdapter
from src.market_intelligence.feature_decision import FeatureDecisionCoordinator
from src.market_intelligence.providers import Timeframe
from src.market_intelligence.settings import ApplicationSettings


@pytest.fixture
def security_client(monkeypatch, tmp_path):
    previous_store = app.state.simulation_history_store
    previous_managed = app.state.history_store_managed
    monkeypatch.setattr(
        app.state,
        "market_intelligence_orchestrator",
        market_intelligence_orchestrator,
        raising=False,
    )
    monkeypatch.setattr(
        app.state,
        "feature_agent_adapter",
        FeatureAgentAdapter(minimum_adverse_wick_ratio=Decimal("0.5")),
        raising=False,
    )
    monkeypatch.setattr(
        app.state,
        "feature_decision_coordinator",
        FeatureDecisionCoordinator(),
        raising=False,
    )
    credentials = {
        "r" * 40: "reader",
        "a" * 40: "analyst",
        "o" * 40: "operator",
    }
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "security.sqlite3"),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_AUTH_ENABLED", "true")
    monkeypatch.setenv("MARKET_INTELLIGENCE_API_KEYS", json.dumps(credentials))
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_CORS_ORIGINS",
        json.dumps(["http://localhost:5173"]),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_RATE_LIMIT_PER_MINUTE", "120")
    app.state.history_store_managed = True
    try:
        with TestClient(app) as client:
            yield client, credentials
    finally:
        app.state.simulation_history_store = previous_store
        app.state.history_store_managed = previous_managed


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_write_endpoints_require_valid_credentials(security_client):
    client, credentials = security_client
    body = {"proposal": {}}

    missing = client.post("/run", json=body)
    invalid = client.post("/run", json=body, headers=bearer("x" * 40))

    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert invalid.status_code == 401
    assert "detail" in missing.json()
    assert credentials["a" * 40] == "analyst"


def test_simulation_analysis_requires_analyst_permission(security_client):
    client, credentials = security_client
    reader_token = next(token for token, role in credentials.items() if role == "reader")
    analyst_token = next(token for token, role in credentials.items() if role == "analyst")
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=30)
    completed = tuple(
        candle
        for candle in app.state.market_data_provider.get_historical_candles(
            symbol="EUR/USD",
            timeframe=Timeframe.MINUTE_1,
            start=start,
            end=now,
            limit=20,
        )
        if candle.timestamp + timedelta(minutes=1) <= now
    )
    entry = completed[-1].close
    tick = Decimal("0.0001")
    body = {
        "symbol": "EUR/USD",
        "timeframe": "1m",
        "start": start.isoformat(),
        "end": now.isoformat(),
        "limit": 20,
        "proposal": {
            "decision": {
                "side": "BUY",
                "entry": str(entry),
                "sl": str(entry - tick),
                "tp": str(entry + tick * Decimal("1.5")),
            }
        },
    }

    assert client.post("/market/simulations/analyze", json=body).status_code == 401
    assert client.post(
        "/market/simulations/analyze",
        json=body,
        headers=bearer(reader_token),
    ).status_code == 403
    response = client.post(
        "/market/simulations/analyze",
        json=body,
        headers=bearer(analyst_token),
    )

    assert response.status_code == 200
    assert response.json()["simulation_only"] is True


def test_roles_allow_read_and_deny_unauthorized_writes(security_client):
    client, credentials = security_client
    reader_token = next(token for token, role in credentials.items() if role == "reader")
    analyst_token = next(token for token, role in credentials.items() if role == "analyst")
    params = {
        "symbol": "EUR/USD",
        "timeframe": "1m",
        "start": (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat(),
        "end": datetime.now(timezone.utc).isoformat(),
        "limit": 20,
    }

    assert client.get(
        "/market/features",
        params=params,
        headers=bearer(reader_token),
    ).status_code == 200
    assert client.post(
        "/run",
        json={"proposal": {}},
        headers=bearer(reader_token),
    ).status_code == 403
    assert client.post(
        "/run",
        json={"proposal": {}},
        headers=bearer(analyst_token),
    ).status_code == 200


def test_operational_health_requires_operator_role(security_client):
    client, credentials = security_client
    reader_token = next(token for token, role in credentials.items() if role == "reader")
    operator_token = next(token for token, role in credentials.items() if role == "operator")

    assert client.get("/health").status_code == 200
    assert client.get("/health/operations").status_code == 401
    assert client.get(
        "/health/operations",
        headers=bearer(reader_token),
    ).status_code == 403
    assert client.get(
        "/health/operations",
        headers=bearer(operator_token),
    ).status_code == 200


def test_rate_limit_returns_429_and_correlation_id(security_client):
    client, _ = security_client
    client.app.state.settings = replace(
        client.app.state.settings,
        requests_per_minute=2,
    )
    client.app.state.rate_limit_buckets.clear()

    assert client.get("/health").status_code == 200
    assert client.get("/health").status_code == 200
    limited = client.get("/health", headers={"X-Request-ID": "rate-limit-test"})

    assert limited.status_code == 429
    assert limited.headers["retry-after"]
    assert limited.headers["x-request-id"] == "rate-limit-test"
    assert limited.json() == {"detail": "rate limit exceeded"}


def test_request_size_limit_rejects_large_payload(security_client):
    client, credentials = security_client
    token = next(token for token, role in credentials.items() if role == "analyst")
    client.app.state.settings = replace(
        client.app.state.settings,
        max_request_bytes=128,
    )

    response = client.post(
        "/run",
        headers=bearer(token),
        json={"proposal": {"description": "x" * 256}},
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "request body is too large"}


def test_request_size_limit_rejects_chunked_payload_without_content_length(
    security_client,
):
    client, credentials = security_client
    token = next(token for token, role in credentials.items() if role == "analyst")
    client.app.state.settings = replace(
        client.app.state.settings,
        max_request_bytes=128,
    )
    chunks = iter(
        [
            b'{"proposal":{"description":"',
            b"x" * 256,
            b'"}}',
        ]
    )

    response = client.post(
        "/run",
        headers={
            **bearer(token),
            "Content-Type": "application/json",
        },
        content=chunks,
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "request body is too large"}


def test_cors_preflight_only_allows_configured_origin(security_client):
    client, _ = security_client
    headers = {
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    }
    allowed = client.options("/run", headers=headers)
    denied = client.options(
        "/run",
        headers={**headers, "Origin": "https://attacker.example"},
    )

    assert allowed.status_code == 204
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "authorization" in allowed.headers["access-control-allow-headers"].lower()
    assert denied.status_code == 403
    assert "access-control-allow-origin" not in denied.headers


def test_api_responses_include_security_headers(security_client):
    client, _ = security_client

    response = client.get("/health")

    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MARKET_INTELLIGENCE_AUTH_ENABLED", "maybe"),
        ("MARKET_INTELLIGENCE_API_KEYS", '{"short":"operator"}'),
        ("MARKET_INTELLIGENCE_API_KEYS", '{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":"admin"}'),
        ("MARKET_INTELLIGENCE_CORS_ORIGINS", '["*"]'),
        ("MARKET_INTELLIGENCE_CORS_ORIGINS", '["https://example.com/path"]'),
        ("MARKET_INTELLIGENCE_CORS_ORIGINS", '["https://example.com:invalid"]'),
        ("MARKET_INTELLIGENCE_RATE_LIMIT_PER_MINUTE", "0"),
        ("MARKET_INTELLIGENCE_MAX_REQUEST_BYTES", "-1"),
    ],
)
def test_unsafe_security_settings_are_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        ApplicationSettings.from_environment()


def test_authentication_cannot_be_enabled_without_credentials(monkeypatch):
    monkeypatch.setenv("MARKET_INTELLIGENCE_AUTH_ENABLED", "true")
    monkeypatch.delenv("MARKET_INTELLIGENCE_API_KEYS", raising=False)

    with pytest.raises(ValueError, match="API_KEYS"):
        ApplicationSettings.from_environment()


def test_configured_api_key_is_not_in_settings_representation(monkeypatch):
    token = "s" * 40
    monkeypatch.setenv("MARKET_INTELLIGENCE_API_KEYS", json.dumps({token: "reader"}))

    settings = ApplicationSettings.from_environment()

    assert token not in repr(settings)


def test_environment_must_be_explicit(monkeypatch):
    monkeypatch.delenv("MARKET_INTELLIGENCE_ENVIRONMENT", raising=False)

    with pytest.raises(ValueError, match="MARKET_INTELLIGENCE_ENVIRONMENT"):
        ApplicationSettings.from_environment()


def test_production_fails_closed_when_authentication_is_disabled(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "data" / "production.sqlite3"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.delenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        raising=False,
    )
    with pytest.raises(
        ValueError,
        match="BACKUP_REPLICA_DIRECTORY must be configured",
    ):
        ApplicationSettings.from_environment()
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        str(tmp_path / "replica"),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_AUTH_ENABLED", "false")
    monkeypatch.setenv("MARKET_INTELLIGENCE_CORS_ORIGINS", "[]")
    monkeypatch.delenv("MARKET_INTELLIGENCE_API_KEYS", raising=False)
    monkeypatch.delenv("MARKET_INTELLIGENCE_API_KEYS_FILE", raising=False)

    with pytest.raises(ValueError, match="AUTH_ENABLED must be true"):
        ApplicationSettings.from_environment()


def test_production_requires_explicit_database_and_cors_configuration(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "production")
    monkeypatch.setenv("MARKET_INTELLIGENCE_AUTH_ENABLED", "true")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_API_KEYS",
        json.dumps({"p" * 40: "operator"}),
    )

    monkeypatch.delenv("MARKET_INTELLIGENCE_SQLITE_PATH", raising=False)
    with pytest.raises(ValueError, match="SQLITE_PATH must be explicitly"):
        ApplicationSettings.from_environment()

    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "data" / "production.sqlite3"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        str(tmp_path / "replica"),
    )
    monkeypatch.delenv("MARKET_INTELLIGENCE_CORS_ORIGINS", raising=False)
    with pytest.raises(ValueError, match="CORS_ORIGINS must be explicitly"):
        ApplicationSettings.from_environment()


def test_production_rejects_http_cors_origins(monkeypatch, tmp_path):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "data" / "production.sqlite3"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        str(tmp_path / "replica"),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_AUTH_ENABLED", "true")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_API_KEYS",
        json.dumps({"p" * 40: "operator"}),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_CORS_ORIGINS",
        '["http://dashboard.example.com"]',
    )

    with pytest.raises(ValueError, match="must use HTTPS"):
        ApplicationSettings.from_environment()


def test_production_rejects_relative_database_path(monkeypatch):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "production")
    monkeypatch.setenv("MARKET_INTELLIGENCE_SQLITE_PATH", "data/history.sqlite3")

    with pytest.raises(ValueError, match="must be absolute"):
        ApplicationSettings.from_environment()


def test_api_keys_can_be_loaded_from_a_secret_file(monkeypatch, tmp_path):
    token = "f" * 40
    key_file = tmp_path / "api-keys.json"
    key_file.write_text(json.dumps({token: "analyst"}), encoding="utf-8")
    monkeypatch.delenv("MARKET_INTELLIGENCE_API_KEYS", raising=False)
    monkeypatch.setenv("MARKET_INTELLIGENCE_API_KEYS_FILE", str(key_file))

    settings = ApplicationSettings.from_environment()

    assert settings.api_keys == {token: "analyst"}
    assert token not in repr(settings)


def test_production_accepts_api_keys_from_a_secret_file(monkeypatch, tmp_path):
    token = "z" * 40
    key_file = tmp_path / "api-keys.json"
    key_file.write_text(json.dumps({token: "operator"}), encoding="utf-8")
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "data" / "production.sqlite3"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        str(tmp_path / "replica"),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_AUTH_ENABLED", "true")
    monkeypatch.delenv("MARKET_INTELLIGENCE_API_KEYS", raising=False)
    monkeypatch.setenv("MARKET_INTELLIGENCE_API_KEYS_FILE", str(key_file))
    monkeypatch.setenv("MARKET_INTELLIGENCE_CORS_ORIGINS", "[]")

    settings = ApplicationSettings.from_environment()

    assert settings.environment == "production"
    assert settings.api_keys == {token: "operator"}


def test_api_key_sources_cannot_be_configured_together(monkeypatch, tmp_path):
    key_file = tmp_path / "api-keys.json"
    key_file.write_text(json.dumps({"f" * 40: "reader"}), encoding="utf-8")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_API_KEYS",
        json.dumps({"s" * 40: "reader"}),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_API_KEYS_FILE", str(key_file))

    with pytest.raises(ValueError, match="configure only one"):
        ApplicationSettings.from_environment()
