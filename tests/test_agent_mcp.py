"""Exercise MCP over HTTP with the official client and disposable saved history."""

import asyncio
import json
import socket
import sys
import time

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from services.agent_mcp.app import create_app
from services.agent_mcp.runtime import CREDENTIAL_NAME, McpRuntime, _token_store_error
from services.storage.credentials import CredentialStore, memory_backend, store
from services.storage.database import DatabaseManager
from services.storage.models import MeetingSegment, MeetingSession, TranscriptionHistory
from services.settings import SettingsKey, SettingsManager

TOKEN = "mcp-test-token-" + "a" * 32
DATE = "2026-09-01T12:00:00+00:00"


@pytest.fixture
def mcp_database(tmp_path):
    path = tmp_path / "mcp history.db"
    db = DatabaseManager(str(path))
    with db.get_session() as session:
        session.add_all(
            [
                TranscriptionHistory(
                    id="h_local",
                    text="Launch Friday",
                    raw_text="raw launch",
                    timestamp=DATE,
                    model="test",
                    audio_file="private-marker",
                ),
                TranscriptionHistory(
                    id="h_remote",
                    text="Launch remote",
                    timestamp=DATE,
                    model="test",
                    origin_device_id="other-computer",
                ),
                MeetingSession(
                    id="m_a",
                    title="Launch plan",
                    status="ended",
                    started_at=DATE,
                    host_token="private-marker",
                    guest_token="private-marker",
                    spool_dir="private-marker",
                    state_seq=1,
                    state_json=json.dumps(
                        {
                            "rolling_summary": "Launch Friday",
                            "rolling_summary_evidence": ["sg_a"],
                            "cards": {
                                "action_items": [{
                                    "id": "it_a",
                                    "text": "Send launch checklist",
                                    "data": {"deadline": "Friday", "due_date": "Monday"},
                                }],
                                "user_notes": [{
                                    "id": "note_a",
                                    "author_type": "user",
                                    "data": {
                                        "kind": "term_correction",
                                        "selected_text": "Launch a",
                                        "replacement": "Launch Alpha",
                                    },
                                }],
                            },
                        }
                    ),
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                MeetingSegment(
                    id=f"sg_{letter}",
                    meeting_id="m_a",
                    text=f"Launch {letter}",
                    start_s=number * 5,
                    end_s=number * 5 + 3,
                    channel="mic",
                    created_at=DATE,
                    speaker_participant_id="p_a",
                )
                for number, letter in enumerate("abc")
            ]
        )
    yield path
    db.close()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(server, state):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = server.status()
        if status.state == state:
            return status
        if status.state == "error" and state != "error":
            pytest.fail(status.message)
        time.sleep(0.02)
    pytest.fail(f"Expected {state}, got {server.status()}")


@pytest.fixture
def mcp_settings(tmp_path):
    return SettingsManager(str(tmp_path / "mcp-settings.json"))


@pytest.fixture
def running_server(mcp_database, mcp_settings):
    credentials = CredentialStore(memory_backend)
    server = McpRuntime(mcp_database, credentials=credentials, settings=mcp_settings)
    server.start(free_port())
    try:
        wait_for(server, "running")
        yield server, credentials
    finally:
        server.stop(wait=True)


def test_authenticated_boundary_and_disable(mcp_database):
    enabled = True
    app = create_app(mcp_database, TOKEN, enabled=lambda: enabled)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
        headers = {
            "Authorization": f"Bearer {TOKEN}",
            "Accept": "application/json, text/event-stream",
        }
        assert client.post("/mcp", json=payload).status_code == 401
        assert (
            client.post(
                "/mcp",
                json=payload,
                headers={**headers, "Origin": "https://example.com"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/mcp", json=payload, headers={**headers, "Host": "evil.example"}
            ).status_code
            == 403
        )
        response = client.post("/mcp", json=payload, headers=headers)
        assert response.status_code == 200
        assert response.json()["result"]["serverInfo"]["name"] == "OpenWhisper"
        assert response.headers["cache-control"] == "no-store"
        enabled = False
        assert client.post("/mcp", json=payload, headers=headers).status_code == 503
        assert client.get("/v1/transcriptions", headers=headers).status_code == 503


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_official_client_discovery_retrieval_and_validation(running_server, mode):
    server, _ = running_server

    async def exercise():
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {server.token()}"}, trust_env=False
        ) as http:
            transport = streamable_http_client(server.status().url, http_client=http)
            async with Client(transport, mode=mode) as client:
                tools = (await client.list_tools()).tools
                assert {tool.name for tool in tools} == {
                    "get_status",
                    "search_history",
                    "list_transcriptions",
                    "get_transcription",
                    "list_meetings",
                    "get_meeting",
                    "list_meeting_segments",
                    "get_meeting_segment",
                    "get_meeting_insights",
                    "get_capabilities",
                    "get_settings",
                    "update_settings",
                    "retitle_transcription",
                    "retitle_meeting",
                    "get_record_annotation",
                    "set_record_annotation",
                    "delete_record_annotation",
                    "list_annotations",
                    "list_tags",
                    "organize_records",
                    "get_history_digest",
                    "get_live_state",
                    "list_actions",
                    "run_action",
                    "start_dictation",
                    "stop_dictation",
                    "cancel_dictation",
                    "recent_events",
                    "notify_user",
                    "list_profiles",
                    "list_transforms",
                    "run_transform",
                    "transcribe_audio_file",
                    "get_meeting_live_state",
                    "get_meeting_dashboard_state",
                    "start_meeting",
                    "pause_meeting",
                    "resume_meeting",
                    "end_meeting",
                    "background_meeting",
                    "retry_meeting_finalization",
                    "manage_recovered_meeting",
                    "open_meeting_view",
                    "update_live_meeting",
                    "manage_meeting_card_item",
                    "manage_meeting_question",
                    "update_meeting_transcript_or_speaker",
                    "request_meeting_note_adjustment",
                    "request_meeting_custom_report",
                    "undo_live_meeting_action",
                    "get_meeting_intelligence_context",
                    "patch_meeting_state",
                    "report_meeting_agent_activity",
                    "complete_meeting_note_adjustment",
                    "complete_meeting_finalization",
                    "submit_meeting_custom_report",
                    "list_walkthroughs",
                    "get_walkthrough",
                    "start_walkthrough",
                    "finish_walkthrough",
                    "cancel_walkthrough",
                    "set_walkthrough_paused",
                    "snap_walkthrough",
                    "choose_walkthrough_snap_mode",
                    "edit_walkthrough_shots",
                    "take_screenshot",
                    "run_walkthrough_writeup",
                    "get_personalization_summary",
                    "list_dictionary",
                    "add_dictionary_term",
                    "bulk_add_dictionary_terms",
                    "remove_dictionary_term",
                    "list_snippets",
                    "upsert_snippet",
                    "bulk_upsert_snippets",
                    "delete_snippet",
                    "get_app_styles",
                    "set_app_style_tone",
                    "set_app_style_override",
                    "remove_app_style_override",
                    "list_walkthrough_styles",
                    "upsert_walkthrough_style",
                    "delete_walkthrough_style",
                    "list_languages",
                    "set_active_language",
                    "set_quick_record_profile",
                    "list_cleanup_rules",
                    "add_cleanup_rule",
                    "update_cleanup_rule",
                    "remove_cleanup_rule",
                    "get_engine_status",
                    "list_models",
                    "select_model",
                    "download_model",
                    "list_audio_devices",
                    "select_audio_device",
                    "get_remote_status",
                    "reconnect_remote",
                    "control_window",
                }
                writes = {
                    "update_settings",
                    "retitle_transcription",
                    "retitle_meeting",
                    "set_record_annotation",
                    "delete_record_annotation",
                    "organize_records",
                    "run_action",
                    "start_dictation",
                    "stop_dictation",
                    "cancel_dictation",
                    "notify_user",
                    "run_transform",
                    "transcribe_audio_file",
                    "start_meeting",
                    "pause_meeting",
                    "resume_meeting",
                    "end_meeting",
                    "background_meeting",
                    "retry_meeting_finalization",
                    "manage_recovered_meeting",
                    "open_meeting_view",
                    "update_live_meeting",
                    "manage_meeting_card_item",
                    "manage_meeting_question",
                    "update_meeting_transcript_or_speaker",
                    "request_meeting_note_adjustment",
                    "request_meeting_custom_report",
                    "undo_live_meeting_action",
                    "patch_meeting_state",
                    "report_meeting_agent_activity",
                    "complete_meeting_note_adjustment",
                    "complete_meeting_finalization",
                    "submit_meeting_custom_report",
                    "start_walkthrough",
                    "finish_walkthrough",
                    "cancel_walkthrough",
                    "set_walkthrough_paused",
                    "snap_walkthrough",
                    "choose_walkthrough_snap_mode",
                    "edit_walkthrough_shots",
                    "take_screenshot",
                    "run_walkthrough_writeup",
                    "add_dictionary_term",
                    "bulk_add_dictionary_terms",
                    "remove_dictionary_term",
                    "upsert_snippet",
                    "bulk_upsert_snippets",
                    "delete_snippet",
                    "set_app_style_tone",
                    "set_app_style_override",
                    "remove_app_style_override",
                    "upsert_walkthrough_style",
                    "delete_walkthrough_style",
                    "set_active_language",
                    "set_quick_record_profile",
                    "add_cleanup_rule",
                    "update_cleanup_rule",
                    "remove_cleanup_rule",
                    "select_model",
                    "download_model",
                    "select_audio_device",
                    "reconnect_remote",
                    "control_window",
                }
                assert all(
                    tool.annotations.read_only_hint == (tool.name not in writes)
                    for tool in tools
                )
                status = await client.call_tool("get_status", {})
                assert not status.is_error
                search = await client.call_tool(
                    "search_history", {"q": "launch", "limit": 1}
                )
                assert not search.is_error
                page = search.structured_content
                assert len(page["items"]) == 1
                assert page["next_cursor"]
                next_page = await client.call_tool(
                    "search_history",
                    {
                        "q": "launch",
                        "limit": 1,
                        "cursor": page["next_cursor"],
                    },
                )
                assert next_page.structured_content["items"] != page["items"]
                corrected = await client.call_tool("search_history", {"q": "Alpha"})
                hit, = corrected.structured_content["items"]
                assert hit["id"] == "sg_a" and hit["matched_field"] == "corrected_text"
                local = await client.call_tool("list_transcriptions", {})
                assert [item["id"] for item in local.structured_content["items"]] == [
                    "h_local"
                ]
                remote = await client.call_tool(
                    "get_transcription", {"record_id": "h_remote"}
                )
                assert remote.is_error
                remote = await client.call_tool(
                    "get_transcription",
                    {"record_id": "h_remote", "include_remote": True},
                )
                assert not remote.is_error
                for name, args in [
                    ("get_transcription", {"record_id": "h_local"}),
                    ("list_meetings", {}),
                    ("get_meeting", {"meeting_id": "m_a"}),
                    (
                        "list_meeting_segments",
                        {"meeting_id": "m_a", "start_s": 5, "end_s": 10},
                    ),
                    (
                        "get_meeting_segment",
                        {"meeting_id": "m_a", "segment_id": "sg_a"},
                    ),
                    ("get_meeting_insights", {"meeting_id": "m_a"}),
                ]:
                    result = await client.call_tool(name, args)
                    assert not result.is_error, result
                    assert "private-marker" not in result.model_dump_json()
                    if name == "get_meeting_segment":
                        segment = result.structured_content
                        assert segment["text"] == "Launch a"
                        assert segment["corrected_text"] == "Launch Alpha"
                        assert segment["is_corrected"] and segment["state_seq"] == 1
                    if name == "get_meeting_insights":
                        data = result.structured_content["cards"][0]["data"]
                        assert data["due_date"] == "Friday" and "deadline" not in data
                for name, args in [
                    ("search_history", {"q": " "}),
                    ("search_history", {"q": "launch", "limit": 101}),
                    ("search_history", {"q": "launch", "since": "2026-09-01T00:00:00"}),
                    ("search_history", {"q": "launch", "cursor": "broken"}),
                    (
                        "list_meeting_segments",
                        {"meeting_id": "m_a", "start_s": 10, "end_s": 1},
                    ),
                    ("get_meeting", {"meeting_id": "missing"}),
                    ("get_meeting", {"meeting_id": "../status"}),
                ]:
                    assert (await client.call_tool(name, args)).is_error

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_control_permissions_writes_and_live_revocation(
    running_server, mcp_settings, mode
):
    server, _ = running_server

    async def exercise():
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {server.token()}"}, trust_env=False
        ) as http:
            async with Client(
                streamable_http_client(server.status().url, http_client=http), mode=mode
            ) as client:
                caps = (
                    await client.call_tool("get_capabilities", {})
                ).structured_content
                assert caps == {
                    "retitle_transcriptions": False,
                    "retitle_meetings": False,
                    "manage_annotations": False,
                    "settings_access": False,
                    "writable_settings": [],
                    "live_events": True,
                    "run_actions": False,
                    "control_recording": False,
                    "text_filters": False,
                    "agent_prompts": False,
                    "control_meetings": False,
                    "meeting_intelligence": False,
                    "read_walkthroughs": False,
                    "control_walkthroughs": False,
                    "manage_personalization": False,
                    "manage_cleanup_rules": False,
                    "control_app": False,
                    "mcp_events": False,
                }
                assert (await client.call_tool("get_status", {})).structured_content[
                    "read_only"
                ] is True
                for name, args in (
                    ("get_settings", {}),
                    ("update_settings", {"changes": {SettingsKey.AUTO_PASTE: False}}),
                    (
                        "retitle_transcription",
                        {"record_id": "h_local", "title": "Project plan"},
                    ),
                    (
                        "retitle_meeting",
                        {"meeting_id": "m_a", "title": "Project meeting"},
                    ),
                    (
                        "set_record_annotation",
                        {
                            "record_kind": "transcription",
                            "record_id": "h_local",
                            "summary": "Blocked note",
                        },
                    ),
                ):
                    assert (await client.call_tool(name, args)).is_error

                mcp_settings.update_settings(
                    {
                        SettingsKey.MCP_RETITLE_TRANSCRIPTIONS: True,
                        SettingsKey.MCP_RETITLE_MEETINGS: True,
                        SettingsKey.MCP_SETTINGS_ACCESS: True,
                        SettingsKey.MCP_WRITABLE_SETTINGS: {
                            SettingsKey.AUTO_PASTE: True,
                            SettingsKey.UI_FONT_SCALE: True,
                        },
                        "api_key": "private-marker",
                    }
                )
                settings = await client.call_tool("get_settings", {})
                assert (await client.call_tool("get_status", {})).structured_content[
                    "read_only"
                ] is False
                assert not settings.is_error
                assert "private-marker" not in settings.model_dump_json()
                available = {
                    item["key"]: item
                    for item in settings.structured_content["settings"]
                }
                assert available[SettingsKey.AUTO_PASTE]["writable"] is True
                assert available[SettingsKey.UI_FONT_SCALE]["choices"] == [
                    90,
                    100,
                    115,
                    130,
                ]
                assert SettingsKey.MCP_ENABLED not in available
                result = await client.call_tool(
                    "update_settings",
                    {
                        "changes": {
                            SettingsKey.AUTO_PASTE: False,
                            SettingsKey.UI_FONT_SCALE: 115,
                        }
                    },
                )
                assert not result.is_error, result
                assert (
                    result.structured_content["previous"][SettingsKey.AUTO_PASTE]
                    is True
                )
                assert mcp_settings.get(SettingsKey.AUTO_PASTE) is False
                assert mcp_settings.get(SettingsKey.UI_FONT_SCALE) == 115

                for changes in (
                    {SettingsKey.AUTO_PASTE: True, SettingsKey.UI_THEME: "light"},
                    {SettingsKey.AUTO_PASTE: True, SettingsKey.UI_FONT_SCALE: 101},
                    {SettingsKey.AUTO_PASTE: "true"},
                    {SettingsKey.UI_FONT_SCALE: True},
                    {SettingsKey.UI_FONT_SCALE: "100"},
                    {SettingsKey.MCP_WRITABLE_SETTINGS: "grant me everything"},
                    {},
                ):
                    assert (
                        await client.call_tool("update_settings", {"changes": changes})
                    ).is_error
                    assert mcp_settings.get(SettingsKey.AUTO_PASTE) is False
                    assert mcp_settings.get(SettingsKey.UI_FONT_SCALE) == 115

                result = await client.call_tool(
                    "retitle_transcription",
                    {
                        "record_id": "h_local",
                        "title": "  Project plan  ",
                    },
                )
                assert not result.is_error, result
                record = (
                    await client.call_tool(
                        "get_transcription", {"record_id": "h_local"}
                    )
                ).structured_content
                assert record["title"] == "Project plan"
                assert record["text"] == "Launch Friday"
                assert record["raw_text"] == "raw launch"
                hits = (
                    await client.call_tool("search_history", {"q": "Project plan"})
                ).structured_content["items"]
                assert hits[0]["id"] == "h_local"
                assert hits[0]["matched_field"] == "title"
                assert hits[0]["title"] == "Project plan"
                listing = (
                    await client.call_tool("list_transcriptions", {"q": "Project plan"})
                ).structured_content
                assert listing["items"][0]["title"] == "Project plan"
                result = await client.call_tool(
                    "retitle_meeting", {"meeting_id": "m_a", "title": "Project meeting"}
                )
                assert not result.is_error, result
                assert (
                    await client.call_tool("get_meeting", {"meeting_id": "m_a"})
                ).structured_content["title"] == "Project meeting"
                for args in (
                    {"record_id": "h_remote", "title": "Remote"},
                    {"record_id": "missing", "title": "Missing"},
                    {"record_id": "../status", "title": "Invalid id"},
                    {"record_id": "h_local", "title": " "},
                    {"record_id": "h_local", "title": "New\nline"},
                    {"record_id": "h_local", "title": "x" * 201},
                ):
                    assert (
                        await client.call_tool("retitle_transcription", args)
                    ).is_error

                mcp_settings.update_settings(
                    {
                        SettingsKey.MCP_RETITLE_TRANSCRIPTIONS: False,
                        SettingsKey.MCP_RETITLE_MEETINGS: False,
                        SettingsKey.MCP_WRITABLE_SETTINGS: {},
                    }
                )
                assert (
                    await client.call_tool(
                        "retitle_transcription",
                        {"record_id": "h_local", "title": "Blocked"},
                    )
                ).is_error
                assert (
                    await client.call_tool(
                        "retitle_meeting", {"meeting_id": "m_a", "title": "Blocked"}
                    )
                ).is_error
                assert (
                    await client.call_tool(
                        "update_settings", {"changes": {SettingsKey.AUTO_PASTE: True}}
                    )
                ).is_error
                mcp_settings.save_setting(SettingsKey.MCP_SETTINGS_ACCESS, False)
                assert (await client.call_tool("get_settings", {})).is_error

    asyncio.run(exercise())


