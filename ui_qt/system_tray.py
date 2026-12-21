"""System tray icon and menu."""
import logging
import sys

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction, QCursor, QGuiApplication
from PyQt6.QtWidgets import QMenu, QSystemTrayIcon

from ui_qt.history_actions import can_copy_last_original
from ui_qt.utils.app_icon import app_icon
from ui_qt.utils.palette import current_palette
from ui_qt.widgets.tray_menu import LauncherMenu, tray_icon

logger = logging.getLogger(__name__)

# macOS status items never report DoubleClick, and an attached context menu
# swallows the left click to pop itself up. There, a left click restores the
# window and the menu is shown on right/Ctrl-click instead.
_MANUAL_CONTEXT_MENU = sys.platform == "darwin"


def _uses_dbus_menu() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        from PyQt6.QtDBus import QDBusConnection
    except ImportError:
        return False
    bus = QDBusConnection.sessionBus().interface()
    return bool(bus and bus.isServiceRegistered("org.kde.StatusNotifierWatcher").value())


class SystemTrayManager(QSystemTrayIcon):
    """Manages system tray icon and menu."""

    exit_requested = pyqtSignal()
    toggle_recording = pyqtSignal()
    meeting_toggle_requested = pyqtSignal()
    meeting_pause_requested = pyqtSignal()
    meeting_resume_requested = pyqtSignal()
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
        self._meeting_status = "idle"
        self._finalizing = False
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
        # Keep ordinary actions for tray hosts that export a menu over D-Bus.
        self.command_menu = QMenu()
        self.command_menu.aboutToShow.connect(self._refresh_menu)
        self.toggle_action = self.command_menu.addAction("Start Recording")
        self.toggle_action.triggered.connect(self._on_toggle)
        self.copy_original_action = self.command_menu.addAction(
            "Copy original of last dictation"
        )
        self.copy_original_action.setEnabled(False)
        self.copy_original_action.triggered.connect(
            self.copy_last_original_requested
        )
        self.language_menu = self.command_menu.addMenu("Language")
        self.language_menu.setObjectName("trayLanguages")
        self.language_menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.language_menu.aboutToShow.connect(self._on_language_menu_about_to_show)

        self.command_menu.addSeparator()
        self.walkthrough_action = self.command_menu.addAction("Start Walkthrough")
        self.walkthrough_action.setIconText("Walkthrough")
        self.walkthrough_action.triggered.connect(self.walkthrough_requested)
        self.screenshot_action = self.command_menu.addAction("Take Screenshot")
        self.screenshot_action.setIconText("Screenshot")
        self.screenshot_action.triggered.connect(self.screenshot_requested)

        self.command_menu.addSeparator()
        self.meeting_toggle_action = self.command_menu.addAction("Start Meeting")
        self.meeting_toggle_action.triggered.connect(self._on_meeting_toggle)
        self.meeting_dashboard_action = self.command_menu.addAction("Open Meeting Dashboard")
        self.meeting_dashboard_action.setIconText("Dashboard")
        self.meeting_dashboard_action.triggered.connect(self._on_meeting_dashboard)
        self.meeting_dashboard_action.setEnabled(False)

        self.command_menu.addSeparator()
        self.scratchpad_action = self.command_menu.addAction("Scratchpad")
        self.scratchpad_action.triggered.connect(self.scratchpad_requested)
        self.host_mode_action = self.command_menu.addAction("Host Mode")
        self.host_mode_action.setCheckable(True)
        self.host_mode_action.triggered.connect(self.host_mode_toggled)
        try:
            from services.system.edition import is_client_only

            if is_client_only():
                self.host_mode_action.setVisible(False)
        except Exception:
            pass
        self.stats_action = self.command_menu.addAction("Stats")
        self.stats_action.triggered.connect(self.stats_requested)
        self.settings_action = self.command_menu.addAction("Settings")
        self.settings_action.setMenuRole(QAction.MenuRole.NoRole)
        self.settings_action.triggered.connect(self._on_settings)

        self.command_menu.addSeparator()
        self.show_action = self.command_menu.addAction("Show window")
        self.show_action.setIconText("Show")
        self.show_action.triggered.connect(self._on_show)
        self.hide_action = self.command_menu.addAction("Hide window")
        self.hide_action.setIconText("Hide")
        self.hide_action.triggered.connect(self._on_hide)
        self.hide_action.setVisible(False)
        # Shown only while a newer release is waiting.
        self.update_action = self.command_menu.addAction("")
        self.update_action.setMenuRole(QAction.MenuRole.NoRole)
        self.update_action.triggered.connect(self.update_requested)
        self.update_action.setVisible(False)
        self.exit_action = self.command_menu.addAction(
            "Quit" if sys.platform == "darwin" else "Exit"
        )
        self.exit_action.setMenuRole(QAction.MenuRole.NoRole)
        self.exit_action.triggered.connect(self._on_exit)

        self.launcher = LauncherMenu(self)
        self.launcher.aboutToShow.connect(self._refresh_menu)
        self.menu = self.launcher
        if self.available and _uses_dbus_menu():
            # A status notifier host draws its own menu and cannot embed Qt widgets.
            self.menu = self.command_menu
            open_launcher = QAction(app_icon(), "Open Launcher…", self.menu)
            open_launcher.triggered.connect(self._popup_menu)
            self.menu.insertAction(self.toggle_action, open_launcher)
            self.menu.insertSeparator(self.toggle_action)
        self._refresh_icons()
        self._refresh_activity()
        if not _MANUAL_CONTEXT_MENU:
            self.setContextMenu(self.menu)

    def set_host_mode(self, enabled: bool) -> None:
        """Keep the tray menu's Host Mode checkmark synced with the main window."""
        action = getattr(self, "host_mode_action", None)
        if action is not None:
            # setChecked updates the Launcher without emitting triggered.
            action.setChecked(bool(enabled))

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

    def _refresh_icons(self) -> None:
        self._icon_palette = current_palette()
        for action, filename in (
            (self.copy_original_action, "copy-gray.svg"),
            (self.language_menu.menuAction(), "world-blue.svg"),
            (self.scratchpad_action, "notes-blue.svg"),
            (self.host_mode_action, "server-blue.svg"),
            (self.stats_action, "chart-gray.svg"),
            (self.settings_action, "adjustments-slate.svg"),
            (self.show_action, "external-link-gray.svg"),
            (self.hide_action, "arrows-diagonal-gray.svg"),
            (self.exit_action, "power-gray.svg"),
        ):
            action.setIcon(tray_icon(filename))
        self.update_action.setIcon(tray_icon("download-blue.svg", "accent-soft"))
        self.walkthrough_action.setIcon(tray_icon("stack-purple.svg", "purple-text"))
        self.screenshot_action.setIcon(tray_icon("camera-gray.svg", "accent-soft"))
        self.meeting_dashboard_action.setIcon(tray_icon("layout-grid-blue.svg", "accent-soft"))

    def _refresh_menu(self) -> None:
        if self._icon_palette is not current_palette():
            self._refresh_icons()
            self._refresh_activity()
        window = self.main_window
        showing = bool(window and window.isVisible() and not window.isMinimized())
        self.show_action.setVisible(not showing)
        self.hide_action.setVisible(showing)
        self.copy_original_action.setEnabled(can_copy_last_original())

    def _popup_menu(self):
        """Show the menu under the status item (it is not attached on macOS)."""
        geometry = self.geometry()
        if geometry.isValid():
            self.launcher.popup(geometry.bottomLeft())
        else:
            self.launcher.popup(QCursor.pos())

    def _on_show(self):
        if self.main_window:
            self.main_window.restore_from_tray()

    def _on_hide(self):
        if self.main_window:
            self.main_window.hide()

    def _on_toggle(self):
        if self._meeting_active:
            if self._meeting_status == "paused":
                self.meeting_resume_requested.emit()
            else:
                self.meeting_pause_requested.emit()
        elif self._walkthrough_active:
            self.walkthrough_requested.emit()
        else:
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
        self._refresh_activity()

    def set_walkthrough_active(self, active: bool) -> None:
        self._walkthrough_active = bool(active)
        self._refresh_activity()

    def set_update_available(self, version: str) -> None:
        """Offer the newer release in the menu. An empty version withdraws it."""
        self.update_action.setText(f"Update to {version}…")
        self.update_action.setVisible(bool(version))
        self._update_version = version
        self._refresh_activity()

    def set_meeting_active(
        self,
        active: bool,
        dashboard_available: bool | None = None,
        *,
        status: str = "",
        finalizing: bool | None = None,
    ) -> None:
        """Preserve the capture phase across partial updates, including URL changes."""
        if active != self._meeting_active:
            self._meeting_status = "active" if active else "idle"
        self._meeting_active = active
        if status:
            self._meeting_status = status
        if finalizing is not None:
            self._finalizing = finalizing
        if dashboard_available is None:
            dashboard_available = active
        self.meeting_dashboard_action.setEnabled(dashboard_available)
        self._refresh_activity()

    def _refresh_activity(self) -> None:
        """The runtime owns capture. A click requests a change and waits for its event."""
        meeting = self._meeting_active
        transitioning = self._meeting_status in {"starting", "ending"}
        recording = self._recording or self._walkthrough_active
        if transitioning:
            starting = self._meeting_status == "starting"
            status = "Starting" if starting else "Ending"
            label = "Starting meeting…" if starting else "Ending meeting…"
            tone, icon = "waiting", "users-amber.svg"
        elif meeting:
            if self._meeting_status == "paused":
                status, label, tone, icon = "Paused", "Resume Meeting", "paused", "player-play-gray.svg"
            else:
                status, label, tone, icon = "In meeting", "Pause Meeting", "meeting", "player-pause-gray.svg"
        elif recording:
            status = "Walkthrough" if self._walkthrough_active else "Recording"
            label = "Finish Walkthrough" if self._walkthrough_active else "Stop Recording"
            tone, icon = "recording", "player-stop-danger.svg"
        else:
            status = "Finalizing" if self._finalizing else "Idle"
            tone = "waiting" if self._finalizing else "idle"
            label, icon = "Start Recording", "microphone-blue.svg"

        self.toggle_action.setText(label)
        self.toggle_action.setEnabled(not transitioning)
        self.toggle_action.setIcon(tray_icon(icon, "accent-soft"))
        self.walkthrough_action.setEnabled(not (meeting or recording or transitioning))
        self.meeting_toggle_action.setText("End Meeting" if meeting else "Start Meeting")
        self.meeting_toggle_action.setIconText("End meeting" if meeting else "Start meeting")
        self.meeting_toggle_action.setEnabled(not transitioning and (meeting or not (recording or self._finalizing)))
        self.meeting_toggle_action.setIcon(
            tray_icon("users-amber.svg", "danger-text-soft" if meeting else "success-text-strong")
        )
        self.launcher.set_status(status, tone, icon)
        parts = ["OpenWhisper"]
        if status != "Idle":
            parts.append(status)
        if self._update_version:
            parts.append(f"Update {self._update_version} available")
        self.setToolTip(" · ".join(parts))
