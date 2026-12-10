"""Tests for per-shortcut disabling and the global hotkeys master toggle (#197)."""

from __future__ import annotations

import ctypes
import os
import tempfile
import time
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, Qt
from PyQt6.QtGui import QKeyEvent

from services.input import _hotkey_pynput
from services.input import _keyboard_hook_win as native_win
from services.input.hotkey_manager import USE_PYNPUT_BACKEND, format_hotkey_display
from services.runtime.hotkeys import HotkeyRuntime
from services.settings import SettingsKey, SettingsManager
from tests.test_keyboard_hook_win import User32
from tests.test_push_hold_recording import _key_event, _load_windows_backend
from ui_qt.dialogs import settings_dialog as settings_dialog_module
from ui_qt.dialogs import settings_downloads as downloads_module
from ui_qt.dialogs import settings_models as models_module
from ui_qt.dialogs.settings_dialog import HOTKEYS, WALKTHROUGHS


@pytest.fixture
def make_dialog():
    stacks = []
    temp = tempfile.TemporaryDirectory()

    def build(values=None):
        store = SettingsManager(os.path.join(temp.name, f"settings{len(stacks)}.json"))
        store.save_all_settings({**(values or {})})
        stack = ExitStack()
        for module in (settings_dialog_module, models_module, downloads_module):
            stack.enter_context(patch.object(module, "settings_manager", store))
        stack.enter_context(patch.object(settings_dialog_module.history_manager, "set_retention"))
        for module in (models_module, downloads_module):
            stack.enter_context(patch.object(module, "scan_cached_models", return_value={}))
        stack.enter_context(patch("services.local_asr.cache.inventory", return_value={}))
        stack.enter_context(
            patch.object(settings_dialog_module, "is_native_wayland_session", return_value=False)
        )
        stacks.append(stack)
        dialog = settings_dialog_module.SettingsDialog(background_cache_scan=False)
        dialog.select_destination(HOTKEYS)
        return dialog, store

    yield build
    for stack in reversed(stacks):
        stack.close()
    temp.cleanup()


def test_all_standard_hotkeys_can_be_cleared_individually_and_persist(make_dialog):
    dialog, store = make_dialog()
    try:
        previously_required = ("record_toggle", "cancel", "enable_disable", "minimize_tray")
        for key in previously_required:
            assert dialog.hotkey_inputs[key].property("optional") is True
            assert dialog.hotkey_clear_buttons[key].isEnabled()

            dialog.hotkey_clear_buttons[key].click()

            assert store.load_hotkey_settings()[key] == ""
            assert dialog.hotkey_inputs[key].text() == ""
            assert dialog.hotkey_inputs[key].placeholderText() == "Off — click to set"
            assert dialog.hotkey_inputs[key].property("empty") is True
            assert not dialog.hotkey_clear_buttons[key].isEnabled()

        assert dialog.rail.value(HOTKEYS) == "Not set"
        assert "Off" in dialog.home.shortcut_description.text()

        # Reopening Settings keeps every cleared shortcut off instead of restoring defaults.
        dialog.refresh()
        for key in previously_required:
            assert dialog.current_hotkeys[key] == ""
            assert dialog.hotkey_inputs[key].text() == ""
    finally:
        dialog.close()


def test_global_hotkeys_toggle_disables_ui_preserves_bindings_and_notifies(make_dialog):
    dialog, store = make_dialog()
    toggled = []
    dialog.on_hotkeys_enabled_changed = toggled.append
    try:
        dialog.ensure_page(WALKTHROUGHS)
        original_record = dialog.current_hotkeys["record_toggle"]
        assert dialog.hotkeys_enabled_check.isChecked()
        assert dialog.hotkeys_disabled_banner.isHidden()
        assert not dialog._hotkey_instruction_card.isHidden()
        assert dialog.hotkeys_sections.isEnabled()
        assert dialog.rail.value(HOTKEYS) == format_hotkey_display(original_record)

        # Turn all global hotkeys off.
        dialog.hotkeys_enabled_check.setChecked(False)

        assert toggled == [False]
        assert store.get(SettingsKey.HOTKEYS_ENABLED) is False
        assert dialog.current_hotkeys["record_toggle"] == original_record
        assert not dialog.hotkeys_disabled_banner.isHidden()
        assert dialog._hotkey_instruction_card.isHidden()
        assert not dialog.hotkeys_sections.isEnabled()
        assert dialog.rail.value(HOTKEYS) == "Off"
        assert not dialog.home.shortcut.isEnabled()
        assert not dialog.home.shortcut_change.isEnabled()
        assert "turned off" in dialog.home.shortcut_description.text().lower()
        wt_input = dialog.shortcut_input("paste_walkthrough", WALKTHROUGHS)
        assert not wt_input.isEnabled()

        # Turn global hotkeys back on — saved shortcuts and UI come back intact.
        dialog.hotkeys_enabled_check.setChecked(True)

        assert toggled == [False, True]
        assert store.get(SettingsKey.HOTKEYS_ENABLED) is True
        assert dialog.current_hotkeys["record_toggle"] == original_record
        assert dialog.hotkeys_disabled_banner.isHidden()
        assert not dialog._hotkey_instruction_card.isHidden()
        assert dialog.hotkeys_sections.isEnabled()
        assert dialog.rail.value(HOTKEYS) == format_hotkey_display(original_record)
        assert dialog.home.shortcut.isEnabled()
        assert dialog.home.shortcut_change.isEnabled()
        assert wt_input.isEnabled()
    finally:
        dialog.close()


