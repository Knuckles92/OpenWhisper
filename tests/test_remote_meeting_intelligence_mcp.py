"""End-to-end tests for remote paired-client Meeting Intelligence over MCP & UI."""

from __future__ import annotations

import asyncio
import os
import socket
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from services.agent_mcp.runtime import McpRuntime, ServerStatus
from services.agent_mcp.setup import meeting_notes_prompt
from services.automation.control import ControlError, set_app_control
from services.storage.credentials import CredentialStore, memory_backend
from services.storage.database import DatabaseManager
from services.remote_asr import tailscale
from services.remote_asr.client import pair_with_host
from services.remote_asr.host import DeviceRegistry, SpeechHost
from services.remote_asr.settings import ClientPairing
from services.remote_asr.tls import ensure_host_identity
from services.remote_history.client import HistoryClient
from services.settings import SettingsKey, SettingsManager
from tests.test_agent_mcp import free_port, wait_for
from tests.test_remote_engine import FakeEngine, ListStore


def _wait_until(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.01)
    assert check()


class _FakeClientAppControl:
    """In-memory live Meeting Mode controller running on a paired client."""

    def __init__(self, meeting_id: str = "m_remote_123"):
        self.meeting_id = meeting_id
        self.active = True
        self.patched: list[dict] = []
        self.activities: list[dict] = []
        self.note_adjustments: list[dict] = []
        self.finalizations: list[dict] = []
        self.reports: list[dict] = []

    def meeting_status(self) -> dict:
        if not self.active:
            return {
                "active": False,
                "starting": False,
                "paused": False,
                "finalizing": False,
                "meeting_id": None,
                "ref": None,
                "status": "idle",
                "elapsed_s": 0.0,
                "background_count": 0,
                "background_jobs": [],
            }
        return {
            "active": True,
            "starting": False,
            "paused": False,
            "finalizing": False,
            "meeting_id": self.meeting_id,
            "ref": "M-007",
            "status": "active",
            "title": "Remote Sync",
            "display_title": "Remote Sync",
            "elapsed_s": 84.2,
            "live_highlights_status": "on",
            "counts": {"decisions": len(self.patched)},
            "background_count": 0,
            "background_jobs": [],
        }

    def get_meeting_dashboard_state(self, *, meeting_id=None) -> dict:
        mid = meeting_id or self.meeting_id
        if mid != self.meeting_id:
            raise ControlError("not_found", f"Meeting {mid!r} was not found.")
        return {
            "meeting_id": self.meeting_id,
            "state": {
                "title": "Remote Sync",
                "cards": {"action_items": [{"data": {"deadline": "Friday"}}]},
                "live_highlights": [{"id": "pulse_1_decision", "segment_id": "sg_1"}],
            },
        }

    def get_meeting_intelligence_context(
        self,
        *,
        meeting_id=None,
        since_segment_id=None,
        after_start_s=None,
        limit=150,
        include_recent_context=24,
    ) -> dict:
        mid = meeting_id or self.meeting_id
        if mid != self.meeting_id:
            raise ControlError("not_found", f"Meeting {mid!r} was not found.")
        return {
            "meeting_id": self.meeting_id,
            "dashboard": {
                "title": "Remote Sync",
                "live_highlights": [],
                "cards": {"decisions": [], "action_items": [{"data": {"deadline": "Friday"}}]},
            },
            "transcript": {
                "new_segments": [
                    {"id": "sg_1", "start_s": 2.0, "end_s": 5.0, "text": "Let's ship Friday."}
                ],
                "recent_context": [],
                "has_more": False,
                "last_segment_id": "sg_1",
                "cursor_reset": False,
            },
            "external_agent": {
                "pending_note_requests": [],
                "awaiting_finalization": False,
                "connected": True,
            },
        }

    def patch_meeting_state(self, *, ops, meeting_id=None, pass_kind="cards", agent_name="") -> dict:
        self.patched.append(
            {
                "ops": ops,
                "meeting_id": meeting_id or self.meeting_id,
                "pass_kind": pass_kind,
                "agent_name": agent_name,
            }
        )
        return {
            "ok": True,
            "meeting_id": meeting_id or self.meeting_id,
            "pass_kind": pass_kind,
            "applied": len(ops),
            "rejected": 0,
            "results": [{"ok": True, "op": op.get("op")} for op in ops],
        }

    def report_meeting_agent_activity(
        self,
        *,
        label,
        kind="update",
        tool="",
        pass_kind="",
        agent_name="",
        meeting_id=None,
    ) -> dict:
        self.activities.append({"label": label, "kind": kind, "agent_name": agent_name})
        return {"ok": True, "meeting_id": meeting_id or self.meeting_id, "activity": {"label": label}}

    def complete_meeting_note_adjustment(
        self, *, request_id, ok=True, message="", applied=0, meeting_id=None
    ) -> dict:
        self.note_adjustments.append({"request_id": request_id, "ok": ok, "applied": applied})
        return {
            "ok": True,
            "meeting_id": meeting_id or self.meeting_id,
            "request_id": request_id,
            "resolved_ok": bool(ok),
        }

    def complete_meeting_finalization(
        self, *, status="completed", message="", meeting_id=None, run_repair=True
    ) -> dict:
        self.finalizations.append({"status": status, "message": message, "run_repair": run_repair})
        return {
            "ok": True,
            "meeting_id": meeting_id or self.meeting_id,
            "status": status,
            "mode": "live_finalization",
        }

    def submit_meeting_custom_report(
        self,
        *,
        markdown="",
        meeting_id=None,
        report_id=None,
        title="",
        request_text="",
        status="ready",
        message="",
        sources=None,
    ) -> dict:
        self.reports.append({"title": title, "markdown": markdown, "status": status})
        return {
            "ok": True,
            "meeting_id": meeting_id or self.meeting_id,
            "report_id": report_id or "rep_1",
            "status": status,
        }


