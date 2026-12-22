"""The rail down the main window's left: its modes, then the app's own buttons.

The rail shows which mode is open and which are recording; it holds neither
fact. ``TabbedContentWidget`` owns the open mode and answers ``mode_chosen``,
and the window says what is live.
"""
from __future__ import annotations

from PyQt6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, QSize, Qt, QVariantAnimation, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import QAbstractButton, QSizePolicy, QVBoxLayout, QWidget

from ui_qt.utils.font_scale import scaled_font
from ui_qt.utils.icons import tinted_pixmap
from ui_qt.utils.palette import token_color
from ui_qt.widgets.live_dot import LiveDot
from ui_qt.widgets.profile_tile import PLAIN, TILE_RADIUS, TINTS, Tint, blend
from ui_qt.widgets.studio import scaled

#: The gap beside the buttons, left and right.
MARGIN = 8
#: Point size of a button's name.
_NAME_SIZE = 8.5
#: How strongly the open mode's colour fills its button.
_FILL = 0.24
_SLIDE_MS = 220


class RailButton(QAbstractButton):
    """An icon over its name; the icon alone, with the name as its tooltip, in a compact rail."""

    def __init__(self, name: str, icon: str, tint: Tint = PLAIN, *, mode: bool = False,
                 parent: QWidget | None = None):
        super().__init__(parent)
        self.setText(name)
        self.setAccessibleName(name)
        self.icon_file = icon
        self.tint = tint
        self.mode = mode
        #: Drawn quieter, for a mode this computer doesn't fully support.
        self.muted = False
        self.compact = False
        self.caption = ""
        self._tip = ""
        self.setCheckable(mode)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        # Up to its own height, and down to the smallest that holds its words.
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.dot = LiveDot(self)
        self.dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.dot.hide()

    def rename(self, name: str) -> None:
        self.setText(name)
        self.setAccessibleName(name)
        self._sync_tip()

    def nextCheckState(self) -> None:
        """A click asks for the mode; the rail checks the one that opened."""

    @staticmethod
    def _name_font() -> QFont:
        return scaled_font(_NAME_SIZE, QFont.Weight.DemiBold)

    def full_width(self) -> int:
        words = QFontMetrics(self._name_font()).horizontalAdvance(self.text())
        return max(scaled(84), words + scaled(8))

    @staticmethod
    def compact_width() -> int:
        return scaled(48)

    def _content_height(self) -> int:
        """The icon, the name and, for a mode, the line a recording adds."""
        line = QFontMetrics(self._name_font()).height()
        return self._icon_size() + scaled(4) + line * (2 if self.mode else 1)

    def _icon_size(self) -> int:
        return scaled(24 if self.mode else 20)

    def sizeHint(self) -> QSize:
        if self.compact:
            return QSize(self.compact_width(), scaled(48))
        return QSize(self.full_width(), self._content_height() + scaled(14))

    def minimumSizeHint(self) -> QSize:
        if self.compact:
            return QSize(self.compact_width(), scaled(36))
        return QSize(self.full_width(), self._content_height() + scaled(4))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()
            self.update()

    def set_tip(self, tip: str) -> None:
        self._tip = tip
        self._sync_tip()

    def _sync_tip(self) -> None:
        name = self.text()
        if not self.compact or name in self._tip:
            self.setToolTip(self._tip)
        else:
            self.setToolTip(f"{name}: {self._tip}" if self._tip else name)

    def set_compact(self, compact: bool) -> None:
        self.compact = compact
        self._sync_tip()
        self.updateGeometry()
        self._place_dot()
        self.update()

    def set_muted(self, muted: bool) -> None:
        self.muted = muted
        self.update()

    def set_live(self, tone: str, caption: str = "") -> None:
        """Mark the mode ``live`` or ``paused`` with ``caption`` under its name; "" clears it."""
        self.dot.set_live(tone == "live")
        self.dot.setVisible(bool(tone))
        self.caption = caption if tone else ""
        state = {"live": "Recording", "paused": "Paused"}.get(tone, "")
        self.setAccessibleDescription(" ".join(filter(None, (state, self.caption))))
        self._place_dot()
        self.update()

    def _icon_top(self) -> float:
        if self.compact:
            return (self.height() - self._icon_size()) / 2
        words = self._content_height()
        if self.mode and not self.caption:
            words -= QFontMetrics(self._name_font()).height()
        return (self.height() - words) / 2

    def _place_dot(self) -> None:
        corner = QPointF((self.width() + self._icon_size()) / 2 + 2, self._icon_top() + 3)
        self.dot.move(round(corner.x() - self.dot.width() / 2),
                      round(corner.y() - self.dot.height() / 2))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_dot()

    def _hovered(self) -> bool:
        return self.isEnabled() and self.underMouse()

    def _ink(self) -> str:
        if not self.isEnabled():
            return "text-faint"
        if self.isChecked():
            return "text-heading"
        hovered = self._hovered()
        if self.muted:
            return "text-muted" if hovered else "text-faint"
        return "text" if hovered else "text-secondary"

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        area = QRectF(self.rect())
        if self._hovered() and not self.isChecked():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("surface"))
            painter.drawRoundedRect(area, TILE_RADIUS, TILE_RADIUS)
        ink = token_color(self._ink())
        icon, top = self._icon_size(), self._icon_top()
        painter.drawPixmap(QPointF((area.width() - icon) / 2, top), tinted_pixmap(
            self.icon_file, token_color(self.tint.ink) if self.isChecked() else ink,
            icon, self.devicePixelRatioF()))
        if not self.compact:
            painter.setFont(self._name_font())
            painter.setPen(ink)
            line = painter.fontMetrics().height()
            top += icon + scaled(4)
            painter.drawText(QRectF(0, top, area.width(), line),
                             Qt.AlignmentFlag.AlignCenter, self.text())
            if self.caption:
                if not self.isChecked() and self.dot.live:
                    painter.setPen(token_color("danger-text"))
                painter.drawText(QRectF(0, top + line, area.width(), line),
                                 Qt.AlignmentFlag.AlignCenter, self.caption)
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color("accent-soft"), 2))
            painter.drawRoundedRect(area.adjusted(1, 1, -1, -1), TILE_RADIUS, TILE_RADIUS)


