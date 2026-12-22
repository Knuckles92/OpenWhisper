"""Inline remote engine discovery & pairing flow on the Quick Record tab."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from services.remote_asr.discovery import LanHost
from services.remote_asr.service import NearbyHost, NearbyScan, TailnetHost
from services.remote_asr.tailscale import TailscalePeer, TailscaleStatus
from ui_qt.widgets.quick_record_tab import QuickRecordTab


def _pump_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    QApplication.processEvents()
    assert predicate(), "Timed out waiting for Qt UI state"


def _lan_host(name: str = "STUDIO-PC", address: str = "192.168.1.42", *, approval: bool = True) -> NearbyHost:
    fp = "AB" * 32
    engine = {"label": "Whisper Large v3 Turbo", "device": "cuda", "compute_type": "float16", "available": True}
    lan = LanHost(
        address=address,
        port=47821,
        host_name=name,
        fingerprint=fp,
        engine=engine,
        protocol=2,
        approval=approval,
    )
    return NearbyHost(
        host_name=name,
        fingerprint=fp,
        engine=engine,
        compatible=True,
        approval=approval,
        lan=lan,
    )


def _tailscale_host(name: str = "MAC-STUDIO", *, mine: bool = True) -> NearbyHost:
    fp = "CD" * 32
    engine = {"label": "Parakeet v3 MLX", "device": "mps", "available": True}
    peer = TailscalePeer(
        name=name,
        dns_name=f"{name.lower()}.tailnet.ts.net",
        address="100.64.0.12",
        os="macos",
        online=True,
        mine=mine,
        owner="" if mine else "alex@example.com",
        tagged=False,
    )
    tailnet = TailnetHost(
        peer=peer,
        port=47821,
        host_name=name,
        engine=engine,
        tailscale_pairing=True,
        compatible=True,
        fingerprint=fp,
        approval=True,
    )
    return NearbyHost(
        host_name=name,
        fingerprint=fp,
        engine=engine,
        compatible=True,
        approval=True,
        tailnet=tailnet,
    )


class FakeRemoteService:
    """Thread-safe fake matching RemoteEngineService's discovery & pairing API."""

    def __init__(self, hosts=(), *, pairing=None):
        self._hosts = tuple(hosts)
        self._pairing = pairing
        self._listeners = []
        self.scan_calls: list[bool] = []
        self.pair_calls: list[tuple] = []
        self.request_calls: list[str] = []
        self.release_approval = threading.Event()
        self.approval_sas = "482917"
        self.approval_error: Exception | None = None
        self.last_cancel_event: threading.Event | None = None

    def add_listener(self, fn) -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    def remove_listener(self, fn) -> None:
        if fn in self._listeners:
            self._listeners.remove(fn)

    def notify(self, kind: str) -> None:
        for fn in list(self._listeners):
            fn(kind)

    def client_pairing(self):
        return self._pairing

    def set_pairing(self, pairing) -> None:
        self._pairing = pairing
        self.notify("pairing")

    def scan_nearby(self, *, sweep: bool = False) -> NearbyScan:
        self.scan_calls.append(sweep)
        status = TailscaleStatus("running") if any(h.tailnet for h in self._hosts) else TailscaleStatus("not_installed")
        return NearbyScan(status=status, hosts=self._hosts, swept=sweep)

    def pair(self, address: str, code, *, tailscale: bool = False):
        self.pair_calls.append((address, code, tailscale))
        self._pairing = SimpleNamespace(host_name="MAC-STUDIO", address=address, via="tailscale")
        self.notify("pairing")
        return self._pairing

    def request_pairing(self, address: str, *, on_code, canceled: threading.Event | None = None):
        from services.remote_asr.client import PairingCanceled

        self.request_calls.append(address)
        self.last_cancel_event = canceled
        on_code(self.approval_sas)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if canceled is not None and canceled.is_set():
                raise PairingCanceled("canceled")
            if self.release_approval.is_set():
                if self.approval_error is not None:
                    raise self.approval_error
                self._pairing = SimpleNamespace(host_name="STUDIO-PC", address=address, via="approval")
                self.notify("pairing")
                return self._pairing
            time.sleep(0.01)
        raise TimeoutError("approval never released in test")


def _make_tab(service: FakeRemoteService) -> QuickRecordTab:
    tab = QuickRecordTab()
    tab.show()
    tab.bind_remote_service(service)
    tab.engine_button.click()
    QApplication.processEvents()
    return tab


def test_switching_to_remote_scans_and_prompts_for_single_host():
    host = _lan_host()
    service = FakeRemoteService([host])
    tab = _make_tab(service)

    # No unsolicited scan while sitting on Local.
    assert service.scan_calls == []
    assert not tab.remote_discovery.isVisible()

    # Switch to Remote computer -> automatic scan & single-host prompt.
    tab.choose_backend("Remote computer")
    _pump_until(lambda: tab.remote_discovery.single_view.isVisible())

    assert service.scan_calls == [False]
    assert tab.remote_discovery.isVisible()
    assert not tab.remote_model_field.isVisible()
    assert not tab.remote_engine.isVisible()
    assert not tab.remote_manage_button.isVisible()
    assert "Found STUDIO-PC" in tab.remote_discovery.single_title.text()
    assert tab.remote_discovery.single_badge.text() == "On this network"
    assert tab.remote_discovery.single_use_button.text() == "Use STUDIO-PC"
    assert "Whisper Large v3 Turbo" in tab.remote_discovery.single_detail.text()
    assert tab.link_glyph.isVisible()


