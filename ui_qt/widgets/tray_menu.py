"""The Qt tray popup. All commands stay standard actions for native tray hosts."""
from functools import lru_cache

from PyQt6.QtCore import QEvent, QSize, Qt
from PyQt6.QtGui import QAction, QColor, QIcon, QPainter
from PyQt6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidgetAction,
)

from ui_qt.utils.app_icon import app_icon
from ui_qt.utils.icons import tabler_icon
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property


@lru_cache(maxsize=96)
def _tinted_icon(filename: str, color: str) -> QIcon:
    # Render once at high resolution for fractional desktop scaling.
    pixmap = tabler_icon(filename).pixmap(48, 48)
    painter = QPainter(pixmap)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), QColor(color))
    painter.end()
    return QIcon(pixmap)


def tray_icon(filename: str, tone: str = "text-soft") -> QIcon:
    return _tinted_icon(filename, token_color(tone).name())


class LauncherMenu(QMenu):
    """One Qt popup with the same commands as the shell's native action list."""

    def __init__(self, tray):
        super().__init__()
        self.setObjectName("trayLauncher")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.buttons: dict[QAction, QAbstractButton] = {}
        self.panel = QFrame()
        self.panel.setObjectName("trayPanel")
        content = QVBoxLayout(self.panel)
        content.setContentsMargins(16, 16, 16, 12)
        content.setSpacing(0)

        header = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(QSize(28, 28), self.devicePixelRatioF()))
        header.addWidget(logo)
        header.addSpacing(10)
        title = QLabel("OpenWhisper")
        title.setObjectName("trayTitle")
        header.addWidget(title)
        header.addStretch()
        header.addSpacing(12)
        self.status = QLabel()
        self.status.setObjectName("trayStatus")
        header.addWidget(self.status)
        content.addLayout(header)
        content.addSpacing(18)

        self.primary = self._button(tray.toggle_action, "primary")
        content.addWidget(self.primary)
        content.addSpacing(10)
        grid = QGridLayout()
        grid.setSpacing(8)
        for index, action in enumerate((
            tray.walkthrough_action, tray.screenshot_action,
            tray.meeting_toggle_action, tray.meeting_dashboard_action,
        )):
            tile = self._button(action, "tile")
            grid.addWidget(tile, index // 2, index % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        content.addLayout(grid)
        content.addSpacing(8)

        self.language = tray.language_menu.menuAction()
        for action in (tray.copy_original_action, self.language, tray.scratchpad_action,
                       tray.host_mode_action, tray.stats_action, tray.update_action):
            content.addWidget(self._button(action, "row"))
        tray.language_menu.triggered.connect(self.close)
        content.addSpacing(6)
        divider = QFrame()
        divider.setObjectName("trayDivider")
        divider.setFixedHeight(1)
        content.addWidget(divider)
        content.addSpacing(6)

        footer = QHBoxLayout()
        footer.addWidget(self._button(tray.show_action, "footer"))
        footer.addWidget(self._button(tray.hide_action, "footer"))
        footer.addStretch()
        footer.addWidget(self._button(tray.settings_action, "footer"))
        footer.addStretch()
        footer.addWidget(self._button(tray.exit_action, "footer"))
        content.addLayout(footer)

        self.panel_action = QWidgetAction(self)
        self.panel_action.setDefaultWidget(self.panel)
        self.addAction(self.panel_action)
        self.aboutToShow.connect(self._update_size)

    def _update_size(self):
        # QMenu caches action geometry, including the embedded widget's size.
        # Invalidate it when a label grows or the update row appears.
        self.panel.layout().activate()
        self.panel_action.setData(self.panel.sizeHint())

    def _button(self, action: QAction, role: str) -> QAbstractButton:
        button: QAbstractButton
        if role == "tile":
            button = QToolButton(self.panel)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
            button.setSizePolicy(QSizePolicy.Policy.MinimumExpanding, QSizePolicy.Policy.Preferred)
        else:
            button = QPushButton(self.panel)
            if action.menu():
                button.setMenu(action.menu())
        button.setObjectName("tray" + role.title())
        side = {"tile": 23, "primary": 21, "row": 18, "footer": 16}[role]
        button.setIconSize(QSize(side, side))
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.installEventFilter(self)
        self.buttons[action] = button

        # ActionChanged identifies the action directly. During tray refreshes
        # sender() can instead return a generic QObject.
        action.installEventFilter(self)
        if not action.menu():
            # Close before dialogs, window restoration or a screenshot can run.
            button.clicked.connect(self.close)
            button.clicked.connect(action.trigger)
        self._sync_button(action)
        return button

    def _sync_button(self, action: QAction) -> None:
        button = self.buttons[action]
        tile = isinstance(button, QToolButton)
        short = tile or button.objectName() == "trayFooter"
        caption = action.iconText() if short else action.text()
        if action.isCheckable():
            button.setCheckable(True)
            button.setChecked(action.isChecked())
            caption += "  ·  On" if action.isChecked() else "  ·  Off"
        button.setText(caption if tile else "  " + caption)
        button.setAccessibleName(action.text())
        if button.objectName() != "trayPrimary":
            button.setIcon(action.icon())
        button.setEnabled(action.isEnabled())
        button.setVisible(action.isVisible())

    def set_status(self, status: str, tone: str, icon: str) -> None:
        self.primary.setIcon(tray_icon(icon, "on-accent"))
        self.status.setText("●  " + status)
        set_style_property(self.status, "tone", tone)
        set_style_property(self.primary, "tone", tone)
        self._update_size()

    def hideEvent(self, event):
        # Reopening should never leave keyboard focus on a previous command.
        if self.focusWidget():
            self.focusWidget().clearFocus()
        super().hideEvent(event)

    def _navigate(self, key) -> bool:
        keys = Qt.Key
        visible = [b for b in self.buttons.values() if b.isVisible() and b.isEnabled()]
        if not visible:
            return False
        current = self.focusWidget()
        if key in (keys.Key_Return, keys.Key_Enter, keys.Key_Space):
            if current in visible:
                current.click()
            return True
        if key == keys.Key_Right and current is self.buttons[self.language]:
            current.click()
            return True
        if key in (keys.Key_Up, keys.Key_Down, keys.Key_Right, keys.Key_Left,
                   keys.Key_Tab, keys.Key_Backtab):
            backwards = key in (keys.Key_Up, keys.Key_Left, keys.Key_Backtab)
            index = visible.index(current) if current in visible else (0 if backwards else -1)
            visible[(index + (-1 if backwards else 1)) % len(visible)].setFocus(
                Qt.FocusReason.TabFocusReason
            )
            return True
        return False

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.ActionChanged and obj in self.buttons:
            self._sync_button(obj)
        if event.type() == QEvent.Type.KeyPress and self._navigate(event.key()):
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        if not self._navigate(event.key()):
            super().keyPressEvent(event)
