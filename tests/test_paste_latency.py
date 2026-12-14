"""Keep clipboard snapshotting and history persistence off the paste path.

The 2026-09-22 latency audit found two avoidable waits between a finished
transcript and the paste keystroke: copying the user's previous clipboard
(100-263 ms with a screenshot on it) and saving the history entry (5-8 ms
installed, ~90 ms on a cold source run). The snapshot is now taken while the
user speaks and history is saved after the paste; these tests pin both.
"""

import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QEventLoop, QMimeData, QTimer

from services.runtime import transcription
from services.runtime.transcription import TranscriptionRuntime
from services.settings import SettingsKey
from services.system import diagnostics
from tests.fakes.settings import InMemorySettings
from ui_qt.clipboard import ClipboardSnapshot, TemporaryClipboard


def _pump(ms=30):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


class FakeHistory:
    def __init__(self, events):
        self.events = events
        self.entries = []
        self.error = None

    def add_entry(self, **kwargs):
        self.events.append("history")
        if self.error is not None:
            raise self.error
        self.entries.append(kwargs)


class FakeRecorder:
    def __init__(self, events):
        self.events = events
        self.is_recording = False
        self.start_ok = True
        self.last_start_error = "No audio device available"
        self.capture_canceled = False

    def start_recording(self):
        self.events.append("recorder_start")
        self.is_recording = self.start_ok
        self.capture_canceled = False
        return self.start_ok

    def stop_recording(self):
        self.is_recording = False
        return True

    def clear_recording_data(self):
        pass

    def cancel_recording(self):
        self.capture_canceled = True
        self.stop_recording()


class FakeUI:
    """Records the calls the runtime makes, in order, in ``events``."""

    def __init__(self, events):
        self.events = events
        self.statuses = []
        self.main_window = SimpleNamespace(clear_partial_transcription=lambda: None)
        self.stage_error = None

    def set_transcript(self, text, raw=None):
        pass

    def show_transcription_error(self, message):
        pass

    def set_transcription_stats(self, *args, **kwargs):
        pass

    def clear_transcription_stats(self):
        pass

    def set_status(self, text):
        self.statuses.append(text)
        self.events.append(("status", text))

    def refresh_history(self):
        self.events.append("refresh_history")

    def prefetch_clipboard_snapshot(self):
        self.events.append("prefetch")

    def discard_clipboard_prefetch(self):
        self.events.append("discard_prefetch")

    def copy_to_clipboard(self, text):
        self.events.append("copy")
        return True

    def stage_transcript_for_paste(self, text):
        self.events.append("stage")
        if self.stage_error is not None:
            raise self.stage_error
        return SimpleNamespace(written=True, lease=object(), restore_unavailable=False)

    def schedule_clipboard_restore(self, stage):
        self.events.append("schedule_restore")
        return True

    def commit_transcript_clipboard(self, stage, text):
        self.events.append("commit")
        return True

    def insert_into_scratchpad(self, text):
        # The Scratchpad never has focus here, so delivery always pastes.
        return False


class TemporaryClipboardUI(FakeUI):
    """FakeUI whose clipboard calls reach a real TemporaryClipboard."""

    def __init__(self, events, temporary):
        super().__init__(events)
        self.temporary = temporary

    def prefetch_clipboard_snapshot(self):
        self.temporary.request_prefetch(0)

    def discard_clipboard_prefetch(self):
        self.temporary.discard_prefetch()

    def stage_transcript_for_paste(self, text, html=None, **options):
        self.events.append("stage")
        return self.temporary.stage_text(text, html=html, **options)

    def schedule_clipboard_restore(self, stage):
        return self.temporary.schedule_restore(stage.lease, 0)


