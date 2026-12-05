"""The watchdog must replace the native handle even if Windows already removed it."""

import ctypes
import queue
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.input import _keyboard_hook_win as native
from services.runtime.hotkeys import HotkeyRuntime
from services.settings import RecordingTriggerMode
from tests.test_push_hold_recording import _key_event, _load_windows_backend


class User32:
    def __init__(self):
        self.installed = []
        self.unhooked = []
        self.active = {}
        self.fail_install = False
        self.messages = queue.Queue()
        self.error = 0

    def PeekMessageW(self, *_args):
        return 0

    def SetWindowsHookExW(self, kind, proc, module, thread):
        assert (kind, thread) == (13, 0)
        if self.fail_install:
            self.error = 5
            return 0
        handle = len(self.installed) + 10
        self.installed.append(handle)
        self.active[handle] = proc
        return handle

    def PostThreadMessageW(self, *_args):
        self.messages.put(1)
        return 1

    def GetMessageW(self, *_args):
        return self.messages.get(timeout=3)

    def UnhookWindowsHookEx(self, handle):
        self.unhooked.append(handle)
        if self.active.pop(handle, None) is None:
            self.error = 1404
            return 0
        return 1


@pytest.fixture
def windows(monkeypatch):
    api = User32()
    kernel = Mock()
    monkeypatch.setattr(native, "load_hook_libraries", lambda: (api, kernel, lambda proc: proc))
    monkeypatch.setattr(native, "_make_callback", lambda handler, user32: handler)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: api.error, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "Win32"), raising=False)
    backend = _load_windows_backend()
    backend.KeyboardHook = native.KeyboardHook
    manager = backend.HotkeyManager({"record_toggle": "f9"})
    try:
        yield manager, api
    finally:
        manager.cleanup()


def test_refresh_replaces_lost_handle_and_clears_stale_press(windows):
    manager, api = windows
    manager.set_record_mode(RecordingTriggerMode.PUSH_HOLD)
    presses, releases = [], []
    manager.set_callbacks(on_record_press=presses.append, on_record_release=releases.append)
    down = _key_event("down", "f9", keypad=False)
    up = _key_event("up", "f9", keypad=False)
    first, = api.active
    assert api.active[first](down) is False
    del api.active[first]  # Windows timed out the hook before delivering key-up.

    manager.rehook()
    second, = api.active
    assert second != first
    assert api.unhooked == [first]
    assert api.active[second](down) is False
    assert api.active[second](up) is False
    assert (len(presses), len(releases)) == (2, 1)

    manager.update_hotkeys({"record_toggle": "f8"})
    third, = api.active
    assert third != second
    assert api.active[third](down) is True
    assert api.active[third](_key_event("down", "f8", keypad=False)) is False
    manager.cleanup()
    assert api.unhooked == [first, second, third]
    assert not api.active


def test_failed_reinstall_does_not_advance_watchdog_and_recovers(windows, caplog):
    manager, api = windows
    controller = Mock(hotkey_manager=manager, _last_rehook_time=17, _watchdog_interval_ms=10000)
    runtime = HotkeyRuntime(controller)
    try:
        api.fail_install = True
        runtime.rehook_keyboard()
        assert controller._last_rehook_time == 17
        assert not api.active
        assert "Failed to re-register keyboard hook" in caplog.text
        api.fail_install = False
        runtime.rehook_keyboard()
        assert controller._last_rehook_time != 17
        assert len(api.active) == 1
    finally:
        runtime.cleanup()


def test_settings_saves_changed_binding_after_install_failure(windows, monkeypatch):
    manager, api = windows
    controller = Mock(hotkey_manager=manager)
    runtime = HotkeyRuntime(controller)
    save = Mock()
    monkeypatch.setattr("services.runtime.hotkeys.settings_manager.save_hotkey_settings", save)
    monkeypatch.setattr(runtime, "refresh_profile_hotkeys", Mock())
    try:
        api.fail_install = True
        runtime.update_hotkeys({"record_toggle": "f8"})
        save.assert_called_once_with({"record_toggle": "f8"})
        assert "waiting" in controller.ui_controller.set_status.call_args.args[0]
        api.fail_install = False
        manager.rehook()
        handle, = api.active
        assert api.active[handle](_key_event("down", "f8", keypad=False)) is False
    finally:
        runtime.cleanup()