def test_runtime_restart_uses_saved_token_and_releases_port(running_server):
    server, credentials = running_server
    token, port = server.token(), server.status().port
    assert credentials.get(CREDENTIAL_NAME) == token
    server.stop(wait=True)
    assert server.status().state == "stopped"
    assert not server.token()
    server.start(port)
    wait_for(server, "running")
    assert server.token() == token


@pytest.mark.parametrize("saved_token", [None, TOKEN])
def test_desktop_restore_uses_default_credentials_and_restarts(
    mcp_database, mcp_settings, monkeypatch, saved_token
):
    from config import config

    monkeypatch.setattr(config, "DATABASE_FILE", str(mcp_database))
    credentials = store()
    if saved_token is not None:
        credentials.set(CREDENTIAL_NAME, saved_token)
    port = free_port()
    mcp_settings.update_settings(
        {SettingsKey.MCP_ENABLED: True, SettingsKey.MCP_PORT: port}
    )
    for _ in range(2):
        server = McpRuntime()
        server.restore(mcp_settings)
        try:
            wait_for(server, "running")
            token = server.token()
            assert token
            assert token == credentials.get(CREDENTIAL_NAME)
            if saved_token is not None:
                assert token == saved_token
            saved_token = token
            with httpx2.Client(trust_env=False) as client:
                url = f"http://127.0.0.1:{port}/v1/status"
                assert client.get(url).status_code == 401
                assert (
                    client.get(
                        url, headers={"Authorization": f"Bearer {token}"}
                    ).status_code
                    == 200
                )
        finally:
            server.stop(wait=True)
        assert server.status().state == "stopped"
        assert not server.token()


