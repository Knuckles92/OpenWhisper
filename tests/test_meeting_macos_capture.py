"""macOS Meeting Mode capture: ScreenCaptureKit source and permission policy.

These run on every platform. The ScreenCaptureKit bindings are only reachable
on macOS, so the parts that would touch them are exercised through the seams
the source already has -- ``available()`` for the capability gate and
``_decode_mono_int16`` for buffer conversion -- with fakes standing in for
CoreMedia.
"""
import logging
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from meeting.capture.coreaudio_tap import (
    CoreAudioTapLoopbackSource,
    _decode_float32_buffer,
    _macos_version,
)
from meeting.capture.sck_stream import (
    _FIRST_BLOCK_GRACE_S,
    _STALL_TIMEOUT_S,
    ScreenCaptureKitLoopbackSource,
    _decode_mono_int16,
)
from meeting.interfaces import CHANNEL_LOOPBACK
from meeting.platform import (
    reset_stale_system_audio_grant,
    system_audio_permission_granted,
    system_audio_permission_required,
    uses_coreaudio_tap,
)


class FakeCoreMedia:
    """Minimal CoreMedia stand-in returning one canned audio buffer."""

    def __init__(self, samples: np.ndarray, channels: int, flags: int,
                 rate: int = 48000, bits: int = 32):
        self._samples = samples.astype(np.float32)
        self._asbd = (float(rate), 1819304813, flags, 4, 1, 4, channels, bits, 0)

    def CMSampleBufferGetFormatDescription(self, buf):
        return object()

    def CMAudioFormatDescriptionGetStreamBasicDescription(self, fmt):
        return self._asbd

    def CMSampleBufferGetDataBuffer(self, buf):
        return object()

    def CMBlockBufferGetDataLength(self, block):
        return self._samples.nbytes

    def CMBlockBufferCopyDataBytes(self, block, offset, length, _dest):
        return 0, self._samples.tobytes()


class TestDecodeAudioBuffer(unittest.TestCase):
    """ScreenCaptureKit delivers planar float32; the layout must be honoured."""

    NON_INTERLEAVED = 41  # float | packed | non-interleaved
    INTERLEAVED = 9  # float | packed

    def _decode(self, fake):
        with patch.dict(sys.modules, {"CoreMedia": fake}):
            return _decode_mono_int16(object())

    def test_planar_stereo_averages_channel_planes(self):
        # Channel-major: four frames of 1.0 then four of -1.0 average to zero.
        samples = np.concatenate([np.ones(4), -np.ones(4)])
        frames, rate = self._decode(
            FakeCoreMedia(samples, channels=2, flags=self.NON_INTERLEAVED)
        )
        self.assertEqual(rate, 48000)
        self.assertEqual(frames.dtype, np.int16)
        self.assertEqual(frames.size, 4)
        np.testing.assert_array_equal(frames, np.zeros(4, dtype=np.int16))

    def test_interleaved_stereo_averages_frame_pairs(self):
        # Frame-major: the same bytes read as L/R pairs never cancel out.
        samples = np.concatenate([np.ones(4), -np.ones(4)])
        frames, _ = self._decode(
            FakeCoreMedia(samples, channels=2, flags=self.INTERLEAVED)
        )
        self.assertEqual(frames.size, 4)
        np.testing.assert_array_equal(
            frames, np.array([32767, 32767, -32767, -32767], dtype=np.int16)
        )

    def test_full_scale_does_not_wrap(self):
        frames, _ = self._decode(
            FakeCoreMedia(np.array([1.0, -1.0, 2.0, -2.0]), channels=1,
                          flags=self.INTERLEAVED)
        )
        self.assertEqual(frames.dtype, np.int16)
        self.assertTrue((frames >= -32768).all() and (frames <= 32767).all())

    def test_odd_tail_is_dropped_rather_than_reshaped(self):
        frames, _ = self._decode(
            FakeCoreMedia(np.ones(5), channels=2, flags=self.NON_INTERLEAVED)
        )
        self.assertEqual(frames.size, 2)

    def test_non_float_depth_is_refused(self):
        self.assertIsNone(self._decode(
            FakeCoreMedia(np.ones(4), channels=1, flags=self.INTERLEAVED,
                          bits=16)
        ))

    def test_empty_buffer_is_refused(self):
        self.assertIsNone(self._decode(
            FakeCoreMedia(np.array([]), channels=1, flags=self.INTERLEAVED)
        ))