class _IdleHostAppControl:
    """Host with no local active meeting."""

    def meeting_status(self) -> dict:
        return {
            "active": False,
            "starting": False,
            "paused": False,
            "finalizing": False,
            "meeting_id": None,
            "ref": None,
            "status": "idle",
            "elapsed_s": 0.0,
            "background_count": 0,
            "background_jobs": [],
        }

    def get_meeting_intelligence_context(self, **_kwargs) -> dict:
        raise ControlError("refused", "No active meeting; pass meeting_id to read a saved meeting.")


@pytest.fixture
def paired_meeting_env(tmp_path, monkeypatch):
    monkeypatch.setattr(
        tailscale,
        "status",
        lambda timeout=4: tailscale.TailscaleStatus("not_installed"),
    )
    devices = ListStore()
    host = SpeechHost(
        engine_provider=FakeEngine,
        registry=DeviceRegistry(devices.load, devices.save),
        identity=ensure_host_identity(str(tmp_path / "identity")),
    )
    host.start(port=0, bind="127.0.0.1")
    pairing = pair_with_host("127.0.0.1", host.port, host.open_pairing(), "DESKTOP-LS3A1VL")

    client_db_path = tmp_path / "client.db"
    host_db_path = tmp_path / "host.db"
    client_db = DatabaseManager(str(client_db_path))
    host_db = DatabaseManager(str(host_db_path))

    client_ctrl = _FakeClientAppControl("m_e45801528f5d")
    host_ctrl = _IdleHostAppControl()
    set_app_control(host_ctrl)

    flags = {"history": True, "meeting_intelligence": True}
    client = HistoryClient(
        client_db_path,
        pairing=lambda: ClientPairing("127.0.0.1", host.port, pairing.fingerprint, "GPU-HOST"),
        token=lambda: pairing.token,
        enabled=lambda: flags["history"],
        meeting_intelligence_enabled=lambda: flags["meeting_intelligence"],
        app_control=lambda: client_ctrl,
    )
    client.start()
    _wait_until(
        lambda: (
            host.history.clients()
            and host.history.clients()[0]["status"] == "online"
            and host.history.clients()[0]["meeting_intelligence"] is True
        )
    )

    host_settings = SettingsManager(str(tmp_path / "host_settings.json"))
    server = McpRuntime(
        host_db_path,
        credentials=CredentialStore(memory_backend),
        settings=host_settings,
    )
    server.configure_controls(client_history=host.history)
    server.start(free_port())
    wait_for(server, "running")

    yield SimpleNamespace(
        host=host,
        client=client,
        server=server,
        host_settings=host_settings,
        client_ctrl=client_ctrl,
        flags=flags,
        device_id=pairing.device_id,
    )

    server.stop(wait=True)
    client.stop()
    host.stop()
    set_app_control(None)
    client_db.close()
    host_db.close()


