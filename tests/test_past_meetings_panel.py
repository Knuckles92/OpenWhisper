"""Qt tests for the Meeting Mode Past Meetings sidebar content."""
import json
import os
import threading
import time
from datetime import datetime, timedelta

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel, QPushButton

from meeting.state.schema import FinalizationState, MeetingState, TopicState
from ui_qt.widgets.past_meetings_panel import (
    PastMeetingItem,
    PastMeetingsPanel,
    _format_duration,
)


def _list_cards(panel):
    cards = []
    layout = panel.meetings_list_layout
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if isinstance(widget, PastMeetingItem):
            cards.append(widget)
    return cards


def _meeting(
    meeting_id: str,
    status: str = "ended",
    title: str = "Review",
    *,
    finalization=None,
    cloud_enabled=True,
):
    started = datetime(2025, 1, 2, 9, 30)
    row = {
        "id": meeting_id,
        "title": title,
        "status": status,
        "started_at": started.isoformat(),
        "ended_at": (started + timedelta(minutes=42)).isoformat(),
        "paused_total_s": 120,
        "cloud_enabled": cloud_enabled,
    }
    if finalization is not None:
        state = MeetingState(
            meeting_id=meeting_id,
            status=status,
            cloud_enabled=cloud_enabled,
            title=title,
            finalization=finalization,
        )
        row["state_json"] = json.dumps(state.to_dict())
    return row


def test_panel_filters_live_sessions_and_emits_selected_meeting():
    app = QApplication.instance() or QApplication([])
    panel = PastMeetingsPanel(
        meeting_provider=lambda: [
            _meeting("m_live", status="active"),
            _meeting("m_done", title="Planning review"),
        ]
    )
    selected = []
    panel.meeting_selected.connect(selected.append)

    panel.refresh()
    cards = panel.findChildren(PastMeetingItem)

    assert [card.meeting_id for card in cards] == ["m_done"]
    assert cards[0].title_label.text() == "Planning review"
    assert "40 min" in cards[0].detail_label.text()
    assert cards[0].findChild(QPushButton, "pastMeetingOpenButton") is None
    QTest.mouseClick(cards[0], Qt.MouseButton.LeftButton)
    assert selected == ["m_done"]
    assert cards[0].property("selected") is True

    panel.deleteLater()
    app.processEvents()


def test_panel_shows_empty_state():
    app = QApplication.instance() or QApplication([])
    panel = PastMeetingsPanel(meeting_provider=lambda: [])

    panel.refresh()

    empty_label = panel.findChild(QLabel, "pastMeetingsEmpty")
    assert empty_label is not None
    assert empty_label.text() == "No past meetings yet"

    panel.deleteLater()
    app.processEvents()


def test_panel_shows_insights_pills():
    app = QApplication.instance() or QApplication([])
    panel = PastMeetingsPanel(
        meeting_provider=lambda: [
            _meeting(
                "m_saved",
                title="Deferred review",
                finalization=FinalizationState(
                    status="failed",
                    message="interrupted",
                    card_deferred=True,
                ),
            ),
            _meeting(
                "m_ready",
                title="Ready review",
                finalization=FinalizationState(status="completed", message="done"),
            ),
        ]
    )

    panel.refresh()
    cards = panel.findChildren(PastMeetingItem)

    assert [card.meeting_id for card in cards] == ["m_saved", "m_ready"]
    assert cards[0].insights_pill.text() == "Saved for later"
    assert cards[1].insights_pill.text() == "Ready"
    assert "40 min" in cards[0].detail_label.text()
    assert "Ended" not in cards[0].detail_label.text()

    panel.deleteLater()
    app.processEvents()


def test_failed_and_empty_meetings_are_labeled_honestly():
    app = QApplication.instance() or QApplication([])
    failed = _meeting("m_failed", status="failed", title="")
    failed["content_summary"] = {
        "is_empty": True,
        "has_audio": False,
        "has_transcript": False,
    }
    panel = PastMeetingsPanel(meeting_provider=lambda: [failed])

    panel.refresh()
    card = panel.findChild(PastMeetingItem)

    assert card is not None
    assert card.title_label.text() == "Failed meeting"
    assert card.content_label.text() == "Meeting failed to start"
    assert "Failed" in card.detail_label.text()
    assert card.insights_pill.text() == "Failed start"

    panel.deleteLater()
    app.processEvents()


