"""Painted pieces of the Host Mode page's three looks (ui_qt/widgets/host_dashboard.py).

The page arranges the same sections three ways. What only one look needs is
here: the signal flow's computers, wires and decode meter, the bento deck's
small charts, and the constellation map. None of them reads the service; the
page hands each what to show.

A *computer* is the dict the page builds per paired computer: ``id``,
``name``, ``state`` (busy, connected or offline), ``line`` (what it is doing,
in words), ``detail`` (how it reaches this computer, or when it paired) and
``ring`` (lan or tailscale).

Motion answers real events only, as on the rest of the page: dashes and
pulses run toward this computer while a paired computer's audio is being
decoded, and one pulse runs back when a transcription is returned.
"""
from __future__ import annotations

from math import cos, pi, radians, sin
from typing import Dict, List, Optional, Sequence, Tuple

from PyQt6.QtCore import QElapsedTimer, QPoint, QPointF, QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from services.system.desktop_session import use_omarchy_ui
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.eliding_label import ElidingLabel

#: The looks, in the picker's order: (key, name, what it shows).
HOST_VIEWS: Tuple[Tuple[str, str, str], ...] = (
    ("flow", "Signal flow",
     "Audio comes in from paired computers on the left, this computer's "
     "engine decodes it in the middle, and text goes back on the right."),
    ("deck", "Bento deck",
     "Everything in tiles: sharing, who is connected, today's numbers, the "
     "engine, recent activity and pairing."),
    ("map", "Constellation",
     "This computer at the centre and paired computers around it, by how "
     "they reach it."),
)
#: The look a new install opens with.
DEFAULT_HOST_VIEW = "flow"

_FRAME_MS = 33
_PULSE_MS = 900


def view_name(view: str) -> str:
    return next((name for key, name, _about in HOST_VIEWS if key == view), view)


def _scaled_font(widget: QWidget, factor: float, bold: bool = False) -> QFont:
    font = QFont(widget.font())
    if font.pointSizeF() > 0:
        font.setPointSizeF(font.pointSizeF() * factor)
    elif font.pixelSize() > 0:
        font.setPixelSize(max(1, round(font.pixelSize() * factor)))
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


def _elided(metrics: QFontMetricsF, text: str, width: float) -> str:
    return metrics.elidedText(text, Qt.TextElideMode.ElideRight, max(0.0, width))


def corner(radius: float) -> float:
    """A painted surface's corner: Omarchy's, where its stylesheet squares the rest."""
    return 2.0 if use_omarchy_ui() else radius


class Cell(QFrame):
    """A framed piece of the page, as wide as the arrangement makes it.

    Its text elides or wraps, so how long that text is says nothing about the
    room it needs. Preferring only its minimum width lets a row share its room
    by the stretches the arrangement set: a layout short of the width its
    items prefer shrinks them evenly instead.
    """

    def sizeHint(self) -> QSize:
        return QSize(self.minimumSizeHint().width(), super().sizeHint().height())


def _state_color(state: str, alpha: Optional[int] = None) -> QColor:
    if state == "busy":
        return token_color("accent-cyan", alpha)
    if state == "connected":
        return token_color("success", alpha)
    return token_color("text-muted", alpha)


def paint_computer(painter: QPainter, center: QPointF, radius: float, state: str) -> None:
    """A paired computer as a round badge with a small laptop in it."""
    painter.save()
    if state == "busy":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color("accent-cyan", 38))
        painter.drawEllipse(center, radius + 5, radius + 5)
    border = {"busy": token_color("accent-cyan"),
              "connected": token_color("border-strong")}.get(state, token_color("border"))
    painter.setPen(QPen(border, 1.8 if state == "busy" else 1.2))
    painter.setBrush(token_color("surface-hover" if state != "offline" else "surface"))
    painter.drawEllipse(center, radius, radius)
    ink = token_color("text-heading" if state != "offline" else "text-muted")
    pen = QPen(ink, 1.5)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    unit = radius / 20.0
    screen = QRectF(center.x() - 7 * unit, center.y() - 6.5 * unit, 14 * unit, 9.5 * unit)
    painter.drawRoundedRect(screen, 1.6 * unit, 1.6 * unit)
    base = center.y() + 6.5 * unit
    painter.drawLine(QPointF(center.x() - 9.5 * unit, base), QPointF(center.x() + 9.5 * unit, base))
    if state == "connected":
        painter.setPen(QPen(token_color("surface"), 1.5))
        painter.setBrush(token_color("success"))
        painter.drawEllipse(QPointF(center.x() + radius * 0.72, center.y() - radius * 0.72),
                            4.0, 4.0)
    painter.restore()


