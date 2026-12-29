"""Decode a long dictation's completed windows while it is still recorded.

``LocalSpeechBackend.transcribe(path)`` resamples the saved WAV to 16 kHz and
decodes it in ``windows()`` of at most 30 s, each split chosen from the audio
before it alone. A window that is complete while the user is still speaking
is therefore cut identically from the saved file, provided the 16 kHz stream
matches bit for bit, and the engines decode identical input identically. A
``DictationSession`` follows the recorder, runs its PCM through the same
resampler and splitter, and decodes each window as it completes, so the stop
only waits for the last partial window.

The saved file stays the source of truth. At stop the session checks that the
audio it followed is exactly the start of the saved WAV, takes the rest
(post-roll and end padding) from the file itself, and checks the resampled
length against the file's. Any doubt (an engine reload or switch, a cancel, a
meeting, a language or vocabulary change, an error, a mismatch) discards the
early text and the caller decodes the whole file as before, so the transcript
is always the one that path would produce.

Early windows decode with the dictation's RecognitionContext from its start.
The final pass reads the context again; a different one (the language was
switched, the dictionary edited) means the early text cannot be reused.

A native preview holds its own stream open instead, so no session follows
it. For a model whose streamed text is as good as its file decode (the
catalog's ``stream_final``), a long dictation pastes what that stream
finished with at stop, provided the engine reports hearing as much audio as
was recorded (``stream_final_text``).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import wave
import zlib
from collections.abc import Callable
from typing import Optional

import numpy as np

from config import config
from services.local_asr.audio import (
    MAX_SAMPLES,
    SAMPLE_RATE,
    WindowSplitter,
    make_pcm_frame,
    resampler,
    windows,
)

logger = logging.getLogger(__name__)


class _Mismatch(Exception):
    """The followed audio cannot be proven to be the saved recording."""


def _same_file(first: str, second: str) -> bool:
    return os.path.normcase(os.path.abspath(first)) == os.path.normcase(os.path.abspath(second))


class DictationSession:
    """One recording's early decode.

    ``poll`` runs on the session's daemon thread until the capture ends or the
    session is stopped; ``finish`` stops and joins that thread before it
    touches the decode state, so the state itself needs no lock. ``discard``
    only raises flags and never waits for a window in flight.
    """

    def __init__(self, controller, backend, recorder, *, poll_sec: Optional[float] = None,
                 recognition=None):
        self._controller = controller
        self.backend = backend
        self.recorder = recorder
        self.recognition = recognition
        self._poll_sec = (
            config.INCREMENTAL_DICTATION_POLL_SEC if poll_sec is None else poll_sec
        )
        self._generation = backend.generation
        # Set when the first window's worth of audio has been captured.
        self._language: Optional[str] = None
        self._phrases: tuple[str, ...] = ()
        self._resampler = None
        self._splitter = WindowSplitter()
        # Recorder bytes already fed to the resampler, and their CRC-32.
        self._consumed = 0
        self._crc = 0
        # Completed windows not yet decoded, and the decoded windows' text.
        self._ready: list[tuple[float, np.ndarray]] = []
        self._texts: list[str] = []
        self._fingerprints: list[tuple[float, int, bytes]] = []
        self._invalid: Optional[str] = None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="incremental-dictation", daemon=True
        )

    @classmethod
    def create(cls, controller, recognition=None) -> Optional["DictationSession"]:
        """A session for the recording just started, or None where it cannot help."""
        from transcriber.optional_backend import LocalSpeechBackend

        backend = getattr(controller, "current_backend", None)
        recorder = getattr(controller, "recorder", None)
        if not isinstance(backend, LocalSpeechBackend):
            return None
        from services.local_asr.catalog import model_supports

        if (
            backend.backend_id not in config.INCREMENTAL_DICTATION_BACKENDS
            or not model_supports(getattr(backend, "model_name", None), backend.backend_id, "incremental")
        ):
            return None
        if not backend.is_available() or backend.should_cancel:
            return None
        # A native preview (Nemotron) holds a stream session open on the same
        # recognizer for the whole recording. The file path never decodes
        # with one open and nothing has verified that offline decodes
        # interleaved with it match, so such recordings take the file path.
        from services.speech.streaming_transcriber import NativeStreamingTranscriber

        if isinstance(
            getattr(controller, "streaming_transcriber", None), NativeStreamingTranscriber
        ):
            return None
        # The session rebuilds frames from raw PCM; only the recorder's own
        # mono int16 format is verified to resample exactly like the file.
        if getattr(recorder, "channels", None) != 1:
            return None
        if np.dtype(getattr(recorder, "dtype", None)) != np.int16:
            return None
        return cls(controller, backend, recorder, recognition=recognition)

    @property
    def early_windows(self) -> int:
        """Windows decoded before ``finish``."""
        return len(self._texts)

    def start(self, wait_for_host: Callable[[], bool] | None = None) -> None:
        self._wait_for_host = wait_for_host
        self._thread.start()

    def discard(self, reason: str = "discarded") -> None:
        """Drop the early text and stop following; never blocks."""
        self._invalidate(reason)
        self._stop.set()

    def _invalidate(self, reason: str) -> None:
        if self._invalid is None:
            self._invalid = reason
            logger.info("Incremental dictation abandoned: %s", reason)

    def _run(self) -> None:
        try:
            if self._wait_for_host is not None and not self._wait_for_host():
                return
            while self.poll():
                self._stop.wait(self._poll_sec)
        except Exception as exc:
            logger.warning("Incremental dictation polling failed", exc_info=True)
            self._invalidate(f"{type(exc).__name__}: {exc}")

    def poll(self) -> bool:
        """Take newly captured audio and decode any window it completes.

        Returns whether to keep polling: False once the capture has ended or
        the session was stopped or invalidated.
        """
        # Read first: once capture has ended, the read below gets all of it.
        recording = bool(self.recorder.is_recording)
        if self._stop.is_set() or self._invalid:
            return False
        if self._resampler is None:
            # No window completes before a full window of audio exists, so a
            # short dictation costs one duration check per poll.
            if self.recorder.get_recording_duration() < MAX_SAMPLES / SAMPLE_RATE:
                return recording
            self._resampler = resampler()
            self._language, self._phrases = self._inputs()
        # Also how the thread ends promptly at shutdown, when every engine is
        # cleaned up.
        reason = self._stale()
        if reason:
            self._invalidate(reason)
            return False
        data = self.recorder.read_recorded_bytes(self._consumed)
        if data is None:
            self._invalidate("the capture was cleared")
            return False
        usable = len(data) - len(data) % 2
        if usable:
            self._crc = zlib.crc32(memoryview(data)[:usable], self._crc)
            self._consumed += usable
            self._push(np.frombuffer(data, dtype=np.int16, count=usable // 2))
        self._decode_ready()
        return recording and not self._stop.is_set() and not self._invalid

    def _push(self, samples: np.ndarray) -> None:
        if not len(samples):
            return
        # Mirror the frames windows() hands the resampler (PyAV when installed,
        # PcmFrame/NumpyAudioResampler otherwise).
        frame = make_pcm_frame(samples, self.recorder.rate)
        self._ready.extend(self._splitter.push(self._resampler.resample(frame)))

    def _decode_ready(self) -> None:
        while self._ready and not self._stop.is_set():
            reason = self._stale()
            if reason:
                self._invalidate(reason)
                return
            offset, audio = self._ready[0]
            started = time.perf_counter()
            try:
                text = self.backend.decode_window(audio, self._language, **self._phrase_options())
            except Exception as exc:
                self._invalidate(f"early decode failed: {exc}")
                return
            # A reload during the decode would mix two workers' text.
            reason = self._stale()
            if reason:
                self._invalidate(reason)
                return
            self._ready.pop(0)
            self._texts.append(text)
            self._fingerprints.append(self._fingerprint(offset, audio))
            logger.info(
                "Decoded window %d (%.1f-%.1f s) while recording in %.0f ms",
                len(self._texts), offset, offset + len(audio) / SAMPLE_RATE,
                (time.perf_counter() - started) * 1000,
            )

    def _stale(self) -> Optional[str]:
        """Why text decoded now could differ from the file path's, or None."""
        if self._invalid:
            return self._invalid
        backend = self.backend
        if backend.generation != self._generation:
            return "the engine was reloaded, released, or canceled"
        if backend.should_cancel:
            return "the transcription was canceled"
        if getattr(self._controller, "current_backend", None) is not backend:
            return "the speech engine was switched"
        if getattr(self._controller, "recorder", None) is not self.recorder:
            return "the audio device was switched"
        is_meeting_active = getattr(self._controller, "is_meeting_active", None)
        if callable(is_meeting_active) and is_meeting_active():
            return "a meeting started"
        if self._language is not None and self._inputs() != (self._language, self._phrases):
            return "the language or vocabulary changed"
        return None

    def _inputs(self) -> tuple[str, tuple[str, ...]]:
        """The language and phrases a decode for this dictation sends now."""
        return self.backend.recognition_inputs(self.recognition)

    def _phrase_options(self) -> dict:
        # Only a vocabulary adds an argument, so a decode without one is
        # called exactly as before recognition contexts.
        return {"phrases": self._phrases} if self._phrases else {}

    def matches(self, recognition) -> bool:
        """Whether a final pass with ``recognition`` decodes like these windows."""
        return _context_key(recognition) == _context_key(self.recognition)

    def finish(self, audio_path: str) -> Optional[str]:
        """The saved recording's transcript, or None to decode the file instead.

        None when nothing was decoded early (a short dictation falls straight
        through) or when the early text cannot be proven to match.
        """
        self._stop.set()
        thread = self._thread
        if thread.is_alive() and thread is not threading.current_thread():
            # Wait out a window in flight, as transcribe() would queue behind
            # it on the decode lock. The job is transcribing by now, so mark
            # the engine busy: a cancel press then tears the worker down and
            # ends that decode instead of only flagging the job.
            self.backend.is_transcribing = True
            try:
                thread.join()
            finally:
                self.backend.is_transcribing = False
        if self._invalid or not self._texts:
            return None
        early = len(self._texts)
        started = time.perf_counter()
        try:
            texts = self.backend.transcribe_windows(
                self._verified_final_windows(audio_path), self._language,
                **self._phrase_options(),
            )
            reason = self._stale()
            if reason:
                raise _Mismatch(reason)
        except Exception as exc:
            # Cancels land here too; the file path then raises them itself.
            self._invalidate(str(exc) or type(exc).__name__)
            return None
        logger.info(
            "Incremental dictation: %d window(s) decoded while recording, "
            "%d at stop in %.0f ms",
            early, len(texts), (time.perf_counter() - started) * 1000,
        )
        return self.backend.join_texts(self._texts + texts)

    @staticmethod
    def _fingerprint(offset: float, audio: np.ndarray) -> tuple[float, int, bytes]:
        return offset, len(audio), hashlib.sha256(audio.tobytes()).digest()

    def _verified_final_windows(self, audio_path: str):
        """Only reuse early decodes when every window matches the saved WAV.

        PyAV may resample a stream and a decoded file differently on some
        platforms even when the source PCM and total sample count agree.
        Recognition must therefore use the saved file if any window differs.
        """
        file_windows = windows(audio_path)
        try:
            for fingerprint in self._fingerprints:
                saved = next(file_windows, None)
                if saved is None or self._fingerprint(*saved) != fingerprint:
                    raise _Mismatch("the saved file's early window differs")
            for live in self._final_windows(audio_path):
                saved = next(file_windows, None)
                if saved is None or self._fingerprint(*saved) != self._fingerprint(*live):
                    raise _Mismatch("the saved file's final window differs")
                yield live
            if next(file_windows, None) is not None:
                raise _Mismatch("the saved file has an extra window")
        finally:
            file_windows.close()

    def _final_windows(self, audio_path: str):
        """Yield the windows left at stop, once the saved file is verified.

        Runs inside ``transcribe_windows``, under the decode lock and with the
        engine marked busy, as ``windows()`` does for a file.
        """
        reason = self._stale()
        if reason:
            raise _Mismatch(reason)
        with wave.open(audio_path, "rb") as saved:
            layout = (saved.getnchannels(), saved.getsampwidth(), saved.getframerate())
            frames = saved.getnframes()
            pcm = saved.readframes(frames)
        if layout != (1, 2, self.recorder.rate):
            raise _Mismatch(f"the saved WAV is {layout}, not the recorder's format")
        if len(pcm) != frames * 2 or len(pcm) < self._consumed:
            raise _Mismatch("the saved WAV is shorter than the audio followed")
        if zlib.crc32(memoryview(pcm)[:self._consumed]) != self._crc:
            raise _Mismatch("the saved WAV does not start with the audio followed")
        # The rest of the recording and the end padding, straight from the file.
        self._push(np.frombuffer(pcm, dtype=np.int16, offset=self._consumed))
        self._ready.extend(self._splitter.push(self._resampler.resample(None)))
        self._ready.extend(self._splitter.finish())
        # The swr flush lands within a sample of the ideal count for any
        # input over 1000 frames. Window bytes are checked against the file
        # separately, since resampling can differ by platform.
        expected = frames * SAMPLE_RATE / self.recorder.rate
        if abs(self._splitter.total - expected) >= 1:
            raise _Mismatch(
                f"resampled {self._splitter.total} samples where the file "
                f"holds {expected:.1f}"
            )
        ready, self._ready = self._ready, []
        yield from ready