class TestAvailability(unittest.TestCase):
    def test_unavailable_off_macos(self):
        with patch("meeting.capture.sck_stream.sys.platform", "win32"):
            self.assertFalse(ScreenCaptureKitLoopbackSource.available())
        with patch("meeting.capture.sck_stream.sys.platform", "linux"):
            self.assertFalse(ScreenCaptureKitLoopbackSource.available())

    def test_unavailable_before_macos_13(self):
        with patch("meeting.capture.sck_stream.sys.platform", "darwin"), \
                patch("meeting.capture.sck_stream._macos_major", return_value=12):
            self.assertFalse(ScreenCaptureKitLoopbackSource.available())

    @unittest.skipUnless(sys.platform == "darwin", "needs the macOS bindings")
    def test_availability_tracks_the_permission_preflight(self):
        with patch("Quartz.CGPreflightScreenCaptureAccess", return_value=False):
            self.assertFalse(ScreenCaptureKitLoopbackSource.available())
        with patch("Quartz.CGPreflightScreenCaptureAccess", return_value=True):
            self.assertTrue(ScreenCaptureKitLoopbackSource.available())


class TestSourceContract(unittest.TestCase):
    """The engine and its watchdog rely on this surface, not on the protocol."""

    def setUp(self):
        self.source = ScreenCaptureKitLoopbackSource()

    def test_reports_the_loopback_channel(self):
        self.assertEqual(self.source.channel, CHANNEL_LOOPBACK)

    def test_device_id_is_not_an_int(self):
        # An int device_id routes the watchdog into index comparison against
        # a WASAPI probe that never returns anything on macOS.
        self.assertNotIsInstance(self.source.device_id, int)

    def test_default_device_never_changes(self):
        # ScreenCaptureKit captures the OS mix and follows the default output
        # itself, so the watchdog must not restart it on a device change.
        self.assertTrue(self.source.is_default_device_current())

    def test_inactive_before_start(self):
        self.assertFalse(self.source.is_active())

    def test_active_during_the_first_block_grace_period(self):
        self.source._started = True
        self.source._stream = object()
        self.source._start_mono = time.monotonic()
        self.assertTrue(self.source.is_active())

    def test_dead_when_no_first_block_arrives(self):
        self.source._started = True
        self.source._stream = object()
        self.source._start_mono = time.monotonic() - _FIRST_BLOCK_GRACE_S - 1.0
        self.assertFalse(self.source.is_active())

    def test_dead_when_the_stream_stalls(self):
        # ScreenCaptureKit emits buffers through silence, so a gap is a fault
        # rather than a quiet room -- the silent-recording failure mode.
        self.source._started = True
        self.source._stream = object()
        self.source._last_block_mono = time.monotonic() - _STALL_TIMEOUT_S - 1.0
        self.assertFalse(self.source.is_active())

    def test_active_while_blocks_keep_arriving(self):
        self.source._started = True
        self.source._stream = object()
        self.source._last_block_mono = time.monotonic()
        self.assertTrue(self.source.is_active())

    def test_start_failure_leaves_the_source_inactive(self):
        # The engine falls through to a mic-only meeting on a False here, so
        # a raise would turn a missing permission into a failed start.
        with patch.object(ScreenCaptureKitLoopbackSource, "_start_stream",
                          side_effect=RuntimeError("no permission")):
            self.source.start(lambda block: None)
        self.assertFalse(self.source.is_active())


