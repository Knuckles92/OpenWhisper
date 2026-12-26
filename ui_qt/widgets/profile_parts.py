"""The pieces of Settings → Profiles: library tiles, the look picker, app chips and Try it."""
from __future__ import annotations

import itertools
import logging
import threading

from PyQt6.QtCore import QObject, QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QFont, QIcon, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from services.cleanup.cleanup_profiles import CleanupProfile, profile_targets
from services.cleanup.restyle import RestyleError, restyle
from services.focus_context import catalog
from ui_qt.utils.font_scale import scaled_font
from ui_qt.utils.icons import tinted_pixmap
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.app_picker import AppPicker
from ui_qt.widgets.buttons import (
    Button,
    compact_primary_button,
    fit_compact_button,
    literal_ampersands,
)
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.flow_layout import FlowLayout
from ui_qt.widgets.profile_tile import (
    ICONS,
    TILE_HEIGHT,
    TILE_RADIUS,
    TINT_HOVER,
    TINTS,
    Look,
    ProfileTile,
    Tile,
    Tint,
    blend,
    profile_icon,
    profile_summary,
)
from ui_qt.widgets.quick_record_stage import link_button, text_label
from ui_qt.widgets.studio import scaled

logger = logging.getLogger(__name__)

#: What a tile grows by when some profile says where it is used automatically.
FOOTER_HEIGHT = 26
IDEA_HEIGHT = 64
#: How many recent apps a profile offers to add with a click.
RECENT_SHOWN = 5

#: Something to try a new format on: spoken, untidy, and with a bit of everything.
SAMPLE_WORDS = (
    "um so the export button does nothing the second time you click it, you have to reload "
    "the page first. I'm on the latest version in Chrome. can Priya take a look before "
    "Friday, and uh let me know if you need a recording of it"
)


class LibraryTile(ProfileTile):
    """A profile in Settings: the tile Quick Record shows, and where it is used automatically."""

    def __init__(self, profile: CleanupProfile, look: Look, shortcut: str = "", *,
                 footer: bool = False, parent=None):
        super().__init__(profile, look, shortcut, parent)
        self.setAcceptDrops(False)
        self.setAccessibleName(f"Edit {profile.name}")
        self.setToolTip(f"Edit {profile.name}\nRight-click for more")
        self.tile_height = TILE_HEIGHT + (FOOTER_HEIGHT if footer else 0)
        self.targets = ", ".join(profile.targets)
        if self.targets:
            self.setAccessibleDescription(f"{self.summary}. Used automatically in {self.targets}")

    def _words_height(self) -> int:
        return scaled(TILE_HEIGHT)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self.targets:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pad, icon = scaled(16), scaled(13)
        middle = self.height() - scaled(20)
        ink = token_color(self.tint.ink)
        painter.drawPixmap(
            QPointF(pad, middle - icon / 2),
            tinted_pixmap("bolt-green.svg", ink, icon, self.devicePixelRatioF()))
        painter.setFont(scaled_font(8, QFont.Weight.DemiBold))
        painter.setPen(ink)
        left = pad + icon + scaled(6)
        width = self.width() - left - pad
        box = QRectF(left, middle - scaled(10), width, scaled(20))
        painter.drawText(
            box, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            painter.fontMetrics().elidedText(self.targets, Qt.TextElideMode.ElideRight, int(width)))


class IdeaTile(Tile):
    """A format to start a profile from: smaller and quieter than a profile you have."""

    def __init__(self, idea: CleanupProfile, parent=None):
        super().__init__(idea.name, profile_summary(idea.instructions), profile_icon(idea.name), parent)
        self.idea = idea
        self.tile_height = IDEA_HEIGHT
        self.setAccessibleName(f"New profile from {idea.name}")
        self.setAccessibleDescription(self.summary)
        self.setToolTip(self.summary)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setBrush(token_color("overlay-rgb", 20 if self.underMouse() else 8))
        painter.setPen(QPen(token_color("border"), 1))
        painter.drawRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)
        pad, icon = scaled(14), scaled(20)
        painter.drawPixmap(
            QPointF(pad, (self.height() - icon) / 2),
            tinted_pixmap(self.icon_file, token_color("text-secondary"), icon, self.devicePixelRatioF()))
        left = pad + icon + scaled(12)
        width = self.width() - left - pad
        name, note = scaled_font(10, QFont.Weight.DemiBold), scaled_font(9)
        painter.setFont(name)
        name_height = painter.fontMetrics().height()
        title = painter.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, width)
        painter.setFont(note)
        note_height = painter.fontMetrics().height()
        words = painter.fontMetrics().elidedText(self.summary, Qt.TextElideMode.ElideRight, width)
        top = (self.height() - name_height - note_height - scaled(2)) / 2
        left_middle = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        painter.setPen(token_color("text-secondary"))
        painter.drawText(QRectF(left, top + name_height + scaled(2), width, note_height), left_middle, words)
        painter.setFont(name)
        painter.setPen(token_color("text"))
        painter.drawText(QRectF(left, top, width, name_height), left_middle, title)
        self._paint_focus(painter, QRectF(self.rect()))


