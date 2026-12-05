"""One walkthrough as a storyboard: each screenshot beside the words that led to it.

The Walkthrough tab shows the newest walkthrough here, or the one picked in
the side panel; Saved Walkthroughs shows whichever its list selects. A row is
a section: its screenshot, then its words, edited in place, with a switch to
leave the screenshot out. Dragging a row's grip (or Alt+Up/Down in its words)
moves the section, words and screenshot together. A walkthrough an agent wrote
up shows the write-up the same way, cut at its screenshots, with a switch to
the words as spoken. Every write-up is kept: each time it is written up again,
and a picker beside the date opens any of them. Save rebuilds the documents
off the UI thread; copying and opening wait until edits are saved.
"""
from __future__ import annotations

import itertools
import logging
import threading
from datetime import date, datetime
from pathlib import Path

from PyQt6.QtCore import (
    QEvent,
    QMimeData,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QUrl,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QActionGroup,
    QColor,
    QDesktopServices,
    QDrag,
    QImage,
    QImageReader,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from services.settings import (
    SettingsKey,
    WalkthroughCopyFormat,
    resolve_walkthrough_copy_format,
    resolve_walkthrough_write_up_instructions,
    settings_manager,
)
from services.walkthrough import library
from services.walkthrough.document import clock
from services.walkthrough.write_up import DEFAULT_INSTRUCTIONS
from ui_qt.utils.file_reveal import open_folder_in_file_manager, reveal_in_file_manager
from ui_qt.utils.icons import design_icon, tabler_icon
from ui_qt.utils.palette import current_palette, token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.context_menu import CONTEXT_MENU_STYLESHEET, context_menu
from ui_qt.widgets.flow_layout import FlowLayout
from ui_qt.widgets.reflow import Reflow
from ui_qt.widgets.segmented_bar import SegmentedBar
from ui_qt.widgets.settings_switch import SettingsSwitch
from ui_qt.widgets.walkthrough_copy_tips import set_copy_tip
from ui_qt.widgets.walkthrough_icons import paint_icon
from ui_qt.widgets.walkthrough_send import SendButton, relay, start_send
from ui_qt.utils.error_messages import friendly_error_message

logger = logging.getLogger(__name__)

#: The largest a screenshot shows beside its words, in logical pixels; it
#: grows toward this with the room its row has.
PREVIEW_SIZE = QSize(360, 225)
#: The narrowest a screenshot gets, so a narrow window keeps it beside its words:
#: at the stage's narrowest, the words still have room for the Include switch.
PREVIEW_MIN_WIDTH = 140
#: How a row's width splits between its screenshot and its words.
PREVIEW_STRETCH, WORDS_STRETCH = 3, 4
#: The two versions of a written-up walkthrough, in the switch's order.
VERSIONS = (("AI write-up", "What the agent wrote; choose a saved write-up with the version menu"),
            ("As spoken", "Your words as you said them, a section per screenshot"))
VERSION_BAR_WIDTH = 250
#: The copy button in a screenshot's corner: its size, and its inset from the corner.
SHOT_COPY_SIZE, SHOT_COPY_INSET = 28, 6
_ROW_MIME = "application/x-openwhisper-walkthrough-row"
_COPY_ACTIONS = (
    (WalkthroughCopyFormat.PDF, "Copy PDF"),
    (WalkthroughCopyFormat.AGENT_TASK, "Copy for agent"),
    (WalkthroughCopyFormat.BOTH, "Copy PDF + Markdown"),
    (WalkthroughCopyFormat.AGENT, "Copy Markdown"),
    (WalkthroughCopyFormat.WORD, "Copy Word"),
)
_COPY_LABELS = dict(_COPY_ACTIONS)
_COMPACT_COPY_LABELS = _COPY_LABELS | {
    WalkthroughCopyFormat.BOTH: "Copy PDF + MD",
}
_COPIED = {
    WalkthroughCopyFormat.PDF: "PDF copied.",
    WalkthroughCopyFormat.AGENT_TASK: "Instructions copied. Paste them, then attach the PDF to your chat.",
    WalkthroughCopyFormat.BOTH: "PDF and Markdown copied.",
    WalkthroughCopyFormat.AGENT: "Markdown copied.",
    WalkthroughCopyFormat.WORD: "Word document copied.",
}

_STYLE = """
    QWidget#walkthroughReview {
        background: transparent;
    }
    QLabel#wlTitle {
        color: @text-heading;
        background: transparent;
        font-size: 20px;
        font-weight: 700;
    }
    QLabel#wlMeta {
        color: @text-secondary;
        background: transparent;
        font-size: 13px;
    }
    QLabel#wlNotice {
        color: @text-muted;
        background: transparent;
        font-size: 12px;
    }
    QLabel#wlPill {
        color: @accent-soft;
        background-color: rgba(@accent-rgb, 0.12);
        border-radius: 8px;
        padding: 1px 8px;
        font-size: 11px;
        font-weight: 600;
    }
    QLabel#wlPill[tone="warning"] {
        color: @warning-text;
        background-color: rgba(@warning-rgb, 0.16);
    }
    QLabel#wlPill[tone="plain"] {
        color: @text-secondary;
        background-color: rgba(@overlay-rgb, 0.07);
    }
    QToolButton#wlIconButton {
        background: transparent;
        border: none;
        border-radius: 8px;
        padding: 6px;
    }
    QToolButton#wlIconButton:hover, QToolButton#wlIconButton:pressed {
        background-color: rgba(@overlay-rgb, 0.07);
    }
    QToolButton#wlIconButton::menu-indicator, QToolButton#wlVersionPicker::menu-indicator {
        image: none;
        width: 0px;
    }
    QToolButton#wlVersionPicker {
        color: @accent-soft;
        background-color: rgba(@accent-rgb, 0.12);
        border: none;
        border-radius: 8px;
        padding: 1px 8px;
        font-size: 11px;
        font-weight: 600;
    }
    QToolButton#wlVersionPicker:hover {
        background-color: rgba(@accent-rgb, 0.2);
    }
    QToolButton#wlVersionPicker:disabled {
        color: @text-muted;
        background-color: rgba(@overlay-rgb, 0.07);
    }
    QPushButton#wlPrimary {
        background-color: @accent;
        color: @on-accent;
        border: 1px solid @accent;
        border-radius: 14px;
        padding: 6px 16px;
        font-size: 13px;
        font-weight: 600;
    }
    QPushButton#wlPrimary:hover {
        background-color: @accent-hover;
        border-color: @accent-hover;
    }
    QPushButton#wlPrimary:pressed {
        background-color: @accent-pressed;
        border-color: @accent-pressed;
    }
    QPushButton#wlPrimary:disabled {
        border-color: transparent;
        background-color: rgba(@accent-rgb, 0.35);
        color: rgba(@on-accent-rgb, 0.7);
    }
    QFrame#wlCopySplit {
        background: transparent;
        border: none;
    }
    QPushButton#wlCopyPrimary {
        background-color: @accent;
        color: @on-accent;
        border: 1px solid @accent;
        border-right: none;
        border-top-left-radius: 14px;
        border-bottom-left-radius: 14px;
        border-top-right-radius: 0px;
        border-bottom-right-radius: 0px;
        padding: 6px 12px 6px 15px;
        font-size: 13px;
        font-weight: 600;
    }
    QPushButton#wlCopyPrimary:hover {
        background-color: @accent-hover;
        border-color: @accent-hover;
    }
    QPushButton#wlCopyPrimary:pressed {
        background-color: @accent-pressed;
        border-color: @accent-pressed;
    }
    QPushButton#wlCopyPrimary:disabled {
        border-color: transparent;
        background-color: rgba(@accent-rgb, 0.35);
        color: rgba(@on-accent-rgb, 0.7);
    }
    QToolButton#wlCopyCaret {
        background-color: @accent;
        color: @on-accent;
        border: 1px solid @accent;
        border-left: 1px solid rgba(@on-accent-rgb, 0.25);
        border-top-left-radius: 0px;
        border-bottom-left-radius: 0px;
        border-top-right-radius: 14px;
        border-bottom-right-radius: 14px;
        padding: 0px;
        min-width: 30px;
        max-width: 30px;
    }
    QToolButton#wlCopyCaret:hover {
        background-color: @accent-hover;
        border-color: @accent-hover;
        border-left: 1px solid rgba(@on-accent-rgb, 0.28);
    }
    QToolButton#wlCopyCaret:pressed, QToolButton#wlCopyCaret:menu-open {
        background-color: @accent-pressed;
        border-color: @accent-pressed;
        border-left: 1px solid rgba(@on-accent-rgb, 0.28);
    }
    QToolButton#wlCopyCaret:disabled {
        border-color: transparent;
        border-left: 1px solid rgba(@on-accent-rgb, 0.16);
        background-color: rgba(@accent-rgb, 0.35);
    }
    QToolButton#wlCopyCaret::menu-indicator {
        image: none;
        width: 0px;
    }
    QToolButton#wlSendTo {
        background-color: @surface;
        color: @text;
        border: 1px solid rgba(@overlay-rgb, 0.1);
        border-radius: 14px;
        padding: 6px 30px 6px 14px;
        font-size: 13px;
        font-weight: 600;
    }
    QToolButton#wlSendTo:hover, QToolButton#wlSendTo:menu-open {
        background-color: @surface-hover;
    }
    QToolButton#wlSendTo:disabled { color: @text-muted; }
    QToolButton#wlSendTo::menu-indicator {
        image: none;
        width: 0px;
    }
    QPushButton#wlSecondary {
        background-color: @surface;
        color: @text;
        border: 1px solid rgba(@overlay-rgb, 0.1);
        border-radius: 14px;
        padding: 6px 14px;
        font-size: 13px;
        font-weight: 600;
    }
    QPushButton#wlSecondary:hover {
        background-color: @surface-hover;
    }
    QPushButton#wlSecondary:disabled, QPushButton#wlQuiet:disabled {
        color: @text-muted;
    }
    QPushButton#wlQuiet {
        background: transparent;
        color: @text-secondary;
        border: 1px solid transparent;
        border-radius: 14px;
        padding: 6px 12px;
        font-size: 13px;
        font-weight: 600;
    }
    QPushButton#wlQuiet:hover {
        background-color: rgba(@overlay-rgb, 0.06);
        color: @text;
    }
    QScrollArea#wlScroll, QScrollArea#wlScroll > QWidget, QWidget#wlBody {
        background: transparent;
        border: none;
    }
    QFrame#wlSection {
        background-color: @surface;
        border: 1px solid rgba(@overlay-rgb, 0.06);
        border-radius: 14px;
    }
    QFrame#wlDropMarker {
        background-color: @accent;
        border: none;
        border-radius: 1px;
    }
    QLabel#wlStamp, QLabel#wlInclude, QWidget#wlPreview, QLabel#wlNoShot,
    QWidget#wlActionGroup, QWidget#wlRowLine, QWidget#wlHeaderBlock,
    QWidget#wlVersionRow, QWidget#wlNoticeRow, QWidget#wlCloseWrap {
        background: transparent;
    }
    QLabel#wlStep {
        color: @on-accent;
        background-color: @accent;
        border-radius: 11px;
        font-size: 11px;
        font-weight: 700;
    }
    QLabel#wlStamp, QLabel#wlInclude {
        color: @text-secondary;
        font-size: 12px;
    }
    QLabel#wlNoShot {
        color: @text-muted;
        font-size: 12px;
        border: 1px dashed rgba(@overlay-rgb, 0.14);
        border-radius: 8px;
    }
    QLabel#wlNote {
        color: @purple-text;
        background-color: rgba(@purple-rgb, 0.1);
        border: 1px solid rgba(@purple-rgb, 0.28);
        border-radius: 8px;
        padding: 6px 8px;
        font-size: 12px;
    }
    QTextEdit#wlEditor {
        color: @text;
        background-color: rgba(@overlay-rgb, 0.035);
        border: 1px solid transparent;
        border-radius: 10px;
        padding: 6px 8px;
        font-size: 14px;
        selection-background-color: rgba(@accent-rgb, 0.35);
    }
    QTextEdit#wlEditor:hover {
        border: 1px solid rgba(@overlay-rgb, 0.08);
    }
    QTextEdit#wlEditor:focus {
        background-color: @bg;
        border: 1px solid rgba(@accent-rgb, 0.55);
    }
    QFrame#wlBanner {
        background-color: rgba(@warning-rgb, 0.1);
        border: 1px solid rgba(@warning-rgb, 0.28);
        border-radius: 14px;
    }
    QLabel#wlBannerTitle, QLabel#wlEmptyTitle {
        color: @text-heading;
        background: transparent;
        font-size: 15px;
        font-weight: 700;
    }
    QLabel#wlBannerBody, QLabel#wlEmptyBody {
        color: @text-secondary;
        background: transparent;
        font-size: 13px;
    }
    QLabel#wlEmptyTitle {
        background: transparent;
        font-size: 18px;
    }
    QFrame#wlSaveBar {
        background-color: @surface;
        border: 1px solid rgba(@accent-rgb, 0.35);
        border-radius: 16px;
    }
    QLabel#wlSaveText {
        color: @text;
        background: transparent;
        font-size: 13px;
    }
"""


def _started(folder: Path, document=None) -> datetime | None:
    if document is not None:
        return document.started_at
    try:
        return datetime.fromisoformat(library.read_json(folder / library.DRAFT_NAME)["started_at"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        return datetime.strptime(folder.name[:19], "%Y-%m-%d_%H-%M-%S")
    except ValueError:
        return None


def _day(when: datetime, today: date) -> str:
    days = (today - when.date()).days
    if days == 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if when.year == today.year:
        return f"{when:%a, %b} {when.day}"
    return f"{when:%b} {when.day}, {when.year}"


def _time(when: datetime) -> str:
    return when.strftime("%I:%M %p").lstrip("0")


def _shots(count: int) -> str:
    return f"{count} screenshot{'' if count == 1 else 's'}"


def _preview_image(path: Path, ratio: float) -> QImage | None:
    """Decode ``path`` on any thread to a scaled ``QImage`` (Qt-thread safe)."""
    reader = QImageReader(str(path))
    size = reader.size()
    if not size.isValid():
        return None
    shown = size.scaled(PREVIEW_SIZE, Qt.AspectRatioMode.KeepAspectRatio) if (
        size.width() > PREVIEW_SIZE.width() or size.height() > PREVIEW_SIZE.height()) else size
    reader.setScaledSize(shown * ratio)
    image = reader.read()
    if image.isNull():
        return None
    return image


def _preview(path: Path, ratio: float) -> QPixmap | None:
    """The screenshot decoded at the largest size it shows."""
    image = _preview_image(path, ratio)
    if image is None:
        return None
    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(ratio)
    return pixmap


class _PreviewRelay(QObject):
    """Delivers background-decoded walkthrough preview images to the Qt thread."""

    decoded = pyqtSignal(int, int, object, float)


_preview_relay_instance: _PreviewRelay | None = None
_preview_tokens = itertools.count(1)


def _preview_relay() -> _PreviewRelay:
    global _preview_relay_instance
    if _preview_relay_instance is None:
        _preview_relay_instance = _PreviewRelay()
    return _preview_relay_instance


def _pill(text: str, tone: str = "") -> QLabel:
    pill = QLabel(text)
    pill.setObjectName("wlPill")
    if tone:
        pill.setProperty("tone", tone)
    return pill


class _Editor(QTextEdit):
    """A row's words: plain text that grows with them instead of scrolling."""

    #: Alt+Up (-1) or Alt+Down (+1): move this row.
    nudged = pyqtSignal(int)

    def __init__(self, text: str, number: int):
        super().__init__()
        self.setObjectName("wlEditor")
        self.setAcceptRichText(False)
        self.setTabChangesFocus(True)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setPlaceholderText("Nothing was said here")
        self.setPlainText(text)
        self.setAccessibleName(f"Section {number} transcript")
        self.document().documentLayout().documentSizeChanged.connect(self._fit)

    def _fit(self, *_):
        margins = self.contentsMargins()
        height = round(self.document().size().height()) + margins.top() + margins.bottom() + 2
        self.setFixedHeight(max(46, height))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def keyPressEvent(self, event):
        if (event.modifiers() == Qt.KeyboardModifier.AltModifier
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)):
            self.nudged.emit(-1 if event.key() == Qt.Key.Key_Up else 1)
            event.accept()
            return
        super().keyPressEvent(event)


class _Grip(QWidget):
    """Six dots that drag their row to another place in the storyboard."""

    def __init__(self, row: _Row):
        super().__init__(row)
        self.row = row
        self._press: QPoint | None = None
        self.setFixedWidth(16)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setToolTip("Drag to move this screenshot and its words (or Alt+Up/Down in the words)")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(token_color("text-muted"))
        x, y = self.width() / 2, self.height() / 2
        for dx in (-3.0, 3.0):
            for dy in (-6.0, 0.0, 6.0):
                painter.drawEllipse(QPointF(x + dx, y + dy), 1.6, 1.6)
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press = event.position().toPoint()

    def mouseMoveEvent(self, event):
        if self._press is None:
            return
        if (event.position().toPoint() - self._press).manhattanLength() < QApplication.startDragDistance():
            return
        self._press = None
        data = QMimeData()
        data.setData(_ROW_MIME, b"")
        drag = QDrag(self)
        drag.setMimeData(data)
        picture = self.row.grab()
        drag.setPixmap(picture.scaledToWidth(min(picture.width(), 420),
                                             Qt.TransformationMode.SmoothTransformation))
        drag.exec(Qt.DropAction.MoveAction)

    def mouseReleaseEvent(self, event):
        self._press = None


class _CopyCorner(QToolButton):
    """The copy button in a screenshot's corner: a dark chip, so it reads on any picture."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("wlShotCopy")
        self.setFixedSize(SHOT_COPY_SIZE, SHOT_COPY_SIZE)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        # Repaint on hover, so the chip darkens under the pointer.
        self.setAttribute(Qt.WidgetAttribute.WA_Hover)
        self.setToolTip("Copy this screenshot")
        self.setAccessibleName("Copy screenshot")

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        hot = self.underMouse() or self.isDown() or self.hasFocus()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 190 if hot else 120))
        painter.drawRoundedRect(QRectF(self.rect()), 7, 7)
        paint_icon(painter, "copy", QRectF(self.rect()).center(), 16,
                   QColor(255, 255, 255, 255 if hot else 215))
        painter.end()


class _Preview(QWidget):
    """A row's screenshot, as large as its row has room for; clicking it opens the full picture.

    ``picture`` is decoded once at the largest size it shows and drawn
    smaller as the row narrows, faded while the screenshot is left out.
    The button in its top-right corner copies the screenshot instead.
    """

    #: The corner button was clicked: copy this screenshot.
    copy_requested = pyqtSignal(object)

    def __init__(self, image: Path, picture: QPixmap, included: bool):
        super().__init__()
        self.image = image
        self._picture = picture
        self._included = included
        self.setObjectName("wlPreview")
        self.setAccessibleName(f"Preview of {image.name}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Zoom screenshot")
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        size = picture.deviceIndependentSize()
        self._ratio = size.height() / size.width()
        # Never drawn larger than decoded: a small region stays its own size.
        self._widest = round(size.width())
        self.setMinimumWidth(min(PREVIEW_MIN_WIDTH, self._widest))
        self.setMaximumWidth(self._widest)
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.copy_button = _CopyCorner(self)
        self.copy_button.clicked.connect(lambda: self.copy_requested.emit(self.image))
        self._place_copy_button()

    def _place_copy_button(self) -> None:
        # In the corner of the picture as drawn, which stops at its decoded width.
        shown = min(self.width(), self._widest)
        self.copy_button.move(max(0, shown - SHOT_COPY_SIZE - SHOT_COPY_INSET), SHOT_COPY_INSET)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_copy_button()

    @property
    def included(self) -> bool:
        return self._included

    def set_included(self, on: bool) -> None:
        """Fade the screenshot while it's left out, so the next save can bring it back."""
        self._included = on
        self.update()

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return round(min(width, self._widest) * self._ratio)

    def sizeHint(self) -> QSize:
        # The row shares out the rest by stretch, so every row's screenshot is as wide.
        return self.minimumSizeHint()

    def minimumSizeHint(self) -> QSize:
        width = self.minimumWidth()
        return QSize(width, self.heightForWidth(width))

    def paintEvent(self, event):
        width = min(self.width(), self._widest)
        shown = QRectF(0, 0, width, self.heightForWidth(width))
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing
                               | QPainter.RenderHint.SmoothPixmapTransform)
        corners = QPainterPath()
        corners.addRoundedRect(shown, 8, 8)
        painter.setClipPath(corners)
        if not self._included:
            painter.setOpacity(0.28)
        painter.drawPixmap(shown, self._picture, QRectF(self._picture.rect()))
        painter.end()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._zoom()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self._zoom()
            return
        super().keyPressEvent(event)

    def _zoom(self) -> None:
        picture = QPixmap(str(self.image))
        if picture.isNull():
            QMessageBox.warning(self, "Screenshot", f"Couldn't read {self.image.name}.")
            return
        dialog = QDialog(self.window())
        dialog.setWindowTitle(self.image.name)
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea(dialog)
        scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        label = QLabel()
        label.setPixmap(picture)
        label.adjustSize()
        scroll.setWidget(label)
        layout.addWidget(scroll)
        screen_size = self.screen().availableGeometry().size()
        dialog.resize(min(picture.width() + 40, int(screen_size.width() * 0.9)),
                      min(picture.height() + 40, int(screen_size.height() * 0.9)))
        dialog.exec()
        dialog.deleteLater()


class _Row(QFrame):
    """One section: its screenshot beside the words that led to it.

    ``index`` is the saved section (or write-up part) this row shows, so a
    reordered storyboard saves in its new order.
    """

    def __init__(self, index: int, number: int, text: str, image: Path | None, *,
                 included: bool, stamp: str, can_omit: bool, line: str = "",
                 notes: tuple[str, ...] = (), defer_preview: bool = False):
        super().__init__()
        self.setObjectName("wlSection")
        self.index = index
        self.line = line
        self.image_path = image
        self._included_initial = included
        self.preview: _Preview | None = None
        row = QHBoxLayout(self)
        row.setContentsMargins(8, 12, 14, 12)
        row.setSpacing(10)
        self.grip = _Grip(self)
        row.addWidget(self.grip)
        self._row_layout = row
        self._picture_widget = self._picture(image, included, defer=defer_preview)
        row.addWidget(self._picture_widget, PREVIEW_STRETCH, Qt.AlignmentFlag.AlignTop)
        column = QVBoxLayout()
        column.setSpacing(8)
        self.step = QLabel(str(number))
        self.step.setObjectName("wlStep")
        self.step.setFixedSize(22, 22)
        self.step.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lead = [self.step]
        if stamp:
            label = QLabel(stamp)
            label.setObjectName("wlStamp")
            lead.append(label)
        self.check = SettingsSwitch()
        self.check.setChecked(included)
        self.check.setAccessibleName(f"Include {image.name}" if image else "No screenshot")
        if image and can_omit:
            include = QLabel("Include screenshot")
            include.setObjectName("wlInclude")
            # The switch drops under the step once the words are too narrow for
            # both, so a narrow storyboard never runs past its right edge.
            self.top: QWidget = Reflow(self._line(*lead, stretch=True),
                                       self._line(include, self.check),
                                       stacked_alignment=Qt.AlignmentFlag.AlignLeft)
        else:
            self.check.setEnabled(False)
            self.check.hide()
            self.top = self._line(*lead, stretch=True)
        column.addWidget(self.top)
        self.editor = _Editor(text, number)
        column.addWidget(self.editor)
        for note in notes:
            # Held for the agent: shown so Retry's input is visible, never edited.
            label = QLabel(f"Note for the agent · not in the document\n{note}")
            label.setObjectName("wlNote")
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            column.addWidget(label)
        column.addStretch(1)
        row.addLayout(column, WORDS_STRETCH)

    @staticmethod
    def _line(*widgets: QWidget, stretch: bool = False) -> QWidget:
        line = QWidget()
        line.setObjectName("wlRowLine")
        row = QHBoxLayout(line)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        for widget in widgets:
            row.addWidget(widget)
        if stretch:
            row.addStretch(1)
        return line

    def _make_placeholder(self, text: str) -> QLabel:
        empty = QLabel(text)
        empty.setObjectName("wlNoShot")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setWordWrap(True)
        empty.setMinimumWidth(PREVIEW_MIN_WIDTH)
        empty.setMaximumWidth(PREVIEW_SIZE.width())
        empty.setMinimumHeight(64)
        return empty

    def _picture(self, image: Path | None, included: bool, *, defer: bool = False) -> QWidget:
        if image is None:
            return self._make_placeholder("No screenshot")
        if defer:
            return self._make_placeholder("Loading screenshot…")
        shown = _preview(image, self.devicePixelRatioF())
        if shown is not None:
            self.preview = _Preview(image, shown, included)
            return self.preview
        # As wide as the screenshots in the other rows, so the words line up.
        return self._make_placeholder(f"{image.name} is missing")

    def apply_decoded_preview(self, image: QImage | None, ratio: float) -> _Preview | None:
        """Swap the deferred placeholder for the decoded screenshot (or missing notice)."""
        if self.image_path is None:
            return None
        included = self.check.isChecked() if self.check.isEnabled() else self._included_initial
        if image is not None and not image.isNull():
            pixmap = QPixmap.fromImage(image)
            pixmap.setDevicePixelRatio(ratio)
            replacement: QWidget = _Preview(self.image_path, pixmap, included)
            self.preview = replacement
        else:
            replacement = self._make_placeholder(f"{self.image_path.name} is missing")
            self.preview = None
        old = self._picture_widget
        idx = self._row_layout.indexOf(old)
        if idx >= 0:
            self._row_layout.insertWidget(idx, replacement, PREVIEW_STRETCH, Qt.AlignmentFlag.AlignTop)
            self._row_layout.removeWidget(old)
            old.hide()
            old.setParent(None)
            old.deleteLater()
            self._picture_widget = replacement
        return self.preview

    def set_number(self, number: int) -> None:
        self.step.setText(str(number))
        self.editor.setAccessibleName(f"Section {number} transcript")

    def show_included(self, on: bool) -> None:
        if self.preview is not None:
            self.preview.set_included(on)


class _Board(QWidget):
    """The rows in order; a row dropped on it moves to where it lands."""

    #: A row moved from one place to another (row positions, not saved indexes).
    moved = pyqtSignal(int, int)

    def __init__(self):
        super().__init__()
        self.setObjectName("wlBody")
        self.setAcceptDrops(True)
        self.rows: list[_Row] = []
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 6, 12)
        self.column.setSpacing(12)
        self._marker = QFrame(self)
        self._marker.setObjectName("wlDropMarker")
        self._marker.setFixedHeight(3)
        self._marker.hide()

    def _dragged(self, event) -> _Row | None:
        source = event.source()
        if (event.mimeData().hasFormat(_ROW_MIME) and isinstance(source, _Grip)
                and source.row in self.rows):
            return source.row
        return None

    def _slot(self, y: float) -> int:
        """Where a row dropped at ``y`` goes: the number of rows above it."""
        return sum(1 for row in self.rows if row.geometry().center().y() < y)

    def dragEnterEvent(self, event):
        if self._dragged(event) is not None:
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        if self._dragged(event) is None:
            return
        event.acceptProposedAction()
        slot = self._slot(event.position().y())
        gap = self.column.spacing() / 2
        if slot < len(self.rows):
            y = self.rows[slot].geometry().top() - gap
        else:
            y = self.rows[-1].geometry().bottom() + gap
        self._marker.setGeometry(0, round(y) - 1, self.width() - 6, 3)
        self._marker.show()
        self._marker.raise_()

    def dragLeaveEvent(self, event):
        self._marker.hide()

    def dropEvent(self, event):
        self._marker.hide()
        row = self._dragged(event)
        if row is None:
            return
        event.acceptProposedAction()
        start = self.rows.index(row)
        slot = self._slot(event.position().y())
        end = slot - 1 if slot > start else slot
        if end != start:
            self.moved.emit(start, end)


