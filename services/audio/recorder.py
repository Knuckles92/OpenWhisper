"""SoundDevice audio recording."""
import sounddevice as sd
import wave
import threading
import logging
import math
import os
import tempfile
import numpy as np
import time
from collections import deque
from datetime import datetime

from typing import Callable, Iterator, List, Optional
from config import config
from services.audio import audio_devices
from services.audio.audio_devices import InputDevice
from services.audio.recording_journal import FINISH_TIMEOUT, RecordingJournal
from services.audio.wav_metadata import append_origination

logger = logging.getLogger(__name__)

AudioLevelCallback = Callable[[float], None]

COPY_BLOCK_BYTES = 1024 * 1024

# A stream may take a while to deliver its first block: a Bluetooth headset
# switching to its hands-free profile takes seconds.
FIRST_BLOCK_GRACE_S = 3.0
# Once blocks flow (one every 23 ms at 1024 frames and 44.1 kHz), a second
# without any means the microphone is gone. Waiting longer loses more speech.
STALL_AFTER_BLOCKS_S = 1.0
# Silence written where one microphone's audio ends and the next one's
# starts, so a speech model hears a pause instead of two words run together.
SWITCH_GAP_MS = 250
# Closing a stream on an unplugged device can hang in the driver.
LOST_STREAM_CLOSE_TIMEOUT_S = 1.0
# An input overflow means PortAudio discarded audio before a block, usually
# while the callback waited on a busy interpreter. One is a short gap and the
# recording carries on; this many within the window means the computer can't
# keep up, and the recording stops.
OVERFLOW_LIMIT = 3
OVERFLOW_WINDOW_S = 5.0
NO_MICROPHONE_LEFT = (
    "The microphone stopped and no other microphone could be opened; recording stopped."
)

# Adaptive post-roll keeps each callback block's level in a histogram of
# whole-dB bins over this range, so a percentile of an hours-long recording
# costs constant memory and one pass over 121 bins at the stop press.
LEVEL_HISTOGRAM_MIN_DB = -120
LEVEL_HISTOGRAM_MAX_DB = 0
# A dictation's noise floor is the level its quietest tenth of blocks stay
# under; its speech level is the one its loudest tenth reach.
NOISE_FLOOR_PERCENTILE = 10
SPEECH_LEVEL_PERCENTILE = 90


def _block_rms_normalized(audio: np.ndarray) -> float:
    """Normalized RMS amplitude in [0.0, 1.0+] for one block of samples."""
    samples = np.asarray(audio).reshape(-1)
    if samples.size == 0:
        return 0.0
    if np.issubdtype(samples.dtype, np.integer):
        full_scale = float(-np.iinfo(samples.dtype).min)
    else:
        full_scale = 1.0
    values = samples.astype(np.float64)
    mean_square = float(np.dot(values, values)) / values.size
    if mean_square <= 0.0:
        return 0.0
    return math.sqrt(mean_square) / full_scale


def block_level_db(audio: np.ndarray) -> float:
    """RMS level of one block of samples in dBFS, floored at the histogram."""
    rms = _block_rms_normalized(audio)
    if rms <= 0.0:
        return float(LEVEL_HISTOGRAM_MIN_DB)
    return max(float(LEVEL_HISTOGRAM_MIN_DB), 20.0 * math.log10(rms))


class PostRollGate:
    """Decides when the audio after a stop press has gone quiet.

    Every block captured before the stop goes into a level histogram.
    ``arm`` (at the stop press) freezes a quiet threshold from it: the
    recording's own noise floor plus POST_ROLL_QUIET_MARGIN_DB, but never
    lower than POST_ROLL_SPEECH_HEADROOM_DB under its speech level, so a mic
    whose floor is near digital silence does not count every faint rustle as
    speech. After that, ``observe`` returns True once blocks adding up to
    POST_ROLL_QUIET_MS in a row stay below the threshold. A recording whose
    floor cannot be trusted never ends early; it runs to the POST_ROLL_MS
    cap exactly as every recording did before.

    Not thread-safe: the recorder only touches it under its callback lock.
    """

    def __init__(self, rate: int):
        self.rate = rate
        self._histogram = np.zeros(
            LEVEL_HISTOGRAM_MAX_DB - LEVEL_HISTOGRAM_MIN_DB + 1, dtype=np.int64
        )
        self.frames_before_stop = 0
        self.frames_after_stop = 0
        self._quiet_frames = 0
        self._quiet_frames_needed = 0
        self.armed = False
        self.ended = False
        self.floor_db: Optional[float] = None
        self.speech_db: Optional[float] = None
        self.threshold_db: Optional[float] = None
        # Why this stop cannot end early; empty while the gate is usable.
        self.fallback = ""

    def observe(self, level_db: float, frames: int) -> bool:
        """Account one block; True exactly once, when the tail has gone quiet."""
        if not self.armed:
            index = int(round(level_db)) - LEVEL_HISTOGRAM_MIN_DB
            index = min(max(index, 0), len(self._histogram) - 1)
            self._histogram[index] += 1
            self.frames_before_stop += frames
            return False
        self.frames_after_stop += frames
        if self.threshold_db is None or self.ended:
            return False
        if level_db < self.threshold_db:
            self._quiet_frames += frames
        else:
            self._quiet_frames = 0
        if self._quiet_frames >= self._quiet_frames_needed:
            self.ended = True
            return True
        return False

    def arm(self) -> None:
        """Freeze the quiet threshold from what was captured before the stop."""
        if self.armed:
            return
        self.armed = True
        if not config.POST_ROLL_ADAPTIVE:
            self.fallback = "adaptive post-roll disabled"
            return
        captured_ms = self.frames_before_stop * 1000.0 / self.rate
        if captured_ms < config.POST_ROLL_FLOOR_MIN_MS:
            self.fallback = (
                f"only {captured_ms:.0f} ms before stop, too short for a noise floor"
            )
            return
        self.floor_db = self._percentile(NOISE_FLOOR_PERCENTILE)
        self.speech_db = self._percentile(SPEECH_LEVEL_PERCENTILE)
        snr_db = self.speech_db - self.floor_db
        if snr_db < config.POST_ROLL_MIN_SNR_DB:
            self.fallback = f"speech only {snr_db:.0f} dB above the noise floor"
            return
        self.threshold_db = max(
            self.floor_db + config.POST_ROLL_QUIET_MARGIN_DB,
            self.speech_db - config.POST_ROLL_SPEECH_HEADROOM_DB,
        )
        self._quiet_frames_needed = max(
            1, int(round(self.rate * config.POST_ROLL_QUIET_MS / 1000.0))
        )

    def describe(self) -> str:
        """One log-friendly phrase for how this stop's threshold was set."""
        if self.threshold_db is None:
            return self.fallback or "not armed"
        return (
            f"floor {self.floor_db:.0f} dBFS, speech {self.speech_db:.0f} dBFS, "
            f"quiet below {self.threshold_db:.0f} dBFS"
        )

    def _percentile(self, percent: float) -> float:
        counts = np.cumsum(self._histogram)
        rank = counts[-1] * percent / 100.0
        index = int(np.searchsorted(counts, rank, side="left"))
        return float(min(index, len(counts) - 1) + LEVEL_HISTOGRAM_MIN_DB)


