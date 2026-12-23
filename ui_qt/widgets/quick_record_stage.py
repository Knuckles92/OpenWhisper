"""What Quick Record's stage shows: the profile tiles, the recording, and its result."""
from __future__ import annotations

import itertools
import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from PyQt6.QtCore import QEvent, QObject, QRect, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QPainter, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from services.cleanup.cleanup_profiles import (
    STANDARD_CLEANUP,
    CleanupProfile,
    is_standard_cleanup,
)
from services.storage.history_calendar import local_wall_time
from ui_qt.utils.icons import tabler_icon, tinted_pixmap
from ui_qt.utils.loudness import level_to_height
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.live_dot import LiveDot
from ui_qt.widgets.profile_tile import (
    PLAIN,
    Look,
    PlainDictationTile,
    ProfileTile,
    Tint,
    profile_look,
)
from ui_qt.widgets.studio import scaled
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

#: A tile gets no narrower than this before the grid drops a column.
TILE_MIN_WIDTH = 186
TILE_COLUMNS = 3
RECENT_ROW_HEIGHT = 44
#: Recent recordings: what is read, and the fewest shown however little room there is.
RECENT_READ = 8
RECENT_MIN = 2


def text_label(text: str, name: str, *, wrap: bool = False) -> QLabel:
    label = WrappedLabel(text) if wrap else QLabel(text)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def eliding_label(name: str) -> ElidingLabel:
    """For text the user wrote, such as a profile's name: any length, one line."""
    label = ElidingLabel()
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def link_button(text: str) -> QPushButton:
    button = QPushButton(text)
    button.setObjectName("quickLink")
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return button


def icon_button(icon: str, name: str) -> QPushButton:
    button = QPushButton()
    button.setObjectName("transcriptCopyButton")
    button.setIcon(tabler_icon(icon))
    button.setIconSize(QSize(16, 16))
    button.setFixedSize(28, 28)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setAccessibleName(name)
    button.setToolTip(name)
    return button


class StagePane(QFrame):
    """One thing the stage shows, in the colour of the profile it belongs to."""

    def __init__(self):
        super().__init__()
        self.setObjectName("quickStagePane")
        self.tint = PLAIN

    def set_tint(self, tint: Tint) -> None:
        self.tint = tint
        set_style_property(self, "tint", tint.name)


class IconLabel(QLabel):
    """A bundled icon in a palette colour, redrawn when the theme or type size changes."""

    def __init__(self, size: int = 24):
        super().__init__()
        self.setObjectName("quickPlain")
        self._size = size
        self._file = ""
        self._token = "text-secondary"

    def set_icon(self, filename: str, token: str) -> None:
        self._file, self._token = filename, token
        self._draw()

    def _draw(self) -> None:
        if self._file:
            self.setPixmap(tinted_pixmap(
                self._file, token_color(self._token), scaled(self._size), self.devicePixelRatioF()))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self._draw()


class FitScroll(QScrollArea):
    """As tall as what it holds, and scrolling only once there is no room for that."""

    def __init__(self, content: QWidget):
        super().__init__()
        self.setObjectName("quickFitScroll")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.setWidget(content)
        content.installEventFilter(self)

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()
        return super().eventFilter(watched, event)

    def content_height(self) -> int:
        content = self.widget()
        layout = content.layout()
        if layout.hasHeightForWidth():
            return layout.totalHeightForWidth(max(1, self.viewport().width()))
        return content.sizeHint().height()

    def sizeHint(self) -> QSize:
        return QSize(self.widget().sizeHint().width(), self.content_height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, min(self.content_height(), scaled(120)))


# ---- idle: the tiles and the newest recordings ----


class _RecentRelay(QObject):
    """Carries a worker's recent recordings back to the UI thread: (token, entries)."""

    loaded = pyqtSignal(int, object)


_relay_instance: _RecentRelay | None = None
_tokens = itertools.count(1)


def _relay() -> _RecentRelay:
    # Made on first use, on the UI thread: a module-level QObject would live
    # on whichever thread imported this module.
    global _relay_instance
    if _relay_instance is None:
        _relay_instance = _RecentRelay()
    return _relay_instance


