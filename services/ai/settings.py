"""Typed settings views and resolvers for Meeting Mode intelligence and TypeSafe."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Mapping, Optional, Tuple

from config import config
from services.cleanup.settings import _resolve_text_llm_assignment
from services.settings.core import (
    DEFAULT_VOICE_COMMAND_NAMES,
    INSIGHT_REVIEW_CONSENT,
    MEETING_LINUX_PREVIEW_ACK_VERSION,
    MeetingAgentCore,
    MeetingSpeakerIdBackend,
    SettingsKey,
    SettingsManager,
    load_current_settings,
    load_current_settings_dict,
)
from services.speech import openai_retirement

logger = logging.getLogger(__name__)

resolve_meeting_agent_core = SettingsKey.MEETING_AGENT_CORE.read
resolve_meeting_backup_agent = SettingsKey.MEETING_BACKUP_AGENT.read
resolve_meeting_live_thinking = SettingsKey.MEETING_LIVE_THINKING.read
resolve_meeting_final_thinking = SettingsKey.MEETING_FINAL_THINKING.read
resolve_meeting_server_bind = SettingsKey.MEETING_SERVER_BIND.read
resolve_meeting_server_port = SettingsKey.MEETING_SERVER_PORT.read
resolve_meeting_web_ui_enabled = SettingsKey.MEETING_WEB_UI_ENABLED.read
resolve_meeting_call_detection_policy = SettingsKey.MEETING_CALL_DETECTION_POLICY.read
resolve_meeting_call_detection_apps = SettingsKey.MEETING_CALL_DETECTION_APPS.read
resolve_meeting_call_auto_stop = SettingsKey.MEETING_CALL_AUTO_STOP.read
resolve_meeting_language = SettingsKey.MEETING_LANGUAGE.read

resolve_meeting_audio_upload_consent = SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN.read
resolve_meeting_cloud_consent = SettingsKey.MEETING_CLOUD_CONSENT_GIVEN.read
resolve_meeting_unsupported_platform_ack = SettingsKey.MEETING_UNSUPPORTED_PLATFORM_ACK.read
resolve_meeting_mode_intro_seen = SettingsKey.MEETING_MODE_INTRO_SEEN.read
resolve_meeting_past_recall_enabled = SettingsKey.MEETING_PAST_RECALL_ENABLED.read
resolve_meeting_context_folder_enabled = SettingsKey.MEETING_CONTEXT_FOLDER_ENABLED.read
resolve_meeting_end_redecode = SettingsKey.MEETING_END_REDECODE.read
resolve_meeting_redecode_coverage_guard = SettingsKey.MEETING_REDECODE_COVERAGE_GUARD.read
resolve_meeting_end_polish = SettingsKey.MEETING_END_POLISH.read
resolve_meeting_end_report = SettingsKey.MEETING_END_REPORT.read
resolve_meeting_report_ribbon = SettingsKey.MEETING_REPORT_RIBBON.read
resolve_meeting_report_brief = SettingsKey.MEETING_REPORT_BRIEF.read
resolve_meeting_report_signal = SettingsKey.MEETING_REPORT_SIGNAL.read

resolve_typesafe_enabled = SettingsKey.TYPESAFE_ENABLED.read
resolve_typesafe_provider = SettingsKey.TYPESAFE_PROVIDER.read
resolve_typesafe_text_model = SettingsKey.TYPESAFE_TEXT_MODEL.read


@dataclass(frozen=True)
class MeetingSpeech:
    """Where a meeting's speech is transcribed, and with which model."""

    #: "local" or "remote" (the paired computer).
    source: str
    #: The local model. With a remote source the host's engine decides, and
    #: this is only what a local run of the meeting would use.
    model: str
    #: The meeting has an engine of its own rather than dictation's.
    separate: bool = False
    #: Why a meeting that follows dictation is not on the dictation engine.
    note: str = ""


def meeting_model_label(model: str) -> str:
    """How a meeting speech model reads in a sentence."""
    from services.local_asr.catalog import MODELS

    if model in MODELS:
        return MODELS[model].label
    return "Local Whisper" if model == "auto" else f"Local Whisper {model}"


