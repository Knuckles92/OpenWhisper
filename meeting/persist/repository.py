"""SQL repository for Meeting Mode: every meeting_* statement behind one seam.

Uses the app-wide ``DatabaseManager`` (SQLite + WAL) via its ``get_session``
context manager. All public methods accept and return plain dicts /
``TranscriptSegment`` values so callers never hold detached ORM objects.
"""
from __future__ import annotations

from bisect import bisect_right
import json
import logging
import os
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import case, func, or_, select, text as sql_text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import object_session
from meeting.corrections import (StaleCorrectionSelection, correct_segment_text,
                                 correct_text, occurrence_rules, segment_fingerprint,
                                 term_rules)

from meeting.interfaces import OpResult, SavedMeetingChanged, SavedMeetingRevision, TranscriptSegment
from meeting.refs import (
    format_meeting_ref,
    load_local_meeting_numbers,
    parse_meeting_ref,
    resolve_meeting_id_in_conn,
)
from meeting.state.schema import parse_state_json
from meeting.time_utils import utc_now_iso
from services.storage.titles import normalize_title
from services.storage.models import (
    MeetingAgentDeliveryCursor,
    MeetingAudioChunk,
    MeetingEvent,
    MeetingParticipant,
    MeetingQuestion,
    MeetingSegment,
    MeetingSegmentDelivery,
    MeetingSession,
    MeetingStateItem,
)

logger = logging.getLogger(__name__)

#: Failed chunks are retried until this many attempts.
MAX_CHUNK_ATTEMPTS = 3

#: Minimum time IoU for a new transcript row to inherit an old row's
#: speaker label or evidence anchor.
MIN_MATCH_IOU = 0.25


def interval_iou(
    a_start: float, a_end: float, b_start: float, b_end: float
) -> float:
    """Intersection-over-union for two half-open time intervals."""
    start = max(float(a_start), float(b_start))
    end = min(float(a_end), float(b_end))
    inter = max(0.0, end - start)
    if inter <= 0.0:
        return 0.0
    union = (
        max(float(a_end), float(b_end)) - min(float(a_start), float(b_start))
    )
    if union <= 0.0:
        return 0.0
    return inter / union


def _session_to_dict(row: MeetingSession) -> Dict[str, Any]:
    number = row.meeting_number if row.origin_device_id is None else None
    return {
        "id": row.id,
        "meeting_number": number,
        "ref": format_meeting_ref(number),
        "title": row.title, "status": row.status,
        "started_at": row.started_at, "ended_at": row.ended_at,
        "paused_total_s": row.paused_total_s,
        "host_token": row.host_token, "guest_token": row.guest_token,
        "cloud_enabled": row.cloud_enabled,
        "asr_model": row.asr_model,
        "asr_remote_json": row.asr_remote_json,
        "agent_provider": row.agent_provider, "agent_model": row.agent_model,
        "agent_endpoint_json": row.agent_endpoint_json,
        "spool_dir": row.spool_dir,
        "state_json": row.state_json, "state_seq": row.state_seq,
        "app_pid": row.app_pid, "app_heartbeat_at": row.app_heartbeat_at,
        "origin_device_id": row.origin_device_id,
        "origin_device_name": row.origin_device_name,
    }


def _chunk_to_dict(row: MeetingAudioChunk) -> Dict[str, Any]:
    return {
        "id": row.id, "meeting_id": row.meeting_id, "channel": row.channel,
        "seq": row.seq, "file_path": row.file_path,
        "start_s": row.start_s, "duration_s": row.duration_s,
        "sample_rate": row.sample_rate, "asr_status": row.asr_status,
        "asr_attempts": row.asr_attempts, "asr_error": row.asr_error,
    }


def _segment_to_dict(row: MeetingSegment) -> Dict[str, Any]:
    session = object_session(row)
    rules = {}
    scoped = {}
    if session is not None:
        # Cache only within this short-lived transaction. Keep raw ASR intact.
        cache = session.info.setdefault("meeting_correction_rules", {})
        if row.meeting_id not in cache:
            meeting = session.get(MeetingSession, row.meeting_id)
            state = (parse_state_json(meeting.state_json) or {}) if meeting else {}
            cache[row.meeting_id] = (term_rules(state), occurrence_rules(state))
        rules, scoped = cache[row.meeting_id]
    return {
        "id": row.id, "meeting_id": row.meeting_id, "chunk_id": row.chunk_id,
        "channel": row.channel, "start_s": row.start_s, "end_s": row.end_s,
        "text": correct_segment_text(row.text, row.id, rules, scoped),
        "original_text": row.text,
        "speaker_participant_id": row.speaker_participant_id,
        "speaker_source": row.speaker_source,
        "speaker_pinned": row.speaker_pinned,
        "created_at": row.created_at,
    }


def _build_channel_interval_index(
    new_items: Sequence[TranscriptSegment],
) -> Dict[str, Tuple[List[TranscriptSegment], List[float]]]:
    """Group ``new_items`` by channel, sorted by ``start_s``, with prefix max ``end_s``."""
    by_channel: Dict[str, List[TranscriptSegment]] = {}
    for seg in new_items:
        by_channel.setdefault(seg.channel, []).append(seg)
    index: Dict[str, Tuple[List[TranscriptSegment], List[float]]] = {}
    for channel, items in by_channel.items():
        items.sort(key=lambda seg: float(seg.start_s))
        prefix_max: List[float] = []
        running_max = float("-inf")
        for seg in items:
            end_s = float(seg.end_s)
            if end_s > running_max:
                running_max = end_s
            prefix_max.append(running_max)
        index[channel] = (items, prefix_max)
    return index


def _best_evidence_match(
    old_id: str,
    old_items: Sequence[Dict[str, Any]],
    new_items: Sequence[TranscriptSegment],
    id_map: Dict[str, str],
    retained_ids: frozenset = frozenset(),
    *,
    old_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    new_index: Optional[Dict[str, Tuple[List[TranscriptSegment], List[float]]]] = None,
) -> Optional[str]:
    """Map one evidence id onto a unique overlapping new segment."""
    if old_id in id_map:
        return id_map[old_id]
    if old_id in retained_ids:
        return old_id
    if old_by_id is not None:
        old = old_by_id.get(old_id)
    else:
        old = next((item for item in old_items if item["id"] == old_id), None)
    if old is None:
        return None
    old_start = float(old["start_s"])
    old_end = float(old["end_s"])
    matches: List[Tuple[float, str]] = []
    if new_index is not None:
        entry = new_index.get(old["channel"])
        if entry is None:
            return None
        chan_new, prefix_max = entry
        j = bisect_right(prefix_max, old_start)
        while j < len(chan_new) and float(chan_new[j].start_s) < old_end:
            new = chan_new[j]
            score = interval_iou(old_start, old_end, new.start_s, new.end_s)
            if score >= MIN_MATCH_IOU:
                matches.append((score, new.segment_id))
                if len(matches) > 1:
                    return None
            j += 1
    else:
        for new in new_items:
            if old["channel"] != new.channel:
                continue
            score = interval_iou(old_start, old_end, new.start_s, new.end_s)
            if score >= MIN_MATCH_IOU:
                matches.append((score, new.segment_id))
                if len(matches) > 1:
                    return None
    if len(matches) != 1:
        return None
    return matches[0][1]


def _remap_state_evidence(
    state: Dict[str, Any],
    id_map: Dict[str, str],
    old_items: Sequence[Dict[str, Any]],
    new_items: Sequence[TranscriptSegment],
    retained_ids: frozenset = frozenset(),
) -> None:
    """Rewrite ``sg_`` evidence on cards/questions onto the new transcript.

    Proposed items are remapped too: their content is grounded in the live
    meeting, and an anchor that survives the re-decode lets the final
    consolidation reconcile the item instead of rebuilding (and hallucinating)
    from scratch. Items whose anchors all die end up with empty evidence,
    which the engine's post-redecode strip uses to drop them. Ids in
    ``retained_ids`` (unmatched pinned rows kept as-is) stay valid anchors.
    """
    old_by_id = {item["id"]: item for item in old_items}
    new_index = _build_channel_interval_index(new_items)

    def remap_list(values: Any) -> List[str]:
        return _remap_evidence_list(
            values, old_items, new_items, id_map, retained_ids,
            old_by_id=old_by_id, new_index=new_index,
        )

    cards = state.get("cards") or {}
    if isinstance(cards, dict):
        _remap_card_evidence(cards, remap_list)
    pulses = []
    for pulse in state.get("live_highlights") or []:
        mapped = remap_list([pulse.get("segment_id")])
        if mapped:
            pulses.append({**pulse, "segment_id": mapped[0]})
    state["live_highlights"] = pulses
    questions = state.get("questions") or []
    if isinstance(questions, list):
        for question in questions:
            if not isinstance(question, dict):
                continue
            question["evidence"] = remap_list(question.get("evidence"))
    state["rolling_summary_evidence"] = remap_list(
        state.get("rolling_summary_evidence")
    )


