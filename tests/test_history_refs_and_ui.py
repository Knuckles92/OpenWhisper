"""Tests for unified human references (W-001, M-001, R-001, U-001) and unified History UI pills."""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import datetime
from unittest.mock import patch

from fastapi.testclient import TestClient

from services.agent_api.app import create_app as create_history_app
from services.agent_mcp.controls import AgentControls
from services.storage.database import SCHEMA_VERSION, DatabaseManager
from services.storage.history_calendar import entry_item, meeting_item
from services.storage.history_refs import (
    assign_transcription_numbers,
    format_transcription_ref,
    parse_transcription_ref,
    transcription_ref_prefix,
)
from services.storage.models import FAILED_RECORDING_KIND, MeetingSession, TranscriptionHistory
from services.settings import SettingsKey
from services.walkthrough import library as wt_library


class _FakeSettings:
    def __init__(self, values: dict):
        self.values = dict(values)

    def load_all_settings(self):
        return dict(self.values)


def test_parse_and_format_transcription_ref():
    assert format_transcription_ref("R", 1) == "R-001"
    assert format_transcription_ref("u", 42) == "U-042"
    assert format_transcription_ref("W", 1234) == "W-1234"
    assert format_transcription_ref("R", 0) == ""
    assert format_transcription_ref("R", None) == ""
    assert format_transcription_ref("X", 1) == ""

    for raw, expected in (
        ("R-001", ("R", 1)),
        ("r-1", ("R", 1)),
        ("r1", ("R", 1)),
        ("#R-012", ("R", 12)),
        ("rec-3", ("R", 3)),
        ("record 4", ("R", 4)),
        ("dictation-5", ("R", 5)),
        ("U-001", ("U", 1)),
        ("u7", ("U", 7)),
        ("#U-009", ("U", 9)),
        ("upload-2", ("U", 2)),
        ("file_008", ("U", 8)),
        ("W-003", ("W", 3)),
        ("w3", ("W", 3)),
        ("wt-004", ("W", 4)),
        ("walkthrough-5", ("W", 5)),
    ):
        assert parse_transcription_ref(raw) == expected, raw

    for invalid in (
        "",
        "0",
        "1",
        "#001",
        "R-0",
        "U-0",
        "M-001",
        "latest",
        "550e8400-e29b-41d4-a716-446655440000",
    ):
        assert parse_transcription_ref(invalid) is None, invalid


def test_transcription_ref_prefix_classification():
    assert transcription_ref_prefix("Quick Record", "dictation") == "R"
    assert transcription_ref_prefix("Quick Record · Email", None) == "R"
    assert transcription_ref_prefix(None, None) == "R"
    assert transcription_ref_prefix("Quick Record", "command") == "R"
    assert transcription_ref_prefix("Transform · Polish", "transform") == "R"
    assert transcription_ref_prefix("Action · Ask Claude", "action") == "R"
    assert transcription_ref_prefix("Quick Record", FAILED_RECORDING_KIND) == "R"
    assert transcription_ref_prefix("interview.mp3", "file") == "U"
    assert transcription_ref_prefix("interview.mp3", None) == "U"
    assert transcription_ref_prefix("Walkthrough", "walkthrough") == "W"


