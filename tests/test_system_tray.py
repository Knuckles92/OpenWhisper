import os
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QObject, QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon

import ui_qt.system_tray as system_tray
from ui_qt.system_tray import SystemTrayManager

Reason = QSystemTrayIcon.ActivationReason


def _make_tray(click_to_restore: bool):
    with patch.object(system_tray, "_MANUAL_CONTEXT_MENU", click_to_restore):
        window = MagicMock()
        tray = SystemTrayManager(window)
    tray.menu.popup = MagicMock()
    return tray, window


def _activate(tray, reason, click_to_restore, modifiers=Qt.KeyboardModifier.NoModifier):
    with patch.object(system_tray, "_MANUAL_CONTEXT_MENU", click_to_restore), patch.object(
        system_tray.QGuiApplication, "queryKeyboardModifiers", return_value=modifiers
    ):
        tray._on_activated(reason)


class TestMacStatusItemClicks:
    def test_menu_is_not_attached_so_left_click_reaches_the_app(self):
        tray, _ = _make_tray(click_to_restore=True)
        assert tray.contextMenu() is None

    def test_left_click_restores_hidden_window(self):
        tray, window = _make_tray(click_to_restore=True)
        _activate(tray, Reason.Trigger, click_to_restore=True)
        window.restore_from_tray.assert_called_once()
        tray.menu.popup.assert_not_called()

    def test_right_click_opens_menu_without_restoring(self):
        tray, window = _make_tray(click_to_restore=True)
        _activate(tray, Reason.Context, click_to_restore=True)
        tray.menu.popup.assert_called_once()
        window.restore_from_tray.assert_not_called()

    def test_ctrl_click_opens_menu_without_restoring(self):
        tray, window = _make_tray(click_to_restore=True)
        # Qt maps the physical Control key to MetaModifier on macOS.
        _activate(
            tray,
            Reason.Trigger,
            click_to_restore=True,
            modifiers=Qt.KeyboardModifier.MetaModifier,
        )
        tray.menu.popup.assert_called_once()
        window.restore_from_tray.assert_not_called()


class TestOtherPlatformTrayClicks:
    def test_context_menu_stays_attached(self):
        tray, _ = _make_tray(click_to_restore=False)
        assert tray.contextMenu() is tray.menu

    def test_single_click_restores(self):
        tray, window = _make_tray(click_to_restore=False)
        _activate(tray, Reason.Trigger, click_to_restore=False)
        window.restore_from_tray.assert_called_once()

    def test_menu_shows_the_action_for_the_current_window_state(self):
        tray, window = _make_tray(click_to_restore=False)
        window.isVisible.return_value = True
        window.isMinimized.return_value = False
        with patch.object(system_tray, "can_copy_last_original", return_value=False):
            tray._refresh_menu()
        assert tray.hide_action.isVisible()
        assert not tray.show_action.isVisible()
        assert not tray.copy_original_action.isEnabled()

        window.isMinimized.return_value = True
        with patch.object(system_tray, "can_copy_last_original", return_value=True):
            tray._refresh_menu()
        assert tray.show_action.isVisible()
        assert not tray.hide_action.isVisible()
        assert tray.copy_original_action.isEnabled()


def test_launcher_tracks_window_visibility_with_generic_qt_sender():
    tray, window = _make_tray(click_to_restore=False)
    menu = tray.launcher
    window.isVisible.return_value = True
    # Reproduce the generic QObject seen during a tray refresh. Capture slot
    # exceptions so a regression fails this test instead of aborting PyQt.
    with (
        patch.object(menu, "sender", return_value=QObject()),
        patch("sys.excepthook") as errors,
        patch.object(system_tray, "can_copy_last_original", return_value=False),
    ):
        for minimized in (True, False, True, False):
            window.isMinimized.return_value = minimized
            menu.aboutToShow.emit()
            errors.assert_not_called()
            assert menu.buttons[tray.show_action].isHidden() != minimized
            assert menu.buttons[tray.hide_action].isHidden() == minimized


def test_launcher_recording_and_walkthrough_controls():
    tray, _ = _make_tray(click_to_restore=False)
    menu = tray.launcher
    record, walkthrough = MagicMock(), MagicMock()
    tray.toggle_recording.connect(record)
    tray.walkthrough_requested.connect(walkthrough)
    assert menu.primary.text().strip() == "Start Recording"
    assert menu.buttons[tray.walkthrough_action].isEnabled()
    assert not menu.buttons[tray.meeting_dashboard_action].isEnabled()

    tray.set_recording(True)
    assert menu.primary.text().strip() == "Stop Recording"
    assert menu.primary.property("tone") == "recording"
    assert not menu.buttons[tray.walkthrough_action].isEnabled()
    assert not menu.buttons[tray.meeting_toggle_action].isEnabled()
    assert menu.buttons[tray.screenshot_action].isEnabled()
    menu.primary.click()
    record.assert_called_once_with()

    tray.set_walkthrough_active(True)
    assert menu.primary.text().strip() == "Finish Walkthrough"
    menu.primary.click()
    walkthrough.assert_called_once_with()
    record.assert_called_once_with()


