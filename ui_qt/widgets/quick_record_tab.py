import logging
from math import ceil
from typing import Optional

from PyQt6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QTextEdit, QVBoxLayout, QWidget,
)
from PyQt6.QtCore import QEvent, Qt, QSize, QTimer, pyqtSignal

from ui_qt.dialogs.settings_destinations import COMMANDS
from ui_qt.utils.agent_lookup import lookup_relay
from ui_qt.utils.icons import tabler_icon
from ui_qt.widgets.buttons import SuccessButton, DangerButton, WarningButton
from ui_qt.widgets.transcription_tab_base import TranscriptionTabBase
from ui_qt.widgets.upload_file_tab import (
    DropZoneWidget,
    FileInfoCard,
    FileUploadMixin,
)
from ui_qt.widgets.wrapped_label import WrappedLabel
from ui_qt.widgets.engine_field import engine_combo
from services.cleanup import text_rewrite
from services.cleanup.cleanup_profiles import load_cleanup_profiles
from services.input.hotkey_manager import format_hotkey_display
from services.settings import (
    SettingsKey,
    settings_manager,
)

logger = logging.getLogger(__name__)


class _QuickRecordTranscript(QTextEdit):
    """Prefer the height of the wrapped text, with scrolling for long results."""

    PREVIEW_LINES = 12

    def __init__(self):
        super().__init__()
        self.document().documentLayout().documentSizeChanged.connect(self.updateGeometry)
        self.textChanged.connect(self.updateGeometry)

    def minimumSizeHint(self) -> QSize:
        size = super().minimumSizeHint()
        size.setHeight(self._height_for_lines(2 if self.document().isEmpty() else 1))
        return size

    def sizeHint(self) -> QSize:
        size = super().sizeHint()
        padding = self.height() - self.contentsRect().height()
        natural_height = ceil(self.document().size().height()) + padding
        size.setHeight(max(
            self.minimumSizeHint().height(),
            min(natural_height, self._height_for_lines(self.PREVIEW_LINES)),
        ))
        return size

    def _height_for_lines(self, lines: int) -> int:
        padding = self.height() - self.contentsRect().height()
        text_height = lines * self.fontMetrics().lineSpacing()
        margins = 2 * self.document().documentMargin()
        return ceil(text_height + margins) + padding


