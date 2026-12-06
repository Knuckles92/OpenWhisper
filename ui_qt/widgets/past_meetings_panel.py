"""Meeting-specific content for the main window's collapsible sidebar."""
from __future__ import annotations

import itertools
import logging
import os
import threading
from typing import Any, Callable, Dict, Iterable, Optional

from meeting.content import (
    fallback_meeting_title,
    meeting_insights_pill,
    meeting_preview_text,
    summarize_meeting_content,
)
from meeting.time_utils import format_meeting_duration, format_meeting_started_at
from services.storage import annotations as record_annotations
from services.settings import SettingsKey, settings_manager
from ui_qt.utils.file_reveal import open_folder_in_file_manager
from ui_qt.utils.font_scale import apply_scaled_font
from ui_qt.utils.list_reconcile import reconcile_cards
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.history_calendar import CalendarGlyphButton

from PyQt6.QtCore import QObject, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFont, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)

_NON_HISTORICAL_STATUSES = {"active", "paused", "ending"}

def _record_sync():
    from services.remote_records.sync import record_sync

    return record_sync


class _FetchRelay(QObject):
    """Brings host downloads and deletes to the Qt thread for whichever panels exist then.

    It lives for the session, so a worker thread never holds or emits on a
    panel. Holding one let the thread drop the last reference and delete the
    panel off the Qt thread, and emitting on one raced the window closing;
    both crash the process. Qt drops a deleted panel's connection.
    """

    #: The asking panel's token, the meeting id, progress text.
    progress = pyqtSignal(int, str, str)
    #: The asking panel's token, the meeting id, what follows, error.
    done = pyqtSignal(int, str, str, str)
    #: The asking panel's token, generation, meetings list, error, source_filtered.
    meetings_loaded = pyqtSignal(int, int, object, str, bool)


_relay: Optional[_FetchRelay] = None
#: Tokens, unique across panels because they share the relay.
_tokens = itertools.count(1)


def _fetch_relay() -> _FetchRelay:
    global _relay
    if _relay is None:
        _relay = _FetchRelay()
    return _relay


def _meeting_location(meeting: Dict[str, Any]) -> tuple[str, str]:
    """``(pill, tooltip)`` for where a meeting is kept, or empty."""
    stored_on = str(meeting.get("stored_on") or "")
    if stored_on:
        return f"On {stored_on}", f"Kept on {stored_on}; opening it downloads a copy"
    also_on = str(meeting.get("also_on") or "")
    if also_on:
        return f"Also on {also_on}", f"Kept here and on {also_on}"
    origin = str(meeting.get("origin_device_name") or "")
    if origin:
        return f"From {origin}", f"Kept here for {origin}, a paired computer"
    return "", ""


# Test-facing aliases for the shared formatters.
_format_started_at = format_meeting_started_at
_format_duration = format_meeting_duration


