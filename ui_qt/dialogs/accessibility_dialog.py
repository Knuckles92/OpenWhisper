"""Optional macOS auto-paste setup, shared by startup and Settings."""

import logging

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication, QDialog, QHBoxLayout, QToolTip, QVBoxLayout

from services.input import accessibility_grant
from services.input._hotkey_pynput import accessibility_app_bundle
from services.input.hotkey_manager import (
    accessibility_permission_instructions,
    is_accessibility_trusted,
    request_accessibility_trust,
)
from services.settings import SettingsKey, settings_manager
from ui_qt.widgets.buttons import Button, compact_primary_button, neutral_button
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)


def paste_status(enabled: bool) -> tuple[bool, str]:
    """Whether to offer setup and what to show beside the auto-paste switch."""
    from services.input import hotkey_manager

    if not enabled:
        return False, "Insert the transcript into the active window."
    if hotkey_manager.is_accessibility_trusted():
        return False, "Accessibility enabled. Text goes to the app you're typing in."
    return True, "Auto-paste needs Accessibility access. Use ⌘V to paste for now."


def open_accessibility_pane() -> bool:
    return QDesktopServices.openUrl(QUrl(
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
    ))


class AccessibilityDialog(QDialog):
    def __init__(self, parent=None, lost=False):
        super().__init__(parent)
        self.setObjectName("accessibilityDialog")
        self.setWindowTitle("Turn auto-paste back on" if lost else "Set up auto-paste")
        self._trusted = None
        self._stale_entry_cleared = False
        self._repair_status = ""
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setMinimumWidth(520)
        # As short as the copy allows; the labels raise the floor as they wrap.
        self.resize(560, 1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        def paragraph(text, name="consentBodyLabel"):
            label = WrappedLabel(text)
            label.setObjectName(name)
            label.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(label)
            return label

        self.heading = paragraph("", "headerLabel")
        self._setup_title = (
            "Auto-paste needs Accessibility access again" if lost
            else "Paste transcriptions into the app you’re using"
        )
        self.explanation = paragraph(
            "macOS can ask again after an update changes the app’s signature. "
            "Allow this copy in Accessibility Settings. Until then, paste with ⌘V."
            if lost else
            "Auto-paste needs Accessibility access, separate from microphone access. "
            "You can still record and paste copied text with ⌘V."
        )
        self.bundle = accessibility_app_bundle()
        name = self.bundle.stem if self.bundle else "OpenWhisper"
        if self.bundle:
            instructions = (
                f"1. Open Accessibility Settings below.\n"
                f"2. Turn on {name}.\n"
                "3. Come back here — we’ll check access automatically."
            )
        else:
            instructions = accessibility_permission_instructions()
        # Empty off macOS, where there is no Accessibility pane to describe.
        self.instructions = paragraph(instructions)
        if self.bundle:
            path_label = WrappedLabel(f"Running app: {self.bundle}", break_long_words=True)
            path_label.setObjectName("infoLabel")
            path_label.setTextFormat(Qt.TextFormat.PlainText)
            path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(path_label)

        # Secondary helpers sit with the steps; the footer holds the choice.
        helpers = QHBoxLayout()
        helpers.setSpacing(8)
        if self.bundle:
            self.finder_button = neutral_button(Button("Show App in Finder"))
            self.finder_button.clicked.connect(self._reveal_app)
            helpers.addWidget(self.finder_button)
            self.copy_path_button = neutral_button(Button("Copy App Path"))
            self.copy_path_button.setAutoDefault(False)
            self.copy_path_button.setToolTip("Replace the clipboard with the path to the running app.")
            self.copy_path_button.clicked.connect(self._copy_app_path)
            helpers.addWidget(self.copy_path_button)
        self.help_button = neutral_button(Button("Already enabled or missing from the list?"))
        self.help_button.setCheckable(True)
        self.help_button.setAutoDefault(False)
        helpers.addWidget(self.help_button)
        helpers.addStretch()
        layout.addLayout(helpers)
        # Never reset Python.app's grant for a development launch.
        self._can_repair = bool(accessibility_grant._frozen_bundle_id())
        self.recovery = paragraph(
            "If the app is missing, use + to add the running copy. "
            "An enabled switch can still belong to an older build. If access stays "
            "undetected, choose Repair old Accessibility entry… and allow this copy again."
            if self._can_repair else
            f"Use + to add {name}. If an older entry is enabled but access still fails, "
            "remove it with −, add this copy, and enable it. "
            "If access still isn’t detected, quit and reopen OpenWhisper."
        )
        self.help_button.setChecked(bool(lost))
        self.help_button.toggled.connect(self._show_recovery)
        self.repair_button = neutral_button(Button("Repair old Accessibility entry…"))
        self.repair_button.setAutoDefault(False)
        self.repair_button.setToolTip(
            "Removes only OpenWhisper’s Accessibility entry. You must enable it again."
        )
        self.repair_button.clicked.connect(self._repair_access)
        recovery_actions = QHBoxLayout()
        recovery_actions.setSpacing(8)
        recovery_actions.addWidget(self.repair_button)
        if self.bundle:
            self.copy_fix_prompt_button = neutral_button(Button("Copy Fix Prompt for Agent"))
            self.copy_fix_prompt_button.setAutoDefault(False)
            self.copy_fix_prompt_button.setToolTip("Copy troubleshooting instructions to paste into your agent.")
            self.copy_fix_prompt_button.clicked.connect(self._copy_fix_prompt)
            recovery_actions.addWidget(self.copy_fix_prompt_button)
        recovery_actions.addStretch()
        layout.addLayout(recovery_actions)
        self.status = paragraph("")
        self.return_hint = paragraph(
            "You can return to setup from Settings → Home → Set up auto-paste…",
            "infoLabel",
        )

        layout.addStretch(1)
        layout.addSpacing(4)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        actions.addStretch()
        self.done_button = neutral_button(Button("Continue with clipboard"))
        self.done_button.clicked.connect(self.close)
        actions.addWidget(self.done_button)
        self.open_button = compact_primary_button(Button("Open Accessibility Settings"))
        self.open_button.clicked.connect(self.open_settings)
        actions.addWidget(self.open_button)
        layout.addLayout(actions)
        self.open_button.setDefault(True)
        # Otherwise the first helper takes focus, and Enter would click it.
        self.open_button.setFocus()
        if self.bundle:
            self.finder_button.setAutoDefault(False)

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh_status)
        self.refresh_status()

    def showEvent(self, event):
        super().showEvent(event)
        try:
            settings_manager.save_setting(SettingsKey.MACOS_ACCESSIBILITY_INTRO_SEEN, True)
        except Exception:
            logger.exception("Could not remember Accessibility introduction")
        self.refresh_status()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def refresh_status(self):
        trusted = is_accessibility_trusted()
        if trusted is not self._trusted:
            self._trusted = trusted
            accessibility_grant.remember_grant(trusted)
            self.heading.setText("Accessibility enabled" if trusted else self._setup_title)
            self.explanation.setVisible(not trusted)
            self.instructions.setVisible(not trusted and bool(self.instructions.text()))
            self.return_hint.setVisible(not trusted)
            self.open_button.setVisible(not trusted)
            self._show_recovery(self.help_button.isChecked())
            if trusted:
                self.done_button.setDefault(True)
            else:
                self.open_button.setDefault(True)
        self.status.setText(
            "Accessibility is enabled. Try dictating into a blank TextEdit document."
            if trusted else self._repair_status or "Access not detected yet. Clipboard paste is available."
        )
        self.done_button.setText("Done" if trusted else "Continue with clipboard")
        self.repair_button.setEnabled(not trusted and not self._stale_entry_cleared)

    def _show_recovery(self, expanded):
        troubleshooting = not self._trusted and not self._stale_entry_cleared
        self.help_button.setVisible(troubleshooting)
        visible = expanded and troubleshooting
        self.recovery.setVisible(visible)
        self.repair_button.setVisible(visible and self._can_repair)
        if self.bundle:
            self.copy_path_button.setVisible(self._stale_entry_cleared and not self._trusted)
            self.copy_fix_prompt_button.setVisible(expanded and not self._trusted)

    def open_settings(self):
        """Request access only after an explicit click in setup."""
        if is_accessibility_trusted():
            self.refresh_status()
            return
        request_accessibility_trust()
        if not open_accessibility_pane():
            self._repair_status = "Open System Settings → Privacy & Security → Accessibility."
            self.refresh_status()

    def _repair_access(self):
        if is_accessibility_trusted() or self._stale_entry_cleared:
            self.refresh_status()
            return
        if accessibility_grant.reset_stale_grant():
            self._stale_entry_cleared = True
            self._repair_status = "Old entry removed. Waiting for Accessibility access."
            self.explanation.setText(
                "Turn on OpenWhisper in Accessibility Settings. If it’s missing, "
                "add the copy you’re running."
            )
            self.instructions.setText(
                "1. In Accessibility Settings, click + and authenticate if asked.\n"
                "2. Select the app shown below, click Open and turn it on.\n\n"
                "To find this exact copy, use Copy App Path. In the file picker, "
                "press ⇧⌘G, paste with ⌘V and press Return."
                if self.bundle else
                "Click +, authenticate if asked, then select the running OpenWhisper app and click Open."
            )
            self.instructions.show()
            self._show_recovery(self.help_button.isChecked())
        else:
            self._repair_status = (
                "Couldn’t remove the old entry. In Accessibility Settings, select "
                "OpenWhisper, remove it with −, then use + to add this copy and enable it."
            )
        self.open_settings()
        self.refresh_status()

    def _copy_app_path(self):
        QApplication.clipboard().setText(str(self.bundle))
        button = self.copy_path_button
        QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), "App path copied", button)

    def _copy_fix_prompt(self):
        QApplication.clipboard().setText(
            "Help me get OpenWhisper auto-paste working on this Mac.\n\n"
            f"Running app bundle\n{self.bundle}\n\n"
            f"OpenWhisper currently says “{self.status.text()}”\n\n"
            "Check System Settings → Privacy & Security → Accessibility and help me enable "
            "the app at the path above. If it’s missing, use + to add that copy. If an older "
            "entry is enabled but OpenWhisper still reports missing access, help me remove "
            "the stale entry and add the current copy. Pause for me to handle any macOS "
            "authentication prompt. Then check whether OpenWhisper detects access and help "
            "me verify auto-paste in a scratch document."
        )
        button = self.copy_fix_prompt_button
        QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), "Fix prompt copied", button)

    def _reveal_app(self):
        # Reveal the bundle itself so it can be dragged into the permissions list.
        from AppKit import NSWorkspace
        from Foundation import NSURL

        NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
            [NSURL.fileURLWithPath_(str(self.bundle))]
        )


def show_accessibility_setup(parent, lost=False):
    """Keep a single non-modal setup window per owner."""
    existing = parent.findChild(AccessibilityDialog)
    if existing is not None:
        existing.show()
        existing.raise_()
        existing.activateWindow()
        return existing
    dialog = AccessibilityDialog(parent, lost=lost)
    dialog.show()
    return dialog
