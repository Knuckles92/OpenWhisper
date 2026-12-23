"""The Logs window's left side: one row per day kept, and the crash log."""
from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta

from PyQt6.QtCore import QItemSelectionModel, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QFontMetrics, QPainter
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
)

from services.system.desktop_session import use_omarchy_ui
from services.system.log_export import LogDaySummary
from ui_qt.utils.palette import token_color

_DAY_ROLE = Qt.ItemDataRole.UserRole
_NAME_ROLE = Qt.ItemDataRole.UserRole + 1
_DATE_ROLE = Qt.ItemDataRole.UserRole + 2
_COUNTS_ROLE = Qt.ItemDataRole.UserRole + 3
#: This day's share of the busiest day, 0 to 1.
_SHARE_ROLE = Qt.ItemDataRole.UserRole + 4

_ALL = "all"


def day_name(day: date, today: date) -> str:
    """``Today``, ``Yesterday``, the weekday of the past week, or the date itself."""
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    if timedelta(0) < today - day < timedelta(days=7):
        return f"{day:%A}"
    return short_date(day, today)


def short_date(day: date, today: date) -> str:
    text = f"{day:%b} {day.day}"
    return text if day.year == today.year else f"{text}, {day.year}"


def _bold(font: QFont) -> QFont:
    strong = QFont(font)
    strong.setWeight(QFont.Weight.DemiBold)
    return strong


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}" + ("" if count == 1 else "s")


class _DayDelegate(QStyledItemDelegate):
    """A day's name, its errors and warnings, and a bar for how much it holds."""

    _PAD_X = 12
    _PAD_Y = 8
    _BAR = 3

    def sizeHint(self, option, index) -> QSize:
        height = QFontMetrics(_bold(option.font)).height()
        return QSize(0, height + 2 * self._PAD_Y + 6 + self._BAR)

    def paint(self, painter: QPainter, option, index) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        rect = QRectF(option.rect).adjusted(0, 1, 0, -1)
        radius = 2 if use_omarchy_ui() else 8
        painter.setPen(Qt.PenStyle.NoPen)
        if selected or hovered:
            painter.setBrush(token_color("accent-tint-strong" if selected else "surface"))
            painter.drawRoundedRect(rect, radius, radius)
        if option.state & QStyle.StateFlag.State_HasFocus:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(token_color("accent-soft"))
            painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        strong = _bold(option.font)
        metrics = QFontMetrics(strong)
        small = QFontMetrics(option.font)
        left = rect.left() + self._PAD_X
        right = rect.right() - self._PAD_X
        top = rect.top() + self._PAD_Y - 1
        height = metrics.height()

        warnings, errors = index.data(_COUNTS_ROLE)
        painter.setFont(strong)
        for count, dot, text in (
            (warnings, "warning", "warning-text"),
            (errors, "danger", "danger-text-soft"),
        ):
            if not count:
                continue
            label = f"{count:,}"
            right -= metrics.horizontalAdvance(label)
            painter.setPen(token_color(text))
            painter.drawText(QRectF(right, top, 200, height), Qt.AlignmentFlag.AlignVCenter, label)
            right -= 11
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color(dot))
            painter.drawEllipse(QRectF(right, top + height / 2 - 3.5, 7, 7))
            right -= 9

        name = metrics.elidedText(
            index.data(_NAME_ROLE), Qt.TextElideMode.ElideRight, int(max(0, right - left))
        )
        painter.setPen(token_color("text-heading" if selected else "text-body"))
        painter.drawText(
            QRectF(left, top, right - left, height), Qt.AlignmentFlag.AlignVCenter, name
        )
        at = left + metrics.horizontalAdvance(name) + 8
        when = index.data(_DATE_ROLE)
        # Half a date says nothing, so it goes when the counts need the room.
        if at + small.horizontalAdvance(when) <= right:
            painter.setFont(option.font)
            painter.setPen(token_color("text-body" if selected else "text-secondary-strong"))
            painter.drawText(
                QRectF(at, top, right - at, height), Qt.AlignmentFlag.AlignVCenter, when
            )

        share = index.data(_SHARE_ROLE)
        if share:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("accent-soft" if selected else "border-hover"))
            width = max(self._BAR, (rect.width() - 2 * self._PAD_X) * share)
            painter.drawRoundedRect(
                QRectF(left, rect.bottom() - self._PAD_Y, width, self._BAR), 1.5, 1.5
            )
        painter.restore()