def test_single_host_lan_approval_shows_sas_and_hydrates_on_allow():
    host = _lan_host()
    service = FakeRemoteService([host])
    tab = _make_tab(service)
    paired_events = []
    tab.remote_discovery.pairing_succeeded.connect(paired_events.append)

    tab.choose_backend("Remote computer")
    _pump_until(lambda: tab.remote_discovery.single_view.isVisible())

    # Click "Use STUDIO-PC" -> SAS code appears inline while waiting for host approval.
    tab.remote_discovery.single_use_button.click()
    _pump_until(
        lambda: tab.remote_discovery.pairing_view.isVisible()
        and tab.remote_discovery.sas_code_label.text() == "482 917"
    )
    assert service.request_calls == [host.address]
    assert "Allow" in tab.remote_discovery.pairing_detail.text()

    # Host clicks Allow -> discovery card hides and live remote controls appear.
    # service.notify("pairing") hides the card before request_pairing returns
    # and queues pair_finished -> pairing_succeeded, so wait for both signals.
    service.release_approval.set()
    _pump_until(lambda: not tab.remote_discovery.isVisible() and len(paired_events) == 1)

    assert len(paired_events) == 1
    assert tab.remote_model_field.isVisible()
    assert tab.remote_engine.isVisible()
    assert tab.remote_manage_button.isVisible()


def test_multi_host_picker_and_one_click_tailscale_connect():
    lan = _lan_host()
    ts = _tailscale_host()
    service = FakeRemoteService([lan, ts])
    tab = _make_tab(service)

    tab.choose_backend("Remote computer")
    _pump_until(lambda: tab.remote_discovery.multi_view.isVisible())

    assert "2 remote engines available" in tab.remote_discovery.multi_title.text()
    assert tab.remote_discovery._multi_rows_layout.count() == 2

    # Find the second row's Tailscale one-click button and click it.
    ts_row = tab.remote_discovery._multi_rows_layout.itemAt(1).widget()
    use_btn = ts_row.findChild(type(tab.remote_discovery.single_use_button), "remoteDiscoveryRowUseButton")
    assert use_btn is not None
    assert "⚡" in use_btn.text()

    use_btn.click()
    _pump_until(lambda: not tab.remote_discovery.isVisible())

    assert service.pair_calls == [(ts.address, None, True)]
    assert tab.remote_model_field.isVisible()


def test_empty_state_offers_sweep_and_manual_setup():
    service = FakeRemoteService([])
    tab = _make_tab(service)
    help_targets = []
    tab.help_requested.connect(help_targets.append)

    tab.choose_backend("Remote computer")
    _pump_until(lambda: tab.remote_discovery.empty_view.isVisible())

    assert "No OpenWhisper hosts found" in tab.remote_discovery.empty_title.text()
    assert tab.remote_discovery.empty_sweep_button.isVisible()

    # Clicking "Check every address" triggers a subnet sweep and hides the sweep button after.
    tab.remote_discovery.empty_sweep_button.click()
    _pump_until(lambda: service.scan_calls == [False, True] and not tab.remote_discovery._scan_busy)
    assert not tab.remote_discovery.empty_sweep_button.isVisible()

    # Clicking Manual setup routes to Settings → Remote engine.
    tab.remote_discovery.empty_manual_link.click()
    assert help_targets == ["remote_engine"]


def test_not_now_and_leaving_tab_cancels_pairing_and_keeps_indicator_dot():
    host = _lan_host()
    service = FakeRemoteService([host])
    tab = _make_tab(service)

    tab.choose_backend("Remote computer")
    _pump_until(lambda: tab.remote_discovery.single_view.isVisible())

    # Dismissing shows the calm unpaired state without switching tabs.
    tab.remote_discovery.single_dismiss_button.click()
    QApplication.processEvents()
    assert tab.remote_discovery.empty_view.isVisible()
    assert "Not paired" in tab.remote_discovery.empty_title.text()

    # Switching back to Local keeps the availability indicator active on the Remote segment.
    tab.choose_backend("Local Whisper")
    QApplication.processEvents()
    assert not tab.remote_discovery.isVisible()
    assert tab.source_bar.buttons[2]._indicator is True

    # Switching back to Remote starts approval, then leaving cancels the in-flight request.
    tab.choose_backend("Remote computer")
    _pump_until(lambda: tab.remote_discovery.single_view.isVisible())
    tab.remote_discovery.single_use_button.click()
    _pump_until(lambda: service.last_cancel_event is not None)

    tab.choose_backend("Local Whisper")
    QApplication.processEvents()
    assert service.last_cancel_event.is_set()


def test_external_forget_in_settings_restores_discovery_card():
    host = _lan_host()
    existing = SimpleNamespace(host_name="STUDIO-PC", address=host.address, via="approval")
    service = FakeRemoteService([host], pairing=existing)
    tab = _make_tab(service)

    tab.choose_backend("Remote computer")
    QApplication.processEvents()
    assert not tab.remote_discovery.isVisible()
    assert tab.remote_model_field.isVisible()

    # Forgetting the host in Settings triggers a "pairing" service event -> discovery returns.
    service.set_pairing(None)
    _pump_until(lambda: tab.remote_discovery.isVisible() and tab.remote_discovery.single_view.isVisible())
    assert not tab.remote_model_field.isVisible()


@pytest.mark.parametrize("theme_name", ["dark", "light"])
def test_theme_tokens_resolve_cleanly_for_discovery_card(theme_name, isolated_app_theme):
    from ui_qt.utils.theme_manager import ThemeManager

    tm = ThemeManager()
    tm.set_theme(theme_name)
    resolved = tm.scaled_stylesheet(1.0)
    assert "remoteDiscoveryCard" in resolved
    assert "@accent" not in resolved
    assert "@success" not in resolved
