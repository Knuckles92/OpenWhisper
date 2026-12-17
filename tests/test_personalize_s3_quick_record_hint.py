"""Command Mode setup and shortcut reminders stay out of Quick Record."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QLabel, QPushButton

from services.settings import SettingsKey, settings_manager
from ui_qt.widgets.quick_record_tab import QuickRecordTab


@pytest.mark.parametrize("ui", ["classic", "omarchy"])
@pytest.mark.parametrize("command_key", ["", "ctrl+alt+k"])
def test_quick_record_has_no_command_mode_row(monkeypatch, ui, command_key):
    monkeypatch.setenv("OPENWHISPER_UI", ui)
    settings_manager.save_setting(SettingsKey.HOTKEYS, {"command_mode": command_key})
    tab = QuickRecordTab()
    tab.update_hotkeys("*", "-")

    for widget in tab.findChildren((QLabel, QPushButton)):
        if widget.isVisibleTo(tab):
            assert "Command Mode" not in widget.text()
