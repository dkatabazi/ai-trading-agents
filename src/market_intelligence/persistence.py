"""SQLite persistence for simulation-analysis history."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
from threading import Lock
from typing import Any, Mapping
from uuid import UUID


_HISTORY_COLUMNS = (
    "simulation_id",
    "requested_at",
    "instrument",
    "timeframe",
    "requested_start",
    "requested_end",
    "data_source",
    "retrieval_status",
    "feature_readiness",
    "data_json",
    "features_json",
    "agent_assessments_json",
    "decision_json",
    "explanation",
    "simulation_only",
)


class SimulationHistoryError(RuntimeError):
    """Raised when simulation history cannot be stored or retrieved."""


class DuplicateSimulationError(SimulationHistoryError):
    """Raised when a simulation ID already exists."""


def _migrate_to_version_1(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS simulation_history (
            simulation_id TEXT PRIMARY KEY NOT NULL,
            requested_at TEXT NOT NULL,
            instrument TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            requested_start TEXT NOT NULL,
            requested_end TEXT NOT NULL,
            data_source TEXT,
            retrieval_status TEXT NOT NULL,
            feature_readiness TEXT NOT NULL,
            data_json TEXT NOT NULL,
            features_json TEXT NOT NULL,
            agent_assessments_json TEXT NOT NULL,
            decision_json TEXT NOT NULL,
            explanation TEXT NOT NULL,
            simulation_only INTEGER NOT NULL CHECK (simulation_only = 1)
        )
        """
    )


