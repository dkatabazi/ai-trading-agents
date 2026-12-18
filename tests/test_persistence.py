from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4

import pytest

from src.market_intelligence.persistence import (
    DuplicateSimulationError,
    SQLiteSimulationHistory,
    SimulationHistoryError,
)


NOW = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)


def simulation_result(simulation_id=None, *, approved=True):
    return {
        "request_id": simulation_id or str(uuid4()),
        "instrument": "EUR/USD",
        "timeframe": "1m",
        "data": {
            "source": "synthetic",
            "timestamp": NOW.isoformat(),
            "retrieved_at": NOW.isoformat(),
            "retrieval_status": "success",
            "candle_count": 1,
            "candle_statuses": ["historical"],
        },
        "feature_readiness": "ready",
        "features": {"status": "READY", "rsi": {"value": "55"}},
        "agent_assessments": [
            {"agent": "trend_ai", "status": "evaluated", "vote": 1},
            {"agent": "trap_ai", "status": "evaluated", "vote": 1},
            {"agent": "risk_ai", "status": "evaluated", "vote": 1},
        ],
        "decision": {
            "approved": approved,
            "reason": "approved" if approved else "risk_ai_rejected",
            "simulation_only": True,
        },
        "explanation": "No trade was executed.",
        "simulation_only": True,
    }


def save_result(store, result, *, requested_at=NOW):
    return store.save(
        result,
        requested_start=NOW - timedelta(minutes=30),
        requested_end=NOW,
        requested_at=requested_at,
    )


def test_saved_simulation_survives_store_recreation(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    first_store = SQLiteSimulationHistory(database_path)
    original = simulation_result()

    saved = save_result(first_store, original)
    reopened_store = SQLiteSimulationHistory(database_path)

    assert reopened_store.get(original["request_id"]) == saved
    assert reopened_store.list(limit=10, offset=0)["items"] == [saved]


def test_fresh_database_is_created_at_current_schema_version(tmp_path):
    database_path = tmp_path / "fresh.sqlite3"

    store = SQLiteSimulationHistory(database_path)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'simulation_history'"
        ).fetchone() == ("simulation_history",)
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name = 'team_cycles'"
        ).fetchone() == ("team_cycles",)
    store.check_ready()


def test_legacy_unversioned_database_migrates_without_losing_history(tmp_path):
    database_path = tmp_path / "legacy.sqlite3"
    original_store = SQLiteSimulationHistory(database_path)
    saved = save_result(original_store, simulation_result())
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 0")

    upgraded_store = SQLiteSimulationHistory(database_path)

    assert upgraded_store.get(saved["request_id"]) == saved
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)


def test_migrations_are_repeatable(tmp_path):
    database_path = tmp_path / "repeatable.sqlite3"
    original_store = SQLiteSimulationHistory(database_path)
    saved = save_result(original_store, simulation_result())
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 1")

    migrated_store = SQLiteSimulationHistory(database_path)
    migrated_store.initialize()
    reopened_store = SQLiteSimulationHistory(database_path)

    assert reopened_store.get(saved["request_id"]) == saved
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)


def test_interrupted_migration_rolls_back_schema_and_version(
    tmp_path,
    monkeypatch,
):
    database_path = tmp_path / "interrupted.sqlite3"
    original_store = SQLiteSimulationHistory(database_path)
    saved = save_result(original_store, simulation_result())
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 1")

    def interrupt_migration(connection):
        connection.execute(
            "CREATE INDEX interrupted_migration_idx "
            "ON simulation_history(instrument)"
        )
        raise sqlite3.OperationalError("simulated migration interruption")

    from src.market_intelligence import persistence

    monkeypatch.setattr(
        persistence,
        "_MIGRATIONS",
        (
            persistence._MIGRATIONS[0],
            (2, interrupt_migration),
        ),
    )
    with pytest.raises(
        SimulationHistoryError,
        match="database is unavailable",
    ):
        SQLiteSimulationHistory(database_path)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND name = 'interrupted_migration_idx'"
        ).fetchone() is None
        assert connection.execute(
            "SELECT simulation_id FROM simulation_history"
        ).fetchone() == (saved["request_id"],)

    monkeypatch.undo()
    recovered_store = SQLiteSimulationHistory(database_path)
    assert recovered_store.get(saved["request_id"]) == saved
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)


def test_unknown_future_schema_version_is_rejected_without_mutation(tmp_path):
    database_path = tmp_path / "future.sqlite3"
    SQLiteSimulationHistory(database_path)
    with sqlite3.connect(database_path) as connection:
        connection.execute("PRAGMA user_version = 99")

    with pytest.raises(SimulationHistoryError, match="database is unavailable"):
        SQLiteSimulationHistory(database_path)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (99,)


