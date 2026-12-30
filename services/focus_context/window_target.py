"""The window a dictation started in, and bringing it back for its paste.

A window is identified by its handle, process id, process start time and
class. The title is shown in the overlay and checked for browser changes.
It stays in memory and is never logged or saved.

Windows only. Every check fails closed: a window that cannot be identified,
activated or verified takes no paste.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Final, Optional

from services.focus_context import catalog

logger = logging.getLogger(__name__)

AVAILABLE: Final[bool] = sys.platform == "win32"

#: The desktop and taskbar take the foreground but nothing to paste into.
_SHELL_CLASSES: Final = frozenset({
    "Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd",
})
_ACTIVATE_TIMEOUT_S: Final[float] = 0.15
_RESTORE_TIMEOUT_S: Final[float] = 0.4
_POLL_S: Final[float] = 0.01
#: A newly activated app restores its own focused control after becoming
#: foreground; keys sent before that can be lost.
_SETTLE_S: Final[float] = 0.08
_SW_RESTORE = 9
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
#: Unassigned virtual key used before requesting the foreground.
_VK_UNASSIGNED = 0xE8
_KEYEVENTF_KEYUP = 0x0002


@dataclass(frozen=True)
class WindowTarget:
    """A dictation's destination. The default matches no window."""

    hwnd: int = 0
    pid: int = 0
    process_started: int = 0
    class_name: str = ""
    app_id: str = ""
    is_self: bool = False
    title: str = field(default="", repr=False)


class _Native:
    """The Win32 calls, behind one object so tests can stand in for them."""

    def __init__(self):
        from services.focus_context._win import _win32

        self._base = _win32()
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        for library, name, result, args in (
            (user32, "IsWindow", wintypes.BOOL, [wintypes.HWND]),
            (user32, "IsWindowVisible", wintypes.BOOL, [wintypes.HWND]),
            (user32, "IsWindowEnabled", wintypes.BOOL, [wintypes.HWND]),
            (user32, "IsHungAppWindow", wintypes.BOOL, [wintypes.HWND]),
            (user32, "IsIconic", wintypes.BOOL, [wintypes.HWND]),
            (user32, "ShowWindowAsync", wintypes.BOOL, [wintypes.HWND, ctypes.c_int]),
            (user32, "SetForegroundWindow", wintypes.BOOL, [wintypes.HWND]),
            (user32, "keybd_event", None,
             [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]),
            (user32, "AttachThreadInput", wintypes.BOOL,
             [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]),
            (kernel32, "GetCurrentThreadId", wintypes.DWORD, []),
            (kernel32, "GetProcessTimes", wintypes.BOOL,
             [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4),
            (advapi32, "OpenProcessToken", wintypes.BOOL,
             [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]),
            (advapi32, "GetTokenInformation", wintypes.BOOL,
             [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
              ctypes.POINTER(wintypes.DWORD)]),
        ):
            function = getattr(library, name)
            function.restype, function.argtypes = result, args
        self._user32, self._kernel32, self._advapi32 = user32, kernel32, advapi32

    def foreground(self) -> int:
        return int(self._base.user32.GetForegroundWindow() or 0)

    def identity(self):
        from services.focus_context._win import foreground_identity

        return foreground_identity()

    def pid(self, hwnd: int) -> int:
        return self._base.window_pid(hwnd)

    def class_name(self, hwnd: int) -> str:
        return self._base.class_name(hwnd)

    def title(self, hwnd: int) -> str:
        return self._base.title(hwnd)

    def usable(self, hwnd: int) -> bool:
        """It exists, is shown, takes input (no modal dialog over it) and responds."""
        user32 = self._user32
        return bool(user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd)
                    and user32.IsWindowEnabled(hwnd) and not user32.IsHungAppWindow(hwnd))

    def _process(self, pid: int):
        return self._base.kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)

    def process_started(self, pid: int) -> int:
        """When ``pid`` was created, or 0 when that cannot be read."""
        handle = self._process(pid)
        if not handle:
            return 0
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not self._kernel32.GetProcessTimes(handle, *map(ctypes.byref, times)):
                return 0
            return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            self._base.kernel32.CloseHandle(handle)

    def elevated(self, pid: int) -> Optional[bool]:
        """Whether ``pid`` runs as administrator, or None when that cannot be read."""
        handle = self._process(pid)
        if not handle:
            return None
        token = wintypes.HANDLE()
        try:
            if not self._advapi32.OpenProcessToken(handle, _TOKEN_QUERY, ctypes.byref(token)):
                return None
            value, size = wintypes.DWORD(), wintypes.DWORD()
            if not self._advapi32.GetTokenInformation(
                token, _TOKEN_ELEVATION, ctypes.byref(value), ctypes.sizeof(value),
                ctypes.byref(size),
            ):
                return None
            return bool(value.value)
        finally:
            if token:
                self._base.kernel32.CloseHandle(token)
            self._base.kernel32.CloseHandle(handle)

    def minimized(self, hwnd: int) -> bool:
        return bool(self._user32.IsIconic(hwnd))

    def restore(self, hwnd: int) -> None:
        self._user32.ShowWindowAsync(hwnd, _SW_RESTORE)

    def raise_window(self, hwnd: int) -> None:
        """Ask for the foreground, which Windows may refuse; the caller verifies."""
        user32 = self._user32
        # Windows refuses the focus to a background process unless it made the
        # last input, and sharing the foreground thread's input queue alone
        # does not get past that once the user has worked in another app.
        user32.keybd_event(_VK_UNASSIGNED, 0, 0, 0)
        user32.keybd_event(_VK_UNASSIGNED, 0, _KEYEVENTF_KEYUP, 0)
        foreground = self.foreground()
        theirs = 0
        if foreground and not user32.IsHungAppWindow(foreground):
            theirs = self._base.user32.GetWindowThreadProcessId(foreground, None)
        ours = self._kernel32.GetCurrentThreadId()
        attached = bool(theirs and theirs != ours and user32.AttachThreadInput(theirs, ours, True))
        try:
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(theirs, ours, False)