def _own_meeting_model(settings: Dict[str, Any]) -> str:
    """The model saved for meetings alone, then a compatible Parakeet default."""
    from services.local_asr.catalog import MODELS, selected_model

    extra = SettingsKey.MEETING_ASR_MODEL.stored(settings)
    if extra is not None and extra in MODELS and MODELS[extra].meeting:
        return extra
    model = SettingsKey.MEETING_WHISPER_MODEL.stored(settings)
    if model is not None:
        from services.speech.whisper_sources import custom_models

        if model in [*config.WHISPER_MODEL_CHOICES, *custom_models(settings)]:
            return model
    from config import parakeet_default_supported

    if (
        settings.get(SettingsKey.SELECTED_MODEL, SettingsKey.SELECTED_MODEL.default)
        == "parakeet"
        and (sys.platform == "darwin" or parakeet_default_supported())
    ):
        return selected_model("parakeet", settings)
    return SettingsKey.MEETING_ASR_MODEL.default or SettingsKey.MEETING_WHISPER_MODEL.default


def resolve_meeting_speech(settings: Optional[Dict[str, Any]] = None) -> MeetingSpeech:
    """The engine a meeting uses: dictation's, unless it was given its own."""
    resolved = load_current_settings_dict(settings)
    own = _own_meeting_model(resolved)
    if SettingsKey.MEETING_SPEECH_SEPARATE.read(resolved):
        remote = SettingsKey.MEETING_ASR_SOURCE.read(resolved) == "remote"
        return MeetingSpeech("remote" if remote else "local", own, separate=True)

    from services.local_asr.catalog import BACKENDS, MODELS, selected_model

    engine = SettingsKey.SELECTED_MODEL.read(resolved)
    if engine == "remote":
        return MeetingSpeech("remote", own)
    if engine == "local_whisper":
        from services.speech.whisper_sources import custom_models

        model = SettingsKey.WHISPER_MODEL.read(resolved)
        if model not in [*config.WHISPER_MODEL_CHOICES, *custom_models(resolved)]:
            model = SettingsKey.WHISPER_MODEL.default
        return MeetingSpeech("local", model)
    if engine in BACKENDS:
        model = selected_model(engine, resolved)
        if MODELS[model].meeting:
            return MeetingSpeech("local", model)
        name = MODELS[model].label
    else:
        name = "The API engine"
    fallback = SettingsKey.MEETING_ASR_MODEL.default or SettingsKey.MEETING_WHISPER_MODEL.default
    return MeetingSpeech(
        "local",
        fallback,
        note=f"{name} can't transcribe meetings, so meetings use {meeting_model_label(fallback)}.",
    )


def own_meeting_speech(settings: Optional[Dict[str, Any]] = None) -> MeetingSpeech:
    """The engine saved for meetings alone, whether or not it is in use."""
    resolved = load_current_settings_dict(settings)
    return resolve_meeting_speech({**resolved, SettingsKey.MEETING_SPEECH_SEPARATE: True})


def keep_separate_meeting_speech(manager: Optional[SettingsManager] = None) -> bool:
    """Save whether an install's meetings have their own engine; True when written."""
    if manager is None:
        import services.settings as settings_pkg

        manager = settings_pkg.settings_manager
    is_new = getattr(manager, "is_new_install", None)
    if not callable(is_new):
        return False
    new = is_new()
    if SettingsKey.MEETING_SPEECH_SEPARATE in manager.load_all_settings():
        return False

    def keep(settings: Dict[str, Any]) -> bool:
        if SettingsKey.MEETING_SPEECH_SEPARATE in settings:
            return False
        own = own_meeting_speech(settings)
        follows = resolve_meeting_speech(settings)
        same = own.source == follows.source and (
            own.source == "remote" or own.model == follows.model
        )
        settings[SettingsKey.MEETING_SPEECH_SEPARATE] = not (new or same)
        return True

    try:
        return bool(manager.mutate_settings(keep))
    except Exception as exc:
        logger.warning(
            "Could not save the install's meeting engine: %s", exc, exc_info=True
        )
        return False


def resolve_meeting_asr_source(settings: Optional[Dict[str, Any]] = None) -> str:
    """Whether a meeting's speech runs here or on the paired computer."""
    return resolve_meeting_speech(settings).source