class ModeRail(QWidget):
    """The modes, a marker that slides to the open one, and the app's buttons at the foot."""

    #: A person clicked a mode, the open one included.
    mode_chosen = pyqtSignal(int)

    #: Each mode's name, icon and colour, in tab order.
    MODES = (
        ("Quick Record", "microphone-blue.svg", TINTS[0]),
        ("Walkthrough", "camera-gray.svg", TINTS[1]),
        ("Meeting Mode", "users-amber.svg", TINTS[2]),
    )

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("modeRail")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.compact = False
        self._current: int | None = None
        self._away = False
        self._slide = QVariantAnimation(self)
        self._slide.setDuration(_SLIDE_MS)
        self._slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._slide.setStartValue(0.0)
        self._slide.setEndValue(1.0)
        self._slide.valueChanged.connect(self._on_slide)
        self._slide_from: tuple[QRectF, QColor] | None = None

        self._column = QVBoxLayout(self)
        self._column.setContentsMargins(MARGIN, 14, MARGIN + 1, 12)
        self._column.setSpacing(6)
        self.modes = []
        for index, (name, icon, tint) in enumerate(self.MODES):
            button = RailButton(name, icon, tint, mode=True, parent=self)
            button.clicked.connect(lambda _checked=False, index=index: self.mode_chosen.emit(index))
            self._column.addWidget(button)
            self.modes.append(button)
        self._column.addStretch(1)
        self.stats_button = self._app_button("Stats", "chart-gray.svg")
        self.settings_button = self._app_button("Settings", "adjustments-slate.svg")
        self.tray_button = self._app_button("To tray", "arrow-bar-to-down-gray.svg")
        self._sync_width()

    def _app_button(self, name: str, icon: str) -> RailButton:
        button = RailButton(name, icon, parent=self)
        self._column.addWidget(button)
        return button

    def _buttons(self) -> list[RailButton]:
        return [*self.modes, self.stats_button, self.settings_button, self.tray_button]

    @property
    def current(self) -> int | None:
        return self._current

    def set_current(self, index: int) -> None:
        """Mark ``index`` as the open mode."""
        if index == self._current:
            return
        sliding = self.isVisible() and not self._away and self._current is not None
        self._slide_from = self._marker() if sliding else None
        self._slide.stop()
        self._current = index
        if sliding:
            self._slide.start()
        self._sync_checked()

    def set_away(self, away: bool) -> None:
        """Mark no mode while a screen that isn't one is in front of them."""
        self._away = away
        self._slide.stop()
        self._sync_checked()

    def _sync_checked(self) -> None:
        for number, button in enumerate(self.modes):
            button.setChecked(number == self._current and not self._away)
        self.update()

    def set_compact(self, compact: bool) -> None:
        if compact == self.compact:
            return
        self.compact = compact
        self._slide.stop()
        for button in self._buttons():
            button.set_compact(compact)
        self._sync_width()

    def width_when(self, compact: bool) -> int:
        """How wide the rail is with its names hidden, or shown."""
        if compact:
            button = RailButton.compact_width()
        else:
            button = max(each.full_width() for each in self._buttons())
        return button + 2 * MARGIN + 1

    def _sync_width(self) -> None:
        self.setFixedWidth(self.width_when(self.compact))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._sync_width()

    def _on_slide(self, _way) -> None:
        self.update()

    def hideEvent(self, event) -> None:
        # Also on the way to being closed: nothing may slide on a dead rail.
        self._slide.stop()
        super().hideEvent(event)

    def _marker(self) -> tuple[QRectF, QColor]:
        """Where the marker is now, and its colour."""
        button = self.modes[self._current]
        place, color = QRectF(button.geometry()), blend(button.tint, _FILL)
        if self._slide_from is None or self._slide.state() != QVariantAnimation.State.Running:
            return place, color
        start, start_color = self._slide_from
        way = self._slide.currentValue()

        def between(a: float, b: float) -> float:
            return a + (b - a) * way

        return (
            QRectF(place.x(), between(start.y(), place.y()),
                   place.width(), between(start.height(), place.height())),
            QColor(*(round(between(a, b)) for a, b in zip(
                start_color.getRgb()[:3], color.getRgb()[:3]))),
        )

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self._current is None or self._away:
            return
        place, color = self._marker()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(place, TILE_RADIUS, TILE_RADIUS)
