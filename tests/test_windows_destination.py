"""Opt-in delivery to the original Windows control when the user changes apps."""

import ctypes as c
from dataclasses import replace
import sys
from unittest.mock import Mock

import pytest

from services.focus_context import AppIdentity, windows_destination as win
from services.settings import SettingsKey
from tests.fakes.personalize import assert_wrapped_labels_fit, large_fonts, settings_dialogs
from tests import test_personalize_foundation_runtime as runtime

h = runtime.h

KEY = SettingsKey.REMEMBER_PASTE_DESTINATION
EDITOR = win.Control(AppIdentity("sample.exe", "Sample", 34, "0x10"), 101, "edit", 20)
BROWSER = win.Control(AppIdentity("browser.exe", "Browser", 12, "0x20"), 209, "custom", 21)


class Editor:
    def __init__(self):
        self.current = EDITOR
        self.value = "alpha omega"
        self.selection = (6, 6)
        self.writes = []
        self.limit = 500
        self.fail_after_write = False

    def send(self, msg, first=0, second=0):
        raw = self.value.encode("utf-16-le")
        if msg == win._WM_GETTEXTLENGTH:
            return len(raw) // 2
        if msg == win._WM_GETTEXT:
            c.cast(second, c.POINTER(c.c_wchar * first)).contents.value = self.value
            return len(raw) // 2
        if msg == win._EM_GETSEL:
            return self.selection[0] | self.selection[1] << 16
        if msg == win._EM_GETLIMITTEXT:
            return self.limit
        assert msg == win._EM_REPLACESEL and first == 1
        sample = c.wstring_at(second)
        self.writes.append(sample)
        start, end = self.selection
        self.value = (raw[:start * 2] + sample.encode("utf-16-le") + raw[end * 2:]).decode("utf-16-le")
        if self.fail_after_write:
            raise TimeoutError
        return 0


@pytest.fixture
def editor(monkeypatch):
    demo = Editor()
    monkeypatch.setattr(win, "AVAILABLE", True)
    monkeypatch.setattr(win, "_foreground", lambda: demo.current)
    monkeypatch.setattr(win._Edit, "send", staticmethod(demo.send))
    monkeypatch.setattr(win._Edit, "style", lambda self: win._ES_MULTILINE)
    return demo


def start(h):
    h.settings.values.update({KEY: True, SettingsKey.APP_CONTEXT_ENABLED: False})
    assert h.runtime.start_recording()
    h.runtime.stop_recording()


@pytest.mark.parametrize("streaming", [True, False])
def test_insert_after_switch_uses_stop_field_once_without_touching_clipboard(h, editor, streaming):
    h.settings.values.update({KEY: True, SettingsKey.APP_CONTEXT_ENABLED: False})
    h.controller._streaming_enabled = streaming
    editor.current = BROWSER
    assert h.runtime.start_recording()
    editor.current = EDITOR
    h.runtime.stop_recording()
    job = h.runtime._active_job
    assert "alpha" not in repr(job.destination)
    assert h.controller.recording_destination_changed.calls[-1] == ("To Sample",)
    editor.current = BROWSER
    h.ui.scratchpad_focused = True
    h.runtime.on_transcription_complete("new ")
    assert editor.value == "alpha new omega"
    assert editor.current == BROWSER
    assert not h.ui.stages and not h.ui.copied and not h.ui.scratchpad
    assert "Inserted in Sample" in h.ui.statuses[-1]
    assert "alpha" not in repr(h.history.entries)
    h.paste.assert_not_called()


@pytest.mark.parametrize("case", ["default", "disabled", "other platform", "api"])
def test_ordinary_delivery_is_unchanged(h, editor, monkeypatch, case):
    assert not KEY.read({})
    h.settings.values[SettingsKey.APP_CONTEXT_ENABLED] = False
    if case != "default":
        h.settings.values[KEY] = True
    if case == "disabled":
        h.settings.values[SettingsKey.AUTO_PASTE] = False
    if case == "other platform":
        monkeypatch.setattr(win, "AVAILABLE", False)
    capture = Mock()
    monkeypatch.setattr(win, "capture", capture)
    assert h.runtime.start_recording(source="api" if case == "api" else "hotkey")
    h.runtime.stop_recording()
    editor.current = BROWSER
    h.runtime.on_transcription_complete("done")
    capture.assert_not_called()
    assert h.paste.call_count == int(case != "disabled")
    assert not editor.writes


