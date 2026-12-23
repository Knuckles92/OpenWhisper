"""Cleanup profiles as tiles: select one for Start, or drop audio on it."""
from __future__ import annotations

import re
from typing import NamedTuple

from PyQt6.QtCore import (
    QEasingCurve,
    QEvent,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    pyqtSignal,
)
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QTextLayout, QTextOption
from PyQt6.QtWidgets import QAbstractButton, QSizePolicy, QWidget

from services.cleanup.cleanup_profiles import STARTER_PROFILES, CleanupProfile
from ui_qt.utils.font_scale import scaled_font
from ui_qt.utils.icons import tinted_pixmap
from ui_qt.utils.palette import current_palette, token_color
from ui_qt.widgets.studio import scaled
from ui_qt.widgets.upload_file_tab import audio_paths_from_mime

TILE_HEIGHT = 124
TILE_RADIUS = 12
_PAD = 16
#: How much of a tint shows over what is under it: a tile, one under the
#: pointer, and the stage once a tile has filled it.
TINT_REST = 0.18
TINT_HOVER = 0.28
GROW_MS = 340


class Tint(NamedTuple):
    """One tile colour, as palette tokens; ``name`` is what the stylesheet selects on."""

    name: str
    fill: str
    ink: str


#: The colours a profile can have. Coral is left out: it means "recording".
TINTS = (
    Tint("blue", "accent-rgb", "accent-soft"),
    Tint("purple", "purple-rgb", "purple-text"),
    Tint("amber", "warning-rgb", "warning-text"),
    Tint("teal", "accent-cyan-rgb", "accent-cyan"),
    Tint("green", "success-rgb", "success-text"),
)
#: Colour of a tile and its stage when they stand for no profile.
PLAIN = Tint("", "overlay-rgb", "text-secondary")

#: The icons a profile can have, by the name it is saved under.
ICONS = {
    "wand": "wand-purple.svg",
    "mail": "mail-blue.svg",
    "message": "message-purple.svg",
    "send": "send-purple.svg",
    "bug": "bug-amber.svg",
    "check": "check-green.svg",
    "list": "list-blue.svg",
    "notes": "notes-blue.svg",
    "file": "file-text-blue.svg",
    "book": "book-blue.svg",
    "pencil": "pencil-gray.svg",
    "typography": "typography-blue.svg",
    "terminal": "terminal-green.svg",
    "bolt": "bolt-green.svg",
    "users": "users-blue.svg",
    "world": "world-blue.svg",
    "chart": "chart-gray.svg",
    "star": "star-gray.svg",
}

#: Words in a profile's name, and the icon they suggest; the first match wins.
_ICONS = (
    (r"e-?mails?|mail|letter|reply|newsletter", "mail-blue.svg"),
    (r"bugs?|tickets?|issues?|support|incident", "bug-amber.svg"),
    (r"code|commits?|prompts?|terminal|commands?|pr|dev", "terminal-green.svg"),
    (r"chat|messages?|slack|teams?|discord|texts?|sms|dm|comments?", "message-purple.svg"),
    (r"to-?dos?|tasks?|check-?list|actions?", "check-green.svg"),
    (r"notes?|bullets?|lists?|outline|agenda|minutes|summary|standup", "list-blue.svg"),
    (r"docs?|document|report|article|blog|post|spec|proposal", "file-text-blue.svg"),
    (r"journal|diary|story|book", "book-blue.svg"),
    (r"status|updates?|progress", "chart-gray.svg"),
    (r"translat\w*|english|spanish|french|german|japanese|portuguese", "world-blue.svg"),
)

_BOILERPLATE = re.compile(
    r"^(?:please\s+)?(?:turn|format|rewrite|write|convert|make)\s+(?:the|this|my)\s+"
    r"(?:dictation|text|transcript|words)\s+(?:as|into|to)\s+", re.IGNORECASE)


