"""Streaming transcription helpers for the application controller."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Callable, Optional

from PyQt6.QtCore import QObject, pyqtSignal

from config import config
from services.settings import SettingsKey, settings_manager

if TYPE_CHECKING:
    from services.audio.recorder import AudioLevelCallback
else:
    AudioLevelCallback = Callable[[float], None]
from services.runtime.protocols import StreamingHost
from services.runtime.state import StreamingStateLike, resolve_streaming_state
from services.speech.streaming_transcriber import (
    NativeStreamingTranscriber,
    StreamingTranscriber,
)
from transcriber import LocalWhisperBackend

logger = logging.getLogger(__name__)

PREVIEW_UNAVAILABLE_STATUS = (
    "Live preview needs Local Whisper, Parakeet, Parakeet Unified, "
    "Cohere Transcribe 2 Nano, or Nemotron Streaming"
)
REMOTE_PREVIEW_UNAVAILABLE_STATUS = (
    "Live preview needs Parakeet, Parakeet Unified, Cohere Transcribe 2 Nano, "
    "or Nemotron Streaming on {host}"
)
#: For a model too slow to preview with, in an engine whose other models do.
SLOW_MODEL_PREVIEW_STATUS = "Live preview needs a faster model than {model}, such as {faster}"


def _slow_model_reason(family: str, model: Optional[str], host: str = "") -> str:
    """Why ``model`` can't preview though its engine's other models do, or "".

    Cohere Transcribe 2 is the case: Nano previews, the 2B model is too slow
    on a CPU. No model named means the engine's own choice isn't known yet.
    """
    from services.local_asr.catalog import BUILTIN_MODELS, MODELS, model_supports

    entry = MODELS.get(model) if model else None
    if entry is None or entry.backend != family or model_supports(model, family, "preview"):
        return ""
    faster = next(
        (other.label for other in BUILTIN_MODELS.values()
         if other.backend == family and other.preview), "",
    )
    if not faster:
        return PREVIEW_UNAVAILABLE_STATUS
    reason = SLOW_MODEL_PREVIEW_STATUS.format(model=entry.label, faster=faster)
    return f"{reason} on {host}" if host else reason


def preview_unavailable_reason(
    backend_key: str, host: str = "", host_family: Optional[str] = None,
    model: Optional[str] = None,
) -> str:
    """Why the dictation preview can't run on an engine, or "" when it can.

    ``backend_key`` is a ``config.MODEL_VALUE_MAP`` value. The Remote engine
    previews with whatever the host runs, so ``host_family`` decides; until
    it connects that isn't known, and setup checks again once it is.
    ``model`` is the engine's selected model (the host's, for Remote), for
    an engine where only some models preview.
    """
    if backend_key == "remote":
        if host_family is None:
            return ""
        if host_family in config.STREAMING_PREVIEW_BACKENDS:
            return _slow_model_reason(host_family, model, host or "the paired computer")
        return REMOTE_PREVIEW_UNAVAILABLE_STATUS.format(host=host or "the paired computer")
    if backend_key == "local_whisper":
        return ""
    if backend_key in config.STREAMING_PREVIEW_BACKENDS:
        return _slow_model_reason(backend_key, model)
    return PREVIEW_UNAVAILABLE_STATUS


class StreamingRuntime(QObject):
    """Owns streaming transcription setup and lifecycle."""

    # Preview text and overlay changes come from the streaming worker thread;
    # this object is created on the Qt thread, so their slots run there.
    partial_transcription = pyqtSignal(str, bool)
    streaming_text_update = pyqtSignal(str, bool)
    streaming_overlay_show = pyqtSignal()
    streaming_overlay_hide = pyqtSignal()
    # Hop streaming setup onto the Qt main thread after an engine load.
    streaming_setup_requested = pyqtSignal()

    def __init__(
        self,
        controller: StreamingHost,
        state: Optional[StreamingStateLike] = None,
    ):
        super().__init__()
        self.controller = controller
        self._state = resolve_streaming_state(controller, state)
        self._stopping = False
        #: ``_engine_identity()`` when the current preview was set up.
        self._configured_for: Optional[tuple] = None

    def connect_signals(self) -> None:
        ui = self.controller.ui_controller
        self.streaming_setup_requested.connect(self.setup_streaming)
        self.partial_transcription.connect(ui.main_window.set_partial_transcription)
        self.streaming_text_update.connect(ui.update_streaming_text)
        self.streaming_text_update.connect(self.controller._publish_preview)
        self.streaming_overlay_show.connect(ui.show_streaming_overlay)
        self.streaming_overlay_hide.connect(ui.hide_streaming_overlay)

    def setup_audio_level_callback(self) -> None:
        def audio_level_callback(level: float) -> None:
            levels = [level] * 20
            self.controller.ui_controller.update_audio_levels(levels)

        callback: AudioLevelCallback = audio_level_callback
        self.controller.recorder.set_audio_level_callback(callback)

    def setup_streaming(self) -> None:
        if self._state.transcriber is not None:
            # A remote engine asks again after every reload, since the host
            # may run a different engine than when this preview was built.
            # A preview that still fits, or that a recording is using, stays.
            if (self.controller.recorder.is_recording
                    or self._configured_for == self._engine_identity()):
                return
            self._cleanup_streaming_resources()
        self._configure_streaming(initial_setup=True)

    def _engine_identity(self) -> tuple:
        backend = self.controller.current_backend
        return (backend, getattr(backend, "backend_id", None), getattr(backend, "model_name", None))

    def reconfigure_streaming(self) -> None:
        """Reconfigure streaming transcriber based on current settings."""
        logger.info("Reconfiguring streaming transcription...")

        if self.controller.recorder.is_recording:
            logger.warning("Cannot reconfigure streaming while recording")
            self.controller.ui_controller.set_status(
                "Stop recording before changing streaming mode"
            )
            return

        self._cleanup_streaming_resources()
        self._configure_streaming(initial_setup=False)

    def on_partial_transcription(self, text: str, is_final: bool) -> None:
        if self._stopping:
            return
        self.partial_transcription.emit(text, is_final)
        if self._state.enabled and text:
            self.streaming_text_update.emit(text, is_final)

    def start_streaming_session(
        self, *, show_overlay: bool = True, wait_for_host: Callable[[], bool] | None = None,
    ) -> None:
        """Start real-time streaming transcription for an active recording."""
        transcriber = self._state.transcriber
        if not transcriber:
            return

        self._stopping = False
        self.controller.recorder.set_streaming_callback(transcriber.feed_audio)
        transcriber.start_streaming(
            sample_rate=config.SAMPLE_RATE,
            callback=self.on_partial_transcription,
            wait_for_host=wait_for_host,
        )
        if getattr(transcriber, "is_streaming", True) is False:
            # The last recording's worker is still finishing a window (stop no
            # longer waits for it), so this one records without a preview;
            # showing the preview overlay would leave it empty throughout.
            self.controller.recorder.set_streaming_callback(None)
            logger.warning("Live preview skipped: the previous preview is still finishing")
            return
        logger.info("Streaming transcription started")

        if show_overlay and self._state.enabled:
            # Set synchronously so a queued RECORDING overlay update does not
            # flash the waveform before the streaming overlay show is delivered.
            self.controller.ui_controller.streaming_flow_active = True
            self.streaming_overlay_show.emit()

    def begin_stop_streaming_session(self) -> None:
        """Hide further preview updates while post-roll still feeds the decoder."""
        self._stopping = True

    def stop_streaming_session(self) -> str:
        """Stop streaming transcription and return the text published so far.

        The window preview returns at once and keeps its unfinished window for
        ``finalize_streaming_text``; the native stream still finishes here.
        """
        transcriber = self._state.transcriber
        if not transcriber:
            return ""

        self._stopping = True
        self.controller.recorder.set_streaming_callback(None)
        started = time.perf_counter()
        streaming_text = transcriber.stop_streaming()
        logger.info(
            "Streaming transcription stopped in "
            f"{(time.perf_counter() - started) * 1000:.0f} ms, "
            f"got {len(streaming_text)} chars"
        )
        return streaming_text

    def finished_stream(self):
        """The stopped native preview's ``FinishedStream``, or None.

        Only a native stream that heard the whole recording and flushed at
        stop has one; the window preview never does.
        """
        finished = getattr(self._state.transcriber, "finished_stream", None)
        return finished() if callable(finished) else None

    def finalize_streaming_text(self) -> Optional[str]:
        """Complete the stopped preview's text, decoding the tail it kept.

        Blocking: it can wait out a window decode still in flight and then
        decodes the few seconds of audio that were left, so only the
        transcription worker calls it, and only when the final transcript is
        empty. None when the preview
        has nothing to finish lazily (none configured, or a native stream,
        which flushed at stop).
        """
        finalize = getattr(self._state.transcriber, "finalize_preview", None)
        if not callable(finalize):
            return None
        try:
            return finalize()
        except Exception as exc:
            logger.warning(f"Could not finish the live preview text: {exc}", exc_info=True)
            return None

    def cancel_streaming_session(self) -> None:
        """Cancel any active streaming session."""
        self._stopping = True
        # None stops the stream; the recorder only stores the callback.
        self.controller.recorder.set_streaming_callback(None)
        transcriber = self._state.transcriber
        if transcriber:
            cancel = getattr(transcriber, "cancel_streaming", None)
            if callable(cancel):
                cancel()
            else:
                transcriber.stop_streaming()
            logger.info("Streaming transcription canceled")

        if self._state.enabled:
            self.streaming_overlay_hide.emit()

    def cleanup(self) -> None:
        self._cleanup_streaming_resources()

    def _configure_streaming(self, *, initial_setup: bool) -> None:
        try:
            settings = settings_manager.load_all_settings()
            self._state.enabled = SettingsKey.STREAMING_ENABLED.read(settings)
            if not self._state.enabled:
                logger.info("Streaming transcription disabled")
                return

            chosen = self._preview_backend(initial_setup=initial_setup)
            if chosen is None:
                return
            streaming_backend, native = chosen
            if native:
                self._use_native_stream(streaming_backend)
            else:
                self._use_window_stream(streaming_backend, settings)
        except Exception as exc:
            logger.error(f"Failed to setup streaming: {exc}", exc_info=True)
            self._state.enabled = False
            if not initial_setup:
                self.controller.ui_controller.set_status("Failed to reconfigure streaming")

    def _preview_backend(self, *, initial_setup: bool):
        """``(backend, native)`` for the preview, or None after switching streaming off."""
        backend = self.controller.current_backend
        if isinstance(backend, LocalWhisperBackend):
            streaming_backend = self._load_dedicated_preview_backend()
            if streaming_backend is None:
                self._state.enabled = False
                return None
            return streaming_backend, False
        if backend is not None and getattr(backend, "is_remote", False) and not backend.is_available():
            # Until it connects, a remote engine has no family to check:
            # the host says which engine it runs. The reload worker runs
            # setup again once the connection settles.
            logger.info("Streaming preview waits for the remote engine to connect")
            self._wait_for_engine()
            return None
        if backend is not None and self._shares_preview_decoder(backend):
            if not backend.is_available():
                # The engine is still loading or waiting on a download; the
                # reload worker runs setup again once it has finished.
                logger.info("Streaming preview waits for %s to load", backend.name)
                self._wait_for_engine()
                return None
            native = self._streams_natively(backend)
            logger.info("Streaming preview shares the loaded %s engine", backend.name)
            return backend, native
        logger.info("Streaming requested but not available for this backend")
        if not initial_setup:
            self.controller.ui_controller.set_status(self._unavailable_status(backend))
        self._state.enabled = False
        return None

    def _wait_for_engine(self) -> None:
        self._state.enabled = False
        self._state.pending_setup = True

    def _use_native_stream(self, streaming_backend) -> None:
        # The engine keeps its own decoder state, so the chunk-duration
        # setting (a window size) does not apply here.
        if not getattr(streaming_backend, "is_remote", False):
            # A remote host's first push is its own process's cost,
            # and waiting on the network here would block the Qt thread.
            self._warmup_native_stream(streaming_backend)
        self._state.transcriber = NativeStreamingTranscriber(
            backend=streaming_backend,
            update_interval_sec=config.STREAMING_NATIVE_UPDATE_SEC,
        )
        self._configured_for = self._engine_identity()
        logger.info(
            "Streaming preview follows %s's native stream "
            f"(update_interval={config.STREAMING_NATIVE_UPDATE_SEC}s)",
            streaming_backend.name,
        )

    def _use_window_stream(self, streaming_backend, settings) -> None:
        chunk_duration = SettingsKey.STREAMING_CHUNK_DURATION.read(settings)
        self._state.transcriber = StreamingTranscriber(
            backend=streaming_backend,
            chunk_duration_sec=chunk_duration,
            overlap_sec=config.STREAMING_OVERLAP_SEC,
        )
        self._configured_for = self._engine_identity()
        logger.info(
            f"Streaming transcription enabled (chunk_duration={chunk_duration}s)"
        )

    @staticmethod
    def _unavailable_status(backend) -> str:
        host = getattr(backend, "host_name", "") if getattr(backend, "is_remote", False) else ""
        family = getattr(backend, "backend_id", "") or ""
        if family in config.STREAMING_PREVIEW_BACKENDS:
            # The engine previews, so it is this model that can't.
            slow = _slow_model_reason(family, getattr(backend, "model_name", None), host)
            if slow:
                return slow
        if host:
            return REMOTE_PREVIEW_UNAVAILABLE_STATUS.format(host=host)
        return PREVIEW_UNAVAILABLE_STATUS

    @staticmethod
    def _shares_preview_decoder(backend) -> bool:
        from services.local_asr.catalog import model_supports
        from transcriber.optional_backend import LocalSpeechBackend

        return (
            isinstance(backend, LocalSpeechBackend)
            and backend.backend_id in config.STREAMING_PREVIEW_BACKENDS
            and model_supports(getattr(backend, "model_name", None), backend.backend_id, "preview")
        )

    @staticmethod
    def _streams_natively(backend) -> bool:
        """True when the engine's selected model advertises a native stream."""
        from services.local_asr.catalog import MODELS

        # A backend without a model name reads None, which names no model.
        model = MODELS.get(getattr(backend, "model_name", None))  # type: ignore[arg-type]
        return (
            backend.backend_id in config.STREAMING_NATIVE_PREVIEW_BACKENDS
            and bool(model and model.streaming and model.native_stream_preview)
        )

    def _load_dedicated_preview_backend(self):
        """Load tiny.en for a Whisper dictation preview, or None if it cannot run yet."""
        from services.speech.hf_access import is_model_cached

        if not is_model_cached("tiny.en"):
            logger.info(
                "tiny.en is not in the local cache; waiting for download consent"
            )
            self.controller.models.request_model_download("tiny.en")
            return None

        logger.info("Creating dedicated tiny.en backend for streaming preview...")
        streaming_backend = LocalWhisperBackend(model_name="tiny.en")
        self._state.backend = streaming_backend
        if getattr(streaming_backend, "model", None) is None:
            logger.warning("Streaming preview inactive: tiny.en did not load")
            return None
        self._warmup_streaming_backend(streaming_backend)
        return streaming_backend

    @staticmethod
    def _warmup_native_stream(backend) -> None:
        """Open and finish one throwaway stream so the first recording's push is warm.

        The worker's first stream push measured 0.28 s on an RTX 2060 against
        60 ms for every later one, and that cost is per process, not per
        session. Non-fatal: a failure here only means the first push is slow.
        """
        try:
            import numpy as np

            silence = np.zeros(config.WHISPER_TARGET_SAMPLE_RATE // 2, dtype=np.float32)
            backend.stream_audio("dictation-preview-warmup", silence, "auto", finish=True)
            logger.info("Native streaming preview warmed up")
        except Exception as exc:
            logger.warning(f"Native streaming warmup failed (non-fatal): {exc}", exc_info=True)

    def _warmup_streaming_backend(self, backend) -> None:
        try:
            import numpy as np

            if getattr(backend, "model", None) is None:
                logger.warning("Streaming warmup skipped: model is not loaded")
                return

            silence = np.zeros(
                max(1, config.WHISPER_TARGET_SAMPLE_RATE // 2),
                dtype=np.float32,
            )
            segments, _info = backend.model.transcribe(
                silence,
                beam_size=1,
                vad_filter=False,
            )
            # Consume the generator so CTranslate2 finishes the first pass now.
            list(segments)
            logger.info("Streaming preview model warmed up")
        except Exception as exc:
            logger.warning(f"Streaming warmup failed (non-fatal): {exc}", exc_info=True)

    def _cleanup_streaming_resources(self) -> None:
        self._configured_for = None
        if self._state.transcriber:
            try:
                self._state.transcriber.cleanup()
                logger.info("Cleaned up existing streaming transcriber")
            except Exception as exc:
                logger.warning(f"Error cleaning up streaming transcriber: {exc}", exc_info=True)
            self._state.transcriber = None

        if self._state.backend:
            try:
                logger.info("Cleaning up dedicated streaming backend...")
                self._state.backend.cleanup()
                logger.info("Cleaned up dedicated streaming backend")
            except Exception as exc:
                logger.warning(f"Error cleaning up streaming backend: {exc}", exc_info=True)
            self._state.backend = None
