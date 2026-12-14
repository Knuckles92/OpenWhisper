"""Read-only correction projections shared by history and transcript search."""

from __future__ import annotations

import json
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import case, func, null, or_, select

from meeting.corrections import Rules, correct_segment_text, rules_from_state
from meeting.state.schema import parse_state_json
from services.storage.models import MeetingSegment, MeetingSession


def load_correction_rules(conn, *meeting_filters) -> dict[str, Rules]:
    """Read active rules once per matching meeting, without loading its transcript."""
    meetings = MeetingSession.__table__
    state = meetings.c.state_json
    rows = conn.execute(
        select(meetings.c.id, state).where(
            *meeting_filters,
            or_(
                func.instr(state, "term_correction") > 0,
                func.instr(state, "occurrence_correction") > 0,
            ),
        )
    )
    result = {}
    for mid, raw in rows:
        rules = rules_from_state(parse_state_json(raw))
        if any(rules):
            result[mid] = rules
    return result


def corrected_meeting_filter(rules: dict[str, Rules]):
    # This condition appears several times per search. Bind all IDs together
    # to stay below SQLite's parameter limit even with a large meeting archive.
    ids = func.json_each(json.dumps(list(rules))).table_valued("value")
    return MeetingSegment.__table__.c.meeting_id.in_(select(ids.c.value))


@contextmanager
def corrected_segment_sql(conn, rules: dict[str, Rules]):
    """Yield a SQL expression for changed segment text, NULL everywhere else.

    Keep the projection local to this read. The same connection may serve
    another request after an undo, or with different visibility permissions.
    """
    if not rules:
        yield null()
        return

    @lru_cache(maxsize=1)
    def changed(meeting_id, segment_id, text):
        if meeting_id not in rules:
            return None
        corrected = correct_segment_text(text, segment_id, *rules[meeting_id])
        return corrected if corrected != text else None

    dbapi = conn.connection.driver_connection
    dbapi.create_function("ow_corrected_text", 3, changed, deterministic=True)
    try:
        segments = MeetingSegment.__table__.c
        yield case(
            (
                corrected_meeting_filter(rules),
                func.ow_corrected_text(segments.meeting_id, segments.id, segments.text),
            )
        )
    finally:
        changed.cache_clear()
        dbapi.create_function("ow_corrected_text", 3, None)


def transcript_previews(
    conn, states: dict[str, dict | None], *, lines: int = 4
) -> tuple[dict[str, int], dict[str, str]]:
    """Nonblank segment counts and the first corrected lines in speaking order."""
    if not states:
        return {}, {}
    segments = MeetingSegment.__table__
    cols = segments.c
    nonblank = func.trim(cols.text) != ""
    totals = (
        select(cols.meeting_id, func.count().label("total"))
        .where(cols.meeting_id.in_(list(states)), nonblank)
        .group_by(cols.meeting_id)
        .subquery()
    )
    # The time index bounds the preview lookup per meeting. Only these
    # lines need to cross into Python for occurrence-aware correction.
    first_ids = (
        select(cols.id)
        .where(cols.meeting_id == totals.c.meeting_id, nonblank)
        .order_by(cols.start_s, cols.id)
        .limit(lines)
        .correlate(totals)
    )
    query = (
        select(totals.c.meeting_id, totals.c.total, cols.id, cols.text)
        .select_from(totals.join(segments, cols.id.in_(first_ids)))
        .order_by(totals.c.meeting_id, cols.start_s, cols.id)
    )
    rules = {mid: rules_from_state(state) for mid, state in states.items()}
    counts: dict[str, int] = {}
    snippets: dict[str, list[str]] = {}
    for row in conn.execute(query):
        mid = row.meeting_id
        counts[mid] = row.total
        text = correct_segment_text(row.text, row.id, *rules[mid]).strip()
        if text:
            snippets.setdefault(mid, []).append(text)
    return counts, {mid: " ".join(parts) for mid, parts in snippets.items()}