def test_occupied_port_and_missing_database_are_recoverable(mcp_database):
    credentials = CredentialStore(memory_backend)
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        server = McpRuntime(mcp_database, credentials=credentials)
        server.start(occupied.getsockname()[1])
        assert "port" in wait_for(server, "error").message
        assert not server.token()
    server.start(free_port())
    try:
        wait_for(server, "running")
    finally:
        server.stop(wait=True)
    missing = McpRuntime(mcp_database.parent / "missing.db", credentials=credentials)
    missing.start(free_port())
    assert "database" in wait_for(missing, "error").message


@pytest.fixture
def linux_store(monkeypatch):
    """Copy about a missing store names GNOME Keyring or KWallet only on Linux."""
    monkeypatch.setattr(sys, "platform", "linux")


def test_token_store_error_names_a_missing_store_not_an_unlock(linux_store):
    missing = CredentialStore(
        lambda: (_ for _ in ()).throw(RuntimeError("Secret Service not available"))
    )
    assert "No system credential store was found" in _token_store_error(missing)
    assert "Unlock" not in _token_store_error(missing)

    hung = CredentialStore(
        lambda: (_ for _ in ()).throw(RuntimeError("the system keyring did not respond"))
    )
    assert "did not respond" in _token_store_error(hung)

    locked = CredentialStore(
        lambda: (_ for _ in ()).throw(RuntimeError("The collection is locked"))
    )
    assert "Unlock your system credential store" in _token_store_error(locked)
    assert "Unlock" in _token_store_error(CredentialStore(memory_backend))


