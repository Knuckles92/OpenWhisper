"""Playback of saved dictation audio and bundled recording cues.

History playback stops when a recording or meeting starts. The bundled
cues and saved recordings share one format (mono 16-bit PCM WAV at
config.SAMPLE_RATE), so there is no decoder here.

Uses its own sounddevice OutputStream rather than ``sd.play``, which shares
one module-wide stream with anything else that calls it.
"""

from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import wave
from collections.abc import Callable
from contextlib import contextmanager
from functools import lru_cache, partial

import numpy as np

from config import bundle_root, config
from services.audio import audio_devices

logger = logging.getLogger(__name__)
_USE_WASAPI = sys.platform == "win32"


class UnsupportedAudio(ValueError):
    """The file isn't a recording this player plays."""


def recording_frames(path: str) -> int:
    """How many frames the recording at ``path`` holds; reads only its header.

    Raises:
        UnsupportedAudio: Not a WAV in the recorder's format, or empty.
        OSError: The file can't be read.
    """
    try:
        with wave.open(path, "rb") as wav:
            supported = (
                wav.getcomptype() == "NONE"
                and wav.getnchannels() == config.CHANNELS
                and wav.getsampwidth() == np.dtype(config.AUDIO_FORMAT).itemsize
                and wav.getframerate() == config.SAMPLE_RATE
            )
            frames = wav.getnframes()
    except (wave.Error, EOFError) as exc:
        raise UnsupportedAudio("not a WAV recording") from exc
    if not supported:
        raise UnsupportedAudio("not in the recorder's format")
    if frames <= 0:
        raise UnsupportedAudio("the recording is empty")
    return frames


def _read_samples(path: str, frames: int) -> np.ndarray:
    with wave.open(path, "rb") as wav:
        data = wav.readframes(frames)
    return np.frombuffer(data, dtype="<i2")


@lru_cache(maxsize=3)
def _cue_samples(cue: str) -> np.ndarray:
    path = os.path.join(bundle_root(), "ui_qt", "assets", "sounds", cue + ".wav")
    return _read_samples(path, recording_frames(path))


@contextmanager
def _audio_worker():
    # WASAPI needs COM on the thread that starts the stream, even when
    # sounddevice was already initialized on the main thread.
    if sys.platform != "win32":
        yield
        return
    import ctypes

    ole32 = ctypes.windll.ole32
    initialized = ole32.CoInitializeEx(None, 0) >= 0
    try:
        yield
    finally:
        if initialized:
            ole32.CoUninitialize()


def warm_recording_cues() -> None:
    """Run after first paint. Pay the first WASAPI open cost without playing audio."""
    try:
        from services.settings import SettingsKey, settings_manager

        key = SettingsKey.RECORDING_SOUNDS
        if not key.read(settings_manager.load_settings((key,))):
            return
        for cue in ("start", "finish", "cancel"):
            _cue_samples(cue)
        player().prepare_cues()
    except Exception:
        logger.debug("Could not preload recording sounds", exc_info=True)


class _Playback:
    """One play() call, from loading its file to its end."""

    def __init__(self, session: int, path: str, frames: int,
                 on_finished: Callable[[], None] | None):
        self.session = session
        self.path = path
        self.frames = frames
        self.on_finished = on_finished
        self.samples: np.ndarray | None = None
        #: Frames handed to the device so far; written only by its callback.
        self.position = 0
        self.stream = None
        self.done = False


