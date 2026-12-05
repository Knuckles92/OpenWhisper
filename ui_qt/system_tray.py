"""System tray icon and menu."""
import logging
import sys
from typing import Optional
from PyQt6.QtWidgets import QSystemTrayIcon, QMenu
from PyQt6.QtGui import QAction, QCursor, QGuiApplication
from PyQt6.QtCore import Qt, pyqtSignal

from ui_qt.history_actions import can_copy_last_original
from ui_qt.utils.app_icon import app_icon

logger = logging.getLogger(__name__)

# macOS status items never report DoubleClick, and an attached context menu
# swallows the left click to pop itself up. There, a left click restores the
# window and the menu is shown on right/Ctrl-click instead.
_MANUAL_CONTEXT_MENU = sys.platform == "darwin"


class SystemTrayManager(QSystemTrayIcon):
    """Manages system tray icon and menu."""

    exit_requested = pyqtSignal()
    toggle_recording = pyqtSignal()
    meeting_toggle_requested = pyqtSignal()
    meeting_dashboard_requested = pyqtSignal()
    copy_last_original_requested = pyqtSignal()
    walkthrough_requested = pyqtSignal()
    screenshot_requested = pyqtSignal()
    scratchpad_requested = pyqtSignal()
    stats_requested = pyqtSignal()
    host_mode_toggled = pyqtSignal(bool)
    update_requested = pyqtSignal()
    # Emitted as the Language submenu opens, so a connected slot can refill
    # it with the current choices before it is drawn.
    language_menu_requested = pyqtSignal(object)

    def __init__(self, main_window=None):
        super().__init__()
        self.main_window = main_window
        self._meeting_active = False
        self._recording = False
        self._walkthrough_active = False
        self._update_version = ""
        self.available = bool(QSystemTrayIcon.isSystemTrayAvailable())

        self._setup_icon()
        self._setup_menu()
        self._connect_signals()

        if self.available:
            self.show()
            logger.info("System tray initialized")
        else:
            logger.warning(
                "No system tray is available; close-to-tray and tray controls "
                "are disabled"
            )

    def _setup_icon(self):
        self.setIcon(app_icon())
        self.setToolTip("OpenWhisper")

    def _setup_menu(self):
        self.menu = QMenu()

        self.show_action = self.menu.addAction("Show")
        self.show_action.triggered.connect(self._on_show)
        self.hide_action = self.menu.addAction("Hide")
        self.hide_action.triggered.connect(self._on_hide)
        self.menu.aboutToShow.connect(self._refresh_menu)

        self.menu.addSeparator()
        self.toggle_action = self.menu.addAction("Start Recording")
        self.toggle_action.triggered.connect(self._on_toggle)
        self.copy_original_action = self.menu.addAction(
            "Copy original of last dictation"
        )
        self.copy_original_action.setEnabled(False)
        self.copy_original_action.triggered.connect(
            self.copy_last_original_requested
        )
        self.walkthrough_action = self.menu.addAction("Start Walkthrough")
        self.walkthrough_action.triggered.connect(self.walkthrough_requested)
        self.screenshot_action = self.menu.addAction("Take Screenshot")
        self.screenshot_action.triggered.connect(self.screenshot_requested)
        self.language_menu = self.menu.addMenu("Language")
        self.language_menu.aboutToShow.connect(self._on_language_menu_about_to_show)

        self.menu.addSeparator()
        self.meeting_toggle_action = self.menu.addAction("Start Meeting")
        self.meeting_toggle_action.triggered.connect(self._on_meeting_toggle)
        self.meeting_dashboard_action = self.menu.addAction("Open Meeting Dashboard")
        self.meeting_dashboard_action.triggered.connect(self._on_meeting_dashboard)
        self.meeting_dashboard_action.setEnabled(False)

        self.menu.addSeparator()
        self.scratchpad_action = self.menu.addAction("Scratchpad")
        self.scratchpad_action.triggered.connect(self.scratchpad_requested)
        self.host_mode_action = self.menu.addAction("Host Mode")
        self.host_mode_action.setCheckable(True)
        self.host_mode_action.triggered.connect(self.host_mode_toggled)
        try:
            from services.system.edition import is_client_only

            if is_client_only():
                self.host_mode_action.setVisible(False)
        except Exception:
            pass
        self.stats_action = self.menu.addAction("Stats")
        self.stats_action.triggered.connect(self.stats_requested)
        settings_action = self.menu.addAction("Settings")
        settings_action.setMenuRole(QAction.MenuRole.NoRole)
        settings_action.triggered.connect(self._on_settings)

        self.menu.addSeparator()
        # Shown only while a newer release is waiting.
        self.update_action = self.menu.addAction("")
        self.update_action.setMenuRole(QAction.MenuRole.NoRole)
        self.update_action.triggered.connect(self.update_requested)
        self.update_action.setVisible(False)
        exit_action = self.menu.addAction("Exit")
        exit_action.setMenuRole(QAction.MenuRole.NoRole)
        exit_action.triggered.connect(self._on_exit)

        if not _MANUAL_CONTEXT_MENU:
            self.setContextMenu(self.menu)

    def set_host_mode(self, enabled: bool) -> None:
        """Keep the tray menu's Host Mode checkmark synced with the main window."""
        action = getattr(self, "host_mode_action", None)
        if action is not None:
            blocked = action.blockSignals(True)
            action.setChecked(bool(enabled))
            action.blockSignals(blocked)

    def _connect_signals(self):
        self.activated.connect(self._on_activated)
        self.messageClicked.connect(self._on_show)

    def show_message(self, title: str, body: str) -> None:
        """Post a desktop notification; clicking it brings the main window up."""
        if self.available and self.supportsMessages():
            self.showMessage(title, body, self.icon())

    def _on_activated(self, reason):
        Reason = QSystemTrayIcon.ActivationReason
        if not _MANUAL_CONTEXT_MENU:
            if reason in (Reason.Trigger, Reason.DoubleClick):
                self._on_show()
            return

        # Qt reports a Ctrl-click (the Mac right-click) as a plain Trigger.
        ctrl_click = bool(
            QGuiApplication.queryKeyboardModifiers()
            & Qt.KeyboardModifier.MetaModifier
        )
        if reason == Reason.Context or (reason == Reason.Trigger and ctrl_click):
            self._popup_menu()
        elif reason in (Reason.Trigger, Reason.DoubleClick):
            self._on_show()

    def _refresh_menu(self) -> None:
        window = self.main_window
        showing = bool(window and window.isVisible() and not window.isMinimized())
        self.show_action.setVisible(not showing)
        self.hide_action.setVisible(showing)
        self.copy_original_action.setEnabled(can_copy_last_original())

    def _popup_menu(self):
        """Show the menu under the status item (it is not attached on macOS)."""
        geometry = self.geometry()
        if geometry.isValid():
            self.menu.popup(geometry.bottomLeft())
        else:
            self.menu.popup(QCursor.pos())

    def _on_show(self):
        if self.main_window:
            self.main_window.restore_from_tray()

    def _on_hide(self):
        if self.main_window:
            self.main_window.hide()

    def _on_toggle(self):
        self.toggle_recording.emit()

    def _on_meeting_toggle(self):
        self.meeting_toggle_requested.emit()

    def _on_meeting_dashboard(self):
        self.meeting_dashboard_requested.emit()

    def _on_language_menu_about_to_show(self):
        self.language_menu_requested.emit(self.language_menu)

    def _on_settings(self):
        if self.main_window:
            self.main_window.open_settings()

    def _on_exit(self):
        self.exit_requested.emit()

    def set_recording(self, is_recording: bool):
        self._recording = bool(is_recording)
        self._refresh_tooltip()
        if is_recording:
            self.toggle_action.setText("Stop Recording")
        else:
            self.toggle_action.setText("Start Recording")

    def set_walkthrough_active(self, active: bool) -> None:
        self._walkthrough_active = bool(active)
        self.walkthrough_action.setText("Finish Walkthrough" if active else "Start Walkthrough")
        self._refresh_tooltip()

    def set_update_available(self, version: str) -> None:
        """Offer the newer release ``version`` in the menu; "" withdraws it."""
        self.update_action.setText(f"Update to {version}…")
        self.update_action.setVisible(bool(version))
        self._update_version = version
        self._refresh_tooltip()

    def _refresh_tooltip(self) -> None:
        parts = ["OpenWhisper"]
        if self._walkthrough_active:
            parts.append("Walkthrough active")
        elif self._recording:
            parts.append("Recording")
        if self._meeting_active:
            parts.append("Meeting active")
        if self._update_version:
            parts.append(f"Update {self._update_version} available")
        self.setToolTip(" · ".join(parts))

    def set_meeting_active(
        self, active: bool, dashboard_available: Optional[bool] = None
    ):
        """Update meeting actions, optionally overriding dashboard availability."""
        self._meeting_active = bool(active)
        self._refresh_tooltip()
        if self._meeting_active:
            self.meeting_toggle_action.setText("End Meeting")
        else:
            self.meeting_toggle_action.setText("Start Meeting")
        if dashboard_available is None:
            dashboard_available = self._meeting_active
        self.meeting_dashboard_action.setEnabled(bool(dashboard_available))