def test_keyboard_callback_decodes_keypad_and_forwarded_events(monkeypatch):
    class KeyInfo(ctypes.Structure):
        _fields_ = [(field, ctypes.c_uint32) for field in ("vk_code", "scan_code", "flags")]

    api = Mock()
    api.GetAsyncKeyState.return_value = 0
    api.GetKeyState.return_value = 0
    api.CallNextHookEx.return_value = 123
    keys = SimpleNamespace(
        init=Mock(), VK_PACKET=0xE7, KBDLLHOOKSTRUCT=KeyInfo,
        keyboard_event_types={0x100: "down", 0x101: "up"},
        keypad_keys={(55, 106, 0)}, to_name={(55, 106, 0, ()): ["*"]},
        tables_lock=threading.Lock(), get_event_names=lambda *_args: ["f9"],
    )

    def event(kind, scan, **fields):
        return SimpleNamespace(event_type=kind, scan_code=scan, **fields)

    listener = SimpleNamespace(is_replaying=False)
    monkeypatch.setitem(sys.modules, "keyboard", SimpleNamespace(
        _winkeyboard=keys, KEY_DOWN="down", _listener=listener, KeyboardEvent=event,
    ))
    handler = Mock(return_value=False)
    proc = native._make_callback(handler, api)
    keypad = KeyInfo(106, 55, 0)
    assert proc(0, 0x100, ctypes.addressof(keypad)) == 1
    assert handler.call_args.args == (event("down", 55, name="*", is_keypad=True),)
    handler.return_value = True
    virtual = KeyInfo(120, 0, 0x10)
    assert proc(0, 0x101, ctypes.addressof(virtual)) == 123
    assert handler.call_args.args == (event("up", -120, name="f9", is_keypad=False),)

    packet = KeyInfo(0xE7, 0, 0)
    assert proc(0, 0x100, ctypes.addressof(packet)) == 123
    assert proc(-1, 0x100, 0) == 123
    listener.is_replaying = True
    assert proc(0, 0x100, ctypes.addressof(keypad)) == 123
    assert handler.call_count == 2
    assert proc.worst_ms > 0


def test_watchdog_tick_retries_stopped_or_failed_hook_immediately(windows):
    manager, api = windows
    now = time.monotonic()
    controller = Mock(
        hotkey_manager=manager,
        _last_rehook_time=now,
        _watchdog_interval_ms=10_000,
        _sleep_gap_threshold_sec=30.0,
        _expected_watchdog_time=now,
    )
    runtime = HotkeyRuntime(controller)
    try:
        assert manager.hook_active() is True

        # Install failure leaves the hook inactive; the next 10s tick recovers
        # immediately without waiting for the 5-minute periodic refresh or 60s debounce.
        api.fail_install = True
        runtime.rehook_keyboard()
        assert manager.hook_active() is False
        assert not api.active

        api.fail_install = False
        runtime.on_watchdog_tick()
        assert manager.hook_active() is True
        assert len(api.active) == 1

        # An unexpected hook-thread exit (e.g. GetMessageW returning 0) is also
        # detected and reinstalled on the next watchdog tick.
        first_handle, = api.active
        api.messages.put(0)
        deadline = time.monotonic() + 2
        while manager.hook_active() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert manager.hook_active() is False

        runtime.on_watchdog_tick()
        assert manager.hook_active() is True
        second_handle, = api.active
        assert second_handle != first_handle
    finally:
        runtime.cleanup()


def test_keyboard_hook_reports_worst_callback_latency_on_stop(monkeypatch):
    recorded = []
    monkeypatch.setattr(
        "services.system.diagnostics.record_metrics", lambda **values: recorded.append(values)
    )
    api = User32()
    kernel = Mock()

    def make_callback(handler, _user32):
        def proc(*args):
            proc.worst_ms = 1.25
            return handler(*args)

        proc.worst_ms = 0.0
        return proc

    monkeypatch.setattr(native, "load_hook_libraries", lambda: (api, kernel, lambda proc: proc))
    monkeypatch.setattr(native, "_make_callback", make_callback)
    hook = native.KeyboardHook(lambda _event: True)
    hook.start()
    try:
        handle, = api.active
        assert api.active[handle](None) is True
    finally:
        hook.stop()
    assert recorded == [{"keyboard_hook_callback_ms": 1.25}]


@pytest.mark.skipif(sys.platform != "win32", reason="requires a real Windows hook handle")
def test_native_reinstall_after_external_removal(monkeypatch):
    user32, kernel32, hookproc = native.load_hook_libraries()
    observed = Mock(wraps=user32)
    handles = []

    def install(*args):
        handle = user32.SetWindowsHookExW(*args)
        handles.append(handle)
        return handle

    observed.SetWindowsHookExW.side_effect = install
    monkeypatch.setattr(native, "load_hook_libraries", lambda: (observed, kernel32, hookproc))
    hook = native.KeyboardHook(lambda event: True)
    capture = native.KeyboardHook(lambda event: True)
    try:
        hook.start()
        capture.start()
        assert user32.UnhookWindowsHookEx(handles[0])
        hook.stop()
        hook.start()
        assert len(handles) == 3 and all(handles)
        # The Settings hook is still registered after the manager replaced its own.
        assert user32.UnhookWindowsHookEx(handles[1])
    finally:
        capture.stop()
        hook.stop()
    assert [call.args[0] for call in observed.UnhookWindowsHookEx.call_args_list] == handles
