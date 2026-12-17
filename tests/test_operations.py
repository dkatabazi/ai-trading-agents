import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import app
from src.market_intelligence.api import _maintenance_loop
from src.market_intelligence.api import _scheduled_backup_loop
from src.market_intelligence.backup import (
    DirectoryBackupReplica,
    SQLiteBackupManager,
)
from src.market_intelligence.persistence import (
    SQLiteSimulationHistory,
    SimulationHistoryError,
)
from src.market_intelligence.settings import ApplicationSettings


def test_default_settings_leave_retention_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("MARKET_INTELLIGENCE_SQLITE_PATH", str(tmp_path / "history.sqlite3"))
    monkeypatch.delenv("MARKET_INTELLIGENCE_RETENTION_DAYS", raising=False)

    settings = ApplicationSettings.from_environment()

    assert settings.retention_days is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MARKET_INTELLIGENCE_SQLITE_BUSY_TIMEOUT_SECONDS", "0"),
        ("MARKET_INTELLIGENCE_MAINTENANCE_INTERVAL_SECONDS", "nan"),
        ("MARKET_INTELLIGENCE_RETENTION_DAYS", "-1"),
    ],
)
def test_invalid_operational_settings_are_rejected(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        ApplicationSettings.from_environment()


def test_backup_settings_require_separate_destination_and_positive_retention(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "development")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "data" / "history.sqlite3"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        str(tmp_path / "replica"),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("MARKET_INTELLIGENCE_BACKUP_RETENTION_COUNT", "3")

    settings = ApplicationSettings.from_environment()

    assert settings.backup_directory == (tmp_path / "backups").resolve()
    assert settings.backup_replica_directory == (tmp_path / "replica").resolve()
    assert settings.backup_interval_seconds == 30
    assert settings.backup_retention_count == 3

    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "data"),
    )
    with pytest.raises(ValueError, match="must be separate"):
        ApplicationSettings.from_environment()
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY",
        str(tmp_path / "backups" / "replica"),
    )
    with pytest.raises(ValueError, match="BACKUP_REPLICA_DIRECTORY"):
        ApplicationSettings.from_environment()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS", "0"),
        ("MARKET_INTELLIGENCE_BACKUP_RETENTION_COUNT", "0"),
    ],
)
def test_invalid_backup_settings_are_rejected(monkeypatch, tmp_path, name, value):
    monkeypatch.setenv("MARKET_INTELLIGENCE_ENVIRONMENT", "development")
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "data" / "history.sqlite3"),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_BACKUP_DIRECTORY",
        str(tmp_path / "backups"),
    )
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        ApplicationSettings.from_environment()


def test_lifespan_checks_database_and_shuts_down_cleanly(monkeypatch, tmp_path):
    previous_store = app.state.simulation_history_store
    previous_managed = app.state.history_store_managed
    previous_lifecycle = app.state.lifecycle_status
    monkeypatch.setenv("MARKET_INTELLIGENCE_SQLITE_PATH", str(tmp_path / "lifecycle.sqlite3"))
    app.state.history_store_managed = True
    try:
        with TestClient(app) as client:
            assert app.state.lifecycle_status == "ready"
            assert client.get("/health").json() == {"ok": True}
            status = client.get("/health/operations").json()
            assert status["database"]["connected"] is True
            assert status["api"]["available"] is True
            assert status["lifecycle"] == "ready"
            assert status["backup"] == {
                "enabled": False,
                "last_status": "disabled",
            }
            response = client.get("/health", headers={"X-Request-ID": "ops-test-123"})
            assert response.headers["X-Request-ID"] == "ops-test-123"
        assert app.state.lifecycle_status == "stopped"
    finally:
        app.state.simulation_history_store = previous_store
        app.state.history_store_managed = previous_managed
        app.state.lifecycle_status = previous_lifecycle


@pytest.mark.parametrize(
    ("retention_days", "should_delete"),
    [(None, False), ("1", True)],
)
def test_lifespan_retention_policy(
    monkeypatch,
    tmp_path,
    retention_days,
    should_delete,
):
    previous_store = app.state.simulation_history_store
    previous_managed = app.state.history_store_managed
    previous_lifecycle = app.state.lifecycle_status
    store = SQLiteSimulationHistory(tmp_path / "retention.sqlite3")
    now = datetime.now(timezone.utc)
    record = {
        "request_id": str(uuid4()),
        "instrument": "EUR/USD",
        "timeframe": "1m",
        "data": {"retrieval_status": "success"},
        "feature_readiness": "ready",
        "features": {},
        "agent_assessments": [],
        "decision": {"approved": False},
        "explanation": "No trade was executed.",
        "simulation_only": True,
    }
    store.save(
        record,
        requested_start=now - timedelta(days=3),
        requested_end=now,
        requested_at=now - timedelta(days=3),
    )
    monkeypatch.setenv(
        "MARKET_INTELLIGENCE_SQLITE_PATH",
        str(tmp_path / "unused-managed.sqlite3"),
    )
    monkeypatch.setenv("MARKET_INTELLIGENCE_MAINTENANCE_INTERVAL_SECONDS", "0.01")
    if retention_days is None:
        monkeypatch.delenv("MARKET_INTELLIGENCE_RETENTION_DAYS", raising=False)
    else:
        monkeypatch.setenv("MARKET_INTELLIGENCE_RETENTION_DAYS", retention_days)
    app.state.simulation_history_store = store
    app.state.history_store_managed = False
    try:
        with TestClient(app):
            time.sleep(0.08)
        assert (store.get(record["request_id"]) is None) is should_delete
    finally:
        app.state.simulation_history_store = previous_store
        app.state.history_store_managed = previous_managed
        app.state.lifecycle_status = previous_lifecycle


