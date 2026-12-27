"""Settings → Remote engine: one row per job, and the host's side of the page."""
import pytest
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtWidgets import QApplication, QMessageBox

from services.settings import SettingsKey, settings_manager
from tests.test_remote_records_ui import FakeRecords, _Service
from transcriber.remote_backend import RemoteLink

CAPS = {"text_cleanup": True, "meeting_ai": True, "speaker_diarization": True}


class _HostService(_Service):
    """Also a host, whose pairing code can be opened and closed."""

    def __init__(self, paired=True, running=False):
        super().__init__(paired)
        self.running = running
        self.code = None
        self.devices = []
        self.mcp = []

    def host_state(self):
        return {**super().host_state(), "enabled": self.running, "running": self.running,
                "address": "192.168.1.24", "devices": self.devices, "pairing": self.code,
                "engine": {"available": True, "label": "Parakeet"} if self.running else None,
                "manage_mcp": False}

    def open_pairing(self):
        self.code = ("482913", 118.0)

    def cancel_pairing(self):
        self.code = None

    def set_manage_mcp(self, enabled):
        self.mcp.append(enabled)

    def records_summary(self, _device_id):
        return {}


@pytest.fixture
def page(monkeypatch):
    from ui_qt.dialogs.settings_destinations import REMOTE_ENGINE
    from ui_qt.dialogs.settings_dialog import SettingsDialog
    from ui_qt.dialogs.settings_remote import RemoteEngineSection

    monkeypatch.setattr(RemoteEngineSection, "_fetch_capabilities", lambda self, **_k: None)
    monkeypatch.setattr(RemoteEngineSection, "scan_nearby", lambda self, **_k: None)
    dialogs = []

    def open_page(service, select=settings_manager.save_model_selection, caps=CAPS):
        from config import config

        dialog = SettingsDialog(get_loaded_model=lambda: None, background_cache_scan=False)
        dialogs.append(dialog)
        section = dialog.remote_section
        section._records = FakeRecords(paired=service.paired)
        section._service = service
        section._select_engine = lambda label: select(config.MODEL_VALUE_MAP[label])
        dialog.show()
        dialog.select_destination(REMOTE_ENGINE)
        section._on_capabilities_loaded(section._token, {
            "fingerprint": "AB" * 32, "capabilities": caps,
            "ai": {"text_cleanup": {"label": "Claude Haiku"}},
            "engine": {"label": "Parakeet TDT v3", "device": "cuda"}})
        section.refresh()
        QApplication.processEvents()
        return dialog, section

    yield open_page
    for dialog in dialogs:
        dialog.close()
        dialog.deleteLater()


def test_dictation_moves_there_and_back_through_the_engine_bar(page):
    settings_manager.save_model_selection("moonshine")
    _dialog, section = page(_HostService())
    row, switch = section.route_rows["dictation"], section.route_switches["dictation"]
    assert not switch.isChecked() and row.detail_label.text().startswith("Moonshine")
    switch.host_button.click()
    assert settings_manager.load_model_selection() == "remote"
    assert row.detail_label.text() == "Parakeet TDT v3 on cuda"
    # Meetings follow dictation until they are given their own engine, and say so.
    assert section.route_switches["meetings"].isChecked()
    assert section.route_rows["meetings"].detail_label.text().endswith("same as dictation")
    switch.here_button.click()
    assert settings_manager.load_model_selection() == "moonshine"


def test_dictation_shows_what_is_saved_when_the_app_refuses_to_switch(page):
    settings_manager.save_model_selection("moonshine")
    _dialog, section = page(_HostService(), select=lambda _engine: None)
    section.route_switches["dictation"].host_button.click()
    assert not section.route_switches["dictation"].isChecked()
    assert "couldn't switch just now" in section.client_message.text()


def test_an_engine_chosen_elsewhere_moves_the_row(page):
    settings_manager.save_model_selection("moonshine")
    _dialog, section = page(_HostService())
    settings_manager.save_model_selection("remote")
    QApplication.processEvents()
    assert section.route_switches["dictation"].isChecked()