class TestEngineFallbackChain(unittest.TestCase):
    """``start_fallback_loopback`` picks a backend without a platform switch.

    Each backend rules itself out through ``available()``, so the engine can
    keep one ordered list instead of branching on ``sys.platform``.
    """

    def _engine(self, started):
        from meeting.capture_session import FailureLog, MeetingCapture

        engine = SimpleNamespace(sources=[], _failures=FailureLog(logging.getLogger(__name__)))
        engine.start_source = (
            lambda source, reuse_spool=False: (started.append(source), True)[1]
        )
        engine.start_fallback_loopback = (
            MeetingCapture.start_fallback_loopback.__get__(engine)
        )
        return engine

    def _run(self, sck_available, soundcard_available, started=None, *, tap_available=False):
        started = started if started is not None else []
        with patch.object(CoreAudioTapLoopbackSource, "available",
                          return_value=tap_available), \
                patch.object(ScreenCaptureKitLoopbackSource, "available",
                             return_value=sck_available), \
                patch("meeting.capture.soundcard_stream."
                      "SoundcardLoopbackSource.available",
                      return_value=soundcard_available):
            return self._engine(started).start_fallback_loopback(), started

    def test_coreaudio_tap_is_preferred_over_screencapturekit_when_available(self):
        ok, started = self._run(
            sck_available=True, soundcard_available=True, tap_available=True
        )
        self.assertTrue(ok)
        self.assertEqual(len(started), 1)
        self.assertIsInstance(started[0], CoreAudioTapLoopbackSource)

    def test_screencapturekit_is_preferred_when_available(self):
        ok, started = self._run(sck_available=True, soundcard_available=True)
        self.assertTrue(ok)
        self.assertEqual(len(started), 1)
        self.assertIsInstance(started[0], ScreenCaptureKitLoopbackSource)

    def test_soundcard_is_used_when_screencapturekit_is_not(self):
        ok, started = self._run(sck_available=False, soundcard_available=True)
        self.assertTrue(ok)
        self.assertEqual(len(started), 1)
        self.assertNotIsInstance(started[0], ScreenCaptureKitLoopbackSource)

    def test_no_backend_degrades_instead_of_raising(self):
        ok, started = self._run(sck_available=False, soundcard_available=False)
        self.assertFalse(ok)
        self.assertEqual(started, [])

    def test_a_raising_backend_does_not_block_the_next_one(self):
        from meeting.capture_session import FailureLog, MeetingCapture

        started = []
        engine = SimpleNamespace(sources=[], _failures=FailureLog(logging.getLogger(__name__)))
        engine.start_source = (
            lambda source, reuse_spool=False: (started.append(source), True)[1]
        )
        engine.start_fallback_loopback = (
            MeetingCapture.start_fallback_loopback.__get__(engine)
        )
        with patch.object(CoreAudioTapLoopbackSource, "available",
                          side_effect=RuntimeError("tap probe failed")), \
                patch.object(ScreenCaptureKitLoopbackSource, "available",
                             side_effect=RuntimeError("bindings exploded")), \
                patch("meeting.capture.soundcard_stream."
                      "SoundcardLoopbackSource.available", return_value=True):
            self.assertTrue(engine.start_fallback_loopback())
        self.assertEqual(len(started), 1)


