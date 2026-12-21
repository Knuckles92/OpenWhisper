"""Native editor for one saved meeting."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from html import escape

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from meeting.editor import EditorPage
from meeting.export.transcript_txt import format_clock, speaker_name
from meeting.state.patches import MAX_NAME_LEN, MAX_TEXT_LEN
from services.storage.titles import normalize_title
from ui_qt.widgets.buttons import (
    Button,
    compact_danger_button,
    compact_primary_button,
    neutral_button,
)

logger = logging.getLogger(__name__)


class MeetingEditorDialog(QDialog):
    def __init__(self, parent, load, save):
        super().__init__(parent)
        self.setObjectName("meetingEditorDialog")
        self.setWindowTitle("Edit meeting")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(740, 520)
        self._load = load
        self._save = save
        self._page: EditorPage | None = None
        self._cursors = [None]
        self._note_changes = {}
        self._speaker_changes = {}
        self._assignments = {}
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="meeting-editor")
        self._future = None
        self._on_result = None
        self._timer = QTimer(self, interval=35)
        self._timer.timeout.connect(self._collect_result)
        self.finished.connect(self._dispose)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)
        form = QFormLayout()
        form.setSpacing(8)
        self.title_field = QLineEdit()
        self.title_field.textChanged.connect(self._update_save_button)
        form.addRow("&Meeting title", self.title_field)
        layout.addLayout(form)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self._build_notes_tab()
        self._build_speakers_tab()
        self._build_transcript_tab()

        self.status = QLabel()
        self.status.setObjectName("infoLabel")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.reload_button = neutral_button(Button("Reload"))
        self.reload_button.clicked.connect(self._reload)
        footer.addWidget(self.reload_button)
        footer.addStretch()
        self.close_button = neutral_button(Button("Close"))
        self.close_button.clicked.connect(self.reject)
        footer.addWidget(self.close_button)
        self.save_button = compact_primary_button(Button("Save changes"))
        self.save_button.setDefault(True)
        self.save_button.clicked.connect(self._save_changes)
        footer.addWidget(self.save_button)
        layout.addLayout(footer)
        self._request_page([None], reset=True)

    def _build_notes_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        self.notes = QListWidget()
        self.notes.setAccessibleName("Meeting notes")
        self.notes.currentItemChanged.connect(self._update_note_actions)
        self.notes.itemDoubleClicked.connect(self._edit_note)
        layout.addWidget(self.notes)
        row = QHBoxLayout()
        row.setSpacing(8)
        add = neutral_button(Button("Add note…"))
        add.clicked.connect(self._add_note)
        self.edit_note = neutral_button(Button("Edit note…"))
        self.edit_note.clicked.connect(self._edit_note)
        self.remove_note = compact_danger_button(Button("Remove note"))
        self.remove_note.clicked.connect(self._remove_note)
        for button in (add, self.edit_note, self.remove_note):
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.tabs.addTab(tab, "&Notes")

    def _build_speakers_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        self.speakers = QListWidget()
        self.speakers.setAccessibleName("Meeting speakers")
        self.speakers.currentItemChanged.connect(self._update_speaker_actions)
        self.speakers.itemDoubleClicked.connect(self._rename_speaker)
        layout.addWidget(self.speakers)
        row = QHBoxLayout()
        row.setSpacing(8)
        add = neutral_button(Button("Add speaker…"))
        add.clicked.connect(self._add_speaker)
        self.rename_speaker = neutral_button(Button("Rename speaker…"))
        self.rename_speaker.clicked.connect(self._rename_speaker)
        for button in (add, self.rename_speaker):
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.tabs.addTab(tab, "&Speakers")

    def _build_transcript_tab(self):
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        self.transcript = QTableWidget(0, 3)
        self.transcript.setAccessibleName("Transcript segments")
        self.transcript.setHorizontalHeaderLabels(["Time", "Speaker", "Transcript"])
        self.transcript.setColumnWidth(0, 85)
        self.transcript.setColumnWidth(1, 125)
        self.transcript.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        # Whole lines, so a speaker can be judged by what was said.
        self.transcript.setWordWrap(True)
        self.transcript.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.transcript.verticalHeader().hide()
        self.transcript.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.transcript.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.transcript.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.transcript.itemSelectionChanged.connect(self._update_assignment_action)
        self.transcript.itemDoubleClicked.connect(self._assign_speaker)
        layout.addWidget(self.transcript)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.assign_button = neutral_button(Button("Assign speaker…"))
        self.assign_button.setToolTip("Select one or more rows, then choose who spoke them")
        self.assign_button.clicked.connect(self._assign_speaker)
        actions.addWidget(self.assign_button)
        actions.addStretch()
        self.previous = neutral_button(Button("Previous"))
        self.previous.clicked.connect(lambda: self._request_page(self._cursors[:-1]))
        self.next = neutral_button(Button("Next"))
        self.next.clicked.connect(
            lambda: self._request_page([*self._cursors, self._page.next_cursor])
        )
        self.page_number = QLabel()
        self.page_number.setObjectName("infoLabel")
        actions.addWidget(self.previous)
        actions.addWidget(self.page_number)
        actions.addWidget(self.next)
        layout.addLayout(actions)
        self.tabs.addTab(tab, "&Transcript")

    def _request_page(self, cursors, *, reset=False, saved=False):
        self._start_job(
            "Loading meeting…", self._load, (cursors[-1],),
            lambda page: self._show_page(page, cursors, reset=reset, saved=saved),
        )

    def _show_page(self, page, cursors, *, reset, saved):
        if self._page is not None and not reset and page.revision != self._page.revision:
            self.status.setText("This meeting changed. Reload it to see the latest version.")
            return
        self._page = page
        self._cursors = cursors
        if reset:
            self._note_changes.clear()
            self._speaker_changes.clear()
            self._assignments.clear()
        if reset:
            self.title_field.setText(page.title)
        self.tabs.setEnabled(True)
        self.title_field.setEnabled(True)
        self.status.setText("Changes saved." if saved else "")
        self._render_notes()
        self._render_speakers()
        self._render_transcript()
        if reset or not self.focusWidget():
            self.title_field.setFocus()

    def _render_notes(self, select=None):
        self.notes.clear()
        records = {
            note["id"]: note
            for note in self._page.notes
        }
        records.update(self._note_changes)
        for key, note in records.items():
            if note is None:
                continue
            category = "Meeting minutes" if note["card"] == "live_notes" else "Personal note"
            heading = (note.get("data") or {}).get("heading") or ""
            first_line = (note["text"].splitlines() or [""])[0]
            label = f"{category}  ·  {heading or first_line[:100]}"
            if key in self._note_changes:
                label += "  ·  unsaved"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, key)
            # Rich text so long notes wrap and markup in them stays literal.
            item.setToolTip("<p>" + escape(note["text"]).replace("\n", "<br>") + "</p>")
            self.notes.addItem(item)
            if key == select:
                self.notes.setCurrentItem(item)
        self._update_note_actions()

    def _render_speakers(self, select=None):
        self.speakers.clear()
        for key, speaker in self._participants().items():
            label = speaker["display_name"]
            if key in self._speaker_changes:
                label += "  ·  unsaved"
            elif speaker.get("is_provisional"):
                label += "  ·  suggested"
            item = QListWidgetItem(label)
            if speaker.get("is_provisional") and key not in self._speaker_changes:
                item.setToolTip("Rename this speaker, or keep the name, to confirm it")
            item.setData(Qt.ItemDataRole.UserRole, key)
            self.speakers.addItem(item)
            if key == select:
                self.speakers.setCurrentItem(item)
        self._update_speaker_actions()

    def _participants(self):
        return {**self._page.participants, **self._speaker_changes}

    def _render_transcript(self):
        self.transcript.setRowCount(len(self._page.segments))
        participants = self._participants()
        for row, segment in enumerate(self._page.segments):
            current = {**segment}
            if segment["id"] in self._assignments:
                current["speaker_participant_id"] = self._assignments[segment["id"]]
            for column, value in enumerate((
                format_clock(segment["start_s"]), speaker_name(current, participants),
                segment["text"],
            )):
                item = QTableWidgetItem(value)
                if column == 1 and segment["id"] in self._assignments:
                    font = item.font()
                    font.setItalic(True)
                    item.setFont(font)
                    item.setToolTip("Unsaved speaker change")
                self.transcript.setItem(row, column, item)
        self.transcript.clearSelection()
        self._update_assignment_action()
        self.previous.setEnabled(len(self._cursors) > 1)
        self.next.setEnabled(self._page.next_cursor is not None)
        self.page_number.setText(f"Page {len(self._cursors)}" if self._page.segments else "No transcript")

    def _update_note_actions(self):
        selected = self.notes.currentItem() is not None
        self.edit_note.setEnabled(selected)
        self.remove_note.setEnabled(selected)

    def _update_speaker_actions(self):
        self.rename_speaker.setEnabled(self.speakers.currentItem() is not None)

    def _update_assignment_action(self):
        self.assign_button.setEnabled(bool(self.transcript.selectionModel().selectedRows()))

    def _add_note(self):
        self._edit_note_text(object(), {"card": "user_notes", "text": ""})

    def _edit_note(self):
        key = self.notes.currentItem().data(Qt.ItemDataRole.UserRole)
        note = self._note_changes.get(key) or next(
            note for note in self._page.notes if note["id"] == key
        )
        self._edit_note_text(key, note)

    def _edit_note_text(self, key, note):
        dialog = QDialog(self)
        dialog.setWindowTitle("Edit note" if note["text"] else "Add note")
        dialog.resize(490, 340)
        layout = QVBoxLayout(dialog)
        field = QPlainTextEdit()
        field.setAccessibleName("Note text")
        field.setPlainText(note["text"])
        layout.addWidget(field)
        limit = QLabel()
        layout.addWidget(limit)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def validate():
            text = field.toPlainText().strip()
            limit.setText(f"{len(text)} / {MAX_TEXT_LEN} characters")
            buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
                0 < len(text) <= MAX_TEXT_LEN
            )

        field.textChanged.connect(validate)
        validate()
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._note_changes[key] = {**note, "text": field.toPlainText().strip()}
        self._render_notes(key)
        self._update_save_button()

    def _remove_note(self):
        key = self.notes.currentItem().data(Qt.ItemDataRole.UserRole)
        if isinstance(key, str):
            self._note_changes[key] = None
        else:
            del self._note_changes[key]
        self._render_notes()
        self._update_save_button()

    def _add_speaker(self):
        self._edit_speaker(object(), "")

    def _rename_speaker(self):
        key = self.speakers.currentItem().data(Qt.ItemDataRole.UserRole)
        self._edit_speaker(key, self._participants()[key]["display_name"])

    def _edit_speaker(self, key, original):
        name, ok = QInputDialog.getText(
            self, "Rename speaker" if original else "Add speaker",
            f"Speaker name (up to {MAX_NAME_LEN} characters)", text=original,
        )
        if not ok:
            return
        name = name.strip()
        if not 0 < len(name) <= MAX_NAME_LEN:
            self.status.setText(f"Enter a speaker name of 1 to {MAX_NAME_LEN} characters.")
            return
        self._speaker_changes[key] = {"display_name": name}
        self._render_speakers(key)
        self._render_transcript()
        self._update_save_button()

    def _assign_speaker(self):
        selected = self.transcript.selectionModel().selectedRows()
        dialog = QDialog(self)
        dialog.setWindowTitle("Assign speaker")
        layout = QFormLayout(dialog)
        combo = QComboBox()
        combo.addItem("Use the audio channel label", None)
        participants = self._participants()
        for key, participant in participants.items():
            if isinstance(key, str):
                combo.addItem(participant["display_name"], key)
        layout.addRow("&Speaker", combo)
        if not participants or any(not isinstance(key, str) for key in participants):
            hint = QLabel("Add and save speakers on the Speakers tab before assigning them.")
            hint.setWordWrap(True)
            layout.addRow(hint)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        current = {
            self._assignments.get(segment["id"], segment.get("speaker_participant_id"))
            for segment in (self._page.segments[index.row()] for index in selected)
        }
        combo.setCurrentIndex(combo.findData(next(iter(current))) if len(current) == 1 else -1)
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        combo.currentIndexChanged.connect(lambda index: ok.setEnabled(index >= 0))
        ok.setEnabled(combo.currentIndex() >= 0)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            for index in selected:
                segment = self._page.segments[index.row()]
                if (segment.get("speaker_participant_id") == combo.currentData()
                        and segment["speaker_pinned"]):
                    self._assignments.pop(segment["id"], None)
                else:
                    self._assignments[segment["id"]] = combo.currentData()
            self._render_transcript()
            self._update_save_button()

    def _operations(self):
        ops = []
        title = self.title_field.text()
        if title != self._page.title:
            ops.append({"op": "set_title", "text": normalize_title(title)})
        for key, speaker in self._speaker_changes.items():
            name = speaker["display_name"]
            if isinstance(key, str):
                original = self._page.participants[key]
                if name != original["display_name"] or original.get("is_provisional"):
                    ops.append({"op": "rename_participant", "participant_id": key, "display_name": name})
            else:
                ops.append({"op": "upsert_participant", "display_name": name})
        originals = {note["id"]: note["text"] for note in self._page.notes}
        for key, note in self._note_changes.items():
            if note is None:
                ops.append({"op": "remove_item", "id": key})
            elif not isinstance(key, str):
                ops.append({"op": "add_item", "card": note["card"], "text": note["text"]})
            elif note["text"] != originals[key]:
                ops.append({"op": "update_item", "id": key, "set": {"text": note["text"]}})
        ops.extend(
            {"op": "reassign_segment_speaker", "segment_id": key, "participant_id": value}
            for key, value in self._assignments.items()
        )
        return ops

    def _dirty(self):
        return bool(self._pending_count())

    def _pending_count(self):
        if self._page is None:
            return 0
        return (
            (self.title_field.text() != self._page.title)
            + len(self._note_changes) + len(self._speaker_changes) + len(self._assignments)
        )

    def _update_save_button(self):
        count = self._pending_count()
        self.save_button.setText(
            f"Save {count} change{'s' if count != 1 else ''}" if count else "Save changes"
        )
        self.save_button.setEnabled(bool(count) and self._future is None)

    def _save_changes(self):
        try:
            ops = self._operations()
        except ValueError as exc:
            self.status.setText(str(exc))
            self.title_field.setFocus()
            return
        if not ops:
            self._show_page(self._page, self._cursors, reset=True, saved=False)
            return
        self._start_job("Saving changes…", self._save, (self._page.revision, ops),
                        self._after_save)

    def _after_save(self, _):
        # The commit succeeded even if the subsequent read fails.
        self._page = None
        self._note_changes.clear()
        self._speaker_changes.clear()
        self._assignments.clear()
        self._request_page(self._cursors, reset=True, saved=True)

    def _start_job(self, message, action, args, on_result):
        self.status.setText(message)
        self.tabs.setEnabled(False)
        self.title_field.setEnabled(False)
        self.reload_button.setEnabled(False)
        self._on_result = on_result
        self._future = self._executor.submit(action, *args)
        self._update_save_button()
        self._timer.start()

    def _collect_result(self):
        if not self._future.done():
            return
        self._timer.stop()
        future, self._future = self._future, None
        self.tabs.setEnabled(self._page is not None)
        self.title_field.setEnabled(self._page is not None)
        self.reload_button.setEnabled(True)
        try:
            result = future.result()
        except ValueError as exc:
            self.status.setText(str(exc))
        except Exception:
            logger.exception("Meeting editor operation failed")
            self.status.setText("The meeting could not be updated. Try again.")
        else:
            self._on_result(result)
        self._update_save_button()

    def _confirm_discard(self):
        return not self._dirty() or QMessageBox.question(
            self, "Discard unsaved changes?", "Discard the changes you made to this meeting?",
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) == QMessageBox.StandardButton.Discard

    def _reload(self):
        if self._confirm_discard():
            self._request_page([None], reset=True)

    def reject(self):
        if self._future is None and self._confirm_discard():
            super().reject()

    def _dispose(self):
        self._timer.stop()
        self._executor.shutdown(wait=False, cancel_futures=True)
