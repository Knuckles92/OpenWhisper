"""Dialog for viewing a past transcription history entry."""

from __future__ import annotations

import logging
from typing import Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from services.storage import annotations as record_annotations
from services.cleanup.format_utils import format_audio_duration, format_file_size
from services.storage.history_refs import entry_ref
from services.storage.history_manager import (
    AI_VERSION,
    ORIGINAL_VERSION,
    HistoryEntry,
    ai_text,
    entry_version,
    history_manager,
    is_local_entry,
)
from services.storage.models import FAILED_RECORDING_KIND
from ui_qt.widgets import Button, DangerButton, PrimaryButton
from ui_qt.widgets.buttons import neutral_button
from ui_qt.widgets.history_playback import PlaybackControl
from ui_qt.widgets.history_sidebar import (
    _cleanup_tooltip,
    _entry_was_cleaned,
    _failed_recording_hint,
    _format_cleanup_info,
    _format_model_name,
    _kind_label,
    _location_chip,
)
from ui_qt.utils.font_scale import apply_scaled_font

logger = logging.getLogger(__name__)

_DIALOG_STYLE = """
    QFrame#historyEntrySection {
        background-color: rgba(@surface-rgb, 0.55);
        border: 1px solid rgba(@overlay-rgb, 0.06);
        border-radius: 10px;
    }
    QWidget#historyEntryVersionToggle {
        background-color: transparent;
    }
    QToolButton#historyEntryRef {
        color: @accent-soft;
        background-color: rgba(@accent-rgb, 0.14);
        border: 1px solid @accent-tint-border;
        border-radius: 6px;
        padding: 1px 7px;
        font-size: 11px;
        font-weight: 700;
    }
    QToolButton#historyEntryRef:hover {
        background-color: rgba(@accent-rgb, 0.24);
    }
    QLabel#historyEntryTitle {
        color: @text;
        background-color: transparent;
        font-size: 18px;
        font-weight: 700;
    }
    QLabel#historyEntryChip {
        color: @accent-soft;
        background-color: rgba(@accent-rgb, 0.12);
        border: 1px solid rgba(@accent-rgb, 0.25);
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 10px;
        font-weight: 600;
    }
    QLabel#historyEntryCleanupChip {
        color: @success-text;
        background-color: rgba(@success-rgb, 0.12);
        border: 1px solid rgba(@success-rgb, 0.28);
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 10px;
        font-weight: 600;
    }
    QLabel#historyEntryQuietChip {
        color: @text-secondary-strong;
        background-color: rgba(@overlay-rgb, 0.06);
        border: 1px solid rgba(@overlay-rgb, 0.10);
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 10px;
        font-weight: 600;
    }
    QLabel#historyEntryKindChip {
        color: @warning-text;
        background-color: rgba(@warning-rgb, 0.12);
        border: 1px solid rgba(@warning-rgb, 0.28);
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 10px;
        font-weight: 600;
    }
    QLabel#historyPlayTime {
        color: @text-tertiary;
        background-color: transparent;
        border: none;
        font-size: 11px;
    }
    QLabel#historyEntrySectionTitle {
        color: @text;
        background-color: transparent;
        border: none;
        font-size: 12px;
        font-weight: 700;
    }
    QLabel#historyEntryFactLabel {
        color: @text-secondary;
        background-color: transparent;
        border: none;
        font-size: 10px;
        font-weight: 600;
    }
    QLabel#historyEntryFactValue {
        color: @text-body;
        background-color: transparent;
        border: none;
        font-size: 11px;
    }
"""