def paint_server(painter: QPainter, center: QPointF, scale: float, lit: QColor) -> None:
    """This computer: two rack units, the top one's light in ``lit``."""
    painter.save()
    painter.setPen(QPen(token_color("text-heading"), 1.7 * scale))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    top = QRectF(center.x() - 13 * scale, center.y() - 12 * scale, 26 * scale, 10.5 * scale)
    bottom = QRectF(center.x() - 13 * scale, center.y() + 1.5 * scale, 26 * scale, 10.5 * scale)
    for unit in (top, bottom):
        painter.drawRoundedRect(unit, 3 * scale, 3 * scale)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(lit)
    painter.drawEllipse(QPointF(top.left() + 6 * scale, top.center().y()), 1.9 * scale, 1.9 * scale)
    painter.setBrush(token_color("text-muted"))
    painter.drawEllipse(QPointF(bottom.left() + 6 * scale, bottom.center().y()),
                        1.9 * scale, 1.9 * scale)
    painter.restore()


class _Animated(QWidget):
    """A painted widget whose timer runs only while shown and something moves."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._clock = QElapsedTimer()
        self._clock.start()
        self._pulses: List[tuple] = []
        self._timer = QTimer(self)
        self._timer.setInterval(_FRAME_MS)
        self._timer.timeout.connect(self._tick)

    def _moving(self) -> bool:
        return bool(self._pulses)

    @property
    def animating(self) -> bool:
        return self._timer.isActive()

    def _sync(self) -> None:
        if self._moving() and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _tick(self) -> None:
        now = self._clock.elapsed()
        self._pulses = [pulse for pulse in self._pulses if now - pulse[0] < _PULSE_MS]
        self._sync()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._timer.stop()


# ---- small charts ----

class MiniBars(QWidget):
    """Counts as bars, oldest first; the last one (now) is brightest."""

    def __init__(self, tone: str = "accent", height: int = 46, parent=None):
        super().__init__(parent)
        self._tone = tone
        self._values: Tuple[int, ...] = ()
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    @property
    def values(self) -> Tuple[int, ...]:
        return self._values

    def set_values(self, values: Sequence[int]) -> None:
        values = tuple(max(0, int(value)) for value in values)
        if values != self._values:
            self._values = values
            self.update()

    def paintEvent(self, _event) -> None:
        if not self._values:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        count = len(self._values)
        gap = 3.0
        width = max(2.0, min(22.0, (self.width() - gap * (count - 1)) / count))
        # Right-aligned: the bar for now sits at the edge however few there are.
        left = self.width() - count * width - (count - 1) * gap
        peak = max(max(self._values), 1)
        room = self.height() - 2.0
        for index, value in enumerate(self._values):
            last = index == count - 1
            height = max(2.0, room * value / peak) if value else 2.0
            if value:
                painter.setBrush(token_color(self._tone, 255 if last else 150))
            else:
                painter.setBrush(token_color("text-faint", 120))
            rect = QRectF(left + index * (width + gap), self.height() - height, width, height)
            painter.drawRoundedRect(rect, 2.0, 2.0)


class Sparkline(QWidget):
    """A line through recent values, oldest first, with the newest marked."""

    def __init__(self, tone: str = "warning", height: int = 46, parent=None):
        super().__init__(parent)
        self._tone = tone
        self._values: Tuple[float, ...] = ()
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    @property
    def values(self) -> Tuple[float, ...]:
        return self._values

    def set_values(self, values: Sequence[float]) -> None:
        values = tuple(float(value) for value in values)
        if values != self._values:
            self._values = values
            self.update()

    def paintEvent(self, _event) -> None:
        if len(self._values) < 2:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        low, high = min(self._values), max(self._values)
        span = (high - low) or 1.0
        pad = 5.0
        room = self.height() - 2 * pad
        step = (self.width() - 2 * pad) / (len(self._values) - 1)
        points = [QPointF(pad + index * step,
                          pad + room * (1.0 - (0.5 if high == low else (value - low) / span)))
                  for index, value in enumerate(self._values)]
        line = QPainterPath(points[0])
        for point in points[1:]:
            line.lineTo(point)
        area = QPainterPath(line)
        area.lineTo(points[-1].x(), self.height())
        area.lineTo(points[0].x(), self.height())
        area.closeSubpath()
        painter.fillPath(area, token_color(self._tone, 40))
        pen = QPen(token_color(self._tone), 1.6)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawPath(line)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color(self._tone))
        painter.drawEllipse(points[-1], 3.0, 3.0)


# ---- signal flow ----

class DecodeMeter(_Animated):
    """Audio in, text out: moving while a paired computer's audio is decoded.

    The bars are not a level meter; the host knows only that a request is
    being decoded and for whom, and that is all this shows.
    """

    MIN_HEIGHT = 108
    MAX_HEIGHT = 230

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostDecodeMeter")
        self.setMinimumHeight(self.MIN_HEIGHT)
        self.setMaximumHeight(self.MAX_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._names: Tuple[str, ...] = ()
        self._idle = ""

    def sizeHint(self) -> QSize:
        return QSize(260, self.MIN_HEIGHT)

    @property
    def busy(self) -> bool:
        return bool(self._names)

    def set_activity(self, names: Sequence[str], idle: str) -> None:
        """Who is being decoded for now, or what to say while nobody is."""
        names = tuple(names)
        if names == self._names and idle == self._idle:
            return
        self._names, self._idle = names, idle
        self.setAccessibleDescription(
            f"Decoding audio from {', '.join(names)}" if names else idle
        )
        self._sync()

    def _moving(self) -> bool:
        return self.busy

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(token_color("border-subtle"), 1.0))
        painter.setBrush(token_color("surface-sunken"))
        painter.drawRoundedRect(frame, corner(10), corner(10))

        busy = self.busy
        left, right = 14.0, self.width() - 14.0
        small = _scaled_font(self, 0.92)
        bold = _scaled_font(self, 0.96, bold=True)
        metrics = QFontMetricsF(small)
        head = QRectF(left, 9, right - left, 20)
        painter.setFont(bold)
        painter.setPen(token_color("accent-cyan" if busy else "text-muted"))
        title = "Decoding now" if busy else (self._idle or "Waiting for audio")
        title_width = QFontMetricsF(bold).horizontalAdvance(title)
        painter.drawText(head, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, title)
        if busy:
            painter.setFont(small)
            painter.setPen(token_color("text-secondary"))
            who = _elided(metrics, ", ".join(self._names), right - left - title_width - 16)
            painter.drawText(head, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, who)

        # Under the heading: audio takes the taller band, text the rest.
        top = head.bottom() + 6
        room = self.height() - top - 12
        audio = QRectF(left, top, right - left, room * 0.58)
        text = QRectF(left, audio.bottom() + 4, right - left, room * 0.42 - 4)
        painter.setFont(small)
        painter.setPen(token_color("text-muted"))
        label_width = max(metrics.horizontalAdvance("audio in"),
                          metrics.horizontalAdvance("text out")) + 12
        for band, label in ((audio, "audio in"), (text, "text out")):
            painter.drawText(QRectF(band.left(), band.top(), label_width, band.height()),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)

        start = left + label_width
        span = max(0.0, right - start)
        now = self._clock.elapsed() / 1000.0
        painter.setPen(Qt.PenStyle.NoPen)
        # Audio in: bars that move while decoding, a flat row of dots otherwise.
        pitch = 7.0
        tallest = max(8.0, audio.height() - 6)
        for index in range(int(span // pitch)):
            if busy:
                wave = (sin(now * 5.2 + index * 0.55) + sin(now * 3.1 + index * 1.3) * 0.7) / 1.7
                height = 5.0 + (tallest - 5.0) * abs(wave)
                painter.setBrush(token_color("accent-cyan", 235))
            else:
                height = 3.0
                painter.setBrush(token_color("text-faint", 150))
            painter.drawRoundedRect(
                QRectF(start + index * pitch, audio.center().y() - height / 2, 3.6, height), 1.8, 1.8)
        # Text out: lines being written while decoding, faint rules otherwise.
        fractions = (0.92, 0.78, 0.55)
        step = min(12.0, text.height() / len(fractions))
        first = text.center().y() - step * (len(fractions) - 1) / 2 - 2
        for row, fraction in enumerate(fractions):
            y = first + row * step
            painter.setBrush(token_color("text-faint", 70 if busy else 110))
            painter.drawRoundedRect(QRectF(start, y, span * fraction, 4.0), 2, 2)
            if busy:
                written = min(1.0, max(0.0, ((now / 2.6) % 1.0) * len(fractions) - row))
                if written > 0:
                    painter.setBrush(token_color("success"))
                    painter.drawRoundedRect(QRectF(start, y, span * fraction * written, 4.0), 2, 2)


class _NodeGlyph(QWidget):
    SIZE = 46

    def __init__(self, parent=None):
        super().__init__(parent)
        self._state = "offline"
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        paint_computer(painter, QPointF(self.width() / 2, self.height() / 2), 17.0, self._state)


class ComputerNode(Cell):
    """One paired computer in the signal flow's left column."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostNode")
        self.setProperty("state", "offline")
        self.state = "offline"
        self.device_id = ""
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 10, 14, 10)
        row.setSpacing(12)
        self.glyph = _NodeGlyph()
        row.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(1)
        self.name = ElidingLabel("")
        self.name.setObjectName("hostNodeName")
        self.line = ElidingLabel("")
        self.line.setObjectName("hostNodeLine")
        self.detail = ElidingLabel("")
        self.detail.setObjectName("hostNodeDetail")
        for label in (self.name, self.line, self.detail):
            text.addWidget(label)
        row.addLayout(text, 1)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def show_computer(self, computer: dict) -> None:
        self.device_id = computer["id"]
        self.name.setText(computer["name"])
        self.line.setText(computer["line"])
        self.detail.setText(computer["detail"])
        self.detail.setVisible(bool(computer["detail"]))
        self.setToolTip(computer.get("tip", ""))
        self.setAccessibleName(f"{computer['name']}: {computer['line']}")
        state = computer["state"]
        if state != self.state:
            self.state = state
            self.glyph.set_state(state)
            set_style_property(self, "state", state)
            for label in (self.name, self.line):
                set_style_property(label, "state", state)


