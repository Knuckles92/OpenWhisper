"""Meeting keyword search and the lexical candidates for semantic ranking."""

from __future__ import annotations

from sqlalchemy import column, literal_column, select, table, text

from meeting.corrections import Rules, correct_segment_text
from meeting.persist.corrections import corrected_meeting_filter, corrected_segment_sql


def display_hit(row, rules: dict[str, Rules]) -> dict:
    hit = dict(row)
    raw = hit["text"]
    mid = hit["meeting_id"]
    if mid in rules:
        hit["text"] = correct_segment_text(raw, hit["segment_id"], *rules[mid])
    hit["original_text"] = raw
    hit["is_corrected"] = hit["text"] != raw
    return hit


def _index_corrections(conn, rules):
    # Use the same FTS5 tokenizer and snippet logic as the original index.
    # Only changed rows go into this connection-local, single-search index.
    conn.exec_driver_sql("CREATE VIRTUAL TABLE temp.corrected_fts USING fts5(text)")
    index = table("corrected_fts", column("rowid"), column("text"), schema="temp")
    with corrected_segment_sql(conn, rules) as changed:
        segments = select(literal_column("rowid"), changed).where(
            corrected_meeting_filter(rules), changed.is_not(None)
        )
        conn.execute(index.insert().from_select(["rowid", "text"], segments))


def full_text_hits(conn, rules: dict[str, Rules], params: dict, *, ranked=False) -> list[dict]:
    def matches(index, field):
        score = f"bm25({index})" if ranked else "NULL"
        return f"""
            SELECT ms.id AS segment_id, ms.meeting_id, ms.start_s, ms.end_s,
                   ms.text, s.title, s.started_at, s.state_seq,
                   '{field}' AS matched_field,
                   snippet({index}, 0, '[', ']', ' … ', 12) AS snippet,
                   {score} AS score
            FROM {index}
            JOIN meeting_segments ms ON ms.rowid = {index}.rowid
            JOIN meeting_sessions s ON s.id = ms.meeting_id
            WHERE {index} MATCH :q AND (:any = 1 OR s.cloud_enabled = 1)
                  AND s.id != :exclude
        """

    query = matches("meeting_segments_fts", "text")
    order = "started_at DESC, start_s, segment_id"
    if ranked:
        order = "score, " + order
    if not rules:
        rows = conn.execute(text(query + f" ORDER BY {order} LIMIT :limit"), params).mappings()
    else:
        # Roll back the temporary table even on errors, before pooling the connection.
        with conn.begin_nested() as read:
            _index_corrections(conn, rules)
            query += " UNION ALL " + matches("corrected_fts", "corrected_text")
            # Each segment can match at most twice. Prefer its corrected snippet.
            query += f" ORDER BY {order}, matched_field LIMIT :limit * 2"
            rows = conn.execute(text(query), params).mappings().all()
            read.rollback()

    hits = {}
    for row in rows:
        sid = row["segment_id"]
        if sid not in hits or row["matched_field"] == "corrected_text":
            hit = display_hit(row, rules)
            hit.pop("score")
            hits[sid] = hit
    return list(hits.values())[:params["limit"]]