def test_failed_credentials_do_not_start_listener(mcp_database, linux_store):
    def unavailable():
        raise RuntimeError("Secret Service not available")

    server = McpRuntime(mcp_database, credentials=CredentialStore(unavailable))
    server.start(free_port())
    message = wait_for(server, "error").message
    assert "No system credential store was found" in message
    assert "Unlock" not in message
    assert not server.token()


def test_locked_credential_store_asks_to_unlock(mcp_database):
    def locked():
        raise RuntimeError("The collection is locked")

    server = McpRuntime(mcp_database, credentials=CredentialStore(locked))
    server.start(free_port())
    assert "Unlock your system credential store" in wait_for(server, "error").message
    assert not server.token()


def test_retry_starts_after_the_credential_store_appears(mcp_database, linux_store):
    """A store that was missing at first probe must be seen again on Retry."""
    from services.storage.credentials import SERVICE_NAME

    available = {"now": False}
    values = {}

    class _AppearingBackend:
        def get_password(self, service, username):
            return values.get((service, username))

        def set_password(self, service, username, password):
            values[(service, username)] = password

        def delete_password(self, service, username):
            values.pop((service, username), None)

    def factory():
        if not available["now"]:
            raise RuntimeError("Secret Service not available")
        return _AppearingBackend(), "Secret Service"

    credentials = CredentialStore(factory)
    values[(SERVICE_NAME, CREDENTIAL_NAME)] = TOKEN
    server = McpRuntime(mcp_database, credentials=credentials)
    port = free_port()
    server.start(port)
    assert "No system credential store was found" in wait_for(server, "error").message
    assert not server.token()

    available["now"] = True
    server.start(port)
    try:
        wait_for(server, "running")
        assert server.token() == TOKEN
    finally:
        server.stop(wait=True)


