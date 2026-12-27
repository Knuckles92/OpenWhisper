"""The Remote engine page's parts: who does each job, and who may use this computer.

* ``LinkCard`` draws this computer, the wire and the paired host.
* ``RouteRow`` is one job with a two-way ``RouteSwitch``: here, or there.
* ``SwitchRow`` is one permission inside a card, with a tile's API.
* ``FoldSection`` keeps rarely changed settings to one line until opened.
"""
from __future__ import annotations

import socket
from typing import Optional

from PyQt6.QtCore import QEvent, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QIcon, QMouseEvent
from PyQt6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.icons import design_icon
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.buttons import literal_ampersands
from ui_qt.widgets.context_menu import context_menu
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.reflow import Reflow
from ui_qt.widgets.remote_link import RemoteLinkGlyph
from ui_qt.widgets.settings_switch import SettingsSwitch
from ui_qt.widgets.wrapped_label import WrappedLabel

ICON_SIZE = 18


def _scaled(value: int) -> int:
    return round(value * current_ui_font_scale())


def icon_label(icon: Optional[QIcon], size: int = ICON_SIZE) -> QLabel:
    label = QLabel()
    label.setObjectName("remoteRowIcon")
    label.setFixedSize(size, size)
    if icon is not None:
        label.setPixmap(icon.pixmap(size, size))
    return label


def text_label(text: str, name: str, cls=WrappedLabel) -> QLabel:
    label = cls(text)
    label.setObjectName(name)
    return label


class MoreButton(QPushButton):
    """A quiet ⋯ button that opens its own menu."""

    def __init__(self, accessible_name: str, parent=None):
        super().__init__(parent)
        self.setObjectName("remoteMoreButton")
        self.setIcon(design_icon("dots-gray.svg"))
        self.setIconSize(QSize(18, 18))
        self.setFixedSize(32, 32)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(accessible_name)
        self.setToolTip(accessible_name)
        self._menu = context_menu(self)
        self.setMenu(self._menu)

    @property
    def entries(self) -> QMenu:
        return self._menu


class RouteSwitch(QFrame):
    """A two-way switch: this computer, or the host. Checked means the host.

    It has the parts of the ``QAbstractButton`` API a settings switch is used
    through, so a job can be bound like any other on/off setting.
    """

    toggled = pyqtSignal(bool)

    #: The host's name is cut in the middle past this, so rows line up.
    HOST_NAME_WIDTH = 150

    def __init__(self, job: str, parent=None):
        super().__init__(parent)
        self.setObjectName("recordsLocationSwitch")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._job = job
        self._host = "Host"
        layout = QGridLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(2)
        self._group = QButtonGroup(self)
        self.here_button = self._button("This computer", 0)
        # Only a job sent away takes the accent.
        self.here_button.setProperty("side", "here")
        self.host_button = self._button("Host", 1)
        for column, button in enumerate((self.here_button, self.host_button)):
            layout.addWidget(button, 0, column)
            layout.setColumnStretch(column, 1)
        self.here_button.setChecked(True)
        self._checked = False
        self._group.idClicked.connect(lambda index: self.setChecked(bool(index)))
        self.set_host_name("Host")

    def _button(self, label: str, index: int) -> QPushButton:
        button = QPushButton(label)
        button.setObjectName("recordsLocationBtn")
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setMinimumHeight(28)
        self._group.addButton(button, index)
        return button

    def set_host_name(self, name: str) -> None:
        self._host = name
        self.host_button.setText(literal_ampersands(self.host_button.fontMetrics().elidedText(
            name, Qt.TextElideMode.ElideMiddle, _scaled(self.HOST_NAME_WIDTH))))
        self.host_button.setToolTip(name)
        self.here_button.setAccessibleName(f"{self._job}: this computer")
        self.host_button.setAccessibleName(f"{self._job}: {name}")
        # One width for both, so the accent half never jumps as it moves.
        width = max(self.here_button.sizeHint().width(), self.host_button.sizeHint().width())
        for button in (self.here_button, self.host_button):
            button.setMinimumWidth(width)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, checked: bool) -> None:
        checked = bool(checked)
        (self.host_button if checked else self.here_button).setChecked(True)
        if checked != self._checked:
            self._checked = checked
            self.toggled.emit(checked)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "_checked"):
            for button in (self.here_button, self.host_button):
                button.setMinimumWidth(0)
            self.set_host_name(self._host)


