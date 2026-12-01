"""Saved meeting editor persistence and desktop interaction."""

import pytest
from PyQt6.QtCore import QItemSelectionModel, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QComboBox, QDialogButtonBox, QPlainTextEdit

from meeting.editor import PAGE_SIZE, load_editor_page, save_editor_changes
from meeting.export.transcript_txt import transcript_lines
from meeting.stored import open_store
from tests.helpers import make_meeting, make_segment

TEST_NOTE = "One item for the agenda."


@pytest.fixture
def saved_meeting(repo):
    meeting_id = make_meeting(repo)
    repo.update_meeting(meeting_id, status="ended")
    row = repo.get_meeting(meeting_id)
    store = open_store(repo, meeting_id, row, historical=True)
    speaker, note, _ = store.apply("host", None, [
        {"op": "upsert_participant", "display_name": "Speaker 1"},
        {"op": "add_item", "card": "live_notes", "text": TEST_NOTE,
         "data": {"heading": "Agenda", "start_s": 1}},
        {"op": "add_item", "card": "user_notes", "text": "Term",
         "data": {"kind": "term_correction", "from": "A", "to": "B"}},
    ])
    assert speaker.ok and note.ok
    repo.add_segments([make_segment(meeting_id, f"sg_{i:04x}", start=1, end=3)
                       for i in range(PAGE_SIZE + 2)])
    return meeting_id, speaker.target_id, note.target_id


def test_saved_edits_keep_evidence_identity_and_write_audit(repo, saved_meeting):
    meeting_id, speaker, note = saved_meeting
    row = repo.get_meeting(meeting_id)
    page = load_editor_page(repo, row, None)
    segment = page.segments[0]
    save_editor_changes(repo, row, page.revision, [
        {"op": "set_title", "text": "Planning"},
        {"op": "rename_participant", "participant_id": speaker, "display_name": "Jordan"},
        {"op": "update_item", "id": note, "set": {"text": "Updated minutes"}},
        {"op": "add_item", "card": "user_notes", "text": "My follow-up"},
        {"op": "reassign_segment_speaker", "segment_id": segment["id"], "participant_id": speaker},
    ])

    row = repo.get_meeting(meeting_id)
    updated = load_editor_page(repo, row, None)
    assert row["title"] == updated.title == "Planning"
    assert updated.notes[0]["data"] == {"heading": "Agenda", "start_s": 1}
    assert [item["text"] for item in updated.notes] == ["Updated minutes", "My follow-up"]
    assert len(updated.segments) == PAGE_SIZE
    assert load_editor_page(repo, row, updated.next_cursor).segments[0]["id"] == f"sg_{PAGE_SIZE:04x}"
    assert updated.segments[0]["id"] == segment["id"]
    assert updated.segments[0]["speaker_pinned"]
    assert transcript_lines(updated.segments[:1], updated.participants)[0].startswith("[00:00:01] Jordan:")
    events = repo.list_events(meeting_id)
    assert events[0]["action"] == "reassign_segment_speaker"
    assert repo.get_event(meeting_id, events[0]["seq"])["inverse"]["participant_id"] is None

    save_editor_changes(repo, row, updated.revision, [{"op": "remove_item", "id": note}])
    reopened = load_editor_page(repo, repo.get_meeting(meeting_id), None)
    assert [item["text"] for item in reopened.notes] == ["My follow-up"]


def test_invalid_batch_saves_nothing(repo, saved_meeting):
    meeting_id, _, _ = saved_meeting
    row = repo.get_meeting(meeting_id)
    page = load_editor_page(repo, row, None)
    with pytest.raises(ValueError, match="Reload"):
        save_editor_changes(repo, row, page.revision, [
            {"op": "set_title", "text": "Never saved"},
            {"op": "reassign_segment_speaker", "segment_id": "missing", "participant_id": None},
        ])
    assert load_editor_page(repo, repo.get_meeting(meeting_id), None).revision == page.revision


def test_edit_checks_revision_inside_database_transaction(repo, saved_meeting, monkeypatch):
    meeting_id, _, note = saved_meeting
    row = repo.get_meeting(meeting_id)
    page = load_editor_page(repo, row, None)
    original = repo.on_ops_applied

    def write_with_concurrent_rename(*args, **kwargs):
        repo.rename_meeting(meeting_id, "Browser title")
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, "on_ops_applied", write_with_concurrent_rename)
    with pytest.raises(ValueError, match="Reload"):
        save_editor_changes(repo, row, page.revision, [
            {"op": "remove_item", "id": note},
        ])
    updated = load_editor_page(repo, repo.get_meeting(meeting_id), None)
    assert updated.title == "Browser title"
    assert updated.notes[0]["id"] == note