@pytest.mark.parametrize("case", ["same-length edit", "selection", "excluded", "disabled",
                                  "missing", "unsupported", "oversize"])
def test_cannot_verify_never_redirects_text(h, editor, case):
    if case == "missing":
        editor.current = None
    if case == "unsupported":
        editor.current = replace(EDITOR, kind="custom")
    start(h)
    if case == "same-length edit":
        editor.value = "gamma omega"
    if case == "selection":
        editor.selection = (0, 1)
    if case == "excluded":
        h.settings.values[SettingsKey.APP_CONTEXT_EXCLUDED_APPS] = ["sample.exe"]
    if case == "disabled":
        h.settings.values[KEY] = False
    if case == "oversize":
        editor.limit = 11
    editor.current = BROWSER
    h.runtime.on_transcription_complete("ready")
    assert not editor.writes and h.ui.copied == ["ready"]
    h.paste.assert_not_called()


def test_changed_before_delivery_respects_copy_off(h, editor):
    start(h)
    h.settings.values[SettingsKey.COPY_CLIPBOARD] = False
    editor.selection = (1, 1)
    h.runtime.on_transcription_complete("ready")
    assert not editor.writes and not h.ui.copied
    h.paste.assert_not_called()


def test_ambiguous_write_is_never_retried(h, editor):
    start(h)
    editor.current = BROWSER
    editor.fail_after_write = True
    h.runtime.on_transcription_complete("done")
    assert editor.writes == ["done"]
    h.paste.assert_not_called()
    assert not h.ui.copied and "Check the original field" in h.ui.statuses[-1]


@pytest.mark.parametrize("case", ["unchanged", "unsupported", "switched during staging"])
def test_foreground_uses_clipboard_with_final_check(h, editor, case, monkeypatch):
    if case == "unsupported":
        editor.current = BROWSER
    start(h)
    if case == "switched during staging":
        stage = h.ui.stage_transcript_for_paste
        def switch(*args, **kwargs):
            editor.current = BROWSER
            return stage(*args, **kwargs)
        monkeypatch.setattr(h.ui, "stage_transcript_for_paste", switch)
    h.runtime.on_transcription_complete("done")
    assert h.ui.stages and not editor.writes
    assert h.paste.call_count == int(case != "switched during staging")


def test_original_selection_and_utf16_offsets(editor):
    editor.value = "😀 first last"
    editor.selection = (3, 8)
    destination = win.capture({})
    editor.current = replace(EDITOR, hwnd=102)
    assert win.deliver(destination, "second", {}) == win.Delivery.INSERTED
    assert editor.value == "😀 second last"
    assert win.deliver(destination, "second", {}) == win.Delivery.HELD


def test_expired_target_and_exclusions(editor, monkeypatch):
    target = win.capture({})
    assert win.deliver(replace(target, captured=target.captured - 121), "later", {}) == win.Delivery.HELD
    read = Mock()
    monkeypatch.setattr(win._Edit, "read", read)
    assert win.capture({SettingsKey.APP_CONTEXT_EXCLUDED_APPS: ["sample.exe"]}).anchor is None
    read.assert_not_called()


@pytest.mark.usefixtures("isolated_app_theme")
@pytest.mark.parametrize("mode", ["classic", "omarchy"])
def test_windows_settings_opt_in_only(monkeypatch, mode):
    from ui_qt.dialogs.settings_destinations import GENERAL

    app = large_fonts(monkeypatch, mode)
    monkeypatch.setattr(win, "AVAILABLE", True)
    with settings_dialogs(close=True, get_loaded_model=lambda: None) as build:
        dialog, store = build()
        dialog.select_destination(GENERAL)
        dialog.show()
        dialog.resize(800, 600)
        for _ in range(8):
            app.processEvents()
        check = dialog.remember_destination_check
        assert check.isVisible() and not check.isChecked()
        assert_wrapped_labels_fit(dialog.remember_destination_tile)
        check.click()
        assert store.get(KEY) is True
        dialog.auto_paste_check.click()
        assert not check.isEnabled()


