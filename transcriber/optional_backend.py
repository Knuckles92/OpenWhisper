"""Optional local speech engines running in isolated, persistent processes."""
from __future__ import annotations

import logging
import os
import shutil
import sys
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any, Optional
import weakref

import numpy as np

from services.local_asr import cache
from services.local_asr.catalog import (
    BACKENDS,
    MODELS,
    TRANSCRIBE_RUNTIME,
    resolve_runtime,
    runtime_outdated,
    selected_device,
    selected_model,
)
from transcriber.base import TranscriptionBackend

logger = logging.getLogger(__name__)

# warmup() input: one second of seeded noise at about -40 dBFS. Quiet enough
# that Parakeet and Nemotron return no text for it, but well above the
# 0.00025 peak below which _transcribe_audio skips a window, so unlike zeros
# it reaches the engine. Longer inputs measured no better (see
# config.SPEECH_WARMUP_BACKENDS).
_WARMUP_SAMPLES = 16000
_WARMUP_LEVEL = 0.01


def _is_set(event) -> bool:
    return event is not None and event.is_set()


def _phrase_options(phrases) -> dict:
    # A decode without a vocabulary is called exactly as before there was one.
    return {"phrases": tuple(phrases)} if phrases else {}


class LocalSpeechBackend(TranscriptionBackend):
    supports_recognition = True
    #: True for RemoteSpeechBackend, whose worker runs on another computer.
    is_remote = False

    def __init__(
        self,
        backend: str,
        model_name: str | None = None,
        device: str | None = None,
        *,
        initial_settings=None,
    ):
        super().__init__()
        self.backend_id = backend
        self._model_override = model_name
        self._device_override = device
        self._process: Any = None
        self._generation = 0
        self._state_lock = threading.RLock()
        self._decode_lock = threading.Lock()
        self._scratch_dir: Optional[str] = None
        self._scratch_finalizer: Any = None
        self.model: Any = None
        self.last_error = ""
        # Why an Auto device runs on the CPU although a GPU is present.
        self.cpu_fallback_note = ""
        self.runtime_component: Optional[str] = None
        # Only a failed runtime check should trigger a retry after installation.
        self.waiting_for_runtime: Optional[str] = None
        self.device = "cpu"
        if model_name:
            self.model_name = model_name
        else:
            if initial_settings is None:
                from services.settings import SettingsKey
                initial_settings = self._read_settings((SettingsKey.LOCAL_ASR_MODELS,))
            self.model_name = selected_model(backend, initial_settings)

    @staticmethod
    def _default_settings():
        from services.settings import settings_manager
        return settings_manager.load_all_settings()

    _settings = _default_settings

    def _read_settings(self, keys):
        if self._settings is LocalSpeechBackend._default_settings:
            from services.settings import settings_manager
            return settings_manager.load_settings(keys)
        return self._settings()

    @property
    def name(self):
        return BACKENDS[self.backend_id]

    @property
    def is_model_missing(self):
        """Whether the model needs downloading; a custom model never does."""
        model = MODELS.get(self.model_name)
        return not (model is not None and model.custom) and not cache.is_cached(self.model_name)

    @property
    def last_loaded_model(self):
        return self.model_name if self.is_available() else None

    @property
    def device_info(self):
        if self.is_available():
            return f"{MODELS[self.model_name].label} | {self.device}"
        return self.last_error or f"{self.name} is not loaded"

    def is_available(self):
        # cleanup() on another thread may clear the attribute between reads.
        process = self._process
        return process is not None and self.model is not None and process.process.poll() is None

    @property
    def generation(self) -> int:
        """Advances on every cleanup, so a changed value means a different worker.

        Incremental dictation compares it across the windows it decodes early:
        text from before a reload or cancel is never joined with text after.
        """
        with self._state_lock:
            return self._generation

    def reload_model(self, model_name=None, *, cancel_event=None):
        with self._state_lock:
            if cancel_event is not None and cancel_event.is_set():
                return
            self.cleanup()
            self.reset_cancel_flag()
            generation = self._generation
        self.cpu_fallback_note = ""
        settings = self._settings()
        self.model_name = model_name or self._model_override or selected_model(self.backend_id, settings)
        if self.model_name not in MODELS or MODELS[self.model_name].backend != self.backend_id:
            raise ValueError("Model does not belong to this backend")
        from services.update.components import is_installed
        requested = self._device_override or selected_device(self.backend_id, settings)
        component, device = resolve_runtime(self.backend_id, requested)
        self.runtime_component = component
        if not is_installed(component):
            self._explain_missing_runtime(component, device)
            self.waiting_for_runtime = self.runtime_component
            return
        if runtime_outdated(self.backend_id):
            # An older runtime can't read this engine's models, and its own
            # error for that names an architecture, not what to do.
            self.last_error = f"Update the transcribe.cpp runtime in Downloads to use {self.name}."
            self.waiting_for_runtime = component
            return
        model = MODELS[self.model_name]
        if model.custom and not cache.is_cached(self.model_name):
            self.last_error = (f"{model.label}'s files are no longer at {model.path}. "
                               "Add it again in Models & engines.")
            return
        if self.is_model_missing:
            label = MODELS[self.model_name].label
            if cache.needs_qwen_redownload(self.model_name):
                self.last_error = f"{label} was updated. Download the new GGUF model in Downloads to resume transcription."
            else:
                self.last_error = f"Download {label} in Downloads."
            return
        loaded = self._start_worker(component, requested, device, generation, cancel_event)
        if loaded is None:
            return
        process, result = loaded
        with self._state_lock:
            if generation != self._generation or _is_set(cancel_event):
                process.close()
                return
            self.device = result["device"]
            self.model = SpeechDecoder(self)
            self.last_error = ""
        if result.get("gpu"):
            logger.info("%s is running on %s through Vulkan", self.name, result["gpu"])

    def _explain_missing_runtime(self, component, device):
        from services.update.components import catalog_entry_for_platform, check_compatibility
        entry = catalog_entry_for_platform(component)
        reason = check_compatibility(entry) if entry is not None else None
        if entry is None:
            self.runtime_component = None
            self.last_error = f"{self.name}'s {device.upper()} runtime is not available on this platform."
        elif reason:
            self.runtime_component = None
            self.last_error = f"{self.name} is not available on this computer. {reason}."
        else:
            self.last_error = f"Install {self.name}'s {self._runtime_kind(device)} runtime in Downloads."

    def _runtime_kind(self, device) -> str:
        if self.backend_id == "parakeet_mlx":
            return "MLX"
        if self.runtime_component == TRANSCRIBE_RUNTIME:
            return "transcribe.cpp"
        return "GPU" if device in ("cuda", "mps", "metal") else "CPU"

    def _start_worker(self, component, requested, device, generation, cancel_event):
        """A worker with the model loaded and its load reply, or None once superseded.

        Auto falls back to the CPU when the runtime has no code for the GPU.
        """
        from services.update.components import active_component_dir
        from services.local_asr.process import SpeechProcess
        runtime_dir = active_component_dir(component)
        # Windows runtimes carry an embedded Python; the macOS and Linux
        # ones use the app's interpreter with downloaded native libraries
        # or, for MLX, a separate wheel tree.
        if sys.platform == "win32":
            python = str(Path(runtime_dir) / "python.exe")
        else:
            python = sys.executable
        while True:
            with self._state_lock:
                if generation != self._generation or _is_set(cancel_event):
                    return None
                process = SpeechProcess(python)
                self._process = process
            try:
                from services.local_asr.catalog import is_english_only_model
                model_obj = MODELS[self.model_name]
                extra = {"english_only": is_english_only_model(model_obj)} if self.backend_id == "parakeet_unified" else {}
                result = process.request("load", backend=self.backend_id, model=self.model_name,
                                         arch=model_obj.arch,
                                         model_path=cache.load_path(self.model_name),
                                         runtime=runtime_dir, device=device, timeout=300,
                                         cancel=cancel_event, **extra)
            except Exception as exc:
                process.close()
                if (getattr(exc, "code", None) == "unsupported_gpu" and requested == "auto"
                        and device != "cpu"):
                    # Auto picked a GPU the runtime has no code for (an older
                    # PyTorch on a newer card); the CPU still transcribes.
                    logger.warning("%s cannot use this GPU; loading on the CPU: %s", self.name, exc)
                    self.cpu_fallback_note = f"{self.name} is using the CPU. {exc}"
                    device = "cpu"
                    continue
                self._load_failed(process, exc, device, generation, cancel_event)
                raise
            return process, result

    def _load_failed(self, process, exc, device, generation, cancel_event):
        with self._state_lock:
            current = generation == self._generation
            if current:
                self._process = None
                self.last_error = str(exc)
        if current and not _is_set(cancel_event):
            # The worker's traceback (and any PyTorch warning) is the
            # only record of why a native runtime failed to load.
            output = getattr(process, "recent_errors", lambda: "")()
            logger.error("%s failed to load on %s: %s%s", self.name, device, exc,
                         f"\nWorker output:\n{output}" if output else "")

    def download_and_load(self, progress_callback=None):
        cache.download(self.model_name, progress_callback)
        self.reload_model(self.model_name)

    def cleanup(self):
        with self._state_lock:
            self._generation += 1
            self.waiting_for_runtime = None
            process, self._process = self._process, None
            self.model = None
            scratch_dir = getattr(self, "_scratch_dir", None)
            self._scratch_dir = None
            finalizer = getattr(self, "_scratch_finalizer", None)
            self._scratch_finalizer = None
        if process:
            process.close()
        if finalizer is not None:
            finalizer.detach()
        if scratch_dir is not None:
            shutil.rmtree(scratch_dir, ignore_errors=True)

    def cancel_transcription(self):
        super().cancel_transcription()
        self.cleanup()

    def warmup(self) -> bool:
        """Run one throwaway decode so the first real one after a load is warm.

        The first "transcribe" request in a fresh worker pays a one-time
        cost: on an RTX 2060 Parakeet decoded a 10.6 s dictation in 314 ms
        cold against 85 ms warm. This decode takes about 0.3 s and leaves the
        next one at 88 ms (config.SPEECH_WARMUP_BACKENDS has the other
        engines).

        Best-effort and non-fatal. It skips when another decode already holds
        the worker (that decode warms it), and a cleanup or reload closing
        the worker mid-request just ends it. Deliberately leaves
        ``is_transcribing`` alone so a cancel press cannot tear the engine
        down over it. Returns True when the decode ran.
        """
        with self._state_lock:
            generation = self._generation
            if self._process is None or self.model is None:
                return False
        if not self._decode_lock.acquire(blocking=False):
            return False
        started = time.perf_counter()
        try:
            with self._state_lock:
                if generation != self._generation:
                    return False
            noise = np.random.default_rng(0).standard_normal(_WARMUP_SAMPLES) * _WARMUP_LEVEL
            self._recognize(noise.astype(np.float32))
        except Exception as exc:
            with self._state_lock:
                superseded = generation != self._generation or self.should_cancel
            if superseded:
                logger.info("%s warmup stopped by a reload or cancel", self.name)
            else:
                logger.warning("%s warmup failed (non-fatal): %s", self.name, exc, exc_info=True)
            return False
        finally:
            self._decode_lock.release()
        logger.info("%s warmed up in %.0f ms", self.name, (time.perf_counter() - started) * 1000)
        return True

    def stream_audio(self, session: str, audio: np.ndarray, language=None, *, finish=False):
        with self._decode_lock:
            return self._request_audio("stream", audio, language, session=session, finish=finish)["events"]

    def preview_audio(self, audio: np.ndarray, language=None, *, busy=lambda: False):
        """Best-effort short decode; never queue behind durable transcription."""
        if busy() or not self._decode_lock.acquire(blocking=False):
            return None
        try:
            if busy():
                return None
            return self._transcribe_audio(audio, language)
        finally:
            self._decode_lock.release()

    def cancel_stream(self, session: str):
        with self._decode_lock:
            if self._process:
                self._process.request("cancel_stream", session=session, timeout=10)

    def _recognize(self, audio: np.ndarray, language=None, phrases=()) -> dict:
        options: dict = {"phrases": list(phrases)} if phrases else {}
        style = self.transcript_style()
        if style:
            options["transcript_style"] = style
        return self._request_audio("transcribe", audio, language, **options)

    def transcript_style(self) -> str:
        """The saved transcript style for a model that writes more than one, else "".

        A remote engine's host applies its own setting, so none is sent to it.
        """
        model = MODELS.get(self.model_name)
        if self.is_remote or model is None or not model.transcript_styles:
            return ""
        from services.settings import SettingsKey

        return SettingsKey.TRANSCRIPT_STYLE.read(
            self._read_settings((SettingsKey.TRANSCRIPT_STYLE,))
        )

    def recognize(self, audio: np.ndarray, language=None, phrases=()) -> dict:
        """One window's raw worker result, ``{text, segments}``.

        What a remote engine host serves for a client's window decode. It
        queues on the decode lock with this computer's own dictation and
        preview, so the worker only ever sees one request at a time.
        ``phrases`` are dropped unless this engine boosts them.
        """
        phrases = tuple(phrases) if self._phrases_reach_model() else ()
        with self._decode_lock:
            return self._recognize(
                np.asarray(audio, dtype=np.float32), language, **_phrase_options(phrases)
            )

    def request_language(self) -> str:
        """The language a request made without one asks the worker for."""
        from services.local_asr.languages import selected_language
        from services.settings import SettingsKey

        return selected_language(
            self.backend_id,
            SettingsKey.LOCAL_ASR_LANGUAGE.read(
                self._read_settings((SettingsKey.LOCAL_ASR_LANGUAGE,))
            ),
            model_name=self.model_name,
        )

    def _uses_vad_gate(self) -> bool:
        """Whether silent windows are filtered with Silero VAD before decoding."""
        model = MODELS.get(self.model_name)
        if model is not None:
            return model.vad_gate
        return self.backend_id == "qwen_asr"

    def _phrases_reach_model(self) -> bool:
        from services.speech.recognition_context import SUPPORT_MODEL, engine_support

        return engine_support(self.backend_id) == SUPPORT_MODEL

    @property
    def recognition_support(self) -> str:
        from services.speech.recognition_context import SUPPORT_AFTER, SUPPORT_MODEL

        return SUPPORT_MODEL if self._phrases_reach_model() else SUPPORT_AFTER

    def recognition_inputs(self, recognition) -> tuple[str, tuple[str, ...]]:
        """The language and phrases a decode for ``recognition`` sends.

        Without a language of its own the context leaves the engine's
        setting in charge; a language the engine doesn't list becomes auto.
        Phrases go only to an engine that boosts them.
        """
        code = recognition.language if recognition else ""
        if not code:
            language = self.request_language()
        else:
            from services.local_asr.languages import model_language_choices, selected_language

            language = (
                selected_language(self.backend_id, code, model_name=self.model_name)
                if model_language_choices(self.model_name, self.backend_id) else code
            )
        phrases = tuple(recognition.phrases) if recognition and self._phrases_reach_model() else ()
        return language, phrases

    def _scratch_audio_path(self) -> str:
        """Reusable per-backend scratch file, cleaned up on close or GC."""
        with self._state_lock:
            scratch_dir = getattr(self, "_scratch_dir", None)
            if scratch_dir is None or not os.path.isdir(scratch_dir):
                scratch_dir = tempfile.mkdtemp(prefix="openwhisper-asr-")
                self._scratch_dir = scratch_dir
                self._scratch_finalizer = weakref.finalize(
                    self, shutil.rmtree, scratch_dir, ignore_errors=True
                )
            return os.path.join(scratch_dir, "audio.f32")

    def _request_audio(self, op, audio, language=None, **options) -> dict:
        if self.should_cancel:
            raise RuntimeError("Transcription canceled")
        with self._state_lock:
            process = self._process
        if process is None:
            raise RuntimeError(self.last_error or "Speech engine is not loaded")
        if self._uses_vad_gate() and op == "transcribe" and not self._qwen_has_speech(audio):
            return dict(text="", segments=[])
        path = self._scratch_audio_path()
        np.asarray(audio, dtype=np.float32).tofile(path)
        language = language or self.request_language()
        result = process.request(op, audio_path=path, language=language, timeout=300, **options)
        if self.should_cancel:
            raise RuntimeError("Transcription canceled")
        return result

    def _qwen_has_speech(self, audio) -> bool:
        from services.local_asr.qwen_speech import has_speech

        speech = True
        try:
            speech = has_speech(audio)
        except Exception:
            # A detector failure must not discard a user's recording.
            logger.warning("Qwen speech detection failed; decoding the original audio", exc_info=True)
        if self.should_cancel:
            raise RuntimeError("Transcription canceled")
        return speech

    def transcribe(self, audio_path: str, recognition=None) -> str:
        from services.local_asr.audio import windows
        if not recognition:
            return self.join_texts(self.transcribe_windows(windows(audio_path)))
        language, phrases = self.recognition_inputs(recognition)
        return self.join_texts(self.transcribe_windows(
            windows(audio_path), language, **_phrase_options(phrases)
        ))

    def transcribe_windows(self, windows, language=None, *, phrases=()) -> list[str]:
        """Decode ``(offset, audio)`` windows as one durable transcription.

        ``transcribe`` passes a file's ``windows()``; incremental dictation
        passes the windows a recording had left at stop. Both mark the engine
        busy for the cancel flow and refuse a canceled or unloaded engine the
        same way. Returns each window's text, in order.
        """
        with self._decode_lock:
            self.is_transcribing = True
            try:
                if self.should_cancel:
                    raise RuntimeError("Transcription canceled")
                if not self.is_available():
                    raise RuntimeError(self.device_info)
                if self.backend_id == "qwen_asr" and self.device == "cuda" and not self.is_remote:
                    return self._transcribe_batched(windows, language)
                return [self._transcribe_audio(audio, language, phrases)["text"]
                        for _offset, audio in windows]
            finally:
                self.is_transcribing = False

    def _transcribe_batched(self, windows, language) -> list[str]:
        """Qwen on this computer's GPU: several windows per worker request.

        Windows are read only as far as the next request needs, so a long
        file is never held in memory, and those without speech are skipped
        before they take a place in a batch. Every request goes to the
        worker this transcription started on: once a reload or cancel
        closes it, the next one fails instead of joining two models' text.
        """
        from services.local_asr.qwen_batch import MAX_BATCH_SIZE

        with self._state_lock:
            process = self._process
        language = language or self.request_language()
        texts, group, limit = [], [], MAX_BATCH_SIZE
        for _offset, audio in windows:
            if self.should_cancel:
                raise RuntimeError("Transcription canceled")
            texts.append("")
            if self._audible(audio) and self._qwen_has_speech(audio):
                group.append((len(texts) - 1, audio))
            if len(group) >= limit:
                limit = self._decode_batch(process, group, language, limit, texts)
                group = []
        if group:
            self._decode_batch(process, group, language, limit, texts)
        return texts

    def _decode_batch(self, process, group, language, limit, texts) -> int:
        """Fill ``texts`` for ``group``'s ``(index, audio)`` windows in one request.

        Returns the limit for the rest of the file, lower once the GPU has run
        out of memory (services/local_asr/qwen_batch.py).
        """
        with tempfile.TemporaryDirectory(prefix="openwhisper-asr-") as directory:
            paths = [os.path.join(directory, f"audio-{number}.f32") for number in range(len(group))]
            for path, (_index, audio) in zip(paths, group):
                np.asarray(audio, dtype=np.float32).tofile(path)
            # A batch gets as long as its windows had one request each.
            result = process.request("transcribe_batch", audio_paths=paths, language=language,
                                     batch_size=limit, timeout=300 * len(group))
        if self.should_cancel:
            raise RuntimeError("Transcription canceled")
        for (index, _audio), text in zip(group, result["texts"], strict=True):
            texts[index] = text
        return result["batch_size"]

    def decode_window(self, audio: np.ndarray, language=None, *, phrases=()) -> str:
        """One window's text, decoded exactly as ``transcribe_windows`` would.

        For windows decoded while a dictation is still being recorded. It
        queues with the preview on the decode lock but leaves
        ``is_transcribing`` alone: a recording is not yet a job, so a cancel
        press must not tear the engine down over it.
        """
        with self._decode_lock:
            return self._transcribe_audio(audio, language, phrases)["text"]

    @staticmethod
    def join_texts(texts) -> str:
        """A transcript from its windows' texts; both decode paths join here.

        A window without speech has no text and leaves no extra space.
        """
        return " ".join(filter(None, (text.strip() for text in texts)))

    @staticmethod
    def _audible(audio) -> bool:
        """Whether a window rises above digital silence; quieter ones are never decoded."""
        return bool(audio.size) and np.max(np.abs(audio)) > .00025

    def _transcribe_audio(self, audio, language=None, phrases=()):
        texts, segments = [], []
        start = 0
        # Bound attention memory and output lengths. Prefer a quiet boundary
        # near 25 seconds so ordinary speech isn't cut in the middle of a word.
        while start < len(audio):
            if self.should_cancel:
                raise RuntimeError("Transcription canceled")
            from services.local_asr.audio import split_point
            end = start + split_point(audio[start:])
            window = audio[start:end]
            if self._audible(window):
                result = self._recognize(window, language, **_phrase_options(phrases))
                texts.append(result["text"])
                for segment in result.get("segments", []):
                    segments.append(dict(segment, start=segment["start"]+start/16000,
                                         end=segment["end"]+start/16000))
            start = end
        return dict(text=self.join_texts(texts), segments=segments)


class SpeechDecoder:
    """Compatibility boundary for the meeting pipeline's timestamped decoder."""

    def __init__(self, backend):
        self.backend = backend

    def transcribe(self, audio, *, language=None, **_whisper_options):
        with self.backend._decode_lock:
            self.backend.is_transcribing = True
            try:
                result = self.backend._transcribe_audio(np.asarray(audio, dtype=np.float32), language or "auto")
            finally:
                self.backend.is_transcribing = False
        segments = [SimpleNamespace(**s, avg_logprob=0., no_speech_prob=0., words=None) for s in result["segments"]]
        return iter(segments), SimpleNamespace(language=language or "en")
