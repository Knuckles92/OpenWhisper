"""The sidebar animates a single ``sidebarWidth`` property and
emits ``width_animated`` every frame so the main window can resize in lockstep
(one animation clock for both). The inner content is a fixed-width child pinned
in ``resizeEvent`` rather than managed by a layout, so animating the sidebar
width clips/reveals pre-laid-out content instead of re-running layout and text
wrapping on every frame.
"""
import itertools
from copy import copy
import logging
import os
import threading
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QScrollArea, QFrame, QApplication, QLineEdit, QSizePolicy,
    QMessageBox, QCheckBox, QComboBox, QGridLayout,
)
from PyQt6.QtCore import (
    QEvent, QObject, Qt, pyqtSignal, QPropertyAnimation, pyqtProperty, QSize, QTimer, QUrl,
)
from PyQt6.QtGui import QFont, QDesktopServices, QKeySequence

from config import config
from services.storage import annotations as record_annotations
from services.cleanup.format_utils import format_file_size
from services.storage.history_calendar import LABELLED_KINDS, classify_source
from services.storage.history_refs import entry_ref
from services.storage.history_manager import (
    AI_VERSION,
    ORIGINAL_VERSION,
    HistoryEntry,
    entry_version,
    history_manager,
    is_local_entry,
    remote_history_entry,
)
from services.storage.models import FAILED_RECORDING_KIND
from services.settings import SettingsKey, settings_manager
from services.ai.text_llm import profile_display_name
from ui_qt.utils.collapse_animation import (
    SECTION_COLLAPSE_DURATION_MS,
    SECTION_COLLAPSE_EASING,
)
from ui_qt.utils.error_messages import format_action_error, friendly_error_message
from ui_qt.utils.file_reveal import reveal_in_file_manager
from ui_qt.utils.font_scale import apply_scaled_font
from ui_qt.utils.list_reconcile import reconcile_cards
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets import history_playback
from ui_qt.widgets.history_playback import PlaybackControl
from ui_qt.widgets.history_calendar import CalendarGlyphButton
from ui_qt.widgets.past_meetings_panel import PastMeetingsPanel
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

_MODEL_DISPLAY_NAMES = {
    'local_whisper': 'Local',
    'api': 'API',
    'api_whisper': 'API',
    'api_gpt4o': 'GPT-4o',
    'api_gpt4o_mini': 'GPT-4o Mini',
}

_CLEANUP_PROVIDER_DISPLAY_NAMES = {
    'openai': 'OpenAI',
    'openrouter': 'OpenRouter',
}


def _format_model_name(model: str) -> str:
    """Format a backend model identifier for compact display.

    Stored values may carry device detail, e.g.
    ``local_whisper (turbo | cuda (float16))`` — reduce to ``Local · turbo``.
    """
    base, _, detail = model.partition('(')
    base = base.strip()
    name = _MODEL_DISPLAY_NAMES.get(base, base)
    detail = detail.rstrip(')').split('|')[0].strip()
    return f"{name} · {detail}" if detail else name


_CLEANUP_LEVEL_LABELS = {
    'light': 'Light',
    'medium': 'Medium',
    'high': 'High',
    'custom': 'Custom',
    'profile': 'Profile',
}


def _cleanup_level_label(entry: HistoryEntry) -> str:
    level = getattr(entry, "cleanup_level", None) or ""
    return _CLEANUP_LEVEL_LABELS.get(level.lower(), "") if isinstance(level, str) else ""


def _cleanup_provider(entry: HistoryEntry, settings=None) -> str:
    provider_id = entry.cleanup_provider or ""
    provider = _CLEANUP_PROVIDER_DISPLAY_NAMES.get(provider_id)
    if not provider and provider_id:
        try:
            provider = profile_display_name(
                provider_id, settings if settings is not None else settings_manager.load_all_settings()
            ) or provider_id
        except Exception:
            logger.debug("Could not resolve the cleanup provider's name; showing its id", exc_info=True)
            provider = provider_id
    return provider or ""


def _format_cleanup_info(entry: HistoryEntry, settings=None) -> str:
    """An entry's cleanup level and model for display: "Medium · gpt-4o-mini".

    Entries from before levels show the provider in the level's place, and
    entries written before the cleanup columns existed may carry raw_text
    without provider/model — report those as plain "Cleaned".
    """
    level = _cleanup_level_label(entry)
    if not entry.cleanup_model:
        return level or "Cleaned"
    if level:
        return f"{level} · {entry.cleanup_model}"
    provider = _cleanup_provider(entry, settings)
    return f"{provider} · {entry.cleanup_model}" if provider else entry.cleanup_model


def _cleanup_tooltip(entry: HistoryEntry, settings=None) -> str:
    if not entry.cleanup_model:
        return "Transcript was cleaned (model not recorded)"
    provider = _cleanup_provider(entry, settings)
    model = f"{provider} · {entry.cleanup_model}" if provider else entry.cleanup_model
    level = _cleanup_level_label(entry)
    return f"Transcript cleaned with {model}" + (f" ({level})" if level else "")


def _entry_was_cleaned(entry: HistoryEntry) -> bool:
    """Whether the text shown is AI cleanup's (incl. legacy entries).

    False once the user chose the original back; the chip says so instead.
    """
    return (
        bool(entry.cleanup_model or entry.raw_text)
        and entry_version(entry) != ORIGINAL_VERSION
    )


def _kind_label(entry: HistoryEntry) -> str:
    """"Command", "Transform · Polish", "Walkthrough"..., or "" for a dictation or a file.

    The runtime saves a transform's source name already prefixed
    ("Transform · Polish"); older or synced rows may hold the bare name.
    """
    kind = getattr(entry, "entry_kind", None)
    if kind == FAILED_RECORDING_KIND:
        return "Transcription failed"
    if kind not in LABELLED_KINDS:
        return ""
    return classify_source(getattr(entry, "source_name", None), kind)[1]


def _failed_recording_hint(has_audio: bool) -> str:
    if has_audio:
        return "Audio saved. Retry with the currently selected speech engine."
    return "The saved audio is no longer available."


def _record_sync():
    from services.remote_records.sync import record_sync

    return record_sync


class _RemoteRelay(QObject):
    """Brings host downloads and deletes to the Qt thread for whichever widgets exist then.

    It lives for the session, so a worker thread never holds or emits on a
    card or the sidebar. Holding one let the thread drop the last reference
    and delete the widget off the Qt thread, and emitting on one raced a
    refresh or the window closing; both crash the process. Qt drops a
    deleted widget's connection.
    """

    #: The asking card's token, the recording's path ("" on failure), error.
    audio_ready = pyqtSignal(int, str, str)
    #: The asking sidebar's token, the entry id, error.
    deleted = pyqtSignal(int, str, str)
    loaded = pyqtSignal(int, str, object, str)
    cleared = pyqtSignal(int, str)


_relay: _RemoteRelay | None = None
#: Tokens, unique across cards and sidebars because they share the relay.
_tokens = itertools.count(1)
_UNSET = object()


def _remote_relay() -> _RemoteRelay:
    global _relay
    if _relay is None:
        _relay = _RemoteRelay()
    return _relay


def _history_cleanup_settings() -> dict:
    """Load only the settings keys needed to format cleanup labels."""
    try:
        return settings_manager.load_settings([SettingsKey.TEXT_LLM_PROFILES])
    except Exception:
        logger.debug("Could not load cleanup profile names for History", exc_info=True)
        return {}


