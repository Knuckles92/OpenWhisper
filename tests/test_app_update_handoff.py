"""Tests for the moment the app hands an update over to the updater helper.

The helper waits for this process to exit before it touches the install, so a
handoff that leaves the app running is a hang the user cannot escape.
"""
import os
import threading
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMessageBox

_QAPP = QApplication.instance() or QApplication([])

from services.lifecycle.handoff import arm_handoff_watchdog
from ui_qt.main_window import MainWindow
from ui_qt.ui_controller import UIController


class _FakeWindow:
    _can_discard_walkthrough_edits = MainWindow._can_discard_walkthrough_edits

    def __init__(self):
        self._force_quit = False
        self._screen_widgets = {}
        self.quit_calls = 0
        self.confirm_quit = None

    def quit_application(self):
        self.quit_calls += 1

    def request_quit(self):
        MainWindow.request_quit(self)


class _FakeController:
    """Enough of a UIController for the unbound handoff methods to run."""

    def __init__(self, dialog=None):
        self.main_window = _FakeWindow()
        self._update_dialog = dialog
        self._update_canceled = False
        self._last_update_result = None
        self.status = None

    def _confirm_update_while_busy(self):
        return True

    def exit_for_update(self):
        UIController.exit_for_update(self)

    def set_status(self, text):
        self.status = text


class TestNativeHandoff(unittest.TestCase):
    def setUp(self):
        # The real watchdog would take the test runner down with it.
        watchdog = patch("ui_qt.ui_controller.arm_handoff_watchdog")
        self.watchdog = watchdog.start()
        self.addCleanup(watchdog.stop)

    def test_handoff_exits_instead_of_asking_to_quit(self):
        dialog = MagicMock()
        controller = _FakeController(dialog)

        with patch("services.lifecycle.handoff.decode_native_result", return_value="a" * 32), \
                patch("services.lifecycle.handoff.load_journal"), \
                patch("services.lifecycle.handoff.helper_exe_for", return_value="helper.exe"), \
                patch("services.lifecycle.handoff.helper_argv", return_value=["--tx"]), \
                patch("services.lifecycle.handoff.start_detached", return_value=True), \
                patch("ui_qt.ui_controller.QApplication") as qapp:
            UIController.on_update_download_finished(
                controller, "native:" + "a" * 32, ""
            )

        app = qapp.instance.return_value
        app.exit.assert_called_once_with(0)
        app.quit.assert_not_called()
        self.assertTrue(controller.main_window._force_quit)
        dialog.mark_handed_off.assert_called_once_with()
        self.watchdog.assert_called_once_with()

    def test_failed_launch_keeps_the_app_running(self):
        dialog = MagicMock()
        controller = _FakeController(dialog)

        with patch("services.lifecycle.handoff.decode_native_result", return_value="a" * 32), \
                patch("services.lifecycle.handoff.load_journal"), \
                patch("services.lifecycle.handoff.helper_exe_for", return_value="helper.exe"), \
                patch("services.lifecycle.handoff.helper_argv", return_value=["--tx"]), \
                patch("services.lifecycle.handoff.start_detached", return_value=False), \
                patch("ui_qt.ui_controller.QApplication") as qapp:
            UIController.on_update_download_finished(
                controller, "native:" + "a" * 32, ""
            )

        qapp.instance.return_value.exit.assert_not_called()
        self.assertFalse(controller.main_window._force_quit)
        dialog.set_error.assert_called_once()

    def test_cancel_after_the_dialog_closed_does_not_pop_a_failure(self):
        controller = _FakeController()
        controller._update_canceled = True

        with patch("ui_qt.ui_controller.QMessageBox") as message_box:
            UIController.on_update_download_finished(
                controller, "", "The update was cancelled."
            )

        message_box.warning.assert_not_called()

    def test_tray_exit_goes_through_the_window(self):
        controller = _FakeController()

        UIController._on_tray_exit(controller)

        self.assertEqual(controller.main_window.quit_calls, 1)

    def test_a_user_quit_mid_task_asks_first(self):
        controller = _FakeController()
        controller._update_work_is_busy = lambda: "transcription"
        window = controller.main_window
        window.confirm_quit = lambda: UIController._confirm_quit_while_busy(controller)

        with patch("ui_qt.ui_controller.QMessageBox") as message_box:
            message_box.StandardButton = QMessageBox.StandardButton
            message_box.question.return_value = message_box.StandardButton.No
            UIController._on_tray_exit(controller)
            self.assertEqual(window.quit_calls, 0)
            self.assertIn("transcription", message_box.question.call_args.args[2])

            message_box.question.return_value = message_box.StandardButton.Yes
            UIController._on_tray_exit(controller)
            self.assertEqual(window.quit_calls, 1)

    def test_the_update_handoff_quits_without_asking_again(self):
        controller = _FakeController()
        controller.main_window.confirm_quit = MagicMock(return_value=False)

        # Exiting the real application disables later nested Qt event loops.
        with patch("ui_qt.ui_controller.QApplication") as qapp:
            UIController.exit_for_update(controller)

        controller.main_window.confirm_quit.assert_not_called()
        qapp.instance.return_value.exit.assert_called_once_with(0)