def test_remote_meeting_discovery_context_and_intelligence_writes(paired_meeting_env):
    env = paired_meeting_env

    async def exercise():
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {env.server.token()}"}, trust_env=False
        ) as http:
            async with Client(
                streamable_http_client(env.server.status().url, http_client=http)
            ) as mcp:
                # 1. get_status reports host_name and client meeting_intelligence flag
                status = (await mcp.call_tool("get_status", {})).structured_content
                assert status["host_name"] == socket.gethostname()
                assert status["clients"][0]["device_id"] == env.device_id
                assert status["clients"][0]["name"] == "DESKTOP-LS3A1VL"
                assert status["clients"][0]["meeting_intelligence"] is True

                # 2. get_meeting_live_state surfaces remote_meetings even while host is idle
                live = (await mcp.call_tool("get_meeting_live_state", {})).structured_content
                assert live["status"] == "idle"
                assert live["host_name"] == socket.gethostname()
                assert live["meeting_intelligence_enabled"] is False
                assert len(live["remote_meetings"]) == 1
                remote = live["remote_meetings"][0]
                assert remote["device_id"] == env.device_id
                assert remote["device_name"] == "DESKTOP-LS3A1VL"
                assert remote["meeting_id"] == "m_e45801528f5d"
                assert remote["status"] == "active"
                assert remote["meeting_intelligence_enabled"] is True

                # 3. Calling get_meeting_intelligence_context locally hints the paired client
                local_err = await mcp.call_tool("get_meeting_intelligence_context", {})
                assert local_err.is_error
                err_text = " ".join(getattr(c, "text", "") for c in local_err.content)
                assert env.device_id in err_text
                assert "DESKTOP-LS3A1VL" in err_text

                # 4. Passing device_id reads remote live state, dashboard, and intelligence context
                remote_live = (
                    await mcp.call_tool("get_meeting_live_state", {"device_id": env.device_id})
                ).structured_content
                assert remote_live["meeting_id"] == "m_e45801528f5d"
                assert remote_live["device_name"] == "DESKTOP-LS3A1VL"
                assert remote_live["meeting_intelligence_enabled"] is True
                assert remote_live["host_meeting_intelligence_enabled"] is False

                dash = (
                    await mcp.call_tool("get_meeting_dashboard_state", {"device_id": env.device_id})
                ).structured_content
                assert dash["meeting_id"] == "m_e45801528f5d"
                assert dash["state"]["title"] == "Remote Sync"
                assert dash["state"]["cards"]["action_items"][0]["data"] == {"due_date": "Friday"}

                ctx = (
                    await mcp.call_tool(
                        "get_meeting_intelligence_context", {"device_id": env.device_id}
                    )
                ).structured_content
                assert ctx["meeting_id"] == "m_e45801528f5d"
                assert ctx["device_id"] == env.device_id
                assert ctx["transcript"]["new_segments"][0]["id"] == "sg_1"
                assert ctx["dashboard"]["cards"]["action_items"][0]["data"] == {"due_date": "Friday"}

                # 5. Host permission off -> remote patch_meeting_state blocked
                denied_host = await mcp.call_tool(
                    "patch_meeting_state",
                    {
                        "device_id": env.device_id,
                        "ops": [
                            {
                                "op": "add_item",
                                "card": "decisions",
                                "text": "Ship Friday",
                                "evidence": ["sg_1"],
                            }
                        ],
                    },
                )
                assert denied_host.is_error

                # 6. Enable host permission -> remote intelligence writes succeed end-to-end
                env.host_settings.save_setting(SettingsKey.API_MEETING_INTELLIGENCE, True)

                patched = (
                    await mcp.call_tool(
                        "patch_meeting_state",
                        {
                            "device_id": env.device_id,
                            "pass_kind": "cards",
                            "agent_name": "test-agent",
                            "ops": [
                                {
                                    "op": "add_item",
                                    "card": "decisions",
                                    "text": "Ship Friday",
                                    "evidence": ["sg_1"],
                                }
                            ],
                        },
                    )
                ).structured_content
                assert patched["ok"] is True
                assert patched["applied"] == 1
                assert patched["device_id"] == env.device_id
                assert len(env.client_ctrl.patched) == 1

                act = (
                    await mcp.call_tool(
                        "report_meeting_agent_activity",
                        {"device_id": env.device_id, "label": "Syncing notes", "kind": "writing"},
                    )
                ).structured_content
                assert act["ok"] is True
                assert env.client_ctrl.activities[-1]["label"] == "Syncing notes"

                adj = (
                    await mcp.call_tool(
                        "complete_meeting_note_adjustment",
                        {"device_id": env.device_id, "request_id": "req_1", "applied": 2},
                    )
                ).structured_content
                assert adj["ok"] is True
                assert env.client_ctrl.note_adjustments[-1]["request_id"] == "req_1"

                rep = (
                    await mcp.call_tool(
                        "submit_meeting_custom_report",
                        {
                            "device_id": env.device_id,
                            "title": "Exec Summary",
                            "markdown": "# Summary\nShip Friday.",
                        },
                    )
                ).structured_content
                assert rep["ok"] is True
                assert env.client_ctrl.reports[-1]["title"] == "Exec Summary"

                fin = (
                    await mcp.call_tool(
                        "complete_meeting_finalization",
                        {"device_id": env.device_id, "status": "completed", "message": "Done"},
                    )
                ).structured_content
                assert fin["ok"] is True
                assert env.client_ctrl.finalizations[-1]["status"] == "completed"

                # 7. Revoking client permission immediately blocks writes and names client
                env.flags["meeting_intelligence"] = False
                env.client.refresh()
                _wait_until(
                    lambda: env.host.history.clients()[0]["meeting_intelligence"] is False
                )
                denied_client = await mcp.call_tool(
                    "patch_meeting_state",
                    {
                        "device_id": env.device_id,
                        "ops": [
                            {
                                "op": "add_item",
                                "card": "decisions",
                                "text": "Blocked",
                                "evidence": ["sg_1"],
                            }
                        ],
                    },
                )
                assert denied_client.is_error
                client_err = " ".join(getattr(c, "text", "") for c in denied_client.content)
                assert "DESKTOP-LS3A1VL" in client_err

                # 8. With both history and meeting_intelligence off on client, remote_meetings hides it
                env.flags["history"] = False
                env.client.refresh()
                _wait_until(
                    lambda: env.host.history.clients()[0]["status"] == "sharing_disabled"
                )
                live_hidden = (
                    await mcp.call_tool("get_meeting_live_state", {})
                ).structured_content
                assert live_hidden["remote_meetings"] == []

                read_denied = await mcp.call_tool(
                    "get_meeting_intelligence_context", {"device_id": env.device_id}
                )
                assert read_denied.is_error

                # 9. Turning ONLY meeting_intelligence back on (history still off) allows live meeting reads/writes
                env.flags["meeting_intelligence"] = True
                env.client.refresh()
                _wait_until(
                    lambda: env.host.history.clients()[0]["meeting_intelligence"] is True
                )
                live_mi_only = (
                    await mcp.call_tool("get_meeting_live_state", {})
                ).structured_content
                assert len(live_mi_only["remote_meetings"]) == 1
                assert live_mi_only["remote_meetings"][0]["meeting_id"] == "m_e45801528f5d"

    asyncio.run(exercise())


