"""Tests for the Help menu log actions, the Logs window and its export check."""
import os
from datetime import date

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from services.system.log_export import crash_log_path
from services.system.log_privacy import CUSTOM, FILE, USER, KnownNames
from ui_qt.dialogs import logs_dialog
from ui_qt.dialogs.logs_dialog import (
    SCOPE_CRASH,
    SCOPE_DAYS,
    SCOPE_EVERYTHING,
    SCOPE_PROBLEMS,
    SCOPE_SHOWN,
    LogsDialog,
    open_logs_directory,
)

TODAY = date(2026, 12, 1)


@pytest.fixture(autouse=True)
def _no_real_names(monkeypatch):
    monkeypatch.setattr(logs_dialog, "known_names", lambda: KnownNames(users=["dana"]))


def _open(log, today=TODAY, **kwargs):
    return LogsDialog(log_file=log, today_provider=lambda: today, **kwargs)


def _messages(dialog):
    return [entry.message for entry in dialog.entries_view.entries]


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
    def test_opens_on_the_newest_day_and_switches(self, tmp_path):
        dialog = _open(_seed_logs(tmp_path))
        assert dialog.selected_days() == {TODAY}
        assert _messages(dialog) == ["started today", "ready"]

        dialog.select_days([date(2026, 11, 30)])
        assert _messages(dialog) == ["buffer drop", "crash during snap"]
        assert "RuntimeError: boom" in dialog.entries_view.entries[1].detail

        dialog.select_days(None)
        assert _messages(dialog)[0] == "older boot"
        assert dialog.entries_view.dated

    def test_opens_on_the_last_day_with_entries_when_today_has_none(self, tmp_path):
        dialog = _open(_seed_logs(tmp_path), today=date(2026, 12, 5))
        assert dialog.selected_days() == {TODAY}

    def test_several_days_and_refresh_keeps_them(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = _open(log)
        picked = {date(2026, 11, 29), TODAY}
        dialog.select_days(picked)
        assert _messages(dialog) == ["older boot", "started today", "ready"]

        with log.open("a", encoding="utf-8") as handle:
            handle.write("2026-12-01 09:06:00,000 - INFO - ui - later\n")
        dialog.reload()
        assert dialog.selected_days() == picked
        assert _messages(dialog)[-1] == "later"

    def test_levels_turn_on_apart_and_together(self, tmp_path):
        dialog = _open(_seed_logs(tmp_path))
        dialog.select_days(None)
        assert dialog.warnings_chip.text().endswith("1")
        assert dialog.errors_chip.text().endswith("1")

        dialog.errors_chip.click()
        assert _messages(dialog) == ["crash during snap"]
        assert not dialog.all_chip.isChecked()
        dialog.warnings_chip.click()
        assert _messages(dialog) == ["buffer drop", "crash during snap"]
        dialog.errors_chip.click()
        assert _messages(dialog) == ["buffer drop"]
        dialog.warnings_chip.click()
        assert dialog.all_chip.isChecked()
        assert len(_messages(dialog)) == 5

    def test_search_and_an_empty_result(self, tmp_path):
        dialog = _open(_seed_logs(tmp_path))
        dialog.select_days(None)
        dialog.search_input.setText("boom")
        dialog._refresh_view()
        assert _messages(dialog) == ["crash during snap"]

        dialog.search_input.setText("no such thing")
        dialog._refresh_view()
        assert dialog.viewer_stack.currentIndex() == 2
        dialog.empty_action_btn.click()
        assert dialog.viewer_stack.currentIndex() == 0
        assert len(_messages(dialog)) == 5

    def test_copy_gives_the_lines_as_written(self, tmp_path):
        dialog = _open(_seed_logs(tmp_path))
        dialog.select_days([date(2026, 11, 30)])
        dialog.entries_view.selectAll()
        assert dialog.entries_view.copy_selected()
        assert QApplication.clipboard().text() == (tmp_path / "openwhisper.log.1").read_text(
            encoding="utf-8"
        ).split("\n", 1)[1]

    def test_no_logs(self, tmp_path):
        dialog = _open(tmp_path / "openwhisper.log")
        assert dialog.viewer_stack.currentIndex() == 2
        assert not dialog.export_btn.isEnabled()

    def test_long_logs_show_the_end_and_export_whole(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        lines = [
            f"2026-12-01 10:00:{i:02d},000 - INFO - app - entry {i:02d} abcdefghij\n"
            for i in range(30)
        ]
        log.write_text("".join(lines), encoding="utf-8")
        dialog = _open(log, view_max_bytes=250)
        assert "An export has all of them" in dialog.notice_label.text()
        assert "entry 29 abcdefghij" in _messages(dialog)
        assert "entry 00 abcdefghij" not in _messages(dialog)
        exported = "".join(dialog.export_texts(SCOPE_DAYS, False))
        assert exported.encode("utf-8") == log.read_bytes()

    def test_crash_log_has_its_own_place(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = _open(log)
        assert dialog.rail.crash_btn.isHidden()
        crash_log_path(log).write_text("Fatal Python error: Aborted\n", encoding="utf-8")
        dialog.reload()
        assert "1 crash report" in dialog.rail.crash_btn.text()

        dialog.rail.crash_btn.click()
        assert "Fatal Python error" in dialog.crash_view.toPlainText()
        assert not dialog.search_input.isEnabled()
        assert dialog.export_scopes() == []
        assert dialog.export_texts(SCOPE_CRASH, True)[-1].rstrip() == "Fatal Python error: Aborted"

        dialog.select_days([TODAY])
        assert not dialog.crash_shown
        assert _messages(dialog) == ["started today", "ready"]

    @pytest.mark.parametrize("width", [600, 760, 1040])
    def test_tools_fit_the_window(self, tmp_path, width):
        dialog = _open(_seed_logs(tmp_path))
        dialog.resize(width, 480)
        dialog.show()
        QApplication.processEvents()
        for button in (dialog.warnings_chip, dialog.export_btn, dialog.open_folder_btn):
            assert button.width() >= button.minimumSizeHint().width()
            assert dialog.rect().contains(button.mapTo(dialog, button.rect().bottomRight()))


class TestExport:
    def test_menu_offers_what_is_on_screen(self, tmp_path):
        log = _seed_logs(tmp_path)
        dialog = _open(log)
        # Nothing went wrong today, so there are no warnings to offer.
        assert [s.key for s in dialog.export_scopes()] == [SCOPE_DAYS, SCOPE_EVERYTHING]

        dialog.select_days([date(2026, 11, 30)])
        dialog.errors_chip.click()
        scopes = {s.key: s for s in dialog.export_scopes()}
        assert list(scopes) == [SCOPE_SHOWN, SCOPE_DAYS, SCOPE_PROBLEMS, SCOPE_EVERYTHING]
        for key, scope in scopes.items():
            texts = dialog.export_texts(key, False)
            assert (len(texts), len("".join(texts))) == (scope.records, scope.size)

    def test_menu_opens_and_closes(self, tmp_path):
        dialog = _open(_seed_logs(tmp_path))
        dialog.show()
        dialog.export_btn.click()
        assert dialog.export_menu.isVisible()
        assert dialog.export_menu.crash_check.isHidden()
        dialog.export_btn.click()
        assert not dialog.export_menu.isVisible()

        dialog.open_export_menu()
        QTest.mouseClick(dialog.entries_view.viewport(), Qt.MouseButton.LeftButton)
        assert not dialog.export_menu.isVisible()

        dialog.open_export_menu()
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert not dialog.export_menu.isVisible()
        assert dialog.isVisible()

    def test_help_export_opens_the_menu_under_its_button(self, tmp_path, monkeypatch):
        monkeypatch.setattr(logs_dialog, "_window", None)
        dialog = logs_dialog.show_logs_dialog(log_file=_seed_logs(tmp_path), focus_export=True)
        QApplication.processEvents()
        menu, button = dialog.export_menu, dialog.export_btn
        assert menu.isVisible()
        right = button.mapTo(dialog, button.rect().bottomRight())
        assert abs(menu.geometry().right() - right.x()) <= 1
        assert menu.y() > right.y()

    def test_check_hides_by_default_and_saves_what_was_reviewed(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        line = "2026-12-01 09:00:00,000 - INFO - app - Re-transcribing audio file: /home/dana/a b.mp3\n"
        log.write_text(line, encoding="utf-8")
        crash_log_path(log).write_text("Fatal Python error: Aborted\n", encoding="utf-8")
        dialog = _open(log)
        share = dialog.start_export(SCOPE_DAYS, True)
        assert not share.rows[USER].isHidden() and not share.rows[FILE].isHidden()
        assert share.rows[CUSTOM].isHidden()
        assert "/home/[user]/[file]" in share.preview.toPlainText()

        # The app goes on logging; none of it was reviewed.
        with log.open("a", encoding="utf-8") as handle:
            handle.write("2026-12-01 09:01:00,000 - INFO - app - unseen\n")
        out = tmp_path / "share.txt"
        assert share.save_to_file(out) == out
        assert out.read_text(encoding="utf-8") == (
            line.replace("dana/a b.mp3", "[user]/[file]")
            + "\n=== Crash log (openwhisper.crash.log) ===\nFatal Python error: Aborted\n"
        )
        assert "dana" in log.read_text(encoding="utf-8")
        assert not dialog.show_exported_btn.isHidden()

    def test_showing_everything_saves_the_exact_bytes(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        raw = b"2026-12-01 09:00:00,000 - INFO - app - /home/dana/x \xff caf\xc3\xa9\r\n"
        log.write_bytes(raw)
        share = _open(log).start_export(SCOPE_DAYS, False)
        share.all_btn.click()
        assert share.save_btn.text() == "Save…"
        share.save_to_file(tmp_path / "raw.txt")
        assert (tmp_path / "raw.txt").read_bytes() == raw

    def test_copy_puts_the_reviewed_text_on_the_clipboard(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        line = "2026-12-01 09:00:00,000 - INFO - app - Re-transcribing audio file: /home/dana/a.mp3\n"
        # Bytes, so Windows doesn't turn the newline into \r\n.
        log.write_bytes(line.encode("utf-8"))
        dialog = _open(log)
        assert dialog.export_menu.go_btn.text() == "Check, then copy or save…"
        share = dialog.start_export(SCOPE_DAYS, False)
        assert share.copy_btn.text() == "Copy clean text"

        share.copy_btn.click()
        assert QApplication.clipboard().text() == share.output_text()
        assert "dana" not in QApplication.clipboard().text()
        assert share.copy_btn.text() == "Copied"
        assert share.isVisible()

        # Changing what is hidden makes the copy stale, so the button says copy again.
        share.all_btn.click()
        assert share.copy_btn.text() == "Copy to clipboard"
        share.copy_btn.click()
        assert QApplication.clipboard().text() == line

    def test_words_of_your_own(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        log.write_text("2026-12-01 09:00:00,000 - INFO - app - about Acme\n", encoding="utf-8")
        share = _open(log).start_export(SCOPE_DAYS, False)
        assert "Nothing private" in share.summary.text()
        assert "about Acme" in share.preview.toPlainText()

        share.word_input.setText("zebra")
        QTest.keyClick(share.word_input, Qt.Key.Key_Return)
        assert "isn't in this file" in share.word_note.text()
        assert share.privacy.words == ()

        share.word_input.setText("acme")
        QTest.keyClick(share.word_input, Qt.Key.Key_Return)
        assert "about [hidden]" in share.output_text()
        share.remove_word("acme")
        assert "about Acme" in share.output_text()

    def test_marks_line_up_past_wide_characters(self, tmp_path):
        log = tmp_path / "openwhisper.log"
        log.write_text(
            "2026-12-01 09:00:00,000 - INFO - app - \U0001f600 /home/dana/x\n", encoding="utf-8"
        )
        share = _open(log).start_export(SCOPE_DAYS, False)
        (start, length, hidden), = share._highlighter.marks[0]
        cursor = share.preview.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(start + length, cursor.MoveMode.KeepAnchor)
        assert (cursor.selectedText(), hidden) == ("[user]", True)

    def test_save_can_be_canceled_and_never_replaces_the_log(self, tmp_path, monkeypatch):
        log = _seed_logs(tmp_path)
        before = log.read_bytes()
        shown = []
        choices = iter(["", str(log), str(tmp_path / "out.txt")])
        monkeypatch.setattr(
            "ui_qt.dialogs.log_share_dialog.QFileDialog.getSaveFileName",
            lambda *args: (next(choices), ""),
        )
        monkeypatch.setattr(
            "ui_qt.dialogs.log_share_dialog.QMessageBox.information",
            lambda *args: shown.append(args[-1]),
        )
        share = _open(log).start_export(SCOPE_DAYS, False)
        share.save_btn.click()
        share.save_btn.click()
        assert "own log files" in shown[0]
        assert log.read_bytes() == before
        share.save_btn.click()
        assert (tmp_path / "out.txt").read_bytes() == before


class TestOpenFolder:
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
