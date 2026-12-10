"""Platform-specific global hotkey capture controls."""

import logging
import queue
import sys
from typing import Optional

from PyQt6.QtCore import QEvent, QThread, Qt, pyqtSignal
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import QLineEdit

from services.input._hotkey_common import MOUSE_KEYS, is_mouse_key
from services.input.hotkey_manager import (
    USE_PYNPUT_BACKEND,
    format_hotkey,
    mouse_shortcuts_supported,
    parse_hotkey,
)
from ui_qt.utils.restyle import set_style_property

if USE_PYNPUT_BACKEND:
    from services.input.hotkey_manager import (
        get_listener_class,
        key_to_name,
        modifier_of,
    )
else:
    import keyboard
    from services.input._keyboard_hook_win import KeyboardHook

logger = logging.getLogger(__name__)

if USE_PYNPUT_BACKEND:
    HOTKEY_CAPTURE_FAILURE_MESSAGE = (
        "Could not capture hotkey. Enable Accessibility and Input Monitoring "
        "permissions for OpenWhisper in macOS System Settings, then try again."
    )
else:
    HOTKEY_CAPTURE_FAILURE_MESSAGE = "Could not capture hotkey. Please try again."

MOUSE_UNSUPPORTED_MESSAGE = (
    "Mouse buttons aren't supported as shortcuts on this desktop yet"
)

#: Shown while a shortcut field is waiting for a key. Escape backs out.
CAPTURE_HINT = "Press keys… (Esc cancels)"

_ESCAPE_KEY_NAMES = frozenset({"esc", "escape"})

_SIDE_BUTTONS = {
    Qt.MouseButton.BackButton: "mouse4",
    Qt.MouseButton.ForwardButton: "mouse5",
}


def is_escape_key(name: Optional[str]) -> bool:
    """Whether ``name`` is Escape. Esc alone cancels capture; with modifiers
    it is a shortcut like any other (macOS's Cancel is ctrl+alt+escape)."""
    return bool(name) and name.strip().lower() in _ESCAPE_KEY_NAMES


def qt_modifier_names(flags) -> set:
    """Qt keyboard modifiers as the active backend's modifier names."""
    names = set()
    for flag, name in (
        (
            Qt.KeyboardModifier.ControlModifier,
            "cmd" if sys.platform == "darwin" else "ctrl",
        ),
        (
            Qt.KeyboardModifier.MetaModifier,
            "ctrl"
            if sys.platform == "darwin"
            else "win"
            if sys.platform == "win32"
            else "cmd",
        ),
        (Qt.KeyboardModifier.AltModifier, "alt"),
        (Qt.KeyboardModifier.ShiftModifier, "shift"),
    ):
        if flags & flag:
            names.add(name)
    return names


def side_button_hotkey(event: QMouseEvent) -> Optional[str]:
    """The shortcut a Back or Forward click spells, with its modifiers."""
    button = _SIDE_BUTTONS.get(event.button())
    if button is None:
        return None
    return format_hotkey(qt_modifier_names(event.modifiers()), button)


def mouse_shortcut_note(hotkey: str) -> str:
    """What binding a side button changes about it in other apps, if anything."""
    modifiers, key = parse_hotkey(hotkey or "")
    if not is_mouse_key(key):
        return ""
    name = MOUSE_KEYS[key]
    action = "Back" if key == "mouse4" else "Forward"
    if not USE_PYNPUT_BACKEND:
        return f"{name} won't work as {action} in other apps while it's a shortcut."
    if not modifiers:
        # X11 cannot keep the click from reaching the focused app.
        return f"{name} also still goes {action} in the app you're using."
    return ""


class HotkeyCaptureInput(QLineEdit):
    """Read-only shortcut field that requests capture when clicked.

    While capturing, a Back or Forward click on the field is a shortcut too:
    ``mouse_captured`` carries it, or ``notice`` explains that this desktop
    cannot use mouse buttons.
    """

    capture_requested = pyqtSignal()
    capture_cancelled = pyqtSignal()
    mouse_captured = pyqtSignal(str)
    notice = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("hotkeyInput")
        self.setReadOnly(True)
        self.setMinimumHeight(38)
        self.setPlaceholderText("Off — click to set")
        self._capture_active = False
        self.setProperty("empty", True)

    def setText(self, text: str) -> None:
        super().setText(text)
        self._sync_empty_property()

    def event(self, event):
        # Swallow Esc (and other shortcuts) while capturing so QDialog does
        # not treat Escape as reject and bind it as a global hotkey.
        if getattr(self, "_capture_active", False) and event.type() == QEvent.Type.ShortcutOverride:
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:
        if getattr(self, "_capture_active", False) and event.key() == Qt.Key.Key_Escape:
            event.accept()
            # Ctrl+Alt+Esc and the like are left to the capture to bind.
            modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
            if modifiers == Qt.KeyboardModifier.NoModifier:
                self.capture_cancelled.emit()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        hotkey = side_button_hotkey(event)
        if hotkey is None:
            self.capture_requested.emit()
            super().mousePressEvent(event)
            return
        event.accept()
        if not self._capture_active:
            return
        if mouse_shortcuts_supported():
            self._side_button_captured(hotkey)
        else:
            self.notice.emit(MOUSE_UNSUPPORTED_MESSAGE)

    def _side_button_captured(self, hotkey: str) -> None:
        self.mouse_captured.emit(hotkey)

    def set_capturing(self, capturing: bool) -> None:
        self._capture_active = capturing
        set_style_property(self, "capturing", capturing)
        self._sync_empty_property()

    def _sync_empty_property(self) -> None:
        set_style_property(self, "empty", not self._capture_active and not bool(self.text()))


