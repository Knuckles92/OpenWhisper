"""View → Host Mode: what someone running OpenWhisper only as a host needs to see.

A host serves its engine to paired computers (services/remote_asr), so the
recording tabs are no use to it. This page shows instead whether sharing is
on and where computers reach it, the engine it serves, who is connected and
what they asked for, pairing, and whether agents on this computer can
search what it keeps over MCP. It reads ``RemoteEngineService`` and hears
its events the way Settings → Remote engine does: they arrive on server
threads and are re-posted to the UI thread, then coalesced, so a live
preview's stream of requests redraws the page once per burst.

What it counts (transcriptions, audio, speed, and each computer's share) is
today's, read from the saved host stats (services/storage/host_stats), so
restarting the app doesn't start the numbers over. Who is connected and the
Recent activity list are the running host's own and do start over.

The page has three looks over the same sections, picked at its top or under
View → Host View: a signal flow (paired computers, this computer's engine,
what went back), a bento deck of tiles, and a constellation map. Each is an
arrangement: the sections are built once and placed by ``_arrange``, so a
section reads and behaves the same in every look. In a window too narrow for
the look picked they stack in one column instead; how wide a look has to be
is asked of its own layout (``_sync_mode``), since that follows the font and
what the page shows. The column bends to the page in turn: a row of it that
the page is too narrow for puts its items under each other (``_fit_width``),
down to the narrowest tile a compositor hands out. What only one look paints
is in ui_qt/widgets/host_views.py.

Motion answers real events only: the beacon's waves run while a paired
computer's audio is being decoded, it ripples once when a transcription
comes back, and a new line in Recent activity glows as it arrives.
"""
from __future__ import annotations

import itertools
import logging
import threading
import time
from datetime import date, datetime
from math import pi, sin
from typing import Callable, Dict, List, Optional

from PyQt6.QtCore import (
    QElapsedTimer,
    QEvent,
    QObject,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QPainter, QPen
from PyQt6.QtWidgets import (
    QWIDGETSIZE_MAX,
    QApplication,
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from services.remote_asr import protocol, tailscale
from services.remote_asr.activity import MAX_EVENTS, empty_snapshot
from services.settings import SettingsKey, settings_manager
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.buttons import Button, PrimaryButton, literal_ampersands
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.engine_field import EngineStatus, StatusDot
from ui_qt.widgets.host_views import (
    DEFAULT_HOST_VIEW,
    HOST_VIEWS,
    Cell,
    ComputerNode,
    ConstellationMap,
    DecodeMeter,
    FlowStage,
    MiniBars,
    Sparkline,
    corner,
    view_name,
)
from ui_qt.widgets.no_wheel import NoWheelComboBox
from ui_qt.widgets.remote_link import RemoteLinkGlyph
from ui_qt.widgets.segmented_bar import SegmentedBar
from ui_qt.widgets.stats_charts import ShareBar
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

#: Settings destinations the page links to (ui_qt/dialogs/settings_destinations.py).
REMOTE_ENGINE_DESTINATION = "remote_engine"
HOST_MODE_DESTINATION = "host_mode"
MODELS_DESTINATION = "voice_model"
MCP_DESTINATION = "mcp"
#: The link to where paired computers are managed, said in full.
MANAGE_LINK = "Manage sharing and paired computers in Settings"

#: Lines kept in Recent activity.
ACTIVITY_ROWS = 12
#: The stat tiles sit four across from this page width, else two; fewer in
#: text too large for that many.
FOUR_STATS_WIDTH = 700
#: What a page too narrow for the look picked is arranged as. Not a look anyone picks.
STACKED = "stacked"
#: Text keeps this much of a row it shares in the single column, or the row's
#: items go under each other: narrower, it wraps to a word a line or is all ellipsis.
READABLE = 200
#: The same for the sharing banner, whose title is set half again as large.
READABLE_TITLE = 280
#: Recent activity lines shown per arrangement; the wide looks fit a window.
_ACTIVITY_SHOWN = {STACKED: ACTIVITY_ROWS, "flow": 5, "deck": 6, "map": 5}
#: Paired computers the signal flow lists before it counts the rest.
MAX_NODES = 6
#: Transcriptions the speed line is drawn through.
SPEED_POINTS = 24
#: Relative times ("connected 12 min") are redrawn this often while shown.
CLOCK_INTERVAL_MS = 30_000
#: Events that arrive together (a live preview's windows) redraw once.
COALESCE_MS = 40
#: The MCP server has no events; its status is read this often while shown.
MCP_POLL_MS = 1000


def default_mcp_server():
    """The app's MCP server (services/agent_mcp), or None in a build without it."""
    try:
        from services.agent_mcp.runtime import runtime
    except ImportError:
        return None
    return runtime


# ---- wording ----

def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _span(seconds: float) -> str:
    """``42 s``, ``12 min``, ``1 h 5 min``: how long, for people."""
    seconds = max(0.0, float(seconds or 0.0))
    if seconds < 60:
        return f"{seconds:.0f} s" if seconds >= 10 else f"{seconds:.1f} s"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _quick(seconds: float) -> str:
    """``410 ms`` below a second, else as ``_span``: how long a decode took."""
    seconds = max(0.0, float(seconds or 0.0))
    return f"{seconds * 1000:.0f} ms" if seconds < 1 else _span(seconds)


def _ago(at: float, now: float) -> str:
    if not at:
        return ""
    delta = max(0.0, now - at)
    if delta < 45:
        return "just now"
    if delta < 3600:
        return f"{max(1, round(delta / 60))} min ago"
    if delta < 86400:
        return f"{round(delta / 3600)} h ago"
    return datetime.fromtimestamp(at).strftime("%b %d").replace(" 0", " ")


def _clock(at: float) -> str:
    """``9:41 AM`` for a time today."""
    return datetime.fromtimestamp(at).strftime("%I:%M %p").lstrip("0")


def _iso_ago(iso: str, now: float) -> str:
    try:
        return _ago(datetime.fromisoformat(iso).timestamp(), now)
    except (TypeError, ValueError):
        return ""


def _paired_on(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%b %d, %Y").replace(" 0", " ")
    except (TypeError, ValueError):
        return ""


def _device_label(device: str) -> str:
    device = str(device or "")
    return device.upper() if device.lower() in ("cuda", "cpu") else device


def _speed(audio_s: float, host_s: float) -> str:
    """How many seconds of audio each second of decoding covered: ``38×``."""
    if host_s <= 0 or audio_s <= 0:
        return "—"
    ratio = audio_s / host_s
    return f"{ratio:.0f}×" if ratio >= 10 else f"{ratio:.1f}×"


def event_text(event: dict) -> str:
    """One Recent activity line."""
    name = event.get("name") or "A paired computer"
    kind = event.get("kind")
    if kind == "transcribed":
        return (f"{name} · {_span(event.get('audio_s', 0))} of audio, "
                f"back in {_quick(event.get('host_s', 0))}")
    if kind == "failed":
        reason = event.get("reason") or "unknown error"
        return f"{name} · couldn't transcribe: {reason}"
    if kind == "connected":
        return f"{name} connected"
    if kind == "disconnected":
        return f"{name} disconnected"
    if kind == "paired":
        return f"Paired {name}" + (" over Tailscale" if event.get("via") == "tailscale" else "")
    if kind == "switched":
        return f"{name} switched the engine to {event.get('label') or 'another model'}"
    return name


#: Recent activity dot colour per event kind.
_EVENT_TONES = {
    "transcribed": "success",
    "failed": "danger",
    "connected": "accent",
    "disconnected": "text-muted",
    "paired": "purple",
    "switched": "warning",
}


def group_clients(clients: List[dict]) -> List[dict]:
    """One entry per paired computer; a meeting and dictation each connect."""
    grouped: Dict[str, dict] = {}
    for client in clients:
        key = str(client.get("device_id") or client.get("name") or "")
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = {
                "device_id": key,
                "name": str(client.get("name") or "A paired computer"),
                "address": str(client.get("address") or ""),
                "busy": bool(client.get("busy")),
                "since": float(client.get("since") or 0.0),
                "connections": 1,
            }
            continue
        entry["busy"] = entry["busy"] or bool(client.get("busy"))
        since = float(client.get("since") or 0.0)
        if since and (not entry["since"] or since < entry["since"]):
            entry["since"] = since
        entry["connections"] += 1
    return sorted(grouped.values(), key=lambda entry: entry["name"].lower())


def _clear_layout(layout) -> None:
    """Empty ``layout``, hiding each widget at once (deletion comes later)."""
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()


# ---- pieces ----

class HostBeacon(QWidget):
    """This computer as a small server, lit when it shares.

    ``set_state`` takes off / starting / on / error. While ``set_busy`` is
    on (a paired computer's audio is being decoded) waves run out from it;
    ``ripple()`` sends one ring out when a transcription finishes.
    """

    SIZE = 60
    _WAVE_PERIOD_MS = 1300
    _RIPPLE_MS = 900
    _LIGHT_MS = 520

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostBeacon")
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._state = "off"
        self._busy = False
        self._busy_since = 0
        self._ripples: List[int] = []
        self._lit_at: Optional[int] = None
        self._clock = QElapsedTimer()
        self._clock.start()
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    @property
    def state(self) -> str:
        return self._state

    @property
    def busy(self) -> bool:
        return self._busy

    def set_state(self, state: str) -> None:
        if state == "on" and self._state != "on" and self.isVisible():
            # Sharing just came on here: the light comes on with a ring.
            self._lit_at = self._clock.elapsed()
        if state != "on":
            self._lit_at = None
            self._ripples.clear()
            self._busy = False
        self._state = state
        self._sync()

    def set_busy(self, busy: bool) -> None:
        busy = bool(busy) and self._state == "on"
        if busy and not self._busy:
            self._busy_since = self._clock.elapsed()
        self._busy = busy
        self._sync()

    def ripple(self) -> None:
        if self._state == "on" and self.isVisible():
            self._ripples.append(self._clock.elapsed())
            self._sync()

    def _animating(self) -> bool:
        return self._busy or bool(self._ripples) or self._lit_at is not None

    def _sync(self) -> None:
        if self._animating() and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _tick(self) -> None:
        now = self._clock.elapsed()
        self._ripples = [start for start in self._ripples if now - start < self._RIPPLE_MS]
        if self._lit_at is not None and now - self._lit_at >= self._LIGHT_MS:
            self._lit_at = None
        self._sync()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._timer.stop()

    def _light_color(self) -> QColor:
        if self._state == "on":
            return token_color("accent-cyan" if self._busy else "success")
        if self._state == "error":
            return token_color("warning")
        if self._state == "starting":
            return token_color("accent")
        return token_color("text-muted")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        now = self._clock.elapsed()
        center = QPointF(self.width() / 2, self.height() / 2)
        on = self._state == "on"

        # A soft halo behind a sharing host.
        if on:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("success", 34))
            painter.drawEllipse(center, 27, 27)

        for start in self._ripples:
            progress = min(1.0, (now - start) / self._RIPPLE_MS)
            pen = QPen(token_color("success", int(210 * (1 - progress))), 2.0)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            radius = 18 + 12 * (1 - (1 - progress) ** 2)
            painter.drawEllipse(center, radius, radius)

        if self._busy:
            # Waves out to the right while audio is being decoded.
            elapsed = now - self._busy_since
            for index in range(3):
                phase = ((elapsed / self._WAVE_PERIOD_MS) + index / 3) % 1.0
                radius = 10 + 18 * phase
                pen = QPen(token_color("accent-cyan", int(230 * sin(phase * pi))), 1.8)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                rect = QRectF(center.x() - radius, center.y() - radius, 2 * radius, 2 * radius)
                painter.drawArc(rect, int(-38 * 16), int(76 * 16))
                painter.drawArc(rect, int(142 * 16), int(76 * 16))

        # The server: two rack units.
        body = token_color("surface-hover")
        stroke = token_color("text-secondary" if not on else "text-soft")
        pen = QPen(stroke, 1.6)
        painter.setPen(pen)
        painter.setBrush(body)
        top = QRectF(center.x() - 13, center.y() - 12, 26, 10.5)
        bottom = QRectF(center.x() - 13, center.y() + 1.5, 26, 10.5)
        painter.drawRoundedRect(top, 3, 3)
        painter.drawRoundedRect(bottom, 3, 3)
        slot = QPen(token_color("text-muted"), 1.4)
        slot.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(slot)
        for rect in (top, bottom):
            y = rect.center().y()
            painter.drawLine(QPointF(rect.left() + 5, y), QPointF(rect.left() + 12, y))

        # The status light on each unit; the top one carries the state.
        painter.setPen(Qt.PenStyle.NoPen)
        light = self._light_color()
        top_light = QPointF(top.right() - 5.5, top.center().y())
        if self._lit_at is not None:
            progress = min(1.0, (now - self._lit_at) / self._LIGHT_MS)
            painter.setPen(QPen(token_color("success", int(220 * (1 - progress))), 1.4))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(top_light, 2 + 6 * progress, 2 + 6 * progress)
            painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(light)
        painter.drawEllipse(top_light, 2.2, 2.2)
        painter.setBrush(token_color("success", 150) if on else token_color("text-faint"))
        painter.drawEllipse(QPointF(bottom.right() - 5.5, bottom.center().y()), 2.0, 2.0)


class _StatTile(Cell):
    """A number with what it counts, and a line under it."""

    def __init__(self, caption: str, tone: str, parent=None):
        super().__init__(parent)
        self.setObjectName("hostStat")
        # The words in a column; a chart, in the roomy looks, beside them.
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(14, 12, 14, 12)
        self._row.setSpacing(14)
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self._row.addLayout(layout, 1)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(7)
        dot = QLabel()
        dot.setObjectName("hostStatDot")
        dot.setProperty("tone", tone)
        dot.setFixedSize(8, 8)
        self.caption = QLabel(caption)
        self.caption.setObjectName("hostStatCaption")
        head.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.caption, 1)
        layout.addLayout(head)
        self.value = QLabel("—")
        self.value.setObjectName("hostStatValue")
        layout.addWidget(self.value)
        self.detail = ElidingLabel("")
        self.detail.setObjectName("hostStatDetail")
        layout.addWidget(self.detail)
        #: A line for what is happening now, shown in the roomy looks only.
        self.note = ElidingLabel("")
        self.note.setObjectName("hostStatNote")
        self.note.hide()
        layout.addWidget(self.note)
        layout.addStretch(1)
        self.chart: Optional[QWidget] = None
        self._roomy = False
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set(self, value: str, detail: str = "") -> None:
        self.value.setText(value)
        self.detail.setText(detail)

    def set_chart(self, chart: QWidget) -> None:
        self.chart = chart
        chart.setMinimumWidth(70)
        chart.setMaximumWidth(200)
        chart.setVisible(self._roomy)
        self._row.addWidget(chart, 1, Qt.AlignmentFlag.AlignBottom)

    def set_note(self, text: str) -> None:
        self.note.setText(text)
        self.note.setVisible(self._roomy and bool(text))

    def set_roomy(self, roomy: bool) -> None:
        """A tall tile with a larger number, its chart and its note; else the short one."""
        self._roomy = roomy
        if bool(self.value.property("roomy")) != roomy:
            set_style_property(self.value, "roomy", roomy)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding if roomy else QSizePolicy.Policy.Fixed,
        )
        if self.chart is not None:
            self.chart.setVisible(roomy)
        self.note.setVisible(roomy and bool(self.note.text()))


