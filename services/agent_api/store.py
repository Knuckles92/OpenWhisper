"""Bounded retrieval using read-only connections, with no app startup or writes.

The HTTP layer and future MCP adapters can share this store. Search uses
literal substring matching, with optional index prefilters and no cloud calls.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import sqlite3
from contextlib import contextmanager, nullcontext
from pathlib import Path
from urllib.parse import quote

from pydantic import ValidationError
from sqlalchemy import and_, case, create_engine, func, literal, or_, select, union_all
from sqlalchemy.pool import NullPool

from meeting.corrections import correct_segment_text, rules_from_state
from meeting.persist.corrections import (
    corrected_meeting_filter,
    corrected_segment_sql,
    load_correction_rules,
    transcript_previews,
)
from meeting.refs import (
    format_meeting_ref,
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
    parse_transcription_ref,
    resolve_transcription_id_in_conn,
)
from services.storage.models import MeetingSegment, MeetingSession, TranscriptionHistory
from services.storage.search_indexes import (
    TRANSCRIPTION_SEARCH_FIELDS,
    candidate_filter,
    search_time,
)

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


def _match(column, query):
    return column.icontains(query, autoescape=True)


def _transcription_match(conn, query):
    match = and_(
        candidate_filter(conn, H, query),
        or_(*(_match(H.c[field], query) for field in TRANSCRIPTION_SEARCH_FIELDS)),
    )
    if parse_transcription_ref(query) is not None:
        matched_id = resolve_transcription_id_in_conn(conn, H, query, include_remote=False)
        if matched_id is not None:
            return or_(match, H.c.id == matched_id)
    return match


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
        clauses.append(search_time(timestamp) >= func.julianday(since))
    if before is not None:
        clauses.append(search_time(timestamp) < func.julianday(before))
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


def _after(columns, keys, descending, values):
    """Rows that sort after ``values`` in the order ``keys`` and ``descending`` give."""
    terms = []
    for i, (name, desc) in enumerate(zip(keys, descending, strict=True)):
        column = columns[name]
        comparison = column < values[i] if desc else column > values[i]
        terms.append(
            and_(*(columns[keys[j]] == values[j] for j in range(i)), comparison)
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

    @contextmanager
    def _snapshot(self):
        # SQLite's legacy transaction mode does not begin a snapshot on SELECT.
        # Read correction rules, revision and source text in the same snapshot.
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            yield conn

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
        connection=None,
    ):
        if not 1 <= limit <= 100:
            raise InvalidQuery("limit must be between 1 and 100.")
        fingerprint = _fingerprint(scope)
        valid_fingerprints = {fingerprint} | {
            _fingerprint(previous) for previous in compatible_scopes
        }
        # SQLite can merge ordered UNION ALL branches and stop at the page
        # limit. Wrapping the union in a subquery first materializes every hit.
        parts = statement if isinstance(statement, list) else [statement]
        if cursor:
            values = _cursor_keys(cursor, valid_fingerprints, len(keys))
            parts = [
                part.where(_after(part.selected_columns, keys, descending, values))
                for part in parts
            ]
        statement = union_all(*parts) if len(parts) > 1 else parts[0]
        columns = statement.selected_columns
        statement = statement.order_by(
            *(
                columns[name].desc() if desc else columns[name].asc()
                for name, desc in zip(keys, descending, strict=True)
            )
        ).limit(limit + 1)
        with self._snapshot() if connection is None else nullcontext(connection) as conn:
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
        enriched: list[dict] = []
        for row in rows:
            item = dict(row)
            if item.get("origin_device_id") is None:
                prefix, num = item.get("ref_prefix"), item.get("record_number")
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
            search_time(H.c.timestamp).label("sort_time"),
        )
        statement = statement.where(*_filters(H, H.c.timestamp, **filters))
        if q:
            with self.engine.connect() as conn:
                statement = statement.where(_transcription_match(conn, q))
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

    def _enrich_meeting_rows(self, conn, rows: list[dict]) -> list[dict]:
        if not rows:
            return rows
        meeting_ids = [r["id"] for r in rows]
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
        states = {mid: parse_state_json(meta["state_json"]) for mid, meta in meta_rows.items()}
        seg_counts, previews = transcript_previews(conn, states)

        enriched: list[dict] = []
        for row in rows:
            item = dict(row)
            mid = item["id"]
            meta = meta_rows.get(mid) or {}
            state = states.get(mid)
            if item.get("origin_device_id") is None:
                num = item.get("meeting_number")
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
            item["preview"] = meeting_preview_snippet(state, previews.get(mid, ""))
            enriched.append(item)
        return enriched

    def meetings(self, *, q=None, limit=20, cursor=None, **filters):
        statement = select(
            *_columns(M, Meeting),
            M.c.meeting_number,
            search_time(M.c.started_at).label("sort_time"),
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
        with self._snapshot() as conn:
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

    def _segment_query(self, conn, meeting_id, include_remote):
        canonical = resolve_meeting_id_in_conn(conn, M, meeting_id, include_remote=include_remote)
        if canonical is None:
            raise NotFound("Record not found.")
        state, seq = conn.execute(
            select(M.c.state_json, M.c.state_seq).where(M.c.id == canonical)
        ).one()
        rules = rules_from_state(parse_state_json(state))

        def enrich(row):
            corrected = correct_segment_text(row["text"], row["id"], *rules)
            return dict(
                row,
                corrected_text=corrected,
                is_corrected=corrected != row["text"],
                state_seq=seq,
            )

        statement = select(*_columns(S, Segment)).where(S.c.meeting_id == canonical)
        return canonical, statement, enrich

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
        with self._snapshot() as conn:
            canonical, statement, enrich = self._segment_query(conn, meeting_id, include_remote)
            if start_s is not None:
                statement = statement.where(S.c.start_s >= start_s)
            if end_s is not None:
                statement = statement.where(S.c.start_s < end_s)
            return self._page(
                statement,
                Segment,
                # Parent visibility is already checked. Keep both legacy cursor scopes.
                scope=["segments", canonical, start_s, end_s, False],
                compatible_scopes=(["segments", canonical, start_s, end_s, True],),
                keys=["start_s", "id"],
                descending=[False, False],
                limit=limit,
                cursor=cursor,
                transform=enrich,
                connection=conn,
            )

    def segment(self, meeting_id, segment_id, *, include_remote=False):
        with self._snapshot() as conn:
            _, statement, enrich = self._segment_query(conn, meeting_id, include_remote)
            row = conn.execute(statement.where(S.c.id == segment_id)).mappings().first()
            if row is None:
                raise NotFound("Record not found.")
            return Segment.model_validate(enrich(row))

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
                ref = format_meeting_ref(row["meeting_number"]) or None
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
        with self._snapshot() as conn:
            rules = {}
            if kind in {"all", "meeting"}:
                rules = load_correction_rules(conn, *_filters(M, M.c.started_at, **filters))
            with corrected_segment_sql(conn, rules) as changed:
                return self._search(conn, rules, changed, q, kind, limit, cursor, filters)

    def _search(self, conn, rules, changed, q, kind, limit, cursor, filters):
        matched_mid = None
        if kind in {"all", "transcription"}:
            t_where = _transcription_match(conn, q)
        if kind in {"all", "meeting"}:
            segment_candidates = candidate_filter(conn, S, q)
            if rules:
                # The trigram index holds the original words. Also check the
                # meetings with active edits for hits only in corrected text.
                segment_candidates = or_(segment_candidates, corrected_meeting_filter(rules))
            if parse_meeting_ref(q) is not None:
                matched_mid = resolve_meeting_id_in_conn(conn, M, q, include_remote=False)
        statements = []
        if kind in {"all", "transcription"}:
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
                    literal(None).label("is_corrected"),
                    literal(None).label("state_seq"),
                    literal(None).label("start_s"),
                    literal(None).label("end_s"),
                    H.c.origin_device_id,
                    search_time(H.c.timestamp).label("sort_time"),
                ).where(
                    t_where,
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
                    literal(None).label("is_corrected"),
                    literal(None).label("state_seq"),
                    literal(None).label("start_s"),
                    literal(None).label("end_s"),
                    M.c.origin_device_id,
                    search_time(M.c.started_at).label("sort_time"),
                ).where(or_(*m_where), *_filters(M, M.c.started_at, **filters))
            )
            corrected_match = _match(changed, q)
            statements.append(
                select(
                    literal("segment").label("kind"),
                    S.c.id,
                    S.c.meeting_id,
                    M.c.title,
                    M.c.started_at.label("timestamp"),
                    case(
                        (corrected_match, _excerpt(changed, q)),
                        else_=_excerpt(S.c.text, q),
                    ).label("excerpt"),
                    case(
                        (corrected_match, literal("corrected_text")), else_=literal("text")
                    ).label("matched_field"),
                    changed.is_not(None).label("is_corrected"),
                    M.c.state_seq,
                    S.c.start_s,
                    S.c.end_s,
                    M.c.origin_device_id,
                    search_time(M.c.started_at).label("sort_time"),
                )
                .select_from(S.join(M))
                .where(
                    segment_candidates,
                    or_(_match(S.c.text, q), corrected_match),
                    *_filters(M, M.c.started_at, **filters),
                )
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
                for mr in m_rows:
                    if mr.get("origin_device_id") is None:
                        m_refs[mr["id"]] = format_meeting_ref(mr.get("meeting_number")) or None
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
            statements,
            SearchHit,
            scope=["search", q, kind, filters],
            keys=["sort_time", "kind", "id"],
            descending=[True, False, False],
            limit=limit,
            cursor=cursor,
            enrich_rows=enrich_search_rows,
            connection=conn,
            transform=with_resource,
        )
