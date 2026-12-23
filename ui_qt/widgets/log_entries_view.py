"""Log records as rows: when, which part of the app, and what it said."""
from __future__ import annotations

from datetime import date

from PyQt6.QtCore import QAbstractListModel, QModelIndex, QPointF, QRectF, QSize, Qt
from PyQt6.QtGui import (
    QAction,
    QFont,
    QFontMetrics,
    QKeySequence,
    QPainter,
    QTextLayout,
    QTextOption,
)
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QListView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
)

from services.system.desktop_session import use_omarchy_ui
from services.system.log_export import LogEntry
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.palette import token_color

#: A row is drawn whole or not at all, so an endless one would freeze the
#: list. Copy and export still have every line.
_MAX_DETAIL_LINES = 200
_MAX_CHARS = 20_000

_ENTRY_ROLE = Qt.ItemDataRole.UserRole


def _shortened(entry: LogEntry) -> tuple[str, str]:
    """The message and detail to draw, cut when they are far too long to read."""
    message = entry.message[:_MAX_CHARS]
    lines = entry.detail.split("\n") if entry.detail else []
    shown = "\n".join(lines[:_MAX_DETAIL_LINES])[:_MAX_CHARS]
    if len(message) < len(entry.message) or len(shown) < len(entry.detail):
        shown = f"{shown}\n… the rest is in the exported file".lstrip("\n")
    return message, shown


class _EntriesModel(QAbstractListModel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.entries: list[LogEntry] = []

    def set_entries(self, entries: list[LogEntry]) -> None:
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.entries)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        entry = self.entries[index.row()]
        if role == _ENTRY_ROLE:
            return entry
        if role == Qt.ItemDataRole.AccessibleTextRole:
            parts = (entry.time, entry.level.capitalize(), entry.area, entry.message)
            return ", ".join(part for part in parts if part)
        if role == Qt.ItemDataRole.DisplayRole:
            return entry.message
        return None


class _EntryDelegate(QStyledItemDelegate):
    _PAD_X = 20
    _PAD_Y = 4
    _GAP = 16
    #: With less room than this beside the time, at 100% text size, a message
    #: goes under it instead.
    _BESIDE = 300
    _BLOCK_X = 12
    _BLOCK_Y = 8

    def __init__(self, view: "LogEntriesView"):
        super().__init__(view)
        self._view = view
        self._heights: dict[int, int] = {}
        self._measured_for: tuple | None = None

    def forget(self) -> None:
        self._heights.clear()

    def _columns(self, font: QFont) -> tuple[int, int]:
        """Widths of the time and area columns."""
        metrics = QFontMetrics(font)
        time = metrics.horizontalAdvance("Dec 28  00:00:00" if self._view.dated else "00:00:00")
        area = max((metrics.horizontalAdvance(a) for a in self._view.areas), default=0)
        return time, area

    def _text_place(self, font: QFont, width: int) -> tuple[int, bool]:
        """Where messages start, and whether they sit under the time."""
        time, area = self._columns(font)
        left = self._PAD_X + time + self._GAP + area + (self._GAP if area else 0)
        if width - left - self._PAD_X < self._BESIDE * current_ui_font_scale():
            return self._PAD_X, True
        return left, False

    @staticmethod
    def _fixed(font: QFont) -> QFont:
        fixed = QFont(font)
        if use_omarchy_ui():
            fixed.setFamilies(["monospace"])
        else:
            fixed.setFamilies(["Cascadia Mono", "Consolas", "SF Mono", "Menlo", "monospace"])
        fixed.setStyleHint(QFont.StyleHint.Monospace)
        fixed.setWeight(QFont.Weight.Normal)
        return fixed

    @staticmethod
    def _strong(font: QFont) -> QFont:
        strong = QFont(font)
        strong.setWeight(QFont.Weight.DemiBold)
        return strong

    @staticmethod
    def _lay_out(text: str, font: QFont, width: int) -> tuple[QTextLayout, float]:
        layout = QTextLayout(text.replace("\n", "\u2028"), font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        height = 0.0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(40, width))
            line.setPosition(QPointF(0, height))
            height += line.height()
        layout.endLayout()
        return layout, height

    def sizeHint(self, option, index) -> QSize:
        width = self._view.viewport().width()
        key = (width, option.font.toString(), self._view.dated)
        if key != self._measured_for:
            self._measured_for = key
            self._heights.clear()
            self._left, self._under = self._text_place(option.font, width)
            self._metrics = QFontMetrics(option.font)
            self._strong_font = self._strong(option.font)
            self._fixed_font = self._fixed(option.font)
        row = index.row()
        height = self._heights.get(row)
        if height is None:
            entry = index.data(_ENTRY_ROLE)
            message, detail = _shortened(entry)
            room = width - self._left - self._PAD_X
            # Laying text out costs ten times as much as measuring it, and
            # nearly every message is one line.
            if not entry.is_error and self._metrics.horizontalAdvance(message) <= room:
                used = float(self._metrics.height())
            else:
                font = self._strong_font if entry.is_error else option.font
                used = self._lay_out(message, font, room)[1]
            if detail:
                inner = room - 2 * self._BLOCK_X
                used += self._lay_out(detail, self._fixed_font, inner)[1]
                used += 2 * self._BLOCK_Y + 6
            if self._under and (entry.time or entry.area):
                used += self._metrics.height()
            height = self._heights[row] = round(used) + 2 * self._PAD_Y
        return QSize(0, height)

    def paint(self, painter: QPainter, option, index) -> None:
        entry: LogEntry = index.data(_ENTRY_ROLE)
        message, detail = _shortened(entry)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = option.rect
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(rect, token_color("accent-tint-strong"))
        elif entry.is_error:
            painter.fillRect(rect, token_color("danger", 26))
        elif entry.is_warning:
            painter.fillRect(rect, token_color("warning", 18))

        font = option.font
        time_width, _area_width = self._columns(font)
        metrics = QFontMetrics(font)
        top = rect.top() + self._PAD_Y
        painter.setFont(font)
        painter.setPen(token_color("text-secondary-strong"))
        x = rect.left() + self._PAD_X
        painter.drawText(QPointF(x, top + metrics.ascent()), self._view.when(entry))
        painter.drawText(
            QPointF(x + time_width + self._GAP, top + metrics.ascent()), entry.area
        )

        start, under = self._text_place(font, rect.width())
        if under and (entry.time or entry.area):
            top += metrics.height()
        left = rect.left() + start
        room = rect.right() + 1 - self._PAD_X - left
        color, body_font = "text-body", font
        if entry.is_error:
            color, body_font = "danger-text-soft", self._strong(font)
        elif entry.is_warning:
            color = "warning-text"
        layout, height = self._lay_out(message, body_font, room)
        painter.setPen(token_color(color))
        layout.draw(painter, QPointF(left, top))
        if detail:
            block, block_height = self._lay_out(
                detail, self._fixed(font), room - 2 * self._BLOCK_X
            )
            box = QRectF(left, top + height + 4, room, block_height + 2 * self._BLOCK_Y)
            radius = 2 if use_omarchy_ui() else 8
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("surface-sunken"))
            painter.drawRoundedRect(box, radius, radius)
            painter.setPen(token_color("text-body"))
            block.draw(painter, box.topLeft() + QPointF(self._BLOCK_X, self._BLOCK_Y))
        painter.restore()


