"""Pasting a dictation back into the window it started in."""

import os
from dataclasses import replace
from unittest.mock import Mock

import pytest

from services.focus_context import AppIdentity, window_target as wt
from services.settings import SettingsKey
from tests import test_personalize_foundation_runtime as runtime
from tests.fakes.personalize import assert_wrapped_labels_fit, large_fonts, settings_dialogs
from tests.test_clipboard import FakeClipboard
from ui_qt.clipboard import TemporaryClipboard
from ui_qt.overlays.waveform_overlay import WaveformOverlay
from ui_qt.ui_controller import UIController


@pytest.fixture
def h(base_runtime, monkeypatch):
    harness = base_runtime
    ui = harness.ui
    ui.clipboard = FakeClipboard()
    ui._temporary_clipboard = TemporaryClipboard(ui.clipboard)
    for name in ("transcript_still_staged", "cancel_transcript_clipboard",
                 "keep_staged_transcript", "commit_transcript_clipboard",
                 "schedule_clipboard_restore"):
        monkeypatch.setattr(ui, name, getattr(UIController, name).__get__(ui), raising=False)

    def stage(*args, **kwargs):
        ui.stages.append((args, kwargs))
        return UIController.stage_transcript_for_paste(ui, *args, **kwargs)

    monkeypatch.setattr(ui, "stage_transcript_for_paste", stage)
    yield harness
    ui._temporary_clipboard.cleanup()


base_runtime = runtime.h
KEY = SettingsKey.PASTE_INTO_ORIGINAL_WINDOW
EDITOR, OTHER, TASKBAR = 101, 202, 303


class Desktop:
    """Stands in for the Win32 calls behind window_target."""

    def __init__(self):
        self.windows = {
            EDITOR: dict(pid=11, class_name="Notepad", app="notepad.exe", title="draft - Notepad"),
            OTHER: dict(pid=22, class_name="Chat", app="chat.exe", title="Chat"),
            TASKBAR: dict(pid=33, class_name="Shell_TrayWnd", app="explorer.exe", title=""),
        }
        self.current = EDITOR
        self.started = {11: 1000, 22: 2000, 33: 3000}
        self.admin = set()
        self.unusable = set()
        self.refuses_focus = False
        self.raised = []

    def foreground(self):
        return self.current

    def identity(self):
        window = self.windows[self.current]
        return AppIdentity(window["app"], window["app"], pid=window["pid"],
                           window=hex(self.current))

    def pid(self, hwnd):
        return self.windows.get(hwnd, {}).get("pid", 0)

    def class_name(self, hwnd):
        return self.windows.get(hwnd, {}).get("class_name", "")

    def title(self, hwnd):
        return self.windows.get(hwnd, {}).get("title", "")

    def usable(self, hwnd):
        return hwnd in self.windows and hwnd not in self.unusable

    def process_started(self, pid):
        return self.started.get(pid, 0)

    def elevated(self, pid):
        return pid in self.admin

    def minimized(self, hwnd):
        return False

    def restore(self, hwnd):
        raise AssertionError("Unexpected restore")

    def raise_window(self, hwnd):
        self.raised.append(hwnd)
        if not self.refuses_focus:
            self.current = hwnd


@pytest.fixture
def desktop(monkeypatch):
    fake = Desktop()
    monkeypatch.setattr(wt, "AVAILABLE", True)
    monkeypatch.setattr(wt, "_native", lambda: fake)
    monkeypatch.setattr(wt, "_SETTLE_S", 0)
    monkeypatch.setattr(wt, "_ACTIVATE_TIMEOUT_S", 0.02)
    return fake


def test_activation_brings_the_captured_window_back(desktop):
    target = wt.capture()
    assert target.hwnd == EDITOR and target.title == "draft - Notepad"
    assert "draft" not in repr(target)
    desktop.current = OTHER
    assert wt.activate(target)
    assert desktop.current == EDITOR and desktop.raised == [EDITOR]


