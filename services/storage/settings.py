"""Typed settings view and resolvers for recording retention and storage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.settings.core import (
    RecordingRetentionMode,
    SettingsKey,
    load_current_settings,
)


def resolve_max_saved_recordings(
    settings: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Return a positive retention count, or None when no count limit applies."""
    resolved = load_current_settings(settings)
    mode = SettingsKey.RECORDING_RETENTION_MODE.read(resolved)
    if mode in (RecordingRetentionMode.KEEP_ALL, RecordingRetentionMode.SIZE_LIMIT):
        return None
    return SettingsKey.MAX_SAVED_RECORDINGS.read(resolved)


def resolve_max_saved_recordings_bytes(
    settings: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Return the saved-recordings size cap in bytes, or None when no size limit applies."""
    resolved = load_current_settings(settings)
    if SettingsKey.RECORDING_RETENTION_MODE.read(resolved) != RecordingRetentionMode.SIZE_LIMIT:
        return None
    return SettingsKey.MAX_SAVED_RECORDINGS_MB.read(resolved) * 1024 * 1024


@dataclass(frozen=True)
class StorageSettings:
    """Validated snapshot of recording retention and storage settings."""

    retention_mode: str
    max_saved_recordings: Optional[int]
    max_saved_recordings_bytes: Optional[int]

    @classmethod
    def from_settings(
        cls, settings: Optional[Mapping[str, Any]] = None
    ) -> StorageSettings:
        resolved = load_current_settings(settings)
        return cls(
            retention_mode=SettingsKey.RECORDING_RETENTION_MODE.read(resolved),
            max_saved_recordings=resolve_max_saved_recordings(resolved),
            max_saved_recordings_bytes=resolve_max_saved_recordings_bytes(resolved),
        )


__all__ = [
    "StorageSettings",
    "resolve_max_saved_recordings",
    "resolve_max_saved_recordings_bytes",
]
