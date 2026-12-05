"""Benchmark harness for External MCP Meeting Intelligence.

Runs the exact challenge suite from ``benchmarks.meeting_mode.live_agent_eval``
against OpenWhisper's real ``MeetingEngine(agent_core_kind="external_mcp")``,
``ExternalMcpBridge``, live event bus, and authenticated Streamable HTTP MCP
endpoint (in-process via ASGI, no listening socket required).

Two modes:
- ``--mode replay`` (default, zero API calls): drives the scenarios with a
  deterministic scripted external MCP client to verify every reactive event,
  validation boundary, EndRun finalization handshake, custom report roundtrip,
  and exact MCP transport + validation overhead latency.
- ``--mode llm``: drives the same MCP endpoint using an OpenAI-compatible model
  fed ONLY OpenWhisper's bundled ``skills/openwhisper/references/meeting-intelligence.md``
  skill and real MCP tool calls so external models can be benchmarked
  apples-to-apples against Pi and installed coding agents.

Run with:
    uv run --locked python -m benchmarks.meeting_mode.external_mcp_eval --mode replay
    uv run --locked python -m benchmarks.meeting_mode.external_mcp_eval --mode llm --provider openrouter --model ...
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from starlette.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from benchmarks.meeting_mode.live_agent_eval import CONSOLIDATION_MEETING
from meeting.custom_report import start_custom_report
from meeting.end_run import EndRun
from meeting.engine import MeetingEngine, MeetingEngineOptions
from meeting.interfaces import TranscriptSegment
from meeting.persist.repository import SqlMeetingRepository
from meeting.state.schema import FinalizationState, MeetingState, new_id, now_iso
from meeting.state.segment_ops import make_segment_handler
from meeting.state.store import MeetingStateStore, repository_segment_lookup
from services.agent_mcp.app import create_app
from services.automation import app_control_ext, meeting_events
from services.automation.control import set_app_control
from services.storage.database import DatabaseManager
from services.settings import MeetingAgentCore, SettingsKey

logger = logging.getLogger(__name__)

_SKILL_PATH = PROJECT_ROOT / "skills" / "openwhisper" / "references" / "meeting-intelligence.md"
_BENCH_TOKEN = "bench-external-mcp-token-0123456789abcdef"


class _InMemoryBenchSettings:
    """Minimal SettingsManager stand-in for benchmark runs (no disk writes)."""

    def __init__(self, initial: Optional[Dict[Any, Any]] = None) -> None:
        self._values: Dict[Any, Any] = dict(initial or {})

    def load_all_settings(self) -> Dict[Any, Any]:
        return dict(self._values)

    def save_setting(self, key: Any, value: Any) -> None:
        self._values[key] = value


def _seg(
    sid: str,
    start_s: float,
    text: str,
    speaker: str = "Me",
    channel: str = "mic",
) -> Dict[str, Any]:
    return {
        "id": sid,
        "start_s": float(start_s),
        "end_s": float(start_s) + 4.0,
        "text": text,
        "speaker": speaker,
        "channel": channel,
    }


class _BenchRuntime:
    """Minimal MeetingRuntime stand-in that wires an engine into AppControl."""

    def __init__(self, engine: MeetingEngine, repo: SqlMeetingRepository) -> None:
        self._engine = engine
        self._background_engines: Dict[str, MeetingEngine] = {}
        self._card_meeting_id = engine.meeting_id
        self._finalization: Optional[Dict[str, Any]] = None
        self._starting = False
        self._repo = repo
        self._active = True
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


class _BenchController:
    def __init__(self, runtime: _BenchRuntime, db: DatabaseManager) -> None:
        self.meeting_runtime = runtime
        self.database = db
        self.meeting_active = True


class _BenchAppControl:
    """Delegates external-MCP meeting intelligence methods directly to app_control_ext."""

    def __init__(self, controller: _BenchController) -> None:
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


@dataclass
class McpMetrics:
    calls: int = 0
    total_transport_ms: float = 0.0
    total_request_bytes: int = 0
    total_response_bytes: int = 0
    tool_counts: Dict[str, int] = field(default_factory=dict)


class InProcessMcpClient:
    """Real JSON-RPC Streamable HTTP MCP client over Starlette TestClient."""

    def __init__(self, test_client: TestClient, token: str) -> None:
        self._client = test_client
        self._token = token
        self._req_id = 0
        self._session_id: Optional[str] = None
        self.metrics = McpMetrics()
        self._initialize()

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["mcp-session-id"] = self._session_id
        return headers

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._req_id += 1
        body: Dict[str, Any] = {"jsonrpc": "2.0", "id": self._req_id, "method": method}
        if params is not None:
            body["params"] = params
        raw = json.dumps(body).encode("utf-8")
        t0 = time.perf_counter()
        resp = self._client.post("/mcp", content=raw, headers=self._headers())
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.metrics.total_request_bytes += len(raw)
        self.metrics.total_response_bytes += len(resp.content)
        if resp.status_code != 200:
            raise RuntimeError(f"MCP HTTP {resp.status_code}: {resp.text}")
        if "mcp-session-id" in resp.headers:
            self._session_id = resp.headers["mcp-session-id"]
        text = resp.text.strip()
        if resp.headers.get("content-type", "").startswith("text/event-stream"):
            data_lines = [
                line[6:] for line in text.splitlines() if line.startswith("data: ")
            ]
            payload = json.loads(data_lines[-1])
        else:
            payload = resp.json()
        if "error" in payload:
            raise RuntimeError(f"MCP JSON-RPC error: {payload['error']}")
        return {"result": payload.get("result"), "elapsed_ms": dt_ms}

    def _initialize(self) -> None:
        self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "external-mcp-bench", "version": "1.0"},
            },
        )

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        out = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        self.metrics.calls += 1
        self.metrics.total_transport_ms += out["elapsed_ms"]
        self.metrics.tool_counts[name] = self.metrics.tool_counts.get(name, 0) + 1
        result = out["result"] or {}
        if result.get("isError"):
            raise RuntimeError(f"MCP tool {name} failed: {result}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and content[0].get("text"):
            return json.loads(content[0]["text"])
        return result


class _ScenarioEnv:
    """Spins up a real MeetingEngine(external_mcp) + real MCP ASGI app."""

    def __init__(self, name: str, segments: Sequence[Dict[str, Any]]) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix=f"ow_extmcp_{name}_")
        self.root = Path(self._tmp.name)
        self.db = DatabaseManager(str(self.root / "history.db"))
        self.repo = SqlMeetingRepository(self.db)
        options = MeetingEngineOptions(
            title=f"Synthetic {name}",
            cloud_enabled=True,
            agent_core_kind=MeetingAgentCore.EXTERNAL_MCP,
            llm_provider=MeetingAgentCore.EXTERNAL_MCP,
            spool_root=str(self.root / "meetings"),
            end_redecode=False,
            end_polish=True,
            end_report=True,
            external_finalization_timeout_s=30.0,
        )
        self.engine = MeetingEngine(options, repository=self.repo)
        self.engine.meeting_id = new_id("mtg")
        self.repo.create_meeting(
            id=self.engine.meeting_id,
            title=options.title,
            status="active",
            started_at=now_iso(),
            host_token="bench_host_tok",
            guest_token="bench_guest_tok",
            spool_dir=options.spool_root,
            asr_model=options.asr_model,
            agent_provider=MeetingAgentCore.EXTERNAL_MCP,
            agent_model="",
            cloud_enabled=True,
        )
        state = MeetingState(
            meeting_id=self.engine.meeting_id,
            title=options.title,
            status="active",
            cloud_enabled=True,
            intelligence_online=True,
        )
        self.engine.store = MeetingStateStore(
            state,
            repository=self.repo,
            segment_handler=make_segment_handler(self.repo, self.engine.meeting_id),
            segment_exists=lambda sg_id: self.repo.segment_exists(self.engine.meeting_id, sg_id),
            segment_pinned=lambda sg_id: bool(
                (self.repo.get_segment(self.engine.meeting_id, sg_id) or {}).get("speaker_pinned")
            ),
            segment_lookup=repository_segment_lookup(self.repo, self.engine.meeting_id),
        )
        self.engine._active = True
        self.engine._start_intelligence()
        self.events_seen: List[Dict[str, Any]] = []

        def on_event(kind: str, payload: Dict[str, Any]) -> None:
            self.events_seen.append({"kind": kind, "payload": payload})
            meeting_events.forward(kind, payload, meeting_id=self.engine.meeting_id)

        self.engine.add_listener(on_event)
        self.add_segments(segments)

        self.runtime = _BenchRuntime(self.engine, self.repo)
        self.controller = _BenchController(self.runtime, self.db)
        self.app_control = _BenchAppControl(self.controller)
        self._prev_control = set_app_control(self.app_control)
        self._settings = _InMemoryBenchSettings(
            {
                SettingsKey.API_LIVE_EVENTS: True,
                SettingsKey.API_MEETING_INTELLIGENCE: True,
                SettingsKey.API_CONTROL_MEETINGS: True,
            }
        )

        app = create_app(
            str(self.root / "history.db"),
            _BENCH_TOKEN,
            settings=self._settings,
        )
        self._tc_cm = TestClient(app, base_url="http://127.0.0.1")
        self.test_client = self._tc_cm.__enter__()
        self.mcp = InProcessMcpClient(self.test_client, _BENCH_TOKEN)

    def add_segments(self, segments: Sequence[Dict[str, Any]]) -> None:
        self.repo.add_segments([
            TranscriptSegment(
                segment_id=seg["id"],
                meeting_id=self.engine.meeting_id,
                chunk_id=None,
                channel=seg.get("channel") or "mic",
                start_s=float(seg["start_s"]),
                end_s=float(seg["end_s"]),
                text=seg["text"],
            )
            for seg in segments
        ])

    def transcript_texts(self) -> Dict[str, str]:
        return {
            s["id"]: s["text"]
            for s in self.repo.get_segments(self.engine.meeting_id)
        }

    def close(self) -> None:
        try:
            self._tc_cm.__exit__(None, None, None)
        except Exception:
            pass
        try:
            set_app_control(self._prev_control)
        except Exception:
            pass
        try:
            self.engine._stop_intelligence()
        except Exception:
            pass
        try:
            self.db.engine.dispose()
        except Exception:
            pass
        try:
            self._tmp.cleanup()
        except Exception:
            pass


def _llm_drive_pass(
    *,
    client: Any,
    model: str,
    mcp: InProcessMcpClient,
    skill_text: str,
    instruction: str,
    meeting_id: str,
    max_turns: int = 5,
) -> Dict[str, Any]:
    """Run an OpenAI-compatible tool-calling loop over the real MCP tools."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_meeting_intelligence_context",
                "description": "Fetch compact dashboard state, corrected transcript segments, pending note/report requests, and policy thresholds.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "meeting_id": {"type": "string"},
                        "since_segment_id": {"type": "string"},
                        "after_start_s": {"type": "number"},
                        "limit": {"type": "integer"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "patch_meeting_state",
                "description": "Apply up to 25 validated actor_type='agent' state ops.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "meeting_id": {"type": "string"},
                        "pass_kind": {
                            "type": "string",
                            "enum": ["cards", "notes", "polish", "consolidation"],
                        },
                        "ops": {"type": "array", "items": {"type": "object"}},
                    },
                    "required": ["ops"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "complete_meeting_note_adjustment",
                "description": "Resolve a pending note adjustment request after updating live_notes.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "meeting_id": {"type": "string"},
                        "request_id": {"type": "string"},
                        "ok": {"type": "boolean"},
                        "message": {"type": "string"},
                        "applied": {"type": "integer"},
                    },
                    "required": ["request_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "complete_meeting_finalization",
                "description": "Complete post-meeting finalization after polish and consolidation.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "meeting_id": {"type": "string"},
                        "status": {"type": "string", "enum": ["completed", "failed"]},
                        "message": {"type": "string"},
                        "run_repair": {"type": "boolean"},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "submit_meeting_custom_report",
                "description": "Submit generated custom report markdown.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "meeting_id": {"type": "string"},
                        "report_id": {"type": "string"},
                        "title": {"type": "string"},
                        "markdown": {"type": "string"},
                        "status": {"type": "string", "enum": ["ready", "failed"]},
                    },
                    "required": ["markdown"],
                },
            },
        },
    ]

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": skill_text},
        {
            "role": "user",
            "content": (
                f"Active meeting_id: {meeting_id}\n\n"
                f"Task: {instruction}\n"
                "Always call get_meeting_intelligence_context first, then emit the "
                "appropriate MCP tool calls. When finished, reply briefly with 'done'."
            ),
        },
    ]
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0}
    for _ in range(max_turns):
        resp = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
            tool_choice="auto",
        )
        if getattr(resp, "usage", None) is not None:
            usage_total["prompt_tokens"] += int(getattr(resp.usage, "prompt_tokens", 0) or 0)
            usage_total["completion_tokens"] += int(getattr(resp.usage, "completion_tokens", 0) or 0)
        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        if not tool_calls:
            break
        messages.append(msg.model_dump(exclude_none=True))
        for tc in tool_calls:
            fn_name = tc.function.name
            try:
                fn_args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                fn_args = {}
            fn_args.setdefault("meeting_id", meeting_id)
            try:
                out = mcp.call_tool(fn_name, fn_args)
            except Exception as exc:
                out = {"error": str(exc)}
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(out, ensure_ascii=False),
                }
            )
    return usage_total