def _stamp_origination(wav_file) -> None:
    """Tag the WAV just written to ``wav_file``; a failure costs only the tags."""
    try:
        append_origination(wav_file, datetime.now())
    except Exception:
        logger.warning("Failed to stamp WAV origination metadata", exc_info=True)


class AudioRecorder:
    """Handles audio recording using SoundDevice."""

    @staticmethod
    def get_input_devices() -> List[InputDevice]:
        """Every audio input PortAudio lists, loopback devices excepted."""
        try:
            return audio_devices.list_input_devices(sd)
        except Exception as e:
            logger.error("Failed to enumerate audio devices: %s", e, exc_info=True)
            return []

    @classmethod
    def from_settings(cls) -> "AudioRecorder":
        """The dictation recorder for the saved microphone order.

        Built on the Qt thread, which never waits for the driver: a legacy
        microphone index still to be migrated is resolved in the background,
        and the recorder uses the system default until it is.
        """
        from services.settings import settings_manager

        settings = settings_manager.load_all_settings()
        if not audio_devices.legacy_migration_pending(settings):
            return cls(device_priority=audio_devices.load_priority(
                settings, manager=settings_manager, sd=sd))
        recorder = cls()
        threading.Thread(
            target=recorder._adopt_migrated_priority, args=(settings_manager,),
            name="dictation-mic-migration", daemon=True,
        ).start()
        return recorder

    def _adopt_migrated_priority(self, manager) -> None:
        try:
            priority = audio_devices.load_priority(manager=manager, sd=sd)
        except Exception:
            logger.warning("Couldn't migrate the saved microphone", exc_info=True)
            return
        if priority:
            self.device_priority = priority

    def __init__(
        self,
        device_id: Optional[int] = None,
        output_file: Optional[str] = None,
        *,
        device_priority: Optional[List[dict]] = None,
    ):
        """Use a private output path for secondary recorders to avoid clobbering.

        Args:
            device_id: A raw PortAudio index tried before anything else.
            device_priority: Ranked ``{name, hostapi}`` microphones; each
                recording starts on the first that opens and moves down the
                list if that one is lost, ending at the system default.
        """
        self.device_id = device_id
        self.device_priority = audio_devices.normalize_priority(device_priority)
        # The microphone this recording is on; None is PortAudio's default.
        self.active_device: Optional[InputDevice] = None
        self.output_file = output_file or config.RECORDED_AUDIO_FILE
        self.is_recording = False
        self._audio_spool: Optional[RecordingJournal] = None
        self._recorded_bytes = 0
        self._recorded_sample_frames = 0
        self.stream: Optional[sd.InputStream] = None
        self._detach_meeting: Optional[Callable[[], None]] = None
        self.recording_thread: Optional[threading.Thread] = None
        self._stop_requested: bool = False
        # time.monotonic() values; zero while no stop is pending.
        self._stop_requested_at: float = 0.0
        self._post_roll_deadline: float = 0.0
        self._post_roll_gate = PostRollGate(config.SAMPLE_RATE)
        # Set by cancel_recording: the callback drops blocks until next start.
        self._capture_canceled = False
        # Set by pause: the callback drops blocks until resume, so the
        # recording (its frames, its file) runs on as if no time passed.
        self._paused = False
        self._stop_event = threading.Event()
        self._post_roll_end_event = threading.Event()
        self._post_roll_end_reason = ""
        self._recording_complete_event = threading.Event()
        self.last_start_error: Optional[str] = None
        self.last_capture_error: Optional[str] = None
        self.error_callback: Optional[Callable[[str], None]] = None
        # (old device name, new device name) after a mid-recording switch to
        # the next microphone; called from the capture thread.
        self.device_switch_callback: Optional[Callable[[str, str], None]] = None
        self.dropped_frames = 0
        self.input_overflows = 0
        # time.monotonic() of this recording's overflows inside the window.
        self._overflow_times = deque()
        self._error_lock = threading.Lock()
        self._last_callback_at = 0.0
        # Monotonic start time of the first recorded audio block, and closed
        # (paused_at, resumed_at) spans, for aligning parallel loopback capture.
        self.first_block_mono: Optional[float] = None
        self._pause_started_mono: Optional[float] = None
        self.pause_spans: List[tuple[float, float]] = []
        self._session_token = object()
        self._retiring_writers = []
        # Bumped for every stream this recorder opens or closes itself, so a
        # dead stream's late blocks and finished callback are ignored.
        self._stream_generation = 0
        self._stream_started_at = 0.0
        self._stream_lost = threading.Event()
        self._failed_keys: List[dict] = []
        self._failed_indexes: set = set()
        self._default_failed = False
        self._device_switches = 0

        self.chunk = config.CHUNK_SIZE
        self.dtype = config.AUDIO_FORMAT
        self.channels = config.CHANNELS
        self.rate = config.SAMPLE_RATE

        self.audio_level_callback: Optional[AudioLevelCallback] = None

        self.streaming_callback: Optional[Callable[[np.ndarray], None]] = None

        self._current_audio_level = 0.0
        self._level_smoothing = config.WAVEFORM_LEVEL_SMOOTHING

        self._callback_lock = threading.Lock()

        logger.info("Audio recorder initialized")

    def set_audio_level_callback(self, callback: AudioLevelCallback):
        """Set the callback receiving normalized real-time audio levels."""
        self.audio_level_callback = callback

    def set_streaming_callback(self, callback: Optional[Callable[[np.ndarray], None]]):
        """Set the callback receiving audio chunks for streaming transcription."""
        self.streaming_callback = callback

    def prepare_resume(self, audio_path) -> RecordingJournal:
        """Seed a fresh crash-safe journal with the old narration on a worker."""
        return RecordingJournal(self.output_file, self.rate, self.channels,
                                np.dtype(self.dtype).itemsize, logger.error, initial_wav=audio_path)

    def start_recording(self, *, prepared_journal: Optional[RecordingJournal] = None,
                        meeting_capture=None, private: bool = True) -> bool:
        """Open an input or attach to the live meeting mic before announcing capture.

        Private capture silences only the meeting's copy of the mic audio.
        """
        if self.is_recording or (self.recording_thread and self.recording_thread.is_alive()):
            logger.warning("Recording already in progress")
            return False

        self.last_start_error = None
        try:
            # Fresh per-session events: a previous session's thread keeps its
            # own references, so it can never signal this one.
            self._recording_complete_event = threading.Event()
            self._stop_event = threading.Event()
            self._post_roll_end_event = threading.Event()
            self._post_roll_end_reason = ""

            self.clear_recording_data()
            self._failed_keys = []
            self._failed_indexes = set()
            self._default_failed = False
            self._device_switches = 0
            self._stream_lost = threading.Event()
            with self._callback_lock:
                self._post_roll_gate = PostRollGate(self.rate)
                self._capture_canceled = False
                self._paused = False
                self._stream_generation += 1
                generation = self._stream_generation
            self.last_capture_error = None
            self.dropped_frames = 0
            self.input_overflows = 0
            self._overflow_times = deque()
            self._last_callback_at = 0.0
            self.first_block_mono = None
            self._pause_started_mono = None
            self.pause_spans = []
            token = self._session_token
            def on_error(message):
                if token is self._session_token:
                    self._fail_capture(message)

            self._audio_spool = prepared_journal or RecordingJournal(
                self.output_file, self.rate, self.channels,
                np.dtype(self.dtype).itemsize, on_error,
            )
            if prepared_journal is not None:
                prepared_journal.set_error_callback(on_error)
                self._recorded_bytes = prepared_journal.written_bytes
                self._recorded_sample_frames = self._recorded_bytes // prepared_journal.frame_bytes

            if meeting_capture is None:
                self.stream, self.active_device = self._open_first(generation)
            else:
                self.active_device = None
                self._detach_meeting = meeting_capture.subscribe_microphone(
                    lambda block: self._meeting_block(block, generation),
                    private=private, lost=self._stream_lost,
                )
            self._stream_started_at = time.monotonic()

            self.is_recording = True
            self._stop_requested = False
            self._stop_requested_at = 0.0
            self._post_roll_deadline = 0.0

            self.recording_thread = threading.Thread(
                target=self._wait_for_stop,
                args=(
                    self._stop_event,
                    self._post_roll_end_event,
                    self._recording_complete_event,
                ),
                daemon=True,
            )
            self.recording_thread.start()

            logger.info("Recording started - audio stream open")
            return True

        except Exception as e:
            self.last_start_error = self._format_start_error(e)
            logger.error("Failed to start recording: %s", e, exc_info=True)
            self._detach_microphone()
            self._unwind_failed_stream()
            self.is_recording = False
            self.clear_recording_data(discard=prepared_journal is not None)
            return False

    @staticmethod
    def _format_start_error(exc: Exception) -> str:
        """Turn a PortAudio/sounddevice exception into a user-facing reason."""
        message = str(exc)
        lowered = message.lower()
        if any(
            token in lowered
            for token in (
                "querying device",
                "no such device",
                "invalid device",
                "device unavailable",
                "no default input",
                "portaudio",
            )
        ):
            return "No audio device available"
        return message or "Could not open the audio stream"

    def _candidates(self) -> Iterator[Optional[InputDevice]]:
        """Microphones to try, best first; None is PortAudio's default input.

        Without a ranked microphone the first try is the one recording has
        always made, so the common start pays for no device query. Read
        lazily: a failure marked between two tries is skipped by the next.
        """
        if self.device_id is not None:
            yield InputDevice(index=self.device_id, name="", hostapi="")
        if not self.device_priority and not self._default_failed:
            yield None
        try:
            ranked = audio_devices.ranked_candidates(
                self.device_priority,
                exclude=self._failed_keys,
                sd=sd,
                samplerate=self.rate,
                channels=self.channels,
                dtype=np.dtype(self.dtype).name,
            )
        except Exception:
            logger.warning("Couldn't list audio inputs", exc_info=True)
            ranked = [None] if not self._default_failed else []
        for device in ranked:
            if device is None or device.index not in self._failed_indexes:
                yield device

    def _mark_failed(self, device: Optional[InputDevice]) -> None:
        if device is None:
            self._default_failed = True
            try:
                device = audio_devices.default_input(sd)
            except Exception:
                logger.debug("Default microphone lookup failed; using PortAudio's default", exc_info=True)
                device = None
            if device is None:
                return
        self._failed_indexes.add(device.index)
        if device.name:
            self._failed_keys.append(device.key)

    def _open_first(self, generation: int):
        """Open the first candidate that works; raise the last error if none does."""
        last_error: Optional[Exception] = None
        for device in self._candidates():
            try:
                return self._open_stream(device, generation), device
            except Exception as exc:
                last_error = exc
                logger.warning("Couldn't open %s: %s", self._describe(device), exc, exc_info=True)
                self._mark_failed(device)
        raise last_error or RuntimeError("No audio device available")

    def _open_stream(self, device: Optional[InputDevice], generation: int):
        lost = self._stream_lost

        def callback(indata, frames, time_info, status):
            self._audio_callback(indata, frames, time_info, status, generation)

        def finished():
            # PortAudio's thread: no logging and no PortAudio calls here.
            if generation == self._stream_generation:
                lost.set()

        with audio_devices.portaudio_lock:
            stream = sd.InputStream(
                device=None if device is None else device.index,
                samplerate=self.rate,
                channels=self.channels,
                dtype=self.dtype,
                blocksize=self.chunk,
                callback=callback,
                finished_callback=finished,
                extra_settings=audio_devices.extra_settings(device, sd),
            )
            audio_devices.register_stream(stream)
        try:
            stream.start()
        except Exception:
            self._close_stream(stream)
            raise
        return stream

    @staticmethod
    def _close_stream(stream) -> None:
        try:
            stream.abort()
        except Exception:
            pass  # Best effort: the stream may already be aborted or dead.
        try:
            stream.close()
        except Exception:
            pass  # Best effort: the stream may already be closed.
        finally:
            audio_devices.unregister_stream(stream)

    @staticmethod
    def _describe(device: Optional[InputDevice]) -> str:
        if device is None:
            return "the default input"
        return device.display or f"input device {device.index}"

    @staticmethod
    def _switch_name(device: Optional[InputDevice]) -> str:
        """The microphone's name for the overlay; "" means the system default."""
        if device is None or not device.name or device.role == audio_devices.ROLE_MAPPER:
            return ""
        return audio_devices.short_name(device.label or device.name)

    def _unwind_failed_stream(self) -> None:
        """Close a stream that failed during start and drop the reference."""
        if not self.stream:
            return
        try:
            self.stream.stop()
        except Exception:
            pass  # Best effort: the failed stream may never have started.
        try:
            self.stream.close()
        except Exception:
            pass  # Best effort: the stream may already be closed.
        audio_devices.unregister_stream(self.stream)
        self.stream = None

    def stop_recording(self) -> bool:
        """Request stop; capture continues until the tail is quiet or the cap.

        A repeat request during post-roll (cancel right after stop) keeps the
        first request's cap instead of extending it.
        """
        if not self.is_recording:
            logger.warning("No recording in progress")
            return False

        try:
            with self._callback_lock:
                if self._stop_requested:
                    logger.debug("Recording stop already requested; post-roll continues")
                    return True
                self._post_roll_gate.arm()
                self._stop_requested = True
                self._stop_requested_at = time.monotonic()
                if self._paused and self._pause_started_mono is not None:
                    self.pause_spans.append((self._pause_started_mono, self._stop_requested_at))
                    self._pause_started_mono = None
                self._post_roll_deadline = (
                    self._stop_requested_at + config.POST_ROLL_MS / 1000.0
                )
            self._stop_event.set()
            if self._paused:
                # Nobody is mid-word: there is no tail to wait for.
                self._end_post_roll("paused")

            logger.info("Recording stop requested, post-roll continuing in background")
            return True

        except Exception as e:
            logger.error("Failed to stop recording: %s", e, exc_info=True)
            return False

    @property
    def paused(self) -> bool:
        return self._paused

    def pause(self) -> bool:
        """Keep nothing the microphone hears until ``resume``; False when not recording.

        The recording's frame count, and so its duration and every moment
        read from it, carries on from where it paused: paused time is not
        in the recording at all.
        """
        with self._callback_lock:
            if not self.is_recording or self._stop_requested or self._capture_canceled:
                return False
            self._paused = True
            if self._pause_started_mono is None:
                self._pause_started_mono = time.monotonic()
        logger.info("Recording paused")
        return True

    def resume(self) -> None:
        """Keep what the microphone hears again."""
        with self._callback_lock:
            if not self._paused:
                return
            self._paused = False
            if self._pause_started_mono is not None:
                self.pause_spans.append((self._pause_started_mono, time.monotonic()))
                self._pause_started_mono = None
        logger.info("Recording resumed")

    def _end_post_roll(self, reason: str) -> None:
        """Wake the recording thread to close the stream before the cap."""
        if not self._post_roll_end_event.is_set():
            self._post_roll_end_reason = reason
            self._post_roll_end_event.set()

    def wait_for_stop_completion(self, timeout: float = None) -> bool:
        """Wait for capture and storage, including each stage's deadline."""
        thread = self.recording_thread
        if not thread or not thread.is_alive():
            return True

        # The writer drains and syncs after the stream closes. Its allowed
        # finish time must fit inside the caller's overall stop deadline.
        default_timeout = (
            (config.POST_ROLL_MS + config.POST_ROLL_FINALIZE_GRACE_MS) / 1000.0
            + FINISH_TIMEOUT
        )
        wait_timeout = timeout if timeout is not None else default_timeout

        finished = self._recording_complete_event.wait(wait_timeout)
        if not finished:
            logger.warning(
                "Recording did not finish capture and storage within %.2fs; "
                "audio kept for recovery", wait_timeout,
            )
        return finished

    def _meeting_block(self, block, generation: int) -> None:
        """Feed the normal journal and level meter from the meeting's mono PCM."""
        frames = block.frames
        if not frames.size:
            return
        if block.sample_rate != self.rate:
            # The meeting follows the device rate, even across mic changes.
            count = max(1, round(frames.size * self.rate / block.sample_rate))
            frames = np.interp(
                np.arange(count) * (block.sample_rate / self.rate),
                np.arange(frames.size), frames,
            ).astype(self.dtype)
        self._audio_callback(frames, frames.size, None, None, generation)

    def _audio_callback(self, indata: np.ndarray, frames: int, time_info, status,
                        generation: Optional[int] = None):
        try:
            with self._callback_lock:
                if generation is not None and generation != self._stream_generation:
                    return  # a stream this recording already left behind
                if self._capture_canceled or self.last_capture_error or self._audio_spool is None:
                    return  # the stream is only closing; keep nothing more
                self._last_callback_at = time.monotonic()
                # Overflow is lost audio, not a lost device: switching
                # microphones on CPU starvation would only hide it. Device
                # loss shows up as a stall or a dead stream.
                if status:
                    error = self._status_error(status)
                    if error:
                        self.dropped_frames += frames
                        self._audio_spool.error = error
                        self._stop_for_capture_error()
                        return
                if self._paused:
                    # The microphone stays watched (a lost one still switches);
                    # only what it hears is let go.
                    return
                audio_copy = indata.copy()
                block_frames = int(audio_copy.shape[0] if audio_copy.ndim else frames)
                if self.first_block_mono is None:
                    now_mono = self._last_callback_at
                    block_start = now_mono - block_frames / float(self.rate)
                    try:
                        adc = float(time_info.inputBufferAdcTime)
                        current = float(time_info.currentTime)
                        if (
                            math.isfinite(adc)
                            and math.isfinite(current)
                            and current > 0.0
                            and 0.0 <= adc <= current
                        ):
                            block_start = now_mono - (current - adc)
                    except Exception:
                        pass
                    self.first_block_mono = block_start
                payload = audio_copy.tobytes()
                if not self._audio_spool.append(payload):
                    self.dropped_frames += frames
                    self._stop_for_capture_error()
                    return
                self._recorded_bytes += len(payload)
                self._recorded_sample_frames += block_frames
                self._observe_block(audio_copy, block_frames)

        except Exception as e:
            # No logger/file access on PortAudio's thread. The watcher reports it.
            if self._audio_spool is not None:
                self._audio_spool.error = f'Audio capture failed: {e}'
            self._stop_for_capture_error()

    def _stop_for_capture_error(self) -> None:
        self._stop_event.set()
        self._end_post_roll('capture error')

    def _observe_block(self, audio_copy: np.ndarray, block_frames: int) -> None:
        """Hold ``_callback_lock``. Feed a stored block to post-roll, the level meter and streaming."""
        rms = _block_rms_normalized(audio_copy)
        level_db = (
            float(LEVEL_HISTOGRAM_MIN_DB)
            if rms <= 0.0
            else max(float(LEVEL_HISTOGRAM_MIN_DB), 20.0 * math.log10(rms))
        )
        if self._post_roll_gate.observe(level_db, block_frames):
            self._end_post_roll("quiet")

        if self.audio_level_callback:
            self._calculate_and_report_level(audio_copy, rms_level=rms)

        if self.streaming_callback:
            try:
                # audio_copy is already detached from PortAudio's buffer and is
                # not mutated after this point.
                self.streaming_callback(audio_copy)
            except Exception:
                # Never log on PortAudio's real-time callback thread.
                pass

    def _status_error(self, status) -> Optional[str]:
        """Hold ``_callback_lock``. Why a flagged block ends the recording, or None.

        An input overflow discarded audio before this block, which is itself
        real audio, so a lone one costs a short gap rather than the dictation.
        An input stream raises only the two input flags.
        """
        if not status.input_overflow or status.input_underflow:
            return f'Audio input error ({status}); recording stopped.'
        self.input_overflows += 1
        now = time.monotonic()
        recent = self._overflow_times
        recent.append(now)
        while now - recent[0] > OVERFLOW_WINDOW_S:
            recent.popleft()
        if len(recent) >= OVERFLOW_LIMIT:
            return ('Audio input kept overflowing because the computer could not keep up; '
                    'recording stopped.')
        return None

    def _fail_capture(self, message: str) -> None:
        """Run outside PortAudio; deliver one visible failure per recording."""
        with self._error_lock:
            if self.last_capture_error or self._capture_canceled:
                return
            self.last_capture_error = message
        logger.error('%s', message)
        self._stop_for_capture_error()
        if self.error_callback:
            self.error_callback(message)

    def _wait_for_stop(
        self,
        stop_event: threading.Event,
        post_roll_end_event: threading.Event,
        complete_event: threading.Event,
    ):
        """Keep the open stream alive until stop plus post-roll complete.

        Sleeps on events rather than polling, so the stream closes as soon as
        the callback reports a quiet tail instead of up to a poll later.
        """
        reason = "cap"
        try:
            logger.info("Audio stream started")
            self._watch_capture(stop_event)
            if self._audio_spool and self._audio_spool.error:
                self._fail_capture(self._audio_spool.error)
            remaining = self._post_roll_deadline - time.monotonic()
            if post_roll_end_event.wait(max(0.0, remaining)):
                reason = self._post_roll_end_reason or "quiet"
        except Exception as e:
            logger.warning("Audio capture watcher failed", exc_info=True)
            self._fail_capture(f'Audio capture stopped unexpectedly: {e}')
        finally:
            self._close_capture_stream()
            self._log_post_roll(reason)
            self._finish_capture_journal()
            self._report_capture_stats()
            self._stop_requested = False
            self._stop_requested_at = 0.0
            self._post_roll_deadline = 0.0
            self.recording_thread = None
            self.is_recording = False
            complete_event.set()

    def _watch_capture(self, stop_event: threading.Event) -> None:
        """Until stop, end on a storage error and switch microphones when one is lost."""
        while not stop_event.wait(0.1):
            if self._audio_spool and self._audio_spool.error:
                self._fail_capture(self._audio_spool.error)
                return
            if self._capture_lost():
                if self._detach_meeting is not None:
                    # Only the meeting owns device failover. Never open a
                    # second input if the meeting ends or its source stalls.
                    self._fail_capture("Quick Record lost the meeting microphone.")
                    return
                if not self._switch_device(stop_event):
                    self._fail_capture(NO_MICROPHONE_LEFT)
                    return
        # A key release can wake the watcher just after Meeting Mode has
        # closed the tap. Keep partial audio, never paste an interrupted clip.
        if self._detach_meeting is not None and self._stream_lost.is_set():
            self._fail_capture("Quick Record lost the meeting microphone.")

    def _detach_microphone(self) -> None:
        detach, self._detach_meeting = self._detach_meeting, None
        if detach is not None:
            with self._callback_lock:
                self._stream_generation += 1
            detach()

    def _close_capture_stream(self) -> None:
        self._detach_microphone()
        stream = self.stream
        if not stream:
            return
        with self._callback_lock:
            self._stream_generation += 1
        try:
            # abort() drops what PortAudio still buffers instead of
            # draining it: 7 ms median against stop()'s 33 ms (56 ms
            # max) on MME, September 2026, and neither delivered one
            # more callback. That audio is post-roll either way.
            stream.abort()
            stream.close()
            logger.info("Audio stream stopped and closed")
        except Exception as e:
            logger.error("Error closing audio stream: %s", e, exc_info=True)
        finally:
            audio_devices.unregister_stream(stream)
        self.stream = None

    def _finish_capture_journal(self) -> None:
        journal = self._audio_spool
        if not journal:
            return
        if not journal.finish():
            self._fail_capture('Recording storage did not finish; audio kept for recovery.')
        elif journal.error:
            self._fail_capture(journal.error)

    def _report_capture_stats(self) -> None:
        if self.input_overflows and not self.last_capture_error:
            logger.warning(
                "Audio input overflowed %d time(s); the recording carried on "
                "past each short gap", self.input_overflows,
            )
        from services.system.diagnostics import record_metrics
        record_metrics(captured_frames=self._recorded_sample_frames,
                       dropped_frames=self.dropped_frames,
                       device_switches=self._device_switches,
                       input_overflows=self.input_overflows)

    def _capture_lost(self) -> bool:
        """The microphone is gone: its stream finished or went inactive, or blocks stopped."""
        if self._stream_lost.is_set() or getattr(self.stream, "active", None) is False:
            return True
        now = time.monotonic()
        # Zero until the current stream delivers its first block.
        if self._last_callback_at:
            return now - self._last_callback_at > STALL_AFTER_BLOCKS_S
        return now - self._stream_started_at > FIRST_BLOCK_GRACE_S

    def _switch_device(self, stop_event: threading.Event) -> bool:
        """Carry the recording on to the next microphone after losing this one.

        Runs on the watcher thread. The replacement opens at the same format
        before the dead stream is closed and appends to the same journal, so
        everything captured so far stays in this recording. Returns False
        only when no microphone is left to open.
        """
        old_stream, old_device = self.stream, self.active_device
        with self._callback_lock:
            self._stream_generation += 1
            # The replacement's blocks wait until it is installed below, so
            # none can reach the journal ahead of the gap.
            generation = self._stream_generation + 1
        self._stream_lost.clear()
        self._mark_failed(old_device)
        new_stream = new_device = None
        for device in self._candidates():
            if stop_event.is_set() or self._capture_canceled:
                break
            try:
                new_stream = self._open_stream(device, generation)
                new_device = device
                break
            except Exception as exc:
                logger.warning("Couldn't switch to %s: %s", self._describe(device), exc, exc_info=True)
                self._mark_failed(device)
        ended = stop_event.is_set() or self._capture_canceled
        if ended or new_stream is None:
            if new_stream is not None:
                self._close_stream(new_stream)
            # Detached, so the watcher's own close never touches it; its late
            # blocks already carry a stale generation.
            with self._callback_lock:
                self.stream = None
            self._retire_stream(old_stream)
            if not ended:
                return False
            # Ended while switching: keep what was captured, record no more.
            self._end_post_roll("microphone lost")
            return True
        with self._callback_lock:
            self._stream_generation = generation
            self.stream = new_stream
            self.active_device = new_device
            if not self._stop_requested:
                # Two microphones' noise floors would make a meaningless
                # quiet threshold for the post-roll.
                self._post_roll_gate = PostRollGate(self.rate)
            self._append_switch_gap()
            self._last_callback_at = 0.0
            self._stream_started_at = time.monotonic()
        self._device_switches += 1
        self._retire_stream(old_stream)
        old_name, new_name = self._switch_name(old_device), self._switch_name(new_device)
        logger.info(
            "%s stopped delivering audio; recording continues on %s",
            self._describe(old_device), self._describe(new_device),
        )
        callback = self.device_switch_callback
        if callback:
            try:
                callback(old_name, new_name)
            except Exception:
                logger.exception("Microphone switch notification failed")
        return True

    def _append_switch_gap(self) -> None:
        """Hold ``_callback_lock``. Real silence, so it is never dropped frames."""
        journal = self._audio_spool
        frames = int(self.rate * SWITCH_GAP_MS / 1000)
        if journal is None or frames <= 0:
            return
        shape = (frames, self.channels) if self.channels > 1 else (frames,)
        payload = np.zeros(shape, dtype=self.dtype).tobytes()
        if journal.append(payload):
            self._recorded_bytes += len(payload)
            self._recorded_sample_frames += frames

    def _retire_stream(self, stream) -> None:
        if stream is None:
            return
        closer = threading.Thread(
            target=self._close_stream, args=(stream,), name="dictation-close-lost-mic", daemon=True,
        )
        closer.start()
        closer.join(LOST_STREAM_CLOSE_TIMEOUT_S)
        if closer.is_alive():
            logger.warning("The lost microphone's stream is still closing")

    def _log_post_roll(self, reason: str) -> None:
        """One INFO line per stop, so log audits can measure the post-roll."""
        if not self._stop_requested_at:
            return
        elapsed_ms = (time.monotonic() - self._stop_requested_at) * 1000.0
        with self._callback_lock:
            gate = self._post_roll_gate
            audio_ms = gate.frames_after_stop * 1000.0 / self.rate
            detail = gate.describe()
        logger.info(
            "Post-roll ended by %s after %.0f ms (%.0f ms of audio after stop; %s)",
            reason,
            elapsed_ms,
            audio_ms,
            detail,
        )

    def _calculate_and_report_level(
        self, audio_data: np.ndarray, *, rms_level: Optional[float] = None
    ):
        try:
            if len(audio_data) > 0:
                if rms_level is None:
                    if self.dtype not in (np.int16, np.float32):
                        return
                    rms_level = _block_rms_normalized(audio_data)
                elif self.dtype not in (np.int16, np.float32):
                    return

                self._current_audio_level = (
                    self._level_smoothing * self._current_audio_level +
                    (1.0 - self._level_smoothing) * rms_level
                )

                self._current_audio_level = max(0.0, min(1.0, self._current_audio_level))

                if self.audio_level_callback:
                    self.audio_level_callback(self._current_audio_level)

        except Exception:
            # Never log on PortAudio's real-time callback thread.
            pass

    def save_recording(self, filename: str = None, *,
                       allow_incomplete: bool = False) -> bool:
        """Atomically stream captured PCM into a WAV file.

        An ordinary save refuses capture loss. The failure-preservation path
        may explicitly save intact journal bytes as a partial recording.
        """
        filename = filename or self.output_file

        journal = self._audio_spool
        if not self._capture_saveable(journal, allow_incomplete):
            return False

        padding_bytes = self._end_padding_bytes()

        try:
            directory = os.path.dirname(os.path.abspath(filename)) or os.curdir
            temp_fd, temp_path = tempfile.mkstemp(suffix='.wav', dir=directory)

            try:
                with self._callback_lock:
                    if journal is None or journal.written_bytes <= 0:
                        os.close(temp_fd)
                        temp_fd = -1
                        os.remove(temp_path)
                        logger.warning("No audio data to save")
                        return False
                    recorded_bytes = journal.written_bytes
                    recorded_sample_frames = recorded_bytes // (self.channels * np.dtype(self.dtype).itemsize)
                with os.fdopen(temp_fd, 'wb') as temp_file:
                    temp_fd = -1
                    self._write_wav_file(temp_file, journal, padding_bytes)

                os.replace(temp_path, filename)
                temp_path = ""
                self._log_saved(filename, recorded_bytes, recorded_sample_frames, padding_bytes)
                return True

            except Exception:
                if temp_fd >= 0:
                    os.close(temp_fd)
                    temp_fd = -1
                if temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
                raise

        except Exception as e:
            logger.error(f"Failed to save audio to {filename}: {e}", exc_info=True)
            return False

    def _capture_saveable(self, journal, allow_incomplete: bool) -> bool:
        """Finish the journal and decide whether its audio may be saved; reports any loss."""
        if journal is not None and not journal.finish():
            self._fail_capture(
                'Recording storage did not finish; audio kept for recovery.'
            )
            return False
        if journal is not None and journal.error:
            self._fail_capture(journal.error)
            return False
        if self.dropped_frames and not self.last_capture_error:
            self._fail_capture(
                'Audio blocks were lost; the partial recording was kept.'
            )
        if self.last_capture_error and not allow_incomplete:
            logger.warning('Refusing to save an incomplete recording as complete')
            return False
        return True

    def _end_padding_bytes(self) -> bytes:
        """Trailing silence: it prevents some ASR models from dropping the last word."""
        padding_samples = 0
        if config.END_PADDING_MS > 0:
            padding_samples = int(self.rate * (config.END_PADDING_MS / 1000.0))
        if padding_samples <= 0:
            return b''
        if self.channels > 1:
            silence_shape = (padding_samples, self.channels)
        else:
            silence_shape = (padding_samples,)
        return np.zeros(silence_shape, dtype=self.dtype).tobytes()

    def _write_wav_file(self, temp_file, journal, padding_bytes: bytes) -> None:
        with wave.open(temp_file, 'wb') as wf:
            wf.setnchannels(self.channels)
            wf.setsampwidth(np.dtype(self.dtype).itemsize)
            wf.setframerate(self.rate)
            journal.copy_into(wf)
            if padding_bytes:
                wf.writeframesraw(padding_bytes)
        _stamp_origination(temp_file)
        temp_file.flush()
        os.fsync(temp_file.fileno())

    def _log_saved(self, filename: str, recorded_bytes: int, recorded_sample_frames: int,
                   padding_bytes: bytes) -> None:
        total_bytes = recorded_bytes + len(padding_bytes)
        if padding_bytes:
            logger.info(f"Appended {config.END_PADDING_MS}ms of silence to protect the tail of the recording")
        logger.info(
            f"Audio saved to {filename} at {time.strftime('%Y-%m-%d %H:%M:%S')} "
            f"- {recorded_sample_frames} sample frames, {total_bytes} bytes, "
            f"{self.get_recording_duration():.2f}s"
        )

    def get_recording_duration(self) -> float:
        """Return captured duration in seconds."""
        with self._callback_lock:
            return self._recorded_sample_frames / self.rate

    def has_recording_data(self) -> bool:
        """Return whether audio frames have been captured."""
        with self._callback_lock:
            return self._recorded_bytes > 0

    def read_recorded_bytes(self, offset: int) -> Optional[bytes]:
        """Return the PCM captured from byte ``offset`` on, as the WAV will hold it.

        Lets a reader follow a recording in progress (incremental dictation)
        without the streaming callback, which the live preview owns. The
        reader sees only the prefix committed by the journal writer, using
        its own file handle. Returns None when the capture no longer reaches
        ``offset``: it was cleared or restarted since.
        """
        spool = self._audio_spool
        if spool is None:
            return b'' if offset == 0 else None
        return spool.read_from(offset)

    def cancel_recording(self) -> None:
        """Throw the capture away: end post-roll now and keep nothing after it.

        A bare clear lets the stream refill a fresh spool until post-roll
        ends, so a stop pressed in that window (the record hotkey in toggle
        mode, or a push-and-hold release) would save and paste audio the user
        had just discarded.
        """
        with self._callback_lock:
            self._capture_canceled = True
        if self.is_recording:
            self.stop_recording()
            self._end_post_roll("cancel")
        self.clear_recording_data(discard=True, wait=False)

    @property
    def capture_canceled(self) -> bool:
        """True from ``cancel_recording`` until the next recording starts."""
        return self._capture_canceled

    def clear_recording_data(self, *, discard=False, wait=True):
        """Release capture resources; preserve unacknowledged sessions on disk."""
        with self._callback_lock:
            old_bytes = self._recorded_bytes
            self._session_token = object()
            spool, self._audio_spool = self._audio_spool, None
            self._recorded_bytes = 0
            self._recorded_sample_frames = 0
        if spool is not None:
            if wait:
                spool.close(discard=discard)
            else:
                if discard:
                    spool._discard = True
                def release():
                    try:
                        spool.close(discard=discard)
                    except Exception:
                        logger.exception('Could not release recording journal')
                thread = threading.Thread(target=release, name='dictation-release', daemon=True)
                self._retiring_writers = [t for t in self._retiring_writers if t.is_alive()]
                self._retiring_writers.append(thread)
                thread.start()

        logger.info(f"Cleared recording data. Old byte count: {old_bytes}")

    def acknowledge_recording(self):
        """Remove the journal only after durable history/audio persistence."""
        self.clear_recording_data(discard=True)

    def cleanup(self):
        """Clean up audio resources."""
        try:
            if self.is_recording:
                self.stop_recording()
                # The data is cleared below, so nothing needs the post-roll.
                self._end_post_roll("cleanup")
                # The thread clears recording_thread as it exits; keep a local.
                thread = self.recording_thread
                if thread and thread.is_alive():
                    thread.join(timeout=0.5)
                    if thread.is_alive():
                        logger.warning("Recording thread did not finish during cleanup timeout")

            if self.stream:
                try:
                    self.stream.stop()
                    self.stream.close()
                except Exception:
                    pass  # Best effort during cleanup: the stream may already be closed.
                audio_devices.unregister_stream(self.stream)
                self.stream = None

            self.clear_recording_data()
            for thread in self._retiring_writers:
                thread.join(timeout=0.5)

            logger.info("Audio recorder cleaned up")

        except Exception as e:
            logger.warning("Error during audio recorder cleanup: %s", e, exc_info=True)
