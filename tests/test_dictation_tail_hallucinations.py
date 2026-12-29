"""Text Whisper invents after the last words of a dictation."""
from types import SimpleNamespace

import pytest

from meeting.asr.hallucination import strip_invented_tail


def _segment(text, start, end, temperature=0.0, avg_logprob=-0.2):
    return SimpleNamespace(text=text, start=start, end=end, temperature=temperature,
                           avg_logprob=avg_logprob, no_speech_prob=0.0,
                           compression_ratio=1.2)


SPOKEN = _segment(" To jest ostatnie zdanie.", 0.0, 2.0)


@pytest.mark.parametrize("tail", [
    [_segment(" Dziękuję za uwagę.", 2.0, 2.2)],
    [_segment(" Dziękuję.", 2.0, 2.2), _segment(" Dziękuję.", 2.2, 2.36)],
    [_segment(" KONIEC!", 2.0, 2.32, temperature=1.0, avg_logprob=-1.22)],
    [_segment(" Dzień dobry.", 2.0, 2.9, temperature=0.4, avg_logprob=-1.4)],
])
def test_invented_tail_is_dropped(tail):
    assert strip_invented_tail([SPOKEN, *tail]) == [SPOKEN]


@pytest.mark.parametrize("last", [
    _segment(" Dziękuję za uwagę.", 2.0, 3.4),  # said, at a normal pace
    _segment(" Nie, nie.", 2.0, 2.24),  # quick, confident and not a stock phrase
    _segment(" Koniec.", 2.0, 2.6, temperature=0.2),
])
def test_speech_is_kept(last):
    assert strip_invented_tail([SPOKEN, last]) == [SPOKEN, last]


def test_only_the_end_is_examined():
    odd = _segment(" Dziękuję.", 2.0, 2.1)
    later = _segment(" I jeszcze jedno.", 2.1, 3.5)
    assert strip_invented_tail([SPOKEN, odd, later]) == [SPOKEN, odd, later]
    assert strip_invented_tail([]) == []
