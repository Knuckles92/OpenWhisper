"""A sample host for qa_omarchy_ui.py, and the Host Mode page captured with it.

The page reads this in place of ``RemoteEngineService``: four paired computers,
three of them connected and one being transcribed for, so every look has its
moving parts on screen. Nothing listens on the network and no engine loads.
"""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

HOST_NAME = "studio-tower"


class SampleHost:
    """What the Host Mode page reads of the remote engine service."""

    def __init__(self):
        from services.remote_asr import tailscale
        from services.remote_asr.activity import empty_snapshot

        now = time.time()
        self.listeners = []
        self.engine = {
            "family": "parakeet", "model": "v3", "label": "Parakeet TDT v3",
            "device": "cuda", "compute_type": "float16", "streaming": True,
            "available": True, "status": "ready",
        }
        self.models = [
            {"family": "parakeet", "model": "v3", "label": "Parakeet TDT v3"},
            {"family": "local_whisper", "model": "turbo", "label": "Whisper large-v3 turbo"},
        ]
        self.state = {
            "enabled": True, "running": True, "port": 47821, "error": "",
            "host_name": HOST_NAME, "address": "192.168.1.24", "address_kind": "lan",
            "fingerprint": "7C4A91E2B05D38F67C4A91E2B05D38F6", "pairing": None,
            "devices": [
                {"id": "dana", "name": "Dana's MacBook Air", "via": "tailscale",
                 "paired_at": "2026-09-26T21:14:00+00:00", "last_seen": ""},
                {"id": "desk", "name": "Front-desk PC", "via": "code",
                 "paired_at": "2026-10-27T17:02:00+00:00", "last_seen": ""},
                {"id": "travel", "name": "Travel ThinkPad", "via": "tailscale",
                 "paired_at": "2026-11-02T09:30:00+00:00", "last_seen": ""},
                {"id": "kitchen", "name": "Kitchen iMac", "via": "code",
                 "paired_at": "2026-11-18T12:00:00+00:00",
                 "last_seen": "2026-12-04T18:20:00+00:00"},
            ],
            "tailscale": tailscale.TailscaleStatus(
                "running", name=HOST_NAME, address="100.64.0.7", owner="sam@example.com"),
            "tailscale_trust": True, "model_management": False, "keep_records": True,
        }
        self.clients = [
            {"device_id": "dana", "name": "Dana's MacBook Air", "address": "100.64.0.12",
             "busy": True, "since": now - 45 * 60},
            {"device_id": "desk", "name": "Front-desk PC", "address": "192.168.1.41",
             "busy": False, "since": now - 73 * 60},
            {"device_id": "travel", "name": "Travel ThinkPad", "address": "100.64.0.31",
             "busy": False, "since": now - 6 * 60},
        ]
        events = [
            ("transcribed", "Dana's MacBook Air", 0, {"audio_s": 14.0, "host_s": 0.41}),
            ("transcribed", "Front-desk PC", 1, {"audio_s": 6.8, "host_s": 0.22}),
            ("connected", "Travel ThinkPad", 6, {}),
            ("transcribed", "Dana's MacBook Air", 9, {"audio_s": 42.0, "host_s": 1.1}),
            ("failed", "Front-desk PC", 13, {"reason": "audio was empty"}),
            ("transcribed", "Front-desk PC", 16, {"audio_s": 9.1, "host_s": 0.3}),
            ("switched", "Dana's MacBook Air", 28, {"label": "Parakeet TDT v3"}),
            ("connected", "Dana's MacBook Air", 45, {}),
            ("paired", "Travel ThinkPad", 50, {"via": "tailscale"}),
            ("connected", "Front-desk PC", 73, {}),
            ("transcribed", "Dana's MacBook Air", 88, {"audio_s": 31.0, "host_s": 0.8}),
            ("transcribed", "Dana's MacBook Air", 92, {"audio_s": 8.4, "host_s": 0.26}),
        ]
        self.activity = dict(
            empty_snapshot(now - (3 * 60 + 12) * 60),
            transcriptions=148, audio_s=52 * 60.0, host_s=82.0, errors=1, serial=len(events),
            buckets=[2, 4, 3, 6, 5, 8, 7, 9, 6, 10, 12, 9, 11],
            events=[
                {"serial": len(events) - index, "at": now - minutes * 60, "kind": kind,
                 "name": name, **fields}
                for index, (kind, name, minutes, fields) in enumerate(events)
            ],
            devices={
                "dana": {"name": "Dana's MacBook Air", "transcriptions": 96, "audio_s": 35 * 60.0,
                         "host_s": 55.0, "previews": 60, "errors": 0, "last_at": now - 5},
                "desk": {"name": "Front-desk PC", "transcriptions": 52, "audio_s": 17 * 60.0,
                         "host_s": 27.0, "previews": 0, "errors": 1, "last_at": now - 60},
            },
        )

    def add_listener(self, listener):
        self.listeners.append(listener)

    def remove_listener(self, listener):
        if listener in self.listeners:
            self.listeners.remove(listener)

    def host_state(self):
        state = dict(self.state)
        state["clients"] = list(self.clients)
        state["engine"] = self.engine if state["running"] else None
        return state

    def connected_clients(self):
        return list(self.clients)

    def host_activity(self, events=None):
        snapshot = dict(self.activity)
        listed = list(snapshot["events"])
        snapshot["events"] = listed[:events] if events else listed
        return snapshot

    def engine_state(self):
        return dict(self.engine)

    def host_models(self):
        return list(self.models)

    def records_summary(self, device_id):
        return {"dana": {"dictation": {"count": 412, "bytes": 305 * 1024 * 1024}}}.get(device_id, {})

    def set_host_enabled(self, enabled):
        self.state["enabled"] = self.state["running"] = bool(enabled)

    def open_pairing(self):
        self.state["pairing"] = ("482915", 90.0)
        return "482915"

    def cancel_pairing(self):
        self.state["pairing"] = None