def test_assign_transcription_numbers_separates_R_and_U_and_skips_remote_and_walkthrough():
    rows = [
        {"id": "r1", "timestamp": "2026-09-01T10:00:00Z", "source_name": "Quick Record",
         "entry_kind": "dictation", "ref_prefix": None, "record_number": None, "origin_device_id": None},
        {"id": "u1", "timestamp": "2026-09-01T10:05:00Z", "source_name": "call.wav",
         "entry_kind": "file", "ref_prefix": None, "record_number": None, "origin_device_id": None},
        {"id": "remote", "timestamp": "2026-09-01T10:10:00Z", "source_name": "Quick Record",
         "entry_kind": "dictation", "ref_prefix": None, "record_number": None, "origin_device_id": "laptop"},
        {"id": "wt_unnumbered", "timestamp": "2026-09-01T10:15:00Z", "source_name": "Walkthrough",
         "entry_kind": "walkthrough", "ref_prefix": None, "record_number": None, "origin_device_id": None},
        {"id": "wt_numbered", "timestamp": "2026-09-01T10:20:00Z", "source_name": "Walkthrough",
         "entry_kind": "walkthrough", "ref_prefix": "W", "record_number": 7, "origin_device_id": None},
        {"id": "r_saved", "timestamp": "2026-09-02T10:00:00Z", "source_name": "Quick Record",
         "entry_kind": "dictation", "ref_prefix": "R", "record_number": 5, "origin_device_id": None},
        {"id": "r2", "timestamp": "2026-09-01T12:00:00Z", "source_name": "Quick Record",
         "entry_kind": "command", "ref_prefix": None, "record_number": None, "origin_device_id": None},
        {"id": "u2", "timestamp": "2026-09-01T12:05:00Z", "source_name": "podcast.mp3",
         "entry_kind": None, "ref_prefix": None, "record_number": None, "origin_device_id": None},
    ]
    assigned = assign_transcription_numbers(rows)
    assert assigned["r1"] == ("R", 1)
    assert assigned["r2"] == ("R", 2)
    assert assigned["r_saved"] == ("R", 5)
    assert assigned["u1"] == ("U", 1)
    assert assigned["u2"] == ("U", 2)
    assert assigned["wt_numbered"] == ("W", 7)
    assert "remote" not in assigned
    assert "wt_unnumbered" not in assigned


def test_v21_to_v22_migration_backfills_R_and_U_and_preserves_monotonicity(tmp_path):
    db_path = tmp_path / "migrate_v22.db"
    mgr = DatabaseManager(str(db_path))
    try:
        with mgr.get_session() as s:
            s.add_all([
                TranscriptionHistory(
                    id="h_rec_1", text="First quick record", timestamp="2026-09-01T09:00:00+00:00",
                    model="base", source_name="Quick Record", entry_kind="dictation",
                ),
                TranscriptionHistory(
                    id="h_up_1", text="Uploaded file one", timestamp="2026-09-01T10:00:00+00:00",
                    model="base", source_name="interview.mp3", entry_kind="file",
                ),
                TranscriptionHistory(
                    id="h_rec_2", text="Voice command", timestamp="2026-09-01T11:00:00+00:00",
                    model="base", source_name="Quick Record", entry_kind="command",
                ),
                TranscriptionHistory(
                    id="h_up_2", text="Legacy file upload", timestamp="2026-09-01T12:00:00+00:00",
                    model="base", source_name="memo.m4a", entry_kind=None,
                ),
                TranscriptionHistory(
                    id="h_wt", text="Walkthrough narration", timestamp="2026-09-01T13:00:00+00:00",
                    model="base", source_name="Walkthrough", entry_kind="walkthrough",
                ),
                TranscriptionHistory(
                    id="h_remote", text="From laptop", timestamp="2026-09-01T14:00:00+00:00",
                    model="base", source_name="Quick Record", entry_kind="dictation",
                    origin_device_id="laptop", origin_device_name="Laptop",
                ),
            ])
    finally:
        mgr.close()

    # Simulate a pre-v22 database where ref_prefix/record_number are NULL and schema_version is 21.
    with closing(sqlite3.connect(str(db_path))) as conn, conn:
        conn.execute("UPDATE transcription_history SET ref_prefix = NULL, record_number = NULL")
        conn.execute("UPDATE schema_version SET version = 21")

    migrated = DatabaseManager(str(db_path))
    try:
        with closing(sqlite3.connect(str(db_path))) as conn:
            assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == SCHEMA_VERSION == 22

        assert migrated.get_history_entry_by_id("h_rec_1").ref == "R-001"
        assert migrated.get_history_entry_by_id("h_rec_2").ref == "R-002"
        assert migrated.get_history_entry_by_id("h_up_1").ref == "U-001"
        assert migrated.get_history_entry_by_id("h_up_2").ref == "U-002"
        assert migrated.get_history_entry_by_id("h_wt").ref == ""
        assert migrated.get_history_entry_by_id("h_remote").ref == ""

        # Deleting R-001 keeps R-002 stable and the next quick record gets R-003.
        assert migrated.delete_history_entry("h_rec_1") is True
        prefix, num = migrated.add_history_entry(
            entry_id="h_rec_3",
            text="Third quick record",
            timestamp="2026-09-02T09:00:00+00:00",
            model="base",
            source_name="Quick Record",
            entry_kind="dictation",
        )
        assert (prefix, num) == ("R", 3)
        assert migrated.get_history_entry_by_id("h_rec_2").ref == "R-002"
        assert migrated.get_history_entry_by_id("h_rec_3").ref == "R-003"

        # Uploads continue independently at U-003.
        u_prefix, u_num = migrated.add_history_entry(
            entry_id="h_up_3",
            text="Third upload",
            timestamp="2026-09-02T10:00:00+00:00",
            model="base",
            source_name="deck.wav",
            entry_kind="file",
        )
        assert (u_prefix, u_num) == ("U", 3)

        # search_history_entries matches refs directly and partially.
        assert [e.id for e in migrated.search_history_entries("R-002")] == ["h_rec_2"]
        assert [e.id for e in migrated.search_history_entries("u1")] == ["h_up_1"]
        assert [e.id for e in migrated.search_history_entries("U-003")] == ["h_up_3"]
        assert {e.id for e in migrated.search_history_entries("U-00")} == {"h_up_1", "h_up_2", "h_up_3"}
    finally:
        migrated.close()


