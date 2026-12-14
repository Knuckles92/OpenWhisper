"""Recovery actions in the shared classic and Omarchy History sidebar."""
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6.QtWidgets import QMessageBox

from services.storage.history_manager import history_manager
from services.storage.models import FAILED_RECORDING_KIND
from ui_qt.widgets.history_sidebar import HistorySidebar


def _wait(qapp, condition):
    deadline = time.monotonic() + 4
    while not condition() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    assert condition()


def _failed(wav):
    return history_manager.add_entry(
        text="", model="local_whisper", source_audio_path=str(wav),
        source_name="Quick Record", entry_kind=FAILED_RECORDING_KIND,
    )


@pytest.fixture(params=["classic", "omarchy"])
def sidebar(qapp, monkeypatch, request):
    monkeypatch.setenv("OPENWHISPER_UI", request.param)
    panel = HistorySidebar()
    panel.resize(panel.EXPANDED_WIDTH, 550)
    panel.show()
    yield panel
    panel.deleteLater()


def test_retry_all_includes_older_pages_but_not_missing_audio(sidebar, qapp, tmp_path):
    wav = tmp_path / "failed.wav"
    wav.write_bytes(b"RIFF")
    missing = _failed(wav)
    for _ in range(sidebar.RETRY_PAGE_SIZE):
        _failed(wav)
    Path(history_manager.get_recording_path(missing.audio_file)).unlink()
    sidebar.MAX_HISTORY_ITEMS = 1
    latest = history_manager.add_entry(text="ordinary", model="local_whisper")

    sidebar.expand()
    _wait(qapp, lambda: bool(sidebar._retry_cards))
    assert list(sidebar._history_cards) == [latest.id]
    assert sidebar.retry_header.text() == "Needs retry (1–3 of 4)"
    assert sidebar.retry_all_button.text() == "Retry all"
    assert not sidebar.previous_retries.isEnabled()
    assert not sidebar.retry_group.isHidden()
    assert sidebar.retry_all_button.geometry().right() < sidebar.retry_group.width()
    requested = []
    canceled = []
    sidebar.retry_all_requested.connect(requested.append)
    sidebar.cancel_retries_requested.connect(lambda: canceled.append(True))
    sidebar.next_retries.click()
    _wait(qapp, lambda: missing.id in sidebar._retry_cards)
    assert not hasattr(sidebar._retry_cards[missing.id][1], "retranscribe_btn")
    sidebar.retry_all_button.click()
    expected = tuple(row.id for row in history_manager.retry_queue() if row.id != missing.id)
    assert requested == [expected]
    sidebar.set_retry_progress(1, len(expected))
    sidebar.retry_all_button.click()
    assert canceled == [True]
    assert requested == [expected]
    sidebar.set_retry_progress(0, 0)
    sidebar.search_input.setText("ordinary")
    _wait(qapp, sidebar.retry_group.isHidden)
    assert list(sidebar._history_cards) == [latest.id]


def test_keep_preserves_manual_retry_and_discard_requires_confirmation(sidebar, qapp, tmp_path):
    wav = tmp_path / "failed.wav"
    wav.write_bytes(b"RIFF")
    entry = _failed(wav)
    saved = Path(history_manager.get_recording_path(entry.audio_file))
    sidebar.expand()
    _wait(qapp, lambda: entry.id in sidebar._retry_cards)
    assert not sidebar._history_cards
    card = sidebar._retry_cards[entry.id][1]
    assert card.discard_button.geometry().right() < card.width()
    card.keep_button.click()
    _wait(qapp, lambda: entry.id in sidebar._history_cards)
    assert sidebar.retry_group.isHidden()
    assert saved.is_file()
    requests = []
    sidebar.retranscribe_requested.connect(requests.append)
    card = sidebar._history_cards[entry.id][1]
    card.retranscribe_btn.click()
    assert requests == [str(saved)]
    with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.No):
        card.discard_button.click()
    assert saved.is_file()
    _wait(qapp, lambda: entry.id in sidebar._history_cards)
    with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
        card.discard_button.click()
    _wait(qapp, lambda: not sidebar._history_cards)
    assert not saved.exists()
    assert history_manager.get_entry_by_id(entry.id) is None
