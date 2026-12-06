"""System-audio capture for Meeting Mode on macOS 14.2+, via Core Audio Process Taps.

Unlike ScreenCaptureKit, Core Audio Process Taps (``AudioHardwareCreateProcessTap``
+ ``CATapDescription``) capture system audio directly through Core Audio without
opening a dummy video stream or requiring full Screen Recording permission. macOS
instead gates taps behind the lighter "System Audio Recording Only" grant backed by
``NSAudioCaptureUsageDescription`` in ``Info.plist``, which takes effect immediately
without restarting the app.

Key runtime details verified on macOS 14.2+ / 15 / 26:

* ``CATapDescription`` lives in ``CoreAudio.framework`` and is looked up through
  PyObjC's Objective-C runtime once ``CoreAudio.framework`` is loaded, so no extra
  PyObjC wrapper package is required.
* ``AudioHardwareCreateProcessTap`` takes the Objective-C pointer
  (``objc.pyobjc_id(desc)``) and returns a tap ``AudioObjectID`` whose UUID is
  mounted into a private aggregate device (``AudioHardwareCreateAggregateDevice``)
  with ``tapautostart=True``.
* ``AudioDeviceCreateIOProcID`` delivers float32 PCM buffers on a Core Audio IO
  thread with ``AudioTimeStamp.mHostTime`` in mach absolute time, which matches
  ``time.monotonic()`` via ``mach_timebase_info`` so loopback stays in sync with
  the PortAudio microphone.
* When the user has denied System Audio Recording, macOS still returns ``noErr``
  and streams silence (zeros) rather than failing creation. The Meeting Setup
  audio check detects silence via its test tone and walks the user to System
  Settings if needed.
* Everything is imported lazily so this module imports cleanly on non-macOS
  platforms.
"""
from __future__ import annotations

import ctypes
import logging
import os
import platform
import sys
import threading
import time
import uuid
from typing import Callable, Optional, Tuple

import numpy as np

from meeting.interfaces import CHANNEL_LOOPBACK, CaptureBlock

logger = logging.getLogger(__name__)

#: Minimum macOS version supporting Core Audio Process Taps (macOS 14.2 Sonoma).
MIN_MACOS_VERSION: Tuple[int, int] = (14, 2)

#: Fallback sample rate when the tap format query does not report one.
DEFAULT_SAMPLERATE = 48000

#: ``kAudioFormatFlagIsNonInterleaved``.
_NON_INTERLEAVED_FLAG = 1 << 5

#: ``kAudioObjectSystemObject``.
_K_AUDIO_OBJECT_SYSTEM_OBJECT = 1
_K_AUDIO_OBJECT_PROPERTY_SCOPE_GLOBAL = 0x676C6F62  # 'glob'
_K_AUDIO_OBJECT_PROPERTY_ELEMENT_MAIN = 0
_K_AUDIO_HARDWARE_PROPERTY_TRANSLATE_PID_TO_PROCESS_OBJECT = 0x69643270  # 'id2p'
_K_AUDIO_TAP_PROPERTY_FORMAT = 0x74666D74  # 'tfmt'
_K_AUDIO_DEVICE_PROPERTY_STREAM_FORMAT = 0x73666D74  # 'sfmt'
_K_AUDIO_DEVICE_PROPERTY_SCOPE_INPUT = 0x696E7074  # 'inpt'

#: ``kAudioTimeStampHostTimeValid``.
_K_AUDIO_TIME_STAMP_HOST_TIME_VALID = 0x02

#: ``CATapUnmuted`` (tap does not silence speakers/headphones).
_CA_TAP_UNMUTED = 0

#: How long a freshly started tap may go without delivering its first buffer.
_FIRST_BLOCK_GRACE_S = 3.0

#: How long a running tap may go without delivering a buffer before it is dead.
_STALL_TIMEOUT_S = 3.0

#: Full tracebacks are logged for at most this many callback errors.
_MAX_LOGGED_CALLBACK_ERRORS = 5

_COREAUDIO_PATH = "/System/Library/Frameworks/CoreAudio.framework/CoreAudio"
_LIBSYSTEM_PATH = "/usr/lib/libSystem.B.dylib"


