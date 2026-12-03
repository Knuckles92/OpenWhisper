"""Capture format is separate from the stored PCM format (issue #165)."""
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from meeting.capture import sd_stream
from services import audio_devices
from services.recorder import AudioRecorder


@pytest.mark.parametrize("platform,expected", [
    ("linux", np.float32),
    ("win32", np.int16),
    ("darwin", np.int16),
])
def test_capture_dtype_is_float_only_on_linux(monkeypatch, platform, expected):
    monkeypatch.setattr(audio_devices.sys, "platform", platform)
    assert audio_devices.capture_dtype(np.int16) == np.dtype(expected)


def test_capture_dtype_keeps_a_non_int16_storage_format(monkeypatch):
    monkeypatch.setattr(audio_devices.sys, "platform", "linux")
    assert audio_devices.capture_dtype(np.float32) == np.dtype(np.float32)
    assert audio_devices.capture_dtype(np.int32) == np.dtype(np.int32)


def test_float_block_becomes_clipped_int16():
    block = np.array([[0.0], [0.5], [-0.5], [1.0], [-1.0], [2.0], [-2.0]], np.float32)
    out = audio_devices.to_storage_dtype(block, np.int16)
    assert out.dtype == np.int16
    assert out.shape == block.shape
    assert out.reshape(-1).tolist() == [0, 16384, -16384, 32767, -32768, 32767, -32768]


def test_matching_block_is_copied_unchanged():
    block = np.array([[1], [-2], [3]], np.int16)
    out = audio_devices.to_storage_dtype(block, np.int16)
    assert out.dtype == np.int16
    assert not np.shares_memory(out, block)
    np.testing.assert_array_equal(out, block)


def _time_info():
    return SimpleNamespace(inputBufferAdcTime=0.0, currentTime=0.0)


@pytest.mark.parametrize("platform,expected", [("linux", "float32"), ("win32", "int16")])
def test_recorder_probes_and_opens_with_the_capture_format(monkeypatch, platform, expected):
    monkeypatch.setattr(audio_devices.sys, "platform", platform)
    with patch("services.recorder.sd.InputStream") as stream:
        recorder = AudioRecorder()
        try:
            assert recorder.dtype == np.int16
            assert recorder.capture_dtype.name == expected
            assert recorder.start_recording()
            assert stream.call_args.kwargs["dtype"] == expected
        finally:
            recorder.cancel_recording()
            recorder.cleanup()


def test_recorder_stores_float_capture_as_int16(monkeypatch):
    monkeypatch.setattr(audio_devices.sys, "platform", "linux")
    with patch("services.recorder.sd.InputStream"):
        recorder = AudioRecorder()
        streamed = []
        recorder.set_streaming_callback(streamed.append)
        try:
            assert recorder.start_recording()
            block = np.full((recorder.chunk, recorder.channels), 0.25, np.float32)
            recorder._audio_callback(block, recorder.chunk, _time_info(), None)
            recorder._audio_spool._queue.join()
            stored = np.frombuffer(recorder.read_recorded_bytes(0), dtype=np.int16)
            assert stored.size == recorder.chunk * recorder.channels
            assert set(stored.tolist()) == {8192}
            assert streamed[0].dtype == np.int16
        finally:
            recorder.cancel_recording()
            recorder.cleanup()


def _meeting_blocks(indata, n_channels):
    blocks = []
    source = sd_stream.SdCaptureSource("mic", 1, 44100, n_channels)
    source._active = True
    source._on_block = blocks.append
    source._callback(indata, indata.shape[0], _time_info(), None)
    return blocks


def test_meeting_capture_converts_float_mono_to_int16():
    blocks = _meeting_blocks(np.full((1024, 1), -0.5, np.float32), 1)
    assert blocks[0].frames.dtype == np.int16
    assert blocks[0].frames.shape == (1024,)
    assert set(blocks[0].frames.tolist()) == {-16384}


def test_meeting_capture_downmixes_float_stereo_to_int16():
    indata = np.tile(np.array([[0.5, 0.0]], np.float32), (1024, 1))
    blocks = _meeting_blocks(indata, 2)
    assert blocks[0].frames.dtype == np.int16
    assert set(blocks[0].frames.tolist()) == {8192}


def test_meeting_capture_still_accepts_int16_blocks():
    indata = np.tile(np.array([[1000, 3000]], np.int16), (1024, 1))
    blocks = _meeting_blocks(indata, 2)
    assert set(blocks[0].frames.tolist()) == {2000}