def _read_local_history(query: str, limit: int, retry_page: int = 0):
    """This computer's entries, newest first, with preloaded annotations & audio paths."""
    entries = []
    retries = []
    retry_rows = []
    retry_ids = ()
    error = ""
    annotations_by_id: dict = {}
    audio_paths: dict = {}
    settings: dict = {}
    try:
        if query:
            entries = history_manager.search_history(query, limit=limit)
        else:
            retries = history_manager.retry_queue()
            pending = {entry.id for entry in retries}
            entries = [
                entry for entry in history_manager.get_history(limit=limit + len(pending))
                if entry.id not in pending
            ][:limit]
            for entry in retries:
                audio_paths[entry.id] = history_manager.get_recording_path(entry.audio_file or "")
            retry_ids = tuple(entry.id for entry in retries if audio_paths[entry.id])
            size = HistorySidebar.RETRY_PAGE_SIZE
            retry_page = min(retry_page, max(0, (len(retries) - 1) // size))
        start = retry_page * HistorySidebar.RETRY_PAGE_SIZE
        retry_rows = retries[start:start + HistorySidebar.RETRY_PAGE_SIZE]
        shown = _unique_entries([*retry_rows, *entries[:HistorySidebar.MAX_HISTORY_ITEMS]])
        local_ids = [entry.id for entry in shown if is_local_entry(entry)]
        if local_ids:
            annotations_by_id = record_annotations.annotation_summaries_for_kind(
                "transcription", local_ids
            )
        for entry in shown:
            if entry.id not in audio_paths and entry.audio_file and not getattr(entry, "stored_on", None):
                audio_paths[entry.id] = history_manager.get_recording_path(entry.audio_file)
        settings = _history_cleanup_settings()
    except Exception as exc:
        logger.error("Failed to load transcription history: %s", exc, exc_info=True)
        error = str(exc)
    return {
        "entries": entries,
        "retry_rows": retry_rows,
        "retry_count": len(retries),
        "retry_page": retry_page,
        "retry_ids": retry_ids,
        "annotations": annotations_by_id,
        "audio_paths": audio_paths,
        "settings": settings,
    }, error


def _unpack_history(entries) -> tuple[list, str, dict, dict, dict]:
    """The entries as a list, host notice, annotations, audio paths, and cleanup settings."""
    notice = ""
    annotations = {}
    audio_paths = {}
    settings = None
    if isinstance(entries, dict):
        notice = str(entries.get("notice") or "")
        annotations = entries.get("annotations") or {}
        audio_paths = entries.get("audio_paths") or {}
        settings = entries.get("settings")
        entries = entries.get("entries")
    return list(entries or []), notice, annotations, audio_paths, settings


def _unique_entries(entries) -> list:
    """``entries`` without repeated ids, keeping the first of each."""
    # One card per entry: a repeated id would get two cards but one slot
    # in _history_cards, and the extra card would outlive the next refresh.
    shown, seen = [], set()
    for entry in entries:
        if entry.id not in seen:
            seen.add(entry.id)
            shown.append(entry)
    return shown


def _card_fingerprint(entry, settings, annotation=None, *, audio_path=_UNSET) -> dict:
    """What a card shows, so an unchanged entry keeps its card."""
    value = {name: value for name, value in vars(entry).items() if not name.startswith("_")}
    value["cleanup_display"] = _format_cleanup_info(entry, settings)
    value["annotation"] = annotation
    if entry.audio_file and not getattr(entry, "stored_on", None):
        if audio_path is _UNSET:
            value["audio_available"] = bool(history_manager.get_recording_path(entry.audio_file))
        else:
            value["audio_available"] = bool(audio_path)
    return value


def _location_chip(entry) -> tuple[str, str]:
    """``(text, tooltip)`` for where an entry is kept, or empty."""
    stored_on = getattr(entry, "stored_on", None)
    if stored_on:
        return f"On {stored_on}", f"Kept on {stored_on}; opened from there"
    also_on = getattr(entry, "also_on", None)
    if also_on:
        return f"Also on {also_on}", f"Kept here and on {also_on}"
    origin = getattr(entry, "origin_device_name", None)
    if origin:
        return f"From {origin}", f"Kept here for {origin}, a paired computer"
    return "", ""


class _ChipFlow(QWidget):
    """Chips in a line that wraps to another when they don't all fit.

    Eliding them all to share one line cut short chips down to "…" at
    large fonts; wrapping keeps each readable, and only a chip wider than a
    whole line is elided.

    Qt asks a History list's every card for its height many times per
    relayout, so the chips are measured once and re-measured only after an
    event that can change their size.
    """

    SPACING = 6
    #: A chip's updateGeometry posts LayoutRequest here only while this is
    #: visible; Show catches a change made while hidden.
    _REMEASURE = frozenset((
        QEvent.Type.LayoutRequest, QEvent.Type.Show,
        QEvent.Type.FontChange, QEvent.Type.StyleChange,
    ))

    def __init__(self, chips, parent=None):
        super().__init__(parent)
        self._chips = list(chips)
        self._measured: tuple[list[int], int] | None = None
        self._heights: dict[int, int] = {}
        for chip in self._chips:
            chip.setParent(self)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        # Answers hasHeightForWidth in C++; a Python override of it was called
        # thousands of times per History relayout.
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def event(self, event) -> bool:
        if event.type() in self._REMEASURE and self._measured is not None:
            previous, self._measured = self._measured, None
            # Only a real change may invalidate the layouts above: Qt sends
            # these often while a long list is built.
            if self._measure() != previous:
                self._heights.clear()
                self.updateGeometry()
                self._arrange(self.width(), apply=True)
        return super().event(event)

    def _measure(self) -> tuple[list[int], int]:
        """Each chip's width and the shared line height."""
        if self._measured is None:
            for chip in self._chips:
                # The stylesheet sets the font their width is measured in.
                chip.ensurePolished()
            hints = [chip.sizeHint() for chip in self._chips]
            self._measured = (
                [hint.width() for hint in hints],
                max((hint.height() for hint in hints), default=0),
            )
        return self._measured

    def _arrange(self, width: int, apply: bool) -> int:
        widths, line = self._measure()
        x = y = 0
        for chip, natural in zip(self._chips, widths):
            chip_width = min(natural, max(1, width))
            if x and x + chip_width > width:
                x, y = 0, y + line + self.SPACING
            if apply:
                chip.setGeometry(x, y, chip_width, line)
            x += chip_width + self.SPACING
        return y + line

    def heightForWidth(self, width: int) -> int:
        height = self._heights.get(width)
        if height is None:
            if len(self._heights) >= 8:
                self._heights.clear()
            height = self._heights[width] = self._arrange(width, apply=False)
        return height

    def sizeHint(self) -> QSize:
        widths, _line = self._measure()
        width = sum(widths) + self.SPACING * max(0, len(widths) - 1)
        return QSize(width, self.heightForWidth(self.width() or width))

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self._measure()[1])

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange(self.width(), apply=True)


class HistoryItemWidget(QFrame):
    clicked = pyqtSignal(str)
    copy_requested = pyqtSignal(str)
    copy_raw_requested = pyqtSignal(str)
    delete_requested = pyqtSignal(str)
    retranscribe_requested = pyqtSignal(str)
    keep_requested = pyqtSignal(str)
    discard_requested = pyqtSignal(str)
    #: ``(entry_id, version)``: show the original or the AI's version.
    version_requested = pyqtSignal(str, str)
    #: Open the Agent Notes dialog for this entry.
    notes_requested = pyqtSignal(str)

    def __init__(
        self,
        entry: HistoryEntry,
        parent=None,
        *,
        settings=None,
        annotation=None,
        audio_path=_UNSET,
    ):
        super().__init__(parent)
        self.entry = entry
        self.entry_ref = entry_ref(entry)
        self._annotation = annotation
        self._failed_recording = getattr(entry, "entry_kind", None) == FAILED_RECORDING_KIND
        self._settings = settings
        self._cleanup_info = _format_cleanup_info(entry, settings) if _entry_was_cleaned(entry) else ""
        self._audio_path = None
        self.playback = None
        self._stored_on = getattr(entry, "stored_on", None)
        #: Picks this card's downloads off the shared relay.
        self._token = next(_tokens)
        if self._stored_on:
            _remote_relay().audio_ready.connect(self._on_remote_audio_ready)
        if self.entry.audio_file and not self._stored_on:
            if audio_path is _UNSET:
                self._audio_path = history_manager.get_recording_path(self.entry.audio_file)
            else:
                self._audio_path = audio_path
        self.setObjectName("historyItem")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

        self._setup_ui()

    @property
    def _has_audio(self) -> bool:
        if self._stored_on:
            return bool(getattr(self.entry, "remote_audio", False))
        return bool(self._audio_path)

    @property
    def _retranscribe_label(self) -> str:
        return "Retry transcription" if self._failed_recording else "Transcribe again"

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        top_row.setContentsMargins(0, 0, 0, 0)

        if self.entry_ref:
            self.ref_label = QLabel(self.entry_ref)
            self.ref_label.setObjectName("historyEntryRef")
            self.ref_label.setToolTip(f"Reference {self.entry_ref} (usable in MCP/chat)")
            top_row.addWidget(self.ref_label, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            self.ref_label = None

        self.timestamp_label = QLabel(self.entry.formatted_timestamp)
        self.timestamp_label.setObjectName("historyTimestamp")
        apply_scaled_font(self.timestamp_label, 10)
        self.timestamp_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        top_row.addWidget(
            self.timestamp_label, 0, Qt.AlignmentFlag.AlignVCenter
        )

        top_row.addStretch()

        model_badge = QLabel()
        model_badge.setObjectName("historyModelBadge")
        model_badge.setToolTip(self.entry.model)
        model_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        model_badge.setFixedHeight(20)
        # Elide so an unexpected model string can never widen the card beyond
        # the sidebar's fixed-width viewport.
        badge_text = _format_model_name(self.entry.model)
        model_badge.setText(
            model_badge.fontMetrics().elidedText(
                badge_text, Qt.TextElideMode.ElideRight, 120
            )
        )
        model_badge.setMaximumWidth(140)
        top_row.addWidget(model_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addLayout(top_row)

        # What kind of entry, audio size, how AI cleanup changed it, the app it
        # went into and where it is kept share their own row (the top row holds
        # the ref pill, timestamp and model badge), wrapping when they don't fit.
        kind_text = _kind_label(self.entry)
        chips = self._make_chips(kind_text)
        if chips:
            self.chips = _ChipFlow(chips)
            layout.addWidget(self.chips)

        source_name = (getattr(self.entry, "source_name", None) or "").strip()
        title = (getattr(self.entry, "title", None) or "").strip()
        if not kind_text:
            # A rewrite's source is its transform or "Quick Record": the
            # kind chip says it better.
            title = title or source_name
        if title:
            self.title_label = WrappedLabel(title)
            self.title_label.setObjectName("historyTitle")
            apply_scaled_font(self.title_label, 12, QFont.Weight.DemiBold)
            self.title_label.setAlignment(
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
            )
            layout.addWidget(self.title_label)

        # Preview text is already truncated by HistoryEntry.preview_text, so
        # let it size naturally — a hard maxHeight was clipping glyphs mid-line
        # and making the footer button look like it was cutting the text off.
        preview = _failed_recording_hint(self._has_audio) if self._failed_recording else self.entry.preview_text
        self.preview_label = WrappedLabel(preview)
        self.preview_label.setObjectName("historyPreview")
        apply_scaled_font(self.preview_label, 11)
        self.preview_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop
        )
        self.preview_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.preview_label)

        if self._has_audio:
            self._add_audio_footer(layout)
        if self._failed_recording and is_local_entry(self.entry):
            self._add_recovery_actions(layout)

    def _add_recovery_actions(self, layout: QVBoxLayout) -> None:
        actions = QHBoxLayout()
        if getattr(self.entry, "retry_kept", False):
            actions.addWidget(QLabel("Kept in History"))
        else:
            self.keep_button = QPushButton("Keep")
            self.keep_button.setObjectName("historyPlayBtn")
            self.keep_button.setToolTip("Remove from Needs retry and keep in History for manual retry")
            self.keep_button.clicked.connect(self._request_keep)
            actions.addWidget(self.keep_button)
        actions.addStretch()
        self.discard_button = QPushButton("Discard")
        self.discard_button.setObjectName("historyPlayBtn")
        self.discard_button.setToolTip("Delete this History entry and its saved audio")
        self.discard_button.clicked.connect(self._request_discard)
        actions.addWidget(self.discard_button)
        layout.addLayout(actions)

    def _request_keep(self) -> None:
        self.keep_requested.emit(self.entry.id)

    def _request_discard(self) -> None:
        self.discard_requested.emit(self.entry.id)

    def _make_chips(self, kind_text: str) -> list:
        chips = []
        if kind_text:
            self.kind_chip = self._chip("historyKindChip", kind_text)
            chips.append(self.kind_chip)
        if self._has_audio:
            chip_text = (
                format_file_size(self.entry.file_size)
                if self.entry.file_size
                else "Audio"
            )
            audio_chip = self._chip("historyAudioChip", chip_text)
            audio_chip.setToolTip("Recording available — play it or transcribe it again")
            self.audio_chip = audio_chip
            chips.append(audio_chip)
        if _entry_was_cleaned(self.entry):
            self.cleanup_chip = self._chip("historyCleanupChip", f"✦ {self._cleanup_info}")
            self.cleanup_chip.setToolTip(_cleanup_tooltip(self.entry, settings=self._settings))
            chips.append(self.cleanup_chip)
        elif entry_version(self.entry) == ORIGINAL_VERSION:
            self.cleanup_chip = self._chip("historyOriginalChip", "Original")
            self.cleanup_chip.setToolTip("AI edit undone: this is what you said")
            chips.append(self.cleanup_chip)
        app_name = (getattr(self.entry, "app_name", None) or "").strip()
        if app_name:
            self.app_chip = self._chip("historyAppChip", app_name)
            self.app_chip.setToolTip(f"Dictated into {app_name}")
            chips.append(self.app_chip)
        location_text, location_tip = _location_chip(self.entry)
        if location_text:
            self.location_chip = self._chip("historyLocationChip", location_text)
            self.location_chip.setToolTip(location_tip)
            chips.append(self.location_chip)
        if self._annotation is not None and self._annotation.has_content:
            tag_count = len(self._annotation.tags)
            label = f"✦ Note · {tag_count}" if tag_count else "✦ Note"
            note_btn = QPushButton(label)
            note_btn.setObjectName("historyNoteChipBtn")
            apply_scaled_font(note_btn, 9)
            note_btn.setFixedHeight(20)
            note_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            note_btn.setToolTip(self._annotation.tooltip())
            note_btn.clicked.connect(lambda: self.notes_requested.emit(self.entry.id))
            self.note_chip = note_btn
            chips.append(note_btn)
        return chips

    def _add_audio_footer(self, layout: QVBoxLayout) -> None:
        """Play, the time, and Transcribe again, with the playback bar below."""
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.setSpacing(8)

        play_button = QPushButton("Play")
        play_button.setObjectName("historyPlayBtn")
        play_button.setCursor(Qt.CursorShape.PointingHandCursor)
        play_button.setFixedHeight(28)
        self.playback = PlaybackControl(self.entry, play_button, self)
        footer.addWidget(play_button)
        footer.addWidget(self.playback.time_label)
        footer.addStretch()

        self.retranscribe_btn = QPushButton(self._retranscribe_label)
        self.retranscribe_btn.setObjectName("retranscribeBtn")
        self.retranscribe_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.retranscribe_btn.setFixedHeight(28)
        self.retranscribe_btn.setToolTip(
            "Run this recording through the current model "
            "using the current AI cleanup setting"
        )
        self.retranscribe_btn.clicked.connect(self._request_retranscribe)
        footer.addWidget(self.retranscribe_btn)
        layout.addLayout(footer)
        layout.addWidget(self.playback.progress)

    def _chip(self, name: str, text: str) -> ElidingLabel:
        chip = ElidingLabel(text)
        chip.setObjectName(name)
        apply_scaled_font(chip, 9)
        chip.setFixedHeight(20)
        return chip

    def _request_retranscribe(self) -> None:
        """Transcribe the recording again, fetching it first when the host keeps it."""
        if not self._stored_on:
            if self._audio_path:
                self.retranscribe_requested.emit(self._audio_path)
            return
        button = getattr(self, "retranscribe_btn", None)
        if button is not None:
            button.setEnabled(False)
            button.setText(f"Getting it from {self._stored_on}…")
        # Bound here: the worker must not reach back into the card.
        entry_id, token = self.entry.id, self._token
        ready = _remote_relay().audio_ready

        def fetch() -> None:
            try:
                path = _record_sync().audio_for(entry_id)
            except Exception as exc:
                logger.warning("Could not fetch a recording from the host: %s", exc)
                ready.emit(token, "", str(exc) or type(exc).__name__)
                return
            ready.emit(token, path, "")

        threading.Thread(target=fetch, name="history-remote-audio", daemon=True).start()

    def _on_remote_audio_ready(self, token: int, path: str, error: str) -> None:
        if token != self._token:
            return
        button = getattr(self, "retranscribe_btn", None)
        if button is not None:
            button.setEnabled(True)
            button.setText(self._retranscribe_label)
            if error:
                button.setToolTip(f"Couldn't get the recording: {error}")
        if path:
            self.retranscribe_requested.emit(path)

    def _apply_style(self):
        # Card styles are hoisted onto HistorySidebar._apply_style() so each
        # card doesn't trigger per-widget QSS parsing and repolishing.
        pass

    def _show_context_menu(self, pos):
        menu = context_menu(self)

        if self.entry.raw_text:
            copy_shown = menu.addAction("Copy")
            copy_shown.triggered.connect(
                lambda: self.copy_requested.emit(self.entry.id)
            )
            copy_raw = menu.addAction("Copy Original")
            copy_raw.triggered.connect(
                lambda: self.copy_raw_requested.emit(self.entry.id)
            )
        elif not self._failed_recording:
            copy_action = menu.addAction("Copy Text")
            copy_action.triggered.connect(
                lambda: self.copy_requested.emit(self.entry.id)
            )

        if self.entry_ref:
            copy_ref_action = menu.addAction(f"Copy reference ({self.entry_ref})")
            copy_ref_action.triggered.connect(self._copy_ref)

        version = entry_version(self.entry)
        if version and is_local_entry(self.entry):
            if version == AI_VERSION:
                switch = menu.addAction("Undo AI edit")
                target = ORIGINAL_VERSION
            else:
                switch = menu.addAction("Use AI version")
                target = AI_VERSION
            switch.triggered.connect(
                lambda: self.version_requested.emit(self.entry.id, target)
            )

        if self._has_audio:
            retranscribe_action = menu.addAction(self._retranscribe_label)
            retranscribe_action.triggered.connect(self._request_retranscribe)

        if is_local_entry(self.entry):
            notes_label = (
                "Agent Notes…"
                if self._annotation is not None and self._annotation.has_content
                else "Add Agent Note…"
            )
            notes_action = menu.addAction(notes_label)
            notes_action.triggered.connect(lambda: self.notes_requested.emit(self.entry.id))

        # Always listed so the menu keeps its shape, but only live for entries
        # whose recording is still on disk.
        show_in_folder_action = menu.addAction("Show in Folder")
        show_in_folder_action.setEnabled(bool(self._audio_path))
        show_in_folder_action.triggered.connect(self._on_show_in_folder)

        menu.addSeparator()

        delete_action = menu.addAction("Delete")
        delete_action.triggered.connect(
            lambda: self.delete_requested.emit(self.entry.id)
        )

        menu.exec(self.mapToGlobal(pos))

    def _copy_ref(self):
        if not self.entry_ref:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.entry_ref)

    def _on_show_in_folder(self):
        """Reveal this entry's recording; the path can go stale after deletion."""
        if not self._audio_path:
            return
        if not reveal_in_file_manager(self._audio_path):
            logger.warning(
                f"Could not show recording in the file manager: {self._audio_path}"
            )

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.pos())
            if child is not None and isinstance(child, QPushButton):
                super().mousePressEvent(event)
                return
            self.clicked.emit(self.entry.id)
        super().mousePressEvent(event)