def test_history_manager_assigns_refs_and_failed_retry_preserves_ref(tmp_path, monkeypatch):
    from services.storage import history_manager as hm_mod

    db_mgr = DatabaseManager(str(tmp_path / "hm.db"))
    monkeypatch.setattr(hm_mod, "db", db_mgr)
    monkeypatch.setattr(hm_mod, "_record_sync", lambda: type("S", (), {"record_saved": lambda *a, **kw: None})())

    manager = hm_mod.HistoryManager(recordings_folder=str(tmp_path / "rec"), max_recordings=None, max_bytes=None)
    try:
        r1 = manager.add_entry(text="Quick note", model="base", source_name="Quick Record", entry_kind="dictation")
        u1 = manager.add_entry(text="File note", model="base", source_name="notes.wav", entry_kind="file")
        failed = manager.add_entry(text="", model="base", source_name="Quick Record", entry_kind=FAILED_RECORDING_KIND)
        wt = manager.add_entry(
            text="Walkthrough steps", model="base", source_name="Walkthrough",
            entry_kind="walkthrough", ref_prefix="W", record_number=4,
        )

        assert r1.ref == "R-001"
        assert u1.ref == "U-001"
        assert failed.ref == "R-002"
        assert wt.ref == "W-004"

        # Retrying the failed quick recording in place preserves R-002 even if entry_kind changes to file.
        retried = manager.complete_failed_recording(
            failed.id,
            text="Recovered speech",
            model="base",
            transcription_time=0.5,
            raw_text=None,
            cleanup_provider=None,
            cleanup_model=None,
            entry_kind="file",
        )
        assert retried.ref == "R-002"
        assert db_mgr.get_history_entry_by_id(failed.id).ref == "R-002"
    finally:
        db_mgr.close()


