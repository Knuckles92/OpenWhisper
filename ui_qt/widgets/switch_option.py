"""An on/off option as a full-width row: its name, and a switch at the right."""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QRect, QRectF, QSize, Qt
from PyQt6.QtGui import QPainter, QPen
from PyQt6.QtWidgets import QCheckBox, QSizePolicy

from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.palette import token_color

_GAP = 12


class SwitchOption(QCheckBox):
    """A check box drawn as a switch row; the whole row toggles it.

    It stays a QCheckBox, so callers, keyboard use and screen readers treat
    it as one.
    """

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    @staticmethod
    def _track() -> QSize:
        scale = current_ui_font_scale()
        return QSize(round(36 * scale), round(20 * scale))

    def sizeHint(self) -> QSize:
        track = self._track()
        text = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic, self.text())
        return QSize(text.width() + _GAP + track.width(),
                     max(text.height(), track.height()) + round(10 * current_ui_font_scale()))

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(0.45)
        painter.setFont(self.font())
        painter.setPen(token_color("text"))
        size = self._track()
        words = QRect(0, 0, self.width() - size.width() - _GAP, self.height())
        painter.drawText(words, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())

        track = QRectF(self.width() - size.width() - 1, (self.height() - size.height()) / 2,
                       size.width(), size.height())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color("accent" if self.isChecked() else "border-hover"))
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        knob = track.height() - 5
        x = track.right() - knob - 2.5 if self.isChecked() else track.left() + 2.5
        painter.setBrush(token_color("on-accent"))
        painter.drawEllipse(QRectF(x, track.top() + 2.5, knob, knob))
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color("accent-soft"), 1.5))
            ring = track.adjusted(-1, -1, 1, 1)
            painter.drawRoundedRect(ring, ring.height() / 2, ring.height() / 2)