@pytest.mark.parametrize("case", ["delayed", "stuck", "closed"])
def test_restore_must_finish_before_activation(desktop, monkeypatch, case):
    target = wt.capture()
    desktop.current = OTHER
    monkeypatch.setattr(wt, "_RESTORE_TIMEOUT_S", .05)
    desktop.restore = Mock()
    if case == "stuck":
        desktop.minimized = Mock(return_value=True)
    else:
        desktop.minimized = Mock(side_effect=[True, True, False, False])
    if case == "closed":
        desktop.restore.side_effect = lambda hwnd: desktop.windows.pop(hwnd)
    assert wt.activate(target) == (case == "delayed")
    desktop.restore.assert_called_once_with(EDITOR)
    assert desktop.raised == ([EDITOR] if case == "delayed" else [])


def test_a_retitled_window_is_still_the_same_one(desktop):
    target = wt.capture()
    desktop.windows[EDITOR]["title"] = "*draft - Notepad"
    desktop.current = OTHER
    assert wt.activate(target)


@pytest.mark.parametrize("case", [
    "closed", "handle reused", "pid reused", "other class", "unusable", "administrator",
    "refuses focus",
])
def test_an_unverifiable_window_is_never_accepted(desktop, case):
    target = wt.capture()
    desktop.current = OTHER
    if case == "closed":
        del desktop.windows[EDITOR]
    if case == "handle reused":
        desktop.windows[EDITOR]["pid"] = 22
    if case == "pid reused":
        desktop.started[11] = 9999
    if case == "other class":
        desktop.windows[EDITOR]["class_name"] = "Dialog"
    if case == "unusable":
        desktop.unusable.add(EDITOR)
    if case == "administrator":
        desktop.admin.add(11)
    if case == "refuses focus":
        desktop.refuses_focus = True
    assert not wt.activate(target)
    assert desktop.current == OTHER


def test_an_elevated_copy_may_paste_into_an_elevated_window(desktop):
    target = wt.capture()
    desktop.admin.update({11, os.getpid()})
    assert wt.activate(target)


@pytest.mark.parametrize(("before", "after"), [
    ("Inbox - Gmail", "Search"),
    ("Thread A - Gmail", "Thread B - Gmail"),
    ("Unlisted A", "Unlisted B"),
])
def test_a_changed_browser_caption_is_refused(desktop, before, after):
    desktop.windows[EDITOR].update(app="chrome.exe", title=before)
    target = wt.capture()
    desktop.current = OTHER
    assert wt.activate(target)
    desktop.current = OTHER
    desktop.windows[EDITOR]["title"] = after
    assert not wt.activate(target)
    assert desktop.current == OTHER


def test_a_browser_with_no_readable_title_is_not_a_target(desktop):
    desktop.windows[EDITOR].update(app="chrome.exe", title="")
    assert not wt.capture().hwnd


@pytest.mark.parametrize("window", [TASKBAR, 0])
def test_the_shell_and_no_window_are_not_targets(desktop, window):
    desktop.current = window
    target = wt.capture()
    assert target == wt.WindowTarget()
    assert not wt.activate(target)


def start(h, desktop, **settings):
    h.settings.values.update({KEY: True, SettingsKey.APP_CONTEXT_ENABLED: False, **settings})
    h.controller.recording_target_changed = runtime.Signal()
    assert h.runtime.start_recording()
    desktop.current = OTHER
    h.runtime.stop_recording()


def test_text_goes_to_the_window_recording_started_in(h, desktop):
    h.paste.side_effect = lambda: desktop.raised.append(("paste", desktop.current))
    start(h, desktop)
    assert h.controller.recording_target_changed.calls == [("draft - Notepad",)]
    h.ui.scratchpad_focused = True
    h.runtime.on_transcription_complete("done")
    assert desktop.raised == [EDITOR, ("paste", EDITOR)]
    assert h.ui.stages and not h.ui.scratchpad


def test_each_recording_keeps_its_own_target(h, desktop):
    start(h, desktop)
    first = h.runtime._active_job.window_target
    h.runtime.on_transcription_complete("one")
    desktop.current = OTHER
    assert h.runtime.start_recording()
    h.runtime.stop_recording()
    assert (first.hwnd, h.runtime._active_job.window_target.hwnd) == (EDITOR, OTHER)


