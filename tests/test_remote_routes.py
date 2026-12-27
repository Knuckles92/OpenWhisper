"""Moving a job between this computer and the paired host."""
import pytest

from services.remote_asr import routes
from services.settings import SettingsKey, settings_manager

CAPS = {"text_cleanup": True, "fast_judgments": True, "walkthrough_writeup": True,
        "meeting_ai": True, "speaker_diarization": True}


def _saved(key):
    return key.read(settings_manager.load_all_settings())


def test_dictation_goes_back_to_the_engine_it_left():
    settings_manager.save_model_selection("moonshine")
    settings_manager.save_model_selection("remote")
    settings_manager.save_model_selection("remote")  # saved again: still remembers Moonshine
    assert routes.on_host(routes.DICTATION)
    assert routes.own_engine() == "moonshine"


def test_dictation_has_somewhere_to_go_when_nothing_was_remembered():
    from config import config

    settings_manager.save_setting(SettingsKey.SELECTED_MODEL, "remote")
    assert routes.own_engine() == config.DEFAULT_BACKEND
    settings_manager.save_setting(SettingsKey.REMOTE_ROUTE_PREVIOUS, {"dictation": "not-an-engine"})
    assert routes.own_engine() == config.DEFAULT_BACKEND


def test_the_client_edition_has_no_local_engine_to_go_back_to(monkeypatch):
    monkeypatch.setenv("OPENWHISPER_EDITION", "client")
    settings_manager.save_model_selection("remote")
    assert routes.own_engine() == "api"


def test_an_ai_job_comes_back_to_the_provider_it_left():
    settings_manager.update_settings({
        SettingsKey.TRANSCRIPT_CLEANUP_ENABLED: True,
        SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "ollama",
    })
    routes.move_ai_job(routes.TEXT_CLEANUP, True, CAPS)
    assert routes.on_host(routes.TEXT_CLEANUP) and not routes.runs_here(routes.TEXT_CLEANUP)
    routes.move_ai_job(routes.TEXT_CLEANUP, True, CAPS)  # a repeat must not remember the host
    routes.move_ai_job(routes.TEXT_CLEANUP, False, CAPS)
    assert _saved(SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER) == "ollama"
    assert routes.runs_here(routes.TEXT_CLEANUP)
    assert routes.TEXT_CLEANUP not in _saved(SettingsKey.REMOTE_ROUTE_PREVIOUS)


@pytest.mark.parametrize("job", [routes.TEXT_CLEANUP, routes.FAST_JUDGMENTS, routes.WALKTHROUGH_WRITEUP])
def test_an_ai_job_that_was_off_comes_back_off(job):
    assert not routes.runs_here(job)
    routes.move_ai_job(job, True, CAPS)
    assert routes.on_host(job)
    routes.move_ai_job(job, False, CAPS)
    assert not routes.on_host(job) and not routes.runs_here(job)


def test_moving_back_without_a_memory_turns_it_off_instead_of_guessing():
    settings_manager.update_settings({
        SettingsKey.TRANSCRIPT_CLEANUP_ENABLED: True,
        SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: "remote_host",
    })
    routes.move_ai_job(routes.TEXT_CLEANUP, False, {})
    assert _saved(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED) is False


def test_meeting_ai_moves_only_what_the_host_offers_and_restores_both():
    settings_manager.update_settings({
        SettingsKey.MEETING_AGENT_CORE: "claude_code",
        SettingsKey.MEETING_SPEAKER_ID_BACKEND: "local",
    })
    routes.move_ai_job(routes.MEETING_AI, True, {"meeting_ai": True})
    assert _saved(SettingsKey.MEETING_AGENT_CORE) == "remote_host"
    assert _saved(SettingsKey.MEETING_SPEAKER_ID_BACKEND) == "local"
    routes.move_ai_job(routes.MEETING_AI, False, {})
    assert _saved(SettingsKey.MEETING_AGENT_CORE) == "claude_code"

    routes.move_ai_job(routes.MEETING_AI, True, CAPS)
    assert _saved(SettingsKey.MEETING_SPEAKER_ID_BACKEND) == "remote_host"
    routes.move_ai_job(routes.MEETING_AI, False, {})
    assert (_saved(SettingsKey.MEETING_AGENT_CORE), _saved(SettingsKey.MEETING_SPEAKER_ID_BACKEND)) == (
        "claude_code", "local")


def test_a_job_the_host_does_not_offer_stays_here():
    routes.move_ai_job(routes.MEETING_AI, True, {})
    assert not routes.on_host(routes.MEETING_AI)