class SampleMcp:
    """What the page reads of the app's MCP server, shown as running."""

    def status(self):
        return SimpleNamespace(
            state="running", message="Ready for agent connections.", port=8767,
            url="http://127.0.0.1:8767/mcp",
        )

    def token(self):
        return "sample-mcp-access-token"

    def restore(self, _settings):
        pass

    def stop(self, *, wait=False):
        pass


def show_sample_host(window) -> None:
    """Put the window in Host Mode over the sample host."""
    page = window.host_dashboard
    # Model lists and storage are read on a thread; the sample answers at once.
    page.run_in_background = lambda work: work()
    page.bind(SampleHost())
    page.bind_mcp(SampleMcp())
    window.set_host_mode(True, persist=False)
    page.refresh()


def cut_off(page) -> list:
    """Controls of the page that reach past its edge, where nobody can click them."""
    from PyQt6.QtCore import QPoint
    from PyQt6.QtWidgets import QAbstractButton, QComboBox

    found = []
    for control in page.findChildren(QAbstractButton) + page.findChildren(QComboBox):
        if not control.isVisibleTo(page):
            continue
        left = control.mapTo(page, QPoint(0, 0)).x()
        if left < 0 or left + control.width() > page.width():
            found.append(control.accessibleName() or control.objectName() or control.text())
    return found


#: A look has to show from this width in Omarchy's own font at its usual
#: size: half of a 1920 px screen is a 941 px tile.
HALF_TILE = 930


def capture_host_looks(window, capture, report, suffix: str = "") -> None:
    """Capture each look of the Host Mode page at the size the window has now."""
    from PyQt6.QtGui import QFontInfo

    from ui_qt.utils.font_scale import current_ui_font_scale_percent
    from ui_qt.widgets.host_views import HOST_VIEWS

    page = window.host_dashboard
    size = window.size()
    usual_text = (QFontInfo(window.font()).family() == "Noto Sans"
                  and current_ui_font_scale_percent() == 100)
    for key, _name, _about in HOST_VIEWS:
        window.set_host_view(key)
        capture(f"host-{key}{suffix}")
        clipped = cut_off(page)
        assert not clipped, (key, window.width(), clipped)
        assert window.size() == size, (key, size, window.size())
        assert page.scroll.widget().width() <= page.scroll.viewport().width(), key
        if usual_text and window.width() >= HALF_TILE:
            assert page.arrangement == key, (key, window.width(), page.arrangement)
        report.setdefault("host_looks", []).append({
            "look": key, "width": window.width(), "arrangement": page.arrangement,
        })


#: The narrowest tile the page has to fit, under a quarter of a 1920 px
#: screen: every row of the single column bends to it.
NARROW_TILE = 420


def _hyprland(window, operation: str, arguments: str = "") -> None:
    """Have Hyprland do ``operation`` to the window."""
    from services.system import hyprland

    titles = (window.windowTitle(), window.windowTitle() + " — OpenWhisper")
    address = next(client["address"] for client in hyprland.query("clients")
                   if client["pid"] == os.getpid() and client["title"] in titles)
    prefix = arguments + ", " if arguments else ""
    hyprland.evaluate(
        f'hl.dispatch(hl.dsp.window.{operation}({{{prefix}window="address:{address}"}}))')


def capture_narrow_host(window, capture, report, settle) -> None:
    """Capture the page's single column ``NARROW_TILE`` wide, with nothing cut off.

    How wide a tile is is the compositor's to say, and no arrangement of
    this script's windows gets one this narrow. On Hyprland the window
    floats at a narrow tile's width for the capture and is tiled again after.
    """
    from PyQt6.QtWidgets import QApplication

    page = window.host_dashboard
    size = window.size()
    native = QApplication.platformName().startswith("wayland")
    if native:
        _hyprland(window, "float", 'action="enable"')
        _hyprland(window, "resize", f"x={NARROW_TILE}, y={size.height()}, relative=false")
        _hyprland(window, "center")
    else:
        window.resize(NARROW_TILE, size.height())
    settle()
    capture("host-narrow-tile")
    assert window.width() == NARROW_TILE, window.width()
    assert page.arrangement == "stacked", page.arrangement
    clipped = cut_off(page)
    assert not clipped, (window.width(), clipped)
    content, viewport = page.scroll.widget(), page.scroll.viewport()
    assert content.width() <= viewport.width(), (content.width(), viewport.width())
    report["host_narrow_tile"] = {
        "width": window.width(), "column": content.width(), "viewport": viewport.width(),
    }
    if native:
        _hyprland(window, "float", 'action="disable"')
    else:
        window.resize(size)
    settle()
