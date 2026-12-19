"""Recording feedback at live job boundaries, independently of the UI entry point."""

import pytest

from services.audio import audio_player
from services.settings import SettingsKey
from tests import test_automation_r4_cancel_runtime as capture
from tests import test_personalize_s9_audio_player as playback

h = capture.h
app = capture.app


@pytest.fixture
def cues(app):
    played = []
    app.runtime._play_cue = played.append
    return played


def test_success_plays_finish_only_when_transcript_is_ready(app, cues):
    assert app.runtime.start_recording(source="ui")
    assert not app.runtime.start_recording()  # already recording
    app.runtime.stop_recording()
    assert cues == ["start"]
    capture.run_worker(app)
    assert app.ui.stages
    assert cues == ["start", "finish"]
    assert not app.runtime.cancel()
    assert cues == ["start", "finish"]


@pytest.mark.parametrize("stopped", [False, True])
def test_cancel_plays_once_instead_of_finish(app, cues, stopped):
    assert app.runtime.start_recording()
    if stopped:
        app.runtime.stop_recording()
        app.controller.recorder.closed()
    assert app.runtime.cancel()
    assert app.runtime.cancel()
    capture.run_worker(app)
    assert cues == ["start", "cancel"]
    assert not app.ui.stages


def test_disabled_is_silent_and_changes_take_effect_without_restart(app, cues):
    app.settings.save_setting(SettingsKey.RECORDING_SOUNDS, False)
    assert app.runtime.start_recording()
    app.runtime.stop_recording()
    capture.run_worker(app)
    assert app.runtime.start_recording()
    assert app.runtime.cancel()
    assert not cues
    app.controller.recorder.closed()
    app.settings.save_setting(SettingsKey.RECORDING_SOUNDS, True)
    assert app.runtime.start_recording()
    assert cues == ["start"]


def test_no_feedback_for_failed_start_or_file_transcription(app, cues):
    app.controller.recorder.start_recording = lambda: False
    assert not app.runtime.start_recording()
    assert app.runtime._claim_job()
    app.runtime.transcribe_audio_file(app.audio)
    assert app.runtime._claim_job()
    assert app.runtime.cancel()
    assert not cues


def test_empty_transcript_has_no_success_sound(app, cues):
    app.controller.current_backend.transcribe = lambda path: ""
    assert app.runtime.start_recording()
    app.runtime.stop_recording()
    capture.run_worker(app)
    assert cues == ["start"]


def test_meeting_system_audio_does_not_get_dictation_sounds(app, cues):
    app.runtime._meeting_mode = "private"
    for cue in ("start", "finish", "cancel"):
        app.runtime._recording_cue(cue)
    assert not cues


def test_audio_error_never_prevents_paste(app):
    def unavailable(cue):
        raise OSError("Output unavailable")

    app.runtime._play_cue = unavailable
    assert app.runtime.start_recording()
    app.runtime.stop_recording()
    capture.run_worker(app)
    app.paste.assert_called_once()


@pytest.mark.parametrize("cue, ms", [("start", 145), ("finish", 177), ("cancel", 143)])
def test_bundled_cues_play_through_the_output_stream(monkeypatch, cue, ms):
    device = playback.FakeSoundDevice()
    player = audio_player.AudioPlayer(sounddevice=device)
    monkeypatch.setattr(audio_player, "_player", player)
    audio_player.play_recording_cue(cue)
    assert playback._wait(lambda: device.streams and device.streams[0].started)
    assert player.duration == pytest.approx(ms / 1000, abs=0.0001)
    stream = device.streams[0]
    assert not stream.pull(8192)
    assert stream.last.any()
    assert playback._wait(lambda: stream.closed)