def _harness(monkeypatch, ui_factory=FakeUI):
    events = []
    ui = ui_factory(events)
    history = FakeHistory(events)
    settings = InMemorySettings(
        {
            SettingsKey.AUTO_PASTE: True,
            SettingsKey.COPY_CLIPBOARD: True,
            SettingsKey.RESTORE_CLIPBOARD: True,
        }
    )
    paste = Mock(side_effect=lambda: events.append("paste"))
    monkeypatch.setattr(transcription, "history_manager", history)
    monkeypatch.setattr(transcription, "settings_manager", settings)
    monkeypatch.setattr(transcription, "send_paste", paste)
    monkeypatch.setattr(transcription, "is_accessibility_trusted", lambda: True)
    overlay = Mock()
    overlay.emit.side_effect = lambda state: events.append(("overlay", state))
    controller = SimpleNamespace(
        ui_controller=ui,
        recorder=FakeRecorder(events),
        current_backend=None,
        streaming_runtime=Mock(),
        is_meeting_active=lambda: False,
        overlay_state_update=overlay,
        status_update=Mock(),
        recording_state_changed=Mock(),
        recording_destination_changed=Mock(),
        persistence_executor=SimpleNamespace(submit=lambda fn, *args: fn(*args)),
        _pending_audio_path="recording.wav",
        _pending_audio_duration=10.0,
        _pending_file_size=4096,
        _pending_source_name="Quick Record",
        _pending_streaming_text="",
        _transcription_elapsed=0.1,
        _transcription_start_time=None,
    )
    runtime = TranscriptionRuntime(controller)
    controller.history_persisted = SimpleNamespace(emit=runtime.on_history_persisted)
    monkeypatch.setattr(runtime, "_model_info_for_history", lambda: "parakeet")
    return SimpleNamespace(
        events=events,
        ui=ui,
        history=history,
        settings=settings,
        paste=paste,
        controller=controller,
        runtime=runtime,
    )


@pytest.fixture
def h(monkeypatch):
    harness = _harness(monkeypatch)
    assert harness.runtime._claim_job()
    return harness


# --- #5: paste before history ----------------------------------------------


def test_paste_happens_before_history_is_saved(h):
    h.runtime.on_transcription_complete("hello world")

    events = h.events
    assert events.index("stage") < events.index("paste") < events.index("history")
    assert events.index("history") < events.index("refresh_history")
    # History reads the one-shot metadata before it is cleared.
    entry = h.history.entries[0]
    assert entry["text"] == "hello world"
    assert entry["source_audio_path"] == "recording.wav"
    assert entry["audio_duration"] == 10.0
    assert entry["source_name"] == "Quick Record"
    assert h.controller._pending_audio_path is None
    assert h.controller._pending_source_name is None
    assert not h.runtime.has_active_job


def test_paste_status_stays_the_final_status(h):
    h.runtime.on_transcription_complete("hello world")

    statuses = [e for e in h.events if isinstance(e, tuple) and e[0] == "status"]
    assert statuses == [("status", "Ready (Pasted)")]


@pytest.fixture
def stopped(monkeypatch):
    h = _harness(monkeypatch)
    h.controller.executor = Mock()  # finish on demand, as if Qt received the result
    h.controller.recorder.get_recording_duration = lambda: 10.0
    h.metrics = {}
    monkeypatch.setattr(diagnostics, "record_metrics", h.metrics.update)
    assert h.runtime.start_recording()
    h.now = 100.0
    clock = SimpleNamespace(monotonic=lambda: h.now, time=time.time)
    monkeypatch.setattr(transcription, "time", clock)

    def read_caret(job):
        h.now += 0.25
        return job

    monkeypatch.setattr(transcription.dictation_pipeline, "read_caret", read_caret)
    h.runtime.stop_recording()
    h.now += 1.0
    return h


def test_stop_to_paste_includes_caret_and_clipboard_and_ends_at_dispatch(stopped):
    h = stopped

    def stage(text):
        h.now += 0.125
        return SimpleNamespace(written=True, lease=object(), restore_unavailable=False)

    def send():
        h.now += 0.0625

    def restore(stage):
        h.now += 2.0

    h.ui.stage_transcript_for_paste = stage
    h.paste.side_effect = send
    h.ui.schedule_clipboard_restore = restore
    h.runtime.on_transcription_complete("private transcript")

    assert h.metrics == {
        "stop_to_result_s": 1.0,
        "stop_to_paste_s": 1.4375,
        "result_to_paste_s": 0.1875,
        "clipboard_stage_s": 0.125,
    }
    h.metrics.clear()
    # A later re-transcription also pastes but has no Stop of its own.
    assert h.runtime._claim_job()
    h.runtime.on_transcription_complete("second transcript")
    assert h.paste.call_count == 2
    assert not h.metrics


@pytest.mark.parametrize("outcome", ["copy", "blocked", "stage_failed", "send_failed",
                                    "scratchpad", "empty", "filtered", "recovered"])
def test_no_paste_sample_without_dispatch(stopped, outcome, monkeypatch):
    h = stopped
    if outcome == "copy":
        h.settings.values[SettingsKey.AUTO_PASTE] = False
    elif outcome == "blocked":
        monkeypatch.setattr(transcription, "is_accessibility_trusted", lambda: False)
    elif outcome == "stage_failed":
        h.ui.stage_transcript_for_paste = lambda text: SimpleNamespace(written=False)
    elif outcome == "send_failed":
        h.paste.side_effect = RuntimeError("blocked")
    elif outcome == "scratchpad":
        h.ui.insert_into_scratchpad = lambda text: True
    elif outcome == "filtered":
        h.runtime._filter_canceled = True
    elif outcome == "recovered":
        h.runtime._deliver_to_clipboard = False
    h.runtime.on_transcription_complete("" if outcome == "empty" else "private")
    assert h.metrics == {"stop_to_result_s": 1.0}


