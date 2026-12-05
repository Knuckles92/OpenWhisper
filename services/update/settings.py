"""Typed settings view and resolvers for application updates."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.settings.core import SettingsKey, load_current_settings

resolve_update_check_enabled = SettingsKey.UPDATE_CHECK_ENABLED.read
resolve_update_notify_enabled = SettingsKey.UPDATE_NOTIFY_ENABLED.read
resolve_update_restart_prompt_enabled = SettingsKey.UPDATE_RESTART_PROMPT_ENABLED.read
resolve_update_beta_track_enabled = SettingsKey.UPDATE_BETA_TRACK_ENABLED.read


@dataclass(frozen=True)
class UpdateSettings:
    """Validated snapshot of application update preferences."""

    check_enabled: bool
    notify_enabled: bool
    restart_prompt_enabled: bool
    beta_track_enabled: bool

    @classmethod
    def from_settings(
        cls, settings: Optional[Mapping[str, Any]] = None
    ) -> UpdateSettings:
        resolved = load_current_settings(settings)
        return cls(
            check_enabled=resolve_update_check_enabled(resolved),
            notify_enabled=resolve_update_notify_enabled(resolved),
            restart_prompt_enabled=resolve_update_restart_prompt_enabled(resolved),
            beta_track_enabled=resolve_update_beta_track_enabled(resolved),
        )


__all__ = [
    "UpdateSettings",
    "resolve_update_beta_track_enabled",
    "resolve_update_check_enabled",
    "resolve_update_notify_enabled",
    "resolve_update_restart_prompt_enabled",
]