@lru_cache(maxsize=1)
def _native() -> _Native:
    return _Native()


def capture() -> WindowTarget:
    """The foreground window now; a target matching nothing when it cannot be told."""
    try:
        native = _native()
        hwnd = native.foreground()
        if not hwnd:
            return WindowTarget()
        identity = native.identity()
        class_name = native.class_name(hwnd)
        pid = native.pid(hwnd)
        started = native.process_started(pid) if pid else 0
        if not identity or not class_name or class_name in _SHELL_CLASSES or not started:
            return WindowTarget()
        title = native.title(hwnd)
        if catalog.is_browser(identity.app_id) and not title.strip():
            return WindowTarget()
        # The foreground may have moved between the calls above.
        if native.foreground() != hwnd or int(identity.window or "0", 16) != hwnd:
            return WindowTarget()
        return WindowTarget(
            hwnd=hwnd,
            pid=pid,
            process_started=started,
            class_name=class_name,
            app_id=identity.app_id,
            is_self=identity.is_self or pid == os.getpid(),
            title=title or identity.name,
        )
    except Exception:
        logger.warning("The dictation's window could not be read", exc_info=True)
        return WindowTarget()


def _verified(native, target: WindowTarget) -> bool:
    """Whether ``target`` is still the same window and can safely be typed into."""
    hwnd = target.hwnd
    if not hwnd or not native.usable(hwnd):
        return False
    if (native.pid(hwnd) != target.pid
            or native.class_name(hwnd) != target.class_name
            or native.process_started(target.pid) != target.process_started):
        return False
    # Two tabs on one site and two uncatalogued sites can share a site hint.
    # A changed caption is enough to refuse, even for a changed unread count.
    if catalog.is_browser(target.app_id) and native.title(hwnd) != target.title:
        return False
    # Windows silently drops keys sent to an elevated app by a normal one.
    elevated = native.elevated(target.pid)
    return elevated is False or (elevated is True and native.elevated(os.getpid()) is True)


def is_foreground(target: WindowTarget) -> bool:
    """Whether ``target`` is verified and has the focus now; never raises."""
    try:
        native = _native()
        return (_verified(native, target) and not native.minimized(target.hwnd)
                and native.foreground() == target.hwnd)
    except Exception:
        logger.warning("The dictation's window could not be verified", exc_info=True)
        return False


def activate(target: WindowTarget) -> bool:
    """Give ``target`` the focus and verify that it has it; never raises.

    Only the focused Scratchpad accepts internal delivery, without a shortcut.
    """
    if target.is_self:
        return False
    try:
        native = _native()
        if not _verified(native, target):
            return False
        restoring = native.minimized(target.hwnd)
        if restoring:
            # ShowWindowAsync only queues the restore. Asking for focus while
            # the target is still minimized can lose the request on Windows.
            native.restore(target.hwnd)
            deadline = time.monotonic() + _RESTORE_TIMEOUT_S
            while native.minimized(target.hwnd):
                if time.monotonic() >= deadline:
                    return False
                time.sleep(_POLL_S)
            if not _verified(native, target):
                return False
        if native.foreground() != target.hwnd:
            native.raise_window(target.hwnd)
        elif not restoring:
            return True
        deadline = time.monotonic() + _ACTIVATE_TIMEOUT_S
        while native.foreground() != target.hwnd:
            if time.monotonic() >= deadline:
                return False
            time.sleep(_POLL_S)
        time.sleep(_SETTLE_S)
        return is_foreground(target)
    except Exception:
        logger.warning("The dictation's window could not be activated", exc_info=True)
        return False