def test_meetings_can_stay_here_while_dictation_goes_to_the_host(page):
    from services.ai.settings import resolve_meeting_speech

    settings_manager.save_model_selection("remote")
    _dialog, section = page(_HostService())
    section.route_switches["meetings"].here_button.click()
    assert resolve_meeting_speech().source == "local"
    assert section.route_switches["dictation"].isChecked()
    section.route_switches["meetings"].host_button.click()
    assert resolve_meeting_speech().source == "remote"


def test_send_all_moves_every_offered_job_but_not_the_records(page):
    settings_manager.save_model_selection("moonshine")
    _dialog, section = page(_HostService())
    assert not section.send_all_button.isHidden()
    section.send_all_button.click()
    assert [job for job, switch in section.route_switches.items() if switch.isChecked()] == [
        "dictation", "meetings", "text_cleanup", "meeting_ai"]
    assert settings_manager.get(SettingsKey.TYPESAFE_PROVIDER) != "remote_host"
    assert section._records.location() == "local"
    assert section.send_all_button.isHidden()
    assert section.client_tile.jobs_label.text() == "4 jobs sent over"


def test_the_wire_follows_dictations_connection_then_the_last_check(page):
    settings_manager.save_model_selection("remote")
    _dialog, section = page(_HostService())
    card = section.client_tile
    section.set_link(RemoteLink("connected", route="Tailscale", latency_ms=4.2))
    assert card.host_state.text() == "Connected" and card.route_label.text() == "4 ms · Tailscale"
    section.set_link(RemoteLink("offline", detail="No route to host"))
    assert card.wire.state == "offline" and card.host_state.text() == "Can't reach it"
    # Dictating here again, that connection no longer speaks for the host.
    section.route_switches["dictation"].here_button.click()
    assert card.wire.state == "connected"
    section._on_capabilities_loaded(section._token, {"error": "timed out", "fingerprint": "AB" * 32})
    assert card.wire.state == "offline"
    assert not section.route_rows["text_cleanup"].isHidden()  # the last answer still stands


def test_adding_a_computer_shows_a_code_and_closing_ends_it(page):
    service = _HostService(paired=False, running=True)
    _dialog, section = page(service)
    assert section.add_panel.isHidden()
    section.add_device_button.click()
    assert not section.add_panel.isHidden() and section.pairing_code_label.text() == "482 913"
    section.add_device_button.click()
    assert section.add_panel.isHidden() and service.code is None


def test_mcp_access_asks_first(page, monkeypatch):
    service = _HostService(paired=False, running=True)
    _dialog, section = page(service)
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        lambda _parent, _title, text, *_a: asked.append(text) or answers.pop(0))
    section.manage_mcp_tile.checkbox.setChecked(True)
    assert service.mcp == [] and not section.manage_mcp_tile.checkbox.isChecked()
    section.manage_mcp_tile.checkbox.setChecked(True)
    assert service.mcp == [True] and "access token" in asked[0]


def test_search_opens_what_is_folded_away(page):
    _dialog, section = page(_HostService(paired=False, running=True))
    assert section.connection_tile.body.isHidden()
    section.reveal_target(section.port_tile)
    assert section.tabs.currentIndex() == 1 and not section.connection_tile.body.isHidden()
    section.reveal_target(section.invite_tile)
    assert not section.add_panel.isHidden()


@pytest.mark.parametrize("mode", ["classic", "omarchy"])
@pytest.mark.parametrize("width", [420, 640, 1000])
def test_the_page_never_scrolls_sideways(page, monkeypatch, mode, width):
    monkeypatch.setenv("OPENWHISPER_UI", mode)
    service = _HostService(running=True)
    service.code = ("482913", 118.0)
    service.devices = [{"id": "a", "name": "A computer with quite a long name.local",
                        "paired_at": "2026-09-26T10:00:00+00:00", "via": "tailscale"}]
    dialog, section = page(service)
    dialog.setMinimumWidth(0)
    dialog.resize(width, 760)
    for index in (0, 1):
        section.tabs.setCurrentIndex(index)
        section.connection_tile.set_open(True)
        for _ in range(4):
            QCoreApplication.sendPostedEvents(None, QEvent.Type.LayoutRequest)
            QApplication.processEvents()
        area = dialog._page_scrolls["remote_engine"]
        assert area.horizontalScrollBar().maximum() == 0
        container = section.host_container if index else section.client_container
        assert container.minimumSizeHint().width() <= area.viewport().width()
