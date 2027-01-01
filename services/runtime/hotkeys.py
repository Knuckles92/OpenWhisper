"""Hotkey setup and watchdog behavior for the application controller."""

from __future__ import annotations

import itertools
import logging
import sys
import time
from typing import Dict, Optional

from PyQt6.QtCore import QObject, QTimer, Qt, pyqtSignal

from config import config
from services.input import accessibility_grant, synthetic_keys
from services.cleanup import text_transforms
from services.input._hotkey_common import OrderedDispatcher
from services.input.hotkey_manager import HotkeyManager, USE_PYNPUT_BACKEND
from services.cleanup.cleanup_profiles import load_cleanup_profiles
from services.actions.model import load_actions
from services.input.hotkey_conflicts import ACTION, PROFILE, TRANSFORM, hotkey_conflict
from services.settings import (
    RecordingTriggerMode,
    SettingsKey,
    resolve_recording_hands_free_latch,
    resolve_recording_trigger_mode,
    settings_manager,
)
from services.runtime.overlay_state import OverlayState
from services.runtime.protocols import HotkeyHost
from services.runtime.state import HotkeyWatchdogStateLike, resolve_watchdog_state

logger = logging.getLogger(__name__)

#: Set to True on a top-level window (the Scratchpad) to give it the same
#: focused-window shortcuts as the main window.
HOTKEY_WINDOW_PROPERTY = "openwhisperHotkeyWindow"

KEYS_STILL_HELD = "Didn't paste the original: the shortcut keys were still held"


def is_hotkey_window(window, main_window) -> bool:
    return window is not None and (
        window is main_window or window.property(HOTKEY_WINDOW_PROPERTY) is True
    )


# Push-and-hold states. HOLDING: our press started a recording. TAP_PENDING: a
# short tap ended and a second press within RECORD_LATCH_WINDOW_MS latches the
# recording; otherwise it cancels. LATCHED: hands-free until the next press.
_IDLE = "idle"
_HOLDING = "holding"
_TAP_PENDING = "tap_pending"
_LATCHED = "latched"


