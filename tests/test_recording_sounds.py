"""Recording feedback at live job boundaries, independently of the UI entry point."""

import pytest

from services.audio import audio_devices, audio_player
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


def test_cues_precede_preview_and_processing_without_waiting_for_transcription(app, cues):
    events = []
    app.controller.streaming_runtime.start_streaming_session.side_effect = (
        lambda **kwargs: events.append(("preview", list(cues)))
    )
    app.controller.recording_state_changed.handler = lambda active: events.append((active, list(cues)))
    assert app.runtime.start_recording(source="ui")
    assert not app.runtime.start_recording()  # already recording
    app.runtime.stop_recording()
    app.runtime.stop_recording()  # late key release during post-roll
    assert events == [("preview", ["start"]), (True, ["start"]), (False, ["start", "finish"])]
    assert cues == ["start", "finish"]
    capture.run_worker(app)
    assert app.ui.stages
    assert cues == ["start", "finish"]
    assert not app.runtime.cancel()
    assert cues == ["start", "finish"]


@pytest.mark.parametrize("stopped", [False, True])
def test_cancel_plays_once_and_only_an_explicit_stop_plays_finish(app, cues, stopped):
    assert app.runtime.start_recording()
    if stopped:
        app.runtime.stop_recording()
        app.controller.recorder.closed()
    assert app.runtime.cancel()
    assert app.runtime.cancel()
    capture.run_worker(app)
    assert cues == (["start", "finish", "cancel"] if stopped else ["start", "cancel"])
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


def test_empty_transcript_still_acknowledges_stop(app, cues):
    app.controller.current_backend.transcribe = lambda path: ""
    assert app.runtime.start_recording()
    app.runtime.stop_recording()
    capture.run_worker(app)
    assert cues == ["start", "finish"]


def test_failed_stop_has_no_finish_sound(app, cues):
    assert app.runtime.start_recording()
    app.controller.recorder.stop_recording = lambda: False
    app.runtime.stop_recording()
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
    monkeypatch.setattr(audio_player, "_USE_WASAPI", False)
    device = playback.FakeSoundDevice()
    player = audio_player.AudioPlayer(sounddevice=device)
    monkeypatch.setattr(audio_player, "_player", player)
    audio_player.play_recording_cue(cue)
    assert playback._wait(lambda: device.streams and device.streams[0].started)
    assert player.duration == pytest.approx(ms / 1000, abs=0.0001)
    stream = device.streams[0]
    assert stream.kwargs["latency"] == "low"
    assert stream.kwargs["prime_output_buffers_using_stream_callback"]
    assert not stream.pull(8192)
    assert stream.last.any()
    assert playback._wait(lambda: stream.closed)


class WasapiDevice(playback.FakeSoundDevice):
    def query_hostapis(self):
        return [{"name": "MME", "default_output_device": 1},
                {"name": "Windows WASAPI", "default_output_device": 3}]

    def WasapiSettings(self, **kwargs):
        return kwargs

    def OutputStream(self, **kwargs):
        stream = playback.FakeStream(self)
        stream.kwargs = kwargs
        stream.starts = 0

        def start():
            stream.started = True
            stream.starts += 1

        stream.start = start
        stream.stop = lambda: setattr(stream, "started", False)
        self.streams.append(stream)
        return stream

    def _terminate(self):
        assert all(stream.closed for stream in self.streams)

    def _initialize(self):
        pass


@pytest.fixture
def wasapi(monkeypatch, app):
    device = WasapiDevice()
    player = audio_player.AudioPlayer(sounddevice=device)
    monkeypatch.setattr(audio_player, "_USE_WASAPI", True)
    monkeypatch.setattr(audio_player, "_player", player)
    from services import settings

    monkeypatch.setattr(settings, "settings_manager", app.settings)
    audio_player._cue_samples.cache_clear()
    yield device, player
    player.stop()
    assert player.release_cues()
    audio_player._cue_samples.cache_clear()


def test_warm_output_stays_stopped_between_cues_and_releases_for_refresh(wasapi, monkeypatch):
    device, player = wasapi
    audio_player.warm_recording_cues()
    assert playback._wait(lambda: device.streams)
    stream = device.streams[0]
    assert not stream.started
    assert stream.kwargs["device"] == 3
    assert stream.kwargs["extra_settings"] == {"auto_convert": True}
    assert stream.kwargs["latency"] == "low"
    assert stream.kwargs["prime_output_buffers_using_stream_callback"]
    monkeypatch.setattr(audio_player, "_read_samples", lambda *_: pytest.fail("reloaded a cue"))
    for cue in ("start", "finish", "cancel", "start"):
        audio_player.play_recording_cue(cue)
        assert playback._wait(lambda: stream.started)
        assert not audio_devices.refresh_portaudio(device)
        assert not stream.pull(8192)
        assert stream.last.any()
        assert playback._wait(lambda: not player.is_playing)
        assert not stream.started and not stream.closed
    assert len(device.streams) == 1
    assert audio_devices.open_stream_count(include_cached=False) == 0
    assert audio_devices.refresh_portaudio(device)
    assert stream.closed


def test_cue_replacement_aborts_the_previous_sound(wasapi):
    device, player = wasapi
    audio_player.play_recording_cue("start")
    assert playback._wait(lambda: device.streams and device.streams[0].started)
    stream = device.streams[0]
    assert stream.pull(256)
    audio_player.play_recording_cue("cancel")
    assert playback._wait(lambda: stream.aborted and stream.starts == 2)
    assert not stream.pull(8192)
    assert playback._wait(lambda: not player.is_playing)
    assert len(device.streams) == 1


def test_wasapi_start_failure_falls_back_to_default_output(wasapi):
    device, player = wasapi
    audio_player.warm_recording_cues()
    assert playback._wait(lambda: device.streams)

    def fail():
        raise OSError("device lost")

    device.streams[0].start = fail
    audio_player.play_recording_cue("start")
    assert playback._wait(lambda: len(device.streams) == 2 and device.streams[1].started)
    assert device.streams[0].closed
    fallback = device.streams[1]
    assert "device" not in fallback.kwargs
    assert not fallback.pull(8192)
    assert playback._wait(lambda: fallback.closed and not player.is_playing)


def test_disabled_sounds_skip_preloading(app, wasapi):
    device, player = wasapi
    app.settings.save_setting(SettingsKey.RECORDING_SOUNDS, False)
    audio_player.warm_recording_cues()
    assert not device.streams and not player.is_playing
    assert audio_player._cue_samples.cache_info().currsize == 0
