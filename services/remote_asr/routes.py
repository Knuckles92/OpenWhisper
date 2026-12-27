"""Which computer does each job: this one, or the paired host.

Settings → Remote engine shows one row per job. The jobs are saved in
unrelated settings (an engine, a provider, an agent), so this module is where
they read as one question and where moving a job either way is written.

Moving a job to the host remembers what this computer used for it, so moving
it back restores that instead of leaving the feature off.
"""
from __future__ import annotations

from typing import Any, Final, Mapping

from config import config
from services.settings import SettingsKey, settings_manager
from services.settings.core import REMOTE_ENGINE_ID, SettingsManager
from services.settings.types import Setting

REMOTE_HOST_PROVIDER: Final = "remote_host"

DICTATION: Final = "dictation"
MEETINGS: Final = "meetings"
TEXT_CLEANUP: Final = "text_cleanup"
FAST_JUDGMENTS: Final = "fast_judgments"
WALKTHROUGH_WRITEUP: Final = "walkthrough_writeup"
MEETING_AI: Final = "meeting_ai"

#: AI job → (its on/off setting, the setting that names who does it).
_SWITCHED: Final = {
    TEXT_CLEANUP: (SettingsKey.TRANSCRIPT_CLEANUP_ENABLED, SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER),
    FAST_JUDGMENTS: (SettingsKey.TYPESAFE_ENABLED, SettingsKey.TYPESAFE_PROVIDER),
    WALKTHROUGH_WRITEUP: (SettingsKey.WALKTHROUGH_WRITE_UP, SettingsKey.WALKTHROUGH_WRITE_UP_AGENT),
}
#: Meeting AI is two settings the host can serve separately: (setting, the
#: capability it needs, what this computer falls back to).
_MEETING_AI: Final = (
    (SettingsKey.MEETING_AGENT_CORE, "meeting_ai", "pi"),
    (SettingsKey.MEETING_SPEAKER_ID_BACKEND, "speaker_diarization", "off"),
)
AI_JOBS: Final = (TEXT_CLEANUP, FAST_JUDGMENTS, WALKTHROUGH_WRITEUP, MEETING_AI)


def _settings(settings: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return settings_manager.load_all_settings() if settings is None else settings


def on_host(job: str, settings: Mapping[str, Any] | None = None) -> bool:
    """Whether the paired host does ``job`` for this computer now."""
    current = _settings(settings)
    if job == DICTATION:
        return SettingsKey.SELECTED_MODEL.read(current) == REMOTE_ENGINE_ID
    if job == MEETINGS:
        from services.ai.settings import resolve_meeting_speech

        return resolve_meeting_speech(dict(current)).source == "remote"
    if job == MEETING_AI:
        return any(current.get(key) == REMOTE_HOST_PROVIDER for key, _cap, _own in _MEETING_AI)
    enabled, provider = _SWITCHED[job]
    return enabled.read(current) and current.get(provider) == REMOTE_HOST_PROVIDER


def offered(job: str, capabilities: Mapping[str, Any]) -> bool:
    """Whether the host's last ``ready`` said it does this AI job."""
    if job == MEETING_AI:
        return any(capabilities.get(cap) for _key, cap, _own in _MEETING_AI)
    return bool(capabilities.get(job))


def runs_here(job: str, settings: Mapping[str, Any] | None = None) -> bool:
    """Whether this computer does an AI job itself (False when it's off here)."""
    current = _settings(settings)
    if on_host(job, current):
        return False
    if job == MEETING_AI:
        return SettingsKey.MEETING_AGENT_CORE.read(current) != "none"
    enabled, provider = _SWITCHED[job]
    return enabled.read(current) and current.get(provider) != REMOTE_HOST_PROVIDER


def own_engine(settings: Mapping[str, Any] | None = None) -> str:
    """The engine dictation goes back to when it leaves the host."""
    from services.remote_asr.invite import is_client_only_edition

    if is_client_only_edition():
        return "api"  # The Client edition carries no local engine.
    current = _settings(settings)
    engine = SettingsKey.SELECTED_MODEL.read(current)
    if engine != REMOTE_ENGINE_ID:
        return engine
    saved = SettingsKey.REMOTE_ROUTE_PREVIOUS.read(current).get(DICTATION)
    if saved in config.MODEL_VALUE_MAP.values() and saved != REMOTE_ENGINE_ID:
        return str(saved)
    return config.DEFAULT_BACKEND


def move_ai_job(job: str, to_host: bool, capabilities: Mapping[str, Any],
                manager: SettingsManager = settings_manager) -> None:
    """Send an AI job to the host, or bring it back to what this computer used."""

    def change(settings: dict[str, Any]) -> bool:
        previous = dict(SettingsKey.REMOTE_ROUTE_PREVIOUS.read(settings))
        if to_host:
            wanted = _host_values(job, capabilities)
            if not wanted:
                return False
            own = {str(key): key.read(settings) for key in wanted}
            if REMOTE_HOST_PROVIDER not in own.values():
                previous[job] = own
            settings.update({str(key): value for key, value in wanted.items()})
        else:
            if not on_host(job, settings):
                return False
            settings.update(_own_values(job, settings, previous.pop(job, None)))
        settings[SettingsKey.REMOTE_ROUTE_PREVIOUS] = previous
        return True

    manager.mutate_settings(change)


def _host_values(job: str, capabilities: Mapping[str, Any]) -> dict[Setting[Any], Any]:
    if job == MEETING_AI:
        return {key: REMOTE_HOST_PROVIDER for key, cap, _own in _MEETING_AI if capabilities.get(cap)}
    enabled, provider = _SWITCHED[job]
    return {enabled: True, provider: REMOTE_HOST_PROVIDER}


def _own_values(job: str, settings: Mapping[str, Any], saved: Any) -> dict[str, Any]:
    kept = saved if isinstance(saved, dict) else {}
    if job == MEETING_AI:
        values: dict[str, Any] = {}
        for key, _cap, own in _MEETING_AI:
            if settings.get(key) == REMOTE_HOST_PROVIDER:
                before = kept.get(key)
                values[key] = before if before not in (None, REMOTE_HOST_PROVIDER) else own
        return values
    enabled, provider = _SWITCHED[job]
    before = kept.get(provider)
    if kept.get(enabled) is True and before not in (None, REMOTE_HOST_PROVIDER):
        return {enabled: True, provider: before}
    # It was off, or nothing says what ran it: off, not on with a guess.
    off: dict[str, Any] = {enabled: False}
    if before not in (None, REMOTE_HOST_PROVIDER):
        off[provider] = before
    return off