def test_duplicate_simulation_id_is_rejected(tmp_path):
    store = SQLiteSimulationHistory(tmp_path / "history.sqlite3")
    result = simulation_result()
    save_result(store, result)

    with pytest.raises(DuplicateSimulationError, match="already exists"):
        save_result(store, result)


def test_simulation_history_is_newest_first_and_paginated(tmp_path):
    store = SQLiteSimulationHistory(tmp_path / "history.sqlite3")
    saved_records = [
        save_result(
            store,
            simulation_result(),
            requested_at=NOW + timedelta(seconds=index),
        )
        for index in range(3)
    ]

    first_page = store.list(limit=2, offset=0)
    second_page = store.list(limit=2, offset=2)

    assert first_page["total"] == 3
    assert first_page["limit"] == 2
    assert first_page["offset"] == 0
    assert first_page["items"] == [saved_records[2], saved_records[1]]
    assert second_page["items"] == [saved_records[0]]


def test_invalid_or_unknown_simulation_ids_return_none(tmp_path):
    store = SQLiteSimulationHistory(tmp_path / "history.sqlite3")

    assert store.get("not-a-uuid") is None
    assert store.get(str(uuid4())) is None


@pytest.mark.parametrize(
    ("limit", "offset"),
    [(0, 0), (101, 0), (1, -1), (True, 0)],
)
def test_store_rejects_invalid_pagination(limit, offset, tmp_path):
    store = SQLiteSimulationHistory(tmp_path / "history.sqlite3")

    with pytest.raises(ValueError):
        store.list(limit=limit, offset=offset)


def test_proposal_prices_are_not_stored(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    store = SQLiteSimulationHistory(database_path)
    save_result(store, simulation_result())

    connection = sqlite3.connect(database_path)
    try:
        columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(simulation_history)")
        }
        stored_values = tuple(
            value
            for row in connection.execute(
                "SELECT * FROM simulation_history"
            )
            for value in row
            if isinstance(value, str)
        )
    finally:
        connection.close()

    assert "proposal_json" not in columns
    assert all("entry" not in value and "sl" not in value and "tp" not in value for value in stored_values)


