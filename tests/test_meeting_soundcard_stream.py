"""Windows/macOS SoundCard loopback: how the recorder thread opens the device."""
from __future__ import annotations

import importlib.abc
import importlib.util
import sys
import types
from types import SimpleNamespace

from meeting.capture import soundcard_stream
from meeting.capture.soundcard_stream import SoundcardLoopbackSource


def test_loopback_imports_soundcard_before_initializing_com(monkeypatch):
    # SoundCard initializes COM on the thread that first imports it and
    # raises (Error 0x100000001) if that thread already did, so a first open
    # must import before initializing COM.
    events = []
    fake = types.ModuleType("soundcard")
    speaker = SimpleNamespace(name="Speakers", id="speakers-id")
    fake.default_speaker = lambda: speaker
    fake.get_microphone = lambda id, include_loopback: SimpleNamespace(
        name=f"{id} loopback", channels=2,
    )

    class FirstImport(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, name, path, target=None):
            if name != "soundcard":
                return None
            return importlib.util.spec_from_loader(name, self)

        def create_module(self, spec):
            events.append("import")
            return fake

        def exec_module(self, module):
            pass

    # Set then delete, so undoing restores whatever was there before.
    monkeypatch.setitem(sys.modules, "soundcard", fake)
    monkeypatch.delitem(sys.modules, "soundcard")
    monkeypatch.setattr(sys, "meta_path", [FirstImport(), *sys.meta_path])
    monkeypatch.setattr(soundcard_stream, "_coinitialize", lambda: events.append("com"))

    source = SoundcardLoopbackSource()
    sc, monitor, sink_label, _monitor_label, server_kind = source._open_default_loopback()

    assert events == ["import", "com"]
    assert sc is fake
    assert sink_label == "Speakers"
    assert monitor.name == "Speakers loopback"
    assert server_kind == "wasapi"


def test_drop_stale_pending_discards_oversized_backlog():
    import numpy as np

    # Normal ~40 ms WASAPI silence packet stays untouched.
    small = np.zeros(1920 * 2, dtype=np.float32)
    recorder = SimpleNamespace(_pending_chunk=small)
    assert soundcard_stream._drop_stale_pending(recorder, channels=2) == 0.0
    assert recorder._pending_chunk is small

    # Multi-second/multi-hour synthetic silence backlog after suspend is cleared
    # with a fresh empty array so the giant base buffer can be freed immediately.
    huge_base = np.zeros(soundcard_stream.SAMPLERATE * 10 * 2, dtype=np.float32)
    recorder._pending_chunk = huge_base[2048:]
    dropped_s = soundcard_stream._drop_stale_pending(recorder, channels=2)
    assert dropped_s > 9.5
    assert recorder._pending_chunk.size == 0
    assert recorder._pending_chunk.base is None


def _installed_soundcard_record():
    """``_Recorder.record`` compiled from the installed SoundCard source.

    Importing ``soundcard.mediafoundation`` needs Windows COM, but the method
    is plain numpy, so this compiles that one function on any OS.
    """
    import ast
    from pathlib import Path

    import numpy as np
    import pytest

    spec = importlib.util.find_spec("soundcard")
    if spec is None or not spec.submodule_search_locations:
        pytest.skip("SoundCard is not installed")
    path = Path(next(iter(spec.submodule_search_locations))) / "mediafoundation.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    recorder = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "_Recorder"
    )
    record = next(
        node for node in recorder.body
        if isinstance(node, ast.FunctionDef) and node.name == "record"
    )
    namespace = {"numpy": np}
    exec(compile(ast.Module(body=[record], type_ignores=[]), str(path), "exec"),
         namespace)
    return namespace["record"]


def test_drop_stale_pending_stops_soundcard_replaying_an_outage():
    # ``_drop_stale_pending`` reaches into a private SoundCard attribute. This
    # runs the installed library's own ``record`` so a release that buffers
    # the backlog anywhere else fails here instead of flooding the spool.
    import numpy as np
    import pytest

    record = _installed_soundcard_record()
    reads = []

    class Recorder:
        channelmap = [0, 1]
        _pending_chunk = np.zeros(0, dtype=np.float32)

        def _record_chunk(self):
            reads.append(len(reads))
            if len(reads) == 1:
                # A minute asleep, synthesized by SoundCard as one run of zeros.
                return np.zeros(soundcard_stream.SAMPLERATE * 60 * 2,
                                dtype=np.float32)
            return np.full(960, 0.25, dtype=np.float32)  # live audio

    recorder = Recorder()
    first = record(recorder, numframes=soundcard_stream.BLOCK_FRAMES)
    assert first.shape == (soundcard_stream.BLOCK_FRAMES, 2)
    # The rest of the minute waits where every later read would return at
    # once: 2,800 blocks into a 512-block spool queue within milliseconds.
    assert recorder._pending_chunk.size > soundcard_stream.SAMPLERATE * 59 * 2

    dropped_s = soundcard_stream._drop_stale_pending(recorder, channels=2)

    assert dropped_s == pytest.approx(60.0, abs=0.1)
    after = record(recorder, numframes=soundcard_stream.BLOCK_FRAMES)
    assert len(reads) > 1, "the next read must go back to the device"
    assert np.all(after == 0.25)
