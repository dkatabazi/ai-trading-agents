import json
import sqlite3
from pathlib import Path

import pytest

from src.market_intelligence.backup import (
    DirectoryBackupReplica,
    SQLiteBackupManager,
)
from src.market_intelligence.persistence import (
    SQLiteSimulationHistory,
    SimulationHistoryError,
)


def make_manager(tmp_path, *, retention_count=7):
    database_path = tmp_path / "live" / "history.sqlite3"
    backup_directory = tmp_path / "independent-backups"
    store = SQLiteSimulationHistory(database_path)
    return (
        SQLiteBackupManager(
            store,
            backup_directory,
            retention_count=retention_count,
        ),
        store,
        backup_directory,
    )


def test_scheduled_backup_is_verified_and_persistently_reported(tmp_path):
    manager, store, backup_directory = make_manager(tmp_path)

    status = manager.run_backup()

    backup_path = backup_directory / status["last_backup"]
    assert status["last_status"] == "success"
    assert status["last_backup_verified"] is True
    assert status["last_attempt_at"]
    assert status["last_success_at"]
    assert status["last_failure"] is None
    assert backup_path.is_file()
    with sqlite3.connect(backup_path) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert store.check_ready() is None
    persisted = json.loads((backup_directory / "backup-status.json").read_text())
    assert persisted["last_status"] == "success"
    assert persisted["last_backup"] == backup_path.name


def test_restore_verification_uses_disposable_copy_not_live_database(
    tmp_path,
    monkeypatch,
):
    manager, store, backup_directory = make_manager(tmp_path)
    live_path = store.database_path
    original_restore = SQLiteSimulationHistory.restore_from
    destinations = []

    def record_restore(self, source, *, overwrite=False):
        destinations.append(self.database_path)
        assert self.database_path != live_path
        return original_restore(self, source, overwrite=overwrite)

    monkeypatch.setattr(SQLiteSimulationHistory, "restore_from", record_restore)

    status = manager.run_backup()

    assert status["last_status"] == "success"
    assert destinations
    assert all(path.parent.parent == backup_directory for path in destinations)
    assert live_path.is_file()


def test_retention_keeps_newest_verified_backup_and_removes_older_files(tmp_path):
    manager, _, backup_directory = make_manager(tmp_path, retention_count=2)

    first = manager.run_backup()
    second = manager.run_backup()
    third = manager.run_backup()

    backups = sorted(backup_directory.glob("simulation-history-*.sqlite3"))
    assert len(backups) == 2
    assert backup_directory / third["last_backup"] in backups
    assert backup_directory / second["last_backup"] in backups
    assert not (backup_directory / first["last_backup"]).exists()


def test_failed_backup_preserves_existing_known_good_snapshot(
    tmp_path,
    monkeypatch,
):
    manager, store, backup_directory = make_manager(tmp_path)
    known_good = manager.run_backup()["last_backup"]

    def fail_backup(destination, *, overwrite=False):
        raise SimulationHistoryError("disk is full")

    monkeypatch.setattr(store, "backup_to", fail_backup)

    status = manager.run_backup()

    assert status["last_status"] == "failed"
    assert status["last_failure"] == {
        "code": "backup_failed",
        "error_type": "SimulationHistoryError",
    }
    assert (backup_directory / known_good).is_file()
    assert "disk is full" not in json.dumps(status)


def test_restore_verification_failure_does_not_replace_live_database(
    tmp_path,
    monkeypatch,
):
    manager, store, backup_directory = make_manager(tmp_path)
    live_path = store.database_path
    before = live_path.read_bytes()

    def reject_restore(self, source, *, overwrite=False):
        raise SimulationHistoryError("verification rejected")

    monkeypatch.setattr(SQLiteSimulationHistory, "restore_from", reject_restore)

    status = manager.run_backup()

    assert status["last_status"] == "failed"
    assert status["last_failure"]["code"] == "restore_verification_failed"
    assert live_path.read_bytes() == before
    assert not list(backup_directory.glob("simulation-history-*.sqlite3"))