class LogEntriesView(QListView):
    """A read-only list of log records. Copying gives the lines as written."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("logsEntries")
        self.setAccessibleName("Log entries")
        self.areas: tuple[str, ...] = ()
        #: Several days are shown, so each row says which one it is from.
        self.dated = False
        self._model = _EntriesModel(self)
        self._delegate = _EntryDelegate(self)
        self.setModel(self._model)
        self.setItemDelegate(self._delegate)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setFrameShape(QListView.Shape.NoFrame)

        # Rows change height with the window, so staying on the newest entry
        # means following the end of the list as it moves.
        self._at_end = True
        bar = self.verticalScrollBar()
        bar.valueChanged.connect(self._on_scrolled)
        bar.rangeChanged.connect(self._on_range_changed)

        self.copy_action = QAction("Copy", self)
        self.copy_action.setShortcut(QKeySequence.StandardKey.Copy)
        self.copy_action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        self.copy_action.triggered.connect(self.copy_selected)
        self.addAction(self.copy_action)

    @property
    def entries(self) -> list[LogEntry]:
        return self._model.entries

    def set_entries(self, entries: list[LogEntry]) -> None:
        """Show ``entries`` with the newest, at the end, in view."""
        self.areas = tuple({entry.area for entry in entries if entry.area})
        self.dated = len({entry.day for entry in entries if entry.day}) > 1
        self._delegate.forget()
        self._model.set_entries(entries)
        self._at_end = True
        self.scrollToBottom()

    def _on_scrolled(self, value: int) -> None:
        self._at_end = value >= self.verticalScrollBar().maximum()

    def _on_range_changed(self, _minimum: int, maximum: int) -> None:
        if self._at_end:
            self.verticalScrollBar().setValue(maximum)

    def when(self, entry: LogEntry) -> str:
        """The time in a row, with its day when the list spans several."""
        if not self.dated or not entry.day:
            return entry.time
        day = date.fromisoformat(entry.day)
        return f"{day:%b} {day.day}  {entry.time}"

    def selected_text(self) -> str:
        rows = sorted(index.row() for index in self.selectedIndexes())
        return "".join(self.entries[row].raw for row in rows)

    def copy_selected(self) -> bool:
        text = self.selected_text()
        clipboard = QApplication.clipboard()
        if not text or clipboard is None:
            return False
        clipboard.setText(text)
        return True

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)
        self.copy_action.setEnabled(bool(self.selectedIndexes()))
        menu.addAction(self.copy_action)
        everything = menu.addAction("Select all")
        everything.triggered.connect(self.selectAll)
        menu.aboutToHide.connect(lambda: self.copy_action.setEnabled(True))
        menu.exec(event.globalPos())
