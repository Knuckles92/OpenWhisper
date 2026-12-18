"""Non-modal log viewer and dated log exporter accessible from Help."""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Final

from PyQt6 import sip
from PyQt6.QtCore import QDate, QEvent, Qt, QTimer
from PyQt6.QtGui import (
    QFont,
    QFontDatabase,
    QKeySequence,
    QShortcut,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from config import config
from services.system.log_export import (
    DEFAULT_VIEW_MAX_BYTES,
    LEVEL_ALL,
    LEVEL_ERRORS,
    LEVEL_WARNINGS,
    LogDaySummary,
    LogReadResult,
    default_export_filename,
    export_logs,
    flush_logging_handlers,
    has_crash_log,
    log_day_summaries,
    read_crash_log,
    read_logs,
)
from ui_qt.utils.error_messages import friendly_error_message
from ui_qt.utils.file_reveal import open_folder_in_file_manager, reveal_in_file_manager
from ui_qt.utils.palette import token_color
from ui_qt.widgets.no_wheel import NoWheelComboBox, NoWheelDateEdit

logger = logging.getLogger(__name__)

PRESET_TODAY: Final[str] = "today"
PRESET_YESTERDAY: Final[str] = "yesterday"
PRESET_LAST_7: Final[str] = "last_7"
PRESET_ALL: Final[str] = "all"
PRESET_CUSTOM: Final[str] = "custom"

SOURCE_APP: Final[str] = "app"
SOURCE_CRASH: Final[str] = "crash"

#: Generous clipboard copy limit (4 MiB) so day copies stay complete and responsive.
_MAX_COPY_BYTES: Final[int] = 4 * 1024 * 1024

_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}")
_ERROR_LINE_RE = re.compile(
    r"(?: - (?:ERROR|CRITICAL) - |^Traceback \(most recent call last\):)"
)
_WARNING_LINE_RE = re.compile(r" - (?:WARNING|WARN) - ")


def _to_qdate(value: date) -> QDate:
    return QDate(value.year, value.month, value.day)


def _from_qdate(value: QDate) -> date:
    return date(value.year(), value.month(), value.day())


def _format_day_label(day: date, today: date) -> str:
    if day == today:
        return f"Today ({day.isoformat()})"
    if day == today - timedelta(days=1):
        return f"Yesterday ({day.isoformat()})"
    return day.isoformat()


def _format_day_combo_item(summary: LogDaySummary, today: date) -> str:
    parts = [f"{summary.line_count:,} lines"]
    if summary.error_count:
        noun = "error" if summary.error_count == 1 else "errors"
        parts.append(f"{summary.error_count:,} {noun}")
    elif summary.warning_count:
        noun = "warning" if summary.warning_count == 1 else "warnings"
        parts.append(f"{summary.warning_count:,} {noun}")
    return f"{_format_day_label(summary.day, today)} · {', '.join(parts)}"


def _format_retained_span(summaries: list[LogDaySummary]) -> str:
    if not summaries:
        return "No retained application logs found yet"
    first = summaries[0].day
    last = summaries[-1].day
    total_days = len(summaries)
    day_noun = "day" if total_days == 1 else "days"
    if first == last:
        return f"Retained logs: {first.isoformat()} (1 day)"
    return f"Retained logs: {first.isoformat()} to {last.isoformat()} ({total_days} {day_noun})"


def _default_export_dir() -> Path:
    for candidate in (Path.home() / "Desktop", Path.home() / "Documents", Path.home()):
        if candidate.is_dir():
            return candidate
    return Path.cwd()