def _windows_editor(pipe, kind):
    """Serve a real, offscreen Win32 control from another process on Windows CI."""
    from ctypes import wintypes as w

    if kind != "Edit":
        rich = c.WinDLL("Msftedit.dll")
        assert rich
    api = c.WinDLL("user32", use_last_error=True)
    api.CreateWindowExW.restype = w.HWND
    api.CreateWindowExW.argtypes = [
        w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int,
        c.c_int, w.HWND, w.HMENU, w.HINSTANCE, c.c_void_p,
    ]
    parent = api.CreateWindowExW(0x08000000, "Static", "", 0x80000000,
                                 -9000, -9000, 300, 70, None, None, None, None)
    if not parent:
        raise c.WinError(c.get_last_error())
    hwnd = api.CreateWindowExW(0, kind, "first last", 0x50000084,
                               0, 0, 280, 50, parent, None, None, None)
    if not hwnd:
        raise c.WinError(c.get_last_error())
    api.ShowWindow(w.HWND(parent), 4)  # SW_SHOWNOACTIVATE
    api.SendMessageW(w.HWND(hwnd), 0xB1, 6, 6)  # EM_SETSEL
    pipe.send((parent, hwnd))
    msg = w.MSG()
    while api.GetMessageW(c.byref(msg), None, 0, 0) > 0:
        api.TranslateMessage(c.byref(msg))
        api.DispatchMessageW(c.byref(msg))


@pytest.mark.skipif(sys.platform != "win32", reason="Requires Windows edit controls")
@pytest.mark.parametrize("kind", ["Edit", "RichEdit50W"])
def test_cross_process_windows_insertion_and_undo(monkeypatch, kind):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    reader, writer = ctx.Pipe(duplex=False)
    child = ctx.Process(target=_windows_editor, args=(writer, kind))
    child.start()
    writer.close()
    try:
        assert reader.poll(15)
        root, hwnd = reader.recv()
        thread, pid = win._owner(hwnd)
        assert pid == child.pid
        app = AppIdentity("python.exe", "Python", pid, hex(root))
        control = win.Control(app, hwnd, kind.lower(), thread)
        # Desktop focus is shared with parallel CI jobs. Only substitute the
        # foreground lookup. Validation, insertion and undo go to the real HWND.
        monkeypatch.setattr(win, "_foreground", lambda: control)
        destination = win.capture({})
        assert destination.anchor is not None and destination.anchor.start == 6
        monkeypatch.setattr(win, "_foreground", lambda: BROWSER)
        assert win.deliver(destination, "middle ", {}) == win.Delivery.INSERTED
        assert win._Edit(control).read()[1].decode("utf-16-le") == "first middle last"
        win._Edit(control).send(0x00C7)  # EM_UNDO
        assert win._Edit(control).read()[1].decode("utf-16-le") == "first last"
    finally:
        reader.close()
        child.terminate()
        child.join(5)


@pytest.mark.parametrize("protected", ["password", "read-only", "masked", "other owner", "hidden"])
def test_protected_or_replaced_fields_rejected_before_read(monkeypatch, protected):
    from services.focus_context import _win

    api = Mock()
    api.GetAncestor.return_value = 16
    api.IsWindowVisible.return_value = protected != "hidden"
    api.GetWindowLongW.return_value = {
        "password": win._ES_PASSWORD, "read-only": win._ES_READONLY,
    }.get(protected, 0x50000000)
    monkeypatch.setattr(win, "_user", lambda: api)
    monkeypatch.setattr(win, "_owner", lambda hwnd: (20, 40 if protected == "other owner" else 34))
    monkeypatch.setattr(win, "_foreground", lambda: EDITOR)
    native = Mock()
    native.class_name.return_value = "Edit"
    monkeypatch.setattr(_win, "_win32", lambda: native)
    send = Mock(return_value=ord("*"))
    monkeypatch.setattr(win._Edit, "send", send)
    assert win.capture({}).control is None
    if protected == "masked":
        send.assert_called_once_with(win._EM_GETPASSWORDCHAR)
    else:
        send.assert_not_called()


def test_unsupported_target_explains_foreground_requirement(h, editor):
    editor.current = BROWSER
    start(h)
    assert h.controller.recording_destination_changed.calls[-1] == ("Keep Browser focused",)


def test_modern_notepad_rich_edit_line_breaks_and_owner_check(editor):
    editor.current = replace(EDITOR, kind="richeditd2dpt")
    assert win.capture({}).anchor is None
    editor.current = replace(editor.current, app=replace(EDITOR.app, app_id="notepad.exe"))
    editor.value = "line\r\nlast"
    editor.selection = (5, 5)
    target = win.capture({})
    assert target.anchor is not None
    editor.current = BROWSER
    # The Rich Edit control addresses the single paragraph break even
    # though its WM_GETTEXT representation uses CRLF.
    editor.value = "line\rlast"
    assert win.deliver(target, "middle\n", {}) == win.Delivery.INSERTED
    assert editor.value == "line\rmiddle\rlast"
