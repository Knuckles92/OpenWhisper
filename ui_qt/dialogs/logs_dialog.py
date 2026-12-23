"""Browse OpenWhisper's logs by day and export a checked copy, from the Help menu."""
from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import date
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from config import config
from services.system.log_export import (
    CRASH_LOG_HEADING,
    DEFAULT_VIEW_MAX_BYTES,
    LEVEL_ALL,
    LEVEL_ERRORS,
    LEVEL_WARNINGS,
    LEVEL_WARNINGS_ONLY,
    LogDaySummary,
    LogReadResult,
    crash_log_path,
    crash_report_count,
    default_export_filename,
    flush_logging_handlers,
    has_crash_log,
    log_day_summaries,
    matching_text,
    parse_entries,
    read_crash_log,
    read_logs,
)
from services.system.log_privacy import known_names
from ui_qt.dialogs.log_share_dialog import LogShareDialog
from ui_qt.utils.file_reveal import open_folder_in_file_manager, reveal_in_file_manager
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.widgets.log_days_rail import LogDaysRail, day_name
from ui_qt.widgets.log_entries_view import LogEntriesView
from ui_qt.widgets.log_export_menu import ExportScope, LogExportMenu

logger = logging.getLogger(__name__)

SCOPE_SHOWN = "shown"
SCOPE_DAYS = "days"
SCOPE_PROBLEMS = "problems"
SCOPE_EVERYTHING = "everything"
SCOPE_CRASH = "crash"

_PAGE_ENTRIES, _PAGE_CRASH, _PAGE_EMPTY = range(3)

#: Below this window width, at 100% text size, the level filters go under the
#: search box and the rail gives up some of its room.
_NARROW = 860
_RAIL_WIDTH = 232
_NARROW_RAIL_WIDTH = 196


def _default_export_dir() -> Path:
    for candidate in (Path.home() / "Desktop", Path.home() / "Documents", Path.home()):
        if candidate.is_dir():
            return candidate
    return Path.cwd()