def test_agent_api_and_mcp_controls_resolve_R_and_U_refs(tmp_path):
    db_path = tmp_path / "api_refs.db"
    mgr = DatabaseManager(str(db_path))
    try:
        mgr.add_history_entry(
            entry_id="rec-uuid-1",
            text="Send the invoice to finance before Friday.",
            timestamp="2026-09-01T09:00:00+00:00",
            model="local_whisper (turbo)",
            source_name="Quick Record",
            entry_kind="dictation",
        )
        mgr.add_history_entry(
            entry_id="up-uuid-1",
            text="Quarterly earnings podcast summary.",
            timestamp="2026-09-01T10:00:00+00:00",
            model="local_whisper (turbo)",
            source_name="q3_earnings.mp3",
            entry_kind="file",
        )
        mgr.add_history_entry(
            entry_id="rec-uuid-2",
            text="Remember to update release notes.",
            timestamp="2026-09-01T11:00:00+00:00",
            model="local_whisper (turbo)",
            source_name="Quick Record",
            entry_kind="dictation",
        )
        with mgr.get_session() as s:
            s.add(TranscriptionHistory(
                id="remote-uuid-1",
                text="Remote laptop dictation.",
                timestamp="2026-09-01T12:00:00+00:00",
                model="base",
                source_name="Quick Record",
                entry_kind="dictation",
                origin_device_id="laptop",
                origin_device_name="Laptop",
            ))
            s.add(MeetingSession(
                id="m_112233445566",
                meeting_number=1,
                title="Sprint Sync",
                status="ended",
                started_at="2026-09-01T12:30:00+00:00",
                ended_at="2026-09-01T13:00:00+00:00",
                paused_total_s=0.0,
                host_token="h",
                guest_token="g",
                spool_dir=str(tmp_path / "spool"),
                state_json="{}",
            ))
    finally:
        mgr.close()

    token = "t" * 40
    app = create_history_app(db_path, token)
    client = TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {token}"},
    )

    # List transcriptions emits R-001, R-002, U-001 for local entries and None for remote.
    listed = client.get("/v1/transcriptions", params={"include_remote": True}).json()["items"]
    by_id = {item["id"]: item for item in listed}
    assert by_id["rec-uuid-1"]["ref"] == "R-001" and by_id["rec-uuid-1"]["number"] == 1
    assert by_id["rec-uuid-2"]["ref"] == "R-002" and by_id["rec-uuid-2"]["number"] == 2
    assert by_id["up-uuid-1"]["ref"] == "U-001" and by_id["up-uuid-1"]["number"] == 1
    assert by_id["remote-uuid-1"]["ref"] is None and by_id["remote-uuid-1"]["number"] is None

    # Query filter q matches R-001 and U-001.
    assert [i["id"] for i in client.get("/v1/transcriptions", params={"q": "R-001"}).json()["items"]] == ["rec-uuid-1"]
    assert [i["id"] for i in client.get("/v1/transcriptions", params={"q": "U-001"}).json()["items"]] == ["up-uuid-1"]

    # Direct GET resolves R-001, U-001, #U-001, and latest.
    assert client.get("/v1/transcriptions/R-001").json()["id"] == "rec-uuid-1"
    assert client.get("/v1/transcriptions/U-001").json()["id"] == "up-uuid-1"
    assert client.get("/v1/transcriptions/U-001").json()["ref"] == "U-001"
    assert client.get("/v1/transcriptions/latest").json()["id"] == "rec-uuid-2"

    # Search matches refs and populates SearchHit.ref.
    hits_u = client.get("/v1/search", params={"q": "U-001"}).json()["items"]
    assert len(hits_u) == 1
    assert hits_u[0]["id"] == "up-uuid-1"
    assert hits_u[0]["ref"] == "U-001"
    assert hits_u[0]["matched_field"] == "ref"

    hits_text = client.get("/v1/search", params={"q": "invoice"}).json()["items"]
    assert hits_text[0]["ref"] == "R-001"

    hits_m = client.get("/v1/search", params={"q": "M-001"}).json()["items"]
    assert hits_m[0]["meeting_id"] == "m_112233445566"
    assert hits_m[0]["ref"] == "M-001"

    # AgentControls: retitle, annotations, and history digest.
    settings = _FakeSettings({
        SettingsKey.MCP_RETITLE_TRANSCRIPTIONS: True,
        SettingsKey.MCP_MANAGE_ANNOTATIONS: True,
    })
    controls = AgentControls(db_path, settings=settings)

    renamed = controls.retitle("transcription", "U-001", "Q3 Earnings Summary")
    assert renamed["id"] == "up-uuid-1"
    assert renamed["ref"] == "U-001"
    assert renamed["title"] == "Q3 Earnings Summary"

    saved_ann = controls.set_annotation("transcription", "R-001", {"summary": "Finance follow-up", "tags": ["billing"]})
    assert saved_ann["record_id"] == "rec-uuid-1"
    assert controls.get_annotation("transcription", "R-001")["summary"] == "Finance follow-up"

    digest = controls.history_digest(kind="all", limit=10)
    digest_by_id = {item["record_id"]: item for item in digest["items"]}
    assert digest_by_id["rec-uuid-1"]["ref"] == "R-001"
    assert digest_by_id["rec-uuid-2"]["ref"] == "R-002"
    assert digest_by_id["up-uuid-1"]["ref"] == "U-001"
    assert digest_by_id["m_112233445566"]["ref"] == "M-001"