class PastMeetingItem(QFrame):
    """Compact card for one persisted meeting session."""

    meeting_selected = pyqtSignal(str)
    read_meeting_requested = pyqtSignal(str)
    open_web_requested = pyqtSignal(str)
    edit_meeting_requested = pyqtSignal(str)
    copy_transcript_requested = pyqtSignal(str)
    delete_requested = pyqtSignal(str)
    notes_requested = pyqtSignal(str)

    def __init__(self, meeting: Dict[str, Any], parent=None, *, annotation=None):
        super().__init__(parent)
        self.meeting = dict(meeting)
        self._annotation = annotation
        self.meeting_id = str(meeting.get("id") or "")
        self.meeting_ref = str(meeting.get("ref") or "").strip()
        #: The paired host that keeps this meeting, when it isn't kept here.
        self.stored_on = str(meeting.get("stored_on") or "")
        self.setObjectName("pastMeetingItem")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("selected", False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)

        title = fallback_meeting_title(meeting)
        self.title_label = QLabel(title, self)
        self.title_label.setObjectName("pastMeetingTitle")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        apply_scaled_font(self.title_label, 12, QFont.Weight.DemiBold)
        title_row = QHBoxLayout()
        title_row.addWidget(self.title_label, 1)
        self.edit_button = QPushButton("Edit", self)
        self.edit_button.setObjectName("pastMeetingEditButton")
        self.edit_button.setAccessibleName("Edit meeting")
        self.edit_button.setToolTip("Edit the title, notes, and speakers")
        self.edit_button.setVisible(self._can_edit())
        self.edit_button.clicked.connect(
            lambda: self.edit_meeting_requested.emit(self.meeting_id)
        )
        title_row.addWidget(self.edit_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(title_row)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)
        if self.meeting_ref:
            self.ref_label = QLabel(self.meeting_ref, self)
            self.ref_label.setObjectName("pastMeetingRef")
            self.ref_label.setToolTip(f"Meeting reference {self.meeting_ref} (usable in MCP/chat)")
            meta_row.addWidget(self.ref_label)
        else:
            self.ref_label = None
        self.date_label = QLabel(
            format_meeting_started_at(meeting.get("started_at")), self
        )
        self.date_label.setObjectName("pastMeetingMeta")
        apply_scaled_font(self.date_label, 10)
        meta_row.addWidget(self.date_label)
        meta_row.addStretch(1)
        layout.addLayout(meta_row)

        preview = meeting_preview_text(meeting)
        self.preview_label = QLabel(preview, self)
        self.preview_label.setObjectName("pastMeetingPreview")
        self.preview_label.setWordWrap(True)
        apply_scaled_font(self.preview_label, 11)
        layout.addWidget(self.preview_label)
        self.preview_label.setVisible(bool(preview))

        status = str(meeting.get("status") or "").lower()
        content = dict(meeting.get("content_summary") or {})
        content_note = ""
        if status == "failed":
            content_note = "Meeting failed to start"
        elif content.get("is_empty") is True:
            content_note = "No audio or transcript captured"
        elif content.get("has_transcript") is False:
            content_note = "No transcript captured"
        elif content.get("has_audio") is False:
            content_note = "No audio captured"
        self.content_label = QLabel(content_note, self)
        self.content_label.setObjectName("pastMeetingContentWarning")
        self.content_label.setWordWrap(True)
        layout.addWidget(self.content_label)
        self.content_label.setVisible(bool(content_note))

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.setSpacing(8)

        duration = format_meeting_duration(meeting)
        if status not in {"", "ended"}:
            lifecycle = (
                "Failed" if status == "failed"
                else status.replace("_", " ").title()
            )
            duration = f"{duration} · {lifecycle}" if duration else lifecycle
        self.detail_label = QLabel(duration, self)
        self.detail_label.setObjectName("pastMeetingMeta")
        footer.addWidget(self.detail_label)

        pill = meeting_insights_pill(meeting)
        self.insights_pill = QLabel("", self)
        self.insights_pill.setObjectName("pastMeetingInsightsPill")
        self.insights_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        apply_scaled_font(self.insights_pill, 9, QFont.Weight.DemiBold)
        self.insights_pill.setMinimumHeight(20)
        footer.addWidget(self.insights_pill)
        if pill:
            label, tone = pill
            self.insights_pill.setText(label)
            set_style_property(self.insights_pill, "pillTone", tone)
            self.insights_pill.show()
        else:
            self.insights_pill.hide()
        location, tip = _meeting_location(meeting)
        self.location_pill = QLabel(location, self)
        self.location_pill.setObjectName("pastMeetingInsightsPill")
        self.location_pill.setProperty("pillTone", "location")
        self.location_pill.setAlignment(Qt.AlignmentFlag.AlignCenter)
        apply_scaled_font(self.location_pill, 9, QFont.Weight.DemiBold)
        self.location_pill.setMinimumHeight(20)
        self.location_pill.setToolTip(tip)
        self.location_pill.setVisible(bool(location))
        footer.addWidget(self.location_pill)

        if self._annotation is not None and self._annotation.has_content:
            tag_count = len(self._annotation.tags)
            note_btn = QPushButton(f"✦ Note · {tag_count}" if tag_count else "✦ Note", self)
            note_btn.setObjectName("pastMeetingNotePill")
            apply_scaled_font(note_btn, 9, QFont.Weight.DemiBold)
            note_btn.setMinimumHeight(20)
            note_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            note_btn.setToolTip(self._annotation.tooltip())
            note_btn.clicked.connect(lambda: self.notes_requested.emit(self.meeting_id))
            self.note_pill = note_btn
            footer.addWidget(note_btn)
        footer.addStretch()
        layout.addLayout(footer)

    def set_progress(self, text: str) -> None:
        """Show a fetch from the host under way on the card ("" hides it)."""
        if text:
            self.content_label.setText(text)
            self.content_label.show()
        else:
            self.content_label.hide()

    def set_selected(self, selected: bool) -> None:
        """Mark this tile as the meeting shown on the Meeting Mode tab."""
        set_style_property(self, "selected", bool(selected))

    def _has_transcript(self) -> bool:
        summary = dict(self.meeting.get("content_summary") or {})
        if "has_transcript" in summary:
            return bool(summary.get("has_transcript"))
        return bool(meeting_preview_text(self.meeting))

    def _spool_dir(self) -> str:
        """Absolute path to this meeting's recording folder, if it survives.

        ``spool_dir`` is stored relative to the app's working directory when
        running from source, so it only means anything once resolved. Returns
        "" when the meeting never spooled or its recordings were cleared.
        """
        spool = str(self.meeting.get("spool_dir") or "").strip()
        if not spool:
            return ""
        folder = os.path.abspath(spool)
        return folder if os.path.isdir(folder) else ""

    def _on_show_in_folder(self) -> None:
        """Open the meeting's recording folder; it can go stale after a clear."""
        folder = self._spool_dir()
        if not folder:
            return
        if not open_folder_in_file_manager(folder):
            logger.warning(
                f"Could not show meeting recordings in the file manager: {folder}"
            )

    def _can_edit(self) -> bool:
        # A paired computer's copy is replaced by its next upload.
        return (self.meeting.get("status") in {"ended", "failed", "canceled"}
                and not self.meeting.get("origin_device_id"))

    def _show_context_menu(self, pos) -> None:
        menu = context_menu(self)
        if not self.stored_on:
            historical = (
                str(self.meeting.get("status") or "").lower()
                not in _NON_HISTORICAL_STATUSES
            )
            read_action = menu.addAction("Read meeting…")
            read_action.setEnabled(historical)
            read_action.triggered.connect(
                lambda: self.read_meeting_requested.emit(self.meeting_id)
            )
            web_action = menu.addAction("Open in Web UI")
            web_action.setEnabled(historical)
            web_action.triggered.connect(
                lambda: self.open_web_requested.emit(self.meeting_id)
            )
        edit_action = menu.addAction("Edit meeting…")
        edit_action.setEnabled(self._can_edit())
        edit_action.triggered.connect(lambda: self.edit_meeting_requested.emit(self.meeting_id))
        if self.stored_on:
            open_action = menu.addAction(f"Open (from {self.stored_on})")
            open_action.triggered.connect(self._emit_selected)
            menu.addSeparator()
            delete_action = menu.addAction(f"Delete from {self.stored_on}")
            delete_action.triggered.connect(
                lambda: self.delete_requested.emit(self.meeting_id)
            )
            menu.exec(self.mapToGlobal(pos))
            return
        copy_action = menu.addAction("Copy transcript")
        copy_action.setEnabled(self._has_transcript())
        copy_action.triggered.connect(
            lambda: self.copy_transcript_requested.emit(self.meeting_id)
        )

        if self.meeting_ref:
            copy_ref_action = menu.addAction(f"Copy reference ({self.meeting_ref})")
            copy_ref_action.triggered.connect(self._copy_ref)

        # Always listed so the menu keeps its shape, but only live while this
        # meeting's recordings are still spooled on disk.
        show_in_folder_action = menu.addAction("Show in Folder")
        show_in_folder_action.setEnabled(bool(self._spool_dir()))
        show_in_folder_action.triggered.connect(self._on_show_in_folder)

        if not self.meeting.get("origin_device_id"):
            notes_label = (
                "Agent Notes…"
                if self._annotation is not None and self._annotation.has_content
                else "Add Agent Note…"
            )
            notes_action = menu.addAction(notes_label)
            notes_action.triggered.connect(lambda: self.notes_requested.emit(self.meeting_id))

        menu.addSeparator()
        delete_action = menu.addAction("Delete")
        delete_action.triggered.connect(
            lambda: self.delete_requested.emit(self.meeting_id)
        )
        menu.exec(self.mapToGlobal(pos))

    def _copy_ref(self) -> None:
        if not self.meeting_ref:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.meeting_ref)

    def _emit_selected(self) -> None:
        if self.meeting_id:
            self.meeting_selected.emit(self.meeting_id)

    def mousePressEvent(self, event) -> None:
        """Load the meeting in Qt when the card itself is clicked."""
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.pos())
            if child is not None and isinstance(child, QPushButton):
                super().mousePressEvent(event)
                return
            self._emit_selected()
        super().mousePressEvent(event)