def read_recent() -> list:
    """The newest recordings on this computer that have words, newest first."""
    from services.storage.history_manager import history_manager

    # A few spare rows: failed recordings are kept too, without words.
    rows = history_manager.get_history(limit=RECENT_READ + 6)
    return [row for row in rows if (row.text or "").strip()][:RECENT_READ]


def when_text(timestamp, now: datetime | None = None) -> str:
    """``9:42 AM`` today, else ``Yesterday`` or the date."""
    then = local_wall_time(timestamp)
    if then is None:
        return ""
    today = (now or datetime.now()).date()
    if then.date() == today:
        return then.strftime("%I:%M %p").lstrip("0")
    if then.date() == today - timedelta(days=1):
        return "Yesterday"
    return f"{then:%b} {then.day}"


class RecentRow(QFrame):
    """One recording: click, Enter or Space opens it; the button copies its words."""

    opened = pyqtSignal(object)
    copied = pyqtSignal(object)

    def __init__(self, entry, tint: Tint, icon: str):
        super().__init__()
        self.entry = entry
        self.setObjectName("quickRecent")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 0, 6, 0)
        row.setSpacing(10)
        if icon:
            mark = IconLabel(18)
            mark.set_icon(icon, tint.ink)
            row.addWidget(mark)
        words = " ".join(entry.text.split())
        self.words = ElidingLabel(words[:300])
        self.words.setObjectName("quickRecentWords")
        self.words.setTextFormat(Qt.TextFormat.PlainText)
        self.words.setToolTip("")
        row.addWidget(self.words, 1)
        when = when_text(entry.timestamp)
        row.addWidget(text_label(when, "quickNote"))
        self.copy_button = icon_button("copy-gray.svg", "Copy")
        self.copy_button.clicked.connect(lambda: self.copied.emit(self))
        row.addWidget(self.copy_button)
        self.setAccessibleName(f"Open recording from {when}: {words[:80]}")
        self._feedback = QTimer(self)
        self._feedback.setSingleShot(True)
        self._feedback.setInterval(1500)
        self._feedback.timeout.connect(self._reset)

    def show_copied(self, succeeded: bool) -> None:
        self.copy_button.setIcon(tabler_icon("check-green.svg" if succeeded else "copy-gray.svg"))
        self.copy_button.setToolTip("Copied to clipboard" if succeeded else "Copy failed. Try again.")
        self._feedback.start()

    def _reset(self) -> None:
        self.copy_button.setIcon(tabler_icon("copy-gray.svg"))
        self.copy_button.setToolTip("Copy")

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
                event.position().toPoint()):
            self.opened.emit(self.entry)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.opened.emit(self.entry)
            return
        super().keyPressEvent(event)