class _Card(Cell):
    """A titled section of the page."""

    def __init__(self, title: str, object_name: str, parent=None):
        super().__init__(parent)
        self.setObjectName("hostCard")
        self.setAccessibleName(title)
        self.setProperty("section", object_name)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(10)
        #: The title row; a look that names the section itself hides it.
        self.head_row = QWidget()
        self.head_row.setObjectName("hostPlain")
        head = QHBoxLayout(self.head_row)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.title = QLabel(title)
        self.title.setObjectName("hostCardTitle")
        head.addWidget(self.title)
        self.badge = QLabel("")
        self.badge.setObjectName("hostCardBadge")
        self.badge.hide()
        head.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        head.addStretch(1)
        self.head = head
        layout.addWidget(self.head_row)
        self.body = layout

    def settle(self) -> None:
        """Once filled: what room a look adds goes under the content, not between it."""
        self.body.addStretch(1)

    def set_badge(self, text: str) -> None:
        self.badge.setText(text)
        self.badge.setVisible(bool(text))


def _edges(frame: QWidget) -> int:
    """What a frame keeps of its width from its items: its border and its layout's margins."""
    border, margins = frame.contentsMargins(), frame.layout().contentsMargins()
    return border.left() + border.right() + margins.left() + margins.right()


class _Row(QBoxLayout):
    """Items side by side where there is room for that, else one under another.

    Which of the two is the page's to say (``HostDashboard._fit_width``): it
    knows the room a row will have before the row is given it. ``needed`` is
    what side by side takes, whichever way the items lie now. The item that
    takes the row's spare room is its text, counted at ``text`` at least.
    """

    def __init__(self, gap: int, parent: Optional[QWidget] = None, *,
                 stacked_gap: Optional[int] = None,
                 stacked: QBoxLayout.Direction = QBoxLayout.Direction.TopToBottom,
                 text: int = READABLE):
        super().__init__(QBoxLayout.Direction.LeftToRight, parent)
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(gap)
        self._gap = gap
        self._stacked_gap = gap if stacked_gap is None else stacked_gap
        self._stacked = stacked
        self._text = text

    @property
    def across(self) -> bool:
        return self.direction() == QBoxLayout.Direction.LeftToRight

    @property
    def spacing_across(self) -> int:
        """The room between two items side by side."""
        return self._gap

    def needed(self) -> int:
        """The width the items need side by side, in the frame the row lays out."""
        # A layout inside the row answers for its items as they were until
        # the row is activated.
        self.activate()
        frame, margins = self.parent(), self.contentsMargins()
        edges = (_edges(frame) if isinstance(frame, QWidget)
                 else margins.left() + margins.right())
        widths = []
        for index in range(self.count()):
            item = self.itemAt(index)
            if not item.isEmpty():
                width = item.minimumSize().width()
                widths.append(max(width, self._text) if self.stretch(index) else width)
        return edges + sum(widths) + self._gap * max(0, len(widths) - 1)

    def set_across(self, across: bool) -> None:
        if across == self.across:
            return
        self.setDirection(QBoxLayout.Direction.LeftToRight if across else self._stacked)
        self.setSpacing(self._gap if across else self._stacked_gap)


def _link(text: str, object_name: str) -> QPushButton:
    button = QPushButton(literal_ampersands(text))
    button.setObjectName(object_name)
    button.setProperty("hostLink", True)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFlat(True)
    return button


def _muted(text: str = "", object_name: str = "hostMuted") -> WrappedLabel:
    label = WrappedLabel(text)
    label.setObjectName(object_name)
    return label


class _ClientRow(QFrame):
    """One connected computer: its link, name, and what it asked for."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostClientRow")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(12)
        self.glyph = RemoteLinkGlyph(mirrored=True)
        self.glyph.setToolTip("This computer on the left, the paired computer on the right")
        layout.addWidget(self.glyph, 0, Qt.AlignmentFlag.AlignVCenter)
        # What it is doing beside its name, or as a line of its own under
        # what it asked for in a row too narrow for both.
        body = self._body = _Row(12, stacked_gap=1)
        layout.addLayout(body, 1)
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(1)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self.name = ElidingLabel("")
        self.name.setObjectName("hostClientName")
        # In a narrow row the name keeps room for most of itself, and the
        # address is what gives way.
        self.name.MINIMUM_WIDTH = 104
        self.address = ElidingLabel("")
        self.address.setObjectName("hostClientAddress")
        self.address.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.name)
        top.addWidget(self.address, 1)
        text.addLayout(top)
        self.stats = ElidingLabel("")
        self.stats.setObjectName("hostClientStats")
        text.addWidget(self.stats)
        body.addLayout(text, 1)
        self.state = QLabel("")
        self.state.setObjectName("hostClientState")
        body.addWidget(self.state, 0, Qt.AlignmentFlag.AlignVCenter)

    def needed(self) -> int:
        """The width the row needs with what the computer is doing beside its name."""
        return (_edges(self) + self.glyph.width() + self.layout().spacing()
                + self._body.needed())

    def set_state_beside(self, beside: bool) -> None:
        self._body.set_across(beside)

    def show_client(self, client: dict, day, replies: int, now: float) -> None:
        """``day`` is its ``ComputerDay`` (None: nothing today). ``replies`` is
        the running host's count for it, which the glyph pulses on."""
        self.name.setText(client["name"])
        self.address.setText(client["address"])
        self.glyph.set_link("connected", busy=client["busy"], replies=replies)
        parts = []
        if day is not None and day.transcriptions:
            parts.append(_count(day.transcriptions, "transcription", "transcriptions"))
            parts.append(f"{_span(day.audio_seconds)} of audio")
            last = _ago(day.last_at, now)
            if last:
                parts.append(f"last {last}")
        else:
            parts.append("Nothing transcribed today")
        if client["connections"] > 1:
            parts.append(f"{client['connections']} connections")
        self.stats.setText(" · ".join(parts))
        if client["busy"]:
            self.state.setText("Transcribing…")
        else:
            since = client["since"]
            if since and now - since >= 60:
                self.state.setText(f"connected for {_span(now - since)}")
            else:
                self.state.setText("just connected" if since else "connected")
        if self.state.property("busy") != client["busy"]:
            set_style_property(self.state, "busy", client["busy"])