def test_startup_fails_when_database_readiness_check_fails(
    monkeypatch,
    tmp_path,
):
    previous_store = app.state.simulation_history_store
    previous_managed = app.state.history_store_managed
    previous_lifecycle = app.state.lifecycle_status
    monkeypatch.setenv("MARKET_INTELLIGENCE_SQLITE_PATH", str(tmp_path / "unavailable.sqlite3"))
    app.state.history_store_managed = True

    def unavailable(self):
        raise SimulationHistoryError("database is unavailable")

    monkeypatch.setattr(SQLiteSimulationHistory, "check_ready", unavailable)
    try:
        with pytest.raises(SimulationHistoryError):
            with TestClient(app):
                pass
        assert app.state.lifecycle_status == "failed"
    finally:
        app.state.simulation_history_store = previous_store
        app.state.history_store_managed = previous_managed
        app.state.lifecycle_status = previous_lifecycle


def test_invalid_configuration_prevents_startup(monkeypatch):
    previous_lifecycle = app.state.lifecycle_status
    monkeypatch.setenv("MARKET_INTELLIGENCE_RETENTION_DAYS", "0")
    try:
        with pytest.raises(ValueError, match="MARKET_INTELLIGENCE_RETENTION_DAYS"):
            with TestClient(app):
                pass
        assert app.state.lifecycle_status == "failed"
    finally:
        app.state.lifecycle_status = previous_lifecycle


def test_health_is_not_ready_before_startup():
    previous_lifecycle = app.state.lifecycle_status
    app.state.lifecycle_status = "not_started"
    try:
        client = TestClient(app)
        response = client.get("/health")
        status = client.get("/health/operations").json()
    finally:
        app.state.lifecycle_status = previous_lifecycle

    assert response.status_code == 503
    assert status["status"] == "degraded"


def test_health_endpoint_reports_database_unavailable(monkeypatch):
    store = app.state.simulation_history_store
    previous = store.check_ready

    def unavailable():
        raise SimulationHistoryError("database locked")

    monkeypatch.setattr(store, "check_ready", unavailable)
    try:
        response = TestClient(app).get("/health")
        status = TestClient(app).get("/health/operations")
    finally:
        monkeypatch.setattr(store, "check_ready", previous)

    assert response.status_code == 503
    assert status.status_code == 200
    assert status.json()["status"] == "degraded"
    assert status.json()["database"] == {
        "connected": False,
        "error": "unavailable",
    }
    assert status.json()["api"]["available"] is True


def test_operations_health_reports_backup_status(tmp_path):
    previous_manager = app.state.backup_manager
    store = SQLiteSimulationHistory(tmp_path / "live" / "history.sqlite3")
    replica_directory = tmp_path / "replica"
    replica_directory.mkdir()
    manager = SQLiteBackupManager(
        store,
        tmp_path / "backups",
        retention_count=3,
        replica=DirectoryBackupReplica(replica_directory),
    )
    manager.run_backup()
    app.state.backup_manager = manager
    try:
        response = TestClient(app).get("/health/operations")
    finally:
        app.state.backup_manager = previous_manager

    backup_status = response.json()["backup"]
    assert response.status_code == 200
    assert backup_status["enabled"] is True
    assert backup_status["last_status"] == "success"
    assert backup_status["last_backup_verified"] is True
    assert backup_status["last_success_at"]
    assert backup_status["replication"]["last_status"] == "success"
    assert backup_status["replication"]["last_success_at"]
    assert str(tmp_path) not in str(backup_status)


@pytest.mark.parametrize("request_id", ["invalid id", "x" * 129, "hello\r\nworld"])
def test_invalid_request_id_is_replaced_with_safe_generated_value(request_id):
    with TestClient(app) as lifecycle_client:
        response = lifecycle_client.get(
            "/health",
            headers={"X-Request-ID": request_id},
        )

    generated_id = response.headers["X-Request-ID"]
    assert generated_id != request_id
    assert len(generated_id) == 36
    assert all(character in "0123456789abcdef-" for character in generated_id)


def test_maintenance_loop_does_not_overlap_runs():
    class MaintenanceStore:
        active = 0
        maximum_active = 0
        calls = 0

        def delete_expired(self, *, retention_days):
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
            self.calls += 1
            time.sleep(0.025)
            self.active -= 1
            return 0

    async def run():
        store = MaintenanceStore()
        stop = asyncio.Event()
        settings = ApplicationSettings(
            sqlite_path=Path("history.sqlite3"),
            sqlite_busy_timeout_seconds=0.1,
            retention_days=30,
            maintenance_interval_seconds=0.005,
        )
        task = asyncio.create_task(_maintenance_loop(app, store, settings, stop))
        await asyncio.sleep(0.12)
        stop.set()
        await task
        return store

    store = asyncio.run(run())
    assert store.calls >= 2
    assert store.maximum_active == 1


def test_backup_scheduler_runs_once_and_stops_cleanly():
    class BackupManager:
        calls = 0

        def run_backup(self):
            self.calls += 1
            return {"last_status": "success"}

    async def run():
        manager = BackupManager()
        stop = asyncio.Event()
        task = asyncio.create_task(
            _scheduled_backup_loop(manager, 60, stop)
        )
        while manager.calls == 0:
            await asyncio.sleep(0.001)
        stop.set()
        await task
        return manager

    manager = asyncio.run(run())
    assert manager.calls == 1