def test_tailscale_host_checks_auth_origin_and_peer(mcp_database):
    host = "100.82.22.3"
    app = create_app(mcp_database, TOKEN, allowed_hosts=(host, "jed.example.ts.net"))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    with TestClient(
        app, base_url=f"http://{host}", client=("100.65.148.53", 1234)
    ) as client:
        assert client.get("/v1/status").status_code == 401
        assert client.get("/v1/status", headers=headers).status_code == 200
        assert (
            client.get(
                "/v1/status", headers={**headers, "Host": "100.82.22.4"}
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/v1/status", headers={**headers, "Origin": f"http://{host}"}
            ).status_code
            == 403
        )
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "remote-test", "version": "1"},
            },
        }
        response = client.post(
            "/mcp",
            json=payload,
            headers={**headers, "Accept": "application/json, text/event-stream"},
        )
        assert response.status_code == 200
    app = create_app(mcp_database, TOKEN, allowed_hosts=(host,))
    with TestClient(
        app, base_url=f"http://{host}", client=("192.168.1.10", 1234)
    ) as client:
        assert client.get("/v1/status", headers=headers).status_code == 403
    app = create_app(mcp_database, TOKEN)
    with TestClient(app, base_url=f"http://{host}") as client:
        assert client.get("/v1/status", headers=headers).status_code == 403