def test_history_failure_still_pastes(h, caplog):
    h.history.error = RuntimeError("database is locked")

    with caplog.at_level(logging.ERROR, logger=transcription.logger.name):
        h.runtime.on_transcription_complete("hello world")

    assert h.paste.called
    assert "Ready (Pasted)" in h.ui.statuses
    assert "History could not be saved: database is locked" in h.ui.statuses[-1]
    assert "Failed to save transcription to history" in caplog.text
    assert h.controller._pending_audio_path is None
    assert not h.runtime.has_active_job


def test_paste_failure_still_records_history(h):
    h.paste.side_effect = RuntimeError("blocked")

    h.runtime.on_transcription_complete("hello world")

    assert "commit" in h.events
    assert [entry["text"] for entry in h.history.entries] == ["hello world"]
    assert h.ui.statuses[-1].startswith("Auto-paste failed. Copied. Press ")
    assert not h.runtime.has_active_job


def test_unexpected_clipboard_error_still_records_history_and_frees_the_job(h):
    h.ui.stage_error = RuntimeError("clipboard exploded")

    with pytest.raises(RuntimeError, match="clipboard exploded"):
        h.runtime.on_transcription_complete("hello world")

    assert [entry["text"] for entry in h.history.entries] == ["hello world"]
    assert h.controller._pending_audio_path is None
    assert not h.runtime.has_active_job


def test_upload_displays_ready_then_saves_history_and_never_pastes(h):
    h.runtime._deliver_to_clipboard = False

    h.runtime.on_transcription_complete("uploaded words")

    delivery = [e for e in h.events if not (isinstance(e, tuple) and e[0] == "overlay")]
    assert delivery == [("status", "Transcript ready to copy"), "history", "refresh_history"]
    assert not h.paste.called
    assert not h.runtime.has_active_job


def test_empty_result_skips_history_and_paste_and_drops_the_prefetch(h):
    h.runtime.on_transcription_complete("   ")

    assert h.history.entries == []
    assert not h.paste.called
    assert "discard_prefetch" in h.events
    assert not h.runtime.has_active_job


def test_copy_only_delivery_drops_the_prefetch(h):
    h.settings.values[SettingsKey.AUTO_PASTE] = False

    h.runtime.on_transcription_complete("hello world")

    assert not h.paste.called
    assert h.events.index("discard_prefetch") < h.events.index("copy")
    assert h.ui.statuses[-1] == "Ready"
    assert len(h.history.entries) == 1


def test_transcription_error_drops_the_prefetch(h):
    h.runtime.on_transcription_error("backend unavailable")

    assert "discard_prefetch" in h.events
    assert not h.runtime.has_active_job


# --- #4: snapshot prefetch lifecycle ----------------------------------------


def test_recording_start_requests_one_prefetch_after_the_recorder_and_overlay(
    monkeypatch,
):
    h = _harness(monkeypatch)

    assert h.runtime.start_recording()

    events = h.events
    assert events.count("prefetch") == 1
    assert events.index("recorder_start") < events.index("prefetch")
    overlay = next(i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "overlay")
    assert overlay < events.index("prefetch")


def test_no_prefetch_when_auto_paste_is_off(monkeypatch):
    h = _harness(monkeypatch)
    h.settings.values[SettingsKey.AUTO_PASTE] = False

    assert h.runtime.start_recording()

    assert "prefetch" not in h.events


def test_failed_start_requests_no_prefetch_and_drops_any_stale_one(monkeypatch):
    h = _harness(monkeypatch)
    h.controller.recorder.start_ok = False

    assert not h.runtime.start_recording()

    assert "prefetch" not in h.events
    assert "discard_prefetch" in h.events


def test_refused_start_touches_no_clipboard(monkeypatch):
    h = _harness(monkeypatch)
    h.controller.is_meeting_active = lambda: True

    assert not h.runtime.start_recording()

    assert "prefetch" not in h.events
    assert "recorder_start" not in h.events


def test_cancel_during_recording_drops_the_prefetch(monkeypatch):
    h = _harness(monkeypatch)
    assert h.runtime.start_recording()

    h.runtime.cancel()

    assert h.events.index("prefetch") < h.events.index("discard_prefetch")


# --- #4 end to end through a real TemporaryClipboard -------------------------


