"""macOS/Linux hotkeys via Carbon or pynput.

Carbon hotkeys need no Accessibility grant; synthetic paste and pynput event
taps do. Pynput observes configured hotkeys but cannot selectively suppress
them.
"""
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from config import config
from services.system.desktop_session import is_wayland_session
from services.input._hotkey_common import (
    DYNAMIC_NAMESPACES,
    MOUSE_KEYS,
    PRESS_ACTIONS,
    Debouncer,
    format_hotkey_string,
    is_mouse_key,
    notify_stt_toggle,
    parse_hotkey_string,
)
from services.settings import RecordingTriggerMode

logger = logging.getLogger(__name__)


class HotkeyBackendUnavailable(RuntimeError):
    """Raised when pynput cannot provide a native keyboard backend."""


_pynput_keyboard_module: Optional[Any] = None
_pynput_keyboard_error: Optional[Exception] = None


def _load_pynput_keyboard():
    """Import pynput only when native keyboard access is actually requested.

    Importing pynput selects and initializes its platform backend. On Linux that
    opens the X display immediately, so importing it from a UI or service module
    used to make pure-Wayland and headless startup fail before the application
    could offer its in-window controls. Keep that native boundary lazy and turn
    backend initialization failures into a normal unavailable state.
    """
    global _pynput_keyboard_module, _pynput_keyboard_error
    if _pynput_keyboard_module is not None:
        return _pynput_keyboard_module

    try:
        from pynput import keyboard as keyboard_module
    except Exception as exc:
        _pynput_keyboard_error = exc
        raise HotkeyBackendUnavailable(
            f"pynput keyboard backend is unavailable: {exc}"
        ) from exc

    _pynput_keyboard_module = keyboard_module
    _pynput_keyboard_error = None
    return keyboard_module


class _LazyPynputKeyboard:
    """Compatibility proxy for callers that inspect ``pynput_keyboard``."""

    def __getattr__(self, name: str):
        return getattr(_load_pynput_keyboard(), name)


pynput_keyboard = _LazyPynputKeyboard()

_pynput_mouse_module: Optional[Any] = None


def _load_pynput_mouse():
    """Import pynput's mouse listener only once a side button is bound (X11)."""
    global _pynput_mouse_module
    if _pynput_mouse_module is None:
        from pynput import mouse as mouse_module

        _pynput_mouse_module = mouse_module
    return _pynput_mouse_module


# X11 numbers the side buttons 8 (Back) and 9 (Forward).
_X11_MOUSE_BUTTONS = {"button8": "mouse4", "button9": "mouse5"}

# X11 keypad keysyms -> the suffix of their ``kp <name>`` hotkey name. The
# names match what the Qt focused-window filter reports for the same key
# (``services/runtime/hotkeys.py``), so both sources produce one hotkey.
_X11_KEYPAD_NAMES: Dict[int, str] = {
    0xFF80: "space",
    0xFF89: "tab",
    0xFF8D: "enter",
    0xFF95: "home",
    0xFF96: "left",
    0xFF97: "up",
    0xFF98: "right",
    0xFF99: "down",
    0xFF9A: "page_up",
    0xFF9B: "page_down",
    0xFF9C: "end",
    0xFF9E: "insert",
    0xFF9F: "delete",
    0xFFAA: "*",
    0xFFAB: "+",
    0xFFAC: ",",
    0xFFAD: "-",
    0xFFAE: ".",
    0xFFAF: "/",
    0xFFBD: "=",
    **{0xFFB0 + n: str(n) for n in range(10)},
}


#: How long the Qt thread gives a stopped X11 listener to leave its thread.
_X11_STOP_TIMEOUT_S = 1.0
#: How long it waits to hear whether a new X11 listener is recording.
_X11_START_TIMEOUT_S = 2.0


class _X11ListenerLifecycle:
    """The start and stop that pynput's X11 listeners lack (#141).

    Mixed in ahead of a pynput X11 listener class.

    Stop: the listener's thread sleeps in ``select()`` on its XRecord
    connection. pynput's ``stop()`` queues the request that ends the
    recording on that same connection, where nothing sends it before the
    next key or button event, and where the server would not read it
    anyway: it ignores a connection it is recording to. Until that event the
    listener keeps its thread and both X connections, so replacing listeners
    on a timer while nobody types runs the server out of clients. Hanging up
    on the record connection ends the listener at once, with no request and
    no further connection: the server frees the recording with the client,
    and the thread wakes into pynput's own teardown.

    Start: pynput cannot say that a listener failed to start. A refused
    connection ends the thread, after which pynput's ``wait()``, ``stop()``
    and ``join()`` block forever on a ready flag nobody is left to set.
    """

    #: What ended the listener, unless that was ``stop()``.
    _failure: Optional[BaseException] = None
    _ended = False

    def _run(self):
        try:
            super()._run()
        except Exception as exc:
            # A stopped listener leaves through pynput's error path, since
            # stop() hung up on it. Any other way out is a failure: wait()
            # and join() hand it to whoever is starting or joining.
            if self.running or not self._ready:
                self._failure = exc
                self._queue.put(sys.exc_info())
                if self._ready:
                    logger.warning("An X11 input listener lost its connection: %s", exc)
        finally:
            # pynput closes these only when its teardown runs to the end.
            for name in ("_display_stop", "_display_record"):
                display = getattr(self, name, None)
                if display is not None:
                    display.display.socket.close()
            with self._condition:
                self._ended = True
                self._condition.notify_all()

    def wait(self, timeout: Optional[float] = None) -> None:
        """Return once the listener records; raise if it never will.

        Returns after ``timeout`` seconds with a listener that is still
        starting.
        """
        with self._condition:
            self._condition.wait_for(lambda: self._ready or self._ended, timeout)
            failed = self._ended and not self._ready
        if failed:
            raise self._failure or RuntimeError("The X11 listener ended before it started")

    def _stop_platform(self):
        if threading.current_thread() is self:
            # A callback asked to stop: its exception is already unwinding
            # into pynput's teardown.
            return
        record = getattr(self, "_display_record", None)
        if record is not None:
            try:
                record.display.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # Already closed: the listener is on its way out.
        threading.Thread.join(self, _X11_STOP_TIMEOUT_S)