class _CueOutput:
    """One worker owns the WASAPI stream from open to close, stopped while idle."""

    def __init__(self, owner: AudioPlayer):
        self.owner = owner
        self.pending: queue.SimpleQueue[_Playback | None] = queue.SimpleQueue()
        self.ended = threading.Event()
        self.playback: _Playback | None = None
        self.stream = None
        self.thread = threading.Thread(target=self.run, name="recording-cues", daemon=True)
        self.thread.start()

    def _fill(self, outdata, frames, timing, status):
        playback = self.playback
        if playback is None or playback.done:
            outdata.fill(0)
            return
        self.owner._fill(playback, outdata, frames, timing, status)

    def _open(self):
        sd = self.owner._sounddevice()
        with audio_devices.portaudio_lock:
            # The usual MME default buffers ~180 ms, longer than a cue.
            for api in sd.query_hostapis():
                if api["name"] == "Windows WASAPI" and api["default_output_device"] >= 0:
                    self.stream = sd.OutputStream(
                        device=api["default_output_device"], samplerate=config.SAMPLE_RATE,
                        channels=1, dtype="int16", latency="low",
                        extra_settings=sd.WasapiSettings(auto_convert=True),
                        prime_output_buffers_using_stream_callback=True,
                        callback=self._fill, finished_callback=self.ended.set,
                    )
                    audio_devices.register_stream(self.stream, release_idle=self.owner.release_cues)
                    break

    def run(self):
        with _audio_worker():
            try:
                self._open()
            except Exception:
                logger.debug("WASAPI unavailable, using default output", exc_info=True)
            try:
                while (playback := self.pending.get()) is not None:
                    if not self.owner._is_current(playback):
                        continue
                    if self.stream is None:
                        self.owner._start(playback, cue=True)
                        continue
                    try:
                        self._play(playback)
                    except Exception:
                        logger.debug("WASAPI cue failed", exc_info=True)
                        _close(self.stream)
                        self.stream = None
                        if not playback.position and self.owner._is_current(playback):
                            self.owner._start(playback, cue=True)
                            continue
                    finally:
                        self.playback = None
                    self.owner._finish(playback)
            finally:
                if self.stream is not None:
                    _close(self.stream)

    def _play(self, playback: _Playback) -> None:
        playback.samples = _cue_samples(playback.path)
        playback.frames = len(playback.samples)
        self.playback = playback
        self.ended.clear()
        with self.owner._lock:
            if self.owner._current is not playback:
                return
            playback.on_finished = self.ended.set
        self.stream.start()
        if not self.ended.wait(timeout=2):
            raise TimeoutError("Recording sound output stalled")
        if not self.owner._is_current(playback):
            self.stream.abort()
        else:
            self.stream.stop()


