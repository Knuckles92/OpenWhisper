"""Inactive desktop views retain updates and connect only when opened."""
import pytest
from PyQt6.QtTest import QSignalSpy

from ui_qt.ui_controller import UIController
from ui_qt.widgets.tabbed_content import TabbedContentWidget


def test_controller_startup_keeps_inactive_views_unbuilt():
    controller = UIController()
    try:
        window = controller.main_window
        assert window._screen_widgets == {}
        controller.set_engine_busy(True)
        window.set_device_info("CPU", True)
        controller.on_meeting_state_changed({"active": False, "status": "idle"})
        window.update_screen("meeting", "set_dashboard_available", True)
        controller.on_meeting_state_changed({"active": False, "dashboard_available": False})
        assert window._screen_widgets == {}

        # File upload lives directly on Quick Record and is wired immediately.
        upload = window.upload_file_tab
        assert upload is window.quick_record_tab
        assert upload._engine_busy
        assert upload._device_info == "CPU"
        forwarded = QSignalSpy(window.upload_file_requested)
        upload.upload_requested.emit("clip.wav", 2.0)
        assert list(forwarded) == [["clip.wav", 2.0]]
        controller.set_engine_busy(False)

        window.tabbed_content.set_current_index(TabbedContentWidget.TAB_MEETING_MODE)
        meeting = window.meeting_mode_tab
        assert not meeting.is_meeting_active
        assert set(window._screen_widgets) == {"meeting"}
        started = []
        # The established signal connection is checked by a callback that the
        # original handler reads at invocation, not by reconnecting the view.
        controller.on_meeting_pause = lambda: started.append("pause")
        meeting.pause_requested.emit()
        assert started == ["pause"]
        assert window.meeting_mode_tab is meeting
    finally:
        controller.cleanup()


@pytest.mark.parametrize("appearance", ["classic", "omarchy"])
def test_meeting_leaves_quick_record_available_and_does_not_steal_its_tab(monkeypatch, appearance):
    monkeypatch.setenv("OPENWHISPER_UI", appearance)
    controller = UIController()
    try:
        window = controller.main_window
        tabs = window.tabbed_content
        quick = window.quick_record_tab
        tabs.unlock_meeting_tab()
        controller.on_meeting_state_changed({"active": True, "status": "active"})
        assert tabs.rail.modes[tabs.TAB_QUICK_RECORD].isEnabled()
        assert not tabs.rail.modes[tabs.TAB_WALKTHROUGH].isEnabled()
        tabs.set_current_index(tabs.TAB_QUICK_RECORD)
        controller.on_meeting_state_changed({"active": True, "status": "paused"})
        assert tabs.current_index() == tabs.TAB_QUICK_RECORD
        assert "Private" in quick.meeting_hint.text()
        assert not quick.drop_zone.isEnabled()
        assert not quick.file_info_card.isEnabled()
        assert quick.live_preview_check.isHidden()
        assert quick.echo_cancel_check.isHidden()
        assert not quick.model_combo.isEnabled()
        controller.on_meeting_state_changed({"active": False, "status": "ended"})
        assert tabs.rail.modes[tabs.TAB_WALKTHROUGH].isEnabled()
        assert quick.model_combo.isEnabled()
        assert quick.drop_zone.isEnabled()
        assert quick.file_info_card.isEnabled()
        assert not quick.live_preview_check.isHidden()
        assert not quick.echo_cancel_check.isHidden()
    finally:
        controller.cleanup()


def test_host_dashboard_materializes_once_and_receives_queued_values():
    controller = UIController()
    try:
        window = controller.main_window
        window.set_device_info("CPU", True)
        controller.set_engine_busy(True)
        assert "host" not in window._screen_widgets
        window.set_host_mode(True, persist=False)
        host = window.host_dashboard
        assert "host" in window._screen_widgets
        window.set_host_mode(False, persist=False)
        window.set_host_mode(True, persist=False)
        assert window.host_dashboard is host
        assert "upload" not in window._screen_widgets
        assert "meeting" not in window._screen_widgets
    finally:
        controller.cleanup()