def profile_icon(name: str) -> str:
    """The icon file a profile called ``name`` gets when none was picked for it."""
    for words, icon in _ICONS:
        if re.search(rf"(?<![a-z])(?:{words})(?![a-z])", name, re.IGNORECASE):
            return icon
    return "wand-purple.svg"


class Look(NamedTuple):
    """How a profile's tile, stage and history rows are drawn."""

    tint: Tint
    icon: str


def profile_look(profile: CleanupProfile, place: int) -> Look:
    """The look picked for ``profile``, or the one its place in the list and its name give."""
    tint = next((t for t in TINTS if t.name == profile.color), TINTS[place % len(TINTS)])
    return Look(tint, ICONS.get(profile.icon) or profile_icon(profile.name))


_STARTER_SUMMARIES = {
    "support-ticket": "Creates a ticket with a title and steps to reproduce.",
    "email": "Writes a professional email with a subject line.",
}


def profile_summary(instructions: str) -> str:
    """Use the compact starter copy only until its instructions are edited."""
    for starter in STARTER_PROFILES:
        if instructions == starter.instructions and starter.id in _STARTER_SUMMARIES:
            return _STARTER_SUMMARIES[starter.id]
    text = " ".join(instructions.split())
    text = _BOILERPLATE.sub("", text)
    text = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0].rstrip(".")
    return text[:1].upper() + text[1:]


def blend(tint: Tint, amount: float, under: str = "bg") -> QColor:
    """``tint`` over the ``under`` surface, as the opaque colour it makes."""
    base, top = token_color(under), token_color(tint.fill)
    return QColor(*(round(b + (t - b) * amount) for b, t in (
        (base.red(), top.red()), (base.green(), top.green()), (base.blue(), top.blue()))))


class Tile(QAbstractButton):
    """What the tiles share: size, icon, name and up to two lines under it."""

    def __init__(self, title: str, summary: str, icon: str, parent=None):
        super().__init__(parent)
        self.setText(title)
        self.summary = summary
        self.icon_file = icon
        self.tint = PLAIN
        #: At 100% type.
        self.tile_height = TILE_HEIGHT
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        return QSize(scaled(200), scaled(self.tile_height))

    def minimumSizeHint(self) -> QSize:
        return QSize(scaled(150), scaled(self.tile_height))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.updateGeometry()
            self.update()

    def _words_height(self) -> int:
        """How far down the name and summary may go."""
        return self.height()

    def _paint_words(self, painter: QPainter) -> None:
        pad, icon = scaled(_PAD), scaled(24)
        ink = token_color(self.tint.ink)
        painter.drawPixmap(
            QPointF(pad, pad), tinted_pixmap(self.icon_file, ink, icon, self.devicePixelRatioF()))
        width = self.width() - 2 * pad
        top = pad + icon + scaled(10)
        painter.setPen(token_color("text"))
        painter.setFont(scaled_font(11, QFont.Weight.DemiBold))
        metrics = painter.fontMetrics()
        painter.drawText(
            QRect(pad, top, width, metrics.height()), Qt.AlignmentFlag.AlignLeft,
            metrics.elidedText(self.text(), Qt.TextElideMode.ElideRight, width))
        top += metrics.height() + scaled(3)
        painter.setPen(token_color("text-tertiary" if current_palette().is_dark else "text-body"))
        painter.setFont(scaled_font(9))
        room = self._words_height() - top - scaled(8)
        lines = max(1, min(2, room // painter.fontMetrics().height()))
        self._paint_summary(painter, QRectF(pad, top, width, room), lines)

    def _paint_summary(self, painter: QPainter, box: QRectF, lines: int) -> None:
        metrics = painter.fontMetrics()
        layout = QTextLayout(self.summary, painter.font())
        layout.setTextOption(QTextOption(Qt.AlignmentFlag.AlignLeft))
        layout.beginLayout()
        for number in range(lines):
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(box.width())
            words = self.summary[line.textStart():]
            if number < lines - 1:
                words = words[:line.textLength()]
            painter.drawText(
                QPointF(box.x(), box.y() + number * metrics.height() + metrics.ascent()),
                metrics.elidedText(words.strip(), Qt.TextElideMode.ElideRight, int(box.width())))
        layout.endLayout()

    def _paint_focus(self, painter: QPainter, rect: QRectF) -> None:
        if self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color("accent-soft"), 2))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), TILE_RADIUS, TILE_RADIUS)

    def _paint_selection(self, painter: QPainter, *, centered: bool = False) -> None:
        """A single choice, distinguished by both a check and an outline."""
        size = scaled(18)
        y = (self.height() - size) / 2 if centered else scaled(_PAD)
        box = QRectF(self.width() - scaled(_PAD) - size, y, size, size)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if self.isChecked():
            accent = token_color("accent-soft")
            painter.setPen(QPen(accent, 2))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), TILE_RADIUS, TILE_RADIUS)
            painter.setBrush(accent)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(box)
            painter.drawPixmap(box.topLeft() + QPointF(scaled(2), scaled(2)), tinted_pixmap(
                "check-green.svg", token_color("bg"), scaled(14), self.devicePixelRatioF()))
        else:
            painter.setPen(QPen(token_color("text-secondary", 150), 1))
            painter.drawEllipse(box)