def test_corrupt_json_is_reported_as_a_sanitized_history_error(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    store = SQLiteSimulationHistory(database_path)
    saved = save_result(store, simulation_result())

    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "UPDATE simulation_history SET data_json = ? WHERE simulation_id = ?",
            ("not-json", saved["request_id"]),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(
        SimulationHistoryError,
        match="simulation history could not be retrieved",
    ):
        store.get(saved["request_id"])


def test_explicit_retention_removes_only_expired_records(tmp_path):
    store = SQLiteSimulationHistory(tmp_path / "history.sqlite3")
    now = datetime.now(timezone.utc)
    expired = save_result(
        store,
        simulation_result(),
        requested_at=now - timedelta(days=10),
    )
    current = save_result(store, simulation_result(), requested_at=now)

    removed = store.delete_expired(retention_days=5)

    assert removed == 1
    assert store.get(expired["request_id"]) is None
    assert store.get(current["request_id"]) == current


@pytest.mark.parametrize("retention_days", [None, 0, -1, True])
def test_cleanup_requires_explicit_positive_retention(tmp_path, retention_days):
    store = SQLiteSimulationHistory(tmp_path / "history.sqlite3")

    with pytest.raises(ValueError, match="retention_days"):
        store.delete_expired(retention_days=retention_days)


def test_database_locked_error_is_bounded_and_transaction_is_safe(tmp_path):
    database_path = tmp_path / "locked.sqlite3"
    store = SQLiteSimulationHistory(
        database_path,
        busy_timeout_seconds=0.02,
    )
    lock_connection = sqlite3.connect(database_path)
    lock_connection.execute("BEGIN EXCLUSIVE")
    started = datetime.now(timezone.utc)
    try:
        with pytest.raises(SimulationHistoryError, match="database is unavailable"):
            store.check_ready()
    finally:
        lock_connection.rollback()
        lock_connection.close()
    assert (datetime.now(timezone.utc) - started).total_seconds() < 2

    store.check_ready()
    assert store.list(limit=10, offset=0)["total"] == 0


def test_backup_is_an_integrity_checked_snapshot_and_can_be_reopened(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    backup_path = tmp_path / "backups" / "history.sqlite3"
    store = SQLiteSimulationHistory(database_path)
    saved = save_result(store, simulation_result())
    backup_path.parent.mkdir()
    backup_path.write_text("previous backup")

    created_path = store.backup_to(backup_path, overwrite=True)

    assert created_path == backup_path
    with sqlite3.connect(backup_path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    reopened = SQLiteSimulationHistory(backup_path)
    assert reopened.get(saved["request_id"]) == saved
    assert not list(backup_path.parent.glob("*.backup"))


def test_backup_rejects_source_database_as_destination(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    store = SQLiteSimulationHistory(database_path)

    with pytest.raises(ValueError, match="destination"):
        store.backup_to(database_path)


def test_backup_refuses_to_overwrite_an_existing_file_by_default(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    backup_path = tmp_path / "history-backup.sqlite3"
    store = SQLiteSimulationHistory(database_path)
    backup_path.write_text("existing backup")

    with pytest.raises(
        SimulationHistoryError,
        match="simulation history backup could not be completed",
    ):
        store.backup_to(backup_path)

    assert backup_path.read_text() == "existing backup"


def test_backup_refuses_sqlite_live_destination_sidecars(tmp_path):
    database_path = tmp_path / "history.sqlite3"
    backup_path = tmp_path / "active-database.sqlite3"
    store = SQLiteSimulationHistory(database_path)
    backup_path.write_text("active database")
    Path(f"{backup_path}-wal").touch()

    with pytest.raises(ValueError, match="WAL sidecars"):
        store.backup_to(backup_path, overwrite=True)

    assert backup_path.read_text() == "active database"


def test_failed_backup_preserves_previous_snapshot(tmp_path, monkeypatch):
    database_path = tmp_path / "history.sqlite3"
    backup_path = tmp_path / "history-backup.sqlite3"
    store = SQLiteSimulationHistory(database_path)
    backup_path.write_text("previous valid snapshot")

    def fail_connect():
        raise sqlite3.DatabaseError("database unavailable")

    monkeypatch.setattr(store, "_connect", fail_connect)
    with pytest.raises(
        SimulationHistoryError,
        match="simulation history backup could not be completed",
    ):
        store.backup_to(backup_path)

    assert backup_path.read_text() == "previous valid snapshot"
    assert not [
        path for path in tmp_path.iterdir()
        if path.name.endswith(".backup")
    ]


def test_restore_validates_and_migrates_backup_before_replacing_database(
    tmp_path,
):
    source_path = tmp_path / "source.sqlite3"
    backup_path = tmp_path / "source-backup.sqlite3"
    target_path = tmp_path / "target.sqlite3"
    source_store = SQLiteSimulationHistory(source_path)
    historical_record = save_result(source_store, simulation_result())
    source_store.backup_to(backup_path)
    with sqlite3.connect(backup_path) as connection:
        connection.execute("PRAGMA user_version = 0")

    target_store = SQLiteSimulationHistory(target_path)
    replaced_record = save_result(target_store, simulation_result())
    with pytest.raises(
        SimulationHistoryError,
        match="simulation history restore could not be completed",
    ):
        target_store.restore_from(backup_path)
    assert target_store.get(replaced_record["request_id"]) == replaced_record

    target_store.restore_from(backup_path, overwrite=True)

    assert target_store.get(historical_record["request_id"]) == historical_record
    assert target_store.get(replaced_record["request_id"]) is None
    with sqlite3.connect(target_path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (3,)


@pytest.mark.parametrize(
    "backup_kind",
    ["not-sqlite", "wrong-schema", "future-version"],
)
def test_invalid_backup_does_not_change_existing_database(tmp_path, backup_kind):
    target_path = tmp_path / "target.sqlite3"
    invalid_backup = tmp_path / f"invalid-{backup_kind}.sqlite3"
    target_store = SQLiteSimulationHistory(target_path)
    preserved_record = save_result(target_store, simulation_result())
    if backup_kind == "not-sqlite":
        invalid_backup.write_bytes(b"not a sqlite database")
    elif backup_kind == "wrong-schema":
        with sqlite3.connect(invalid_backup):
            pass
    else:
        SQLiteSimulationHistory(invalid_backup)
        with sqlite3.connect(invalid_backup) as connection:
            connection.execute("PRAGMA user_version = 99")

    with pytest.raises(
        SimulationHistoryError,
        match="simulation history restore could not be completed",
    ):
        target_store.restore_from(invalid_backup, overwrite=True)

    assert target_store.get(preserved_record["request_id"]) == preserved_record


def test_restore_refuses_database_with_wal_sidecars(tmp_path):
    source = SQLiteSimulationHistory(tmp_path / "source.sqlite3")
    backup_path = source.backup_to(tmp_path / "source-backup.sqlite3")
    target_path = tmp_path / "target.sqlite3"
    target_store = SQLiteSimulationHistory(target_path)
    Path(f"{target_path}-wal").touch()

    with pytest.raises(ValueError, match="closed and checkpointed"):
        target_store.restore_from(backup_path, overwrite=True)