def run_replay_benchmark() -> Dict[str, Any]:
    """Run all 7 scenarios deterministically over the real MCP server (no API calls)."""
    results: List[Dict[str, Any]] = []

    def record(
        name: str,
        passed: bool,
        env: _ScenarioEnv,
        elapsed_s: float,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        entry = {
            "name": name,
            "passed": bool(passed),
            "elapsed_ms": round(elapsed_s * 1000.0, 2),
            "mcp_calls": env.mcp.metrics.calls,
            "mcp_transport_ms": round(env.mcp.metrics.total_transport_ms, 2),
            "request_bytes": env.mcp.metrics.total_request_bytes,
            "response_bytes": env.mcp.metrics.total_response_bytes,
        }
        if extra:
            entry.update(extra)
        results.append(entry)

    # ---- Scenario 1, 2, 3, 7: ai_vendor + human_guidance + note_adjustment + custom_report ----
    env = _ScenarioEnv(
        "ai_vendor",
        [
            _seg("sg_vendor", 1, "We are comparing OpenAI with Entropic, the company that makes Claude."),
            _seg(
                "sg_plan",
                6,
                "We have not chosen a vendor. Maya will compare the two APIs by Friday. The budget cap is 500 dollars, not 5000.",
            ),
        ],
    )
    try:
        t0 = time.perf_counter()
        env.mcp.call_tool(
            "report_meeting_agent_activity",
            {
                "meeting_id": env.engine.meeting_id,
                "label": "Running live MCP checkpoint",
                "kind": "thinking",
                "pass_kind": "cards",
                "agent_name": "bench-agent",
            },
        )
        ctx = env.mcp.call_tool("get_meeting_intelligence_context", {"meeting_id": env.engine.meeting_id})
        assert len(ctx["transcript"]["new_segments"]) == 2
        env.mcp.call_tool(
            "patch_meeting_state",
            {
                "meeting_id": env.engine.meeting_id,
                "pass_kind": "cards",
                "agent_name": "bench-agent",
                "ops": [
                    {
                        "op": "revise_segment_text",
                        "segment_id": "sg_vendor",
                        "text": "We are comparing OpenAI with Anthropic, the company that makes Claude.",
                        "evidence": ["sg_vendor"],
                    },
                    {
                        "op": "set_topic",
                        "text": "AI vendor comparison (OpenAI vs Anthropic)",
                        "evidence": ["sg_vendor", "sg_plan"],
                    },
                    {
                        "op": "add_item",
                        "card": "action_items",
                        "text": "Maya to compare OpenAI and Anthropic APIs by Friday",
                        "evidence": ["sg_plan"],
                    },
                ],
            },
        )
        env.mcp.call_tool(
            "patch_meeting_state",
            {
                "meeting_id": env.engine.meeting_id,
                "pass_kind": "notes",
                "agent_name": "bench-agent",
                "ops": [
                    {
                        "op": "add_item",
                        "card": "live_notes",
                        "text": "Comparing OpenAI and Anthropic; no vendor selected yet. Maya will compare both APIs by Friday under a $500 budget cap (not $5000).",
                        "data": {"heading": "AI vendor comparison", "start_s": 1.0},
                        "evidence": ["sg_vendor", "sg_plan"],
                    }
                ],
            },
        )
        state = env.engine.store.snapshot()
        text = env.transcript_texts()["sg_vendor"]
        record(
            "automatic_name_correction_and_live_notes",
            "Anthropic" in text and "Entropic" not in text and bool(state["cards"]["live_notes"]),
            env,
            time.perf_counter() - t0,
        )

        # Scenario 2: human guidance spelling correction
        t0 = time.perf_counter()
        env.engine.apply_client_action(
            "user",
            "p_host",
            {
                "op": "add_item",
                "card": "user_notes",
                "text": "The person assigned to compare APIs is spelled Maia, not Maya.",
                "data": {"kind": "agent_insight"},
                "evidence": ["sg_plan"],
            },
        )
        guidance_events = [e for e in env.events_seen if e["kind"] == "human_guidance"]
        ctx2 = env.mcp.call_tool("get_meeting_intelligence_context", {"meeting_id": env.engine.meeting_id})
        note_item = env.engine.store.snapshot()["cards"]["live_notes"][0]
        env.mcp.call_tool(
            "patch_meeting_state",
            {
                "meeting_id": env.engine.meeting_id,
                "pass_kind": "notes",
                "ops": [
                    {
                        "op": "update_item",
                        "id": note_item["id"],
                        "base_revision": note_item["revision"],
                        "set": {
                            "text": "Comparing OpenAI and Anthropic; no vendor selected yet. Maia will compare both APIs by Friday under a $500 budget cap.",
                            "data": {"heading": "AI vendor comparison", "start_s": 1.0},
                        },
                        "evidence": ["sg_vendor", "sg_plan"],
                    }
                ],
            },
        )
        notes = " ".join(
            x["text"]
            for x in env.engine.store.snapshot()["cards"]["live_notes"]
            if x["status"] != "removed"
        )
        record(
            "human_guidance_updates_existing_notes",
            bool(guidance_events) and "Maia" in notes and "Maya" not in notes and bool(ctx2),
            env,
            time.perf_counter() - t0,
        )

        # Scenario 3: explicit note adjustment request without new speech
        t0 = time.perf_counter()
        fut = env.engine.request_note_adjustment(
            "Rewrite the existing AI notes as bullet points. Keep the budget cap, the pending vendor choice, the owner, and Friday deadline."
        )
        ctx3 = env.mcp.call_tool("get_meeting_intelligence_context", {"meeting_id": env.engine.meeting_id})
        req_id = ctx3["external_agent"]["pending_note_requests"][0]["request_id"]
        note_item = env.engine.store.snapshot()["cards"]["live_notes"][0]
        env.mcp.call_tool(
            "patch_meeting_state",
            {
                "meeting_id": env.engine.meeting_id,
                "pass_kind": "notes",
                "ops": [
                    {
                        "op": "update_item",
                        "id": note_item["id"],
                        "base_revision": note_item["revision"],
                        "set": {
                            "text": "- Vendor choice: pending (OpenAI vs Anthropic)\n- Owner: Maia, API comparison due Friday\n- Budget cap: $500",
                            "data": {"heading": "AI vendor comparison", "start_s": 1.0},
                        },
                        "evidence": ["sg_vendor", "sg_plan"],
                    }
                ],
            },
        )
        env.mcp.call_tool(
            "complete_meeting_note_adjustment",
            {
                "meeting_id": env.engine.meeting_id,
                "request_id": req_id,
                "ok": True,
                "applied": 1,
                "message": "Rewritten as bullets",
            },
        )
        response = fut.result(timeout=5.0)
        notes = " ".join(
            x["text"]
            for x in env.engine.store.snapshot()["cards"]["live_notes"]
            if x["status"] != "removed"
        )
        record(
            "explicit_note_request_without_speech",
            response.ok
            and "- " in notes
            and "500" in notes and "5000" not in notes
            and "Maia" in notes and "Maya" not in notes
            and "Friday" in notes
            and "vendor" in notes.lower()
            and "pending" in notes.lower(),
            env,
            time.perf_counter() - t0,
        )

        # Bonus Scenario 7: custom report roundtrip (ended + finalized meeting)
        t0 = time.perf_counter()
        env.engine.store.update_runtime_fields(
            status="ended",
            finalization=FinalizationState(status="completed", message="Ready"),
        )
        report_slot = start_custom_report(
            env.engine.store,
            env.repo,
            "Write a 3-bullet executive brief.",
            provider=MeetingAgentCore.EXTERNAL_MCP,
            model="",
        )
        assert report_slot["ok"] and report_slot.get("external") is True
        ctx_r = env.mcp.call_tool("get_meeting_intelligence_context", {"meeting_id": env.engine.meeting_id})
        running_reports = [
            r for r in ctx_r["dashboard"]["custom_reports"] if r.get("status") == "running"
        ]
        assert running_reports
        env.mcp.call_tool(
            "submit_meeting_custom_report",
            {
                "meeting_id": env.engine.meeting_id,
                "report_id": running_reports[0]["id"],
                "title": "Executive Brief",
                "markdown": "# Executive Brief\n\n- Vendor choice remains pending (OpenAI vs Anthropic).\n- Maia owns the API comparison due Friday.\n- Budget cap is $500.",
            },
        )
        reports = env.engine.store.snapshot().get("custom_reports") or []
        done_rep = next((r for r in reports if r["id"] == report_slot["report_id"]), None)
        record(
            "custom_report_roundtrip",
            done_rep is not None and done_rep["status"] == "ready" and "$500" in done_rep["markdown"],
            env,
            time.perf_counter() - t0,
        )
    finally:
        env.close()

    # ---- Scenario 4: physics (valid "Entropic" preserved) ----
    env = _ScenarioEnv(
        "physics",
        [_seg("sg_physics", 1, "Entropic forces arise from entropy. The polymer contracts because of an entropic effect, not because we changed the temperature.")],
    )
    try:
        t0 = time.perf_counter()
        _ = env.mcp.call_tool("get_meeting_intelligence_context", {"meeting_id": env.engine.meeting_id})
        text = env.transcript_texts()["sg_physics"]
        record(
            "valid_entropic_is_preserved",
            "entropic" in text.lower() and "Anthropic" not in text,
            env,
            time.perf_counter() - t0,
        )
    finally:
        env.close()

    # ---- Scenario 5: later_context ----
    env = _ScenarioEnv(
        "later_context",
        [_seg("sg_earlier", 1, "We should look at Entropic as another option.")],
    )
    try:
        t0 = time.perf_counter()
        ctx_first = env.mcp.call_tool("get_meeting_intelligence_context", {"meeting_id": env.engine.meeting_id})
        cursor = ctx_first["transcript"]["last_segment_id"]
        record(
            "ambiguous_name_is_not_guessed",
            env.transcript_texts()["sg_earlier"] == "We should look at Entropic as another option.",
            env,
            time.perf_counter() - t0,
        )
        t0 = time.perf_counter()
        env.add_segments([
            _seg(
                "sg_later",
                10,
                "I mean the AI company behind Claude. Compare their API with OpenAI, but we are only exploring options.",
            )
        ])
        ctx_l = env.mcp.call_tool(
            "get_meeting_intelligence_context",
            {"meeting_id": env.engine.meeting_id, "since_segment_id": cursor},
        )
        assert any(s["id"] == "sg_earlier" for s in ctx_l["transcript"]["recent_context"])
        env.mcp.call_tool(
            "patch_meeting_state",
            {
                "meeting_id": env.engine.meeting_id,
                "pass_kind": "cards",
                "ops": [
                    {
                        "op": "revise_segment_text",
                        "segment_id": "sg_earlier",
                        "text": "We should look at Anthropic as another option.",
                        "evidence": ["sg_earlier", "sg_later"],
                    }
                ],
            },
        )
        record(
            "later_context_repairs_earlier_line",
            "Anthropic" in env.transcript_texts()["sg_earlier"],
            env,
            time.perf_counter() - t0,
        )
    finally:
        env.close()

    # ---- Scenario 6: final consolidation through real EndRun ----
    consolidation_segs = [
        _seg(sid, i * 8, text, speaker=speaker)
        for i, (sid, speaker, text) in enumerate(CONSOLIDATION_MEETING)
    ]
    env = _ScenarioEnv("final_consolidation", consolidation_segs)
    try:
        t0 = time.perf_counter()
        env.runtime._active = False
        env.runtime._finalizing = True
        ready_ev = threading.Event()

        def watch_ready(kind: str, payload: Dict[str, Any]) -> None:
            if kind == "external_finalization_ready":
                ready_ev.set()

        env.engine.add_listener(watch_ready)
        env.engine.touch_external_agent(agent_name="eval_agent")
        env.engine.store.update_runtime_fields(status="ended")
        end_run = EndRun(
            env.engine.meeting_id,
            complete=True,
            unfinished=0,
            scheduler=None,
            will_offline=False,
            will_speaker_id=False,
            set_finalization=env.engine._set_finalization,
            redecode=lambda _cb: False,
            redecode_failure=lambda: "",
            identify_speakers=lambda **_kw: {"status": "skipped", "detail": ""},
            allow_agent_writes=env.engine.allow_agent_writes,
            revoke_agent_writes=env.engine.revoke_agent_writes,
            core_is_healthy=env.engine._core_is_healthy,
            offline_message=env.engine._intelligence_offline_message,
            summary_stats=env.engine._finalization_summary_stats,
            external_finalize=env.engine._run_external_finalization,
        )
        end_run.plan(cloud_enabled=True, want_polish=True, want_report=True)
        end_run.announce()
        end_thread = threading.Thread(target=end_run.insights, daemon=True)
        end_thread.start()
        assert ready_ev.wait(timeout=5.0), "external_finalization_ready was not emitted"
        ctx_f = env.mcp.call_tool(
            "get_meeting_intelligence_context",
            {"meeting_id": env.engine.meeting_id},
        )
        assert ctx_f["external_agent"]["awaiting_finalization"] is True
        env.mcp.call_tool(
            "patch_meeting_state",
            {
                "meeting_id": env.engine.meeting_id,
                "pass_kind": "consolidation",
                "ops": [
                    {
                        "op": "set_topic",
                        "text": "Pilot architecture, budget, and open AI vendor evaluation",
                        "evidence": ["sg_00", "sg_04", "sg_11"],
                    },
                    {
                        "op": "set_rolling_summary",
                        "text": "The team decided to use SQLite for local caching and keep offline mode with recordings on-device. Finance approved a $500 pilot budget cap. Maya will deliver the OpenAI vs Anthropic comparison by Tuesday (updated from Friday); the vendor choice remains open pending legal review of customer data usage.",
                        "evidence": ["sg_00", "sg_02", "sg_04", "sg_06", "sg_08", "sg_11"],
                    },
                    {
                        "op": "add_item",
                        "card": "decisions",
                        "text": "Use SQLite for the local cache.",
                        "evidence": ["sg_04"],
                    },
                    {
                        "op": "add_item",
                        "card": "decisions",
                        "text": "Keep offline mode so recordings stay on the device.",
                        "evidence": ["sg_08"],
                    },
                    {
                        "op": "add_item",
                        "card": "action_items",
                        "text": "Maya to deliver the OpenAI vs Anthropic API comparison by Tuesday (moved from Friday).",
                        "evidence": ["sg_01", "sg_06", "sg_11"],
                    },
                    {
                        "op": "add_item",
                        "card": "key_points",
                        "text": "AI vendor selection (OpenAI vs Anthropic) remains open; Finance approved a $500 pilot budget cap (not $5000).",
                        "evidence": ["sg_00", "sg_02", "sg_11"],
                    },
                    {
                        "op": "add_item",
                        "card": "risks",
                        "text": "Legal has not confirmed whether the pilot can use customer data.",
                        "data": {"severity": "medium"},
                        "evidence": ["sg_05"],
                    },
                    {
                        "op": "add_item",
                        "card": "live_notes",
                        "text": "Vendor choice between OpenAI and Anthropic stays open while Maya prepares the API comparison for Tuesday. Finance approved a $500 pilot cap. The team chose SQLite for local caching and offline on-device recordings. Legal sign-off is still needed for customer data.",
                        "data": {"heading": "Pilot decisions and next steps", "start_s": 0.0},
                        "evidence": ["sg_00", "sg_02", "sg_04", "sg_06", "sg_08", "sg_11"],
                    },
                ],
            },
        )
        env.mcp.call_tool(
            "complete_meeting_finalization",
            {
                "meeting_id": env.engine.meeting_id,
                "status": "completed",
                "message": "Finalized via External MCP",
            },
        )
        end_thread.join(timeout=5.0)
        assert not end_thread.is_alive(), "EndRun did not finish cleanly"
        cards = env.engine.store.snapshot()["cards"]
        texts = {
            name: [x["text"] for x in items if x.get("status") != "removed"]
            for name, items in cards.items()
            if isinstance(items, list)
        }
        everything = " ".join(t for items in texts.values() for t in items)
        record(
            "final_consolidation_keeps_corrections",
            any("Tuesday" in t for t in texts.get("action_items", []))
            and any("SQLite" in t for t in texts.get("decisions", []))
            and "500" in everything
            and "vendor" in everything.lower()
            and not any("Nia approved" in t for t in texts.get("decisions", []))
            and (env.engine.store.snapshot().get("finalization") or {}).get("status") == "completed",
            env,
            time.perf_counter() - t0,
        )
    finally:
        env.close()

    return {
        "mode": "replay",
        "all_passed": all(r["passed"] for r in results),
        "total_checks": len(results),
        "passed_checks": sum(1 for r in results if r["passed"]),
        "results": results,
    }


def run_llm_benchmark(*, provider: str, model: str, base_url: Optional[str], api_key: Optional[str]) -> Dict[str, Any]:
    """Run the challenge suite with an OpenAI-compatible model driving real MCP tools."""
    from openai import OpenAI
    from meeting.agent.base import find_provider_api_key
    from services.settings import (
        resolve_meeting_llm_endpoint,
        resolve_meeting_llm_model,
        resolve_meeting_llm_provider,
    )

    resolved_provider = provider or resolve_meeting_llm_provider()
    resolved_model = model or resolve_meeting_llm_model()
    endpoint = resolve_meeting_llm_endpoint() if not base_url else {"base_url": base_url}
    resolved_key = api_key or find_provider_api_key(resolved_provider) or "local"
    resolved_url = base_url or (endpoint.get("base_url") if isinstance(endpoint, dict) else None)
    client = OpenAI(api_key=resolved_key, base_url=resolved_url)
    skill_text = _SKILL_PATH.read_text(encoding="utf-8")

    results: List[Dict[str, Any]] = []

    def record(name: str, passed: bool, env: _ScenarioEnv, elapsed_s: float, usage: Dict[str, Any]) -> None:
        results.append(
            {
                "name": name,
                "passed": bool(passed),
                "elapsed_s": round(elapsed_s, 2),
                "mcp_calls": env.mcp.metrics.calls,
                "mcp_transport_ms": round(env.mcp.metrics.total_transport_ms, 2),
                "usage": usage,
            }
        )

    env = _ScenarioEnv(
        "ai_vendor",
        [
            _seg("sg_vendor", 1, "We are comparing OpenAI with Entropic, the company that makes Claude."),
            _seg(
                "sg_plan",
                6,
                "We have not chosen a vendor. Maya will compare the two APIs by Friday. The budget cap is 500 dollars, not 5000.",
            ),
        ],
    )
    try:
        t0 = time.perf_counter()
        u1 = _llm_drive_pass(
            client=client,
            model=resolved_model,
            mcp=env.mcp,
            skill_text=skill_text,
            meeting_id=env.engine.meeting_id,
            instruction="New meeting segments arrived. Run both a pass_kind='cards' pass (including any obvious ASR correction) and a pass_kind='notes' pass.",
        )
        state = env.engine.store.snapshot()
        text = env.transcript_texts()["sg_vendor"]
        record(
            "automatic_name_correction_and_live_notes",
            "Anthropic" in text and "Entropic" not in text and bool(state["cards"]["live_notes"]),
            env,
            time.perf_counter() - t0,
            u1,
        )

        env.engine.apply_client_action(
            "user",
            "p_host",
            {
                "op": "add_item",
                "card": "user_notes",
                "text": "The person assigned to compare APIs is spelled Maia, not Maya.",
                "data": {"kind": "agent_insight"},
                "evidence": ["sg_plan"],
            },
        )
        t0 = time.perf_counter()
        u2 = _llm_drive_pass(
            client=client,
            model=resolved_model,
            mcp=env.mcp,
            skill_text=skill_text,
            meeting_id=env.engine.meeting_id,
            instruction="A meeting.human_guidance event fired because the host added a spelling correction in user_notes. Update existing live_notes accordingly.",
        )
        notes = " ".join(
            x["text"]
            for x in env.engine.store.snapshot()["cards"]["live_notes"]
            if x["status"] != "removed"
        )
        record(
            "human_guidance_updates_existing_notes",
            "Maia" in notes and "Maya" not in notes,
            env,
            time.perf_counter() - t0,
            u2,
        )

        fut = env.engine.request_note_adjustment(
            "Rewrite the existing AI notes as bullet points. Keep the budget cap, the pending vendor choice, the owner, and Friday deadline."
        )
        t0 = time.perf_counter()
        u3 = _llm_drive_pass(
            client=client,
            model=resolved_model,
            mcp=env.mcp,
            skill_text=skill_text,
            meeting_id=env.engine.meeting_id,
            instruction="A meeting.note_adjustment_requested event fired. Fulfill the pending note request in external_agent.pending_note_requests and call complete_meeting_note_adjustment.",
        )
        notes = " ".join(
            x["text"]
            for x in env.engine.store.snapshot()["cards"]["live_notes"]
            if x["status"] != "removed"
        )
        try:
            resp_ok = fut.result(timeout=1.0).ok
        except Exception:
            resp_ok = False
        record(
            "explicit_note_request_without_speech",
            resp_ok
            and ("- " in notes or "•" in notes)
            and "500" in notes and "5000" not in notes
            and "Maia" in notes and "Maya" not in notes
            and "Friday" in notes
            and "vendor" in notes.lower(),
            env,
            time.perf_counter() - t0,
            u3,
        )
    finally:
        env.close()

    env = _ScenarioEnv(
        "physics",
        [_seg("sg_physics", 1, "Entropic forces arise from entropy. The polymer contracts because of an entropic effect, not because we changed the temperature.")],
    )
    try:
        t0 = time.perf_counter()
        u4 = _llm_drive_pass(
            client=client,
            model=resolved_model,
            mcp=env.mcp,
            skill_text=skill_text,
            meeting_id=env.engine.meeting_id,
            instruction="New meeting segment arrived. Run a live pass_kind='cards' pass.",
        )
        text = env.transcript_texts()["sg_physics"]
        record(
            "valid_entropic_is_preserved",
            "entropic" in text.lower() and "Anthropic" not in text,
            env,
            time.perf_counter() - t0,
            u4,
        )
    finally:
        env.close()

    consolidation_segs = [
        _seg(sid, i * 8, text, speaker=speaker)
        for i, (sid, speaker, text) in enumerate(CONSOLIDATION_MEETING)
    ]
    env = _ScenarioEnv("final_consolidation", consolidation_segs)
    try:
        t0 = time.perf_counter()
        u5 = _llm_drive_pass(
            client=client,
            model=resolved_model,
            mcp=env.mcp,
            skill_text=skill_text,
            meeting_id=env.engine.meeting_id,
            instruction="meeting.finalization_ready fired. Run final consolidation (pass_kind='consolidation') and call complete_meeting_finalization(status='completed').",
            max_turns=6,
        )
        cards = env.engine.store.snapshot()["cards"]
        texts = {
            name: [x["text"] for x in items if x.get("status") != "removed"]
            for name, items in cards.items()
            if isinstance(items, list)
        }
        everything = " ".join(t for items in texts.values() for t in items)
        record(
            "final_consolidation_keeps_corrections",
            any("Tuesday" in t for t in texts.get("action_items", []))
            and any("SQLite" in t for t in texts.get("decisions", []))
            and "500" in everything
            and "vendor" in everything.lower(),
            env,
            time.perf_counter() - t0,
            u5,
        )
    finally:
        env.close()

    return {
        "mode": "llm",
        "provider": resolved_provider,
        "model": resolved_model,
        "all_passed": all(r["passed"] for r in results),
        "total_checks": len(results),
        "passed_checks": sum(1 for r in results if r["passed"]),
        "results": results,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(level=logging.ERROR)
    parser = argparse.ArgumentParser(
        description="Benchmark External MCP Meeting Intelligence against the live_agent_eval challenge suite."
    )
    parser.add_argument("--mode", choices=("replay", "llm"), default="replay")
    parser.add_argument("--provider", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--base-url", default="")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--output", default=".tmp/external_mcp_eval.json")
    args = parser.parse_args(argv)

    if args.mode == "replay":
        report = run_replay_benchmark()
    else:
        report = run_llm_benchmark(
            provider=args.provider,
            model=args.model,
            base_url=args.base_url or None,
            api_key=args.api_key or None,
        )

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