# The Qt focus-window hotkey fallback is only needed for the pynput backend
# (macOS/Linux), which cannot suppress global keys. On Windows the keyboard
# backend swallows hotkeys globally, so none of this machinery is imported or
# defined there.
if USE_PYNPUT_BACKEND:
    from PyQt6.QtCore import QEvent
    from PyQt6.QtWidgets import QApplication

    from services.input.hotkey_manager import (
        is_accessibility_trusted,
    )

    _MAC_NATIVE_SHIFT = 1 << 17
    _MAC_NATIVE_CTRL = 1 << 18
    _MAC_NATIVE_ALT = 1 << 19
    _MAC_NATIVE_CMD = 1 << 20

    def _qt_key_value(key) -> int:
        return key.value if hasattr(key, "value") else int(key)

    _QT_MAIN_KEY_NAMES = {
        _qt_key_value(Qt.Key.Key_Space): "space",
        _qt_key_value(Qt.Key.Key_Escape): "esc",
        _qt_key_value(Qt.Key.Key_Return): "enter",
        _qt_key_value(Qt.Key.Key_Enter): "enter",
        _qt_key_value(Qt.Key.Key_Tab): "tab",
        _qt_key_value(Qt.Key.Key_Backtab): "tab",
        _qt_key_value(Qt.Key.Key_Backspace): "backspace",
        _qt_key_value(Qt.Key.Key_Delete): "delete",
        _qt_key_value(Qt.Key.Key_Insert): "insert",
        _qt_key_value(Qt.Key.Key_Home): "home",
        _qt_key_value(Qt.Key.Key_End): "end",
        _qt_key_value(Qt.Key.Key_PageUp): "page_up",
        _qt_key_value(Qt.Key.Key_PageDown): "page_down",
        _qt_key_value(Qt.Key.Key_Left): "left",
        _qt_key_value(Qt.Key.Key_Right): "right",
        _qt_key_value(Qt.Key.Key_Up): "up",
        _qt_key_value(Qt.Key.Key_Down): "down",
    }

    _QT_MODIFIER_KEYS = {
        _qt_key_value(Qt.Key.Key_Control),
        _qt_key_value(Qt.Key.Key_Meta),
        _qt_key_value(Qt.Key.Key_Alt),
        _qt_key_value(Qt.Key.Key_Shift),
    }

    #: Modifier bits and the hotkey name each one means.
    _MAC_NATIVE_MODIFIER_NAMES = (
        (_MAC_NATIVE_CMD, "cmd"),
        (_MAC_NATIVE_CTRL, "ctrl"),
        (_MAC_NATIVE_ALT, "alt"),
        (_MAC_NATIVE_SHIFT, "shift"),
    )
    _QT_MODIFIER_NAMES = (
        (Qt.KeyboardModifier.MetaModifier, "cmd"),
        (Qt.KeyboardModifier.ControlModifier, "ctrl"),
        (Qt.KeyboardModifier.AltModifier, "alt"),
        (Qt.KeyboardModifier.ShiftModifier, "shift"),
    )

    def _qt_event_modifiers(event) -> frozenset:
        if sys.platform == "darwin" and hasattr(event, "nativeModifiers"):
            native_modifiers = int(event.nativeModifiers())
            if native_modifiers:
                return frozenset(
                    name for bit, name in _MAC_NATIVE_MODIFIER_NAMES if native_modifiers & bit
                )

        qt_modifiers = event.modifiers()
        return frozenset(name for flag, name in _QT_MODIFIER_NAMES if qt_modifiers & flag)

    def _qt_event_key_name(event) -> Optional[str]:
        key = int(event.key())
        if key in _QT_MODIFIER_KEYS:
            return None

        if sys.platform.startswith("linux") and event.modifiers() & Qt.KeyboardModifier.KeypadModifier:
            name = _QT_MAIN_KEY_NAMES.get(key)
            if name is None and 33 <= key <= 126:
                name = chr(key).lower()
            if name is not None:
                return f"kp {name}"

        mapped_name = _QT_MAIN_KEY_NAMES.get(key)
        if mapped_name:
            return mapped_name

        if _qt_key_value(Qt.Key.Key_A) <= key <= _qt_key_value(Qt.Key.Key_Z):
            return chr(ord("a") + key - _qt_key_value(Qt.Key.Key_A))

        if _qt_key_value(Qt.Key.Key_0) <= key <= _qt_key_value(Qt.Key.Key_9):
            return chr(ord("0") + key - _qt_key_value(Qt.Key.Key_0))

        if _qt_key_value(Qt.Key.Key_F1) <= key <= _qt_key_value(Qt.Key.Key_F24):
            return f"f{key - _qt_key_value(Qt.Key.Key_F1) + 1}"

        text = event.text()
        if text and not text.isspace():
            return text.lower()

        return None

    class ActiveWindowHotkeyFilter(QObject):
        """Qt fallback for hotkeys while the OpenWhisper window is focused."""

        def __init__(self, controller: HotkeyHost):
            super().__init__()
            self.controller = controller

        def eventFilter(self, obj, event):
            is_press = event.type() == QEvent.Type.KeyPress
            is_release = event.type() == QEvent.Type.KeyRelease
            if not is_press and not is_release:
                return False
            if event.isAutoRepeat() or not self._hotkey_window_is_active():
                return False

            hotkey_manager = self.controller.hotkey_manager
            if hotkey_manager is None or not getattr(hotkey_manager, "hotkeys_enabled", True):
                return False

            main_key = _qt_event_key_name(event)
            if main_key is None:
                return False

            if is_release:
                handled = hotkey_manager.handle_hotkey_release(
                    _qt_event_modifiers(event),
                    main_key,
                    source="qt",
                )
            else:
                handled = hotkey_manager.handle_hotkey_press(
                    _qt_event_modifiers(event),
                    main_key,
                    source="qt",
                )
            if handled:
                event.accept()
            return handled

        def _hotkey_window_is_active(self) -> bool:
            app = QApplication.instance()
            if app is None:
                return False
            return is_hotkey_window(
                app.activeWindow(), self.controller.ui_controller.main_window
            )


