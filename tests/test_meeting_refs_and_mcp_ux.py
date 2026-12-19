"""Tests for meeting human references (M-001), enriched MCP/API responses, and start_meeting titles."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from meeting.call_detection.models import CallCandidate, CallSource
from meeting.persist.repository import SqlMeetingRepository
from meeting.refs import (
    assign_meeting_numbers,
    format_meeting_ref,
    meeting_display_title_fallback,
    meeting_preview_snippet,
    parse_meeting_ref,
)
from services.agent_api.app import create_app as create_history_app
from services.agent_mcp.controls import AgentControls
from services.automation import app_control_ext as ext
from services.storage.database import DatabaseManager
from services.storage.models import MeetingSegment, MeetingSession
from services.settings import SettingsKey, SettingsManager

TOKEN = "meeting-ux-token-" + "b" * 32


# ---------------------------------------------------------------------------
# 1. Pure ref formatting, parsing, numbering, and display-title fallbacks
# ---------------------------------------------------------------------------


def test_parse_and_format_meeting_ref():
    assert format_meeting_ref(1) == "M-001"
    assert format_meeting_ref(42) == "M-042"
    assert format_meeting_ref(1234) == "M-1234"
    assert format_meeting_ref(0) == ""
    assert format_meeting_ref(None) == ""

    for raw, expected in [
        ("M-001", 1),
        ("m-1", 1),
        ("M007", 7),
        ("#M-012", 12),
        ("#M012", 12),
        ("#001", 1),
        ("#5", 5),
        ("001", 1),
        ("15", 15),
        ("meeting-3", 3),
        ("mtg_004", 4),
    ]:
        assert parse_meeting_ref(raw) == expected, raw

    # Never misparse canonical 12-hex meeting IDs (even all-digit ones) or invalid values.
    for invalid in ("", "0", "-1", "M-0", "m_012345678901", "m_a1b2c3d4e5f6", "latest", "active"):
        assert parse_meeting_ref(invalid) is None, invalid


def test_assign_meeting_numbers_preserves_saved_and_skips_remote():
    rows = [
        {"id": "m_old", "started_at": "2026-09-01T10:00:00Z", "meeting_number": None, "origin_device_id": None},
        {"id": "m_remote", "started_at": "2026-09-01T11:00:00Z", "meeting_number": None, "origin_device_id": "laptop"},
        {"id": "m_saved", "started_at": "2026-09-02T10:00:00Z", "meeting_number": 5, "origin_device_id": None},
        {"id": "m_mid", "started_at": "2026-09-01T12:00:00Z", "meeting_number": None, "origin_device_id": None},
    ]
    assigned = assign_meeting_numbers(rows)
    assert assigned == {"m_old": 1, "m_mid": 2, "m_saved": 5}
    assert "m_remote" not in assigned


def test_display_title_and_preview_fallbacks():
    assert meeting_display_title_fallback({"title": "Q3 Sync", "status": "ended"}) == "Q3 Sync"
    assert meeting_display_title_fallback(
        {"title": "", "status": "ended"},
        {"topic": {"current": "API Migration"}},
    ) == "API Migration"
    assert meeting_display_title_fallback({"title": "", "status": "failed"}) == "Failed meeting"
    fallback = meeting_display_title_fallback({"title": "", "status": "ended", "started_at": "2026-09-01T12:00:00Z"})
    assert fallback.startswith("Meeting 2026-")

    assert meeting_preview_snippet({"rolling_summary": "Agreed on Friday."}, "Ignored transcript") == "Agreed on Friday."
    assert meeting_preview_snippet({"topic": {"current": "Design sync"}}, "Ignored transcript") == "Design sync"
    assert meeting_preview_snippet({}, "First spoken line here.") == "First spoken line here."


# ---------------------------------------------------------------------------
# 2. DB v20 -> v21 migration and repository monotonic allocation
# ---------------------------------------------------------------------------


def test_v20_to_v21_migration_backfills_local_meeting_numbers_and_preserves_monotonicity(tmp_path):
    db_path = tmp_path / "v20.db"
    db = DatabaseManager(str(db_path))
    with db.get_session() as session:
        session.add_all(
            [
                MeetingSession(
                    id="m_second",
                    meeting_number=None,
                    title="Second",
                    status="ended",
                    started_at="2026-09-02T12:00:00Z",
                    host_token="h",
                    guest_token="g",
                    spool_dir="s",
                ),
                MeetingSession(
                    id="m_first",
                    meeting_number=None,
                    title="First",
                    status="ended",
                    started_at="2026-09-01T12:00:00Z",
                    host_token="h",
                    guest_token="g",
                    spool_dir="s",
                ),
                MeetingSession(
                    id="m_remote",
                    meeting_number=None,
                    title="Remote",
                    status="ended",
                    started_at="2026-09-01T10:00:00Z",
                    host_token="h",
                    guest_token="g",
                    spool_dir="s",
                    origin_device_id="peer-1",
                ),
            ]
        )
    db.close()

    # Downgrade schema_version to 20 and simulate pre-v21 table without meeting_number backfill.
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.execute("UPDATE meeting_sessions SET meeting_number = NULL")
        conn.execute("UPDATE schema_version SET version = 20")

    migrated = DatabaseManager(str(db_path))
    try:
        repo = SqlMeetingRepository(migrated)
        first = repo.get_meeting("m_first")
        second = repo.get_meeting("m_second")
        remote = repo.get_meeting("m_remote")
        assert first["meeting_number"] == 1 and first["ref"] == "M-001"
        assert second["meeting_number"] == 2 and second["ref"] == "M-002"
        assert remote["meeting_number"] is None and remote["ref"] == ""

        # Deleting M-001 keeps M-002 stable and the next created meeting gets M-003.
        repo.delete_meeting("m_first")
        repo.create_meeting(
            id="m_third",
            title="Third",
            status="ended",
            started_at="2026-09-03T12:00:00Z",
            host_token="h",
            guest_token="g",
            spool_dir="s",
        )
        assert repo.get_meeting("m_second")["ref"] == "M-002"
        assert repo.get_meeting("m_third")["ref"] == "M-003"
        assert repo.resolve_meeting_id("M-002") == "m_second"
        assert repo.resolve_meeting_id("latest") == "m_third"
    finally:
        migrated.close()


# ---------------------------------------------------------------------------
# 3. Enriched History API + MCP controls + flexible meeting lookup
# ---------------------------------------------------------------------------


@pytest.fixture
def meeting_ux_env(tmp_path):
    db_path = tmp_path / "ux.db"
    db = DatabaseManager(str(db_path))
    repo = SqlMeetingRepository(db)

    repo.create_meeting(
        id="m_untitled_topic",
        title="",
        status="ended",
        started_at="2026-09-01T10:00:00+00:00",
        ended_at="2026-09-01T10:15:30+00:00",
        paused_total_s=30.0,
        host_token="h1",
        guest_token="g1",
        spool_dir="s1",
        state_seq=3,
        state_json=json.dumps({
            "title": "",
            "topic": {"current": "Design System Audit"},
            "rolling_summary": "Reviewed button tokens and contrast ratios.",
        }),
    )
    repo.create_meeting(
        id="m_local_only",
        title="",
        status="ended",
        started_at="2026-09-02T14:00:00+00:00",
        ended_at="2026-09-02T14:10:00+00:00",
        paused_total_s=0.0,
        host_token="h2",
        guest_token="g2",
        spool_dir="s2",
        state_seq=1,
        state_json=None,
    )
    repo.create_meeting(
        id="m_live_now",
        title="Weekly Standup",
        status="active",
        started_at="2026-09-03T09:00:00+00:00",
        ended_at=None,
        paused_total_s=0.0,
        host_token="h3",
        guest_token="g3",
        spool_dir="s3",
        state_seq=2,
        state_json=json.dumps({"title": "Weekly Standup", "status": "active"}),
    )
    repo.create_meeting(
        id="m_remote_copy",
        title="Remote Sync",
        status="ended",
        started_at="2026-09-04T09:00:00+00:00",
        ended_at="2026-09-04T09:05:00+00:00",
        host_token="h4",
        guest_token="g4",
        spool_dir="s4",
        origin_device_id="peer-laptop",
        origin_device_name="Laptop",
    )

    with db.get_session() as session:
        session.add_all(
            [
                MeetingSegment(
                    id="sg_1",
                    meeting_id="m_untitled_topic",
                    start_s=0.0,
                    end_s=5.0,
                    text="Let's audit the primary buttons.",
                    channel="mic",
                    created_at="2026-09-01T10:00:05+00:00",
                ),
                MeetingSegment(
                    id="sg_2",
                    meeting_id="m_local_only",
                    start_s=0.0,
                    end_s=4.0,
                    text="Offline notes about deployment checklist.",
                    channel="mic",
                    created_at="2026-09-02T14:00:04+00:00",
                ),
                MeetingSegment(
                    id="sg_3",
                    meeting_id="m_local_only",
                    start_s=5.0,
                    end_s=9.0,
                    text="Remember to rotate the signing key.",
                    channel="loopback",
                    created_at="2026-09-02T14:00:09+00:00",
                ),
            ]
        )

    settings = SettingsManager(str(tmp_path / "settings.json"))
    settings.save_setting(SettingsKey.MCP_RETITLE_MEETINGS, True)
    settings.save_setting(SettingsKey.MCP_MANAGE_ANNOTATIONS, True)
    controls = AgentControls(db_path, settings)

    with TestClient(
        create_history_app(db_path, TOKEN),
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as client:
        yield client, controls, db, repo
    db.close()


def test_list_and_get_meetings_are_enriched_and_resolve_refs(meeting_ux_env):
    client, _controls, _db, _repo = meeting_ux_env

    page = client.get("/v1/meetings").json()
    by_id = {item["id"]: item for item in page["items"]}
    assert set(by_id) == {"m_untitled_topic", "m_local_only", "m_live_now"}

    # M-001: untitled row gets display_title from topic.current, duration minus pause, summary preview.
    m1 = by_id["m_untitled_topic"]
    assert m1["ref"] == "M-001" and m1["number"] == 1
    assert m1["title"] == ""
    assert m1["display_title"] == "Design System Audit"
    assert m1["duration_s"] == 900.0
    assert m1["segment_count"] == 1
    assert "button tokens" in m1["preview"]

    # M-002: local-only untitled meeting gets timestamp display_title and transcript preview.
    m2 = by_id["m_local_only"]
    assert m2["ref"] == "M-002" and m2["number"] == 2
    assert m2["display_title"].startswith("Meeting 2026-")
    assert m2["duration_s"] == 600.0
    assert m2["segment_count"] == 2
    assert "Offline notes about deployment checklist." in m2["preview"]
    assert "rotate the signing key" in m2["preview"]

    # M-003: active meeting.
    m3 = by_id["m_live_now"]
    assert m3["ref"] == "M-003" and m3["number"] == 3
    assert m3["display_title"] == "Weekly Standup"
    assert m3["duration_s"] is None

    # q matches generated topic and M-001 ref, not just raw title.
    assert [i["id"] for i in client.get("/v1/meetings", params={"q": "Design System"}).json()["items"]] == [
        "m_untitled_topic"
    ]
    assert [i["id"] for i in client.get("/v1/meetings", params={"q": "M-002"}).json()["items"]] == [
        "m_local_only"
    ]

    # Flexible lookup across get_meeting, segments, segment, and insights.
    assert client.get("/v1/meetings/M-001").json()["id"] == "m_untitled_topic"
    assert client.get("/v1/meetings/%23002").json()["id"] == "m_local_only"
    assert client.get("/v1/meetings/latest").json()["id"] == "m_live_now"
    assert client.get("/v1/meetings/active").json()["id"] == "m_live_now"

    segs = client.get("/v1/meetings/M-002/segments").json()["items"]
    assert [s["id"] for s in segs] == ["sg_2", "sg_3"]
    assert client.get("/v1/meetings/M-002/segments/sg_2").json()["text"].startswith("Offline notes")

    insights = client.get("/v1/meetings/M-001/insights").json()
    assert insights["meeting_id"] == "m_untitled_topic"
    assert insights["ref"] == "M-001"
    assert "button tokens" in insights["rolling_summary"]

    # Remote copies never get local M-refs.
    remote = client.get("/v1/meetings/m_remote_copy", params={"include_remote": True}).json()
    assert remote["ref"] is None and remote["number"] is None


def test_controls_retitle_annotations_and_digest_support_meeting_refs(meeting_ux_env):
    _client, controls, _db, _repo = meeting_ux_env

    # Retitle using M-002 ref.
    renamed = controls.retitle("meeting", "M-002", "Deployment Checklist Review")
    assert renamed["id"] == "m_local_only"
    assert renamed["ref"] == "M-002"
    assert renamed["title"] == "Deployment Checklist Review"

    # Annotate using #001 ref; resolves to canonical m_untitled_topic.
    saved = controls.set_annotation(
        "meeting",
        "#001",
        {"summary": "Audited design tokens", "tags": ["design"]},
    )
    assert saved["record_id"] == "m_untitled_topic"
    fetched = controls.get_annotation("meeting", "M-001")
    assert fetched["summary"] == "Audited design tokens"

    # History digest includes ref, display_title, duration_s, preview, and transcript fallback text.
    digest = controls.history_digest(kind="meeting", limit=10)
    by_id = {item["record_id"]: item for item in digest["items"]}
    assert by_id["m_untitled_topic"]["ref"] == "M-001"
    assert by_id["m_untitled_topic"]["display_title"] == "Design System Audit"
    assert by_id["m_untitled_topic"]["duration_s"] == 900.0
    assert by_id["m_local_only"]["ref"] == "M-002"
    assert by_id["m_local_only"]["display_title"] == "Deployment Checklist Review"
    assert "Offline notes" in by_id["m_local_only"]["text"]


# ---------------------------------------------------------------------------
# 4. start_meeting(title, intent) fix + CallCandidate.suggested_title + live ref lookup
# ---------------------------------------------------------------------------


def test_call_candidate_suggested_title():
    named_meet = CallCandidate(
        key="meet:1",
        title="Design sync",
        source=CallSource.GOOGLE_MEET,
        named=True,
    )
    assert named_meet.suggested_title() == "Design sync"

    zoom = CallCandidate(key="zoom:1", title="Zoom", source=CallSource.ZOOM, named=False)
    assert zoom.suggested_title() == "Zoom call"

    huddle = CallCandidate(key="slack:1", title="Slack huddle", source=CallSource.SLACK_HUDDLE, named=False)
    assert huddle.suggested_title() == "Slack huddle"

    generic_browser = CallCandidate(key="br:1", title="Browser", source=CallSource.BROWSER_CALL, named=False)
    assert generic_browser.suggested_title() == ""


def test_app_control_start_meeting_forwards_title_and_intent_separately(monkeypatch):
    captured = {}

    class FakeSignal:
        def connect(self, fn):
            pass

        def disconnect(self, fn):
            pass

    class FakeRuntime:
        is_finalizing = False
        is_claimed = False
        is_active = False
        meeting_status_update = FakeSignal()

        def start_meeting(self, *, cloud_enabled=None, title="", intent=""):
            captured["cloud_enabled"] = cloud_enabled
            captured["title"] = title
            captured["intent"] = intent
            self.is_claimed = True

    controller = SimpleNamespace(
        meeting_runtime=FakeRuntime(),
        is_meeting_active=lambda: False,
        recorder=SimpleNamespace(is_recording=False),
        transcription_runtime=SimpleNamespace(has_active_job=False),
        _backup_in_progress=False,
    )
    monkeypatch.setattr(ext.settings_manager, "load_all_settings", lambda: {})

    result = ext.start_meeting(
        controller,
        title="Q3 Planning",
        intent="Capture vendor risks and dates",
        cloud=False,
    )
    assert result["started"] is True
    assert result["title"] == "Q3 Planning"
    assert result["intent"] == "Capture vendor risks and dates"
    assert captured == {
        "cloud_enabled": False,
        "title": "Q3 Planning",
        "intent": "Capture vendor risks and dates",
    }


def test_meeting_runtime_wires_explicit_and_call_detected_titles_into_options(monkeypatch):
    from services.runtime.meeting import MeetingRuntime

    controller = MagicMock()
    controller.meeting_active = False
    controller.recorder.is_recording = False
    controller.transcription_runtime.busy_for_meeting = False
    controller.current_backend = None
    controller._backup_in_progress = False
    controller.host_update_active = lambda: False
    controller.local_whisper_loading_message = lambda: None

    rt = MeetingRuntime(controller)
    built = []

    def fake_launch(cloud, *, demo=False, system_audio_policy="auto"):
        built.append(rt._build_options(cloud, demo=demo, system_audio_policy=system_audio_policy))
        rt._starting = False

    monkeypatch.setattr(rt, "_launch", fake_launch)

    # 1. Explicit title + intent stay distinct.
    rt.start_meeting(cloud_enabled=False, title="Roadmap Review", intent="Track decisions")
    assert built[-1].title == "Roadmap Review"
    assert built[-1].intent == "Track decisions"

    # 2. Named Google Meet call offer seeds title automatically.
    meet = CallCandidate(
        key="meet:abc",
        title="Architecture Sync",
        source=CallSource.GOOGLE_MEET,
        application="chrome",
        named=True,
    )
    rt.accept_call_offer(meet, offer_id=1)
    assert built[-1].title == "Architecture Sync"
    assert built[-1].intent == ""

    # 3. Subsequent manual start clears prior pending title.
    rt._pending_call_title = ""
    rt.start_meeting(cloud_enabled=False)
    assert built[-1].title == ""


def test_app_control_dashboard_state_resolves_meeting_ref(meeting_ux_env):
    _client, _controls, _db, repo = meeting_ux_env

    class FakeRuntime:
        _engine = None
        _card_meeting_id = None
        _background_engines = {}
        is_active = False
        is_finalizing = False

        def _repository(self):
            return repo

    controller = SimpleNamespace(meeting_runtime=FakeRuntime())
    data = ext.get_meeting_dashboard_state(controller, meeting_id="M-001")
    assert data["meeting_id"] == "m_untitled_topic"
    assert data["ref"] == "M-001"
    assert data["display_title"] == "Design System Audit"


def test_desktop_ui_cards_display_meeting_ref():
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None

    from ui_qt.widgets.meeting_mode_tab import RecentMeetingRow
    from ui_qt.widgets.past_meetings_panel import PastMeetingItem

    meeting = {
        "id": "m_abcdef123456",
        "ref": "M-007",
        "meeting_number": 7,
        "title": "Design Review",
        "status": "ended",
        "started_at": "2026-09-01T10:00:00+00:00",
        "ended_at": "2026-09-01T10:15:00+00:00",
        "paused_total_s": 0.0,
    }
    card = PastMeetingItem(meeting)
    assert card.ref_label is not None
    assert card.ref_label.text() == "M-007"

    recent = RecentMeetingRow(meeting)
    assert "M-007" in recent.accessibleName()