def resolve_meeting_whisper_model(settings: Optional[Dict[str, Any]] = None) -> str:
    """The local speech model a meeting uses."""
    return resolve_meeting_speech(settings).model


def resolve_meeting_llm_provider(settings: Optional[Dict[str, Any]] = None) -> str:
    """Return the validated LLM provider for meeting intelligence."""
    provider, _model = _resolve_text_llm_assignment(
        SettingsKey.MEETING_LLM_PROVIDER,
        SettingsKey.MEETING_LLM_MODEL,
        settings,
    )
    return provider


def resolve_meeting_llm_profile(settings: Optional[Dict[str, Any]] = None) -> Any:
    """Return the ``TextLLMProfile`` used for meeting intelligence."""
    from services.ai.text_llm import builtin_profile, get_profile

    resolved = load_current_settings_dict(settings)
    profile_id = resolve_meeting_llm_provider(resolved)
    return get_profile(profile_id, resolved) or builtin_profile(profile_id)


def resolve_meeting_llm_endpoint(
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a non-secret meeting endpoint snapshot dict."""
    from services.ai.text_llm import snapshot_from_profile

    profile = resolve_meeting_llm_profile(settings)
    result: Dict[str, Any] = snapshot_from_profile(
        profile, resolve_meeting_llm_model(settings)
    ).to_dict()
    return result


def resolve_meeting_llm_model(settings: Optional[Dict[str, Any]] = None) -> str:
    """Return the last chosen meeting model, or the OpenRouter fallback."""
    _provider, model = _resolve_text_llm_assignment(
        SettingsKey.MEETING_LLM_PROVIDER,
        SettingsKey.MEETING_LLM_MODEL,
        settings,
    )
    return model


def resolve_meeting_agent_models(
    settings: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """Return the model chosen for each installed agent, as a fresh dict."""
    raw = SettingsKey.MEETING_AGENT_MODELS.read(settings)
    return {
        agent: model.strip()
        for agent, model in raw.items()
        if agent in MeetingAgentCore.INSTALLED and isinstance(model, str)
    }


def resolve_meeting_agent_model(
    agent_id: str, settings: Optional[Mapping[str, Any]] = None,
) -> str:
    """Return the model chosen for ``agent_id``, or "" for its own default."""
    return resolve_meeting_agent_models(settings).get(agent_id, "")


def resolve_meeting_speaker_id_backend(
    settings: Optional[Dict[str, Any]] = None,
    today: Optional[date] = None,
) -> str:
    """Return a valid speaker-identification backend."""
    backend = SettingsKey.MEETING_SPEAKER_ID_BACKEND.read(settings)
    if backend == MeetingSpeakerIdBackend.OPENAI and openai_retirement.retired(today):
        return MeetingSpeakerIdBackend.LOCAL
    return backend


def resolve_meeting_linux_preview_ack(
    settings: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return whether the current Linux Meeting Mode preview was accepted."""
    return (
        SettingsKey.MEETING_LINUX_PREVIEW_ACK_VERSION.read(settings)
        == MEETING_LINUX_PREVIEW_ACK_VERSION
    )


def resolve_typesafe_feature_enabled(
    feature: str, settings: Optional[Mapping[str, Any]] = None,
) -> bool:
    keys = {
        "citations": SettingsKey.TYPESAFE_CITATIONS_ENABLED,
        "semantic_search": SettingsKey.TYPESAFE_SEMANTIC_SEARCH_ENABLED,
        "question_radar": SettingsKey.TYPESAFE_QUESTION_RADAR_ENABLED,
        "highlights": SettingsKey.TYPESAFE_HIGHLIGHTS_ENABLED,
    }
    return resolve_typesafe_enabled(settings) and keys[feature].read(settings)


def resolve_typesafe_topic_shift_enabled(
    settings: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return whether the checkpoint scheduler may ask TypeSafe about topic shifts."""
    return (
        resolve_typesafe_enabled(settings)
        and SettingsKey.TYPESAFE_TOPIC_SHIFT_ENABLED.read(settings)
    )


def resolve_typesafe_voice_commands_enabled(
    settings: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return whether spoken instructions to the note taker are acted on."""
    return (
        resolve_typesafe_enabled(settings)
        and SettingsKey.TYPESAFE_VOICE_COMMANDS_ENABLED.read(settings)
    )


def resolve_typesafe_voice_command_names(
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, ...]:
    """Return the lowercased wake names for voice commands, defaults when unset."""
    raw = SettingsKey.TYPESAFE_VOICE_COMMAND_NAMES.read(settings)
    if raw is None:
        return DEFAULT_VOICE_COMMAND_NAMES
    names = tuple(
        " ".join(item.strip().lower().split())
        for item in raw
        if isinstance(item, str) and item.strip()
    )
    return names or DEFAULT_VOICE_COMMAND_NAMES


def resolve_meeting_context_folder_path(
    settings: Optional[Dict[str, Any]] = None,
) -> str:
    """Return the normalized knowledge-folder path, or empty when unset."""
    cleaned = SettingsKey.MEETING_CONTEXT_FOLDER_PATH.read(settings).strip()
    if not cleaned:
        return ""
    expanded = os.path.expanduser(cleaned)
    if not os.path.isabs(expanded):
        expanded = os.path.abspath(expanded)
    return os.path.normpath(expanded)


def resolve_meeting_report_views(
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, ...]:
    """Return the enabled post-meeting report views, in display order."""
    resolved = load_current_settings_dict(settings)
    views = tuple(
        name
        for name, key in (
            ("ribbon", SettingsKey.MEETING_REPORT_RIBBON),
            ("brief", SettingsKey.MEETING_REPORT_BRIEF),
            ("signal", SettingsKey.MEETING_REPORT_SIGNAL),
        )
        if key.read(resolved)
    )
    return views or ("ribbon",)


def resolve_meeting_insight_review(
    settings: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    resolved = load_current_settings(settings)
    enabled = SettingsKey.MEETING_INSIGHT_REVIEW.read(resolved)
    consent = (
        SettingsKey.MEETING_INSIGHT_REVIEW_CONSENT.read(resolved)
        == INSIGHT_REVIEW_CONSENT
    )
    return {
        "enabled": enabled and consent and resolve_typesafe_enabled(resolved),
        "consent": INSIGHT_REVIEW_CONSENT if consent else "",
        "sensitivity": SettingsKey.MEETING_INSIGHT_REVIEW_SENSITIVITY.read(resolved),
    }


@dataclass(frozen=True)
class TypeSafeSettings:
    """Validated snapshot of Fast Judgments / TypeSafe settings."""

    enabled: bool
    provider: str
    text_model: str
    citations_enabled: bool
    semantic_search_enabled: bool
    question_radar_enabled: bool
    highlights_enabled: bool
    topic_shift_enabled: bool
    voice_commands_enabled: bool
    voice_command_names: Tuple[str, ...]

    @classmethod
    def from_settings(
        cls, settings: Optional[Dict[str, Any]] = None
    ) -> TypeSafeSettings:
        resolved = load_current_settings_dict(settings)
        return cls(
            enabled=resolve_typesafe_enabled(resolved),
            provider=resolve_typesafe_provider(resolved),
            text_model=resolve_typesafe_text_model(resolved),
            citations_enabled=resolve_typesafe_feature_enabled("citations", resolved),
            semantic_search_enabled=resolve_typesafe_feature_enabled(
                "semantic_search", resolved
            ),
            question_radar_enabled=resolve_typesafe_feature_enabled(
                "question_radar", resolved
            ),
            highlights_enabled=resolve_typesafe_feature_enabled("highlights", resolved),
            topic_shift_enabled=resolve_typesafe_topic_shift_enabled(resolved),
            voice_commands_enabled=resolve_typesafe_voice_commands_enabled(resolved),
            voice_command_names=resolve_typesafe_voice_command_names(resolved),
        )


@dataclass(frozen=True)
class MeetingSettings:
    """Validated snapshot of Meeting Mode speech, intelligence, server, and report settings."""

    speech: MeetingSpeech
    language: str
    agent_core: str
    backup_agent: str
    live_thinking: str
    final_thinking: str
    llm_provider: str
    llm_model: str
    speaker_id_backend: str
    web_ui_enabled: bool
    server_bind: str
    server_port: int
    call_detection_policy: str
    call_detection_apps: Mapping[str, Any]
    call_auto_stop: bool
    past_recall_enabled: bool
    context_folder_enabled: bool
    context_folder_path: str
    end_redecode: bool
    redecode_coverage_guard: bool
    end_polish: bool
    end_report: bool
    report_views: Tuple[str, ...]

    @classmethod
    def from_settings(
        cls,
        settings: Optional[Dict[str, Any]] = None,
        *,
        today: Optional[date] = None,
    ) -> MeetingSettings:
        resolved = load_current_settings_dict(settings)
        return cls(
            speech=resolve_meeting_speech(resolved),
            language=resolve_meeting_language(resolved),
            agent_core=resolve_meeting_agent_core(resolved),
            backup_agent=resolve_meeting_backup_agent(resolved),
            live_thinking=resolve_meeting_live_thinking(resolved),
            final_thinking=resolve_meeting_final_thinking(resolved),
            llm_provider=resolve_meeting_llm_provider(resolved),
            llm_model=resolve_meeting_llm_model(resolved),
            speaker_id_backend=resolve_meeting_speaker_id_backend(resolved, today=today),
            web_ui_enabled=resolve_meeting_web_ui_enabled(resolved),
            server_bind=resolve_meeting_server_bind(resolved),
            server_port=resolve_meeting_server_port(resolved),
            call_detection_policy=resolve_meeting_call_detection_policy(resolved),
            call_detection_apps=resolve_meeting_call_detection_apps(resolved),
            call_auto_stop=resolve_meeting_call_auto_stop(resolved),
            past_recall_enabled=resolve_meeting_past_recall_enabled(resolved),
            context_folder_enabled=resolve_meeting_context_folder_enabled(resolved),
            context_folder_path=resolve_meeting_context_folder_path(resolved),
            end_redecode=resolve_meeting_end_redecode(resolved),
            redecode_coverage_guard=resolve_meeting_redecode_coverage_guard(resolved),
            end_polish=resolve_meeting_end_polish(resolved),
            end_report=resolve_meeting_end_report(resolved),
            report_views=resolve_meeting_report_views(resolved),
        )


__all__ = [
    "MeetingSettings",
    "MeetingSpeech",
    "TypeSafeSettings",
    "_own_meeting_model",
    "keep_separate_meeting_speech",
    "meeting_model_label",
    "own_meeting_speech",
    "resolve_meeting_agent_core",
    "resolve_meeting_agent_model",
    "resolve_meeting_agent_models",
    "resolve_meeting_asr_source",
    "resolve_meeting_audio_upload_consent",
    "resolve_meeting_backup_agent",
    "resolve_meeting_call_auto_stop",
    "resolve_meeting_call_detection_apps",
    "resolve_meeting_call_detection_policy",
    "resolve_meeting_cloud_consent",
    "resolve_meeting_context_folder_enabled",
    "resolve_meeting_context_folder_path",
    "resolve_meeting_end_polish",
    "resolve_meeting_end_redecode",
    "resolve_meeting_end_report",
    "resolve_meeting_final_thinking",
    "resolve_meeting_insight_review",
    "resolve_meeting_language",
    "resolve_meeting_linux_preview_ack",
    "resolve_meeting_live_thinking",
    "resolve_meeting_llm_endpoint",
    "resolve_meeting_llm_model",
    "resolve_meeting_llm_profile",
    "resolve_meeting_llm_provider",
    "resolve_meeting_mode_intro_seen",
    "resolve_meeting_past_recall_enabled",
    "resolve_meeting_redecode_coverage_guard",
    "resolve_meeting_report_brief",
    "resolve_meeting_report_ribbon",
    "resolve_meeting_report_signal",
    "resolve_meeting_report_views",
    "resolve_meeting_server_bind",
    "resolve_meeting_server_port",
    "resolve_meeting_speaker_id_backend",
    "resolve_meeting_speech",
    "resolve_meeting_unsupported_platform_ack",
    "resolve_meeting_web_ui_enabled",
    "resolve_meeting_whisper_model",
    "resolve_typesafe_enabled",
    "resolve_typesafe_feature_enabled",
    "resolve_typesafe_provider",
    "resolve_typesafe_text_model",
    "resolve_typesafe_topic_shift_enabled",
    "resolve_typesafe_voice_command_names",
    "resolve_typesafe_voice_commands_enabled",
]