def _start_listener(listener) -> None:
    """Start a pynput listener; on X11, raise what kept it from recording."""
    listener.daemon = True
    listener.start()
    if isinstance(listener, _X11ListenerLifecycle):
        listener.wait(_X11_START_TIMEOUT_S)


def _x11_keypad_listener(listener_class):
    """Report keypad keys as ``KeyCode(vk=<KP keysym>)``.

    pynput's X11 backend folds keypad keys into the main-keyboard key they
    type (``KP_Multiply`` arrives as ``KeyCode(char='*')``), so a ``kp *``
    hotkey could never match. The keysym is only known inside the backend,
    so keep it here and let ``key_to_name`` turn it into ``kp *``.
    """
    from pynput._util.xorg import numlock_mask

    key_code = _load_pynput_keyboard().KeyCode

    class X11HotkeyListener(_X11ListenerLifecycle, listener_class):
        def _event_to_key(self, display, event):
            if self._keycode_to_keysym(display, event.detail, 0) in _X11_KEYPAD_NAMES:
                # Like pynput, read the keypad at its Num Lock level: KP_1
                # with Num Lock on, KP_End with it off.
                keysym = self._keycode_to_keysym(
                    display, event.detail, bool(event.state & numlock_mask(display))
                )
                if keysym in _X11_KEYPAD_NAMES:
                    return key_code.from_vk(keysym)
            return super()._event_to_key(display, event)

    return X11HotkeyListener


def _mouse_listener_class():
    """pynput's mouse listener, with a dependable start and stop on X11."""
    listener_class = _load_pynput_mouse().Listener
    if listener_class.__module__ != "pynput.mouse._xorg":
        return listener_class

    class X11MouseListener(_X11ListenerLifecycle, listener_class):
        pass

    return X11MouseListener


def _is_xorg_listener(listener_class) -> bool:
    """Whether ``listener_class`` is pynput's X11 backend (or built on it)."""
    return any(
        getattr(base, "__module__", "") == "pynput.keyboard._xorg"
        for base in getattr(listener_class, "__mro__", ())
    )


def get_listener_class():
    """Return the pynput listener class for hotkey matching and capture.

    Used by both the global hotkey manager and the hotkey capture dialog.
    On X11 the listener keeps keypad keys apart from the main keyboard (see
    ``_x11_keypad_listener``).

    pynput's default macOS Listener enters ``keycode_context()`` on its
    background thread, which calls HIToolbox input-source APIs and triggers a
    SIGTRAP (``trace trap``) on macOS 26+. Hotkey matching and capture use
    event keycodes/unicode strings directly, so the layout context is not
    needed.
    """
    keyboard_module = _load_pynput_keyboard()
    if sys.platform != "darwin":
        if keyboard_module.Listener.__module__ == "pynput.keyboard._xorg":
            return _x11_keypad_listener(keyboard_module.Listener)
        return keyboard_module.Listener

    try:
        from pynput._util.darwin import ListenerMixin
    except Exception as exc:
        logger.warning("Could not load macOS pynput listener shim: %s", exc, exc_info=True)
        return keyboard_module.Listener

    class MacOSHotkeyListener(keyboard_module.Listener):
        def _run(self):
            self._context = None
            ListenerMixin._run(self)

    return MacOSHotkeyListener


# Modifier aliases -> canonical modifier name. ``win``/``super`` map to ``cmd``
# so legacy Windows-style settings still resolve to the Command key on macOS.
_MODIFIER_ALIASES: Dict[str, str] = {
    "cmd": "cmd",
    "command": "cmd",
    "win": "cmd",
    "super": "cmd",
    "meta": "cmd",
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "option": "alt",
    "opt": "alt",
    "shift": "shift",
}

# Friendly aliases for non-modifier "main" keys, normalized to the name that
# pynput reports (``Key.<name>``) so capture and matching round-trip cleanly.
_MAIN_KEY_ALIASES: Dict[str, str] = {
    "escape": "esc",
    "return": "enter",
    "del": "delete",
    "ins": "insert",
    "pgup": "page_up",
    "pgdn": "page_down",
}

_modifier_keys: Optional[Dict[object, str]] = None


def _get_modifier_keys() -> Dict[object, str]:
    """Build the pynput-key lookup after its native backend is available."""
    global _modifier_keys
    if _modifier_keys is not None:
        return _modifier_keys

    key_type = _load_pynput_keyboard().Key
    modifier_keys = {
        key_type.cmd: "cmd",
        key_type.cmd_l: "cmd",
        key_type.cmd_r: "cmd",
        key_type.ctrl: "ctrl",
        key_type.ctrl_l: "ctrl",
        key_type.ctrl_r: "ctrl",
        key_type.alt: "alt",
        key_type.alt_l: "alt",
        key_type.alt_r: "alt",
        key_type.shift: "shift",
        key_type.shift_l: "shift",
        key_type.shift_r: "shift",
    }
    # pynput's alt_gr only exists on some platforms; include it defensively.
    if hasattr(key_type, "alt_gr"):
        modifier_keys[key_type.alt_gr] = "alt"
    _modifier_keys = modifier_keys
    return modifier_keys

_ALL_MODIFIERS = ("cmd", "ctrl", "alt", "shift")


def modifier_of(key) -> Optional[str]:
    """Return the canonical modifier name for ``key`` or ``None`` if it is not a modifier."""
    return _get_modifier_keys().get(key)


