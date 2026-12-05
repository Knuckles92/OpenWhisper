"""End-to-end tests for External MCP Meeting Intelligence."""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Sequence

import pytest
from starlette.testclient import TestClient

from benchmarks.meeting_mode.external_mcp_eval import (
    InProcessMcpClient,
    run_replay_benchmark,
)
from meeting.agent.base import create_agent_core
from meeting.agent.external_mcp import (
    EXTERNAL_MCP_CORE_KIND,
    MAX_BATCH_OPS,
    ExternalMcpBridge,
    apply_external_agent_ops,
    build_intelligence_context,
)
from meeting.custom_report import start_custom_report, submit_external_custom_report
from meeting.end_run import EndRun
from meeting.engine import MeetingEngine, MeetingEngineOptions
from meeting.interfaces import TranscriptSegment
from meeting.persist.repository import SqlMeetingRepository
from meeting.state.schema import FinalizationState, MeetingState, new_id, now_iso
from meeting.state.segment_ops import make_segment_handler
from meeting.state.store import MeetingStateStore, repository_segment_lookup
from services.agent_mcp.app import create_app
from services.agent_mcp.controls import WRITE_CAPABILITIES
from services.agent_mcp.skills_ext import load_skills
from services.automation import app_control_ext, catalog, events, meeting_events, permissions
from services.automation.control import set_app_control
from services.storage.backup import _sanitize_settings
from services.storage.database import DatabaseManager
from services.ai.meeting_agent_route import resolve_meeting_agent_route
from services.settings import MeetingAgentCore, SettingsKey
from tests.fakes.settings import InMemorySettings

TOKEN = "test-external-mcp-meeting-intel-token-0123456789"


class _FakeRuntime:
    def __init__(self, engine: Optional[MeetingEngine], repo: SqlMeetingRepository) -> None:
        self._engine = engine
        self._background_engines: Dict[str, MeetingEngine] = {}
        self._card_meeting_id = getattr(engine, "meeting_id", None)
        self._finalization: Optional[Dict[str, Any]] = None
        self._starting = False
        self._repo = repo
        self._active = bool(engine and getattr(engine, "_active", False))
        self._finalizing = False

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_claimed(self) -> bool:
        return self._active or self._starting

    @property
    def is_finalizing(self) -> bool:
        return self._finalizing

    def _repository(self) -> SqlMeetingRepository:
        return self._repo


class _FakeController:
    def __init__(self, runtime: _FakeRuntime, db: DatabaseManager) -> None:
        self.meeting_runtime = runtime
        self.database = db
        self.meeting_active = runtime.is_active


