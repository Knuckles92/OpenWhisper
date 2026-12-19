"""Speech recognition through transcribe.cpp's pinned ctypes binding, used only in a worker."""
from __future__ import annotations

import os
import sys
from pathlib import Path

from services.local_asr.recovery import SAMPLE_RATE, decode_with_recovery

#: Parakeet Unified's buffered stream: 5.6 s of left context, 1.04 s chunks
#: and 1.04 s of lookahead, transcribe.cpp's default and its most accurate
#: preset. Live text starts after about 2.1 s of speech. On a GTX 1050 Ti
#: (2026-10-31) it got 15.8% of words wrong while speaking, against 54.5%
#: for Parakeet v3's 3 s window preview, and finished 0.3 s after release
#: whatever the length.
STREAM_GEOMETRY = dict(left_ms=5600, chunk_ms=1040, right_ms=1040)
#: transcribe.cpp log levels worth a line in openwhisper.log: warn and error.
_LOGGED_LEVELS = (2, 3)
#: The transcript styles a request may name; anything else is the model's own.
TRANSCRIPT_STYLES = ("verbatim", "clean")


class GpuUnavailable(RuntimeError):
    """The GPU could not run the model; the worker lets Auto retry on the CPU."""


def library_path(runtime: str) -> Path:
    name = ("transcribe.dll" if sys.platform == "win32"
            else "libtranscribe.dylib" if sys.platform == "darwin" else "libtranscribe.so")
    return Path(runtime) / "transcribe-native" / name


def choose_gpu(devices, *, required: bool):
    """The Vulkan device to run on, or None for the CPU.

    The dedicated card with the most memory. A laptop's integrated GPU is
    often listed first, and Auto never picks it; an explicit GPU choice
    takes it when there is nothing else.
    """
    gpus = [device for device in devices if device.kind == "vulkan"
            and device.device_type in ("gpu", "igpu")]
    pool = [device for device in gpus if device.device_type == "gpu"] or (gpus if required else [])
    return max(pool, key=lambda device: device.memory_total) if pool else None


def english(language):
    """The model's language for a request; it understands English only."""
    if not language or language.casefold() in ("auto", "english") or language.casefold().startswith("en-") \
            or language.casefold() == "en":
        return "en"
    raise ValueError("Parakeet Unified supports English only.")


class TranscribeRecognizer:
    """One loaded model and its session.

    transcribe.cpp runs one compute stream per model: while a stream is
    open, an offline decode on the same model is refused. A durable decode
    must never lose to a preview, so ``transcribe`` ends any open stream,
    and that stream's later pushes fail (the preview stops) instead of
    silently starting over without the speech before them.
    """

    #: What the loaded model reports about itself; these stand until a load says more.
    _languages: tuple = ()
    _detects_language = False
    transcript_styles = False

    def __init__(
        self,
        runtime: str,
        model_path: str,
        device: str,
        *,
        family="parakeet_unified",
        english_only: bool | None = None,
    ):
        from services.local_asr.catalog import BACKENDS

        self._english_only = (family == "parakeet_unified") if english_only is None else bool(english_only)
        label = BACKENDS[family]
        # The binding loads this library instead of searching for a provider
        # package, and its ggml backend modules from the same folder.
        os.environ["TRANSCRIBE_LIBRARY"] = str(library_path(runtime))
        import transcribe_cpp

        self._tc = transcribe_cpp
        transcribe_cpp.set_log_callback(_log)
        #: The GPU the model runs on, for the log; "" on the CPU.
        self.gpu_name = ""
        gpu = None if device == "cpu" else choose_gpu(transcribe_cpp.backends(), required=device != "auto")
        if gpu is None and device not in ("cpu", "auto"):
            raise RuntimeError(
                f"{label} found no Vulkan GPU. Update the graphics driver, or choose CPU."
            )
        try:
            self.model = transcribe_cpp.Model(
                model_path, backend="vulkan" if gpu else "cpu", device=gpu
            )
        except transcribe_cpp.TranscribeError as exc:
            if gpu is None:
                raise
            raise GpuUnavailable(f"{label} could not load on the {gpu.description}: {exc}") from exc
        self.device = "vulkan" if gpu else "cpu"
        if gpu is not None:
            self.gpu_name = gpu.description
        self.session = self.model.session()
        capabilities = getattr(self.model, "capabilities", None)
        #: The codes the model takes, and whether it detects one when given none.
        self._languages = tuple(getattr(capabilities, "languages", None) or ())
        self._detects_language = bool(getattr(capabilities, "supports_language_detect", False))
        #: Whether a request may choose a verbatim or a clean transcript
        #: (Cohere Transcribe 2). A runtime too old to say has none to offer.
        self.transcript_styles = _supports(self.model, "transcript_style")
        self._stream = None
        self._stream_key = None
        #: Stream keys ended by a decode or a newer stream; they stay refused
        #: until the caller cancels them.
        self._interrupted = set()

    def _language(self, language):
        """``language`` as the model takes it; None has it detect the language.

        transcribe.cpp refuses "auto" and any code the model doesn't list.
        A model that detects languages gets none instead, so a language it
        doesn't cover (a meeting set to Russian on Cohere Transcribe) is
        still transcribed as whatever it hears.
        """
        if self._english_only:
            return english(language)
        if not language or language.casefold() == "auto":
            return None
        if self._detects_language and self._languages and language not in self._languages:
            return None
        return language

    def transcribe(self, samples, language=None, *, transcript_style=None):
        language = self._language(language)
        self._end_stream(interrupted=True)
        if not samples:
            return dict(text="", segments=[])
        options = {}
        if transcript_style in TRANSCRIPT_STYLES and self.transcript_styles:
            options["transcript_style"] = transcript_style

        def decode(window):
            # A split can isolate digital silence inside an audible recording.
            # Some native decoders invent speech on an all-zero retry.
            if window is not samples and not any(window):
                return dict(text="", segments=[])
            try:
                result = self.session.run(window, language=language, **options)
            except self._tc.InputTooShort:
                if window is not samples:
                    # A retry must never commit just the other half.
                    raise
                return dict(text="", segments=[])
            text = result.text.strip()
            segments = _segments_from_result(result, text, len(window) / SAMPLE_RATE)
            return dict(text=text, segments=segments)

        # Older bindings lack some exceptions. OutputRepetition inherits
        # OutputTruncated in transcribe.cpp 0.6.
        limits = tuple(
            getattr(self._tc, name) for name in ("OutputTruncated", "InputTooLong")
            if hasattr(self._tc, name)
        )
        return decode_with_recovery(samples, decode, limits)

    def stream(self, key, samples, language=None, finish=False):
        """Push audio to the stream ``key`` and return its whole text so far.

        One event, a line revised by id like Moonshine's: the text is the
        stream's committed words plus its tentative tail. The first push for
        a key opens its stream; ``finish`` flushes the lookahead and closes it.
        """
        language = self._language(language)
        if key in self._interrupted:
            raise RuntimeError("The live preview stopped for a transcription.")
        if self._stream_key != key:
            self._end_stream(interrupted=True)
            options = self._tc.ParakeetBufferedStreamOptions(**STREAM_GEOMETRY)
            self._stream = self.session.stream(language=language, family=options)
            self._stream_key = key
        stream = self._stream
        try:
            update = stream.feed(samples) if samples else None
            if finish:
                update = stream.finalize()
            text = stream.text().display.strip()
        except Exception:
            self._end_stream()
            raise
        received = update.input_received_ms / 1000 if update is not None else 0.
        if finish:
            self._end_stream()
        return [dict(id="stream", text=text, start=0., end=received, final=finish)]

    def cancel_stream(self, key):
        if key == self._stream_key:
            self._end_stream()
        self._interrupted.discard(key)

    def _end_stream(self, *, interrupted=False):
        stream, key = self._stream, self._stream_key
        self._stream = self._stream_key = None
        if stream is None:
            return
        if interrupted:
            self._interrupted.add(key)
        stream.reset()

    def close(self):
        self._end_stream()
        self.session.close()
        self.model.close()


