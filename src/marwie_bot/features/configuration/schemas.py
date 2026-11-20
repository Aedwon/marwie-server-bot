from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

_ANALYTICS_ALLOWLIST_MODES = frozenset({"explicit", "public_non_sensitive"})


def _ensure_mapping(config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if config is None:
        return {}
    if not isinstance(config, Mapping):
        raise ValueError("Feature configuration must be a mapping.")
    return config


def _require_int(
    value: Any,
    *,
    field: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{field} must be an integer.")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be at least {minimum}.")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} must be at most {maximum}.")
    return value


def _require_bool(value: Any, *, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean.")
    return value


def _require_id_tuple(value: Any, *, field: str) -> tuple[int, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, bytearray, Mapping)) or not isinstance(value, Iterable):
        raise ValueError(f"{field} must be a sequence of positive integer IDs.")
    seen: dict[int, None] = {}
    for item in value:
        channel_id = _require_int(item, field=field, minimum=1)
        seen[channel_id] = None
    return tuple(seen.keys())


@dataclass(frozen=True, slots=True)
class ReputationThresholds:
    """Validated strictly increasing point thresholds for reputation role tiers."""

    builder: int = 50
    contributor: int = 150
    mentor: int = 500

    def __post_init__(self) -> None:
        builder = _require_int(self.builder, field="builder", minimum=1)
        contributor = _require_int(self.contributor, field="contributor", minimum=1)
        mentor = _require_int(self.mentor, field="mentor", minimum=1)
        if not (0 < builder < contributor < mentor):
            raise ValueError("Thresholds must increase from Builder to Contributor to Mentor.")

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> ReputationThresholds:
        data = _ensure_mapping(config)
        if "thresholds" in data:
            raw_thresholds = data["thresholds"]
            if raw_thresholds is None:
                source: Mapping[str, Any] = {}
            elif isinstance(raw_thresholds, Mapping):
                source = raw_thresholds
            else:
                raise ValueError("reputation.thresholds must be a mapping.")
        else:
            source = data

        defaults = cls()
        return cls(
            builder=source.get("builder", defaults.builder),
            contributor=source.get("contributor", defaults.contributor),
            mentor=source.get("mentor", defaults.mentor),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "builder": self.builder,
            "contributor": self.contributor,
            "mentor": self.mentor,
        }


@dataclass(frozen=True, slots=True)
class ReputationConfig:
    """Typed configuration for the reputation feature."""

    thresholds: ReputationThresholds = ReputationThresholds()

    def __post_init__(self) -> None:
        if not isinstance(self.thresholds, ReputationThresholds):
            raise ValueError("thresholds must be a ReputationThresholds instance.")

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> ReputationConfig:
        return cls(thresholds=ReputationThresholds.from_config(config))

    def to_dict(self) -> dict[str, Any]:
        return {"thresholds": self.thresholds.to_dict()}


@dataclass(frozen=True, slots=True)
class QuizFeatureConfig:
    """Typed configuration for scheduled quizzes."""

    interval_hours: int | None = None

    def __post_init__(self) -> None:
        if self.interval_hours is not None:
            _require_int(self.interval_hours, field="interval_hours", minimum=1, maximum=720)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> QuizFeatureConfig:
        data = _ensure_mapping(config)
        return cls(interval_hours=data.get("interval_hours"))

    def to_dict(self) -> dict[str, Any]:
        return {"interval_hours": self.interval_hours}


@dataclass(frozen=True, slots=True)
class MessageLogsConfig:
    """Typed configuration for message log channel exclusions."""

    ignored_channel_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.ignored_channel_ids, tuple):
            raise ValueError("ignored_channel_ids must be a tuple of positive integers.")
        for channel_id in self.ignored_channel_ids:
            _require_int(channel_id, field="ignored_channel_ids", minimum=1)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> MessageLogsConfig:
        data = _ensure_mapping(config)
        raw = data.get("ignored_channel_ids")
        return cls(ignored_channel_ids=_require_id_tuple(raw, field="ignored_channel_ids"))

    def to_dict(self) -> dict[str, list[int]]:
        return {"ignored_channel_ids": list(self.ignored_channel_ids)}


@dataclass(frozen=True, slots=True)
class AnonymousQuestionsConfig:
    """Typed rate-limit configuration for anonymous questions."""

    daily_limit: int = 3
    cooldown_minutes: int = 10

    def __post_init__(self) -> None:
        _require_int(self.daily_limit, field="daily_limit", minimum=1, maximum=20)
        _require_int(self.cooldown_minutes, field="cooldown_minutes", minimum=1, maximum=1440)

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> AnonymousQuestionsConfig:
        data = _ensure_mapping(config)
        defaults = cls()
        return cls(
            daily_limit=data.get("daily_limit", defaults.daily_limit),
            cooldown_minutes=data.get("cooldown_minutes", defaults.cooldown_minutes),
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "daily_limit": self.daily_limit,
            "cooldown_minutes": self.cooldown_minutes,
        }


@dataclass(frozen=True, slots=True)
class AnalyticsFeatureConfig:
    """Typed configuration for analytics reporting and passive telemetry eligibility."""

    passive_enabled: bool = False
    allowlist_mode: Literal["explicit", "public_non_sensitive"] = "explicit"
    allowed_channel_ids: tuple[int, ...] = ()
    excluded_channel_ids: tuple[int, ...] = ()
    report_cadence_hours: int = 168

    def __post_init__(self) -> None:
        _require_bool(self.passive_enabled, field="passive_enabled")
        if self.allowlist_mode not in _ANALYTICS_ALLOWLIST_MODES:
            raise ValueError("allowlist_mode must be 'explicit' or 'public_non_sensitive'.")
        if not isinstance(self.allowed_channel_ids, tuple):
            raise ValueError("allowed_channel_ids must be a tuple of positive integers.")
        for channel_id in self.allowed_channel_ids:
            _require_int(channel_id, field="allowed_channel_ids", minimum=1)
        if not isinstance(self.excluded_channel_ids, tuple):
            raise ValueError("excluded_channel_ids must be a tuple of positive integers.")
        for channel_id in self.excluded_channel_ids:
            _require_int(channel_id, field="excluded_channel_ids", minimum=1)
        _require_int(
            self.report_cadence_hours,
            field="report_cadence_hours",
            minimum=1,
            maximum=8760,
        )

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> AnalyticsFeatureConfig:
        data = _ensure_mapping(config)
        defaults = cls()
        passive_enabled = data.get("passive_enabled", defaults.passive_enabled)
        allowlist_mode = data.get("allowlist_mode", defaults.allowlist_mode)
        allowed_ids = _require_id_tuple(
            data.get("allowed_channel_ids"),
            field="allowed_channel_ids",
        )
        excluded_ids = _require_id_tuple(
            data.get("excluded_channel_ids"),
            field="excluded_channel_ids",
        )
        report_cadence_hours = data.get(
            "report_cadence_hours",
            defaults.report_cadence_hours,
        )
        return cls(
            passive_enabled=passive_enabled,
            allowlist_mode=allowlist_mode,
            allowed_channel_ids=allowed_ids,
            excluded_channel_ids=excluded_ids,
            report_cadence_hours=report_cadence_hours,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "passive_enabled": self.passive_enabled,
            "allowlist_mode": self.allowlist_mode,
            "allowed_channel_ids": list(self.allowed_channel_ids),
            "excluded_channel_ids": list(self.excluded_channel_ids),
            "report_cadence_hours": self.report_cadence_hours,
        }