def test_untitled_row_shows_topic_as_title():
    app = QApplication.instance() or QApplication([])
    row = _meeting("m_topic", title="")
    state = MeetingState(
        meeting_id="m_topic",
        title="",
        topic=TopicState(current="Quarterly roadmap"),
    )
    row["state_json"] = json.dumps(state.to_dict())
    panel = PastMeetingsPanel(meeting_provider=lambda: [row])

    panel.refresh()
    card = panel.findChild(PastMeetingItem)

    assert card is not None
    assert card.title_label.text() == "Quarterly roadmap"

    panel.deleteLater()
    app.processEvents()


def test_panel_search_filters_and_empty_copy():
    app = QApplication.instance() or QApplication([])
    planning = _meeting("m_plan", title="Planning review")
    planning["content_summary"] = {
        "has_transcript": True,
        "preview_text": "We should ship the sidebar polish next.",
    }
    standup = _meeting("m_stand", title="Standup")
    standup["content_summary"] = {
        "has_transcript": False,
        "preview_text": "",
    }
    panel = PastMeetingsPanel(meeting_provider=lambda: [planning, standup])
    panel.refresh()

    header = panel.findChild(QLabel, "sectionHeader")
    assert header is not None
    assert header.text() == "2 meetings"

    copied = []
    panel.copy_transcript_requested.connect(copied.append)
    cards = panel.findChildren(PastMeetingItem)
    assert cards[0].preview_label.text().startswith("We should ship")
    cards[0].copy_transcript_requested.emit(cards[0].meeting_id)
    assert copied == ["m_plan"]

    panel.search_input.blockSignals(True)
    panel.search_input.setText("planning")
    panel.search_input.blockSignals(False)
    panel._rebuild_list()
    assert [card.meeting_id for card in _list_cards(panel)] == ["m_plan"]

    panel.search_input.blockSignals(True)
    panel.search_input.setText("no-such-meeting")
    panel.search_input.blockSignals(False)
    panel._rebuild_list()
    assert _list_cards(panel) == []
    empty = panel.findChild(QLabel, "pastMeetingsEmpty")
    assert empty is not None
    assert empty.text() == "No matching meetings"

    panel.deleteLater()
    app.processEvents()


def test_repository_refresh_runs_off_ui_thread_and_requests_one_page():
    app = QApplication.instance() or QApplication([])
    main_thread = threading.get_ident()
    called = threading.Event()

    class Repo:
        def list_past_meeting_summaries(self, *, limit, query):
            self.args = (limit, query)
            self.thread_id = threading.get_ident()
            called.set()
            row = _meeting("m_async", title="Async review")
            row["content_summary"] = {
                "has_audio": False,
                "has_transcript": False,
                "is_empty": True,
                "preview_text": "",
            }
            return [row]

    repo = Repo()
    panel = PastMeetingsPanel(repository=repo)
    panel.refresh()
    assert called.wait(1.0)
    deadline = time.monotonic() + 1.0
    while not _list_cards(panel) and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)

    assert repo.args == (panel.MAX_MEETINGS + 1, "")
    assert repo.thread_id != main_thread
    assert [card.meeting_id for card in _list_cards(panel)] == ["m_async"]

    panel.deleteLater()
    app.processEvents()


def test_subminute_duration_uses_seconds_instead_of_zero_minutes():
    meeting = {
        "started_at": "2026-08-20T16:55:00Z",
        "ended_at": "2026-08-20T16:55:40Z",
        "paused_total_s": 0,
    }

    assert _format_duration(meeting) == "40 sec"


