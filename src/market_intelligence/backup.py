"""Scheduled, verified SQLite backups and persistent backup health status."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
from threading import RLock
from typing import Any, Protocol

from src.market_intelligence.persistence import (
    SQLiteSimulationHistory,
    SimulationHistoryError,
)


_BACKUP_PREFIX = "simulation-history-"
_BACKUP_SUFFIX = ".sqlite3"
_STATUS_FILENAME = "backup-status.json"


class BackupReplica(Protocol):
    """Provider-neutral interface for publishing and reading back backup files."""

    def upload(self, source: Path, object_name: str) -> None:
        """Publish a local backup under an opaque provider-side object name."""

    def download(self, object_name: str, destination: Path) -> None:
        """Read a published backup into a local verification destination."""


class DirectoryBackupReplica:
    """Replicate through a separately mounted filesystem or storage gateway."""

    def __init__(self, directory: str | Path) -> None:
        self._directory = Path(directory)

    def upload(self, source: Path, object_name: str) -> None:
        target = self._target(object_name)
        if not self._directory.is_dir():
            raise FileNotFoundError("replica directory is not available")
        if target.exists():
            raise FileExistsError("replica object already exists")

        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".replica-",
            suffix=".tmp",
            dir=self._directory,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as target_file:
                with source.open("rb") as source_file:
                    shutil.copyfileobj(source_file, target_file)
                target_file.flush()
                os.fsync(target_file.fileno())
            os.replace(temporary_path, target)
        finally:
            temporary_path.unlink(missing_ok=True)

    def download(self, object_name: str, destination: Path) -> None:
        source = self._target(object_name)
        with source.open("rb") as source_file, destination.open("wb") as target_file:
            shutil.copyfileobj(source_file, target_file)
            target_file.flush()
            os.fsync(target_file.fileno())

    def _target(self, object_name: str) -> Path:
        if (
            not object_name
            or Path(object_name).name != object_name
            or object_name in {".", ".."}
        ):
            raise ValueError("replica object name must be a plain filename")
        return self._directory / object_name


class SQLiteBackupManager:
    """Create, verify, retain, and report snapshots in a mounted directory."""

    def __init__(
        self,
        store: SQLiteSimulationHistory,
        backup_directory: str | Path,
        *,
        retention_count: int,
        replica: BackupReplica | None = None,
    ) -> None:
        if type(retention_count) is not int or retention_count <= 0:
            raise ValueError("retention_count must be a positive integer")
        self._store = store
        self._backup_directory = Path(backup_directory)
        self._retention_count = retention_count
        self._replica = replica
        self._status_path = self._backup_directory / _STATUS_FILENAME
        self._lock = RLock()
        self._status: dict[str, Any] = {
            "last_attempt_at": None,
            "last_success_at": None,
            "last_status": "never",
            "last_backup": None,
            "last_backup_verified": False,
            "last_failure": None,
            "retention_error": None,
            "replication": {
                "last_attempt_at": None,
                "last_success_at": None,
                "last_status": "never" if replica is not None else "disabled",
                "last_backup": None,
                "last_failure": None,
            },
        }
        self._load_status()

    def status(self) -> dict[str, Any]:
        """Return a copy of the status without exposing absolute paths."""
        with self._lock:
            replication = {
                **self._status["replication"],
                "enabled": self._replica is not None,
            }
            return {
                "enabled": True,
                "retention_count": self._retention_count,
                **self._status,
                "replication": replication,
            }

    def run_backup(self) -> dict[str, Any]:
        """Create and verify one snapshot, then prune older snapshots safely."""
        with self._lock:
            attempted_at = _utc_now()
            self._status.update(
                last_attempt_at=attempted_at,
                last_status="running",
                last_failure=None,
                retention_error=None,
            )
            try:
                self._write_status()
            except OSError:
                self._fail("status_unavailable", "OSError")
                return self.status()

            backup_path: Path | None = None
            stage = "backup"
            try:
                self._backup_directory.mkdir(parents=True, exist_ok=True)
                self._remove_interrupted_artifacts()
                backup_path = self._backup_directory / (
                    f"{_BACKUP_PREFIX}{_filename_timestamp(attempted_at)}"
                    f"{_BACKUP_SUFFIX}"
                )
                self._store.backup_to(backup_path)

                stage = "restore_verification"
                self._verify_restore(backup_path)

                succeeded_at = _utc_now()
                self._status.update(
                    last_success_at=succeeded_at,
                    last_status="success",
                    last_backup=backup_path.name,
                    last_backup_verified=True,
                    last_failure=None,
                )
                self._write_status()
            except Exception as error:
                if backup_path is not None:
                    try:
                        backup_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                self._fail(f"{stage}_failed", type(error).__name__)
                return self.status()

            if self._replica is not None and not self._replicate_backup(backup_path):
                return self.status()

            try:
                self._prune_old_backups(backup_path)
            except OSError:
                self._status["retention_error"] = "retention_failed"
            try:
                self._write_status()
            except OSError:
                self._status["retention_error"] = "status_unavailable"
            return self.status()

    def _replicate_backup(self, backup_path: Path) -> bool:
        replication = self._status["replication"]
        attempted_at = _utc_now()
        replication.update(
            last_attempt_at=attempted_at,
            last_status="running",
            last_backup=backup_path.name,
            last_failure=None,
        )
        try:
            self._write_status()
            self._replica.upload(backup_path, backup_path.name)
            with tempfile.TemporaryDirectory(
                prefix=".replica-verification-",
            ) as directory:
                verification_path = Path(directory) / backup_path.name
                self._replica.download(backup_path.name, verification_path)
                if _file_sha256(backup_path) != _file_sha256(verification_path):
                    raise SimulationHistoryError(
                        "replicated backup does not match verified source"
                    )
                with closing(sqlite3.connect(verification_path)) as connection:
                    integrity = connection.execute(
                        "PRAGMA integrity_check"
                    ).fetchall()
                if integrity != [("ok",)]:
                    raise SimulationHistoryError(
                        "replicated backup failed integrity verification"
                    )
        except Exception as error:
            replication.update(
                last_status="failed",
                last_failure={
                    "code": "replication_failed",
                    "error_type": type(error).__name__,
                },
            )
            try:
                self._write_status()
            except OSError:
                replication["last_failure"] = {
                    "code": "status_unavailable",
                    "error_type": type(error).__name__,
                }
            return False

        replication.update(
            last_success_at=_utc_now(),
            last_status="success",
            last_failure=None,
        )
        try:
            self._write_status()
        except OSError:
            replication.update(
                last_status="failed",
                last_failure={
                    "code": "status_unavailable",
                    "error_type": "OSError",
                },
            )
            return False
        return True

    def _verify_restore(self, backup_path: Path) -> None:
        with tempfile.TemporaryDirectory(
            prefix=".restore-verification-",
            dir=self._backup_directory,
        ) as directory:
            verification_path = Path(directory) / "verified.sqlite3"
            verification_store = SQLiteSimulationHistory(
                verification_path,
                busy_timeout_seconds=self._store.busy_timeout_seconds,
                initialize=False,
            )
            verification_store.restore_from(backup_path)
            verification_store.check_ready()
            with closing(
                sqlite3.connect(
                    verification_path,
                    timeout=self._store.busy_timeout_seconds,
                )
            ) as connection:
                integrity = connection.execute("PRAGMA integrity_check").fetchall()
            if integrity != [("ok",)]:
                raise SimulationHistoryError(
                    "disposable SQLite restore failed integrity verification"
                )

    def _prune_old_backups(self, newest_verified: Path) -> None:
        candidates = sorted(
            (
                path
                for path in self._backup_directory.glob(
                    f"{_BACKUP_PREFIX}*{_BACKUP_SUFFIX}"
                )
                if path.is_file()
            ),
            key=lambda path: path.name,
            reverse=True,
        )
        retained = {newest_verified}
        for candidate in candidates:
            if candidate == newest_verified or len(retained) >= self._retention_count:
                continue
            retained.add(candidate)
        for candidate in candidates:
            if candidate not in retained:
                candidate.unlink()

    def _remove_interrupted_artifacts(self) -> None:
        for partial in self._backup_directory.glob(
            f".{_BACKUP_PREFIX}*{_BACKUP_SUFFIX}.*.backup"
        ):
            if partial.is_file() and not partial.is_symlink():
                partial.unlink()
        for directory in self._backup_directory.glob(".restore-verification-*"):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)
        for temporary_status in self._backup_directory.glob(
            ".backup-status-*.tmp"
        ):
            if temporary_status.is_file() and not temporary_status.is_symlink():
                temporary_status.unlink()

    def _load_status(self) -> None:
        try:
            loaded = json.loads(self._status_path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("backup status must be a JSON object")
            for key in self._status:
                if key == "replication":
                    if isinstance(loaded.get(key), dict):
                        self._status[key].update(loaded[key])
                elif key in loaded:
                    self._status[key] = loaded[key]
        except FileNotFoundError:
            return
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            self._status.update(
                last_status="failed",
                last_failure={
                    "code": "status_unavailable",
                    "error_type": "InvalidStatus",
                },
            )
            return

        if self._status["last_status"] == "running":
            self._status.update(
                last_status="interrupted",
                last_failure={
                    "code": "backup_interrupted",
                    "error_type": None,
                },
            )
            try:
                self._write_status()
            except OSError:
                pass
        elif self._status["replication"]["last_status"] == "running":
            self._status["replication"].update(
                last_status="interrupted",
                last_failure={
                    "code": "replication_interrupted",
                    "error_type": None,
                },
            )
            try:
                self._write_status()
            except OSError:
                pass

    def _fail(self, code: str, error_type: str) -> None:
        self._status.update(
            last_status="failed",
            last_failure={"code": code, "error_type": error_type},
        )
        try:
            self._write_status()
        except OSError:
            self._status["last_failure"] = {
                "code": "status_unavailable",
                "error_type": error_type,
            }

    def _write_status(self) -> None:
        self._backup_directory.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".backup-status-",
            suffix=".tmp",
            dir=self._backup_directory,
        )
        temporary_path = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as status_file:
                json.dump(self._status, status_file, separators=(",", ":"))
                status_file.flush()
                os.fsync(status_file.fileno())
            os.replace(temporary_path, self._status_path)
        finally:
            temporary_path.unlink(missing_ok=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _filename_timestamp(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).strftime("%Y%m%dT%H%M%S.%fZ")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
