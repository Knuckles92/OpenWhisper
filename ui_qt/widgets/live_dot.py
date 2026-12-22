"""The light that says a microphone is being recorded."""
from __future__ import annotations

import math

from PyQt6.QtCore import QPointF, Qt, QTimer
from PyQt6.QtGui import QPainter
from PyQt6.QtWidgets import QWidget

from ui_qt.utils.palette import token_color


class LiveDot(QWidget):
    """The recording light. It breathes only while audio is being captured."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(22, 22)
        self._live = False
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self._tick)

    @property
    def live(self) -> bool:
        return self._live

    def set_live(self, live: bool) -> None:
        self._live = bool(live)
        self._sync()

    def _sync(self) -> None:
        if self._live and self.isVisible():
            self._timer.start()
        else:
            self._timer.stop()
            self._phase = 0.0
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        self._sync()

    def _tick(self) -> None:
        # One breath every two seconds.
        self._phase = (self._phase + 0.025) % 1.0
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        centre = QPointF(self.width() / 2, self.height() / 2)
        if self._live:
            swell = 0.5 - 0.5 * math.cos(self._phase * 2 * math.pi)
            painter.setBrush(token_color("danger", round(40 + 50 * (1 - swell))))
            radius = 7.0 + 4.0 * swell
            painter.drawEllipse(centre, radius, radius)
            painter.setBrush(token_color("danger"))
        else:
            painter.setBrush(token_color("text-muted"))
        painter.drawEllipse(centre, 5.0, 5.0)