def test_past_meeting_context_menu_exposes_read_and_open_web_actions():
    from unittest.mock import patch
    from PyQt6.QtCore import QPoint

    app = QApplication.instance() or QApplication([])
    panel = PastMeetingsPanel(
        meeting_provider=lambda: [_meeting("m_ctx", title="Context review")]
    )
    read_ids = []
    web_ids = []
    panel.read_meeting_requested.connect(read_ids.append)
    panel.open_web_requested.connect(web_ids.append)
    panel.refresh()
    card = _list_cards(panel)[0]

    captured = {}

    def fake_exec(menu_self, _pos):
        actions = {a.text(): a for a in menu_self.actions() if not a.isSeparator()}
        captured["actions"] = actions
        actions["Read meeting…"].trigger()
        actions["Open in Web UI"].trigger()
        return None

    with patch("PyQt6.QtWidgets.QMenu.exec", fake_exec):
        card._show_context_menu(QPoint(4, 4))

    assert "Read meeting…" in captured["actions"]
    assert "Open in Web UI" in captured["actions"]
    assert captured["actions"]["Read meeting…"].isEnabled()
    assert captured["actions"]["Open in Web UI"].isEnabled()
    assert read_ids == ["m_ctx"]
    assert web_ids == ["m_ctx"]

    # Non-historical local item disables read/web actions.
    active_card = PastMeetingItem(_meeting("m_live", status="active", title="Live"))
    active_captured = {}

    def fake_exec_active(menu_self, _pos):
        active_captured["actions"] = {
            a.text(): a for a in menu_self.actions() if not a.isSeparator()
        }
        return None

    with patch("PyQt6.QtWidgets.QMenu.exec", fake_exec_active):
        active_card._show_context_menu(QPoint(4, 4))

    assert not active_captured["actions"]["Read meeting…"].isEnabled()
    assert not active_captured["actions"]["Open in Web UI"].isEnabled()

    # Remote (stored_on) item omits local read/web actions.
    remote_row = _meeting("m_remote", title="Remote")
    remote_row["stored_on"] = "Desktop"
    remote_card = PastMeetingItem(remote_row)
    remote_captured = {}

    def fake_exec_remote(menu_self, _pos):
        remote_captured["actions"] = {
            a.text(): a for a in menu_self.actions() if not a.isSeparator()
        }
        return None

    with patch("PyQt6.QtWidgets.QMenu.exec", fake_exec_remote):
        remote_card._show_context_menu(QPoint(4, 4))

    assert "Read meeting…" not in remote_captured["actions"]
    assert "Open in Web UI" not in remote_captured["actions"]

    active_card.deleteLater()
    remote_card.deleteLater()
    panel.deleteLater()
    app.processEvents()


def test_transcript_viewer_dialog_set_meeting_document():
    from ui_qt.dialogs.transcript_viewer_dialog import TranscriptViewerDialog

    app = QApplication.instance() or QApplication([])
    dialog = TranscriptViewerDialog()
    dialog.set_meeting_document(
        {
            "meeting_id": "m1",
            "title": "Architecture Sync",
            "pages": [
                {
                    "label": "Summary",
                    "text": "# Architecture Sync\n\nDecisions made.",
                    "tooltip": "Meeting report",
                },
                {
                    "label": "Transcript",
                    "text": "Alice: Ship it.",
                    "raw": "um Alice ship it",
                    "tooltip": "Full transcript",
                },
            ],
        }
    )

    assert dialog.windowTitle() == "Meeting — Architecture Sync"
    assert dialog.title_label.text() == "Architecture Sync"
    assert dialog.page_tabs.count() == 2
    assert dialog.page_tabs.tabText(0) == "Summary"
    assert dialog.page_tabs.tabText(1) == "Transcript"
    assert dialog.page_tabs.tabToolTip(0) == "Meeting report"
    assert dialog.shown_text() == "# Architecture Sync\n\nDecisions made."

    dialog.page_tabs.setCurrentIndex(1)
    assert dialog.shown_text() == "Alice: Ship it."
    assert not dialog.version_toggle.isHidden()

    # Fallback when pages is empty.
    dialog.set_meeting_document({"title": "Empty Meeting", "pages": []})
    assert dialog.windowTitle() == "Meeting — Empty Meeting"
    assert dialog.page_tabs.count() == 1
    assert dialog.page_tabs.tabText(0) == "Meeting"
    assert dialog.shown_text() == ""

    dialog.deleteLater()
    app.processEvents()


