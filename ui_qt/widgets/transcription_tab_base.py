"""Shared model-selection and transcript tab scaffolding."""
import logging
import time
from typing import Optional

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QCheckBox, QFrame, QTextEdit,
    QButtonGroup, QPushButton, QScrollArea, QLabel,
)
from PyQt6.QtCore import Qt, pyqtSignal, QTimer

from config import config
from services.settings import (
    LEGACY_STREAMING_KEYS,
    SettingsKey,
    settings_manager,
)
from ui_qt.overlay_state import OverlayState
from ui_qt.utils.engine_selection import engine_selection_relay
from ui_qt.utils.collapse_animation import (
    UNLIMITED_HEIGHT,
    create_max_height_animation,
    run_max_height_animation,
)
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.markdown_render import PREVIEW_STYLE, render_markdown
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.cards import HeaderCard
from ui_qt.widgets.downloads_label import DownloadsLabel
from ui_qt.widgets.engine_field import (
    DEVICE_LABELS,
    EngineStatus,
    StatusDot,
    engine_combo,
    engine_field,
)
from ui_qt.widgets.stats_display import TranscriptionStatsWidget
from ui_qt.widgets.local_engine_controls import LocalEngineControls
from ui_qt.widgets.reflow import Reflow
from ui_qt.widgets.remote_discovery_card import RemoteDiscoveryCard
from ui_qt.widgets.remote_link import RemoteLinkGlyph
from ui_qt.widgets.remote_engine_controls import RemoteEngineControls
from ui_qt.widgets.remote_model_notice import RemoteModelNotice
from ui_qt.widgets.segmented_bar import SegmentedBar
from ui_qt.widgets.speech_server_controls import SpeechServerControls
from ui_qt.widgets.wrapped_label import WrappedLabel
from ui_qt.widgets.speech_backend_picker import (
    backend_display_name,
    ensure_backend_item,
    populate_backend_combo,
)
from ui_qt.utils.font_scale import apply_scaled_font

logger = logging.getLogger(__name__)

#: Engine-wide busy lines the Remote engine's link replaces with its own.
_LINK_SAYS_IT_BETTER = ("Loading speech engine...", "Reloading speech engine...")

#: Narrowest the status line gets beside the options (dot, a short status and
#: the runtime badge), in pixels at 100% font scale.
_STATUS_LEAD_WIDTH = 190

_LIVE_PREVIEW_TIP = (
    "Show draft text near your cursor as you speak.\n"
    "The final transcript may change after you stop.\n"
    "Uses extra processing; requires a supported backend."
)

_ECHO_CANCEL_TIP = (
    "Cancel system audio.\n"
    "Captures system audio alongside your microphone and uses WebRTC\n"
    "echo cancellation to strip out speakers (shows, videos, music)\n"
    "before transcription. Skips automatically on headphones."
)


def _host_status_note(status: str) -> str:
    """What the host's engine status adds to the link tooltip's first line.

    A loaded engine reports ``"model | device (compute)"``, which that line
    already says; only a note after it, such as a GPU fallback, is news.
    """
    summary, _, note = status.partition(" — ")
    return note.strip() if " | " in summary else status


_REMOTE_MODEL_HELP = (
    "The model the paired computer transcribes with. Choosing another switches that computer to it, "
    "as if it were chosen there. Only models already downloaded there are listed."
)


class TranscriptPane(QFrame):
    """The transcript's painted surface, with room for one floating corner action.

    The corner widget is parented to the pane and laid over the text's top-right
    padding rather than given a row of its own, so it costs the preview no
    height. The Fixed / Raw switch row ends in a stretch, so the two never meet
    when both are shown.
    """

    #: Clears the text edit's vertical scrollbar as well as its padding.
    CORNER_INSET_X = 14
    CORNER_INSET_Y = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self._corner_widget: Optional[QWidget] = None

    def set_corner_widget(self, widget: QWidget) -> None:
        self._corner_widget = widget
        widget.setParent(self)
        widget.raise_()
        self._place_corner_widget()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_corner_widget()

    def _place_corner_widget(self) -> None:
        widget = self._corner_widget
        if widget is None:
            return
        size = widget.size()
        widget.move(self.width() - size.width() - self.CORNER_INSET_X, self.CORNER_INSET_Y)
        widget.raise_()


