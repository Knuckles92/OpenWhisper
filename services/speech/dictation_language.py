"""The languages a user dictates in, and the one the next dictation uses.

Switching never reloads the engine and never writes local_asr_language; the
active language is read when a dictation's final pass starts.
"""

from __future__ import annotations

import threading
from typing import Iterable, Mapping, Optional

from services.local_asr import languages as local_languages
from services.settings import (
    MeetingLanguage,
    SettingsKey,
)

AUTO = MeetingLanguage.AUTO
_WHISPER_CODES = tuple(code for code in MeetingLanguage.ALL if code != AUTO)
_LABELS = {**local_languages.LANGUAGE_LABELS, **dict(MeetingLanguage.CHOICES)}
_REMOTE = "remote"

# What the paired host said its engine accepts, kept by the UI thread whenever
# the Remote engine reports in; read from the transcription worker too.
_remote_lock = threading.Lock()
_remote_family: str = ""
_remote_languages: Optional[tuple[str, ...]] = None
_remote_selected: str = ""


def note_remote_runtime(runtime: Optional[Mapping], engine: Optional[Mapping] = None) -> None:
    """Remember the paired host's languages; None when it is not connected."""
    global _remote_family, _remote_languages, _remote_selected
    family = ""
    codes: Optional[tuple[str, ...]] = None
    selected = ""
    if isinstance(runtime, Mapping):
        family = str(runtime.get("family") or "")
        raw = runtime.get("languages")
        if isinstance(raw, (list, tuple)):
            codes = tuple(code for code in raw if isinstance(code, str))
        chosen = runtime.get("selected")
        if isinstance(chosen, Mapping) and isinstance(chosen.get("language"), str):
            selected = chosen["language"]
    if not family and isinstance(engine, Mapping):
        family = str(engine.get("family") or "")
    with _remote_lock:
        _remote_family = family
        _remote_languages = codes if family else None
        _remote_selected = selected


def _remote_state() -> tuple[str, Optional[tuple[str, ...]], str]:
    with _remote_lock:
        return _remote_family, _remote_languages, _remote_selected


def engine(settings: Mapping) -> str:
    """The recording engine the settings select, such as "parakeet" or "api"."""

    # A pre-2.0 API model name reads as "api".
    return SettingsKey.SELECTED_MODEL.read(settings)


def _whisper_is_english_only(model: str) -> bool:
    if model.endswith(".en") or model.startswith("distil-"):
        return True
    try:
        from services.speech.model_catalog import MODEL_CATALOG
    except ImportError:  # No catalog: only the name says the model is English-only.
        return False
    details = MODEL_CATALOG.get(model)
    return details is not None and details.language_support == "English only"


def accepted_languages(settings: Mapping) -> tuple[str, ...]:
    """Every concrete language the current engine accepts, in display order."""
    backend = engine(settings)
    if backend == "local_whisper":
        if _whisper_is_english_only(SettingsKey.WHISPER_MODEL.read(settings)):
            return ("en",)
        return _WHISPER_CODES
    if backend == "api":
        return _WHISPER_CODES
    if backend == _REMOTE:
        family, codes, _selected = _remote_state()
        if family and family != "local_whisper" and codes is not None:
            return tuple(code for code in codes if code != AUTO)
        return _WHISPER_CODES
    from services.local_asr.catalog import BACKENDS, selected_model

    model_name = selected_model(backend, settings) if backend in BACKENDS else None
    choices = local_languages.model_language_choices(model_name, backend)
    return tuple(code for code in choices if code != AUTO)


def single_language_reason(settings: Mapping) -> str:
    """Why the current engine takes only one language, or "" when it takes more."""
    if len(accepted_languages(settings)) > 1:
        return ""
    backend = engine(settings)
    if backend == "moonshine":
        return "Moonshine understands English only."
    if backend == "parakeet_unified":
        return "Parakeet Unified understands English only."
    if backend == "parakeet_mlx":
        return "Parakeet MLX detects the language by itself."
    if backend == "local_whisper":
        return "This Whisper model understands English only. Pick one without “.en” to dictate in other languages."
    if backend == _REMOTE:
        return "The other computer's engine uses one language."
    from services.local_asr.catalog import BACKENDS, MODELS, selected_model

    if backend in BACKENDS:
        model = MODELS.get(selected_model(backend, settings))
        if model is not None and accepted_languages(settings) == ("en",):
            return f"{model.label} understands English only."
    return "This engine uses one language."


def is_english_only_engine(settings: Mapping) -> bool:
    """True when the selected speech engine only supports English."""
    backend = engine(settings)
    if backend in ("local_whisper", "api", _REMOTE):
        return False
    return accepted_languages(settings) == ("en",)