class TestCoreAudioTapSource(unittest.TestCase):
    def test_macos_version_parsing(self):
        self.assertEqual(_macos_version("14.2"), (14, 2))
        self.assertEqual(_macos_version("14.1.2"), (14, 1))
        self.assertEqual(_macos_version("26.7.3"), (26, 7))
        self.assertEqual(_macos_version(""), (0, 0))

    def test_unavailable_off_macos_or_before_14_2(self):
        with patch("meeting.capture.coreaudio_tap.sys.platform", "win32"):
            self.assertFalse(CoreAudioTapLoopbackSource.available())
        with patch("meeting.capture.coreaudio_tap.sys.platform", "darwin"), \
                patch("meeting.capture.coreaudio_tap._macos_version", return_value=(14, 1)):
            self.assertFalse(CoreAudioTapLoopbackSource.available())

    def test_decode_float32_mono_and_stereo(self):
        mono = np.array([0.5, -0.5, 2.0, -2.0], dtype=np.float32)
        frames = _decode_float32_buffer(mono.tobytes(), channels=1, non_interleaved=False)
        self.assertEqual(frames.dtype, np.int16)
        self.assertTrue((frames >= -32768).all() and (frames <= 32767).all())

        interleaved = np.array([1.0, -1.0, 0.5, 0.5], dtype=np.float32)
        frames = _decode_float32_buffer(interleaved.tobytes(), channels=2, non_interleaved=False)
        np.testing.assert_array_equal(frames, np.array([0, 16383], dtype=np.int16))

        planar = np.array([1.0, 1.0, -1.0, -1.0], dtype=np.float32)
        frames = _decode_float32_buffer(planar.tobytes(), channels=2, non_interleaved=True)
        np.testing.assert_array_equal(frames, np.array([0, 0], dtype=np.int16))

    def test_contract_and_start_failure_degradation(self):
        source = CoreAudioTapLoopbackSource()
        self.assertEqual(source.channel, CHANNEL_LOOPBACK)
        self.assertNotIsInstance(source.device_id, int)
        self.assertTrue(source.is_default_device_current())
        self.assertFalse(source.is_active())
        with patch.object(CoreAudioTapLoopbackSource, "_start_tap",
                          side_effect=RuntimeError("no audio")):
            source.start(lambda _block: None)
        self.assertFalse(source.is_active())

    def test_reset_stale_system_audio_grant_skips_dev_and_resets_frozen(self):
        with patch("meeting.platform.sys.platform", "darwin"), \
                patch("services.input.accessibility_grant._frozen_bundle_id", return_value=""), \
                patch("meeting.platform.subprocess.run") as run:
            self.assertFalse(reset_stale_system_audio_grant())
            run.assert_not_called()
        with patch("meeting.platform.sys.platform", "darwin"), \
                patch("services.input.accessibility_grant._frozen_bundle_id",
                      return_value="tech.fiorilabs.openwhisper"), \
                patch("meeting.platform.uses_coreaudio_tap", return_value=True), \
                patch("meeting.platform.subprocess.run",
                      return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as run:
            self.assertTrue(reset_stale_system_audio_grant())
            self.assertEqual(
                run.call_args.args[0],
                ["/usr/bin/tccutil", "reset", "AudioCapture", "tech.fiorilabs.openwhisper"],
            )
        with patch("meeting.platform.sys.platform", "win32"):
            self.assertFalse(uses_coreaudio_tap())

    def test_io_callback_respects_host_time_valid_flag(self):
        import ctypes
        from meeting.capture.coreaudio_tap import (
            _AudioBuffer,
            _AudioBufferList,
            _AudioTimeStamp,
            _K_AUDIO_TIME_STAMP_HOST_TIME_VALID,
        )

        delivered = []
        source = CoreAudioTapLoopbackSource()
        source._started = True
        source._samplerate = 48000
        source._channels = 1
        source._timebase_scale = 1e-9
        source._on_block = delivered.append

        pcm = (ctypes.c_float * 4)(0.25, -0.25, 0.5, -0.5)
        buf_list = _AudioBufferList()
        buf_list.mNumberBuffers = 1
        buf_list.mBuffers[0] = _AudioBuffer(
            mNumberChannels=1,
            mDataByteSize=ctypes.sizeof(pcm),
            mData=ctypes.cast(pcm, ctypes.c_void_p),
        )

        # Invalid mFlags must fall back to time.monotonic() instead of mHostTime.
        invalid_ts = _AudioTimeStamp(mHostTime=123_000_000_000, mFlags=0)
        with patch("meeting.capture.coreaudio_tap.time.monotonic", return_value=500.0):
            source._io_callback(
                0, None, ctypes.pointer(buf_list), ctypes.pointer(invalid_ts), None, None, None
            )
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0].t_mono, 500.0)

        # Valid mFlags uses mHostTime * timebase_scale.
        valid_ts = _AudioTimeStamp(
            mHostTime=123_000_000_000, mFlags=_K_AUDIO_TIME_STAMP_HOST_TIME_VALID
        )
        with patch("meeting.capture.coreaudio_tap.time.monotonic", return_value=500.0):
            source._io_callback(
                0, None, ctypes.pointer(buf_list), ctypes.pointer(valid_ts), None, None, None
            )
        self.assertEqual(len(delivered), 2)
        self.assertAlmostEqual(delivered[1].t_mono, 123.0, places=6)

    def test_first_block_grace_starts_after_create_io_proc(self):
        # Blocking in AudioDeviceCreateIOProcID while macOS 15 shows the TCC
        # prompt must not consume the first-block grace window.
        source = CoreAudioTapLoopbackSource()
        now = [100.0]

        def slow_start_tap():
            now[0] = 110.0  # 10s spent waiting for user to click Allow
            source._agg_id = 42
            source._start_mono = now[0]
            source._started = True

        with patch("meeting.capture.coreaudio_tap.time.monotonic", side_effect=lambda: now[0]), \
                patch.object(source, "_start_tap", side_effect=slow_start_tap):
            source.start(lambda _block: None)
            self.assertTrue(source.is_active())


class TestPermissionPolicy(unittest.TestCase):
    def test_only_macos_requires_a_grant(self):
        self.assertTrue(system_audio_permission_required("darwin"))
        self.assertFalse(system_audio_permission_required("win32"))
        self.assertFalse(system_audio_permission_required("linux"))

    def test_granted_off_macos_where_no_grant_applies(self):
        with patch("meeting.platform.sys.platform", "win32"):
            self.assertTrue(system_audio_permission_granted())

    @unittest.skipUnless(sys.platform == "darwin", "needs the macOS bindings")
    def test_preflight_result_is_passed_through(self):
        with patch("Quartz.CGPreflightScreenCaptureAccess", return_value=True):
            self.assertTrue(system_audio_permission_granted())
        with patch("Quartz.CGPreflightScreenCaptureAccess", return_value=False):
            self.assertFalse(system_audio_permission_granted())


if __name__ == "__main__":
    unittest.main()