class _SplitChevron(QToolButton):
    """The menu half of the split Copy button, with a painted chevron."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("wlCopyCaret")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("More copy formats")
        self.setToolTip("Choose a format to copy or set as default")

    def sizeHint(self) -> QSize:
        # Height comes from the primary button beside it, so both halves match at any font scale.
        return QSize(30, 0)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(1.0 if self.isEnabled() else 0.7)
        painter.setPen(QPen(token_color("on-accent"), 1.5, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        cx, cy = self.width() / 2.0, self.height() / 2.0
        painter.drawLine(QPointF(cx - 3.2, cy - 1.5), QPointF(cx, cy + 1.8))
        painter.drawLine(QPointF(cx, cy + 1.8), QPointF(cx + 3.2, cy - 1.5))
        painter.end()


class _SplitCopyButton(QFrame):
    """Primary copy button joined to a dropdown for all copy formats."""

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("wlCopySplit")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.primary = QPushButton("Copy PDF")
        self.primary.setObjectName("wlCopyPrimary")
        self.primary.setCursor(Qt.CursorShape.PointingHandCursor)
        self.primary.setAutoDefault(False)
        self.primary.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.caret = _SplitChevron(self)
        row.addWidget(self.primary)
        row.addWidget(self.caret)


class _CopyFormatAction(QWidgetAction):
    """A one-time copy action with a separate button for saving the default."""

    def __init__(self, menu: QMenu, copy_format: str):
        super().__init__(menu)
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.copy = QPushButton()
        self.copy.setObjectName("wlCopyOnce")
        self.copy.setAutoDefault(False)
        self.copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy.clicked.connect(menu.close)
        self.copy.clicked.connect(self.trigger)
        self.star = QToolButton()
        self.star.setObjectName("wlCopyDefault")
        self.star.setCursor(Qt.CursorShape.PointingHandCursor)
        self.star.setFixedSize(30, 30)
        self.star.setIconSize(QSize(16, 16))
        layout.addWidget(self.copy, 1)
        layout.addWidget(self.star)
        self.setDefaultWidget(row)
        self.changed.connect(lambda: self.copy.setText(self.text()))
        set_copy_tip(self.copy, copy_format)
        set_copy_tip(self, copy_format)

    def set_preferred(self, preferred: bool, label: str) -> None:
        icon = "star-filled-amber" if preferred else "star-gray"
        self.star.setIcon(tabler_icon(f"{icon}{current_palette().css('icon-suffix')}.svg"))
        self.star.setAccessibleName(
            f"{label}, current default" if preferred else f"Set {label} as default")
        self.star.setToolTip("Default for the Copy button and on finish" if preferred
                             else "Set as default for the Copy button and on finish (Space)")


class _CopyFormatMenu(QMenu):
    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setToolTipsVisible(True)
        self.setStyleSheet(CONTEXT_MENU_STYLESHEET + """
            QPushButton#wlCopyOnce {
                background: transparent;
                color: @text;
                border: none;
                border-radius: 6px;
                padding: 8px 14px;
                font-size: 13px;
                text-align: left;
            }
            QPushButton#wlCopyOnce:hover, QPushButton#wlCopyOnce[menuActive="true"] {
                background: @accent;
                color: @on-accent;
            }
            QPushButton#wlCopyOnce:disabled { color: @text-secondary; }
            QToolButton#wlCopyDefault {
                background: transparent;
                border: none;
                border-radius: 6px;
                padding: 0px;
            }
            QToolButton#wlCopyDefault:hover { background: @slate-raised; }
        """)
        self.hovered.connect(self._highlight)
        self.aboutToHide.connect(lambda: self._highlight(None))

    def _highlight(self, active) -> None:
        for action in self.actions():
            set_style_property(action.copy, "menuActive", action is active)

    def keyPressEvent(self, event) -> None:
        action = self.activeAction()
        if event.key() == Qt.Key.Key_Space and action is not None and action.isEnabled():
            action.star.click()
            return
        super().keyPressEvent(event)


class _TitleBlock(QWidget):
    """Title and metadata: reports single-line width so Reflow stacks before wrapping the title."""

    def __init__(self, title: QLabel, meta_row: QWidget):
        super().__init__()
        self.setObjectName("wlHeaderBlock")
        self._title = title
        self._meta_row = meta_row
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(title)
        layout.addWidget(meta_row)

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        title_w = self._title.fontMetrics().horizontalAdvance(self._title.text())
        meta_w = self._meta_row.sizeHint().width()
        return QSize(max(hint.width(), title_w, meta_w), hint.height())


class _ActionGroup(QWidget):
    """The header actions: one line while they fit, wrapping once they don't."""

    _gap = 8

    def __init__(self, copy_split: _SplitCopyButton, send_button: SendButton,
                 open_button: QPushButton, more_button: QToolButton):
        super().__init__()
        self.setObjectName("wlActionGroup")
        self._copy_split = copy_split
        self._send_button = send_button
        self._open_button = open_button
        self._more_button = more_button
        self._flow = FlowLayout(self, spacing=self._gap)
        for widget in (copy_split, send_button, open_button, more_button):
            self._flow.addWidget(widget)

    def sizeHint(self) -> QSize:
        # One line's worth, so Reflow drops the group under the title before buttons wrap.
        width = self._flow.line_width()
        return QSize(width, self._flow.heightForWidth(width))

    @staticmethod
    def _button_width(button: QPushButton, text: str) -> int:
        """Measure another label with the button's current font and style."""
        button.ensurePolished()
        option = QStyleOptionButton()
        button.initStyleOption(option)
        option.text = text
        size = option.fontMetrics.size(Qt.TextFlag.TextShowMnemonic, text)
        if not option.icon.isNull():
            icon_width = option.iconSize.width() + 4
            size.setWidth(size.width() + icon_width if text else icon_width)
            size.setHeight(max(size.height(), option.iconSize.height()))
        return button.style().sizeFromContents(
            QStyle.ContentsType.CT_PushButton, option, size, button).width()

    def _width_for(self, copy_labels, open_text: str, send: bool = False) -> int:
        """The group's width, with or without ``Send to``."""
        primary = self._copy_split.primary
        width = (
            max(self._button_width(primary, label) for label in copy_labels)
            + self._copy_split.caret.sizeHint().width()
            + self._button_width(self._open_button, open_text)
            + self._more_button.sizeHint().width() + 2 * self._gap
        )
        if send:
            width += self._send_button.sizeHint().width() + self._gap
        return width

    def fit_labels(self, beside_title: int, row_width: int, copy_format: str, dirty: bool) -> bool:
        """Set the labels for the available space and return whether they need their own row."""
        full = {fmt: f"Save and {label[0].lower()}{label[1:]}" if dirty else label
                for fmt, label in _COPY_ACTIONS}
        # Until the header is actually shown and laid out, keep the full label
        # rather than shrinking against Qt's unshown default width.
        if not self._copy_split.isVisible():
            self._copy_split.primary.setText(full[copy_format])
            return False

        short = {fmt: f"Save && {label[0].lower()}{label[1:]}" if dirty else label
                 for fmt, label in _COMPACT_COPY_LABELS.items()}
        minimal = "Save && copy" if dirty else "Copy"
        # Measure each mode against its longest label so choosing a new format
        # never changes where the layout breaks.
        full_width = self._width_for(full.values(), "Open PDF")
        short_width = self._width_for(short.values(), "")
        minimal_width = self._width_for((minimal,), "")
        stacked = beside_title < minimal_width
        room = row_width if stacked else beside_title
        if room >= full_width:
            copy_text, open_text = full[copy_format], "Open PDF"
        elif room >= short_width:
            copy_text, open_text = short[copy_format], ""
        else:
            copy_text, open_text = minimal, ""
        # Send to takes room left once Copy has its words, ahead of Open PDF's
        # words; without room for it, ⋯ → Send to still sends.
        send = room >= self._width_for(full.values(), "Open PDF", True)
        if not send and room >= self._width_for(full.values(), "", True):
            send, open_text = True, ""
        self._copy_split.primary.setText(copy_text)
        self._send_button.setVisible(send)
        self._open_button.setText(open_text)
        return stacked