@pytest.mark.parametrize("copy", [True, False])
def test_a_lost_window_keeps_the_text_in_history_only(h, desktop, copy):
    start(h, desktop, **{SettingsKey.COPY_CLIPBOARD: copy})
    del desktop.windows[EDITOR]
    h.runtime.on_transcription_complete("done")
    h.paste.assert_not_called()
    assert not h.ui.stages and bool(h.ui.copied) == copy
    assert "Saved in History" in h.ui.statuses[-1]
    assert h.history.entries


def test_focus_moving_during_staging_stops_the_paste(h, desktop, monkeypatch):
    start(h, desktop)
    stage = h.ui.stage_transcript_for_paste

    def switch(*args, **kwargs):
        desktop.current = OTHER
        return stage(*args, **kwargs)

    monkeypatch.setattr(h.ui, "stage_transcript_for_paste", switch)
    h.runtime.on_transcription_complete("done")
    h.paste.assert_not_called()
    assert "Saved in History" in h.ui.statuses[-1]


@pytest.mark.parametrize("case", ["default", "auto paste off", "other platform", "api"])
def test_ordinary_delivery_is_unchanged(h, desktop, monkeypatch, case):
    assert not KEY.read({})
    h.settings.values[SettingsKey.APP_CONTEXT_ENABLED] = False
    if case != "default":
        h.settings.values[KEY] = True
    if case == "auto paste off":
        h.settings.values[SettingsKey.AUTO_PASTE] = False
    if case == "other platform":
        monkeypatch.setattr(wt, "AVAILABLE", False)
    capture = Mock()
    monkeypatch.setattr(wt, "capture", capture)
    assert h.runtime.start_recording(source="api" if case == "api" else "hotkey")
    h.runtime.stop_recording()
    desktop.current = OTHER
    h.runtime.on_transcription_complete("done")
    capture.assert_not_called()
    assert not desktop.raised
    assert h.paste.call_count == int(case != "auto paste off")


@pytest.mark.parametrize("case", ["disabled", "missing", "invalid", "unreadable"])
def test_losing_the_setting_mid_job_never_redirects_the_paste(h, desktop, case):
    start(h, desktop)
    if case == "missing":
        h.settings.values.clear()
    elif case == "unreadable":
        h.settings.load_all_settings = Mock(side_effect=OSError("unavailable"))
    else:
        h.settings.values[KEY] = False if case == "disabled" else "invalid"
    h.runtime.on_transcription_complete("done")
    assert h.history.entries and not desktop.raised
    assert not h.ui.copied and not h.ui.stages
    h.paste.assert_not_called()


@pytest.mark.parametrize("restore", [True, False])
@pytest.mark.parametrize("prior", ["", "previous"])
@pytest.mark.parametrize("case", ["switch", "copy", "new clipboard", "send error", "success"])
def test_staging_respects_both_clipboard_settings(h, desktop, monkeypatch, restore, prior, case):
    clipboard = h.ui.clipboard
    if prior:
        clipboard.setText(prior)
    start(h, desktop, **{SettingsKey.COPY_CLIPBOARD: case == "copy",
                         SettingsKey.RESTORE_CLIPBOARD: restore})
    stage = h.ui.stage_transcript_for_paste

    def interrupt(*args, **kwargs):
        result = stage(*args, **kwargs)
        if case in ("switch", "copy"):
            desktop.current = OTHER
        elif case == "new clipboard":
            clipboard.setText("newer copy")
        return result

    if case == "send error":
        h.paste.side_effect = OSError("send failed")
    elif case == "success":
        # Ctrl+V posts a keystroke. The recipient may open the clipboard
        # after send_paste returns, so even a rewrite of identical text races it.
        writes_at_dispatch = []
        h.paste.side_effect = lambda: writes_at_dispatch.append(clipboard.set_mime_calls)
        monkeypatch.setattr(clipboard, "setText", Mock(wraps=clipboard.setText))
    monkeypatch.setattr(h.ui, "stage_transcript_for_paste", interrupt)
    h.runtime.on_transcription_complete("done")
    assert h.paste.call_count == int(case in ("success", "send error"))
    if case == "success":
        assert writes_at_dispatch == [clipboard.set_mime_calls]
        clipboard.setText.assert_not_called()
        assert clipboard.text() == "done"
        h.ui._temporary_clipboard.cleanup()
        assert clipboard.text() == (prior if restore and prior else "done")
    elif case == "new clipboard":
        assert clipboard.text() == "newer copy"
    else:
        assert clipboard.text() == ("done" if case == "copy" else prior)


