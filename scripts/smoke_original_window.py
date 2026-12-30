"""Live Win32 smoke test for #264. Only run on a disposable GitHub-hosted desktop."""

import os
import sys

if (sys.platform != "win32" or os.getenv("GITHUB_ACTIONS") != "true"
        or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted" or not __debug__):
    raise SystemExit("Requires a disposable GitHub-hosted Windows runner with assertions on")

import ctypes as c
import logging
import subprocess
import tempfile
import time
import traceback
from ctypes import wintypes as w
from pathlib import Path
from types import SimpleNamespace

import keyboard
from PyQt6.QtCore import QObject
from PyQt6.QtWidgets import QApplication, QLineEdit
from services.focus_context import window_target as target
from services.runtime import transcription
from services.settings import SettingsKey as K
from services.speech.dictation_pipeline import DictationJob, JobMode
from tests.fakes.settings import InMemorySettings
from ui_qt.clipboard import TemporaryClipboard
from ui_qt.ui_controller import UIController

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
assert app.platformName() == "windows", "Qt must be using the real Windows clipboard"
session = w.DWORD()
c.windll.kernel32.ProcessIdToSessionId(os.getpid(), c.byref(session))
print(f"Win32 session={session.value} Qt={app.platformName()} system={sys.getwindowsversion().build}")
native = target._native()
user = c.WinDLL("user32", use_last_error=True)
callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
for name, restype, args in (
    ("EnumWindows", w.BOOL, [callback_type, w.LPARAM]),
    ("FindWindowExW", w.HWND, [w.HWND, w.HWND, w.LPCWSTR, w.LPCWSTR]),
    ("SetForegroundWindow", w.BOOL, [w.HWND]),
    ("ShowWindowAsync", w.BOOL, [w.HWND, c.c_int]),
    ("IsIconic", w.BOOL, [w.HWND]),
    ("IsWindowVisible", w.BOOL, [w.HWND]),
    ("EnableWindow", w.BOOL, [w.HWND, w.BOOL]),
    ("SendMessageW", w.LPARAM, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
):
    func = getattr(user, name)
    func.restype, func.argtypes = restype, args

processes = []
failures = []
passed = []
cb = app.clipboard()
ui = UIController.__new__(UIController)
QObject.__init__(ui)
ui._scratchpad = None
ui._temporary_clipboard = TemporaryClipboard(cb)
ui.set_status = lambda status: print("  delivery:", status)
ui.show_notice = lambda *args, **kwargs: None
rt = transcription.TranscriptionRuntime(SimpleNamespace(ui_controller=ui))
prefs = {K.AUTO_PASTE: True, K.COPY_CLIPBOARD: False, K.RESTORE_CLIPBOARD: True,
         K.PASTE_INTO_ORIGINAL_WINDOW: True}
transcription.settings_manager = InMemorySettings(prefs)
class LogErrors(logging.Handler):
    def emit(self, record):
        failures.append(f"logged error: {record.name}")
        print(f"FAIL {record.name}: {record.getMessage()}")


logging.getLogger().addHandler(LogErrors(logging.ERROR))
prior = "OW-test-prior"
token = "OW-test-target"


def tick(seconds=0.25):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        app.processEvents()
        time.sleep(.01)


def until(probe, description, timeout=5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        tick(.03)
        value = probe()
        if value:
            return value
    raise AssertionError(f"Timed out: {description}, foreground={native.foreground()}")


def find(predicate):
    hits = []

    @callback_type
    def visit(hwnd, unused):
        if user.IsWindowVisible(hwnd) and predicate(hwnd):
            hits.append(hwnd)
        return True

    user.EnumWindows(visit, 0)
    return hits[0] if hits else 0


def launch(args):
    proc = subprocess.Popen(args)
    processes.append(proc)
    return proc


def front(hwnd):
    # Test setup only. Never call this between delivery and verification.
    if user.IsIconic(hwnd):
        user.ShowWindowAsync(hwnd, 9)
        until(lambda: not user.IsIconic(hwnd), "test setup restore")
    if native.foreground() != hwnd:
        user.keybd_event(0x87, 0, 0, 0)
        user.keybd_event(0x87, 0, 2, 0)
        user.SetForegroundWindow(hwnd)
    until(lambda: native.foreground() == hwnd, f"setup focus {hwnd}")
    tick(.15)
    assert native.foreground() == hwnd


class Note:
    def __init__(self):
        self.proc = launch([str(Path(os.environ["SystemRoot"]) / "System32/notepad.exe")])
        self.hwnd = until(lambda: find(lambda h: native.pid(h) == self.proc.pid
                                       and native.class_name(h) == "Notepad"), "Notepad top level", 12)
        self.edit = until(lambda: user.FindWindowExW(self.hwnd, 0, "Edit", None), "native Edit")
        print(f"  Notepad pid={self.proc.pid} hwnd={self.hwnd} edit={self.edit}")

    def text(self):
        buf = c.create_unicode_buffer(512)
        user.SendMessageW(self.edit, 0x000D, len(buf), c.addressof(buf))
        return buf.value

    def clear(self):
        user.SendMessageW(self.edit, 0x000C, 0, c.addressof(c.create_unicode_buffer("")))
        assert self.text() == ""

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=4)


def capture(hwnd):
    front(hwnd)
    dest = rt._capture_window(JobMode.DICTATION, "hotkey")
    if prefs.get(K.PASTE_INTO_ORIGINAL_WINDOW):
        assert dest and dest.hwnd == hwnd, "real target capture failed"
    else:
        assert dest is None
    return DictationJob(source="hotkey", window_target=dest)


def deliver(job):
    rt._delivery_status = ""
    rt._deliver(token, job)
    tick(.85)


def held():
    assert "Not pasted" in rt._delivery_status, "expected refusal"
    assert b.text() == "" and native.foreground() == b.hwnd, "wrong recipient or focus"
    assert cb.text() == prior, "unwanted clipboard change"


def reset():
    prefs.update({K.AUTO_PASTE: True, K.COPY_CLIPBOARD: False, K.RESTORE_CLIPBOARD: True,
                  K.PASTE_INTO_ORIGINAL_WINDOW: True})
    a.clear()
    b.clear()
    cb.setText(prior)
    tick(.1)


def check(name, fn):
    print("CASE", name)
    try:
        reset()
        fn()
        print("PASS", name)
        passed.append(name)
    except Exception:
        print("FAIL", name)
        failures.append(name)
        traceback.print_exc()


def positive(minimize=False, switch=True):
    job = capture(a.hwnd)
    if switch:
        front(b.hwnd)
    if minimize:
        user.ShowWindowAsync(a.hwnd, 6)
        until(lambda: user.IsIconic(a.hwnd), "minimize target")
        assert native.foreground() == b.hwnd
    deliver(job)
    assert a.text() == token, "expected exactly one insertion in the original editor"
    assert not user.IsIconic(a.hwnd) and native.foreground() == a.hwnd
    assert b.text() == "", "pasted to distractor"
    assert cb.text() == prior, "clipboard not restored"


def ordinary():
    prefs[K.PASTE_INTO_ORIGINAL_WINDOW] = False
    job = capture(a.hwnd)
    front(b.hwnd)
    deliver(job)
    assert b.text() == token and a.text() == "" and cb.text() == prior


def no_settings():
    job = capture(a.hwnd)
    front(b.hwnd)
    prefs.clear()
    deliver(job)
    held()
    assert not a.text()


def disabled():
    job = capture(a.hwnd)
    front(b.hwnd)
    user.EnableWindow(a.hwnd, False)
    try:
        deliver(job)
        held()
        assert not a.text()
    finally:
        user.EnableWindow(a.hwnd, True)


def closed():
    note = Note()
    job = capture(note.hwnd)
    front(b.hwnd)
    note.close()
    deliver(job)
    held()


def internal():
    field = QLineEdit()
    field.setWindowTitle("OW test host")
    field.show()
    tick()
    try:
        job = capture(int(field.winId()))
        assert job.window_target.is_self
        front(b.hwnd)
        deliver(job)
        held()
        assert not field.text()
    finally:
        field.close()


def interrupted(replace=False):
    job = capture(a.hwnd)
    front(b.hwnd)
    prefs[K.RESTORE_CLIPBOARD] = False
    stage = ui.stage_transcript_for_paste

    def after_stage(*args, **kwargs):
        result = stage(*args, **kwargs)
        assert result.written and result.lease
        if replace:
            cb.setText("OW-newer-copy")
        else:
            front(b.hwnd)
        return result

    ui.stage_transcript_for_paste = after_stage
    try:
        deliver(job)
        assert not a.text() and not b.text()
        if replace:
            assert "clipboard changed" in rt._delivery_status and cb.text() == "OW-newer-copy"
        else:
            held()
    finally:
        ui.stage_transcript_for_paste = stage


def blank_interrupt():
    job = capture(a.hwnd)
    front(b.hwnd)
    cb.clear()
    tick(.1)
    assert not cb.text()
    stage = ui.stage_transcript_for_paste

    def switch(*args, **kwargs):
        result = stage(*args, **kwargs)
        assert result.written and result.lease
        front(b.hwnd)
        return result

    ui.stage_transcript_for_paste = switch
    try:
        deliver(job)
        assert "Not pasted" in rt._delivery_status and native.foreground() == b.hwnd
        assert not a.text() and not b.text() and not cb.text()
    finally:
        ui.stage_transcript_for_paste = stage


def copy_if_held():
    prefs[K.COPY_CLIPBOARD] = True
    note = Note()
    job = capture(note.hwnd)
    front(b.hwnd)
    note.close()
    deliver(job)
    assert not b.text() and native.foreground() == b.hwnd
    assert "Not pasted" in rt._delivery_status and cb.text() == token


def leave_on_clipboard(blank=False):
    prefs[K.RESTORE_CLIPBOARD] = blank
    for trial in range(3):
        a.clear()
        if blank:
            cb.clear()
        else:
            cb.setText(prior)
        tick(.1)
        job = capture(a.hwnd)
        front(b.hwnd)
        deliver(job)
        assert a.text() == token and not b.text(), f"trial {trial+1} lost or misdirected paste"
        assert cb.text() == token and native.foreground() == a.hwnd


def browser():
    chrome = next(p for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
                  if (p := Path(os.environ[env]) / "Google/Chrome/Application/chrome.exe").exists())
    root = Path(tempfile.mkdtemp(prefix="ow-live-tabs-"))
    urls = []
    for name in ("OW-lab-one", "OW-lab-two"):
        path = root / (name+".html")
        path.write_text(f"""<!doctype html><title>{name}</title><textarea autofocus></textarea>
<script>
const field = document.querySelector('textarea');
window.onfocus = () => field.focus();
field.oninput = () => document.title = field.value === '{token}' ? 'OW-live-ok' : 'OW-live-wrong';
</script>""", encoding="utf-8")
        urls.append(path.as_uri())
    launch([str(chrome), "--no-first-run", "--no-default-browser-check",
            "--user-data-dir=" + str(root / "profile"), "--new-window", *urls])
    hwnd = until(lambda: find(lambda h: native.class_name(h) == "Chrome_WidgetWin_1"
                              and native.title(h).startswith("OW-lab-")), "headed Chrome", 20)
    tick(1)
    job = capture(hwnd)
    assert job.window_target.app_id == "chrome.exe"
    first = native.title(hwnd)
    assert first.startswith("OW-lab-")
    keyboard.send("ctrl+tab")
    until(lambda: native.title(hwnd).startswith("OW-lab-") and native.title(hwnd) != first,
          "second real Chrome tab")
    second = native.title(hwnd)
    front(b.hwnd)
    deliver(job)
    held()
    assert native.title(hwnd) == second, "second page received text"
    print("  changed tab refused, destination and distractor empty")
    front(hwnd)
    keyboard.send("ctrl+tab")
    until(lambda: native.title(hwnd) == first, "return to original tab")
    job = capture(hwnd)
    front(b.hwnd)
    deliver(job)
    until(lambda: native.title(hwnd).startswith("OW-live-ok"), "browser textarea exact value")
    assert native.foreground() == hwnd and not b.text() and cb.text() == prior
    print("  unchanged tab received exact token")


try:
    a, b = Note(), Note()
    assert a.proc.pid != b.proc.pid
    reset()
    front(b.hwnd)
    keyboard.send("ctrl+v")
    tick(.6)
    assert b.text() == prior and not a.text(), "BLOCKED: desktop cannot receive real clipboard input"
    print("PASS interactive Win32 desktop calibration")
    check("unchanged foreground", lambda: positive(switch=False))
    check("cross-process return", positive)
    for trial in range(1, 6):
        check(f"minimized target {trial}", lambda: positive(minimize=True))
    check("option disabled follows active editor", ordinary)
    check("settings lost", no_settings)
    check("disabled original window", disabled)
    check("closed original window", closed)
    check("OpenWhisper host window", internal)
    check("focus moved during staging", interrupted)
    check("clipboard replaced during staging", lambda: interrupted(True))
    check("empty clipboard cancellation", blank_interrupt)
    check("copy on held paste when enabled", copy_if_held)
    check("success with clipboard restore disabled", leave_on_clipboard)
    check("success with empty clipboard", lambda: leave_on_clipboard(True))
    check("Chrome switched tab refusal and exact paste", browser)
    print(f"RESULT {len(passed)} passed, {len(failures)} failed")
    if failures:
        raise SystemExit("Failures: " + ", ".join(failures))
finally:
    ui._temporary_clipboard.cleanup()
    for process in reversed(processes):
        if process.poll() is None:
            process.terminate()
