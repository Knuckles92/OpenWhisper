"""Quick Record: what to record with on the left, and a stage for the words on the right.

The stage opens on plain dictation and the cleanup profiles. Start records
with the selected output. Words show there as they are heard, and the
finished text stays there until it is closed. The column keeps Start, Stop,
the engine and the settings in one place throughout.
"""
from __future__ import annotations

import itertools
import logging
import threading

from PyQt6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QIcon, QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from config import config
from services.cleanup.cleanup_profiles import (
    STANDARD_CLEANUP,
    CleanupProfile,
    choose_start_profile,
    is_standard_cleanup,
    load_cleanup_profiles,
    start_profile_id,
)
from services.cleanup.format_utils import (
    format_audio_duration,
    format_file_size,
    format_short_duration,
)
from services.cleanup.restyle import RestyleError, restyle
from services.input.hotkey_manager import format_hotkey_display
from services.runtime.transcription import EMPTY_ASR_MESSAGE
from services.settings import RecordingTriggerMode, SettingsKey, settings_manager
from ui_qt.overlay_state import OverlayState
from ui_qt.utils.font_scale import scaled_font
from ui_qt.utils.icons import tinted_pixmap
from ui_qt.utils.palette import token_color
from ui_qt.widgets.buttons import DangerButton, SuccessButton, WarningButton
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.profile_tile import PLAIN, Look, TileGrowth
from ui_qt.widgets.quick_record_engine import RemoteDetails, divider, icon_label
from ui_qt.widgets.quick_record_stage import (
    FitScroll,
    IdlePane,
    LivePane,
    ResultPane,
    StagePane,
    eliding_label,
    link_button,
    text_label,
)
from ui_qt.widgets.recording_inputs import LanguagePicker, MicrophonePicker
from ui_qt.widgets.stats_display import remote_timing_text
from ui_qt.widgets.studio import COLUMN_WIDTH, Stage, StudioSplit, scaled
from ui_qt.widgets.switch_option import SwitchOption
from ui_qt.widgets.transcription_tab_base import TranscriptionTabBase
from ui_qt.widgets.upload_file_tab import DropZoneWidget, FileInfoCard, FileUploadMixin
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

STAGE_HEIGHT = 540
START_HEIGHT = 52

#: Activity after the microphone is off, and what the stage calls it.
_WORKING = {
    OverlayState.PROCESSING: "Transcribing…",
    OverlayState.TRANSCRIBING: "Transcribing…",
    OverlayState.CLEANING: "Cleaning up…",
    OverlayState.REWRITING: "Rewriting…",
    OverlayState.CANCELING: "Canceling…",
}


class _RestyleRelay(QObject):
    """Brings rewritten words back to the UI thread: (token, text, error)."""

    done = pyqtSignal(int, str, str)


_relay_instance: _RestyleRelay | None = None
_tokens = itertools.count(1)


def _relay() -> _RestyleRelay:
    # Made on first use, on the UI thread: a module-level QObject would live
    # on whichever thread imported this module.
    global _relay_instance
    if _relay_instance is None:
        _relay_instance = _RestyleRelay()
    return _relay_instance


class _StartButton(SuccessButton):
    """Keep short shortcuts beside the label. All shortcuts are also on hover."""

    shortcut_label = ""

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.shortcut_label or self.property("inactive"):
            return
        painter = QPainter(self)
        x = (self.width() + self.fontMetrics().horizontalAdvance(self.text())) / 2 + scaled(10)
        painter.setFont(scaled_font(9))
        width = painter.fontMetrics().horizontalAdvance(self.shortcut_label) + scaled(14)
        if x + width > self.width() - scaled(6):
            return
        h = painter.fontMetrics().height() + scaled(4)
        box = QRectF(x, (self.height() - h) / 2, width, h)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(token_color("on-accent", 110), 1))
        painter.setBrush(token_color("bg", 40))
        painter.drawRoundedRect(box, 5, 5)
        painter.setPen(token_color("on-accent"))
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, self.shortcut_label)