def _migrate_to_version_2(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_simulation_history_requested_at
        ON simulation_history (requested_at DESC, simulation_id DESC)
        """
    )


_MIGRATIONS = (
    (1, _migrate_to_version_1),
    (2, _migrate_to_version_2),
)
_MIGRATION_VERSIONS = tuple(version for version, _ in _MIGRATIONS)
if not _MIGRATIONS or _MIGRATION_VERSIONS != tuple(
    range(1, len(_MIGRATIONS) + 1)
):
    raise RuntimeError("SQLite migrations must be contiguous and ordered")
_SCHEMA_VERSION = _MIGRATION_VERSIONS[-1]


def _validate_history_table(connection: sqlite3.Connection) -> None:
    columns = tuple(
        row[1]
        for row in connection.execute(
            "PRAGMA table_info(simulation_history)"
        ).fetchall()
    )
    if columns != _HISTORY_COLUMNS:
        raise sqlite3.DatabaseError("simulation history schema is invalid")


def _validate_history_index(connection: sqlite3.Connection) -> None:
    columns = tuple(
        row[2]
        for row in connection.execute(
            "PRAGMA index_info(idx_simulation_history_requested_at)"
        ).fetchall()
    )
    if columns != ("requested_at", "simulation_id"):
        raise sqlite3.DatabaseError("simulation history index is invalid")


def _validate_current_schema(connection: sqlite3.Connection) -> None:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version != _SCHEMA_VERSION:
        raise sqlite3.DatabaseError("SQLite schema version is not current")
    _validate_history_table(connection)
    _validate_history_index(connection)


def _validate_database_snapshot(
    connection: sqlite3.Connection,
    *,
    allow_legacy_version: bool,
) -> int:
    integrity = connection.execute("PRAGMA integrity_check").fetchall()
    if integrity != [("ok",)]:
        raise sqlite3.DatabaseError("SQLite integrity check failed")

    version = connection.execute("PRAGMA user_version").fetchone()[0]
    minimum_version = 0 if allow_legacy_version else 1
    if version < minimum_version or version > _SCHEMA_VERSION:
        raise sqlite3.DatabaseError("unsupported SQLite schema version")
    _validate_history_table(connection)
    if version >= 2:
        _validate_history_index(connection)
    return version


class SQLiteSimulationHistory:
    """Persist simulation outcomes without storing hypothetical proposal prices."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        busy_timeout_seconds: float = 5.0,
        initialize: bool = True,
    ) -> None:
        self._database_path = Path(database_path)
        if str(database_path) == ":memory:":
            raise ValueError("database_path must refer to a persistent SQLite file")
        self.set_busy_timeout(busy_timeout_seconds)
        self._initialized = False
        self._initialization_lock = Lock()
        if initialize:
            self.initialize()

    def initialize(self) -> None:
        """Create the database directory/schema once, safely across threads."""
        if self._initialized:
            return
        with self._initialization_lock:
            if self._initialized:
                return
            try:
                self._database_path.parent.mkdir(parents=True, exist_ok=True)
                self._initialize()
            except sqlite3.Error as error:
                raise SimulationHistoryError(
                    "simulation history database is unavailable"
                ) from error
            except OSError as error:
                raise SimulationHistoryError(
                    "simulation history database is unavailable"
                ) from error
            self._initialized = True

    @property
    def database_path(self) -> Path:
        """Return the configured SQLite database file path."""
        return self._database_path

    @property
    def busy_timeout_seconds(self) -> float:
        """Return the bounded SQLite lock wait configured for this store."""
        return self._busy_timeout_seconds

    def set_busy_timeout(self, seconds: float) -> None:
        """Set the bounded wait used for SQLite busy/locked contention."""
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds)
            or seconds <= 0
        ):
            raise ValueError("busy_timeout_seconds must be positive")
        self._busy_timeout_seconds = float(seconds)

    def check_ready(self) -> None:
        """Verify connectivity and that the history schema is queryable."""
        try:
            self.initialize()
            with closing(self._connect()) as connection:
                _validate_current_schema(connection)
                connection.execute(
                    "SELECT 1 FROM simulation_history LIMIT 1"
                ).fetchone()
        except sqlite3.Error as error:
            raise SimulationHistoryError(
                "simulation history database is unavailable"
            ) from error

    def delete_expired(self, *, retention_days: int) -> int:
        """Delete records older than an explicitly supplied retention period."""
        if type(retention_days) is not int or retention_days <= 0:
            raise ValueError("retention_days must be a positive integer")
        self.initialize()
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        try:
            with closing(self._connect()) as connection:
                with connection:
                    cursor = connection.execute(
                        "DELETE FROM simulation_history WHERE requested_at < ?",
                        (_iso_utc(cutoff),),
                    )
                return cursor.rowcount
        except sqlite3.Error as error:
            raise SimulationHistoryError(
                "simulation history cleanup could not be completed"
            ) from error

    def backup_to(
        self,
        destination: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Create a validated snapshot; overwrite requires explicit permission."""
        backup_path = Path(destination)
        if type(overwrite) is not bool:
            raise ValueError("overwrite must be a boolean")
        if backup_path.resolve() == self._database_path.resolve():
            raise ValueError("backup destination must differ from the database path")
        if (
            Path(f"{backup_path}-wal").exists()
            or Path(f"{backup_path}-shm").exists()
        ):
            raise ValueError(
                "backup destination must not have SQLite WAL sidecars"
            )
        self.initialize()

        temporary_path: Path | None = None
        try:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{backup_path.name}.",
                suffix=".backup",
                dir=backup_path.parent,
            )
            os.close(descriptor)
            temporary_path = Path(temporary_name)
            with closing(self._connect()) as source:
                with closing(
                    sqlite3.connect(
                        temporary_path,
                        timeout=self._busy_timeout_seconds,
                    )
                ) as target:
                    source.backup(target)
                    _validate_database_snapshot(
                        target,
                        allow_legacy_version=False,
                    )
            _publish_file(
                temporary_path,
                backup_path,
                overwrite=overwrite,
            )
            return backup_path
        except (sqlite3.Error, OSError) as error:
            raise SimulationHistoryError(
                "simulation history backup could not be completed"
            ) from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def restore_from(
        self,
        source: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Validate and migrate a snapshot before atomically restoring it."""
        backup_path = Path(source)
        if type(overwrite) is not bool:
            raise ValueError("overwrite must be a boolean")
        if backup_path.resolve() == self._database_path.resolve():
            raise ValueError("restore source must differ from the database path")

        temporary_path: Path | None = None
        try:
            if not backup_path.is_file():
                raise sqlite3.DatabaseError("SQLite backup file is unavailable")
            with closing(
                sqlite3.connect(
                    backup_path,
                    timeout=self._busy_timeout_seconds,
                )
            ) as source_connection:
                _validate_database_snapshot(
                    source_connection,
                    allow_legacy_version=True,
                )

            self._database_path.parent.mkdir(parents=True, exist_ok=True)
            if (
                Path(f"{self._database_path}-wal").exists()
                or Path(f"{self._database_path}-shm").exists()
            ):
                raise ValueError(
                    "restore requires the database to be closed and checkpointed"
                )
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{self._database_path.name}.",
                suffix=".restore",
                dir=self._database_path.parent,
            )
            os.close(descriptor)
            temporary_path = Path(temporary_name)
            with closing(
                sqlite3.connect(
                    backup_path,
                    timeout=self._busy_timeout_seconds,
                )
            ) as source_connection:
                with closing(
                    sqlite3.connect(
                        temporary_path,
                        timeout=self._busy_timeout_seconds,
                    )
                ) as target_connection:
                    source_connection.backup(target_connection)

            staged_store = SQLiteSimulationHistory(
                temporary_path,
                busy_timeout_seconds=self._busy_timeout_seconds,
                initialize=False,
            )
            staged_store.initialize()
            staged_store.check_ready()
            _publish_file(
                temporary_path,
                self._database_path,
                overwrite=overwrite,
            )
            self._initialized = True
            return self._database_path
        except ValueError:
            raise
        except (sqlite3.Error, OSError, SimulationHistoryError) as error:
            raise SimulationHistoryError(
                "simulation history restore could not be completed"
            ) from error
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def save(
        self,
        result: Mapping[str, Any],
        *,
        requested_start: datetime,
        requested_end: datetime,
        requested_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Persist a simulation result and return its history representation."""
        record = self._prepare_record(
            result,
            requested_start=requested_start,
            requested_end=requested_end,
            requested_at=requested_at or datetime.now(timezone.utc),
        )
        self.initialize()
        try:
            with closing(self._connect()) as connection:
                with connection:
                    connection.execute(
                        """
                        INSERT INTO simulation_history (
                            simulation_id, requested_at, instrument, timeframe,
                            requested_start, requested_end, data_source,
                            retrieval_status, feature_readiness, data_json,
                            features_json, agent_assessments_json, decision_json,
                            explanation, simulation_only
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                        """,
                        (
                            record["request_id"],
                            record["requested_at"],
                            record["instrument"],
                            record["timeframe"],
                            record["requested_range"]["start"],
                            record["requested_range"]["end"],
                            record["data"].get("source"),
                            record["data"]["retrieval_status"],
                            record["feature_readiness"],
                            _json_dump(record["data"]),
                            _json_dump(record["features"]),
                            _json_dump(record["agent_assessments"]),
                            _json_dump(record["decision"]),
                            record["explanation"],
                        ),
                    )
        except sqlite3.IntegrityError as error:
            if "UNIQUE constraint failed" in str(error):
                raise DuplicateSimulationError(
                    "simulation ID already exists"
                ) from error
            raise SimulationHistoryError(
                "simulation history could not be stored"
            ) from error
        except sqlite3.Error as error:
            raise SimulationHistoryError(
                "simulation history could not be stored"
            ) from error
        return record

    def get(self, simulation_id: str) -> dict[str, Any] | None:
        """Return one stored result, or None when the ID is invalid or absent."""
        try:
            canonical_id = str(UUID(simulation_id))
        except (TypeError, ValueError, AttributeError):
            return None

        self.initialize()
        try:
            with closing(self._connect()) as connection:
                row = connection.execute(
                    """
                    SELECT * FROM simulation_history
                    WHERE simulation_id = ?
                    """,
                    (canonical_id,),
                ).fetchone()
                return _row_to_record(row) if row is not None else None
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise SimulationHistoryError(
                "simulation history could not be retrieved"
            ) from error

    def list(self, *, limit: int, offset: int) -> dict[str, Any]:
        """Return a newest-first page of stored simulation outcomes."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must not be negative")

        self.initialize()
        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    """
                    SELECT * FROM simulation_history
                    ORDER BY requested_at DESC, simulation_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                ).fetchall()
                total = connection.execute(
                    "SELECT COUNT(*) FROM simulation_history"
                ).fetchone()[0]
                items = [_row_to_record(row) for row in rows]
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise SimulationHistoryError(
                "simulation history could not be retrieved"
            ) from error

        return {
            "items": items,
            "limit": limit,
            "offset": offset,
            "total": total,
        }

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN EXCLUSIVE")
                version = connection.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if version < 0 or version > _SCHEMA_VERSION:
                    raise sqlite3.DatabaseError(
                        "unsupported SQLite schema version"
                    )
                for migration_version, migrate in _MIGRATIONS:
                    if migration_version <= version:
                        continue
                    migrate(connection)
                    connection.execute(
                        f"PRAGMA user_version = {migration_version}"
                    )
                _validate_current_schema(connection)
                connection.commit()
            except Exception:
                connection.rollback()
                raise


    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._database_path,
            timeout=self._busy_timeout_seconds,
        )
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _prepare_record(
        result: Mapping[str, Any],
        *,
        requested_start: datetime,
        requested_end: datetime,
        requested_at: datetime,
    ) -> dict[str, Any]:
        required_fields = (
            "request_id",
            "instrument",
            "timeframe",
            "data",
            "feature_readiness",
            "features",
            "agent_assessments",
            "decision",
            "explanation",
            "simulation_only",
        )
        if not isinstance(result, Mapping) or any(
            field not in result for field in required_fields
        ):
            raise ValueError("simulation result is incomplete")
        if result["simulation_only"] is not True:
            raise ValueError("only simulation-only results may be persisted")
        if not isinstance(result["data"], Mapping):
            raise ValueError("simulation data metadata must be an object")

        try:
            simulation_id = str(UUID(result["request_id"]))
        except (TypeError, ValueError, AttributeError):
            raise ValueError("request_id must be a UUID") from None

        return {
            "request_id": simulation_id,
            "requested_at": _iso_utc(requested_at),
            "instrument": _required_text(result["instrument"], "instrument"),
            "timeframe": _required_text(result["timeframe"], "timeframe"),
            "requested_range": {
                "start": _iso_utc(requested_start),
                "end": _iso_utc(requested_end),
            },
            "data": dict(result["data"]),
            "feature_readiness": _required_text(
                result["feature_readiness"],
                "feature_readiness",
            ),
            "features": result["features"],
            "agent_assessments": result["agent_assessments"],
            "decision": result["decision"],
            "explanation": _required_text(result["explanation"], "explanation"),
            "simulation_only": True,
        }


def _publish_file(
    temporary_path: Path,
    destination: Path,
    *,
    overwrite: bool,
) -> None:
    if overwrite:
        os.replace(temporary_path, destination)
    else:
        os.link(temporary_path, destination)
        temporary_path.unlink()


def _iso_utc(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    offset = value.utcoffset()
    if offset is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat()


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _json_dump(value: Any) -> str:
    try:
        return json.dumps(value, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise SimulationHistoryError(
            "simulation result cannot be serialized"
        ) from error


def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "request_id": row["simulation_id"],
        "requested_at": row["requested_at"],
        "instrument": row["instrument"],
        "timeframe": row["timeframe"],
        "requested_range": {
            "start": row["requested_start"],
            "end": row["requested_end"],
        },
        "data": json.loads(row["data_json"]),
        "feature_readiness": row["feature_readiness"],
        "features": json.loads(row["features_json"]),
        "agent_assessments": json.loads(row["agent_assessments_json"]),
        "decision": json.loads(row["decision_json"]),
        "explanation": row["explanation"],
        "simulation_only": bool(row["simulation_only"]),
    }