class HistoryEntryDialog(QDialog):
    """Scrollable viewer for a single history transcription."""

    copied = pyqtSignal()
    retranscribe_requested = pyqtSignal(str)
    delete_requested = pyqtSignal(str)
    #: The entry now shows another version of its text; History refreshes.
    version_changed = pyqtSignal(str)
    #: The entry's agent notes/tags changed; History refreshes.
    annotation_changed = pyqtSignal(str)

    def __init__(self, entry: HistoryEntry, parent=None):
        """Initialize the history entry viewer.

        Args:
            entry: History entry to display.
            parent: Owning window.
        """
        super().__init__(parent)
        self.entry = entry
        self.entry_ref = entry_ref(entry)
        self._failed_recording = getattr(entry, "entry_kind", None) == FAILED_RECORDING_KIND
        self._read_versions(entry)
        self._showing_raw = self._version == ORIGINAL_VERSION
        self._annotation: dict = (
            record_annotations.get_annotation("transcription", entry.id)
            if is_local_entry(entry)
            else record_annotations.empty_annotation("transcription", entry.id)
        )
        self._audio_path: Optional[str] = None
        if entry.audio_file and not getattr(entry, "stored_on", None):
            path = history_manager.get_recording_path(entry.audio_file)
            if path:
                self._audio_path = path

        self.setWindowTitle("Transcription failed" if self._failed_recording else "Transcription")
        self.setModal(True)
        self.setMinimumSize(640, 600)
        self.resize(720, 700)
        self.setStyleSheet(_DIALOG_STYLE)

        self._setup_ui()
        self._setup_shortcuts()

    def _copy_ref(self) -> None:
        if not self.entry_ref:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.entry_ref)

    def _setup_ui(self) -> None:
        """Build header, metadata, transcript body, and action footer."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 18, 20, 16)
        outer.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)
        if self.entry_ref:
            self.ref_badge = QToolButton()
            self.ref_badge.setObjectName("historyEntryRef")
            self.ref_badge.setText(self.entry_ref)
            self.ref_badge.setCursor(Qt.CursorShape.PointingHandCursor)
            self.ref_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self.ref_badge.setToolTip(f"Click to copy reference {self.entry_ref} (usable in MCP/chat)")
            self.ref_badge.setAccessibleName(f"Copy reference {self.entry_ref}")
            self.ref_badge.clicked.connect(self._copy_ref)
            header.addWidget(self.ref_badge)
        else:
            self.ref_badge = None
        title = QLabel(self.entry.formatted_timestamp)
        title.setObjectName("historyEntryTitle")
        title.setAccessibleName("Transcription timestamp")
        header.addWidget(title)
        header.addStretch()

        model_chip = QLabel(_format_model_name(self.entry.model))
        model_chip.setObjectName("historyEntryChip")
        model_chip.setToolTip(self.entry.model)
        model_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(model_chip)

        kind_text = _kind_label(self.entry)
        if kind_text:
            kind_chip = QLabel(kind_text)
            kind_chip.setObjectName("historyEntryKindChip")
            kind_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
            header.addWidget(kind_chip)

        self.cleanup_chip = QLabel()
        self.cleanup_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self.cleanup_chip)
        self._refresh_cleanup_chip()

        location_text, location_tip = _location_chip(self.entry)
        if location_text:
            location_chip = QLabel(location_text)
            location_chip.setObjectName("historyEntryCleanupChip")
            location_chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
            location_chip.setToolTip(location_tip)
            header.addWidget(location_chip)

        outer.addLayout(header)

        metadata = self._build_metadata_section()
        if metadata is not None:
            outer.addWidget(metadata)

        body = QFrame()
        body.setObjectName("historyEntrySection")
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(14, 12, 14, 12)
        body_layout.setSpacing(8)

        body_header = QHBoxLayout()
        body_header.setContentsMargins(0, 0, 0, 0)
        body_header.setSpacing(8)
        section_title = QLabel("Transcript")
        section_title.setObjectName("historyEntrySectionTitle")
        body_header.addWidget(section_title)
        body_header.addStretch()

        self.version_toggle = QWidget()
        self.version_toggle.setObjectName("historyEntryVersionToggle")
        version_row = QHBoxLayout(self.version_toggle)
        version_row.setContentsMargins(0, 0, 0, 0)
        version_row.setSpacing(6)
        self._version_group = QButtonGroup(self)
        # raw_btn/fixed_btn keep their names from when these read Raw/Fixed.
        self.raw_btn = QPushButton("Original")
        self.raw_btn.setToolTip("What you said, before AI cleanup")
        self.fixed_btn = QPushButton("AI")
        self.fixed_btn.setToolTip("The text after AI cleanup")
        for btn in (self.raw_btn, self.fixed_btn):
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setObjectName("transcriptVersionBtn")
            btn.setMinimumHeight(28)
            self._version_group.addButton(btn)
            version_row.addWidget(btn)
        (self.raw_btn if self._showing_raw else self.fixed_btn).setChecked(True)
        self.fixed_btn.toggled.connect(self._on_version_toggled)
        self.raw_btn.toggled.connect(self._on_version_toggled)
        self.version_toggle.setVisible(self._raw_text is not None)

        self.use_version_button = neutral_button(Button("Use this version"))
        self.use_version_button.set_base_minimum_size(0, 28)
        self.use_version_button.setToolTip(
            "Show this version in History, search and exports"
        )
        self.use_version_button.clicked.connect(self._use_shown_version)
        body_header.addWidget(self.use_version_button)
        body_header.addWidget(self.version_toggle)
        body_layout.addLayout(body_header)

        self.transcript_text = QTextEdit()
        self.transcript_text.setObjectName("historyEntryTranscript")
        self.transcript_text.setReadOnly(True)
        apply_scaled_font(self.transcript_text, 13)
        self._display_transcript_text(
            _failed_recording_hint(bool(self._audio_path)) if self._failed_recording else self._shown_text()
        )
        self.transcript_text.setMinimumHeight(240)
        body_layout.addWidget(self.transcript_text, stretch=1)

        self.play_button = neutral_button(Button("Play"))
        self.playback = PlaybackControl(self.entry, self.play_button, self)
        playback_row = QHBoxLayout()
        playback_row.setContentsMargins(0, 2, 0, 0)
        playback_row.setSpacing(10)
        playback_row.addWidget(self.play_button)
        playback_row.addWidget(self.playback.progress, 1, Qt.AlignmentFlag.AlignVCenter)
        playback_row.addWidget(self.playback.time_label)
        playback_row.addStretch(0)
        self.play_button.setVisible(self._had_recording())
        body_layout.addLayout(playback_row)
        outer.addWidget(body, stretch=1)
        self._refresh_use_version()

        # Two rows so long labels never collide at the default dialog width.
        # Visual roles: Copy = primary, Retranscribe = warning, Delete = danger,
        # others = neutral secondary.
        primary_actions = QHBoxLayout()
        primary_actions.setSpacing(8)

        self.copy_button = PrimaryButton("Copy")
        copy_key = QKeySequence(QKeySequence.StandardKey.Copy).toString(
            QKeySequence.SequenceFormat.NativeText
        ) or "Ctrl+C"
        self.copy_button.setToolTip(f"Copy the currently shown transcript ({copy_key})")
        self.copy_button.set_base_minimum_size(96, 40)
        self.copy_button.clicked.connect(self._copy_shown_text)
        self.copy_button.setVisible(not self._failed_recording)
        primary_actions.addWidget(self.copy_button)

        self.copy_raw_button = Button("Copy Original")
        self.copy_raw_button.setToolTip("Copy what you said, before AI cleanup")
        self.copy_raw_button.set_base_minimum_size(96, 40)
        self.copy_raw_button.clicked.connect(self._copy_raw_text)
        self.copy_raw_button.setVisible(self._raw_text is not None)
        primary_actions.addWidget(self.copy_raw_button)

        self.open_reader_button = neutral_button(Button("Open in reader"))
        self.open_reader_button.setToolTip(
            "Open in the reading window with Find, zoom, PDF/HTML export, and Print"
        )
        self.open_reader_button.set_base_minimum_size(96, 40)
        self.open_reader_button.clicked.connect(self._open_in_reader)
        self.open_reader_button.setVisible(not self._failed_recording)
        primary_actions.addWidget(self.open_reader_button)

        self.retranscribe_button = Button(
            "Retry transcription" if self._failed_recording else "Transcribe Again"
        )
        self.retranscribe_button.setObjectName("warningButton")
        self.retranscribe_button.setToolTip(
            "Run transcription again using the current AI cleanup setting"
        )
        self.retranscribe_button.set_base_minimum_size(96, 40)
        self.retranscribe_button.clicked.connect(self._on_retranscribe)

        self.retranscribe_button.setVisible(self._audio_path is not None)
        primary_actions.addWidget(self.retranscribe_button)

        self.notes_button = neutral_button(Button("Agent Notes"))
        self.notes_button.set_base_minimum_size(96, 40)
        self.notes_button.clicked.connect(self._open_agent_notes)
        self.notes_button.setVisible(is_local_entry(self.entry))
        self._refresh_notes_button()
        primary_actions.addWidget(self.notes_button)

        primary_actions.addStretch()
        outer.addLayout(primary_actions)

        dismiss_actions = QHBoxLayout()
        dismiss_actions.setSpacing(8)
        dismiss_actions.addStretch()

        self.delete_button = DangerButton("Delete")
        self.delete_button.set_base_minimum_size(96, 40)
        self.delete_button.clicked.connect(self._on_delete)
        dismiss_actions.addWidget(self.delete_button)

        close_button = Button("Close")
        close_button.set_base_minimum_size(96, 40)
        close_button.clicked.connect(self.accept)
        dismiss_actions.addWidget(close_button)
        outer.addLayout(dismiss_actions)

    def _setup_shortcuts(self) -> None:
        """Bind Ctrl+C to copy the currently shown transcript."""
        shortcut = QShortcut(QKeySequence.StandardKey.Copy, self)
        shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        shortcut.activated.connect(self._copy_shown_text)

    def _build_metadata_section(self) -> Optional[QFrame]:
        """Build a fact grid for available timing/size metadata."""
        facts: list[tuple[str, str]] = []
        if self.entry.audio_duration is not None:
            facts.append(
                ("Audio duration", format_audio_duration(self.entry.audio_duration))
            )
        if self.entry.transcription_time is not None:
            facts.append(
                ("Transcription time", format_audio_duration(self.entry.transcription_time))
            )
        if self.entry.file_size is not None:
            facts.append(("File size", format_file_size(self.entry.file_size)))
        if self.entry.model:
            facts.append(("Model", self.entry.model))
        app_name = (getattr(self.entry, "app_name", None) or "").strip()
        if app_name:
            facts.append(("App", app_name))

        if not facts:
            return None

        frame = QFrame()
        frame.setObjectName("historyEntrySection")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(8)

        heading = QLabel("Details")
        heading.setObjectName("historyEntrySectionTitle")
        layout.addWidget(heading)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)

        self.fact_labels: dict[str, QLabel] = {}
        for row, (caption, value) in enumerate(facts):
            caption_label = QLabel(caption)
            caption_label.setObjectName("historyEntryFactLabel")
            value_label = QLabel(value)
            value_label.setObjectName("historyEntryFactValue")
            value_label.setWordWrap(True)
            value_label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            grid.addWidget(caption_label, row, 0)
            grid.addWidget(value_label, row, 1)
            self.fact_labels[caption] = value_label

        layout.addLayout(grid)
        return frame

    def _read_versions(self, entry: HistoryEntry) -> None:
        self._version = entry_version(entry)
        if self._version:
            self._fixed_text = ai_text(entry) or ""
            self._raw_text: Optional[str] = entry.raw_text
        else:
            self._fixed_text = entry.text or ""
            self._raw_text = None

    def _had_recording(self) -> bool:
        if getattr(self.entry, "stored_on", None):
            return bool(getattr(self.entry, "remote_audio", False))
        return bool(self.entry.audio_file)

    def _refresh_cleanup_chip(self) -> None:
        chip = self.cleanup_chip
        if _entry_was_cleaned(self.entry):
            chip.setObjectName("historyEntryCleanupChip")
            chip.setText(f"✦ {_format_cleanup_info(self.entry)}")
            chip.setToolTip(_cleanup_tooltip(self.entry))
            chip.show()
        elif self._version == ORIGINAL_VERSION:
            chip.setObjectName("historyEntryQuietChip")
            chip.setText("Original")
            chip.setToolTip("AI edit undone: this is what you said")
            chip.show()
        else:
            chip.hide()
        chip.style().unpolish(chip)
        chip.style().polish(chip)

    def _shown_version(self) -> str:
        return ORIGINAL_VERSION if self._showing_raw else AI_VERSION

    def _refresh_use_version(self) -> None:
        self.use_version_button.setVisible(
            bool(self._version)
            and is_local_entry(self.entry)
            and self._shown_version() != self._version
        )

    def _is_upload_entry(self) -> bool:
        return (
            getattr(self.entry, "source", None) == "upload"
            or getattr(self.entry, "entry_kind", None) == "upload"
        )

    def _display_transcript_text(self, text: str) -> None:
        if not self._failed_recording and self._is_upload_entry():
            from ui_qt.utils.font_scale import current_ui_font_scale
            from ui_qt.utils.markdown_render import PREVIEW_STYLE, render_markdown

            render_markdown(
                self.transcript_text.document(),
                text,
                PREVIEW_STYLE.scaled(current_ui_font_scale()),
            )
            return
        self.transcript_text.setPlainText(text)

    def _open_in_reader(self) -> None:
        if self._failed_recording:
            return
        from ui_qt.dialogs.transcript_viewer_dialog import TranscriptViewerDialog

        parent = self.parentWidget()
        viewer = TranscriptViewerDialog(parent)
        viewer.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        title = (
            getattr(self.entry, "title", None)
            or getattr(self.entry, "source_name", None)
            or self.entry.formatted_timestamp
        )
        viewer.set_source(str(title))
        viewer.set_transcript(self._fixed_text, raw=self._raw_text)
        if self._showing_raw and self._raw_text is not None:
            viewer.raw_btn.setChecked(True)
        viewer.show()
        viewer.raise_()
        viewer.activateWindow()
        self.accept()

    def _on_version_toggled(self, checked: bool) -> None:
        """Show the original or the AI version when the toggle changes."""
        if not checked:
            return
        show_raw = self.raw_btn.isChecked()
        self._showing_raw = show_raw
        if show_raw and self._raw_text is not None:
            self._display_transcript_text(self._raw_text)
        else:
            self._display_transcript_text(self._fixed_text)
        self._refresh_use_version()

    def _use_shown_version(self) -> None:
        """Make the version on screen the one History shows everywhere."""
        updated = history_manager.use_version(self.entry.id, self._shown_version())
        if updated is None:
            self.use_version_button.hide()
            return
        self.entry = updated
        self._read_versions(updated)
        self._refresh_cleanup_chip()
        self._refresh_use_version()
        self.version_changed.emit(updated.id)

    def _shown_text(self) -> str:
        """Return the currently displayed transcript version."""
        if self._showing_raw and self._raw_text is not None:
            return self._raw_text
        return self._fixed_text

    def _copy_shown_text(self) -> None:
        """Copy the currently shown transcript to the clipboard."""
        if self._failed_recording:
            return
        text = self._shown_text()
        try:
            QApplication.clipboard().setText(text)
            self.copied.emit()
            logger.info("Copied history entry transcript from dialog")
        except Exception as exc:
            logger.error("Failed to copy transcript from dialog: %s", exc, exc_info=True)

    def _copy_raw_text(self) -> None:
        """Copy the raw ASR transcript to the clipboard."""
        if not self._raw_text:
            return
        try:
            QApplication.clipboard().setText(self._raw_text)
            self.copied.emit()
            logger.info("Copied raw history entry transcript from dialog")
        except Exception as exc:
            logger.error("Failed to copy raw transcript from dialog: %s", exc, exc_info=True)

    def done(self, result: int) -> None:
        self.playback.stop()
        super().done(result)

    def hideEvent(self, event) -> None:
        if not event.spontaneous():
            self.playback.stop()
        super().hideEvent(event)

    def _refresh_notes_button(self) -> None:
        if not self._annotation.get("exists"):
            self.notes_button.setText("Agent Notes")
            self.notes_button.setToolTip(
                "View or attach agent notes, tags, and external references for this transcription"
            )
            return
        tags = self._annotation.get("tags") or ()
        suffix = f" ({len(tags)})" if tags else ""
        self.notes_button.setText(f"✦ Agent Notes{suffix}")
        tip_parts = []
        if self._annotation.get("summary"):
            tip_parts.append(str(self._annotation["summary"]))
        if tags:
            tip_parts.append("Tags: " + ", ".join(f"#{t}" for t in tags[:6]))
        self.notes_button.setToolTip("\n".join(tip_parts) or "View or edit attached agent notes")

    def _open_agent_notes(self) -> None:
        from ui_qt.dialogs.record_notes_dialog import RecordNotesDialog

        title = (
            getattr(self.entry, "title", None)
            or getattr(self.entry, "source_name", None)
            or self.entry.formatted_timestamp
        )
        dialog = RecordNotesDialog(
            "transcription",
            self.entry.id,
            record_title=title,
            annotation=self._annotation,
            parent=self,
        )
        dialog.exec()
        if dialog.changed:
            self._annotation = dialog.annotation
            self._refresh_notes_button()
            self.annotation_changed.emit(self.entry.id)

    def _on_retranscribe(self) -> None:
        """Request re-transcription using the current cleanup setting."""
        if not self._audio_path:
            return
        self.retranscribe_requested.emit(self._audio_path)
        self.accept()

    def _on_delete(self) -> None:
        """Confirm deletion, then request delete and close."""
        from PyQt6.QtWidgets import QCheckBox
        from services.settings import SettingsKey, settings_manager

        self.delete_audio_file = False
        stored_on = getattr(self.entry, "stored_on", None)
        should_confirm = True
        try:
            should_confirm = SettingsKey.CONFIRM_HISTORY_ENTRY_DELETE.read(
                settings_manager.load_all_settings()
            )
        except Exception:
            should_confirm = True

        if should_confirm is not False:
            if stored_on:
                reply = QMessageBox.question(
                    self,
                    "Delete Entry",
                    f"Delete this transcription from {stored_on}?\n\n"
                    "Its recording there is deleted too. This cannot be undone.",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
            elif self._failed_recording or not self._audio_path:
                reply = QMessageBox.question(
                    self,
                    "Delete Entry",
                    (
                        "Delete this entry from History? The audio will lose retry protection "
                        "and may be removed by storage limits."
                    ) if self._failed_recording else (
                        "Delete this transcription from history?\n\nThis cannot be undone."
                    ),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
            else:
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle("Delete Entry")
                box.setText("Delete this transcription from history?")
                box.setInformativeText("This cannot be undone.")
                box.setStandardButtons(
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
                )
                box.setDefaultButton(QMessageBox.StandardButton.No)
                delete_audio_box = QCheckBox("Permanently delete saved audio file too", box)
                box.setCheckBox(delete_audio_box)
                if box.exec() != QMessageBox.StandardButton.Yes:
                    return
                self.delete_audio_file = delete_audio_box.isChecked()

        self.delete_requested.emit(self.entry.id)
        self.accept()