def test_main_window_update_screen_merges_and_clears_meeting_live_segments():
    from types import SimpleNamespace
    from ui_qt.main_window import MainWindow

    stub = SimpleNamespace(
        _screen_widgets={},
        _screen_updates={"meeting": {}},
    )
    update = MainWindow.update_screen.__get__(stub, type(stub))

    update("meeting", "append_live_segments", {"meeting_id": "m1", "items": [{"id": 1}]})
    update("meeting", "append_live_segments", {"meeting_id": "m1", "items": [{"id": 2}]})
    update("meeting", "set_speech_preview", {"text": "speaking..."})
    update("meeting", "set_live_digest", {"summary": "digest"})

    cached_args, _ = stub._screen_updates["meeting"]["append_live_segments"]
    assert cached_args[0]["items"] == [{"id": 1}, {"id": 2}]

    # replace=True replaces cached items instead of merging.
    update(
        "meeting",
        "append_live_segments",
        {"meeting_id": "m1", "items": [{"id": 9}], "replace": True},
    )
    cached_args, _ = stub._screen_updates["meeting"]["append_live_segments"]
    assert cached_args[0]["items"] == [{"id": 9}]

    # Starting a new meeting clears stale cached live stream entries.
    update("meeting", "set_meeting_state", {"status": "starting", "meeting_id": "m2"})
    assert "append_live_segments" not in stub._screen_updates["meeting"]
    assert "set_speech_preview" not in stub._screen_updates["meeting"]
    assert "set_live_digest" not in stub._screen_updates["meeting"]


def test_ui_controller_open_report_uses_reader_when_web_ui_off():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from ui_qt.ui_controller import UIController

    ctrl = SimpleNamespace(
        _meeting_urls={},
        on_meeting_read_document=MagicMock(return_value={"title": "Demo", "pages": []}),
        on_meeting_open_report=MagicMock(),
        open_meeting_reader=MagicMock(),
    )
    fn = UIController._on_meeting_open_report.__get__(ctrl, type(ctrl))

    with patch("ui_qt.ui_controller.resolve_meeting_web_ui_enabled", return_value=False), patch(
        "ui_qt.ui_controller.settings_manager.load_all_settings", return_value={}
    ):
        fn()
    ctrl.open_meeting_reader.assert_called_once_with()
    ctrl.on_meeting_open_report.assert_not_called()

    ctrl.open_meeting_reader.reset_mock()
    ctrl._meeting_urls = {"host_url": "http://127.0.0.1:9999/host"}
    with patch("ui_qt.ui_controller.resolve_meeting_web_ui_enabled", return_value=False), patch(
        "ui_qt.ui_controller.settings_manager.load_all_settings", return_value={}
    ):
        fn()
    ctrl.open_meeting_reader.assert_not_called()
    ctrl.on_meeting_open_report.assert_called_once_with()


def test_panel_refresh_does_not_flash_top_level_child_windows():
    from PyQt6.QtCore import QEvent, QObject
    from PyQt6.QtWidgets import QWidget

    app = QApplication.instance() or QApplication([])
    host = QWidget()
    panel = PastMeetingsPanel(
        host,
        meeting_provider=lambda: [
            _meeting("m1", status="ended", title="Standup"),
            _meeting("m2", status="failed", title="Sync"),
            _meeting("m3", status="canceled", title="Retro"),
        ],
    )
    host.show()
    app.processEvents()

    shown_windows = []

    class _WindowShowWatcher(QObject):
        def eventFilter(self, obj, event):
            if (
                event.type() == QEvent.Type.Show
                and isinstance(obj, QWidget)
                and obj.isWindow()
            ):
                shown_windows.append((type(obj).__name__, obj.objectName()))
            return False

    watcher = _WindowShowWatcher()
    app.installEventFilter(watcher)
    try:
        panel.refresh()
        app.processEvents()
    finally:
        app.removeEventFilter(watcher)

    assert shown_windows == []
    cards = _list_cards(panel)
    assert len(cards) == 3
    assert all(not card.edit_button.isHidden() for card in cards)
    assert all(card.edit_button.parent() is card for card in cards)

    host.close()
    host.deleteLater()
    app.processEvents()