class PlainDictationTile(Tile):
    """The always-visible choice above Quick Record's cleanup profiles."""

    def __init__(self):
        super().__init__("Plain dictation", "Transcription only. No AI cleanup.", "waveform-blue.svg")
        self.tile_height = 66
        self.setCheckable(True)
        self.setAccessibleDescription(self.summary)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(blend(TINTS[0], TINT_HOVER if self.underMouse() else TINT_REST, "surface")
                         if self.isChecked() else token_color("surface-hover" if self.underMouse() else "surface"))
        painter.drawRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)
        painter.drawPixmap(QPointF(scaled(_PAD), (self.height() - scaled(24)) / 2),
                           tinted_pixmap(self.icon_file, token_color("accent-soft"), scaled(24),
                                         self.devicePixelRatioF()))
        left = scaled(_PAD + 36)
        width = self.width() - left - scaled(_PAD + 26)
        for words, title in ((self.text(), True), (self.summary, False)):
            painter.setFont(scaled_font(11, QFont.Weight.DemiBold) if title else scaled_font(9))
            painter.setPen(token_color("text" if title else "text-body"))
            box = QRect(left, 0 if title else self.height() // 2, width, self.height() // 2)
            painter.drawText(box, Qt.AlignmentFlag.AlignBottom if title else Qt.AlignmentFlag.AlignTop,
                             painter.fontMetrics().elidedText(words, Qt.TextElideMode.ElideRight, width))
        self._paint_selection(painter, centered=True)
        self._paint_focus(painter, rect)


class ProfileTile(Tile):
    """One profile, also used in the Settings library."""

    #: (audio paths in drop order, count of dropped items that were not audio)
    files_dropped = pyqtSignal(list, int)

    def __init__(self, profile: CleanupProfile, look: Look, shortcut: str = "", parent=None):
        super().__init__(profile.name, profile_summary(profile.instructions), look.icon, parent)
        self.profile = profile
        self.tint = look.tint
        self.shortcut = shortcut
        #: Start and the record shortcut use this profile.
        self.is_default = False
        self._dropping = False
        self.setAcceptDrops(True)
        self.setAccessibleName(profile.name)
        self.setAccessibleDescription(self.summary)
        self.setToolTip(f"Use {profile.name} for Start and the record shortcut\nRight-click for more")

    def set_default(self, default: bool) -> None:
        self.is_default = default
        if self.isCheckable():
            self.setChecked(default)
        self.update()

    def dragEnterEvent(self, event) -> None:
        paths, _skipped = audio_paths_from_mime(event.mimeData())
        if not paths or not self.isEnabled():
            event.ignore()
            return
        event.acceptProposedAction()
        self._dropping = True
        self.update()

    def dragLeaveEvent(self, event) -> None:
        self._dropping = False
        self.update()

    def dropEvent(self, event) -> None:
        self._dropping = False
        self.update()
        paths, skipped = audio_paths_from_mime(event.mimeData())
        if not paths or not self.isEnabled():
            event.ignore()
            return
        event.acceptProposedAction()
        self.files_dropped.emit(paths, skipped)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if not self.isEnabled():
            painter.setOpacity(0.5)
        rect = QRectF(self.rect())
        lit = self.isEnabled() and (self.underMouse() or self._dropping)
        fill = blend(self.tint, TINT_HOVER if lit else TINT_REST)
        if self.isDown():
            fill = blend(self.tint, TINT_HOVER + 0.08)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)
        if self._dropping:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color(self.tint.ink), 2))
            painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), TILE_RADIUS, TILE_RADIUS)
        self._paint_words(painter)
        if self.isCheckable():
            self._paint_selection(painter)
        self._paint_chip(painter)
        self._paint_focus(painter, rect)

    def _paint_chip(self, painter: QPainter) -> None:
        """Top right: the profile's own shortcut, or that Start uses it."""
        text = "Default" if self.is_default and not self.isCheckable() else self.shortcut
        if not text:
            return
        painter.setFont(scaled_font(8, QFont.Weight.DemiBold))
        metrics = painter.fontMetrics()
        edge = self.width() - scaled(_PAD) - (scaled(26) if self.isCheckable() else 0)
        room = edge - scaled(_PAD) - scaled(34)
        text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, room - scaled(14))
        width = metrics.horizontalAdvance(text) + scaled(14)
        chip = QRectF(edge - width, scaled(_PAD), width, scaled(21))
        painter.setPen(QPen(token_color("overlay-rgb", 46), 1))
        painter.setBrush(token_color("bg", 90) if current_palette().is_dark else token_color("surface", 170))
        painter.drawRoundedRect(chip, 5, 5)
        painter.setPen(token_color("text-body" if current_palette().is_dark else "text"))
        painter.drawText(chip, Qt.AlignmentFlag.AlignCenter, text)


