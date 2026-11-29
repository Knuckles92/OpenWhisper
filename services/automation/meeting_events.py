"""Meeting engine events as public ``meeting.*`` events.

MeetingRuntime calls ``forward`` on the Qt thread for every event of the
current (or backgrounded) meeting's engine, after its own handling. Payloads
are built strictly from named fields so nothing private leaks: never the
engine's ``_``-prefixed keys, dashboard links, or guest tokens.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from typing import Any, Mapping

from services.automation import catalog
from services.automation.events import publish

logger = logging.getLogger(__name__)

#: Engine statuses that mean the meeting is capturing.
_RUNNING = frozenset({"active", "paused"})
#: Terminal finalization statuses that trigger ``meeting.finalized``.
_TERMINAL_FINALIZATION = frozenset({"complete", "completed", "done", "partial", "failed"})
#: Meetings already tracked; a handful is plenty, one runs at a time.
_ANNOUNCED_LIMIT = 32

_announced: "OrderedDict[str, None]" = OrderedDict()
_finalized_announced: "OrderedDict[str, str]" = OrderedDict()
_lock = threading.Lock()


def _remember_bounded(store: "OrderedDict[str, Any]", key: str, value: Any) -> None:
    store[key] = value
    store.move_to_end(key)
    while len(store) > _ANNOUNCED_LIMIT:
        store.popitem(last=False)


def _first_announcement(meeting_id: str) -> bool:
    with _lock:
        if meeting_id in _announced:
            return False
        _remember_bounded(_announced, meeting_id, None)
        return True


def _should_announce_finalized(meeting_id: str, status: str) -> bool:
    with _lock:
        if _finalized_announced.get(meeting_id) == status:
            return False
        _remember_bounded(_finalized_announced, meeting_id, status)
        return True


def _seconds(value: Any):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 3)


def _segment(row: Mapping[str, Any]) -> dict:
    """One committed transcript row as a ``meeting.segments`` item."""
    speaker = row.get("speaker") if isinstance(row.get("speaker"), str) else ""
    return {
        "segment_id": str(row.get("id") or row.get("segment_id") or ""),
        # The engine's rows name the speaker by participant id; the History
        # API's meeting insights list each participant's display name.
        "speaker": speaker or str(row.get("speaker_participant_id") or ""),
        "text": str(row.get("text") or ""),
        "start_s": _seconds(row.get("start_s")),
        "end_s": _seconds(row.get("end_s")),
    }


def _forward_finalization(meeting_id: str, fin: Mapping[str, Any]) -> None:
    status = str(fin.get("status") or "")
    if status in _TERMINAL_FINALIZATION and _should_announce_finalized(meeting_id, status):
        publish(catalog.MEETING_FINALIZED, catalog.meeting_finalized(
            meeting_id, status, ok=status in {"complete", "completed", "done"}
        ))


def _forward(kind: str, payload: Mapping[str, Any], meeting_id: str) -> None:
    meeting_id = meeting_id or str(payload.get("meeting_id") or "")
    if not meeting_id:
        return
    if kind == "status":
        status = str(payload.get("status") or "")
        if status in _RUNNING and _first_announcement(meeting_id):
            title = payload.get("title")
            publish(catalog.MEETING_STARTED, catalog.meeting_started(
                meeting_id, title.strip() if isinstance(title, str) else ""
            ))
        fin = payload.get("finalization")
        if isinstance(fin, Mapping) and status in {"ended", "failed", "needs_recovery"}:
            _forward_finalization(meeting_id, fin)
    elif kind == "ended":
        status = payload.get("status")
        publish(catalog.MEETING_ENDED, catalog.meeting_ended(
            meeting_id, status if isinstance(status, str) and status else "ended"
        ))
    elif kind == "segments":
        if "removed_ids" in payload:
            return  # a re-decode replacing the transcript, not new lines
        items = payload.get("items")
        rows = [
            _segment(row) for row in (items if isinstance(items, list) else ())
            if isinstance(row, Mapping) and str(row.get("text") or "").strip()
        ]
        if rows:
            publish(catalog.MEETING_SEGMENTS, catalog.meeting_segments(meeting_id, rows))
    elif kind == "redecoded":
        publish(catalog.MEETING_REDECODED, catalog.meeting_redecoded(
            meeting_id,
            int(payload.get("segment_count") or 0),
            int(payload.get("removed_count") or 0),
        ))
    elif kind == "voice_command":
        command = payload.get("command")
        if isinstance(command, str) and command.strip():
            publish(catalog.MEETING_VOICE_COMMAND, catalog.meeting_voice_command(
                meeting_id, command.strip()
            ))
    elif kind == "human_guidance":
        publish(catalog.MEETING_HUMAN_GUIDANCE, catalog.meeting_human_guidance(
            meeting_id,
            kind=str(payload.get("kind") or ""),
            entity=str(payload.get("entity") or ""),
            item_id=str(payload.get("item_id") or "") or None,
            text=str(payload.get("text") or ""),
        ))
    elif kind == "note_adjustment_requested":
        request_id = str(payload.get("request_id") or "")
        text = str(payload.get("text") or "").strip()
        if request_id and text:
            publish(
                catalog.MEETING_NOTE_ADJUSTMENT_REQUESTED,
                catalog.meeting_note_adjustment_requested(meeting_id, request_id, text),
            )
    elif kind == "external_finalization_ready":
        publish(
            catalog.MEETING_FINALIZATION_READY,
            catalog.meeting_finalization_ready(
                meeting_id,
                want_polish=bool(payload.get("want_polish", False)),
                want_report=bool(payload.get("want_report", False)),
                redecoded=bool(payload.get("redecoded", False)),
                timeout_s=float(payload.get("timeout_s") or 300.0),
            ),
        )
    elif kind == "custom_report_requested":
        report_id = str(payload.get("report_id") or "")
        req = str(payload.get("request") or "").strip()
        if report_id and req:
            publish(
                catalog.MEETING_CUSTOM_REPORT_REQUESTED,
                catalog.meeting_custom_report_requested(meeting_id, report_id, req),
            )
    elif kind == "finalization":
        state = payload.get("finalization") if isinstance(payload.get("finalization"), Mapping) else payload
        if isinstance(state, Mapping):
            _forward_finalization(meeting_id, state)


def forward(kind: str, payload: Mapping[str, Any], *, meeting_id: str = "") -> None:
    """Publish the public event for one routed engine event; Qt thread, never raises.

    Args:
        kind: The engine listener kind (status, segments, ended, voice_command…).
        payload: The engine's payload; may carry private ``_``-prefixed keys.
        meeting_id: The engine's meeting, for payloads that don't name it.
    """
    try:
        _forward(kind, payload if isinstance(payload, Mapping) else {}, str(meeting_id or ""))
    except Exception as exc:
        logger.warning("Could not publish meeting event %s: %s", kind, type(exc).__name__)