def test_unified_ui_ref_pills_across_history_walkthroughs_meetings_and_calendar(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    assert app is not None

    from ui_qt.dialogs.history_entry_dialog import HistoryEntryDialog
    from ui_qt.widgets.history_calendar import AgendaCard
    from ui_qt.widgets.history_sidebar import HistoryItemWidget
    from ui_qt.widgets.past_meetings_panel import PastMeetingItem
    from ui_qt.widgets.past_walkthroughs import Summary, WalkthroughCard

    # 1. History sidebar cards: R-001, U-001, W-001, and no pill for remote entries.
    quick_entry = TranscriptionHistory.create(
        text="Quick spoken note", model="base", source_name="Quick Record",
        entry_kind="dictation", ref_prefix="R", record_number=1,
    )
    upload_entry = TranscriptionHistory.create(
        text="Uploaded audio file", model="base", source_name="talk.mp3",
        entry_kind="file", ref_prefix="U", record_number=2,
    )
    remote_entry = TranscriptionHistory.create(
        text="Remote entry", model="base", source_name="Quick Record",
        entry_kind="dictation", ref_prefix="R", record_number=9,
    )
    remote_entry.origin_device_id = "laptop"

    quick_card = HistoryItemWidget(quick_entry)
    assert quick_card.ref_label is not None
    assert quick_card.ref_label.objectName() == "historyEntryRef"
    assert quick_card.ref_label.text() == "R-001"

    captured: dict = {}

    def _capture_menu(menu, *_args, **_kwargs):
        captured["actions"] = {a.text(): a for a in menu.actions() if a.text()}

    with patch("ui_qt.widgets.context_menu.QMenu.exec", _capture_menu):
        quick_card._show_context_menu(quick_card.rect().center())
    assert "Copy reference (R-001)" in captured["actions"]
    captured["actions"]["Copy reference (R-001)"].trigger()
    assert app.clipboard().text() == "R-001"

    upload_card = HistoryItemWidget(upload_entry)
    assert upload_card.ref_label is not None
    assert upload_card.ref_label.text() == "U-002"

    remote_card = HistoryItemWidget(remote_entry)
    assert remote_card.ref_label is None

    # 2. History entry dialog shows clickable ref pill.
    dialog = HistoryEntryDialog(upload_entry)
    try:
        assert dialog.ref_badge is not None
        assert dialog.ref_badge.text() == "U-002"
        dialog.ref_badge.click()
        assert app.clipboard().text() == "U-002"
    finally:
        dialog.close()
        dialog.deleteLater()

    # 3. WalkthroughCard shows W-001 pill.
    wt_summary = Summary(
        folder=tmp_path / "2026-11-20_10-00-00",
        when=datetime(2026, 11, 20, 10, 0, 0),
        title="How to deploy",
        meta="2 shots · 0:30",
        pill="",
        pill_tone="",
        words="w-001 how to deploy",
        thumb=None,
        ref=wt_library.format_number(1),
    )
    wt_card = WalkthroughCard(wt_summary, datetime(2026, 11, 20).date())
    assert wt_card.ref_label is not None
    assert wt_card.ref_label.objectName() == "walkthroughCardRef"
    assert wt_card.ref_label.text() == "W-001"
    assert "W-001" in wt_card.accessibleName()

    # 4. PastMeetingItem shows M-001 pill.
    meeting = {
        "id": "m_abcdef123456",
        "ref": "M-001",
        "meeting_number": 1,
        "title": "Design Sync",
        "status": "ended",
        "started_at": "2026-09-01T10:00:00+00:00",
        "ended_at": "2026-09-01T10:15:00+00:00",
        "paused_total_s": 0.0,
    }
    meeting_card = PastMeetingItem(meeting)
    assert meeting_card.ref_label is not None
    assert meeting_card.ref_label.objectName() == "pastMeetingRef"
    assert meeting_card.ref_label.text() == "M-001"

    # 5. Calendar AgendaCard shows ref pills for both history entries and meetings.
    now_local = datetime(2026, 9, 1, 10, 0, 0)
    cal_entry = entry_item(quick_entry, now_local)
    assert cal_entry.ref == "R-001"
    agenda_r = AgendaCard(cal_entry)
    assert agenda_r.ref_label is not None
    assert agenda_r.ref_label.objectName() == "calendarCardRef"
    assert agenda_r.ref_label.text() == "R-001"

    cal_meeting = meeting_item(meeting, now_local)
    assert cal_meeting.ref == "M-001"
    agenda_m = AgendaCard(cal_meeting)
    assert agenda_m.ref_label is not None
    assert agenda_m.ref_label.text() == "M-001"
