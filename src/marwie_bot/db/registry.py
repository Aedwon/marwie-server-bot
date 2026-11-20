from __future__ import annotations

from marwie_bot.db import models as _core_models
from marwie_bot.features.analytics import telemetry_models as _analytics_telemetry_models
from marwie_bot.features.control_plane import models as _control_plane_models

_REGISTERED_MODEL_MODULES = (
    _core_models,
    _analytics_telemetry_models,
    _control_plane_models,
)


def load_all_models() -> None:
    """Ensure every ORM model module is imported and registered on Base.metadata."""
    _ = _REGISTERED_MODEL_MODULES