class _AudioObjectPropertyAddress(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


class _AudioStreamBasicDescription(ctypes.Structure):
    _fields_ = [
        ("mSampleRate", ctypes.c_double),
        ("mFormatID", ctypes.c_uint32),
        ("mFormatFlags", ctypes.c_uint32),
        ("mBytesPerPacket", ctypes.c_uint32),
        ("mFramesPerPacket", ctypes.c_uint32),
        ("mBytesPerFrame", ctypes.c_uint32),
        ("mChannelsPerFrame", ctypes.c_uint32),
        ("mBitsPerChannel", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


class _AudioBuffer(ctypes.Structure):
    _fields_ = [
        ("mNumberChannels", ctypes.c_uint32),
        ("mDataByteSize", ctypes.c_uint32),
        ("mData", ctypes.c_void_p),
    ]


class _AudioBufferList(ctypes.Structure):
    _fields_ = [
        ("mNumberBuffers", ctypes.c_uint32),
        ("mBuffers", _AudioBuffer * 1),
    ]


class _SMPTETime(ctypes.Structure):
    _fields_ = [
        ("mSubframes", ctypes.c_int16),
        ("mSubframeDivisor", ctypes.c_int16),
        ("mCounter", ctypes.c_uint32),
        ("mType", ctypes.c_uint32),
        ("mFlags", ctypes.c_uint32),
        ("mHours", ctypes.c_int16),
        ("mMinutes", ctypes.c_int16),
        ("mSeconds", ctypes.c_int16),
        ("mFrames", ctypes.c_int16),
    ]


class _AudioTimeStamp(ctypes.Structure):
    _fields_ = [
        ("mSampleTime", ctypes.c_double),
        ("mHostTime", ctypes.c_uint64),
        ("mRateScalar", ctypes.c_double),
        ("mWordClockTime", ctypes.c_uint64),
        ("mSMPTETime", _SMPTETime),
        ("mFlags", ctypes.c_uint32),
        ("mReserved", ctypes.c_uint32),
    ]


class _MachTimebaseInfo(ctypes.Structure):
    _fields_ = [
        ("numer", ctypes.c_uint32),
        ("denom", ctypes.c_uint32),
    ]


_IO_PROC_TYPE = ctypes.CFUNCTYPE(
    ctypes.c_int32,
    ctypes.c_uint32,
    ctypes.POINTER(_AudioTimeStamp),
    ctypes.POINTER(_AudioBufferList),
    ctypes.POINTER(_AudioTimeStamp),
    ctypes.POINTER(_AudioBufferList),
    ctypes.POINTER(_AudioTimeStamp),
    ctypes.c_void_p,
)

_TIMEBASE_LOCK = threading.Lock()
_TIMEBASE_SCALE: Optional[float] = None
_CA_LOCK = threading.Lock()
_CA_LIB: Optional[ctypes.CDLL] = None


def _macos_version(release: Optional[str] = None) -> Tuple[int, int]:
    """Return ``(major, minor)`` macOS version, or ``(0, 0)`` if unknown."""
    raw = release if release is not None else platform.mac_ver()[0]
    if not raw:
        return (0, 0)
    parts = raw.split(".")
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        return (major, minor)
    except ValueError:
        return (0, 0)


def _host_time_scale() -> float:
    """Seconds per mach_absolute_time tick."""
    global _TIMEBASE_SCALE
    if _TIMEBASE_SCALE is not None:
        return _TIMEBASE_SCALE
    with _TIMEBASE_LOCK:
        if _TIMEBASE_SCALE is not None:
            return _TIMEBASE_SCALE
        lib = ctypes.CDLL(_LIBSYSTEM_PATH)
        info = _MachTimebaseInfo()
        lib.mach_timebase_info(ctypes.byref(info))
        denom = info.denom or 1
        _TIMEBASE_SCALE = (info.numer / denom) / 1e9
        return _TIMEBASE_SCALE


def _load_coreaudio() -> Optional[ctypes.CDLL]:
    """Load CoreAudio.framework and bind process-tap C symbols once."""
    global _CA_LIB
    if _CA_LIB is not None:
        return _CA_LIB
    with _CA_LOCK:
        if _CA_LIB is not None:
            return _CA_LIB
        ca = ctypes.CDLL(_COREAUDIO_PATH)
        if not hasattr(ca, "AudioHardwareCreateProcessTap"):
            return None

        ca.AudioHardwareCreateProcessTap.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        ca.AudioHardwareCreateProcessTap.restype = ctypes.c_int32

        ca.AudioHardwareDestroyProcessTap.argtypes = [ctypes.c_uint32]
        ca.AudioHardwareDestroyProcessTap.restype = ctypes.c_int32

        ca.AudioHardwareCreateAggregateDevice.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        ca.AudioHardwareCreateAggregateDevice.restype = ctypes.c_int32

        ca.AudioHardwareDestroyAggregateDevice.argtypes = [ctypes.c_uint32]
        ca.AudioHardwareDestroyAggregateDevice.restype = ctypes.c_int32

        ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        ca.AudioObjectGetPropertyData.restype = ctypes.c_int32

        ca.AudioDeviceCreateIOProcID.argtypes = [
            ctypes.c_uint32,
            _IO_PROC_TYPE,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        ca.AudioDeviceCreateIOProcID.restype = ctypes.c_int32

        ca.AudioDeviceDestroyIOProcID.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        ca.AudioDeviceDestroyIOProcID.restype = ctypes.c_int32

        ca.AudioDeviceStart.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        ca.AudioDeviceStart.restype = ctypes.c_int32

        ca.AudioDeviceStop.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        ca.AudioDeviceStop.restype = ctypes.c_int32

        _CA_LIB = ca
        return _CA_LIB


def _decode_float32_buffer(
    raw: bytes, channels: int, non_interleaved: bool
) -> Optional[np.ndarray]:
    """Decode one float32 LPCM buffer into mono int16 frames."""
    if not raw:
        return None
    usable_bytes = (len(raw) // 4) * 4
    if usable_bytes == 0:
        return None
    samples = np.frombuffer(raw[:usable_bytes], dtype=np.float32)
    if channels > 1:
        usable = (samples.size // channels) * channels
        if usable == 0:
            return None
        samples = samples[:usable]
        if non_interleaved:
            samples = samples.reshape(channels, -1).mean(axis=0)
        else:
            samples = samples.reshape(-1, channels).mean(axis=1)
    if samples.size == 0:
        return None
    return np.clip(samples * 32767.0, -32768.0, 32767.0).astype(np.int16)


def _decode_buffer_list(
    buffer_list_ptr, *, channels: int, non_interleaved: bool
) -> Optional[np.ndarray]:
    """Extract mono int16 samples from a Core Audio ``AudioBufferList*``."""
    if not buffer_list_ptr:
        return None
    n_buffers = int(buffer_list_ptr.contents.mNumberBuffers)
    if n_buffers <= 0:
        return None

    # Single buffer (mono or interleaved multi-channel).
    if n_buffers == 1:
        buf = buffer_list_ptr.contents.mBuffers[0]
        if not buf.mData or buf.mDataByteSize == 0:
            return None
        buf_channels = int(buf.mNumberChannels) or channels or 1
        raw = ctypes.string_at(buf.mData, int(buf.mDataByteSize))
        return _decode_float32_buffer(raw, buf_channels, non_interleaved)

    # Multi-buffer planar layout: average across all buffers.
    base_addr = ctypes.addressof(buffer_list_ptr.contents.mBuffers)
    buf_array = (_AudioBuffer * n_buffers).from_address(base_addr)
    planes = []
    min_len = None
    for i in range(n_buffers):
        buf = buf_array[i]
        if not buf.mData or buf.mDataByteSize < 4:
            continue
        usable = (int(buf.mDataByteSize) // 4) * 4
        raw = ctypes.string_at(buf.mData, usable)
        plane = np.frombuffer(raw, dtype=np.float32)
        if plane.size == 0:
            continue
        planes.append(plane)
        min_len = plane.size if min_len is None else min(min_len, plane.size)
    if not planes or not min_len:
        return None
    mixed = np.mean([p[:min_len] for p in planes], axis=0)
    return np.clip(mixed * 32767.0, -32768.0, 32767.0).astype(np.int16)


def _translate_pid_to_process_object(ca: ctypes.CDLL, pid: int) -> Optional[int]:
    """Translate a POSIX PID into its Core Audio process ``AudioObjectID``."""
    pid_val = ctypes.c_int32(int(pid))
    proc_obj = ctypes.c_uint32(0)
    size = ctypes.c_uint32(ctypes.sizeof(proc_obj))
    addr = _AudioObjectPropertyAddress(
        _K_AUDIO_HARDWARE_PROPERTY_TRANSLATE_PID_TO_PROCESS_OBJECT,
        _K_AUDIO_OBJECT_PROPERTY_SCOPE_GLOBAL,
        _K_AUDIO_OBJECT_PROPERTY_ELEMENT_MAIN,
    )
    status = ca.AudioObjectGetPropertyData(
        _K_AUDIO_OBJECT_SYSTEM_OBJECT,
        ctypes.byref(addr),
        ctypes.sizeof(pid_val),
        ctypes.byref(pid_val),
        ctypes.byref(size),
        ctypes.byref(proc_obj),
    )
    if status == 0 and proc_obj.value:
        return int(proc_obj.value)
    return None


def _query_asbd(
    ca: ctypes.CDLL, obj_id: int, selector: int, scope: int
) -> Optional[_AudioStreamBasicDescription]:
    asbd = _AudioStreamBasicDescription()
    addr = _AudioObjectPropertyAddress(
        selector, scope, _K_AUDIO_OBJECT_PROPERTY_ELEMENT_MAIN
    )
    size = ctypes.c_uint32(ctypes.sizeof(asbd))
    status = ca.AudioObjectGetPropertyData(
        obj_id, ctypes.byref(addr), 0, None, ctypes.byref(size), ctypes.byref(asbd)
    )
    return asbd if status == 0 else None


class CoreAudioTapLoopbackSource:
    """Loopback ``CaptureSource`` backed by Core Audio Process Taps (macOS 14.2+)."""

    def __init__(self, *, include_app_audio: bool = False) -> None:
        self._include_app_audio = include_app_audio
        self.channel = CHANNEL_LOOPBACK
        self.device_id = "coreaudio-process-tap"
        self._on_block: Optional[Callable[[CaptureBlock], None]] = None
        self._ca: Optional[ctypes.CDLL] = None
        self._tap_desc = None
        self._agg_dict = None
        self._tap_id: int = 0
        self._agg_id: int = 0
        self._io_proc_id = ctypes.c_void_p()
        self._io_proc_cb = None
        self._samplerate: int = DEFAULT_SAMPLERATE
        self._channels: int = 1
        self._non_interleaved: bool = False
        self._timebase_scale: float = 0.0
        self._started = False
        self._start_mono = 0.0
        self._last_block_mono = 0.0
        self._callback_errors = 0
        self._logged_first_block = False

    @staticmethod
    def available() -> bool:
        """True when Core Audio Process Taps are supported on this macOS host."""
        if sys.platform != "darwin":
            return False
        version = _macos_version()
        if version < MIN_MACOS_VERSION:
            return False
        try:
            ca = _load_coreaudio()
            if ca is None:
                return False
            import objc
            from Foundation import NSDictionary  # noqa: F401

            return objc.lookUpClass("CATapDescription") is not None
        except Exception as exc:
            logger.debug("Core Audio Process Tap unavailable: %s", exc)
            return False

    def start(self, on_block: Callable[[CaptureBlock], None]) -> None:
        """Start system-audio capture via a Core Audio process tap.

        Never raises: a failure leaves ``is_active()`` False so callers can fall
        back to ScreenCaptureKit or a mic-only meeting.
        """
        if self._started or self._agg_id:
            logger.warning("Core Audio process tap already running")
            return
        self._on_block = on_block
        self._callback_errors = 0
        self._logged_first_block = False
        self._last_block_mono = 0.0
        self._start_mono = 0.0
        try:
            self._start_tap()
        except Exception:
            logger.exception("Core Audio process tap failed to start")
            self._started = False
            self._release()

    def _start_tap(self) -> None:
        import objc
        from Foundation import NSDictionary, NSNumber

        ca = _load_coreaudio()
        if ca is None:
            logger.warning("Core Audio Process Tap symbols unavailable")
            return
        self._ca = ca
        self._timebase_scale = _host_time_scale()

        exclude = []
        if not self._include_app_audio:
            proc_obj = _translate_pid_to_process_object(ca, os.getpid())
            if proc_obj is not None:
                exclude.append(NSNumber.numberWithUnsignedInt_(proc_obj))

        tap_cls = objc.lookUpClass("CATapDescription")
        desc = tap_cls.alloc().initMonoGlobalTapButExcludeProcesses_(exclude)
        if desc is None:
            logger.error("Could not allocate CATapDescription")
            return
        desc.setPrivate_(True)
        desc.setMuteBehavior_(_CA_TAP_UNMUTED)
        desc.setName_("OpenWhisper System Audio")
        self._tap_desc = desc

        tap_id = ctypes.c_uint32(0)
        status = ca.AudioHardwareCreateProcessTap(
            ctypes.c_void_p(objc.pyobjc_id(desc)),
            ctypes.byref(tap_id),
        )
        if status != 0 or not tap_id.value:
            logger.error(
                "AudioHardwareCreateProcessTap failed (OSStatus=%d)", status
            )
            self._release()
            return
        self._tap_id = int(tap_id.value)

        asbd = _query_asbd(
            ca,
            self._tap_id,
            _K_AUDIO_TAP_PROPERTY_FORMAT,
            _K_AUDIO_OBJECT_PROPERTY_SCOPE_GLOBAL,
        )
        if asbd is not None and asbd.mSampleRate > 0:
            self._samplerate = int(round(asbd.mSampleRate))
            self._channels = int(asbd.mChannelsPerFrame) or 1
            self._non_interleaved = bool(asbd.mFormatFlags & _NON_INTERLEAVED_FLAG)
        else:
            self._samplerate = DEFAULT_SAMPLERATE
            self._channels = 1
            self._non_interleaved = False

        tap_uid = str(desc.UUID().UUIDString())
        agg_dict = NSDictionary.dictionaryWithDictionary_(
            {
                "name": "OpenWhisper System Audio",
                "uid": f"tech.fiorilabs.openwhisper.tap.{uuid.uuid4()}",
                "private": True,
                "stacked": False,
                "tapautostart": True,
                "taps": [{"uid": tap_uid, "drift": True}],
            }
        )
        self._agg_dict = agg_dict

        agg_id = ctypes.c_uint32(0)
        status = ca.AudioHardwareCreateAggregateDevice(
            ctypes.c_void_p(objc.pyobjc_id(agg_dict)),
            ctypes.byref(agg_id),
        )
        if status != 0 or not agg_id.value:
            logger.error(
                "AudioHardwareCreateAggregateDevice failed (OSStatus=%d)", status
            )
            self._release()
            return
        self._agg_id = int(agg_id.value)

        # Refine format from the aggregate device's input stream if available.
        dev_asbd = _query_asbd(
            ca,
            self._agg_id,
            _K_AUDIO_DEVICE_PROPERTY_STREAM_FORMAT,
            _K_AUDIO_DEVICE_PROPERTY_SCOPE_INPUT,
        )
        if dev_asbd is not None and dev_asbd.mSampleRate > 0:
            self._samplerate = int(round(dev_asbd.mSampleRate))
            self._channels = int(dev_asbd.mChannelsPerFrame) or self._channels
            self._non_interleaved = bool(
                dev_asbd.mFormatFlags & _NON_INTERLEAVED_FLAG
            )

        self._io_proc_cb = _IO_PROC_TYPE(self._io_callback)
        io_proc_id = ctypes.c_void_p()
        status = ca.AudioDeviceCreateIOProcID(
            self._agg_id, self._io_proc_cb, None, ctypes.byref(io_proc_id)
        )
        if status != 0 or not io_proc_id.value:
            logger.error(
                "AudioDeviceCreateIOProcID failed (OSStatus=%d)", status
            )
            self._release()
            return
        self._io_proc_id = io_proc_id

        # Start the first-block grace clock only after AudioDeviceCreateIOProcID
        # returns: on macOS 15 Sequoia, coreaudiod may block inside CreateIOProcID
        # while the user responds to the native System Audio Recording prompt.
        self._start_mono = time.monotonic()
        self._started = True
        status = ca.AudioDeviceStart(self._agg_id, self._io_proc_id)
        if status != 0:
            logger.error("AudioDeviceStart failed (OSStatus=%d)", status)
            self._started = False
            self._release()
            return

        logger.info(
            "Core Audio process tap started (%d Hz, %d ch, include_app_audio=%s)",
            self._samplerate,
            self._channels,
            self._include_app_audio,
        )

    def stop(self) -> None:
        """Stop the tap and destroy the private aggregate device."""
        was_running = self._started or bool(self._agg_id) or bool(self._tap_id)
        self._started = False
        self._release()
        if was_running:
            logger.info("Core Audio process tap stopped")

    def _release(self) -> None:
        ca = self._ca
        agg_id, self._agg_id = self._agg_id, 0
        io_proc_id, self._io_proc_id = self._io_proc_id, ctypes.c_void_p()
        tap_id, self._tap_id = self._tap_id, 0
        self._on_block = None

        if ca is not None:
            if agg_id and io_proc_id.value:
                try:
                    ca.AudioDeviceStop(agg_id, io_proc_id)
                except Exception:
                    logger.debug("AudioDeviceStop failed", exc_info=True)
                try:
                    ca.AudioDeviceDestroyIOProcID(agg_id, io_proc_id)
                except Exception:
                    logger.debug("AudioDeviceDestroyIOProcID failed", exc_info=True)
            if agg_id:
                try:
                    ca.AudioHardwareDestroyAggregateDevice(agg_id)
                except Exception:
                    logger.debug(
                        "AudioHardwareDestroyAggregateDevice failed", exc_info=True
                    )
            if tap_id:
                try:
                    ca.AudioHardwareDestroyProcessTap(tap_id)
                except Exception:
                    logger.debug(
                        "AudioHardwareDestroyProcessTap failed", exc_info=True
                    )

        # Drop Python references only after the IOProc is stopped & destroyed.
        self._io_proc_cb = None
        self._agg_dict = None
        self._tap_desc = None

    def is_active(self) -> bool:
        """True while the tap is running and delivering buffers."""
        if not self._started or not self._agg_id:
            return False
        last = self._last_block_mono
        if last <= 0.0:
            return (time.monotonic() - self._start_mono) < _FIRST_BLOCK_GRACE_S
        return (time.monotonic() - last) < _STALL_TIMEOUT_S

    def is_default_device_current(self) -> bool:
        """Always True: a global process tap follows the system output mix."""
        return True

    def _io_callback(
        self,
        _device,
        _in_now,
        in_input_data,
        in_input_time,
        _out_output_data,
        _in_output_time,
        _in_client_data,
    ) -> int:
        if not self._started:
            return 0
        try:
            frames = _decode_buffer_list(
                in_input_data,
                channels=self._channels,
                non_interleaved=self._non_interleaved,
            )
            if frames is None or frames.size == 0:
                return 0
            now_mono = time.monotonic()
            host_time = (
                int(in_input_time.contents.mHostTime)
                if in_input_time
                and (in_input_time.contents.mFlags & _K_AUDIO_TIME_STAMP_HOST_TIME_VALID)
                else 0
            )
            t_mono = (
                host_time * self._timebase_scale
                if host_time > 0 and self._timebase_scale > 0.0
                else now_mono
            )
            if not self._logged_first_block:
                self._logged_first_block = True
                peak = int(np.max(np.abs(frames.astype(np.int32))))
                logger.info(
                    "Core Audio process tap first audio block: %d frames @ %d Hz peak=%d",
                    frames.size,
                    self._samplerate,
                    peak,
                )
            self._last_block_mono = now_mono
            on_block = self._on_block
            if on_block is not None and self._started:
                on_block(
                    CaptureBlock(
                        channel=self.channel,
                        frames=frames,
                        sample_rate=self._samplerate,
                        t_mono=t_mono,
                    )
                )
        except Exception:
            self._callback_errors += 1
            if self._callback_errors <= _MAX_LOGGED_CALLBACK_ERRORS:
                logger.exception("Core Audio process tap block delivery failed")
        return 0