class LookBadge(QAbstractButton):
    """The profile's icon on its colour; clicking it picks another icon."""

    icon_picked = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.look = Look(TINTS[0], "wand-purple.svg")
        self._picked = ""
        self.setAccessibleName("Profile icon")
        self.setToolTip("Change the icon")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.clicked.connect(self._open_menu)

    def sizeHint(self) -> QSize:
        return QSize(scaled(52), scaled(52))

    def set_look(self, look: Look, picked: str) -> None:
        """Show ``look``; ``picked`` is the icon chosen by hand, or "" when the name chose it."""
        self.look, self._picked = look, picked
        self.update()

    def icon_menu(self):
        """The icons to choose from, and a way back to the one the name suggests."""
        menu = context_menu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        host = QWidget()
        host.setObjectName("profileIconGrid")
        grid = QGridLayout(host)
        grid.setContentsMargins(4, 4, 4, 4)
        grid.setSpacing(4)
        size = scaled(38)
        for index, (name, filename) in enumerate(ICONS.items()):
            choice = _IconChoice(name, filename, self.look.tint, filename == self.look.icon)
            choice.setFixedSize(size, size)
            choice.clicked.connect(lambda _checked=False, picked=name: self._pick(menu, picked))
            grid.addWidget(choice, index // 6, index % 6)
        action = QWidgetAction(menu)
        action.setDefaultWidget(host)
        menu.addAction(action)
        if self._picked:
            menu.addAction("Match the name").triggered.connect(lambda: self.icon_picked.emit(""))
        return menu

    def _pick(self, menu, name: str) -> None:
        menu.close()
        self.icon_picked.emit(name)

    def _open_menu(self) -> None:
        self.icon_menu().popup(self.mapToGlobal(self.rect().bottomLeft()))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(blend(self.look.tint, 0.52 if self.underMouse() else 0.40))
        painter.drawRoundedRect(rect, TILE_RADIUS, TILE_RADIUS)
        icon = scaled(26)
        painter.drawPixmap(
            QPointF((rect.width() - icon) / 2, (rect.height() - icon) / 2),
            tinted_pixmap(self.look.icon, token_color("text"), icon, self.devicePixelRatioF()))
        _paint_ring(painter, self, rect)


class _IconChoice(QAbstractButton):
    def __init__(self, name: str, filename: str, tint: Tint, current: bool):
        super().__init__()
        self._file, self._tint = filename, tint
        self.setCheckable(True)
        self.setChecked(current)
        self.setAccessibleName(f"{name.capitalize()} icon")
        self.setToolTip(name.capitalize())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        if self.isChecked() or self.underMouse():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(blend(self._tint, 0.42 if self.isChecked() else TINT_HOVER, "surface"))
            painter.drawRoundedRect(rect, 8, 8)
        icon = scaled(20)
        ink = token_color("text" if self.isChecked() else "text-body")
        painter.drawPixmap(
            QPointF((rect.width() - icon) / 2, (rect.height() - icon) / 2),
            tinted_pixmap(self._file, ink, icon, self.devicePixelRatioF()))
        _paint_ring(painter, self, rect)


def _paint_ring(painter: QPainter, button: QWidget, rect: QRectF) -> None:
    if button.hasFocus():
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(token_color("accent-soft"), 2))
        painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 8, 8)


class _ColorDot(QAbstractButton):
    def __init__(self, tint: Tint):
        super().__init__()
        self.tint = tint
        self.setCheckable(True)
        self.setAccessibleName(f"{tint.name.capitalize()} tile")
        self.setToolTip(tint.name.capitalize())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:
        return QSize(scaled(26), scaled(26))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        middle = QRectF(self.rect()).center()
        radius = self.width() / 2
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color(self.tint.fill))
        dot = radius * (0.72 if self.isChecked() or self.underMouse() else 0.62)
        painter.drawEllipse(middle, dot, dot)
        if self.isChecked() or self.hasFocus():
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(token_color("text" if self.isChecked() else "accent-soft"), 2))
            painter.drawEllipse(middle, radius - 1.2, radius - 1.2)