class _LogHighlighter(QSyntaxHighlighter):
    """Subtle theme-aware syntax highlighting for timestamped application logs."""

    def __init__(self, parent):
        super().__init__(parent)
        self._timestamp_fmt = QTextCharFormat()
        self._warning_fmt = QTextCharFormat()
        self._error_fmt = QTextCharFormat()
        self.refresh_palette()

    def refresh_palette(self) -> None:
        self._timestamp_fmt = QTextCharFormat()
        self._timestamp_fmt.setForeground(token_color("text-secondary"))

        self._warning_fmt = QTextCharFormat()
        self._warning_fmt.setForeground(token_color("warning-text"))

        self._error_fmt = QTextCharFormat()
        self._error_fmt.setForeground(token_color("danger-text"))
        self._error_fmt.setFontWeight(QFont.Weight.DemiBold)

    def highlightBlock(self, text: str | None) -> None:
        if not text:
            return
        if _ERROR_LINE_RE.search(text):
            self.setFormat(0, len(text), self._error_fmt)
            return
        if _WARNING_LINE_RE.search(text):
            self.setFormat(0, len(text), self._warning_fmt)
            return
        ts = _TIMESTAMP_RE.match(text)
        if ts is not None:
            self.setFormat(ts.start(), ts.end() - ts.start(), self._timestamp_fmt)