if USE_PYNPUT_BACKEND:

    class HotkeyCaptureThread(QThread):
        """Capture one shortcut with the pynput backend."""

        captured = pyqtSignal(str)
        cancelled = pyqtSignal()
        failed = pyqtSignal(str)

        def __init__(self, parent=None):
            super().__init__(parent)
            self._listener = None
            self._canceled = False

        def run(self) -> None:
            self._canceled = False
            pressed_modifiers = set()
            result = {"hotkey": None, "cancelled": False}

            def on_press(key):
                modifier = modifier_of(key)
                if modifier is not None:
                    pressed_modifiers.add(modifier)
                    return True

                name = key_to_name(key)
                if name is None:
                    return True
                # Escape backs out; the global listener would otherwise bind
                # it as a system-wide shortcut (Walkthrough, Screenshot, …).
                if is_escape_key(name) and not pressed_modifiers:
                    result["cancelled"] = True
                    self._canceled = True
                    return False

                result["hotkey"] = format_hotkey(
                    frozenset(pressed_modifiers), name
                )
                return False

            def on_release(key):
                modifier = modifier_of(key)
                if modifier is not None:
                    pressed_modifiers.discard(modifier)
                return True

            try:
                listener_class = get_listener_class()
                self._listener = listener_class(
                    on_press=on_press,
                    on_release=on_release,
                    suppress=False,
                )
                self._listener.start()
                self._listener.join()
                if result["hotkey"]:
                    self.captured.emit(result["hotkey"])
                elif result["cancelled"]:
                    self.cancelled.emit()
                elif not self._canceled:
                    logger.error(
                        "Hotkey capture listener stopped without capturing a key"
                    )
                    self.failed.emit(HOTKEY_CAPTURE_FAILURE_MESSAGE)
            except Exception as exc:
                if not self._canceled:
                    logger.error("Error capturing hotkey: %s", exc, exc_info=True)
                    self.failed.emit(HOTKEY_CAPTURE_FAILURE_MESSAGE)

        def stop(self) -> None:
            self._canceled = True
            listener = self._listener
            if listener is not None:
                try:
                    listener.stop()
                except Exception:
                    pass  # Already stopped or never started; nothing to release.

else:

    class HotkeyCaptureThread(QThread):
        """Capture one shortcut with the Windows keyboard backend."""

        captured = pyqtSignal(str)
        cancelled = pyqtSignal()
        failed = pyqtSignal(str)

        def __init__(self, parent=None):
            super().__init__(parent)
            self._events: queue.Queue = queue.Queue()
            self._stopped = False

        def run(self) -> None:
            hook = KeyboardHook(self._events.put)
            try:
                events = []
                hook.start()
                while not self._stopped:
                    event = self._events.get()
                    if event is None:
                        return
                    events.append(event)
                    if event.event_type == keyboard.KEY_UP:
                        if all(is_escape_key(e.name) for e in events):
                            self.cancelled.emit()
                            return
                        names = [
                            event.name
                            if not event.is_keypad
                            else f"kp_{event.name}"
                            for event in events
                        ]
                        name = keyboard.get_hotkey_name(names)
                        self.captured.emit(format_hotkey(*parse_hotkey(name)))
                        return
            except Exception as exc:
                if not self._stopped:
                    logger.error("Error capturing hotkey: %s", exc, exc_info=True)
                    self.failed.emit(HOTKEY_CAPTURE_FAILURE_MESSAGE)
            finally:
                try:
                    hook.stop()
                except (OSError, RuntimeError):
                    logger.exception("Could not stop Windows shortcut capture")

        def stop(self) -> None:
            self._stopped = True
            self._events.put(None)