class QuickRecordTab(FileUploadMixin, TranscriptionTabBase):
    record_toggled = pyqtSignal(bool)
    #: Record with this cleanup profile (its id), whatever Start uses.
    profile_record_requested = pyqtSignal(str)
    record_canceled = pyqtSignal()
    copy_requested = pyqtSignal(str)
    history_entry_requested = pyqtSignal(object)
    profiles_requested = pyqtSignal()
    #: Open this profile (its id) in Settings; "" makes a new one.
    profile_edit_requested = pyqtSignal(str)
    meeting_settings_requested = pyqtSignal()
    upload_requested = pyqtSignal(str, float)
    upload_files_requested = pyqtSignal(object)
    upload_cancel_requested = pyqtSignal()
    upload_copy_requested = pyqtSignal(str)

    CONTENT_OBJECT_NAME = "quickRecordContent"
    INITIAL_STATUS = "Ready to record"
    TRANSCRIPT_MIN_HEIGHT = 0
    TRANSCRIPT_PLACEHOLDER = ""
    OPTION_CLASS = SwitchOption
    CLEANUP_CONTROL = False

    @property
    def TRANSCRIPT_MARKDOWN(self) -> bool:
        return self._last_job_was_upload

    def __init__(self, parent=None):
        self.is_recording = False
        self._meeting_active = False
        self._last_job_was_upload = False
        self._items = []
        #: What the stage calls the work after a recording, or "" when idle.
        self._phase = ""
        self._engine_open = False
        self._cleanup_profiles: list[CleanupProfile] = []
        self._default_profile_id = ""
        self._standard_record_key = ""
        #: The profile of the recording now running, and of the words shown.
        self._active_cleanup_profile: CleanupProfile | None = None
        self._result_profile: CleanupProfile | None = None
        self._stats: tuple | None = None
        self._restyle_token = 0
        self._copying_row = None
        self._recent_stale = True
        self._settled = ""
        self.stage_state = ""
        super().__init__(parent)

        self._copy_feedback_timer = QTimer(self)
        self._copy_feedback_timer.setSingleShot(True)
        self._copy_feedback_timer.setInterval(1500)
        self._copy_feedback_timer.timeout.connect(self._reset_copy_feedback)
        self._reset_copy_feedback()
        _relay().done.connect(self._on_restyled)
        self.refresh_cleanup_profiles()
        self._sync_stage()

    # ---- layout ----

    def _setup_ui(self):
        self._build_scroll_area()
        self._build_engine_widgets()
        self._build_transcript_pane()
        # Before the result pane, which places the reading-window button.
        self.file_info_card = FileInfoCard()
        self._init_upload_state()

        content = QWidget()
        content.setObjectName(self.CONTENT_OBJECT_NAME)
        self.scroll_area.setWidget(content)
        page = QVBoxLayout(content)
        page.setContentsMargins(24, 6, 24, 16)

        self.stage = Stage("quickStage", STAGE_HEIGHT)
        self.split = StudioSplit(self._build_column(), self.stage, object_name="quickStudio")
        page.addWidget(self.split, 1)

        self.idle_pane = self.stage.add(IdlePane())
        self.live_pane = self.stage.add(LivePane())
        self.result_pane = self.stage.add(ResultPane(
            self.transcript_pane, self.version_toggle, self.expand_btn, self.file_info_card))
        self.engine_pane = self.stage.add(self._build_engine_pane())
        self.copy_button = self.result_pane.copy_button
        self._growth = TileGrowth(self.stage)
        self._growth.finished.connect(self._show_stage_pane)
        self._apply_sizes()

    def _build_column(self) -> QWidget:
        column = QWidget()
        column.setObjectName("quickPlain")
        body = QVBoxLayout(column)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)
        body.addWidget(self._build_start())
        body.addWidget(self._build_engine_summary())

        options = self.options_card = QFrame()
        options.setObjectName("quickCard")
        rows = QVBoxLayout(options)
        rows.setContentsMargins(16, 11, 16, 11)
        rows.setSpacing(7)
        self.inputs = QWidget()
        self.inputs.setObjectName("quickPlain")
        inputs = QVBoxLayout(self.inputs)
        inputs.setContentsMargins(0, 0, 0, 0)
        inputs.setSpacing(rows.spacing())
        rows.addWidget(self.inputs)
        self.microphone_combo = MicrophonePicker()
        self.language_combo = LanguagePicker()
        for combo, icon in ((self.microphone_combo, "microphone-blue.svg"),
                            (self.language_combo, "world-blue.svg")):
            row = QHBoxLayout()
            row.setSpacing(8)
            row.addWidget(icon_label(icon, 16))
            label = text_label(combo.accessibleName(), "quickValue")
            label.setBuddy(combo)
            row.addWidget(label)
            row.addWidget(combo, 1)
            combo.failed.connect(self.set_status)
            inputs.addLayout(row)
        rows.addWidget(divider())
        for check in (self.live_preview_check, self.echo_cancel_check):
            rows.addWidget(check)
        body.addWidget(options)

        self.meeting_row = QFrame()
        self.meeting_row.setObjectName("quickCard")
        meeting = QVBoxLayout(self.meeting_row)
        meeting.setContentsMargins(14, 10, 14, 10)
        meeting.setSpacing(6)
        self.meeting_hint = WrappedLabel()
        self.meeting_hint.setObjectName("quickNote")
        meeting.addWidget(self.meeting_hint)
        self.meeting_link = link_button("Meeting mic settings…")
        self.meeting_link.clicked.connect(self.meeting_settings_requested)
        meeting.addWidget(self.meeting_link)
        self.meeting_row.hide()
        body.addWidget(self.meeting_row)

        self.drop_zone = DropZoneWidget(compact=True)
        self.drop_zone.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        body.addWidget(self.drop_zone)
        body.addStretch(1)
        return column

    def _build_start(self) -> QWidget:
        """One slot: Start, or Stop and Cancel; under it, the key that does the same."""
        slot = QWidget()
        slot.setObjectName("quickPlain")
        body = QVBoxLayout(slot)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(12)

        self.record_button = _StartButton("Start Recording")
        body.addWidget(self.record_button)
        self.stop_row = QWidget()
        self.stop_row.setObjectName("quickPlain")
        row = QHBoxLayout(self.stop_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.stop_button = DangerButton("Stop")
        self.cancel_button = WarningButton("Cancel")
        self.cancel_button.setProperty("quiet", True)
        row.addWidget(self.stop_button, 1)
        row.addWidget(self.cancel_button)
        self.stop_row.hide()
        body.addWidget(self.stop_row)

        hint = QHBoxLayout()
        hint.setContentsMargins(0, 0, 0, 0)
        hint.setSpacing(6)
        hint.addStretch(1)
        self.mode_icon = icon_label("waveform-blue.svg", 16, "accent-soft")
        self.start_hint = eliding_label("quickCardTitle")
        self.cleanup_hint = text_label("", "quickMode")
        hint.addWidget(self.mode_icon)
        hint.addWidget(self.start_hint)
        hint.addWidget(self.cleanup_hint)
        self.key_hint = QLabel()
        self.key_hint.setObjectName("quickKey")
        self.key_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.key_hint_after = QLabel("to stop")
        self.key_hint_after.setObjectName("quickNote")
        for label in (self.key_hint, self.key_hint_after):
            hint.addWidget(label)
        hint.addStretch(1)
        body.addLayout(hint)

        return slot

    def _build_engine_summary(self) -> QWidget:
        """The model and its live status. Change opens the full controls on the stage."""
        card = QFrame()
        card.setObjectName("quickCard")
        body = QVBoxLayout(card)
        body.setContentsMargins(18, 15, 18, 15)
        body.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(icon_label("waveform-blue.svg", 18, "accent-soft"))
        top.addWidget(text_label("Transcription model", "quickMode"), 1)
        self.engine_button = link_button("Change")
        self.engine_button.setAccessibleName("Change the speech engine")
        self.engine_button.clicked.connect(self._toggle_engine)
        top.addWidget(self.engine_button)
        body.addLayout(top)
        self.engine_name = eliding_label("quickModelName")
        body.addWidget(self.engine_name)
        self.remote_details = RemoteDetails()
        body.addWidget(self.remote_details)
        self.engine_status_row = QWidget()
        self.engine_status_row.setObjectName("quickPlain")
        status = QHBoxLayout(self.engine_status_row)
        status.setContentsMargins(0, 0, 0, 0)
        status.addWidget(self.status_dot)
        status.addWidget(self.link_glyph)
        status.addWidget(self.resolved_label, 1)
        body.addWidget(self.engine_status_row)
        body.addWidget(self._build_serving_row())
        return card

    def _build_engine_pane(self) -> StagePane:
        pane = StagePane()
        body = QVBoxLayout(pane)
        body.setContentsMargins(24, 20, 24, 20)
        body.setSpacing(14)
        head = QHBoxLayout()
        head.addWidget(text_label("Speech engine", "quickHeading"))
        head.addStretch(1)
        self.engine_done_button = QPushButton("Done")
        self.engine_done_button.setProperty("tone", "neutral")
        self.engine_done_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.engine_done_button.clicked.connect(self._toggle_engine)
        head.addWidget(self.engine_done_button)
        body.addLayout(head)

        foot = QHBoxLayout()
        foot.addWidget(self.runtime_badge)
        foot.addStretch(1)
        foot.addWidget(self.remote_manage_button)
        self._engine_layout.addLayout(foot)
        host = QWidget()
        host.setObjectName("quickPlain")
        holder = QVBoxLayout(host)
        holder.setContentsMargins(0, 0, 0, 0)
        holder.addWidget(self.engine_card)
        body.addWidget(FitScroll(host))
        body.addStretch(1)
        return pane

    def _apply_sizes(self) -> None:
        self.split.set_column_width(scaled(COLUMN_WIDTH))
        self.remote_details.apply_sizes()
        self.drop_zone.setMinimumHeight(scaled(80))
        for button in (self.record_button, self.stop_button):
            button.set_base_minimum_size(0, scaled(START_HEIGHT))
        self.cancel_button.set_base_minimum_size(scaled(88), scaled(START_HEIGHT))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and hasattr(self, "_growth"):
            # A new type size restyles every widget; the column follows it.
            self._apply_sizes()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._load_recent()

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.WindowActivate:
            # "9:42 AM" turns into "Yesterday" while the window sits open.
            self.refresh_recent()
        return super().event(event)

    def _connect_signals(self):
        super()._connect_signals()
        self._connect_upload_signals()
        self.record_button.clicked.connect(self._on_record_clicked)
        self.stop_button.clicked.connect(self._on_stop_clicked)
        self.cancel_button.clicked.connect(self._on_cancel_clicked)
        self.idle_pane.profile_clicked.connect(self._on_profile_clicked)
        self.idle_pane.files_dropped.connect(self._on_profile_files)
        self.idle_pane.manage_requested.connect(self.profiles_requested)
        self.idle_pane.edit_requested.connect(self.profile_edit_requested)
        self.idle_pane.default_chosen.connect(self.set_default_profile)
        self.idle_pane.recent_opened.connect(self.history_entry_requested)
        self.idle_pane.recent_copied.connect(self._copy_recent)
        self.result_pane.closed.connect(self._close_result)
        self.result_pane.copy_clicked.connect(self._request_copy)
        self.result_pane.restyle_clicked.connect(self._open_restyle_menu)
        for combo in (self.local_engine.model_combo, self.api_server.model_combo):
            combo.currentTextChanged.connect(self._show_engine_name)

    # ---- the stage ----

    @property
    def _has_result(self) -> bool:
        return bool(self._fixed_text.strip())

    def _wanted_state(self) -> str:
        if self.is_recording:
            return "live"
        if self._phase:
            return "working"
        if self._engine_open:
            return "engine"
        if self._has_result and not self._last_job_was_upload:
            return "result"
        return "files" if self._items else "idle"

    def _sync_stage(self) -> None:
        """Show what the tab is doing now. Every change of state ends here."""
        state, was = self._wanted_state(), self.stage_state
        if state == was == "live":
            return
        self.stage_state = state
        if state == "live":
            self._begin_live()
        elif state == "working":
            if was == "live":
                self.live_pane.finish(self._phase)
            elif was != "working":
                self.live_pane.work("Dictation", self._phase)
            else:
                self.live_pane.finish(self._phase)
        elif state in ("result", "files"):
            self._show_result()
        self._sync_start()
        self.engine_button.setText("Close" if state == "engine" else "Change")

        if state == "live" and was == "idle" and self._grow_tile():
            return
        self._growth.stop()
        self._show_stage_pane()
        if state == "idle":
            self._load_recent()

    def _show_stage_pane(self) -> None:
        self.stage.show_only({
            "live": self.live_pane,
            "working": self.live_pane,
            "engine": self.engine_pane,
            "result": self.result_pane,
            "files": self.result_pane,
        }.get(self.stage_state, self.idle_pane))

    def _grow_tile(self) -> bool:
        """Grow the recording's tile into the stage; False when there is none to see."""
        profile = self._active_cleanup_profile
        rect = self.idle_pane.tile_rect(profile.id) if profile else None
        if rect is None or not self.isVisible():
            return False
        self._growth.start(rect, self.live_pane.tint)
        return True

    def _look(self, profile: CleanupProfile | None) -> Look:
        """The colour and icon the stage takes for a profile, or for none."""
        if profile is None:
            return Look(PLAIN, "")
        return self.idle_pane.look_for(profile)

    def _begin_live(self) -> None:
        self._engine_open = False
        profile = self._active_cleanup_profile
        tint, icon = self._look(profile)
        previews = self.live_preview_check.isChecked() and not self._meeting_active
        self._settled = ""
        self.live_pane.begin(
            profile.name if profile else "Recording", tint, icon,
            "Listening. Your words show here as you speak." if previews
            else "Listening. Your words show here when you stop.",
        )

    def _show_result(self) -> None:
        pane = self.result_pane
        files = self.stage_state == "files"
        profile = self._upload_profile() if files else self._result_profile
        tint, icon = self._look(profile)
        if files:
            pane.show_head("Audio file" if len(self._items) == 1 else "Audio files",
                           tint, icon or "file-music-blue.svg")
        else:
            pane.show_head(profile.name if profile else "Dictation", tint, icon or "text-plus-green.svg")
        versions = self._raw_text is not None
        pane.show_parts(files=files, words=self._has_result or not files, actions=versions or not files)
        pane.close_button.setEnabled(not self.is_transcribing)
        pane.meta.setText(self._meta_text(files))
        pane.meta.setToolTip(self._meta_detail() if not files else "")
        pane.meta.setVisible(bool(pane.meta.text()))
        self._sync_copy_actions()

    def _meta_text(self, files: bool) -> str:
        if files:
            return f"Formatted as {self._upload_profile().name}" if self._upload_profile() else ""
        if self._restyle_token:
            return self._restyle_note
        if not self._copyable():
            return ""
        count = len(self.shown_transcript().split())
        parts = [f"{count:,} word{'' if count == 1 else 's'}"]
        if self._raw_text is not None:
            parts.append("cleaned up")
        if self._stats is not None:
            took, audio, _size, _cleanup, remote = self._stats
            if audio:
                parts.append(f"{format_audio_duration(audio)} recorded")
            if took:
                parts.append(f"transcribed in {format_short_duration(took)}")
            where = remote_timing_text(remote)
            if where:
                parts.append(where)
        return " · ".join(parts)

    def _meta_detail(self) -> str:
        if self._stats is None:
            return ""
        _took, _audio, size, cleanup, _remote = self._stats
        lines = [self._meta_text(False)]
        if cleanup:
            lines.append(f"AI cleanup took {format_short_duration(cleanup)}")
        if size:
            lines.append(f"Recording size {format_file_size(size)}")
        return "\n".join(lines)

    def _close_result(self) -> None:
        """Back to the tiles, or to files still waiting behind a dictation."""
        if self.stage_state == "files":
            self.clear_file()
        else:
            self.clear_transcription()

    def _toggle_engine(self) -> None:
        self._engine_open = not self._engine_open
        self._sync_stage()

    # ---- the engine in the column ----

    def _refresh_engine_status(self) -> None:
        super()._refresh_engine_status()
        self._show_engine_name()
        link = self._remote_link
        connected = (self._remote_shown and not self._showing_remote_discovery()
                     and link is not None and link.state == "connected")
        if connected:
            self.link_glyph.hide()
            self.remote_details.show_link(link)
            self.remote_details.setToolTip(self._link_tooltip())
        else:
            self.remote_details.hide()
        # Keep errors, retry countdowns and activity messages visible.
        self.engine_status_row.setVisible(not connected or self.resolved_label.text() != self._link_text())

    def set_remote_models(self, choices) -> None:
        super().set_remote_models(choices)
        self.language_combo.refresh()

    def _show_remote_models(self) -> None:
        super()._show_remote_models()
        self._show_engine_name()

    def _show_engine_name(self) -> None:
        backend = config.MODEL_VALUE_MAP.get(self.current_model)
        if backend == "remote":
            models = self._current_remote_models()
            name = models.current.label if models.current is not None else ""
            if not name and self._connected_host():
                name = self._remote_link.engine_label
            name = name or models.host
            name = name or "Remote computer"
        elif backend == "api":
            name = self.api_server.model_combo.currentText() or "Cloud API"
        else:
            name = self.local_engine.model_combo.currentText() or self.current_model
        self.engine_name.setText(name)

    # ---- profiles ----

    def selected_cleanup_profile_id(self) -> str:
        """The saved profile Start asks for; "" leaves it to the cleanup setting.

        Standard cleanup is "" too: started that way, an app's own profile
        can still take the words.
        """
        return "" if self._default_profile_id == STANDARD_CLEANUP.id else self._default_profile_id

    def set_default_profile(self, profile_id: str) -> None:
        """Have Start and the record shortcut use a profile; "" is plain dictation."""
        if profile_id == self._default_profile_id:
            return
        was_on = self.cleanup_check.isChecked()
        try:
            settings_manager.mutate_settings(lambda settings: choose_start_profile(settings, profile_id))
        except Exception:
            logger.exception("Could not save Quick Record selection")
            self.idle_pane.show_notice("Couldn’t save the recording format. Try again.")
        self.refresh_cleanup_profiles()
        if self.cleanup_check.isChecked() != was_on:
            self.cleanup_toggled.emit()

    def refresh_cleanup_profiles(self) -> None:
        super().load_cleanup_setting()
        settings = settings_manager.load_all_settings()
        self._cleanup_profiles = load_cleanup_profiles(settings)
        self._default_profile_id = start_profile_id(settings)
        keys_on = SettingsKey.HOTKEYS_ENABLED.read(settings)
        shortcuts = {
            profile.id: format_hotkey_display(profile.hotkey)
            for profile in self._cleanup_profiles if keys_on and profile.hotkey
        }
        self.idle_pane.set_profiles(
            self._cleanup_profiles, self._default_profile_id, shortcuts,
            standard_on=SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(settings))
        self._refresh_start_hint(settings)

    def _profile(self, profile_id: str) -> CleanupProfile | None:
        return next(
            (p for p in (STANDARD_CLEANUP, *self._cleanup_profiles) if p.id == profile_id), None)

    def set_recording_profile(self, profile) -> None:
        """The profile of the recording that is starting, or None."""
        self._active_cleanup_profile = profile

    def _refresh_start_hint(self, settings) -> None:
        """The line under Start: what it makes, and the key that does the same."""
        keys_on = SettingsKey.HOTKEYS_ENABLED.read(settings)
        key = self._standard_record_key if keys_on else ""
        hold = SettingsKey.RECORDING_TRIGGER_MODE.read(settings) == RecordingTriggerMode.PUSH_HOLD
        profile = self._profile(self._default_profile_id)
        if self.is_recording:
            active = self._active_cleanup_profile
            if keys_on and active is not None and active.hotkey:
                key = format_hotkey_display(active.hotkey)
            words = ("let go of" if hold else "or press") if key else ""
        else:
            words = profile.name if profile else "Plain dictation"
            if not keys_on:
                words += " · shortcuts are off"
        if profile:
            look = self._look(profile)
            self.mode_icon.set_icon(look.icon, look.tint.ink)
        else:
            self.mode_icon.set_icon("waveform-blue.svg", "accent-soft")
        self.mode_icon.setVisible(not self.is_recording)
        self.start_hint.setText(words)
        self.cleanup_hint.setText("·  AI cleanup on" if profile else "·  AI cleanup off")
        self.cleanup_hint.setVisible(not self.is_recording)
        self.key_hint.setText(key)
        self.key_hint.setVisible(bool(key) and self.is_recording)
        self.key_hint_after.setVisible(bool(key) and self.is_recording)
        self.record_button.shortcut_label = f"Hold {key}" if hold and key else key
        self.record_button.update()
        self.record_button.set_hotkey(key)
        self.stop_button.set_hotkey(key)

    def load_cleanup_setting(self):
        self.refresh_cleanup_profiles()

    def update_hotkeys(self, record_key: str, cancel_key: str, enable_disable_key: str = ""):
        self._standard_record_key = record_key
        self.cancel_button.set_hotkey(cancel_key)
        self.refresh_cleanup_profiles()

    # ---- recording ----

    def _can_start(self) -> bool:
        return not (self.is_transcribing or self.is_recording or self._phase)

    def _on_record_clicked(self):
        """Request a start; the stage waits for a successful stream."""
        if self._can_start():
            self.idle_pane.show_notice("")
            self.record_button.set_active(False)
            self.record_toggled.emit(True)

    def _on_profile_clicked(self, profile_id: str) -> None:
        if self._can_start():
            self.idle_pane.show_notice("")
            self.profile_record_requested.emit(profile_id)

    def _on_stop_clicked(self):
        """Request a stop; button state waits for recording_state_changed."""
        self.record_toggled.emit(False)

    def _on_cancel_clicked(self):
        """Request a cancel; chrome is reset by the cancel path."""
        self.record_canceled.emit()

    def _update_recording_state(self):
        self._recording_active = self.is_recording
        if self.stage_state == "live" and not self.is_recording:
            # The words come next, or word that there are none: until then the
            # recording keeps the stage, rather than the tiles for a moment.
            self._phase = _WORKING[OverlayState.TRANSCRIBING]
        self.set_status("Recording in progress..." if self.is_recording else "Ready to record")
        self._sync_stage()
        self.refresh_cleanup_profiles()
        self._refresh_ready()
        self._update_engine_lock()

    def set_activity_state(self, state: OverlayState) -> None:
        super().set_activity_state(state)
        self._phase = _WORKING.get(state, "")
        self._sync_stage()

    def _sync_start(self) -> None:
        """Start, or Stop and Cancel, or what Start is waiting for."""
        self.stop_row.setVisible(self.is_recording)
        self.record_button.setVisible(not self.is_recording)
        self.record_button.setText(self._phase or "Start Recording")
        self.record_button.set_active(self._can_start())
        self.engine_button.setEnabled(self._can_start())
        # The recorder cannot be rebuilt while the previous job is finishing.
        # Live preview and echo cancellation keep their own capture locks.
        self.inputs.setEnabled(self._can_start() and not self._meeting_active and not self._recording_active)

    def hear(self, level: float) -> None:
        """Take the microphone's level (0-1 of full scale) while it records."""
        if self.is_recording:
            self.live_pane.strip.hear(level)

    def set_partial_transcription(self, text: str, is_final: bool):
        if is_final:
            # Incremental preview emits the full accumulated preview each cycle,
            # so it replaces the words so far.
            self._settled = text
        self.live_pane.words.set_words(self._settled, "" if is_final else text)

    def clear_partial_transcription(self):
        self._settled = ""
        self.live_pane.words.set_words("", "")

    def show_recording_error(self, message: str) -> None:
        """Say above the tiles why the last recording has no words."""
        reason = (message or "").removeprefix("Error: ").strip()
        self.idle_pane.show_notice("" if "canceled" in reason.lower() else reason)

    # ---- the result ----

    def _show_version_toggle(self, visible: bool) -> None:
        # Beside Copy here, so the words keep their own margins.
        self.version_toggle.setVisible(visible)

    def _on_version_toggled(self, checked: bool):
        super()._on_version_toggled(checked)
        if checked:
            self._sync_copy_actions()

    def set_transcript(self, text: str, raw=None):
        self._last_job_was_upload = False
        self._batch_result = None
        self._result_profile, self._active_cleanup_profile = self._active_cleanup_profile, None
        self._show_words(text, raw)

    def _show_words(self, text: str, raw) -> None:
        self._restyle_token = 0
        super().set_transcript(text, raw=raw)
        words = self._fixed_text.strip()
        self.expand_btn.setVisible(len(words) >= 280 or "\n" in words)
        self.idle_pane.show_notice("")
        self._sync_viewer()
        # The words end the work, whichever of the two signals comes first.
        self._phase = ""
        self._sync_stage()

    def set_upload_transcript(self, text: str, raw=None):
        self._last_job_was_upload = True
        self._batch_result = None
        super().set_transcript(text, raw=raw)
        self._finish_upload_transcript(text)
        self._sync_stage()

    def clear_transcription(self):
        self._batch_result = None
        self._result_profile = self._active_cleanup_profile = None
        self._stats = None
        self._restyle_token = 0
        self._phase = ""
        super().clear_transcription()
        self.expand_btn.hide()
        self._sync_viewer()
        self._sync_stage()

    def set_transcription_stats(
        self, transcription_time: float, audio_duration: float, file_size: int,
        cleanup_time: float | None = None, remote=None,
    ):
        self._stats = (transcription_time, audio_duration, file_size, cleanup_time, remote)
        self._sync_stage()

    def clear_transcription_stats(self):
        self._stats = None

    def set_upload_transcription_stats(
        self, transcription_time: float, audio_duration: float, file_size: int,
        cleanup_time: float | None = None, remote=None,
    ):
        self.file_info_card.set_result(
            transcription_time, audio_duration, cleanup_time, remote=remote
        )

    def _copyable(self) -> bool:
        words = self.shown_transcript().strip()
        return bool(words) and words != EMPTY_ASR_MESSAGE

    def _sync_copy_actions(self) -> None:
        self._copy_feedback_timer.stop()
        ready = self._copyable() and not self._restyle_token
        self.copy_button.setEnabled(ready)
        self._reset_copy_feedback()
        self.result_pane.restyle_button.setEnabled(ready)

    def _request_copy(self):
        text = self.shown_transcript()
        if text.strip():
            self._copying_row = None
            self.copy_requested.emit(text)

    def _copy_recent(self, row) -> None:
        self._copying_row = row
        self.copy_requested.emit(row.entry.text)

    def show_copy_result(self, succeeded: bool):
        row, self._copying_row = self._copying_row, None
        if row is not None:
            row.show_copied(succeeded)
            return
        self._set_copy_icon("check-green.svg" if succeeded else "copy-gray.svg")
        self.copy_button.setToolTip(
            "Copied to clipboard" if succeeded else "Copy failed. Try again."
        )
        self.copy_button.setText("Copied" if succeeded else "Retry copy")
        self._copy_feedback_timer.start()

    def _set_copy_icon(self, icon: str) -> None:
        # In the colour of the button's own words, which sit on the accent.
        color = token_color("on-accent" if self.copy_button.isEnabled() else "slate-text-disabled")
        self.copy_button.setIcon(
            QIcon(tinted_pixmap(icon, color, 16, self.copy_button.devicePixelRatioF())))

    def _reset_copy_feedback(self):
        self._set_copy_icon("copy-gray.svg")
        self.copy_button.setIconSize(QSize(16, 16))
        self.copy_button.setToolTip("Copy transcript")
        self.copy_button.setText("Copy")

    # -- another style

    def _restyle_menu(self):
        menu = context_menu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        if self._result_profile:
            shown = self._result_profile.id
        else:
            # Words changed without a profile were changed by standard cleanup.
            shown = STANDARD_CLEANUP.id if self._raw_text is not None else ""
        for profile in (STANDARD_CLEANUP, *self._cleanup_profiles):
            if profile.id == shown:
                continue
            menu.addAction(profile.name.replace("&", "&&")).triggered.connect(
                lambda _checked=False, chosen=profile: self.restyle_as(chosen))
        return menu

    def _open_restyle_menu(self) -> None:
        button = self.result_pane.restyle_button
        menu = self._restyle_menu()
        corner = button.mapToGlobal(button.rect().topRight())
        size = menu.sizeHint()
        menu.popup(corner - menu.rect().topLeft().__class__(size.width(), size.height() + 4))

    def restyle_as(self, profile: CleanupProfile) -> None:
        """Write the shown dictation again as ``profile``, from the words as heard."""
        words = self._raw_text if self._raw_text is not None else self._fixed_text
        self._restyle_token = token = next(_tokens)
        self._restyling_as = profile
        self._restyle_note = (
            "Cleaning up…" if is_standard_cleanup(profile) else f"Rewriting as {profile.name}…")
        self._sync_stage()
        done = _relay().done

        def work() -> None:
            try:
                text, error = restyle(words, profile), ""
            except RestyleError as exc:
                text, error = "", str(exc)
            except Exception:
                logger.warning("Could not rewrite a dictation", exc_info=True)
                text, error = "", "Couldn't rewrite it. Try again."
            done.emit(token, text, error)

        threading.Thread(target=work, name="quick-restyle", daemon=True).start()

    def _on_restyled(self, token: int, text: str, error: str) -> None:
        if token != self._restyle_token:
            # Closed, or other words came in: nobody is waiting for these.
            return
        self._restyle_token = 0
        if error or not text.strip():
            self._sync_stage()
            self.result_pane.meta.setText(error or "The AI returned nothing. Your words are unchanged.")
            self.result_pane.meta.show()
            return
        heard = self._raw_text if self._raw_text is not None else self._fixed_text
        self._result_profile = self._restyling_as
        self._show_words(text, heard)

    # ---- audio files ----

    def _on_profile_files(self, profile_id: str, paths: list, skipped: int) -> None:
        if self.is_transcribing:
            return
        self.upload_profile_id = profile_id
        self._on_files_selected(paths, skipped)

    def _upload_profile(self) -> CleanupProfile | None:
        return self._profile(self.upload_profile_id)

    def _set_upload_queue_visible(self, visible: bool) -> None:
        self._sync_stage()

    def _render(self) -> None:
        super()._render()
        self._sync_stage()

    def _emit_upload_cancel(self) -> None:
        self.upload_cancel_requested.emit()

    def _emit_upload_copy(self, text: str) -> None:
        self.upload_copy_requested.emit(text)

    # ---- meetings, locks and status ----

    def set_status(self, status_text: str):
        if self.file_info_card.is_progress_shown:
            self.file_info_card.progress.set_detail(status_text)
        super().set_status(status_text)

    def set_meeting_active(self, active: bool) -> None:
        self._meeting_active = active
        self.live_preview_check.setVisible(not active)
        self.echo_cancel_check.setVisible(not active)
        self.options_card.setVisible(not active)
        self.file_info_card.setEnabled(not active)
        self._update_engine_lock()

    def refresh_meeting_hint(self) -> None:
        visible = self._meeting_active and not self.is_recording
        self.meeting_row.setVisible(visible)
        if visible:
            mode = SettingsKey.MEETING_QUICK_RECORD.read(settings_manager.load_all_settings())
            self.meeting_hint.setText(
                "Shared · Your mic stays in the meeting recording." if mode == "shared" else
                "Private · Mic excluded from the meeting recording. Mute your call separately."
            )

    def _update_engine_lock(self):
        busy = self.is_transcribing or self.is_recording or self._recording_active
        locked = busy or self._meeting_active
        self.set_backend_enabled(not locked)
        self.set_live_preview_locked(locked)
        self.set_echo_cancel_locked(locked)
        self.refresh_meeting_hint()
        self.drop_zone.setEnabled(not locked)
        self._fade(self.drop_zone, locked)
        self.idle_pane.set_drops_enabled(not locked)
        self.result_pane.close_button.setEnabled(not self.is_transcribing)
        self._sync_start()

    @staticmethod
    def _fade(widget: QWidget, faded: bool) -> None:
        if not faded:
            widget.setGraphicsEffect(None)
        elif widget.graphicsEffect() is None:
            effect = QGraphicsOpacityEffect(widget)
            effect.setOpacity(0.45)
            widget.setGraphicsEffect(effect)

    # ---- recent recordings ----

    def refresh_recent(self) -> None:
        """History changed: read the newest recordings again, now or when next shown."""
        self._recent_stale = True
        self._load_recent()

    def _load_recent(self) -> None:
        if self._recent_stale and self.isVisible() and self.stage_state == "idle":
            self._recent_stale = False
            self.idle_pane.load_recent()