def test_unverified_backup_is_never_sent_to_replica(tmp_path, monkeypatch):
    _, store, backup_directory = make_manager(tmp_path)

    class Replica:
        uploads = 0

        def upload(self, source, object_name):
            self.uploads += 1

        def download(self, object_name, destination):
            raise AssertionError("an unverified snapshot must not be downloaded")

    replica = Replica()

    def reject_restore(self, source, *, overwrite=False):
        raise SimulationHistoryError("verification rejected")

    monkeypatch.setattr(SQLiteSimulationHistory, "restore_from", reject_restore)
    manager = SQLiteBackupManager(
        store,
        backup_directory,
        retention_count=7,
        replica=replica,
    )

    status = manager.run_backup()

    assert status["last_status"] == "failed"
    assert replica.uploads == 0
    assert status["replication"]["last_status"] == "never"


def test_interrupted_backup_artifacts_are_removed_before_next_backup(tmp_path):
    manager, _, backup_directory = make_manager(tmp_path)
    backup_directory.mkdir()
    partial = backup_directory / (
        ".simulation-history-incomplete.sqlite3.random.backup"
    )
    partial.write_bytes(b"partial")
    verification_dir = backup_directory / ".restore-verification-interrupted"
    verification_dir.mkdir()
    (verification_dir / "partial.sqlite3").write_bytes(b"partial")

    status = manager.run_backup()

    assert status["last_status"] == "success"
    assert not partial.exists()
    assert not verification_dir.exists()


def test_retention_failure_never_deletes_the_new_verified_backup(
    tmp_path,
    monkeypatch,
):
    manager, _, backup_directory = make_manager(tmp_path, retention_count=1)
    old_backup = backup_directory / "simulation-history-older.sqlite3"
    backup_directory.mkdir()
    old_backup.write_bytes(b"older")
    original_unlink = Path.unlink

    def fail_old_unlink(path, *args, **kwargs):
        if path == old_backup:
            raise OSError("permission denied")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_old_unlink)

    status = manager.run_backup()

    assert status["last_status"] == "success"
    assert status["retention_error"] == "retention_failed"
    assert old_backup.exists()
    assert (backup_directory / status["last_backup"]).is_file()


def test_interrupted_status_is_reported_after_process_restart(tmp_path):
    manager, _, backup_directory = make_manager(tmp_path)
    backup_directory.mkdir()
    (backup_directory / "backup-status.json").write_text(
        json.dumps(
            {
                "last_attempt_at": "2026-01-01T00:00:00+00:00",
                "last_success_at": None,
                "last_status": "running",
                "last_backup": None,
                "last_failure": None,
                "retention_error": None,
            }
        )
    )

    restarted, _, _ = make_manager(tmp_path)

    assert restarted.status()["last_status"] == "interrupted"
    assert restarted.status()["last_failure"]["code"] == "backup_interrupted"


def test_backup_manager_rejects_invalid_retention_count(tmp_path):
    store = SQLiteSimulationHistory(tmp_path / "live.sqlite3")

    with pytest.raises(ValueError, match="retention_count"):
        SQLiteBackupManager(store, tmp_path / "backups", retention_count=0)


