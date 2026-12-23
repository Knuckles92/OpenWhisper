"""Shortcuts and jobs run on worker threads; the widgets they change belong to the Qt thread.

2.9.21 rewrote Quick Record's live words from the hotkey thread, which crashed the
app inside Qt on the second recording. These use the real window: a fake one can't tell.
"""
import threading

import pytest
from PyQt6.QtTest import QTest

from tests.test_paste_latency import _harness
from ui_qt.ui_controller import UIController


@pytest.fixture
def ui():
    controller = UIController()
    yield controller
    controller.cleanup()


def _threads_of(monkeypatch, target, name):
    """The threads ``target.name`` is called on from here."""
    threads, call = [], getattr(target, name)

    def recorded(*args):
        threads.append(threading.current_thread())
        if threads[-1] is threading.main_thread():
            call(*args)

    monkeypatch.setattr(target, name, recorded)
    return threads


def _on_a_worker(call):
    results = []
    worker = threading.Thread(target=lambda: results.append(call()))
    worker.start()
    worker.join(10)
    assert results, "the worker did not finish"
    QTest.qWait(20)
    return results[0]


def test_a_recording_started_by_shortcut_clears_the_last_one_on_the_qt_thread(monkeypatch, ui):
    tab = ui.main_window.quick_record_tab
    words = _threads_of(monkeypatch, tab.live_pane.words, "set_words")
    stats = _threads_of(monkeypatch, tab, "clear_transcription_stats")
    card = _threads_of(monkeypatch, tab.file_info_card, "clear_result")
    harness = _harness(monkeypatch, lambda events: ui)
    tab.set_partial_transcription("Words from the last recording", True)
    words.clear()

    assert _on_a_worker(harness.runtime.start_recording)

    main = threading.main_thread()
    assert (words, stats, card) == ([main], [main], [main])
    assert tab.live_pane.words.words == ""


def test_a_retry_that_ends_on_a_worker_updates_history_on_the_qt_thread(monkeypatch, ui):
    shown = _threads_of(monkeypatch, ui.main_window.history_sidebar, "set_retry_progress")
    _on_a_worker(lambda: ui.set_retry_progress(0, 0))
    assert shown == [threading.main_thread()]