class ColorDots(QWidget):
    """One dot per tile colour."""

    picked = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("quickPlain")
        self.setAccessibleName("Tile colour")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.dots: dict[str, _ColorDot] = {}
        group = QButtonGroup(self)
        for tint in TINTS:
            dot = _ColorDot(tint)
            dot.clicked.connect(lambda _checked=False, name=tint.name: self.picked.emit(name))
            group.addButton(dot)
            row.addWidget(dot)
            self.dots[tint.name] = dot

    def show_color(self, name: str) -> None:
        self.dots[name].setChecked(True)


class TargetChips(QWidget):
    """The apps and sites a profile is used in: a chip each, and ways to add one.

    Under the box, the apps used lately are one click away.
    """

    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("quickPlain")
        self._names: tuple[str, ...] = ()
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(8)
        self.chips: dict[str, QPushButton] = {}
        self._chip_host = _chip_row()
        column.addWidget(self._chip_host)
        self.picker = AppPicker("Add Gmail, Slack, notepad.exe…")
        self.picker.setAccessibleName("Add an app or website")
        self.picker.lineEdit().returnPressed.connect(self.add_typed)
        self.picker.textActivated.connect(lambda _text: self.add_typed())
        self.picker.lineEdit().textChanged.connect(self.changed)
        self.picker.recent_changed.connect(self._show_recent)
        column.addWidget(self.picker)
        #: Apps used lately that the profile does not have yet.
        self.recent_chips: dict[str, QPushButton] = {}
        self._recent_host = _chip_row()
        self._recent_host.layout().addWidget(text_label("Used recently", "quickNote"))
        column.addWidget(self._recent_host)
        self.set_names(())

    def names(self) -> tuple[str, ...]:
        """Every chip, and what is typed but not added yet, so saving never drops it."""
        return profile_targets([*self._names, *self.picker.currentText().split(",")])

    def set_names(self, names) -> None:
        """Show exactly ``names``, with nothing typed."""
        self._names = tuple(names)
        self.picker.set_text("")
        _clear_chips(self._chip_host, self.chips)
        for name in self._names:
            chip = _chip(name, "x-gray.svg", self)
            chip.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
            chip.setAccessibleName(f"Remove {name}")
            chip.setToolTip(f"Stop using it automatically in {name}")
            chip.clicked.connect(lambda _checked=False, gone=name: self._remove(gone))
            self._chip_host.layout().addWidget(chip)
            chip.show()
            self.chips[name] = chip
        self._chip_host.setVisible(bool(self._names))
        self._chip_host.updateGeometry()
        self._show_recent()
        self.changed.emit()

    def add_typed(self) -> None:
        self.set_names(self.names())
        self.picker.setFocus()

    def _show_recent(self) -> None:
        _clear_chips(self._recent_host, self.recent_chips)
        # A chip may name the same app another way, like slack.exe for Slack.
        fresh = [name for name in self.picker.recent
                 if not catalog.overlapping_targets([name], self._names)]
        for name in fresh[:RECENT_SHOWN]:
            chip = _chip(name, "plus-blue.svg", self)
            chip.setProperty("suggestion", True)
            chip.setAccessibleName(f"Add {name}")
            chip.setToolTip(f"Use it automatically in {name}")
            chip.clicked.connect(lambda _checked=False, added=name: self._add(added))
            self._recent_host.layout().addWidget(chip)
            chip.show()
            self.recent_chips[name] = chip
        self._recent_host.setVisible(bool(self.recent_chips))
        self._recent_host.updateGeometry()

    def _add(self, name: str) -> None:
        # In place of what is typed: that was the search for this app.
        self.set_names(profile_targets([*self._names, name]))
        self.picker.setFocus()

    def _remove(self, name: str) -> None:
        self.set_names(each for each in self._names if each != name)
        self.picker.setFocus()


def _chip_row() -> QWidget:
    """A row of chips that wraps to the width it is given."""
    host = QWidget()
    host.setObjectName("quickPlain")
    policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    policy.setHeightForWidth(True)
    host.setSizePolicy(policy)
    FlowLayout(host, spacing=6)
    return host


def _chip(name: str, icon: str, widget: QWidget) -> QPushButton:
    chip = QPushButton(literal_ampersands(name))
    chip.setObjectName("profileChip")
    size = scaled(12)
    chip.setIcon(QIcon(tinted_pixmap(icon, token_color("text-body"), size, widget.devicePixelRatioF())))
    chip.setIconSize(QSize(size, size))
    chip.setCursor(Qt.CursorShape.PointingHandCursor)
    return chip


