"""External MCP meeting-intelligence bridge and shared agent-actor helpers.

When Meeting Mode uses ``external_mcp`` (or when an authorized MCP assistant
acts as meeting intelligence on a live, finalizing, or saved meeting), every
state mutation still flows through ``MeetingStateStore`` with
``actor_type="agent"``. That preserves every invariant built for the bundled
agent cores: ``proposed`` status, ``human_edited`` / ``human_named`` locks,
``base_revision`` optimistic concurrency, duplicate filtering, evidence
validation with typo repair, and ``ToolScope`` pass restrictions.

No Qt imports; this package stays standalone-extractable.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from meeting.agent.sidecar import ACTIVITY_KINDS, AgentActivity
from meeting.agent.tool_policy import (
    PASS_CARDS,
    PASS_CONSOLIDATION,
    PASS_NOTES,
    PASS_POLISH,
    ToolScope,
    apply_patch_ops,
)
from meeting.interfaces import AgentResult, OpResult
from meeting.reinsight import StoreToolHost
from meeting.state.patches import (
    MAX_EVIDENCE_REFS,
    MAX_OPEN_QUESTIONS,
    RESOLVE_CONFIDENCE,
    SUGGEST_CONFIDENCE,
    live_note_ids,
)
from meeting.state.schema import CARD_KEYS, new_id, now_iso

logger = logging.getLogger(__name__)

#: ``MeetingAgentCore`` identifier for an outside agent driving Meeting Mode over MCP.
EXTERNAL_MCP_CORE_KIND = "external_mcp"
#: Default wait for an external MCP agent to finish post-meeting polish/consolidation.
EXTERNAL_FINALIZATION_TIMEOUT_S = 300.0
#: Maximum state-patch operations accepted in one external MCP batch call.
MAX_BATCH_OPS = 25
#: Bounds on live dashboard note-adjustment requests queued for an external agent.
NOTE_REQUEST_MAX_CHARS = 4000
MAX_QUEUED_NOTE_REQUESTS = 4
#: Default and maximum transcript segments returned per intelligence context fetch.
DEFAULT_CONTEXT_SEGMENT_LIMIT = 150
MAX_CONTEXT_SEGMENT_LIMIT = 300
MAX_RECENT_CONTEXT_SEGMENTS = 50
#: Allowed ``pass_kind`` scopes for ``apply_external_agent_ops``.
VALID_PASS_KINDS = frozenset({
    PASS_CARDS,
    PASS_NOTES,
    PASS_POLISH,
    PASS_CONSOLIDATION,
})


@dataclass
class PendingNoteRequest:
    """One live note-adjustment request waiting on an external MCP agent."""

    request_id: str
    text: str
    created_at: str
    future: Future

    def to_public_dict(self) -> Dict[str, str]:
        return {
            "request_id": self.request_id,
            "text": self.text,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ExternalFinalizationOutcome:
    """Terminal result reported by (or timed out waiting for) an external agent."""

    status: str  # "completed" | "failed"
    message: str = ""
    run_repair: bool = True
    skipped: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "message": self.message,
            "run_repair": bool(self.run_repair),
            "skipped": bool(self.skipped),
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_actor_id(agent_name: str) -> str:
    cleaned = (agent_name or "").strip()[:80]
    return cleaned or EXTERNAL_MCP_CORE_KIND


def _segment_ids_for_repair(
    repository: Any, meeting_id: str, citable_ids: Optional[Sequence[str]] = None
) -> Tuple[str, ...]:
    if citable_ids is not None:
        return tuple(str(sid) for sid in citable_ids if sid)
    if repository is None or not meeting_id:
        return ()
    try:
        rows = repository.get_segments(meeting_id) or []
    except Exception:
        logger.debug("Could not fetch segment IDs for evidence repair", exc_info=True)
        return ()
    return tuple(str(row.get("id")) for row in rows if isinstance(row, dict) and row.get("id"))


def _segment_start_times(repository: Any, meeting_id: str) -> Dict[str, float]:
    if repository is None or not meeting_id:
        return {}
    try:
        rows = repository.get_segments(meeting_id) or []
    except Exception:
        return {}
    starts: Dict[str, float] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("id"):
            try:
                starts[str(row["id"])] = max(0.0, float(row.get("start_s") or 0.0))
            except (TypeError, ValueError):
                starts[str(row["id"])] = 0.0
    return starts


def _normalize_external_ops(
    ops: Sequence[Dict[str, Any]],
    repository: Any,
    meeting_id: str,
) -> List[Dict[str, Any]]:
    """Fill optional convenience defaults (like ``start_s``) from cited evidence.

    Keeps strict ``sg_...`` evidence verification intact while letting external
    MCP agents push ``live_notes`` or ``timeline`` entries without manually
    copying segment timestamps into ``data.start_s``.
    """
    needs_starts = any(
        isinstance(op, dict)
        and op.get("op") == "add_item"
        and op.get("card") in ("live_notes", "timeline")
        and isinstance(op.get("data") or {}, dict)
        and "start_s" not in (op.get("data") or {})
        for op in ops
    )
    starts = _segment_start_times(repository, meeting_id) if needs_starts else {}
    normalized: List[Dict[str, Any]] = []
    for op in ops:
        if (
            isinstance(op, dict)
            and op.get("op") == "add_item"
            and op.get("card") in ("live_notes", "timeline")
            and isinstance(op.get("data") or {}, dict)
            and "start_s" not in (op.get("data") or {})
        ):
            ev = op.get("evidence")
            if isinstance(ev, list):
                inferred = next(
                    (starts[str(sid)] for sid in ev if str(sid) in starts),
                    None,
                )
                if inferred is not None:
                    op_copy = dict(op)
                    data_copy = dict(op.get("data") or {})
                    data_copy["start_s"] = round(inferred, 3)
                    op_copy["data"] = data_copy
                    normalized.append(op_copy)
                    continue
        normalized.append(op)
    return normalized


def apply_external_agent_ops(
    store: Any,
    repository: Any,
    ops: Sequence[Dict[str, Any]],
    *,
    pass_kind: str = PASS_CARDS,
    actor_id: str = EXTERNAL_MCP_CORE_KIND,
    writes_allowed: Optional[Callable[[], bool]] = None,
    citable_ids: Optional[Sequence[str]] = None,
) -> List[OpResult]:
    """Validate and apply a batch of agent ops from an external MCP assistant.

    Uses ``StoreToolHost`` and ``ToolScope`` so every rule that governs Pi,
    OpenCode, and installed CLI agents also governs external MCP agents.

    Raises:
        ValueError: When ``ops`` is empty/oversized or ``pass_kind`` is invalid.
    """
    if not isinstance(ops, (list, tuple)) or not ops:
        raise ValueError("Provide a non-empty list of operations.")
    if len(ops) > MAX_BATCH_OPS:
        raise ValueError(f"At most {MAX_BATCH_OPS} operations may be submitted per call.")
    kind = (pass_kind or PASS_CARDS).strip().lower()
    if kind not in VALID_PASS_KINDS:
        raise ValueError(
            f"Unsupported pass_kind {pass_kind!r}; expected one of: "
            + ", ".join(sorted(VALID_PASS_KINDS))
        )
    if store is None:
        return [
            OpResult(ok=False, op=op if isinstance(op, dict) else {"op": op}, reason="inactive")
            for op in ops
        ]

    snapshot = store.snapshot()
    meeting_id = str(snapshot.get("meeting_id") or getattr(store, "meeting_id", "") or "")
    scope = ToolScope(
        pass_kind=kind,
        note_ids=live_note_ids(snapshot) if kind == PASS_NOTES else frozenset(),
        citable_ids=_segment_ids_for_repair(repository, meeting_id, citable_ids),
    )
    host = StoreToolHost(
        store,
        repository,
        writes_allowed=writes_allowed,
        actor_id=_sanitize_actor_id(actor_id),
    )
    return apply_patch_ops(host, _normalize_external_ops(ops, repository, meeting_id), scope)


def _corrected_segments(snapshot: Dict[str, Any], raw_segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Apply human scoped/term corrections for agent reading without mutating rows."""
    if not raw_segments:
        return []
    try:
        from meeting.corrections import (
            correct_segment_text,
            occurrence_rules,
            term_rules,
        )

        rules = term_rules(snapshot)
        scoped = occurrence_rules(snapshot)
        if not rules and not scoped:
            return [dict(seg) for seg in raw_segments if isinstance(seg, dict)]
        projected = []
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            row = dict(seg)
            sid = str(row.get("id") or "")
            row["text"] = correct_segment_text(str(row.get("text") or ""), sid, rules, scoped)
            projected.append(row)
        return projected
    except Exception:
        return [dict(seg) for seg in raw_segments if isinstance(seg, dict)]