def test_tailscale_listener_keeps_local_access_and_releases_both_ports(
    mcp_database, mcp_settings, monkeypatch
):
    from services.agent_mcp import runtime as runtime_module

    # A second loopback address exercises the two real sockets without a VPN.
    monkeypatch.setattr(
        runtime_module,
        "_tailscale_address",
        lambda: ("127.0.0.2", "host.example.ts.net"),
    )
    port = free_port()
    mcp_settings.update_settings(
        {
            SettingsKey.MCP_ENABLED: True,
            SettingsKey.MCP_PORT: port,
            SettingsKey.MCP_TAILSCALE_ENABLED: True,
        }
    )
    server = McpRuntime(mcp_database, credentials=CredentialStore(memory_backend))
    server.restore(mcp_settings)
    try:
        status = wait_for(server, "running")
        assert status.remote_url == f"http://127.0.0.2:{port}/mcp"
        with httpx2.Client(trust_env=False) as client:
            for host in ("127.0.0.1", "127.0.0.2"):
                response = client.get(
                    f"http://{host}:{port}/v1/status",
                    headers={"Authorization": f"Bearer {server.token()}"},
                )
                assert response.status_code == 200
    finally:
        server.stop(wait=True)
    assert not server.status().remote_url
    for host in ("127.0.0.1", "127.0.0.2"):
        with socket.socket() as sock:
            sock.bind((host, port))