def test_launcher_meeting_controls_and_dashboard_survive_partial_updates():
    tray, _ = _make_tray(click_to_restore=False)
    menu = tray.launcher
    end = menu.buttons[tray.meeting_toggle_action]
    dashboard = menu.buttons[tray.meeting_dashboard_action]
    tray.set_meeting_active(False, False, status="starting")
    assert not menu.primary.isEnabled() and not end.isEnabled()
    tray.set_meeting_active(True, False, status="active")
    assert menu.primary.text().strip() == "Pause Meeting"
    assert end.isEnabled() and end.text() == "End meeting"
    assert not dashboard.isEnabled()
    tray.set_meeting_active(True, False, status="paused")
    tray.set_meeting_active(True, True)
    assert menu.primary.text().strip() == "Resume Meeting"
    assert dashboard.isEnabled()
    assert not menu.buttons[tray.walkthrough_action].isEnabled()
    tray.set_meeting_active(True, True, status="ending")
    assert not menu.primary.isEnabled() and not end.isEnabled()
    tray.set_meeting_active(False, True, status="ended", finalizing=True)
    assert menu.primary.isEnabled() and not end.isEnabled()
    assert dashboard.isEnabled()
    tray.set_meeting_active(False, True, finalizing=False)
    assert end.isEnabled() and end.text() == "Start meeting"


def test_launcher_keyboard_and_mouse_close_before_invoking_commands():
    tray = SystemTrayManager()
    menu = tray.launcher
    events = []
    tray.toggle_recording.connect(lambda: events.append(("record", menu.isVisible())))
    tray.screenshot_requested.connect(lambda: events.append(("snap", menu.isVisible())))
    with patch.object(system_tray, "can_copy_last_original", return_value=False):
        try:
            menu.popup(QPoint(30, 30))
            QApplication.processEvents()
            QTest.keyClick(menu, Qt.Key.Key_Down)
            assert menu.focusWidget() is menu.primary
            QTest.keyClick(menu.primary, Qt.Key.Key_Return)
            menu.popup(QPoint(30, 30))
            QApplication.processEvents()
            QTest.mouseClick(menu.buttons[tray.screenshot_action], Qt.MouseButton.LeftButton)
            assert events == [("record", False), ("snap", False)]
        finally:
            menu.close()


def test_dbus_shell_retains_native_commands_and_can_open_launcher():
    with patch.object(system_tray, "_uses_dbus_menu", return_value=True), patch.object(
        QSystemTrayIcon, "isSystemTrayAvailable", return_value=True
    ), patch.object(QSystemTrayIcon, "show"):
        tray = SystemTrayManager()
    assert tray.menu is tray.command_menu
    assert tray.toggle_action in tray.menu.actions()
    with patch.object(tray.launcher, "popup") as popup:
        tray.menu.actions()[0].trigger()
        popup.assert_called_once()


def test_launcher_resizes_for_update_and_refreshes_window_controls():
    window = MagicMock()
    tray = SystemTrayManager(window)
    menu = tray.launcher
    window.isVisible.return_value = True
    window.isMinimized.return_value = False
    with patch.object(system_tray, "can_copy_last_original", return_value=True):
        try:
            menu.popup(QPoint(30, 30))
            QApplication.processEvents()
            height = menu.height()
            assert menu.buttons[tray.hide_action].isVisible()
            assert not menu.buttons[tray.show_action].isVisible()
            tray.set_update_available("2.9.0")
            QApplication.processEvents()
            assert menu.buttons[tray.update_action].isVisible()
            assert menu.height() > height
            assert menu.rect().contains(menu.buttons[tray.exit_action].geometry())
            tray.set_update_available("")
            QApplication.processEvents()
            assert menu.height() == height
        finally:
            menu.close()


def test_launcher_host_mode_follows_the_window_and_only_emits_on_click():
    tray, _ = _make_tray(click_to_restore=False)
    changes = []
    tray.host_mode_toggled.connect(changes.append)
    button = tray.launcher.buttons[tray.host_mode_action]
    tray.set_host_mode(True)
    assert button.isChecked()
    assert changes == []
    button.click()
    assert changes == [False]
    assert not button.isChecked()
    tray.host_mode_action.setVisible(False)
    assert button.isHidden()