class HotkeyRuntime(QObject):
    """Owns hotkey configuration and keyboard hook lifecycle."""

    # Shortcut actions, emitted from the hotkey dispatcher thread and handled
    # on the Qt thread; this object is created there. A transform shortcut
    # carries the transform's id.
    transform_requested = pyqtSignal(str)
    scratchpad_toggle_requested = pyqtSignal()
    cycle_language_requested = pyqtSignal()
    paste_last_original_requested = pyqtSignal()
    walkthrough_requested = pyqtSignal()
    screenshot_requested = pyqtSignal()
    paste_walkthrough_requested = pyqtSignal(object)
    profile_record_requested = pyqtSignal(str)
    # An action's shortcut, emitted from the hotkey dispatcher thread with
    # the action's id (docs/design/automation/design.md).
    action_record_requested = pyqtSignal(str)
    # A push-and-hold recording latched into, or left, hands-free.
    hands_free_changed = pyqtSignal(bool)
    stt_state_changed = pyqtSignal(bool)

    def __init__(
        self,
        controller: HotkeyHost,
        watchdog_state: Optional[HotkeyWatchdogStateLike] = None,
    ):
        super().__init__()
        self.controller = controller
        self._watchdog = resolve_watchdog_state(controller, watchdog_state)
        self._active_window_hotkey_filter: Optional[ActiveWindowHotkeyFilter] = None
        self._omarchy_controls = None
        # Record and Command Mode events run here in hook order, so a release
        # never overtakes its press and the latch sees real timestamps.
        self._dispatcher = OrderedDispatcher("hotkey-dispatch")
        # Push-and-hold bookkeeping, owned by the dispatcher thread; a mode
        # change resets it from the Qt thread.
        self._record_press_monotonic: Optional[float] = None
        self._record_start_accepted = False
        self._hold_state = _IDLE
        self._latch_generation = 0
        self._latch_deadline = 0.0
        # Counts recordings that ended for any reason (stop, cancel, tray,
        # error). A latch belongs to the recording its hold started, so a
        # changed count means that recording is gone.
        self._recording_end_counter = itertools.count(1)
        self._recordings_ended = 0
        self._hold_epoch = 0
        # A periodic refresh that found a shortcut held; the watchdog runs it
        # once the key is up.
        self._refresh_pending = False

    def connect_signals(self) -> None:
        controller = self.controller
        self.profile_record_requested.connect(controller.toggle_profile_recording)
        self.action_record_requested.connect(controller.toggle_action_recording)
        self.transform_requested.connect(controller.command_runtime.run_transform)
        # Late-bound, so a UI without one of these fails only when it fires.
        self.scratchpad_toggle_requested.connect(
            lambda: controller.ui_controller.toggle_scratchpad()
        )
        self.cycle_language_requested.connect(
            lambda: controller.ui_controller.cycle_dictation_language()
        )
        self.paste_last_original_requested.connect(
            lambda: controller.ui_controller.paste_last_original()
        )
        self.walkthrough_requested.connect(lambda: controller.walkthrough_runtime.toggle())
        self.screenshot_requested.connect(lambda: controller.walkthrough_runtime.snap())
        self.paste_walkthrough_requested.connect(controller.ui_controller.paste_latest_walkthrough)
        self.hands_free_changed.connect(
            lambda on: controller.ui_controller.set_hands_free(on)
        )
        self.stt_state_changed.connect(self.on_stt_state_changed)

    def setup_hotkeys(self) -> None:
        logger.info("Setting up hotkeys...")
        # Backfill any newly-introduced default actions (e.g. minimize_tray) over
        # saved settings, so existing users get new hotkeys without reconfiguring.
        # load_hotkey_settings deliberately returns saved data unmerged, so the
        # merge happens here at the point of use.
        hotkeys = {**config.DEFAULT_HOTKEYS, **settings_manager.load_hotkey_settings()}
        hotkeys_enabled = SettingsKey.HOTKEYS_ENABLED.read(
            settings_manager.load_all_settings()
        )
        controller = self.controller
        controller.hotkey_manager = (
            HotkeyManager(hotkeys)
            if hotkeys_enabled
            else HotkeyManager(hotkeys, enabled=False)
        )
        controller.hotkey_manager.set_record_mode(resolve_recording_trigger_mode())
        controller.hotkey_manager.set_callbacks(
            on_record_toggle=controller.toggle_recording,
            on_record_press=self._queue_record_press,
            on_record_release=self._queue_record_release,
            on_command_press=self._queue_command_press,
            on_command_release=self._queue_command_release,
            on_cancel=controller.cancel,
            on_minimize_tray=controller.minimize_to_tray,
            on_meeting_toggle=controller.toggle_meeting_mode,
            on_scratchpad_toggle=self.scratchpad_toggle_requested.emit,
            on_cycle_language=self.cycle_language_requested.emit,
            on_paste_last_original=self._paste_last_original_after_keys_up,
            on_route_record=controller.toggle_route_recording,
            on_walkthrough=self.walkthrough_requested.emit,
            on_screenshot=self.screenshot_requested.emit,
            on_paste_walkthrough=self._paste_walkthrough_after_keys_up,
            on_status_update=controller.update_status_with_auto_hide,
            on_status_update_auto_hide=controller.update_status_with_auto_hide,
        )
        controller.recording_state_changed.connect(self._on_recording_state_changed)
        controller.ui_controller.update_hotkey_display(hotkeys)
        self.refresh_profile_hotkeys()
        self._install_active_window_hotkey_filter()
        self._check_autopaste_permission()
        from services.system.desktop_session import is_wayland_session, use_omarchy_ui

        if is_wayland_session() and use_omarchy_ui():
            from services.system.omarchy_controls import OmarchyControls

            controls = OmarchyControls(controller)
            if controls.start():
                self._omarchy_controls = controls

    def set_recording_trigger_mode(self, mode: str) -> None:
        """Apply a new record hotkey activation mode without re-hooking."""
        if mode not in RecordingTriggerMode.ALL:
            mode = config.RECORDING_TRIGGER_MODE
        logger.info("Recording trigger mode set to %s", mode)
        self._reset_hold()
        if self.controller.hotkey_manager:
            self.controller.hotkey_manager.set_record_mode(mode)
        if mode == RecordingTriggerMode.PUSH_HOLD:
            self.controller.status_update.emit("Push-and-hold recording enabled")
        else:
            self.controller.status_update.emit("Toggle recording enabled")

    def _paste_last_original_after_keys_up(self) -> None:
        """Hand the paste to the Qt thread once the shortcut's modifiers are up.

        Runs on the backend's own thread for this press. The paste keystroke
        does not release keys the user still holds, so Ctrl+Alt+O would reach
        the app as Ctrl+Alt+V (Paste Special, or nothing).
        """
        if not synthetic_keys.wait_for_modifiers_released():
            self.controller.status_update.emit(KEYS_STILL_HELD)
            return
        self.paste_last_original_requested.emit()

    def _paste_walkthrough_after_keys_up(self) -> None:
        from services.focus_context import get_service

        target = get_service().current_identity()
        if not synthetic_keys.wait_for_modifiers_released():
            self.controller.status_update.emit("Walkthrough not pasted: the shortcut keys are still held")
            return
        self.paste_walkthrough_requested.emit(target)

    def _queue_record_press(self, at: float) -> None:
        self._dispatcher.submit(self.record_key_pressed, at)

    def _queue_record_release(self, at: float) -> None:
        self._dispatcher.submit(self.record_key_released, at)

    def _queue_command_press(self, at: float) -> None:
        self._dispatcher.submit(self.controller.command_key_pressed, at)

    def _queue_command_release(self, at: float) -> None:
        self._dispatcher.submit(self.controller.command_key_released, at)

    def _on_recording_state_changed(self, recording: bool) -> None:
        if recording:
            return
        self._recordings_ended = next(self._recording_end_counter)
        if self._hold_state in (_TAP_PENDING, _LATCHED):
            self._dispatcher.submit(self._drop_stale_latch)

    def record_key_pressed(self, at: Optional[float] = None) -> None:
        """Push-and-hold: the record hotkey went down at ``at`` (monotonic).

        Runs on the dispatcher thread; ``at`` defaults to now.
        """
        at = time.monotonic() if at is None else at
        self._expire_tap(at)
        self._drop_stale_latch()
        if self._hold_state == _TAP_PENDING:
            self._latch()
            return
        if self._hold_state == _LATCHED:
            self._reset_hold()
            self.controller.stop_recording()
            return
        if (
            self._hold_state == _HOLDING
            and self._record_start_accepted
            and self._recordings_ended == self._hold_epoch
            and self.controller.recorder.is_recording
        ):
            # This hold's release was lost (a hook refresh forgot the held
            # key), so the press continues the hold and its release stops it.
            return
        self._reset_hold()
        if self.controller.recorder.is_recording:
            # A previous stop's post-roll still owns the recorder; ignore the
            # press rather than surfacing a failed-start status.
            return
        self._record_press_monotonic = at
        self._hold_epoch = self._recordings_ended
        self._record_start_accepted = bool(self.controller.start_recording())
        if self._record_start_accepted:
            self._hold_state = _HOLDING

    def record_key_released(self, at: Optional[float] = None) -> None:
        """Push-and-hold: the record hotkey came up at ``at``; stop, cancel or wait.

        Runs on the dispatcher thread; ``at`` defaults to now.
        """
        at = time.monotonic() if at is None else at
        self._expire_tap(at)
        if self._hold_state in (_TAP_PENDING, _LATCHED):
            return  # the latching press's own release
        press_time = self._record_press_monotonic
        self._record_press_monotonic = None
        self._hold_state = _IDLE
        if not self._record_start_accepted:
            return  # start was refused; its status message already surfaced
        self._record_start_accepted = False
        # The start can return before the stream opens, so wait briefly for
        # is_recording before deciding between stop and cancel.
        deadline = time.monotonic() + 0.5
        while not self.controller.recorder.is_recording and time.monotonic() < deadline:
            time.sleep(0.01)
        # Stop on the overlay may already have ended this hold. Its release
        # must not cancel post-roll or stop a new recording.
        if self._recordings_ended != self._hold_epoch or not self.controller.recorder.is_recording:
            return
        if getattr(self.controller.recorder, "capture_canceled", False) is True:
            # The cancel hotkey already claimed this hold. No audio yet is
            # not a cancel: the first block can arrive after a quick tap.
            return
        held_ms = (at - press_time) * 1000 if press_time else 0
        if held_ms >= config.RECORD_MIN_HOLD_MS:
            self.controller.stop_recording()
        elif not resolve_recording_hands_free_latch():
            self.controller.cancel()
        elif self._recordings_ended == self._hold_epoch:
            self._await_second_tap(at)

    def _await_second_tap(self, released_at: float) -> None:
        self._hold_state = _TAP_PENDING
        self._latch_generation += 1
        self._latch_deadline = released_at + config.RECORD_LATCH_WINDOW_MS / 1000
        self._dispatcher.call_at(
            self._latch_deadline, self._on_tap_deadline, self._latch_generation
        )

    def _on_tap_deadline(self, generation: int) -> None:
        if generation == self._latch_generation and self._hold_state == _TAP_PENDING:
            self._cancel_tap()

    def _expire_tap(self, at: float) -> None:
        """Settle a pending tap whose window closed before an event at ``at``."""
        if self._hold_state == _TAP_PENDING and at > self._latch_deadline:
            self._cancel_tap()

    def _cancel_tap(self) -> None:
        self._reset_hold()
        if self._recordings_ended != self._hold_epoch:
            return  # it already ended another way, maybe into transcription
        recorder = self.controller.recorder
        if recorder.is_recording and getattr(recorder, "capture_canceled", False) is not True:
            self.controller.cancel()

    def _latch(self) -> None:
        from services.input.hotkey_manager import format_hotkey_display

        self._hold_state = _LATCHED
        self._latch_generation += 1
        self._dispatcher.cancel_deadline()
        manager = self.controller.hotkey_manager
        hotkey = manager.hotkeys.get("record_toggle", "") if manager else ""
        self.controller.status_update.emit(
            f"Hands-free · press {format_hotkey_display(hotkey)} to stop"
        )
        self.hands_free_changed.emit(True)

    def _drop_stale_latch(self) -> None:
        if (
            self._hold_state in (_TAP_PENDING, _LATCHED)
            and self._recordings_ended != self._hold_epoch
        ):
            self._reset_hold()

    def _reset_hold(self) -> None:
        was_latched = self._hold_state == _LATCHED
        self._hold_state = _IDLE
        self._latch_generation += 1
        self._record_press_monotonic = None
        self._record_start_accepted = False
        if was_latched:
            self.hands_free_changed.emit(False)

    @staticmethod
    def _auto_paste_enabled() -> bool:
        return SettingsKey.AUTO_PASTE.read(settings_manager.load_all_settings())

    @staticmethod
    def _accessibility_intro_seen() -> bool:
        return SettingsKey.MACOS_ACCESSIBILITY_INTRO_SEEN.read(
            settings_manager.load_all_settings())

    def _check_autopaste_permission(self) -> None:
        """Offer optional setup once, and again when an update took access away."""
        if sys.platform != "darwin" or not USE_PYNPUT_BACKEND:
            return
        trusted = is_accessibility_trusted()
        lost = accessibility_grant.grant_lost(trusted)
        accessibility_grant.remember_grant(trusted)
        if trusted or not self._auto_paste_enabled():
            return
        if self._accessibility_intro_seen() and not lost:
            return
        QTimer.singleShot(0, lambda: self._warn_autopaste_not_trusted(lost))

    def _warn_autopaste_not_trusted(self, lost: bool = False) -> None:
        # Preferences or trust may change before this deferred call runs.
        if is_accessibility_trusted() or not self._auto_paste_enabled():
            return
        if self._accessibility_intro_seen() and not lost:
            return
        self.controller.ui_controller.show_accessibility_setup(lost=lost)

    def update_hotkeys(self, hotkeys: Dict[str, str]) -> None:
        logger.info(f"Updating hotkeys: {hotkeys}")
        if self.controller.hotkey_manager:
            status = "Hotkeys updated"
            try:
                self.controller.hotkey_manager.update_hotkeys(hotkeys)
            except (OSError, RuntimeError):
                logger.exception("Could not activate the updated hotkeys")
                status = "Hotkeys saved. Global shortcuts are waiting for the next hook refresh."
            settings_manager.save_hotkey_settings(hotkeys)
            self.controller.ui_controller.update_hotkey_display(hotkeys)
            self.controller.ui_controller.set_status(status)
            self.refresh_profile_hotkeys()

    def refresh_profile_hotkeys(self) -> None:
        """Register profile, transform and action shortcuts.

        A shortcut that collides with any other binding is skipped rather than
        letting whichever matches first win.
        """
        manager = self.controller.hotkey_manager
        if manager is None:
            return
        settings = settings_manager.load_all_settings()

        def free(hotkey: str, kind: str, item_id: str) -> bool:
            return bool(hotkey) and not hotkey_conflict(
                hotkey, settings, exclude=(kind, item_id), standard_hotkeys=manager.hotkeys
            )

        profiles = {
            p.id: p.hotkey for p in load_cleanup_profiles(settings)
            if free(p.hotkey, PROFILE, p.id)
        }
        try:
            transforms = {
                t.id: t.hotkey for t in text_transforms.load_transforms(settings)
                if free(t.hotkey, TRANSFORM, t.id)
            }
        except Exception:
            logger.exception("Could not load transform shortcuts")
            transforms = {}
        try:
            actions = {
                a.id: a.hotkey for a in load_actions(settings)
                if a.enabled and free(a.hotkey, ACTION, a.id)
            }
        except Exception:
            logger.exception("Could not load action shortcuts")
            actions = {}
        manager.set_dynamic_hotkeys(
            PROFILE, profiles, self.profile_record_requested.emit
        )
        manager.set_dynamic_hotkeys(
            TRANSFORM, transforms, self.transform_requested.emit
        )
        manager.set_dynamic_hotkeys(
            ACTION, actions, self.action_record_requested.emit
        )
        if self._omarchy_controls:
            self._omarchy_controls.refresh()

    def set_capture_suspended(self, suspended: bool) -> None:
        if self.controller.hotkey_manager:
            self.controller.hotkey_manager.set_capture_suspended(suspended)
            if self._omarchy_controls:
                self._omarchy_controls.refresh()

    def setup_hook_watchdog(self) -> None:
        from services.system.desktop_session import is_wayland_session

        if is_wayland_session():
            logger.info("Wayland focused-window shortcuts do not need a hook watchdog")
            return
        self._watchdog.interval_ms = config.HOTKEY_WATCHDOG_INTERVAL_MS
        self._watchdog.sleep_gap_threshold_sec = config.HOTKEY_SLEEP_GAP_THRESHOLD_SEC
        self._watchdog.expected_time = time.monotonic() + (
            self._watchdog.interval_ms / 1000.0
        )
        self._watchdog.last_rehook_time = 0.0

        self._watchdog.timer = QTimer()
        self._watchdog.timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._watchdog.timer.timeout.connect(self.on_watchdog_tick)
        self._watchdog.timer.start(self._watchdog.interval_ms)

        self._watchdog.periodic_refresh_interval_ms = config.HOTKEY_HOOK_REFRESH_INTERVAL_MS
        self._watchdog.periodic_refresh_timer = QTimer()
        self._watchdog.periodic_refresh_timer.setTimerType(Qt.TimerType.VeryCoarseTimer)
        self._watchdog.periodic_refresh_timer.timeout.connect(
            self.on_periodic_hook_refresh
        )
        self._watchdog.periodic_refresh_timer.start(
            self._watchdog.periodic_refresh_interval_ms
        )

        logger.info(
            "Hook watchdog started: sleep detection every %dms, periodic refresh every %dms",
            config.HOTKEY_WATCHDOG_INTERVAL_MS,
            config.HOTKEY_HOOK_REFRESH_INTERVAL_MS,
        )

    def _install_active_window_hotkey_filter(self) -> None:
        """Install focused-window hotkey handling as a fallback to global hooks.

        Only needed for the pynput backend (macOS/Linux), which cannot suppress
        keys. On Windows the keyboard backend already swallows hotkeys globally
        and its HotkeyManager has no ``handle_hotkey_press`` method.
        """
        if not USE_PYNPUT_BACKEND:
            return

        app = QApplication.instance()
        if app is None:
            logger.warning("Could not install active-window hotkey filter: no QApplication")
            return

        if self._active_window_hotkey_filter is None:
            self._active_window_hotkey_filter = ActiveWindowHotkeyFilter(self.controller)
            app.installEventFilter(self._active_window_hotkey_filter)
            logger.info("Active-window hotkey filter installed")

    def cleanup(self) -> None:
        self._dispatcher.stop()
        if self._omarchy_controls:
            self._omarchy_controls.close()
            self._omarchy_controls = None
        if self._active_window_hotkey_filter is None:
            return

        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self._active_window_hotkey_filter)
        self._active_window_hotkey_filter = None

    def set_hotkeys_enabled(self, enabled: bool) -> None:
        """Enable or disable all global shortcuts and update hooks and UI hints."""
        enabled = bool(enabled)
        logger.info("Global hotkeys %s", "enabled" if enabled else "disabled")
        self._reset_hold()
        self._refresh_pending = False
        manager = self.controller.hotkey_manager
        if manager is not None:
            try:
                manager.set_hotkeys_enabled(enabled)
            except (OSError, RuntimeError):
                logger.exception("Could not update global hotkey hook state")
            hotkeys = dict(manager.hotkeys)
        else:
            hotkeys = {**config.DEFAULT_HOTKEYS, **settings_manager.load_hotkey_settings()}
        self.controller.ui_controller.update_hotkey_display(hotkeys)
        if enabled:
            self.refresh_profile_hotkeys()
            self.controller.ui_controller.set_status("Global hotkeys enabled")
        else:
            if self._omarchy_controls:
                self._omarchy_controls.refresh()
            self.controller.ui_controller.set_status("Global hotkeys disabled")

    def _hooks_wanted(self) -> bool:
        manager = self.controller.hotkey_manager
        if manager is None:
            return False
        wanted = getattr(manager, "hook_wanted", None)
        if wanted is not None:
            return bool(wanted())
        return bool(getattr(manager, "hotkeys_enabled", True))

    def on_watchdog_tick(self) -> None:
        now = time.monotonic()
        gap = now - self._watchdog.expected_time
        self._watchdog.expected_time = now + (
            self._watchdog.interval_ms / 1000.0
        )
        if not self._hooks_wanted():
            self._refresh_pending = False
            return

        if gap > self._watchdog.sleep_gap_threshold_sec:
            logger.warning(
                f"Sleep/resume detected: time gap of {gap:.1f}s. "
                "Re-registering keyboard hook."
            )
            self.rehook_keyboard()
            return
        hook_active = getattr(self.controller.hotkey_manager, "hook_active", None)
        if hook_active is not None and not hook_active():
            logger.warning("Keyboard hook is not running; attempting to reinstall.")
            self.rehook_keyboard()
        elif self._refresh_pending:
            self.on_periodic_hook_refresh()

    def on_periodic_hook_refresh(self) -> None:
        if not self._hooks_wanted():
            self._refresh_pending = False
            return
        now = time.monotonic()
        if now - self._watchdog.last_rehook_time < 60.0:
            self._refresh_pending = False
            return
        # A rehook forgets held keys, so refreshing in the middle of a
        # push-and-hold would drop its release and leave the recording running.
        hold_active = getattr(self.controller.hotkey_manager, "keyboard_hold_active", None)
        if hold_active is not None and hold_active():
            if not self._refresh_pending:
                logger.info("Keyboard hook refresh waits for the held shortcut")
            self._refresh_pending = True
            return

        self._refresh_pending = False
        logger.info("Periodic keyboard hook refresh")
        self.rehook_keyboard()

    def rehook_keyboard(self) -> None:
        from services.system.desktop_session import is_wayland_session

        if is_wayland_session() or not self._hooks_wanted():
            return
        if self.controller.hotkey_manager:
            try:
                self.controller.hotkey_manager.rehook()
                self._watchdog.last_rehook_time = time.monotonic()
                self._watchdog.expected_time = time.monotonic() + (
                    self._watchdog.interval_ms / 1000.0
                )
            except Exception as exc:
                logger.error(f"Failed to re-register keyboard hook: {exc}", exc_info=True)

    def on_stt_state_changed(self, enabled: bool) -> None:
        state = OverlayState.STT_ENABLED if enabled else OverlayState.STT_DISABLED
        self.controller.overlay_state_update.emit(state)

    def update_status_with_auto_hide(self, status: str) -> None:
        """Emit a thread-safe status update and optional STT state change."""
        self.controller.status_update.emit(status)

        if status == "STT Enabled":
            self.stt_state_changed.emit(True)
        elif status == "STT Disabled":
            self.stt_state_changed.emit(False)
