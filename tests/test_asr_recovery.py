"""Recovery invariants for native and PyTorch speech workers."""
import array
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from services.local_asr import qwen_batch, recovery, worker
from tests.test_qwen_batch import fake_torch


class Limit(Exception):
    pass


@pytest.mark.parametrize("size", [32000, 32001, 47999, 64000, 160001, 480000])
@pytest.mark.parametrize("native", [True, False])
def test_split_preserves_samples_and_time_even_with_uneven_cuts(size, native):
    samples = np.random.default_rng(size).uniform(-1, 1, size).astype(np.float32)
    if native:
        samples = array.array("f", samples.tobytes())
    completed = []
    calls = []

    def decode(part):
        calls.append(len(part))
        if len(part) >= 32000 and len(part) > size * .35:
            raise Limit()
        completed.append(part)
        text = str(len(completed))
        return dict(text=text, segments=[dict(start=0., end=len(part) / 16000, text=text)])

    result = recovery.decode_with_recovery(samples, decode, Limit)
    assert b"".join(part.tobytes() for part in completed) == samples.tobytes()
    assert all(len(part) >= 16000 for part in completed)
    assert 3 <= len(calls) <= 7
    assert result["text"] == " ".join(str(i + 1) for i in range(len(completed)))
    offset = 0
    for seg, part in zip(result["segments"], completed, strict=True):
        assert seg["start"] == pytest.approx(offset / 16000)
        offset += len(part)
        assert seg["end"] == pytest.approx(offset / 16000)


def test_final_failure_discards_all_three_successful_pieces():
    good = dict(text="partial", segments=[])
    decode = Mock(side_effect=[Limit(), Limit(), good, good, Limit(), good, Limit("last")])
    with pytest.raises(Limit, match="last"):
        recovery.decode_with_recovery(np.zeros(128000), decode, Limit)
    assert decode.call_count == 7


def test_short_clip_and_other_errors_never_split():
    for size, error in [(31999, Limit()), (64000, RuntimeError("truncated")), (64000, MemoryError())]:
        decode = Mock(side_effect=error)
        with pytest.raises(type(error)):
            recovery.decode_with_recovery(np.zeros(size), decode, Limit)
        decode.assert_called_once()


def test_successful_repeated_speech_is_untouched():
    result = dict(text="Go! " * 100, segments=[])
    decode = Mock(return_value=result)
    assert recovery.decode_with_recovery(np.ones(160000), decode, Limit) is result
    decode.assert_called_once()


def test_torch_output_guard_splits_and_preserves_silent_half():
    model = SimpleNamespace(generate=Mock(side_effect=[
        SimpleNamespace(sequences=SimpleNamespace(shape=(1, size))) for size in (2058, 11, 13)
    ]))
    worker.limit_qwen_output(model)
    calls = []

    def transcribe(audio, language):
        window, rate = audio
        calls.append((language, len(window), rate))
        model.generate(input_ids=SimpleNamespace(shape=(1, 10)), max_new_tokens=2048)
        return [SimpleNamespace(text="" if not window.any() else "Speech")]

    samples = np.r_[np.zeros(16000), np.ones(16000)]
    result = worker.transcribe_qwen(SimpleNamespace(transcribe=transcribe), samples, "en")
    assert calls == [("English", n, 16000) for n in (32000, 16000, 16000)]
    assert result == dict(text="Speech", segments=[dict(start=1., end=2., text="Speech")])


@pytest.mark.parametrize("limit", [1, 3])
def test_torch_batch_only_splits_the_failing_window_and_preserves_order(limit):
    calls = []

    def transcribe(audio, language):
        assert language == "French"
        if isinstance(audio, list):
            raise qwen_batch.QwenOutputLimit()
        part, rate = audio
        calls.append((int(part[0]), len(part)))
        if part[0] == 2 and len(part) > rate:
            raise qwen_batch.QwenOutputLimit()
        return [SimpleNamespace(text=str(int(part[0])))]

    audios = [np.full(32000, x, np.float32) for x in (1, 2, 3)]
    torch = fake_torch()
    texts, batch = qwen_batch.transcribe_batch(SimpleNamespace(transcribe=transcribe),
                                               audios, "French", torch, limit)
    assert texts == ["1", "2 2", "3"] and batch == limit
    assert calls == [(1, 32000), (2, 32000), (2, 16000), (2, 16000), (3, 32000)]
    torch.cuda.empty_cache.assert_called_once()