def test_verified_backup_is_replicated_and_read_back_before_success(tmp_path):
    _, store, backup_directory = make_manager(tmp_path)
    replica_directory = tmp_path / "remote-mount"
    replica_directory.mkdir()
    manager = SQLiteBackupManager(
        store,
        backup_directory,
        retention_count=7,
        replica=DirectoryBackupReplica(replica_directory),
    )

    status = manager.run_backup()

    replicated = replica_directory / status["last_backup"]
    replication = status["replication"]
    assert status["last_status"] == "success"
    assert replicated.is_file()
    assert replication["enabled"] is True
    assert replication["last_status"] == "success"
    assert replication["last_attempt_at"]
    assert replication["last_success_at"]
    assert replication["last_backup"] == status["last_backup"]
    with sqlite3.connect(replicated) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_missing_replica_directory_fails_without_creating_it_or_pruning_backups(
    tmp_path,
):
    manager, store, backup_directory = make_manager(tmp_path, retention_count=1)
    known_good = manager.run_backup()["last_backup"]
    replica_directory = tmp_path / "missing-replica-mount"
    manager = SQLiteBackupManager(
        store,
        backup_directory,
        retention_count=1,
        replica=DirectoryBackupReplica(replica_directory),
    )

    status = manager.run_backup()

    assert not replica_directory.exists()
    assert status["last_status"] == "success"
    assert status["replication"]["last_status"] == "failed"
    assert status["replication"]["last_failure"]["code"] == "replication_failed"
    assert (backup_directory / known_good).is_file()
    assert (backup_directory / status["last_backup"]).is_file()


def test_failed_replication_preserves_local_known_good_backups_and_hides_errors(
    tmp_path,
):
    manager, store, backup_directory = make_manager(tmp_path, retention_count=1)
    known_good = manager.run_backup()["last_backup"]

    class FailedReplica:
        def upload(self, source, object_name):
            raise OSError("storage credential is secret")

        def download(self, object_name, destination):
            raise AssertionError("download must not follow failed upload")

    manager = SQLiteBackupManager(
        store,
        backup_directory,
        retention_count=1,
        replica=FailedReplica(),
    )

    status = manager.run_backup()
    replication = status["replication"]

    assert status["last_status"] == "success"
    assert replication["last_status"] == "failed"
    assert replication["last_failure"] == {
        "code": "replication_failed",
        "error_type": "OSError",
    }
    assert (backup_directory / known_good).is_file()
    assert (backup_directory / status["last_backup"]).is_file()
    assert "storage credential is secret" not in json.dumps(status)
    assert str(tmp_path) not in json.dumps(status)


def test_corrupt_replica_is_not_reported_as_success_or_pruned(tmp_path):
    manager, store, backup_directory = make_manager(tmp_path, retention_count=1)
    known_good = manager.run_backup()["last_backup"]

    class CorruptReplica:
        def __init__(self):
            self.objects = {}

        def upload(self, source, object_name):
            self.objects[object_name] = b"not a sqlite database"

        def download(self, object_name, destination):
            destination.write_bytes(self.objects[object_name])

    manager = SQLiteBackupManager(
        store,
        backup_directory,
        retention_count=1,
        replica=CorruptReplica(),
    )

    status = manager.run_backup()

    assert status["replication"]["last_status"] == "failed"
    assert status["replication"]["last_failure"]["code"] == "replication_failed"
    assert (backup_directory / known_good).is_file()
    assert (backup_directory / status["last_backup"]).is_file()


def test_interrupted_replication_is_reported_after_process_restart(tmp_path):
    _, store, backup_directory = make_manager(tmp_path)
    backup_directory.mkdir()
    (backup_directory / "backup-status.json").write_text(
        json.dumps(
            {
                "last_status": "success",
                "replication": {
                    "last_attempt_at": "2026-01-01T00:00:00+00:00",
                    "last_success_at": None,
                    "last_status": "running",
                    "last_backup": "simulation-history-incomplete.sqlite3",
                    "last_failure": None,
                },
            }
        )
    )

    restarted = SQLiteBackupManager(
        store,
        backup_directory,
        retention_count=7,
        replica=DirectoryBackupReplica(tmp_path / "replica"),
    )

    assert restarted.status()["replication"]["last_status"] == "interrupted"
    assert (
        restarted.status()["replication"]["last_failure"]["code"]
        == "replication_interrupted"
    )


def test_replica_rejects_paths_as_object_names(tmp_path):
    replica = DirectoryBackupReplica(tmp_path / "replica")

    with pytest.raises(ValueError, match="plain filename"):
        replica.download("../outside.sqlite3", tmp_path / "copy.sqlite3")