def _remap_evidence_list(
    values: Any,
    old_items: Sequence[Dict[str, Any]],
    new_items: Sequence[TranscriptSegment],
    id_map: Dict[str, str],
    retained_ids: frozenset,
    *,
    old_by_id: Optional[Dict[str, Dict[str, Any]]] = None,
    new_index: Optional[Dict[str, Tuple[List[TranscriptSegment], List[float]]]] = None,
) -> List[str]:
    """Remapped ``sg_`` ids of ``values``, deduplicated in order; others drop."""
    remapped: List[str] = []
    seen: set = set()
    if not isinstance(values, list):
        return remapped
    for item in values:
        if not isinstance(item, str) or not item.startswith("sg_"):
            continue
        mapped = _best_evidence_match(
            item, old_items, new_items, id_map, retained_ids,
            old_by_id=old_by_id, new_index=new_index,
        )
        if mapped and mapped not in seen:
            remapped.append(mapped)
            seen.add(mapped)
    return remapped


def _remap_card_evidence(
    cards: Dict[str, Any], remap_list: Callable[[Any], List[str]],
) -> None:
    """Remap every card item's evidence; its citation check is now stale."""
    from meeting.state.schema import CARD_KEYS

    for key in CARD_KEYS:
        items = cards.get(key) or []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            item["evidence"] = remap_list(item.get("evidence"))
            item["citation_check"] = {}


def _search_filter(session: Any, sessions: Any, needle: str) -> Any:
    """Match ``needle`` literally against meeting metadata, state and transcript."""
    escaped = (
        needle.replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    pattern = f"%{escaped}%"
    transcript_matches = session.query(
        MeetingSegment.meeting_id
    ).filter(
        MeetingSegment.text.ilike(pattern, escape="\\")
    ).distinct()
    clauses = [
        MeetingSession.title.ilike(pattern, escape="\\"),
        MeetingSession.started_at.ilike(pattern, escape="\\"),
        MeetingSession.status.ilike(pattern, escape="\\"),
        MeetingSession.state_json.ilike(pattern, escape="\\"),
        MeetingSession.id.in_(transcript_matches),
    ]
    ref_num = parse_meeting_ref(needle)
    if ref_num is not None:
        clauses.append(
            (MeetingSession.origin_device_id.is_(None))
            & (MeetingSession.meeting_number == ref_num)
        )
    return sessions.filter(or_(*clauses))


def _origin_filter(sessions: Any, origin: Any) -> Any:
    """None keeps this computer's meetings; a device id keeps that paired computer's."""
    if origin is None:
        return sessions.filter(MeetingSession.origin_device_id.is_(None))
    if origin is not ...:
        return sessions.filter(MeetingSession.origin_device_id == origin)
    return sessions


def _content_aggregates(
    session: Any, meeting_ids: List[str],
) -> Tuple[Dict[str, Tuple[int, bool]], Dict[str, int], Dict[str, str]]:
    """Per meeting: (audio chunk count, has loopback), transcript count, first line."""
    audio_rows = session.query(
        MeetingAudioChunk.meeting_id,
        func.count(MeetingAudioChunk.id),
        func.max(case((MeetingAudioChunk.channel == "loopback", 1), else_=0)),
    ).filter(
        MeetingAudioChunk.meeting_id.in_(meeting_ids),
        MeetingAudioChunk.duration_s > 0.0,
    ).group_by(MeetingAudioChunk.meeting_id).all()
    audio_by_meeting = {
        meeting_id: (int(count or 0), bool(has_loopback))
        for meeting_id, count, has_loopback in audio_rows
    }

    transcript_rows = session.query(
        MeetingSegment.meeting_id,
        func.count(MeetingSegment.id),
    ).filter(
        MeetingSegment.meeting_id.in_(meeting_ids),
        func.trim(MeetingSegment.text) != "",
    ).group_by(MeetingSegment.meeting_id).all()
    transcript_count = {
        meeting_id: int(count or 0)
        for meeting_id, count in transcript_rows
    }

    # One statement for the page. SQLite can stop at the earliest nonblank
    # timestamp per meeting via idx_msegments_time, breaking ties by segment ID.
    first_line = select(MeetingSegment.text).where(
        MeetingSegment.meeting_id == MeetingSession.id,
        func.trim(MeetingSegment.text) != "",
    ).order_by(
        MeetingSegment.start_s, MeetingSegment.id,
    ).limit(1).scalar_subquery()
    preview_by_meeting = {
        meeting_id: text
        for meeting_id, text in session.query(
            MeetingSession.id, first_line
        ).filter(MeetingSession.id.in_(meeting_ids)).all()
        if text is not None
    }
    return audio_by_meeting, transcript_count, preview_by_meeting


def _content_summary(
    audio_count: int, has_loopback: bool, segment_count: int, preview: str,
) -> Dict[str, Any]:
    if len(preview) > 100:
        preview = preview[:100].rstrip() + "…"
    return {
        "has_audio": audio_count > 0,
        "has_loopback_audio": has_loopback,
        "has_transcript": segment_count > 0,
        "is_empty": audio_count == 0 and segment_count == 0,
        "audio_chunks": audio_count,
        "transcript_segments": segment_count,
        "can_rerun_speakers": has_loopback,
        "preview_text": preview,
    }


def _old_segment_items(old_rows: Sequence[Any]) -> List[Dict[str, Any]]:
    """Plain snapshots of the live rows, safe to read after they are deleted."""
    return [
        {
            "id": row.id,
            "start_s": float(row.start_s),
            "end_s": float(row.end_s),
            "pinned": bool(row.speaker_pinned),
            "speaker_participant_id": row.speaker_participant_id,
            "speaker_source": row.speaker_source,
            "channel": row.channel,
        }
        for row in old_rows
    ]


def _match_live_to_offline(
    old_items: Sequence[Dict[str, Any]],
    new_items: Sequence[TranscriptSegment],
) -> Tuple[Dict[str, str], set]:
    """Pair old and new rows one-to-one by best time IoU on the same channel.

    Uses a sorted per-channel sweep-line so matching is O((M + N) log N + K)
    instead of O(M * N). Matched new rows inherit the old speaker label where
    it should win. Returns ``old_id -> new_id`` and the matched old row indices.
    """
    old_by_channel: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    for oi, old in enumerate(old_items):
        old_by_channel.setdefault(old["channel"], []).append((oi, old))
    new_by_channel: Dict[str, List[Tuple[int, TranscriptSegment]]] = {}
    for ni, new in enumerate(new_items):
        new_by_channel.setdefault(new.channel, []).append((ni, new))

    pairs: List[Tuple[float, int, int]] = []
    for channel, chan_old in old_by_channel.items():
        chan_new = new_by_channel.get(channel)
        if not chan_new:
            continue
        chan_old.sort(key=lambda item: float(item[1]["start_s"]))
        chan_new.sort(key=lambda item: float(item[1].start_s))
        prefix_max: List[float] = []
        running_max = float("-inf")
        for _ni, new in chan_new:
            end_s = float(new.end_s)
            if end_s > running_max:
                running_max = end_s
            prefix_max.append(running_max)

        j_start = 0
        n_new = len(chan_new)
        for oi, old in chan_old:
            old_start = float(old["start_s"])
            old_end = float(old["end_s"])
            while j_start < n_new and prefix_max[j_start] <= old_start:
                j_start += 1
            j = j_start
            while j < n_new and float(chan_new[j][1].start_s) < old_end:
                ni, new = chan_new[j]
                score = interval_iou(old_start, old_end, new.start_s, new.end_s)
                if score >= MIN_MATCH_IOU:
                    pairs.append((score, oi, ni))
                j += 1

    pairs.sort(reverse=True)
    used_old: set = set()
    used_new: set = set()
    id_map: Dict[str, str] = {}
    for _score, oi, ni in pairs:
        if oi in used_old or ni in used_new:
            continue
        used_old.add(oi)
        used_new.add(ni)
        old = old_items[oi]
        new = new_items[ni]
        id_map[old["id"]] = new.segment_id
        _inherit_speaker(old, new)
    return id_map, used_old


def _inherit_speaker(old: Dict[str, Any], new: TranscriptSegment) -> None:
    # A human pin always wins. An unpinned live label only fills
    # a gap; otherwise the offline diarization pass is kept.
    if old["pinned"] or (
        old["speaker_participant_id"]
        and not new.speaker_participant_id
    ):
        new.speaker_participant_id = old["speaker_participant_id"]
        new.speaker_source = old["speaker_source"]
        new.speaker_pinned = bool(old["pinned"])


def _retained_pinned_ids(
    old_items: Sequence[Dict[str, Any]], used_old: set,
) -> List[str]:
    """Ids of pinned live rows no offline row matched; they stay as they are."""
    return [
        old["id"] for oi, old in enumerate(old_items)
        if old["pinned"] and oi not in used_old
    ]


def _delete_replaced_rows(
    session: Any, old_items: Sequence[Dict[str, Any]], used_old: set,
) -> List[str]:
    """Delete every live row except pinned rows no offline row matched."""
    deleted = [
        old["id"] for oi, old in enumerate(old_items)
        if not (old["pinned"] and oi not in used_old)
    ]
    for start in range(0, len(deleted), 500):
        session.query(MeetingSegment).filter(
            MeetingSegment.id.in_(deleted[start:start + 500])
        ).delete(synchronize_session=False)
    return deleted


def _store_offline_segments(
    session: Any, meeting_id: str, new_items: Sequence[TranscriptSegment], created: str,
) -> List[str]:
    if not new_items:
        return []
    for seg in new_items:
        if seg.meeting_id != meeting_id:
            raise ValueError("segment does not belong to meeting")
    ids = [seg.segment_id for seg in new_items]
    existing_by_id: Dict[str, MeetingSegment] = {}
    for start in range(0, len(ids), 500):
        for row in session.query(MeetingSegment).filter(
            MeetingSegment.id.in_(ids[start:start + 500])
        ).all():
            existing_by_id[row.id] = row

    stored_ids: List[str] = []
    to_insert: List[MeetingSegment] = []
    seen_new: Dict[str, MeetingSegment] = {}
    for seg in new_items:
        existing = existing_by_id.get(seg.segment_id)
        if existing is not None:
            if existing.meeting_id != meeting_id:
                raise ValueError("segment id already belongs to another meeting")
            existing.chunk_id = seg.chunk_id
            existing.channel = seg.channel
            existing.start_s = seg.start_s
            existing.end_s = seg.end_s
            existing.text = seg.text
            existing.speaker_participant_id = seg.speaker_participant_id
            existing.speaker_source = seg.speaker_source
            existing.speaker_pinned = bool(seg.speaker_pinned)
            existing.embedding = seg.embedding
        elif seg.segment_id in seen_new:
            row = seen_new[seg.segment_id]
            row.chunk_id = seg.chunk_id
            row.channel = seg.channel
            row.start_s = seg.start_s
            row.end_s = seg.end_s
            row.text = seg.text
            row.speaker_participant_id = seg.speaker_participant_id
            row.speaker_source = seg.speaker_source
            row.speaker_pinned = bool(seg.speaker_pinned)
            row.embedding = seg.embedding
        else:
            row = MeetingSegment(
                id=seg.segment_id,
                meeting_id=seg.meeting_id,
                chunk_id=seg.chunk_id,
                channel=seg.channel,
                start_s=seg.start_s,
                end_s=seg.end_s,
                text=seg.text,
                speaker_participant_id=seg.speaker_participant_id,
                speaker_source=seg.speaker_source,
                speaker_pinned=bool(seg.speaker_pinned),
                embedding=seg.embedding,
                created_at=created,
            )
            to_insert.append(row)
            seen_new[seg.segment_id] = row
        stored_ids.append(seg.segment_id)
    if to_insert:
        session.add_all(to_insert)
    return stored_ids


def _segment_dicts(session: Any, segment_ids: Iterable[str]) -> List[Dict[str, Any]]:
    """Stored rows for ``segment_ids``, skipping any that no longer exist."""
    ids = list(segment_ids)
    if not ids:
        return []
    by_id: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(ids), 500):
        for row in session.query(MeetingSegment).filter(
            MeetingSegment.id.in_(ids[start:start + 500])
        ).all():
            by_id[row.id] = _segment_to_dict(row)
    return [by_id[seg_id] for seg_id in ids if seg_id in by_id]


