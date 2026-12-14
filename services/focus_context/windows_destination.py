"""Opt-in Quick Record delivery to a Windows edit control after focus moves."""

from __future__ import annotations

import ctypes as c
import hashlib
import sys
import time
from ctypes import wintypes as w
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import lru_cache

from services.focus_context import AppIdentity, catalog, same_target
from services.settings import SettingsKey

AVAILABLE = sys.platform == "win32"
_NATIVE = {"edit", "richedit20w", "richedit50w"}
_MAX_UNITS = 32_768
_WM_GETTEXT, _WM_GETTEXTLENGTH = 0x000D, 0x000E
_EM_GETSEL, _EM_REPLACESEL = 0x00B0, 0x00C2
_EM_GETPASSWORDCHAR, _EM_GETLIMITTEXT = 0x00D2, 0x00D5
_ES_PASSWORD, _ES_READONLY, _ES_MULTILINE = 0x20, 0x800, 4


class Delivery(Enum):
    FOREGROUND = auto()
    INSERTED = auto()
    HELD = auto()
    UNCERTAIN = auto()


@dataclass(frozen=True)
class Control:
    app: AppIdentity
    hwnd: int
    kind: str
    thread: int


@dataclass(frozen=True)
class Anchor:
    start: int
    end: int
    digest: bytes = field(repr=False)


@dataclass(frozen=True)
class Destination:
    """Lives only on the recording job. A missing control means capture failed."""
    control: Control | None = None
    anchor: Anchor | None = None
    captured: float = field(default_factory=time.monotonic)


class _ThreadInfo(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("flags", w.DWORD), ("active", w.HWND), ("focus", w.HWND),
        ("capture", w.HWND), ("menu", w.HWND), ("move", w.HWND), ("caret", w.HWND),
        ("rect", w.RECT),
    ]


@lru_cache(maxsize=1)
def _user():
    api = c.WinDLL("user32", use_last_error=True)
    for name, result, args in (
        ("GetGUIThreadInfo", w.BOOL, [w.DWORD, c.POINTER(_ThreadInfo)]),
        ("GetAncestor", w.HWND, [w.HWND, w.UINT]),
        ("GetWindowLongW", w.LONG, [w.HWND, c.c_int]),
        ("IsWindowVisible", w.BOOL, [w.HWND]),
        ("IsWindowEnabled", w.BOOL, [w.HWND]),
        ("SendMessageTimeoutW", c.c_ssize_t, [
            w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT, c.POINTER(c.c_size_t),
        ]),
    ):
        fn = getattr(api, name)
        fn.restype, fn.argtypes = result, args
    return api


def _owner(hwnd):
    from services.focus_context._win import _win32

    pid = w.DWORD()
    thread = _win32().user32.GetWindowThreadProcessId(hwnd, c.byref(pid))
    return thread, pid.value


def _foreground():
    from services.focus_context._win import _win32, foreground_identity

    app = foreground_identity()
    if not app or not app.pid or not app.window or not app.app_id:
        return None
    info = _ThreadInfo()
    info.size = c.sizeof(info)
    if not _user().GetGUIThreadInfo(0, c.byref(info)) or not info.focus:
        return None
    if info.active != int(app.window, 16) or _user().GetAncestor(info.focus, 2) != info.active:
        return None
    thread, pid = _owner(info.focus)
    if not thread or pid != app.pid:
        return None
    return Control(app, info.focus, _win32().class_name(info.focus).lower(), thread)


def _same(control):
    now = _foreground()
    return bool(now and (now.hwnd, now.thread, now.kind) == (control.hwnd, control.thread, control.kind)
                and same_target(now.app, control.app))


def _eligible(control, settings):
    if control.app.is_self or catalog.is_terminal(control.app):
        return False
    modern_notepad = control.app.app_id == "notepad.exe" and control.kind == "richeditd2dpt"
    if control.kind not in _NATIVE and not modern_notepad:
        return False
    excluded = SettingsKey.APP_CONTEXT_EXCLUDED_APPS.read(settings)
    return not any(catalog.matches(control.app, app) for app in excluded if isinstance(app, str))