class SequencedClipboard:
    """In-memory clipboard with a Windows-style change counter."""

    def __init__(self, text):
        self.counter = 1
        self._mime_data = QMimeData()
        self._mime_data.setText(text)

    def sequence(self):
        return self.counter

    def mimeData(self):
        return self._mime_data

    def setMimeData(self, mime_data):
        self._mime_data = mime_data
        self.counter += 1

    def setText(self, text):
        mime_data = QMimeData()
        mime_data.setText(text)
        self.setMimeData(mime_data)

    def text(self):
        return self._mime_data.text()


@pytest.fixture
def captures(monkeypatch):
    calls = []
    original = ClipboardSnapshot.capture.__func__

    def counting_capture(cls, mime_data):
        calls.append(threading.current_thread())
        return original(cls, mime_data)

    monkeypatch.setattr(ClipboardSnapshot, "capture", classmethod(counting_capture))
    return calls


def _clipboard_harness(monkeypatch, text="user's own clipboard"):
    clipboard = SequencedClipboard(text)
    temporary = TemporaryClipboard(clipboard, sequence_source=clipboard.sequence)
    harness = _harness(
        monkeypatch, lambda events: TemporaryClipboardUI(events, temporary)
    )
    harness.clipboard = clipboard
    return harness


def _start_from_hotkey_thread(runtime):
    started = []
    worker = threading.Thread(target=lambda: started.append(runtime.start_recording()))
    worker.start()
    worker.join()
    assert started == [True]


def _wait_for_prefetch(captures, timeout=2.0):
    """Pump until the prefetch a hotkey-thread start requested has been taken.

    It crosses two hops, a queued signal and then a zero-delay timer, so a
    fixed-length pump can end before the second on a busy machine.
    """
    deadline = time.monotonic() + timeout
    while not captures:
        assert time.monotonic() < deadline, "the clipboard prefetch never ran"
        _pump(5)


def test_dictation_pastes_without_copying_the_clipboard_again(monkeypatch, captures):
    h = _clipboard_harness(monkeypatch)
    _start_from_hotkey_thread(h.runtime)
    _wait_for_prefetch(captures)
    # Captured once, on the Qt thread, while "recording".
    assert captures == [threading.main_thread()]

    h.controller.recorder.is_recording = False
    assert h.runtime._claim_job()
    h.runtime.on_transcription_complete("dictated words")

    assert len(captures) == 1
    assert h.paste.called
    assert h.clipboard.text() == "dictated words"
    _pump()
    assert h.clipboard.text() == "user's own clipboard"


def test_restore_off_pastes_and_leaves_the_transcript_without_copying_the_clipboard(
    monkeypatch, captures
):
    h = _clipboard_harness(monkeypatch)
    h.settings.values[SettingsKey.RESTORE_CLIPBOARD] = False
    _start_from_hotkey_thread(h.runtime)
    _pump()
    assert captures == []  # nothing to put back, so nothing prefetched

    h.controller.recorder.is_recording = False
    assert h.runtime._claim_job()
    h.runtime.on_transcription_complete("dictated words")
    _pump()

    assert captures == []
    assert h.paste.called
    assert h.clipboard.text() == "dictated words"
    assert h.ui.statuses[-1] == "Ready (Pasted)"


def test_restore_is_off_until_turned_on(monkeypatch, captures):
    h = _clipboard_harness(monkeypatch)
    del h.settings.values[SettingsKey.RESTORE_CLIPBOARD]
    _start_from_hotkey_thread(h.runtime)
    _pump()
    assert captures == []

    h.controller.recorder.is_recording = False
    assert h.runtime._claim_job()
    h.runtime.on_transcription_complete("dictated words")
    _pump()

    assert h.paste.called
    assert h.clipboard.text() == "dictated words"


def test_copy_made_during_dictation_is_what_gets_restored(monkeypatch, captures):
    h = _clipboard_harness(monkeypatch)
    _start_from_hotkey_thread(h.runtime)
    _wait_for_prefetch(captures)

    h.clipboard.setText("copied mid-dictation")
    h.controller.recorder.is_recording = False
    assert h.runtime._claim_job()
    h.runtime.on_transcription_complete("dictated words")
    _pump()

    assert len(captures) == 2
    assert h.clipboard.text() == "copied mid-dictation"


def test_canceled_dictation_leaves_no_snapshot_behind(monkeypatch, captures):
    h = _clipboard_harness(monkeypatch)
    _start_from_hotkey_thread(h.runtime)
    _wait_for_prefetch(captures)
    h.runtime.cancel()
    _pump()

    h.ui.temporary.stage_text("next transcript")

    assert len(captures) == 2