def test_snapshot_failure_does_not_overwrite_the_clipboard(h, desktop):
    start(h, desktop, **{SettingsKey.COPY_CLIPBOARD: False})
    h.ui.clipboard.setText("previous")
    h.ui.clipboard.raise_on_read = True
    h.runtime.on_transcription_complete("done")
    h.paste.assert_not_called()
    assert h.ui.clipboard.text() == "previous"
    assert h.history.entries


def test_openwhisper_as_the_target_holds_once_the_user_leaves(h, desktop):
    desktop.windows[EDITOR]["pid"] = os.getpid()
    desktop.started[os.getpid()] = 5
    start(h, desktop)
    assert h.runtime._active_job.window_target.is_self
    h.runtime.on_transcription_complete("done")
    assert not desktop.raised and desktop.current == OTHER
    h.paste.assert_not_called()


@pytest.mark.parametrize("scratchpad", [True, False])
def test_only_the_focused_scratchpad_accepts_internal_delivery(h, desktop, scratchpad):
    desktop.windows[EDITOR]["pid"] = os.getpid()
    desktop.started[os.getpid()] = 5
    start(h, desktop)
    desktop.current = EDITOR
    h.ui.scratchpad_focused = scratchpad
    h.runtime.on_transcription_complete("done")
    assert bool(h.ui.scratchpad) == scratchpad
    assert not desktop.raised
    h.paste.assert_not_called()


@pytest.mark.parametrize("state", ["recording", "processing", "transcribing"])
def test_the_overlay_names_the_target_above_everything_else(state):
    overlay = WaveformOverlay()
    try:
        overlay.set_target_title("draft - Notepad " * 20)
        overlay.show_at_cursor(state)
        overlay.set_target_title("draft - Notepad " * 20)
        room = overlay._title_room()
        assert room > 0 and overlay._band_top() >= room
        assert overlay.height() == overlay._base_height + overlay._band_top()
        overlay.grab()
        assert not getattr(overlay, "_paint_error_logged", False)
        overlay.show_at_cursor("notice")
        assert overlay.target_title == "" and overlay._title_room() == 0
    finally:
        overlay._finish_hide()
        overlay.close()


@pytest.mark.usefixtures("isolated_app_theme")
@pytest.mark.parametrize("mode", ["classic", "omarchy"])
def test_the_setting_is_opt_in_and_follows_auto_paste(monkeypatch, mode):
    from ui_qt.dialogs.settings_destinations import GENERAL

    app = large_fonts(monkeypatch, mode)
    monkeypatch.setattr(wt, "AVAILABLE", True)
    with settings_dialogs(close=True, get_loaded_model=lambda: None) as build:
        dialog, store = build()
        dialog.select_destination(GENERAL)
        dialog.show()
        dialog.resize(800, 600)
        for _ in range(8):
            app.processEvents()
        check = dialog.original_window_check
        assert check.isVisible() and not check.isChecked()
        assert_wrapped_labels_fit(dialog.original_window_tile)
        check.click()
        assert store.get(KEY) is True
        dialog.auto_paste_check.click()
        assert not check.isEnabled()


def test_the_native_calls_work_on_this_process():
    if not wt.AVAILABLE:
        pytest.skip("Windows only")
    native = wt._native()
    assert native.process_started(os.getpid()) > 0
    assert native.elevated(os.getpid()) in (True, False)
    assert not native.usable(0)
    assert not wt.activate(replace(wt.WindowTarget(), hwnd=0))
