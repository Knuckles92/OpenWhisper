"""The Drop invented endings example, and the Whisper scores it judges by."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.speech.dictation_pipeline import DictationJob
from services.audio import isolated_worker
from services.automation import filters
from services.plugins import library
from transcriber.base import SEGMENT_SCORES, TimedSegment, TimedTranscript

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/plugins/drop_invented_endings.py"
SCORES = dict(avg_logprob=-0.2, no_speech_prob=0.0, compression_ratio=1.2, temperature=0.0)


@pytest.fixture(scope="module")
def run():
    namespace = {}
    exec(compile(EXAMPLE.read_text(encoding="utf-8"), str(EXAMPLE), "exec"), namespace)
    options = library.from_file(EXAMPLE).options
    return lambda *segments: namespace["handle"]({"segments": list(segments)}, options)


def seg(text, start, end, **scores):
    return {"text": text, "start_s": start, "end_s": end, **SCORES, **scores}


SPOKEN = seg("To jest ostatnie zdanie.", 0.0, 2.0)


@pytest.mark.parametrize("tail", [
    [seg("Dziękuję za uwagę.", 2.0, 2.2)],
    [seg("Dziękuję.", 2.0, 2.2), seg("Dziękuję.", 2.2, 2.36)],
    [seg(SPOKEN["text"], 2.0, 2.3)],
    [seg("KONIEC!", 2.0, 2.32, temperature=1.0, avg_logprob=-1.22)],
    [seg("Dzień dobry.", 2.0, 2.9, temperature=0.4, avg_logprob=-1.4)],
    [seg("Thanks for watching!", 2.0, 3.4, avg_logprob=-0.9)],
    # turbo on a hum: Whisper stretches the phrase over its whole 30 s window.
    [seg("Dziękuje za uwagę.", 2.0, 31.98, avg_logprob=-0.499)],
    [seg("na na na na na na na", 2.0, 9.0, compression_ratio=4.0, avg_logprob=-0.9)],
])
def test_invented_ending_is_dropped(run, tail):
    assert run(SPOKEN, *tail) == {"text": SPOKEN["text"]}


@pytest.mark.parametrize("last", [
    seg("Dziękuję za uwagę.", 2.0, 3.4),
    seg("Thank you.", 2.0, 3.02, avg_logprob=-0.617),
    seg("Nie, nie.", 2.0, 2.24),
    seg("Koniec.", 2.0, 2.6, temperature=0.2),
    # base, "Where is that?" really said six times.
    seg("Where is that? " * 6, 2.0, 13.3, compression_ratio=3.42, avg_logprob=-0.196,
        temperature=1.0),
])
def test_speech_is_kept(run, last):
    assert run(SPOKEN, last) == {}
    assert run(last) == {}


def test_only_the_end_is_examined(run):
    assert run(SPOKEN, seg("Dziękuję.", 2.0, 2.1), seg("I jeszcze jedno.", 2.1, 3.5)) == {}


def test_nothing_spoken_cancels_the_paste(run):
    assert run(seg("Thank you.", 0.0, 29.98, avg_logprob=-0.877)) == {"cancel": True}


def test_without_scores_the_words_stay(run):
    assert run() == {}
    assert run({"text": "Thank you.", "start_s": 0.0, "end_s": 29.98}) == {}


def test_scores_reach_filters_and_missing_ones_are_left_out():
    text = TimedTranscript("Hello world", (
        TimedSegment("Hello", 0.0, 0.5, **SCORES), TimedSegment("world", 3.0, 4.0),
    ))
    request = filters._filter_request("before_cleanup", DictationJob(), {}, text)
    assert request["segments"] == [
        {"text": "Hello", "start_s": 0.0, "end_s": 0.5, **SCORES},
        {"text": "world", "start_s": 3.0, "end_s": 4.0},
    ]


def test_isolated_worker_returns_the_scores():
    segment = SimpleNamespace(text=" Hi.", start=0.0, end=1.0, **SCORES)
    model = MagicMock()
    model.transcribe.return_value = (
        [segment], SimpleNamespace(language="en", language_probability=1.0))
    result = isolated_worker._transcribe_whisper(model, {"audio_path": "a.wav", "options": {}})
    assert result["segments"] == [{"text": " Hi.", "start": 0.0, "end": 1.0, **SCORES}]
    assert set(SCORES) == set(SEGMENT_SCORES)
