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
def run_request():
    namespace = {}
    exec(compile(EXAMPLE.read_text(encoding="utf-8"), str(EXAMPLE), "exec"), namespace)
    options = library.from_file(EXAMPLE).options
    return lambda request: namespace["handle"](request, options)


@pytest.fixture(scope="module")
def run(run_request):
    return lambda *segments: run_request({"segments": list(segments)})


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


@pytest.mark.parametrize("text,tail", [
    (
        "Pierwsze zdanie.\n\nDrugie zdanie.\n\nDziękuję za uwagę.",
        [seg("Dziękuję za uwagę.", 4.5, 4.7)],
    ),
    (
        "Pierwsze zdanie.\n\nDrugie zdanie. Dziękuję\n\nza uwagę.",
        [seg("Dziękuję za uwagę.", 4.5, 34.5, avg_logprob=-0.5)],
    ),
    (
        "Pierwsze zdanie.\n\nDrugie zdanie.\n\nDziękuję.\n\nDziękuję.",
        [seg("Dziękuję.", 4.5, 4.65), seg("Dziękuję.", 4.65, 4.8)],
    ),
])
def test_paragraph_breaks_are_preserved_when_dropping_ending(run_request, text, tail):
    first = seg("Pierwsze zdanie.", 0.0, 1.5)
    second = seg("Drugie zdanie.", 3.0, 4.5)
    assert run_request({"text": text, "segments": [first, second, *tail]}) == {
        "text": "Pierwsze zdanie.\n\nDrugie zdanie.",
    }


def test_paragraph_filter_chains_with_drop_invented_endings_plugin(tmp_path, monkeypatch):
    import json

    from services import settings
    from services.automation.models import BEFORE_CLEANUP
    from services.plugins import runtime
    from services.settings import SettingsManager
    from tests.test_automation_hooks_filters import http_filter, settings_with
    from tests.test_automation_hooks_webhooks import Answer, Receiver

    monkeypatch.delenv("OPENWHISPER_DISABLE_PLUGINS", raising=False)
    # Slow CI runners can exceed the live 1.5 s / 3.0 s filter budgets when
    # spawning the isolated plugin worker under heavy parallel test load.
    monkeypatch.setattr(filters, "STAGE_BUDGET_S", 10.0)
    monkeypatch.setattr(runtime, "FILTER_TIMEOUT_S", 5.0)
    manager = SettingsManager(str(tmp_path / "settings.json"))
    monkeypatch.setattr(settings, "settings_manager", manager)
    runtime.stop()
    server = Receiver()
    try:
        plugin = library.from_file(EXAMPLE)
        library.install(manager, plugin)
        library.update(manager, plugin, enabled=True)
        runtime.reload()

        # Emulates pause-paragraphs.ps1: inserts a blank line where segments pause.
        def split_paragraphs(req):
            segs = req.json().get("segments") or []
            out = segs[0]["text"]
            for a, b in zip(segs, segs[1:]):
                out += ("\n\n" if b["start_s"] - a["end_s"] >= 0.7 else " ") + b["text"]
            return json.dumps({"text": out}, ensure_ascii=False).encode("utf-8")

        server.answer("/paragraphs", Answer(reply=split_paragraphs))
        cfg = settings_with(http_filter("paragraphs", server.url("/paragraphs")))
        transcript = TimedTranscript(
            "Pierwsze zdanie. Drugie zdanie. Dziękuję za uwagę.",
            (
                TimedSegment("Pierwsze zdanie.", 0.0, 1.5, **SCORES),
                TimedSegment("Drugie zdanie.", 3.0, 4.5, **SCORES),
                TimedSegment("Dziękuję za uwagę.", 6.0, 6.2, **SCORES),
            ),
        )

        # Single-pass apply() (normal dictation)
        outcome = filters.apply(BEFORE_CLEANUP, transcript, DictationJob(), cfg)
        assert outcome.text == "Pierwsze zdanie.\n\nDrugie zdanie."

        # Two-part StageRun (Route by voice: saved hook -> routing -> plugin)
        stage = filters.StageRun(BEFORE_CLEANUP, cfg)
        target = DictationJob()
        saved = stage.saved(transcript, target)
        assert saved.text == "Pierwsze zdanie.\n\nDrugie zdanie.\n\nDziękuję za uwagę."
        leased = stage.leased(saved.text, target)
        assert leased.text == "Pierwsze zdanie.\n\nDrugie zdanie."
    finally:
        server.close()
        runtime.stop()
