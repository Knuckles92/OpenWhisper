"""
Unit tests for the hotkey manager debounce behavior.
"""
import importlib.util
from pathlib import Path
import sys
import time
import types
from unittest.mock import patch

# Load the real settings module before the deliberately minimal config stub is
# installed below. The non-Windows backend imports RecordingTriggerMode from it.
import services.settings  # noqa: F401

MODULE_PATH = Path(__file__).resolve().parents[1] / "services" / "input" / "hotkey_manager.py"
MODULE_SPEC = importlib.util.spec_from_file_location("test_hotkey_manager_module", MODULE_PATH)
hotkey_manager_module = importlib.util.module_from_spec(MODULE_SPEC)
assert MODULE_SPEC.loader is not None
keyboard_stub = types.SimpleNamespace(
    KEY_DOWN="down",
    hook=lambda *args, **kwargs: None,
    is_pressed=lambda *args, **kwargs: False,
    unhook_all=lambda: None,
)
config_stub = types.SimpleNamespace(
    config=types.SimpleNamespace(
        DEFAULT_HOTKEYS={
            "record_toggle": "kp *",
            "cancel": "kp -",
            "enable_disable": "ctrl+alt+kp *",
        },
        HOTKEY_DEBOUNCE_MS=300,
    )
)
with patch.dict(sys.modules, {"keyboard": keyboard_stub, "config": config_stub}):
    MODULE_SPEC.loader.exec_module(hotkey_manager_module)

HotkeyManager = hotkey_manager_module.HotkeyManager
# hotkey_manager.py is a platform dispatcher; the real implementation lives in
# the selected backend (_hotkey_pynput on macOS/Linux, _hotkey_keyboard on
# Windows). Both call time.monotonic(), so patching the time module covers
# whichever backend is active.


class TestHotkeyManager:
    @patch.object(HotkeyManager, "_setup_keyboard_hook")
    def test_record_toggle_uses_monotonic_time(self, _mock_setup_keyboard_hook):
        """Record toggle debounce should not depend on wall-clock jumps."""
        manager = HotkeyManager()

        with patch.object(time, "monotonic", side_effect=[100.0, 100.05, 100.4]):
            assert manager._should_trigger_record_toggle()
            assert not manager._should_trigger_record_toggle()
            assert manager._should_trigger_record_toggle()

    @patch.object(HotkeyManager, "_setup_keyboard_hook")
    def test_enable_toggle_clears_debounce_state(self, _mock_setup_keyboard_hook):
        """Enable/disable should allow the next record toggle immediately."""
        manager = HotkeyManager()

        with patch.object(time, "monotonic", return_value=100.0):
            assert manager._should_trigger_record_toggle()

        manager._toggle_program_enabled()
        assert manager._debouncer._last_trigger_time is None

        with patch.object(time, "monotonic", return_value=100.01):
            assert manager._should_trigger_record_toggle()


    @patch.object(HotkeyManager, "_setup_keyboard_hook")
    def test_rehook_preserves_state(self, _mock_setup):
        """rehook() should re-register hook without changing hotkeys or enabled state."""
        manager = HotkeyManager()
        manager.program_enabled = False
        original_hotkeys = manager.hotkeys.copy()
        callback = lambda: None
        manager.on_record_toggle = callback

        with patch.object(manager, 'cleanup') as mock_cleanup:
            manager.rehook()
            mock_cleanup.assert_called_once()

        assert _mock_setup.call_count == 2
        assert not manager.program_enabled
        assert manager.hotkeys == original_hotkeys
        assert manager.on_record_toggle is callback