def _context_key(recognition) -> tuple[str, tuple[str, ...]]:
    if not recognition:
        return "", ()
    return recognition.language, tuple(recognition.phrases)


def stream_final_text(backend, finished, recorded_sec: float) -> Optional[str]:
    """A finished preview stream's text as the transcript, or None to decode the file.

    Only for the stream's own engine, unreloaded, on a ``stream_final``
    model, and only past ``config.STREAM_FINAL_MIN_SEC``: a shorter
    dictation's file decode is quick and a little more accurate. The engine
    must report the stream heard the recorded length, so a dropped block,
    a microphone switch's gap or a restarted stream means the file decode.
    """
    from services.local_asr.catalog import MODELS

    model = MODELS.get(getattr(backend, "model_name", None))
    if (finished.backend is not backend or not (model and model.stream_final)
            or finished.generation != getattr(backend, "generation", None)):
        return None
    if recorded_sec < config.STREAM_FINAL_MIN_SEC:
        return None
    if abs(recorded_sec - finished.audio_sec) > config.STREAM_FINAL_TOLERANCE_SEC:
        logger.info("Live stream heard %.2f s of a %.2f s dictation; decoding the file",
                    finished.audio_sec, recorded_sec)
        return None
    logger.info("Using the live stream's final text for a %.1f s dictation", recorded_sec)
    return finished.text