def test_meeting_notes_prompt_includes_machine_meeting_and_remote_guidance():
    prompt = meeting_notes_prompt(
        machine_name="DESKTOP-LS3A1VL",
        meeting_id="m_e45801528f5d",
    )
    assert "DESKTOP-LS3A1VL" in prompt
    assert "m_e45801528f5d" in prompt
    assert "get_capabilities" in prompt
    assert "remote_meetings" in prompt
    assert "device_id" in prompt
    assert "patch_meeting_state" in prompt


def test_meeting_mode_tab_agent_writes_toggle_and_paired_prompt(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    from ui_qt.widgets import meeting_mode_tab

    class _MemSettings:
        def __init__(self, initial=None):
            self.values = dict(initial or {})

        def load_all_settings(self):
            return dict(self.values)

        def save_setting(self, key, value):
            self.values[key] = value

        def update_settings(self, updates):
            self.values.update(updates)

    app = QApplication.instance() or QApplication([])
    assert app is not None

    saved = _MemSettings({SettingsKey.API_MEETING_INTELLIGENCE: False})
    server = Mock()
    server.status.return_value = ServerStatus("stopped", "MCP is off.", 8767)
    clipboard = Mock()
    pairing = ClientPairing("100.82.22.3", 47821, "AA:BB", "GPU-HOST")

    monkeypatch.setattr(meeting_mode_tab, "settings_manager", saved)
    monkeypatch.setattr("services.agent_mcp.runtime.runtime", server)
    monkeypatch.setattr("services.remote_asr.settings.load_client_pairing", lambda: pairing)
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)

    tab = meeting_mode_tab.MeetingModeTab()
    try:
        # Initially off on a paired client
        assert tab.agent_access_button.value_text() == "Allow writes"
        assert "GPU-HOST" in tab.note_taker_cards[meeting_mode_tab.NoteTaker.OWN].description_label.text()

        # One click enables Act as Meeting Intelligence directly without starting local MCP
        tab.agent_access_button.click()
        assert saved.values[SettingsKey.API_MEETING_INTELLIGENCE] is True
        assert saved.values[SettingsKey.API_LIVE_EVENTS] is True
        server.start.assert_not_called()
        assert tab.agent_access_button.value_text() == "Writes on"
        assert "Ready via GPU-HOST" in tab.note_taker_cards[meeting_mode_tab.NoteTaker.OWN].description_label.text()

        # Simulate active meeting: Copy prompt copies directly with machine & meeting_id
        tab._live_meeting_id = "m_live_remote_99"
        tab.agent_prompt_button.click()
        (copied,), _ = clipboard.setText.call_args
        assert socket.gethostname() in copied
        assert "m_live_remote_99" in copied
        assert "device_id" in copied

        # Clicking Writes on again turns Act as Meeting Intelligence back off
        tab.agent_access_button.click()
        assert saved.values[SettingsKey.API_MEETING_INTELLIGENCE] is False
        assert tab.agent_access_button.value_text() == "Allow writes"
    finally:
        tab.close()
        tab.deleteLater()