class NewProfileTile(Tile):
    """The last tile: where a new profile is made."""

    def __init__(self, parent=None):
        super().__init__("New profile", "Say what you want back", "plus-blue.svg", parent)
        self.setAccessibleName("New profile")
        self.setToolTip("Describe a format of your own")

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        painter.setBrush(token_color("overlay-rgb", 14 if self.underMouse() else 0))
        painter.setPen(QPen(token_color("border-hover"), 1.2, Qt.PenStyle.DashLine))
        painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), TILE_RADIUS, TILE_RADIUS)
        self._paint_words(painter)
        self._paint_focus(painter, rect)


class TileGrowth(QWidget):
    """A clicked tile growing until it fills its parent, or ``end``; ``finished`` once it does."""

    finished = pyqtSignal()

    def __init__(self, stage: QWidget):
        super().__init__(stage)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._tint = PLAIN
        self._anim = QPropertyAnimation(self, b"geometry", self)
        self._anim.setDuration(GROW_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._anim.finished.connect(self._done)
        self.hide()

    @property
    def running(self) -> bool:
        return self._anim.state() == QPropertyAnimation.State.Running

    def start(self, start: QRect, tint: Tint, end: QRect | None = None) -> None:
        self._tint = tint
        self.setGeometry(start)
        self._anim.setStartValue(start)
        self._anim.setEndValue(end if end is not None else self.parentWidget().rect())
        self.show()
        self.raise_()
        self._anim.start()

    def stop(self) -> None:
        self._anim.stop()
        self.hide()

    def _done(self) -> None:
        self.hide()
        self.finished.emit()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(blend(self._tint, TINT_REST))
        painter.drawRoundedRect(QRectF(self.rect()), TILE_RADIUS + 2, TILE_RADIUS + 2)