class FlowStage(_Animated):
    """The signal flow's three columns, with wires painted between them.

    The page fills ``left``, ``middle`` and ``right``, then names what the
    wires join with ``set_wires``: each input and its state on the left, the
    hub they all reach, and the outputs on the right.
    """

    #: The room between columns, which the wires cross.
    GAP = 56
    #: Each column's share of the rest: computers, engine, what went back.
    SHARES = (9, 10, 8)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostFlowStage")
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(0)
        grid.setVerticalSpacing(14)
        self.left = QVBoxLayout()
        self.middle = QVBoxLayout()
        self.right = QVBoxLayout()
        # Columns 1 and 3 are the gaps the wires cross.
        for column, index, stretch in zip((self.left, self.middle, self.right), (0, 2, 4), self.SHARES):
            column.setContentsMargins(0, 0, 0, 0)
            column.setSpacing(10)
            grid.addLayout(column, 0, index)
            grid.setColumnStretch(index, stretch)
        for gap in (1, 3):
            grid.setColumnMinimumWidth(gap, self.GAP)
        grid.setRowStretch(0, 1)
        #: Under the first two columns, and under the third: the rest of the
        #: page, kept on the stage's grid so its edges line up with the columns.
        self.below = QHBoxLayout()
        self.aside = QVBoxLayout()
        self.aside.setSpacing(12)
        self.aside.addStretch(1)
        self.foot = QHBoxLayout()
        self.foot_aside = QVBoxLayout()
        for row, (wide, narrow) in enumerate(((self.below, self.aside),
                                              (self.foot, self.foot_aside)), start=1):
            # Up to the third column, less the page's usual gap between cards.
            wide.setContentsMargins(0, 0, 14, 0)
            narrow.setContentsMargins(0, 0, 0, 0)
            grid.addLayout(wide, row, 0, 1, 4)
            grid.addLayout(narrow, row, 4)
        self._inputs: List[Tuple[QWidget, str]] = []
        self._hub: Optional[QWidget] = None
        self._outputs: List[QWidget] = []
        self._live = False

    def set_wires(self, inputs: Sequence[Tuple[QWidget, str]], hub: Optional[QWidget],
                  outputs: Sequence[QWidget], live: bool) -> None:
        """``live`` is whether the hub is sharing; idle wires are fainter when not."""
        self._inputs = list(inputs)
        self._hub = hub
        self._outputs = list(outputs)
        self._live = bool(live)
        self._sync()

    def clear_wires(self) -> None:
        self.set_wires((), None, (), False)

    @property
    def wire_states(self) -> List[str]:
        return [state for _widget, state in self._inputs]

    def pulse(self) -> None:
        """A transcription went back: one pulse runs out along the output wires."""
        if self.isVisible() and self._outputs:
            self._pulses.append((self._clock.elapsed(),))
            self._sync()

    def _moving(self) -> bool:
        return bool(self._pulses) or any(state == "busy" for _widget, state in self._inputs)

    def _box(self, widget: Optional[QWidget]) -> Optional[QRectF]:
        try:
            if widget is None or not self.isAncestorOf(widget) or not widget.isVisibleTo(self):
                return None
            return QRectF(QRectF(widget.rect()).translated(QPointF(widget.mapTo(self, QPoint(0, 0)))))
        except RuntimeError:  # Deleted since the page last named the wires.
            return None

    @staticmethod
    def _wire(start: QPointF, end: QPointF) -> QPainterPath:
        path = QPainterPath(start)
        bend = (end.x() - start.x()) / 2
        path.cubicTo(QPointF(start.x() + bend, start.y()), QPointF(end.x() - bend, end.y()), end)
        return path

    def paintEvent(self, _event) -> None:
        hub = self._box(self._hub)
        if hub is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        now = self._clock.elapsed()

        inputs = [(box, state) for box, state in
                  ((self._box(widget), state) for widget, state in self._inputs) if box is not None]
        for index, (box, state) in enumerate(inputs):
            # Spread along the hub's side, in the order the computers are listed.
            y = hub.top() + hub.height() * (index + 1) / (len(inputs) + 1)
            path = self._wire(QPointF(box.right(), box.center().y()), QPointF(hub.left(), y))
            if state == "busy":
                painter.setPen(QPen(token_color("accent-cyan", 70), 2.0))
                painter.drawPath(path)
                pen = QPen(token_color("accent-cyan"), 2.0)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setDashPattern([3.0, 5.0])
                pen.setDashOffset(-now / 45.0)
                painter.setPen(pen)
            elif state == "connected":
                painter.setPen(QPen(token_color("border-strong" if self._live else "border"), 1.5))
            else:
                pen = QPen(token_color("border-strong", 170), 1.2)
                pen.setDashPattern([2.0, 5.0])
                painter.setPen(pen)
            painter.drawPath(path)

        outputs = [box for box in (self._box(widget) for widget in self._outputs) if box is not None]
        busy = any(state == "busy" for _box, state in inputs)
        for index, box in enumerate(outputs):
            y = hub.top() + hub.height() * (index + 1) / (len(outputs) + 1)
            path = self._wire(QPointF(hub.right(), y), QPointF(box.left(), box.center().y()))
            painter.setPen(QPen(token_color("border-strong" if self._live else "border"), 1.5))
            painter.drawPath(path)
            if busy and index == 0:
                pen = QPen(token_color("success"), 2.0)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                pen.setDashPattern([3.0, 5.0])
                pen.setDashOffset(-now / 45.0)
                painter.setPen(pen)
                painter.drawPath(path)
            for (start,) in self._pulses:
                progress = min(1.0, (now - start) / _PULSE_MS)
                point = path.pointAtPercent(progress)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(token_color("success", int(255 * (1 - progress * 0.5))))
                painter.drawEllipse(point, 4.0, 4.0)
                painter.setBrush(Qt.BrushStyle.NoBrush)