class RouteRow(QFrame):
    """One job: what it is, what does it now, and where to move it."""

    def __init__(self, job: str, title: str, icon: Optional[QIcon], control: QWidget, parent=None):
        super().__init__(parent)
        self.job = job
        self.setObjectName("remoteRouteRow")
        self.setProperty("tileId", f"remoteRoute_{job}")
        self._column = QVBoxLayout(self)
        self._column.setContentsMargins(16, 8, 14, 8)
        self._column.setSpacing(6)

        lead = QWidget()
        lead.setObjectName("remotePlain")
        lead_layout = QHBoxLayout(lead)
        lead_layout.setContentsMargins(0, 0, 0, 0)
        lead_layout.setSpacing(12)
        lead_layout.addWidget(icon_label(icon))
        words = QVBoxLayout()
        words.setSpacing(1)
        self.title_label = text_label(title, "remoteRowTitle")
        self.detail_label = text_label("", "remoteRowDetail")
        words.addWidget(self.title_label)
        words.addWidget(self.detail_label)
        lead_layout.addLayout(words, stretch=1)
        self.control = control
        self.row = Reflow(lead, control, lead_width=190)
        self._column.addWidget(self.row)

    def set_detail(self, text: str, tone: str = "") -> None:
        self.detail_label.setText(text)
        set_style_property(self.detail_label, "tone", tone)

    def add_body(self, widget: QWidget) -> None:
        """Put ``widget`` under the row, lined up with its text."""
        holder = QHBoxLayout()
        holder.setContentsMargins(ICON_SIZE + 12, 0, 0, 0)
        holder.addWidget(widget)
        self._column.addLayout(holder)