class _EventRow(QFrame):
    """One Recent activity line; a new one glows as it arrives."""

    def __init__(self, event: dict, fresh: bool, parent=None):
        super().__init__(parent)
        self.setObjectName("hostEventRow")
        self.serial = int(event.get("serial") or 0)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 5, 8, 5)
        layout.setSpacing(10)
        when = QLabel(_clock(float(event.get("at") or time.time())))
        when.setObjectName("hostEventTime")
        when.setMinimumWidth(62)
        layout.addWidget(when, 0, Qt.AlignmentFlag.AlignTop)
        dot = QLabel()
        dot.setObjectName("hostStatDot")
        dot.setProperty("tone", _EVENT_TONES.get(event.get("kind"), "text-muted"))
        dot.setFixedSize(8, 8)
        layout.addWidget(dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.text = WrappedLabel(event_text(event))
        self.text.setObjectName("hostEventText")
        layout.addWidget(self.text, 1)
        self._glow = 0.0
        self._animation = None
        if fresh:
            animation = QVariantAnimation(self)
            animation.setStartValue(1.0)
            animation.setEndValue(0.0)
            animation.setDuration(1600)
            animation.valueChanged.connect(self._set_glow)
            self._animation = animation
            self._glow = 1.0
            animation.start()

    def _set_glow(self, value) -> None:
        self._glow = float(value)
        self.update()

    def paintEvent(self, event):
        if self._glow > 0:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(token_color("accent", int(46 * self._glow)))
            painter.drawRoundedRect(QRectF(self.rect()), corner(8), corner(8))
        super().paintEvent(event)


# ---- the page ----

class _PageRelay(QObject):
    """Brings service events and model lists to the Qt thread for whichever pages exist then.

    It lives for the session, so a server thread or a model listing never
    holds or emits on a page. Holding one let the thread drop the last
    reference and delete the widget off the Qt thread, and emitting on one
    raced the window closing; both crashed the process. Qt drops a deleted
    page's connection.
    """

    service_event = pyqtSignal(int, str)
    models_loaded = pyqtSignal(int, object)
    host_day_loaded = pyqtSignal(int, object)
    host_stats_loaded = pyqtSignal(int, object)
    host_stats_recorded = pyqtSignal()
    storage_loaded = pyqtSignal(int, object)


_relay: Optional[_PageRelay] = None
#: Page and listing tokens, unique across pages because they share the relay.
_tokens = itertools.count(1)


def _page_relay() -> _PageRelay:
    global _relay
    if _relay is None:
        _relay = _PageRelay()
        try:
            from services.storage import host_stats

            host_stats.add_listener(_relay.host_stats_recorded.emit)
        except Exception:
            logger.debug("Could not attach host stats listener to HostDashboard relay", exc_info=True)
    return _relay


class HostDashboard(QWidget):
    """The main window's page in Host Mode."""

    #: Serve another of this computer's ready models: (family, model).
    model_requested = pyqtSignal(str, str)
    #: Open Settings on a destination key.
    settings_requested = pyqtSignal(str)
    #: Open the full Stats window on the Hosting tab.
    stats_requested = pyqtSignal()
    #: A look was picked here (``choose_view``): its key from ``HOST_VIEWS``.
    view_changed = pyqtSignal(str)

    _STYLE = """
        QScrollArea#hostScroll, QWidget#hostContent {
            background-color: @bg;
            border: none;
        }
        QWidget#hostPlain, QWidget#hostCanvas, QWidget#hostViewBar {
            background: transparent;
        }
        QFrame#hostHero {
            background-color: @surface;
            border: 1px solid @border;
            border-radius: 16px;
        }
        QFrame#hostHero[state="on"] {
            background-color: rgba(@success-rgb, 0.08);
            border: 1px solid rgba(@success-rgb, 0.40);
        }
        QFrame#hostHero[state="error"] {
            background-color: @warning-tint;
            border: 1px solid @warning-tint-border;
        }
        QLabel#hostHeroTitle {
            color: @text-heading;
            font-size: 20px;
            font-weight: 700;
            background: transparent;
        }
        QLabel#hostHeroDetail {
            color: @text-body;
            font-size: 13px;
            background: transparent;
        }
        QLabel#hostHeroIdentity {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QFrame#hostStat {
            background-color: @surface;
            border: 1px solid @border;
            border-radius: 12px;
        }
        QFrame#hostHistoryStrip {
            background-color: @surface;
            border: 1px solid @border;
            border-radius: 12px;
        }
        QLabel#hostHistoryText {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostStatCaption {
            color: @text-secondary;
            font-size: 12px;
            font-weight: 600;
            background: transparent;
        }
        QLabel#hostStatValue {
            color: @text-heading;
            font-size: 24px;
            font-weight: 700;
            background: transparent;
        }
        QLabel#hostStatDetail {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostStatValue[roomy="true"] { font-size: 32px; }
        QLabel#hostStatNote {
            color: @accent-cyan;
            background-color: rgba(@accent-cyan-rgb, 0.12);
            border: 1px solid rgba(@accent-cyan-rgb, 0.45);
            border-radius: 8px;
            padding: 5px 10px;
            font-size: 12px;
            font-weight: 600;
        }
        QLabel#hostViewCaption {
            color: @text-muted;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostColumnCaption {
            color: @text-secondary;
            font-size: 12px;
            font-weight: 700;
            background: transparent;
        }
        QFrame#hostNode {
            background-color: @surface;
            border: 1px solid @border;
            border-radius: 12px;
        }
        QFrame#hostNode[state="busy"] {
            border: 1px solid @accent-cyan;
        }
        QFrame#hostNode[state="offline"] {
            background-color: transparent;
            border: 1px dashed @border-strong;
        }
        QLabel#hostNodeName {
            color: @text-heading;
            font-size: 14px;
            font-weight: 600;
            background: transparent;
        }
        QLabel#hostNodeName[state="offline"] { color: @text-secondary; }
        QLabel#hostNodeLine, QLabel#hostNodeDetail {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostNodeLine[state="busy"] {
            color: @accent-cyan;
            font-weight: 600;
        }
        QLabel#hostNodeDetail { color: @text-muted; }
        QLabel#hostStatDot { border-radius: 4px; background-color: @text-muted; }
        QLabel#hostStatDot[tone="success"] { background-color: @success; }
        QLabel#hostStatDot[tone="accent"] { background-color: @accent; }
        QLabel#hostStatDot[tone="accent-cyan"] { background-color: @accent-cyan; }
        QLabel#hostStatDot[tone="purple"] { background-color: @purple; }
        QLabel#hostStatDot[tone="warning"] { background-color: @warning; }
        QLabel#hostStatDot[tone="danger"] { background-color: @danger; }
        QFrame#hostCard {
            background-color: @surface;
            border: 1px solid @border;
            border-radius: 14px;
        }
        QLabel#hostCardTitle {
            color: @text-heading;
            font-size: 15px;
            font-weight: 700;
            background: transparent;
        }
        QLabel#hostCardBadge {
            color: @text-secondary;
            background-color: @surface-hover;
            border-radius: 9px;
            padding: 1px 8px;
            font-size: 12px;
            font-weight: 600;
        }
        QLabel#hostEngineName {
            color: @text-heading;
            font-size: 17px;
            font-weight: 600;
            background: transparent;
        }
        QLabel#hostMuted, QLabel#hostEventText {
            color: @text-secondary;
            font-size: 13px;
            background: transparent;
        }
        QLabel#hostEventText { color: @text-body; }
        QLabel#hostMcpStatus {
            color: @text-heading;
            font-size: 14px;
            font-weight: 600;
            background: transparent;
        }
        QLabel#hostWarning {
            color: @warning-text;
            font-size: 13px;
            background: transparent;
        }
        QLabel#hostFieldLabel {
            color: @text-secondary;
            font-size: 13px;
            font-weight: 600;
            background: transparent;
        }
        QFrame#hostClientRow, QFrame#hostDeviceRow {
            background-color: @surface-sunken;
            border: 1px solid @border-subtle;
            border-radius: 10px;
        }
        QLabel#hostClientName, QLabel#hostDeviceName {
            color: @text-heading;
            font-size: 14px;
            font-weight: 600;
            background: transparent;
        }
        QLabel#hostClientAddress, QLabel#hostClientStats, QLabel#hostDeviceDetail {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostClientState {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostClientState[busy="true"] {
            color: @accent-cyan;
            font-weight: 600;
        }
        QLabel#hostDeviceStatus {
            color: @text-secondary;
            font-size: 12px;
            background: transparent;
        }
        QLabel#hostDeviceStatus[connected="true"] {
            color: @success-text;
            font-weight: 600;
        }
        QFrame#hostEventRow { background: transparent; }
        QLabel#hostEventTime {
            color: @text-muted;
            font-size: 12px;
            background: transparent;
        }
        QFrame#hostPairingBox {
            background-color: rgba(@accent-rgb, 0.10);
            border: 1px solid @accent-tint-border;
            border-radius: 12px;
        }
        QLabel#hostPairingCode {
            color: @text-heading;
            font-size: 28px;
            font-weight: 700;
            letter-spacing: 4px;
            background: transparent;
        }
        /* The theme's plain button is the card's own colour. */
        QPushButton#hostCardButton {
            background-color: @surface-hover;
        }
        QPushButton#hostCardButton:hover {
            background-color: @surface-active;
        }
        QPushButton[hostLink="true"] {
            background: transparent;
            border: none;
            color: @accent;
            font-size: 13px;
            font-weight: 600;
            padding: 2px 0px;
            text-align: left;
        }
        QPushButton[hostLink="true"]:hover {
            color: @accent-soft;
            text-decoration: underline;
        }
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hostDashboard")
        self.setStyleSheet(self._STYLE)
        self._service = None
        relay = _page_relay()
        relay.service_event.connect(self._on_relayed_event)
        relay.models_loaded.connect(self._on_models_loaded)
        relay.host_day_loaded.connect(self._on_host_day_loaded)
        relay.host_stats_loaded.connect(self._on_host_stats_loaded)
        relay.host_stats_recorded.connect(self._on_host_stats_recorded)
        relay.storage_loaded.connect(self._on_storage_loaded)
        # The service calls this on its server threads: bound here so it
        # never holds or reaches the page.
        self._token = token = next(_tokens)
        service_event = relay.service_event
        self._listener = lambda kind: service_event.emit(token, kind)
        #: How host models are listed and sharing is switched off the UI thread
        #: (tests run it inline).
        self.run_in_background: Callable[[Callable[[], None]], None] = (
            lambda work: threading.Thread(target=work, name="host-dashboard-models",
                                          daemon=True).start()
        )
        self._pending: set = set()
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(COALESCE_MS)
        self._flush_timer.timeout.connect(self._flush)
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(CLOCK_INTERVAL_MS)
        self._clock_timer.timeout.connect(lambda: self._schedule("live"))
        self._countdown = QTimer(self)
        self._countdown.setInterval(1000)
        self._countdown.timeout.connect(self._tick_pairing)
        self._pairing_code = ""
        self._pairing_deadline = 0.0
        self._state: Optional[dict] = None
        self._engine: dict = {}
        self._engine_busy = False
        #: (label, family, model) of a switch asked for here, until it lands.
        self._switching: Optional[tuple] = None
        self._engine_error = ""
        self._models: Optional[list] = None
        self._models_token = 0
        self._host_stats_token = 0
        self._host_stats_summary = None
        #: Today's transcriptions (``host_stats.HostDay``) as read last; None
        #: until the first read comes back.
        self._day = None
        self._clients: List[dict] = []
        #: (since, serial) of the activity shown; sharing again starts a new list.
        self._seen_activity: Optional[tuple] = None
        self._seen_transcriptions: Optional[int] = None
        self._client_rows: Dict[str, _ClientRow] = {}
        self._device_rows: Dict[str, tuple] = {}
        self._stat_columns = 0
        #: The look picked (a key of ``HOST_VIEWS``), and how the page is
        #: arranged now: that look, or ``STACKED`` while too narrow for it.
        self._view = self._saved_view()
        self._mode = ""
        #: The page width a look needed when the page last proved too narrow
        #: for it, and what the sections needed then (``_sync_mode``). A look
        #: that fits, or was never tried, is not in it.
        self._needed: Dict[str, int] = {}
        self._stacked_needs: tuple = ()
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(0)
        self._fit_timer.timeout.connect(self._on_needs_changed)
        self._canvas: Optional[QWidget] = None
        self._grouped: List[dict] = []
        self._activity: dict = empty_snapshot()
        self._nodes: Dict[str, ComputerNode] = {}
        self._storage_token = 0
        self._mcp_compact = False
        self._used: tuple = ()
        #: The MCP server (``McpRuntime``); looked up when first shown.
        self._mcp = None
        self._mcp_bound = False
        self._mcp_notice = ""
        self._mcp_timer = QTimer(self)
        self._mcp_timer.setInterval(MCP_POLL_MS)
        self._mcp_timer.timeout.connect(self._refresh_mcp)
        self._build()
        self._show_unbound()

    # ---- construction ----

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("hostScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = self._content = QWidget()
        content.setObjectName("hostContent")
        # Told when anything on the page needs more or less room.
        content.installEventFilter(self)
        self._layout = QVBoxLayout(content)
        self._layout.setContentsMargins(20, 10, 20, 14)
        self._layout.setSpacing(10)
        #: Where sections wait while the look shown doesn't use them.
        self._shelf = QWidget(self)
        self._shelf.hide()
        self._build_view_bar()
        self._build_hero()
        self._build_stats()
        self._build_engine()
        self._build_clients()
        self._build_devices()
        self._build_mcp()
        self._build_activity()
        self._build_flow()
        self._build_map()
        #: Every section an arrangement places; the rest of the page is theirs.
        self._sections = (
            self.hero, self.stats, self.history_strip, self.storage_card, self.engine_card,
            self.clients_card, self.devices_card, self.mcp_card, self.activity_card,
            self.flow_stage, self.map,
        )
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll)
        self._arrange(STACKED)
        self._sync_view_bar()

    @staticmethod
    def _saved_view() -> str:
        try:
            return SettingsKey.HOST_VIEW.read()
        except Exception:
            logger.debug("Could not read the saved host view", exc_info=True)
            return DEFAULT_HOST_VIEW

    def _build_view_bar(self) -> None:
        self.view_bar = QWidget()
        self.view_bar.setObjectName("hostViewBar")
        # The picker over what it says of the look, where a page is too
        # narrow for both in a line.
        row = self._view_row = _Row(12, self.view_bar, stacked_gap=6,
                                    stacked=QBoxLayout.Direction.BottomToTop)
        self.view_caption = ElidingLabel("")
        self.view_caption.setObjectName("hostViewCaption")
        row.addWidget(self.view_caption, 1)
        self.view_picker = SegmentedBar(
            [(name, "") for _key, name, _about in HOST_VIEWS], compact=True,
        )
        self.view_picker.setAccessibleName("Host view")
        self.view_picker.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        for button, (_key, _name, about) in zip(self.view_picker.buttons, HOST_VIEWS):
            button.setToolTip(about)
        self.view_picker.setCurrentIndex(self._view_index(self._view))
        self.view_picker.activated.connect(lambda index: self.choose_view(HOST_VIEWS[index][0]))
        row.addWidget(self.view_picker, 0, Qt.AlignmentFlag.AlignVCenter)
        self._layout.addWidget(self.view_bar)

    def _arrange_view_bar(self, room: int) -> None:
        """The picker beside its caption, or over it as wide as a page ``room`` wide."""
        bar = self.view_picker
        tray = bar.layout()
        margins = tray.contentsMargins()
        cell = max(button.natural_width() for button in bar.buttons)
        count = len(bar.buttons)
        # The tray lays its choices out by its own width: all three in a row.
        in_a_row = (count * cell + (count - 1) * tray.horizontalSpacing()
                    + margins.left() + margins.right())
        row = self._view_row
        caption = max(self.view_caption.minimumSizeHint().width(), READABLE)
        across = caption + row.spacing_across + in_a_row <= room
        row.set_across(across)
        if across:
            bar.setFixedWidth(in_a_row)
        else:
            # The page's width, which the tray wraps its choices to.
            bar.setMinimumWidth(0)
            bar.setMaximumWidth(QWIDGETSIZE_MAX)
        bar.setSizePolicy(
            QSizePolicy.Policy.Fixed if across else QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )

    @staticmethod
    def _view_index(view: str) -> int:
        return next((index for index, entry in enumerate(HOST_VIEWS) if entry[0] == view), 0)

    def _build_hero(self) -> None:
        self.hero = Cell()
        self.hero.setObjectName("hostHero")
        self.hero.setProperty("state", "off")
        row = QHBoxLayout(self.hero)
        row.setContentsMargins(18, 16, 18, 16)
        row.setSpacing(16)
        self.beacon = HostBeacon()
        row.addWidget(self.beacon, 0, Qt.AlignmentFlag.AlignVCenter)
        text = QVBoxLayout()
        text.setContentsMargins(0, 0, 0, 0)
        text.setSpacing(3)
        self.hero_title = WrappedLabel("")
        self.hero_title.setObjectName("hostHeroTitle")
        self.hero_detail = WrappedLabel("")
        self.hero_detail.setObjectName("hostHeroDetail")
        self.hero_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.hero_identity = WrappedLabel("")
        self.hero_identity.setObjectName("hostHeroIdentity")
        self.hero_identity.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        text.addWidget(self.hero_title)
        text.addWidget(self.hero_detail)
        text.addWidget(self.hero_identity)
        # The button beside what the page says of sharing, or under it.
        body = self._hero_row = _Row(16, stacked_gap=12, text=READABLE_TITLE)
        row.addLayout(body, 1)
        body.addLayout(text, 1)
        self.start_button = PrimaryButton("Start sharing")
        self.start_button.set_base_minimum_size(140, 40)
        self.start_button.clicked.connect(lambda: self._set_sharing(True))
        self.stop_button = Button("Stop sharing")
        self.stop_button.set_base_minimum_size(130, 40)
        self.stop_button.clicked.connect(lambda: self._set_sharing(False))
        # Kept to its own size under the text, as it is beside it.
        beside = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        body.addWidget(self.start_button, 0, beside)
        body.addWidget(self.stop_button, 0, beside)

    def _build_stats(self) -> None:
        self.stats = QWidget()
        self.stats.setObjectName("hostStats")
        self._stats_grid = QGridLayout(self.stats)
        self._stats_grid.setContentsMargins(0, 0, 0, 0)
        self._stats_grid.setHorizontalSpacing(12)
        self._stats_grid.setVerticalSpacing(12)
        self.stat_connected = _StatTile("Connected", "success")
        self.stat_transcriptions = _StatTile("Transcriptions", "accent")
        self.stat_audio = _StatTile("Audio transcribed", "purple")
        self.stat_speed = _StatTile("Speed", "warning")
        self._stat_tiles = (self.stat_connected, self.stat_transcriptions,
                            self.stat_audio, self.stat_speed)
        #: Today's transcriptions per quarter hour, over the last four hours.
        self.session_bars = MiniBars("accent")
        self.session_bars.setToolTip("Transcriptions every 15 minutes; the last bar is now.")
        self.stat_transcriptions.set_chart(self.session_bars)
        #: How many times faster than real time each recent request was decoded.
        self.speed_line = Sparkline("warning")
        self.speed_line.setToolTip("The speed of each recent request, newest on the right.")
        self.stat_speed.set_chart(self.speed_line)
        self._arrange_stats(4)

        self.history_strip = Cell()
        self.history_strip.setObjectName("hostHistoryStrip")
        strip_row = self._history_row = _Row(10, self.history_strip)
        strip_row.setContentsMargins(14, 9, 14, 9)
        self.history_summary_label = WrappedLabel(
            "Host totals stay saved across restarts."
        )
        self.history_summary_label.setObjectName("hostHistoryText")
        strip_row.addWidget(self.history_summary_label, 1)
        self.full_stats_link = _link("View full host stats →", "hostFullStatsLink")
        self.full_stats_link.setToolTip("Open detailed Host stats with charts, clients, and history")
        self.full_stats_link.clicked.connect(self.stats_requested.emit)
        strip_row.addWidget(self.full_stats_link, 0, Qt.AlignmentFlag.AlignVCenter)

        # What paired computers keep on this computer's disk (flow and deck).
        self.storage_card = Cell()
        self.storage_card.setObjectName("hostHistoryStrip")
        self.storage_card.setAccessibleName("Records kept here")
        storage = QVBoxLayout(self.storage_card)
        storage.setContentsMargins(14, 9, 14, 11)
        storage.setSpacing(6)
        storage_head = QHBoxLayout()
        storage_head.setContentsMargins(0, 0, 0, 0)
        storage_head.setSpacing(8)
        self.storage_title = _link("Records kept here", "hostStorageTitle")
        self.storage_title.setToolTip("Storage & folders in Settings")
        self.storage_title.clicked.connect(
            lambda: self.settings_requested.emit(HOST_MODE_DESTINATION))
        storage_head.addWidget(self.storage_title)
        self.storage_value = ElidingLabel("")
        self.storage_value.setObjectName("hostHistoryText")
        self.storage_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        storage_head.addWidget(self.storage_value, 1)
        storage.addLayout(storage_head)
        self.storage_bar = ShareBar(0.0, "purple")
        self.storage_bar.hide()
        storage.addWidget(self.storage_bar)
        self._render_storage(None)

    def _arrange_stats(self, columns: int, force: bool = False) -> None:
        if columns == self._stat_columns and not force:
            return
        self._stat_columns = columns
        for tile in self._stat_tiles:
            self._stats_grid.removeWidget(tile)
        for index, tile in enumerate(self._stat_tiles):
            self._stats_grid.addWidget(tile, index // columns, index % columns)
        for column in range(4):
            self._stats_grid.setColumnStretch(column, 1 if column < columns else 0)

    def _stats_across(self, most: int, room: int) -> int:
        """How many stat tiles go side by side in ``room``: ``most``, or as many as fit."""
        needs = []
        for tile in self._stat_tiles:
            tile.layout().activate()  # Or it answers for what it showed before.
            needs.append(tile.minimumSizeHint().width())
        gap = self._stats_grid.horizontalSpacing()
        columns = most
        while columns > 1 and room < gap * (columns - 1) + sum(
                max(needs[first::columns]) for first in range(columns)):
            columns //= 2
        return columns

    def _build_engine(self) -> None:
        card = self.engine_card = _Card("Engine", "engine")
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(10)
        self.engine_dot = StatusDot(diameter=10)
        head.addWidget(self.engine_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        # A model's name runs to a few words, more than a narrow card has a line for.
        self.engine_name = WrappedLabel("")
        self.engine_name.setObjectName("hostEngineName")
        head.addWidget(self.engine_name, 1)
        card.body.addLayout(head)
        self.engine_detail = _muted()
        card.body.addWidget(self.engine_detail)
        self.engine_status = _muted(object_name="hostWarning")
        card.body.addWidget(self.engine_status)
        #: Audio in, text out (the signal flow only).
        self.decode_meter = DecodeMeter()
        self.decode_meter.hide()
        card.body.addWidget(self.decode_meter, 100)
        picker = QHBoxLayout()
        picker.setContentsMargins(0, 4, 0, 0)
        picker.setSpacing(10)
        serve = QLabel("Serve")
        serve.setObjectName("hostFieldLabel")
        picker.addWidget(serve)
        self.model_combo = NoWheelComboBox()
        self.model_combo.setObjectName("hostModelCombo")
        self.model_combo.setMinimumHeight(36)
        # A look gives the engine a column; the list it opens shows names in full.
        self.model_combo.setMinimumWidth(160)
        self.model_combo.setToolTip("The model paired computers use, from the ones ready on this computer")
        self.model_combo.activated.connect(self._on_model_activated)
        picker.addWidget(self.model_combo, 1)
        card.body.addLayout(picker)
        self.engine_hint = _muted()
        card.body.addWidget(self.engine_hint)
        self.models_link = _link("Download models in Settings", "hostModelsLink")
        self.models_link.clicked.connect(lambda: self.settings_requested.emit(MODELS_DESTINATION))
        card.body.addWidget(self.models_link, 0, Qt.AlignmentFlag.AlignLeft)
        card.settle()

    def _build_clients(self) -> None:
        card = self.clients_card = _Card("Connected now", "clients")
        self._clients_layout = QVBoxLayout()
        self._clients_layout.setContentsMargins(0, 0, 0, 0)
        self._clients_layout.setSpacing(8)
        card.body.addLayout(self._clients_layout)
        self.clients_empty = _muted("")
        card.body.addWidget(self.clients_empty)
        card.settle()

    def _build_devices(self) -> None:
        card = self.devices_card = _Card("Paired computers", "devices")
        self.pairing_box = QFrame()
        self.pairing_box.setObjectName("hostPairingBox")
        box = self._pairing_row = _Row(14, self.pairing_box)
        box.setContentsMargins(16, 12, 12, 12)
        self.pairing_code = QLabel("")
        self.pairing_code.setObjectName("hostPairingCode")
        self.pairing_code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.addWidget(self.pairing_code)
        self.pairing_expiry = _muted()
        box.addWidget(self.pairing_expiry, 1)
        self.cancel_pairing_button = Button("Cancel")
        self.cancel_pairing_button.set_base_minimum_size(90, 36)
        self.cancel_pairing_button.clicked.connect(self._cancel_pairing)
        box.addWidget(self.cancel_pairing_button, 0, Qt.AlignmentFlag.AlignVCenter)
        self.pairing_box.hide()
        card.body.addWidget(self.pairing_box)
        pair_row = self._pair_row = _Row(12, stacked_gap=8)
        self.pair_button = PrimaryButton("Pair a computer")
        self.pair_button.set_base_minimum_size(150, 38)
        self.pair_button.clicked.connect(self._open_pairing)
        # Kept to its own size with the note under it, or tucked away.
        pair_row.addWidget(self.pair_button, 0,
                           Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.pair_note = _muted()
        pair_row.addWidget(self.pair_note, 1)
        card.body.addLayout(pair_row)
        #: The paired computers, one row each; hidden where a look draws them.
        self.devices_list = QWidget()
        self.devices_list.setObjectName("hostPlain")
        self._devices_layout = QVBoxLayout(self.devices_list)
        self._devices_layout.setContentsMargins(0, 0, 0, 0)
        self._devices_layout.setSpacing(6)
        card.body.addWidget(self.devices_list)
        #: The links to Settings; the signal flow has its own by the computers.
        self.device_links = QWidget()
        self.device_links.setObjectName("hostPlain")
        links_row = self._device_links = _Row(16, self.device_links)
        self.manage_link = _link(MANAGE_LINK, "hostManageLink")
        self.manage_link.clicked.connect(lambda: self.settings_requested.emit(REMOTE_ENGINE_DESTINATION))
        links_row.addWidget(self.manage_link, 0, Qt.AlignmentFlag.AlignLeft)
        self.storage_link = _link("Storage & folders", "hostStorageLink")
        self.storage_link.clicked.connect(lambda: self.settings_requested.emit(HOST_MODE_DESTINATION))
        links_row.addWidget(self.storage_link, 0, Qt.AlignmentFlag.AlignLeft)
        links_row.addStretch(1)
        card.body.addWidget(self.device_links)
        card.settle()

    def _build_mcp(self) -> None:
        card = self.mcp_card = _Card("MCP", "mcp")
        self.mcp_intro = _muted()
        card.body.addWidget(self.mcp_intro)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.mcp_dot = StatusDot(diameter=10)
        row.addWidget(self.mcp_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        #: Names the card in the short form, which has no title row.
        self.mcp_name = QLabel("MCP")
        self.mcp_name.setObjectName("hostCardTitle")
        self.mcp_name.hide()
        row.addWidget(self.mcp_name, 0, Qt.AlignmentFlag.AlignVCenter)
        self.mcp_status = WrappedLabel("")
        self.mcp_status.setObjectName("hostMcpStatus")
        self.mcp_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        row.addWidget(self.mcp_status, 1)
        self.mcp_button = Button("Turn on")
        self.mcp_button.setObjectName("hostCardButton")
        self.mcp_button.set_base_minimum_size(110, 36)
        self.mcp_button.clicked.connect(self._toggle_mcp)
        row.addWidget(self.mcp_button, 0, Qt.AlignmentFlag.AlignVCenter)
        card.body.addLayout(row)
        self.mcp_detail = _muted(object_name="hostWarning")
        card.body.addWidget(self.mcp_detail)
        actions = self._mcp_actions = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        self.mcp_link = _link("Connect an agent in Settings", "hostMcpLink")
        self.mcp_link.clicked.connect(lambda: self.settings_requested.emit(MCP_DESTINATION))
        actions.addWidget(self.mcp_link, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        # The two copies keep together: side by side under the link where
        # the card is too narrow for all three in a row.
        copies = self._mcp_copies = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        copies.setContentsMargins(0, 0, 0, 0)
        copies.setSpacing(10)
        actions.addLayout(copies)
        self.mcp_copy_token = Button("Copy access token")
        self.mcp_copy_token.setAccessibleName("Copy MCP access token")
        self.mcp_copy_token.setObjectName("hostCardButton")
        self.mcp_copy_token.set_base_minimum_size(110, 36)
        self.mcp_copy_token.setEnabled(False)
        self.mcp_copy_token.clicked.connect(self._copy_mcp_access_token)
        copies.addWidget(self.mcp_copy_token, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.mcp_copy_prompt = Button("Copy agent install prompt")
        self.mcp_copy_prompt.setAccessibleName("Copy agent install prompt")
        self.mcp_copy_prompt.setObjectName("hostCardButton")
        self.mcp_copy_prompt.set_base_minimum_size(110, 36)
        self.mcp_copy_prompt.setEnabled(False)
        self.mcp_copy_prompt.clicked.connect(self._copy_mcp_agent_prompt)
        copies.addWidget(self.mcp_copy_prompt, 0, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        copies.addStretch(1)
        actions.addStretch(1)
        card.body.addLayout(actions)
        card.settle()
        self._mcp_copy_feedback_timer = QTimer(self)
        self._mcp_copy_feedback_timer.setSingleShot(True)
        self._mcp_copy_feedback_timer.setInterval(2000)
        self._mcp_copy_feedback_timer.timeout.connect(
            lambda: self.mcp_copy_prompt.setText("Copy agent install prompt")
        )
        self._mcp_token_copy_feedback_timer = QTimer(self)
        self._mcp_token_copy_feedback_timer.setSingleShot(True)
        self._mcp_token_copy_feedback_timer.setInterval(2000)
        self._mcp_token_copy_feedback_timer.timeout.connect(
            lambda: self.mcp_copy_token.setText("Copy access token")
        )
        card.hide()

    def _build_activity(self) -> None:
        card = self.activity_card = _Card("Recent activity", "activity")
        self._activity_layout = QVBoxLayout()
        self._activity_layout.setContentsMargins(0, 0, 0, 0)
        self._activity_layout.setSpacing(2)
        card.body.addLayout(self._activity_layout)
        self.activity_empty = _muted(
            "Nothing yet. Each request from a paired computer shows up here as it happens."
        )
        card.body.addWidget(self.activity_empty)
        card.settle()

    def _build_flow(self) -> None:
        """The signal flow's stage: paired computers, the engine, what went back."""
        stage = self.flow_stage = FlowStage()
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(10)
        self.nodes_caption = ElidingLabel("Paired computers")
        self.nodes_caption.setObjectName("hostColumnCaption")
        head.addWidget(self.nodes_caption, 1)
        # The Paired computers card's actions, which this look has no room for.
        self.nodes_pair = _link("Pair", "hostNodesPair")
        self.nodes_pair.setAccessibleName("Pair a computer")
        self.nodes_pair.clicked.connect(self._open_pairing)
        self.nodes_pair.hide()
        head.addWidget(self.nodes_pair)
        self.nodes_manage = _link("Manage", "hostNodesManage")
        self.nodes_manage.setToolTip(MANAGE_LINK)
        self.nodes_manage.clicked.connect(
            lambda: self.settings_requested.emit(REMOTE_ENGINE_DESTINATION))
        head.addWidget(self.nodes_manage)
        stage.left.addLayout(head)
        self._nodes_layout = QVBoxLayout()
        self._nodes_layout.setContentsMargins(0, 0, 0, 0)
        self._nodes_layout.setSpacing(10)
        stage.left.addLayout(self._nodes_layout)
        self.nodes_more = _muted("")
        self.nodes_more.hide()
        stage.left.addWidget(self.nodes_more)
        stage.left.addStretch(1)
        engine_caption = QLabel("This computer")
        engine_caption.setObjectName("hostColumnCaption")
        stage.middle.addWidget(engine_caption)
        outputs_caption = QLabel("Sent back")
        outputs_caption.setObjectName("hostColumnCaption")
        stage.right.addWidget(outputs_caption)

    def _build_map(self) -> None:
        self.map = ConstellationMap()
        self.map.setAccessibleName("Paired computers around this one")

    # ---- the looks ----

    @property
    def view(self) -> str:
        """The look picked: a key of ``HOST_VIEWS``."""
        return self._view

    @property
    def arrangement(self) -> str:
        """How the page is arranged now: the look, or ``STACKED`` while too narrow."""
        return self._mode

    def set_view(self, view: str) -> None:
        """Show a look without saving it or saying so (the choice came from elsewhere)."""
        if all(view != key for key, _name, _about in HOST_VIEWS):
            return
        self._view = view
        self._sync_mode()

    def choose_view(self, view: str) -> None:
        """A person picked a look: show it, remember it, and say so."""
        if all(view != key for key, _name, _about in HOST_VIEWS):
            return
        self.set_view(view)
        try:
            settings_manager.save_setting(SettingsKey.HOST_VIEW, view)
        except Exception:
            logger.warning("Could not save the host view", exc_info=True)
        self.view_changed.emit(view)

    def _sync_mode(self) -> None:
        """Show the look picked where the page is wide enough for it, else one column.

        How wide a look has to be is its layout's to say: that follows the
        font, the text size and what the page shows, and the window can't be
        widened to suit where a compositor sizes it. So the look is arranged
        and asked. What a look too wide for the page needed is kept, so the
        page is not rearranged at each step of a resize; what one that fits
        needed is not, since a look needs less in a narrower page (MCP's
        buttons go under each other there).
        """
        view = self._view
        # Less the scroll bar, which a short window shows whatever the width.
        room = self.width() - self.scroll.verticalScrollBar().sizeHint().width()
        if self.isVisible() and self._mode != view and room >= self._needed.get(view, 0):
            self._arrange(view)
        if self._mode == view:
            self._settle_layouts()
            needed = self._content.minimumSizeHint().width()
            if needed > room:
                self._needed[view] = needed
            else:
                self._needed.pop(view, None)
        if self._mode != STACKED and (self._mode != view or view in self._needed):
            self._arrange(STACKED)
        if self._mode == STACKED:
            # As the column is at this width: its rows bend to the page, and
            # that is no sign that the look would fit now.
            self._settle_layouts()
            self._stacked_needs = self._section_needs()
        self._sync_view_bar()

    def _settle_layouts(self) -> None:
        """Have every layout on the page recount what it needs, now.

        Left alone a layout recounts as its request is handled, one level
        of the page per turn of the event loop, so right after a section is
        placed or hidden the page still answers for the arrangement before.
        """
        widgets = [self._content, *self._content.findChildren(QWidget)]
        # Listed parents first: a section recounts before the row it is in.
        for widget in reversed(widgets):
            layout = widget.layout()
            if layout is not None:
                layout.activate()

    def _section_needs(self) -> tuple:
        return tuple(section.minimumSizeHint().width()
                     for section in self._sections if not section.isHidden())

    def _on_needs_changed(self) -> None:
        """Something on the page needs more or less room than it did."""
        # A row first: what it shows now may not fit side by side.
        self._fit_width(self.width())
        if self._mode == STACKED and self._view in self._needed:
            self._settle_layouts()
            if self._section_needs() == self._stacked_needs:
                return
            # What the look needed went with what its sections needed then:
            # a computer disconnected, or a pairing code closed.
            del self._needed[self._view]
        self._sync_mode()

    def eventFilter(self, watched, event):
        if watched is self._content and event.type() == QEvent.Type.LayoutRequest:
            self._fit_timer.start()
        return super().eventFilter(watched, event)

    def _sync_view_bar(self) -> None:
        if self._mode == STACKED:
            text = (f"{view_name(self._view)} needs a wider window, "
                    "so everything is in one column for now.")
        else:
            text = next(about for key, _name, about in HOST_VIEWS if key == self._view)
        self.view_caption.setText(text)
        self.view_caption.setToolTip(text)
        self.view_picker.setCurrentIndex(self._view_index(self._view))

    def _arrange(self, mode: str) -> None:
        """Place the sections for ``mode``: a look, or ``STACKED``."""
        if mode == self._mode:
            return
        self._mode = mode
        old = self._canvas
        # Everything shared goes back to the shelf first, so none of it is
        # deleted with the canvas it was on.
        columns = 2 if mode == "map" else (4 if self.width() >= FOUR_STATS_WIDTH else 2)
        self._arrange_stats(columns, force=True)
        for section in self._sections:
            section.setParent(self._shelf)
        self.flow_stage.clear_wires()
        canvas = self._canvas = QWidget()
        canvas.setObjectName("hostCanvas")
        used = {
            STACKED: self._arrange_stacked, "flow": self._arrange_flow,
            "deck": self._arrange_deck, "map": self._arrange_map,
        }[mode](canvas)
        self._layout.addWidget(canvas, 1)
        if old is not None:
            self._layout.removeWidget(old)
            old.hide()
            old.deleteLater()
        if self.isVisible():
            canvas.show()
        roomy = {
            "flow": (self.stat_transcriptions, self.stat_speed, self.stat_audio),
            "deck": (self.stat_connected, self.stat_speed, self.stat_transcriptions),
        }.get(mode, ())
        for tile in self._stat_tiles:
            tile.set_roomy(tile in roomy)
            tile.show()
        self._used = used
        for section in self._sections:
            section.setVisible(self._section_shown(section))
        wide = mode != STACKED
        self._set_devices_form()
        self._mcp_compact = wide
        self.mcp_card.head_row.setVisible(not wide)
        self.mcp_name.setVisible(wide)
        self.mcp_intro.setVisible(not wide)
        # The narrowest window has little to spare beside the mode rail.
        side = 12 if mode == "stacked" else 20
        self._layout.setContentsMargins(side, 10, side, 14)
        self._refresh_mcp()
        self.decode_meter.setVisible(mode == "flow")
        self._sync_engine_hint()
        self._show_activity_rows()
        self._fit_width(self.width())
        self._sync_wires()
        self.scroll.verticalScrollBar().setValue(0)
        if mode in ("flow", "deck"):
            self._schedule("storage")

    def _arrange_stacked(self, canvas: QWidget) -> tuple:
        """One column, for a window too narrow for a look."""
        column = QVBoxLayout(canvas)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)
        used = (self.hero, self.stats, self.history_strip, self.engine_card, self.clients_card,
                self.devices_card, self.mcp_card, self.activity_card)
        for section in used:
            column.addWidget(section)
        column.addStretch(1)
        return used

    def _arrange_flow(self, canvas: QWidget) -> tuple:
        """Signal flow: paired computers → this computer's engine → what went back."""
        column = QVBoxLayout(canvas)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)
        column.addWidget(self.hero)
        stage = self.flow_stage
        # Under the computers' nodes and their count; above the column's stretch.
        stage.left.insertWidget(stage.left.count() - 1, self.devices_card)
        stage.middle.addWidget(self.engine_card, 1)
        for tile in (self.stat_transcriptions, self.stat_speed, self.stat_audio):
            stage.right.addWidget(tile, 1)
        stage.below.addWidget(self.activity_card)
        stage.aside.insertWidget(stage.aside.count() - 1, self.mcp_card)
        stage.foot.addWidget(self.history_strip)
        stage.foot_aside.addWidget(self.storage_card)
        column.addWidget(stage, 1)
        return (self.hero, self.flow_stage, self.devices_card, self.engine_card,
                self.activity_card, self.mcp_card, self.storage_card, self.history_strip)

    def _arrange_deck(self, canvas: QWidget) -> tuple:
        """Bento deck: three rows of tiles on a twelve-column grid."""
        column = QVBoxLayout(canvas)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(12)

        def row(*cells, stretch=0) -> None:
            line = QHBoxLayout()
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(12)
            for cell, span in cells:
                if isinstance(cell, QWidget):
                    line.addWidget(cell, span)
                else:
                    line.addLayout(cell, span)
            column.addLayout(line, stretch)

        session = QVBoxLayout()
        session.setContentsMargins(0, 0, 0, 0)
        session.setSpacing(12)
        session.addWidget(self.stat_transcriptions, 1)
        session.addWidget(self.stat_audio)
        side = QVBoxLayout()
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(12)
        for section in (self.mcp_card, self.storage_card, self.history_strip):
            side.addWidget(section)
        side.addStretch(1)
        row((self.hero, 6), (self.stat_connected, 3), (self.stat_speed, 3))
        row((self.clients_card, 5), (session, 4), (self.engine_card, 3), stretch=1)
        row((self.activity_card, 5), (self.devices_card, 4), (side, 3), stretch=1)
        return (self.hero, self.clients_card, self.engine_card, self.activity_card,
                self.devices_card, self.mcp_card, self.storage_card, self.history_strip)

    def _arrange_map(self, canvas: QWidget) -> tuple:
        """Constellation: the map with pairing under it, and a panel beside it."""
        column = QVBoxLayout(canvas)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(14)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(14)
        column.addLayout(row, 1)
        column.addWidget(self.history_strip)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(14)
        left.addWidget(self.hero)
        left.addWidget(self.map, 1)
        under = QHBoxLayout()
        under.setContentsMargins(0, 0, 0, 0)
        under.setSpacing(14)
        under.addWidget(self.devices_card, 2)
        under.addWidget(self.mcp_card, 3)
        left.addLayout(under)
        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(14)
        right.addWidget(self.engine_card)
        right.addWidget(self.stats)
        right.addWidget(self.activity_card, 1)
        row.addLayout(left, 2)
        row.addLayout(right, 1)
        return (self.hero, self.map, self.devices_card, self.mcp_card, self.engine_card,
                self.stats, self.activity_card, self.history_strip)

    def _section_shown(self, section: QWidget) -> bool:
        if section not in self._used:
            return False
        if section is self.mcp_card:
            return self._mcp is not None
        if section is self.devices_card and self._mode == "flow":
            # Only its pairing code: the computers are the nodes above it,
            # and pairing starts from the link beside their count.
            return bool(self._pairing_code)
        return True

    def _set_devices_form(self) -> None:
        """How much of Paired computers the arrangement shows.

        All of it stacked and in the deck. The map draws the computers, so
        only pairing and the links are left; in the signal flow the links
        are by the nodes too, which leaves the pairing code. How what is
        shown lies in the card follows its width (``_fit_width``).
        """
        mode = self._mode
        rows = mode in (STACKED, "deck")
        self.devices_card.head_row.setVisible(rows)
        self.devices_list.setVisible(rows)
        self.device_links.setVisible(mode != "flow")
        self._sync_pairing_form()

    def _sync_pairing_form(self) -> None:
        running = bool((self._state or {}).get("running"))
        # A look is short of room: how pairing works is the button's tooltip.
        # Why there is no button (sharing is off) still has to be read.
        tucked = self._mode != STACKED and running
        self.pair_note.setVisible(not tucked)
        self.pair_button.setToolTip(self.pair_note.text() if tucked else "")
        self.nodes_pair.setVisible(running and not self._pairing_code)
        self.nodes_pair.setToolTip("Pair a computer. " + self.pair_note.text())
        shown = self._section_shown(self.devices_card)
        if self.devices_card.isHidden() == shown:
            self.devices_card.setVisible(shown)
            self._sync_wires()

    # ---- binding and refresh ----

    def bind(self, service) -> None:
        """Attach the controller's ``RemoteEngineService`` (created after the window)."""
        if service is self._service:
            return
        if self._service is not None:
            self._service.remove_listener(self._listener)
        self._service = service
        if service is not None:
            service.add_listener(self._listener)
            listener = self._listener
            # The service outlives this page in tests that build many windows.
            self.destroyed.connect(lambda _obj=None: service.remove_listener(listener))
        # Read when shown: host_state() asks Tailscale, which a window that
        # never shows this page shouldn't do at every launch.
        self._schedule("all", "models", "history_stats", "storage")

    def bind_mcp(self, server) -> None:
        """Show the MCP server's card; None hides it (a build without MCP)."""
        self._mcp_bound = True
        self._mcp = server
        self.mcp_card.setVisible(server is not None)
        if server is not None and self.isVisible():
            self._mcp_timer.start()
        self._refresh_mcp()

    def refresh(self) -> None:
        """Read everything again now, shown or not."""
        self._pending.update(("all", "models", "history_stats", "storage"))
        self._flush(force=True)

    def set_engine_busy(self, busy: bool) -> None:
        """This computer's engine started or finished loading."""
        self._engine_busy = bool(busy)
        if not busy:
            self._switching = None
        self.engine_dot.set_busy(self._engine_busy)
        self._schedule("engine", "models")

    def set_device_info(self, _device_info: str, _ready=None) -> None:
        """The engine readout changed (a load finished, or failed)."""
        self._schedule("engine")

    def show_engine_error(self, message: str) -> None:
        """A switch asked for here couldn't start: say why under the picker."""
        self._switching = None
        self._engine_error = str(message or "")
        self._render_engine()

    def _on_relayed_event(self, token: int, kind: str) -> None:
        if token == self._token:
            self._on_service_event(kind)

    def _on_service_event(self, kind: str) -> None:
        if kind in ("activity", "clients"):
            self._schedule("live")
        elif kind == "engine":
            self._schedule("engine", "models", "live")
        elif kind in ("models", "components"):
            self._schedule("models")
        elif kind == "records":
            # A paired computer stored a record: only the stored counts on
            # the device rows change, not the host's state or its engine.
            self._schedule("devices", "storage")
        else:
            self._schedule("all")

    def _schedule(self, *parts: str) -> None:
        self._pending.update(parts)
        if self.isVisible() and not self._flush_timer.isActive():
            self._flush_timer.start()

    def _flush(self, force: bool = False) -> None:
        if not force and not self.isVisible():
            return  # Kept pending until the page is shown.
        pending, self._pending = self._pending, set()
        if self._service is None:
            self._show_unbound()
            return
        try:
            if "all" in pending:
                self._refresh_host()
                pending.update(("engine", "live"))
            elif "devices" in pending:
                if self._state is None:
                    self._refresh_host()
                else:
                    self._render_devices(self._state)
            if "engine" in pending:
                self._refresh_engine()
            if "live" in pending:
                self._refresh_live()
            if "models" in pending:
                self._load_models()
            if "history_stats" in pending:
                self._load_host_stats()
            if "storage" in pending:
                self._load_storage()
            if "all" in pending:
                if not self._mcp_bound:
                    self.bind_mcp(default_mcp_server())
                else:
                    self._refresh_mcp()
        except Exception:
            logger.exception("Host dashboard refresh failed")

    def showEvent(self, event):
        super().showEvent(event)
        # Text is measured in the font it has once shown.
        self._fit_width(self.width())
        self._needed.clear()
        self._sync_mode()
        self._pending.update(("all", "models", "history_stats", "storage"))
        self._flush()
        self._clock_timer.start()
        if self._mcp is not None:
            self._mcp_timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._clock_timer.stop()
        self._countdown.stop()
        self._mcp_timer.stop()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) \
                and hasattr(self, "_fit_timer"):
            # Every look needs another width in another text size, and so
            # does each row and the picker, whose width is set from its labels.
            self._needed.clear()
            self._fit_timer.start()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # What follows the width first: a look is asked what it needs as it
        # will be shown.
        self._fit_width(event.size().width())
        self._sync_mode()

    def _fit_width(self, width: int) -> None:
        """Arrange what follows the page's width, for a page ``width`` wide.

        The single column bends to the page: the stat tiles go as many
        across as fit, and a row whose items don't fit side by side puts them
        under each other, so nothing is wider than the narrowest tile. A look
        gives each section a share of the page and is asked what that takes
        (``_sync_mode``); there a row keeps the form the look was drawn with.
        """
        mode = self._mode
        stacked = mode == STACKED
        outer = self._layout.contentsMargins()
        # Less the scroll bar, which a short window shows whatever the width.
        column = (width - outer.left() - outer.right()
                  - self.scroll.verticalScrollBar().sizeHint().width())
        if stacked:
            self._arrange_stats(self._stats_across(4 if width >= FOUR_STATS_WIDTH else 2, column))
        self._arrange_mcp_actions(width)
        self._arrange_view_bar(column)

        def place(row: _Row, room: int, in_a_look: bool = True) -> None:
            row.set_across(row.needed() <= room if stacked else in_a_look)

        place(self._hero_row, column - _edges(self.hero)
              - self.beacon.width() - self.hero.layout().spacing())
        place(self._history_row, column, mode != "deck")
        card = column - _edges(self.devices_card)
        # Every connected computer's row the same way.
        rows = list(self._client_rows.values())
        beside = not stacked or all(row.needed() <= card for row in rows)
        for row in rows:
            row.set_state_beside(beside)
        place(self._pairing_row, card, mode == "deck")
        place(self._pair_row, card)
        # The long link is said in full where it has a line's room, else
        # shortly; a look gives the card a column, which never has.
        in_full = stacked and self._link_width(self.manage_link, MANAGE_LINK) <= card
        self.manage_link.setText(MANAGE_LINK if in_full else "Manage in Settings")
        self.manage_link.setToolTip("" if in_full else MANAGE_LINK)
        place(self._device_links, card, mode != "map")

    @staticmethod
    def _link_width(link: QPushButton, text: str) -> int:
        """How wide ``link`` is when it says ``text``, whatever it says now."""
        metrics = link.fontMetrics()

        def wide(said: str) -> int:
            # As the button measures its own text. The sum of the letters'
            # advances can be a pixel off that, which made the answer depend
            # on the text the link had.
            return metrics.size(Qt.TextFlag.TextShowMnemonic, said).width()

        return link.sizeHint().width() - wide(link.text()) + wide(text)

    def _arrange_mcp_actions(self, width: int) -> None:
        across, down = QBoxLayout.Direction.LeftToRight, QBoxLayout.Direction.TopToBottom
        copies = self._mcp_copies.spacing() + sum(
            max(button.minimumWidth(), button.sizeHint().width(),
                button.fontMetrics().horizontalAdvance(label) + 40)
            for button, label in (
                (self.mcp_copy_token, "Copy access token"),
                (self.mcp_copy_prompt, "Copy agent install prompt"),
            ))
        card = self.mcp_card.body.contentsMargins()
        outer = self._layout.contentsMargins()
        if self._mcp_compact:
            # The card has a share of the page, which the look decides (and
            # which its own buttons mustn't push wider): the link on its own
            # line, and the copies beside each other where that share fits them.
            page = width - outer.left() - outer.right()
            share = {
                "flow": (page - 2 * FlowStage.GAP) * FlowStage.SHARES[2] / sum(FlowStage.SHARES),
                "deck": (page - 24) * 3 / 12,
                "map": ((page - 14) * 2 / 3 - 14) * 3 / 5,
            }.get(self._mode, page)
            room = share - card.left() - card.right() - 12
            self._mcp_actions.setDirection(down)
            self._mcp_copies.setDirection(across if room >= copies else down)
            return
        available = (width - outer.left() - outer.right() - _edges(self.mcp_card)
                     - self.scroll.verticalScrollBar().sizeHint().width())
        needed = self.mcp_link.sizeHint().width() + self._mcp_actions.spacing() + copies
        direction = across if available >= needed else down
        self._mcp_actions.setDirection(direction)
        self._mcp_copies.setDirection(direction)

    def _show_unbound(self) -> None:
        set_style_property(self.hero, "state", "off")
        self.beacon.set_state("off")
        self.hero_title.setText("Host Mode isn't available here")
        self.hero_detail.setText("The remote engine hasn't started in this window.")
        self.hero_identity.hide()
        self.start_button.hide()
        self.stop_button.hide()
        for card in (self.engine_card, self.clients_card, self.devices_card, self.activity_card):
            card.setEnabled(False)
        self._render_computers()

    # ---- sharing ----

    def _refresh_host(self) -> None:
        state = self._service.host_state()
        self._state = state
        for card in (self.engine_card, self.clients_card, self.devices_card, self.activity_card):
            card.setEnabled(True)
        self._render_hero(state)
        self._render_pairing(state)
        self._render_devices(state)
        self._render_computers()

    def _where(self, state: dict) -> str:
        host = str(state.get("host_name") or "This computer")
        address = state.get("address")
        lines = []
        if address:
            where = f"{host} at {protocol.format_address(address, state.get('port'))}"
            if state.get("address_kind") == "vpn":
                where += " (a VPN address; computers on your network may not reach it)"
            lines.append(where)
        else:
            lines.append(f"{host} on port {state.get('port')}")
        tailnet = state.get("tailscale")
        if tailnet is not None and getattr(tailnet, "running", False) and getattr(tailnet, "address", ""):
            lines.append(f"Tailscale: {tailnet.name or tailnet.address} at {tailnet.address}")
        return "\n".join(lines)

    def _render_hero(self, state: dict) -> None:
        running = bool(state.get("running"))
        enabled = bool(state.get("enabled"))
        error = str(state.get("error") or "")
        engine = state.get("engine") or {}
        identity = ""
        if error:
            tone, title, detail = "error", "Sharing couldn't start", error
        elif running:
            tone = "on"
            if engine.get("available") and engine.get("label"):
                title = f"Sharing {engine['label']}"
            else:
                title = "Sharing, but no engine is ready"
            detail = self._where(state)
            if state.get("fingerprint"):
                identity = f"Identity {protocol.short_fingerprint(state['fingerprint'])}"
        elif enabled:
            tone, title, detail = "starting", "Starting to share…", ""
        else:
            tone = "off"
            title = "Sharing is off"
            detail = ("Start sharing so computers you pair can dictate and record "
                      "meetings with this computer's engine.")
        set_style_property(self.hero, "state", tone)
        self.beacon.set_state(tone)
        self.hero_title.setText(title)
        self.hero_detail.setText(detail)
        self.hero_detail.setVisible(bool(detail))
        self.hero_identity.setText(identity)
        self.hero_identity.setToolTip(
            "A computer that pairs with this one shows the same identity." if identity else ""
        )
        self.hero_identity.setVisible(bool(identity))
        self.start_button.setVisible(not enabled)
        self.stop_button.setVisible(enabled)
        self.stop_button.setText("Turn off sharing" if error else "Stop sharing")

    def _set_sharing(self, enabled: bool) -> None:
        if self._service is None:
            return
        if not enabled and self._clients:
            names = sorted({c["name"] for c in group_clients(self._clients)})
            who = names[0] if len(names) == 1 else f"{len(names)} computers"
            box = QMessageBox(self.window())
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Stop sharing")
            box.setText(f"{who} {'is' if len(names) == 1 else 'are'} connected.")
            box.setInformativeText("Stopping cuts them off until you share again.")
            stop = box.addButton("Stop sharing", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() is not stop:
                return
        # Stopping waits for connected computers' requests; the service's
        # "state" event refreshes this page when it is done.
        service = self._service
        self.run_in_background(lambda: service.set_host_enabled(enabled))
        self.refresh()

    # ---- pairing and paired computers ----

    def _render_pairing(self, state: dict) -> None:
        running = bool(state.get("running"))
        pairing = state.get("pairing") if running else None
        if pairing:
            code, left = pairing
            self._pairing_code = str(code)
            self._pairing_deadline = time.monotonic() + float(left)
        else:
            self._pairing_code = ""
        self._show_pairing()
        tailnet = state.get("tailscale")
        owner = ""
        if tailnet is not None and getattr(tailnet, "running", False):
            owner = getattr(tailnet, "owner", "")
        if not running:
            note = "Start sharing to pair a computer."
        elif owner and state.get("tailscale_trust"):
            note = (f"Computers signed in to Tailscale as {owner} can pair by picking "
                    "this one from their tailnet, without a code.")
        else:
            note = ("On the other computer, open Settings → Remote engine and pick this one; "
                    "you're asked here to allow it. Or enter the code shown here.")
        self.pair_note.setText(note)
        self.pair_button.setEnabled(running)
        # A code only works while sharing; the note says so instead.
        self.pair_button.setVisible(running and not self._pairing_code)
        self._sync_pairing_form()

    def _show_pairing(self) -> None:
        left = self._pairing_deadline - time.monotonic()
        if not self._pairing_code or left <= 0:
            had_code = bool(self._pairing_code)
            self._pairing_code = ""
            self.pairing_box.hide()
            self.pair_button.show()
            self._countdown.stop()
            if had_code:
                self._schedule("all")  # Expired: the host closed it too.
                self._sync_pairing_form()
            return
        code = self._pairing_code
        self.pairing_code.setText(f"{code[:3]} {code[3:]}")
        minutes, seconds = divmod(int(left), 60)
        self.pairing_expiry.setText(
            f"Enter this code on the other computer. Expires in {minutes}:{seconds:02d}."
        )
        self.pairing_box.show()
        self.pair_button.hide()
        if not self._countdown.isActive():
            self._countdown.start()

    def _tick_pairing(self) -> None:
        self._show_pairing()

    def _open_pairing(self) -> None:
        if self._service is not None:
            self._service.open_pairing()
            self.refresh()

    def _cancel_pairing(self) -> None:
        if self._service is not None:
            self._service.cancel_pairing()
            self.refresh()

    def _device_records(self, device_id: str) -> dict:
        try:
            return self._service.records_summary(device_id) or {}
        except Exception:
            logger.debug("Could not count a paired computer's records", exc_info=True)
            return {}

    def _render_devices(self, state: dict) -> None:
        _clear_layout(self._devices_layout)
        self._device_rows = {}
        devices = list(state.get("devices") or [])
        self.devices_card.set_badge(str(len(devices)) if devices else "")
        if not devices:
            empty = _muted("No computers are paired yet.")
            self._devices_layout.addWidget(empty)
            return
        for device in devices:
            device_id = str(device.get("id") or "")
            row = QFrame()
            row.setObjectName("hostDeviceRow")
            layout = QHBoxLayout(row)
            layout.setContentsMargins(12, 8, 12, 8)
            layout.setSpacing(10)
            text = QVBoxLayout()
            text.setContentsMargins(0, 0, 0, 0)
            text.setSpacing(1)
            name = ElidingLabel(str(device.get("name") or "Unnamed computer"))
            name.setObjectName("hostDeviceName")
            text.addWidget(name)
            details = []
            paired = _paired_on(device.get("paired_at", ""))
            if paired:
                over = " over Tailscale" if device.get("via") == "tailscale" else ""
                details.append(f"Paired {paired}{over}")
            # Counted even while keeping records is off: what's kept stays.
            stored = self._stored_phrase(self._device_records(device_id)) if device_id else ""
            if stored:
                details.append(f"keeps {stored} here")
            detail = ElidingLabel(" · ".join(details))
            detail.setObjectName("hostDeviceDetail")
            detail.setVisible(bool(details))
            text.addWidget(detail)
            layout.addLayout(text, 1)
            status = QLabel("")
            status.setObjectName("hostDeviceStatus")
            layout.addWidget(status, 0, Qt.AlignmentFlag.AlignVCenter)
            self._devices_layout.addWidget(row)
            self._device_rows[device_id] = (row, status, device)
        self._update_device_status()

    @staticmethod
    def _stored_phrase(stored: dict) -> str:
        from ui_qt.dialogs.settings_remote import _stored_phrase

        return _stored_phrase(stored)

    def _update_device_status(self) -> None:
        connected = {str(c.get("device_id") or "") for c in self._clients}
        now = time.time()
        for device_id, (_row, status, device) in self._device_rows.items():
            if device_id in connected:
                status.setText("Connected")
                set_style_property(status, "connected", True)
                continue
            set_style_property(status, "connected", False)
            seen = _iso_ago(device.get("last_seen", ""), now)
            status.setText(f"Seen {seen}" if seen else "")

    # ---- engine ----

    def _refresh_engine(self) -> None:
        self._engine = self._service.engine_state() or {}
        if self._switching is not None:
            _label, family, model = self._switching
            if (self._engine.get("family"), self._engine.get("model")) == (family, model) \
                    and self._engine.get("available") and not self._engine_busy:
                self._switching = None
        self._render_engine()

    def _render_engine(self) -> None:
        engine = self._engine
        label = str(engine.get("label") or "")
        available = bool(engine.get("available"))
        self.engine_name.setText(label or "No local engine selected")
        if available:
            self.engine_dot.set_status(EngineStatus.READY)
        else:
            self.engine_dot.set_status(EngineStatus.ATTENTION if label or engine else EngineStatus.UNKNOWN)
        self.engine_dot.set_busy(self._engine_busy)
        details = []
        if engine.get("device"):
            device = f"On {_device_label(engine['device'])}"
            if engine.get("compute_type"):
                device += f" ({engine['compute_type']})"
            details.append(device)
        if label:
            details.append("live preview supported" if engine.get("streaming") else "no live preview")
        if self._switching is not None:
            details = [f"Switching to {self._switching[0]}…"]
        elif self._engine_busy:
            details = ["Loading…"]
        self.engine_detail.setText(" · ".join(details))
        self.engine_detail.setVisible(bool(details))
        status = ""
        if self._engine_error:
            status = self._engine_error
        elif not available and not self._engine_busy and self._switching is None:
            status = str(engine.get("status") or "")
        self.engine_status.setText(status)
        self.engine_status.setVisible(bool(status))
        self._sync_model_combo()

    def _load_models(self) -> None:
        service = self._service
        if service is None:
            return
        self._models_token = token = next(_tokens)
        # Bound here: the listing must not reach back into the page.
        loaded = _page_relay().models_loaded

        def work():
            try:
                models = service.host_models()
            except Exception:
                logger.warning("Could not list this computer's ready models", exc_info=True)
                models = []
            loaded.emit(token, list(models or []))

        self.run_in_background(work)

    def _on_models_loaded(self, token: int, models) -> None:
        if token != self._models_token:
            return  # A newer listing is on its way.
        self._models = list(models)
        self._sync_model_combo()

    def _on_host_stats_recorded(self) -> None:
        if self.isVisible():
            self._schedule("history_stats")

    def _load_host_stats(self) -> None:
        self._host_stats_token = token = next(_tokens)
        relay = _page_relay()
        day_loaded, loaded = relay.host_day_loaded, relay.host_stats_loaded

        def read(name: str):
            try:
                from services.storage import host_stats

                return getattr(host_stats, name)()
            except Exception:
                logger.debug("Could not read the saved host stats (%s)", name, exc_info=True)
                return None

        def work():
            # Today first: it is a short read, and the tiles wait on it.
            day_loaded.emit(token, read("load_day"))
            loaded.emit(token, read("load_summary"))

        self.run_in_background(work)

    def _on_host_day_loaded(self, token: int, day) -> None:
        if token != self._host_stats_token or day is None:
            return  # A read that failed leaves what was counted before.
        self._day = day
        if self._service is None:
            return
        now = time.time()
        running = bool((self._state or {}).get("running"))
        self._render_stats(self._grouped, running, now)
        self._render_clients(self._grouped, self._activity, now, running)
        self._render_computers()

    def _on_host_stats_loaded(self, token: int, summary) -> None:
        if token != self._host_stats_token:
            return
        self._host_stats_summary = summary
        self._render_host_history_strip()

    def _render_host_history_strip(self) -> None:
        summary = self._host_stats_summary
        if summary is None or not getattr(summary, "entries", 0):
            self.history_summary_label.setText(
                "Host stats stay saved across restarts — open Stats for charts and per-client breakdowns."
            )
            return
        week = summary.period("week")
        if week.requests > 0:
            prefix = "Last 7 days"
            words, reqs, audio_s = week.words, week.requests, week.audio_seconds
        else:
            prefix = "All time"
            words = summary.words_all_time
            reqs = summary.requests_all_time
            audio_s = summary.audio_seconds_all_time
        parts = []
        if words:
            parts.append(f"{words:,} {'word' if words == 1 else 'words'}")
        parts.append(f"{reqs:,} {'request' if reqs == 1 else 'requests'} served")
        if audio_s >= 1.0:
            parts.append(f"{_span(audio_s)} of audio")
        if summary.client_count:
            parts.append(_count(summary.client_count, "computer", "computers"))
        self.history_summary_label.setText(f"{prefix}: " + " · ".join(parts))

    def _sync_model_combo(self) -> None:
        combo = self.model_combo
        engine = self._engine
        current = (engine.get("family"), engine.get("model"))
        models = self._models
        blocked = combo.blockSignals(True)
        combo.clear()
        selected = -1
        for entry in models or []:
            combo.addItem(str(entry.get("label") or entry.get("model")),
                          (entry.get("family"), entry.get("model")))
            if (entry.get("family"), entry.get("model")) == current:
                selected = combo.count() - 1
        if selected < 0:
            if models is None:
                placeholder = "Looking for models…"
            elif not models:
                placeholder = "No models are ready"
            else:
                placeholder = "Choose a model to serve"
            combo.insertItem(0, placeholder, None)
            selected = 0
        combo.setCurrentIndex(selected)
        combo.blockSignals(blocked)
        ready = bool(models)
        combo.setEnabled(ready and not self._engine_busy and self._switching is None)
        if models is not None and not models:
            self.engine_hint.setText("Download a speech model and its runtime here first.")
        elif ready:
            self.engine_hint.setText(
                "Paired computers use this model, and can switch to any of these themselves."
            )
        else:
            self.engine_hint.setText("")
        self._sync_engine_hint()
        self.models_link.setVisible(models is not None and not models)

    def _sync_engine_hint(self) -> None:
        # The signal flow and the map are short of room, and the picker's
        # tooltip says the same. Having nothing to serve is still said in the open.
        tucked = bool(self._models) and self._mode in ("flow", "map")
        self.engine_hint.setVisible(bool(self.engine_hint.text()) and not tucked)

    def _on_model_activated(self, index: int) -> None:
        data = self.model_combo.itemData(index)
        if not data:
            return
        family, model = data
        engine = self._engine
        if (engine.get("family"), engine.get("model")) == (family, model) and engine.get("available"):
            return
        self._switching = (self.model_combo.itemText(index), family, model)
        self._engine_error = ""
        self._render_engine()
        self.model_requested.emit(family, model)

    # ---- MCP: agents on this computer searching what it keeps ----

    def _refresh_mcp(self) -> None:
        server = self._mcp
        if server is None:
            self.mcp_copy_prompt.setEnabled(False)
            self.mcp_copy_token.setEnabled(False)
            return
        try:
            status = server.status()
        except Exception:
            logger.debug("Could not read the MCP server's status", exc_info=True)
            self.mcp_copy_prompt.setEnabled(False)
            self.mcp_copy_token.setEnabled(False)
            return
        state = getattr(status, "state", "stopped")
        remote_url = getattr(status, "remote_url", "")
        self.mcp_copy_prompt.setEnabled(state == "running")
        self.mcp_copy_token.setEnabled(state == "running")
        reach = "Agents on this computer and over Tailscale" if remote_url else "Agents on this computer"
        intro = (reach + ", such as Claude Code or Cursor, can search "
                 "the dictations and meetings saved here. Choose permissions for title "
                 "and settings changes in Settings → MCP.")
        if (self._state or {}).get("keep_records"):
            intro += " That includes the records paired computers keep here."
        self.mcp_intro.setText(intro)
        detail = self._mcp_notice
        if state == "running":
            text, dot = f"Running at {remote_url or status.url}", EngineStatus.READY
            if not remote_url:
                detail = detail or (
                    "For an agent on another computer, "
                    "enable Allow agents over Tailscale in Settings → MCP."
                )
        elif state == "starting":
            text, dot = "Starting…", EngineStatus.UNKNOWN
        elif state == "stopping":
            text, dot = "Stopping…", EngineStatus.UNKNOWN
        elif state == "error":
            text, dot = "Couldn't start", EngineStatus.ATTENTION
            detail = detail or str(getattr(status, "message", "") or "")
        else:
            text, dot = "Off", EngineStatus.UNKNOWN
        self.mcp_dot.set_status(dot)
        self.mcp_dot.set_busy(state in ("starting", "stopping"))
        self.mcp_detail.setText(detail)
        if self._mcp_compact:
            # The short form: the address and what the card is for are a
            # tooltip, and only something gone wrong is spelled out.
            self.mcp_status.setText("Running" if state == "running" else text)
            tip = "\n\n".join(part for part in (text, detail, intro) if part)
            for widget in (self.mcp_status, self.mcp_name):
                widget.setToolTip(tip)
            self.mcp_detail.setVisible(bool(detail) and (state == "error" or bool(self._mcp_notice)))
        else:
            self.mcp_status.setText(text)
            self.mcp_status.setToolTip("")
            self.mcp_detail.setVisible(bool(detail))
        self.mcp_button.setText({"error": "Try again", "stopped": "Turn on"}.get(state, "Turn off"))
        self.mcp_button.setEnabled(state != "stopping")

    def _copy_mcp_access_token(self) -> None:
        server = self._mcp
        if server is None:
            return
        try:
            status = server.status()
            token = server.token() if status.state == "running" else ""
        except Exception:
            logger.warning("Could not read the MCP access token", exc_info=True)
            self.mcp_copy_token.setEnabled(False)
            return
        if not token:
            self._refresh_mcp()
            return
        QApplication.clipboard().setText(token)
        self.mcp_copy_token.setText("Copied")
        self._mcp_token_copy_feedback_timer.start()

    def _copy_mcp_agent_prompt(self) -> None:
        server = self._mcp
        if server is None:
            return
        try:
            status = server.status()
            token = server.token() if status.state == "running" else ""
        except Exception:
            logger.warning("Could not read the MCP server's status", exc_info=True)
            self.mcp_copy_prompt.setEnabled(False)
            return
        if status.state != "running":
            self._refresh_mcp()
            return
        from services.agent_mcp.setup import agent_prompt

        url = getattr(status, "remote_url", "") or status.url
        QApplication.clipboard().setText(agent_prompt(url, token=token))
        self.mcp_copy_prompt.setText("Copied")
        self._mcp_copy_feedback_timer.start()

    def _toggle_mcp(self) -> None:
        server = self._mcp
        if server is None:
            return
        try:
            turn_on = server.status().state in ("stopped", "error")
        except Exception:
            logger.warning("Could not read the MCP server's status", exc_info=True)
            return
        try:
            # The same setting Settings → MCP saves; the server starts with
            # the app while it is on.
            settings_manager.save_setting(SettingsKey.MCP_ENABLED, turn_on)
        except Exception:
            logger.warning("Could not save the MCP setting", exc_info=True)
            self._mcp_notice = "Couldn't save the MCP setting. Try again."
        else:
            self._mcp_notice = ""
            if turn_on:
                # Starts on the saved port, as at launch.
                server.restore(settings_manager)
            else:
                server.stop()
        self._refresh_mcp()

    # ---- live: who is connected, and what they asked for ----

    def _refresh_live(self) -> None:
        clients = list(self._service.connected_clients() or [])
        activity = self._service.host_activity(MAX_EVENTS) or empty_snapshot()
        self._clients = clients
        grouped = self._grouped = group_clients(clients)
        self._activity = activity
        now = time.time()
        running = bool((self._state or {}).get("running"))
        if self._day is not None and self._day.day != date.today():
            self._schedule("history_stats")  # Midnight passed: count the new day.
        self._render_stats(grouped, running, now)
        self._render_clients(grouped, activity, now, running)
        self._render_activity(activity)
        self._update_device_status()
        self._render_computers()
        self.beacon.set_busy(any(c["busy"] for c in grouped))
        transcriptions = int(activity.get("transcriptions") or 0)
        if self._seen_transcriptions is not None and transcriptions > self._seen_transcriptions:
            self.beacon.ripple()
            self.flow_stage.pulse()
            self.map.pulse(self._last_served())
        self._seen_transcriptions = transcriptions

    def _last_served(self) -> str:
        """The paired computer the newest transcription went back to, by id."""
        name = next((event.get("name") for event in self._activity.get("events") or []
                     if event.get("kind") == "transcribed"), None)
        devices = self._activity.get("devices") or {}
        return next((device_id for device_id, device in devices.items()
                     if device.get("name") == name), "")

    def _computers(self) -> List[dict]:
        """Every paired computer as the looks draw it (see host_views)."""
        state = self._state or {}
        now = time.time()
        served = self._day.computers if self._day is not None else {}
        connected = {client["device_id"]: client for client in self._grouped}
        computers = []
        for device in state.get("devices") or []:
            device_id = str(device.get("id") or "")
            computers.append(self._computer(device_id, device, connected.pop(device_id, None),
                                            served.get(device_id), now))
        for device_id, client in connected.items():
            # Connected but not in the list read last; it is on its way there.
            computers.append(self._computer(device_id, {}, client, served.get(device_id), now))
        return computers

    @staticmethod
    def _computer(device_id: str, device: dict, client: Optional[dict],
                  day, now: float) -> dict:
        """``day`` is the computer's ``ComputerDay``, or None with nothing today."""
        name = str((client or {}).get("name") or device.get("name") or "Unnamed computer")
        count = day.transcriptions if day is not None else 0
        asked = (f"{_count(count, 'transcription', 'transcriptions')} · "
                 f"{_span(day.audio_seconds)} of audio today") if count else ""
        if client is None:
            seen = _iso_ago(device.get("last_seen", ""), now)
            paired = _paired_on(device.get("paired_at", ""))
            over = " over Tailscale" if device.get("via") == "tailscale" else ""
            return {
                "id": device_id, "name": name, "state": "offline",
                "line": f"Not connected · seen {seen}" if seen else "Not connected",
                "detail": f"Paired {paired}{over}" if paired else "",
                "ring": "tailscale" if device.get("via") == "tailscale" else "lan",
                "tip": asked,
            }
        address = client["address"]
        on_tailnet = tailscale.is_tailscale_address(address)
        if client["busy"]:
            line = "Transcribing…"
        else:
            since = client["since"]
            line = (f"Connected for {_span(now - since)}" if since and now - since >= 60
                    else ("Just connected" if since else "Connected"))
        detail = f"Tailscale · {address}" if on_tailnet and address else address
        if asked and not client["busy"]:
            detail = f"{_count(count, 'transcription', 'transcriptions')} · {detail}" if detail \
                else _count(count, "transcription", "transcriptions")
        return {
            "id": device_id, "name": name,
            "state": "busy" if client["busy"] else "connected",
            "line": line, "detail": detail,
            "ring": "tailscale" if on_tailnet else "lan",
            "tip": asked or "Nothing transcribed today",
        }

    def _render_computers(self) -> None:
        """The signal flow's nodes and the constellation, from what was read last."""
        state = self._state or {}
        computers = self._computers() if self._service is not None else []
        tailnet = state.get("tailscale")
        self.map.set_scene(
            str(state.get("host_name") or "This computer"),
            str(self.hero.property("state") or "off"),
            computers,
            tailnet is not None and bool(getattr(tailnet, "running", False)),
        )
        order = {"busy": 0, "connected": 1, "offline": 2}
        listed = sorted(computers, key=lambda c: (order[c["state"]], c["name"].lower()))
        shown, rest = listed[:MAX_NODES], listed[MAX_NODES:]
        seen = set()
        for index, computer in enumerate(shown):
            key = computer["id"]
            seen.add(key)
            node = self._nodes.get(key)
            if node is None:
                node = self._nodes[key] = ComputerNode()
            if self._nodes_layout.indexOf(node) != index:
                self._nodes_layout.insertWidget(index, node)
                node.show()
            node.show_computer(computer)
        for key in list(self._nodes):
            if key not in seen:
                node = self._nodes.pop(key)
                self._nodes_layout.removeWidget(node)
                node.hide()
                node.deleteLater()
        here = sum(1 for computer in computers if computer["state"] != "offline")
        self.nodes_caption.setText(
            f"Paired computers · {here} of {len(computers)} connected" if computers
            else "Paired computers"
        )
        if rest:
            away = all(computer["state"] == "offline" for computer in rest)
            self.nodes_more.setText(
                f"and {len(rest)} more" + (", not connected" if away else "")
                + ". Manage them in Settings."
            )
        elif not computers:
            self.nodes_more.setText("No computers are paired yet.")
        self.nodes_more.setVisible(bool(rest) or not computers)
        busy = [computer["name"] for computer in computers if computer["state"] == "busy"]
        running = bool(state.get("running"))
        self.decode_meter.set_activity(
            busy if running else (), "Waiting for audio" if running else "Sharing is off")
        self.stat_connected.set_note(
            f"Transcribing for {busy[0] if len(busy) == 1 else _count(len(busy), 'computer', 'computers')}"
            if busy and running else ""
        )
        self._sync_wires()

    def _sync_wires(self) -> None:
        if self._mode != "flow":
            self.flow_stage.clear_wires()
            return
        nodes = [self._nodes_layout.itemAt(index).widget()
                 for index in range(self._nodes_layout.count())]
        self.flow_stage.set_wires(
            [(node, node.state) for node in nodes if isinstance(node, ComputerNode)],
            self.engine_card,
            (self.stat_transcriptions, self.stat_speed, self.stat_audio),
            bool((self._state or {}).get("running")),
        )

    def _render_stats(self, grouped: List[dict], running: bool, now: float) -> None:
        count = len(grouped)
        if count:
            names = ", ".join(c["name"] for c in grouped)
            self.stat_connected.set(str(count), names)
        else:
            self.stat_connected.set("0", "none right now" if running else "sharing is off")
        day = self._day
        if day is None:
            return  # Not read yet: a dash says so, where a zero would be a count.
        transcriptions = day.transcriptions
        self.stat_transcriptions.set(
            str(transcriptions), f"today · {day.failed} failed" if day.failed else "today")
        audio_s, host_s = day.audio_seconds, day.host_seconds
        if transcriptions:
            self.stat_audio.set(_span(audio_s), f"about {_span(audio_s / transcriptions)} each")
            average = host_s / transcriptions
            self.stat_speed.set(_speed(audio_s, host_s), f"{_quick(average)} per request")
            self.stat_speed.value.setToolTip(
                f"Each second of decoding here covered {_speed(audio_s, host_s).rstrip('×')} "
                "seconds of audio."
            )
        else:
            self.stat_audio.set("0 s", "")
            self.stat_speed.set("—", "no requests today")
            self.stat_speed.value.setToolTip("")
        self.session_bars.set_values(day.per_quarter_hour(now) if transcriptions else ())
        self.speed_line.set_values(day.speeds(SPEED_POINTS))

    def _render_clients(self, grouped: List[dict], activity: dict, now: float, running: bool) -> None:
        devices = activity.get("devices") or {}
        computers = self._day.computers if self._day is not None else {}
        seen = set()
        for index, client in enumerate(grouped):
            key = client["device_id"]
            seen.add(key)
            row = self._client_rows.get(key)
            if row is None:
                row = self._client_rows[key] = _ClientRow()
            if self._clients_layout.indexOf(row) != index:
                self._clients_layout.insertWidget(index, row)
            replies = int((devices.get(key) or {}).get("transcriptions") or 0)
            row.show_client(client, computers.get(key), replies, now)
        for key in list(self._client_rows):
            if key not in seen:
                row = self._client_rows.pop(key)
                self._clients_layout.removeWidget(row)
                row.hide()
                row.deleteLater()
        self.clients_card.set_badge(str(len(grouped)) if grouped else "")
        if grouped:
            self.clients_empty.hide()
        else:
            self.clients_empty.setText(
                "No computers are connected right now. Paired computers connect "
                "when they dictate or record a meeting with this engine."
                if running else "Nobody can connect while sharing is off."
            )
            self.clients_empty.show()

    def _render_activity(self, activity: dict) -> None:
        key = (float(activity.get("since") or 0.0), int(activity.get("serial") or 0))
        if key == self._seen_activity:
            return
        first = self._seen_activity is None
        last_seen = self._seen_activity[1] if self._seen_activity else 0
        self._seen_activity = key
        _clear_layout(self._activity_layout)
        events = list(activity.get("events") or [])[:ACTIVITY_ROWS]
        for event in events:
            fresh = not first and int(event.get("serial") or 0) > last_seen
            self._activity_layout.addWidget(_EventRow(event, fresh))
        self.activity_empty.setVisible(not events)
        self._show_activity_rows()

    def _show_activity_rows(self) -> None:
        """As many of the lines kept as the arrangement has room for."""
        shown = _ACTIVITY_SHOWN.get(self._mode, ACTIVITY_ROWS)
        for index in range(self._activity_layout.count()):
            row = self._activity_layout.itemAt(index).widget()
            if row is not None:
                row.setVisible(index < shown)

    # ---- what paired computers keep here ----

    def _load_storage(self) -> None:
        service = self._service
        if service is None or self._mode not in ("flow", "deck"):
            return  # Only those two show it; measuring walks the folders.
        self._storage_token = token = next(_tokens)
        loaded = _page_relay().storage_loaded

        def work():
            try:
                from services.storage import host_stats

                telemetry = host_stats.load_live_telemetry(service)
            except Exception:
                logger.debug("Could not measure what paired computers keep here", exc_info=True)
                telemetry = None
            loaded.emit(token, telemetry)

        self.run_in_background(work)

    def _on_storage_loaded(self, token: int, telemetry) -> None:
        if token == self._storage_token:
            self._render_storage(telemetry)

    def _render_storage(self, telemetry) -> None:
        if telemetry is None:
            self.storage_value.setText("—")
            self.storage_bar.hide()
            self.storage_card.setToolTip("")
            return
        from services.cleanup.format_utils import format_size_bytes

        used = int(telemetry.client_records_bytes or 0)
        quota = int(telemetry.host_quota_bytes or 0)
        free = int(telemetry.usable_free_bytes or 0)
        if quota > 0:
            text = f"{format_size_bytes(used)} of {format_size_bytes(quota)}"
        elif free > 0:
            text = f"{format_size_bytes(used)} · {format_size_bytes(free)} free"
        else:
            text = format_size_bytes(used)
        self.storage_value.setText(text)
        self.storage_bar.tone = "warning" if telemetry.low_space_warning else "purple"
        ratio = telemetry.host_quota_ratio
        self.storage_bar.set_fraction(ratio if ratio is not None else (used / quota if quota else 0.0))
        self.storage_bar.setVisible(quota > 0)
        records = int(telemetry.total_client_records or 0)
        self.storage_card.setToolTip(
            f"{_count(records, 'record', 'records')} from paired computers"
            + (". This computer is low on disk space." if telemetry.low_space_warning else "")
        )