def key_to_name(key) -> Optional[str]:
    """Return a canonical lowercase name for a non-modifier key.

    The same function is used by the hotkey capture dialog so that whatever the
    user presses to set a hotkey produces the identical name used at match time.
    """
    keyboard_module = _load_pynput_keyboard()
    if isinstance(key, keyboard_module.Key):
        return key.name
    if isinstance(key, keyboard_module.KeyCode):
        keypad = _X11_KEYPAD_NAMES.get(key.vk)
        if keypad is not None:
            return f"kp {keypad}"
        if key.char:
            return key.char.lower()
        if key.vk is not None:
            return f"vk{key.vk}"
    return None


def parse_hotkey(hotkey_string: str) -> Tuple[frozenset, Optional[str]]:
    """Parse a hotkey string into ``(modifier_set, main_key_name)``.

    Example: ``"ctrl+alt+r"`` -> ``(frozenset({"ctrl", "alt"}), "r")``.
    Unknown modifier tokens are ignored; the last token is always the main key.
    """
    return parse_hotkey_string(hotkey_string, _MODIFIER_ALIASES, _MAIN_KEY_ALIASES)


def format_hotkey(modifiers, main_key: Optional[str]) -> str:
    """Build a canonical hotkey string from a modifier set and a main key name."""
    return format_hotkey_string(modifiers, main_key, _ALL_MODIFIERS)


_DISPLAY_MODIFIERS: Dict[str, str] = {
    "cmd": "⌘",
    "ctrl": "⌃",
    "alt": "⌥",
    "shift": "⇧",
}

_DISPLAY_MAIN_KEYS: Dict[str, str] = {
    "escape": "⎋",
    "esc": "⎋",
    "enter": "↩",
    "space": "Space",
    "tab": "⇥",
    "delete": "⌫",
    "backspace": "⌫",
}


def format_hotkey_display(hotkey_string: str) -> str:
    """Use macOS symbols on macOS and readable modifier names on Linux."""
    if not hotkey_string:
        return ""

    modifiers, main_key = parse_hotkey(hotkey_string)
    if main_key is None:
        return hotkey_string

    symbols = _DISPLAY_MODIFIERS if sys.platform == "darwin" else {
        "cmd": "Super", "ctrl": "Ctrl", "alt": "Alt", "shift": "Shift",
    }
    parts = [symbols[m] for m in _ALL_MODIFIERS if m in modifiers]
    if main_key in MOUSE_KEYS:
        main_display = MOUSE_KEYS[main_key]
    elif len(main_key) == 1:
        main_display = main_key.upper()
    else:
        main_display = (
            _DISPLAY_MAIN_KEYS.get(main_key, main_key.title())
            if sys.platform == "darwin" else main_key.replace("_", " ").title()
        )
    parts.append(main_display)
    if sys.platform != "darwin" and main_display.startswith("Kp "):
        parts[-1] = "Num " + main_display[3:]
    return ("" if sys.platform == "darwin" else "+").join(parts)


def mouse_shortcuts_supported() -> bool:
    """Side buttons work through X11's global listener only.

    Carbon cannot register mouse buttons, a macOS event tap would need
    Accessibility, and Hyprland mouse binds are unverified.
    """
    return sys.platform.startswith("linux") and not is_wayland_session()


def is_accessibility_trusted() -> bool:
    """Return whether this process has macOS Accessibility trust.

    Synthetic Cmd+V auto-paste and pynput event taps only work when the host
    process is granted Accessibility permission (System Settings > Privacy &
    Security > Accessibility). Carbon global hotkeys do not need this grant.

    Returns True on non-macOS platforms, which have no equivalent gate, and also
    fails open (True) if the trust state cannot be queried, so the user is never
    nagged on a false negative.
    """
    if sys.platform != "darwin":
        return True
    try:
        import HIServices

        return bool(HIServices.AXIsProcessTrusted())
    except Exception as exc:
        logger.warning("Could not query macOS Accessibility trust state: %s", exc, exc_info=True)
        return True


def request_accessibility_trust() -> bool:
    """Register this process with macOS Accessibility and show the system prompt.

    Calling the options API is what makes the current launch identity eligible
    for the Accessibility list; passing the prompt option also surfaces the
    native permission dialog. Returns the current trust state; the prompt is
    asynchronous, so callers should check again afterward. No-op elsewhere.
    """
    if sys.platform != "darwin":
        return True
    try:
        import HIServices

        logger.info("Requesting macOS Accessibility trust for %s", sys.executable)
        options = {HIServices.kAXTrustedCheckOptionPrompt: True}
        trusted = bool(HIServices.AXIsProcessTrustedWithOptions(options))
        logger.info("macOS Accessibility trust request returned %s", trusted)
        return trusted
    except Exception as exc:
        logger.warning("Could not request macOS Accessibility trust: %s", exc, exc_info=True)
        return False


def _find_containing_app_bundle(path: str) -> Optional[Path]:
    if not path:
        return None

    candidates = [Path(path)]
    try:
        real_path = Path(os.path.realpath(path))
        if real_path != candidates[0]:
            candidates.append(real_path)
    except (OSError, ValueError):
        pass  # Unresolvable path: check the path as given only.

    for candidate in candidates:
        for parent in (candidate, *candidate.parents):
            if parent.name.endswith(".app"):
                return parent
    return None


def _find_python_framework_app_bundle() -> Optional[Path]:
    prefixes = {
        getattr(sys, "base_prefix", ""),
        getattr(sys, "exec_prefix", ""),
        getattr(sys, "prefix", ""),
    }
    for prefix in prefixes:
        if not prefix:
            continue
        app_bundle = Path(os.path.realpath(prefix)) / "Resources" / "Python.app"
        executable = app_bundle / "Contents" / "MacOS" / "Python"
        if executable.is_file() and os.access(executable, os.X_OK):
            return app_bundle
    return None


def accessibility_app_bundle() -> Optional[Path]:
    """The actual running bundle, including the development launcher's identity."""
    if sys.platform != "darwin":
        return None
    return (
        _find_containing_app_bundle(os.environ.get("OPENWHISPER_MACOS_LAUNCH_APP", ""))
        or _find_containing_app_bundle(sys.executable)
        or _find_containing_app_bundle(getattr(sys, "_base_executable", ""))
    )