def _compact_dashboard(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Build a structured, token-efficient dashboard view for external agents."""
    raw_cards = snapshot.get("cards") or {}
    cards: Dict[str, List[Dict[str, Any]]] = {}
    for key in CARD_KEYS:
        active_items = []
        for item in raw_cards.get(key) or []:
            if not isinstance(item, dict) or item.get("status") == "removed":
                continue
            entry: Dict[str, Any] = {
                "id": item.get("id"),
                "text": item.get("text", ""),
                "status": item.get("status", "proposed"),
                "revision": int(item.get("revision", 1)),
                "pinned": bool(item.get("pinned", False)),
                "protected": bool(
                    item.get("pinned")
                    or item.get("status") in ("edited", "confirmed")
                    or (
                        item.get("author_type") == "system"
                        and item.get("author_id") == "voice_command"
                    )
                ),
                "author_type": item.get("author_type", "agent"),
                "author_id": item.get("author_id"),
                "evidence": list(item.get("evidence") or []),
            }
            if item.get("data"):
                entry["data"] = dict(item["data"])
            if item.get("citation_check"):
                entry["citation_check"] = dict(item["citation_check"])
            active_items.append(entry)
        cards[key] = active_items

    raw_questions = snapshot.get("questions") or []
    if isinstance(raw_questions, dict):
        raw_questions = list(raw_questions.values())
    open_questions = [q for q in raw_questions if isinstance(q, dict) and q.get("status") == "open"]
    closed_questions = [
        q for q in raw_questions if isinstance(q, dict) and q.get("status") != "open"
    ][-10:]

    return {
        "meeting_id": snapshot.get("meeting_id"),
        "seq": int(snapshot.get("seq", 0)),
        "status": snapshot.get("status", "active"),
        "cloud_enabled": bool(snapshot.get("cloud_enabled", False)),
        "intelligence_online": bool(snapshot.get("intelligence_online", False)),
        "title": snapshot.get("title", ""),
        "intent": dict(snapshot.get("intent") or {}),
        "topic": dict(snapshot.get("topic") or {}),
        "rolling_summary": snapshot.get("rolling_summary", ""),
        "rolling_summary_evidence": list(snapshot.get("rolling_summary_evidence") or []),
        "participants": dict(snapshot.get("participants") or {}),
        "cards": cards,
        "questions": {
            "open": open_questions,
            "recent_closed": closed_questions,
            "open_capacity": max(0, MAX_OPEN_QUESTIONS - len(open_questions)),
        },
        "live_highlights": list(snapshot.get("live_highlights") or []),
        "custom_reports": [
            {
                "id": r.get("id"),
                "request": r.get("request", ""),
                "status": r.get("status", ""),
                "title": r.get("title", ""),
                "message": r.get("message", ""),
                "created_at": r.get("created_at", ""),
            }
            for r in (snapshot.get("custom_reports") or [])
            if isinstance(r, dict)
        ],
        "report_views": list(snapshot.get("report_views") or []),
        "finalization": dict(snapshot.get("finalization") or {}),
    }


def _compact_segment(seg: Dict[str, Any], participants: Dict[str, Any]) -> Dict[str, Any]:
    pid = seg.get("speaker_participant_id")
    person = participants.get(pid) if pid else None
    speaker_name = (
        str(person.get("display_name") or "")
        if isinstance(person, dict)
        else ""
    )
    if not speaker_name:
        speaker_name = "Me" if seg.get("channel") == "mic" else "Others"
    return {
        "id": str(seg.get("id") or ""),
        "start_s": round(float(seg.get("start_s") or 0.0), 3),
        "end_s": round(float(seg.get("end_s") or 0.0), 3),
        "channel": str(seg.get("channel") or ""),
        "speaker_participant_id": pid,
        "speaker": speaker_name,
        "text": str(seg.get("text") or ""),
    }


def build_intelligence_context(
    snapshot: Dict[str, Any],
    raw_segments: List[Dict[str, Any]],
    *,
    since_segment_id: Optional[str] = None,
    after_start_s: Optional[float] = None,
    limit: int = DEFAULT_CONTEXT_SEGMENT_LIMIT,
    include_recent_context: int = 24,
    elapsed_s: float = 0.0,
    external_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assemble one bounded, single-round-trip context bundle for an external agent."""
    segments = _corrected_segments(snapshot, raw_segments)
    segments.sort(key=lambda seg: (float(seg.get("start_s") or 0.0), str(seg.get("id") or "")))
    participants = snapshot.get("participants") or {}

    bounded_limit = max(1, min(int(limit), MAX_CONTEXT_SEGMENT_LIMIT))
    recent_cap = max(0, min(int(include_recent_context), MAX_RECENT_CONTEXT_SEGMENTS))

    cursor_reset = False
    start_idx = 0
    if since_segment_id:
        found = next(
            (i for i, seg in enumerate(segments) if str(seg.get("id") or "") == since_segment_id),
            None,
        )
        if found is None:
            cursor_reset = True
            start_idx = 0
        else:
            start_idx = found + 1
    elif after_start_s is not None:
        cutoff = float(after_start_s)
        start_idx = next(
            (i for i, seg in enumerate(segments) if float(seg.get("start_s") or 0.0) > cutoff),
            len(segments),
        )

    remaining = segments[start_idx:]
    page = remaining[:bounded_limit]
    has_more = len(remaining) > bounded_limit
    prior = segments[max(0, start_idx - recent_cap):start_idx] if recent_cap > 0 else []

    last_segment_id = (
        str(page[-1].get("id") or "")
        if page
        else (since_segment_id if not cursor_reset else (str(segments[-1].get("id") or "") if segments else None))
    )

    return {
        "meeting_id": snapshot.get("meeting_id"),
        "elapsed_s": round(float(elapsed_s or 0.0), 1),
        "dashboard": _compact_dashboard(snapshot),
        "transcript": {
            "total_segments": len(segments),
            "new_segments": [_compact_segment(seg, participants) for seg in page],
            "recent_context": [_compact_segment(seg, participants) for seg in prior],
            "has_more": has_more,
            "last_segment_id": last_segment_id,
            "cursor_reset": cursor_reset,
        },
        "external_agent": dict(external_status or {}),
        "policy": {
            "max_batch_ops": MAX_BATCH_OPS,
            "max_evidence_refs": MAX_EVIDENCE_REFS,
            "max_open_questions": MAX_OPEN_QUESTIONS,
            "resolve_confidence": RESOLVE_CONFIDENCE,
            "suggest_confidence": SUGGEST_CONFIDENCE,
            "pass_kinds": sorted(VALID_PASS_KINDS),
        },
    }


class ExternalMcpBridge:
    """In-process coordinator for one meeting driven by an external MCP agent."""

    def __init__(
        self,
        meeting_id: str,
        *,
        on_activity: Optional[Callable[[AgentActivity], None]] = None,
        monotonic: Optional[Callable[[], float]] = None,
    ) -> None:
        self.meeting_id = meeting_id
        self._on_activity = on_activity
        self._monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._connected = False
        self._agent_name = ""
        self._last_seen_mono = 0.0
        self._last_seen_at = ""
        self._note_requests: "OrderedDict[str, PendingNoteRequest]" = OrderedDict()
        self._awaiting_finalization = False
        self._finalization_started_at = ""
        self._finalization_timeout_s = EXTERNAL_FINALIZATION_TIMEOUT_S
        self._finalization_event = threading.Event()
        self._finalization_outcome: Optional[ExternalFinalizationOutcome] = None
        self._closed = False

    def record_activity(
        self,
        label: str,
        *,
        kind: str = "update",
        tool: str = "",
        pass_kind: str = "",
        agent_name: str = "",
    ) -> Dict[str, str]:
        """Record external agent liveness and forward an activity tick to host UI."""
        norm_kind = kind if kind in ACTIVITY_KINDS else "update"
        now_ts = _utc_now_iso()
        with self._lock:
            self._connected = True
            self._last_seen_mono = self._monotonic()
            self._last_seen_at = now_ts
            if agent_name and agent_name.strip():
                self._agent_name = agent_name.strip()[:80]
        activity = AgentActivity(
            kind=norm_kind,
            label=(label or "External MCP agent active").strip()[:240],
            tool=(tool or "").strip()[:80],
            pass_kind=(pass_kind or "").strip()[:40],
            ts=now_ts,
        )
        cb = self._on_activity
        if callable(cb):
            try:
                cb(activity)
            except Exception:
                logger.debug("External agent activity callback failed", exc_info=True)
        return activity.to_dict()

    def touch(self, *, agent_name: str = "") -> None:
        """Mark the external agent as seen without emitting a visible UI activity tick."""
        now_ts = _utc_now_iso()
        with self._lock:
            self._connected = True
            self._last_seen_mono = self._monotonic()
            self._last_seen_at = now_ts
            if agent_name and agent_name.strip():
                self._agent_name = agent_name.strip()[:80]

    def is_connected(self) -> bool:
        """True once any external MCP agent has interacted with this meeting."""
        with self._lock:
            return bool(self._connected)

    def is_awaiting_finalization(self) -> bool:
        """True while EndRun is waiting for external MCP finalization."""
        with self._lock:
            return bool(self._awaiting_finalization)

    def queue_note_request(self, text: str) -> Tuple[str, Future]:
        """Queue a live note-adjustment request for the external MCP agent."""
        cleaned = (text or "").strip()
        if not isinstance(text, str) or not cleaned or len(text) > NOTE_REQUEST_MAX_CHARS:
            raise ValueError(
                f"Enter a note request of 1 to {NOTE_REQUEST_MAX_CHARS} characters."
            )
        with self._lock:
            if self._closed or self._awaiting_finalization:
                raise RuntimeError("The external note agent is not accepting requests right now.")
            if len(self._note_requests) >= MAX_QUEUED_NOTE_REQUESTS:
                raise RuntimeError("The note agent already has several requests queued.")
            request_id = new_id("nreq")
            future: Future = Future()
            self._note_requests[request_id] = PendingNoteRequest(
                request_id=request_id,
                text=cleaned,
                created_at=now_iso(),
                future=future,
            )
        return request_id, future

    def complete_note_request(
        self,
        request_id: str,
        *,
        ok: bool = True,
        message: str = "",
        applied: int = 0,
    ) -> bool:
        """Resolve a queued live note-adjustment request."""
        with self._lock:
            req = self._note_requests.pop(str(request_id or ""), None)
        if req is None:
            return False
        self.touch()
        op_results = [
            OpResult(ok=True, op={"op": "external_mcp_note_adjustment"})
            for _ in range(max(0, int(applied)))
        ]
        result = AgentResult(
            ok=bool(ok),
            op_results=op_results,
            error=None if ok else ((message or "").strip() or "Note adjustment failed."),
        )
        if not req.future.done():
            req.future.set_result(result)
        return True

    def cancel_note_requests(self, reason: str = "Meeting agent stopped.") -> None:
        """Fail any pending note requests on stop, pause-end, or shutdown."""
        with self._lock:
            pending = list(self._note_requests.values())
            self._note_requests.clear()
        for req in pending:
            if not req.future.done():
                req.future.set_result(AgentResult(ok=False, error=reason))

    def begin_finalization_wait(self, timeout_s: float = EXTERNAL_FINALIZATION_TIMEOUT_S) -> None:
        """Open the post-meeting external finalization gate."""
        with self._lock:
            self._awaiting_finalization = True
            self._finalization_started_at = now_iso()
            self._finalization_timeout_s = max(0.05, float(timeout_s))
            if self._finalization_outcome is not None:
                self._finalization_event.set()
            else:
                self._finalization_event.clear()

    def wait_for_finalization(
        self, timeout_s: Optional[float] = None
    ) -> Optional[ExternalFinalizationOutcome]:
        """Wait until ``complete_finalization`` or ``cancel_finalization`` fires, or timeout."""
        with self._lock:
            budget = (
                max(0.05, float(timeout_s))
                if timeout_s is not None
                else self._finalization_timeout_s
            )
            if self._finalization_outcome is not None:
                self._awaiting_finalization = False
                return self._finalization_outcome
        signaled = self._finalization_event.wait(timeout=budget)
        with self._lock:
            self._awaiting_finalization = False
            if signaled and self._finalization_outcome is not None:
                return self._finalization_outcome
            return None

    def complete_finalization(
        self,
        *,
        status: str = "completed",
        message: str = "",
        run_repair: bool = True,
    ) -> bool:
        """Signal that the external MCP agent finished post-meeting finalization."""
        norm_status = "failed" if str(status).strip().lower() == "failed" else "completed"
        default_msg = (
            "Final insights are ready."
            if norm_status == "completed"
            else "External MCP agent reported finalization failed."
        )
        outcome = ExternalFinalizationOutcome(
            status=norm_status,
            message=(message or "").strip()[:500] or default_msg,
            run_repair=bool(run_repair),
        )
        with self._lock:
            if self._finalization_outcome is not None:
                return False
            self._finalization_outcome = outcome
            self._awaiting_finalization = False
            self._finalization_event.set()
        self.touch()
        return True

    def skip_finalization(
        self,
        reason: str = (
            "Skipped waiting for external MCP agent. "
            "Live insights and transcript were kept."
        ),
    ) -> bool:
        """User-initiated skip of the post-meeting external MCP finalization wait."""
        outcome = ExternalFinalizationOutcome(
            status="completed",
            message=(reason or "").strip()[:500]
            or (
                "Skipped waiting for external MCP agent. "
                "Live insights and transcript were kept."
            ),
            run_repair=True,
            skipped=True,
        )
        with self._lock:
            if not self._awaiting_finalization or self._finalization_outcome is not None:
                return False
            self._finalization_outcome = outcome
            self._awaiting_finalization = False
            self._finalization_event.set()
        return True

    def cancel_finalization(self, reason: str = "Final insights were interrupted.") -> None:
        """Wake any waiting finalization worker immediately (e.g. on app shutdown)."""
        with self._lock:
            self._closed = True
            self._awaiting_finalization = False
            if self._finalization_outcome is None:
                self._finalization_outcome = ExternalFinalizationOutcome(
                    status="failed",
                    message=reason,
                    run_repair=False,
                )
            self._finalization_event.set()
        self.cancel_note_requests(reason)

    def status_dict(self) -> Dict[str, Any]:
        """Snapshot of external MCP agent liveness, queues, and finalization gate."""
        with self._lock:
            return {
                "mode": EXTERNAL_MCP_CORE_KIND,
                "connected": bool(self._connected),
                "agent_name": self._agent_name,
                "last_seen_at": self._last_seen_at,
                "pending_note_requests": [
                    req.to_public_dict() for req in self._note_requests.values()
                ],
                "awaiting_finalization": bool(self._awaiting_finalization),
                "finalization_started_at": self._finalization_started_at,
                "finalization_timeout_s": self._finalization_timeout_s,
            }