class IncrementalDictation:
    """The transcription runtime's slot for the dictation being recorded."""

    def __init__(self):
        self._lock = threading.Lock()
        self._session: Optional[DictationSession] = None
        #: ``(FinishedStream, recorded seconds)`` of the stopped dictation.
        self._stream_final: Optional[tuple] = None

    def start(
        self, controller, *, recognition=None, wait_for_host: Callable[[], bool] | None = None,
    ) -> None:
        """Follow the recording that just started, where its engine allows.

        ``recognition`` is the job's RecognitionContext; early windows
        decode with it.
        """
        try:
            session = DictationSession.create(controller, recognition)
        except Exception:
            logger.exception("Incremental dictation could not start")
            session = None
        with self._lock:
            previous, self._session = self._session, session
            self._stream_final = None
        if previous is not None:
            previous.discard("a new recording started")
        if session is not None:
            session.start(wait_for_host)

    def discard(self) -> None:
        """Drop the session of a canceled recording without waiting on it."""
        with self._lock:
            session, self._session = self._session, None
            self._stream_final = None
        if session is not None:
            session.discard("the recording was canceled")

    def keep_stream_final(self, finished, recorded_sec: float) -> None:
        """Hold the stopped dictation's native preview stream for ``transcribe``.

        ``finished`` is the preview's ``FinishedStream``, or None when it has
        none; ``recorded_sec`` is the recorder's captured length.
        """
        with self._lock:
            self._stream_final = None if finished is None else (finished, recorded_sec)

    def transcribe(self, backend, audio_path: str, *, recognition=None,
                   word_timestamps: bool = False) -> str:
        """``backend.transcribe(audio_path)``, reusing this dictation's early windows.

        Only the dictation's own recording can use them, and only when the
        final pass's ``recognition`` is the one they decoded with; an upload
        or a retranscribe takes the plain path and drops any stale session.
        ``word_timestamps`` applies to a decode of the whole file; reused
        early windows carry no timings.
        """
        with self._lock:
            session, self._session = self._session, None
            kept, self._stream_final = self._stream_final, None
        if kept is not None and _same_file(audio_path, config.RECORDED_AUDIO_FILE):
            # The preview's stream decoded the whole dictation already; its
            # engine takes no vocabulary, so the context cannot change it.
            text = stream_final_text(backend, *kept)
            if text is not None:
                return text
        if session is not None:
            if not (
                session.backend is backend
                and _same_file(audio_path, config.RECORDED_AUDIO_FILE)
                and _same_file(audio_path, session.recorder.output_file)
            ):
                session.discard("the job is not this recording's")
            elif not session.matches(recognition):
                session.discard("the dictation's language or vocabulary changed")
            else:
                text = session.finish(audio_path)
                if text is not None:
                    return text
        options: dict = {}
        if recognition:
            options["recognition"] = recognition
        if word_timestamps:
            options["word_timestamps"] = True
        return backend.transcribe(audio_path, **options)
