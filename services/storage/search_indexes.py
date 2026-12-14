"""Optional SQLite indexes for literal history search.

Only the app's database manager installs/repairs these. Agent readers also
work on older copies and SQLite builds without the FTS5 trigram tokenizer.
"""

import logging

from sqlalchemy import case, func, literal_column, text, true
from sqlalchemy.exc import OperationalError

logger = logging.getLogger(__name__)

# These are the only fields searched by the history API. Meeting titles are
# already searched once per session, not once per segment.
TRANSCRIPTION_SEARCH_FIELDS = ("text", "raw_text", "title", "source_name")
_FIELDS = {
    "transcription_history": TRANSCRIPTION_SEARCH_FIELDS,
    "meeting_segments": ("text",),
}

# Bound preflight work to roughly five maximum-size pages before switching
# to a newest-first walk.
_MAX_CANDIDATES = 512


def search_time(column):
    """UTC sort key, including legacy naive dates. Keep identical to index DDL."""
    # SQLite will reject a write to a date expression index if the timestamp
    # is the special non-deterministic 'now'. Treat this legacy placeholder
    # like other invalid dates, including a possible embedded NUL suffix.
    prefix = func.lower(func.substr(column, literal_column("1"), literal_column("3")))
    stamp = case((prefix != literal_column("'now'"), column))
    return func.coalesce(func.julianday(stamp), literal_column("0.0"))


def _ready(conn, name):
    return (
        conn.exec_driver_sql(
            "SELECT count(*) FROM sqlite_master WHERE name IN (?, ?, ?, ?)",
            (name, name + "_ai", name + "_ad", name + "_au"),
        ).scalar_one()
        == 4
    )


def _ensure_trigrams(conn, table, columns):
    fields = ", ".join(columns)
    name = table + "_trigrams"
    if _ready(conn, name):
        # Open the virtual table to detect a downgrade to a build without
        # the tokenizer. In that case the triggers would break normal writes.
        conn.exec_driver_sql(f"SELECT rowid FROM {name} LIMIT 0")
        return
    # A SQLite savepoint makes DDL and backfill atomic even under sqlite3's
    # legacy transaction handling. No second copy of transcript text is stored.
    with conn.begin_nested():
        conn.exec_driver_sql(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {name} USING fts5("
            f"{fields}, content='{table}', content_rowid='rowid', "
            "tokenize='trigram', detail=none, columnsize=0)"
        )
        old = ", ".join("old." + field for field in columns)
        new = ", ".join("new." + field for field in columns)
        delete = (
            f"INSERT INTO {name}({name}, rowid, {fields}) "
            f"VALUES ('delete', old.rowid, {old});"
        )
        insert = f"INSERT INTO {name}(rowid, {fields}) VALUES (new.rowid, {new});"
        for suffix, event, action in (
            ("ai", "INSERT", insert),
            ("ad", "DELETE", delete),
            ("au", "UPDATE OF " + fields, delete + insert),
        ):
            conn.exec_driver_sql(
                f"CREATE TRIGGER IF NOT EXISTS {name}_{suffix} "
                f"AFTER {event} ON {table} BEGIN {action} END"
            )
        conn.exec_driver_sql(f"INSERT INTO {name}({name}) VALUES ('rebuild')")


def ensure_search_indexes(engine):
    with engine.begin() as conn:
        for table, stamp in (
            ("transcription_history", "timestamp"),
            ("meeting_sessions", "started_at"),
        ):
            try:
                conn.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS idx_{table}_search ON {table} ("
                    f"origin_device_id, {search_time(literal_column(stamp))} DESC, id)"
                )
            except OperationalError:
                logger.warning("Could not index %s by date", table, exc_info=True)
        for table, fields in _FIELDS.items():
            try:
                _ensure_trigrams(conn, table, fields)
            except OperationalError:
                # A later compatible startup rebuilds an incomplete index.
                for suffix in ("ai", "ad", "au"):
                    conn.exec_driver_sql(
                        f"DROP TRIGGER IF EXISTS {table}_trigrams_{suffix}"
                    )
                logger.warning(
                    "Could not initialize %s substring index", table, exc_info=True
                )


def candidate_filter(conn, table, query):
    """Use rare trigrams to narrow the scan. Always recheck the exact substring."""
    if len(query) < 3 or "\0" in query:
        return true()
    name = table.name + "_trigrams"
    if not _ready(conn, name):
        return true()
    # detail=none stores no positions. A match must contain both tokens;
    # checking more than two would add posting-list work for long queries.
    tokens = dict.fromkeys((query[:3], query[-3:]))
    pattern = " ".join('"' + token.replace('"', '""') + '"' for token in tokens)
    try:
        # For frequent hits it's faster to walk the date index and stop at the
        # page limit than materialize and sort a long list of candidate rowids.
        if conn.exec_driver_sql(
            f"SELECT 1 FROM {name} WHERE {name} MATCH ? LIMIT 1 OFFSET ?",
            (pattern, _MAX_CANDIDATES),
        ).first():
            return true()
    except OperationalError:
        # A database copied from a newer build may have an unsupported tokenizer.
        return true()
    return literal_column(table.name + ".rowid").in_(
        text(f"SELECT rowid FROM {name} WHERE {name} MATCH :pattern").bindparams(
            pattern=pattern
        )
    )
