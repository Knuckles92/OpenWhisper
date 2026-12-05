"""Typed settings view and resolvers for AI cleanup, styles, dictionary, and snippets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from config import config
from services.settings.core import (
    SETTINGS_BY_KEY,
    SettingsKey,
    TranscriptCleanupProvider,
    _log_fallback,
    load_current_settings,
    load_current_settings_dict,
)

resolve_transcript_cleanup_level = SettingsKey.TRANSCRIPT_CLEANUP_LEVEL.read
resolve_transcript_cleanup_reasoning = SettingsKey.TRANSCRIPT_CLEANUP_REASONING.read
resolve_transcript_batch_relation = SettingsKey.TRANSCRIPT_BATCH_RELATION.read
resolve_transcript_batch_custom_combine = SettingsKey.TRANSCRIPT_BATCH_CUSTOM_COMBINE.read
resolve_transcript_batch_custom_instructions = (
    SettingsKey.TRANSCRIPT_BATCH_CUSTOM_INSTRUCTIONS.read
)

# Personalization switches.
resolve_app_context_enabled = SettingsKey.APP_CONTEXT_ENABLED.read
resolve_app_context_read_text = SettingsKey.APP_CONTEXT_READ_TEXT.read
resolve_app_styles_enabled = SettingsKey.APP_STYLES_ENABLED.read
resolve_command_mode_insert_without_selection = (
    SettingsKey.COMMAND_MODE_INSERT_WITHOUT_SELECTION.read
)
resolve_dictionary_learn_enabled = SettingsKey.DICTIONARY_LEARN_ENABLED.read
resolve_dictionary_steer_recognition = SettingsKey.DICTIONARY_STEER_RECOGNITION.read
resolve_snippets_enabled = SettingsKey.SNIPPETS_ENABLED.read


def resolve_transcript_cleanup_prompt(
    settings: Optional[Mapping[str, Any]] = None,
) -> str:
    """The prompt standard cleanup starts from: the saved custom prompt, or
    the saved level's preset when there is none."""
    resolved = load_current_settings(settings)
    from services.cleanup import cleanup_prompts

    return cleanup_prompts.base_prompt(
        resolved, resolve_transcript_cleanup_level(resolved)
    )


def _known_text_llm_profile_ids(
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, ...]:
    try:
        from services.ai.text_llm import known_profile_ids

        return known_profile_ids(settings)
    except Exception:
        _log_fallback("Could not list text-model profiles; using the built-in ones")
        return TranscriptCleanupProvider.ALL


def default_transcript_cleanup_model(provider: str) -> str:
    """Return the provider default; custom endpoints have no default."""
    if provider in (*TranscriptCleanupProvider.INSTALLED, TranscriptCleanupProvider.REMOTE_HOST):
        return ""
    try:
        from services.ai.text_llm import default_model_for_profile, get_profile

        profile = get_profile(provider)
        if profile is not None:
            return default_model_for_profile(profile)
    except Exception:
        _log_fallback(
            "Could not look up a text-model profile's default model; "
            "using the built-in default"
        )
    if provider == TranscriptCleanupProvider.OPENROUTER:
        return config.TRANSCRIPT_CLEANUP_OPENROUTER_MODEL
    return config.TRANSCRIPT_CLEANUP_MODEL


