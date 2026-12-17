"""Environment-backed application settings."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from urllib.parse import urlsplit


_ALLOWED_API_ROLES = {"reader", "analyst", "operator"}


@dataclass(frozen=True)
class ApplicationSettings:
    sqlite_path: Path
    sqlite_busy_timeout_seconds: float
    retention_days: int | None
    maintenance_interval_seconds: float
    backup_directory: Path | None = None
    backup_replica_directory: Path | None = None
    backup_interval_seconds: float | None = None
    backup_retention_count: int = 7
    authentication_enabled: bool = False
    api_keys: dict[str, str] | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    requests_per_minute: int = 120
    max_request_bytes: int = 1_048_576
    cors_origins: tuple[str, ...] = (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    )
    environment: str = "development"

    @classmethod
    def from_environment(cls) -> "ApplicationSettings":
        environment = os.environ.get(
            "MARKET_INTELLIGENCE_ENVIRONMENT",
            "",
        ).strip().lower()
        if environment not in {"development", "test", "production"}:
            raise ValueError(
                "MARKET_INTELLIGENCE_ENVIRONMENT must be explicitly set to development, test, or production"
            )

        if (
            environment == "production"
            and "MARKET_INTELLIGENCE_SQLITE_PATH" not in os.environ
        ):
            raise ValueError(
                "MARKET_INTELLIGENCE_SQLITE_PATH must be explicitly configured in production"
            )
        sqlite_path = Path(
            os.environ.get(
                "MARKET_INTELLIGENCE_SQLITE_PATH",
                str(Path(".local") / "simulation_history.sqlite3"),
            )
        )
        if str(sqlite_path) == ":memory:":
            raise ValueError("MARKET_INTELLIGENCE_SQLITE_PATH must be a file path")
        if environment == "production" and not sqlite_path.is_absolute():
            raise ValueError(
                "MARKET_INTELLIGENCE_SQLITE_PATH must be absolute in production"
            )
        backup_directory = _backup_directory()
        backup_replica_directory = _backup_replica_directory()
        backup_interval_seconds = None
        backup_retention_count = _positive_int(
            "MARKET_INTELLIGENCE_BACKUP_RETENTION_COUNT",
            default=7,
        )
        if backup_directory is not None:
            if environment == "production" and not backup_directory.is_absolute():
                raise ValueError(
                    "MARKET_INTELLIGENCE_BACKUP_DIRECTORY must be absolute in production"
                )
            backup_directory = backup_directory.resolve()
            database_directory = sqlite_path.resolve().parent
            if (
                backup_directory == database_directory
                or backup_directory.is_relative_to(database_directory)
                or database_directory.is_relative_to(backup_directory)
            ):
                raise ValueError(
                    "MARKET_INTELLIGENCE_BACKUP_DIRECTORY must be separate from the SQLite database directory"
                )
            if backup_replica_directory is not None:
                if (
                    environment == "production"
                    and not backup_replica_directory.is_absolute()
                ):
                    raise ValueError(
                        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY must be absolute in production"
                    )
                backup_replica_directory = backup_replica_directory.resolve()
                if (
                    _directories_overlap(
                        backup_replica_directory,
                        database_directory,
                    )
                    or _directories_overlap(
                        backup_replica_directory,
                        backup_directory,
                    )
                ):
                    raise ValueError(
                        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY must be separate from the database and local backup directories"
                    )
            backup_interval_seconds = _positive_float(
                "MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS",
                default=86_400.0,
            )
        elif "MARKET_INTELLIGENCE_BACKUP_INTERVAL_SECONDS" in os.environ:
            raise ValueError(
                "MARKET_INTELLIGENCE_BACKUP_DIRECTORY is required when scheduled backups are configured"
            )
        elif backup_replica_directory is not None:
            raise ValueError(
                "MARKET_INTELLIGENCE_BACKUP_DIRECTORY is required when replica storage is configured"
            )
        if environment == "production" and backup_directory is None:
            raise ValueError(
                "MARKET_INTELLIGENCE_BACKUP_DIRECTORY must be configured in production"
            )
        if environment == "production" and backup_replica_directory is None:
            raise ValueError(
                "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY must be configured in production"
            )

        busy_timeout = _positive_float(
            "MARKET_INTELLIGENCE_SQLITE_BUSY_TIMEOUT_SECONDS",
            default=5.0,
        )
        maintenance_interval = _positive_float(
            "MARKET_INTELLIGENCE_MAINTENANCE_INTERVAL_SECONDS",
            default=3600.0,
        )
        retention_days = _optional_positive_int(
            "MARKET_INTELLIGENCE_RETENTION_DAYS"
        )
        authentication_enabled = _boolean(
            "MARKET_INTELLIGENCE_AUTH_ENABLED",
            default=False,
        )
        api_keys = _api_keys()
        if environment == "production" and not authentication_enabled:
            raise ValueError(
                "MARKET_INTELLIGENCE_AUTH_ENABLED must be true in production"
            )
        if authentication_enabled and not api_keys:
            raise ValueError(
                "MARKET_INTELLIGENCE_API_KEYS must contain credentials when authentication is enabled"
            )
        requests_per_minute = _positive_int(
            "MARKET_INTELLIGENCE_RATE_LIMIT_PER_MINUTE",
            default=120,
        )
        max_request_bytes = _positive_int(
            "MARKET_INTELLIGENCE_MAX_REQUEST_BYTES",
            default=1_048_576,
        )
        if (
            environment == "production"
            and "MARKET_INTELLIGENCE_CORS_ORIGINS" not in os.environ
        ):
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS must be explicitly configured in production"
            )
        cors_origins = _cors_origins()
        if environment == "production" and any(
            not origin.startswith("https://") for origin in cors_origins
        ):
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS must use HTTPS in production"
            )
        return cls(
            sqlite_path=sqlite_path,
            sqlite_busy_timeout_seconds=busy_timeout,
            retention_days=retention_days,
            maintenance_interval_seconds=maintenance_interval,
            backup_directory=backup_directory,
            backup_replica_directory=backup_replica_directory,
            backup_interval_seconds=backup_interval_seconds,
            backup_retention_count=backup_retention_count,
            authentication_enabled=authentication_enabled,
            api_keys=api_keys,
            requests_per_minute=requests_per_minute,
            max_request_bytes=max_request_bytes,
            cors_origins=cors_origins,
            environment=environment,
        )


def _positive_float(name: str, *, default: float) -> float:
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    try:
        value = float(raw_value)
    except ValueError:
        raise ValueError(f"{name} must be a positive number") from None
    if value <= 0 or value == float("inf") or value != value:
        raise ValueError(f"{name} must be a positive finite number")
    return value


def _optional_positive_int(name: str) -> int | None:
    raw_value = os.environ.get(name)
    if raw_value is None or not raw_value.strip():
        return None
    try:
        value = int(raw_value)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _positive_int(name: str, *, default: int) -> int:
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    try:
        value = int(raw_value)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _backup_directory() -> Path | None:
    raw_value = os.environ.get("MARKET_INTELLIGENCE_BACKUP_DIRECTORY")
    if raw_value is None:
        return None
    if not raw_value.strip():
        raise ValueError(
            "MARKET_INTELLIGENCE_BACKUP_DIRECTORY must name a directory"
        )
    return Path(raw_value)


def _backup_replica_directory() -> Path | None:
    raw_value = os.environ.get(
        "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY"
    )
    if raw_value is None:
        return None
    if not raw_value.strip():
        raise ValueError(
            "MARKET_INTELLIGENCE_BACKUP_REPLICA_DIRECTORY must name a directory"
        )
    return Path(raw_value)


def _directories_overlap(first: Path, second: Path) -> bool:
    return (
        first == second
        or first.is_relative_to(second)
        or second.is_relative_to(first)
    )


def _boolean(name: str, *, default: bool) -> bool:
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    normalized = raw_value.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ValueError(f"{name} must be true or false")


def _api_keys() -> dict[str, str]:
    raw_value = os.environ.get("MARKET_INTELLIGENCE_API_KEYS")
    file_value = os.environ.get("MARKET_INTELLIGENCE_API_KEYS_FILE")
    if raw_value is not None and file_value is not None:
        raise ValueError(
            "configure only one of MARKET_INTELLIGENCE_API_KEYS and MARKET_INTELLIGENCE_API_KEYS_FILE"
        )
    if file_value is not None:
        if not file_value.strip():
            raise ValueError(
                "MARKET_INTELLIGENCE_API_KEYS_FILE must name a readable JSON file"
            )
        try:
            raw_value = Path(file_value).read_text(encoding="utf-8")
        except OSError:
            raise ValueError(
                "MARKET_INTELLIGENCE_API_KEYS_FILE could not be read"
            ) from None
    if raw_value is None:
        return {}
    try:
        configured = json.loads(raw_value)
    except json.JSONDecodeError:
        raise ValueError(
            "MARKET_INTELLIGENCE_API_KEYS must be a JSON object"
        ) from None
    if not isinstance(configured, dict):
        raise ValueError("MARKET_INTELLIGENCE_API_KEYS must be a JSON object")

    validated = {}
    for token, role in configured.items():
        if (
            not isinstance(token, str)
            or not 32 <= len(token) <= 256
            or not token.isascii()
            or any(character.isspace() for character in token)
        ):
            raise ValueError(
                "MARKET_INTELLIGENCE_API_KEYS credentials must be 32-256 ASCII characters without whitespace"
            )
        if not isinstance(role, str) or role not in _ALLOWED_API_ROLES:
            raise ValueError(
                "MARKET_INTELLIGENCE_API_KEYS contains an unsupported role"
            )
        validated[token] = role
    return validated


def _cors_origins() -> tuple[str, ...]:
    raw_value = os.environ.get("MARKET_INTELLIGENCE_CORS_ORIGINS")
    if raw_value is None:
        return (
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        )
    try:
        configured = json.loads(raw_value)
    except json.JSONDecodeError:
        raise ValueError(
            "MARKET_INTELLIGENCE_CORS_ORIGINS must be a JSON array"
        ) from None
    if not isinstance(configured, list):
        raise ValueError("MARKET_INTELLIGENCE_CORS_ORIGINS must be a JSON array")

    origins = []
    for origin in configured:
        if not isinstance(origin, str) or origin == "null":
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS must contain explicit HTTP(S) origins"
            )
        try:
            parsed = urlsplit(origin)
        except ValueError:
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS contains an invalid origin"
            ) from None
        try:
            hostname = parsed.hostname
            parsed.port
        except ValueError:
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS contains an invalid origin"
            ) from None
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or not hostname
            or any(character.isspace() for character in hostname)
            or parsed.netloc.endswith(":")
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
            or parsed.username
            or parsed.password
            or "*" in origin
        ):
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS must contain explicit HTTP(S) origins"
            )
        canonical_origin = f"{parsed.scheme}://{parsed.netloc}"
        if canonical_origin != origin:
            raise ValueError(
                "MARKET_INTELLIGENCE_CORS_ORIGINS must not contain paths or trailing slashes"
            )
        origins.append(canonical_origin)
    return tuple(dict.fromkeys(origins))