class IdlePane(StagePane):
    """Nothing recording: pick what to make, or take a recent recording."""

    profile_clicked = pyqtSignal(str)
    #: (profile id, audio paths, dropped items that were not audio)
    files_dropped = pyqtSignal(str, list, int)
    manage_requested = pyqtSignal()
    #: Change this profile (its id); "" makes a new one.
    edit_requested = pyqtSignal(str)
    #: The profile Start and the record shortcut should use; "" is plain dictation.
    default_chosen = pyqtSignal(str)
    recent_opened = pyqtSignal(object)
    recent_copied = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.tiles: dict[str, ProfileTile] = {}
        self.recent_rows: list[RecentRow] = []
        self._profiles: tuple = ()
        self._standard_on = False
        self._columns = 0
        self._recent_token = 0

        body = self._body = QVBoxLayout(self)
        body.setContentsMargins(24, 20, 24, 16)
        body.setSpacing(0)

        self.notice = text_label("", "quickNotice", wrap=True)
        self.notice.setAccessibleName("Why the last recording has no text")
        self.notice.hide()
        body.addWidget(self.notice)

        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 14)
        heading.addWidget(text_label("What are you making?", "quickHeading"))
        heading.addStretch(1)
        self.manage_button = link_button("Edit profiles")
        self.manage_button.setToolTip("Change cleanup profiles and their recording shortcuts")
        self.manage_button.clicked.connect(self.manage_requested)
        heading.addWidget(self.manage_button)
        body.addLayout(heading)

        self.choices = QButtonGroup(self)
        self.plain_tile = PlainDictationTile()
        self.choices.addButton(self.plain_tile)
        self.plain_tile.clicked.connect(lambda: self.default_chosen.emit(""))
        body.addWidget(self.plain_tile)

        profiles = QHBoxLayout()
        profiles.setContentsMargins(0, 12, 0, 8)
        profiles.addWidget(text_label("AI cleanup profiles", "quickCardTitle"))
        profiles.addStretch(1)
        self.new_tile = link_button("+ New profile")
        self.new_tile.clicked.connect(lambda: self.edit_requested.emit(""))
        profiles.addWidget(self.new_tile)
        body.addLayout(profiles)

        host = QWidget()
        host.setObjectName("quickPlain")
        self._grid = QGridLayout(host)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(12)
        self.tile_scroll = FitScroll(host)
        # No stretch: Qt may shrink a stretched item under its size hint.
        body.addWidget(self.tile_scroll)

        self.recent_label = text_label("Recent", "quickSection")
        self.recent_label.setContentsMargins(0, 18, 0, 6)
        body.addWidget(self.recent_label)
        self.recent_empty = text_label(
            "Your recordings show up here, ready to copy.", "quickNote", wrap=True)
        body.addWidget(self.recent_empty)
        self._recent_layout = QVBoxLayout()
        self._recent_layout.setSpacing(0)
        body.addLayout(self._recent_layout)
        body.addStretch(1)
        _relay().loaded.connect(self._on_recent_loaded)

    # -- tiles

    def set_profiles(self, profiles, default_id: str, shortcuts: dict[str, str],
                     standard_on: bool = False) -> None:
        """Standard cleanup's tile, then one per profile, in order.

        ``shortcuts`` is what each one's key chip says. ``standard_on`` is
        whether Start goes back to standard cleanup without a chosen profile.
        """
        self._standard_on = standard_on
        wanted = tuple((profile, shortcuts.get(profile.id, "")) for profile in profiles)
        if wanted != self._profiles or not self._columns:
            self._profiles = wanted
            self._make_tiles()
        self.plain_tile.setChecked(not default_id)
        for tile in self.tiles.values():
            tile.set_default(tile.profile.id == default_id)

    def look_for(self, profile: CleanupProfile) -> Look:
        """How ``profile`` is drawn here, whether or not it still has a tile."""
        place = next((index for index, (each, _shortcut) in enumerate(self._profiles)
                      if each.id == profile.id), 0)
        return profile_look(profile, place)

    def _make_tiles(self) -> None:
        for tile in self.tiles.values():
            self.choices.removeButton(tile)
            tile.hide()
            tile.setParent(None)
            tile.deleteLater()
        self.tiles = {}
        # Standard cleanup stays out of ``_profiles``, whose order picks the colours.
        for profile, shortcut in ((STANDARD_CLEANUP, ""), *self._profiles):
            tile = ProfileTile(profile, self.look_for(profile), shortcut)
            tile.setCheckable(True)
            self.choices.addButton(tile)
            tile.clicked.connect(lambda _checked=False, pid=profile.id: self.default_chosen.emit(pid))
            tile.files_dropped.connect(
                lambda paths, skipped, pid=profile.id: self.files_dropped.emit(pid, paths, skipped))
            tile.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            tile.customContextMenuRequested.connect(
                lambda pos, source=tile: self._tile_menu(source).popup(source.mapToGlobal(pos)))
            self.tiles[profile.id] = tile
        self._columns = 0
        self._place_tiles()

    def go_back(self, profile_id: str) -> tuple[str, str]:
        """What undoes ``profile_id`` as Start's profile: its words, and the id to choose."""
        if self._standard_on and profile_id != STANDARD_CLEANUP.id:
            return f"Go back to {STANDARD_CLEANUP.name}", STANDARD_CLEANUP.id
        return "Go back to plain dictation", ""

    def _tile_menu(self, tile: ProfileTile):
        menu = context_menu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        if tile.is_default:
            words, before = self.go_back(tile.profile.id)
            menu.addAction(words).triggered.connect(lambda: self.default_chosen.emit(before))
        else:
            menu.addAction("Use for Start and the record shortcut").triggered.connect(
                lambda: self.default_chosen.emit(tile.profile.id))
        edit = "Cleanup settings…" if is_standard_cleanup(tile.profile) else "Edit this profile…"
        menu.addAction(edit).triggered.connect(
            lambda: self.edit_requested.emit(tile.profile.id))
        menu.addAction("Record once with this profile").triggered.connect(
            lambda: self.profile_clicked.emit(tile.profile.id))
        return menu

    def _place_tiles(self) -> None:
        margins = self._body.contentsMargins()
        width = self.width() - margins.left() - margins.right()
        columns = max(1, min(TILE_COLUMNS, (width + 12) // (scaled(TILE_MIN_WIDTH) + 12)))
        if columns == self._columns:
            return
        self._columns = columns
        while self._grid.count():
            self._grid.takeAt(0)
        for index, tile in enumerate(self.tiles.values()):
            self._grid.addWidget(tile, index // columns, index % columns)
        for column in range(TILE_COLUMNS):
            self._grid.setColumnStretch(column, 1 if column < columns else 0)

    def set_drops_enabled(self, enabled: bool) -> None:
        for tile in self.tiles.values():
            tile.setAcceptDrops(enabled)

    def tile_rect(self, profile_id: str) -> QRect | None:
        """Where a profile's tile is on this pane, or None when it is out of sight."""
        tile = self.tiles.get(profile_id)
        if tile is None or tile.visibleRegion().isEmpty():
            return None
        return QRect(tile.mapTo(self, tile.rect().topLeft()), tile.size())

    # -- why the last one failed

    def show_notice(self, text: str) -> None:
        self.notice.setText(text)
        self.notice.setVisible(bool(text))
        self._fit_recent()

    # -- recent recordings

    def load_recent(self) -> None:
        """Read the newest recordings off the UI thread, then show them."""
        self._recent_token = token = next(_tokens)
        loaded = _relay().loaded

        def load() -> None:
            try:
                entries = read_recent()
            except Exception:
                logger.warning("Could not read recent recordings", exc_info=True)
                entries = []
            loaded.emit(token, entries)

        threading.Thread(target=load, name="quick-recent-load", daemon=True).start()

    def _on_recent_loaded(self, token: int, entries) -> None:
        if token == self._recent_token:
            self.set_recent(entries)

    def set_recent(self, entries) -> None:
        for row in self.recent_rows:
            row.hide()
            row.setParent(None)
            row.deleteLater()
        self.recent_rows = []
        by_name = {profile.name: profile for profile, _shortcut in self._profiles}
        for entry in entries:
            # "Quick Record · Email" names the profile it was recorded with.
            _, _, name = (entry.source_name or "").partition("Quick Record · ")
            look = self.look_for(by_name[name]) if name in by_name else Look(PLAIN, "")
            row = RecentRow(entry, look.tint, look.icon)
            row.opened.connect(self.recent_opened)
            row.copied.connect(self.recent_copied)
            self._recent_layout.addWidget(row)
            self.recent_rows.append(row)
        self.recent_empty.setVisible(not self.recent_rows)
        self._fit_recent()

    def _fit_recent(self) -> None:
        """Show as many rows as the space under the tiles holds."""
        margins = self._body.contentsMargins()
        headers = sum(
            self._body.itemAt(i).sizeHint().height()
            for i in range(self._body.indexOf(self.notice) + 1, self._body.indexOf(self.tile_scroll))
        )
        used = (margins.top() + margins.bottom() + headers
                + self.tile_scroll.content_height() + self.recent_label.sizeHint().height())
        if self.notice.text():
            used += self.notice.heightForWidth(max(1, self.width() - margins.left() - margins.right()))
        height = scaled(RECENT_ROW_HEIGHT)
        room = max(RECENT_MIN, (self.height() - used) // height)
        for index, row in enumerate(self.recent_rows):
            row.setFixedHeight(height)
            row.setVisible(index < room)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_tiles()
        self._fit_recent()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and self._columns:
            # A new type size changes how many tiles and rows fit.
            self._place_tiles()
            self._fit_recent()


# ---- recording ----


class LevelStrip(QWidget):
    """The voice as bars, newest at the right. It moves only with the microphone."""

    TICK_MS = 60
    BAR = 3
    GAP = 3

    def __init__(self):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._levels: deque[float] = deque(maxlen=400)
        self._peak = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)

    def sizeHint(self) -> QSize:
        return QSize(scaled(240), scaled(44))

    def minimumSizeHint(self) -> QSize:
        return QSize(scaled(60), scaled(44))

    def start(self) -> None:
        self._levels.clear()
        self._peak = 0.0
        self._timer.start()
        self.update()

    def stop(self) -> None:
        self._timer.stop()

    @property
    def heights(self) -> list[float]:
        return list(self._levels)

    def hear(self, level: float) -> None:
        """Take the microphone's RMS level (0-1 of full scale)."""
        self._peak = max(self._peak, level_to_height(level))

    def _tick(self) -> None:
        self._levels.append(self._peak)
        # A meter's fall: the next bar starts from half, so syllables stay joined.
        self._peak *= 0.35
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        color = token_color("danger-text-soft")
        step = self.BAR + self.GAP
        count = max(1, self.width() // step)
        middle, tallest = self.height() / 2, self.height() - 4
        levels = list(self._levels)[-count:]
        for place in range(count):
            index = place - (count - len(levels))
            level = levels[index] if index >= 0 else 0.0
            # Older bars fade out toward the left edge.
            color.setAlphaF((0.25 + 0.75 * place / count) * (1.0 if index >= 0 else 0.35))
            painter.setBrush(color)
            tall = max(float(self.BAR), level * tallest)
            painter.drawRoundedRect(
                QRectF(place * step, middle - tall / 2, self.BAR, tall), self.BAR / 2, self.BAR / 2)


class LiveWords(QTextEdit):
    """Words as they are heard; the ones that may still change are dimmer."""

    def __init__(self):
        super().__init__()
        self.setObjectName("quickLiveWords")
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAccessibleName("Live preview")
        self._settled = ""
        self._draft = ""

    @property
    def words(self) -> str:
        return " ".join(part for part in (self._settled, self._draft) if part)

    def set_words(self, settled: str, draft: str) -> None:
        self._settled, self._draft = settled.strip(), draft.strip()
        self._write()

    def _write(self) -> None:
        self.clear()
        cursor = self.textCursor()
        for words, token in ((self._settled, "text"), (self._draft, "text-secondary")):
            if not words:
                continue
            style = QTextCharFormat()
            style.setForeground(token_color(token))
            cursor.insertText(words + " ", style)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.setTextCursor(cursor)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange and self.words:
            self._write()


class LivePane(StagePane):
    """A recording on the stage, and the moments after it while the words are made."""

    def __init__(self):
        super().__init__()
        body = QVBoxLayout(self)
        body.setContentsMargins(16, 16, 16, 16)
        body.setSpacing(14)

        self.card = QFrame()
        self.card.setObjectName("quickOnAir")
        head = QHBoxLayout(self.card)
        head.setContentsMargins(14, 10, 16, 10)
        head.setSpacing(12)
        self.dot = LiveDot()
        head.addWidget(self.dot)
        self.icon = IconLabel(24)
        head.addWidget(self.icon)
        self.title = eliding_label("quickStageTitle")
        head.addWidget(self.title)
        self.strip = LevelStrip()
        head.addWidget(self.strip, 1)
        self.phase = text_label("", "quickNote")
        self.phase.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        head.addWidget(self.phase, 1)
        self.clock = text_label("0:00", "quickStageClock")
        self.clock.setAccessibleName("Recording time")
        head.addWidget(self.clock)
        body.addWidget(self.card)

        self.words = LiveWords()
        body.addWidget(self.words, 1)

        self._started = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._tick)

    def begin(self, title: str, tint: Tint, icon: str, hint: str) -> None:
        """A recording started. ``hint`` stands where its words will be."""
        self.set_tint(tint)
        self.icon.setVisible(bool(icon))
        if icon:
            self.icon.set_icon(icon, tint.ink)
        self.title.setText(title)
        self.words.setPlaceholderText(hint)
        self.words.set_words("", "")
        self._started = time.monotonic()
        self._tick()
        self._timer.start()
        self.strip.start()
        self._show_phase("")

    def finish(self, phase: str) -> None:
        """The microphone is off; ``phase`` says what is happening to the words."""
        self._timer.stop()
        self.strip.stop()
        self._show_phase(phase)

    def work(self, title: str, phase: str) -> None:
        """Words being made with no recording first, such as a retry from History."""
        self.set_tint(PLAIN)
        self.icon.hide()
        self.title.setText(title)
        self.words.setPlaceholderText("")
        self.words.set_words("", "")
        self.clock.setText("")
        self.finish(phase)

    def _show_phase(self, phase: str) -> None:
        live = not phase
        self.dot.setVisible(live)
        self.dot.set_live(live)
        self.strip.setVisible(live)
        self.phase.setVisible(not live)
        self.phase.setText(phase)
        plain = not self.tint.name
        set_style_property(self.card, "tone", "live" if live and plain else "quiet" if plain else "tint")

    def _tick(self) -> None:
        seconds = int(time.monotonic() - self._started)
        hours, rest = divmod(seconds, 3600)
        minutes, seconds = divmod(rest, 60)
        self.clock.setText(f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}")


# ---- the words ----


class ResultPane(StagePane):
    """Finished words, or audio files being turned into them.

    The transcript view, the AI / Original switch and the file card belong to
    the tab; this lays them out.
    """

    closed = pyqtSignal()
    copy_clicked = pyqtSignal()
    restyle_clicked = pyqtSignal()

    def __init__(self, transcript: QWidget, versions: QWidget, reader_button: QPushButton,
                 file_card: QWidget):
        super().__init__()
        body = QVBoxLayout(self)
        body.setContentsMargins(24, 18, 24, 18)
        body.setSpacing(12)

        head = QHBoxLayout()
        head.setSpacing(12)
        self.icon = IconLabel(24)
        head.addWidget(self.icon)
        names = QVBoxLayout()
        names.setSpacing(1)
        self.title = eliding_label("quickStageTitle")
        names.addWidget(self.title)
        self.meta = eliding_label("quickNote")
        names.addWidget(self.meta)
        head.addLayout(names, 1)
        head.addWidget(reader_button)
        self.close_button = icon_button("x-gray.svg", "Back to profiles")
        self.close_button.clicked.connect(self.closed)
        head.addWidget(self.close_button)
        body.addLayout(head)

        host = QWidget()
        host.setObjectName("quickPlain")
        holder = QVBoxLayout(host)
        holder.setContentsMargins(0, 0, 0, 0)
        holder.addWidget(file_card)
        self.file_scroll = FitScroll(host)
        body.addWidget(self.file_scroll)

        self.transcript = transcript
        body.addWidget(transcript, 1)

        self.actions = QWidget()
        self.actions.setObjectName("quickPlain")
        row = QHBoxLayout(self.actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        self.copy_button = QPushButton("Copy")
        self.copy_button.setProperty("tone", "primary")
        self.copy_button.setAccessibleName("Copy transcript")
        self.copy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_button.clicked.connect(self.copy_clicked)
        row.addWidget(self.copy_button)
        # Its margins are for sitting over the words; here it stands in a row.
        versions.layout().setContentsMargins(0, 0, 0, 0)
        row.addWidget(versions)
        row.addStretch(1)
        self.restyle_button = link_button("Try another style")
        self.restyle_button.setToolTip("Write what you said again, in another profile")
        self.restyle_button.clicked.connect(self.restyle_clicked)
        row.addWidget(self.restyle_button)
        body.addWidget(self.actions)
        # Holds a file card at the top while there are no words under it.
        body.addStretch(0)
        self._body = body
        self._spacer = body.count() - 1

    def show_head(self, title: str, tint: Tint, icon: str) -> None:
        self.set_tint(tint)
        self.title.setText(title)
        self.icon.set_icon(icon, tint.ink)

    def show_parts(self, *, files: bool, words: bool, actions: bool) -> None:
        self.file_scroll.setVisible(files)
        self.transcript.setVisible(words)
        self.actions.setVisible(actions)
        self.copy_button.setVisible(not files)
        self.restyle_button.setVisible(not files)
        self._body.setStretch(self._spacer, 0 if words else 1)
