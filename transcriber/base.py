"""Base transcription backend interface."""
from abc import ABC, abstractmethod
from typing import Callable, NamedTuple, Optional


class TimedSegment(NamedTuple):
    text: str
    start_s: float
    end_s: float
    #: Whisper's own scores, None when the engine reports none. Whisper
    #: scores up to 30 s of speech at once, so neighbors often share them.
    avg_logprob: Optional[float] = None
    no_speech_prob: Optional[float] = None
    compression_ratio: Optional[float] = None
    temperature: Optional[float] = None


#: The ``TimedSegment`` fields that are scores, named as faster-whisper names them.
SEGMENT_SCORES = TimedSegment._fields[3:]


class TimedTranscript(str):
    """A transcript retaining optional timings without changing the string API."""

    segments: tuple[TimedSegment, ...]
    #: Single words, filled only when word timestamps were asked for.
    words: tuple[TimedSegment, ...]

    def __new__(cls, text: str, segments: tuple[TimedSegment, ...],
                words: tuple[TimedSegment, ...] = ()):
        result = super().__new__(cls, text)
        result.segments = segments
        result.words = words
        return result


class TranscriptionBackend(ABC):
    """Abstract base class for transcription backends."""

    #: Status of the steps inside one long ``transcribe`` call, such as
    #: splitting a large file and uploading its chunks: ``(message,
    #: transcribing)``, where ``transcribing`` is True from the step that
    #: starts the transcription proper. Set by the application controller.
    on_progress: Optional[Callable[[str, bool], None]] = None

    #: How far ``transcribe`` has decoded, as a fraction of the recording,
    #: called on its thread after each segment. Only a backend that learns
    #: this while decoding calls it (local Whisper); for the others the
    #: interface keeps its untimed animation.
    on_position: Optional[Callable[[float], None]] = None

    #: Whether ``transcribe`` also takes ``recognition=``, a
    #: services.recognition_context.RecognitionContext with the dictation's
    #: language and vocabulary. Callers pass it only when this is True and
    #: the context is not empty.
    supports_recognition: bool = False

    #: Whether ``transcribe`` also takes ``word_timestamps=True``. Callers
    #: pass it only when this is True and a text filter asks for word timings.
    supports_word_timestamps: bool = False

    #: Whether ``prepare_for_transcription`` has work to do. The runtime then
    #: calls it on a thread of its own each time a recording starts.
    prepares_for_transcription: bool = False

    def __init__(self):
        self.is_transcribing = False
        self.should_cancel = False

    @property
    def recognition_support(self) -> str:
        """"model" when dictionary phrases reach the speech model, else "after".

        Cheap: the Dictionary page reads it to say what the dictionary does
        with this engine.
        """
        return "after"

    @abstractmethod
    def transcribe(self, audio_path: str) -> str:
        """Transcribe an audio file to text."""
        pass

    @abstractmethod
    def is_available(self) -> bool:
        """Return whether the backend is ready to transcribe."""
        pass

    def cancel_transcription(self):
        """Cancel ongoing transcription."""
        self.should_cancel = True

    def reset_cancel_flag(self):
        """Reset the cancellation flag."""
        self.should_cancel = False

    def prepare_for_transcription(self) -> None:
        """Get ready, while a recording is made, to transcribe it when it stops.

        May block; must not touch the network, since the recording may yet
        be canceled.
        """

    def large_file_size_mb(self, audio_path: str) -> Optional[float]:
        """Return the file's size in MiB if ``transcribe`` will split it.

        None, the default, means the file is transcribed in one pass whatever
        its size; only a backend with an upload limit splits.
        """
        return None

    def _report_progress(self, message: str, transcribing: bool = False) -> None:
        callback = self.on_progress
        if callback is not None:
            callback(message, transcribing)

    def cleanup(self):
        """Release backend resources."""
        pass

    @property
    def name(self) -> str:
        """Get the backend name."""
        return self.__class__.__name__