def _mirror_item(session: Any, meeting_id: str, item: Dict[str, Any]) -> None:
    session.merge(MeetingStateItem(
        id=item["id"], meeting_id=meeting_id, card=item["card"],
        text=item["text"],
        data_json=json.dumps(item.get("data") or {}, ensure_ascii=False),
        status=item["status"], author_type=item["author_type"],
        author_id=item.get("author_id"), pinned=item["pinned"],
        revision=item["revision"],
        evidence_json=json.dumps(item.get("evidence") or []),
        created_at=item["created_at"], updated_at=item["updated_at"],
    ))


def _mirror_question(session: Any, meeting_id: str, q: Dict[str, Any]) -> None:
    session.merge(MeetingQuestion(
        id=q["id"], meeting_id=meeting_id, text=q["text"],
        status=q["status"], answer_text=q.get("answer"),
        answer_source=q.get("answer_source"),
        answer_confidence=q.get("confidence"),
        suggested_answer_text=q.get("suggested_answer"),
        suggested_confidence=q.get("suggested_confidence"),
        thread_json=json.dumps(q.get("thread") or [], ensure_ascii=False),
        evidence_json=json.dumps(q.get("evidence") or []),
        asked_at=q["asked_at"], resolved_at=q.get("resolved_at"),
        resolved_by=q.get("resolved_by"),
    ))


def _mirror_participant(session: Any, meeting_id: str, p: Dict[str, Any]) -> None:
    session.merge(MeetingParticipant(
        id=p["id"], meeting_id=meeting_id,
        display_name=p["display_name"], kind=p["kind"],
        name_source=p["name_source"],
        is_provisional=p["is_provisional"],
        created_at=p["created_at"], updated_at=p["updated_at"],
    ))


def _meeting_segment_row(session: Any, meeting_id: str, segment_id: str) -> Any:
    """The segment row, which must belong to ``meeting_id``."""
    row = session.query(MeetingSegment).filter(
        MeetingSegment.meeting_id == meeting_id,
        MeetingSegment.id == segment_id,
    ).one_or_none()
    if row is None:
        raise ValueError("segment does not belong to meeting")
    return row


def _mirror_segment_speaker(session: Any, meeting_id: str, effect: Dict[str, Any]) -> None:
    row = _meeting_segment_row(session, meeting_id, effect["segment_id"])
    participant_id = effect.get("participant_id")
    if participant_id is not None:
        participant = session.query(MeetingParticipant.id).filter(
            MeetingParticipant.meeting_id == meeting_id,
            MeetingParticipant.id == participant_id,
        ).first()
        if participant is None:
            raise ValueError("participant does not belong to meeting")
    row.speaker_participant_id = participant_id
    row.speaker_source = effect.get("source", "human")
    row.speaker_pinned = bool(effect.get("pinned"))


def _mirror_segment_text(session: Any, meeting_id: str, effect: Dict[str, Any]) -> None:
    row = _meeting_segment_row(session, meeting_id, effect["segment_id"])
    text = (effect.get("text") or "").strip()
    if not text:
        raise ValueError("segment text must be non-empty")
    row.text = text
    # Keep the broadcast payload aligned with the persisted row.
    effect["segment"] = _segment_to_dict(row)