class HistorySidebar(QWidget):
    #: The pages it shows: History, or the open tab's own past items.
    HISTORY = "history"
    MEETINGS = "meetings"
    WALKTHROUGHS = "walkthroughs"

    entry_selected = pyqtSignal(str)
    entry_copied = pyqtSignal(str)
    entry_deleted = pyqtSignal(str)
    retranscribe_requested = pyqtSignal(str)
    retry_all_requested = pyqtSignal(object)
    cancel_retries_requested = pyqtSignal()
    past_meeting_selected = pyqtSignal(str)
    past_meeting_read_requested = pyqtSignal(str)
    past_meeting_web_requested = pyqtSignal(str)
    past_meeting_edit_requested = pyqtSignal(str)
    past_meeting_copy_requested = pyqtSignal(str)
    past_meeting_delete_requested = pyqtSignal(str, bool)
    past_meetings_clear_requested = pyqtSignal(bool)
    #: Open Saved Walkthroughs: a capture folder to select, or None for the newest.
    walkthrough_selected = pyqtSignal(object)
    #: The calendar button in either page's header was clicked.
    calendar_requested = pyqtSignal()
    # Emits the sidebar width every animation frame so the owning window can
    # resize in lockstep (keeps the main content area a constant width).
    width_animated = pyqtSignal(int)
    #: History waits this long for the host's entries before showing this
    #: computer's alone; the host's are merged in when they arrive.
    REMOTE_MERGE_WAIT_S = 0.4

    COLLAPSED_WIDTH = 0
    EXPANDED_WIDTH = config.MAIN_WINDOW_HISTORY_SIDEBAR_WIDTH
    # Cap rendered history widgets; search still filters the full history.
    MAX_HISTORY_ITEMS = 100
    RETRY_PAGE_SIZE = 3

    def __init__(self, parent=None):
        super().__init__(parent)
        self._is_expanded = False
        self._current_width = self.COLLAPSED_WIDTH
        self._refresh_pending = True
        self._page = self.HISTORY
        #: The Walkthroughs page, made the first time it shows.
        self.walkthroughs_content_widget = None
        self._selected_walkthrough = None
        self._history_load_generation = 0
        self._history_cards = {}
        self._retry_cards = {}
        self._retry_page = 0
        self._retry_ids = ()
        self._retrying = False
        self._history_cancel = threading.Event()
        self._history_closed = threading.Event()
        self.destroyed.connect(self._history_closed.set)
        #: Host-kept entries shown now, by id, for opening, copying, deleting.
        self._remote_entries = {}
        #: Entries kept here and copied to the host: id -> the host's name.
        self._also_on = {}
        #: Picks this sidebar's deletes off the shared relay.
        self._token = next(_tokens)

        self._setup_ui()
        self._setup_meetings_ui()
        self._apply_style()
        _remote_relay().deleted.connect(self._on_remote_deleted)
        _remote_relay().loaded.connect(self._apply_history_results)
        _remote_relay().cleared.connect(self._on_history_cleared)

        self.setMinimumWidth(self.COLLAPSED_WIDTH)
        self.setMaximumWidth(self.COLLAPSED_WIDTH)

    def _setup_ui(self):
        self.setObjectName("historySidebar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        # Fixed-width content pinned manually in resizeEvent (no layout on
        # self). Children are clipped to the parent rect, so animating the
        # sidebar width reveals the content without re-laying it out.
        self.content_widget = QWidget(self)
        self.content_widget.setObjectName("sidebarContent")
        self.content_widget.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.content_widget.setFixedWidth(self.EXPANDED_WIDTH)

        content_layout = QVBoxLayout(self.content_widget)
        content_layout.setContentsMargins(16, 16, 16, 16)
        content_layout.setSpacing(12)

        header_layout = QHBoxLayout()
        header_layout.setSpacing(8)

        self.menu_btn = QPushButton("☰")
        self.menu_btn.setObjectName("sidebarMenuBtn")
        self.menu_btn.setFixedSize(28, 28)
        self.menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.menu_btn.clicked.connect(self._show_header_menu)
        header_layout.addWidget(self.menu_btn)

        self.header_label = QLabel("History")
        self.header_label.setObjectName("sidebarHeader")
        apply_scaled_font(self.header_label, 16, QFont.Weight.Bold)
        header_layout.addWidget(self.header_label)

        header_layout.addStretch()

        self.calendar_btn = CalendarGlyphButton()
        cal_key = QKeySequence("Ctrl+Shift+D").toString(
            QKeySequence.SequenceFormat.NativeText
        )
        self.calendar_btn.setToolTip(f"See history on a calendar ({cal_key})")
        self.calendar_btn.clicked.connect(self.calendar_requested.emit)
        header_layout.addWidget(self.calendar_btn)

        content_layout.addLayout(header_layout)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("historySearchInput")
        self.search_input.setPlaceholderText("Search history...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setMinimumHeight(32)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        content_layout.addWidget(self.search_input)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self._load_history)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setObjectName("historyScrollArea")

        scroll_content = QWidget()
        # Ignored horizontal policy makes the scroll area size the content to
        # the viewport width even if a child's minimum hint is wider (e.g. an
        # unbreakable URL in a preview) — overflow clips inside its own card
        # instead of pushing the whole panel past the sidebar edge.
        scroll_content.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        scroll_layout = QVBoxLayout(scroll_content)
        scroll_layout.setContentsMargins(0, 0, 6, 0)
        scroll_layout.setSpacing(12)
        scroll_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        self._setup_retry_group(scroll_layout)

        # The panel title already says History; this line only counts the
        # cards, and hides while there are none.
        self.history_header = QLabel("")
        self.history_header.setObjectName("sectionHeader")
        self.history_header.hide()
        apply_scaled_font(self.history_header, 11, QFont.Weight.DemiBold)
        self.history_header.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed,
        )
        scroll_layout.addWidget(self.history_header)

        self.history_list_layout = QVBoxLayout()
        self.history_list_layout.setSpacing(12)
        scroll_layout.addLayout(self.history_list_layout)

        self.scroll_area.setWidget(scroll_content)
        content_layout.addWidget(self.scroll_area, stretch=1)

        # Single animation drives both the sidebar width and (via
        # width_animated) the window width — shared timing with the other
        # collapsible sections in the app.
        self.animation = QPropertyAnimation(self, b"sidebarWidth")
        self.animation.setDuration(SECTION_COLLAPSE_DURATION_MS)
        self.animation.setEasingCurve(SECTION_COLLAPSE_EASING)
        self.animation.finished.connect(self._on_animation_finished)

    def _setup_retry_group(self, layout: QVBoxLayout) -> None:
        self.retry_group = QWidget()
        self.retry_group.hide()
        section = QVBoxLayout(self.retry_group)
        section.setContentsMargins(0, 0, 0, 0)
        section.setSpacing(10)
        header = QHBoxLayout()
        self.retry_header = QLabel()
        self.retry_header.setObjectName("sectionHeader")
        header.addWidget(self.retry_header, 1)
        self.retry_all_button = QPushButton()
        self.retry_all_button.setObjectName("retranscribeBtn")
        self.retry_all_button.clicked.connect(self._retry_all)
        header.addWidget(self.retry_all_button)
        section.addLayout(header)
        self.retry_list_layout = QVBoxLayout()
        self.retry_list_layout.setSpacing(10)
        section.addLayout(self.retry_list_layout)
        pages = QHBoxLayout()
        self.previous_retries = QPushButton("Previous")
        self.next_retries = QPushButton("Next")
        self.previous_retries.clicked.connect(self._previous_retry_page)
        self.next_retries.clicked.connect(self._next_retry_page)
        for button in (self.previous_retries, self.next_retries):
            button.setObjectName("historyPlayBtn")
            pages.addWidget(button)
        section.addLayout(pages)
        layout.addWidget(self.retry_group)
        self.set_retry_progress(0, 0)

    def _change_retry_page(self, delta: int) -> None:
        self._retry_page = max(0, self._retry_page + delta)
        self.refresh()
        self.scroll_area.verticalScrollBar().setValue(0)

    def _next_retry_page(self) -> None:
        self._change_retry_page(1)

    def _previous_retry_page(self) -> None:
        self._change_retry_page(-1)

    def _retry_all(self) -> None:
        if self._retrying:
            self.cancel_retries_requested.emit()
        elif self._retry_ids:
            history_playback.stop_all()
            self.retry_all_requested.emit(self._retry_ids)

    def set_retry_progress(self, position: int, total: int) -> None:
        self._retrying = bool(total)
        self.retry_all_button.setEnabled(self._retrying or bool(self._retry_ids))
        self.retry_all_button.setText(f"Cancel {position}/{total}" if total else "Retry all")
        self.retry_all_button.setToolTip(
            "Stop retrying and keep the remaining recordings" if total else
            "Retry all available recordings on every page with the current speech engine and cleanup settings"
        )

    def _setup_meetings_ui(self):
        self.meetings_content_widget = PastMeetingsPanel(self)
        self.meetings_content_widget.setFixedWidth(self.EXPANDED_WIDTH)
        self.meetings_content_widget.meeting_selected.connect(
            self.past_meeting_selected.emit
        )
        self.meetings_content_widget.read_meeting_requested.connect(
            self.past_meeting_read_requested.emit
        )
        self.meetings_content_widget.open_web_requested.connect(
            self.past_meeting_web_requested.emit
        )
        self.meetings_content_widget.edit_meeting_requested.connect(
            self.past_meeting_edit_requested.emit
        )
        self.meetings_content_widget.copy_transcript_requested.connect(
            self.past_meeting_copy_requested.emit
        )
        self.meetings_content_widget.delete_meeting_requested.connect(
            self.past_meeting_delete_requested.emit
        )
        self.meetings_content_widget.clear_meetings_requested.connect(
            self.past_meetings_clear_requested.emit
        )
        self.meetings_content_widget.calendar_requested.connect(
            self.calendar_requested.emit
        )
        self.meetings_content_widget.hide()

    def set_selected_past_meeting(self, meeting_id: str | None) -> None:
        """Highlight the Past Meetings tile that matches the leftover card."""
        self.meetings_content_widget.set_selected_meeting_id(meeting_id)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        geometry = (0, 0, self.EXPANDED_WIDTH, self.height())
        self.content_widget.setGeometry(*geometry)
        if hasattr(self, "meetings_content_widget"):
            self.meetings_content_widget.setGeometry(*geometry)
        if self.walkthroughs_content_widget is not None:
            self.walkthroughs_content_widget.setGeometry(*geometry)

    def _get_sidebar_width(self):
        return self._current_width

    def _set_sidebar_width(self, width):
        self._current_width = int(width)
        self.setMinimumWidth(self._current_width)
        self.setMaximumWidth(self._current_width)
        self.width_animated.emit(self._current_width)

    sidebarWidth = pyqtProperty(int, _get_sidebar_width, _set_sidebar_width)

    def _on_animation_finished(self):
        target = self.EXPANDED_WIDTH if self._is_expanded else self.COLLAPSED_WIDTH
        self.setMinimumWidth(target)
        self.setMaximumWidth(target)

    def _apply_style(self):
        self.setStyleSheet("""
            QWidget#historySidebar {
                background-color: @bg;
            }
            QWidget#sidebarContent {
                background-color: @bg;
                border-left: 1px solid rgba(@overlay-rgb, 0.08);
            }
            QLabel#sidebarHeader {
                color: @text-heading;
                font-weight: 700;
            }
            QLabel#sectionHeader {
                color: @text-secondary-strong;
                padding-top: 4px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#sidebarMenuBtn {
                background-color: transparent;
                color: @text-secondary;
                border: none;
                border-radius: 14px;
                padding: 0px;
                font-size: 15px;
            }
            QPushButton#sidebarMenuBtn:hover {
                background-color: rgba(@overlay-rgb, 0.1);
                color: @text-heading;
            }
            QLineEdit#historySearchInput {
                background-color: rgba(@surface-rgb, 0.8);
                color: @text;
                border: 1px solid rgba(@overlay-rgb, 0.08);
                border-radius: 8px;
                padding: 4px 10px;
                font-size: 12px;
            }
            QLineEdit#historySearchInput:focus {
                border: 1px solid @accent;
                background-color: rgba(@surface-rgb, 1.0);
            }
            QLineEdit#historySearchInput::placeholder {
                color: @text-muted;
            }
            QFrame#historyItem {
                background-color: rgba(@surface-rgb, 0.5);
                border-radius: 12px;
                border: 1px solid rgba(@overlay-rgb, 0.05);
            }
            QFrame#historyItem:hover {
                background-color: rgba(@surface-hover-rgb, 0.6);
                border: 1px solid rgba(@accent-rgb, 0.35);
            }
            QLabel#historyEntryRef {
                color: @accent-soft;
                background-color: rgba(@accent-rgb, 0.12);
                border: 1px solid @accent-tint-border;
                border-radius: 5px;
                padding: 0px 5px;
                font-size: 11px;
                font-weight: 700;
            }
            QLabel#historyTimestamp {
                color: @text-secondary-strong;
                background-color: transparent;
            }
            QLabel#historyAudioChip {
                background-color: rgba(@overlay-rgb, 0.06);
                color: @text-tertiary;
                border: 1px solid rgba(@overlay-rgb, 0.08);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 500;
            }
            QLabel#historyLocationChip {
                background-color: rgba(@success-rgb, 0.10);
                color: @success-text;
                border: 1px solid rgba(@success-rgb, 0.24);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QLabel#historyModelBadge {
                background-color: rgba(@accent-rgb, 0.14);
                color: @accent-soft;
                border: 1px solid rgba(@accent-rgb, 0.25);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QLabel#historyCleanupChip {
                background-color: rgba(@purple-rgb, 0.12);
                color: @purple-text;
                border: 1px solid rgba(@purple-rgb, 0.25);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QPushButton#historyNoteChipBtn {
                background-color: rgba(@purple-rgb, 0.14);
                color: @purple-text;
                border: 1px solid rgba(@purple-rgb, 0.30);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QPushButton#historyNoteChipBtn:hover {
                background-color: rgba(@purple-rgb, 0.24);
                border: 1px solid rgba(@purple-rgb, 0.48);
            }
            QLabel#historyOriginalChip,
            QLabel#historyAppChip {
                background-color: rgba(@overlay-rgb, 0.06);
                color: @text-secondary-strong;
                border: 1px solid rgba(@overlay-rgb, 0.10);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QLabel#historyKindChip {
                background-color: rgba(@warning-rgb, 0.12);
                color: @warning-text;
                border: 1px solid rgba(@warning-rgb, 0.28);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QPushButton#historyPlayBtn {
                background-color: rgba(@overlay-rgb, 0.06);
                color: @text-body;
                border: 1px solid rgba(@overlay-rgb, 0.10);
                border-radius: 7px;
                padding: 4px 12px 4px 8px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#historyPlayBtn:hover {
                background-color: rgba(@accent-rgb, 0.14);
                border: 1px solid rgba(@accent-rgb, 0.35);
            }
            QPushButton#historyPlayBtn:disabled {
                color: @text-muted;
            }
            QLabel#historyPlayTime {
                color: @text-tertiary;
                background-color: transparent;
                font-size: 10px;
            }
            QLabel#historyTitle {
                color: @text;
                background-color: transparent;
            }
            QLabel#historyPreview {
                color: @text-body;
                background-color: transparent;
            }
            QPushButton#retranscribeBtn {
                background-color: rgba(@success-rgb, 0.12);
                color: @success-text-strong;
                border: 1px solid rgba(@success-rgb, 0.28);
                border-radius: 7px;
                padding: 4px 12px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#retranscribeBtn:hover {
                background-color: rgba(@success-rgb, 0.22);
                border: 1px solid rgba(@success-rgb, 0.45);
            }
            QPushButton#retranscribeBtn:pressed {
                background-color: rgba(@success-rgb, 0.32);
            }
            QScrollArea#historyScrollArea {
                background-color: transparent;
                border: none;
            }
            QScrollArea#historyScrollArea > QWidget > QWidget {
                background-color: transparent;
            }
            QScrollArea#historyScrollArea QScrollBar:vertical {
                background: transparent;
                width: 8px;
                margin: 0px;
            }
            QScrollArea#historyScrollArea QScrollBar::handle:vertical {
                background: rgba(@overlay-rgb, 0.15);
                border-radius: 4px;
                min-height: 30px;
            }
            QScrollArea#historyScrollArea QScrollBar::handle:vertical:hover {
                background: rgba(@overlay-rgb, 0.3);
            }
            QScrollArea#historyScrollArea QScrollBar::add-line:vertical,
            QScrollArea#historyScrollArea QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollArea#historyScrollArea QScrollBar::add-page:vertical,
            QScrollArea#historyScrollArea QScrollBar::sub-page:vertical {
                background: transparent;
            }
        """)

    def expand(self):
        if self._is_expanded:
            return

        self._is_expanded = True

        # Populate BEFORE animating so the first open reveals fully rendered
        # content instead of popping it in after the animation.
        if self._refresh_pending:
            self.refresh()
            self.content_widget.ensurePolished()
            layout = self.content_widget.layout()
            if layout is not None:
                layout.activate()

        self.animation.stop()
        self.animation.setStartValue(self._current_width)
        self.animation.setEndValue(self.EXPANDED_WIDTH)
        self.animation.start()

        logger.debug("Sidebar expanding")

    def collapse(self):
        if not self._is_expanded:
            return

        self._is_expanded = False
        # The cards' Stop buttons are about to go out of reach.
        history_playback.stop_all()

        self.animation.stop()
        self.animation.setStartValue(self._current_width)
        self.animation.setEndValue(self.COLLAPSED_WIDTH)
        self.animation.start()

        logger.debug("Sidebar collapsing")

    def toggle(self):
        if self._is_expanded:
            self.collapse()
        else:
            self.expand()

    @property
    def page(self) -> str:
        return self._page

    def set_page(self, page: str) -> None:
        """Show History, Past Meetings or Walkthroughs."""
        if page == self._page:
            return
        self._page = page
        if page != self.HISTORY:
            history_playback.stop_all()
        if page == self.WALKTHROUGHS and self.walkthroughs_content_widget is None:
            self._setup_walkthroughs_ui()
        self.content_widget.setVisible(page == self.HISTORY)
        self.meetings_content_widget.setVisible(page == self.MEETINGS)
        if self.walkthroughs_content_widget is not None:
            self.walkthroughs_content_widget.setVisible(page == self.WALKTHROUGHS)
        self._refresh_pending = True
        if self._is_expanded:
            self.refresh()

    def _setup_walkthroughs_ui(self) -> None:
        from ui_qt.widgets.past_walkthroughs import PastWalkthroughsPanel

        panel = self.walkthroughs_content_widget = PastWalkthroughsPanel(self)
        panel.setFixedWidth(self.EXPANDED_WIDTH)
        panel.setGeometry(0, 0, self.EXPANDED_WIDTH, self.height())
        panel.walkthrough_selected.connect(self.walkthrough_selected)
        panel.set_selected_folder(self._selected_walkthrough)

    def set_selected_walkthrough(self, folder) -> None:
        self._selected_walkthrough = folder
        if self.walkthroughs_content_widget is not None:
            self.walkthroughs_content_widget.set_selected_folder(folder)

    @property
    def is_expanded(self) -> bool:
        return self._is_expanded

    def refresh(self):
        """Refresh the active sidebar page (deferred while collapsed)."""
        if not self._is_expanded:
            self._refresh_pending = True
            return

        self._refresh_pending = False
        if self._page == self.MEETINGS:
            self.meetings_content_widget.refresh()
        elif self._page == self.WALKTHROUGHS:
            self.walkthroughs_content_widget.refresh()
        else:
            self._load_history()

    @staticmethod
    def _clear_layout(layout: QVBoxLayout):
        while layout.count():
            widget = layout.takeAt(0).widget()
            if widget is not None:
                # Gone now, not at the next event-loop pass: a card left
                # showing until then reads as one more entry than the header.
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def _make_empty_label(self, message: str) -> QLabel:
        label = QLabel(message)
        label.setStyleSheet("color: @text-muted; font-size: 12px; padding: 8px 0px;")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return label

    def _on_search_text_changed(self, text: str):
        # Invalidate an in-flight result immediately; the debounced replacement
        # query starts after the user pauses typing.
        self._history_load_generation = next(_tokens)
        self._history_cancel.set()
        self._search_timer.start()

    def _load_history(self):
        query = self.search_input.text().strip().lower()
        self._history_load_generation = generation = next(_tokens)
        self._history_cancel.set()
        canceled = threading.Event()
        self._history_cancel = canceled
        loaded = _remote_relay().loaded
        closed = self._history_closed
        if self.history_list_layout.count() == 0:
            self.history_list_layout.addWidget(
                self._make_empty_label("Loading history…")
            )

        limit = self.MAX_HISTORY_ITEMS + 1
        retry_page = self._retry_page
        # Bound here: the worker must not reach back into the sidebar.
        start_remote_listing = self._start_remote_listing
        merge_wait_s = self.REMOTE_MERGE_WAIT_S

        def load() -> None:
            payload, error = _read_local_history(query, limit, retry_page)
            if canceled.is_set() or closed.is_set():
                return
            if error:
                loaded.emit(generation, query, payload, error)
                return
            local_entries = payload["entries"]
            remote = start_remote_listing(query, limit, local_entries)
            if remote is None:
                loaded.emit(generation, query, payload, "")
                return
            done, merged = remote
            if not done.wait(merge_wait_s):
                # Show this computer's entries now rather than wait on the host.
                loaded.emit(generation, query, payload, "")
                while not done.wait(0.1):
                    if canceled.is_set() or closed.is_set():
                        return
            if not (canceled.is_set() or closed.is_set()):
                combined_payload = {**payload, **merged()}
                loaded.emit(generation, query, combined_payload, "")

        threading.Thread(
            target=load,
            name="history-sidebar-load",
            daemon=True,
        ).start()

    @staticmethod
    def _start_remote_listing(query: str, limit: int, entries):
        """Ask the host for this computer's entries it keeps, on another thread.

        Returns ``(done, merged)``: ``merged()`` is ``entries`` with the
        host's merged in by time, copies kept on both marked, and a note row
        when the host couldn't be asked. None when there's nothing to ask.
        """
        try:
            records = _record_sync()
            if not records.listing_wanted("dictation"):
                return None
        except Exception:
            logger.debug("Record sync unavailable for History", exc_info=True)
            return None
        done = threading.Event()
        result = {"items": [], "notice": "", "copies": set()}

        def fetch() -> None:
            try:
                result["copies"] = records.copies_on_host("dictation", [e.id for e in entries])
                result["items"] = records.list_remote("dictation", query, limit)
            except Exception as exc:
                logger.warning("Could not list host-kept History entries: %s", exc)
                result["notice"] = str(exc) or type(exc).__name__
            finally:
                done.set()

        threading.Thread(target=fetch, name="history-remote-load", daemon=True).start()

        def merged():
            local_ids = {entry.id for entry in entries}
            host = ""
            for item in result["items"]:
                host = item.get("stored_on") or host
            try:
                host = host or records.status().host_name
            except Exception:
                logger.debug("Could not read the host's name for History", exc_info=True)
            local = []
            for entry in entries:
                if entry.id in result["copies"]:
                    entry = copy(entry)
                    entry.also_on = host or "the host"
                local.append(entry)
            remote = [remote_history_entry(item) for item in result["items"]
                      if item.get("id") not in local_ids]
            combined = sorted([*local, *remote], key=lambda e: e.timestamp or "", reverse=True)
            return {"entries": combined[:limit], "notice": result["notice"]}

        return done, merged

    def _apply_history_results(
        self,
        generation: int,
        query: str,
        entries,
        error: str,
    ) -> None:
        if generation != self._history_load_generation:
            return
        if error:
            self._show_history_message("History could not be loaded")
            return

        payload = entries if isinstance(entries, dict) else {}
        entries, notice, annotations_by_id, audio_paths, settings = _unpack_history(entries)
        self._remote_entries = {
            entry.id: entry for entry in entries if getattr(entry, "stored_on", None)
        }
        self._also_on = {
            entry.id: entry.also_on for entry in entries if getattr(entry, "also_on", None)
        }
        has_more = len(entries) > self.MAX_HISTORY_ITEMS
        shown = _unique_entries(entries[:self.MAX_HISTORY_ITEMS])

        retries = payload.get("retry_rows", [])
        if not shown and not retries:
            self._show_history_message("No matching entries" if query else "No history yet")
            if notice:
                self._add_remote_notice(notice)
            return

        if settings is None:
            settings = _history_cleanup_settings()

        def make_card(entry):
            return self._create_card(
                entry, settings, annotation=annotations_by_id.get(entry.id),
                audio_path=audio_paths.get(entry.id, _UNSET),
            )

        def fingerprint(entry):
            return _card_fingerprint(
                entry, settings, annotation=annotations_by_id.get(entry.id),
                audio_path=audio_paths.get(entry.id, _UNSET),
            )

        self._retry_cards = reconcile_cards(
            self.retry_list_layout, retries, self._retry_cards, make_card, fingerprint
        )
        self._retry_ids = payload.get("retry_ids", ())
        self._retry_page = payload.get("retry_page", 0)
        count = payload.get("retry_count", 0)
        start = self._retry_page * self.RETRY_PAGE_SIZE
        end = start + len(retries)
        pages = count > self.RETRY_PAGE_SIZE
        self.retry_header.setText(
            f"Needs retry ({start + 1}–{end} of {count})" if pages else f"Needs retry ({count})"
        )
        self.previous_retries.setVisible(pages)
        self.previous_retries.setEnabled(start > 0)
        self.next_retries.setVisible(pages)
        self.next_retries.setEnabled(end < count)
        self.retry_all_button.setEnabled(self._retrying or bool(self._retry_ids))
        self.retry_group.setVisible(bool(retries))
        self._history_cards = reconcile_cards(
            self.history_list_layout, shown, self._history_cards, make_card, fingerprint
        )
        # Counted from the cards on screen, after they are built: set first,
        # a card that failed to build left the new count over the old list.
        rendered = self.rendered_card_count()
        self.history_header.setText(
            f"{rendered}{'+' if has_more else ''} "
            f"{'entry' if rendered == 1 and not has_more else 'entries'}"
        )
        self.history_header.setVisible(bool(rendered))
        if notice:
            self._add_remote_notice(notice)
        if has_more:
            self.history_list_layout.addWidget(
                self._make_empty_label(
                    f"Showing the first {len(shown)} matches — refine your search "
                    "to find older entries"
                )
            )

    def _show_history_message(self, message: str) -> None:
        """Replace the list with one line, such as why it is empty."""
        self._clear_layout(self.retry_list_layout)
        self._retry_cards = {}
        self._retry_ids = ()
        self.retry_group.hide()
        self._clear_layout(self.history_list_layout)
        self._history_cards = {}
        self.history_header.setText("")
        self.history_header.hide()
        self.history_list_layout.addWidget(self._make_empty_label(message))

    def _create_card(
        self, entry, settings, *, annotation=None, audio_path=_UNSET
    ) -> HistoryItemWidget:
        item = HistoryItemWidget(
            entry, settings=settings, annotation=annotation, audio_path=audio_path
        )
        replaced = self._history_cards.get(entry.id) or self._retry_cards.get(entry.id)
        old_playback = replaced[1].playback if replaced is not None else None
        if item.playback is not None and old_playback is not None:
            item.playback.take_over(old_playback)
        item.clicked.connect(self._on_entry_clicked)
        item.copy_requested.connect(self._on_copy_requested)
        item.copy_raw_requested.connect(self._on_copy_raw_requested)
        item.delete_requested.connect(self._on_delete_requested)
        item.retranscribe_requested.connect(self.retranscribe_requested.emit)
        item.keep_requested.connect(self._keep_recording)
        item.discard_requested.connect(self._discard_recording)
        item.version_requested.connect(self._on_version_requested)
        item.notes_requested.connect(self._on_notes_requested)
        return item

    def _on_notes_requested(self, entry_id: str) -> None:
        entry = self.entry_for(entry_id)
        if not entry or not is_local_entry(entry):
            return
        from ui_qt.dialogs.record_notes_dialog import RecordNotesDialog

        title = (
            getattr(entry, "title", None)
            or getattr(entry, "source_name", None)
            or entry.formatted_timestamp
        )
        ref = entry_ref(entry)
        heading = f"{ref} · {title}" if ref else title
        dialog = RecordNotesDialog(
            "transcription",
            entry.id,
            record_title=heading,
            parent=self.window(),
        )
        try:
            dialog.exec()
            if dialog.changed:
                self.refresh()
        finally:
            dialog.deleteLater()

    def _add_remote_notice(self, notice: str) -> None:
        """Say above the list why the host's entries are missing."""
        note = self._make_empty_label(
            f"{notice} Entries kept there show when it is."
            if "reachable" in notice else notice
        )
        note.setObjectName("historyRemoteNotice")
        note.setWordWrap(True)
        self.history_list_layout.insertWidget(0, note)

    def rendered_card_count(self) -> int:
        """How many entry cards the list holds, each counted once."""
        layout = self.history_list_layout
        return len({
            widget for widget in (layout.itemAt(i).widget() for i in range(layout.count()))
            if isinstance(widget, HistoryItemWidget)
        })

    def entry_for(self, entry_id: str):
        """This computer's entry, or a host-kept one this list is showing."""
        return history_manager.get_entry_by_id(entry_id) or self._remote_entries.get(entry_id)

    def _on_entry_clicked(self, entry_id: str):
        entry = self.entry_for(entry_id)
        if entry:
            self.entry_selected.emit(entry_id)
            logger.debug(f"Entry selected: {entry_id[:8]}...")

    def _on_copy_requested(self, entry_id: str):
        entry = self.entry_for(entry_id)
        if entry:
            try:
                clipboard = QApplication.clipboard()
                clipboard.setText(entry.text)
                self.entry_copied.emit(entry_id)
                logger.info(f"Copied entry to clipboard: {entry_id[:8]}...")
            except Exception as e:
                logger.error(f"Failed to copy to clipboard: {e}", exc_info=True)

    def _on_copy_raw_requested(self, entry_id: str):
        entry = self.entry_for(entry_id)
        if entry and entry.raw_text:
            try:
                clipboard = QApplication.clipboard()
                clipboard.setText(entry.raw_text)
                self.entry_copied.emit(entry_id)
                logger.info(f"Copied raw entry to clipboard: {entry_id[:8]}...")
            except Exception as e:
                logger.error(f"Failed to copy raw text to clipboard: {e}", exc_info=True)

    def _on_version_requested(self, entry_id: str, version: str) -> None:
        if history_manager.use_version(entry_id, version) is not None:
            self.refresh()

    def _keep_recording(self, entry_id: str) -> None:
        try:
            if not history_manager.keep_failed_recording(entry_id):
                QMessageBox.warning(self, "Keep recording", "This recording is no longer queued.")
        except Exception as exc:
            QMessageBox.warning(self, "Keep recording", format_action_error("Could not keep recording", exc))
        self.refresh()

    def _discard_recording(self, entry_id: str) -> None:
        reply = QMessageBox.warning(
            self,
            "Discard recording",
            "Permanently delete this History entry and its saved audio? "
            "This may be the only copy. You won't be able to retry it.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        history_playback.stop_all()
        try:
            if history_manager.discard_failed_recording(entry_id):
                self.entry_deleted.emit(entry_id)
            else:
                QMessageBox.warning(self, "Discard recording", "This recording could not be discarded.")
        except Exception as exc:
            QMessageBox.warning(self, "Discard recording", format_action_error("Could not discard recording", exc))
        self.refresh()

    def _on_delete_requested(self, entry_id: str):
        delete_audio_file = False
        should_confirm = self._delete_confirmation_wanted()

        remote = self._remote_entries.get(entry_id)
        card = self._retry_cards.get(entry_id) or self._history_cards.get(entry_id)
        if card and card[1]._failed_recording and is_local_entry(card[1].entry):
            self._discard_recording(entry_id)
            return
        also_on = self._also_on.get(entry_id)
        if should_confirm is not False:
            delete_audio_file = self._confirm_delete(entry_id, remote, also_on)
            if delete_audio_file is None:
                return

        if remote is not None:
            self.delete_remote_entry(entry_id)
            return
        history_playback.stop_all()
        if history_manager.delete_entry(
            entry_id,
            delete_audio_file=delete_audio_file,
        ):
            self.entry_deleted.emit(entry_id)
            self.refresh()  # Refresh the list
            logger.info(f"Deleted entry: {entry_id[:8]}...")

    @staticmethod
    def _delete_confirmation_wanted():
        try:
            return SettingsKey.CONFIRM_HISTORY_ENTRY_DELETE.read(
                settings_manager.load_all_settings())
        except Exception as exc:
            logger.warning("Failed to load history deletion preference: %s", exc, exc_info=True)
            return True

    def _confirm_delete(self, entry_id: str, remote, also_on) -> bool | None:
        """Ask before deleting; returns whether to delete the audio too, or None to keep the entry."""
        confirmation = QMessageBox(self)
        confirmation.setIcon(QMessageBox.Icon.Warning)
        confirmation.setWindowTitle("Delete History Entry")
        if remote is not None:
            confirmation.setText(f"Delete this transcription from {remote.stored_on}?")
            confirmation.setInformativeText(
                "Its recording there is deleted too. This cannot be undone."
            )
        else:
            confirmation.setText("Delete this transcription from history?")
            confirmation.setInformativeText(
                f"This cannot be undone. Its copy on {also_on} is deleted too."
                if also_on else "This cannot be undone."
            )
        confirmation.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        confirmation.setDefaultButton(QMessageBox.StandardButton.No)

        audio_choice = self._add_audio_choice(confirmation, entry_id, remote)

        dont_ask_again = QCheckBox("Don't ask me again", confirmation)
        confirmation.setCheckBox(dont_ask_again)

        if confirmation.exec() != QMessageBox.StandardButton.Yes:
            return None

        delete_audio_file = bool(
            audio_choice is not None and audio_choice.currentData()
        )
        if dont_ask_again.isChecked():
            try:
                settings_manager.save_setting(
                    SettingsKey.CONFIRM_HISTORY_ENTRY_DELETE,
                    False,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to save history deletion preference: %s",
                    exc,
                    exc_info=True,
                )
        return delete_audio_file

    @staticmethod
    def _add_audio_choice(confirmation: QMessageBox, entry_id: str, remote):
        """Offer to delete a local entry's saved recording; None when it has none."""
        audio_choice = None
        entry = None if remote is not None else history_manager.get_entry_by_id(entry_id)
        audio_path = (
            history_manager.get_recording_path(entry.audio_file)
            if entry and entry.audio_file
            else None
        )
        if audio_path:
            audio_label = QLabel("Delete saved audio file too?", confirmation)
            audio_choice = QComboBox(confirmation)
            audio_choice.addItem("No — keep the audio file", False)
            audio_choice.addItem("Yes — permanently delete it", True)
            audio_choice.setToolTip(
                "Choose whether the recording attached to this transcript "
                "should also be deleted"
            )

            message_layout = confirmation.layout()
            if isinstance(message_layout, QGridLayout):
                row = message_layout.rowCount()
                columns = max(1, message_layout.columnCount())
                message_layout.addWidget(audio_label, row, 0, 1, columns)
                message_layout.addWidget(
                    audio_choice,
                    row + 1,
                    0,
                    1,
                    columns,
                )
        return audio_choice

    def delete_remote_entry(self, entry_id: str) -> None:
        """Delete a host-kept entry there, off the UI thread."""
        history_playback.stop_all()
        # Bound here: the worker must not reach back into the sidebar.
        token, deleted = self._token, _remote_relay().deleted

        def work() -> None:
            try:
                _record_sync().delete_remote("dictation", entry_id)
            except Exception as exc:
                logger.warning("Could not delete a host-kept entry: %s", exc)
                deleted.emit(token, entry_id, str(exc) or type(exc).__name__)
                return
            history_manager.forget_dictation(entry_id)
            deleted.emit(token, entry_id, "")

        threading.Thread(target=work, name="history-remote-delete", daemon=True).start()

    def _on_remote_deleted(self, token: int, entry_id: str, error: str) -> None:
        if token != self._token:
            return
        if error:
            QMessageBox.warning(
                self,
                "Delete History Entry",
                format_action_error("The entry couldn't be deleted", error),
            )
            return
        self._remote_entries.pop(entry_id, None)
        self.entry_deleted.emit(entry_id)
        self.refresh()
        logger.info(f"Deleted host-kept entry: {entry_id[:8]}...")

    def _host_clear_note(self) -> str:
        """What a clear here also deletes on the paired host, if anything."""
        try:
            records = _record_sync()
            if not records.listing_wanted("dictation"):
                return ""
            host = records.status().host_name or "the host"
        except Exception:
            logger.debug("Record sync unavailable; no host note for clearing History", exc_info=True)
            return ""
        return f"\n\nThis computer's entries on {host} are deleted too."

    def _show_header_menu(self):
        menu = context_menu(self)

        export_action = menu.addAction("Export history…")
        export_action.triggered.connect(self._on_export_history)

        open_folder_action = menu.addAction("Open recordings folder")
        open_folder_action.triggered.connect(self._on_open_recordings_folder)

        menu.addSeparator()

        clear_action = menu.addAction("Clear history")
        clear_action.triggered.connect(self._on_clear_history)

        clear_all_action = menu.addAction("Clear history + recordings")
        clear_all_action.triggered.connect(self._on_clear_history_and_recordings)

        menu.exec(self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomLeft()))

    def _on_clear_history(self):
        reply = QMessageBox.question(
            self,
            "Clear History",
            "Delete all history entries?\n\nSaved recordings will be kept. "
            "Failed recordings will lose retry protection and may be removed by storage limits."
            + self._host_clear_note(),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        history_playback.stop_all()
        self._run_clear_in_background(
            history_manager.clear_history,
            "Clearing history…",
        )

    def _on_clear_history_and_recordings(self):
        reply = QMessageBox.question(
            self,
            "Clear History and Recordings",
            "Delete all history entries AND permanently delete all saved "
            "recordings from disk, including kept recordings and those waiting for retry?"
            "\n\nThis cannot be undone."
            + self._host_clear_note(),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        history_playback.stop_all()
        self._run_clear_in_background(
            history_manager.clear_history_and_recordings,
            "Clearing history and recordings…",
        )

    def _run_clear_in_background(self, action, message: str) -> None:
        self._show_history_message(message)
        token = self._token
        cleared = _remote_relay().cleared

        def work() -> None:
            try:
                action()
                error = ""
            except Exception as exc:
                logger.error("Failed to clear history: %s", exc, exc_info=True)
                error = friendly_error_message(exc, fallback="Could not clear history. Please try again.")
            cleared.emit(token, error)

        threading.Thread(target=work, name="history-clear", daemon=True).start()

    def _on_history_cleared(self, token: int, error: str) -> None:
        if token != self._token:
            return
        if error:
            QMessageBox.warning(self, "Clear History", error)
        self.refresh()

    def _on_export_history(self):
        from ui_qt.dialogs.history_export_dialog import HistoryExportDialog

        dialog = HistoryExportDialog(self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _on_open_recordings_folder(self):
        folder = os.path.abspath(history_manager.recordings_folder)
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))


class HistoryEdgeTab(QPushButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("historyEdgeTab")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedWidth(config.MAIN_WINDOW_HISTORY_EDGE_TAB_WIDTH)
        self.setMinimumHeight(80)
        self._is_expanded = False
        self._shortcut_hint = ""
        self._panel_name = "History"
        self._update_icon()
        self._apply_style()

    def set_expanded(self, expanded: bool):
        self._is_expanded = expanded
        self._update_icon()

    def set_shortcut_hint(self, shortcut: str):
        self._shortcut_hint = f" ({shortcut})" if shortcut else ""
        self._update_icon()

    def set_panel_name(self, name: str) -> None:
        self._panel_name = name
        self._update_icon()

    def _update_icon(self):
        if self._is_expanded:
            self.setText("›")
            self.setToolTip(f"Close {self._panel_name}{self._shortcut_hint}")
        else:
            self.setText("‹")
            self.setToolTip(f"Open {self._panel_name}{self._shortcut_hint}")

    def _apply_style(self):
        self.setStyleSheet("""
            QPushButton#historyEdgeTab {
                background-color: @surface;
                color: @text-secondary;
                border: 1px solid @border;
                border-right: none;
                border-top-left-radius: 8px;
                border-bottom-left-radius: 8px;
                border-top-right-radius: 0px;
                border-bottom-right-radius: 0px;
                font-size: 16px;
                font-weight: bold;
                padding: 0px;
            }
            QPushButton#historyEdgeTab:hover {
                background-color: @surface-hover;
                color: @text;
            }
            QPushButton#historyEdgeTab:pressed {
                background-color: @bg;
            }
        """)