class LogsDialog(QDialog):
    """Browse, filter, copy, and export OpenWhisper application and crash logs."""

    def __init__(
        self,
        parent=None,
        *,
        log_file: Path | None = None,
        view_max_bytes: int = DEFAULT_VIEW_MAX_BYTES,
        today_provider=date.today,
    ):
        super().__init__(parent)
        self._log_file = log_file
        self._view_max_bytes = view_max_bytes
        self._today_provider = today_provider
        self._summaries: list[LogDaySummary] = []
        self._current_result = LogReadResult("", 0, 0, 0, 0, False, 0)
        self._preset = PRESET_TODAY
        self._source = SOURCE_APP
        self._syncing_dates = False
        self._last_exported_path: Path | None = None
        self._preset_initialized = False

        self.setObjectName("logsDialog")
        self.setWindowTitle("Application Logs")
        self.setModal(False)
        self.setWindowFlag(Qt.WindowType.MSWindowsFixedSizeDialogHint, False)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setMinimumSize(640, 460)
        self.resize(940, 680)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self._refresh_view)

        self._status_reset_timer = QTimer(self)
        self._status_reset_timer.setSingleShot(True)
        self._status_reset_timer.setInterval(4000)
        self._status_reset_timer.timeout.connect(self._restore_summary_status)

        self._setup_ui()
        self._setup_shortcuts()
        self.reload(pick_initial_preset=True)

    @property
    def log_file(self) -> Path:
        if self._log_file is not None:
            return Path(self._log_file)
        return Path(config.LOG_FILE)

    def _today(self) -> date:
        return self._today_provider()

    def _setup_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_header())
        outer.addWidget(self._build_controls_bar())
        outer.addWidget(self._build_banner_area())
        outer.addWidget(self._build_viewer_stack(), stretch=1)
        outer.addWidget(self._build_footer())

    def _build_header(self) -> QFrame:
        header = QFrame(self)
        header.setObjectName("logsHeader")
        row = QHBoxLayout(header)
        row.setContentsMargins(20, 14, 20, 12)
        row.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        title = QLabel("Application Logs")
        title.setObjectName("logsTitle")
        title_col.addWidget(title)

        self.retained_label = QLabel("")
        self.retained_label.setObjectName("logsSubtitle")
        title_col.addWidget(self.retained_label)
        row.addLayout(title_col, stretch=1)

        self.source_switch = self._build_source_switch()
        row.addWidget(self.source_switch)

        self.refresh_btn = self._tool_button("Refresh", "Reload logs from disk (F5)")
        self.refresh_btn.clicked.connect(lambda: self.reload(pick_initial_preset=False))
        row.addWidget(self.refresh_btn)

        self.open_folder_btn = self._tool_button(
            "Open Folder", "Open the folder containing OpenWhisper's log files"
        )
        self.open_folder_btn.clicked.connect(self.open_logs_folder)
        row.addWidget(self.open_folder_btn)
        return header

    def _build_source_switch(self) -> QFrame:
        frame = QFrame(self)
        frame.setObjectName("logsSegmented")
        layout = QHBoxLayout(frame)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)

        self._source_group = QButtonGroup(self)
        self.app_log_btn = self._segment_button("App log", SOURCE_APP, self._source_group)
        self.crash_log_btn = self._segment_button(
            "Crash log", SOURCE_CRASH, self._source_group
        )
        self.app_log_btn.setChecked(True)
        layout.addWidget(self.app_log_btn)
        layout.addWidget(self.crash_log_btn)
        self._source_group.buttonClicked.connect(self._on_source_clicked)
        frame.hide()
        return frame

    def _build_controls_bar(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("logsControlsBar")
        col = QVBoxLayout(bar)
        col.setContentsMargins(20, 10, 20, 10)
        col.setSpacing(8)

        # Row 1: Date presets + custom range
        date_row = QHBoxLayout()
        date_row.setContentsMargins(0, 0, 0, 0)
        date_row.setSpacing(10)

        date_label = QLabel("Dates")
        date_label.setObjectName("logsControlLabel")
        date_row.addWidget(date_label)

        preset_frame = QFrame(bar)
        preset_frame.setObjectName("logsSegmented")
        preset_layout = QHBoxLayout(preset_frame)
        preset_layout.setContentsMargins(2, 2, 2, 2)
        preset_layout.setSpacing(2)

        self._preset_group = QButtonGroup(self)
        self._preset_buttons: dict[str, QPushButton] = {}
        for key, text in (
            (PRESET_TODAY, "Today"),
            (PRESET_YESTERDAY, "Yesterday"),
            (PRESET_LAST_7, "Last 7 days"),
            (PRESET_ALL, "All"),
            (PRESET_CUSTOM, "Custom"),
        ):
            btn = self._segment_button(text, key, self._preset_group)
            self._preset_buttons[key] = btn
            preset_layout.addWidget(btn)
        self._preset_buttons[PRESET_TODAY].setChecked(True)
        self._preset_group.buttonClicked.connect(self._on_preset_clicked)
        self.preset_frame = preset_frame
        date_row.addWidget(preset_frame)
        date_row.addStretch()
        col.addLayout(date_row)

        self.custom_range_widget = self._build_custom_range_controls()
        col.addWidget(self.custom_range_widget)

        # Row 2: Search, level filter, wrap toggle
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(10)

        self.search_input = QLineEdit()
        self.search_input.setObjectName("logsSearchInput")
        find_key = QKeySequence(QKeySequence.StandardKey.Find).toString(
            QKeySequence.SequenceFormat.NativeText
        ) or "Ctrl+F"
        self.search_input.setPlaceholderText(f"Filter logs ({find_key})…")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_changed)
        filter_row.addWidget(self.search_input, stretch=1)

        self.level_combo = NoWheelComboBox()
        self.level_combo.setObjectName("logsLevelCombo")
        self.level_combo.addItem("All levels", LEVEL_ALL)
        self.level_combo.addItem("Warnings & Errors", LEVEL_WARNINGS)
        self.level_combo.addItem("Errors only", LEVEL_ERRORS)
        self.level_combo.currentIndexChanged.connect(self._refresh_view)
        filter_row.addWidget(self.level_combo)

        self.wrap_check = QCheckBox("Wrap lines")
        self.wrap_check.setObjectName("logsCheckBox")
        self.wrap_check.setChecked(True)
        self.wrap_check.toggled.connect(self._on_wrap_toggled)
        filter_row.addWidget(self.wrap_check)
        col.addLayout(filter_row)
        return bar

    def _build_custom_range_controls(self) -> QWidget:
        widget = QWidget(self)
        widget.setObjectName("logsTransparentPane")
        row = QHBoxLayout(widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        from_lbl = QLabel("From")
        from_lbl.setObjectName("logsControlLabel")
        self.from_date = NoWheelDateEdit()
        self.from_date.setDisplayFormat("yyyy-MM-dd")
        self.from_date.setMinimumWidth(134)
        self.from_date.setDate(_to_qdate(self._today()))
        self.from_date.dateChanged.connect(self._on_from_date_changed)

        to_lbl = QLabel("to")
        to_lbl.setObjectName("logsControlLabel")
        self.to_date = NoWheelDateEdit()
        self.to_date.setDisplayFormat("yyyy-MM-dd")
        self.to_date.setMinimumWidth(134)
        self.to_date.setDate(_to_qdate(self._today()))
        self.to_date.dateChanged.connect(self._on_to_date_changed)

        self.available_day_combo = NoWheelComboBox()
        self.available_day_combo.setObjectName("logsDayCombo")
        self.available_day_combo.setMinimumWidth(220)
        self.available_day_combo.setToolTip("Jump to a specific retained log day")
        self.available_day_combo.activated.connect(self._on_available_day_picked)

        row.addWidget(from_lbl)
        row.addWidget(self.from_date)
        row.addWidget(to_lbl)
        row.addWidget(self.to_date)
        row.addSpacing(8)
        row.addWidget(self.available_day_combo)
        row.addStretch()
        widget.setVisible(False)
        return widget

    def _build_banner_area(self) -> QFrame:
        self.notice_banner = QFrame(self)
        self.notice_banner.setObjectName("logsNoticeBanner")
        row = QHBoxLayout(self.notice_banner)
        row.setContentsMargins(20, 7, 20, 7)
        row.setSpacing(8)
        self.notice_label = QLabel("")
        self.notice_label.setObjectName("logsNoticeText")
        self.notice_label.setWordWrap(True)
        row.addWidget(self.notice_label, stretch=1)
        self.notice_banner.hide()
        return self.notice_banner

    def _build_viewer_stack(self) -> QStackedWidget:
        self.viewer_stack = QStackedWidget(self)
        self.viewer_stack.setObjectName("logsViewerStack")

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName("logsTextView")
        self.log_view.setReadOnly(True)
        self.log_view.setFrameShape(QFrame.Shape.NoFrame)
        fixed_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        fixed_font.setPointSize(max(9, fixed_font.pointSize()))
        self.log_view.setFont(fixed_font)
        self.log_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._highlighter = _LogHighlighter(self.log_view.document())
        self.viewer_stack.addWidget(self.log_view)

        empty_page = QWidget(self)
        empty_page.setObjectName("logsEmptyState")
        empty_col = QVBoxLayout(empty_page)
        empty_col.setContentsMargins(32, 32, 32, 32)
        empty_col.setSpacing(10)
        empty_col.addStretch()

        self.empty_title = QLabel("No matching log entries")
        self.empty_title.setObjectName("logsEmptyTitle")
        self.empty_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_col.addWidget(self.empty_title)

        self.empty_detail = QLabel("")
        self.empty_detail.setObjectName("logsEmptyDetail")
        self.empty_detail.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_detail.setWordWrap(True)
        empty_col.addWidget(self.empty_detail)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.empty_action_btn = self._tool_button("Show all retained logs", "")
        self.empty_action_btn.clicked.connect(self._on_empty_action_clicked)
        btn_row.addWidget(self.empty_action_btn)
        btn_row.addStretch()
        empty_col.addLayout(btn_row)
        empty_col.addStretch()
        self.viewer_stack.addWidget(empty_page)
        return self.viewer_stack

    def _build_footer(self) -> QFrame:
        footer = QFrame(self)
        footer.setObjectName("logsFooter")
        row = QHBoxLayout(footer)
        row.setContentsMargins(20, 12, 20, 14)
        row.setSpacing(10)

        self.status_label = QLabel("")
        self.status_label.setObjectName("logsStatusLabel")
        row.addWidget(self.status_label, stretch=1)

        self.show_exported_btn = self._tool_button(
            "Show file", "Reveal the exported log file in your file manager"
        )
        self.show_exported_btn.clicked.connect(self._reveal_last_export)
        self.show_exported_btn.hide()
        row.addWidget(self.show_exported_btn)

        self.include_crash_check = QCheckBox("Include crash log")
        self.include_crash_check.setObjectName("logsCheckBox")
        self.include_crash_check.setChecked(True)
        self.include_crash_check.setToolTip(
            "Append openwhisper.crash.log when exporting"
        )
        self.include_crash_check.toggled.connect(self._update_action_buttons)
        self.include_crash_check.hide()
        row.addWidget(self.include_crash_check)

        self.copy_btn = QPushButton("Copy Logs")
        self.copy_btn.setObjectName("logsSecondaryBtn")
        self.copy_btn.setMinimumHeight(34)
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.clicked.connect(self.copy_logs)
        row.addWidget(self.copy_btn)

        self.export_btn = QPushButton("Export Logs…")
        self.export_btn.setObjectName("logsExportBtn")
        self.export_btn.setMinimumHeight(34)
        self.export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        # clicked(bool) would pass the checked state as the destination path.
        self.export_btn.clicked.connect(lambda: self.export_logs_to_file())
        row.addWidget(self.export_btn)
        return footer

    @staticmethod
    def _tool_button(text: str, tooltip: str) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("logsToolBtn")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            btn.setToolTip(tooltip)
        return btn

    @staticmethod
    def _segment_button(text: str, value: str, group: QButtonGroup) -> QPushButton:
        btn = QPushButton(text)
        btn.setObjectName("logsSegmentBtn")
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setProperty("segmentValue", value)
        group.addButton(btn)
        return btn

    def _setup_shortcuts(self) -> None:
        find_shortcut = QShortcut(QKeySequence.StandardKey.Find, self)
        find_shortcut.activated.connect(self._focus_search)

        refresh_f5 = QShortcut(QKeySequence(Qt.Key.Key_F5), self)
        refresh_f5.activated.connect(lambda: self.reload(pick_initial_preset=False))

        refresh_ctrl_r = QShortcut(QKeySequence("Ctrl+R"), self)
        refresh_ctrl_r.activated.connect(lambda: self.reload(pick_initial_preset=False))

        save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        save_shortcut.activated.connect(self.export_logs_to_file)

    def _focus_search(self) -> None:
        if self._source == SOURCE_APP:
            self.search_input.setFocus()
            self.search_input.selectAll()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self.search_input.hasFocus() and self.search_input.text():
                self.search_input.clear()
                event.accept()
                return
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.PaletteChange,
            QEvent.Type.StyleChange,
        ):
            if hasattr(self, "_highlighter"):
                self._highlighter.refresh_palette()
                self._highlighter.rehighlight()

    def focus_export_controls(self) -> None:
        """Highlight the date range and Export button when opened from Help -> Export Logs."""
        self.export_btn.setDefault(True)
        self.export_btn.setFocus()

    def reload(self, *, pick_initial_preset: bool = False) -> None:
        """Flush live handlers, re-scan retained dates/crash logs, and refresh the view."""
        flush_logging_handlers()
        self._summaries = log_day_summaries(self.log_file)
        self.retained_label.setText(_format_retained_span(self._summaries))

        crash_available = has_crash_log(self.log_file)
        self.source_switch.setVisible(crash_available)
        if not crash_available and self._source == SOURCE_CRASH:
            self._source = SOURCE_APP
            self.app_log_btn.setChecked(True)
        self._sync_crash_checkbox_visibility(crash_available)
        self._populate_available_days()

        if pick_initial_preset or not self._preset_initialized:
            self._select_initial_preset()
            self._preset_initialized = True
        self._refresh_view()

    def _sync_crash_checkbox_visibility(self, crash_available: bool) -> None:
        self.include_crash_check.setVisible(
            crash_available and self._source == SOURCE_APP
        )

    def _populate_available_days(self) -> None:
        today = self._today()
        self.available_day_combo.blockSignals(True)
        try:
            self.available_day_combo.clear()
            self.available_day_combo.addItem("Pick a day…", None)
            for summary in reversed(self._summaries):
                self.available_day_combo.addItem(
                    _format_day_combo_item(summary, today), summary.day
                )
            self.available_day_combo.setVisible(bool(self._summaries))
        finally:
            self.available_day_combo.blockSignals(False)

    def _select_initial_preset(self) -> None:
        today = self._today()
        yesterday = today - timedelta(days=1)
        available = {s.day for s in self._summaries}
        if today in available:
            chosen = PRESET_TODAY
        elif yesterday in available:
            chosen = PRESET_YESTERDAY
        elif available:
            chosen = PRESET_ALL
        else:
            chosen = PRESET_TODAY
        self.set_preset(chosen, refresh=False)

    def set_preset(self, preset: str, *, refresh: bool = True) -> None:
        """Select a date preset and keep the custom From/To pickers aligned."""
        self._preset = preset
        btn = self._preset_buttons.get(preset)
        if btn is not None:
            btn.setChecked(True)
        self.custom_range_widget.setVisible(preset == PRESET_CUSTOM)

        start, end = self._preset_dates(preset)
        if start is not None and end is not None:
            self._set_custom_dates(start, end)
        elif self._summaries:
            self._set_custom_dates(self._summaries[0].day, self._summaries[-1].day)

        if refresh:
            self._refresh_view()

    def _set_custom_dates(self, start: date, end: date) -> None:
        self._syncing_dates = True
        try:
            self.from_date.setDate(_to_qdate(start))
            self.to_date.setDate(_to_qdate(end))
        finally:
            self._syncing_dates = False

    def _preset_dates(self, preset: str) -> tuple[date | None, date | None]:
        today = self._today()
        if preset == PRESET_TODAY:
            return today, today
        if preset == PRESET_YESTERDAY:
            y = today - timedelta(days=1)
            return y, y
        if preset == PRESET_LAST_7:
            return today - timedelta(days=6), today
        if preset == PRESET_ALL:
            return None, None
        start = _from_qdate(self.from_date.date())
        end = _from_qdate(self.to_date.date())
        if start > end:
            start, end = end, start
        return start, end

    def selected_date_range(self) -> tuple[date | None, date | None]:
        """Return the active ``(start, end)`` local date filter (None means unbounded)."""
        return self._preset_dates(self._preset)

    def selected_level_filter(self) -> str:
        data = self.level_combo.currentData()
        return str(data) if data else LEVEL_ALL

    def _on_source_clicked(self, button: QPushButton) -> None:
        value = str(button.property("segmentValue") or SOURCE_APP)
        if value == self._source:
            return
        self._source = value
        is_app = value == SOURCE_APP
        self.preset_frame.setEnabled(is_app)
        self.custom_range_widget.setEnabled(is_app)
        self.search_input.setEnabled(is_app)
        self.level_combo.setEnabled(is_app)
        self._sync_crash_checkbox_visibility(has_crash_log(self.log_file))
        self._refresh_view()

    def _on_preset_clicked(self, button: QPushButton) -> None:
        preset = str(button.property("segmentValue") or PRESET_TODAY)
        self.set_preset(preset, refresh=True)

    def _on_from_date_changed(self, qdate: QDate) -> None:
        if self._syncing_dates:
            return
        if qdate > self.to_date.date():
            self._syncing_dates = True
            try:
                self.to_date.setDate(qdate)
            finally:
                self._syncing_dates = False
        if self._preset == PRESET_CUSTOM:
            self._refresh_view()

    def _on_to_date_changed(self, qdate: QDate) -> None:
        if self._syncing_dates:
            return
        if qdate < self.from_date.date():
            self._syncing_dates = True
            try:
                self.from_date.setDate(qdate)
            finally:
                self._syncing_dates = False
        if self._preset == PRESET_CUSTOM:
            self._refresh_view()

    def _on_available_day_picked(self, index: int) -> None:
        picked = self.available_day_combo.itemData(index)
        if not isinstance(picked, date):
            return
        self._set_custom_dates(picked, picked)
        self.available_day_combo.blockSignals(True)
        try:
            self.available_day_combo.setCurrentIndex(0)
        finally:
            self.available_day_combo.blockSignals(False)
        if self._preset != PRESET_CUSTOM:
            self.set_preset(PRESET_CUSTOM, refresh=False)
        self._refresh_view()

    def _on_search_changed(self, _text: str) -> None:
        self._search_timer.start()

    def _on_wrap_toggled(self, checked: bool) -> None:
        mode = (
            QPlainTextEdit.LineWrapMode.WidgetWidth
            if checked
            else QPlainTextEdit.LineWrapMode.NoWrap
        )
        self.log_view.setLineWrapMode(mode)

    def _refresh_view(self) -> None:
        self._search_timer.stop()
        if self._source == SOURCE_CRASH:
            result = read_crash_log(self.log_file, max_bytes=self._view_max_bytes)
        else:
            start, end = self.selected_date_range()
            result = read_logs(
                self.log_file,
                start=start,
                end=end,
                level_filter=self.selected_level_filter(),
                search=self.search_input.text(),
                max_bytes=self._view_max_bytes,
            )
        self._current_result = result
        self._update_banner(result)
        self._update_viewer_content(result)
        self._restore_summary_status()
        self._update_action_buttons()

    def _update_action_buttons(self) -> None:
        has_content = bool(self._current_result.text)
        can_export = has_content or (
            self._source == SOURCE_APP
            and not self.include_crash_check.isHidden()
            and self.include_crash_check.isChecked()
        )
        self.copy_btn.setEnabled(has_content)
        self.export_btn.setEnabled(can_export)

    def _update_banner(self, result: LogReadResult) -> None:
        messages: list[str] = []
        if self._source == SOURCE_CRASH:
            messages.append(
                "Crash dumps from openwhisper.crash.log are undated and may span multiple sessions."
            )
        if result.truncated:
            messages.append(
                f"Showing the latest {result.shown_lines:,} of {result.total_lines:,} lines. "
                "Export saves all matching lines."
            )
        if messages:
            self.notice_label.setText(" ".join(messages))
            self.notice_banner.show()
        else:
            self.notice_banner.hide()

    def _update_viewer_content(self, result: LogReadResult) -> None:
        if result.text:
            self.log_view.setPlainText(result.text)
            cursor = self.log_view.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.log_view.setTextCursor(cursor)
            self.log_view.ensureCursorVisible()
            self.viewer_stack.setCurrentIndex(0)
            return

        self.log_view.clear()
        self._configure_empty_state()
        self.viewer_stack.setCurrentIndex(1)

    def _configure_empty_state(self) -> None:
        if self._source == SOURCE_CRASH:
            self.empty_title.setText("Crash log is empty")
            self.empty_detail.setText("No native crash dumps have been recorded.")
            self.empty_action_btn.hide()
            return

        has_filter = bool(self.search_input.text().strip()) or (
            self.selected_level_filter() != LEVEL_ALL
        )
        if not self._summaries:
            self.empty_title.setText("No log files found yet")
            self.empty_detail.setText(
                f"OpenWhisper writes logs to {self.log_file}."
            )
            self.empty_action_btn.hide()
            return

        if has_filter:
            self.empty_title.setText("No log entries match your filter")
            self.empty_detail.setText(
                "Try clearing the search text or switching back to All levels."
            )
            self.empty_action_btn.setText("Clear filter")
            self.empty_action_btn.setProperty("emptyAction", "clear_filter")
            self.empty_action_btn.show()
            return

        start, end = self.selected_date_range()
        if start is not None and end is not None:
            if start == end:
                label = _format_day_label(start, self._today())
            else:
                label = f"{start.isoformat()} to {end.isoformat()}"
            self.empty_title.setText(f"No retained log entries for {label}")
        else:
            self.empty_title.setText("No retained log entries")
        self.empty_detail.setText(_format_retained_span(self._summaries))
        self.empty_action_btn.setText("Show all retained logs")
        self.empty_action_btn.setProperty("emptyAction", "show_all")
        self.empty_action_btn.show()

    def _on_empty_action_clicked(self) -> None:
        action = self.empty_action_btn.property("emptyAction")
        if action == "clear_filter":
            self.search_input.clear()
            self.level_combo.setCurrentIndex(0)
            self._refresh_view()
        elif action == "show_all":
            self.set_preset(PRESET_ALL, refresh=True)

    def _restore_summary_status(self) -> None:
        result = self._current_result
        if not result.total_lines:
            self.status_label.setText("Raw logs stay local — review before sharing.")
            return
        line_noun = "line" if result.total_lines == 1 else "lines"
        size_kb = result.total_bytes / 1024.0
        size_text = (
            f"{size_kb / 1024.0:.1f} MB" if size_kb >= 1024 else f"{size_kb:.1f} KB"
        )
        self.status_label.setText(
            f"{result.total_lines:,} {line_noun} ({size_text}) · Raw logs stay local."
        )

    def _set_transient_status(self, message: str) -> None:
        self.status_label.setText(message)
        self._status_reset_timer.start()

    def copy_logs(self) -> bool:
        """Copy all matching logs (up to the clipboard safety cap) to the clipboard."""
        flush_logging_handlers()
        if self._source == SOURCE_CRASH:
            result = read_crash_log(self.log_file, max_bytes=_MAX_COPY_BYTES)
        else:
            start, end = self.selected_date_range()
            result = read_logs(
                self.log_file,
                start=start,
                end=end,
                level_filter=self.selected_level_filter(),
                search=self.search_input.text(),
                max_bytes=_MAX_COPY_BYTES,
            )
        if not result.text:
            self._set_transient_status("No matching logs to copy.")
            return False

        clipboard = QApplication.clipboard()
        if clipboard is None:
            return False
        clipboard.setText(result.text)
        noun = "line" if result.shown_lines == 1 else "lines"
        suffix = (
            f" (latest of {result.total_lines:,}; use Export for full log)"
            if result.truncated
            else ""
        )
        self._set_transient_status(
            f"Copied {result.shown_lines:,} {noun} to clipboard{suffix}."
        )
        return True

    def export_logs_to_file(self, destination: Path | None = None) -> Path | None:
        """Prompt for a save path (unless given) and write full untruncated logs."""
        flush_logging_handlers()
        crash_only = self._source == SOURCE_CRASH
        start, end = (None, None) if crash_only else self.selected_date_range()
        include_crash = (
            not crash_only
            and not self.include_crash_check.isHidden()
            and self.include_crash_check.isChecked()
        )

        target = destination
        if target is None:
            suggested = _default_export_dir() / default_export_filename(
                start, end, crash_only=crash_only
            )
            chosen, _ = QFileDialog.getSaveFileName(
                self,
                "Export OpenWhisper Logs",
                str(suggested),
                "Text files (*.txt);;Log files (*.log);;All files (*)",
            )
            if not chosen:
                return None
            target = Path(chosen)

        try:
            outcome = export_logs(
                self.log_file,
                target,
                start=start,
                end=end,
                level_filter=LEVEL_ALL if crash_only else self.selected_level_filter(),
                search="" if crash_only else self.search_input.text(),
                include_crash_log=include_crash,
                crash_only=crash_only,
                overwrite=True,
            )
        except ValueError as exc:
            QMessageBox.information(self, "Export Logs", str(exc))
            return None
        except OSError as exc:
            logger.warning("Failed to export logs to %s: %s", target, exc, exc_info=True)
            QMessageBox.warning(
                self,
                "Export Logs",
                f"Could not save logs:\n{friendly_error_message(exc)}",
            )
            return None

        self._last_exported_path = outcome.path
        self.show_exported_btn.show()
        noun = "line" if outcome.line_count == 1 else "lines"
        extra = " + crash log" if outcome.included_crash_log and not crash_only else ""
        self._set_transient_status(
            f"Exported {outcome.line_count:,} {noun}{extra} to {outcome.path.name}."
        )
        return outcome.path

    def open_logs_folder(self) -> bool:
        """Reveal the active log file in the desktop file manager, or open its folder."""
        return open_logs_directory(self.log_file)

    def _reveal_last_export(self) -> None:
        if self._last_exported_path is not None:
            reveal_in_file_manager(str(self._last_exported_path))


def open_logs_directory(log_file: Path | None = None) -> bool:
    """Open the folder holding OpenWhisper's logs, selecting the active log when present."""
    flush_logging_handlers()
    target = Path(log_file) if log_file is not None else Path(config.LOG_FILE)
    if target.is_file():
        return reveal_in_file_manager(str(target))
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        logger.warning("Could not create logs folder %s", target.parent, exc_info=True)
    return open_folder_in_file_manager(str(target.parent))


#: Single reusable Logs window so reopening is instant and geometry persists.
_window: LogsDialog | None = None


def show_logs_dialog(
    parent=None,
    *,
    log_file: Path | None = None,
    focus_export: bool = False,
) -> LogsDialog:
    """Open the Logs window, or raise and refresh it if already open."""
    global _window
    dialog = _window
    if (
        dialog is None
        or sip.isdeleted(dialog)
        or (log_file is not None and dialog.log_file != Path(log_file))
    ):
        dialog = _window = LogsDialog(parent, log_file=log_file)
    else:
        dialog.reload(pick_initial_preset=False)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    if focus_export:
        dialog.focus_export_controls()
    return dialog