class LogsDialog(QDialog):
    """Browse, search, copy, and export OpenWhisper application and crash logs."""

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
        self._last_exported_path: Path | None = None
        self.share_dialog: LogShareDialog | None = None

        self.setObjectName("logsDialog")
        self.setWindowTitle("Application Logs")
        self.setModal(False)
        self.setWindowFlag(Qt.WindowType.MSWindowsFixedSizeDialogHint, False)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setMinimumSize(600, 420)
        self.resize(1040, 680)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self._refresh_view)

        self._status_reset_timer = QTimer(self)
        self._status_reset_timer.setSingleShot(True)
        self._status_reset_timer.setInterval(6000)
        self._status_reset_timer.timeout.connect(self._restore_summary_status)

        self._setup_ui()
        self._setup_shortcuts()
        self.reload()

    @property
    def log_file(self) -> Path:
        if self._log_file is not None:
            return Path(self._log_file)
        return Path(config.LOG_FILE)

    def _today(self) -> date:
        return self._today_provider()

    def _setup_ui(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.rail = LogDaysRail(self)
        self.rail.changed.connect(self._on_rail_changed)
        rail_tools = QHBoxLayout()
        rail_tools.setSpacing(6)
        self.open_folder_btn = self._button(
            "Open folder", "logsRailBtn", "Open the folder containing OpenWhisper's log files"
        )
        self.open_folder_btn.clicked.connect(self.open_logs_folder)
        self.refresh_btn = self._button("Refresh", "logsRailBtn", "Read the logs again (F5)")
        self.refresh_btn.clicked.connect(lambda: self.reload())
        rail_tools.addWidget(self.open_folder_btn)
        rail_tools.addWidget(self.refresh_btn)
        rail_tools.addStretch(1)
        self.rail.layout().addLayout(rail_tools)
        outer.addWidget(self.rail)

        main = QWidget()
        main.setObjectName("logsMain")
        column = QVBoxLayout(main)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self._build_tools())
        column.addWidget(self._build_banner())
        column.addWidget(self._build_viewer(), stretch=1)
        column.addWidget(self._build_footer())
        outer.addWidget(main, stretch=1)

        self.export_menu = LogExportMenu(self)
        self.export_menu.accepted.connect(self.start_export)
        self._fit_tools()

    def _build_tools(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("logsTools")
        self._tools_grid = QGridLayout(bar)
        self._tools_grid.setContentsMargins(20, 12, 20, 12)
        self._tools_grid.setSpacing(8)
        self._tools_grid.setColumnStretch(0, 1)
        self._narrow: bool | None = None

        self.search_input = QLineEdit()
        self.search_input.setObjectName("logsSearchInput")
        self.search_input.setMinimumHeight(34)
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setAccessibleName("Search these logs")
        self.search_input.textChanged.connect(lambda _text: self._search_timer.start())

        self._chips = QWidget()
        self._chips.setObjectName("logsMain")
        buttons = QHBoxLayout(self._chips)
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        self.all_chip = self._chip("All")
        self.warnings_chip = self._chip("Warnings")
        self.errors_chip = self._chip("Errors")
        self.all_chip.setChecked(True)
        self.all_chip.clicked.connect(self._on_all_chip)
        # Warnings and errors turn on one by one, so both can show together.
        self.warnings_chip.clicked.connect(self._on_level_chip)
        self.errors_chip.clicked.connect(self._on_level_chip)
        for chip in (self.all_chip, self.warnings_chip, self.errors_chip):
            buttons.addWidget(chip)
        buttons.addStretch(1)
        self.export_btn = self._button("Export…", "logsExportBtn", "Choose what to export (Ctrl+S)")
        self.export_btn.setMinimumHeight(34)
        self.export_btn.clicked.connect(lambda: self.toggle_export_menu())
        return bar

    def _build_banner(self) -> QFrame:
        self.notice_banner = QFrame()
        self.notice_banner.setObjectName("logsNoticeBanner")
        row = QHBoxLayout(self.notice_banner)
        row.setContentsMargins(20, 7, 20, 7)
        self.notice_label = QLabel("")
        self.notice_label.setObjectName("logsNoticeText")
        self.notice_label.setWordWrap(True)
        row.addWidget(self.notice_label, stretch=1)
        self.notice_banner.hide()
        return self.notice_banner

    def _build_viewer(self) -> QStackedWidget:
        self.viewer_stack = QStackedWidget()
        self.viewer_stack.setObjectName("logsViewerStack")

        self.entries_view = LogEntriesView()
        self.viewer_stack.addWidget(self.entries_view)

        self.crash_view = QPlainTextEdit()
        self.crash_view.setObjectName("logsTextView")
        self.crash_view.setAccessibleName("Crash log")
        self.crash_view.setReadOnly(True)
        self.crash_view.setFrameShape(QFrame.Shape.NoFrame)
        self.viewer_stack.addWidget(self.crash_view)

        empty_page = QWidget()
        empty_page.setObjectName("logsEmptyState")
        empty_col = QVBoxLayout(empty_page)
        empty_col.setContentsMargins(32, 32, 32, 32)
        empty_col.setSpacing(10)
        empty_col.addStretch()
        self.empty_title = QLabel("")
        self.empty_title.setObjectName("logsEmptyTitle")
        self.empty_detail = QLabel("")
        self.empty_detail.setObjectName("logsEmptyDetail")
        for label in (self.empty_title, self.empty_detail):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setWordWrap(True)
            empty_col.addWidget(label)
        self.empty_action_btn = self._button("Clear search and filters", "logsToolBtn")
        self.empty_action_btn.clicked.connect(self.clear_filters)
        empty_col.addWidget(self.empty_action_btn, alignment=Qt.AlignmentFlag.AlignHCenter)
        empty_col.addStretch()
        self.viewer_stack.addWidget(empty_page)
        return self.viewer_stack

    def _build_footer(self) -> QFrame:
        footer = QFrame()
        footer.setObjectName("logsFooter")
        row = QHBoxLayout(footer)
        row.setContentsMargins(20, 6, 20, 6)
        row.setSpacing(10)
        self.status_label = QLabel("")
        self.status_label.setObjectName("logsStatusLabel")
        self.status_label.setWordWrap(True)
        row.addWidget(self.status_label, stretch=1)
        self.show_exported_btn = self._button(
            "Show file", "logsRailBtn", "Show the exported file in your file manager"
        )
        self.show_exported_btn.clicked.connect(self._reveal_last_export)
        self.show_exported_btn.hide()
        row.addWidget(self.show_exported_btn)
        return footer

    @staticmethod
    def _button(text: str, name: str, tooltip: str = "") -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        # Enter in the search box must not press the window's first button.
        button.setAutoDefault(False)
        if tooltip:
            button.setToolTip(tooltip)
        return button

    def _chip(self, text: str) -> QPushButton:
        chip = self._button(text, "logsChip")
        chip.setCheckable(True)
        chip.setMinimumHeight(34)
        return chip

    def _setup_shortcuts(self) -> None:
        for keys, action in (
            (QKeySequence.StandardKey.Find, self._focus_search),
            (QKeySequence(Qt.Key.Key_F5), self.reload),
            (QKeySequence("Ctrl+R"), self.reload),
            (QKeySequence.StandardKey.Save, self.open_export_menu),
        ):
            shortcut = QShortcut(keys, self)
            shortcut.activated.connect(lambda act=action: act())

    def _focus_search(self) -> None:
        if self.search_input.isEnabled():
            self.search_input.setFocus()
            self.search_input.selectAll()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self.export_menu.isVisible():
                self.export_menu.hide()
                self.export_btn.setFocus()
            elif self.search_input.hasFocus() and self.search_input.text():
                self.search_input.clear()
            else:
                self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_tools()
        if self.export_menu.isVisible():
            self.export_menu.place()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if hasattr(self, "export_menu") and event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
        ):
            self._fit_tools()

    def _fit_tools(self) -> None:
        scale = current_ui_font_scale()
        narrow = self.width() < _NARROW * scale
        self.rail.setFixedWidth(round((_NARROW_RAIL_WIDTH if narrow else _RAIL_WIDTH) * scale))
        if narrow == self._narrow:
            return
        self._narrow = narrow
        grid = self._tools_grid
        for widget in (self.search_input, self._chips, self.export_btn):
            grid.removeWidget(widget)
        grid.addWidget(self.search_input, 0, 0)
        if narrow:
            grid.addWidget(self.export_btn, 0, 1)
            grid.addWidget(self._chips, 1, 0, 1, 2)
        else:
            grid.addWidget(self._chips, 0, 1)
            grid.addWidget(self.export_btn, 0, 2)

    # What is picked

    @property
    def crash_shown(self) -> bool:
        return self.rail.crash_shown

    def selected_days(self) -> set[date] | None:
        """The days on screen, or None for everything kept."""
        return self.rail.selected_days()

    def select_days(self, days: Collection[date] | None) -> None:
        """Show ``days``, or everything kept with None."""
        self.rail.select_days(None if days is None else list(days))

    def level_filter(self) -> str:
        warnings, errors = self.warnings_chip.isChecked(), self.errors_chip.isChecked()
        if warnings and errors:
            return LEVEL_WARNINGS
        if warnings:
            return LEVEL_WARNINGS_ONLY
        return LEVEL_ERRORS if errors else LEVEL_ALL

    def set_levels(self, *, warnings: bool = False, errors: bool = False) -> None:
        self.warnings_chip.setChecked(warnings)
        self.errors_chip.setChecked(errors)
        self.all_chip.setChecked(not (warnings or errors))
        self._refresh_view()

    def clear_filters(self) -> None:
        self.search_input.clear()
        self.set_levels()

    def _filtered(self) -> bool:
        return self.level_filter() != LEVEL_ALL or bool(self.search_input.text().strip())

    def _shown_summaries(self) -> list[LogDaySummary]:
        days = self.selected_days()
        return [s for s in self._summaries if days is None or s.day in days]

    def _days_title(self) -> str:
        days = self.selected_days()
        if days is None:
            return "All days"
        if len(days) == 1:
            return day_name(next(iter(days)), self._today())
        return f"{len(days)} days"

    def _on_all_chip(self) -> None:
        self.set_levels()

    def _on_level_chip(self) -> None:
        self.set_levels(
            warnings=self.warnings_chip.isChecked(), errors=self.errors_chip.isChecked()
        )

    def _on_rail_changed(self) -> None:
        self.export_menu.hide()
        self._refresh_view()

    # Reading

    def reload(self) -> None:
        """Flush live handlers, re-read which days are kept, and refresh the view."""
        flush_logging_handlers()
        self._summaries = log_day_summaries(self.log_file)
        self.rail.set_crash_reports(
            has_crash_log(self.log_file), crash_report_count(self.log_file)
        )
        self.rail.set_days(self._summaries, self._today())
        self._refresh_view()

    def _refresh_view(self) -> None:
        self._search_timer.stop()
        crash = self.crash_shown
        if crash:
            result = read_crash_log(self.log_file, max_bytes=self._view_max_bytes)
        else:
            result = read_logs(
                self.log_file,
                days=self.selected_days(),
                level_filter=self.level_filter(),
                search=self.search_input.text(),
                max_bytes=self._view_max_bytes,
            )
        self._current_result = result
        for widget in (self.search_input, self.all_chip, self.warnings_chip, self.errors_chip):
            widget.setEnabled(not crash)
        self._update_chips()
        self._update_banner(result)
        if crash:
            self.crash_view.setPlainText(result.text)
            self.viewer_stack.setCurrentIndex(_PAGE_CRASH)
        elif result.text:
            self.entries_view.set_entries(parse_entries(result.text))
            self.viewer_stack.setCurrentIndex(_PAGE_ENTRIES)
        else:
            self.entries_view.set_entries([])
            self._describe_empty()
            self.viewer_stack.setCurrentIndex(_PAGE_EMPTY)
        self.export_btn.setEnabled(bool(self._summaries) or has_crash_log(self.log_file))
        self._restore_summary_status()

    def _update_chips(self) -> None:
        shown = self._shown_summaries()
        for chip, name, count in (
            (self.all_chip, "All", sum(s.record_count for s in shown)),
            (self.warnings_chip, "Warnings", sum(s.warning_count for s in shown)),
            (self.errors_chip, "Errors", sum(s.error_count for s in shown)),
        ):
            chip.setText(name if self.crash_shown else f"{name}  {count:,}")
        find_key = QKeySequence(QKeySequence.StandardKey.Find).toString(
            QKeySequence.SequenceFormat.NativeText
        ) or "Ctrl+F"
        title = self._days_title()
        if title in ("Today", "Yesterday", "All days"):
            title = title.lower()
        self.search_input.setPlaceholderText(
            "Search" if self.crash_shown else f"Search {title} ({find_key})"
        )

    def _update_banner(self, result: LogReadResult) -> None:
        messages: list[str] = []
        if self.crash_shown:
            messages.append(
                "The crash log carries no dates, and can hold crashes from several "
                "times OpenWhisper was open."
            )
            if result.truncated:
                messages.append(
                    f"Showing the latest {result.shown_lines:,} of {result.total_lines:,} "
                    "lines. An export has all of them."
                )
        elif result.truncated:
            messages.append(
                f"Showing the latest {result.shown_records:,} of {result.total_records:,} "
                "entries. An export has all of them."
            )
        self.notice_label.setText(" ".join(messages))
        self.notice_banner.setVisible(bool(messages))

    def _describe_empty(self) -> None:
        self.empty_action_btn.setVisible(bool(self._summaries) and self._filtered())
        if not self._summaries:
            self.empty_title.setText("No logs yet")
            self.empty_detail.setText(f"OpenWhisper writes its log to {self.log_file}.")
        elif self._filtered():
            self.empty_title.setText("No entries match")
            self.empty_detail.setText("Try another day, or clear the search and filters.")
        else:
            self.empty_title.setText("No entries")
            self.empty_detail.setText("Pick another day on the left.")

    def _restore_summary_status(self) -> None:
        result = self._current_result
        if self.crash_shown or not result.total_records:
            self.status_label.setText("Logs stay on this computer until you share them.")
            return
        total = sum(s.record_count for s in self._shown_summaries())
        noun = "entry" if total == 1 else "entries"
        shown = (
            f"{result.total_records:,} of {total:,} {noun}"
            if self._filtered()
            else f"{result.total_records:,} {noun}"
        )
        self.status_label.setText(f"{shown}. Logs stay on this computer until you share them.")

    def _set_transient_status(self, message: str) -> None:
        self.status_label.setText(message)
        self._status_reset_timer.start()

    # Exporting

    def export_scopes(self) -> list[ExportScope]:
        """What the Export menu offers for what is on screen now."""
        if self.crash_shown:
            return []
        scopes = []
        shown = self._shown_summaries()
        title = self._days_title()
        result = self._current_result
        if self._filtered() and result.total_records:
            scopes.append(ExportScope(
                SCOPE_SHOWN, "What's shown now", result.total_records, result.total_bytes
            ))
        if shown:
            scopes.append(ExportScope(
                SCOPE_DAYS,
                "Everything kept" if self.selected_days() is None else title,
                sum(s.record_count for s in shown),
                sum(s.byte_count for s in shown),
            ))
        problems = sum(s.warning_count + s.error_count for s in shown)
        if problems and not (self._filtered() and self.level_filter() == LEVEL_WARNINGS):
            scopes.append(ExportScope(
                SCOPE_PROBLEMS,
                f"{title}, warnings and errors",
                problems,
                sum(s.problem_bytes for s in shown),
            ))
        if len(shown) < len(self._summaries):
            scopes.append(ExportScope(
                SCOPE_EVERYTHING,
                f"Everything kept ({len(self._summaries)} days)",
                sum(s.record_count for s in self._summaries),
                sum(s.byte_count for s in self._summaries),
            ))
        return scopes

    def toggle_export_menu(self) -> None:
        if self.export_menu.isVisible():
            self.export_menu.hide()
        else:
            self.open_export_menu()

    def open_export_menu(self) -> None:
        """Offer what can be exported; the crash log on its own needs no choice."""
        if not self.export_btn.isEnabled():
            return
        scopes = self.export_scopes()
        if not scopes:
            self.start_export(SCOPE_CRASH, True)
            return
        crash = crash_log_path(self.log_file)
        size = crash.stat().st_size if has_crash_log(self.log_file) else 0
        self.export_menu.set_scopes(scopes, size)
        self.export_menu.open_under(self.export_btn)

    def export_texts(self, scope: str, include_crash: bool) -> list[str]:
        """The records a scope covers, whole, then the crash log line by line."""
        flush_logging_handlers()
        texts: list[str] = []
        if scope == SCOPE_SHOWN:
            texts = matching_text(
                self.log_file,
                days=self.selected_days(),
                level_filter=self.level_filter(),
                search=self.search_input.text(),
            )
        elif scope in (SCOPE_DAYS, SCOPE_PROBLEMS):
            texts = matching_text(
                self.log_file,
                days=self.selected_days(),
                level_filter=LEVEL_WARNINGS if scope == SCOPE_PROBLEMS else LEVEL_ALL,
            )
        elif scope == SCOPE_EVERYTHING:
            texts = matching_text(self.log_file)
        if include_crash or scope == SCOPE_CRASH:
            crash = read_crash_log(self.log_file, max_bytes=None).text
            if crash:
                if texts and not texts[-1].endswith("\n"):
                    texts[-1] += "\n"
                texts.append(("\n" if texts else "") + CRASH_LOG_HEADING + "\n")
                texts += crash.splitlines(keepends=True)
        return texts

    def _suggested_name(self, scope: str) -> str:
        if scope == SCOPE_CRASH:
            return default_export_filename(None, None, crash_only=True)
        days = None if scope == SCOPE_EVERYTHING else self.selected_days()
        if days is None:
            return default_export_filename(None, None)
        return default_export_filename(min(days), max(days))

    def start_export(self, scope: str, include_crash: bool) -> LogShareDialog | None:
        """Open the check step on a snapshot of what was chosen."""
        try:
            texts = self.export_texts(scope, include_crash)
        except OSError:
            logger.warning("Could not read the logs to export", exc_info=True)
            texts = []
        if not texts:
            self._set_transient_status("There is nothing left to export. Refresh and try again.")
            return None
        dialog = LogShareDialog(
            texts,
            log_file=self.log_file,
            suggested=_default_export_dir() / self._suggested_name(scope),
            known=known_names(),
            parent=self,
        )
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.saved.connect(self._on_saved)
        dialog.copied.connect(lambda: self._set_transient_status("Copied to the clipboard."))
        dialog.destroyed.connect(self._forget_share_dialog)
        self.share_dialog = dialog
        dialog.open()
        return dialog

    def _forget_share_dialog(self) -> None:
        if self.share_dialog is not None and sip.isdeleted(self.share_dialog):
            self.share_dialog = None

    def _on_saved(self, path: Path) -> None:
        self._last_exported_path = path
        self.show_exported_btn.show()
        self._set_transient_status(f"Saved {path.name}.")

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
        dialog.reload()
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    if focus_export:
        dialog.open_export_menu()
    return dialog