#: A segment ends at sentence punctuation, or after this many words (matching nvidia.py).
_SEGMENT_MAX_WORDS = 24
#: One post-subsample FastConformer encoder frame (80 ms); used when an RNN-T
#: single-word segment carries a zero-width point timestamp (t1_ms == t0_ms).
_MIN_SEGMENT_SPAN_S = 0.08


def _segments_from_result(result, text: str, duration: float) -> list[dict]:
    """Build sentence-level timed segments from ``result.words`` when available.

    transcribe.cpp's Parakeet family returns a single clip-wide segment alongside
    word-level timestamps. Splitting words on sentence boundaries matches
    ``NvidiaRecognizer`` so Meeting Mode gets per-sentence transcript turns and
    speaker-diarization intervals. Models without word timestamps (e.g. Qwen3)
    fall back to ``result.segments`` or a full-clip segment.
    """
    words = []
    for word in getattr(result, "words", None) or ():
        word_text = (getattr(word, "text", "") or "").strip()
        if not word_text:
            continue
        start = max(0.0, float(word.t0_ms) / 1000)
        end = max(start, float(word.t1_ms) / 1000)
        if duration > 0:
            start = min(start, duration)
            end = min(end, duration)
        words.append(dict(text=word_text, start=start, end=end))
    if words:
        segments, current = [], []
        for idx, word in enumerate(words):
            current.append(word)
            if word["text"].rstrip().endswith((".", "?", "!")) or len(current) >= _SEGMENT_MAX_WORDS:
                next_start = words[idx + 1]["start"] if idx + 1 < len(words) else duration
                segments.append(_word_segment(current, next_start, duration))
                current = []
        if current:
            segments.append(_word_segment(current, duration, duration))
        return segments
    segments = [
        dict(text=segment.text.strip(), start=segment.t0_ms / 1000, end=segment.t1_ms / 1000)
        for segment in (getattr(result, "segments", None) or ())
        if segment.text.strip()
    ]
    if text and not segments:
        segments = [dict(text=text, start=0., end=duration)]
    return segments


def _word_segment(words: list[dict], next_start: float, duration: float) -> dict:
    start = words[0]["start"]
    end = max(start, words[-1]["end"])
    if end <= start and duration > start:
        limit = min(duration, next_start) if next_start > start else duration
        end = min(limit, start + _MIN_SEGMENT_SPAN_S)
    return dict(text=" ".join(w["text"] for w in words), start=start, end=end)


def _supports(model, feature: str) -> bool:
    try:
        return bool(model.supports(feature))
    except Exception:
        # A binding from before the feature existed has no such question.
        return False


def _log(level, message):
    if level in _LOGGED_LEVELS and message.strip():
        print(f"transcribe.cpp: {message.rstrip()}", file=sys.stderr)