class LogDaysRail(QFrame):
    """Pick a day, several with Shift or Ctrl, every day, or the crash log."""

    #: The days or the source picked by the user changed.
    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("logsRail")
        self._crash_shown = False
        self._loading = False

        column = QVBoxLayout(self)
        column.setContentsMargins(10, 12, 10, 10)
        column.setSpacing(8)

        self.days = QListWidget()
        self.days.setObjectName("logsDays")
        self.days.setAccessibleName("Days")
        self.days.setToolTip("Hold Shift or Ctrl to pick several days")
        self.days.setItemDelegate(_DayDelegate(self.days))
        self.days.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.days.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.days.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.days.setUniformItemSizes(True)
        self.days.setMouseTracking(True)
        self.days.itemSelectionChanged.connect(self._on_days_changed)
        column.addWidget(self.days, stretch=1)

        self.crash_btn = QPushButton("Crash log")
        self.crash_btn.setObjectName("logsCrashBtn")
        self.crash_btn.setCheckable(True)
        self.crash_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.crash_btn.clicked.connect(self._on_crash_clicked)
        self.crash_btn.hide()
        column.addWidget(self.crash_btn)

    @property
    def crash_shown(self) -> bool:
        return self._crash_shown

    def selected_days(self) -> set[date] | None:
        """The days picked, or None for everything kept."""
        picked = {item.data(_DAY_ROLE) for item in self.days.selectedItems()}
        return None if _ALL in picked else picked

    def set_days(self, summaries: Sequence[LogDaySummary], today: date) -> None:
        """Show these days, newest first, keeping the selection that still exists."""
        before = {item.data(_DAY_ROLE) for item in self.days.selectedItems()}
        scroll = self.days.verticalScrollBar()
        offset = scroll.value() if scroll is not None else 0
        busiest = max((s.record_count for s in summaries), default=0) or 1
        self._loading = True
        try:
            self.days.clear()
            if len(summaries) > 1:
                self._add(
                    _ALL,
                    "All days",
                    f"{len(summaries)} kept",
                    sum(s.record_count for s in summaries),
                    sum(s.warning_count for s in summaries),
                    sum(s.error_count for s in summaries),
                    0,
                )
            for summary in reversed(summaries):
                self._add(
                    summary.day,
                    day_name(summary.day, today),
                    short_date(summary.day, today),
                    summary.record_count,
                    summary.warning_count,
                    summary.error_count,
                    summary.record_count / busiest,
                )
            if not self._crash_shown:
                self._select(before)
            if scroll is not None:
                scroll.setValue(offset)
        finally:
            self._loading = False

    def _add(self, key, name, when, records, warnings, errors, share) -> None:
        item = QListWidgetItem()
        item.setData(_DAY_ROLE, key)
        item.setData(_NAME_ROLE, name)
        item.setData(_DATE_ROLE, "" if when == name else when)
        item.setData(_COUNTS_ROLE, (warnings, errors))
        item.setData(_SHARE_ROLE, share)
        spoken = [name] if when == name else [name, when]
        spoken.append(f"{records:,} " + ("entry" if records == 1 else "entries"))
        if errors:
            spoken.append(_plural(errors, "error"))
        if warnings:
            spoken.append(_plural(warnings, "warning"))
        item.setData(Qt.ItemDataRole.AccessibleTextRole, ", ".join(spoken))
        self.days.addItem(item)

    def _rows(self):
        return (self.days.item(row) for row in range(self.days.count()))

    def _select(self, keys) -> bool:
        """Select the rows in ``keys``, or the newest day when there are none."""
        matches = [item for item in self._rows() if item.data(_DAY_ROLE) in keys]
        if not matches:
            matches = [i for i in self._rows() if i.data(_DAY_ROLE) != _ALL][:1]
        self.days.clearSelection()
        for item in matches:
            item.setSelected(True)
        if matches:
            self.days.setCurrentItem(matches[0], QItemSelectionModel.SelectionFlag.NoUpdate)
        return bool(matches)

    def select_days(self, days: Sequence[date] | None) -> None:
        """Pick ``days``, or everything kept with None."""
        keys = {_ALL} if days is None else set(days)
        if days is None and self.days.count() == 1:
            keys = {self.days.item(0).data(_DAY_ROLE)}
        self._loading = True
        try:
            self._leave_crash()
            self._select(keys)
        finally:
            self._loading = False
        self.changed.emit()

    def show_crash_log(self) -> None:
        self._loading = True
        try:
            self._crash_shown = True
            self.crash_btn.setChecked(True)
            self.days.clearSelection()
        finally:
            self._loading = False
        self.changed.emit()

    def set_crash_reports(self, available: bool, count: int) -> None:
        """Offer the crash log. ``count`` is 0 when it holds no dump we know."""
        self.crash_btn.setVisible(available)
        self.crash_btn.setText(
            "Crash log\n" + (_plural(count, "crash report") if count else "Has entries")
        )
        if not available and self._crash_shown:
            self._loading = True
            try:
                self._leave_crash()
                self._select(set())
            finally:
                self._loading = False

    def _leave_crash(self) -> None:
        self._crash_shown = False
        self.crash_btn.setChecked(False)

    def _on_crash_clicked(self) -> None:
        self.show_crash_log()

    def _on_days_changed(self) -> None:
        if self._loading:
            return
        if not self.days.selectedItems():
            # Ctrl-clicking the only day picked would leave nothing to show.
            current = self.days.currentItem()
            if self._crash_shown or current is None:
                return
            self._loading = True
            try:
                current.setSelected(True)
            finally:
                self._loading = False
            return
        self._leave_crash()
        self.changed.emit()