def _resolve_text_llm_assignment(
    provider_key: str,
    model_key: str,
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Return a known provider/model pair, or the OpenRouter fallback.

    The last chosen assignment is kept only when both halves are present
    and the provider is still a known profile. A leftover model after a
    deleted custom endpoint is discarded with the missing provider.
    """
    resolved = load_current_settings_dict(settings)

    provider = SETTINGS_BY_KEY[provider_key].stored(resolved)
    model = SETTINGS_BY_KEY[model_key].stored(resolved)
    if (
        provider_key == SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER
        and provider == TranscriptCleanupProvider.REMOTE_HOST
    ):
        return (
            TranscriptCleanupProvider.REMOTE_HOST,
            model.strip() if isinstance(model, str) else "",
        )
    if (
        provider_key == SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER
        and provider in TranscriptCleanupProvider.INSTALLED
        and isinstance(model, str)
    ):
        return provider, model.strip()
    known = _known_text_llm_profile_ids(resolved)
    if (
        isinstance(provider, str)
        and provider in known
        and isinstance(model, str)
        and model.strip()
    ):
        return provider, model.strip()
    return (
        str(SETTINGS_BY_KEY[provider_key].default),
        str(SETTINGS_BY_KEY[model_key].default),
    )


def resolve_transcript_cleanup_provider(
    settings: Optional[Dict[str, Any]] = None,
) -> str:
    """Return a known cleanup profile ID or the configured default."""
    provider, _model = _resolve_text_llm_assignment(
        SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER,
        SettingsKey.TRANSCRIPT_CLEANUP_MODEL,
        settings,
    )
    return provider


def resolve_transcript_cleanup_model(
    settings: Optional[Dict[str, Any]] = None,
) -> str:
    """Resolve cleanup, replacing the retiring OpenAI default at read time."""
    provider, model = _resolve_text_llm_assignment(
        SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER,
        SettingsKey.TRANSCRIPT_CLEANUP_MODEL,
        settings,
    )
    if provider == TranscriptCleanupProvider.OPENAI and model == "gpt-4o-mini":
        return config.TRANSCRIPT_CLEANUP_MODEL
    return model


def resolve_transcript_cleanup_rules(
    settings: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Return the validated list of learned cleanup rules.

    Non-list values yield an empty list; non-string and blank entries are
    dropped, remaining entries are stripped, and the list is capped at
    ``config.MAX_TRANSCRIPT_CLEANUP_RULES``.
    """
    resolved = load_current_settings_dict(settings)
    raw = SettingsKey.TRANSCRIPT_CLEANUP_RULES.read(resolved)
    rules = [r.strip() for r in raw if isinstance(r, str) and r.strip()]
    return rules[: config.MAX_TRANSCRIPT_CLEANUP_RULES]


def compose_transcript_cleanup_prompt(base_prompt: str, rules: List[str]) -> str:
    """Append validated learned rules to the base prompt."""
    if not rules:
        return base_prompt
    numbered = "\n".join(f"{i}. {rule}" for i, rule in enumerate(rules, start=1))
    return (
        f"{base_prompt}\n\n"
        f"Additional user-taught rules (always apply):\n{numbered}"
    )


@dataclass(frozen=True)
class CleanupSettings:
    """Validated snapshot of AI cleanup and personalization settings."""

    provider: str
    model: str
    level: str
    reasoning: str
    rules: Tuple[str, ...]
    batch_relation: str
    batch_custom_combine: bool
    batch_custom_instructions: str
    app_context_enabled: bool
    app_context_read_text: bool
    app_styles_enabled: bool
    command_mode_insert_without_selection: bool
    dictionary_learn_enabled: bool
    dictionary_steer_recognition: bool
    snippets_enabled: bool

    @classmethod
    def from_settings(
        cls, settings: Optional[Dict[str, Any]] = None
    ) -> CleanupSettings:
        resolved = load_current_settings_dict(settings)
        return cls(
            provider=resolve_transcript_cleanup_provider(resolved),
            model=resolve_transcript_cleanup_model(resolved),
            level=resolve_transcript_cleanup_level(resolved),
            reasoning=resolve_transcript_cleanup_reasoning(resolved),
            rules=tuple(resolve_transcript_cleanup_rules(resolved)),
            batch_relation=resolve_transcript_batch_relation(resolved),
            batch_custom_combine=resolve_transcript_batch_custom_combine(resolved),
            batch_custom_instructions=resolve_transcript_batch_custom_instructions(resolved),
            app_context_enabled=resolve_app_context_enabled(resolved),
            app_context_read_text=resolve_app_context_read_text(resolved),
            app_styles_enabled=resolve_app_styles_enabled(resolved),
            command_mode_insert_without_selection=resolve_command_mode_insert_without_selection(
                resolved
            ),
            dictionary_learn_enabled=resolve_dictionary_learn_enabled(resolved),
            dictionary_steer_recognition=resolve_dictionary_steer_recognition(resolved),
            snippets_enabled=resolve_snippets_enabled(resolved),
        )


__all__ = [
    "CleanupSettings",
    "_known_text_llm_profile_ids",
    "_resolve_text_llm_assignment",
    "compose_transcript_cleanup_prompt",
    "default_transcript_cleanup_model",
    "resolve_app_context_enabled",
    "resolve_app_context_read_text",
    "resolve_app_styles_enabled",
    "resolve_command_mode_insert_without_selection",
    "resolve_dictionary_learn_enabled",
    "resolve_dictionary_steer_recognition",
    "resolve_snippets_enabled",
    "resolve_transcript_batch_custom_combine",
    "resolve_transcript_batch_custom_instructions",
    "resolve_transcript_batch_relation",
    "resolve_transcript_cleanup_level",
    "resolve_transcript_cleanup_model",
    "resolve_transcript_cleanup_prompt",
    "resolve_transcript_cleanup_provider",
    "resolve_transcript_cleanup_reasoning",
    "resolve_transcript_cleanup_rules",
]