def accessibility_permission_instructions() -> str:
    """Return user-facing macOS Accessibility instructions for this launch."""
    if sys.platform != "darwin":
        return ""

    launch_app = os.environ.get("OPENWHISPER_MACOS_LAUNCH_APP", "")
    launch_app_bundle = _find_containing_app_bundle(launch_app)
    if (
        launch_app_bundle is not None
        and launch_app_bundle.name.endswith(".app")
        and launch_app_bundle.is_dir()
    ):
        launch_app_name = (
            launch_app_bundle.name
            if launch_app_bundle.stem.lower().startswith("python")
            else launch_app_bundle.stem
        )
        return (
            "Development launch note: OpenWhisper is running through "
            f"{launch_app_name}, so OpenWhisper may not appear by name.\n"
            f"Enable {launch_app_name} in the Accessibility list. If it "
            "is not already listed, use the + button and add:\n"
            f"{launch_app_bundle}"
        )

    app_bundle = (
        _find_containing_app_bundle(sys.executable)
        or _find_containing_app_bundle(getattr(sys, "_base_executable", ""))
    )
    if app_bundle is not None:
        return (
            f"Enable {app_bundle.stem} in the Accessibility list. If it is not "
            "already listed, add the app bundle manually."
        )

    python_app_bundle = _find_python_framework_app_bundle()
    if python_app_bundle is not None:
        return (
            "Development launch note: virtualenv Python files can be greyed out "
            "in this macOS picker.\n"
            "Quit OpenWhisper and relaunch it with scripts/openwhisper or ow, "
            "then enable Python.app in Accessibility. If it is not already "
            "listed, use the + button and add:\n"
            f"{python_app_bundle}"
        )

    executable = sys.executable
    real_executable = os.path.realpath(executable)
    real_name = os.path.basename(real_executable) or "python"
    lines = [
        "Development launch note: OpenWhisper may not appear by name.",
        (
            "Enable the launcher or interpreter instead. Look for your terminal "
            f"or IDE, Python, or {real_name}."
        ),
        "If nothing appears, use the + button and add:",
        executable,
    ]
    if real_executable != executable:
        lines.extend(
            ["", "If macOS resolves the virtualenv symlink, add:", real_executable]
        )
    lines.extend(
        [
            "",
            "If the picker greys out those Python files, launch OpenWhisper with "
            "scripts/openwhisper so macOS can select Python.app.",
        ]
    )
    return "\n".join(lines)


def accessibility_permission_diagnostics() -> str:
    """Return detailed macOS permission identity data for troubleshooting."""
    if sys.platform != "darwin":
        return ""

    executable = sys.executable
    real_executable = os.path.realpath(executable)
    app_bundle = (
        _find_containing_app_bundle(executable)
        or _find_containing_app_bundle(getattr(sys, "_base_executable", ""))
        or (Path(os.environ["OPENWHISPER_MACOS_LAUNCH_APP"])
            if os.environ.get("OPENWHISPER_MACOS_LAUNCH_APP")
            else None)
        or _find_python_framework_app_bundle()
    )
    lines = [
        f"sys.executable: {executable}",
        f"resolved executable: {real_executable}",
        "launcher app: "
        f"{os.environ.get('OPENWHISPER_MACOS_LAUNCH_APP', 'not set')}",
        f"app bundle: {app_bundle if app_bundle else 'not detected'}",
    ]
    return "\n".join(lines)


_paste_controller: Optional[Any] = None


def send_paste() -> None:
    """Simulate a paste keystroke.

    Uses Quartz CGEvent Cmd+V with a private event source on macOS (so held
    physical modifiers from the hotkey cannot corrupt the paste) and pynput
    Ctrl+V on X11 Linux. Requires Accessibility permission on macOS.
    """
    global _paste_controller
    if is_wayland_session():
        from services.system import hyprland

        if hyprland.available():
            hyprland.send_paste()
            return
        raise RuntimeError("This Wayland compositor does not support OpenWhisper auto-paste")
    if sys.platform == "darwin":
        from services.input.synthetic_keys import _MAC_VK_V, post_mac_command_key

        post_mac_command_key(_MAC_VK_V)
        return
    keyboard_module = _load_pynput_keyboard()
    if _paste_controller is None:
        _paste_controller = keyboard_module.Controller()
    with _paste_controller.pressed(keyboard_module.Key.ctrl):
        _paste_controller.press("v")
        _paste_controller.release("v")


def _spawn(callback: Callable, *args) -> None:
    threading.Thread(target=callback, args=args, daemon=True).start()


_PRESS_CALLBACKS = dict(PRESS_ACTIONS)
#: Key-ups of the hold shortcuts, by the action their press dispatched.
_RELEASE_ACTIONS = {"record_toggle": "record_release", "command_mode": "command_release"}