def test_dialog_loads_global_hotkeys_off_state_on_startup(make_dialog):
    dialog, _store = make_dialog({SettingsKey.HOTKEYS_ENABLED: False})
    try:
        assert not dialog.hotkeys_enabled_check.isChecked()
        assert not dialog.hotkeys_disabled_banner.isHidden()
        assert dialog._hotkey_instruction_card.isHidden()
        assert not dialog.hotkeys_sections.isEnabled()
        assert dialog.rail.value(HOTKEYS) == "Off"
    finally:
        dialog.close()


@pytest.fixture
def windows_backend(monkeypatch):
    api = User32()
    kernel = Mock()
    monkeypatch.setattr(native_win, "load_hook_libraries", lambda: (api, kernel, lambda proc: proc))
    monkeypatch.setattr(native_win, "_make_callback", lambda handler, user32: handler)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: api.error, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "Win32"), raising=False)
    backend = _load_windows_backend()
    backend.KeyboardHook = native_win.KeyboardHook
    return backend, api


def test_windows_backend_installs_no_hook_when_disabled_and_watchdog_stays_off(windows_backend):
    backend, api = windows_backend
    manager = backend.HotkeyManager({"record_toggle": "f9"}, enabled=False)
    controller = Mock(
        hotkey_manager=manager,
        _last_rehook_time=0.0,
        _watchdog_interval_ms=10_000,
        _sleep_gap_threshold_sec=30.0,
        _expected_watchdog_time=time.monotonic() - 120.0,  # Simulate wake from sleep.
    )
    runtime = HotkeyRuntime(controller)
    try:
        assert not api.installed
        assert not api.active
        assert manager.hook_wanted() is False

        # Sleep/resume watchdog tick, periodic 5-minute refresh, and explicit rehook
        # must all stay off while hotkeys are disabled.
        runtime.on_watchdog_tick()
        runtime.on_periodic_hook_refresh()
        runtime.rehook_keyboard()
        assert not api.installed
        assert not api.active

        # Re-enabling installs the hook and resumes matching.
        toggled = []
        manager.set_callbacks(on_record_toggle=lambda: toggled.append(True))
        manager.set_hotkeys_enabled(True)
        assert len(api.active) == 1
        handle, = api.active
        assert api.active[handle](_key_event("down", "f9", keypad=False)) is False

        # Turning back off removes the Windows hook immediately.
        manager.set_hotkeys_enabled(False)
        assert not api.active
        assert api.unhooked == [handle]
    finally:
        runtime.cleanup()
        manager.cleanup()


def test_windows_backend_removes_hook_when_all_shortcuts_cleared(windows_backend):
    backend, api = windows_backend
    manager = backend.HotkeyManager({"record_toggle": "f9"})
    controller = Mock(
        hotkey_manager=manager,
        _last_rehook_time=0.0,
        _watchdog_interval_ms=10_000,
        _sleep_gap_threshold_sec=30.0,
        _expected_watchdog_time=time.monotonic() - 120.0,
    )
    runtime = HotkeyRuntime(controller)
    try:
        assert len(api.active) == 1
        manager.update_hotkeys({"record_toggle": ""})
        assert not api.active
        assert manager.hook_wanted() is False

        # Watchdog does not reinstall a hook when zero shortcuts are bound.
        runtime.on_watchdog_tick()
        runtime.on_periodic_hook_refresh()
        assert not api.active

        # Adding a dynamic profile shortcut brings the hook back online.
        manager.set_dynamic_hotkeys("profile", {"email": "f8"}, lambda _pid: None)
        assert len(api.active) == 1
        assert manager.hook_wanted() is True

        # Removing that last dynamic shortcut removes the hook again.
        manager.set_dynamic_hotkeys("profile", {}, lambda _pid: None)
        assert not api.active
    finally:
        runtime.cleanup()
        manager.cleanup()