class TestSetupHandoff(unittest.TestCase):
    def test_setup_fallback_skips_wizard_preserves_install_and_restarts(self):
        for hive, scope in (("HKCU", "/CURRENTUSER"), ("HKLM", "/ALLUSERS"), (None, "/CURRENTUSER")):
            with self.subTest(hive=hive):
                controller = _FakeController(MagicMock())
                controller.exit_for_update = MagicMock()
                registration = MagicMock(hive=hive) if hive else None
                with patch("services.lifecycle.handoff.discover_install_registration", return_value=registration), \
                        patch("services.lifecycle.handoff.running_app_dir", return_value="C:/Custom Install/OpenWhisper"), \
                        patch("services.lifecycle.handoff.updates_dir", return_value="C:/User Data/updates"), \
                        patch("services.lifecycle.handoff.release_application_mutex_for_setup") as release, \
                        patch("services.lifecycle.handoff.start_detached", return_value=True) as launch:
                    UIController.on_update_download_finished(controller, "verified-setup.exe", "")

                program, arguments = launch.call_args.args
                self.assertEqual(program, "verified-setup.exe")
                self.assertTrue({"/SILENT", "/VERYSILENT"}.intersection(arguments))
                self.assertIn("/SP-", arguments)
                self.assertIn("/NORESTART", arguments)
                self.assertIn("/OPENWHISPERUPDATE=1", arguments)
                self.assertIn(scope, arguments)
                self.assertNotIn("/CURRENTUSER" if scope == "/ALLUSERS" else "/ALLUSERS", arguments)
                self.assertIn("/DIR=C:/Custom Install/OpenWhisper", arguments)
                release.assert_called_once_with()
                controller.exit_for_update.assert_called_once_with()

    def test_failed_setup_launch_reacquires_mutex_and_keeps_work_open(self):
        controller = _FakeController(MagicMock())
        controller.exit_for_update = MagicMock()
        with patch("services.lifecycle.handoff.discover_install_registration", return_value=None), \
                patch("services.lifecycle.handoff.running_app_dir", return_value="C:/OpenWhisper"), \
                patch("services.lifecycle.handoff.updates_dir", return_value="C:/updates"), \
                patch("services.lifecycle.handoff.release_application_mutex_for_setup"), \
                patch("services.lifecycle.handoff.acquire_application_mutex_or_exit") as reacquire, \
                patch("services.lifecycle.handoff.start_detached", return_value=False):
            UIController.on_update_download_finished(controller, "verified-setup.exe", "")

        reacquire.assert_called_once_with()
        controller.exit_for_update.assert_not_called()
        controller._update_dialog.set_error.assert_called_once_with(
            "The installer could not be started.", offer_setup=False
        )

class TestHandoffWatchdog(unittest.TestCase):
    """A stalled shutdown must not cost the user the update."""

    def test_a_stalled_exit_is_forced(self):
        fired = threading.Event()

        with patch("services.lifecycle.handoff._hard_exit", side_effect=fired.set):
            timer = arm_handoff_watchdog(0.05)
            self.assertTrue(fired.wait(5))
        timer.cancel()

    def test_a_normal_exit_leaves_nothing_holding_the_process(self):
        with patch("services.lifecycle.handoff._hard_exit") as hard_exit:
            timer = arm_handoff_watchdog(30.0)
            try:
                self.assertTrue(timer.daemon)
                self.assertTrue(timer.is_alive())
            finally:
                timer.cancel()
                timer.join(5)
            hard_exit.assert_not_called()


if __name__ == "__main__":
    unittest.main()


def test_mac_handoff_opens_disk_image_then_exits():
    from types import SimpleNamespace
    from services.update.app_update import ApplyMode
    dialog = MagicMock()
    controller = _FakeController(dialog)
    controller._last_update_result = SimpleNamespace(apply_mode=ApplyMode.MACOS_DMG)
    controller.exit_for_update = MagicMock()
    with patch('ui_qt.ui_controller.QDesktopServices.openUrl', return_value=True) as open_url, \
            patch('services.lifecycle.handoff.start_detached') as windows_launcher:
        UIController.on_update_download_finished(controller, '/tmp/update.dmg', '')
    assert open_url.call_args.args[0].toLocalFile() == '/tmp/update.dmg'
    windows_launcher.assert_not_called()
    controller.exit_for_update.assert_called_once()
    controller.exit_for_update.reset_mock()
    with patch('ui_qt.ui_controller.QDesktopServices.openUrl', return_value=False):
        UIController.on_update_download_finished(controller, '/tmp/update.dmg', '')
    controller.exit_for_update.assert_not_called()
    dialog.set_error.assert_called_once()
