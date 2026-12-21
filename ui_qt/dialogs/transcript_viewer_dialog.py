"""Reading window for transcripts and meetings, rendered as Markdown."""
from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import os
from pathlib import Path
import re
from typing import Final, Optional

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QKeySequence,
    QShortcut,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PyQt6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTabBar,
    QTextBrowser,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from services.speech.batch_upload import BatchResult, format_batch_transcript
from ui_qt.utils.file_reveal import open_folder_in_file_manager
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.markdown_render import READER_STYLE, render_markdown
from ui_qt.utils.palette import (
    LIGHT_PALETTE,
    current_palette,
    set_current_palette,
    token_color,
)
from ui_qt.widgets.buttons import literal_ampersands
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.eliding_label import ElidingLabel

logger = logging.getLogger(__name__)

_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WORDS_RE = re.compile(r"\S+")


def _safe_filename_stem(title: str, fallback: str = "transcript") -> str:
    """Turn a document or meeting title into a safe cross-platform filename stem."""
    cleaned = _INVALID_FILENAME_CHARS.sub(" ", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        return fallback
    return cleaned[:80].rstrip(" .") or fallback


def _default_export_dir() -> Path:
    for candidate in (Path.home() / "Documents", Path.home() / "Desktop", Path.home()):
        if candidate.is_dir():
            return candidate
    return Path.cwd()


def _escape_menu_text(text: str) -> str:
    return text.replace("&", "&&")


def _build_printable_document(text: str) -> QTextDocument:
    """Render Markdown with light-theme colors so prints/PDFs read on white paper."""
    doc = QTextDocument()
    print_style = replace(
        READER_STYLE,
        body_pt=11.0,
        code_background="code-on-surface",
        quote_background="quote-on-surface",
    )
    previous = current_palette()
    try:
        set_current_palette(LIGHT_PALETTE)
        render_markdown(doc, text, print_style)
    finally:
        set_current_palette(previous)
    return doc


def _count_matches_in_text(
    text: str,
    query: str,
    *,
    case_sensitive: bool = False,
    whole_word: bool = False,
) -> int:
    if not query or not text:
        return 0
    pattern = re.escape(query)
    if whole_word:
        pattern = rf"\b{pattern}\b"
    flags = 0 if case_sensitive else re.IGNORECASE
    return sum(1 for _ in re.finditer(pattern, text, flags))


def _print_support_available() -> bool:
    try:
        from PyQt6.QtPrintSupport import QPrintDialog, QPrinter  # noqa: F401

        return True
    except Exception:
        return False


@dataclass(frozen=True)
class _ViewerPage:
    label: str
    text: str
    raw: Optional[str] = None
    tooltip: str = ""


class _FindLineEdit(QLineEdit):
    """Search input where Enter/Shift+Enter navigate matches and Esc dismisses."""

    next_requested = pyqtSignal()
    prev_requested = pyqtSignal()
    escape_requested = pyqtSignal()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self.prev_requested.emit()
            else:
                self.next_requested.emit()
            event.accept()
            return
        if key == Qt.Key.Key_Escape:
            self.escape_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _ReaderView(QTextBrowser):
    """Text browser that keeps its column no wider than a comfortable measure.

    The document is laid out to the viewport, so a maximized window would run
    lines the full width of the screen. The view instead grows its viewport
    margins as it widens, centering a column capped at ``MAX_MEASURE`` pixels,
    unless the user switches to wide layout.
    """

    MAX_MEASURE: Final[int] = 780
    MIN_SIDE_MARGIN: Final[int] = 28
    TOP_MARGIN: Final[int] = 20
    BOTTOM_MARGIN: Final[int] = 32

    zoom_requested = pyqtSignal(int)
    search_selection_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._wide_layout = False
        self.setReadOnly(True)
        self.setOpenExternalLinks(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    @property
    def wide_layout(self) -> bool:
        return self._wide_layout

    def set_wide_layout(self, wide: bool) -> None:
        wide = bool(wide)
        if wide == self._wide_layout:
            return
        self._wide_layout = wide
        self._update_viewport_margins()

    def _update_viewport_margins(self) -> None:
        if self._wide_layout:
            side = self.MIN_SIDE_MARGIN
        else:
            side = max(self.MIN_SIDE_MARGIN, (self.width() - self.MAX_MEASURE) // 2)
        self.setViewportMargins(side, self.TOP_MARGIN, side, self.BOTTOM_MARGIN)

    def resizeEvent(self, event):
        self._update_viewport_margins()
        super().resizeEvent(event)

    def wheelEvent(self, event):
        # QTextEdit's own Ctrl+wheel zoom changes the widget font, which the
        # Markdown renderer overrides on the next render; route it to the
        # dialog's zoom instead so the two stay in step.
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y()
            if delta:
                self.zoom_requested.emit(1 if delta > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def contextMenuEvent(self, event) -> None:
        menu = self.createStandardContextMenu()
        selected = self.textCursor().selectedText().replace("\u2029", "\n").strip()
        if selected and "\n" not in selected and len(selected) <= 120:
            menu.addSeparator()
            snippet = selected if len(selected) <= 32 else selected[:31] + "…"
            find_action = menu.addAction(f'Find "{_escape_menu_text(snippet)}"')
            find_action.triggered.connect(
                lambda _checked=False, q=selected: (
                    self.search_selection_requested.emit(q)
                )
            )
        menu.exec(event.globalPos())
        menu.deleteLater()


class TranscriptViewerDialog(QDialog):
    """Non-modal reading window for meetings and transcripts as formatted Markdown.

    The owning tab or controller keeps a single instance and refreshes it
    through ``set_transcript``, ``set_batch_result``, or ``set_meeting_document``,
    so the window follows the active item rather than freezing on what it opened
    with. Text size, reading width, and window geometry persist for the session
    because the dialog is hidden on close, not destroyed.
    """

    copy_requested = pyqtSignal(str)
    edit_meeting_requested = pyqtSignal(str)
    open_web_requested = pyqtSignal(str)
    notes_requested = pyqtSignal(str)
    reload_requested = pyqtSignal(str)

    ZOOM_STEPS: Final[tuple[float, ...]] = (0.85, 1.0, 1.15, 1.3, 1.5, 1.75)
    DEFAULT_ZOOM_INDEX: Final[int] = 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fixed_text = ""
        self._raw_text: Optional[str] = None
        self._showing_raw = False
        self._zoom_index = self.DEFAULT_ZOOM_INDEX
        self._pages: tuple[_ViewerPage, ...] = ()
        self._page_plain_cache: dict[int, str] = {}
        self._headings: list[tuple[str, int, int]] = []

        # Meeting-specific metadata (empty when showing non-meeting transcripts).
        self._is_meeting = False
        self._meeting_id = ""
        self._meeting_ref = ""
        self._meeting_started_at = ""
        self._meeting_duration = ""
        self._meeting_participants: tuple[str, ...] = ()
        self._meeting_segment_count = 0
        self._spool_dir = ""
        self._can_edit = False
        self._can_annotate = False
        self._has_annotation = False
        self._web_available = False

        # In-document search state.
        self._search_matches: list[tuple[int, int]] = []
        self._search_index = -1
        self._other_match_page: Optional[int] = None
        self._find_bar_user_toggled = False
        self._status_override = ""

        self.setObjectName("transcriptViewerDialog")
        self.setWindowTitle("Transcript")
        self.setModal(False)
        self.setWindowFlag(Qt.WindowType.MSWindowsFixedSizeDialogHint, False)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setMinimumSize(560, 440)
        self.resize(940, 760)

        self._copy_feedback_timer = QTimer(self)
        self._copy_feedback_timer.setSingleShot(True)
        self._copy_feedback_timer.setInterval(1500)
        self._copy_feedback_timer.timeout.connect(self._reset_copy_button_label)

        self._status_reset_timer = QTimer(self)
        self._status_reset_timer.setSingleShot(True)
        self._status_reset_timer.setInterval(3000)
        self._status_reset_timer.timeout.connect(self._clear_status_override)

        self._setup_ui()
        self._setup_shortcuts()

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_header_bar())
        outer.addWidget(self._build_nav_bar())
        outer.addWidget(self._build_find_bar())

        self.view = _ReaderView()
        self.view.setObjectName("transcriptViewerText")
        self.view.zoom_requested.connect(self.zoom)
        self.view.search_selection_requested.connect(self.search_for)
        outer.addWidget(self.view, stretch=1)

        outer.addWidget(self._build_footer_bar())

        self._refresh_zoom_buttons()
        self._refresh_stats()

    def _build_header_bar(self) -> QFrame:
        """Row 1: Title on the left (elides cleanly) + action buttons on the right."""
        toolbar = QFrame(self)
        toolbar.setObjectName("transcriptViewerToolbar")
        self.toolbar = toolbar
        bar = QHBoxLayout(toolbar)
        bar.setContentsMargins(20, 10, 16, 10)
        bar.setSpacing(8)

        self.ref_badge = QToolButton(toolbar)
        self.ref_badge.setObjectName("transcriptViewerRef")
        self.ref_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ref_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.ref_badge.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.ref_badge.clicked.connect(self._copy_ref)
        self.ref_badge.hide()
        bar.addWidget(self.ref_badge)

        # Horizontal policy Ignored + stretch=1 ensures the title fills all
        # remaining space and elides cleanly without ever crowding or clipping
        # any toolbar button regardless of title length.
        self.title_label = ElidingLabel("Transcript")
        self.title_label.setObjectName("transcriptViewerTitle")
        self.title_label.setMinimumWidth(ElidingLabel.MINIMUM_WIDTH)
        self.title_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        bar.addWidget(self.title_label, stretch=1)

        find_key = self._key_text(QKeySequence.StandardKey.Find, "Ctrl+F")
        zoom_out_key = self._key_text(QKeySequence.StandardKey.ZoomOut, "Ctrl+-")
        zoom_in_key = self._key_text(QKeySequence.StandardKey.ZoomIn, "Ctrl++")
        save_key = self._key_text(QKeySequence.StandardKey.Save, "Ctrl+S")
        copy_key = self._key_text(QKeySequence.StandardKey.Copy, "Ctrl+C")

        self.find_btn = QPushButton("Find", toolbar)
        self.find_btn.setObjectName("transcriptViewerToolButton")
        self.find_btn.setCheckable(True)
        self.find_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.find_btn.setFixedHeight(28)
        self.find_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.find_btn.setToolTip(f"Search in document ({find_key})")
        self.find_btn.clicked.connect(self._on_find_btn_clicked)
        bar.addWidget(self.find_btn)

        zoom_group = QHBoxLayout()
        zoom_group.setContentsMargins(0, 0, 0, 0)
        zoom_group.setSpacing(2)
        self.zoom_out_btn = self._zoom_button("−", f"Smaller text ({zoom_out_key})")
        self.zoom_out_btn.clicked.connect(lambda: self.zoom(-1))
        self.zoom_reset_btn = QPushButton("100%", toolbar)
        self.zoom_reset_btn.setObjectName("transcriptViewerZoomReset")
        self.zoom_reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.zoom_reset_btn.setFixedHeight(28)
        self.zoom_reset_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.zoom_reset_btn.setToolTip("Reset text size (Ctrl+0)")
        self.zoom_reset_btn.clicked.connect(self.reset_zoom)
        self.zoom_in_btn = self._zoom_button("+", f"Larger text ({zoom_in_key})")
        self.zoom_in_btn.clicked.connect(lambda: self.zoom(1))
        zoom_group.addWidget(self.zoom_out_btn)
        zoom_group.addWidget(self.zoom_reset_btn)
        zoom_group.addWidget(self.zoom_in_btn)
        bar.addLayout(zoom_group)

        self.save_btn = QPushButton("Save ▾", toolbar)
        self.save_btn.setObjectName("transcriptViewerToolButton")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setFixedHeight(28)
        self.save_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.save_btn.setToolTip(f"Save, export, or print ({save_key})")
        self.save_btn.clicked.connect(self._show_save_menu)
        bar.addWidget(self.save_btn)

        self.copy_btn = QPushButton("Copy", toolbar)
        self.copy_btn.setObjectName("transcriptViewerCopyButton")
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setFixedHeight(28)
        self.copy_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.copy_btn.setToolTip(f"Copy the current view ({copy_key})")
        self.copy_btn.clicked.connect(self._copy_shown_text)
        bar.addWidget(self.copy_btn)

        self.more_btn = QPushButton("⋯", toolbar)
        self.more_btn.setObjectName("transcriptViewerZoomButton")
        self.more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_btn.setFixedSize(28, 28)
        self.more_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.more_btn.setAccessibleName("More actions")
        self.more_btn.setToolTip("More reading, copy, and meeting actions")
        self.more_btn.clicked.connect(self._show_more_menu)
        bar.addWidget(self.more_btn)
        return toolbar

    def _build_nav_bar(self) -> QFrame:
        """Row 2: Dedicated row for page tabs, Fixed/Raw switch, and Sections jump."""
        nav_bar = QFrame(self)
        nav_bar.setObjectName("transcriptViewerNavBar")
        self.nav_bar = nav_bar
        nav = QHBoxLayout(nav_bar)
        nav.setContentsMargins(20, 4, 16, 4)
        nav.setSpacing(10)

        self.page_tabs = QTabBar(nav_bar)
        self.page_tabs.setObjectName("transcriptViewerTabs")
        self.page_tabs.setDocumentMode(True)
        self.page_tabs.setDrawBase(False)
        self.page_tabs.setExpanding(False)
        self.page_tabs.setUsesScrollButtons(True)
        self.page_tabs.setElideMode(Qt.TextElideMode.ElideNone)
        self.page_tabs.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.page_tabs.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.page_tabs.currentChanged.connect(self._on_page_changed)
        self.page_tabs.hide()
        nav.addWidget(self.page_tabs, stretch=1)
        self.screenshots_btn = QPushButton("Screenshots", nav_bar)
        self.screenshots_btn.setObjectName("transcriptViewerToolButton")
        self.screenshots_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.screenshots_btn.setFixedHeight(26)
        self.screenshots_btn.clicked.connect(self._show_screenshots)
        self.screenshots_btn.hide()
        nav.addWidget(self.screenshots_btn)

        self._toolbar_spacer = QWidget(nav_bar)
        self._toolbar_spacer.setObjectName("transcriptViewerToolbarSpacer")
        nav.addWidget(self._toolbar_spacer, stretch=1)

        self.version_toggle = QWidget(nav_bar)
        self.version_toggle.setObjectName("transcriptSwitchRow")
        self.version_toggle.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        version_row = QHBoxLayout(self.version_toggle)
        version_row.setContentsMargins(0, 0, 0, 0)
        version_row.setSpacing(0)
        switch = QFrame(self.version_toggle)
        switch.setObjectName("transcriptSwitch")
        switch_layout = QHBoxLayout(switch)
        switch_layout.setContentsMargins(2, 2, 2, 2)
        switch_layout.setSpacing(2)
        self._version_group = QButtonGroup(self)
        self.fixed_btn = QPushButton("AI", switch)
        self.fixed_btn.setToolTip("The text after AI cleanup")
        self.raw_btn = QPushButton("Original", switch)
        self.raw_btn.setToolTip("What you said, before AI cleanup")
        for btn in (self.fixed_btn, self.raw_btn):
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setObjectName("transcriptSwitchBtn")
            btn.setFixedHeight(24)
            btn.setSizePolicy(
                QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
            )
            self._version_group.addButton(btn)
            switch_layout.addWidget(btn)
        version_row.addWidget(switch)
        self.fixed_btn.setChecked(True)
        self.fixed_btn.toggled.connect(self._on_version_toggled)
        self.raw_btn.toggled.connect(self._on_version_toggled)
        self.version_toggle.hide()
        nav.addWidget(self.version_toggle)

        self.sections_btn = QPushButton("Sections ▾", nav_bar)
        self.sections_btn.setObjectName("transcriptViewerToolButton")
        self.sections_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sections_btn.setFixedHeight(26)
        self.sections_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.sections_btn.setToolTip("Jump to a section heading")
        self.sections_btn.clicked.connect(self._show_sections_menu)
        self.sections_btn.hide()
        nav.addWidget(self.sections_btn)

        nav_bar.hide()
        return nav_bar

    def _build_find_bar(self) -> QFrame:
        """Row 3: Collapsible in-document search bar with match counter & options."""
        find_bar = QFrame(self)
        find_bar.setObjectName("transcriptViewerFindBar")
        self.find_bar = find_bar
        row = QHBoxLayout(find_bar)
        row.setContentsMargins(20, 7, 16, 7)
        row.setSpacing(6)

        find_key = self._key_text(QKeySequence.StandardKey.Find, "Ctrl+F")
        self.find_input = _FindLineEdit(find_bar)
        self.find_input.setObjectName("transcriptViewerSearchInput")
        self.find_input.setPlaceholderText(f"Search in document… ({find_key})")
        self.find_input.setClearButtonEnabled(True)
        self.find_input.setMinimumWidth(140)
        self.find_input.setFixedHeight(28)
        self.find_input.textChanged.connect(self._on_search_changed)
        self.find_input.next_requested.connect(self.find_next)
        self.find_input.prev_requested.connect(self.find_prev)
        self.find_input.escape_requested.connect(self.close_find_bar)
        row.addWidget(self.find_input, stretch=1)

        self.find_status_label = QLabel("", find_bar)
        self.find_status_label.setObjectName("transcriptViewerFindStatus")
        self.find_status_label.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.find_status_label.hide()
        row.addWidget(self.find_status_label)

        self.find_other_page_btn = QPushButton("", find_bar)
        self.find_other_page_btn.setObjectName("transcriptViewerFindJumpBtn")
        self.find_other_page_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.find_other_page_btn.setFixedHeight(26)
        self.find_other_page_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.find_other_page_btn.clicked.connect(self._jump_to_other_match_page)
        self.find_other_page_btn.hide()
        row.addWidget(self.find_other_page_btn)

        self.find_prev_btn = self._find_nav_button(
            "↑", "Previous match (Shift+Enter / Shift+F3)", "Previous match"
        )
        self.find_prev_btn.clicked.connect(self.find_prev)
        self.find_next_btn = self._find_nav_button(
            "↓", "Next match (Enter / F3)", "Next match"
        )
        self.find_next_btn.clicked.connect(self.find_next)
        row.addWidget(self.find_prev_btn)
        row.addWidget(self.find_next_btn)

        self.case_btn = QPushButton("Aa", find_bar)
        self.case_btn.setObjectName("transcriptViewerFindToggleBtn")
        self.case_btn.setCheckable(True)
        self.case_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.case_btn.setFixedSize(28, 26)
        self.case_btn.setToolTip("Match case")
        self.case_btn.setAccessibleName("Match case")
        self.case_btn.toggled.connect(lambda _c: self._run_search(jump=True))
        row.addWidget(self.case_btn)

        self.whole_word_btn = QPushButton("W", find_bar)
        self.whole_word_btn.setObjectName("transcriptViewerFindToggleBtn")
        self.whole_word_btn.setCheckable(True)
        self.whole_word_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.whole_word_btn.setFixedSize(26, 26)
        self.whole_word_btn.setToolTip("Match whole words")
        self.whole_word_btn.setAccessibleName("Match whole words")
        self.whole_word_btn.toggled.connect(lambda _c: self._run_search(jump=True))
        row.addWidget(self.whole_word_btn)

        self.find_close_btn = self._find_nav_button(
            "×", "Close search (Esc)", "Close search"
        )
        self.find_close_btn.clicked.connect(self.close_find_bar)
        row.addWidget(self.find_close_btn)

        self.find_prev_btn.setEnabled(False)
        self.find_next_btn.setEnabled(False)
        find_bar.hide()
        return find_bar

    def _build_footer_bar(self) -> QFrame:
        """Row 5: Reading stats, meeting metadata, and quick meeting actions."""
        footer = QFrame(self)
        footer.setObjectName("transcriptViewerFooter")
        self.footer = footer
        row = QHBoxLayout(footer)
        row.setContentsMargins(20, 7, 16, 7)
        row.setSpacing(8)

        self.stats_label = ElidingLabel("")
        self.stats_label.setObjectName("transcriptViewerStats")
        self.stats_label.setMinimumWidth(ElidingLabel.MINIMUM_WIDTH)
        self.stats_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        row.addWidget(self.stats_label, stretch=1)

        self.edit_btn = QPushButton("Edit…", footer)
        self.edit_btn.setObjectName("transcriptViewerFooterBtn")
        self.edit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.edit_btn.setFixedHeight(26)
        self.edit_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.edit_btn.setToolTip("Edit meeting title, notes, and speakers")
        self.edit_btn.clicked.connect(self._on_edit_clicked)
        self.edit_btn.hide()
        row.addWidget(self.edit_btn)

        self.notes_btn = QPushButton("Agent Notes", footer)
        self.notes_btn.setObjectName("transcriptViewerFooterBtn")
        self.notes_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.notes_btn.setFixedHeight(26)
        self.notes_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.notes_btn.setToolTip("View or edit attached agent notes and tags")
        self.notes_btn.clicked.connect(self._on_notes_clicked)
        self.notes_btn.hide()
        row.addWidget(self.notes_btn)

        self.web_btn = QPushButton("Open in Web UI", footer)
        self.web_btn.setObjectName("transcriptViewerFooterBtn")
        self.web_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.web_btn.setFixedHeight(26)
        self.web_btn.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.web_btn.setToolTip("Open this meeting's interactive web dashboard")
        self.web_btn.clicked.connect(self._on_web_clicked)
        self.web_btn.hide()
        row.addWidget(self.web_btn)
        return footer

    @staticmethod
    def _key_text(key: QKeySequence.StandardKey, fallback: str) -> str:
        return (
            QKeySequence(key).toString(QKeySequence.SequenceFormat.NativeText)
            or fallback
        )

    @staticmethod
    def _zoom_button(text: str, tooltip: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("transcriptViewerZoomButton")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setToolTip(tooltip)
        button.setFixedSize(28, 28)
        button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return button

    def _find_nav_button(
        self, text: str, tooltip: str, accessible_name: str
    ) -> QPushButton:
        button = QPushButton(text, self.find_bar)
        button.setObjectName("transcriptViewerFindNavBtn")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setToolTip(tooltip)
        button.setAccessibleName(accessible_name)
        button.setFixedSize(26, 26)
        button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        return button

    def _setup_shortcuts(self) -> None:
        for keys, handler in (
            (QKeySequence.StandardKey.Copy, self._copy_shortcut),
            (QKeySequence("Ctrl+Shift+C"), self.copy_plain_text),
            (QKeySequence.StandardKey.Find, self.open_find_bar),
            (QKeySequence.StandardKey.FindNext, self.find_next),
            (QKeySequence.StandardKey.FindPrevious, self.find_prev),
            (QKeySequence("Ctrl+G"), self.find_next),
            (QKeySequence("Ctrl+Shift+G"), self.find_prev),
            (QKeySequence.StandardKey.Save, self.save_as_markdown),
            (QKeySequence.StandardKey.Print, self.print_document),
            (QKeySequence.StandardKey.ZoomIn, lambda: self.zoom(1)),
            (QKeySequence("Ctrl+="), lambda: self.zoom(1)),
            (QKeySequence.StandardKey.ZoomOut, lambda: self.zoom(-1)),
            (QKeySequence("Ctrl+0"), self.reset_zoom),
            (QKeySequence(Qt.Key.Key_F5), self._on_reload_requested),
        ):
            shortcut = QShortcut(keys, self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(handler)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if not self.find_bar.isHidden() and (
                self.find_input.hasFocus() or self.find_input.text()
            ):
                self.close_find_bar()
                event.accept()
                return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        ):
            if hasattr(self, "view") and self._search_matches:
                self._apply_search_highlights()

    # ------------------------------------------------------------------
    # Document loading
    # ------------------------------------------------------------------

    def _clear_meeting_context(self) -> None:
        self._is_meeting = False
        self._meeting_id = ""
        self._meeting_ref = ""
        self._meeting_started_at = ""
        self._meeting_duration = ""
        self._meeting_participants = ()
        self._meeting_segment_count = 0
        self._spool_dir = ""
        self._can_edit = False
        self._can_annotate = False
        self._has_annotation = False
        self._web_available = False
        self._sync_meeting_chrome()

    def _show_screenshots(self) -> None:
        from ui_qt.dialogs.meeting_screenshots import MeetingScreenshots

        MeetingScreenshots(self._spool_dir, self).exec()

    def _sync_meeting_chrome(self) -> None:
        if self._meeting_ref:
            self.ref_badge.setText(self._meeting_ref)
            self.ref_badge.setToolTip(
                f"Click to copy meeting reference {self._meeting_ref}"
            )
            self.ref_badge.setAccessibleName(
                f"Copy reference {self._meeting_ref}"
            )
            self.ref_badge.show()
        else:
            self.ref_badge.hide()

        has_id = bool(self._is_meeting and self._meeting_id)
        from meeting.persist.screenshots import list_screenshots

        count = len(list_screenshots(self._spool_dir)) if has_id else 0
        self.screenshots_btn.setText(f"Screenshots ({count})")
        self.screenshots_btn.setVisible(count > 0)
        self.edit_btn.setVisible(has_id and self._can_edit)
        self.notes_btn.setVisible(has_id and self._can_annotate)
        if self._has_annotation:
            self.notes_btn.setText("✦ Agent Notes")
        else:
            self.notes_btn.setText("Agent Notes")
        self.web_btn.setVisible(has_id and self._web_available)

    def set_transcript(
        self, text: str, raw: Optional[str] = None, title: str = ""
    ) -> None:
        """Show ``text``, with ``raw`` behind the Raw switch when it differs."""
        self._clear_meeting_context()
        self._set_pages((_ViewerPage("Transcript", text or "", raw),), title)

    def set_meeting_document(
        self, document: dict, *, keep_page: bool = False
    ) -> None:
        """Show a meeting's structured pages (report, notes, transcript, etc.)."""
        doc = document if isinstance(document, dict) else {}
        new_meeting_id = str(doc.get("meeting_id") or "").strip()
        same_meeting = bool(
            keep_page and new_meeting_id and new_meeting_id == self._meeting_id
        )
        previous_label = (
            self._pages[self.page_tabs.currentIndex()].label
            if same_meeting and 0 <= self.page_tabs.currentIndex() < len(self._pages)
            else ""
        )
        previous_scroll = (
            self.view.verticalScrollBar().value() if same_meeting else 0
        )

        self._is_meeting = True
        self._meeting_id = new_meeting_id
        self._meeting_ref = str(doc.get("ref") or "").strip()
        self._meeting_started_at = str(doc.get("started_at") or "").strip()
        self._meeting_duration = str(doc.get("duration") or "").strip()
        participants = doc.get("participants") or ()
        self._meeting_participants = tuple(
            str(p).strip() for p in participants if str(p).strip()
        )
        try:
            self._meeting_segment_count = max(0, int(doc.get("segment_count") or 0))
        except (TypeError, ValueError):
            self._meeting_segment_count = 0
        spool = str(doc.get("spool_dir") or "").strip()
        self._spool_dir = (
            os.path.abspath(spool)
            if spool and os.path.isdir(os.path.abspath(spool))
            else ""
        )
        self._can_edit = bool(doc.get("can_edit"))
        self._can_annotate = bool(doc.get("can_annotate"))
        self._has_annotation = bool(doc.get("has_annotation"))
        self._web_available = bool(
            doc.get("web_available", bool(new_meeting_id))
        )
        self._sync_meeting_chrome()

        title = str(doc.get("title") or "Meeting")
        raw_pages = list(doc.get("pages") or [])
        pages = [
            _ViewerPage(
                str(p.get("label") or "Meeting"),
                str(p.get("text") or ""),
                p.get("raw"),
                str(p.get("tooltip") or ""),
            )
            for p in raw_pages
            if isinstance(p, dict)
        ]
        if not pages:
            pages = [_ViewerPage("Meeting", "")]

        target_index = 0
        if same_meeting and previous_label:
            for idx, page in enumerate(pages):
                if page.label == previous_label:
                    target_index = idx
                    break
        elif not same_meeting:
            # Clear stale search text when switching to a different meeting.
            self.find_input.blockSignals(True)
            self.find_input.clear()
            self.find_input.blockSignals(False)

        self._set_pages(tuple(pages), title, initial_index=target_index)
        self.setWindowTitle(f"Meeting — {title}" if title else "Meeting")

        if same_meeting:
            sb = self.view.verticalScrollBar()
            sb.setValue(min(previous_scroll, sb.maximum()))
        elif not self._find_bar_user_toggled:
            # Show the search bar by default when opening a meeting reader so
            # search is immediately visible without hunting for a shortcut.
            self._set_find_bar_visible(True, focus=False, user_initiated=False)

    def set_batch_result(
        self,
        result: BatchResult,
        overview: str,
        overview_raw: Optional[str] = None,
        title: str = "",
    ) -> None:
        """Show navigation for every completed transcript in ``result``."""
        self._clear_meeting_context()
        completed = [item for item in result.items if item.succeeded]
        if len(completed) < 2:
            self.set_transcript(overview, overview_raw, title)
            return

        pages = [
            _ViewerPage(
                "Overview",
                overview or "",
                overview_raw,
                "All completed transcriptions",
            )
        ]
        for position, item_result in enumerate(completed, start=1):
            name = item_result.item.source_name
            pages.append(
                _ViewerPage(
                    f"Trans. {position}",
                    format_batch_transcript(((name, item_result.text),)),
                    (
                        format_batch_transcript(((name, item_result.raw_text),))
                        if item_result.raw_text
                        else None
                    ),
                    name,
                )
            )

        cleanup_ran = bool(
            result.combined_cleanup_provider
            or result.combined_cleanup_model
            or any(
                item.cleanup_provider or item.cleanup_model for item in completed
            )
        )
        if cleanup_ran:
            pages.append(
                _ViewerPage(
                    "AI Output",
                    overview or "",
                    tooltip="Output after AI cleanup",
                )
            )
        self._set_pages(tuple(pages), title)

    def _set_pages(
        self,
        pages: tuple[_ViewerPage, ...],
        title: str,
        *,
        initial_index: int = 0,
    ) -> None:
        self._pages = pages
        self._page_plain_cache.clear()
        self.title_label.setText(title or "Transcript")
        self.setWindowTitle(f"Transcript — {title}" if title else "Transcript")

        self.page_tabs.blockSignals(True)
        while self.page_tabs.count():
            self.page_tabs.removeTab(0)
        for page in pages:
            index = self.page_tabs.addTab(literal_ampersands(page.label))
            if page.tooltip:
                self.page_tabs.setTabToolTip(index, page.tooltip)
        clamped = max(0, min(initial_index, len(pages) - 1)) if pages else 0
        self.page_tabs.setCurrentIndex(clamped)
        self.page_tabs.blockSignals(False)
        show_tabs = len(pages) > 1
        self.page_tabs.setVisible(show_tabs)
        self._toolbar_spacer.setVisible(not show_tabs)
        self._show_page(clamped)

    def _on_page_changed(self, index: int) -> None:
        self._show_page(index)

    def _show_page(self, index: int) -> None:
        if not 0 <= index < len(self._pages):
            return
        page = self._pages[index]
        self._fixed_text = page.text or ""
        self._raw_text = page.raw if page.raw and page.raw != page.text else None
        self.version_toggle.setVisible(self._raw_text is not None)
        self.fixed_btn.blockSignals(True)
        self.raw_btn.blockSignals(True)
        self.fixed_btn.setChecked(True)
        self.raw_btn.setChecked(False)
        self.fixed_btn.blockSignals(False)
        self.raw_btn.blockSignals(False)
        self._showing_raw = False
        self._render()

    def clear(self) -> None:
        self._clear_meeting_context()
        self.set_transcript("", None)

    def shown_text(self) -> str:
        if self._showing_raw and self._raw_text is not None:
            return self._raw_text
        return self._fixed_text

    def shown_plain_text(self) -> str:
        if self._showing_raw and self._raw_text is not None:
            return self._raw_text
        return self.view.toPlainText()

    # ------------------------------------------------------------------
    # Typography, zoom, rendering, and headings
    # ------------------------------------------------------------------

    @property
    def zoom_factor(self) -> float:
        return self.ZOOM_STEPS[self._zoom_index]

    def zoom(self, direction: int) -> None:
        index = max(0, min(len(self.ZOOM_STEPS) - 1, self._zoom_index + direction))
        if index == self._zoom_index:
            return
        self._zoom_index = index
        self._refresh_zoom_buttons()
        self._render(keep_position=True)

    def refresh_typography(self) -> None:
        self._render(keep_position=True)

    def reset_zoom(self) -> None:
        if self._zoom_index == self.DEFAULT_ZOOM_INDEX:
            return
        self._zoom_index = self.DEFAULT_ZOOM_INDEX
        self._refresh_zoom_buttons()
        self._render(keep_position=True)

    def _refresh_zoom_buttons(self) -> None:
        self.zoom_out_btn.setEnabled(self._zoom_index > 0)
        self.zoom_in_btn.setEnabled(self._zoom_index < len(self.ZOOM_STEPS) - 1)
        pct = round(self.zoom_factor * 100)
        self.zoom_reset_btn.setText(f"{pct}%")
        self.zoom_reset_btn.setEnabled(self._zoom_index != self.DEFAULT_ZOOM_INDEX)

    def _on_version_toggled(self, checked: bool) -> None:
        if not checked:
            return
        self._showing_raw = self.raw_btn.isChecked()
        self._render()

    def _render(self, *, keep_position: bool = False) -> None:
        scrollbar = self.view.verticalScrollBar()
        fraction = 0.0
        if keep_position and scrollbar.maximum() > 0:
            fraction = scrollbar.value() / scrollbar.maximum()
        render_markdown(
            self.view.document(),
            self.shown_text(),
            READER_STYLE.scaled(current_ui_font_scale() * self.zoom_factor),
        )
        has_text = bool(self.shown_text().strip())
        self.copy_btn.setEnabled(has_text)
        self.save_btn.setEnabled(has_text)

        # Cache plain text of the currently shown fixed page for cross-page search.
        cur_idx = self.page_tabs.currentIndex()
        if not self._showing_raw and 0 <= cur_idx < len(self._pages):
            self._page_plain_cache[cur_idx] = self.view.toPlainText()

        self._extract_headings()
        self._sync_nav_bar_visibility()
        self._refresh_stats()
        self._run_search(jump=not keep_position, preserve_index=keep_position)

        if keep_position:
            scrollbar.setValue(round(fraction * scrollbar.maximum()))

    def _extract_headings(self) -> None:
        headings: list[tuple[str, int, int]] = []
        block = self.view.document().begin()
        while block.isValid():
            level = block.blockFormat().headingLevel()
            if level > 0:
                text = block.text().strip()
                if text:
                    headings.append((text, level, block.position()))
            block = block.next()
        self._headings = headings
        has_sections = len(headings) >= 2 or any(lvl >= 2 for _, lvl, _ in headings)
        self.sections_btn.setVisible(has_sections)

    def _sync_nav_bar_visibility(self) -> None:
        show_nav = (
            not self.page_tabs.isHidden()
            or not self.version_toggle.isHidden()
            or not self.sections_btn.isHidden()
            or not self.screenshots_btn.isHidden()
        )
        self.nav_bar.setVisible(show_nav)

    def headings(self) -> list[tuple[str, int, int]]:
        """Return ``[(text, level, block_position), ...]`` for the active page."""
        return list(self._headings)

    def jump_to_heading(self, position: int) -> None:
        cursor = QTextCursor(self.view.document())
        cursor.setPosition(max(0, position))
        self.view.setTextCursor(cursor)
        rect = self.view.cursorRect(cursor)
        bar = self.view.verticalScrollBar()
        bar.setValue(max(0, bar.value() + rect.top() - 12))

    def _show_sections_menu(self) -> None:
        if not self._headings:
            return
        menu = context_menu(self)
        min_level = min(level for _, level, _ in self._headings)
        for text, level, pos in self._headings:
            indent = "    " * max(0, level - min_level)
            clipped = text if len(text) <= 56 else text[:55] + "…"
            action = menu.addAction(f"{indent}{_escape_menu_text(clipped)}")
            action.triggered.connect(
                lambda _checked=False, p=pos: self.jump_to_heading(p)
            )
        menu.exec(
            self.sections_btn.mapToGlobal(self.sections_btn.rect().bottomLeft())
        )
        menu.deleteLater()

    # ------------------------------------------------------------------
    # Search / Find in document (and across pages)
    # ------------------------------------------------------------------

    def _on_find_btn_clicked(self, checked: bool) -> None:
        if checked:
            self._set_find_bar_visible(True, focus=True, user_initiated=True)
        else:
            self.close_find_bar()

    def _set_find_bar_visible(
        self, visible: bool, *, focus: bool, user_initiated: bool
    ) -> None:
        if user_initiated:
            self._find_bar_user_toggled = True
        self.find_bar.setVisible(visible)
        self.find_btn.blockSignals(True)
        self.find_btn.setChecked(visible)
        self.find_btn.blockSignals(False)
        if visible and focus:
            self.find_input.setFocus()
            self.find_input.selectAll()

    def open_find_bar(self) -> None:
        """Open and focus the find bar, pre-filling single-line view selection."""
        selected = self.view.textCursor().selectedText().replace("\u2029", "\n").strip()
        if selected and "\n" not in selected and len(selected) <= 120:
            self.find_input.setText(selected)
        self._set_find_bar_visible(True, focus=True, user_initiated=True)

    def search_for(self, query: str) -> None:
        """Open the find bar and search for ``query``."""
        self._set_find_bar_visible(True, focus=True, user_initiated=True)
        self.find_input.setText(query)
        self.find_input.selectAll()

    def close_find_bar(self) -> None:
        """Hide the find bar, clear active highlights, and return focus to the text."""
        self._find_bar_user_toggled = True
        if self.find_input.text():
            self.find_input.blockSignals(True)
            self.find_input.clear()
            self.find_input.blockSignals(False)
        self._search_matches = []
        self._search_index = -1
        self._other_match_page = None
        self.view.setExtraSelections([])
        self._update_find_controls()
        self._set_find_bar_visible(False, focus=False, user_initiated=True)
        self.view.setFocus()

    def _on_search_changed(self, _text: str) -> None:
        self._run_search(jump=True)

    def _find_flags(self) -> QTextDocument.FindFlag:
        flags = QTextDocument.FindFlag(0)
        if self.case_btn.isChecked():
            flags |= QTextDocument.FindFlag.FindCaseSensitively
        if self.whole_word_btn.isChecked():
            flags |= QTextDocument.FindFlag.FindWholeWords
        return flags

    def _run_search(
        self, *, jump: bool = True, preserve_index: bool = False
    ) -> None:
        query = self.find_input.text()
        prev_index = self._search_index
        self._search_matches = []
        self._search_index = -1
        self._other_match_page = None

        if not query:
            self.view.setExtraSelections([])
            self._update_find_controls()
            return

        doc = self.view.document()
        flags = self._find_flags()
        pos = 0
        while True:
            match = doc.find(query, pos, flags)
            if match.isNull():
                break
            start = match.selectionStart()
            end = match.selectionEnd()
            if end <= start:
                break
            self._search_matches.append((start, end))
            pos = end

        if self._search_matches:
            if preserve_index and 0 <= prev_index < len(self._search_matches):
                self._search_index = prev_index
            else:
                self._search_index = 0
            self._apply_search_highlights()
            if jump:
                self._scroll_to_active_match()
        else:
            self.view.setExtraSelections([])
            self._check_other_pages_for_matches(query)

        self._update_find_controls()

    def _plain_text_for_page(self, index: int) -> str:
        cached = self._page_plain_cache.get(index)
        if cached is not None:
            return cached
        if not 0 <= index < len(self._pages):
            return ""
        doc = QTextDocument()
        doc.setMarkdown(
            self._pages[index].text or "",
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub,
        )
        plain = doc.toPlainText()
        self._page_plain_cache[index] = plain
        return plain

    def _check_other_pages_for_matches(self, query: str) -> None:
        if len(self._pages) <= 1:
            self.find_other_page_btn.hide()
            return
        current_idx = self.page_tabs.currentIndex()
        case_sensitive = self.case_btn.isChecked()
        whole_word = self.whole_word_btn.isChecked()
        for idx in range(len(self._pages)):
            if idx == current_idx:
                continue
            count = _count_matches_in_text(
                self._plain_text_for_page(idx),
                query,
                case_sensitive=case_sensitive,
                whole_word=whole_word,
            )
            if count > 0:
                label = self._pages[idx].label
                self._other_match_page = idx
                self.find_other_page_btn.setText(f"{count} in {label} →")
                self.find_other_page_btn.setToolTip(
                    f"Switch to {label} ({count} matching "
                    f"{'result' if count == 1 else 'results'})"
                )
                self.find_other_page_btn.show()
                return
        self.find_other_page_btn.hide()

    def _jump_to_other_match_page(self) -> None:
        idx = self._other_match_page
        if idx is not None and 0 <= idx < self.page_tabs.count():
            self.page_tabs.setCurrentIndex(idx)

    def _apply_search_highlights(self) -> None:
        doc = self.view.document()
        other_fmt = QTextCharFormat()
        other_fmt.setBackground(token_color("warning", alpha=95))

        active_fmt = QTextCharFormat()
        active_fmt.setBackground(token_color("accent"))
        active_fmt.setForeground(token_color("on-accent"))

        selections: list[QTextEdit.ExtraSelection] = []
        for idx, (start, end) in enumerate(self._search_matches):
            cursor = QTextCursor(doc)
            cursor.setPosition(start)
            cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
            extra = QTextEdit.ExtraSelection()
            extra.cursor = cursor
            extra.format = active_fmt if idx == self._search_index else other_fmt
            selections.append(extra)
        self.view.setExtraSelections(selections)

    def _scroll_to_active_match(self) -> None:
        if not 0 <= self._search_index < len(self._search_matches):
            return
        start, _end = self._search_matches[self._search_index]
        cursor = QTextCursor(self.view.document())
        cursor.setPosition(start)
        self.view.setTextCursor(cursor)
        rect = self.view.cursorRect(cursor)
        viewport_h = self.view.viewport().height()
        if viewport_h > 0 and (rect.top() < 24 or rect.bottom() > viewport_h - 24):
            bar = self.view.verticalScrollBar()
            target = bar.value() + rect.center().y() - viewport_h // 2
            bar.setValue(max(bar.minimum(), min(bar.maximum(), target)))
        else:
            self.view.ensureCursorVisible()

    def _update_find_controls(self) -> None:
        query = self.find_input.text()
        total = len(self._search_matches)
        has_matches = total > 0
        self.find_prev_btn.setEnabled(has_matches)
        self.find_next_btn.setEnabled(has_matches)
        if not query:
            self.find_status_label.hide()
            self.find_other_page_btn.hide()
            self.find_status_label.setProperty("noMatches", False)
            return
        if has_matches:
            self.find_status_label.setText(f"{self._search_index + 1} of {total}")
            self.find_status_label.setProperty("noMatches", False)
            self.find_other_page_btn.hide()
        else:
            self.find_status_label.setText("No matches")
            self.find_status_label.setProperty("noMatches", True)
        self.find_status_label.style().unpolish(self.find_status_label)
        self.find_status_label.style().polish(self.find_status_label)
        self.find_status_label.show()

    def find_next(self) -> None:
        """Advance to the next search match (wrapping around)."""
        if not self._search_matches:
            if self.find_input.text() and self._other_match_page is not None:
                self._jump_to_other_match_page()
            return
        self._search_index = (self._search_index + 1) % len(self._search_matches)
        self._apply_search_highlights()
        self._scroll_to_active_match()
        self._update_find_controls()

    def find_prev(self) -> None:
        """Move to the previous search match (wrapping around)."""
        if not self._search_matches:
            return
        self._search_index = (self._search_index - 1) % len(self._search_matches)
        self._apply_search_highlights()
        self._scroll_to_active_match()
        self._update_find_controls()

    # ------------------------------------------------------------------
    # Copy, Save / Export, Print, and More menu
    # ------------------------------------------------------------------

    def _copy_shortcut(self) -> None:
        if self.find_input.hasFocus() and self.find_input.hasSelectedText():
            self.find_input.copy()
            return
        selected = (
            self.view.textCursor().selectedText().replace("\u2029", "\n")
        )
        if selected:
            self.copy_requested.emit(selected)
            self._flash_status("Copied selection")
            return
        self._copy_shown_text()

    def _copy_shown_text(self) -> None:
        text = self.shown_text().strip()
        if text:
            self.copy_requested.emit(text)
            self._flash_copy_feedback()

    def copy_plain_text(self) -> None:
        """Copy the rendered view as plain text (without Markdown syntax)."""
        text = self.shown_plain_text().strip()
        if text:
            self.copy_requested.emit(text)
            self._flash_status("Copied plain text")

    def _full_document_page(self) -> Optional[_ViewerPage]:
        for page in self._pages:
            if page.label == "Full Document" and page.text.strip():
                return page
        return None

    def _copy_full_document(self) -> None:
        page = self._full_document_page()
        if page is not None:
            self.copy_requested.emit(page.text.strip())
            self._flash_status("Copied full meeting")

    def _copy_ref(self) -> None:
        if not self._meeting_ref:
            return
        self.copy_requested.emit(self._meeting_ref)
        self._flash_status(f"Copied reference {self._meeting_ref}")

    def _flash_copy_feedback(self) -> None:
        self.copy_btn.setText("Copied")
        self._copy_feedback_timer.start()

    def _reset_copy_button_label(self) -> None:
        self.copy_btn.setText("Copy")

    def _flash_status(self, message: str) -> None:
        self._status_override = message
        self.stats_label.setText(message)
        self._status_reset_timer.start()

    def _clear_status_override(self) -> None:
        self._status_override = ""
        self._refresh_stats()

    def _refresh_stats(self) -> None:
        if self._status_override:
            return
        plain = self.shown_plain_text().strip()
        parts: list[str] = []
        if self._is_meeting:
            if self._meeting_started_at:
                parts.append(self._meeting_started_at)
            if self._meeting_duration:
                parts.append(self._meeting_duration)
            if self._meeting_participants:
                n = len(self._meeting_participants)
                parts.append(f"{n} {'speaker' if n == 1 else 'speakers'}")
        if plain:
            words = len(_WORDS_RE.findall(plain))
            minutes = max(1, round(words / 220))
            parts.append(f"{words:,} {'word' if words == 1 else 'words'}")
            parts.append(f"~{minutes} min read")
        elif not parts:
            parts.append("Empty")
        self.stats_label.setText(" · ".join(parts))

    def _default_save_path(self, extension: str, *, suffix: str = "") -> str:
        fallback = "meeting" if self._is_meeting else "transcript"
        stem = _safe_filename_stem(self.title_label.text(), fallback=fallback)
        if suffix:
            stem = f"{stem}_{suffix}"
        return str(_default_export_dir() / f"{stem}.{extension}")

    def _write_text_file(
        self, title: str, default_name: str, file_filter: str, content: str
    ) -> Optional[Path]:
        if not content.strip():
            return None
        path_str, _ = QFileDialog.getSaveFileName(
            self, title, default_name, file_filter
        )
        if not path_str:
            return None
        target = Path(path_str)
        try:
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not save viewer document to %s: %s", target, exc)
            QMessageBox.warning(
                self,
                "Could Not Save File",
                f"OpenWhisper could not save the file:\n{exc}",
            )
            return None
        self._flash_status(f"Saved {target.name}")
        return target

    def save_as_markdown(self) -> Optional[Path]:
        """Save the currently shown view to a Markdown (.md) file."""
        text = self.shown_text().strip()
        if not text:
            return None
        return self._write_text_file(
            "Save as Markdown",
            self._default_save_path("md"),
            "Markdown Files (*.md);;All Files (*)",
            text + "\n",
        )

    def save_full_meeting_markdown(self) -> Optional[Path]:
        """Save the complete meeting document to a Markdown (.md) file."""
        page = self._full_document_page()
        if page is None:
            return self.save_as_markdown()
        return self._write_text_file(
            "Save Full Meeting as Markdown",
            self._default_save_path("md", suffix="full"),
            "Markdown Files (*.md);;All Files (*)",
            page.text.strip() + "\n",
        )

    def save_as_text(self) -> Optional[Path]:
        """Save the currently shown view to a plain text (.txt) file."""
        text = self.shown_plain_text().strip()
        if not text:
            return None
        return self._write_text_file(
            "Save as Plain Text",
            self._default_save_path("txt"),
            "Text Files (*.txt);;All Files (*)",
            text + "\n",
        )

    def save_as_html(self) -> Optional[Path]:
        """Save the currently shown view as a standalone light-styled HTML file."""
        text = self.shown_text().strip()
        if not text:
            return None
        doc = _build_printable_document(text)
        raw_html = doc.toHtml()
        # Constrain reading measure in standalone browser viewing.
        page_css = (
            "<style>"
            "body{max-width:780px;margin:36px auto;padding:0 24px;"
            "background:#ffffff;color:#1d1d1f;}"
            "</style>"
        )
        if "</head>" in raw_html:
            html_out = raw_html.replace("</head>", f"{page_css}</head>", 1)
        else:
            html_out = page_css + raw_html
        return self._write_text_file(
            "Save as HTML",
            self._default_save_path("html"),
            "HTML Files (*.html *.htm);;All Files (*)",
            html_out,
        )

    def export_pdf(self) -> Optional[Path]:
        """Export the current view to a light-styled PDF file."""
        text = self.shown_text().strip()
        if not text or not _print_support_available():
            return None
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export as PDF",
            self._default_save_path("pdf"),
            "PDF Files (*.pdf);;All Files (*)",
        )
        if not path_str:
            return None
        from PyQt6.QtPrintSupport import QPrinter

        target = Path(path_str)
        try:
            printer = QPrinter(QPrinter.PrinterMode.HighResolution)
            printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
            printer.setOutputFileName(str(target))
            doc = _build_printable_document(text)
            doc.print(printer)
        except Exception as exc:
            logger.warning("Could not export PDF to %s: %s", target, exc)
            QMessageBox.warning(
                self,
                "Could Not Export PDF",
                f"OpenWhisper could not export the PDF:\n{exc}",
            )
            return None
        self._flash_status(f"Exported {target.name}")
        return target

    def print_document(self) -> None:
        """Open the system print dialog with light-themed typography."""
        text = self.shown_text().strip()
        if not text or not _print_support_available():
            return
        from PyQt6.QtPrintSupport import QPrintDialog, QPrinter

        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        dialog = QPrintDialog(printer, self)
        dialog.setWindowTitle("Print")
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                doc = _build_printable_document(text)
                doc.print(printer)
        finally:
            dialog.deleteLater()

    def _show_save_menu(self) -> None:
        has_text = bool(self.shown_text().strip())
        menu = context_menu(self)
        save_key = self._key_text(QKeySequence.StandardKey.Save, "Ctrl+S")
        print_key = self._key_text(QKeySequence.StandardKey.Print, "Ctrl+P")

        md_act = menu.addAction(f"Save as Markdown (.md)…\t{save_key}")
        md_act.setEnabled(has_text)
        md_act.triggered.connect(self.save_as_markdown)

        txt_act = menu.addAction("Save as Plain Text (.txt)…")
        txt_act.setEnabled(has_text)
        txt_act.triggered.connect(self.save_as_text)

        html_act = menu.addAction("Save as HTML (.html)…")
        html_act.setEnabled(has_text)
        html_act.triggered.connect(self.save_as_html)

        full_page = self._full_document_page()
        cur_idx = self.page_tabs.currentIndex()
        current_is_full = (
            0 <= cur_idx < len(self._pages)
            and self._pages[cur_idx].label == "Full Document"
        )
        if full_page is not None and not current_is_full:
            full_act = menu.addAction("Save Full Meeting (.md)…")
            full_act.triggered.connect(self.save_full_meeting_markdown)

        if _print_support_available():
            menu.addSeparator()
            pdf_act = menu.addAction("Export as PDF (.pdf)…")
            pdf_act.setEnabled(has_text)
            pdf_act.triggered.connect(self.export_pdf)

            print_act = menu.addAction(f"Print…\t{print_key}")
            print_act.setEnabled(has_text)
            print_act.triggered.connect(self.print_document)

        menu.exec(self.save_btn.mapToGlobal(self.save_btn.rect().bottomLeft()))
        menu.deleteLater()

    def _show_more_menu(self) -> None:
        has_text = bool(self.shown_text().strip())
        menu = context_menu(self)

        copy_plain = menu.addAction("Copy as Plain Text\tCtrl+Shift+C")
        copy_plain.setEnabled(has_text)
        copy_plain.triggered.connect(self.copy_plain_text)

        full_page = self._full_document_page()
        cur_idx = self.page_tabs.currentIndex()
        current_is_full = (
            0 <= cur_idx < len(self._pages)
            and self._pages[cur_idx].label == "Full Document"
        )
        if full_page is not None and not current_is_full:
            copy_full = menu.addAction("Copy Full Meeting")
            copy_full.triggered.connect(self._copy_full_document)

        if self._meeting_ref:
            copy_ref = menu.addAction(f"Copy Reference ({self._meeting_ref})")
            copy_ref.triggered.connect(self._copy_ref)

        menu.addSeparator()

        wide_act = menu.addAction("Wide Reading Width")
        wide_act.setCheckable(True)
        wide_act.setChecked(self.view.wide_layout)
        wide_act.triggered.connect(self.view.set_wide_layout)

        reset_zoom_act = menu.addAction("Reset Text Size (100%)\tCtrl+0")
        reset_zoom_act.setEnabled(self._zoom_index != self.DEFAULT_ZOOM_INDEX)
        reset_zoom_act.triggered.connect(self.reset_zoom)

        top_act = menu.addAction("Scroll to Top")
        top_act.setEnabled(has_text)
        top_act.triggered.connect(self.scroll_to_top)

        bottom_act = menu.addAction("Scroll to Bottom")
        bottom_act.setEnabled(has_text)
        bottom_act.triggered.connect(self.scroll_to_bottom)

        if self._is_meeting and self._meeting_id:
            menu.addSeparator()
            reload_act = menu.addAction("Refresh Meeting\tF5")
            reload_act.triggered.connect(self._on_reload_requested)

            if self._can_edit:
                edit_act = menu.addAction("Edit Meeting…")
                edit_act.triggered.connect(self._on_edit_clicked)

            if self._can_annotate:
                notes_label = (
                    "Agent Notes…" if self._has_annotation else "Add Agent Note…"
                )
                notes_act = menu.addAction(notes_label)
                notes_act.triggered.connect(self._on_notes_clicked)

            if self._web_available:
                web_act = menu.addAction("Open in Web UI")
                web_act.triggered.connect(self._on_web_clicked)

            folder_act = menu.addAction("Show Recording Folder")
            folder_act.setEnabled(
                bool(self._spool_dir and os.path.isdir(self._spool_dir))
            )
            folder_act.triggered.connect(self._on_show_in_folder)

        menu.exec(self.more_btn.mapToGlobal(self.more_btn.rect().bottomLeft()))
        menu.deleteLater()

    def scroll_to_top(self) -> None:
        sb = self.view.verticalScrollBar()
        sb.setValue(sb.minimum())

    def scroll_to_bottom(self) -> None:
        sb = self.view.verticalScrollBar()
        sb.setValue(sb.maximum())

    # ------------------------------------------------------------------
    # Meeting actions
    # ------------------------------------------------------------------

    def _on_edit_clicked(self) -> None:
        if self._meeting_id:
            self.edit_meeting_requested.emit(self._meeting_id)

    def _on_notes_clicked(self) -> None:
        if self._meeting_id:
            self.notes_requested.emit(self._meeting_id)

    def _on_web_clicked(self) -> None:
        if self._meeting_id:
            self.open_web_requested.emit(self._meeting_id)

    def _on_reload_requested(self) -> None:
        if self._is_meeting and self._meeting_id:
            self.reload_requested.emit(self._meeting_id)

    def _on_show_in_folder(self) -> None:
        if self._spool_dir and os.path.isdir(self._spool_dir):
            if not open_folder_in_file_manager(self._spool_dir):
                logger.warning(
                    "Could not open meeting recording folder: %s", self._spool_dir
                )