def _read_meetings(load_meetings, query: str, limit: int, repository):
    """One page of saved meetings; returns ``(meetings, source_filtered, error)``."""
    try:
        meetings, source_filtered = load_meetings(query, limit, repository)
    except Exception as exc:
        logger.error("Failed to load past meetings: %s", exc, exc_info=True)
        return [], False, str(exc)
    return meetings, source_filtered, ""


class PastMeetingsPanel(QWidget):
    """Sidebar page listing completed meetings from the meeting repository."""

    meeting_selected = pyqtSignal(str)
    read_meeting_requested = pyqtSignal(str)
    open_web_requested = pyqtSignal(str)
    edit_meeting_requested = pyqtSignal(str)
    copy_transcript_requested = pyqtSignal(str)
    delete_meeting_requested = pyqtSignal(str, bool)
    clear_meetings_requested = pyqtSignal(bool)
    calendar_requested = pyqtSignal()
    MAX_MEETINGS = 100
    #: How long the list waits for the host's meetings before showing this
    #: computer's alone; the host's are merged in when they arrive.
    REMOTE_MERGE_WAIT_S = 0.4

    def __init__(
        self,
        parent=None,
        meeting_provider: Optional[Callable[[], Iterable[Dict[str, Any]]]] = None,
        repository=None,
    ):
        super().__init__(parent)
        self._meeting_provider = meeting_provider
        self._repository = repository
        self._selected_id: Optional[str] = None
        self._meetings: list[Dict[str, Any]] = []
        self._meeting_load_generation = 0
        self._meeting_cards = {}
        self._meeting_cancel = threading.Event()
        self._meeting_closed = threading.Event()
        self.destroyed.connect(self._meeting_closed.set)
        self._source_filtered = False
        self._has_more = False
        #: Picks this panel's downloads off the shared relay.
        self._token = next(_tokens)
        self.setObjectName("pastMeetingsContent")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._setup_ui()
        self._apply_style()
        relay = _fetch_relay()
        relay.progress.connect(self._on_fetch_progress)
        relay.done.connect(self._on_fetch_done)
        relay.meetings_loaded.connect(self._on_meetings_loaded)
        self._fetching: set = set()

    def set_selected_meeting_id(self, meeting_id: Optional[str]) -> None:
        """Highlight the tile that matches the leftover card, if listed."""
        self._selected_id = str(meeting_id) if meeting_id else None
        self._apply_selection()

    def _apply_selection(self) -> None:
        for card in self.findChildren(PastMeetingItem):
            card.set_selected(card.meeting_id == self._selected_id)

    def _on_card_selected(self, meeting_id: str) -> None:
        meeting = self._meeting_by_id(meeting_id) or {}
        if meeting.get("stored_on"):
            self._fetch_from_host(meeting_id, str(meeting["stored_on"]), then="open")
            return
        self._selected_id = meeting_id
        self._apply_selection()
        self.meeting_selected.emit(meeting_id)

    def _on_edit_requested(self, meeting_id: str) -> None:
        meeting = self._meeting_by_id(meeting_id) or {}
        if meeting.get("stored_on"):
            self._fetch_from_host(meeting_id, str(meeting["stored_on"]), then="edit")
        else:
            self.edit_meeting_requested.emit(meeting_id)

    def _card(self, meeting_id: str) -> Optional["PastMeetingItem"]:
        for card in self.findChildren(PastMeetingItem):
            if card.meeting_id == meeting_id:
                return card
        return None

    def _fetch_from_host(self, meeting_id: str, host: str, *, then: str) -> None:
        """Download a host-kept meeting here, then open it (or delete it there)."""
        if meeting_id in self._fetching:
            return
        self._fetching.add(meeting_id)
        token = self._token
        self._on_fetch_progress(token, meeting_id, f"Getting it from {host}…")
        # Bound here: the worker must not reach back into the panel.
        relay = _fetch_relay()
        progressed, done = relay.progress, relay.done

        def work() -> None:
            try:
                if then == "delete":
                    _record_sync().delete_remote("meeting", meeting_id)
                else:
                    def progress(got: int, total: int) -> None:
                        if total:
                            progressed.emit(
                                token,
                                meeting_id,
                                f"Getting it from {host}… {got * 100 // total}%",
                            )

                    _record_sync().check_out("meeting", meeting_id, progress)
            except Exception as exc:
                logger.warning("Could not get a meeting from the host: %s", exc)
                done.emit(token, meeting_id, then, str(exc) or type(exc).__name__)
                return
            done.emit(token, meeting_id, then, "")

        threading.Thread(target=work, name="past-meeting-fetch", daemon=True).start()

    def _on_fetch_progress(self, token: int, meeting_id: str, text: str) -> None:
        if token != self._token:
            return
        card = self._card(meeting_id)
        if card is not None:
            card.set_progress(text)

    def _on_fetch_done(self, token: int, meeting_id: str, then: str, error: str) -> None:
        if token != self._token:
            return
        self._fetching.discard(meeting_id)
        if error:
            card = self._card(meeting_id)
            if card is not None:
                card.set_progress(
                    f"Couldn't delete it: {error}" if then == "delete"
                    else f"Couldn't open it: {error}"
                )
            return
        self.refresh()
        if then == "open":
            self._selected_id = meeting_id
            self.meeting_selected.emit(meeting_id)
        elif then == "edit":
            self.edit_meeting_requested.emit(meeting_id)

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(8)

        self.menu_btn = QPushButton("☰")
        self.menu_btn.setObjectName("pastMeetingsMenuBtn")
        self.menu_btn.setFixedSize(28, 28)
        self.menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.menu_btn.clicked.connect(self._show_header_menu)
        header.addWidget(self.menu_btn)

        title = QLabel("Past Meetings")
        title.setObjectName("pastMeetingsHeader")
        apply_scaled_font(title, 16, QFont.Weight.Bold)
        header.addWidget(title)
        header.addStretch()

        self.calendar_btn = CalendarGlyphButton()
        cal_key = QKeySequence("Ctrl+Shift+D").toString(
            QKeySequence.SequenceFormat.NativeText
        )
        self.calendar_btn.setToolTip(f"See meetings and history on a calendar ({cal_key})")
        self.calendar_btn.clicked.connect(self.calendar_requested.emit)
        header.addWidget(self.calendar_btn)
        layout.addLayout(header)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("historySearchInput")
        self.search_input.setPlaceholderText("Search meetings...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setMinimumHeight(32)
        self.search_input.textChanged.connect(self._on_search_text_changed)
        layout.addWidget(self.search_input)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(250)
        self._search_timer.timeout.connect(self.refresh)

        self.scroll_area = QScrollArea()
        self.scroll_area.setObjectName("pastMeetingsScrollArea")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )

        scroll_content = QWidget()
        scroll_content.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.meetings_layout = QVBoxLayout(scroll_content)
        self.meetings_layout.setContentsMargins(0, 0, 6, 0)
        self.meetings_layout.setSpacing(12)
        self.meetings_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # The panel title already says Past Meetings; this line only counts
        # the meetings, and hides while there are none.
        self.section_header = QLabel("")
        self.section_header.setObjectName("sectionHeader")
        self.section_header.hide()
        apply_scaled_font(self.section_header, 11, QFont.Weight.DemiBold)
        self.meetings_layout.addWidget(self.section_header)

        self.meetings_list_layout = QVBoxLayout()
        self.meetings_list_layout.setSpacing(12)
        self.meetings_layout.addLayout(self.meetings_list_layout)

        self.scroll_area.setWidget(scroll_content)
        layout.addWidget(self.scroll_area, stretch=1)

    def _build_header_menu(self) -> QMenu:
        menu = context_menu(self)
        refresh = menu.addAction("Refresh")
        refresh.triggered.connect(self.refresh)
        has_meetings = bool(self._meetings)
        export_action = menu.addAction("Export past meetings…")
        export_action.setEnabled(has_meetings)
        export_action.triggered.connect(self._on_export_meetings)
        open_folder = menu.addAction("Open meetings folder")
        open_folder.triggered.connect(self._on_open_meetings_folder)
        menu.addSeparator()
        clear_action = menu.addAction("Clear history")
        clear_action.setEnabled(has_meetings)
        clear_action.triggered.connect(self._on_clear_history)
        clear_all_action = menu.addAction("Clear history + recordings")
        clear_all_action.setEnabled(has_meetings)
        clear_all_action.triggered.connect(self._on_clear_history_and_recordings)
        return menu

    def _show_header_menu(self) -> None:
        menu = self._build_header_menu()
        menu.exec(self.menu_btn.mapToGlobal(self.menu_btn.rect().bottomLeft()))

    def _on_search_text_changed(self, _text: str) -> None:
        self._meeting_load_generation += 1
        self._search_timer.start()

    @staticmethod
    def _start_remote_listing(query: str, limit: int, meetings: list):
        """Ask the host for this computer's meetings it keeps, on another thread.

        Returns ``(done, merged)``, like the History list's; None when there
        is nothing to ask.
        """
        try:
            records = _record_sync()
            if not records.listing_wanted("meeting"):
                return None
        except Exception:
            logger.debug("Record sync unavailable for Past Meetings", exc_info=True)
            return None
        done = threading.Event()
        result: Dict[str, Any] = {"items": [], "copies": set()}

        def fetch() -> None:
            try:
                result["copies"] = records.copies_on_host(
                    "meeting", [str(m.get("id") or "") for m in meetings]
                )
                result["items"] = records.list_remote("meeting", query, limit)
            except Exception as exc:
                logger.warning("Couldn't list the host's meetings: %s", exc)
            finally:
                done.set()

        threading.Thread(target=fetch, name="past-meetings-remote", daemon=True).start()

        def merged() -> list:
            local_ids = {str(m.get("id") or "") for m in meetings}
            host = next((item.get("stored_on") for item in result["items"]), "") or ""
            try:
                host = host or records.status().host_name
            except Exception:
                logger.debug("Could not read the host's name for Past Meetings", exc_info=True)
            combined = []
            for meeting in meetings:
                if str(meeting.get("id") or "") in result["copies"]:
                    meeting = dict(meeting, also_on=host or "the host")
                combined.append(meeting)
            combined.extend(item for item in result["items"]
                            if str(item.get("id") or "") not in local_ids)
            combined.sort(key=lambda m: str(m.get("started_at") or ""), reverse=True)
            return combined

        return done, merged

    @staticmethod
    def _load_meetings(
        query: str,
        limit: int,
        repository,
        provider: Optional[Callable[[], Iterable[Dict[str, Any]]]] = None,
    ) -> tuple[list[Dict[str, Any]], bool]:
        if provider is not None:
            rows = provider()
            source_filtered = False
        else:
            summary_loader = getattr(
                repository, "list_past_meeting_summaries", None
            )
            if callable(summary_loader):
                rows = summary_loader(
                    limit=limit,
                    query=query,
                )
                source_filtered = True
            else:
                rows = repository.list_meetings()
                source_filtered = False
        meetings = []
        for row in rows:
            meeting = dict(row)
            if (
                str(meeting.get("status") or "").lower()
                in _NON_HISTORICAL_STATUSES
            ):
                continue
            if "content_summary" not in meeting and repository is not None:
                meeting["content_summary"] = summarize_meeting_content(
                    repository, str(meeting.get("id") or "")
                )
            meetings.append(meeting)
        return meetings, source_filtered

    def _filter_meetings(
        self, meetings: list[Dict[str, Any]]
    ) -> list[Dict[str, Any]]:
        query = self.search_input.text().strip().lower()
        if not query:
            return meetings
        matches = []
        for meeting in meetings:
            haystack = " ".join(
                part for part in (
                    fallback_meeting_title(meeting),
                    format_meeting_started_at(meeting.get("started_at")),
                    format_meeting_duration(meeting),
                    meeting_preview_text(meeting),
                    (meeting_insights_pill(meeting) or ("", ""))[0],
                    str(meeting.get("status") or ""),
                ) if part
            ).lower()
            if query in haystack:
                matches.append(meeting)
        return matches

    def refresh(self) -> None:
        """Reload persisted meetings and rebuild the card list."""
        query = self.search_input.text().strip().lower()
        self._meeting_load_generation += 1
        generation = self._meeting_load_generation
        self._meeting_cancel.set()
        canceled = threading.Event()
        self._meeting_cancel = canceled

        limit = self.MAX_MEETINGS + 1
        # Explicit providers are small test/integration seams and retain their
        # synchronous behavior. Production repository reads run off the Qt
        # thread and return only one bounded page.
        if self._meeting_provider is None:
            self._start_background_load(query, limit, generation, canceled)
            return
        self._load_from_provider(query, limit)

    def _start_background_load(self, query: str, limit: int, generation: int, canceled) -> None:
        if self._repository is None:
            from meeting.persist.repository import SqlMeetingRepository

            self._repository = SqlMeetingRepository()
        if not self._meetings:
            self._clear_list()
            self.meetings_list_layout.addWidget(
                self._placeholder("Loading past meetings…")
            )
        # Bound here: the worker must not reach back into the panel.
        load_meetings, repository = self._load_meetings, self._repository
        start_remote_listing = self._start_remote_listing
        merge_wait_s = self.REMOTE_MERGE_WAIT_S
        token = self._token
        closed = self._meeting_closed
        loaded = _fetch_relay().meetings_loaded

        def load() -> None:
            meetings, source_filtered, error = _read_meetings(load_meetings, query, limit, repository)
            if canceled.is_set() or closed.is_set():
                return
            remote = None if error else start_remote_listing(query, limit, meetings)
            if remote is None:
                loaded.emit(
                    token, generation, meetings, error, source_filtered
                )
                return
            done, merged = remote
            if not done.wait(merge_wait_s):
                loaded.emit(token, generation, meetings, "", source_filtered)
                while not done.wait(0.1):
                    if canceled.is_set() or closed.is_set():
                        return
            if not (canceled.is_set() or closed.is_set()):
                loaded.emit(token, generation, merged(), "", source_filtered)

        threading.Thread(
            target=load,
            name="past-meetings-load",
            daemon=True,
        ).start()

    def _on_meetings_loaded(
        self,
        token: int,
        generation: int,
        meetings,
        error: str,
        source_filtered: bool,
    ) -> None:
        if token != self._token:
            return
        self._apply_meeting_results(generation, meetings, error, source_filtered)

    def _load_from_provider(self, query: str, limit: int) -> None:
        try:
            self._meetings, self._source_filtered = self._load_meetings(
                query, limit, self._repository, self._meeting_provider
            )
        except Exception as exc:
            logger.error("Failed to load past meetings: %s", exc, exc_info=True)
            self._show_load_failure()
            return
        self._has_more = len(self._meetings) > self.MAX_MEETINGS
        self._rebuild_list()

    def _show_load_failure(self) -> None:
        self._meetings = []
        self._clear_list()
        self.section_header.setText("")
        self.section_header.hide()
        self.meetings_list_layout.addWidget(
            self._placeholder("Past meetings could not be loaded")
        )

    def _apply_meeting_results(
        self,
        generation: int,
        meetings,
        error: str,
        source_filtered: bool,
    ) -> None:
        if generation != self._meeting_load_generation:
            return
        if error:
            self._show_load_failure()
            return
        self._meetings = list(meetings or [])
        self._source_filtered = bool(source_filtered)
        self._has_more = len(self._meetings) > self.MAX_MEETINGS
        self._rebuild_list()

    def _rebuild_list(self) -> None:
        meetings = (
            self._meetings
            if self._source_filtered
            else self._filter_meetings(self._meetings)
        )
        query = self.search_input.text().strip()
        total = len(self._meetings)
        shown = min(len(meetings), self.MAX_MEETINGS)
        suffix = "+" if self._has_more and shown == self.MAX_MEETINGS else ""
        self.section_header.setText(
            f"{shown}{suffix} {'meeting' if shown == 1 and not suffix else 'meetings'}"
        )
        self.section_header.setVisible(bool(shown))

        if not self._meetings:
            self._clear_list()
            self.meetings_list_layout.addWidget(
                self._placeholder("No past meetings yet")
            )
            return
        if query and not meetings:
            self._clear_list()
            self.meetings_list_layout.addWidget(
                self._placeholder("No matching meetings")
            )
            return

        visible_meetings = meetings[:self.MAX_MEETINGS]
        local_meeting_ids = [
            str(m.get("id") or "")
            for m in visible_meetings
            if m.get("id") and not m.get("stored_on") and not m.get("origin_device_id")
        ]
        annotations_by_id = record_annotations.annotation_summaries_for_kind(
            "meeting", local_meeting_ids
        )

        def create(meeting):
            mid = str(meeting.get("id") or "")
            card = PastMeetingItem(
                meeting,
                self.scroll_area.widget(),
                annotation=annotations_by_id.get(mid),
            )
            card.meeting_selected.connect(self._on_card_selected)
            card.read_meeting_requested.connect(self.read_meeting_requested.emit)
            card.open_web_requested.connect(self.open_web_requested.emit)
            card.edit_meeting_requested.connect(self._on_edit_requested)
            card.copy_transcript_requested.connect(
                self.copy_transcript_requested.emit
            )
            card.delete_requested.connect(self._confirm_delete)
            card.notes_requested.connect(self._on_notes_requested)
            return card

        self._meeting_cards = reconcile_cards(
            self.meetings_list_layout, visible_meetings,
            self._meeting_cards, create,
            lambda meeting: (meeting, annotations_by_id.get(str(meeting.get("id") or ""))),
        )

        if self._has_more or len(meetings) > self.MAX_MEETINGS:
            self.meetings_list_layout.addWidget(
                self._placeholder(
                    "Showing the first 100 matches — refine your search to find "
                    "older meetings"
                )
            )
        elif not query and total > self.MAX_MEETINGS:
            self.meetings_list_layout.addWidget(
                self._placeholder(
                    f"Showing 100 of {total} — search to find older meetings"
                )
            )
        self._apply_selection()

    def _meeting_by_id(self, meeting_id: str) -> Optional[Dict[str, Any]]:
        for meeting in self._meetings:
            if str(meeting.get("id") or "") == meeting_id:
                return meeting
        return None

    def _on_notes_requested(self, meeting_id: str) -> None:
        meeting = self._meeting_by_id(meeting_id)
        if not meeting or meeting.get("stored_on") or meeting.get("origin_device_id"):
            return
        from ui_qt.dialogs.record_notes_dialog import RecordNotesDialog

        dialog = RecordNotesDialog(
            "meeting",
            meeting_id,
            record_title=fallback_meeting_title(meeting),
            parent=self.window(),
        )
        try:
            dialog.exec()
            if dialog.changed:
                self.refresh()
        finally:
            dialog.deleteLater()

    @staticmethod
    def _meeting_has_audio(meeting: Optional[Dict[str, Any]]) -> bool:
        if not meeting:
            return False
        summary = dict(meeting.get("content_summary") or {})
        if "has_audio" in summary:
            return bool(summary.get("has_audio"))
        return bool(str(meeting.get("spool_dir") or ""))

    def _confirm_delete(self, meeting_id: str) -> None:
        meeting = self._meeting_by_id(meeting_id) or {}
        if meeting.get("stored_on"):
            host = str(meeting["stored_on"])
            reply = QMessageBox.question(
                self,
                "Delete meeting",
                f"Delete this meeting from {host}?\n\nIts transcript, insights and "
                "recordings there are deleted. This cannot be undone.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self._fetch_from_host(meeting_id, host, then="delete")
            return
        delete_recordings = False
        try:
            should_confirm = SettingsKey.CONFIRM_MEETING_DELETE.read(
                settings_manager.load_all_settings())
        except Exception as exc:
            logger.warning("Failed to load meeting deletion preference: %s", exc, exc_info=True)
            should_confirm = True

        if should_confirm is False:
            self.delete_meeting_requested.emit(meeting_id, False)
            return

        # Loading the dialogs package while widgets is still importing would
        # re-enter widgets through SettingsDialog before its exports are ready.
        from ui_qt.dialogs.meeting_delete_dialog import MeetingDeleteDialog

        meeting = self._meeting_by_id(meeting_id)
        has_audio = self._meeting_has_audio(meeting)
        confirmation = MeetingDeleteDialog(self, has_audio=has_audio)
        if confirmation.exec() != QDialog.DialogCode.Accepted:
            confirmation.deleteLater()
            return

        delete_recordings = bool(
            has_audio and confirmation.delete_recordings.isChecked()
        )
        dont_ask_again = confirmation.dont_ask_again.isChecked()
        confirmation.deleteLater()
        if dont_ask_again:
            try:
                settings_manager.save_setting(
                    SettingsKey.CONFIRM_MEETING_DELETE,
                    False,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to save meeting deletion preference: %s",
                    exc,
                    exc_info=True,
                )

        self.delete_meeting_requested.emit(meeting_id, delete_recordings)

    @staticmethod
    def _host_clear_note() -> str:
        """What a clear here also deletes on the paired host, if anything."""
        try:
            records = _record_sync()
            if not records.listing_wanted("meeting"):
                return ""
            host = records.status().host_name or "the host"
        except Exception:
            logger.debug("Record sync unavailable; no host note for clearing meetings", exc_info=True)
            return ""
        return f"\n\nThis computer's meetings on {host} are deleted too."

    def _on_clear_history(self) -> None:
        reply = QMessageBox.question(
            self,
            "Clear History",
            "Delete all past meetings?\n\nSaved recordings will be kept."
            + self._host_clear_note(),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.clear_meetings_requested.emit(False)

    def _on_clear_history_and_recordings(self) -> None:
        reply = QMessageBox.question(
            self,
            "Clear History and Recordings",
            "Delete all past meetings AND permanently delete their "
            "recordings from disk?\n\nThis cannot be undone."
            + self._host_clear_note(),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.clear_meetings_requested.emit(True)

    def _on_open_meetings_folder(self) -> None:
        from services.storage.storage_paths import meetings_dir

        folder = os.path.abspath(meetings_dir())
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _on_export_meetings(self) -> None:
        from ui_qt.dialogs.meeting_export_dialog import MeetingExportDialog

        dialog = MeetingExportDialog(
            self,
            # Meetings kept only on the host export once opened here.
            meeting_provider=lambda: [m for m in self._meetings if not m.get("stored_on")],
        )
        dialog.exec()

    def _clear_list(self) -> None:
        self._meeting_cards = {}
        while self.meetings_list_layout.count():
            item = self.meetings_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    @staticmethod
    def _placeholder(message: str) -> QLabel:
        label = QLabel(message)
        label.setObjectName("pastMeetingsEmpty")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label.setWordWrap(True)
        return label

    def _apply_style(self) -> None:
        self.setStyleSheet("""
            QWidget#pastMeetingsContent {
                background-color: @bg;
                border-left: 1px solid rgba(@overlay-rgb, 0.08);
            }
            QLabel#pastMeetingsHeader {
                color: @text-heading;
                font-weight: 700;
                background-color: transparent;
            }
            QLabel#sectionHeader {
                color: @text-secondary-strong;
                padding-top: 4px;
                font-size: 11px;
                font-weight: 600;
                background-color: transparent;
            }
            QPushButton#pastMeetingsMenuBtn {
                background-color: transparent;
                color: @text-secondary;
                border: none;
                border-radius: 14px;
                padding: 0px;
                font-size: 15px;
            }
            QPushButton#pastMeetingsMenuBtn:hover {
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
            QLabel#pastMeetingsEmpty {
                color: @text-muted;
                font-size: 12px;
                padding: 8px 0px;
                background-color: transparent;
            }
            QPushButton#pastMeetingNotePill {
                background-color: rgba(@purple-rgb, 0.14);
                color: @purple-text;
                border: 1px solid rgba(@purple-rgb, 0.30);
                border-radius: 6px;
                padding: 0px 8px;
                font-size: 10px;
                font-weight: 600;
            }
            QPushButton#pastMeetingNotePill:hover {
                background-color: rgba(@purple-rgb, 0.24);
                border: 1px solid rgba(@purple-rgb, 0.48);
            }
            QScrollArea#pastMeetingsScrollArea {
                background-color: transparent;
                border: none;
            }
            QScrollArea#pastMeetingsScrollArea > QWidget > QWidget {
                background-color: transparent;
            }
            QScrollArea#pastMeetingsScrollArea QScrollBar:vertical {
                background: transparent;
                width: 8px;
                margin: 0px;
            }
            QScrollArea#pastMeetingsScrollArea QScrollBar::handle:vertical {
                background: rgba(@overlay-rgb, 0.15);
                border-radius: 4px;
                min-height: 30px;
            }
            QScrollArea#pastMeetingsScrollArea QScrollBar::handle:vertical:hover {
                background: rgba(@overlay-rgb, 0.3);
            }
            QScrollArea#pastMeetingsScrollArea QScrollBar::add-line:vertical,
            QScrollArea#pastMeetingsScrollArea QScrollBar::sub-line:vertical {
                height: 0px;
            }
            QScrollArea#pastMeetingsScrollArea QScrollBar::add-page:vertical,
            QScrollArea#pastMeetingsScrollArea QScrollBar::sub-page:vertical {
                background: transparent;
            }
            QFrame#pastMeetingItem {
                background-color: rgba(@surface-rgb, 0.5);
                border-radius: 12px;
                border: 1px solid rgba(@overlay-rgb, 0.05);
            }
            QFrame#pastMeetingItem:hover {
                background-color: rgba(@surface-hover-rgb, 0.6);
                border: 1px solid rgba(@accent-rgb, 0.35);
            }
            QFrame#pastMeetingItem[selected="true"] {
                background-color: rgba(@accent-rgb, 0.16);
                border: 1px solid rgba(@accent-rgb, 0.55);
            }
            QLabel#pastMeetingTitle {
                color: @text;
                background-color: transparent;
            }
            QLabel#pastMeetingMeta {
                color: @text-secondary-strong;
                font-size: 10px;
                background-color: transparent;
            }
            QLabel#pastMeetingPreview {
                color: @text-body;
                background-color: transparent;
            }
            QLabel#pastMeetingContentWarning {
                color: @warning-text;
                font-size: 11px;
                background-color: transparent;
            }
            /* The shared meeting pill: fully rounded, tinted, no outline
               (see the meeting badge rules in theme.qss). */
            QLabel#pastMeetingInsightsPill {
                color: @text-secondary-strong;
                background-color: rgba(@overlay-rgb, 0.08);
                border: none;
                border-radius: 10px;
                padding: 0px 8px;
                font-size: 11px;
                font-weight: 600;
            }
            QLabel#pastMeetingInsightsPill[pillTone="warning"] {
                color: @warning-text;
                background-color: rgba(@warning-rgb, 0.15);
            }
            QLabel#pastMeetingInsightsPill[pillTone="success"] {
                color: @success-text;
                background-color: rgba(@success-rgb, 0.15);
            }
            QLabel#pastMeetingInsightsPill[pillTone="location"] {
                color: @accent-soft;
                background-color: rgba(@accent-rgb, 0.15);
            }
            QLabel#pastMeetingInsightsPill[pillTone="neutral"] {
                color: @text-secondary-strong;
                background-color: rgba(@overlay-rgb, 0.08);
            }
        """)