class SwitchRow(QFrame):
    """An on/off setting as a line inside a card, used like a ``SettingTile``.

    The explanation is a tooltip and the switch's accessible description, or
    a second line with ``explain``.
    """

    def __init__(self, title: str, description: str, icon: Optional[QIcon] = None,
                 *, explain: bool = False, parent=None):
        super().__init__(parent)
        self.setObjectName("remoteSwitchRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 5, 0, 5)
        layout.setSpacing(12)
        if icon is not None:
            layout.addWidget(icon_label(icon))
        words = QVBoxLayout()
        words.setSpacing(1)
        self.title_label = text_label(title, "remoteRowTitle")
        self.description_label = text_label("", "remoteRowDetail")
        self.description_label.setVisible(explain)
        words.addWidget(self.title_label)
        words.addWidget(self.description_label)
        layout.addLayout(words, stretch=1)
        self.checkbox = SettingsSwitch()
        self.checkbox.setObjectName("settingsTileCheck")
        self.checkbox.setAccessibleName(title)
        self.checkbox.toggled.connect(self._sync_checked_property)
        layout.addWidget(self.checkbox)
        self.set_description(description)
        self.setProperty("checked", False)

    def set_description(self, text: str) -> None:
        self.description_label.setText(text)
        self.checkbox.setAccessibleDescription(text)
        self.setToolTip("" if self.description_label.isVisibleTo(self) else text)

    def _sync_checked_property(self, checked: bool) -> None:
        set_style_property(self, "checked", bool(checked))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self.checkbox.toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class ReflowGrid(QWidget):
    """Equal columns that fold into one when the card is too narrow for two."""

    def __init__(self, widgets, *, columns: int = 2, column_width: int = 250,
                 spacing: int = 26, parent=None):
        super().__init__(parent)
        self.setObjectName("remotePlain")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._widgets = list(widgets)
        self._most = columns
        self._column_width = column_width
        self._columns = 0
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(spacing)
        self._grid.setVerticalSpacing(0)
        self._place(columns)

    @property
    def columns(self) -> int:
        return self._columns

    def _place(self, columns: int) -> None:
        if columns == self._columns:
            return
        self._columns = columns
        for widget in self._widgets:
            self._grid.removeWidget(widget)
        for index, widget in enumerate(self._widgets):
            self._grid.addWidget(widget, index // columns, index % columns)
        for column in range(self._most):
            self._grid.setColumnStretch(column, 1 if column < columns else 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        gap = self._grid.horizontalSpacing()
        fits = (self.width() + gap) // (_scaled(self._column_width) + gap)
        self._place(max(1, min(self._most, fits)))


class CardFrame(QFrame):
    """A Settings card whose rows run edge to edge."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsTile")
        self.setProperty("kind", "field")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(1, 1, 1, 1)
        self.column.setSpacing(0)

    def add_heading(self, title: str, *actions: QWidget) -> QLabel:
        heading = QWidget()
        heading.setObjectName("remotePlain")
        row = QHBoxLayout(heading)
        row.setContentsMargins(16, 7, 10, 7)
        row.setSpacing(8)
        label = text_label(title, "remoteCardTitle")
        row.addWidget(label, stretch=1)
        for action in actions:
            row.addWidget(action)
        self.column.addWidget(heading)
        return label

    def add_padded(self, widget: QWidget, *, top: int = 8, bottom: int = 12) -> QWidget:
        """Add ``widget`` inside the card's side margins. Returns its holder."""
        holder = QWidget()
        holder.setObjectName("remotePlain")
        layout = QVBoxLayout(holder)
        layout.setContentsMargins(16, top, 16, bottom)
        layout.addWidget(widget)
        self.column.addWidget(holder)
        return holder


class LinkCard(CardFrame):
    """This computer, the wire, and the paired host with its menu."""

    reconnect_requested = pyqtSignal()

    #: Narrower than this at 100% text, the names would be cut to a few letters.
    BOTH_ENDS_WIDTH = 480

    def __init__(self, more: QWidget, parent=None):
        super().__init__(parent)
        self.column.setContentsMargins(16, 12, 10, 12)
        self.column.setSpacing(6)
        self.diagram = QWidget()
        self.diagram.setObjectName("remotePairedRow")
        row = QHBoxLayout(self.diagram)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self.here_name = text_label("This computer", "remoteEndName", ElidingLabel)
        self.here_detail = text_label(socket.gethostname(), "remoteRowDetail", ElidingLabel)
        self.host_name = text_label("", "remoteEndName", ElidingLabel)
        self.host_state = text_label("", "remoteLinkState", ElidingLabel)
        self.jobs_label = text_label("", "remoteRowDetail", ElidingLabel)
        self.route_label = text_label("", "remoteRowDetail", ElidingLabel)
        self.wire = RemoteLinkGlyph(wire_only=True)
        self.wire.setMinimumWidth(48)
        self.wire.clicked.connect(self._on_wire_clicked)

        self.here_end = QWidget()
        self.here_end.setObjectName("remotePlain")
        here = QHBoxLayout(self.here_end)
        here.setContentsMargins(0, 0, 0, 0)
        here.setSpacing(12)
        here.addWidget(icon_label(design_icon("laptop-gray.svg"), 28))
        here.addLayout(self._words(self.here_name, self.here_detail), stretch=1)
        row.addWidget(self.here_end, stretch=3)
        middle = self._words(self.jobs_label, self.wire, self.route_label)
        for label in (self.jobs_label, self.route_label):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addLayout(middle, stretch=4)
        row.addWidget(icon_label(design_icon("server-blue.svg"), 28))
        row.addLayout(self._words(self.host_name, self.host_state), stretch=3)
        row.addWidget(more)
        self.column.addWidget(self.diagram)
        self.description_label = text_label("", "remoteRowDetail")
        self.description_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.column.addWidget(self.description_label)

    @staticmethod
    def _words(*widgets: QWidget) -> QVBoxLayout:
        layout = QVBoxLayout()
        layout.setSpacing(1)
        layout.addStretch(1)
        for widget in widgets:
            layout.addWidget(widget)
        layout.addStretch(1)
        return layout

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # A narrow tile keeps the host readable; this end goes without saying.
        self.here_end.setVisible(self.width() >= _scaled(self.BOTH_ENDS_WIDTH))

    def _on_wire_clicked(self) -> None:
        if self.wire.state == "offline":
            self.reconnect_requested.emit()

    def set_description(self, text: str) -> None:
        self.description_label.setText(text)

    def add_body(self, widget: QWidget) -> None:
        self.column.addWidget(widget)

    def set_link(self, state: str, text: str, route: str = "", *, busy: bool = False,
                 replies: int = 0, beat: int = 0) -> None:
        self.wire.set_link(state, busy=busy, replies=replies, beat=beat)
        self.wire.setToolTip("Click to try again" if state == "offline" else "")
        self.host_state.setText(text)
        set_style_property(self.host_state, "state", state)
        self.route_label.setText(route)


class FoldSection(CardFrame):
    """A card that is one line, its title and a summary, until it is opened."""

    def __init__(self, title: str, rows, parent=None):
        super().__init__(parent)
        self.header = QPushButton()
        self.header.setObjectName("remoteFoldHeader")
        self.header.setCheckable(True)
        self.header.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header.setAccessibleName(title)
        layout = QHBoxLayout(self.header)
        layout.setContentsMargins(16, 0, 14, 0)
        layout.setSpacing(10)
        name = text_label(title, "remoteCardTitle", QLabel)
        self.summary_label = text_label("", "remoteRowDetail", ElidingLabel)
        self._chevron = QLabel()
        self._chevron.setObjectName("remoteRowIcon")
        for widget in (name, self.summary_label, self._chevron):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout.addWidget(name)
        layout.addWidget(self.summary_label, stretch=1)
        layout.addWidget(self._chevron)
        self.column.addWidget(self.header)
        self.body = QWidget()
        self.body.setObjectName("remotePlain")
        body = QVBoxLayout(self.body)
        body.setContentsMargins(16, 0, 14, 8)
        body.setSpacing(2)
        for row in rows:
            body.addWidget(row)
        self.column.addWidget(self.body)
        self.header.toggled.connect(self._show_body)
        self._show_body(False)

    def set_summary(self, text: str) -> None:
        self.summary_label.setText(text)
        self.header.setAccessibleDescription(text)

    def set_open(self, opened: bool) -> None:
        self.header.setChecked(opened)

    def _show_body(self, opened: bool) -> None:
        self.body.setVisible(opened)
        icon = "chevron-up-gray.svg" if opened else "chevron-down-gray.svg"
        self._chevron.setPixmap(design_icon(icon).pixmap(16, 16))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange) and hasattr(self, "header"):
            self.header.setMinimumHeight(max(44, self.fontMetrics().height() + 20))


class ChoiceRow(QPushButton):
    """A full-width line that opens another way of doing something."""

    def __init__(self, title: str, detail: str, icon: Optional[QIcon] = None, parent=None):
        super().__init__(parent)
        self.setObjectName("remoteChoiceRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setAccessibleDescription(detail)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 8, 14, 8)
        layout.setSpacing(12)
        words = QVBoxLayout()
        words.setSpacing(1)
        for label in (text_label(title, "remoteRowTitle"), text_label(detail, "remoteRowDetail")):
            words.addWidget(label)
        layout.addWidget(icon_label(icon))
        layout.addLayout(words, stretch=1)
        for label in self.findChildren(QLabel):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def sizeHint(self) -> QSize:
        return self.layout().sizeHint()

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self.layout().minimumSize().height())