class HotkeyManager:
    """Manages global hotkeys and keyboard event handling via pynput."""

    hotkeys_enabled: bool = True

    def __init__(self, hotkeys: Dict[str, str] = None, *, enabled: bool = True):
        self.hotkeys = config.DEFAULT_HOTKEYS.copy() if hotkeys is None else dict(hotkeys)
        self.hotkeys_enabled = bool(enabled)
        self.program_enabled = True
        self.record_mode = RecordingTriggerMode.TOGGLE
        self._debouncer = Debouncer(config.HOTKEY_DEBOUNCE_MS)
        # action -> (monotonic time, source) of the last accepted delivery.
        self._last_action_times: Dict[str, Tuple[float, str]] = {}
        # Set while the record hotkey is held in push-and-hold mode.
        self._record_key_held = False
        self._command_key_held = False

        self._dynamic_hotkeys: Dict[str, Dict[str, str]] = {}
        self._dynamic_callbacks: Dict[str, Callable] = {}
        self._dynamic_held: Dict[str, Dict[str, str]] = {
            namespace: {} for namespace in DYNAMIC_NAMESPACES
        }
        self.capture_suspended = False

        self.on_record_toggle: Optional[Callable] = None
        self.on_record_press: Optional[Callable] = None
        self.on_record_release: Optional[Callable] = None
        self.on_command_press: Optional[Callable] = None
        self.on_command_release: Optional[Callable] = None
        self.on_cancel: Optional[Callable] = None
        self.on_minimize_tray: Optional[Callable] = None
        self.on_meeting_toggle: Optional[Callable] = None
        self.on_scratchpad_toggle: Optional[Callable] = None
        self.on_cycle_language: Optional[Callable] = None
        self.on_paste_last_original: Optional[Callable] = None
        self.on_route_record: Optional[Callable] = None
        self.on_walkthrough: Optional[Callable] = None
        self.on_screenshot: Optional[Callable] = None
        self.on_paste_walkthrough: Optional[Callable] = None
        self.on_status_update: Optional[Callable] = None
        self.on_status_update_auto_hide: Optional[Callable] = None

        self._pressed_modifiers: set = set()
        self._pressed_main_keys: set = set()
        self._listener: Optional[Any] = None
        self._mouse_listener: Optional[Any] = None
        # macOS detection runs through Carbon RegisterEventHotKey (no
        # Accessibility permission); Linux keeps the pynput global listener.
        self._carbon_registrar = None
        self._use_carbon = sys.platform == "darwin"
        # X11: passive grabs that keep shortcuts out of the focused app.
        self._x11_grabber = None
        self._last_registered_hotkeys: Optional[Dict[str, str]] = None
        self.backend_available = False
        self.backend_name = "unavailable"
        self.backend_error = ""

        self._setup_keyboard_hook()

    def has_active_hotkeys(self) -> bool:
        """Whether at least one standard or dynamic shortcut is currently bound."""
        return any(bool(hotkey) for hotkey in self._all_hotkeys().values())

    def hook_wanted(self) -> bool:
        """Whether an OS keyboard hook should be installed right now."""
        return self.hotkeys_enabled and self.has_active_hotkeys()

    def _forget_held_keys(self, keep_mouse: bool = False) -> None:
        def forget(hotkey: Optional[str]) -> bool:
            return not (keep_mouse and is_mouse_key(parse_hotkey(hotkey or "")[1]))

        if forget(self.hotkeys.get("record_toggle")):
            self._record_key_held = False
        if forget(self.hotkeys.get("command_mode")):
            self._command_key_held = False
        for held in self._dynamic_held.values():
            for item_id, hotkey in tuple(held.items()):
                if forget(hotkey):
                    held.pop(item_id, None)

    def _setup_keyboard_hook(self):
        """Start global hotkey detection (Carbon on macOS, pynput on Linux)."""
        self._pressed_modifiers.clear()
        self._pressed_main_keys.clear()
        # A rehook may miss a key release while stopped, so forget keyboard
        # holds. The restarted mouse listener still sees a side button come
        # up, so those holds carry over; one released in the gap ends with
        # the next press and release.
        self._forget_held_keys(keep_mouse=True)
        if not self.hook_wanted():
            self.backend_available = False
            self.backend_name = "disabled" if not self.hotkeys_enabled else "idle"
            self.backend_error = ""
            logger.info(
                "Global hotkeys %s; skipping keyboard hook",
                "disabled" if not self.hotkeys_enabled else "have no shortcuts bound",
            )
            return
        if is_wayland_session():
            # DISPLAY on Wayland points to XWayland. Its blocking Xlib hook
            # cannot observe native clients; use ActiveWindowHotkeyFilter.
            self.backend_available = False
            self.backend_name = "unavailable"
            self.backend_error = "Wayland uses focused-window shortcuts; global X11 hooks are disabled."
            logger.info(self.backend_error)
            return

        if self._use_carbon and self._setup_carbon_hotkeys():
            self.backend_available = True
            self.backend_name = "carbon"
            self.backend_error = ""
            return

        # suppress=False: pynput cannot selectively suppress keys, so hotkeys are
        # observed but still pass through to the focused app.
        try:
            listener_class = get_listener_class()
            self._listener = listener_class(
                on_press=self._on_press,
                on_release=self._on_release,
                suppress=False,
            )
            _start_listener(self._listener)
        except Exception as exc:
            self._listener = None
            self.backend_available = False
            self.backend_name = "unavailable"
            self.backend_error = str(exc)
            logger.warning(
                "Global hotkeys unavailable; continuing with in-window controls: %s",
                exc,
                exc_info=True,
            )
            return

        self.backend_available = True
        self.backend_name = "pynput"
        self.backend_error = ""
        logger.info("Keyboard hook started")
        if _is_xorg_listener(listener_class):
            from services.input._x11_key_grab import create_grabber

            self._x11_grabber = create_grabber()
            self._register_carbon_hotkeys()
        self._sync_mouse_listener()

    def _setup_carbon_hotkeys(self) -> bool:
        try:
            from services.input import _hotkey_carbon
        except Exception as exc:
            logger.warning("Carbon hotkey backend unavailable, using pynput: %s", exc, exc_info=True)
            return False

        if not _hotkey_carbon.is_available():
            logger.warning("Carbon hotkey backend not available, using pynput")
            return False

        if self._carbon_registrar is None:
            self._carbon_registrar = _hotkey_carbon.CarbonHotkeyRegistrar(
                on_action=self.trigger_action
            )
        if not self.capture_suspended:
            all_hotkeys = self._all_hotkeys()
            self._carbon_registrar.register_hotkeys(all_hotkeys)
            self._last_registered_hotkeys = dict(all_hotkeys)
        logger.info("Carbon global hotkeys registered (no Accessibility required)")
        return True

    def _sync_mouse_listener(self) -> None:
        """Run pynput's mouse listener only while hotkeys are enabled and X11 has a side button bound."""
        wanted = (
            self.hotkeys_enabled
            and self._listener is not None
            and not self.capture_suspended
            and mouse_shortcuts_supported()
            and any(
                is_mouse_key(parse_hotkey(hotkey)[1])
                for hotkey in self._all_hotkeys().values() if hotkey
            )
        )
        if wanted and self._mouse_listener is None:
            try:
                listener = _mouse_listener_class()(on_click=self._on_click)
                _start_listener(listener)
            except Exception as exc:
                logger.warning("Mouse button shortcuts unavailable: %s", exc, exc_info=True)
                return
            self._mouse_listener = listener
            logger.info("Mouse button listener started")
        elif not wanted and self._mouse_listener is not None:
            self._stop_mouse_listener()

    def _stop_mouse_listener(self) -> None:
        listener, self._mouse_listener = self._mouse_listener, None
        if listener is None:
            return
        try:
            listener.stop()
        except Exception as e:
            logger.error("Error stopping the mouse listener: %s", e, exc_info=True)

    def _on_click(self, _x, _y, button, pressed) -> None:
        name = _X11_MOUSE_BUTTONS.get(getattr(button, "name", ""))
        if name is None:
            return
        modifiers = frozenset(self._pressed_modifiers)
        if pressed:
            self.handle_hotkey_press(modifiers, name, source="global")
        else:
            self.handle_hotkey_release(modifiers, name, source="global")

    def _on_press(self, key) -> None:
        modifier = modifier_of(key)
        if modifier is not None:
            self._pressed_modifiers.add(modifier)
            return

        name = key_to_name(key)
        if name is None:
            return

        # Ignore auto-repeat: only act on the initial press of a main key.
        if name in self._pressed_main_keys:
            return
        self._pressed_main_keys.add(name)

        active_modifiers = frozenset(self._pressed_modifiers)
        self.handle_hotkey_press(active_modifiers, name, source="global")

    def handle_hotkey_press(
        self,
        active_modifiers: frozenset,
        main_key: str,
        source: str = "global",
    ) -> bool:
        """Dispatch a normalized press and return whether a hotkey matched."""
        if not self.hotkeys_enabled or self.capture_suspended:
            return False

        def matches(hotkey: Optional[str]) -> bool:
            return self._matches_hotkey(active_modifiers, main_key, hotkey)

        # Enable/disable toggle works even while the program is disabled.
        if matches(self.hotkeys.get("enable_disable")):
            action = "enable_disable"
        elif not self.program_enabled:
            return False
        elif matches(self.hotkeys.get("record_toggle")):
            action = "record_toggle"
            if self.record_mode == RecordingTriggerMode.PUSH_HOLD:
                self._record_key_held = True
        elif matches(self.hotkeys.get("command_mode")):
            action = "command_mode"
        else:
            action = next(
                (name for name, _ in PRESS_ACTIONS if matches(self.hotkeys.get(name))),
                None,
            ) or next(
                (
                    f"{namespace}:{item_id}"
                    for namespace, hotkeys in tuple(self._dynamic_hotkeys.items())
                    for item_id, hotkey in hotkeys.items()
                    if matches(hotkey)
                ),
                None,
            )
            if action is None:
                return False
        logger.debug("%s hotkey matched from %s", action, source)
        self.trigger_action(action, source=source)
        return True

    def handle_hotkey_release(
        self,
        active_modifiers: frozenset,
        main_key: str,
        source: str = "qt",
    ) -> bool:
        """Dispatch the release of a held shortcut; return whether one matched.

        Entry point for sources that see individual key events. Modifiers are
        ignored on purpose: the user may release them before the main key.
        """
        released = False
        for namespace, held in tuple(self._dynamic_held.items()):
            for item_id, hotkey in tuple(held.items()):
                if parse_hotkey(hotkey)[1] == main_key:
                    self.trigger_action(f"{namespace}:{item_id}", released=True, source=source)
                    released = True

        if self._command_key_held and parse_hotkey(
            self.hotkeys.get("command_mode") or ""
        )[1] == main_key:
            self.trigger_action("command_mode", released=True, source=source)
            released = True

        if self._record_key_held and parse_hotkey(
            self.hotkeys.get("record_toggle") or ""
        )[1] == main_key:
            logger.debug(f"Record hotkey released from {source}")
            self._record_key_held = False
            self.trigger_action("record_release", source=source)
            released = True
        return released

    def trigger_action(self, action: str, released: bool = False, source: str = "global") -> None:
        """Apply enable/debounce gating and invoke the callback for an action.

        Shared dispatch for every input source: the Carbon registrar (macOS),
        the pynput global listener (Linux), the Hyprland D-Bus bridge and the
        Qt focused-window fallback ("qt"). Record and Command Mode callbacks
        get this call's ``time.monotonic()`` and must only enqueue it.
        ``released`` routes Carbon's and Hyprland's key-up events, which only
        hold actions act on.
        """
        if not self.hotkeys_enabled or self.capture_suspended:
            return
        at = time.monotonic()
        namespace, separator, item_id = action.partition(":")
        dynamic = bool(separator) and namespace in self._dynamic_held
        if released:
            action = self._released_action(action, dynamic, namespace, item_id)
            if action is None:
                return

        if (
            action == "record_toggle"
            and self.record_mode == RecordingTriggerMode.PUSH_HOLD
        ):
            # Carbon delivers presses straight here (macOS has no per-key
            # events for registered hotkeys), so the mode must route the
            # toggle action to push-and-hold press dispatch.
            action = "record_press"

        if action == "enable_disable":
            # Works even while the program is disabled.
            if self._should_accept_action("enable_disable", source):
                self._toggle_program_enabled()
            return

        # Releases skip the program_enabled gate so a recording cannot be
        # stranded by disabling hotkeys mid-hold.
        if action in ("record_release", "command_release"):
            self._dispatch_release(action, at, source)
            return

        if not self.program_enabled:
            return
        self._dispatch_press(action, at, source, dynamic)

    def _released_action(
        self, action: str, dynamic: bool, namespace: str, item_id: str
    ) -> Optional[str]:
        """The action a key-up dispatches, or None; a dynamic hold just ends."""
        if dynamic:
            self._dynamic_held[namespace].pop(item_id, None)
            return None
        return _RELEASE_ACTIONS.get(action)

    def _dispatch_release(self, action: str, at: float, source: str) -> None:
        if action == "record_release":
            if self._should_accept_action("record_release", source) and self.on_record_release:
                self.on_record_release(at)
            return
        if self._command_key_held:
            self._command_key_held = False
            if self.on_command_release:
                self.on_command_release(at)

    def _dispatch_press(self, action: str, at: float, source: str, dynamic: bool) -> None:
        if action == "record_toggle":
            if (
                self._should_trigger_record_toggle()
                and self._should_accept_action("record_toggle", source)
                and self.on_record_toggle
            ):
                _spawn(self.on_record_toggle)
        elif action == "record_press":
            if self._should_accept_action("record_press", source) and self.on_record_press:
                self.on_record_press(at)
        elif action == "command_mode":
            self._press_command_mode(at, source)
        elif dynamic:
            self._press_dynamic(action, source)
        elif action in _PRESS_CALLBACKS:
            callback = getattr(self, _PRESS_CALLBACKS[action])
            if callback and self._should_accept_action(action, source):
                _spawn(callback)

    def _press_command_mode(self, at: float, source: str) -> None:
        if not self._command_key_held and self._should_accept_action("command_press", source):
            self._command_key_held = True
            if self.on_command_press:
                self.on_command_press(at)

    def _press_dynamic(self, action: str, source: str) -> None:
        namespace, _separator, item_id = action.partition(":")
        hotkey = self._dynamic_hotkeys.get(namespace, {}).get(item_id)
        held = self._dynamic_held[namespace]
        if hotkey and item_id not in held:
            held[item_id] = hotkey
            callback = self._dynamic_callbacks.get(namespace)
            if callback and self._should_accept_action(action, source):
                _spawn(callback, item_id)

    def _all_hotkeys(self) -> dict:
        return {
            **self.hotkeys,
            **{
                f"{namespace}:{item_id}": hotkey
                for namespace, hotkeys in self._dynamic_hotkeys.items()
                for item_id, hotkey in hotkeys.items()
            },
        }

    def _register_carbon_hotkeys(self, *, force: bool = False) -> None:
        """Register the shortcuts with the OS: Carbon on macOS, X11 grabs on Linux."""
        if not self.hotkeys_enabled or self.capture_suspended:
            return
        if self._carbon_registrar is None and self._x11_grabber is None:
            return
        all_hotkeys = self._all_hotkeys()
        if not force and all_hotkeys == getattr(self, "_last_registered_hotkeys", None):
            return
        if self._carbon_registrar is not None:
            self._carbon_registrar.register_hotkeys(all_hotkeys)
        if self._x11_grabber is not None:
            self._x11_grabber.register_hotkeys(all_hotkeys)
        self._last_registered_hotkeys = dict(all_hotkeys)

    def _sync_backend_for_hotkeys(self) -> None:
        """Install, update, or tear down OS hooks to match ``hook_wanted()``."""
        if not self.hook_wanted():
            self.cleanup()
            self.backend_available = False
            self.backend_name = "disabled" if not self.hotkeys_enabled else "idle"
            self.backend_error = ""
            return
        if not getattr(self, "backend_available", False) and not is_wayland_session():
            if self._carbon_registrar is None and self._x11_grabber is None and self._listener is None:
                self._setup_keyboard_hook()
                return
            if self._carbon_registrar is not None:
                self._register_carbon_hotkeys()
                self.backend_available = True
                self.backend_name = "carbon"
                self.backend_error = ""
                return
        self._register_carbon_hotkeys()
        self._sync_mouse_listener()

    def set_dynamic_hotkeys(
        self, namespace: str, hotkeys: Dict[str, str], callback: Callable[[str], None]
    ) -> None:
        """Replace one runtime family of shortcuts; ``callback(id)`` fires per press.

        Args:
            namespace: One of DYNAMIC_NAMESPACES ("profile", "transform").
        """
        if namespace not in self._dynamic_held:
            raise ValueError(f"Unknown shortcut family: {namespace}")
        self._dynamic_callbacks[namespace] = callback
        self._dynamic_hotkeys[namespace] = dict(hotkeys)
        self._sync_backend_for_hotkeys()

    def set_profile_hotkeys(self, hotkeys: Dict[str, str], callback: Callable) -> None:
        self.set_dynamic_hotkeys("profile", hotkeys, callback)

    def set_hotkeys_enabled(self, enabled: bool) -> None:
        """Enable or disable all global shortcuts, installing or removing OS hooks."""
        enabled = bool(enabled)
        if enabled == self.hotkeys_enabled:
            return
        self.hotkeys_enabled = enabled
        self._pressed_main_keys.clear()
        self._pressed_modifiers.clear()
        self._forget_held_keys()
        if self.hook_wanted():
            self._setup_keyboard_hook()
        else:
            self.cleanup()
            self.backend_available = False
            self.backend_name = "disabled" if not self.hotkeys_enabled else "idle"
            self.backend_error = ""
        logger.info("Global hotkeys %s", "enabled" if enabled else "disabled")

    def set_capture_suspended(self, suspended: bool) -> None:
        self.capture_suspended = suspended
        self._pressed_main_keys.clear()
        self._pressed_modifiers.clear()
        self._forget_held_keys()
        if self._carbon_registrar is not None:
            if suspended or not self.hotkeys_enabled:
                self._carbon_registrar.unregister_all()
                self._last_registered_hotkeys = None
            else:
                all_hotkeys = self._all_hotkeys()
                self._carbon_registrar.register_hotkeys(all_hotkeys)
                self._last_registered_hotkeys = dict(all_hotkeys)
        if self._x11_grabber is not None:
            # A shortcut field must receive the keys the user presses.
            if suspended or not self.hotkeys_enabled:
                self._x11_grabber.unregister_all()
                self._last_registered_hotkeys = None
            else:
                all_hotkeys = self._all_hotkeys()
                self._x11_grabber.register_hotkeys(all_hotkeys)
                self._last_registered_hotkeys = dict(all_hotkeys)
        self._sync_mouse_listener()

    def _on_release(self, key) -> None:
        modifier = modifier_of(key)
        if modifier is not None:
            self._pressed_modifiers.discard(modifier)
            return

        name = key_to_name(key)
        if name is not None:
            self._pressed_main_keys.discard(name)
            self.handle_hotkey_release(
                frozenset(self._pressed_modifiers), name, source="global"
            )

    def set_record_mode(self, mode: str) -> None:
        """Switch the record hotkey between toggle and push-and-hold."""
        self.record_mode = mode
        self._record_key_held = False

    def _toggle_program_enabled(self):
        self.program_enabled = not self.program_enabled

        self._debouncer.reset()

        notify_stt_toggle(
            self.program_enabled, self.on_status_update_auto_hide, self.on_status_update
        )

    def _should_trigger_record_toggle(self) -> bool:
        return self._debouncer.should_trigger()

    def _should_accept_action(self, action: str, source: str = "global") -> bool:
        """Drop the same event seen by a second source, such as Qt and pynput.

        A repeat from the same source is a real second press (a hands-free
        double tap), so it always counts.
        """
        current_time = time.monotonic()
        last = self._last_action_times.get(action)
        if last is not None and last[1] != source and current_time - last[0] < 0.2:
            return False
        self._last_action_times[action] = (current_time, source)
        return True

    def _matches_hotkey(self, active_modifiers: frozenset, main_key: str, hotkey_string: Optional[str]) -> bool:
        if not hotkey_string:
            return False

        required_modifiers, expected_key = parse_hotkey(hotkey_string)
        if expected_key is None:
            return False

        if main_key != expected_key:
            return False

        # Exact modifier match: required set must equal the active set.
        return active_modifiers == required_modifiers

    def rehook(self):
        """Re-register the keyboard listener after sleep/resume or degradation.

        Preserves all state (hotkeys, callbacks, enabled status).
        """
        logger.info("Re-registering keyboard hook...")
        try:
            self.cleanup()
        except Exception as e:
            logger.warning("Error during rehook cleanup: %s", e, exc_info=True)
        try:
            self._setup_keyboard_hook()
            if self.backend_available:
                logger.info("Keyboard hook re-registered successfully")
            elif self.hook_wanted():
                logger.warning(
                    "Keyboard hook remains unavailable: %s", self.backend_error
                )
        except Exception as e:
            logger.error("Failed to re-register keyboard hook: %s", e, exc_info=True)

    def update_hotkeys(self, new_hotkeys: Dict[str, str]):
        """Replace configured hotkeys and update OS registrations."""
        self.hotkeys.update(new_hotkeys)
        # Carbon hotkeys are registered with the OS, not matched live, so the
        # new combos must be re-registered. (pynput matches self.hotkeys live.)
        self._sync_backend_for_hotkeys()
        logger.info("Hotkeys updated successfully")

    def cleanup(self):
        """Stop global hotkey detection (Carbon unregister and/or pynput stop)."""
        self._last_registered_hotkeys = None
        if self._carbon_registrar is not None:
            try:
                self._carbon_registrar.unregister_all()
            except Exception as e:
                logger.error("Error unregistering Carbon hotkeys: %s", e, exc_info=True)

        grabber, self._x11_grabber = self._x11_grabber, None
        if grabber is not None:
            try:
                grabber.close()
            except Exception as e:
                logger.error("Error releasing X11 shortcut grabs: %s", e, exc_info=True)

        self._stop_mouse_listener()
        listener = self._listener
        self._listener = None
        self._pressed_modifiers.clear()
        self._pressed_main_keys.clear()
        if listener is None:
            return
        try:
            listener.stop()
        except Exception as e:
            logger.error("Error cleaning up keyboard listener: %s", e, exc_info=True)

    def set_callbacks(self,
                     on_record_toggle: Callable = None,
                     on_record_press: Callable = None,
                     on_record_release: Callable = None,
                     on_cancel: Callable = None,
                     on_minimize_tray: Callable = None,
                     on_meeting_toggle: Callable = None,
                     on_status_update: Callable = None,
                     on_status_update_auto_hide: Callable = None,
                     on_command_press: Callable = None,
                     on_command_release: Callable = None,
                     on_scratchpad_toggle: Callable = None,
                     on_cycle_language: Callable = None,
                     on_paste_last_original: Callable = None,
                     on_route_record: Callable = None,
                     on_walkthrough: Callable = None,
                     on_screenshot: Callable = None,
                     on_paste_walkthrough: Callable = None):
        """Set callbacks invoked by hotkey events.

        ``on_record_press``/``on_record_release`` and the command pair get the
        event's ``time.monotonic()`` on the delivering thread, so they must
        only hand the event on. The rest run on a new thread per press.
        """
        self.on_record_toggle = on_record_toggle
        self.on_record_press = on_record_press
        self.on_record_release = on_record_release
        self.on_command_press = on_command_press
        self.on_command_release = on_command_release
        self.on_cancel = on_cancel
        self.on_minimize_tray = on_minimize_tray
        self.on_meeting_toggle = on_meeting_toggle
        self.on_scratchpad_toggle = on_scratchpad_toggle
        self.on_cycle_language = on_cycle_language
        self.on_paste_last_original = on_paste_last_original
        self.on_route_record = on_route_record
        self.on_walkthrough = on_walkthrough
        self.on_screenshot = on_screenshot
        self.on_paste_walkthrough = on_paste_walkthrough
        self.on_status_update = on_status_update
        self.on_status_update_auto_hide = on_status_update_auto_hide