class SqlMeetingRepository:
    """Implements ``meeting.interfaces.MeetingRepository`` on the app database."""

    # Write-through state methods reconcile only the independently edited title.
    # The store can adopt that field without reparsing every card/report object.
    state_metadata_only = True
    guarded_state_writes = True

    def __init__(self, db: Optional[Any] = None) -> None:
        if db is None:
            from services.storage.database import db as app_db
            db = app_db
        self._db = db

    def create_meeting(self, **fields) -> None:
        with self._db.get_session() as session:
            if fields.get("origin_device_id") is None and fields.get("meeting_number") is None:
                max_num = session.query(func.max(MeetingSession.meeting_number)).filter(
                    MeetingSession.origin_device_id.is_(None)
                ).scalar() or 0
                local_count = session.query(func.count(MeetingSession.id)).filter(
                    MeetingSession.origin_device_id.is_(None)
                ).scalar() or 0
                fields = {**fields, "meeting_number": max(int(max_num), int(local_count)) + 1}
            session.add(MeetingSession(**fields))

    def update_meeting(self, meeting_id: str, **fields) -> None:
        with self._db.get_session() as session:
            row = session.get(MeetingSession, meeting_id)
            if row is None:
                logger.warning("update_meeting: unknown meeting %s", meeting_id)
                return
            for key, value in fields.items():
                setattr(row, key, value)

    def rename_meeting(self, meeting_id: str, title: str) -> None:
        """Update the canonical title and persisted state in one transaction."""
        clean_title = normalize_title(title)
        with self._db.get_session() as session:
            session.execute(sql_text("BEGIN IMMEDIATE"))
            row = session.get(MeetingSession, meeting_id)
            if row is None:
                raise ValueError(f"unknown meeting '{meeting_id}'")
            state = parse_state_json(row.state_json)
            if state is None:
                if row.state_json:
                    logger.warning("Replacing corrupt state for meeting %s", meeting_id)
                state = {}
            state["meeting_id"] = meeting_id
            state["title"] = clean_title
            row.title = clean_title
            row.state_json = json.dumps(state, ensure_ascii=False)

    def replace_tokens(self, meeting_id: str, host_token: str,
                       guest_token: str) -> None:
        """Persist a freshly generated capability-token pair."""
        with self._db.get_session() as session:
            row = session.get(MeetingSession, meeting_id)
            if row is None:
                raise ValueError(f"unknown meeting '{meeting_id}'")
            row.host_token = host_token
            row.guest_token = guest_token

    def get_meeting(self, meeting_id: str) -> Optional[Dict[str, Any]]:
        with self._db.get_session() as session:
            row = session.get(MeetingSession, meeting_id)
            if not row:
                return None
            result = _session_to_dict(row)
            if row.origin_device_id is None and row.meeting_number is None:
                num = load_local_meeting_numbers(
                    session.connection(), MeetingSession.__table__
                ).get(row.id)
                result["meeting_number"] = num
                result["ref"] = format_meeting_ref(num)
            return result

    def resolve_meeting_id(
        self, ref: str, *, include_remote: bool = False
    ) -> Optional[str]:
        """Resolve an ID, ref (``M-001`` / ``#001`` / ``1``), ``latest``, or ``active``."""
        with self._db.get_session() as session:
            return resolve_meeting_id_in_conn(
                session.connection(),
                MeetingSession.__table__,
                ref,
                include_remote=include_remote,
            )

    def list_meetings(self) -> List[Dict[str, Any]]:
        with self._db.get_session() as session:
            rows = session.query(MeetingSession).order_by(
                MeetingSession.started_at.desc()
            ).all()
            return [_session_to_dict(r) for r in rows]

    def list_past_meeting_summaries(
        self,
        *,
        limit: int = 101,
        query: str = "",
        origin: Any = ...,
        cursor_started_at: Optional[str] = None,
        cursor_id: Optional[str] = None,
        include_running: bool = False,
        started_after: str = "",
        meeting_id: Optional[str] = None,
        started_from: Optional[str] = None,
        started_before: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return a bounded Past Meetings page with batched content metadata.

        The Qt history sidebar previously loaded every full session snapshot,
        then issued separate chunk and segment queries for every row. This
        query keeps the page bounded and derives all card capabilities in
        three aggregate reads. ``origin`` limits it to one paired computer's
        meetings stored here, or with None to this computer's own.
        ``started_from``/``started_before`` bound the stored ``started_at``
        string, as the History calendar does for one month.
        """
        page_limit = max(1, min(int(limit), 501))
        needle = str(query or "").strip()
        with self._db.get_session() as session:
            sessions = session.query(MeetingSession)
            if not include_running:
                sessions = sessions.filter(
                    ~MeetingSession.status.in_(("active", "paused", "ending"))
                )
            if meeting_id is not None:
                sessions = sessions.filter(MeetingSession.id == meeting_id)
            if started_after:
                sessions = sessions.filter(
                    func.julianday(MeetingSession.started_at) >= func.julianday(started_after)
                )
            if cursor_started_at is not None and cursor_id is not None:
                sessions = sessions.filter(or_(
                    MeetingSession.started_at < cursor_started_at,
                    (MeetingSession.started_at == cursor_started_at)
                    & (MeetingSession.id < cursor_id),
                ))
            if started_from:
                sessions = sessions.filter(MeetingSession.started_at >= started_from)
            if started_before:
                sessions = sessions.filter(MeetingSession.started_at < started_before)
            sessions = _origin_filter(sessions, origin)
            if needle:
                sessions = _search_filter(session, sessions, needle)
            rows = sessions.order_by(
                MeetingSession.started_at.desc(),
                MeetingSession.id.desc(),
            ).limit(page_limit).all()
            meeting_ids = [row.id for row in rows]
            if not meeting_ids:
                return []

            audio_by_meeting, transcript_count, preview_by_meeting = (
                _content_aggregates(session, meeting_ids)
            )
            needs_fallback_numbers = any(
                row.origin_device_id is None and row.meeting_number is None
                for row in rows
            )
            fallback_numbers = (
                load_local_meeting_numbers(
                    session.connection(), MeetingSession.__table__
                )
                if needs_fallback_numbers
                else {}
            )
            result: List[Dict[str, Any]] = []
            for row in rows:
                audio_count, has_loopback = audio_by_meeting.get(
                    row.id, (0, False)
                )
                segment_count = transcript_count.get(row.id, 0)
                preview = preview_by_meeting.get(row.id, "").strip()
                meeting = _session_to_dict(row)
                if row.origin_device_id is None and meeting.get("meeting_number") is None:
                    num = fallback_numbers.get(row.id)
                    meeting["meeting_number"] = num
                    meeting["ref"] = format_meeting_ref(num)
                meeting["content_summary"] = _content_summary(
                    audio_count, has_loopback, segment_count, preview,
                )
                result.append(meeting)
            return result

    def get_meeting_content_summary(self, meeting_id: str) -> Dict[str, Any]:
        """Content counts and a bounded preview without materializing audio/text rows."""
        rows = self.list_past_meeting_summaries(
            limit=1, include_running=True, meeting_id=meeting_id,
        )
        if rows:
            return rows[0]["content_summary"]
        return {
            "has_audio": False, "has_loopback_audio": False,
            "has_transcript": False, "is_empty": True, "audio_chunks": 0,
            "transcript_segments": 0, "can_rerun_speakers": False,
            "preview_text": "",
        }

    def record_owners(self) -> list:
        with self._db.get_session() as session:
            rows = session.query(MeetingSession.origin_device_id,
                                 func.max(MeetingSession.origin_device_name),
                                 func.count(MeetingSession.id)).filter(
                MeetingSession.origin_device_id.is_not(None)
            ).group_by(MeetingSession.origin_device_id).all()
        return [{"id": owner, "name": name or "Unnamed computer", "count": count}
                for owner, name, count in rows]

    def rename_origin(self, origin: str, name: str) -> int:
        """Badge the meetings a paired computer stored here with its new name."""
        with self._db.get_session() as session:
            return session.query(MeetingSession).filter(
                MeetingSession.origin_device_id == origin
            ).update({MeetingSession.origin_device_name: name}, synchronize_session=False)

    def list_past_meeting_times(self) -> List[Tuple[str, str, Optional[str], float, Optional[str]]]:
        """``(id, started_at, ended_at, paused_total_s, origin_device_name)`` per past meeting.

        Every meeting Past Meetings lists, without its snapshot: what the
        History calendar needs to place each one on its day.
        """
        with self._db.get_session() as session:
            return [
                (row_id, started, ended, float(paused or 0.0), origin)
                for row_id, started, ended, paused, origin in session.query(
                    MeetingSession.id, MeetingSession.started_at, MeetingSession.ended_at,
                    MeetingSession.paused_total_s, MeetingSession.origin_device_name,
                ).filter(
                    ~MeetingSession.status.in_(("active", "paused", "ending"))
                ).all()
            ]

    def origin_spools(self, origin: str) -> List[Tuple[str, str]]:
        """``(meeting_id, spool_dir)`` of the meetings a paired computer stored here."""
        with self._db.get_session() as session:
            return [
                (meeting_id, spool or "") for meeting_id, spool in session.query(
                    MeetingSession.id, MeetingSession.spool_dir
                ).filter(MeetingSession.origin_device_id == origin).all()
            ]

    def update_meeting_spool_dir(self, meeting_id: str, new_spool_dir: str) -> bool:
        """Update ``spool_dir`` and rebase chunk ``file_path`` values for a moved meeting."""
        import os

        target = os.path.abspath(new_spool_dir)
        with self._db.get_session() as session:
            row = session.get(MeetingSession, meeting_id)
            if row is None:
                return False
            row.spool_dir = target
            chunks = (
                session.query(MeetingAudioChunk)
                .filter(MeetingAudioChunk.meeting_id == meeting_id)
                .all()
            )
            for chunk in chunks:
                if chunk.file_path:
                    chunk.file_path = os.path.join(target, os.path.basename(chunk.file_path))
            return True

    #: Child tables in the order a whole-meeting copy writes them.
    _COPY_TABLES = (
        ("chunks", MeetingAudioChunk), ("segments", MeetingSegment),
        ("participants", MeetingParticipant), ("state_items", MeetingStateItem),
        ("questions", MeetingQuestion), ("events", MeetingEvent),
    )

    @staticmethod
    def _columns(row) -> Dict[str, Any]:
        return {column.name: getattr(row, column.name) for column in row.__table__.columns}

    def export_meeting_rows(self, meeting_id: str) -> Optional[Dict[str, Any]]:
        """Every row of one meeting as plain column dicts, for copying it.

        Segment text is the stored text, before term corrections, since the
        copy re-applies them from its own state.
        """
        with self._db.get_session() as session:
            row = session.get(MeetingSession, meeting_id)
            if row is None:
                return None
            rows: Dict[str, Any] = {"session": self._columns(row)}
            for key, model in self._COPY_TABLES:
                rows[key] = [
                    self._columns(child) for child in session.query(model).filter(
                        model.meeting_id == meeting_id
                    ).order_by(model.id).all()
                ]
            return rows

    def replace_meeting_rows(self, meeting_id: str, session_values: Dict[str, Any],
                             rows: Dict[str, List[Dict[str, Any]]]) -> None:
        """Write a whole meeting copied from another computer, in one transaction.

        Chunk and event ids are this database's own, so chunks are given new
        ones and ``chunk_ref`` (the id on the other computer) maps segments
        onto them. Whatever was stored under ``meeting_id`` is replaced.
        """
        with self._db.get_session() as session:
            for model in (MeetingEvent, MeetingQuestion, MeetingStateItem,
                          MeetingParticipant, MeetingSegment, MeetingAudioChunk):
                session.query(model).filter(
                    model.meeting_id == meeting_id
                ).delete(synchronize_session=False)
            old = session.get(MeetingSession, meeting_id)
            if old is not None:
                session.delete(old)
            session.flush()
            session.add(MeetingSession(**session_values))
            session.flush()
            chunk_ids: Dict[int, int] = {}
            for values in rows.get("chunks", ()):
                values = dict(values)
                ref = values.pop("chunk_ref")
                chunk = MeetingAudioChunk(**values)
                session.add(chunk)
                session.flush()
                chunk_ids[ref] = chunk.id
            for values in rows.get("segments", ()):
                values = dict(values)
                if values.get("chunk_id") is not None:
                    values["chunk_id"] = chunk_ids.get(values["chunk_id"])
                session.add(MeetingSegment(**values))
            for key, model in self._COPY_TABLES[2:]:
                for values in rows.get(key, ()):
                    session.add(model(**values))

    def delete_meeting(self, meeting_id: str) -> None:
        """Delete a meeting and all child rows.

        Children are deleted explicitly (not via FK cascade) because SQLite
        does not fire the FTS sync triggers for cascade deletes, which would
        orphan transcript text in the search index.
        """
        try:
            # Stats keep counting a meeting after it is deleted, so it needs
            # its row before its transcript goes.
            from services.storage.dictation_stats import count_features

            count_features()
        except Exception:
            logger.debug("Could not count meetings for Stats", exc_info=True)
        with self._db.get_session() as session:
            for model in (MeetingEvent, MeetingQuestion, MeetingStateItem,
                          MeetingParticipant, MeetingSegment, MeetingAudioChunk):
                session.query(model).filter(
                    model.meeting_id == meeting_id
                ).delete(synchronize_session=False)
            row = session.get(MeetingSession, meeting_id)
            if row is not None:
                session.delete(row)

    def heartbeat(self, meeting_id: str) -> None:
        self.update_meeting(
            meeting_id, app_pid=os.getpid(), app_heartbeat_at=utc_now_iso()
        )

    def list_meetings_for_reconcile(self) -> List[Dict[str, Any]]:
        """Lightweight local-meeting inventory for startup spool reconciliation.

        Omits ``state_json`` and paired-computer meetings (which have no local
        crash spool).
        """
        with self._db.get_session() as session:
            rows = session.query(
                MeetingSession.id,
                MeetingSession.status,
                MeetingSession.spool_dir,
                MeetingSession.app_pid,
                MeetingSession.app_heartbeat_at,
            ).filter(
                MeetingSession.origin_device_id.is_(None),
                MeetingSession.spool_dir.is_not(None),
                MeetingSession.spool_dir != "",
            ).all()
            return [
                {
                    "id": row_id,
                    "status": status,
                    "spool_dir": spool_dir,
                    "app_pid": app_pid,
                    "app_heartbeat_at": heartbeat,
                }
                for row_id, status, spool_dir, app_pid, heartbeat in rows
            ]

    def list_meetings_with_interrupted_work(self) -> List[Dict[str, Any]]:
        """Local ended/failed meetings whose state JSON still mentions ``running``."""
        with self._db.get_session() as session:
            rows = session.query(MeetingSession).filter(
                MeetingSession.status.in_(("ended", "failed")),
                MeetingSession.origin_device_id.is_(None),
                MeetingSession.state_json.like('%"running"%'),
            ).all()
            return [_session_to_dict(r) for r in rows]

    def find_interrupted_meetings(self) -> List[Dict[str, Any]]:
        """Return live/recovery sessions and terminal sessions with pending ASR."""
        with self._db.get_session() as session:
            unfinished = session.query(MeetingAudioChunk.meeting_id).filter(
                MeetingAudioChunk.asr_status != "done"
            )
            rows = session.query(MeetingSession).filter(
                (MeetingSession.status.in_((
                    "active", "paused", "ending", "needs_recovery",
                )))
                | (MeetingSession.id.in_(unfinished))
            ).all()
            return [_session_to_dict(r) for r in rows]

    def register_chunk(self, **fields) -> int:
        with self._db.get_session() as session:
            row = MeetingAudioChunk(**fields)
            session.add(row)
            session.flush()  # assign autoincrement id before commit
            return row.id

    def register_chunk_if_missing(self, **fields) -> Tuple[int, bool]:
        """Idempotently register one recovered audio chunk.

        Recovery can restart after the SQLite commit but before its filesystem
        sidecar is removed.  The per-meeting/channel sequence is the durable
        identity, so returning the existing row in that case prevents a
        second transcription unit from being created.

        Returns:
            ``(chunk_id, created)``.
        """
        meeting_id = str(fields["meeting_id"])
        channel = str(fields["channel"])
        seq = int(fields["seq"])
        with self._db.get_session() as session:
            existing = session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.meeting_id == meeting_id,
                MeetingAudioChunk.channel == channel,
                MeetingAudioChunk.seq == seq,
            ).one_or_none()
            if existing is not None:
                return int(existing.id), False
            row = MeetingAudioChunk(**fields)
            session.add(row)
            session.flush()
            return int(row.id), True

    def set_chunk_status(self, chunk_id: int, status: str,
                         error: Optional[str] = None) -> None:
        with self._db.get_session() as session:
            row = session.get(MeetingAudioChunk, chunk_id)
            if row is None:
                return
            if row.asr_status == "done" and status != "done":
                return
            row.asr_status = status
            if status == "processing":
                row.asr_attempts += 1
            if error is not None:
                row.asr_error = error[:2000]

    def get_pending_chunks(
        self, meeting_id: str, *, limit: Optional[int] = None,
        exclude_ids: Iterable[int] = (),
    ) -> List[Dict[str, Any]]:
        """Chunks awaiting transcription, including retryable failures.

        ``processing`` counts as retryable: a chunk in that state belongs to
        a transcription that never reported back (a crash mid-Whisper), and
        excluding it would silently lose 20-32 s of speech forever. Attempts
        are incremented on the transition into ``processing``, so the retry
        budget stays bounded across process restarts.  A bounded ``limit`` and
        tracked-id exclusion let the live worker refill a small memory queue
        from durable SQLite rows without loading a long meeting all at once.
        """
        with self._db.get_session() as session:
            query = session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.meeting_id == meeting_id,
                MeetingAudioChunk.asr_status.in_(("pending", "failed", "processing")),
                MeetingAudioChunk.asr_attempts < MAX_CHUNK_ATTEMPTS,
            )
            excluded = tuple(int(value) for value in exclude_ids)
            if excluded:
                query = query.filter(~MeetingAudioChunk.id.in_(excluded))
            query = query.order_by(MeetingAudioChunk.start_s, MeetingAudioChunk.id)
            if limit is not None:
                if limit <= 0:
                    return []
                query = query.limit(limit)
            rows = query.all()
            return [_chunk_to_dict(r) for r in rows]

    def count_unfinished_chunks(self, meeting_id: str) -> int:
        """Count every chunk that has not reached a durable done state."""
        with self._db.get_session() as session:
            return session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.meeting_id == meeting_id,
                MeetingAudioChunk.asr_status != "done",
            ).count()

    def reset_unfinished_chunks(self, meeting_id: str, *, force: bool = False) -> int:
        """Resume interrupted work without resetting its retry budget.

        ``force=True`` is reserved for an explicit repair/retry request. A
        startup recovery must not hot-loop exhausted or invalid chunks on
        every launch.
        """
        with self._db.get_session() as session:
            rows = session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.meeting_id == meeting_id,
                MeetingAudioChunk.asr_status != "done",
            ).all()
            reset = 0
            for row in rows:
                if not force and (row.asr_status == "blocked" or
                                  row.asr_attempts >= MAX_CHUNK_ATTEMPTS):
                    continue
                row.asr_status = "pending"
                if force:
                    row.asr_attempts = 0
                    row.asr_error = None
                reset += 1
            return reset

    def defer_chunk_after_connection_failure(self, chunk_id: int, error: str) -> None:
        """Return a disconnected remote chunk to pending without spending an attempt."""
        with self._db.get_session() as session:
            row = session.get(MeetingAudioChunk, chunk_id)
            if row is None or row.asr_status == "done":
                return
            row.asr_status = "pending"
            row.asr_attempts = max(0, row.asr_attempts - 1)
            row.asr_error = error[:2000]

    def get_audio_chunks(self, meeting_id: str) -> List[Dict[str, Any]]:
        """Return durable audio chunks in timeline/channel order."""
        with self._db.get_session() as session:
            rows = session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.meeting_id == meeting_id
            ).order_by(
                MeetingAudioChunk.start_s,
                MeetingAudioChunk.channel,
                MeetingAudioChunk.seq,
            ).all()
            return [_chunk_to_dict(row) for row in rows]

    def next_chunk_seq(self, meeting_id: str, channel: str) -> int:
        """Return the next unused sequence for a restarted capture channel."""
        with self._db.get_session() as session:
            row = session.query(MeetingAudioChunk.seq).filter(
                MeetingAudioChunk.meeting_id == meeting_id,
                MeetingAudioChunk.channel == channel,
            ).order_by(MeetingAudioChunk.seq.desc()).first()
            return int(row[0]) + 1 if row is not None else 0

    def add_segments(self, segments: List[TranscriptSegment]) -> None:
        if not segments:
            return
        created = utc_now_iso()
        with self._db.get_session() as session:
            for seg in segments:
                session.add(MeetingSegment(
                    id=seg.segment_id,
                    meeting_id=seg.meeting_id,
                    chunk_id=seg.chunk_id,
                    channel=seg.channel,
                    start_s=seg.start_s,
                    end_s=seg.end_s,
                    text=seg.text,
                    speaker_participant_id=seg.speaker_participant_id,
                    speaker_source=seg.speaker_source,
                    speaker_pinned=seg.speaker_pinned,
                    embedding=seg.embedding,
                    created_at=created,
                ))

    def commit_chunk_transcription(
        self,
        meeting_id: str,
        chunk_id: int,
        segments: List[TranscriptSegment],
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """Atomically persist a chunk result and mark its ASR work complete.

        Returns:
            Canonical stored segment rows and whether this call committed them.
        """
        created = utc_now_iso()
        with self._db.get_session() as session:
            chunk = session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.id == chunk_id,
                MeetingAudioChunk.meeting_id == meeting_id,
            ).one_or_none()
            if chunk is None:
                raise ValueError("unknown meeting audio chunk")
            if chunk.asr_status == "done":
                rows = session.query(MeetingSegment).filter(
                    MeetingSegment.meeting_id == meeting_id,
                    MeetingSegment.chunk_id == chunk_id,
                ).order_by(MeetingSegment.start_s, MeetingSegment.id).all()
                return [_segment_to_dict(row) for row in rows], False
            for seg in segments:
                if seg.meeting_id != meeting_id or seg.chunk_id != chunk_id:
                    raise ValueError("segment does not belong to chunk")
                existing = session.get(MeetingSegment, seg.segment_id)
                if existing is not None and (
                    existing.meeting_id != meeting_id
                    or existing.chunk_id != chunk_id
                ):
                    raise ValueError("segment id already belongs to another chunk")
                session.merge(MeetingSegment(
                    id=seg.segment_id,
                    meeting_id=seg.meeting_id,
                    chunk_id=seg.chunk_id,
                    channel=seg.channel,
                    start_s=seg.start_s,
                    end_s=seg.end_s,
                    text=seg.text,
                    speaker_participant_id=seg.speaker_participant_id,
                    speaker_source=seg.speaker_source,
                    speaker_pinned=seg.speaker_pinned,
                    embedding=seg.embedding,
                    created_at=created,
                ))
            chunk.asr_status = "done"
            chunk.asr_error = None
            session.flush()
            rows = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id,
                MeetingSegment.chunk_id == chunk_id,
            ).order_by(MeetingSegment.start_s, MeetingSegment.id).all()
            return [_segment_to_dict(row) for row in rows], True

    def get_segment(self, meeting_id: str, segment_id: str) -> Optional[Dict[str, Any]]:
        with self._db.get_session() as session:
            row = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id,
                MeetingSegment.id == segment_id,
            ).one_or_none()
            return _segment_to_dict(row) if row else None

    def segment_exists(self, meeting_id: str, segment_id: str) -> bool:
        with self._db.get_session() as session:
            return session.query(MeetingSegment.id).filter(
                MeetingSegment.meeting_id == meeting_id,
                MeetingSegment.id == segment_id
            ).first() is not None

    def segment_flags(
        self, meeting_id: str, segment_ids: Iterable[str],
    ) -> Dict[str, bool]:
        """Bulk existence + pin lookup for a batch of segment ids.

        Args:
            meeting_id: Owning meeting id.
            segment_ids: Ids to look up; duplicates and non-strings ignored.

        Returns:
            ``{segment_id: speaker_pinned}`` for ids that exist in this
            meeting; missing ids are absent.
        """
        ids = sorted({sid for sid in segment_ids if isinstance(sid, str) and sid})
        if not ids:
            return {}
        flags: Dict[str, bool] = {}
        with self._db.get_session() as session:
            for start in range(0, len(ids), 500):
                rows = session.query(
                    MeetingSegment.id, MeetingSegment.speaker_pinned,
                ).filter(
                    MeetingSegment.meeting_id == meeting_id,
                    MeetingSegment.id.in_(ids[start:start + 500]),
                ).all()
                for seg_id, pinned in rows:
                    flags[str(seg_id)] = bool(pinned)
        return flags

    def update_segment_speaker(self, meeting_id: str, segment_id: str,
                               participant_id: Optional[str],
                               source: str, pinned: bool) -> None:
        with self._db.get_session() as session:
            row = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id,
                MeetingSegment.id == segment_id,
            ).one_or_none()
            if row is None:
                return
            if participant_id is not None:
                participant = session.query(MeetingParticipant.id).filter(
                    MeetingParticipant.meeting_id == meeting_id,
                    MeetingParticipant.id == participant_id,
                ).first()
                if participant is None:
                    raise ValueError("participant does not belong to meeting")
            row.speaker_participant_id = participant_id
            row.speaker_source = source
            row.speaker_pinned = pinned

    def get_segments(self, meeting_id: str, after_start_s: float = -1.0,
                     limit: Optional[int] = None) -> List[Dict[str, Any]]:
        with self._db.get_session() as session:
            q = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id,
                MeetingSegment.start_s > after_start_s,
            ).order_by(MeetingSegment.start_s, MeetingSegment.id)
            if limit:
                q = q.limit(limit)
            return [_segment_to_dict(r) for r in q.all()]

    def get_segments_delivery_page(
        self, meeting_id: str, after_seq: int = 0, limit: int = 300,
    ) -> List[Dict[str, Any]]:
        """One bounded page in commit order, including late old-start speech."""
        limit = max(1, min(int(limit), 301))
        with self._db.get_session() as session:
            rows = session.query(MeetingSegmentDelivery, MeetingSegment).join(
                MeetingSegment, MeetingSegment.id == MeetingSegmentDelivery.segment_id,
            ).filter(
                MeetingSegmentDelivery.meeting_id == meeting_id,
                MeetingSegmentDelivery.seq > max(0, int(after_seq)),
            ).order_by(MeetingSegmentDelivery.seq).limit(limit).all()
            return [{**_segment_to_dict(segment), "delivery_seq": delivery.seq}
                    for delivery, segment in rows]

    def get_delivery_cursor(self, meeting_id: str, consumer: str) -> int:
        """Last successfully delivered insertion sequence for cards or notes."""
        if consumer not in ("cards", "notes"):
            raise ValueError("unknown transcript delivery consumer")
        with self._db.get_session() as session:
            row = session.get(MeetingAgentDeliveryCursor, (meeting_id, consumer))
            return int(row.seq) if row is not None else 0

    def advance_delivery_cursor(self, meeting_id: str, consumer: str, seq: int) -> None:
        """Persist a successful delivery without ever moving its cursor back."""
        if consumer not in ("cards", "notes") or seq < 0:
            raise ValueError("invalid transcript delivery cursor")
        table = MeetingAgentDeliveryCursor.__table__
        statement = sqlite_insert(table).values(
            meeting_id=meeting_id, consumer=consumer, seq=int(seq),
        )
        statement = statement.on_conflict_do_update(
            index_elements=[table.c.meeting_id, table.c.consumer],
            set_={"seq": func.max(table.c.seq, statement.excluded.seq)},
        )
        with self._db.get_session() as session:
            session.execute(statement)

    def get_delivery_high_water(self, meeting_id: str) -> int:
        """Current greatest segment sequence, used when cloud sharing resumes."""
        with self._db.get_session() as session:
            value = session.query(func.max(MeetingSegmentDelivery.seq)).filter(
                MeetingSegmentDelivery.meeting_id == meeting_id,
            ).scalar()
            return int(value or 0)

    def mark_chunks_done(self, meeting_id: str) -> int:
        """Mark every audio chunk transcribed so recovery will not re-decode.

        Used after a successful offline replace so unfinished live chunks
        cannot resurrect the draft transcript.

        Args:
            meeting_id: Owning meeting id.

        Returns:
            Number of rows updated.
        """
        with self._db.get_session() as session:
            rows = session.query(MeetingAudioChunk).filter(
                MeetingAudioChunk.meeting_id == meeting_id,
                MeetingAudioChunk.asr_status != "done",
            ).all()
            for row in rows:
                row.asr_status = "done"
                row.asr_error = None
            return len(rows)

    def replace_final_transcript(
        self,
        meeting_id: str,
        segments: List[TranscriptSegment],
    ) -> Tuple[List[Dict[str, Any]], List[str], Dict[str, str]]:
        """Replace the live draft with an offline transcript.

        Unpinned live rows are deleted. Speaker-pinned rows keep their
        participant assignment via time IoU onto the new rows, and unmatched
        pinned rows are retained. Unpinned live labels only fill new rows the
        offline pass left unlabeled. Evidence ids on protected dashboard
        content are remapped when a unique IoU match exists; anchors on
        retained pinned rows are kept.

        Args:
            meeting_id: Owning meeting id.
            segments: Offline-pass segments to insert.

        Returns:
            Stored new/kept rows, deleted ids, and ``old_id -> new_id`` map.
        """
        created = utc_now_iso()
        with self._db.get_session() as session:
            meeting = session.get(MeetingSession, meeting_id)
            old_rows = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id
            ).all()
            old_items = _old_segment_items(old_rows)
            new_items = list(segments)
            id_map, used_old = _match_live_to_offline(old_items, new_items)

            retained_ids = _retained_pinned_ids(old_items, used_old)
            deleted = _delete_replaced_rows(session, old_items, used_old)
            stored_ids = _store_offline_segments(session, meeting_id, new_items, created)

            if meeting is not None:
                state = parse_state_json(meeting.state_json)
                if state is not None:
                    _remap_state_evidence(
                        state, id_map, old_items, new_items,
                        frozenset(retained_ids),
                    )
                    meeting.state_json = json.dumps(state, ensure_ascii=False)

            session.flush()
            rows = _segment_dicts(session, stored_ids)
            rows.extend(_segment_dicts(session, retained_ids))
            rows.sort(key=lambda item: (item["start_s"], item["id"]))
            return rows, deleted, id_map

    def get_segments_page(
        self,
        meeting_id: str,
        cursor_start_s: Optional[float] = None,
        cursor_id: Optional[str] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Return one deterministic keyset page ordered by time and id."""
        limit = max(1, min(int(limit), 1001))
        with self._db.get_session() as session:
            q = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id
            )
            if cursor_start_s is not None and cursor_id is not None:
                q = q.filter(
                    (MeetingSegment.start_s > float(cursor_start_s))
                    | (
                        (MeetingSegment.start_s == float(cursor_start_s))
                        & (MeetingSegment.id > cursor_id)
                    )
                )
            rows = q.order_by(
                MeetingSegment.start_s, MeetingSegment.id
            ).limit(limit).all()
            return [_segment_to_dict(row) for row in rows]

    def get_last_segments(self, meeting_id: str, count: int) -> List[Dict[str, Any]]:
        """The most recent ``count`` segments in chronological order."""
        with self._db.get_session() as session:
            rows = session.query(MeetingSegment).filter(
                MeetingSegment.meeting_id == meeting_id
            ).order_by(
                MeetingSegment.start_s.desc(), MeetingSegment.id.desc()
            ).limit(count).all()
            return [_segment_to_dict(r) for r in reversed(rows)]

    def on_ops_applied(self, meeting_id: str, state: Dict[str, Any],
                       results: List[OpResult], actor_type: str,
                       actor_id: Optional[str], *,
                       expected: Optional[SavedMeetingRevision] = None) -> Dict[str, Any]:
        """Persist ops and return the snapshot reconciled with canonical metadata."""
        ts = utc_now_iso()
        state = dict(state)
        with self._db.get_session() as session:
            # A dashboard snapshot may predate an MCP or another dashboard's
            # rename. Serialize the read/merge/write and only retitle on intent.
            session.execute(sql_text("BEGIN IMMEDIATE"))
            meeting_row = session.get(MeetingSession, meeting_id)
            if expected is not None and (
                meeting_row is None
                or SavedMeetingRevision(
                    meeting_row.status, meeting_row.title, meeting_row.state_seq or 0,
                    meeting_row.state_json,
                ) != expected
            ):
                raise SavedMeetingChanged(meeting_id)
            scoped_adds = [result for result in results
                           if result.op.get("op") == "add_item"
                           and result.op.get("card") == "user_notes"
                           and (result.op.get("data") or {}).get("kind") == "occurrence_correction"]
            if scoped_adds:
                # Validate against the raw row inside the write transaction.
                # Rules come from the final candidate state, after any
                # meeting-wide correction in the same batch, but before
                # scoped replacements are projected onto the transcript.
                global_rules = term_rules(state)
                revised_raw = {result.effect["segment_id"]: result.effect["text"]
                               for result in results
                               if result.effect and result.effect.get("entity") == "segment_text"}
                for result in scoped_adds:
                    segment_id = result.op["evidence"][0]
                    row = session.query(MeetingSegment.text).filter(
                        MeetingSegment.meeting_id == meeting_id,
                        MeetingSegment.id == segment_id,
                    ).one_or_none()
                    raw = revised_raw.get(segment_id, row[0] if row else None)
                    expected = result.op["data"]["base_fingerprint"]
                    if raw is None or segment_fingerprint(correct_text(raw, global_rules)) != expected:
                        raise StaleCorrectionSelection(segment_id)
            for result in results:
                undo_seq = result.op.get("_undo_event_seq")
                action = result.op.get("op", "unknown")
                if actor_type == "system" and isinstance(undo_seq, int):
                    action = f"undo:{undo_seq}"
                session.add(MeetingEvent(
                    meeting_id=meeting_id,
                    seq=result.seq or 0,
                    ts=ts,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    action=action,
                    target_id=result.target_id,
                    payload_json=json.dumps(result.op, ensure_ascii=False),
                    inverse_json=json.dumps(result.inverse, ensure_ascii=False)
                    if result.inverse else None,
                ))
                self._mirror_effect(session, meeting_id, result)

            row = meeting_row
            if row is not None:
                for result in results:
                    if result.ok and result.op.get("op") == "set_title":
                        row.title = normalize_title(result.op.get("text"))
                state["title"] = row.title or ""
                row.state_json = json.dumps(state, ensure_ascii=False)
                row.state_seq = int(state.get("seq", 0))
                row.cloud_enabled = bool(state.get("cloud_enabled", row.cloud_enabled))
        return state

    def persist_state(self, meeting_id: str, state: Dict[str, Any]) -> Dict[str, Any]:
        """Persist lifecycle/status without overwriting an independently edited title."""
        state = dict(state)
        with self._db.get_session() as session:
            session.execute(sql_text("BEGIN IMMEDIATE"))
            row = session.get(MeetingSession, meeting_id)
            if row is None:
                raise ValueError(f"unknown meeting '{meeting_id}'")
            state["title"] = row.title or ""
            row.state_json = json.dumps(state, ensure_ascii=False)
            row.state_seq = int(state.get("seq", row.state_seq or 0))
            row.status = state.get("status", row.status)
            row.cloud_enabled = bool(state.get("cloud_enabled", row.cloud_enabled))
        return state

    def _mirror_effect(self, session, meeting_id: str, result: OpResult) -> None:
        """Write-through mirror of one applied op's effect."""
        effect = result.effect or {}
        entity = effect.get("entity")
        if entity == "review":
            for item in effect.get("items", []):
                self._mirror_effect(session, meeting_id, OpResult(
                    ok=True, op={}, effect={"entity": "item", "item": item}))
        elif entity == "item":
            _mirror_item(session, meeting_id, effect["item"])
        elif entity == "question":
            _mirror_question(session, meeting_id, effect["question"])
        elif entity == "participant":
            _mirror_participant(session, meeting_id, effect["participant"])
        elif entity == "segment_speaker":
            _mirror_segment_speaker(session, meeting_id, effect)
        elif entity == "segment_text":
            _mirror_segment_text(session, meeting_id, effect)

    def get_event(self, meeting_id: str, seq: int) -> Optional[Dict[str, Any]]:
        with self._db.get_session() as session:
            row = session.query(MeetingEvent).filter(
                MeetingEvent.meeting_id == meeting_id,
                MeetingEvent.seq == seq,
            ).first()
            if row is None:
                return None
            return {
                "seq": row.seq, "ts": row.ts,
                "actor_type": row.actor_type, "actor_id": row.actor_id,
                "action": row.action, "target_id": row.target_id,
                "payload": json.loads(row.payload_json),
                "inverse": json.loads(row.inverse_json)
                if row.inverse_json else None,
            }

    def list_events(self, meeting_id: str, before_seq: Optional[int] = None,
                    limit: int = 100) -> List[Dict[str, Any]]:
        """Return recent audit events with their display payload and undo state.

        The payload lets the host dashboard describe an event as a useful
        sentence (for example, which key point the agent captured) instead of
        exposing only an operation name and opaque target id.
        """
        limit = max(1, min(int(limit), 500))
        with self._db.get_session() as session:
            undo_actions = {
                action for (action,) in session.query(MeetingEvent.action).filter(
                    MeetingEvent.meeting_id == meeting_id,
                    MeetingEvent.action.like("undo:%"),
                ).all()
            }
            q = session.query(MeetingEvent).filter(
                MeetingEvent.meeting_id == meeting_id
            )
            if before_seq is not None:
                q = q.filter(MeetingEvent.seq < int(before_seq))
            rows = q.order_by(MeetingEvent.seq.desc()).limit(limit).all()
            return [{
                "seq": row.seq,
                "ts": row.ts,
                "actor_type": row.actor_type,
                "actor_id": row.actor_id,
                "action": row.action,
                "target_id": row.target_id,
                "payload": json.loads(row.payload_json),
                "undoable": (
                    bool(row.inverse_json)
                    and f"undo:{row.seq}" not in undo_actions
                ),
            } for row in rows]

    def event_is_undone(self, meeting_id: str, seq: int) -> bool:
        """Whether a successful audit event already reverted ``seq``."""
        with self._db.get_session() as session:
            return session.query(MeetingEvent.seq).filter(
                MeetingEvent.meeting_id == meeting_id,
                MeetingEvent.action == f"undo:{int(seq)}",
            ).first() is not None

    def search_candidates(self, query: str, *, exclude_meeting_id=None, limit=48, shared_only=True):
        """Broad term matches plus recent minute passages.

        ``shared_only`` keeps to meetings that had AI insights on, the only
        ones whose text may be sent off this computer for ranking.
        """
        import re
        terms = [t for t in re.findall(r"\w+", query) if len(t) > 2 and t.lower() not in {
            "the", "did", "what", "when", "where", "how", "was", "were", "about", "with", "that", "meeting",
        }][:20]
        limit = max(1, min(int(limit), 48))
        params = {"exclude": exclude_meeting_id or "", "limit": limit, "any": int(not shared_only)}
        rows = []
        with self._db.engine.connect() as conn:
            if terms:
                params["q"] = " OR ".join('"' + t + '"' for t in terms)
                try:
                    rows = list(conn.execute(sql_text("""
                        SELECT ms.id AS segment_id, ms.meeting_id, ms.start_s, ms.end_s,
                               ms.text, s.title, s.started_at
                        FROM meeting_segments_fts
                        JOIN meeting_segments ms ON ms.rowid = meeting_segments_fts.rowid
                        JOIN meeting_sessions s ON s.id = ms.meeting_id
                        WHERE meeting_segments_fts MATCH :q AND (:any = 1 OR s.cloud_enabled = 1) AND s.id != :exclude
                        ORDER BY bm25(meeting_segments_fts), s.started_at DESC LIMIT :limit
                    """), params).mappings())
                except SQLAlchemyError:
                    logger.debug(
                        "Search index unavailable for semantic candidates; using recent passages",
                        exc_info=True,
                    )
            recent = conn.execute(sql_text("""
                WITH passages AS (
                    SELECT ms.id AS segment_id, ms.meeting_id, ms.start_s, ms.end_s,
                           ms.text, s.title, s.started_at,
                           row_number() OVER (PARTITION BY ms.meeting_id, CAST(ms.start_s / 60 AS INTEGER)
                                              ORDER BY length(ms.text) DESC, ms.id) AS minute_row
                    FROM meeting_segments ms JOIN meeting_sessions s ON s.id = ms.meeting_id
                    WHERE (:any = 1 OR s.cloud_enabled = 1) AND s.id != :exclude AND length(ms.text) > 20
                ), diverse AS (
                    SELECT *, row_number() OVER (PARTITION BY meeting_id ORDER BY start_s DESC) AS meeting_row
                    FROM passages WHERE minute_row = 1
                )
                SELECT segment_id, meeting_id, start_s, end_s, text, title, started_at
                FROM diverse ORDER BY meeting_row, started_at DESC LIMIT :limit
            """), params).mappings().all()
        # Reserve half the budget for passages that may have no lexical overlap.
        chosen = {r["segment_id"]: dict(r) for r in rows[:limit // 2]}
        for row in [*recent, *rows[limit // 2:]]:
            if len(chosen) >= limit:
                break
            chosen.setdefault(row["segment_id"], dict(row))
        return list(chosen.values())

    def search_transcripts(self, query: str, *,
                           exclude_meeting_id: Optional[str] = None,
                           limit: int = 200) -> List[Dict[str, Any]]:
        """Full-text search across all meeting transcripts.

        Returns segment matches with meeting metadata, newest meetings first.
        Degrades to an empty list when the FTS index is unavailable.

        Args:
            query: Free-text search terms. FTS operators in the input are
                quoted so they cannot change the match expression.
            exclude_meeting_id: Optional meeting id to omit (the live meeting).
            limit: Maximum rows to return. Capped at 200.
        """
        query = (query or "").strip()
        if not query:
            return []
        try:
            row_limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            row_limit = 200
        # Quote each term to keep FTS5 operators from leaking in from user input.
        match_expr = " ".join(
            '"{}"'.format(term.replace('"', '""')) for term in query.split()
        )
        exclude = (exclude_meeting_id or "").strip()
        exclude_clause = "AND s.id != :exclude" if exclude else ""
        stmt = sql_text(f"""
            SELECT ms.id AS segment_id, ms.meeting_id, ms.start_s, ms.end_s,
                   ms.text, s.title, s.started_at,
                   snippet(meeting_segments_fts, 0, '[', ']', ' … ', 12) AS snippet
            FROM meeting_segments_fts
            JOIN meeting_segments ms ON ms.rowid = meeting_segments_fts.rowid
            JOIN meeting_sessions s ON s.id = ms.meeting_id
            WHERE meeting_segments_fts MATCH :q
            {exclude_clause}
            ORDER BY s.started_at DESC, ms.start_s
            LIMIT :limit
        """)
        params: Dict[str, Any] = {"q": match_expr, "limit": row_limit}
        if exclude:
            params["exclude"] = exclude
        try:
            with self._db.engine.connect() as conn:
                rows = conn.execute(stmt, params).mappings().all()
                return [dict(r) for r in rows]
        except Exception:
            logger.exception("Meeting transcript search failed")
            return []
