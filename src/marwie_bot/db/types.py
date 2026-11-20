from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, String
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.types import TypeDecorator, TypeEngine

SQLITE_UTC_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
SQLITE_UTC_SECOND_FORMAT = "%Y-%m-%d %H:%M:%S"


def utc_now() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    """Normalize naive or offset-aware datetimes to timezone-aware UTC."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def format_rfc3339_utc(value: datetime) -> str:
    """Format a datetime as canonical RFC 3339 UTC with microseconds and Z suffix."""
    return ensure_utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_utc_result(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return ensure_utc(value)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.strip())
        return ensure_utc(parsed)
    raise TypeError(f"Unsupported timestamp value from database: {type(value)!r}")


class UTCDateTime(TypeDecorator[datetime]):
    """Store UTC timestamps as fixed 6-digit strings on SQLite and TIMESTAMPTZ on PostgreSQL."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(32))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | str | None:
        if value is None:
            return None
        normalized = ensure_utc(value)
        if dialect.name == "sqlite":
            return normalized.strftime(SQLITE_UTC_FORMAT)
        return normalized

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        del dialect
        return _parse_utc_result(value)


class UTCSecondDateTime(TypeDecorator[datetime]):
    """Store second-precision UTC timestamps for shared tables compared to SQLite CURRENT_TIMESTAMP."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        if dialect.name == "sqlite":
            return dialect.type_descriptor(String(32))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | str | None:
        if value is None:
            return None
        normalized = ensure_utc(value).replace(microsecond=0)
        if dialect.name == "sqlite":
            return normalized.strftime(SQLITE_UTC_SECOND_FORMAT)
        return normalized

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        del dialect
        return _parse_utc_result(value)
