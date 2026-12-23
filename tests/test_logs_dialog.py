"""Tests for the Help menu log actions and the Logs viewer/exporter dialog."""
import os
from datetime import date

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QDate
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import QApplication, QPlainTextEdit

from services.system.log_export import LEVEL_ERRORS, crash_log_path
from ui_qt.dialogs.logs_dialog import (
    PRESET_ALL,
    PRESET_CUSTOM,
    PRESET_TODAY,
    PRESET_YESTERDAY,
    LogsDialog,
    open_logs_directory,
)


def _seed_logs(tmp_path):
    log = tmp_path / "openwhisper.log"
    (tmp_path / "openwhisper.log.1").write_text(
        "2026-11-29 14:00:00,000 - INFO - app - older boot\n"
        "2026-11-30 16:10:00,000 - WARNING - audio - buffer drop\n"
        "2026-11-30 16:12:00,000 - ERROR - walkthrough - crash during snap\n"
        "Traceback (most recent call last):\n"
        "  RuntimeError: boom\n",
        encoding="utf-8",
    )
    log.write_text(
        "2026-12-01 09:00:00,000 - INFO - app - started today\n"
        "2026-12-01 09:05:00,000 - INFO - ui - ready\n",
        encoding="utf-8",
    )
    return log


class TestLogsDialog:
    def test_defaults_to_today_and_switches_presets(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = LogsDialog(log_file=log, today_provider=lambda: date(2026, 12, 1))

        assert "2026-11-29 to 2026-12-01 (3 days)" in dialog.retained_label.text()
        assert "started today" in dialog.log_view.toPlainText()
        assert "crash during snap" not in dialog.log_view.toPlainText()

        dialog.set_preset(PRESET_YESTERDAY)
        text = dialog.log_view.toPlainText()
        assert "crash during snap" in text
        assert "RuntimeError: boom" in text
        assert "started today" not in text

        dialog.set_preset(PRESET_ALL)
        all_text = dialog.log_view.toPlainText()
        assert "older boot" in all_text
        assert "crash during snap" in all_text
        assert "started today" in all_text

    def test_custom_date_range_and_available_day_picker(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = LogsDialog(log_file=log, today_provider=lambda: date(2026, 12, 1))

        dialog.set_preset(PRESET_CUSTOM)
        assert not dialog.custom_range_widget.isHidden()

        dialog.from_date.setDate(QDate(2026, 11, 29))
        dialog.to_date.setDate(QDate(2026, 11, 30))
        text = dialog.log_view.toPlainText()
        assert "older boot" in text
        assert "crash during snap" in text
        assert "started today" not in text

        # Picking a single retained day from the dropdown narrows From/To to that day.
        idx = next(
            i
            for i in range(dialog.available_day_combo.count())
            if dialog.available_day_combo.itemData(i) == date(2026, 11, 29)
        )
        dialog._on_available_day_picked(idx)
        assert dialog.selected_date_range() == (date(2026, 11, 29), date(2026, 11, 29))
        assert "older boot" in dialog.log_view.toPlainText()
        assert "crash during snap" not in dialog.log_view.toPlainText()

    def test_level_filter_search_and_wrap_toggle(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = LogsDialog(log_file=log, today_provider=lambda: date(2026, 12, 1))
        dialog.set_preset(PRESET_ALL)

        err_idx = dialog.level_combo.findData(LEVEL_ERRORS)
        dialog.level_combo.setCurrentIndex(err_idx)
        text = dialog.log_view.toPlainText()
        assert "crash during snap" in text
        assert "RuntimeError: boom" in text
        assert "buffer drop" not in text
        assert "started today" not in text

        dialog.level_combo.setCurrentIndex(0)
        dialog.search_input.setText("boom")
        dialog._refresh_view()
        searched = dialog.log_view.toPlainText()
        assert "crash during snap" in searched
        assert "RuntimeError: boom" in searched
        assert "older boot" not in searched

        dialog.wrap_check.setChecked(False)
        assert dialog.log_view.lineWrapMode() == QPlainTextEdit.LineWrapMode.NoWrap

    def test_copy_and_full_untruncated_export(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        lines = [
            f"2026-12-01 10:00:{i:02d},000 - INFO - app - entry {i:02d} abcdefghij\n"
            for i in range(30)
        ]
        log.write_text("".join(lines), encoding="utf-8")

        dialog = LogsDialog(
            log_file=log,
            view_max_bytes=250,
            today_provider=lambda: date(2026, 12, 1),
        )
        assert not dialog.notice_banner.isHidden()
        assert "Export saves all" in dialog.notice_label.text()
        assert "entry 29" in dialog.log_view.toPlainText()
        assert "entry 00" not in dialog.log_view.toPlainText()

        assert dialog.copy_logs() is True
        clipboard = QApplication.clipboard()
        assert clipboard is not None
        assert "entry 00" in clipboard.text()
        assert "entry 29" in clipboard.text()

        out = tmp_path / "exported.txt"
        saved = dialog.export_logs_to_file(destination=out)
        assert saved == out
        assert out.read_text(encoding="utf-8") == "".join(lines)
        assert not dialog.show_exported_btn.isHidden()

    def test_export_button_prompts_for_path_and_handles_cancel(self, tmp_path, monkeypatch):
        log = _seed_logs(tmp_path)
        dialog = LogsDialog(log_file=log, today_provider=lambda: date(2026, 12, 1))
        out = tmp_path / "exported.txt"
        choices = iter(["", str(out)])
        monkeypatch.setattr(
            "ui_qt.dialogs.logs_dialog.QFileDialog.getSaveFileName",
            lambda *args: (next(choices), ""),
        )

        dialog.export_btn.click()
        assert not out.exists()
        assert dialog.show_exported_btn.isHidden()

        dialog.export_btn.click()
        assert out.read_bytes() == log.read_bytes()
        assert not dialog.show_exported_btn.isHidden()

    def test_crash_log_toggle_and_export_bundle(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = LogsDialog(log_file=log, today_provider=lambda: date(2026, 12, 1))
        assert dialog.source_switch.isHidden()
        assert dialog.include_crash_check.isHidden()

        crash_log_path(log).write_text("Fatal Python error: Aborted\n", encoding="utf-8")
        dialog.reload(pick_initial_preset=False)
        assert not dialog.source_switch.isHidden()
        assert not dialog.include_crash_check.isHidden()
        assert dialog.include_crash_check.isChecked()

        out = tmp_path / "with-crash.txt"
        dialog.export_logs_to_file(destination=out)
        exported_text = out.read_text(encoding="utf-8")
        assert "started today" in exported_text
        assert "Fatal Python error: Aborted" in exported_text

        dialog.crash_log_btn.click()
        assert "Fatal Python error: Aborted" in dialog.log_view.toPlainText()
        assert not dialog.notice_banner.isHidden()

    def test_empty_date_state_offers_show_all(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = LogsDialog(log_file=log, today_provider=lambda: date(2026, 12, 5))
        dialog.set_preset(PRESET_TODAY)
        assert dialog.viewer_stack.currentIndex() == 1
        assert not dialog.empty_action_btn.isHidden()
        assert not dialog.copy_btn.isEnabled()

        dialog.empty_action_btn.click()
        assert dialog.viewer_stack.currentIndex() == 0
        assert "started today" in dialog.log_view.toPlainText()

    def test_open_logs_directory_reveals_log_or_opens_folder(self, tmp_path, monkeypatch):
        revealed = []
        opened = []
        monkeypatch.setattr(
            "ui_qt.dialogs.logs_dialog.reveal_in_file_manager",
            lambda p: revealed.append(p) or True,
        )
        monkeypatch.setattr(
            "ui_qt.dialogs.logs_dialog.open_folder_in_file_manager",
            lambda p: opened.append(p) or True,
        )

        missing = tmp_path / "logs_dir" / "openwhisper.log"
        assert open_logs_directory(missing) is True
        assert opened == [str(missing.parent)]
        assert revealed == []

        missing.write_text("2026-12-01 09:00:00,000 - INFO - app - hi\n", encoding="utf-8")
        assert open_logs_directory(missing) is True
        assert revealed == [str(missing)]


def test_help_menu_exposes_log_actions(monkeypatch):
    from ui_qt.main_window import MainWindow

    window = MainWindow()
    help_menu = next(
        a.menu() for a in window.title_bar.menu_bar.actions() if a.text() == "Help"
    )
    actions = {a.text(): a for a in help_menu.actions() if not a.isSeparator()}

    for label in ("View Logs…", "Export Logs…", "Open Logs Folder", "About"):
        assert label in actions
        assert actions[label].menuRole() == QAction.MenuRole.NoRole

    fired = []
    window.view_logs_requested.connect(lambda: fired.append("view"))
    window.export_logs_requested.connect(lambda: fired.append("export"))
    window.open_logs_folder_requested.connect(lambda: fired.append("folder"))

    actions["View Logs…"].trigger()
    actions["Export Logs…"].trigger()
    actions["Open Logs Folder"].trigger()
    assert fired == ["view", "export", "folder"]


def test_help_about_opens_with_the_record_shortcut(monkeypatch):
    from config import config
    from services.input.hotkey_manager import format_hotkey_display
    from ui_qt import ui_controller

    shown = []
    monkeypatch.setattr(
        ui_controller.QMessageBox, "about", lambda parent, title, text: shown.append((title, text))
    )
    monkeypatch.setattr(
        "services.settings.settings_manager.load_hotkey_settings",
        lambda: {"record_toggle": "ctrl+shift+r"},
    )
    controller = ui_controller.UIController()
    try:
        # Called directly too: an exception in a slot aborts instead of failing.
        controller.show_about_dialog()
        controller.main_window.show_about()
    finally:
        controller.cleanup()

    assert len(shown) == 2
    title, text = shown[0]
    assert title == "About OpenWhisper"
    assert f"Version {config.VERSION}" in text
    assert f"record hotkey: {format_hotkey_display('ctrl+shift+r')}" in text