class AudioPlayer:
    """Plays one file at a time; every method is safe from any thread.

    ``on_finished`` runs once per play(), however it ends (played out,
    stopped, replaced, or failed to start), on whichever thread ended it,
    so it must not touch Qt widgets.
    """

    def __init__(self, sounddevice=None):
        self._sd = sounddevice
        self._lock = threading.Lock()
        # Separate from _lock: PortAudio calls the finished callback, which
        # takes _lock, while abort() runs under this one.
        self._stream_lock = threading.Lock()
        self._current: _Playback | None = None
        self._cues: _CueOutput | None = None
        self._sessions = 0
        self.last_error = ""

    def _sounddevice(self):
        if self._sd is None:
            import sounddevice

            self._sd = sounddevice
        return self._sd

    def play(self, path: str, on_finished: Callable[[], None] | None = None) -> bool:
        """Start playing ``path``; False when playback could not start.

        Only the header is read here; the samples load and the device
        opens on a worker thread.
        """
        try:
            frames = recording_frames(path)
        except (OSError, UnsupportedAudio) as exc:
            self.last_error = str(exc) or type(exc).__name__
            logger.info("WAV playback unavailable: %s", self.last_error)
            return False
        self._queue(path, frames, on_finished)
        return True

    def prepare_cues(self) -> None:
        with self._lock:
            if _USE_WASAPI and self._cues is None:
                self._cues = _CueOutput(self)

    def release_cues(self) -> bool:
        """Release an idle output for a device refresh or app shutdown."""
        with self._lock:
            if self._current is not None:
                return False
            output, self._cues = self._cues, None
        if output is not None:
            output.pending.put(None)
            output.thread.join(timeout=2)
            return not output.thread.is_alive()
        return True

    def _queue(self, path: str, frames: int, on_finished: Callable[[], None] | None,
               *, cue: bool = False) -> None:
        self.stop()
        with self._lock:
            self._sessions += 1
            playback = _Playback(self._sessions, path, frames, on_finished)
            self._current = playback
            self.last_error = ""
            if cue and _USE_WASAPI:
                if self._cues is None:
                    self._cues = _CueOutput(self)
                self._cues.pending.put(playback)
                return
        threading.Thread(
            target=self._start, args=(playback,), kwargs={"cue": cue},
            name="recording-cue" if cue else "history-playback", daemon=True,
        ).start()

    def _start(self, playback: _Playback, *, cue: bool = False) -> None:
        try:
            if cue:
                playback.samples = _cue_samples(playback.path)
                playback.frames = len(playback.samples)
            else:
                playback.samples = _read_samples(playback.path, playback.frames)
            if not self._is_current(playback):
                return
            sd = self._sounddevice()
            with audio_devices.portaudio_lock:
                stream = sd.OutputStream(
                    samplerate=config.SAMPLE_RATE,
                    channels=1,
                    dtype="int16",
                    callback=partial(self._fill, playback),
                    finished_callback=partial(self._finished, playback),
                    **({"latency": "low", "prime_output_buffers_using_stream_callback": True} if cue else {}),
                )
                audio_devices.register_stream(stream)
        except Exception as exc:
            self.last_error = str(exc) or type(exc).__name__
            logger.warning("WAV playback couldn't start: %s", self.last_error, exc_info=True)
            self._finish(playback)
            return
        with self._stream_lock:
            if not self._is_current(playback):
                _close(stream)
                return
            playback.stream = stream
            try:
                stream.start()
            except Exception as exc:
                self.last_error = str(exc) or type(exc).__name__
                logger.warning("WAV playback couldn't start: %s", self.last_error, exc_info=True)
                playback.stream = None
                _close(stream)
                failed = True
            else:
                failed = False
        if failed:
            self._finish(playback)

    def _fill(self, playback: _Playback, outdata, frames, _time, _status) -> None:
        """PortAudio's callback: the next block, then silence and a stop."""
        start = playback.position
        chunk = playback.samples[start:start + frames]
        count = len(chunk)
        outdata[:count, 0] = chunk
        playback.position = start + count
        if count < frames:
            outdata[count:] = 0
            raise self._sd.CallbackStop

    def _finished(self, playback: _Playback) -> None:
        """PortAudio's finished callback; the stream can't be closed from in here."""
        self._finish(playback)
        threading.Thread(
            target=self._release, args=(playback,), name="history-playback-close", daemon=True,
        ).start()

    def _release(self, playback: _Playback) -> None:
        with self._stream_lock:
            stream, playback.stream = playback.stream, None
            if stream is not None:
                _close(stream)

    def _is_current(self, playback: _Playback) -> bool:
        with self._lock:
            return self._current is playback

    def _finish(self, playback: _Playback) -> None:
        with self._lock:
            if playback.done:
                return
            playback.done = True
            if self._current is playback:
                self._current = None
        if playback.on_finished is not None:
            try:
                playback.on_finished()
            except Exception:
                logger.warning("A playback finished callback raised", exc_info=True)

    def stop(self) -> None:
        with self._lock:
            playback, self._current = self._current, None
        if playback is None:
            return
        with self._stream_lock:
            stream, playback.stream = playback.stream, None
            if stream is not None:
                try:
                    stream.abort()
                except Exception:
                    logger.debug("Could not abort history playback", exc_info=True)
                _close(stream)
        self._finish(playback)

    @property
    def is_playing(self) -> bool:
        """True from play() until the recording ends or is stopped."""
        with self._lock:
            return self._current is not None

    @property
    def session(self) -> int:
        """Which play() call is current, or 0 when nothing plays."""
        with self._lock:
            return self._current.session if self._current is not None else 0

    @property
    def path(self) -> str:
        """The recording playing now, or ""."""
        with self._lock:
            return self._current.path if self._current is not None else ""

    @property
    def position(self) -> float:
        """Seconds played of the current recording, or 0."""
        with self._lock:
            current = self._current
        return current.position / config.SAMPLE_RATE if current is not None else 0.0

    @property
    def duration(self) -> float:
        """Length in seconds of the current recording, or 0."""
        with self._lock:
            current = self._current
        return current.frames / config.SAMPLE_RATE if current is not None else 0.0


def _close(stream) -> None:
    try:
        stream.close()
    except Exception:
        logger.debug("Could not close a playback stream", exc_info=True)
    finally:
        audio_devices.unregister_stream(stream)


_player: AudioPlayer | None = None
_player_lock = threading.Lock()


def player() -> AudioPlayer:
    """The process-wide player, created on first use."""
    global _player
    with _player_lock:
        if _player is None:
            _player = AudioPlayer()
        return _player


def play_recording_cue(cue: str) -> None:
    """Queue a bundled sound without reading a file on the capture thread."""
    player()._queue(cue, 0, None, cue=True)


def stop_playback() -> None:
    """Stop any playback, without creating a player; safe from any thread."""
    with _player_lock:
        current = _player
    if current is not None:
        current.stop()