class QuickRecordTab(FileUploadMixin, TranscriptionTabBase):
    record_toggled = pyqtSignal(bool)
    record_canceled = pyqtSignal()
    copy_requested = pyqtSignal(str)
    profiles_requested = pyqtSignal()
    settings_requested = pyqtSignal(str)
    upload_requested = pyqtSignal(str, float)
    upload_files_requested = pyqtSignal(object)
    upload_cancel_requested = pyqtSignal()
    upload_copy_requested = pyqtSignal(str)

    CONTENT_OBJECT_NAME = "quickRecordContent"
    INITIAL_STATUS = "Ready to record"
    TRANSCRIPT_EDITOR = _QuickRecordTranscript
    TRANSCRIPT_MIN_HEIGHT = 0
    TRANSCRIPT_PLACEHOLDER = (
        "Transcription will appear here...\n"
        "Start recording or drop an audio file to begin."
    )

    @property
    def TRANSCRIPT_MARKDOWN(self) -> bool:
        return getattr(self, "_last_job_was_upload", False)

    def __init__(self, parent=None):
        self._last_job_was_upload = False
        super().__init__(parent)
        self.transcription_card.layout.setContentsMargins(16, 8, 16, 8)

        # State (safe to set after the base constructor: _setup_ui never
        # reads it, and no signals can fire during init)
        self.is_recording = False

        self._partial_buffer = []

        self._init_upload_state()

        self._copy_icon = tabler_icon("copy-gray.svg")
        self._copied_icon = tabler_icon("check-green.svg")
        self.copy_button = QPushButton()
        self.collapsed_copy_button = QPushButton("Copy")
        for button in (self.copy_button, self.collapsed_copy_button):
            button.setObjectName("transcriptCopyButton")
            button.setIconSize(QSize(16, 16))
            button.setFixedHeight(26)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setAccessibleName("Copy transcript")
            button.clicked.connect(self._request_copy)
        self.copy_button.setFixedWidth(26)

        self._corner_actions = QWidget()
        corner_layout = QHBoxLayout(self._corner_actions)
        corner_layout.setContentsMargins(0, 0, 0, 0)
        corner_layout.setSpacing(4)
        corner_layout.addWidget(self.expand_btn)
        corner_layout.addWidget(self.copy_button)
        self._corner_actions.adjustSize()
        self.transcript_pane.set_corner_widget(self._corner_actions)

        self.transcription_card.header_layout.insertWidget(
            2, self.collapsed_copy_button
        )
        self._copy_feedback_timer = QTimer(self)
        self._copy_feedback_timer.setSingleShot(True)
        self._copy_feedback_timer.setInterval(1500)
        self._copy_feedback_timer.timeout.connect(self._reset_copy_feedback)
        self.transcript_text.textChanged.connect(self._sync_copy_actions)
        self.transcription_card.toggled.connect(self._sync_copy_actions)
        self._sync_copy_actions()

    def set_transcription_collapsed(self, collapsed: bool):
        super().set_transcription_collapsed(collapsed)
        if hasattr(self, "copy_button"):
            self._sync_copy_actions()

    def _sync_copy_actions(self):
        self._copy_feedback_timer.stop()
        self._reset_copy_feedback()
        has_text = bool(self.shown_transcript().strip())
        self.copy_button.setEnabled(has_text)
        self.collapsed_copy_button.setVisible(
            has_text and self.is_transcription_collapsed()
        )
        if self.is_transcription_collapsed():
            self.transcription_card.setMaximumHeight(
                self.transcription_card.sizeHint().height()
            )

    def _request_copy(self):
        text = self.shown_transcript()
        if text.strip():
            self.copy_requested.emit(text)

    def show_copy_result(self, succeeded: bool):
        for button in (self.copy_button, self.collapsed_copy_button):
            button.setIcon(self._copied_icon if succeeded else self._copy_icon)
            button.setToolTip(
                "Copied to clipboard" if succeeded else "Copy failed. Try again."
            )
        self.collapsed_copy_button.setText("Copied" if succeeded else "Retry copy")
        self._copy_feedback_timer.start()

    def _reset_copy_feedback(self):
        for button in (self.copy_button, self.collapsed_copy_button):
            button.setIcon(self._copy_icon)
            button.setToolTip("Copy transcript")
        self.collapsed_copy_button.setText("Copy")

    def _build_content_before_status(self, layout: QVBoxLayout):
        self.profile_card = QFrame()
        self.profile_card.setObjectName("engineCard")
        body = QVBoxLayout(self.profile_card)
        body.setContentsMargins(14, 10, 14, 10)
        body.setSpacing(6)
        row = QHBoxLayout()
        label = QLabel("Cleanup profile")
        label.setObjectName("engineResolvedLabel")
        self.profile_combo = engine_combo([])
        self.profile_combo.setAccessibleName("Quick Record cleanup profile")
        label.setBuddy(self.profile_combo)
        row.addWidget(label)
        row.addWidget(self.profile_combo, 1)
        self.manage_profiles_button = QPushButton("Manage…")
        self.manage_profiles_button.setToolTip("Create cleanup profiles and assign recording shortcuts")
        self.manage_profiles_button.clicked.connect(self.profiles_requested)
        row.addWidget(self.manage_profiles_button)
        body.addLayout(row)
        self.profile_hint = WrappedLabel()
        self.profile_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.profile_hint.setObjectName("infoLabel")
        body.addWidget(self.profile_hint)
        layout.addWidget(self.profile_card)
        # Outside the profile card: Command Mode needs an AI model, not the
        # cleanup switch the card follows. Built here, so the hint refresh
        # below finds it, and placed centred under the record buttons.
        self.command_row = QWidget()
        command = QVBoxLayout(self.command_row)
        command.setContentsMargins(0, 0, 0, 0)
        command.setSpacing(0)
        self.command_hint = WrappedLabel()
        self.command_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.command_hint.setObjectName("infoLabel")
        self.command_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        command.addWidget(self.command_hint)
        self.command_link = QPushButton()
        self.command_link.setObjectName("commandModeHintLink")
        self.command_link.setCursor(Qt.CursorShape.PointingHandCursor)
        self.command_link.clicked.connect(lambda: self.settings_requested.emit(COMMANDS))
        command.addWidget(self.command_link, alignment=Qt.AlignmentFlag.AlignHCenter)
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        lookup_relay().looked_up.connect(self._on_agent_looked_up)
        self.refresh_cleanup_profiles()

    def selected_cleanup_profile_id(self) -> str:
        return self.profile_combo.currentData() or ""

    def refresh_cleanup_profiles(self) -> None:
        settings = settings_manager.load_all_settings()
        selected = SettingsKey.QUICK_RECORD_PROFILE.read(settings)
        recording = getattr(self, "is_recording", False)
        active_profile = getattr(self, "_active_cleanup_profile", None)
        if recording:
            selected = active_profile.id if active_profile else ""
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        self.profile_combo.addItem("Standard dictation", "")
        self._cleanup_profiles = load_cleanup_profiles(settings)
        if recording and active_profile:
            self._cleanup_profiles = [p for p in self._cleanup_profiles if p.id != active_profile.id]
            self._cleanup_profiles.append(active_profile)
        for profile in self._cleanup_profiles:
            self.profile_combo.addItem(profile.name, profile.id)
        self.profile_combo.setCurrentIndex(max(0, self.profile_combo.findData(selected)))
        self.profile_combo.blockSignals(False)
        self._refresh_profile_hint()

    def set_recording_profile(self, profile) -> None:
        self._active_cleanup_profile = profile

    def _on_profile_changed(self) -> None:
        settings_manager.save_setting(SettingsKey.QUICK_RECORD_PROFILE, self.selected_cleanup_profile_id())
        self._refresh_profile_hint()

    def _refresh_profile_hint(self) -> None:
        selected = self.selected_cleanup_profile_id()
        settings = settings_manager.load_all_settings()
        hotkeys_enabled = SettingsKey.HOTKEYS_ENABLED.read(settings)
        profile = next((p for p in self._cleanup_profiles if p.id == selected), None)
        if profile:
            shortcut = format_hotkey_display(profile.hotkey) if hotkeys_enabled else ""
            self.profile_hint.setText(
                "Always uses AI cleanup · " + (f"Record with {shortcut}" if shortcut else "Click Start Recording")
            )
            self.profile_combo.setToolTip(profile.instructions)
        else:
            if not hotkeys_enabled:
                self.profile_hint.setText("Uses your usual cleanup settings. Global hotkeys are off — click Start Recording.")
            elif hasattr(self, "_standard_record_key") and not self._standard_record_key:
                self.profile_hint.setText("Uses your usual cleanup settings. Click Start Recording to dictate.")
            else:
                self.profile_hint.setText("Uses your usual cleanup settings and standard recording shortcut.")
            self.profile_combo.setToolTip("Standard dictation")
        if getattr(self, "is_recording", False):
            self.profile_hint.setText(f"Recording with {profile.name if profile else 'Standard dictation'}")
        self._refresh_command_hint()
        self.load_cleanup_setting()
        if hasattr(self, "record_button"):
            if not hotkeys_enabled:
                shortcut = ""
            else:
                shortcut = format_hotkey_display(profile.hotkey) if profile else getattr(self, "_standard_record_key", "")
            self.record_button.set_hotkey(shortcut)
            self.stop_button.set_hotkey(shortcut)

    def _refresh_command_hint(self) -> None:
        settings = settings_manager.load_all_settings()
        hotkeys_enabled = SettingsKey.HOTKEYS_ENABLED.read(settings)
        hotkeys = SettingsKey.HOTKEYS.read(settings) or {}
        command_key = format_hotkey_display(hotkeys.get("command_mode", "")) if hotkeys_enabled else ""
        # Until an agent's lookup lands, assume the provider still works.
        ready = text_rewrite.provider_readiness(settings) is not False
        self.command_hint.setText(
            f"Command Mode · {command_key} · Select text, then say how to change it."
        )
        self.command_hint.setVisible(hotkeys_enabled and bool(command_key) and ready)
        self.command_link.setText(
            "Set a Command Mode shortcut  →" if ready else "Set up Command Mode  →"
        )
        self.command_link.setToolTip(
            "Rewrite selected text by voice" if ready
            else "Command Mode needs an AI cleanup model, even while cleanup is off"
        )
        self.command_link.setVisible(hotkeys_enabled and not (command_key and ready))

    def _on_agent_looked_up(self, _agent_id: str) -> None:
        self._refresh_command_hint()

    def event(self, event):
        # The AI model is set up in Settings, a separate window; coming back
        # to this one is when the hint can have gone stale.
        if event.type() == QEvent.Type.WindowActivate:
            self._refresh_command_hint()
        return super().event(event)

    def load_cleanup_setting(self):
        super().load_cleanup_setting()
        selected = hasattr(self, "profile_combo") and bool(self.selected_cleanup_profile_id())
        if selected:
            self.cleanup_check.blockSignals(True)
            self.cleanup_check.setChecked(True)
            self.cleanup_check.blockSignals(False)
        self.cleanup_check.setEnabled(not selected)
        self.profile_card.setVisible(self.cleanup_check.isChecked())

    def _build_content_after_status(self, layout: QVBoxLayout):
        self.record_button = SuccessButton("Start Recording")
        self.cancel_button = WarningButton("Cancel")
        self.cancel_button.set_base_minimum_size(110, 48)
        self.cancel_button.set_active(False)
        self.stop_button = DangerButton("Stop")
        self.stop_button.set_base_minimum_size(110, 48)
        self.stop_button.set_active(False)

        buttons_widget = QWidget()
        buttons_layout = QVBoxLayout(buttons_widget)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        top_row.addWidget(self.record_button, stretch=1)

        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(10)
        bottom_row.addWidget(self.stop_button, stretch=1)
        bottom_row.addWidget(self.cancel_button, stretch=1)

        buttons_layout.addLayout(top_row)
        buttons_layout.addLayout(bottom_row)

        self.drop_zone = DropZoneWidget(compact=True)

        self.record_deck = QWidget()
        self.record_deck.setObjectName("quickRecordDeck")
        deck_layout = QHBoxLayout(self.record_deck)
        deck_layout.setContentsMargins(0, 0, 0, 0)
        deck_layout.setSpacing(12)
        deck_layout.addWidget(buttons_widget, stretch=3)
        deck_layout.addWidget(self.drop_zone, stretch=2)

        layout.addWidget(self.record_deck)
        layout.addWidget(self.command_row)

        self.file_info_card = FileInfoCard()
        self.file_info_card.hide()
        layout.addWidget(self.file_info_card)

    def _connect_signals(self):
        super()._connect_signals()
        self._connect_upload_signals()
        self.cleanup_check.toggled.connect(self.profile_card.setVisible)
        self.record_button.clicked.connect(self._on_record_clicked)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.cancel_button.clicked.connect(self._on_cancel_clicked)

    def _set_upload_queue_visible(self, visible: bool) -> None:
        self.record_deck.setVisible(not visible)
        self.command_row.setVisible(not visible)
        self.drop_zone.setVisible(not visible)
        self.file_info_card.setVisible(visible)

    def _emit_upload_cancel(self) -> None:
        self.upload_cancel_requested.emit()

    def _emit_upload_copy(self, text: str) -> None:
        self.upload_copy_requested.emit(text)

    def _reposition_corner_actions(self) -> None:
        if hasattr(self, "_corner_actions"):
            self._corner_actions.adjustSize()
            self.transcript_pane._place_corner_widget()

    def set_status(self, status_text: str):
        if self.file_info_card.is_progress_shown:
            self.file_info_card.progress.set_detail(status_text)
        super().set_status(status_text)

    def set_transcript(self, text: str, raw=None):
        self._last_job_was_upload = False
        self._batch_result = None
        super().set_transcript(text, raw=raw)
        self.expand_btn.hide()
        self._reposition_corner_actions()
        self._sync_viewer()

    def set_upload_transcript(self, text: str, raw=None):
        self._last_job_was_upload = True
        self._batch_result = None
        super().set_transcript(text, raw=raw)
        self._finish_upload_transcript(text)
        self._reposition_corner_actions()

    def clear_transcription(self):
        self._batch_result = None
        super().clear_transcription()
        if hasattr(self, "expand_btn"):
            self.expand_btn.hide()
            self._reposition_corner_actions()
            self._sync_viewer()

    def set_upload_transcription_stats(
        self,
        transcription_time: float,
        audio_duration: float,
        file_size: int,
        cleanup_time: Optional[float] = None,
        remote=None,
    ):
        self.stats_widget.clear()
        self.file_info_card.set_result(
            transcription_time, audio_duration, cleanup_time, remote=remote
        )

    def _update_engine_lock(self):
        busy = self.is_transcribing or self.is_recording or self._recording_active
        self.set_backend_enabled(not busy)
        self.local_engine.set_busy(busy)
        self.set_live_preview_locked(busy)
        self.set_echo_cancel_locked(busy)
        self.profile_combo.setEnabled(not busy)
        if not self.is_recording:
            self.record_button.set_active(not self.is_transcribing)
        self.drop_zone.setEnabled(not self.is_recording and not self.is_transcribing)

    def _on_record_clicked(self):
        """Request a start; Recording chrome waits for a successful stream."""
        if self.is_transcribing:
            return
        self.record_button.set_active(False)
        self.record_toggled.emit(True)

    def _on_stop_clicked(self):
        """Request a stop; button state waits for recording_state_changed."""
        self.record_toggled.emit(False)

    def _on_cancel_clicked(self):
        """Request a cancel; chrome is reset by the cancel path."""
        self.record_canceled.emit()

    def _update_recording_state(self):
        self._recording_active = self.is_recording
        self.refresh_cleanup_profiles()
        if self.is_recording:
            self.record_button.set_active(False)
            self.record_button.setText("Recording...")
            self.stop_button.set_active(True)
            self.cancel_button.set_active(True)
            self.set_status("Recording in progress...")
        else:
            self.record_button.set_active(not self.is_transcribing)
            self.record_button.setText("Start Recording")
            self.stop_button.set_active(False)
            self.cancel_button.set_active(False)
            self.set_status("Ready to record")
        self._refresh_ready()
        self._update_engine_lock()

    def set_partial_transcription(self, text: str, is_final: bool):
        if is_final:
            # Incremental preview emits the full accumulated preview each cycle,
            # so we REPLACE (not append) the buffer contents.
            self._partial_buffer = [text] if text else []

        combined = " ".join(self._partial_buffer)
        if not is_final:
            if combined:
                combined += " "
            combined += text + " ..."

        self.set_transcript(combined)

        cursor = self.transcript_text.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self.transcript_text.setTextCursor(cursor)

    def clear_partial_transcription(self):
        self._partial_buffer.clear()

    def update_hotkeys(self, record_key: str, cancel_key: str, enable_disable_key: str = ""):
        self._standard_record_key = record_key
        self._refresh_profile_hint()
        self.cancel_button.set_hotkey(cancel_key)
