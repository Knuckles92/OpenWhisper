"""Typed settings view and resolvers for speech engines and recording triggers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping, Optional, Tuple

from config import config
from services.settings.core import (
    LEGACY_API_MODELS,
    SettingsKey,
    load_current_settings,
)
from services.speech import openai_retirement


def api_model_choices(today: Optional[date] = None) -> Tuple[str, ...]:
    """API transcription models OpenAI still serves, in display order."""
    if not openai_retirement.retired(today):
        return config.API_MODEL_CHOICES
    return tuple(
        model
        for model in config.API_MODEL_CHOICES
        if model not in openai_retirement.RETIRING_TRANSCRIPTION_MODELS
    )


def api_model_label(model: str, today: Optional[date] = None) -> str:
    """Picker text for an API model; retiring ones carry the shutdown date."""
    if (
        model in openai_retirement.RETIRING_TRANSCRIPTION_MODELS
        and not openai_retirement.retired(today)
    ):
        return f"{model} (retiring {openai_retirement.SHUTDOWN_LABEL})"
    return model


def serving_api_model(model: str, today: Optional[date] = None) -> str:
    """``model`` while OpenAI serves it, otherwise the default API model."""
    if model in api_model_choices(today):
        return model
    return config.DEFAULT_API_MODEL


def resolve_api_transcription_model(
    settings: Mapping[str, Any], today: Optional[date] = None,
) -> str:
    model = SettingsKey.API_TRANSCRIPTION_MODEL.stored(settings)
    if model is not None and model in config.API_MODEL_CHOICES:
        return serving_api_model(model, today)
    # The raw selection: the typed read already maps these names to "api".
    legacy = settings.get(SettingsKey.SELECTED_MODEL)
    if isinstance(legacy, str) and legacy in LEGACY_API_MODELS:
        return serving_api_model(LEGACY_API_MODELS[legacy], today)
    return SettingsKey.API_TRANSCRIPTION_MODEL.default


resolve_recording_trigger_mode = SettingsKey.RECORDING_TRIGGER_MODE.read
resolve_recording_hands_free_latch = SettingsKey.RECORDING_HANDS_FREE_LATCH.read


@dataclass(frozen=True)
class SpeechSettings:
    """Validated snapshot of speech engine and recording trigger settings."""

    selected_model: str
    api_transcription_model: str
    recording_trigger_mode: str
    recording_hands_free_latch: bool
    hf_access_policy: str

    @classmethod
    def from_settings(
        cls,
        settings: Optional[Mapping[str, Any]] = None,
        *,
        today: Optional[date] = None,
    ) -> SpeechSettings:
        resolved = load_current_settings(settings)
        return cls(
            selected_model=SettingsKey.SELECTED_MODEL.read(resolved),
            api_transcription_model=resolve_api_transcription_model(resolved, today=today),
            recording_trigger_mode=resolve_recording_trigger_mode(resolved),
            recording_hands_free_latch=resolve_recording_hands_free_latch(resolved),
            hf_access_policy=SettingsKey.HF_ACCESS_POLICY.read(resolved),
        )


__all__ = [
    "SpeechSettings",
    "api_model_choices",
    "api_model_label",
    "resolve_api_transcription_model",
    "resolve_recording_hands_free_latch",
    "resolve_recording_trigger_mode",
    "serving_api_model",
]