class _FakeAppControl:
    def __init__(self, controller: _FakeController) -> None:
        self._controller = controller

    def get_meeting_live_state(self) -> Dict[str, Any]:
        return app_control_ext.meeting_status(self._controller)

    def get_meeting_dashboard_state(self, *, meeting_id: Optional[str] = None) -> Dict[str, Any]:
        return app_control_ext.get_meeting_dashboard_state(self._controller, meeting_id=meeting_id)

    def get_meeting_intelligence_context(
        self,
        *,
        meeting_id: Optional[str] = None,
        since_segment_id: Optional[str] = None,
        after_start_s: Optional[float] = None,
        limit: int = 150,
        include_recent_context: int = 24,
    ) -> Dict[str, Any]:
        return app_control_ext.get_meeting_intelligence_context(
            self._controller,
            meeting_id=meeting_id,
            since_segment_id=since_segment_id,
            after_start_s=after_start_s,
            limit=limit,
            include_recent_context=include_recent_context,
        )

    def patch_meeting_state(
        self,
        *,
        ops: Sequence[Dict[str, Any]],
        meeting_id: Optional[str] = None,
        pass_kind: str = "cards",
        agent_name: str = "",
    ) -> Dict[str, Any]:
        return app_control_ext.patch_meeting_state(
            self._controller,
            ops=ops,
            meeting_id=meeting_id,
            pass_kind=pass_kind,
            agent_name=agent_name,
        )

    def report_meeting_agent_activity(
        self,
        *,
        label: str,
        kind: str = "update",
        tool: str = "",
        pass_kind: str = "",
        agent_name: str = "",
        meeting_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return app_control_ext.report_meeting_agent_activity(
            self._controller,
            label=label,
            kind=kind,
            tool=tool,
            pass_kind=pass_kind,
            agent_name=agent_name,
            meeting_id=meeting_id,
        )

    def complete_meeting_note_adjustment(
        self,
        *,
        request_id: str,
        ok: bool = True,
        message: str = "",
        applied: int = 0,
        meeting_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return app_control_ext.complete_meeting_note_adjustment(
            self._controller,
            request_id=request_id,
            ok=ok,
            message=message,
            applied=applied,
            meeting_id=meeting_id,
        )

    def complete_meeting_finalization(
        self,
        *,
        status: str = "completed",
        message: str = "",
        meeting_id: Optional[str] = None,
        run_repair: bool = True,
    ) -> Dict[str, Any]:
        return app_control_ext.complete_meeting_finalization(
            self._controller,
            status=status,
            message=message,
            meeting_id=meeting_id,
            run_repair=run_repair,
        )

    def submit_meeting_custom_report(
        self,
        *,
        markdown: str = "",
        meeting_id: Optional[str] = None,
        report_id: Optional[str] = None,
        title: str = "",
        request_text: str = "",
        status: str = "ready",
        message: str = "",
        sources: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return app_control_ext.submit_meeting_custom_report(
            self._controller,
            markdown=markdown,
            meeting_id=meeting_id,
            report_id=report_id,
            title=title,
            request_text=request_text,
            status=status,
            message=message,
            sources=sources,
        )


def _make_live_engine(tmp_path, *, timeout_s: float = 10.0, cloud: bool = True):
    db = DatabaseManager(str(tmp_path / "history.db"))
    repo = SqlMeetingRepository(db)
    opts = MeetingEngineOptions(
        title="External MCP Sync",
        cloud_enabled=cloud,
        agent_core_kind=MeetingAgentCore.EXTERNAL_MCP,
        llm_provider=MeetingAgentCore.EXTERNAL_MCP,
        spool_root=str(tmp_path / "meetings"),
        end_redecode=False,
        end_polish=True,
        end_report=True,
        external_finalization_timeout_s=timeout_s,
    )
    engine = MeetingEngine(opts, repository=repo)
    engine.meeting_id = new_id("mtg")
    repo.create_meeting(
        id=engine.meeting_id,
        title=opts.title,
        status="active",
        started_at=now_iso(),
        host_token="test_host_tok",
        guest_token="test_guest_tok",
        spool_dir=opts.spool_root,
        asr_model=opts.asr_model,
        agent_provider=MeetingAgentCore.EXTERNAL_MCP,
        agent_model="",
        cloud_enabled=cloud,
    )
    state = MeetingState(
        meeting_id=engine.meeting_id,
        title=opts.title,
        status="active",
        cloud_enabled=cloud,
        intelligence_online=False,
    )
    engine.store = MeetingStateStore(
        state,
        repository=repo,
        segment_handler=make_segment_handler(repo, engine.meeting_id),
        segment_exists=lambda sg_id: repo.segment_exists(engine.meeting_id, sg_id),
        segment_pinned=lambda sg_id: bool(
            (repo.get_segment(engine.meeting_id, sg_id) or {}).get("speaker_pinned")
        ),
        segment_lookup=repository_segment_lookup(repo, engine.meeting_id),
    )
    engine._active = True
    if cloud:
        engine._start_intelligence()
    return db, repo, engine


def _seed_segments(repo: SqlMeetingRepository, meeting_id: str, rows: Sequence[tuple]) -> None:
    repo.add_segments([
        TranscriptSegment(
            segment_id=sid,
            meeting_id=meeting_id,
            chunk_id=None,
            channel="mic",
            start_s=float(start_s),
            end_s=float(start_s) + 4.0,
            text=text,
        )
        for sid, start_s, text in rows
    ])


# ---------------------------------------------------------------------------
# 1. Core settings, route, permissions, backup reset, factory refusal
# ---------------------------------------------------------------------------


def test_external_mcp_core_settings_route_and_factory():
    assert MeetingAgentCore.EXTERNAL_MCP == EXTERNAL_MCP_CORE_KIND
    assert MeetingAgentCore.EXTERNAL_MCP in MeetingAgentCore.ALL
    assert MeetingAgentCore.EXTERNAL_MCP not in MeetingAgentCore.INSTALLED
    assert SettingsKey.API_MEETING_INTELLIGENCE.default is False
    assert permissions.MEETING_INTELLIGENCE == SettingsKey.API_MEETING_INTELLIGENCE
    assert permissions.PUBLIC_NAMES[permissions.MEETING_INTELLIGENCE] == "meeting_intelligence"
    assert "meeting_intelligence" in WRITE_CAPABILITIES
    assert _sanitize_settings({"api_meeting_intelligence": True})["api_meeting_intelligence"] is False

    route = resolve_meeting_agent_route({SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.EXTERNAL_MCP})
    assert route.kind == MeetingAgentCore.EXTERNAL_MCP
    assert route.provider == MeetingAgentCore.EXTERNAL_MCP
    assert route.model == ""
    assert route.endpoint is None
    assert route.external_mcp is True
    assert route.installed is False

    # Saved meeting recorded with external_mcp stays on external_mcp
    recorded_route = resolve_meeting_agent_route(
        {SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI},
        {"agent_provider": MeetingAgentCore.EXTERNAL_MCP},
    )
    assert recorded_route.external_mcp is True

    # Never silently falls back to Pi/direct in create_agent_core
    with pytest.raises(RuntimeError, match="external_mcp|External MCP"):
        create_agent_core(MeetingAgentCore.EXTERNAL_MCP)


# ---------------------------------------------------------------------------
# 2. Agent-actor validation, pass scopes, human-edit locks, evidence repair
# ---------------------------------------------------------------------------


def test_engine_external_mcp_validation_scopes_and_locks(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path)
    try:
        assert engine.is_external_mcp_mode() is True
        assert engine._scheduler is None
        assert engine._agent_core is None
        assert engine.store.snapshot()["intelligence_online"] is True

        _seed_segments(repo, engine.meeting_id, [
            ("sg_01", 1.0, "We decided to adopt SQLite for local caching."),
            ("sg_02", 8.0, "Entropic makes Claude and we should compare APIs."),
            ("sg_03", 15.0, "Open question: can the pilot use customer data?"),
            ("sg_04", 22.0, "Legal confirmed customer data is allowed only after anonymization."),
        ])

        # Cards pass: items land as proposed; user_notes is strictly human-only
        res = engine.apply_external_agent_ops(
            [
                {"op": "add_item", "card": "decisions", "text": "Adopt SQLite for local caching.", "evidence": ["sg_01"]},
                {"op": "add_item", "card": "user_notes", "text": "Should never succeed", "evidence": ["sg_01"]},
                {"op": "set_rolling_summary", "text": "Team adopted SQLite and is comparing AI APIs.", "evidence": ["sg_01", "sg_02"]},
                {"op": "ask_question", "text": "Can the pilot use customer data?", "evidence": ["sg_03"]},
            ],
            pass_kind="cards",
            agent_name="claude-desktop",
        )
        assert [r.ok for r in res] == [True, False, True, True]
        decision_id = res[0].target_id
        question_id = res[3].target_id
        snap = engine.store.snapshot()
        decision = snap["cards"]["decisions"][0]
        assert decision["status"] == "proposed"
        assert decision["author_type"] == "agent"
        assert decision["author_id"] == "claude-desktop"

        # Human edits the decision -> agent update/remove rejected with human_edited
        engine.apply_client_action(
            "host",
            "p_host",
            {
                "op": "update_item",
                "id": decision_id,
                "base_revision": decision["revision"],
                "set": {"text": "Adopt SQLite (confirmed by host)."},
            },
        )
        edited_rev = engine.store.snapshot()["cards"]["decisions"][0]["revision"]
        locked = engine.apply_external_agent_ops(
            [
                {"op": "update_item", "id": decision_id, "base_revision": edited_rev, "set": {"text": "Overwrite"}, "evidence": ["sg_01"]},
                {"op": "remove_item", "id": decision_id, "base_revision": edited_rev, "evidence": ["sg_01"]},
            ],
            pass_kind="cards",
        )
        assert locked[0].ok is False and locked[0].reason == "human_edited"
        assert locked[1].ok is False and locked[1].reason == "human_edited"

        # Evidence validation: nonexistent ID rejected; single-char typo repaired
        ev_res = engine.apply_external_agent_ops(
            [
                {"op": "add_item", "card": "key_points", "text": "Fake evidence", "evidence": ["sg_99999"]},
                {"op": "add_item", "card": "key_points", "text": "Near-match evidence", "evidence": ["sg_02"]},
            ],
            pass_kind="cards",
        )
        assert ev_res[0].ok is False and ev_res[0].reason == "unknown_evidence"
        assert ev_res[1].ok is True

        # Revision mismatch echoes current_revision
        kp_id = ev_res[1].target_id
        rev_res = engine.apply_external_agent_ops(
            [{"op": "update_item", "id": kp_id, "base_revision": 99, "set": {"text": "Stale"}, "evidence": ["sg_02"]}],
            pass_kind="cards",
        )
        assert rev_res[0].ok is False and rev_res[0].reason == "revision_mismatch"

        # Notes pass: live_notes allowed, cards rejected
        notes_res = engine.apply_external_agent_ops(
            [
                {"op": "add_item", "card": "live_notes", "text": "Team chose SQLite.", "data": {"heading": "Storage", "start_s": 1.0}, "evidence": ["sg_01"]},
                {"op": "add_item", "card": "decisions", "text": "Blocked in notes pass", "evidence": ["sg_01"]},
            ],
            pass_kind="notes",
        )
        assert [r.ok for r in notes_res] == [True, False]

        # Polish pass: only revise_segment_text allowed
        pol_res = engine.apply_external_agent_ops(
            [
                {"op": "revise_segment_text", "segment_id": "sg_02", "text": "Anthropic makes Claude and we should compare APIs.", "evidence": ["sg_02"]},
                {"op": "set_topic", "text": "Blocked in polish pass", "evidence": ["sg_02"]},
            ],
            pass_kind="polish",
        )
        assert [r.ok for r in pol_res] == [True, False]
        segs = {s["id"]: s["text"] for s in repo.get_segments(engine.meeting_id)}
        assert segs["sg_02"].startswith("Anthropic makes Claude")

        # Question resolution confidence thresholds (<0.4 rejected, 0.4-0.79 suggestion, >=0.8 resolved)
        q_low = engine.apply_external_agent_ops(
            [{"op": "resolve_question", "question_id": question_id, "answer_text": "Wild guess", "confidence": 0.2, "evidence": ["sg_04"]}],
            pass_kind="cards",
        )
        assert q_low[0].ok is False
        q_mid = engine.apply_external_agent_ops(
            [{"op": "resolve_question", "question_id": question_id, "answer_text": "Maybe anonymized", "confidence": 0.55, "evidence": ["sg_04"]}],
            pass_kind="cards",
        )
        assert q_mid[0].ok is True
        assert q_mid[0].effect["question"]["status"] == "open"
        assert q_mid[0].effect["question"]["suggested_answer"] == "Maybe anonymized"
        q_high = engine.apply_external_agent_ops(
            [{"op": "resolve_question", "question_id": question_id, "answer_text": "Only after anonymization.", "confidence": 0.92, "evidence": ["sg_04"]}],
            pass_kind="cards",
        )
        assert q_high[0].ok is True
        assert q_high[0].effect["question"]["status"] == "resolved"

        # Batch bounds and invalid pass_kind
        with pytest.raises(ValueError, match="At most"):
            apply_external_agent_ops(
                engine.store,
                repo,
                [{"op": "set_topic", "text": "T", "evidence": ["sg_01"]}] * (MAX_BATCH_OPS + 1),
            )
        with pytest.raises(ValueError, match="Unsupported pass_kind"):
            apply_external_agent_ops(
                engine.store,
                repo,
                [{"op": "set_topic", "text": "T", "evidence": ["sg_01"]}],
                pass_kind="invalid_pass",
            )
    finally:
        engine._stop_intelligence()


# ---------------------------------------------------------------------------
# 3. Context bundle pagination, correction projection, cursor reset
# ---------------------------------------------------------------------------


def test_build_intelligence_context_pagination_and_cursor_reset(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path)
    try:
        _seed_segments(repo, engine.meeting_id, [
            ("sg_a", 1.0, "Line one about Entropic."),
            ("sg_b", 5.0, "Line two about pricing."),
            ("sg_c", 9.0, "Line three about rollout."),
        ])
        snap = engine.store.snapshot()
        raw = repo.get_segments(engine.meeting_id)

        page1 = build_intelligence_context(snap, raw, limit=2)
        assert [s["id"] for s in page1["transcript"]["new_segments"]] == ["sg_a", "sg_b"]
        assert page1["transcript"]["has_more"] is True
        assert page1["transcript"]["last_segment_id"] == "sg_b"
        assert page1["transcript"]["cursor_reset"] is False

        page2 = build_intelligence_context(snap, raw, since_segment_id="sg_b", limit=2, include_recent_context=5)
        assert [s["id"] for s in page2["transcript"]["new_segments"]] == ["sg_c"]
        assert [s["id"] for s in page2["transcript"]["recent_context"]] == ["sg_a", "sg_b"]
        assert page2["transcript"]["has_more"] is False
        assert page2["transcript"]["cursor_reset"] is False

        # After offline re-decode replaces IDs, old cursor triggers cursor_reset=True and replays from start
        redecoded = [{"id": "sg_new_1", "start_s": 0.5, "end_s": 4.0, "text": "Full redecode.", "channel": "mic"}]
        page_reset = build_intelligence_context(snap, redecoded, since_segment_id="sg_b", limit=10)
        assert page_reset["transcript"]["cursor_reset"] is True
        assert [s["id"] for s in page_reset["transcript"]["new_segments"]] == ["sg_new_1"]
    finally:
        engine._stop_intelligence()


# ---------------------------------------------------------------------------
# 4. Reactive events, note adjustments, human guidance, EndRun + timeout + shutdown
# ---------------------------------------------------------------------------


def test_reactive_events_note_adjustment_and_end_run_lifecycle(tmp_path, monkeypatch):
    fresh_bus = events.EventBus()
    prev_bus = events.set_bus(fresh_bus)
    monkeypatch.setattr(meeting_events, "_announced", type(meeting_events._announced)())
    monkeypatch.setattr(meeting_events, "_finalized_announced", type(meeting_events._finalized_announced)())
    db, repo, engine = _make_live_engine(tmp_path, timeout_s=5.0)
    try:
        engine.add_listener(lambda kind, payload: meeting_events.forward(kind, payload, meeting_id=engine.meeting_id))
        _seed_segments(repo, engine.meeting_id, [
            ("sg_01", 1.0, "We decided to ship v2 on Tuesday."),
        ])

        # Human guidance event fires on user_notes edit
        engine.apply_client_action(
            "user",
            "p_host",
            {"op": "add_item", "card": "user_notes", "text": "Name is spelled Maia.", "evidence": ["sg_01"]},
        )
        # Note adjustment request -> event -> completion resolves Future
        fut = engine.request_note_adjustment("Format notes as concise bullets.")
        recent_types = [e.type for e in fresh_bus.recent(100)]
        assert catalog.MEETING_HUMAN_GUIDANCE in recent_types
        assert catalog.MEETING_NOTE_ADJUSTMENT_REQUESTED in recent_types
        note_ev = next(e for e in fresh_bus.recent(100) if e.type == catalog.MEETING_NOTE_ADJUSTMENT_REQUESTED)
        req_id = note_ev.data["request_id"]
        assert engine.complete_external_note_adjustment(req_id, ok=True, message="Done", applied=1) is True
        assert fut.result(timeout=2.0).ok is True
        assert engine.complete_external_note_adjustment("nreq_unknown") is False

        # EndRun with external_finalize waits for completion, keeps writes open, then revokes & emits meeting.finalized once
        ready_ev = threading.Event()

        def watch(kind: str, payload: Dict[str, Any]) -> None:
            if kind == "external_finalization_ready":
                ready_ev.set()

        engine.add_listener(watch)
        engine.store.update_runtime_fields(status="ended")
        end_run = EndRun(
            engine.meeting_id,
            complete=True,
            unfinished=0,
            scheduler=None,
            will_offline=False,
            will_speaker_id=False,
            set_finalization=engine._set_finalization,
            redecode=lambda _cb: False,
            redecode_failure=lambda: "",
            identify_speakers=lambda **_kw: {"status": "skipped", "detail": ""},
            allow_agent_writes=engine.allow_agent_writes,
            revoke_agent_writes=engine.revoke_agent_writes,
            core_is_healthy=engine._core_is_healthy,
            offline_message=engine._intelligence_offline_message,
            summary_stats=engine._finalization_summary_stats,
            external_finalize=engine._run_external_finalization,
        )
        end_run.plan(cloud_enabled=True, want_polish=True, want_report=True)
        end_run.announce()
        t = threading.Thread(target=end_run.insights, daemon=True)
        t.start()
        assert ready_ev.wait(timeout=3.0)
        assert engine.agent_writes_allowed() is True
        assert engine.external_agent_status()["awaiting_finalization"] is True

        res = engine.apply_external_agent_ops(
            [
                {"op": "set_rolling_summary", "text": "Team decided to ship v2 on Tuesday.", "evidence": ["sg_01"]},
                {"op": "add_item", "card": "decisions", "text": "Ship v2 on Tuesday.", "evidence": ["sg_01"]},
            ],
            pass_kind="consolidation",
        )
        assert all(r.ok for r in res)
        assert engine.complete_external_finalization(status="completed", message="All set") is True
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert engine.agent_writes_allowed() is False
        fin = engine.store.snapshot()["finalization"]
        assert fin["status"] == "completed"

        all_events = fresh_bus.recent(100)
        assert any(e.type == catalog.MEETING_FINALIZATION_READY for e in all_events)
        finalized_events = [e for e in all_events if e.type == catalog.MEETING_FINALIZED]
        assert len(finalized_events) == 1
        assert finalized_events[0].data["ok"] is True
    finally:
        engine._stop_intelligence()
        events.set_bus(prev_bus)
        fresh_bus.close()


def test_external_finalization_timeout_and_shutdown_cancel(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path, timeout_s=0.12)
    try:
        _seed_segments(repo, engine.meeting_id, [("sg_01", 1.0, "Quick check.")])
        engine.touch_external_agent(agent_name="slow_agent")
        engine.store.update_runtime_fields(status="ended")
        end_run = EndRun(
            engine.meeting_id,
            complete=True,
            unfinished=0,
            scheduler=None,
            will_offline=False,
            will_speaker_id=False,
            set_finalization=engine._set_finalization,
            redecode=lambda _cb: False,
            redecode_failure=lambda: "",
            identify_speakers=lambda **_kw: {"status": "skipped", "detail": ""},
            allow_agent_writes=engine.allow_agent_writes,
            revoke_agent_writes=engine.revoke_agent_writes,
            core_is_healthy=engine._core_is_healthy,
            offline_message=engine._intelligence_offline_message,
            summary_stats=engine._finalization_summary_stats,
            external_finalize=engine._run_external_finalization,
        )
        end_run.plan(cloud_enabled=True, want_polish=True, want_report=True)
        end_run.announce()
        t0 = time.monotonic()
        end_run.insights()
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0
        fin = engine.store.snapshot()["finalization"]
        assert fin["status"] == "failed"
        assert fin["can_skip"] is False
        assert "timed out" in fin["message"].lower() or "external" in fin["message"].lower()
    finally:
        engine._stop_intelligence()

    # Shutdown / cancel_finalization wakes waiter immediately and fails pending note requests
    bridge = ExternalMcpBridge("m_cancel")
    req_id, fut = bridge.queue_note_request("Reformat")
    assert req_id
    bridge.begin_finalization_wait(timeout_s=30.0)
    outcome_box: List[Any] = []
    waiter = threading.Thread(target=lambda: outcome_box.append(bridge.wait_for_finalization(30.0)), daemon=True)
    waiter.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    bridge.cancel_finalization("Shutting down")
    waiter.join(timeout=2.0)
    assert not waiter.is_alive()
    assert time.monotonic() - t0 < 1.5
    assert outcome_box and outcome_box[0].status == "failed"
    assert fut.result(timeout=1.0).ok is False


def test_external_finalization_short_circuits_on_empty_transcript(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path, timeout_s=30.0)
    try:
        # Even when an agent connected, 0 transcript segments must not block waiting.
        engine.touch_external_agent(agent_name="connected_agent")
        ready_events: List[Dict[str, Any]] = []
        engine.add_listener(
            lambda kind, payload: ready_events.append(payload)
            if kind == "external_finalization_ready"
            else None
        )
        engine.store.update_runtime_fields(status="ended")
        end_run = EndRun(
            engine.meeting_id,
            complete=True,
            unfinished=0,
            scheduler=None,
            will_offline=False,
            will_speaker_id=False,
            set_finalization=engine._set_finalization,
            redecode=lambda _cb: False,
            redecode_failure=lambda: "",
            identify_speakers=lambda **_kw: {"status": "skipped", "detail": ""},
            allow_agent_writes=engine.allow_agent_writes,
            revoke_agent_writes=engine.revoke_agent_writes,
            core_is_healthy=engine._core_is_healthy,
            offline_message=engine._intelligence_offline_message,
            summary_stats=engine._finalization_summary_stats,
            external_finalize=engine._run_external_finalization,
        )
        end_run.plan(cloud_enabled=True, want_polish=True, want_report=True)
        end_run.announce()
        t0 = time.monotonic()
        end_run.insights()
        assert time.monotonic() - t0 < 1.0
        assert ready_events == []
        fin = engine.store.snapshot()["finalization"]
        assert fin["status"] == "completed"
        assert fin["can_skip"] is False
        assert "no speech" in fin["message"].lower()
        by_id = {s["id"]: s for s in fin["steps"]}
        assert by_id["polish"]["status"] == "skipped"
        assert by_id["consolidation"]["status"] == "skipped"
        assert by_id["finalize"]["status"] == "completed"
    finally:
        engine._stop_intelligence()


def test_external_finalization_short_circuits_when_no_agent_connected(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path, timeout_s=30.0)
    try:
        _seed_segments(repo, engine.meeting_id, [("sg_01", 1.0, "Hello everyone.")])
        ready_events: List[Dict[str, Any]] = []
        engine.add_listener(
            lambda kind, payload: ready_events.append(payload)
            if kind == "external_finalization_ready"
            else None
        )
        engine.store.update_runtime_fields(status="ended")
        end_run = EndRun(
            engine.meeting_id,
            complete=True,
            unfinished=0,
            scheduler=None,
            will_offline=False,
            will_speaker_id=False,
            set_finalization=engine._set_finalization,
            redecode=lambda _cb: False,
            redecode_failure=lambda: "",
            identify_speakers=lambda **_kw: {"status": "skipped", "detail": ""},
            allow_agent_writes=engine.allow_agent_writes,
            revoke_agent_writes=engine.revoke_agent_writes,
            core_is_healthy=engine._core_is_healthy,
            offline_message=engine._intelligence_offline_message,
            summary_stats=engine._finalization_summary_stats,
            external_finalize=engine._run_external_finalization,
        )
        end_run.plan(cloud_enabled=True, want_polish=True, want_report=True)
        end_run.announce()
        t0 = time.monotonic()
        end_run.insights()
        assert time.monotonic() - t0 < 1.0
        assert ready_events == []
        fin = engine.store.snapshot()["finalization"]
        assert fin["status"] == "completed"
        assert fin["can_skip"] is False
        assert "no external mcp agent connected" in fin["message"].lower()
        by_id = {s["id"]: s for s in fin["steps"]}
        assert by_id["polish"]["status"] == "skipped"
        assert by_id["consolidation"]["status"] == "skipped"
        assert by_id["finalize"]["status"] == "completed"
    finally:
        engine._stop_intelligence()


def test_external_finalization_user_skip_and_context_touch(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path, timeout_s=30.0)
    try:
        _seed_segments(repo, engine.meeting_id, [("sg_01", 1.0, "Ship on Tuesday.")])
        runtime = _FakeRuntime(engine, repo)
        controller = _FakeController(runtime, db)

        # Reading intelligence context marks the external MCP bridge as connected.
        assert engine.external_agent_status()["connected"] is False
        ctx = app_control_ext.get_meeting_intelligence_context(controller)
        assert ctx["external_agent"]["connected"] is True

        ready_ev = threading.Event()
        engine.add_listener(
            lambda kind, _payload: ready_ev.set()
            if kind == "external_finalization_ready"
            else None
        )
        engine.store.update_runtime_fields(status="ended")
        end_run = EndRun(
            engine.meeting_id,
            complete=True,
            unfinished=0,
            scheduler=None,
            will_offline=False,
            will_speaker_id=False,
            set_finalization=engine._set_finalization,
            redecode=lambda _cb: False,
            redecode_failure=lambda: "",
            identify_speakers=lambda **_kw: {"status": "skipped", "detail": ""},
            allow_agent_writes=engine.allow_agent_writes,
            revoke_agent_writes=engine.revoke_agent_writes,
            core_is_healthy=engine._core_is_healthy,
            offline_message=engine._intelligence_offline_message,
            summary_stats=engine._finalization_summary_stats,
            external_finalize=engine._run_external_finalization,
        )
        end_run.plan(cloud_enabled=True, want_polish=True, want_report=True)
        end_run.announce()
        t = threading.Thread(target=end_run.insights, daemon=True)
        t.start()
        assert ready_ev.wait(timeout=3.0)

        waiting_fin = engine.store.snapshot()["finalization"]
        assert waiting_fin["status"] == "running"
        assert waiting_fin["can_skip"] is True

        t0 = time.monotonic()
        assert engine.skip_external_finalization() is True
        assert engine.skip_external_finalization() is False
        t.join(timeout=3.0)
        assert not t.is_alive()
        assert time.monotonic() - t0 < 1.5
        assert engine.agent_writes_allowed() is False

        fin = engine.store.snapshot()["finalization"]
        assert fin["status"] == "completed"
        assert fin["can_skip"] is False
        assert "skipped" in fin["message"].lower()
        by_id = {s["id"]: s for s in fin["steps"]}
        assert by_id["polish"]["status"] == "skipped"
        assert by_id["consolidation"]["status"] == "skipped"
        assert by_id["finalize"]["status"] == "completed"
    finally:
        engine._stop_intelligence()


# ---------------------------------------------------------------------------
# 5. Custom reports (waiting slot + ad-hoc) and MCP/REST permission gating
# ---------------------------------------------------------------------------


def test_mcp_and_rest_permission_gating_and_custom_reports(tmp_path, monkeypatch):
    fresh_bus = events.EventBus()
    prev_bus = events.set_bus(fresh_bus)
    db, repo, engine = _make_live_engine(tmp_path)
    _seed_segments(repo, engine.meeting_id, [("sg_01", 1.0, "Budget approved at $500.")])

    runtime = _FakeRuntime(engine, repo)
    controller = _FakeController(runtime, db)
    app_control = _FakeAppControl(controller)
    prev_control = set_app_control(app_control)
    mem_settings = InMemorySettings()
    mem_settings.save_setting(SettingsKey.API_LIVE_EVENTS, True)
    mem_settings.save_setting(SettingsKey.API_MEETING_INTELLIGENCE, False)
    mem_settings.save_setting(SettingsKey.API_CONTROL_MEETINGS, False)

    app = create_app(
        str(tmp_path / "history.db"),
        TOKEN,
        settings=mem_settings,
    )
    headers = {"Authorization": f"Bearer {TOKEN}"}
    try:
        with TestClient(app, base_url="http://127.0.0.1") as tc:
            # Read context works even while meeting_intelligence write switch is off
            r_ctx = tc.get("/v1/meetings/intelligence/context", headers=headers)
            assert r_ctx.status_code == 200
            assert r_ctx.json()["meeting_id"] == engine.meeting_id

            # All 5 REST write routes return 403 permission_denied while switch is off
            for path, body in (
                ("/v1/meetings/intelligence/patch", {"ops": [{"op": "set_topic", "text": "T", "evidence": ["sg_01"]}]}),
                ("/v1/meetings/intelligence/activity", {"label": "Working"}),
                ("/v1/meetings/intelligence/notes/complete", {"request_id": "nreq_1"}),
                ("/v1/meetings/intelligence/finalize", {"status": "completed"}),
                ("/v1/meetings/intelligence/reports/submit", {"markdown": "# Hi", "title": "Brief"}),
            ):
                resp = tc.post(path, json=body, headers=headers)
                assert resp.status_code == 403, f"{path} returned {resp.status_code}"
                assert resp.json()["error"]["code"] == "permission_denied"

            # Enable permission live (no restart needed)
            mem_settings.save_setting(SettingsKey.API_MEETING_INTELLIGENCE, True)
            mcp = InProcessMcpClient(tc, TOKEN)

            patch_out = mcp.call_tool(
                "patch_meeting_state",
                {
                    "meeting_id": engine.meeting_id,
                    "pass_kind": "cards",
                    "ops": [{"op": "add_item", "card": "decisions", "text": "Budget approved at $500.", "evidence": ["sg_01"]}],
                },
            )
            assert patch_out["applied"] == 1 and patch_out["rejected"] == 0

            act_out = mcp.call_tool(
                "report_meeting_agent_activity",
                {"meeting_id": engine.meeting_id, "label": "Synced", "kind": "settled", "agent_name": "pytest-agent"},
            )
            assert act_out["ok"] is True
            assert engine.external_agent_status()["agent_name"] == "pytest-agent"

            # Custom report: queued waiting slot + ad-hoc report (ended + finalized meeting)
            engine.store.update_runtime_fields(
                status="ended",
                finalization=FinalizationState(status="completed", message="Ready"),
            )
            started = start_custom_report(
                engine.store,
                repo,
                "Write a short budget summary.",
                provider=MeetingAgentCore.EXTERNAL_MCP,
                model="",
            )
            assert started["ok"] and started.get("external") is True
            assert any(e.type == catalog.MEETING_CUSTOM_REPORT_REQUESTED for e in fresh_bus.recent(50))

            rep_out = mcp.call_tool(
                "submit_meeting_custom_report",
                {
                    "meeting_id": engine.meeting_id,
                    "report_id": started["report_id"],
                    "title": "Budget Summary",
                    "markdown": "# Budget Summary\n\nApproved at $500.",
                },
            )
            assert rep_out["ok"] is True and rep_out["status"] == "ready"

            # Ad-hoc report without pre-existing running report_id
            adhoc = submit_external_custom_report(
                engine.store,
                markdown="# Ad-hoc Notes\n\nExtra analysis.",
                title="Ad-hoc Notes",
                request_text="Extra analysis",
            )
            assert adhoc["ok"] is True and adhoc["status"] == "ready"

            # Saved-meeting fallback: detach engine and finalize saved meeting directly
            runtime._engine = None
            runtime._active = False
            saved_fin = tc.post(
                "/v1/meetings/intelligence/finalize",
                json={"meeting_id": engine.meeting_id, "status": "completed", "message": "Saved finalize"},
                headers=headers,
            )
            assert saved_fin.status_code == 200
            assert saved_fin.json()["mode"] == "saved_meeting"
    finally:
        set_app_control(prev_control)
        engine._stop_intelligence()
        events.set_bus(prev_bus)
        fresh_bus.close()


# ---------------------------------------------------------------------------
# 6. Bundled skill manifest includes meeting-intelligence.md
# ---------------------------------------------------------------------------


def test_bundled_skill_includes_meeting_intelligence_reference():
    bundles = load_skills()
    ow = next(skill for skill in bundles if skill.slug == "openwhisper")
    paths = {f.rel_path for f in ow.files}
    uris = {f.uri for f in ow.files}
    assert "references/meeting-intelligence.md" in paths
    assert "skill://openwhisper/references/meeting-intelligence.md" in uris


# ---------------------------------------------------------------------------
# 7. Qt Settings UI, Consent Dialog, and Meeting Mode Tab destination copy
# ---------------------------------------------------------------------------


def test_qt_settings_and_consent_copy_for_external_mcp(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from ui_qt.dialogs.meeting_consent_dialog import MeetingConsentDialog
    from ui_qt.widgets.meeting_mode_tab import ai_insights_destination

    app = QApplication.instance() or QApplication([])
    assert app is not None

    where, privacy = ai_insights_destination({SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.EXTERNAL_MCP})
    assert where == "External MCP agent"
    assert "never audio" in privacy

    dlg = MeetingConsentDialog(agent_id=MeetingAgentCore.EXTERNAL_MCP)
    try:
        loc = dlg._location_text()
        assert "Act as Meeting Intelligence" in loc
        assert "untrusted input" in loc
        assert dlg.remote is True
    finally:
        dlg.close()
        dlg.deleteLater()


def test_live_notes_setup_from_meeting_start_screen(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import Mock

    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    from services.agent_mcp.runtime import ServerStatus
    from ui_qt.dialogs import meeting_agent_setup as setup
    from ui_qt.widgets import meeting_mode_tab

    app = QApplication.instance() or QApplication([])
    saved = InMemorySettings({
        SettingsKey.API_LIVE_EVENTS: False,
        SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI,
    })
    server = Mock()
    server.status.return_value = ServerStatus("stopped", "", 8767)

    def start_server(port, *, tailscale):
        server.status.return_value = ServerStatus("starting", "", port)

    server.start.side_effect = start_server
    server.token.return_value = TOKEN
    clipboard = Mock()
    monkeypatch.setattr(setup, "runtime", server)
    monkeypatch.setattr(setup, "settings_manager", saved)
    monkeypatch.setattr("services.agent_mcp.runtime.runtime", server)
    monkeypatch.setattr(meeting_mode_tab, "settings_manager", saved)
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    tab = meeting_mode_tab.MeetingModeTab()
    toggled = Mock()
    started = Mock()
    tab.cloud_toggled.connect(toggled)
    tab.start_requested.connect(started)

    def enable():
        dialog = app.activeModalWidget()
        assert dialog is not None
        QTimer.singleShot(3000, dialog.reject)
        assert dialog.include_connection.isChecked()
        dialog.copy_button.click()
        server.status.return_value = ServerStatus("running", "", 8767)

    try:
        # First-time click: enables MCP + meeting permissions and includes connection details,
        # without hijacking MEETING_AGENT_CORE or toggling built-in AI notes on.
        QTimer.singleShot(0, enable)
        tab.agent_prompt_button.click()
        assert saved.values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI
        for key in (
            SettingsKey.MCP_ENABLED,
            SettingsKey.API_LIVE_EVENTS,
            SettingsKey.API_MEETING_INTELLIGENCE,
        ):
            assert saved.values[key] is True
        assert SettingsKey.API_CONTROL_MEETINGS not in saved.values
        server.start.assert_called_once()
        server.stop.assert_not_called()
        (prompt,), _ = clipboard.setText.call_args
        assert TOKEN in prompt
        assert "patch_meeting_state" in prompt
        assert "recent_events" in prompt
        assert tab.agent_prompt_button.value_text() == "Copied ✓"
        toggled.assert_not_called()
        started.assert_not_called()

        # Second click when MCP is already running + ready: instant direct copy,
        # no modal dialog and no bearer token pasted into chat.
        clipboard.reset_mock()
        tab.agent_prompt_button.click()
        (short_prompt,), _ = clipboard.setText.call_args
        assert TOKEN not in short_prompt
        assert "patch_meeting_state" in short_prompt
        assert "meeting-intelligence.md" in short_prompt
    finally:
        tab.close()
        tab.deleteLater()


@pytest.mark.parametrize("enabled_before", [False, True])
def test_cancel_live_notes_setup_preserves_settings_and_existing_server(monkeypatch, enabled_before):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import Mock

    from PyQt6.QtWidgets import QApplication

    from services.agent_mcp.runtime import ServerStatus
    from ui_qt.dialogs import meeting_agent_setup as setup

    app = QApplication.instance() or QApplication([])
    assert app is not None
    saved = InMemorySettings({SettingsKey.MCP_ENABLED: enabled_before})
    server = Mock()
    server.status.side_effect = [
        ServerStatus("starting" if enabled_before else "stopped", "", 8767),
        ServerStatus("starting" if enabled_before else "stopped", "", 8767),
        ServerStatus("starting", "", 8767),
    ]
    monkeypatch.setattr(setup, "runtime", server)
    monkeypatch.setattr(setup, "settings_manager", saved)
    dialog = setup.MeetingAgentSetupDialog()
    dialog.copy_button.click()
    dialog.reject()
    assert saved.values == {SettingsKey.MCP_ENABLED: enabled_before}
    assert server.stop.call_count == (0 if enabled_before else 1)
    server.token.assert_not_called()
    dialog.deleteLater()


def test_live_notes_start_failure_can_retry_without_switching_agents(monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from unittest.mock import Mock

    from PyQt6.QtWidgets import QApplication

    from services.agent_mcp.runtime import ServerStatus
    from ui_qt.dialogs import meeting_agent_setup as setup

    app = QApplication.instance() or QApplication([])
    assert app is not None
    saved = InMemorySettings({SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI})
    server = Mock()
    error = ServerStatus("error", "Port in use", 8767)
    server.status.side_effect = [
        ServerStatus("stopped", "", 8767),
        ServerStatus("stopped", "", 8767),
        error,
        error,
        ServerStatus("running", "", 8767),
    ]
    server.token.return_value = TOKEN
    clipboard = Mock()
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    monkeypatch.setattr(setup, "runtime", server)
    monkeypatch.setattr(setup, "settings_manager", saved)
    dialog = setup.MeetingAgentSetupDialog()
    dialog.copy_button.click()
    assert saved.values == {SettingsKey.MEETING_AGENT_CORE: MeetingAgentCore.PI}
    assert dialog.status.text() == error.message
    clipboard.setText.assert_not_called()
    dialog.copy_button.click()
    assert saved.values[SettingsKey.MEETING_AGENT_CORE] == MeetingAgentCore.PI
    assert saved.values[SettingsKey.API_MEETING_INTELLIGENCE] is True
    clipboard.setText.assert_called_once()
    dialog.deleteLater()


def test_external_mcp_infers_start_s_for_live_notes_and_timeline(tmp_path):
    db, repo, engine = _make_live_engine(tmp_path)
    try:
        _seed_segments(repo, engine.meeting_id, [
            ("sg_01", 1.0, "Team agreed on SQLite caching."),
            ("sg_02", 5.0, "Switched to comparing AI APIs."),
        ])
        results = engine.apply_external_agent_ops(
            [
                {
                    "op": "add_item",
                    "card": "live_notes",
                    "text": "Team agreed on SQLite caching.",
                    "data": {"heading": "Storage"},
                    "evidence": ["sg_01"],
                }
            ],
            pass_kind="notes",
            agent_name="casual-agent",
        )
        assert len(results) == 1 and results[0].ok
        note = engine.store.snapshot()["cards"]["live_notes"][0]
        assert note["data"]["start_s"] == 1.0

        tl_results = engine.apply_external_agent_ops(
            [
                {
                    "op": "add_item",
                    "card": "timeline",
                    "text": "Switched to comparing AI APIs.",
                    "evidence": ["sg_02"],
                }
            ],
            pass_kind="cards",
            agent_name="casual-agent",
        )
        assert len(tl_results) == 1 and tl_results[0].ok
        beat = engine.store.snapshot()["cards"]["timeline"][0]
        assert beat["data"]["start_s"] == 5.0
    finally:
        engine._stop_intelligence()
        db.close()


# ---------------------------------------------------------------------------
# 8. Replay benchmark smoke check (all 7 scenarios over real MCP)
# ---------------------------------------------------------------------------


def test_external_mcp_replay_benchmark_passes_all_scenarios():
    report = run_replay_benchmark()
    assert report["all_passed"] is True, json.dumps(report, indent=2)
    assert report["total_checks"] == 8
    assert report["passed_checks"] == 8