class _Edit:
    """Bound cross-process calls on the recording/UI thread, including a hung editor."""

    def __init__(self, control):
        self.control = control
        self.deadline = time.monotonic() + 0.075

    def style(self):
        from services.focus_context._win import _win32

        field = self.control
        hwnd = field.hwnd
        user = _user()
        if (_owner(hwnd) != (field.thread, field.app.pid)
                or user.GetAncestor(hwnd, 2) != int(field.app.window, 16)
                or _win32().class_name(hwnd).lower() != field.kind
                or not user.IsWindowEnabled(hwnd) or not user.IsWindowVisible(hwnd)):
            raise ValueError("Original control unavailable")
        style = user.GetWindowLongW(hwnd, -16)
        if not style or style & (_ES_PASSWORD | _ES_READONLY) or self.send(_EM_GETPASSWORDCHAR):
            raise ValueError("Protected field")
        return style

    def send(self, msg, first=0, second=0):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining < 1:
            raise TimeoutError
        result = c.c_size_t()
        # SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT. A timeout on a write is ambiguous.
        if not _user().SendMessageTimeoutW(
            self.control.hwnd, msg, first, second, 0x22, remaining, c.byref(result)
        ):
            raise OSError
        return result.value

    def read(self):
        self.style()
        length = self.send(_WM_GETTEXTLENGTH)
        if length > _MAX_UNITS:
            raise ValueError("Field too large")
        buf = c.create_unicode_buffer(length + 2)
        copied = self.send(_WM_GETTEXT, len(buf), c.addressof(buf))
        if copied != length:
            raise ValueError("Field changed")
        selection = self.send(_EM_GETSEL)
        start, end = selection & 0xFFFF, (selection >> 16) & 0xFFFF
        value = buf.value
        if self.control.kind != "edit":
            # Rich Edit 2+ indexes paragraph breaks as one character. Its
            # WM_GETTEXT view can expand them to CRLF.
            value = value.replace("\r\n", "\r")
        raw = value.encode("utf-16-le")
        if not 0 <= start <= end <= len(raw) // 2:
            raise ValueError("Unverifiable selection")
        return Anchor(start, end, hashlib.blake2b(raw, digest_size=16).digest()), raw


def capture(settings) -> Destination:
    """Remember the focused control at stop without keeping its text."""
    try:
        control = _foreground()
        if control is None or not _eligible(control, settings):
            return Destination(control)
        anchor, _ = _Edit(control).read()
        if _same(control):
            return Destination(control, anchor)
    except Exception:
        # A control can disappear between any two calls. Never log its contents.
        pass
    return Destination()


def deliver(destination: Destination, text: str, settings, *, allow_insert=True) -> Delivery:
    """Revalidate before insertion. Never send a second paste after an uncertain write."""
    control = destination.control
    if not control or time.monotonic() - destination.captured > 120:
        return Delivery.HELD
    attempted = False
    try:
        if destination.anchor is None:
            return Delivery.FOREGROUND if _same(control) else Delivery.HELD
        if not _eligible(control, settings):
            return Delivery.HELD
        editor = _Edit(control)
        anchor, raw = editor.read()
        if anchor != destination.anchor:
            return Delivery.HELD
        if _same(control):
            return Delivery.FOREGROUND
        if not allow_insert or not text or "\x00" in text:
            return Delivery.HELD
        style = editor.style()
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\n" in normalized and not style & _ES_MULTILINE:
            return Delivery.HELD
        replacement = normalized.replace("\n", "\r\n" if control.kind == "edit" else "\r")
        expected = raw[:anchor.start * 2] + replacement.encode("utf-16-le") + raw[anchor.end * 2:]
        if len(expected) // 2 > min(_MAX_UNITS, editor.send(_EM_GETLIMITTEXT)):
            return Delivery.HELD
        buf = c.create_unicode_buffer(replacement)
        attempted = True
        editor.send(_EM_REPLACESEL, 1, c.addressof(buf))  # Preserve the editor's Undo operation.
        _, actual = editor.read()
        if actual == expected:
            return Delivery.INSERTED
    except Exception:
        pass
    return Delivery.UNCERTAIN if attempted else Delivery.HELD
