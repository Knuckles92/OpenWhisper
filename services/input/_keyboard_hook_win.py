"""Restartable WH_KEYBOARD_LL hook using keyboard 0.13.5's layout and keypad tables."""

import ctypes
import logging
import threading
import time
from ctypes import wintypes

from services.input._win_hook_api import PM_NOREMOVE, load_hook_libraries

logger = logging.getLogger(__name__)
WH_KEYBOARD_LL = 13
WM_NULL = 0
_ERROR_INVALID_HOOK_HANDLE = 1404


def _make_callback(on_event, user32):
    import keyboard
    from keyboard import _winkeyboard as keys

    keys.init()
    altgr = False
    skip_right_alt = False

    def decode(message, info):
        nonlocal altgr, skip_right_alt
        vk, scan, flags = info.vk_code, info.scan_code, info.flags
        # Ignore Unicode packets and the injected Alt that accompanies certain
        # Windows key combinations, as in keyboard 0.13.5's prepare_intercept.
        if vk == keys.VK_PACKET or flags & 0x30 == 0x30:
            return None
        if vk == 0xA5 and skip_right_alt:
            skip_right_alt = False
            return None

        kind = keys.keyboard_event_types[message]
        extended = flags & 1
        modifiers = tuple(name for name, active in (
            ("shift", user32.GetAsyncKeyState(0x10) & 0x8000),
            ("alt gr", altgr),
            ("num lock", user32.GetKeyState(0x90) & 1),
            ("caps lock", user32.GetKeyState(0x14) & 1),
            ("scroll lock", user32.GetKeyState(0x91) & 1),
        ) if active)
        entry = scan, vk, extended, modifiers
        names = keys.to_name.get(entry)
        if names is None:
            # The decoder uses shared scratch buffers on a cache miss.
            with keys.tables_lock:
                names = list(keys.get_event_names(*entry))
                keys.to_name[entry] = names
        if (scan, vk) == (541, 162):
            skip_right_alt = True
            altgr = kind == keyboard.KEY_DOWN
        return keyboard.KeyboardEvent(
            kind, scan or -vk, name=names[0] if names else None,
            is_keypad=(scan, vk, extended) in keys.keypad_keys,
        )

    timer = time.perf_counter

    def callback(code, message, address):
        if code == 0 and message in keys.keyboard_event_types:
            started = timer()
            try:
                if not getattr(keyboard._listener, "is_replaying", False):
                    event = decode(message, keys.KBDLLHOOKSTRUCT.from_address(address))
                    if event is not None and on_event(event) is False:
                        return 1
            except Exception:
                logger.exception("Windows keyboard event dispatch failed")
            finally:
                elapsed_ms = (timer() - started) * 1000
                if elapsed_ms > callback.worst_ms:
                    callback.worst_ms = elapsed_ms
        return user32.CallNextHookEx(None, code, message, address)

    callback.worst_ms = 0.0
    return callback


class KeyboardHook:
    """One owner per shortcut manager or temporary Settings capture."""

    def __init__(self, on_event):
        self._on_event = on_event
        self._thread = None
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._error = None
        self._user32 = None
        self._callback = None
        self.worst_callback_ms = 0.0
        self._reported_ms = 0.0

    @property
    def running(self) -> bool:
        thread = self._thread
        return (
            thread is not None
            and thread.is_alive()
            and self._ready.is_set()
            and not self._stopping.is_set()
            and self._error is None
        )

    def start(self):
        if self._thread is not None:
            raise RuntimeError("Stop the keyboard hook before starting it again")
        self._ready.clear()
        self._stopping.clear()
        self._error = None
        self._thread = threading.Thread(target=self._listen, name="keyboard-hook", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            self.stop()
            raise TimeoutError("Windows keyboard hook installation timed out")
        if self._error is not None:
            self.stop()
            raise self._error

    def stop(self):
        thread = self._thread
        if thread is None:
            return
        self._stopping.set()
        if self._ready.is_set() and thread.is_alive() and self._user32 is not None:
            self._user32.PostThreadMessageW(thread.native_id, WM_NULL, 0, 0)
        thread.join(1)
        if thread.is_alive():
            # Retain the owner so a later retry cannot install a second live hook.
            raise TimeoutError("Windows keyboard hook did not stop")
        self._report_latency()
        self._callback = None
        self._thread = None
        self._user32 = None

    def _report_latency(self) -> None:
        worst = max(self.worst_callback_ms, getattr(self._callback, "worst_ms", 0.0))
        self.worst_callback_ms = worst
        if worst <= self._reported_ms:
            return
        self._reported_ms = worst
        from services.system.diagnostics import record_metrics

        record_metrics(keyboard_hook_callback_ms=round(worst, 3))

    def _listen(self):
        try:
            user32, kernel32, hookproc = load_hook_libraries()
            self._user32 = user32
            message = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(message), None, 0, 0, PM_NOREMOVE)
            # Keep the ctypes trampoline alive through unhook and thread exit.
            callback = _make_callback(self._on_event, user32)
            self._callback = callback
            proc = hookproc(callback)
            if self._stopping.is_set():
                return
            handle = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, proc, kernel32.GetModuleHandleW(None), 0
            )
            if not handle:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                self._ready.set()
                while not self._stopping.is_set():
                    result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                    if result == -1:
                        raise ctypes.WinError(ctypes.get_last_error())
                    if result == 0:
                        break
            finally:
                if not user32.UnhookWindowsHookEx(handle):
                    error = ctypes.get_last_error()
                    if error != _ERROR_INVALID_HOOK_HANDLE:
                        raise ctypes.WinError(error)
        except Exception as exc:
            self._error = exc
            if self._ready.is_set():
                logger.exception("Windows keyboard hook stopped with an error")
        finally:
            self._ready.set()
