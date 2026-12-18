"""Quick Record and Meeting Mode sharing one live microphone."""

import threading
import time
import wave
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from meeting.capture_session import MeetingCapture
from meeting.interfaces import CaptureBlock
from services.audio.recorder import AudioRecorder


@pytest.fixture
def live():
    clock = SimpleNamespace(is_paused=False, meeting_time=lambda t: t)
    saved, preview = [], []
    asr = SimpleNamespace(feed_preview=lambda block, t: preview.append(block))
    capture = MeetingCapture(
        None, clock, None, recording=lambda: True, asr=lambda: asr,
        store=lambda: None, on_chunk=Mock(), emit_status=Mock(), emit=Mock(),
    )
    capture.sources = [SimpleNamespace(channel="mic")]
    spool = SimpleNamespace(feed=saved.append)
    return SimpleNamespace(
        capture=capture, clock=clock, saved=saved, preview=preview,
        mic=capture.make_block_router("mic", spool),
        system=capture.make_block_router("loopback", spool),
    )


def block(channel="mic", value=1000):
    return CaptureBlock(channel, np.full(4800, value, np.int16), 48000, time.monotonic())


@pytest.mark.parametrize("private", [True, False])
def test_meeting_and_dictation_audio_are_routed_independently(live, private, tmp_path, monkeypatch):
    path = tmp_path / "quick.wav"
    recorder = AudioRecorder(output_file=str(path))
    monkeypatch.setattr(recorder, "_open_first", Mock(side_effect=AssertionError))
    before, system = block(), block("loopback", 42)
    live.mic(before)
    assert recorder.start_recording(meeting_capture=live.capture, private=private)
    try:
        words = block()
        live.mic(words)
        live.system(system)
        assert recorder.get_recording_duration() == pytest.approx(0.1)
        assert recorder.stop_recording()
        live.mic(block(value=0))
        assert recorder.wait_for_stop_completion()
        assert recorder.save_recording()
        with wave.open(str(path)) as wav:
            samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
            assert np.all(samples[:wav.getframerate() // 10] == 1000)
            assert 42 not in samples
        late = block()
        late.t_mono = words.t_mono
        live.mic(late)
        after = block()
        live.mic(after)
        for output in (live.saved, live.preview):
            assert output[0] is before
            assert output[1].t_mono == words.t_mono
            assert output[1].frames.size == words.frames.size
            assert np.all(output[1].frames == (0 if private else 1000))
            assert output[2] is system
            assert np.all(output[-2].frames == (0 if private else 1000))
            assert output[-1] is after
        recorder._open_first.assert_not_called()
    finally:
        recorder.cleanup()


def test_paused_meeting_stays_paused_and_cancel_detaches(live, tmp_path):
    recorder = AudioRecorder(output_file=str(tmp_path / "quick.wav"))
    live.clock.is_paused = True
    assert recorder.start_recording(meeting_capture=live.capture)
    live.mic(block())
    assert recorder.has_recording_data()
    assert not live.saved and not live.preview
    recorder.cancel_recording()
    assert recorder.wait_for_stop_completion()
    assert not recorder.has_recording_data()
    live.clock.is_paused = False
    words = block()
    live.mic(words)
    assert live.saved == [words]
    recorder.cleanup()


@pytest.mark.parametrize("private", [True, False])
def test_dictation_callback_error_cannot_disrupt_or_expose_meeting_audio(live, private):
    detach = live.capture.subscribe_microphone(Mock(side_effect=ValueError), private=private)
    live.mic(block())
    detach()
    for output in (live.preview, live.saved):
        assert len(output) == 1
        assert np.all(output[0].frames == (0 if private else 1000))


def test_missing_meeting_microphone_never_opens_a_second_input(live, tmp_path):
    live.capture.sources.clear()
    recorder = AudioRecorder(output_file=str(tmp_path / "quick.wav"))
    recorder._open_first = Mock(side_effect=AssertionError)
    assert not recorder.start_recording(meeting_capture=live.capture)
    assert "meeting microphone" in recorder.last_start_error
    recorder._open_first.assert_not_called()
    recorder.cleanup()


def test_private_audio_delivered_late_cannot_enter_next_shared_dictation(live, monkeypatch):
    # Model an input buffered across Cancel and a fresh Start. The second
    # buffer crosses the new start at exactly its midpoint.
    now = SimpleNamespace(value=10.0)
    monkeypatch.setattr("meeting.capture_session.time", SimpleNamespace(monotonic=lambda: now.value))
    first, second = [], []
    close = live.capture.subscribe_microphone(first.append, private=True)
    now.value = 11.0
    close()
    now.value = 11.5
    close = live.capture.subscribe_microphone(second.append, private=False)
    live.mic(CaptureBlock("mic", np.full(4800, 10, np.int16), 48000, 10.5))
    frames = np.repeat(np.array([20, 30], dtype=np.int16), 2400)
    live.mic(CaptureBlock("mic", frames, 48000, 11.45))
    close()
    assert len(second) == 1
    assert second[0].t_mono == pytest.approx(11.5)
    np.testing.assert_array_equal(second[0].frames, frames[2400:])
    assert not live.saved[0].frames.any()
    assert not live.preview[0].frames.any()


def test_stale_detach_cannot_unmute_new_private_recording(live):
    receive = Mock()
    old = live.capture.subscribe_microphone(receive, private=False)
    old()
    close = live.capture.subscribe_microphone(receive, private=True)
    old()
    live.mic(block())
    close()
    assert not live.saved[-1].frames.any()
    receive.assert_called_once()


def test_end_mid_dictation_stops_promptly_and_preserves_partial_audio(live, tmp_path):
    recorder = AudioRecorder(output_file=str(tmp_path / "partial.wav"))
    recorder.error_callback = Mock()
    live.capture.sources[0].stop = Mock()
    try:
        assert recorder.start_recording(meeting_capture=live.capture)
        live.mic(block())
        live.capture.stop()
        assert recorder.wait_for_stop_completion(timeout=0.75)
        assert recorder.last_capture_error
        recorder.error_callback.assert_called_once()
        assert recorder.save_recording(allow_incomplete=True)
        assert live.capture._quick_record is None
    finally:
        recorder.cleanup()


def test_batched_mic_without_adc_clock_cannot_leak_on_cancel(live, monkeypatch):
    from meeting.capture import sd_stream

    now = SimpleNamespace(value=9.0)
    timer = SimpleNamespace(monotonic=lambda: now.value)
    monkeypatch.setattr("meeting.capture_session.time", timer)
    monkeypatch.setattr(sd_stream, "time", timer)
    source = sd_stream.SdCaptureSource("mic", 0, 44100, 1)
    source._active = True
    source._on_block = live.mic
    close = live.capture.subscribe_microphone(Mock(), private=True)
    now.value = 10.0
    close()
    # Windows MME can deliver two 1024-frame buffers together with no ADC
    # clock. Both arrived after Cancel but contain samples from before it.
    now.value += 0.002
    received = []
    close = live.capture.subscribe_microphone(received.append, private=False)
    for i in range(2):
        source._callback(np.full((1024, 1), 900, np.int16), 1024,
                         SimpleNamespace(inputBufferAdcTime=i * 1024 / 44100, currentTime=0), None)
    assert len(live.saved) == len(live.preview) == 2
    assert not any(b.frames.any() for b in live.saved + live.preview)
    assert not received
    now.value += 0.2
    source._callback(np.full((1024, 1), 500, np.int16), 1024, None, None)
    close()
    assert len(received) == 1
    assert np.all(received[0].frames == 500)
    assert np.all(live.saved[-1].frames == 500)


def test_stalled_meeting_mic_never_switches_to_an_independent_input(live, tmp_path, monkeypatch):
    recorder = AudioRecorder(output_file=str(tmp_path / "stalled.wav"))
    recorder._switch_device = Mock(return_value=False)
    monkeypatch.setattr("services.audio.recorder.STALL_AFTER_BLOCKS_S", 0.01)
    try:
        assert recorder.start_recording(meeting_capture=live.capture)
        live.mic(block())
        assert recorder.wait_for_stop_completion(timeout=1)
        assert "lost the meeting microphone" in recorder.last_capture_error
        recorder._switch_device.assert_not_called()
        assert live.capture._quick_record is None
    finally:
        recorder.cleanup()


def test_replacement_microphone_and_rate_change_keep_same_privacy(live, tmp_path):
    recorder = AudioRecorder(output_file=str(tmp_path / "switch.wav"))
    try:
        assert recorder.start_recording(meeting_capture=live.capture)
        live.mic(block())
        replacement = live.capture.make_block_router("mic", SimpleNamespace(feed=live.saved.append))
        replacement(CaptureBlock("mic", np.full(1600, 700, np.int16), 16000, time.monotonic()))
        assert recorder.get_recording_duration() == pytest.approx(0.2)
        assert len(live.saved) == len(live.preview) == 2
        assert all(not b.frames.any() for b in live.saved + live.preview)
        recorder.cancel_recording()
        assert recorder.wait_for_stop_completion()
        replacement(block())
        assert live.saved[-1].frames.any()
    finally:
        recorder.cleanup()


def test_key_release_racing_meeting_end_cannot_turn_lost_capture_into_success(live, tmp_path):
    recorder = AudioRecorder(output_file=str(tmp_path / "interrupted.wav"))
    live.capture.sources[0].stop = Mock()
    watcher = recorder._watch_capture
    release = threading.Event()

    def delayed_watch(stop):
        assert release.wait(3)
        watcher(stop)

    recorder._watch_capture = delayed_watch
    try:
        assert recorder.start_recording(meeting_capture=live.capture)
        live.mic(block())
        live.capture.stop()
        assert recorder.stop_recording()
        release.set()
        assert recorder.wait_for_stop_completion(timeout=2)
        assert recorder.last_capture_error
        assert not recorder.save_recording()
        assert recorder.save_recording(allow_incomplete=True)
    finally:
        release.set()
        recorder.cleanup()


@pytest.mark.parametrize("private", [True, False])
@pytest.mark.parametrize("rate", [16000, 44100, 48000])
def test_finalized_session_wavs_keep_time_and_respect_privacy(live, tmp_path, monkeypatch, private, rate):
    from meeting.capture.spool import SpoolWriter

    # Simulate three seconds with the private/shared interval in the middle.
    now = SimpleNamespace(value=0.0)
    monkeypatch.setattr("meeting.capture_session.time", SimpleNamespace(monotonic=lambda: now.value))
    repo = SimpleNamespace(register_chunk=Mock(return_value=1))
    writers = {
        channel: SpoolWriter("meeting", channel, str(tmp_path), live.clock, repo,
                             on_chunk=Mock(), queue_size=256)
        for channel in ("mic", "loopback")
    }
    routes = {ch: live.capture.make_block_router(ch, writer) for ch, writer in writers.items()}
    received = []
    try:
        for i in range(150):
            now.value = i / 50
            if i == 50:
                detach = live.capture.subscribe_microphone(received.append, private=private)
            if i == 100:
                detach()
            for channel, route in routes.items():
                # Whole tone cycles per block avoid discontinuities at the joins.
                hz = 550 if channel == "mic" else 1100
                samples = np.sin(2 * np.pi * hz * np.arange(rate // 50) / rate)
                route(CaptureBlock(channel, (10000 * samples).astype(np.int16), rate, now.value))
    finally:
        for writer in writers.values():
            writer.flush()
    assert len(received) == 50
    assert all(b.channel == "mic" and b.frames.any() for b in received)
    for channel, writer in writers.items():
        assert not writer.health_error
        with wave.open(str(tmp_path / f"{channel}_session.wav")) as wav:
            sr = wav.getframerate()
            assert wav.getnframes() == sr * 3
            samples = np.frombuffer(wav.readframes(sr * 3), np.int16)
        assert np.max(np.abs(samples[:sr])) > 8000
        assert np.max(np.abs(samples[2 * sr:])) > 8000
        middle = np.max(np.abs(samples[sr + 1000:2 * sr - 1000]))
        if private and channel == "mic":
            assert middle < 10
        else:
            assert middle > 8000
