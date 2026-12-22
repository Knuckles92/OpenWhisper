"""Clean a finished dictation's words again, in another format."""
from __future__ import annotations

from services.cleanup.cleanup_profiles import CleanupProfile, is_standard_cleanup
from services.cleanup.transcript_cleanup import TranscriptCleanup
from services.settings import (
    resolve_transcript_cleanup_model,
    resolve_transcript_cleanup_provider,
    resolve_transcript_cleanup_reasoning,
    resolve_transcript_cleanup_rules,
    settings_manager,
)


class RestyleError(RuntimeError):
    """The words could not be rewritten; the message is ready to show."""


def restyle(words: str, profile: CleanupProfile) -> str:
    """``words`` as heard, formatted with ``profile``.

    Takes seconds and calls the AI cleanup provider: run it on a worker. It
    has its own cleanup client, so it never holds up a recording, and it only
    returns text: nothing is pasted, copied or saved.

    Raises:
        RestyleError: No provider is set up, or it failed.
    """
    # The pipeline imports the speech stack; the Quick Record tab doesn't need it to open.
    from services.speech import dictation_pipeline

    settings = settings_manager.load_all_settings()
    prepared = dictation_pipeline.prepare_text(words, None, settings)
    prompt = dictation_pipeline.compose_cleanup_prompt(
        job=None,
        settings=settings,
        profile=None if is_standard_cleanup(profile) else profile,
        rules=resolve_transcript_cleanup_rules(settings),
        prepared=prepared,
    )
    with TranscriptCleanup(
        provider=resolve_transcript_cleanup_provider(settings),
        model=resolve_transcript_cleanup_model(settings),
        reasoning=resolve_transcript_cleanup_reasoning(settings),
    ) as cleaner:
        if not cleaner.is_available():
            raise RestyleError("Set up an AI cleanup provider in Settings first.")
        cleaned = cleaner.cleanup(prepared.cleanup_input, system_prompt=prompt)
        if cleaner.last_error is not None:
            raise RestyleError("The AI cleanup provider didn't answer. Try again.")
    return dictation_pipeline.finish_text(cleaned, prepared).text