def test_pynput_backend_skips_hooks_when_disabled_or_cleared(monkeypatch):
    monkeypatch.setattr(_hotkey_pynput.sys, "platform", "linux")
    monkeypatch.setattr(_hotkey_pynput, "is_wayland_session", lambda: False)
    started = []

    class FakeListener:
        def __init__(self, on_press=None, on_release=None, suppress=False):
            self.stopped = False

        def start(self):
            started.append(self)

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(_hotkey_pynput, "get_listener_class", lambda: FakeListener)
    monkeypatch.setattr(_hotkey_pynput, "_is_xorg_listener", lambda _cls: False)

    # Starting disabled never creates or starts a listener.
    manager = _hotkey_pynput.HotkeyManager({"record_toggle": "ctrl+alt+r"}, enabled=False)
    try:
        assert started == []
        assert manager.backend_available is False
        assert manager.backend_name == "disabled"
        assert manager.handle_hotkey_press(frozenset({"ctrl", "alt"}), "r", source="qt") is False

        # Enabling starts the listener and dispatches presses.
        fired = []
        manager.set_callbacks(on_record_toggle=lambda: fired.append(True))
        manager.set_hotkeys_enabled(True)
        assert len(started) == 1
        assert manager.backend_available is True
        assert manager.handle_hotkey_press(frozenset({"ctrl", "alt"}), "r", source="qt") is True

        # Clearing the last shortcut tears down the listener.
        manager.update_hotkeys({"record_toggle": ""})
        assert started[0].stopped is True
        assert manager.backend_available is False
        assert manager.backend_name == "idle"

        # Turning off globally also tears down any active listener.
        manager.update_hotkeys({"record_toggle": "ctrl+alt+r"})
        assert len(started) == 2
        manager.set_hotkeys_enabled(False)
        assert started[1].stopped is True
        assert manager.backend_name == "disabled"
    finally:
        manager.cleanup()


@pytest.mark.skipif(
    not USE_PYNPUT_BACKEND,
    reason="ActiveWindowHotkeyFilter is only defined for the pynput backend",
)
def test_active_window_hotkey_filter_ignores_keys_when_disabled():
    from services.runtime.hotkeys import ActiveWindowHotkeyFilter

    manager = Mock(hotkeys_enabled=False)
    controller = SimpleNamespace(
        hotkey_manager=manager,
        ui_controller=SimpleNamespace(main_window=object()),
    )
    filt = ActiveWindowHotkeyFilter(controller)
    filt._hotkey_window_is_active = lambda: True
    event = QKeyEvent(
        QEvent.Type.KeyPress,
        Qt.Key.Key_R,
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier,
        "r",
    )

    assert filt.eventFilter(None, event) is False
    manager.handle_hotkey_press.assert_not_called()


def test_omarchy_controls_releases_binds_when_hotkeys_disabled():
    from services.system.omarchy_controls import OmarchyControls

    manager = _hotkey_pynput.HotkeyManager.__new__(_hotkey_pynput.HotkeyManager)
    manager.hotkeys = {"record_toggle": "ctrl+alt+r"}
    manager._dynamic_hotkeys = {}
    manager.capture_suspended = False
    manager.program_enabled = True
    manager.hotkeys_enabled = True

    controller = SimpleNamespace(
        hotkey_manager=manager,
        recorder=SimpleNamespace(is_recording=False),
        is_transcribing=lambda: False,
        is_meeting_active=lambda: False,
        ui_controller=SimpleNamespace(
            overlay=None,
            main_window=SimpleNamespace(isActiveWindow=lambda: False),
        ),
    )
    controls = OmarchyControls(controller)
    assert controls._desired() == {"record_toggle": "ctrl+alt+r"}

    manager.hotkeys_enabled = False
    assert controls._desired() == {}


def test_quick_record_and_ui_controller_hide_hints_when_hotkeys_disabled(monkeypatch, tmp_path):
    from services.cleanup import text_rewrite
    from ui_qt.widgets import quick_record_tab as qrt_module
    from ui_qt.widgets.quick_record_tab import QuickRecordTab

    store = SettingsManager(str(tmp_path / "settings.json"))
    store.save_all_settings({
        SettingsKey.HOTKEYS: {"command_mode": "ctrl+alt+k", "record_toggle": "kp *"},
        SettingsKey.HOTKEYS_ENABLED: False,
    })
    monkeypatch.setattr(qrt_module, "settings_manager", store)
    monkeypatch.setattr(text_rewrite, "provider_readiness", lambda _settings: True)

    tab = QuickRecordTab()
    try:
        assert not tab.command_hint.isVisibleTo(tab)
        assert not tab.command_link.isVisibleTo(tab)
        assert "off" in tab.profile_hint.text().lower()
        assert tab.record_button._hotkey_hint_filter._hotkey == ""
    finally:
        tab.close()