def test_cached_dashboard_write_preserves_desktop_note_edit(repo, saved_meeting):
    meeting_id, speaker, note = saved_meeting
    row = repo.get_meeting(meeting_id)
    cached = open_store(repo, meeting_id, row, historical=True, refresh_on_write=True)
    page = load_editor_page(repo, row, None)
    save_editor_changes(repo, row, page.revision, [
        {"op": "update_item", "id": note, "set": {"text": "Desktop edit"}},
    ])
    assert cached.saved_snapshot()["cards"]["live_notes"][0]["text"] == "Desktop edit"
    assert cached.apply("host", None, [
        {"op": "rename_participant", "participant_id": speaker, "display_name": "Browser edit"},
    ])[0].ok
    updated = load_editor_page(repo, repo.get_meeting(meeting_id), None)
    assert updated.notes[0]["text"] == "Desktop edit"
    assert updated.participants[speaker]["display_name"] == "Browser edit"


def _wait_for_editor(editor):
    for _ in range(100):
        if editor._future is None:
            return
        QTest.qWait(35)
    pytest.fail("The meeting editor did not finish its database operation")


@pytest.mark.qt
@pytest.mark.parametrize("shell", ["classic", "omarchy"])
def test_desktop_editor_saves_and_keeps_draft_on_conflict(qapp, repo, saved_meeting, monkeypatch, shell):
    from ui_qt.dialogs.meeting_editor import MeetingEditorDialog
    from ui_qt.main_window import MainWindow
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    monkeypatch.setenv("OPENWHISPER_UI", shell)
    monkeypatch.setattr("ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro", lambda *args: False)
    meeting_id, _, _ = saved_meeting

    def load(cursor):
        return load_editor_page(repo, repo.get_meeting(meeting_id), cursor)

    def save(revision, ops):
        save_editor_changes(repo, repo.get_meeting(meeting_id), revision, ops)

    window = MainWindow()
    window.resize(650, 570)
    window.show()
    window.tabbed_content.set_current_index(TabbedContentWidget.TAB_MEETING_MODE)
    tab = window.meeting_mode_tab
    tab.set_meeting_state({
        "meeting_id": meeting_id, "active": False, "status": "ended",
        "title": "Test meeting", "display_title": "Test meeting",
        "finalization": {"status": "disabled", "content_summary": {"has_transcript": True}},
    })
    dialogs = []

    def show_editor(target_id):
        assert target_id == meeting_id
        editor = MeetingEditorDialog(window, load, save)
        dialogs.append(editor)
        editor.show()

    tab.edit_meeting_requested.connect(show_editor)
    assert tab.finalization_edit_button.isVisible()
    tab.finalization_edit_button.click()
    editor = dialogs[0]
    editor.resize(460, 410)
    try:
        _wait_for_editor(editor)
        assert editor.title_field.text() == "Test meeting"
        editor.title_field.setText("Desktop title")

        def accept_note():
            dialog = qapp.activeModalWidget()
            dialog.findChild(QPlainTextEdit).setPlainText("Follow-up from the desktop")
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()

        editor.notes.setCurrentRow(0)
        QTimer.singleShot(0, accept_note)
        editor.edit_note.click()
        editor.tabs.setCurrentIndex(2)
        editor.transcript.selectionModel().select(
            editor.transcript.model().index(0, 0),
            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
        )
        assert editor.assign_button.isEnabled()

        def accept_speaker():
            dialog = qapp.activeModalWidget()
            dialog.findChild(QComboBox).setCurrentIndex(1)
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Ok).click()

        QTimer.singleShot(0, accept_speaker)
        editor.assign_button.click()
        assert editor.transcript.item(0, 1).text() == "Speaker 1"
        editor.next.click()
        _wait_for_editor(editor)
        assert editor.transcript.rowCount() == 2
        assert editor.title_field.text() == "Desktop title"
        editor.save_button.click()
        _wait_for_editor(editor)
        assert editor.status.text() == "Changes saved."
        saved = load(None)
        assert saved.title == "Desktop title"
        assert saved.notes[0]["text"] == "Follow-up from the desktop"
        assert saved.segments[0]["speaker_pinned"]

        editor.title_field.setText("Keep this draft")
        repo.rename_meeting(meeting_id, "Browser title")
        editor.save_button.click()
        _wait_for_editor(editor)
        assert "Reload" in editor.status.text()
        assert editor.title_field.text() == "Keep this draft"
        assert editor.save_button.isEnabled()
    finally:
        # Close without opening the intentionally blocking discard dialog.
        editor.done(0)
        window._force_quit = True
        window.close()