class TranscriptionTabBase(QWidget):
    """Base widget for tabs that select a model and display a transcript."""

    model_changed = pyqtSignal(str)  # Model display name
    engine_settings_changed = pyqtSignal()  # Local engine chip changed
    remote_model_selected = pyqtSignal(str, str)  # Paired computer's (family, model)
    remote_runtime_selected = pyqtSignal(str, str, dict)
    remote_retry_requested = pyqtSignal()  # The link was clicked while offline
    help_requested = pyqtSignal(str)
    engine_downloads_requested = pyqtSignal()
    transcription_collapsed = pyqtSignal(bool, int)  # collapsed, freed-height delta
    live_preview_changed = pyqtSignal()  # Live preview checkbox persisted a change
    echo_cancel_changed = pyqtSignal()  # Echo cancel checkbox persisted a change
    cleanup_toggled = pyqtSignal()  # AI cleanup checkbox persisted a change

    CONTENT_OBJECT_NAME = "transcriptionTabContent"
    INITIAL_STATUS = ""
    TRANSCRIPT_PLACEHOLDER = "Transcription will appear here..."

    #: Show the Live preview checkbox in the engine footer. The preview only
    #: runs while dictating, so tabs without a microphone flow turn it off.
    LIVE_PREVIEW_CONTROL = True
    #: Quick Record has a Standard cleanup tile in place of the switch.
    CLEANUP_CONTROL = True
    #: Show the Echo cancel checkbox in the engine footer. Only applies
    #: to live microphone recordings, so file-upload tabs turn it off.
    ECHO_CANCEL_CONTROL = True
    #: Dictation here uses "Languages I dictate in" once they're set, so the
    #: engine's Language field steps aside; files keep the engine's language.
    DICTATION_LANGUAGES = True

    #: Render the transcript as Markdown. Off for dictation, whose cleanup
    #: returns prose; on where the transcript carries structure of its own.
    TRANSCRIPT_MARKDOWN = False
    TRANSCRIPT_MIN_HEIGHT = 130
    #: How the footer's on/off options look; a QCheckBox either way.
    OPTION_CLASS = QCheckBox

    BACKEND_CHIP_MAX_WIDTH = 150

    _BACKEND_SECTION = "backend"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_model = config.MODEL_CHOICES[0]
        self._last_local_backend = (
            config.DEFAULT_BACKEND
            if config.DEFAULT_BACKEND not in ("api", "remote")
            else "local_whisper"
        )
        self._fixed_text = ""
        self._raw_text: Optional[str] = None
        self._showing_raw = False
        self._device_info = ""
        self._engine_status = EngineStatus.UNKNOWN
        self._engine_busy = False
        self._model_downloads: set[str] = set()
        self._activity_state = OverlayState.NONE
        self._status_message = self.INITIAL_STATUS
        # False for the API backend, which has no engine for the dot to report on.
        self._engine_dot_visible = True
        self._backend_enabled = True
        # The paired computer's models (a RemoteModels); None until the
        # controller first reports them.
        self._remote_models = None
        self._remote_selectable = False
        # The Remote backend's connection (a RemoteLink), shown instead of the
        # status dot while Remote is selected; None until the controller says.
        self._remote_link = None
        self._remote_shown = False
        self._remote_discovery_status = ""
        self._remote_discovery_busy = False
        # Host side: whether a paired computer's request was being served,
        # and how many have been, so each finished one flies home.
        self._serving_busy = False
        self._served = 0
        self._serving_shown = False
        # The saved Live preview choice. The checkbox shows it only while the
        # selected engine can preview, and a recording locks it.
        self._live_preview_wanted = False
        self._live_preview_locked = False
        self._echo_cancel_locked = False
        self._setup_ui()
        self._connect_signals()
        self.load_cleanup_setting()
        self.load_live_preview_setting()
        self.load_echo_cancel_setting()

    def _setup_ui(self):
        """One column: the engine, the tab's own controls, then the transcript."""
        content_layout = self._build_page()
        self._build_engine_widgets()
        self._engine_layout.addWidget(self._build_engine_footer())
        self._engine_layout.addWidget(self._build_serving_row())
        content_layout.addWidget(self.engine_card)

        self._build_content_before_status(content_layout)

        self._build_transcript_pane()
        self.transcription_card = HeaderCard("Transcription", collapsible=True)
        self.transcription_card.add_content_widget(self.transcript_pane)
        self.transcription_card.toggled.connect(self._on_transcription_toggled)
        self.transcription_card.animation_finished.connect(
            self._on_transcription_animation_finished
        )

        # The transcription card is the elastic element: it expands to fill
        # spare height and shrinks first when the window gets smaller.
        content_layout.addWidget(self.transcription_card, stretch=1)

        self.stats_widget = TranscriptionStatsWidget()
        content_layout.addWidget(self.stats_widget)

        # Managed bottom stretch: 0 while expanded (card fills), 1 while
        # collapsed (pushes the compact content to the top).
        content_layout.addStretch()
        self._bottom_stretch_index = content_layout.count() - 1

        # Always start collapsed to keep the main window compact on launch.
        self.set_transcription_collapsed(True)

    def _build_scroll_area(self) -> None:
        """The page's scroll area, filling the tab; the window measures what it holds."""
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("transcriptionTabScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll_area.setStyleSheet(
            "QScrollArea#transcriptionTabScrollArea { border: none; "
            "background: transparent; }"
        )
        main_layout.addWidget(self.scroll_area)

    def _build_page(self) -> QVBoxLayout:
        """A centred column in the scroll area; returns its layout."""
        self._build_scroll_area()

        scroll_host = QWidget()
        scroll_host.setObjectName("transcriptionTabScrollHost")
        scroll_host_layout = QVBoxLayout(scroll_host)
        scroll_host_layout.setContentsMargins(0, 0, 0, 0)
        scroll_host_layout.setSpacing(0)

        content_container = QWidget()
        content_container.setObjectName(self.CONTENT_OBJECT_NAME)
        content_layout = QVBoxLayout(content_container)
        content_layout.setContentsMargins(24, 14, 24, 16)
        content_layout.setSpacing(12)
        # No vertical alignment: the transcription card is the elastic element
        # (stretch=1). Horizontal centering is handled by the center_wrapper.
        self.content_layout = content_layout

        center_wrapper = QHBoxLayout()
        center_wrapper.setContentsMargins(0, 0, 0, 0)
        center_wrapper.setSpacing(0)
        center_wrapper.addStretch()
        center_wrapper.addWidget(content_container, stretch=1)
        center_wrapper.addStretch()

        content_container.setMaximumWidth(700)
        content_container.setMinimumWidth(500)

        scroll_host_layout.addLayout(center_wrapper)
        self.scroll_area.setWidget(scroll_host)
        return content_layout

    def _build_engine_widgets(self) -> None:
        """The engine card's fields, and the status and options shown with it.

        The card holds a 3-way source selector (Local / Cloud API / Remote
        computer) and one clean row of fields for the active source. The
        status, runtime badge and option switches are made here and laid out
        by the tab.
        """
        self.engine_card = QFrame()
        self.engine_card.setObjectName("engineCard")
        engine_layout = self._engine_layout = QVBoxLayout(self.engine_card)
        engine_layout.setContentsMargins(14, 12, 14, 12)
        engine_layout.setSpacing(10)

        self.source_bar = SegmentedBar(
            (("Local", ""), ("Cloud API", ""), ("Remote computer", "")),
            compact=True,
        )
        self.source_bar.setAccessibleName("Where transcription runs")
        engine_layout.addWidget(self.source_bar)

        # Kept hidden and synced so controller/test helpers targeting model_combo
        # keep working while users interact with source_bar + unified local model picker.
        self.model_combo = engine_combo((), primary=True)
        populate_backend_combo(self.model_combo, include_unsupported=True)
        self.model_combo.setCurrentIndex(
            self.model_combo.findData(config.MODEL_VALUE_MAP[self.current_model])
        )
        self.model_combo.setParent(self.engine_card)
        self.model_combo.hide()

        self.local_engine = LocalEngineControls(
            dictation=self.DICTATION_LANGUAGES, unified=True,
        )
        self._apply_backend_status(EngineStatus.UNKNOWN)
        # The API backend's server and its model.
        self.api_server = SpeechServerControls()
        self.api_server.hide()

        # The paired computer's own models. Choosing one switches that
        # computer to it, just as choosing it there would.
        self.remote_model_combo = engine_combo(())
        self.remote_model_field = engine_field(
            "Model", self.remote_model_combo,
            _REMOTE_MODEL_HELP,
            [("Open Settings → Remote engine", "remote_engine")], self.help_requested.emit,
        )
        self.remote_model_field.hide()
        self.remote_engine = RemoteEngineControls()
        self.remote_engine.hide()
        self.remote_engine.runtime_selected.connect(self.remote_runtime_selected)
        self.remote_engine.help_requested.connect(self.help_requested)

        self._field_row = QHBoxLayout()
        self._field_row.setContentsMargins(0, 0, 0, 0)
        self._field_row.setSpacing(10)
        self._field_row.addWidget(self.local_engine, stretch=6)
        self._field_row.addWidget(self.api_server, stretch=6)
        self._field_row.addWidget(self.remote_model_field, stretch=3)
        self._field_row.addWidget(self.remote_engine, stretch=3)
        engine_layout.addLayout(self._field_row)

        self.remote_discovery = RemoteDiscoveryCard()
        self.remote_discovery.hide()
        self.remote_discovery.status_changed.connect(self._on_remote_discovery_status)
        self.remote_discovery.manual_setup_requested.connect(
            lambda: self.help_requested.emit("remote_engine")
        )
        self.remote_discovery.pairing_succeeded.connect(self._on_remote_discovery_paired)
        self.remote_discovery.pairing_state_changed.connect(self._on_remote_pairing_state_changed)
        self.remote_discovery.hosts_available_changed.connect(
            lambda count: self.source_bar.set_indicator(2, count > 0)
        )
        engine_layout.addWidget(self.remote_discovery)

        self.remote_runtime_label = WrappedLabel("")
        self.remote_runtime_label.setObjectName("engineResolvedLabel")
        self.remote_runtime_label.setTextFormat(Qt.TextFormat.PlainText)
        self.remote_runtime_label.hide()
        engine_layout.addWidget(self.remote_runtime_label)

        # On the footer line, so the Remote card is as tall as the others.
        self.remote_manage_button = RemoteModelNotice()
        self.remote_manage_button.clicked.connect(lambda: self.help_requested.emit("remote_models"))
        self.remote_manage_button.hide()

        self.status_dot = StatusDot(diameter=16)
        # Stands in for the dot while Remote is selected.
        self.link_glyph = RemoteLinkGlyph()
        self.link_glyph.hide()
        self.link_glyph.clicked.connect(self._on_link_clicked)
        # Ticks the "retrying in N s" countdown, only while one is shown.
        self._link_countdown = QTimer(self)
        self._link_countdown.setInterval(1000)
        self._link_countdown.timeout.connect(self._refresh_engine_status)

        self.resolved_label = DownloadsLabel(self.INITIAL_STATUS)
        self.resolved_label.setObjectName("engineResolvedLabel")
        self.resolved_label.downloads_requested.connect(self.engine_downloads_requested)

        self.runtime_badge = QLabel("")
        self.runtime_badge.setObjectName("engineRuntimeBadge")
        self.runtime_badge.hide()

        self.cleanup_check = self.OPTION_CLASS("AI cleanup")
        self.cleanup_check.setObjectName("engineCleanupCheck")
        self.cleanup_check.setToolTip(
            "On-demand dictation only; not walkthroughs.\n"
            "Use your AI model to fix punctuation, remove\n"
            "filler words, and apply your cleanup rules.\n"
            "May change wording and adds processing time."
        )
        if not self.CLEANUP_CONTROL:
            self.cleanup_check.hide()

        self.live_preview_check = self.OPTION_CLASS("Live preview")
        self.live_preview_check.setObjectName("engineLivePreviewCheck")
        self.live_preview_check.setToolTip(_LIVE_PREVIEW_TIP)
        if not self.LIVE_PREVIEW_CONTROL:
            self.live_preview_check.hide()

        self.echo_cancel_check = self.OPTION_CLASS("Echo cancel")
        self.echo_cancel_check.setObjectName("engineEchoCancelCheck")
        self.echo_cancel_check.setToolTip(_ECHO_CANCEL_TIP)
        if not self.ECHO_CANCEL_CONTROL:
            self.echo_cancel_check.hide()

    def _build_engine_footer(self) -> QWidget:
        """The status line with the options beside it, or under it when narrow."""
        status = QWidget()
        status.setObjectName("engineFooterStatus")
        status_row = QHBoxLayout(status)
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(6)
        status_row.addWidget(self.status_dot)
        status_row.addWidget(self.link_glyph)
        status_row.addWidget(self.resolved_label, stretch=1)
        status_row.addWidget(self.runtime_badge)
        status_row.addWidget(self.remote_manage_button)

        options = QWidget()
        options.setObjectName("engineFooterOptions")
        options_row = QHBoxLayout(options)
        options_row.setContentsMargins(0, 0, 0, 0)
        options_row.setSpacing(12)
        options_row.addWidget(self.cleanup_check)
        options_row.addWidget(self.live_preview_check)
        options_row.addWidget(self.echo_cancel_check)

        # Three options beside the status no longer fit a narrow window or a
        # large font; squeezed together, every label lost its last letters.
        self.engine_footer = Reflow(
            status,
            options,
            _STATUS_LEAD_WIDTH,
            stacked_alignment=Qt.AlignmentFlag.AlignLeft,
        )
        return self.engine_footer

    def _build_serving_row(self) -> QWidget:
        """Host side: which paired computers use this one's engine, slid in while any is connected."""
        self.serving_row = QWidget()
        self.serving_row.setObjectName("remoteServingRow")
        serving_layout = QHBoxLayout(self.serving_row)
        serving_layout.setContentsMargins(0, 2, 0, 0)
        serving_layout.setSpacing(6)
        self.serving_glyph = RemoteLinkGlyph(mirrored=True)
        self.serving_label = QLabel()
        self.serving_label.setObjectName("remoteServingLabel")
        serving_layout.addWidget(self.serving_glyph)
        serving_layout.addWidget(self.serving_label, stretch=1)
        self.serving_row.setMaximumHeight(0)
        self.serving_row.hide()
        self._serving_anim = create_max_height_animation(self.serving_row, self)
        return self.serving_row

    def _build_transcript_pane(self) -> None:
        # One painted surface holds the Fixed / Raw switch and the text, and
        # the text edit inside it is borderless, so the switch reads as the
        # corner of the box rather than a row of buttons floating above it.
        self.transcript_pane = TranscriptPane()
        self.transcript_pane.setObjectName("transcriptPane")
        pane_layout = QVBoxLayout(self.transcript_pane)
        pane_layout.setContentsMargins(0, 0, 0, 0)
        pane_layout.setSpacing(0)

        self.version_toggle = QWidget()
        self.version_toggle.setObjectName("transcriptSwitchRow")
        version_row = QHBoxLayout(self.version_toggle)
        version_row.setContentsMargins(12, 10, 12, 0)
        version_row.setSpacing(0)

        switch = QFrame()
        switch.setObjectName("transcriptSwitch")
        switch_layout = QHBoxLayout(switch)
        switch_layout.setContentsMargins(2, 2, 2, 2)
        switch_layout.setSpacing(2)

        self._version_group = QButtonGroup(self)
        self.fixed_btn = QPushButton("AI")
        self.fixed_btn.setToolTip("The text after AI cleanup")
        self.raw_btn = QPushButton("Original")
        self.raw_btn.setToolTip("What you said, before AI cleanup")
        for btn in (self.fixed_btn, self.raw_btn):
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setObjectName("transcriptSwitchBtn")
            btn.setFixedHeight(22)
            self._version_group.addButton(btn)
            switch_layout.addWidget(btn)
        version_row.addWidget(switch)
        version_row.addStretch()
        self.fixed_btn.setChecked(True)
        self.version_toggle.hide()

        self.transcript_text = QTextEdit()
        self.transcript_text.setObjectName("transcriptText")
        self.transcript_text.setReadOnly(True)
        self.transcript_text.setMinimumHeight(self.TRANSCRIPT_MIN_HEIGHT)
        apply_scaled_font(self.transcript_text, 13)
        self.transcript_text.setPlaceholderText(self.TRANSCRIPT_PLACEHOLDER)

        pane_layout.addWidget(self.version_toggle)
        pane_layout.addWidget(self.transcript_text, stretch=1)

    def _build_content_before_status(self, layout: QVBoxLayout):
        """Insert tab-specific widgets after the engine card."""

    def _connect_signals(self):
        engine_selection_relay().changed.connect(self.sync_engine_selection)
        self.source_bar.activated.connect(self._on_source_activated)
        self.model_combo.currentTextChanged.connect(self._on_backend_changed)
        self.api_server.changed.connect(self._on_api_server_changed)
        self.api_server.help_requested.connect(self.help_requested)
        # activated, not currentIndexChanged: only a person's choice switches
        # the paired computer, never the field following what it reports.
        self.remote_model_combo.activated.connect(self._on_remote_model_activated)
        self.local_engine.backend_changed.connect(self._on_local_backend_changed)
        self.local_engine.engine_settings_changed.connect(self._on_local_engine_settings_changed)
        self.local_engine.help_requested.connect(self.help_requested)
        self.cleanup_check.toggled.connect(self._on_cleanup_toggled)
        self.live_preview_check.toggled.connect(self._on_live_preview_toggled)
        self.echo_cancel_check.toggled.connect(self._on_echo_cancel_toggled)
        self.fixed_btn.toggled.connect(self._on_version_toggled)
        self.raw_btn.toggled.connect(self._on_version_toggled)

    def _on_cleanup_toggled(self, checked: bool):
        settings_manager.save_setting(
            SettingsKey.TRANSCRIPT_CLEANUP_ENABLED, checked
        )
        self.cleanup_toggled.emit()

    def load_cleanup_setting(self):
        enabled = SettingsKey.TRANSCRIPT_CLEANUP_ENABLED.read(
            settings_manager.load_all_settings())
        self.cleanup_check.blockSignals(True)
        self.cleanup_check.setChecked(enabled)
        self.cleanup_check.blockSignals(False)

    def _on_live_preview_toggled(self, checked: bool):
        """Persist the preview toggle the same way the Settings dialog does.

        Writing the one key and dropping the legacy split switches in a single
        atomic update keeps the two entry points indistinguishable on disk. The
        signal tells the window to re-sync its other tabs and reconfigure the
        streaming runtime, which caches this value.
        """
        try:
            settings_manager.update_settings(
                {SettingsKey.STREAMING_ENABLED: bool(checked)},
                remove=LEGACY_STREAMING_KEYS,
            )
        except Exception as exc:
            logger.error("Couldn't save live preview setting: %s", exc, exc_info=True)
            self.load_live_preview_setting()
            return
        self._live_preview_wanted = bool(checked)
        self.live_preview_changed.emit()

    def load_live_preview_setting(self):
        self._live_preview_wanted = SettingsKey.STREAMING_ENABLED.read(
            settings_manager.load_all_settings())
        self._sync_live_preview()

    def set_live_preview_locked(self, locked: bool) -> None:
        """Lock the toggle, e.g. while recording, without unlocking it early."""
        self._live_preview_locked = locked
        self._sync_live_preview()

    def _on_echo_cancel_toggled(self, checked: bool):
        """Persist the echo-cancellation toggle and notify listeners."""
        try:
            settings_manager.save_setting(
                SettingsKey.AUDIO_ECHO_CANCELLATION, bool(checked)
            )
        except Exception as exc:
            logger.error("Couldn't save echo cancellation setting: %s", exc, exc_info=True)
            self.load_echo_cancel_setting()
            return
        self.echo_cancel_changed.emit()

    def load_echo_cancel_setting(self):
        enabled = SettingsKey.AUDIO_ECHO_CANCELLATION.read(
            settings_manager.load_all_settings()
        )
        blocked = self.echo_cancel_check.blockSignals(True)
        self.echo_cancel_check.setChecked(enabled)
        self.echo_cancel_check.blockSignals(blocked)
        self.echo_cancel_check.setEnabled(not self._echo_cancel_locked)

    def set_echo_cancel_locked(self, locked: bool) -> None:
        """Lock the Echo cancel toggle while a recording is active."""
        self._echo_cancel_locked = locked
        self.echo_cancel_check.setEnabled(not locked)

    def live_preview_unavailable_reason(self) -> str:
        """Why the selected engine can't preview, or "" when it can."""
        from services.runtime.streaming import preview_unavailable_reason

        from services.local_asr.catalog import BACKENDS, selected_model

        backend = config.MODEL_VALUE_MAP.get(self.current_model, "local_whisper")
        models = self._remote_models
        current = models.current if models is not None else None
        if backend == "remote":
            model = current.model if current is not None else None
        elif backend in BACKENDS:
            # Some engines preview with one model and not another.
            model = selected_model(backend, settings_manager.load_all_settings())
        else:
            model = None
        return preview_unavailable_reason(
            backend,
            host=models.host if models is not None else "",
            host_family=current.family if current is not None else None,
            model=model,
        )

    def _sync_live_preview(self) -> None:
        """Show the saved choice, or grayed out and unchecked with why.

        An engine that can't preview doesn't change the saved choice, so it
        comes back as it was when the engine switches to one that can.
        """
        reason = self.live_preview_unavailable_reason()
        check = self.live_preview_check
        blocked = check.blockSignals(True)
        check.setChecked(self._live_preview_wanted and not reason)
        check.blockSignals(blocked)
        check.setEnabled(not reason and not self._live_preview_locked)
        if not reason:
            check.setToolTip(_LIVE_PREVIEW_TIP)
        elif self._live_preview_wanted:
            check.setToolTip(f"{reason}.\nIt turns back on when you switch to one.")
        else:
            check.setToolTip(f"{reason}.\nSwitch to one to use it.")

    def _on_version_toggled(self, checked: bool):
        if not checked:
            return
        show_raw = self.raw_btn.isChecked()
        self._showing_raw = show_raw
        if show_raw and self._raw_text is not None:
            self._show_transcript_text(self._raw_text)
        else:
            self._show_transcript_text(self._fixed_text)

    def redraw_transcript(self) -> None:
        self._show_transcript_text(self.shown_transcript())

    def _show_transcript_text(self, text: str) -> None:
        if self.TRANSCRIPT_MARKDOWN:
            render_markdown(
                self.transcript_text.document(),
                text,
                PREVIEW_STYLE.scaled(current_ui_font_scale()),
            )
        else:
            self.transcript_text.setPlainText(text)

    def shown_transcript(self) -> str:
        """The source text of the version currently displayed (Fixed or Raw)."""
        if self._showing_raw and self._raw_text is not None:
            return self._raw_text
        return self._fixed_text

    def refresh_api_model(self):
        self.api_server.refresh()

    def _on_api_server_changed(self):
        self.model_changed.emit(self.current_model)

    @staticmethod
    def _has_local_fields(display_name: str) -> bool:
        """Whether the backend runs here, so its model, device and quant apply."""
        return config.MODEL_VALUE_MAP.get(display_name) not in ("api", "remote")

    def _source_index_for(self, backend_id: str) -> int:
        if backend_id == "api":
            return 1
        if backend_id == "remote":
            return 2
        return 0

    def _sync_source_bar(self, backend_id: str) -> None:
        if backend_id not in ("api", "remote"):
            self._last_local_backend = backend_id
        blocker = self.source_bar.blockSignals(True)
        self.source_bar.setCurrentIndex(self._source_index_for(backend_id))
        self.source_bar.blockSignals(blocker)
        self._update_runtime_badge(backend_id)

    def _update_runtime_badge(self, backend_id: str) -> None:
        if backend_id in ("api", "remote"):
            self.runtime_badge.hide()
            return
        from services.local_asr.catalog import engine_label

        model_key = self.local_engine.model_combo.currentData() or self.local_engine.model_combo.currentText()
        label = engine_label(model_key, backend=backend_id)
        self.runtime_badge.setText(label)
        self.runtime_badge.setToolTip(f"Running locally via {label}")
        # Unified local controls already surface Engine as a first-class field
        # in the main row, so keep the duplicate footer pill hidden there.
        self.runtime_badge.setVisible(bool(label) and not getattr(self.local_engine, "_unified", False))

    def _on_source_activated(self, index: int) -> None:
        if index == 1:
            self.choose_backend("API")
        elif index == 2:
            self.choose_backend("Remote computer")
        else:
            self.choose_backend(backend_display_name(self._last_local_backend))

    def _on_local_backend_changed(self, backend_id: str) -> None:
        self._last_local_backend = backend_id
        self.choose_backend(backend_display_name(backend_id))

    def _on_local_engine_settings_changed(self) -> None:
        backend_id = config.MODEL_VALUE_MAP.get(self.current_model, "local_whisper")
        self._update_runtime_badge(backend_id)
        # Another model of the same engine may or may not preview.
        self._sync_live_preview()
        self.engine_settings_changed.emit()

    def _on_backend_changed(self, _label: str):
        backend_id = self.model_combo.currentData() or "local_whisper"
        display_name = backend_display_name(backend_id)
        self.current_model = display_name
        self.refresh_api_model()
        if self._has_local_fields(display_name):
            self.local_engine.set_backend(backend_id)
        self._sync_source_bar(backend_id)
        self.set_local_engine_visible(self._has_local_fields(display_name))
        self.model_changed.emit(display_name)

    def choose_backend(self, display_name: str):
        """Select a backend and announce it, as if the user picked it."""
        if display_name == self.current_model:
            if display_name == "API":
                self.refresh_api_model()
                self.model_changed.emit(display_name)
            return
        backend_id = config.MODEL_VALUE_MAP.get(display_name)
        index = ensure_backend_item(self.model_combo, backend_id) if backend_id else -1
        if index >= 0:
            self.model_combo.setCurrentIndex(index)

    def current_backend(self) -> str:
        """The selected backend's ``config.MODEL_CHOICES`` label."""
        return self.current_model

    def set_backend(self, display_name: str):
        """Show a backend as selected without emitting ``model_changed``."""
        backend_id = config.MODEL_VALUE_MAP.get(display_name)
        index = ensure_backend_item(self.model_combo, backend_id) if backend_id else -1
        if index < 0:
            return
        self.model_combo.blockSignals(True)
        self.model_combo.setCurrentIndex(index)
        self.model_combo.blockSignals(False)
        self.current_model = display_name
        self.refresh_api_model()
        if self._has_local_fields(display_name):
            self.local_engine.set_backend(backend_id)
        self._sync_source_bar(backend_id)
        self.set_local_engine_visible(self._has_local_fields(display_name))

    def sync_engine_selection(self) -> None:
        """Show the saved engine: its backend and that backend's fields.

        Runs when a save changes the engine, whoever made it, so every tab
        and Settings agree without telling each other.
        """
        self.set_model_selection(settings_manager.load_model_selection())

    def set_backend_enabled(self, enabled: bool):
        """Lock the backend choice, e.g. while recording."""
        self.source_bar.setEnabled(enabled)
        self.model_combo.setEnabled(enabled)
        self.local_engine.set_busy((not enabled) or self._engine_busy)
        self.api_server.setEnabled(enabled)
        self.remote_discovery.setEnabled(enabled)
        self._backend_enabled = enabled
        self._sync_remote_model_enabled()

    def set_model_selection(self, model_value: str):
        """Select a backend by its internal value (e.g. ``local_whisper``)."""
        for display_name, internal_value in config.MODEL_VALUE_MAP.items():
            if internal_value == model_value:
                self.set_backend(display_name)
                break

    def set_status(self, status_text: str):
        self.set_engine_message(status_text)

    def set_engine_message(self, status_text: str) -> None:
        self._status_message = status_text
        if status_text in ("Ready", "Ready to record", "Whisper engine ready"):
            self._status_message = ""
        elif status_text and status_text == self._device_info:
            # A reload reports its engine as status too. That is the idle
            # readout already, and for Remote the link says it better.
            self._status_message = ""
        self._refresh_engine_status()

    def set_ambient_message(self, status_text: str) -> None:
        """Show ``status_text`` only where the idle readout would be.

        For news nobody asked for, such as a failed automatic update check:
        it must not replace a message that explains a problem.
        """
        if not self._status_message:
            self.set_engine_message(status_text)

    def set_device_info(self, device_info: str, ready: Optional[bool] = None):
        """Update the idle readout and readiness from a completed engine probe."""
        self._device_info = device_info
        self._status_message = ""
        self._engine_status = (
            EngineStatus.UNKNOWN if ready is None
            else EngineStatus.READY if ready else EngineStatus.ATTENTION
        )
        self._refresh_engine_status()

    def set_engine_busy(self, busy: bool) -> None:
        self.local_engine.set_busy(busy or not self._backend_enabled)
        self._engine_busy = busy
        if self.remote_model_combo.itemData(self.remote_model_combo.currentIndex()) is None:
            # "Connecting..." and "Not connected" follow the reload.
            self._show_remote_models()
        self._sync_remote_model_enabled()
        if busy:
            self._status_message = "Loading speech engine..."
        elif self._status_message in (
            "Loading speech engine...", "Reloading speech engine...",
        ):
            self._status_message = ""
        self._refresh_engine_status()

    @property
    def engine_loading(self) -> bool:
        return self._engine_busy or bool(self._model_downloads)

    def set_model_downloading(self, model_name: str, downloading: bool) -> None:
        if downloading:
            self._model_downloads.add(model_name)
            self._status_message = f"Downloading model '{model_name}'..."
        else:
            self._model_downloads.discard(model_name)
            if self._status_message == f"Downloading model '{model_name}'...":
                self._status_message = ""
        self._refresh_engine_status()

    def set_activity_state(self, state: OverlayState) -> None:
        """Drive activity feedback from the same explicit state as the overlay."""
        messages = {
            OverlayState.RECORDING: "Recording...",
            OverlayState.COMMAND_LISTENING: "Listening for an edit…",
            OverlayState.PROCESSING: "Processing...",
            OverlayState.TRANSCRIBING: "Transcribing...",
            OverlayState.CLEANING: "Cleaning up...",
            OverlayState.REWRITING: "Rewriting…",
            OverlayState.CANCELING: "Canceling...",
        }
        host = self._connected_host()
        if host:
            messages[OverlayState.TRANSCRIBING] = f"Transcribing on {host}..."
        previous = self._activity_state
        self._activity_state = state
        if state in messages:
            self._status_message = messages[state]
        elif self._status_message == messages.get(previous) or (
            previous is OverlayState.TRANSCRIBING and self._status_message.startswith("Transcribing")
        ):
            self._status_message = ""
        self._refresh_engine_status()

    def _connected_host(self) -> str:
        """The paired computer's name while Remote is shown and connected."""
        link = self._remote_link
        if self._remote_shown and link is not None and link.state == "connected":
            return link.host
        return ""

    def _refresh_engine_status(self) -> None:
        busy = self.engine_loading or self._activity_state in (
            OverlayState.PROCESSING, OverlayState.TRANSCRIBING,
            OverlayState.CLEANING, OverlayState.REWRITING, OverlayState.CANCELING,
        )
        idle_message = self._device_info
        discovery_active = self._showing_remote_discovery()
        link_text = ""
        if discovery_active:
            link_text = self._remote_discovery_status
        elif self._remote_shown:
            link_text = self._link_text()
        if link_text and not (
            self._engine_busy
            and not discovery_active
            and (self._remote_link is None or self._remote_link.state != "connecting")
        ):
            # The link says what the busy state would: "Connecting to jed...".
            idle_message = link_text
        elif self._engine_busy:
            idle_message = "Loading speech engine..."
        elif self._model_downloads:
            idle_message = f"Downloading model '{next(iter(self._model_downloads))}'..."
        message = self._status_message or idle_message
        showing_link = self._remote_shown and (self._remote_link is not None or discovery_active)
        placeholders = _LINK_SAYS_IT_BETTER + ((self.INITIAL_STATUS,) if self.INITIAL_STATUS else ())
        if link_text and self._status_message in placeholders:
            # "Connecting to jed..." beats a generic loading line; a specific
            # one ("Switching jed to ...") still wins.
            message = link_text
        self.resolved_label.setText(message or self.INITIAL_STATUS)
        self.resolved_label.setAccessibleName(message or self.INITIAL_STATUS)
        self.status_dot.set_status(self._engine_status)
        self.status_dot.set_busy(busy)
        self.status_dot.setVisible(not showing_link and (self._engine_dot_visible or busy))
        self.link_glyph.setVisible(showing_link)
        if discovery_active:
            self.link_glyph.set_link("connecting" if self._remote_discovery_busy else "unpaired")
            self.link_glyph.setToolTip(self._remote_discovery_status)
            if message == link_text:
                self.resolved_label.setToolTip(self._remote_discovery_status)
        elif showing_link and message == link_text:
            # Status messages keep their full text even while Remote is shown.
            self.resolved_label.setToolTip(self._link_tooltip())
        counting = (
            showing_link
            and not discovery_active
            and self._remote_link is not None
            and self._remote_link.retry_at is not None
        )
        if counting and not self._link_countdown.isActive():
            self._link_countdown.start()
        elif not counting:
            self._link_countdown.stop()
        self._apply_backend_status(
            EngineStatus.UNKNOWN if self._engine_busy else self._engine_status
        )

    # ---- inline remote host discovery ----

    def bind_remote_service(self, service) -> None:
        """Attach ``RemoteEngineService`` so unpaired Remote tabs can discover hosts."""
        self.remote_discovery.bind(service)
        self._sync_remote_discovery_visibility(trigger_scan=self._remote_shown)

    def _showing_remote_discovery(self) -> bool:
        return (
            self._remote_shown
            and self.remote_discovery.has_service
            and not self.remote_discovery.is_paired
        )

    def _sync_remote_discovery_visibility(self, *, trigger_scan: bool = False) -> None:
        show_discovery = self._showing_remote_discovery()
        if self._remote_shown:
            self.remote_discovery.setVisible(show_discovery)
            self.remote_model_field.setVisible(not show_discovery)
            self.remote_engine.setVisible(not show_discovery)
            self.remote_manage_button.setVisible(not show_discovery)
            if show_discovery and trigger_scan:
                self.remote_discovery.activate_for_remote_tab()
            elif not show_discovery:
                self.remote_discovery.deactivate_for_other_tab()
        else:
            self.remote_discovery.hide()
            self.remote_discovery.deactivate_for_other_tab()
        self._show_remote_runtime()
        self._refresh_engine_status()

    def _on_remote_discovery_status(self, message: str, busy: bool) -> None:
        self._remote_discovery_status = message
        self._remote_discovery_busy = busy
        if self._showing_remote_discovery():
            self._refresh_engine_status()

    def _on_remote_discovery_paired(self, _pairing) -> None:
        self._sync_remote_discovery_visibility(trigger_scan=False)
        self._show_remote_models()

    def _on_remote_pairing_state_changed(self) -> None:
        self._sync_remote_discovery_visibility(trigger_scan=self._remote_shown)
        if self._remote_shown and not self._showing_remote_discovery():
            self._show_remote_models()

    # ---- the Remote engine's link ----

    def set_remote_link(self, link) -> None:
        """The connection to the paired computer (a RemoteLink) changed."""
        self._remote_link = link
        if link is not None and not self._showing_remote_discovery():
            self.link_glyph.set_link(link.state, busy=link.busy, replies=link.replies, beat=link.beat)
            self.link_glyph.setToolTip(self._link_tooltip())
        self._sync_remote_model_enabled()
        self._sync_remote_discovery_visibility(trigger_scan=False)

    def _show_remote_runtime(self) -> None:
        link = self._remote_link
        show = self._remote_shown and link is not None and link.state == "connected"
        self.remote_runtime_label.setVisible(show)
        if not show:
            return
        device = DEVICE_LABELS.get(link.device, link.device)
        parts = [f"Running on {link.host}: {device or 'device not reported'}"]
        if link.compute_type:
            parts.append(link.compute_type)
        if link.gpu_name and link.device == "cuda":
            parts.append(link.gpu_name)
            if link.gpu_memory_mib:
                parts.append(f"{link.gpu_memory_mib / 1024:g} GB VRAM")
        self.remote_runtime_label.setText(" · ".join(parts))
        self.remote_runtime_label.setToolTip(self._link_tooltip())

    def _link_text(self) -> str:
        link = self._remote_link
        if link is None:
            return ""
        host = link.host or "the paired computer"
        if link.state == "connected":
            parts = [f"Connected to {host}", link.route]
            if link.latency_ms is not None:
                parts.append("<1 ms" if link.latency_ms < 1 else f"{link.latency_ms:.0f} ms")
            return " · ".join(part for part in parts if part)
        if link.state == "connecting":
            return f"Connecting to {host}..."
        if link.state == "unpaired":
            return link.detail or "Pair with a host in Settings → Remote engine."
        # Offline: the first sentence of why, then when it tries again.
        reason = (link.detail or f"Can't reach {host}.").split(". ")[0].rstrip(".") + "."
        if link.retry_at is not None:
            seconds = max(0, round(link.retry_at - time.monotonic()))
            return f"{reason} Trying again in {seconds} s."
        return f"{reason} Click to try again."

    def _link_tooltip(self) -> str:
        link = self._remote_link
        if link is None:
            return ""
        if link.state == "connected":
            engine = link.engine_label or "Its engine"
            where = f" at {link.address}" if link.address else ""
            device = f" on {link.device.upper()}" if link.device else ""
            compute = f" ({link.compute_type})" if link.compute_type else ""
            note = _host_status_note(link.runtime_status)
            detail = f"\n{note}" if note else ""
            return f"{engine}{device}{compute}, served by {link.host}{where}.{detail}"
        if link.state == "offline":
            return f"{link.detail}\nClick the link to try again now.".strip()
        return link.detail

    def _on_link_clicked(self) -> None:
        if self._remote_link is not None and self._remote_link.state == "offline":
            self.remote_retry_requested.emit()

    # ---- host side: the paired computers this one serves ----

    def set_remote_clients(self, clients) -> None:
        """This computer's engine is serving ``clients`` (connected_clients() rows)."""
        names = list(dict.fromkeys(str(c.get("name") or "a paired computer") for c in clients))
        busy = any(c.get("busy") for c in clients)
        if self._serving_busy and not busy:
            self._served += 1
        self._serving_busy = busy
        if names:
            who = names[0] if len(names) == 1 else f"{len(names)} computers"
            if busy:
                self.serving_label.setText(f"Transcribing for {who}")
            else:
                self.serving_label.setText(f"Sharing this engine with {who}")
            self.serving_glyph.set_link("connected", busy=busy, replies=self._served)
            self.serving_row.setToolTip("\n".join(f"{name} is connected" for name in names))
        self._show_serving_row(bool(names))

    def _show_serving_row(self, show: bool) -> None:
        if show == self._serving_shown:
            return
        self._serving_shown = show
        row = self.serving_row
        if show:
            row.show()
            start = row.maximumHeight() if row.maximumHeight() < UNLIMITED_HEIGHT else 0
            run_max_height_animation(self._serving_anim, start=start,
                                     end=row.sizeHint().height(),
                                     on_finished=lambda: row.setMaximumHeight(UNLIMITED_HEIGHT))
        else:
            run_max_height_animation(self._serving_anim, start=row.height(), end=0,
                                     on_finished=row.hide)

    def _apply_backend_status(self, status: EngineStatus):
        self.model_combo.set_status(status)
        if hasattr(self.local_engine.model_combo, "set_status"):
            self.local_engine.model_combo.set_status(status)

    def set_local_engine_visible(self, visible: bool):
        """Switch between the local runtime fields and a single Model field.

        Without local fields, the API backend offers its server and model and
        the Remote backend shows the model the paired computer runs (or an
        inline host discovery prompt when unpaired).
        """
        remote = not visible and config.MODEL_VALUE_MAP.get(self.current_model) == "remote"
        self._remote_shown = remote
        self.local_engine.setVisible(visible)
        self.api_server.setVisible(not visible and not remote)
        show_discovery = self._showing_remote_discovery()
        self.remote_model_field.setVisible(remote and not show_discovery)
        self.remote_engine.setVisible(remote and not show_discovery)
        self.remote_manage_button.setVisible(remote and not show_discovery)
        self.remote_discovery.setVisible(show_discovery)
        if show_discovery:
            self.remote_discovery.activate_for_remote_tab()
        else:
            self.remote_discovery.deactivate_for_other_tab()
        self._show_remote_runtime()
        if remote and not show_discovery:
            self._show_remote_models()
        # A remote engine is connected or it isn't; the API has no engine here.
        self._engine_dot_visible = visible or remote
        self._refresh_engine_status()
        self.model_combo.set_status_visible(self._engine_dot_visible)
        if hasattr(self.local_engine.model_combo, "set_status_visible"):
            self.local_engine.model_combo.set_status_visible(visible)
        self._sync_live_preview()

    def set_remote_models(self, choices) -> None:
        """What the paired computer can run, and what it runs now (``RemoteModels``)."""
        self._remote_models = choices
        self.remote_engine.set_state(choices)
        # Give Device, Language and Style room alongside the model name.
        self._field_row.setStretchFactor(self.remote_engine, 6 if self.remote_engine.shows_style else 3)
        dependencies = (getattr(choices, "runtime", None) or {}).get("dependencies", [])
        missing = [item["label"] for item in dependencies if item.get("installable")]
        self.remote_manage_button.set_available(missing)
        self._sync_remote_discovery_visibility(trigger_scan=False)
        self._show_remote_models()
        # The host's engine decides whether the Remote engine can preview.
        self._sync_live_preview()

    def _current_remote_models(self):
        from transcriber.remote_backend import RemoteModels

        if self._remote_models is not None:
            return self._remote_models
        # Before the controller reports: name the host, if there is one.
        from services.remote_asr.settings import load_client_pairing

        pairing = load_client_pairing()
        return RemoteModels(host=pairing.host_name if pairing else "")

    def _show_remote_models(self) -> None:
        """Rebuild the Model field: the host's models, grouped by engine."""
        state = self._current_remote_models()
        host, models, current = state.host, state.models, state.current
        combo = self.remote_model_combo
        blocked = combo.blockSignals(True)
        combo.clear()
        selectable = False
        others = [entry for entry in models or () if current is None or entry.key != current.key]
        if not host:
            combo.addItem("Not paired", None)
            tip = "Pair with a computer in Settings → Remote engine."
        elif others:
            entries = list(models)
            if current is not None and all(entry.key != current.key for entry in entries):
                entries.insert(0, current)
            if current is None:
                combo.addItem("Choose a model", None)
            previous = None
            for entry in entries:
                if previous is not None and entry.family != previous:
                    combo.insertSeparator(combo.count())
                previous = entry.family
                combo.addItem(entry.label, entry)
            if current is not None:
                combo.setCurrentIndex(next(
                    index for index in range(combo.count())
                    if getattr(combo.itemData(index), "key", None) == current.key
                ))
                tip = f"{host} is running {current.label}. Choosing another model switches {host} to it."
            else:
                tip = f"{host} has no model this computer can use right now. Choose one to switch {host} to it."
            selectable = True
        elif current is not None:
            combo.addItem(current.label, current)
            tip = (
                f"{host} is running {current.label}. Update OpenWhisper there to choose its model from here."
                if models is None else
                f"{host} is running {current.label}, its only downloaded model."
            )
        elif models is not None:
            combo.addItem("No models ready", None)
            tip = f"{host} has no models ready. Open Manage host models to download models and install their runtimes."
        else:
            combo.addItem("Connecting..." if self._engine_busy else "Not connected", None)
            tip = f"{host}'s models show here once this computer connects."
        combo.blockSignals(blocked)
        combo.setToolTip(tip)
        self._remote_selectable = selectable
        self._sync_remote_model_enabled()

    def _sync_remote_model_enabled(self) -> None:
        self.remote_model_combo.setEnabled(
            self._remote_selectable and self._backend_enabled and not self._engine_busy
        )
        disconnected = self._remote_link is not None and self._remote_link.state != "connected"
        self.remote_engine.set_locked(not self._backend_enabled or self._engine_busy or disconnected)

    def _on_remote_model_activated(self, index: int) -> None:
        choice = self.remote_model_combo.itemData(index)
        if choice is None:
            return
        current = self._current_remote_models().current
        if current is not None and current.key == choice.key:
            return
        self.remote_model_selected.emit(choice.family, choice.model)

    def _apply_transcription_stretch(self, collapsed: bool):
        if collapsed:
            self.content_layout.setStretchFactor(self.transcription_card, 0)
            self.content_layout.setStretch(self._bottom_stretch_index, 1)
        else:
            self.content_layout.setStretchFactor(self.transcription_card, 1)
            self.content_layout.setStretch(self._bottom_stretch_index, 0)

    def _on_transcription_toggled(self, collapsed: bool):
        if collapsed:
            self._apply_transcription_stretch(True)
        self.transcription_collapsed.emit(collapsed, self.transcription_card.content_height)

    def _on_transcription_animation_finished(self, collapsed: bool):
        if collapsed == self.is_transcription_collapsed():
            self._apply_transcription_stretch(collapsed)

    def set_transcription_collapsed(self, collapsed: bool):
        """Apply collapsed state without persisting or emitting (sync/restore)."""
        self.transcription_card.set_collapsed(collapsed, emit=False)
        self._apply_transcription_stretch(collapsed)

    def is_transcription_collapsed(self) -> bool:
        """Whether the transcription card is currently collapsed."""
        return self.transcription_card.is_collapsed

    def expand_transcription(self) -> None:
        """Expand the transcript card through the normal user-toggle path."""
        if self.is_transcription_collapsed():
            self.transcription_card.set_collapsed(False, emit=True)

    def set_transcript(self, text: str, raw: Optional[str] = None):
        """Display fixed text and an optional distinct raw ASR version."""
        self._fixed_text = text or ""
        self._raw_text = raw if raw and raw != text else None
        self._showing_raw = False

        self._show_version_toggle(self._raw_text is not None)
        self.fixed_btn.blockSignals(True)
        self.raw_btn.blockSignals(True)
        self.fixed_btn.setChecked(True)
        self.raw_btn.setChecked(False)
        self.fixed_btn.blockSignals(False)
        self.raw_btn.blockSignals(False)

        self._show_transcript_text(self._fixed_text)

    def clear_transcription(self):
        self._fixed_text = ""
        self._raw_text = None
        self._showing_raw = False
        self._show_version_toggle(False)
        self.transcript_text.clear()

    def _show_version_toggle(self, visible: bool) -> None:
        """Show or hide the Fixed / Raw switch in the pane's top corner.

        The text edit gives up most of its top padding while the switch is
        up, so the two do not stack a full margin each above the first line.
        """
        self.version_toggle.setVisible(visible)
        text = self.transcript_text
        if bool(text.property("headed")) != visible:
            set_style_property(text, "headed", visible)

    def set_transcription_stats(
        self,
        transcription_time: float,
        audio_duration: float,
        file_size: int,
        cleanup_time: Optional[float] = None,
        remote=None,
    ):
        self.stats_widget.set_stats(
            transcription_time, audio_duration, file_size, cleanup_time, remote=remote
        )

    def clear_transcription_stats(self):
        self.stats_widget.clear()