class _ReviewHeader(Reflow):
    """Try full labels, then compact controls, before moving actions below the title."""

    def __init__(self, title: QWidget, actions: _ActionGroup):
        self._copy_format = WalkthroughCopyFormat.PDF
        self._dirty = False
        super().__init__(title, actions, stacked_alignment=Qt.AlignmentFlag(0))

    def set_copy_format(self, copy_format: str, *, dirty: bool) -> None:
        self._copy_format = copy_format
        self._dirty = dirty
        self.refit()

    def _reflow(self) -> None:
        room = self.width() - self._natural_width(self._lead) - self._grid.horizontalSpacing()
        self._place(self._actions.fit_labels(room, self.width(), self._copy_format, self._dirty))

    def showEvent(self, event):
        super().showEvent(event)
        self.refit()

    def event(self, event):
        if event.type() == QEvent.Type.LayoutRequest:
            self.refit()
        return super().event(event)


class _SavedOnly:
    """The words were saved, but the write-up asked for after them was not redone."""

    def __init__(self, result, reason: str, view: tuple) -> None:
        self.result = result
        self.reason = reason
        self.view = view


SAVED = "Saved. Copy it again whenever you're ready."


class WalkthroughReview(QWidget):
    """Review, fix, reorder, copy and open one walkthrough."""

    _finished = pyqtSignal(object, str)
    #: Saved, written up again, recovered or deleted: the folder to show now,
    #: or None when it is gone.
    changed = pyqtSignal(object)
    #: Work started or ended off the UI thread; hosts hold their own controls meanwhile.
    busy_changed = pyqtSignal(bool)
    #: The user is done with this walkthrough here; it stays in the library.
    close_requested = pyqtSignal()
    #: The default was saved through the star beside a copy format.
    default_copy_format_changed = pyqtSignal(str)

    def __init__(self, parent=None, *, copy_files=None, recover=None, prepare_resume=None, resume=None,
                 acquire=None, release=None, submit=None, closable: bool = False):
        super().__init__(parent)
        self.setObjectName("walkthroughReview")
        self.setStyleSheet(_STYLE)
        self.bind(copy_files=copy_files, recover=recover, prepare_resume=prepare_resume, resume=resume, acquire=acquire,
                  release=release, submit=submit)
        self._busy = False
        self._dirty = False
        self._folder: Path | None = None
        self._written = False
        #: Whether the words as spoken show, rather than the AI write-up.
        self._spoken = True
        #: The earlier write-up that shows, or None for the latest.
        self._version: int | None = None
        #: The earlier write-ups kept, oldest first.
        self._earlier: list[int] = []
        #: What to show of a folder once the work in progress is done, as
        #: ``(folder, spoken, version)``, or None for what it opens on; it
        #: moves to ``_next`` when the work succeeds, for the host's show_folder.
        self._then: tuple | None = None
        self._next: tuple | None = None
        self._cancel = threading.Event()
        self._after_save = None
        self._enabled: list[bool] = []
        self._default_copy_format = resolve_walkthrough_copy_format(
            settings_manager.load_all_settings())
        self.board: _Board | None = None
        #: The send in flight, or 0: its answer is the one this review shows.
        self._send_token = 0
        self._preview_token = 0
        self._preview_cancel = threading.Event()
        self._preview_closed = threading.Event()
        self.destroyed.connect(self._preview_closed.set)
        self._finished.connect(self._done)
        relay().sent.connect(self._sent)
        _preview_relay().decoded.connect(self._on_preview_decoded)
        # One button, moved into whichever draft's banner shows; parked on the
        # widget in between so a replaced body never takes it along.
        self.recover_button = self._button("Recover draft", "wlPrimary", self._recover_draft)
        self.recover_button.hide()
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        column.addLayout(self._header(closable))
        column.addWidget(self._version_row())
        column.addWidget(self._notice_row())
        column.addSpacing(4)
        self.scroll = QScrollArea()
        self.scroll.setObjectName("wlScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        column.addWidget(self.scroll, 1)
        column.addWidget(self._save_bar())
        self.actions = [self.save_button, self.save_redo_button, self.discard_button,
                        self.copy_button, self.copy_caret,
                        self.copy_pdf_action, self.copy_agent_action, self.copy_both_action,
                        self.copy_markdown_action, self.copy_word_action,
                        self.send_button, self.send_menu_action,
                        self.open_button, self.open_word_button, self.folder_button,
                        self.retry_button, self.style_button, self.prompt_button,
                        self.delete_button, self.recover_button, self.close_button,
                        self.version_bar, self.version_picker]
        self.save_shortcut = QShortcut(QKeySequence.StandardKey.Save, self)
        self.save_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.save_shortcut.activated.connect(self._save)
        self._update_copy_controls()
        self.show_folder(None)

    def bind(self, *, copy_files=None, recover=None, prepare_resume=None, resume=None,
             acquire=None, release=None, submit=None):
        """What copying, recovery and the app's one-operation-at-a-time gate go through."""
        self._copy_files = copy_files
        self._recover = recover
        self._prepare_resume = prepare_resume
        self._resume = resume
        self._acquire = acquire or (lambda: None)
        self._release = release or (lambda: None)
        self._submit = submit

    # ---- building ----

    def _header(self, closable: bool) -> QHBoxLayout:
        """Single-row header: title and meta on the left, actions on the right."""
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        self.header_row = _ReviewHeader(self._title_block(), self._actions())
        head.addWidget(self.header_row, 1)
        self.close_button = self._icon_button("x-gray.svg", "Close walkthrough")
        self.close_button.setToolTip("Close. It stays under Walkthroughs in the side panel.")
        self.close_button.clicked.connect(self.close_requested)
        # Parented before either is shown: showing a widget with no parent
        # opens it as a window of its own, which flashed at startup.
        self._close_wrap = QWidget(self)
        self._close_wrap.setObjectName("wlCloseWrap")
        wrap = QVBoxLayout(self._close_wrap)
        wrap.setContentsMargins(0, 4, 0, 0)
        wrap.setSpacing(0)
        wrap.addWidget(self.close_button)
        self.close_button.setVisible(closable)
        self._close_wrap.setVisible(closable)
        head.addWidget(self._close_wrap, 0, Qt.AlignmentFlag.AlignTop)
        return head

    def _title_block(self) -> QWidget:
        self.title = QLabel("")
        self.title.setObjectName("wlTitle")
        self.title.setWordWrap(True)
        meta_row = QWidget()
        meta_row.setObjectName("wlRowLine")
        meta = QHBoxLayout(meta_row)
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(8)
        self.meta = QLabel("")
        self.meta.setObjectName("wlMeta")
        meta.addWidget(self.meta)
        self.kind = _pill("", "warning")
        meta.addWidget(self.kind)
        meta.addStretch(1)
        return _TitleBlock(self.title, meta_row)

    def _version_row(self) -> QWidget:
        """The AI write-up / As spoken toggle and version picker, shown only when written up."""
        self.version_row = QWidget()
        self.version_row.setObjectName("wlVersionRow")
        row = QHBoxLayout(self.version_row)
        row.setContentsMargins(0, 2, 0, 0)
        row.setSpacing(8)
        self.version_bar = SegmentedBar([(title, "") for title, _tip in VERSIONS], compact=True)
        for button, (_title, tip) in zip(self.version_bar.buttons, VERSIONS, strict=True):
            button.setToolTip(tip)
        self.version_bar.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.version_bar.setFixedWidth(VERSION_BAR_WIDTH)
        self.version_bar.setAccessibleName("Which version of the walkthrough shows")
        self.version_bar.activated.connect(self._on_version_chosen)
        row.addWidget(self.version_bar)
        # Once it has been written up more than once: which of them shows.
        self.version_picker = QToolButton()
        self.version_picker.setObjectName("wlVersionPicker")
        self.version_picker.setCursor(Qt.CursorShape.PointingHandCursor)
        self.version_picker.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.version_picker.setAccessibleName("Which write-up shows")
        self.version_picker.setToolTip("Each time it's written up again, the one before is "
                                       "kept here")
        self.version_menu = context_menu(self)
        self.version_picker.setMenu(self.version_menu)
        row.addWidget(self.version_picker)
        row.addStretch(1)
        self.version_row.hide()
        return self.version_row

    def _notice_row(self) -> QWidget:
        """Transient status feedback (copy, save, progress, errors); hidden when idle."""
        self.notice_row = QWidget()
        self.notice_row.setObjectName("wlNoticeRow")
        status = QHBoxLayout(self.notice_row)
        status.setContentsMargins(0, 0, 0, 0)
        status.setSpacing(8)
        self.notice = QLabel("")
        self.notice.setObjectName("wlNotice")
        self.notice.setWordWrap(True)
        status.addWidget(self.notice, 1)
        self.cancel_button = self._button("Cancel", "wlQuiet", self.cancel)
        self.cancel_button.hide()
        status.addWidget(self.cancel_button)
        self.notice_row.hide()
        return self.notice_row

    def _actions(self) -> _ActionGroup:
        """Split Copy button, Open PDF, and More."""
        self.copy_split = _SplitCopyButton(self)
        self.copy_button = self.copy_split.primary
        self.copy_caret = self.copy_split.caret
        self.copy_button.clicked.connect(self._copy_default)
        self.copy_menu = _CopyFormatMenu(self)
        self.copy_menu.aboutToShow.connect(self.sync_copy_format)
        self.copy_pdf_action = self._copy_menu_action(WalkthroughCopyFormat.PDF)
        self.copy_agent_action = self._copy_menu_action(WalkthroughCopyFormat.AGENT_TASK)
        self.copy_both_action = self._copy_menu_action(WalkthroughCopyFormat.BOTH)
        self.copy_markdown_action = self._copy_menu_action(WalkthroughCopyFormat.AGENT)
        self.copy_word_action = self._copy_menu_action(WalkthroughCopyFormat.WORD)
        self._copy_format_actions = (
            (WalkthroughCopyFormat.PDF, self.copy_pdf_action),
            (WalkthroughCopyFormat.AGENT_TASK, self.copy_agent_action),
            (WalkthroughCopyFormat.BOTH, self.copy_both_action),
            (WalkthroughCopyFormat.AGENT, self.copy_markdown_action),
            (WalkthroughCopyFormat.WORD, self.copy_word_action),
        )
        self.copy_caret.setMenu(self.copy_menu)
        self.send_button = SendButton(name="wlSendTo", chevron_color="text", chevron_inset=16)
        self.send_button.send_requested.connect(self._send)
        self.open_button = self._button("Open PDF", "wlSecondary", self._open)
        self.open_button.setIcon(design_icon("external-link-gray.svg"))
        self.open_button.setAccessibleName("Open PDF")
        self.open_button.setToolTip("Open PDF")
        self.more_button = self._icon_button("dots-gray.svg", "More")
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = context_menu(self)
        self.menu.setToolTipsVisible(True)
        self.open_word_button = self._menu_action("Open Word document", self._open_word)
        self.folder_button = self._menu_action("Show in folder", self._reveal)
        # The header's Send to menu, here too: the header drops it when narrow.
        self.send_button.send_menu.setTitle("Send to")
        self.send_menu_action = self.menu.addMenu(self.send_button.send_menu)
        self.menu.addSeparator()
        self.retry_button = self._menu_action("Redo AI write-up", self._retry)
        # Filled as it opens, so styles saved anywhere since show.
        self.style_menu = context_menu(self.menu)
        self.style_menu.aboutToShow.connect(self._fill_style_menu)
        self.style_button = self.menu.addMenu(self.style_menu)
        self.prompt_button = self._menu_action("Redo with a new prompt…", self._retry_with_prompt)
        self.menu.addSeparator()
        self.delete_button = self._menu_action("Delete…", self._delete)
        self.more_button.setMenu(self.menu)
        self.action_group = _ActionGroup(self.copy_split, self.send_button, self.open_button,
                                         self.more_button)
        return self.action_group

    def _copy_menu_action(self, copy_format: str) -> _CopyFormatAction:
        action = _CopyFormatAction(self.copy_menu, copy_format)
        action.triggered.connect(lambda: self._copy(copy_format))
        action.star.clicked.connect(lambda: self._choose_default_copy_format(copy_format))
        self.copy_menu.addAction(action)
        return action

    def _save_bar(self) -> QFrame:
        self.save_bar = QFrame()
        self.save_bar.setObjectName("wlSaveBar")
        row = QHBoxLayout(self.save_bar)
        row.setContentsMargins(16, 8, 8, 8)
        self.save_text = QLabel("")
        self.save_text.setObjectName("wlSaveText")
        self.save_text.setWordWrap(True)
        row.addWidget(self.save_text, 1)
        self.discard_button = self._button("Discard", "wlQuiet", self._discard)
        row.addWidget(self.discard_button)
        self.save_button = self._button("Save changes", "wlPrimary", self._save)
        row.addWidget(self.save_button)
        self.save_redo_button = self._button(
            "Save and redo write-up", "wlPrimary", lambda: self._save(redo=True))
        row.addWidget(self.save_redo_button)
        self.save_bar.hide()
        return self.save_bar

    def minimumSizeHint(self) -> QSize:
        # The header ignores its own width so actions drop below the title
        # and wrap on narrow windows, without squashing any single button.
        return super().minimumSizeHint().expandedTo(
            QSize(self.action_group.minimumSizeHint().width(), 0))

    def set_default_copy_format(self, copy_format: str) -> None:
        """Keep the split Copy button aligned with ``On finish, copy``."""
        self._default_copy_format = (
            copy_format if copy_format in _COPY_LABELS else WalkthroughCopyFormat.PDF
        )
        self._update_copy_controls()

    def sync_copy_format(self) -> None:
        """Reload the default copy format from settings."""
        self.set_default_copy_format(
            resolve_walkthrough_copy_format(settings_manager.load_all_settings()))

    def _choose_default_copy_format(self, copy_format: str) -> None:
        if copy_format == self._default_copy_format:
            return
        try:
            settings_manager.save_setting(SettingsKey.WALKTHROUGH_COPY_FORMAT, copy_format)
        except (OSError, ValueError):
            self.copy_menu.close()
            self._set_notice("Couldn't save the default copy format.")
            return
        self.set_default_copy_format(copy_format)
        self.default_copy_format_changed.emit(copy_format)

    def _active_copy_format(self) -> str:
        if (self._default_copy_format == WalkthroughCopyFormat.WORD
                and not self.copy_word_action.isEnabled()):
            return WalkthroughCopyFormat.PDF
        return self._default_copy_format

    def _update_copy_controls(self) -> None:
        fmt = self._active_copy_format()
        label = _COPY_LABELS[fmt]
        self.copy_button.setAccessibleName(
            f"Save and {label[0].lower()}{label[1:]}" if self._dirty else label)
        set_copy_tip(self.copy_button, fmt)
        for copy_format, action in self._copy_format_actions:
            action_label = _COPY_LABELS[copy_format]
            action.setText(
                f"Save and {action_label[0].lower()}{action_label[1:]}"
                if self._dirty else action_label)
            action.set_preferred(copy_format == self._default_copy_format, action_label)
        self.header_row.set_copy_format(fmt, dirty=self._dirty)

    def _set_notice(self, text: str) -> None:
        self.notice.setText(text)
        self.notice_row.setVisible(bool(text) or self._busy)

    def _button(self, text: str, name: str, slot) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(name)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        # Enter belongs to the editors, never to whichever button is first.
        button.setAutoDefault(False)
        button.clicked.connect(slot)
        return button

    def _icon_button(self, icon: str, name: str) -> QToolButton:
        button = QToolButton()
        button.setObjectName("wlIconButton")
        button.setIcon(design_icon(icon))
        button.setIconSize(QSize(18, 18))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setAccessibleName(name)
        button.setToolTip(name)
        return button

    def _menu_action(self, text: str, slot):
        action = self.menu.addAction(text)
        action.triggered.connect(slot)
        return action

    # ---- the walkthrough ----

    @property
    def folder(self) -> Path | None:
        return self._folder

    @property
    def rows(self) -> list[_Row]:
        return list(self.board.rows) if self.board is not None else []

    @property
    def _editors(self) -> list[_Editor]:
        return [row.editor for row in self.rows]

    @property
    def _checks(self) -> list[SettingsSwitch]:
        return [row.check for row in self.rows]

    def discard_changes(self) -> bool:
        """Whether there is nothing unsaved, or the user agrees to lose it."""
        return not self._dirty or QMessageBox.question(
            self, "Unsaved review", "Discard your unsaved review changes?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def show_folder(self, folder, *, spoken: bool | None = None,
                    version: int | None = None) -> None:
        """Show the walkthrough in ``folder`` (None: none), dropping unsaved edits.

        A written-up walkthrough opens on its latest write-up, which is what
        was copied, unless ``spoken`` asks for the words as spoken or
        ``version`` for an earlier write-up.
        """
        then, self._next = self._next, None
        if then is not None and spoken is None and version is None and folder is not None \
                and Path(folder) == then[0]:
            # Saved here: stay on the version that was saved.
            _folder, spoken, version = then
        self._set_dirty(False)
        self._folder = Path(folder) if folder else None
        self._written = bool(self._folder and library.written_up(self._folder))
        self._spoken = not self._written or bool(spoken)
        self._earlier = library.earlier_write_ups(self._folder) if self._written else []
        self._version = version if version in self._earlier and not self._spoken else None
        self.recover_button.hide()
        self.recover_button.setParent(self)
        board = _Board()
        board.moved.connect(self._move)
        ready = False
        draft = False
        walkthrough = None
        if self._folder:
            draft = (self._folder / library.DRAFT_NAME).exists()
            if draft:
                board.column.addWidget(self._draft_banner())
            try:
                walkthrough = library.load_document(self._folder)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                if not draft:
                    board.column.addWidget(
                        self._empty("This walkthrough can't be opened", friendly_error_message(exc))
                    )
            if walkthrough is not None:
                try:
                    rows = (self._spoken_rows(walkthrough) if self._spoken
                            else self._write_up_rows())
                except (OSError, ValueError) as exc:
                    board.column.addWidget(
                        self._empty("This walkthrough can't be opened", friendly_error_message(exc))
                    )
                else:
                    ready = True
                    for row in rows:
                        self._add_row(board, row)
                    self._start_preview_decode(board)
        else:
            board.column.addWidget(self._empty(
                "No walkthroughs yet",
                "Start one from the Walkthrough tab or the tray. Each one you finish is kept "
                "here, ready to review and copy again."))
        board.column.addStretch(1)
        self.board = board
        old = self.scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        self.scroll.setWidget(board)
        self.sync_copy_format()
        self._show_header(walkthrough, draft)
        self._show_actions(ready, draft)

    def _start_preview_decode(self, board: _Board) -> None:
        self._preview_cancel.set()
        canceled = threading.Event()
        self._preview_cancel = canceled
        token = next(_preview_tokens)
        self._preview_token = token
        ratio = max(1.0, float(self.devicePixelRatioF()))
        jobs = [
            (pos, row.image_path)
            for pos, row in enumerate(board.rows)
            if row.image_path is not None and row.preview is None
        ]
        if not jobs:
            return
        closed = self._preview_closed
        decoded = _preview_relay().decoded

        def work() -> None:
            for pos, path in jobs:
                if canceled.is_set() or closed.is_set():
                    return
                image = _preview_image(path, ratio)
                if canceled.is_set() or closed.is_set():
                    return
                decoded.emit(token, pos, image, ratio)

        threading.Thread(target=work, name="walkthrough-preview-decode", daemon=True).start()

    def _on_preview_decoded(self, token: int, pos: int, image, ratio: float) -> None:
        if token != self._preview_token or self.board is None:
            return
        if pos < 0 or pos >= len(self.board.rows):
            return
        row = self.board.rows[pos]
        preview = row.apply_decoded_preview(image, ratio)
        if preview is not None:
            preview.copy_requested.connect(self._copy_screenshot)

    def _spoken_rows(self, walkthrough) -> list[_Row]:
        rows = []
        for index, section in enumerate(walkthrough.sections):
            image = section.shot or section.omitted
            stamp = ""
            if section.kept_at_s is not None:
                stamp = (f"Screenshot at {clock(section.kept_at_s)}" if image
                         else f"Until {clock(section.kept_at_s)}")
            rows.append(_Row(index, index + 1, section.text, image,
                             included=section.shot is not None, stamp=stamp, can_omit=True,
                             notes=section.notes, defer_preview=True))
        return rows

    def _write_up_rows(self) -> list[_Row]:
        name = library.write_up_names(self._version)[0]
        text = library.local_file(self._folder, name).read_text(encoding="utf-8")
        rows = []
        for index, (words, line) in enumerate(library.write_up_parts(text)):
            image = library.write_up_shot(self._folder, line) if line else None
            rows.append(_Row(index, index + 1, words, image, included=True,
                             stamp="", can_omit=False, line=line, defer_preview=True))
        return rows

    def _add_row(self, board: _Board, row: _Row) -> None:
        board.rows.append(row)
        board.column.addWidget(row)
        row.editor.textChanged.connect(self._changed)
        row.editor.nudged.connect(lambda step, r=row: self._nudge(r, step))
        row.check.toggled.connect(row.show_included)
        row.check.toggled.connect(self._changed)
        if row.preview is not None:
            row.preview.copy_requested.connect(self._copy_screenshot)

    def _show_header(self, walkthrough, draft: bool) -> None:
        folder = self._folder
        when = _started(folder, walkthrough) if folder else None
        has = folder is not None
        self.title.setText(f"{when:%A, %B} {when.day} · {_time(when)}" if when else (
            folder.name if has else ""))
        if walkthrough is not None:
            count = sum(1 for section in walkthrough.sections if section.shot)
            self.meta.setText(f"{_shots(count)} · {clock(walkthrough.duration_s)}")
        else:
            self.meta.setText("Not finished yet" if draft else "")
        self.kind.setText("Interrupted" if draft else "")
        self.kind.setVisible(has and draft)
        show_versions = self._written and walkthrough is not None
        self.version_row.setVisible(show_versions)
        self.version_bar.setVisible(show_versions)
        self.version_bar.setCurrentIndex(1 if self._spoken else 0)
        self._show_versions(walkthrough is not None)
        redo = "Redo" if self._written else "Write up"
        self.retry_button.setText("Redo AI write-up" if self._written else "Write up with AI")
        self.style_menu.setTitle(f"{redo} as")
        self.prompt_button.setText(f"{redo} with a new prompt…")
        self.title.setVisible(has)
        if not self._busy:
            self._set_notice("")

    def _show_versions(self, loaded: bool) -> None:
        """The picker of write-ups, when there is more than one and one shows."""
        self.version_menu.clear()
        shown = loaded and not self._spoken and bool(self._earlier)
        self.version_picker.setVisible(shown)
        if not shown:
            return
        latest = self._earlier[-1] + 1
        current = self._version or latest
        self.version_picker.setText(f"Version {current} of {latest}  ▾")
        group = QActionGroup(self.version_menu)
        for version in [None, *reversed(self._earlier)]:
            number = version or latest
            label = f"Version {number}"
            when = self._written_at(version)
            if when:
                label += f" · {when}"
            if version is None:
                label += " (latest)"
            action = self.version_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(version == self._version)
            group.addAction(action)
            action.triggered.connect(
                lambda _checked=False, chosen=version: self._on_write_up_chosen(chosen))

    def _written_at(self, version: int | None) -> str:
        """When write-up ``version`` was last written, as the picker says it, or ""."""
        try:
            stamp = (self._folder / library.write_up_names(version)[0]).stat().st_mtime
        except OSError:
            return ""
        when = datetime.fromtimestamp(stamp)
        if when.date() == date.today():
            return _time(when)
        return f"{when:%b} {when.day}, {_time(when)}"

    def _show_actions(self, ready: bool, draft: bool) -> None:
        folder = self._folder
        # Work off the UI thread turned everything off; what follows turns
        # back off only what this walkthrough can't use.
        for widget in self.actions:
            widget.setEnabled(True)
        for button in (self.save_button, self.discard_button, self.copy_button, self.copy_caret,
                       self.copy_pdf_action, self.copy_agent_action, self.copy_both_action,
                       self.copy_markdown_action, self.retry_button, self.style_button,
                       self.prompt_button, self.open_button,
                       self.send_button, self.send_menu_action):
            button.setEnabled(ready)
        # A draft has no document yet: nothing to copy, send, open or edit.
        for widget in (self.copy_split, self.send_button, self.open_button):
            widget.setVisible(ready)
        if ready:
            self.send_button.look_ahead()
        if not ready and not self._busy:
            self._set_notice("")
        # Walkthroughs from before Word documents have none until Review saves them.
        word = ready and self._result_docx().is_file()
        self.copy_word_action.setEnabled(word)
        self.open_word_button.setEnabled(word)
        self.recover_button.setEnabled(bool(draft and self._recover and folder))
        self.folder_button.setEnabled(folder is not None)
        self.delete_button.setEnabled(folder is not None)
        self.more_button.setVisible(folder is not None)
        self._update_copy_controls()

    def _result_pdf(self) -> Path:
        if self._spoken:
            return self._folder / "walkthrough.pdf"
        return self._folder / library.write_up_names(self._version)[1]

    def _result_docx(self) -> Path:
        return self._result_pdf().with_suffix(".docx")

    def _draft_banner(self) -> QFrame:
        banner = QFrame()
        banner.setObjectName("wlBanner")
        row = QHBoxLayout(banner)
        row.setContentsMargins(16, 14, 14, 14)
        row.setSpacing(12)
        text = QVBoxLayout()
        text.setSpacing(3)
        title = QLabel("This walkthrough was interrupted")
        title.setObjectName("wlBannerTitle")
        text.addWidget(title)
        has_audio = library.draft_has_audio(self._folder)
        body = QLabel("Continue adding steps, or recover a document from the audio and screenshots already saved."
                      if has_audio else
                      "Recover draft looks for this recording again. If you already have "
                      "its WAV file, choose it to reconnect it to these screenshots.")
        body.setObjectName("wlBannerBody")
        body.setWordWrap(True)
        text.addWidget(body)
        row.addLayout(text, 1)
        actions = QVBoxLayout()
        row.addLayout(actions)
        if self._prepare_resume and self._resume:
            actions.addWidget(self._button("Resume recording", "wlPrimary", self._resume_draft))
        if not has_audio and self._recover:
            choose = self._button("Choose WAV…", "wlSecondary", self._choose_draft_audio)
            actions.addWidget(choose)
            folder = self._folder
            actions.addWidget(self._button("Open capture folder", "wlSecondary",
                                           lambda: open_folder_in_file_manager(str(folder))))
        actions.addWidget(self.recover_button)
        self.recover_button.show()
        return banner

    def _empty(self, heading: str, text: str) -> QWidget:
        widget = QWidget()
        column = QVBoxLayout(widget)
        column.setContentsMargins(0, 60, 0, 0)
        column.setSpacing(6)
        title = QLabel(heading)
        title.setObjectName("wlEmptyTitle")
        title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(title)
        body = QLabel(text)
        body.setObjectName("wlEmptyBody")
        body.setWordWrap(True)
        body.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        column.addWidget(body)
        column.addStretch(1)
        return widget

    # ---- editing ----

    def _changed(self, *_):
        self._set_dirty(True)

    def _set_dirty(self, dirty: bool) -> None:
        self._dirty = dirty
        # The write-ups came from the old words: they stay, and redoing adds one.
        redo = dirty and self._spoken and self._written
        if redo:
            self.save_text.setText("Saving rebuilds the PDF and Word document. Your AI write-ups stay as they "
                                   "are; redo it to write up the new words as well.")
        else:
            self.save_text.setText("You have unsaved edits. Saving rebuilds the PDF and Word document.")
        self.save_button.setObjectName("wlSecondary" if redo else "wlPrimary")
        self.save_button.style().unpolish(self.save_button)
        self.save_button.style().polish(self.save_button)
        self.save_redo_button.setVisible(redo)
        self.save_bar.setVisible(dirty)
        self.save_shortcut.setEnabled(dirty)
        redo_label = "Redo AI write-up" if self._written else "Write up with AI"
        redo = "Redo" if self._written else "Write up"
        self.style_menu.setTitle(f"Save and {redo.lower()} as" if dirty else f"{redo} as")
        for button, label in (
            (self.retry_button, redo_label), (self.prompt_button, f"{redo} with a new prompt…"),
        ):
            button.setText(f"Save and {label[0].lower()}{label[1:]}" if dirty else label)
        self._update_copy_controls()

    def _discard(self):
        self.show_folder(self._folder, spoken=self._spoken, version=self._version)

    def _move(self, start: int, end: int) -> None:
        board = self.board
        # Rows sit together after any banner, from the first row's place on.
        base = board.column.indexOf(board.rows[0])
        row = board.rows.pop(start)
        board.rows.insert(end, row)
        board.column.removeWidget(row)
        board.column.insertWidget(base + end, row)
        for number, each in enumerate(board.rows, 1):
            each.set_number(number)
        self._changed()

    def _nudge(self, row: _Row, step: int) -> None:
        rows = self.board.rows
        start = rows.index(row)
        end = start + step
        if 0 <= end < len(rows):
            self._move(start, end)
            row.editor.setFocus()
            self.scroll.ensureWidgetVisible(row)

    def _on_version_chosen(self, index: int) -> None:
        spoken = index == 1
        if spoken == self._spoken:
            return
        if not self.discard_changes():
            self.version_bar.setCurrentIndex(1 if self._spoken else 0)
            return
        self.show_folder(self._folder, spoken=spoken)

    def _on_write_up_chosen(self, version: int | None) -> None:
        if version == self._version and not self._spoken:
            return
        if not self.discard_changes():
            self._show_versions(True)
            return
        self.show_folder(self._folder, spoken=False, version=version)

    # ---- work off the UI thread ----

    def run(self, operation, *, then: tuple | None = None, done: str = SAVED, after_save=None) -> None:
        """Run ``operation`` on a worker behind the app's gate, then show what it left.

        ``then`` is ``(spoken, version)`` to show of this folder afterwards,
        when not what it opens on; ``done`` is what the notice says after.
        ``after_save`` receives the saved result on the Qt thread.
        """
        if self._busy:
            return
        self._done_text = done
        self._then = (self._folder, *then) if then is not None and self._folder else None
        error = self._acquire()
        if error:
            self._set_notice(error)
            return
        self._after_save = after_save
        self._busy = True
        self.busy_changed.emit(True)
        self._enabled = [button.isEnabled() for button in self.actions]
        self._cancel = threading.Event()
        self.scroll.setEnabled(False)
        for button in self.actions:
            button.setEnabled(False)
        self.cancel_button.show()
        self._set_notice("Working… Your saved documents stay as they are if this fails.")
        def work():
            result, error = None, ""
            try:
                if self._cancel.is_set():
                    raise RuntimeError("canceled")
                result = operation()
            except Exception as exc:
                if not self._cancel.is_set():
                    logger.warning("Walkthrough review operation failed", exc_info=True)
                error = str(exc) or type(exc).__name__
            self._finished.emit(result, error)
        try:
            if self._submit is not None:
                self._submit(work)
            else:
                threading.Thread(target=work, name="walkthrough-review", daemon=True).start()
        except Exception as exc:
            logger.warning("Could not start the walkthrough review operation", exc_info=True)
            self._done(None, str(exc))

    def _done(self, result, error):
        after_save, self._after_save = self._after_save, None
        self._busy = False
        self._release()
        self.scroll.setEnabled(True)
        self.cancel_button.hide()
        self.busy_changed.emit(False)
        if error:
            self._then = None
            # Preserve unsaved editor contents after a failed regeneration.
            for button, enabled in zip(self.actions, self._enabled, strict=True):
                button.setEnabled(enabled)
            self._set_notice(f"Couldn't finish: {error}")
            return
        done = self._done_text
        if isinstance(result, _SavedOnly):
            # The save is on disk: reload it so a second save can't apply the
            # same reordering twice, and say the write-up is as it was.
            done = f"Saved, but the write-up wasn't redone: {result.reason}"
            if self._folder is not None:
                self._then = (self._folder, *result.view)
            result = result.result
        folder = getattr(result, "folder", self._folder)
        shown = Path(folder) if folder is not None and Path(folder).is_dir() else None
        self._next, self._then = self._then, None
        self._set_dirty(False)
        # The host shows what to see next: this folder, or another once it's gone.
        self.changed.emit(shown)
        self._set_notice(done)
        if after_save is not None:
            after_save(result)

    def cancel(self) -> None:
        """Stop the work in progress as soon as it safely can."""
        if self._busy:
            self._cancel.set()
            self._set_notice("Stopping safely…")

    # ---- actions ----

    def _save(self, redo: bool = False, *, instructions=None, after_save=None):
        if not self._folder or not self._dirty or self._busy:
            return
        folder = self._folder
        if not self._spoken:
            parts = [(row.editor.toPlainText(), row.line) for row in self.rows]
            version = self._version

            def save_review():
                return library.save_write_up(folder, library.join_write_up(parts), version=version)

            then = (False, version)
        else:
            texts = [row.editor.toPlainText() for row in self.rows]
            keep = [row.check.isChecked() for row in self.rows]
            order = [row.index for row in self.rows]

            def save_review():
                return library.save_review(folder, texts, keep, order)

            then = (True, None)

        def save():
            result = save_review()
            if redo:
                try:
                    return library.retry_write_up(folder, instructions=instructions, cancel_event=self._cancel)
                except Exception as exc:
                    if not self._cancel.is_set():
                        logger.warning("Walkthrough write-up redo failed after saving",
                                       exc_info=True)
                    return _SavedOnly(result, str(exc), then)
            return result
        # Redone, the new write-up shows; otherwise the words just saved stay.
        self.run(save, then=None if redo else then, after_save=after_save)

    def _copy_default(self) -> None:
        self._copy(self._active_copy_format())

    def _copy(self, copy_format):
        if self._busy or not self._folder or not self._copy_files:
            return
        if self._dirty:
            self._save(after_save=lambda result: self._copy_result(result, copy_format))
            return
        try:
            result = library.load_result(self._folder, spoken=self._spoken, version=self._version)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._set_notice(friendly_error_message(exc))
            return
        self._copy_result(result, copy_format)

    def _copy_result(self, result, copy_format) -> None:
        try:
            files, text = result.clipboard(copy_format)
            ok = self._copy_files(files, text=text)
            if ok:
                self._set_notice(_COPIED[copy_format])
            else:
                self._set_notice("Copying failed. Show it in its folder to attach the file.")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._set_notice(friendly_error_message(exc))

    def _send(self, dest) -> None:
        """Send the version shown to ``dest``, saving edits first as copying does."""
        if self._busy or self._send_token or not self._folder:
            return
        if self._dirty:
            self._save(after_save=lambda result: self._send_result(result, dest))
            return
        try:
            result = library.load_result(self._folder, spoken=self._spoken, version=self._version)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._set_notice(friendly_error_message(exc))
            return
        self._send_result(result, dest)

    def _send_result(self, result, dest) -> None:
        self._set_notice(f"Sending to {dest.name}…")
        self._send_token = start_send(result, dest)

    def _sent(self, token: int, _ok: bool, message: str) -> None:
        if token == self._send_token:
            self._send_token = 0
            self._set_notice(message)

    def _copy_screenshot(self, path: Path) -> None:
        """Copy one screenshot as a fresh snap is copied: the picture, its file and its path.

        Screenshots are never rewritten by a save, so unsaved edits don't hold this up.
        """
        image = QImage(str(path))
        if image.isNull():
            self._set_notice(f"Couldn't read {path.name}.")
            return
        if self._copy_files is not None:
            ok = self._copy_files([path], text=str(path), image=image)
        else:
            data = QMimeData()
            data.setUrls([QUrl.fromLocalFile(str(path))])
            data.setText(str(path))
            data.setImageData(image)
            QApplication.clipboard().setMimeData(data)
            ok = True
        self._set_notice("Screenshot copied." if ok else "Couldn't copy the screenshot.")

    def _retry(self):
        self._redo(None)

    def _redo(self, instructions: str | None):
        """Write it up again: with ``instructions``, or Settings' prompt when None."""
        if self._folder and not self._dirty:
            folder = self._folder
            self.run(lambda: library.retry_write_up(
                folder, instructions=instructions, cancel_event=self._cancel))
        elif self._dirty:
            self._save(redo=True, instructions=instructions)

    def _fill_style_menu(self) -> None:
        from services.walkthrough.styles import load_styles

        self.style_menu.clear()
        for style in load_styles(settings_manager.load_all_settings()):
            action = self.style_menu.addAction(style.name)
            action.setToolTip(style.instructions)
            action.triggered.connect(
                lambda _checked=False, words=style.instructions: self._redo(words))
        self.style_menu.setToolTipsVisible(True)

    def _retry_with_prompt(self):
        from ui_qt.dialogs.write_up_prompt_dialog import WriteUpPromptDialog

        if not self._folder:
            return
        prompt = (resolve_walkthrough_write_up_instructions(settings_manager.load_all_settings())
                  or DEFAULT_INSTRUCTIONS)
        dialog = WriteUpPromptDialog(prompt, self, written=self._written)
        if dialog.exec():
            self._redo(dialog.prompt_text())

    def _recover_draft(self):
        if self._folder and self._recover:
            folder = self._folder
            if library.draft_has_audio(folder):
                self._start_recovery(folder)
                return
            from config import config
            from services.storage.storage_paths import recordings_dir

            self.run(lambda: library.find_draft_audio(
                folder, Path(recordings_dir()), recording_file=config.RECORDED_AUDIO_FILE),
                after_save=lambda _: self._start_recovery(folder) if not self._cancel.is_set() else None)

    def _resume_draft(self):
        from config import config
        from services.storage.storage_paths import recordings_dir

        folder = self._folder
        def prepare():
            library.find_draft_audio(folder, Path(recordings_dir()),
                                     recording_file=config.RECORDED_AUDIO_FILE)
            return self._prepare_resume(folder, self._cancel)

        def start(prepared):
            if self._cancel.is_set():
                prepared.discard()
                self._set_notice("Resume canceled. Your draft is saved.")
            elif self._resume(prepared):
                self._set_notice("Recording resumed.")
            else:
                self._set_notice("Recording could not start. Your draft is saved.")
        self.run(prepare, after_save=start)

    def _choose_draft_audio(self):
        from services.storage.storage_paths import recordings_dir

        folder = self._folder
        path, _ = QFileDialog.getOpenFileName(self, "Choose this walkthrough's recording",
                                              recordings_dir(), "WAV recordings (*.wav)")
        if path:
            self.run(lambda: library.attach_draft_audio(folder, Path(path)),
                     done="Recording attached. Resume recording or recover the draft.")

    def _start_recovery(self, folder):
        error = self._recover(str(folder))
        if isinstance(error, str) and error:
            self._set_notice(error)
            return
        self._set_notice("Recovering. It appears here once it's transcribed.")

    def _open(self):
        if self._folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._result_pdf())))

    def _open_word(self):
        if self._folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._result_docx())))

    def _reveal(self):
        if self._folder:
            reveal_in_file_manager(str(self._result_pdf()))

    def _delete(self):
        if self._folder and QMessageBox.question(
            self, "Delete walkthrough", "Permanently delete this walkthrough, its audio and screenshots?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            folder = self._folder
            self.run(lambda: library.delete_entry(folder), done="Deleted.")
