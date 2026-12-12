"""One dismissible notice for the move from ad-hoc to Developer ID signing."""

import logging

from PyQt6.QtCore import QProcess, QTimer
from PyQt6.QtWidgets import QApplication, QVBoxLayout, QWidget

from services.input.hotkey_manager import is_accessibility_trusted
from services.settings import SettingsKey, settings_manager
from services.update.app_update_macos import running_bundle
from ui_qt.utils.icons import design_icon
from ui_qt.widgets.buttons import Button, fit_compact_button, neutral_button
from ui_qt.widgets.setting_tile import InfoTile

logger = logging.getLogger(__name__)


class MacSigningNotice(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.hide()
        if SettingsKey.MACOS_SIGNING_NOTICE_SEEN.read(settings_manager.load_all_settings()):
            return
        bundle = running_bundle()
        if not bundle:
            return

        # Inspect the running copy, since preview builds can have the same
        # version as a signed release. Never wait for codesign on the UI thread.
        self._check = QProcess(self)
        self._check.finished.connect(self._checked)
        self._check.start("/usr/bin/codesign", ["-dv", "--verbose=2", bundle])
        QTimer.singleShot(5000, self._check.kill)

    def _checked(self, code: int, status: QProcess.ExitStatus) -> None:
        if code != 0 or status != QProcess.ExitStatus.NormalExit:
            return
        details = bytes(self._check.readAllStandardError()).splitlines()
        if not any(line.startswith(b"Authority=Developer ID Application:") for line in details):
            return
        # A first install has no old permissions to migrate. Remember it now
        # so its second launch doesn't look like an upgrade.
        if settings_manager.is_new_install():
            self._dismiss()
            return

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 4, 16, 4)
        tile = InfoTile(
            "OpenWhisper is now signed with Apple Developer ID",
            "macOS may ask once more for microphone or Accessibility access. "
            "If recording and auto-paste work, you’re all set. "
            "Future updates should remember your choices.",
            design_icon("info-blue.svg"),
        )
        tile.setProperty("kind", "intro")
        dismiss = neutral_button(Button("Got it"))
        dismiss.setAccessibleName("Dismiss macOS permissions notice")
        fit_compact_button(dismiss, 80)
        dismiss.clicked.connect(self._dismiss)
        tile.add_trailing(dismiss)
        self.setup_button = neutral_button(Button("Set up auto-paste…"))
        self.setup_button.clicked.connect(self._setup_paste)
        tile.add_trailing(self.setup_button)
        self._refresh_access()
        QApplication.instance().applicationStateChanged.connect(self._refresh_access)
        layout.addWidget(tile)
        self.show()

    def _refresh_access(self):
        enabled = SettingsKey.AUTO_PASTE.read(settings_manager.load_all_settings())
        self.setup_button.setVisible(enabled and not is_accessibility_trusted())

    def _setup_paste(self):
        from ui_qt.dialogs.accessibility_dialog import show_accessibility_setup

        dialog = show_accessibility_setup(self.window())
        dialog.finished.connect(self._refresh_access)

    def _dismiss(self) -> None:
        if hasattr(self, "setup_button"):
            QApplication.instance().applicationStateChanged.disconnect(self._refresh_access)
        self.hide()
        try:
            settings_manager.save_setting(SettingsKey.MACOS_SIGNING_NOTICE_SEEN, True)
        except Exception:
            logger.exception("Could not remember dismissal of the macOS signing notice")
