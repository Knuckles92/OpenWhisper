"""Bounded retrieval using read-only connections, with no app startup or writes.

The HTTP layer and future MCP adapters can share this store. Search v1 uses
literal substring matching, independent of optional FTS indexes or cloud models.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from urllib.parse import quote

from pydantic import ValidationError
from sqlalchemy import and_, case, create_engine, func, literal, or_, select, union_all
from sqlalchemy.pool import NullPool

from meeting.refs import (
    format_meeting_ref,
    load_local_meeting_numbers,
    meeting_display_title_fallback,
    meeting_preview_snippet,
    parse_meeting_ref,
    resolve_meeting_id_in_conn,
)
from meeting.state.schema import parse_state_json
from meeting.time_utils import meeting_duration_s
from services.agent_api.models import (
    Insight,
    Meeting,
    MeetingInsights,
    Page,
    Participant,
    Question,
    Report,
    SearchHit,
    Segment,
    Transcription,
    TranscriptionSummary,
)
from services.storage.history_refs import (
    format_transcription_ref,
    load_local_transcription_numbers,
    parse_transcription_ref,
    resolve_transcription_id_in_conn,
)
from services.storage.models import MeetingSegment, MeetingSession, TranscriptionHistory

H = TranscriptionHistory.__table__
M = MeetingSession.__table__
S = MeetingSegment.__table__
CARDS = {
    "key_points",
    "decisions",
    "action_items",
    "risks",
    "timeline",
    "live_notes",
    "user_notes",
}
_CURSOR_MAX_CHARS = 2048
_FINGERPRINT_CHARS = 24


class InvalidQuery(ValueError):
    pass


class NotFound(LookupError):
    pass


class SnapshotUnavailable(ValueError):
    pass


def _columns(table, model):
    return [table.c[name] for name in model.model_fields if name in table.c]


def _time(column):
    # SQLite normalizes offsets; legacy naive timestamps are interpreted as UTC.
    return func.coalesce(func.julianday(column), 0.0)


def _match(column, query):
    return column.icontains(query, autoescape=True)


def _excerpt(column, query):
    # Bound text in SQL before loading rows. instr/lower and LIKE share SQLite's
    # ASCII case folding; non-ASCII characters match literally.
    start = func.max(1, func.instr(func.lower(column), func.lower(literal(query))) - 80)
    return func.substr(column, start, 320)


def _filters(table, timestamp, include_remote=False, since=None, before=None, origin_device_id=None):
    clauses = []
    if not include_remote:
        clauses.append(table.c.origin_device_id.is_(None))
    if origin_device_id is not None:
        clauses.append(table.c.origin_device_id == origin_device_id)
    if since is not None:
        clauses.append(_time(timestamp) >= func.julianday(since))
    if before is not None:
        clauses.append(_time(timestamp) < func.julianday(before))
    return clauses


def _fingerprint(scope):
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()[:_FINGERPRINT_CHARS]


def _cursor_keys(cursor, valid_fingerprints, key_count):
    """The sort-key values a cursor resumes after.

    Raises:
        InvalidQuery: The cursor is malformed or was issued for other filters.
    """
    try:
        if len(cursor) > _CURSOR_MAX_CHARS:
            raise ValueError
        decoded = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        values = decoded["keys"]
        if decoded["scope"] not in valid_fingerprints or len(values) != key_count:
            raise ValueError
        if not isinstance(values, list) or any(
            not isinstance(v, (str, int, float)) for v in values
        ):
            raise ValueError
        # First key is always a finite timestamp/start time, then IDs.
        if (
            isinstance(values[0], bool)
            or not isinstance(values[0], (int, float))
            or not math.isfinite(values[0])
        ):
            raise ValueError
        if any(not isinstance(v, str) for v in values[1:]):
            raise ValueError
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise InvalidQuery(
            "Invalid cursor or cursor used with different filters."
        ) from exc
    return values


def _after(query, keys, descending, values):
    """Rows that sort after ``values`` in the order ``keys`` and ``descending`` give."""
    terms = []
    for i, (name, desc) in enumerate(zip(keys, descending, strict=True)):
        column = query.c[name]
        comparison = column < values[i] if desc else column > values[i]
        terms.append(
            and_(*(query.c[keys[j]] == values[j] for j in range(i)), comparison)
        )
    return or_(*terms)


class HistoryStore:
    def __init__(self, database: str | Path):
        path = Path(database).expanduser().resolve()
        if not path.is_file():
            raise ValueError(
                "Database does not exist. Open OpenWhisper first or select --database."
            )
        uri = path.as_uri() + "?mode=ro"

        def connect():
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=5)
            conn.execute("PRAGMA query_only=ON")
            return conn

        self.engine = create_engine("sqlite://", creator=connect, poolclass=NullPool)
        try:
            # Never run migrations from a second process against a live app.
            from services.storage.database import SCHEMA_VERSION

            with self.engine.connect() as conn:
                version = conn.exec_driver_sql(
                    "SELECT version FROM schema_version"
                ).scalar()
                if version != SCHEMA_VERSION:
                    raise ValueError(
                        "Database schema is incompatible. Open it with this version of OpenWhisper first."
                    )
                for table in (H, M, S):
                    conn.execute(select(table).limit(0))
        except Exception:
            self.close()
            raise

    def close(self):
        self.engine.dispose()

    def check(self):
        with self.engine.connect() as conn:
            conn.execute(select(H.c.id).limit(1))

    def _one(self, statement):
        with self.engine.connect() as conn:
            row = conn.execute(statement).mappings().first()
        if row is None:
            raise NotFound("Record not found.")
        return dict(row)

    def _page(
        self,
        statement,
        model,
        *,
        scope,
        keys,
        descending,
        limit=20,
        cursor=None,
        transform=None,
        enrich_rows=None,
        compatible_scopes=(),
    ):
        if not 1 <= limit <= 100:
            raise InvalidQuery("limit must be between 1 and 100.")
        fingerprint = _fingerprint(scope)
        valid_fingerprints = {fingerprint} | {
            _fingerprint(previous) for previous in compatible_scopes
        }
        query = statement.subquery()
        statement = select(query)
        if cursor:
            values = _cursor_keys(cursor, valid_fingerprints, len(keys))
            statement = statement.where(_after(query, keys, descending, values))
        statement = statement.order_by(
            *(
                query.c[name].desc() if desc else query.c[name].asc()
                for name, desc in zip(keys, descending, strict=True)
            )
        ).limit(limit + 1)
        with self.engine.connect() as conn:
            rows = [dict(r) for r in conn.execute(statement).mappings()]
            next_cursor = None
            if len(rows) > limit:
                rows = rows[:limit]
                payload = {"scope": fingerprint, "keys": [rows[-1][k] for k in keys]}
                next_cursor = base64.urlsafe_b64encode(
                    json.dumps(payload).encode()
                ).decode()
            if enrich_rows is not None and rows:
                rows = enrich_rows(conn, rows)
        items = [
            model.model_validate(transform(row) if transform else row) for row in rows
        ]
        return Page[model](items=items, next_cursor=next_cursor)

    def _enrich_transcription_rows(self, conn, rows: list[dict]) -> list[dict]:
        if not rows:
            return rows
        needs_fallback = any(
            r.get("origin_device_id") is None
            and r.get("record_number") is None
            and r.get("entry_kind") != "walkthrough"
            for r in rows
        )
        fallback_numbers = (
            load_local_transcription_numbers(conn, H) if needs_fallback else {}
        )
        enriched: list[dict] = []
        for row in rows:
            item = dict(row)
            if item.get("origin_device_id") is None:
                raw_prefix = item.get("ref_prefix")
                raw_num = item.get("record_number")
                if isinstance(raw_prefix, str) and type(raw_num) is int and raw_num >= 1:
                    prefix, num = raw_prefix, raw_num
                else:
                    pair = fallback_numbers.get(item["id"])
                    prefix, num = pair if pair is not None else (None, None)
                item["number"] = num
                item["ref"] = format_transcription_ref(prefix, num) or None
            else:
                item["number"] = None
                item["ref"] = None
            enriched.append(item)
        return enriched

    def transcriptions(self, *, q=None, limit=20, cursor=None, **filters):
        statement = select(
            *_columns(H, TranscriptionSummary),
            H.c.ref_prefix,
            H.c.record_number,
            func.substr(H.c.text, 1, 320).label("preview"),
            _time(H.c.timestamp).label("sort_time"),
        )
        statement = statement.where(*_filters(H, H.c.timestamp, **filters))
        if q:
            clauses = [
                _match(H.c[field], q)
                for field in ("text", "raw_text", "source_name", "title")
            ]
            if parse_transcription_ref(q) is not None:
                with self.engine.connect() as conn:
                    matched_id = resolve_transcription_id_in_conn(
                        conn, H, q, include_remote=False
                    )
                if matched_id is not None:
                    clauses.append(H.c.id == matched_id)
            statement = statement.where(or_(*clauses))
        return self._page(
            statement,
            TranscriptionSummary,
            scope=["transcriptions", q, filters],
            keys=["sort_time", "id"],
            descending=[True, False],
            limit=limit,
            cursor=cursor,
            enrich_rows=self._enrich_transcription_rows,
        )

    def transcription(self, record_id, *, include_remote=False):
        with self.engine.connect() as conn:
            canonical = resolve_transcription_id_in_conn(
                conn, H, record_id, include_remote=include_remote
            )
            if canonical is None:
                raise NotFound("Record not found.")
            row = (
                conn.execute(
                    select(
                        *_columns(H, Transcription),
                        H.c.ref_prefix,
                        H.c.record_number,
                        func.substr(H.c.text, 1, 320).label("preview"),
                    ).where(
                        H.c.id == canonical,
                        *_filters(H, H.c.timestamp, include_remote),
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFound("Record not found.")
            enriched = self._enrich_transcription_rows(conn, [dict(row)])[0]
        return Transcription.model_validate(enriched)

    def _resolve_meeting_id(self, meeting_id: str, *, include_remote: bool = False) -> str:
        with self.engine.connect() as conn:
            canonical = resolve_meeting_id_in_conn(
                conn, M, meeting_id, include_remote=include_remote
            )
        if canonical is None:
            raise NotFound("Record not found.")
        return canonical

    def _enrich_meeting_rows(self, conn, rows: list[dict]) -> list[dict]:
        if not rows:
            return rows
        meeting_ids = [r["id"] for r in rows]
        needs_fallback_numbers = any(
            r.get("origin_device_id") is None and r.get("meeting_number") is None
            for r in rows
        )
        fallback_numbers = (
            load_local_meeting_numbers(conn, M) if needs_fallback_numbers else {}
        )
        meta_rows = {
            r["id"]: r
            for r in conn.execute(
                select(M.c.id, M.c.paused_total_s, M.c.state_json).where(
                    M.c.id.in_(meeting_ids)
                )
            )
            .mappings()
            .all()
        }
        seg_counts = {
            mid: int(cnt)
            for mid, cnt in conn.execute(
                select(S.c.meeting_id, func.count(S.c.id))
                .where(
                    S.c.meeting_id.in_(meeting_ids),
                    func.trim(S.c.text) != "",
                )
                .group_by(S.c.meeting_id)
            ).all()
        }
        ranked = (
            select(
                S.c.meeting_id.label("meeting_id"),
                S.c.text.label("text"),
                func.row_number()
                .over(
                    partition_by=S.c.meeting_id,
                    order_by=(S.c.start_s.asc(), S.c.id.asc()),
                )
                .label("rn"),
            )
            .where(S.c.meeting_id.in_(meeting_ids), func.trim(S.c.text) != "")
            .subquery()
        )
        transcript_snippets: dict[str, list[str]] = {}
        for mid, text_val in conn.execute(
            select(ranked.c.meeting_id, ranked.c.text)
            .where(ranked.c.rn <= 4)
            .order_by(ranked.c.meeting_id.asc(), ranked.c.rn.asc())
        ).all():
            cleaned = str(text_val or "").strip()
            if cleaned:
                transcript_snippets.setdefault(mid, []).append(cleaned)

        enriched: list[dict] = []
        for row in rows:
            item = dict(row)
            mid = item["id"]
            meta = meta_rows.get(mid) or {}
            state = parse_state_json(meta.get("state_json"))
            if item.get("origin_device_id") is None:
                raw_num = item.get("meeting_number")
                num = (
                    raw_num
                    if type(raw_num) is int and raw_num >= 1
                    else fallback_numbers.get(mid)
                )
                item["number"] = num
                item["ref"] = format_meeting_ref(num) or None
            else:
                item["number"] = None
                item["ref"] = None
            item["display_title"] = meeting_display_title_fallback(item, state)
            dur = meeting_duration_s(
                {
                    "started_at": item.get("started_at"),
                    "ended_at": item.get("ended_at"),
                    "paused_total_s": meta.get("paused_total_s", 0.0),
                }
            )
            item["duration_s"] = round(float(dur), 1) if dur is not None else None
            item["segment_count"] = seg_counts.get(mid, 0)
            transcript_preview = " ".join(transcript_snippets.get(mid, ()))
            item["preview"] = meeting_preview_snippet(state, transcript_preview)
            enriched.append(item)
        return enriched

    def meetings(self, *, q=None, limit=20, cursor=None, **filters):
        statement = select(
            *_columns(M, Meeting),
            M.c.meeting_number,
            _time(M.c.started_at).label("sort_time"),
        )
        statement = statement.where(*_filters(M, M.c.started_at, **filters))
        if q:
            topic_expr = case(
                (
                    func.json_valid(M.c.state_json) == 1,
                    func.json_extract(M.c.state_json, "$.topic.current"),
                ),
                else_=None,
            )
            clauses = [_match(M.c.title, q), _match(topic_expr, q)]
            ref_num = parse_meeting_ref(q)
            if ref_num is not None:
                with self.engine.connect() as conn:
                    matched_id = resolve_meeting_id_in_conn(
                        conn, M, q, include_remote=False
                    )
                if matched_id is not None:
                    clauses.append(M.c.id == matched_id)
            statement = statement.where(or_(*clauses))
        return self._page(
            statement,
            Meeting,
            scope=["meetings", q, filters],
            keys=["sort_time", "id"],
            descending=[True, False],
            limit=limit,
            cursor=cursor,
            enrich_rows=self._enrich_meeting_rows,
        )

    def meeting(self, meeting_id, *, include_remote=False):
        with self.engine.connect() as conn:
            canonical = resolve_meeting_id_in_conn(
                conn, M, meeting_id, include_remote=include_remote
            )
            if canonical is None:
                raise NotFound("Record not found.")
            row = (
                conn.execute(
                    select(*_columns(M, Meeting), M.c.meeting_number).where(
                        M.c.id == canonical,
                        *_filters(M, M.c.started_at, include_remote),
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFound("Record not found.")
            enriched = self._enrich_meeting_rows(conn, [dict(row)])[0]
        return Meeting.model_validate(enriched)

    def segments(
        self,
        meeting_id,
        *,
        start_s=None,
        end_s=None,
        limit=20,
        cursor=None,
        include_remote=False,
    ):
        canonical_id = self._resolve_meeting_id(meeting_id, include_remote=include_remote)
        statement = select(*_columns(S, Segment)).where(S.c.meeting_id == canonical_id)
        if start_s is not None:
            statement = statement.where(S.c.start_s >= start_s)
        if end_s is not None:
            statement = statement.where(S.c.start_s < end_s)
        return self._page(
            statement,
            Segment,
            # Visibility is checked on the parent above, not on segment rows.
            # Preserve the local-only fingerprint used by existing clients so
            # the same cursor also works on this meeting's stored remote copy.
            scope=["segments", canonical_id, start_s, end_s, False],
            compatible_scopes=(["segments", canonical_id, start_s, end_s, True],),
            keys=["start_s", "id"],
            descending=[False, False],
            limit=limit,
            cursor=cursor,
        )

    def segment(self, meeting_id, segment_id, *, include_remote=False):
        canonical_id = self._resolve_meeting_id(meeting_id, include_remote=include_remote)
        return Segment.model_validate(
            self._one(
                select(*_columns(S, Segment))
                .select_from(S.join(M))
                .where(
                    S.c.meeting_id == canonical_id,
                    S.c.id == segment_id,
                    *_filters(M, M.c.started_at, include_remote),
                )
            )
        )

    def insights(self, meeting_id, *, include_remote=False):
        with self.engine.connect() as conn:
            canonical_id = resolve_meeting_id_in_conn(
                conn, M, meeting_id, include_remote=include_remote
            )
            if canonical_id is None:
                raise NotFound("Record not found.")
            row = (
                conn.execute(
                    select(
                        M.c.state_json,
                        M.c.state_seq,
                        M.c.meeting_number,
                        M.c.origin_device_id,
                    ).where(
                        M.c.id == canonical_id,
                        *_filters(M, M.c.started_at, include_remote),
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                raise NotFound("Record not found.")
            row = dict(row)
            ref = None
            if row["origin_device_id"] is None:
                raw_num = row["meeting_number"]
                num = (
                    raw_num
                    if type(raw_num) is int and raw_num >= 1
                    else load_local_meeting_numbers(conn, M).get(canonical_id)
                )
                ref = format_meeting_ref(num) or None
        base = dict(
            meeting_id=canonical_id,
            ref=ref,
            state_seq=row["state_seq"],
            snapshot_available=bool(row["state_json"]),
        )
        if not row["state_json"]:
            return MeetingInsights(**base)
        try:
            state = json.loads(row["state_json"])
            return MeetingInsights(
                **base,
                rolling_summary=state.get("rolling_summary", ""),
                rolling_summary_evidence=state.get("rolling_summary_evidence", []),
                participants=[
                    Participant.model_validate(p)
                    for p in state.get("participants", {}).values()
                ],
                cards=[
                    Insight.model_validate({**item, "card": card})
                    for card, items in state.get("cards", {}).items()
                    if card in CARDS
                    for item in items
                    if item.get("status") != "removed"
                ],
                questions=[
                    Question.model_validate(q)
                    for q in state.get("questions", [])
                    if q.get("status") != "dismissed"
                ],
                custom_reports=[
                    Report.model_validate(r) for r in state.get("custom_reports", [])
                ],
            )
        except (ValueError, TypeError, AttributeError, ValidationError) as exc:
            raise SnapshotUnavailable(
                "Stored meeting insights could not be read; the transcript is still available."
            ) from exc

    def search(self, q, *, kind="all", limit=20, cursor=None, **filters):
        if not q or not q.strip() or len(q) > 500:
            raise InvalidQuery("q must contain between 1 and 500 characters.")
        if kind not in {"all", "transcription", "meeting"}:
            raise InvalidQuery("Unknown search kind.")
        matched_tid = None
        matched_mid = None
        want_t_ref = kind in {"all", "transcription"} and parse_transcription_ref(q) is not None
        want_m_ref = kind in {"all", "meeting"} and parse_meeting_ref(q) is not None
        if want_t_ref or want_m_ref:
            with self.engine.connect() as conn:
                if want_t_ref:
                    matched_tid = resolve_transcription_id_in_conn(
                        conn, H, q, include_remote=False
                    )
                if want_m_ref:
                    matched_mid = resolve_meeting_id_in_conn(
                        conn, M, q, include_remote=False
                    )
        statements = []
        if kind in {"all", "transcription"}:
            t_where = [
                _match(H.c[name], q)
                for name in ("text", "raw_text", "source_name", "title")
            ]
            if matched_tid is not None:
                t_where.append(H.c.id == matched_tid)
            field = case(
                (_match(H.c.text, q), literal("text")),
                (_match(H.c.raw_text, q), literal("raw_text")),
                (_match(H.c.title, q), literal("title")),
                (_match(H.c.source_name, q), literal("source_name")),
                else_=literal("ref"),
            )
            content = case(
                (_match(H.c.text, q), _excerpt(H.c.text, q)),
                (_match(H.c.raw_text, q), _excerpt(H.c.raw_text, q)),
                (_match(H.c.title, q), _excerpt(H.c.title, q)),
                (_match(H.c.source_name, q), _excerpt(H.c.source_name, q)),
                else_=func.substr(H.c.text, 1, 320),
            )
            statements.append(
                select(
                    literal("transcription").label("kind"),
                    H.c.id,
                    literal(None).label("meeting_id"),
                    func.coalesce(H.c.title, H.c.source_name, literal("Transcription")).label(
                        "title"
                    ),
                    H.c.timestamp,
                    content.label("excerpt"),
                    field.label("matched_field"),
                    literal(None).label("start_s"),
                    literal(None).label("end_s"),
                    H.c.origin_device_id,
                    _time(H.c.timestamp).label("sort_time"),
                ).where(
                    or_(*t_where),
                    *_filters(H, H.c.timestamp, **filters),
                )
            )
        if kind in {"all", "meeting"}:
            m_where = [_match(M.c.title, q)]
            if matched_mid is not None:
                m_where.append(M.c.id == matched_mid)
            m_field = case(
                (_match(M.c.title, q), literal("title")),
                else_=literal("ref"),
            )
            m_excerpt = case(
                (_match(M.c.title, q), _excerpt(M.c.title, q)),
                else_=func.coalesce(M.c.title, literal("")),
            )
            statements.append(
                select(
                    literal("meeting").label("kind"),
                    M.c.id,
                    M.c.id.label("meeting_id"),
                    M.c.title,
                    M.c.started_at.label("timestamp"),
                    m_excerpt.label("excerpt"),
                    m_field.label("matched_field"),
                    literal(None).label("start_s"),
                    literal(None).label("end_s"),
                    M.c.origin_device_id,
                    _time(M.c.started_at).label("sort_time"),
                ).where(or_(*m_where), *_filters(M, M.c.started_at, **filters))
            )
            statements.append(
                select(
                    literal("segment").label("kind"),
                    S.c.id,
                    S.c.meeting_id,
                    M.c.title,
                    M.c.started_at.label("timestamp"),
                    _excerpt(S.c.text, q).label("excerpt"),
                    literal("text").label("matched_field"),
                    S.c.start_s,
                    S.c.end_s,
                    M.c.origin_device_id,
                    _time(M.c.started_at).label("sort_time"),
                )
                .select_from(S.join(M))
                .where(_match(S.c.text, q), *_filters(M, M.c.started_at, **filters))
            )

        def enrich_search_rows(conn, rows: list[dict]) -> list[dict]:
            t_ids = [
                r["id"]
                for r in rows
                if r["kind"] == "transcription" and r.get("origin_device_id") is None
            ]
            m_ids = list({
                r["meeting_id"]
                for r in rows
                if r["kind"] in {"meeting", "segment"}
                and r.get("origin_device_id") is None
                and r.get("meeting_id")
            })
            t_refs: dict[str, str | None] = {}
            if t_ids:
                t_rows = [
                    dict(r)
                    for r in conn.execute(
                        select(
                            H.c.id,
                            H.c.ref_prefix,
                            H.c.record_number,
                            H.c.entry_kind,
                            H.c.origin_device_id,
                        ).where(H.c.id.in_(t_ids))
                    ).mappings()
                ]
                for enriched_t in self._enrich_transcription_rows(conn, t_rows):
                    t_refs[enriched_t["id"]] = enriched_t.get("ref")
            m_refs: dict[str, str | None] = {}
            if m_ids:
                m_rows = [
                    dict(r)
                    for r in conn.execute(
                        select(M.c.id, M.c.meeting_number, M.c.origin_device_id).where(
                            M.c.id.in_(m_ids)
                        )
                    ).mappings()
                ]
                needs_m_fallback = any(
                    r.get("origin_device_id") is None and r.get("meeting_number") is None
                    for r in m_rows
                )
                m_fallback = load_local_meeting_numbers(conn, M) if needs_m_fallback else {}
                for mr in m_rows:
                    if mr.get("origin_device_id") is None:
                        raw_num = mr.get("meeting_number")
                        num = (
                            raw_num
                            if type(raw_num) is int and raw_num >= 1
                            else m_fallback.get(mr["id"])
                        )
                        m_refs[mr["id"]] = format_meeting_ref(num) or None
            for row in rows:
                if row.get("origin_device_id") is not None:
                    row["ref"] = None
                elif row["kind"] == "transcription":
                    row["ref"] = t_refs.get(row["id"])
                else:
                    row["ref"] = m_refs.get(row.get("meeting_id") or "")
            return rows

        def with_resource(row):
            record_id = quote(row["id"], safe="")
            if row["kind"] == "transcription":
                row["resource"] = f"/v1/transcriptions/{record_id}"
            else:
                meeting_id = quote(row["meeting_id"], safe="")
                row["resource"] = f"/v1/meetings/{meeting_id}"
                if row["kind"] == "segment":
                    row["resource"] += f"/segments/{record_id}"
            if row["origin_device_id"] is not None:
                row["resource"] += "?include_remote=true"
            return row

        return self._page(
            union_all(*statements),
            SearchHit,
            scope=["search", q, kind, filters],
            keys=["sort_time", "kind", "id"],
            descending=[True, False, False],
            limit=limit,
            cursor=cursor,
            enrich_rows=enrich_search_rows,
            transform=with_resource,
        )