def _clear_chips(host: QWidget, chips: dict[str, QPushButton]) -> None:
    for chip in chips.values():
        host.layout().removeWidget(chip)
        chip.hide()
        chip.deleteLater()
    chips.clear()


class _TryRelay(QObject):
    """Brings tried words back to the UI thread: (token, text, error)."""

    done = pyqtSignal(int, str, str)


_relay_instance: _TryRelay | None = None
_tokens = itertools.count(1)


def _relay() -> _TryRelay:
    # Made on first use, on the UI thread: a module-level QObject would live
    # on whichever thread imported this module.
    global _relay_instance
    if _relay_instance is None:
        _relay_instance = _TryRelay()
    return _relay_instance


class TryCard(QFrame):
    """Runs words you can change through the profile as it is typed now."""

    model_requested = pyqtSignal()
    #: What the profile wrote is showing.
    answered = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("quickCard")
        self._profile: CleanupProfile | None = None
        self._provider = ""
        self._error = ""
        #: The answer being waited for; 0 is none.
        self._token = 0
        column = QVBoxLayout(self)
        column.setContentsMargins(18, 14, 18, 16)
        column.setSpacing(8)
        column.addWidget(text_label("Try it", "quickCardTitle"))
        self.words = QTextEdit()
        self.words.setObjectName("profileField")
        self.words.setAcceptRichText(False)
        self.words.setTabChangesFocus(True)
        self.words.setAccessibleName("Words to try this profile on")
        self.words.setPlainText(SAMPLE_WORDS)
        self.words.textChanged.connect(self._sync)
        column.addWidget(self.words)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.button = compact_primary_button(Button("Try it"))
        fit_compact_button(self.button)
        self.button.setAccessibleName("Try this profile on the words above")
        self.button.clicked.connect(self.run)
        row.addWidget(self.button)
        self.note = text_label("", "quickNote", wrap=True)
        row.addWidget(self.note, 1)
        self.model_button = link_button("Change model")
        self.model_button.clicked.connect(self.model_requested)
        row.addWidget(self.model_button)
        column.addLayout(row)
        self.result = QFrame()
        self.result.setObjectName("quickStagePane")
        inside = QVBoxLayout(self.result)
        inside.setContentsMargins(14, 10, 14, 12)
        self.result_words = text_label("", "profileResult", wrap=True)
        self.result_words.setAccessibleName("What this profile wrote")
        self.result_words.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        inside.addWidget(self.result_words)
        column.addWidget(self.result)
        column.addStretch(1)
        _relay().done.connect(self._on_done)
        self._fit()
        self.reset()

    def _fit(self) -> None:
        self.words.setFixedHeight(scaled(104))

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == event.Type.StyleChange and hasattr(self, "words"):
            self._fit()

    def show_provider(self, name: str) -> None:
        self._provider = name
        self._sync()

    def set_profile(self, profile: CleanupProfile, tint: Tint) -> None:
        """What the next try uses, saved or not."""
        self._profile = profile
        set_style_property(self.result, "tint", tint.name)
        self._sync()

    def reset(self) -> None:
        """Another profile: forget what the last one wrote, and any answer on its way."""
        self._token = 0
        self.result.hide()
        self.result_words.setText("")
        self._error = ""
        self._sync()

    @property
    def running(self) -> bool:
        return bool(self._token)

    def _sync(self) -> None:
        described = self._profile is not None and bool(self._profile.instructions)
        self.button.setText("Writing…" if self.running else "Try it")
        self.button.setEnabled(
            described and not self.running and bool(self.words.toPlainText().strip()))
        if self._error:
            self.note.setText(self._error)
        elif not described:
            self.note.setText("Say what should come back first.")
        else:
            self.note.setText(f"Uses {self._provider}" if self._provider else "")

    def run(self) -> None:
        profile, words = self._profile, self.words.toPlainText().strip()
        if profile is None or not words or self.running:
            return
        self._token = token = next(_tokens)
        self._error = ""
        self._sync()
        done = _relay().done

        def work() -> None:
            try:
                text, error = restyle(words, profile), ""
            except RestyleError as exc:
                text, error = "", str(exc)
            except Exception:
                logger.warning("Could not try a cleanup profile", exc_info=True)
                text, error = "", "That didn't work. Try again."
            done.emit(token, text, error)

        threading.Thread(target=work, name="profile-try", daemon=True).start()

    def _on_done(self, token: int, text: str, error: str) -> None:
        if token != self._token:
            # Another profile is open now.
            return
        self._token = 0
        text = text.strip()
        self._error = error or ("" if text else "The AI returned nothing.")
        if text:
            self.result_words.setText(text)
        self.result.setVisible(bool(text))
        self._sync()
        if text:
            self.answered.emit()