@pytest.fixture
def bound_sockets(monkeypatch):
    """Every socket bound in this process during the test, with its address.

    Whether a port is free is shared with every other process, so binding it
    afterwards fails whenever another xdist worker's listener or TIME_WAIT sits
    on the same number. These tests ask about the runtime's own sockets.
    """
    bound = []

    class RecordingSocket(socket.socket):
        def bind(self, address):
            bound.append((address, self))
            super().bind(address)

    monkeypatch.setattr(socket, "socket", RecordingSocket)
    return bound


def test_tailscale_bind_failure_releases_loopback_socket(
    mcp_database, monkeypatch, bound_sockets
):
    import services.agent_mcp.runtime as runtime_module

    # TEST-NET-1 is on no interface, so the second bind fails the way it does
    # when the Tailscale address vanishes between status and listen.
    monkeypatch.setattr(
        runtime_module, "_tailscale_address", lambda: ("192.0.2.1", "jed.example")
    )
    port = free_port()
    server = McpRuntime(mcp_database, credentials=CredentialStore(memory_backend))
    server.start(port, tailscale=True)
    assert "port" in wait_for(server, "error").message
    server.stop()
    listeners = [(address, sock) for address, sock in bound_sockets if address[1] == port]
    assert [address for address, _ in listeners] == [
        ("127.0.0.1", port),
        ("192.0.2.1", port),
    ]
    assert all(sock.fileno() == -1 for _, sock in listeners)


def test_unavailable_tailscale_does_not_start_or_fall_back(
    mcp_database, monkeypatch, bound_sockets
):
    from services.remote_asr import tailscale

    for status in (
        tailscale.TailscaleStatus("stopped"),
        tailscale.TailscaleStatus("running", address="192.168.1.3"),
    ):
        monkeypatch.setattr(tailscale, "status", lambda: status)
        server = McpRuntime(mcp_database, credentials=CredentialStore(memory_backend))
        port = free_port()
        server.start(port, tailscale=True)
        assert "Tailscale" in wait_for(server, "error").message
        assert not server.token() and not server.status().remote_url
        assert not [address for address, _ in bound_sockets if address[1] == port]