def multilingual_engine_options() -> tuple[tuple[str, str, str], ...]:
    """Multilingual local engines available on this platform: ``(backend, label, detail)``."""
    from config import config, parakeet_mlx_supported

    available = {
        config.MODEL_VALUE_MAP[display]
        for display in config.MODEL_CHOICES
        if display in config.MODEL_VALUE_MAP
    }
    options: list[tuple[str, str, str]] = []
    if parakeet_mlx_supported() and "parakeet_mlx" in available:
        options.append((
            "parakeet_mlx",
            "Parakeet MLX (recommended)",
            "25 European languages \u00b7 Apple GPU (MLX)",
        ))
    if "parakeet" in available:
        options.append((
            "parakeet",
            "Parakeet TDT v3",
            "25 European languages \u00b7 downloads runtime & model",
        ))
    if "local_whisper" in available:
        options.append((
            "local_whisper",
            "Local Whisper",
            "99+ languages \u00b7 built-in runtime",
        ))
    if "qwen_asr" in available:
        options.append((
            "qwen_asr",
            "Qwen3-ASR",
            "30 languages & Chinese dialects \u00b7 downloads runtime & model",
        ))
    if "cohere_transcribe" in available:
        from services.local_asr.catalog import backend_supported_here

        # Only where transcribe.cpp runs: Windows x64 and Linux x86_64.
        if backend_supported_here("cohere_transcribe"):
            options.append((
                "cohere_transcribe",
                "Cohere Transcribe 2",
                "14 languages \u00b7 downloads model",
            ))
    return tuple(options)


def chosen_languages(settings: Mapping) -> list[str]:
    """``dictation_languages`` as saved: known codes, in order, without repeats."""
    raw = SettingsKey.DICTATION_LANGUAGES.read(settings)
    chosen: list[str] = []
    for code in raw:
        if isinstance(code, str) and code in _LABELS and code != AUTO and code not in chosen:
            chosen.append(code)
    return chosen


def language_choices(settings: Mapping) -> list[str]:
    """Codes from dictation_languages that the current engine accepts."""
    accepted = set(accepted_languages(settings))
    return [code for code in chosen_languages(settings) if code in accepted]


def job_language(settings: Mapping) -> str:
    """The language for a dictation starting now; "" for the engine's own setting."""
    active = SettingsKey.DICTATION_ACTIVE_LANGUAGE.read(settings)
    return active if active in language_choices(settings) else ""


def engine_language(settings: Mapping) -> str:
    """The language the engine uses on its own: a code, or "auto"."""
    backend = engine(settings)
    if backend == _REMOTE:
        _family, _codes, selected = _remote_state()
        return selected or AUTO
    if backend in ("local_whisper", "api"):
        accepted = accepted_languages(settings)
        return accepted[0] if len(accepted) == 1 else AUTO
    from services.local_asr.catalog import BACKENDS, selected_model

    model_name = selected_model(backend, settings) if backend in BACKENDS else None
    return local_languages.selected_language(
        backend, SettingsKey.LOCAL_ASR_LANGUAGE.read(settings), model_name=model_name)


def current_language(settings: Mapping) -> str:
    """What the next dictation uses, for display: its language or the engine's own."""
    return job_language(settings) or engine_language(settings)


def set_active(settings: dict, code: str) -> None:
    """Make ``code`` the active language when it is one of the choices; a mutator."""
    if code in language_choices(settings):
        settings[SettingsKey.DICTATION_ACTIVE_LANGUAGE] = code


def set_chosen(settings: dict, codes: Iterable[str]) -> None:
    """Save the languages a user dictates in, keeping the active one valid; a mutator.

    The active language follows the list: it stays when still chosen, else
    becomes the first choice the engine accepts, so what the overlay shows is
    what the next dictation uses.
    """
    settings[SettingsKey.DICTATION_LANGUAGES] = chosen_languages(
        {SettingsKey.DICTATION_LANGUAGES: list(codes)}
    )
    choices = language_choices(settings)
    # Repairs what is stored, so a malformed value counts as not a choice.
    if SettingsKey.DICTATION_ACTIVE_LANGUAGE.stored(settings) not in choices:
        settings[SettingsKey.DICTATION_ACTIVE_LANGUAGE] = choices[0] if choices else ""


def add_chosen(settings: dict, code: str) -> None:
    """Add ``code`` to the languages a user dictates in; a mutator.

    Adding never changes what the next dictation uses. While the engine's own
    language is in effect, it joins the list (unless it is "auto") and stays
    active, so adding Spanish to an English engine means English and Spanish.
    """
    chosen = chosen_languages(settings)
    own = "" if job_language(settings) else engine_language(settings)
    keep = own if own in accepted_languages(settings) else ""
    if keep and keep not in chosen and keep != code:
        chosen.append(keep)
    set_chosen(settings, [*chosen, code])
    if keep:
        set_active(settings, keep)


def cycle(settings: dict) -> None:
    """Make the next choice active; a ``mutate_settings`` mutator."""
    choices = language_choices(settings)
    if len(choices) < 2:
        return
    current = current_language(settings)
    if current in choices:
        following = choices[(choices.index(current) + 1) % len(choices)]
    else:
        following = choices[0]
    settings[SettingsKey.DICTATION_ACTIVE_LANGUAGE] = following


def label(code: str) -> str:
    """Display name for a language code, such as "English"."""
    return _LABELS.get(code, code)


def short_label(code: str) -> str:
    """Chip text for a language code, such as "EN"."""
    return "AUTO" if code == AUTO else code.upper()