# ---- constellation ----

class ConstellationMap(_Animated):
    """This computer at the centre, paired computers on rings around it.

    The inner ring is the local network and the outer one Tailscale: where a
    connected computer's address is, or how one that is away was paired.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostMap")
        self.setMinimumSize(420, 340)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._host = ""
        self._state = "off"
        self._computers: List[dict] = []
        self._tailnet = False
        #: Device id -> node centre, from the last paint (for tests and pulses).
        self.positions: Dict[str, QPointF] = {}

    def sizeHint(self) -> QSize:
        return QSize(640, 440)

    @property
    def computers(self) -> List[dict]:
        return list(self._computers)

    def set_scene(self, host: str, state: str, computers: Sequence[dict], tailnet: bool) -> None:
        """``state`` is the sharing state (off, starting, on, error)."""
        self._host = host
        self._state = state
        # By name, so a computer keeps its place as others come and go.
        self._computers = sorted(computers, key=lambda c: (c["name"].lower(), c["id"]))
        self._tailnet = bool(tailnet) or any(c["ring"] == "tailscale" for c in computers)
        if state != "on":
            self._pulses.clear()
        connected = [c["name"] for c in self._computers if c["state"] != "offline"]
        self.setAccessibleDescription(
            f"{len(self._computers)} paired, {len(connected)} connected"
            + (": " + ", ".join(connected) if connected else "")
        )
        self._sync()

    def pulse(self, device_id: str = "") -> None:
        """A transcription went back to ``device_id``: a pulse runs out to it."""
        if self.isVisible() and self._state == "on":
            self._pulses.append((self._clock.elapsed(), device_id))
            self._sync()

    def _moving(self) -> bool:
        return bool(self._pulses) or (
            self._state == "on" and any(c["state"] == "busy" for c in self._computers))

    # ---- geometry ----

    def _radii(self) -> Tuple[QPointF, float, float, float]:
        """The centre, the inner ring's share of the outer, and the outer's half-axes.

        The rings are ellipses in a map wider than it is tall, so the
        computers spread into the room there is beside this one.
        """
        center = QPointF(self.width() / 2.0, self.height() / 2.0 + 4.0)
        tall = max(96.0, self.height() / 2.0 - 46.0)
        wide = max(96.0, min(self.width() / 2.0 - 176.0, tall * 1.7))
        return center, (0.56 if self._tailnet else 0.78), wide, tall

    @staticmethod
    def _angles(count: int, start: float) -> List[float]:
        """Evenly spaced degrees clockwise from 3 o'clock, clear of the ring's label on top."""
        if not count:
            return []
        step = 360.0 / count
        for shift in (0.0, 28.0, -28.0, 14.0, -14.0):
            angles = [(start + shift + index * step) % 360.0 for index in range(count)]
            if all(abs(angle - 270.0) >= 26.0 for angle in angles):
                return angles
        return angles

    def _layout_nodes(self) -> List[Tuple[dict, QPointF, float]]:
        center, inner, wide, tall = self._radii()
        placed = []
        rings = (("lan", inner, 165.0), ("tailscale", 1.0, 318.0))
        for ring, share, start in rings:
            members = [c for c in self._computers if c["ring"] == ring]
            for computer, angle in zip(members, self._angles(len(members), start)):
                point = QPointF(center.x() + wide * share * cos(radians(angle)),
                                center.y() + tall * share * sin(radians(angle)))
                placed.append((computer, point, angle))
        self.positions = {computer["id"]: point for computer, point, _angle in placed}
        return placed

    # ---- painting ----

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(token_color("border-subtle"), 1.0))
        painter.setBrush(token_color("surface-sunken"))
        painter.drawRoundedRect(frame, corner(16), corner(16))
        painter.setClipRect(frame.adjusted(2, 2, -2, -2))

        now = self._clock.elapsed()
        center, inner_share, wide, tall = self._radii()
        inner = tall * inner_share
        on = self._state == "on"
        small = _scaled_font(self, 0.9)
        caps = _scaled_font(self, 0.8, bold=True)
        caps.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 1.2)
        bold = _scaled_font(self, 1.0, bold=True)

        # Rings, each named on top.
        rings = [(inner_share, "YOUR NETWORK")]
        if self._tailnet:
            rings.append((1.0, "TAILSCALE"))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        caps_metrics = QFontMetricsF(caps)
        for share, label in rings:
            painter.setPen(QPen(token_color("border-strong" if on else "border"), 1.0))
            painter.drawEllipse(center, wide * share, tall * share)
            width = caps_metrics.horizontalAdvance(label) + 18
            tag = QRectF(center.x() - width / 2, center.y() - tall * share - 9, width, 18)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("surface-sunken"))
            painter.drawRect(tag)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setFont(caps)
            painter.setPen(token_color("text-muted"))
            painter.drawText(tag, Qt.AlignmentFlag.AlignCenter, label)

        placed = self._layout_nodes()
        host_radius = 31.0
        node_radius = 19.0

        # Links, and what is moving along them.
        for computer, point, _angle in placed:
            state = computer["state"] if on else "offline"
            dx, dy = point.x() - center.x(), point.y() - center.y()
            length = max(1.0, (dx * dx + dy * dy) ** 0.5)
            ux, uy = dx / length, dy / length
            start = QPointF(point.x() - ux * (node_radius + 3), point.y() - uy * (node_radius + 3))
            end = QPointF(center.x() + ux * (host_radius + 5), center.y() + uy * (host_radius + 5))
            if state == "busy":
                pen = QPen(token_color("accent-cyan", 210), 1.6)
            elif state == "connected":
                pen = QPen(token_color("success", 150), 1.2)
            else:
                pen = QPen(token_color("text-faint"), 1.0)
                pen.setDashPattern([3.0, 5.0])
            painter.setPen(pen)
            painter.drawLine(start, end)
            painter.setPen(Qt.PenStyle.NoPen)
            if state == "busy":
                for index in range(3):
                    phase = ((now / 1400.0) + index / 3.0) % 1.0
                    painter.setBrush(token_color("accent-cyan", int(255 * sin(phase * pi))))
                    painter.drawEllipse(QPointF(start.x() + (end.x() - start.x()) * phase,
                                                start.y() + (end.y() - start.y()) * phase), 3.2, 3.2)
            for began, device_id in self._pulses:
                if device_id != computer["id"]:
                    continue
                progress = min(1.0, (now - began) / _PULSE_MS)
                painter.setBrush(token_color("success", int(255 * (1 - progress * 0.4))))
                painter.drawEllipse(QPointF(end.x() + (start.x() - end.x()) * progress,
                                            end.y() + (start.y() - end.y()) * progress), 4.0, 4.0)

        # This computer.
        tone = {"on": "success", "error": "warning", "starting": "accent"}.get(self._state, "text-muted")
        painter.setPen(Qt.PenStyle.NoPen)
        if on:
            painter.setBrush(token_color("success", 26))
            painter.drawEllipse(center, host_radius + 12, host_radius + 12)
        for began, device_id in self._pulses:
            if device_id in self.positions:
                continue
            # Nobody on the map to send it to: a ring out from this computer.
            progress = min(1.0, (now - began) / _PULSE_MS)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color("success", int(220 * (1 - progress))), 2.0))
            painter.drawEllipse(center, host_radius + 18 * progress, host_radius + 18 * progress)
            painter.setPen(Qt.PenStyle.NoPen)
        painter.setPen(QPen(token_color(tone), 1.6))
        painter.setBrush(token_color(tone, 46) if self._state != "off" else token_color("surface-hover"))
        painter.drawEllipse(center, host_radius, host_radius)
        busy = on and any(c["state"] == "busy" for c in self._computers)
        paint_server(painter, center, 1.0, token_color("accent-cyan" if busy else tone))
        painter.setFont(bold)
        painter.setPen(token_color("text-heading"))
        bold_metrics = QFontMetricsF(bold)
        span = wide * inner_share
        host = _elided(bold_metrics, self._host or "This computer", max(60.0, span * 1.5))
        painter.drawText(QRectF(center.x() - span, center.y() + host_radius + 6, span * 2, 20),
                         Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, host)

        # Paired computers, each with a card saying who and what.
        small_metrics = QFontMetricsF(small)
        for computer, point, angle in placed:
            state = computer["state"] if on else "offline"
            paint_computer(painter, point, node_radius, state)
            name = computer["name"]
            line = computer["line"]
            limit = 176.0
            width = min(limit, max(bold_metrics.horizontalAdvance(name),
                                   small_metrics.horizontalAdvance(line))) + 22
            height = bold_metrics.height() + small_metrics.height() + 14
            side = cos(radians(angle))
            if side >= 0.34:
                card = QRectF(point.x() + node_radius + 9, point.y() - height / 2, width, height)
                align = Qt.AlignmentFlag.AlignLeft
            elif side <= -0.34:
                card = QRectF(point.x() - node_radius - 9 - width, point.y() - height / 2, width, height)
                align = Qt.AlignmentFlag.AlignRight
            elif sin(radians(angle)) > 0:
                card = QRectF(point.x() - width / 2, point.y() + node_radius + 8, width, height)
                align = Qt.AlignmentFlag.AlignHCenter
            else:
                card = QRectF(point.x() - width / 2, point.y() - node_radius - 8 - height, width, height)
                align = Qt.AlignmentFlag.AlignHCenter
            # Kept inside the map.
            card.moveLeft(min(max(card.left(), 8.0), self.width() - 8.0 - card.width()))
            card.moveTop(min(max(card.top(), 8.0), self.height() - 8.0 - card.height()))
            painter.setPen(QPen(token_color("accent-cyan", 150) if state == "busy"
                                else token_color("border"), 1.0))
            painter.setBrush(token_color("surface", 238))
            painter.drawRoundedRect(card, corner(9), corner(9))
            inside = card.adjusted(11, 6, -11, -6)
            painter.setFont(bold)
            painter.setPen(token_color("text-heading" if state != "offline" else "text-secondary"))
            painter.drawText(inside, align | Qt.AlignmentFlag.AlignTop,
                             _elided(bold_metrics, name, inside.width()))
            painter.setFont(small)
            painter.setPen(_state_color(state) if state == "busy" else token_color("text-secondary"))
            painter.drawText(inside, align | Qt.AlignmentFlag.AlignBottom,
                             _elided(small_metrics, line, inside.width()))

        if not placed:
            painter.setFont(small)
            painter.setPen(token_color("text-muted"))
            painter.drawText(QRectF(0, center.y() + inner + 14, self.width(), 22),
                             Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                             "No computers are paired yet.")

        # What the moving dots mean.
        painter.setFont(small)
        y = self.height() - 22.0
        x = self.width() - 16.0
        for tone_name, label in (("success", "text back"), ("accent-cyan", "audio in")):
            width = small_metrics.horizontalAdvance(label)
            x -= width
            painter.setPen(token_color("text-muted"))
            painter.drawText(QRectF(x, y - 9, width + 2, 18),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
            x -= 12
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color(tone_name))
            painter.drawEllipse(QPointF(x + 3, y), 3.2, 3.2)
            x -= 14
