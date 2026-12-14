"""SQLite persistence and schema migrations."""
import json
import logging
import os
import threading
from contextlib import contextmanager
from typing import List, Optional, Tuple

from sqlalchemy import and_, create_engine, event, func, inspect, or_, select, text
from sqlalchemy.orm import scoped_session, sessionmaker

from config import config
from services.storage.history_refs import (
    AUTO_NUMBERED_PREFIXES,
    assign_transcription_numbers,
    parse_transcription_ref,
    transcription_ref_prefix,
)
from services.storage.models import (
    FAILED_RECORDING_KIND, HISTORY_CONTEXT_COLUMNS, LOCAL_HISTORY_REF_INDEX,
    LOCAL_MEETING_REF_INDEX, LOCAL_RETRY_INDEX, Base, RecordAnnotation, ReferenceCounter, SchemaVersion,
    TranscriptionHistory, history_context,
)
from services.storage.search_indexes import ensure_search_indexes

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 24


def _table_exists(conn, table: str) -> bool:
    row = conn.execute(
        text(
            "SELECT 1 FROM sqlite_master "
            f"WHERE type='table' AND name='{table}'"
        )
    ).fetchone()
    return bool(row)


def _table_columns(conn, table: str) -> set:
    """Column names of ``table``; empty when the table does not exist."""
    return {row[1] for row in conn.execute(
        text(f"PRAGMA table_info({table})")
    ).fetchall()}


def _add_text_columns(conn, table: str, columns, existing: set) -> None:
    for column in columns:
        if column not in existing:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} TEXT"))


def _add_text_columns_if_table_exists(conn, table: str, columns) -> None:
    if _table_exists(conn, table):
        _add_text_columns(conn, table, columns, _table_columns(conn, table))


def _add_text_columns_if_columns_found(conn, table: str, columns) -> None:
    existing = _table_columns(conn, table)
    if existing:
        _add_text_columns(conn, table, columns, existing)


def _migrate_to_v6(conn) -> None:
    try:
        conn.execute(text("DROP INDEX IF EXISTS idx_insights_unique"))
        conn.execute(text("DROP INDEX IF EXISTS idx_insights_meeting_id"))
        conn.execute(text("DROP TABLE IF EXISTS meeting_insights"))
        logger.info("Migration v5->v6: Removed meeting_insights table")
    except Exception as e:
        logger.error(f"Migration v5->v6 failed: {e}")
        raise


def _migrate_to_v7(conn) -> None:
    try:
        conn.execute(text("DROP INDEX IF EXISTS idx_chunks_meeting_id"))
        conn.execute(text("DROP INDEX IF EXISTS idx_meetings_start_time"))
        conn.execute(text("DROP INDEX IF EXISTS idx_insights_unique"))
        conn.execute(text("DROP INDEX IF EXISTS idx_insights_meeting_id"))
        conn.execute(text("DROP TABLE IF EXISTS meeting_insights"))
        conn.execute(text("DROP TABLE IF EXISTS meeting_chunks"))
        conn.execute(text("DROP TABLE IF EXISTS meetings"))
        logger.info("Migration v6->v7: Removed meeting mode tables")
    except Exception as e:
        logger.error(f"Migration v6->v7 failed: {e}")
        raise


def _migrate_to_v8(conn) -> None:
    try:
        _add_text_columns_if_table_exists(conn, "transcription_history", ("raw_text",))
        logger.info("Migration v7->v8: Added raw_text to transcription_history")
    except Exception as e:
        logger.error(f"Migration v7->v8 failed: {e}")
        raise


def _migrate_to_v9(conn) -> None:
    try:
        _add_text_columns_if_table_exists(
            conn, "transcription_history", ("cleanup_provider", "cleanup_model"),
        )
        logger.info(
            "Migration v8->v9: Added cleanup_provider/cleanup_model "
            "to transcription_history"
        )
    except Exception as e:
        logger.error(f"Migration v8->v9 failed: {e}")
        raise


def _migrate_to_v10(conn) -> None:
    # Meeting Mode tables (meeting_sessions, meeting_audio_chunks,
    # meeting_segments, meeting_participants, meeting_state_items,
    # meeting_questions, meeting_events) are new in v10 and created by
    # Base.metadata.create_all after migrations run; the FTS index is
    # created by _ensure_meeting_fts. Nothing to transform here.
    logger.info("Migration v9->v10: Meeting Mode tables added via create_all")


def _migrate_to_v11(conn) -> None:
    try:
        _add_text_columns_if_table_exists(conn, "meeting_sessions", ("agent_endpoint_json",))
        logger.info(
            "Migration v10->v11: Added agent_endpoint_json "
            "to meeting_sessions"
        )
    except Exception as e:
        logger.error("Migration v10->v11 failed: %s", e)
        raise


def _migrate_to_v12(conn) -> None:
    try:
        _add_text_columns_if_table_exists(conn, "transcription_history", ("source_name",))
        logger.info(
            "Migration v11->v12: Added source_name to transcription_history"
        )
    except Exception as e:
        logger.error("Migration v11->v12 failed: %s", e)
        raise


def _migrate_to_v13(conn) -> None:
    _add_text_columns_if_columns_found(conn, "meeting_sessions", ("asr_remote_json",))


def _migrate_to_v14(conn) -> None:
    # Records a paired computer stored here (services/remote_records);
    # record_sync itself is new and made by create_all.
    for table in ("transcription_history", "meeting_sessions"):
        _add_text_columns_if_columns_found(
            conn, table, ("origin_device_id", "origin_device_name"),
        )


def _migrate_to_v15(conn) -> None:
    _add_text_columns_if_columns_found(conn, "transcription_history", ("title",))


def _migrate_to_v17(conn) -> None:
    # Per-entry context; dictation_stats is new and made by create_all.
    _add_text_columns_if_columns_found(conn, "transcription_history", HISTORY_CONTEXT_COLUMNS)


def _migrate_to_v18(conn) -> None:
    # What Stats count beyond dictated words: action targets, snippets,
    # dictionary corrections and walkthrough screenshots.
    existing = _table_columns(conn, "dictation_stats")
    if not existing:
        return
    _add_text_columns(conn, "dictation_stats", ("target",), existing)
    for column in ("snippets", "snippet_words", "corrections", "shots"):
        if column not in existing:
            conn.execute(text(
                f"ALTER TABLE dictation_stats ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0"
            ))


def _migrate_to_v19(conn) -> None:
    # record_annotations is new in v19 and created by Base.metadata.create_all.
    logger.info("Migration v18->v19: Record annotations table added via create_all")


def _migrate_to_v20(conn) -> None:
    """Add indexes for hot query columns and ON DELETE CASCADE foreign keys."""
    indexes = (
        ("dictation_stats", "idx_dictation_stats_entry_id", "entry_id"),
        ("transcription_history", "idx_history_audio_file", "audio_file"),
        ("transcription_history", "idx_history_origin_timestamp", "origin_device_id, timestamp"),
        ("meeting_participants", "idx_mparticipants_meeting", "meeting_id"),
        ("meeting_questions", "idx_mquestions_meeting", "meeting_id"),
    )
    for table, index_name, columns in indexes:
        if _table_exists(conn, table):
            conn.execute(text(
                f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} ({columns})"
            ))
    logger.info("Migration v19->v20: Added indexes for history, stats, and meeting tables")


def _migrate_to_v21(conn) -> None:
    """Add stable monotonic ``meeting_number`` (M-001) to local meeting_sessions."""
    if not _table_exists(conn, "meeting_sessions"):
        return
    existing = _table_columns(conn, "meeting_sessions")
    if "meeting_number" not in existing:
        conn.execute(text("ALTER TABLE meeting_sessions ADD COLUMN meeting_number INTEGER"))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_msessions_number ON meeting_sessions (meeting_number)"
    ))
    max_num = conn.execute(text(
        "SELECT COALESCE(MAX(meeting_number), 0) FROM meeting_sessions WHERE origin_device_id IS NULL"
    )).scalar() or 0
    rows = conn.execute(text(
        "SELECT id FROM meeting_sessions "
        "WHERE origin_device_id IS NULL AND meeting_number IS NULL "
        "ORDER BY COALESCE(julianday(started_at), 0.0) ASC, id ASC"
    )).fetchall()
    next_num = int(max_num) + 1
    for (mid,) in rows:
        conn.execute(
            text("UPDATE meeting_sessions SET meeting_number = :num WHERE id = :id"),
            {"num": next_num, "id": mid},
        )
        next_num += 1
    logger.info("Migration v20->v21: Added and backfilled meeting_sessions.meeting_number")


def _migrate_to_v22(conn) -> None:
    """Add stable monotonic ``ref_prefix`` / ``record_number`` (R-001, U-001) to local history."""
    if not _table_exists(conn, "transcription_history"):
        return
    existing = _table_columns(conn, "transcription_history")
    if "ref_prefix" not in existing:
        conn.execute(text("ALTER TABLE transcription_history ADD COLUMN ref_prefix TEXT"))
    if "record_number" not in existing:
        conn.execute(text("ALTER TABLE transcription_history ADD COLUMN record_number INTEGER"))
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS idx_history_ref "
        "ON transcription_history (ref_prefix, record_number)"
    ))

    next_by_prefix = {}
    for prefix in AUTO_NUMBERED_PREFIXES:
        max_num = conn.execute(
            text(
                "SELECT COALESCE(MAX(record_number), 0) FROM transcription_history "
                "WHERE origin_device_id IS NULL AND ref_prefix = :prefix"
            ),
            {"prefix": prefix},
        ).scalar() or 0
        next_by_prefix[prefix] = int(max_num) + 1

    has_entry_kind = "entry_kind" in existing
    has_source_name = "source_name" in existing
    select_cols = [
        "id",
        "source_name" if has_source_name else "NULL AS source_name",
        "entry_kind" if has_entry_kind else "NULL AS entry_kind",
    ]
    rows = conn.execute(text(
        f"SELECT {', '.join(select_cols)} FROM transcription_history "
        "WHERE origin_device_id IS NULL AND record_number IS NULL "
        "ORDER BY COALESCE(julianday(timestamp), 0.0) ASC, id ASC"
    )).fetchall()

    for row_id, source_name, entry_kind in rows:
        prefix = transcription_ref_prefix(source_name, entry_kind)
        if prefix not in AUTO_NUMBERED_PREFIXES:
            continue
        num = next_by_prefix[prefix]
        conn.execute(
            text(
                "UPDATE transcription_history "
                "SET ref_prefix = :prefix, record_number = :num "
                "WHERE id = :id"
            ),
            {"prefix": prefix, "num": num, "id": row_id},
        )
        next_by_prefix[prefix] = num + 1

    logger.info("Migration v21->v22: Added and backfilled transcription_history refs (R-001, U-001)")


def _migrate_to_v23(conn) -> None:
    # host_stats is new in v23 and created by Base.metadata.create_all.
    if _table_exists(conn, "host_stats"):
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_host_stats_timestamp ON host_stats (timestamp)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_host_stats_source_key ON host_stats (source_key)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS idx_host_stats_device ON host_stats (device_id)"
        ))
    logger.info("Migration v22->v23: Host stats table added via create_all")


def _migrate_to_v24(conn) -> None:
    """Preserve local references and repair duplicates before enforcing uniqueness."""
    from meeting.refs import assign_meeting_numbers

    ReferenceCounter.__table__.create(conn, checkfirst=True)
    # A downgrade or retry must never lower an existing high-water mark.
    last = dict(conn.execute(text("SELECT prefix, last_number FROM reference_counters")).all())
    columns = _table_columns(conn, "transcription_history")
    if columns:
        if "retry_kept" not in columns:
            conn.execute(text("ALTER TABLE transcription_history ADD COLUMN retry_kept INTEGER"))
        LOCAL_RETRY_INDEX.create(conn, checkfirst=True)
        rows = conn.execute(text(
            "SELECT id, timestamp, source_name, entry_kind, ref_prefix, record_number "
            "FROM transcription_history WHERE origin_device_id IS NULL"
        )).mappings().all()
        for row in rows:
            prefix = str(row["ref_prefix"] or "").strip().upper()
            if prefix in AUTO_NUMBERED_PREFIXES and type(row["record_number"]) is int:
                last[prefix] = max(last.get(prefix, 0), row["record_number"])
        assigned = assign_transcription_numbers(rows, reserved_through=last)
        for row in rows:
            pair = assigned.get(row["id"])
            if pair is None or pair == (row["ref_prefix"], row["record_number"]):
                continue
            prefix, number = pair
            conn.execute(text(
                "UPDATE transcription_history SET ref_prefix=:prefix, record_number=:n WHERE id=:id"
            ), {"prefix": prefix, "n": number, "id": row["id"]})
            last[prefix] = max(last.get(prefix, 0), number)
        LOCAL_HISTORY_REF_INDEX.create(conn, checkfirst=True)

    if _table_exists(conn, "meeting_sessions"):
        rows = conn.execute(text(
            "SELECT id, started_at, meeting_number FROM meeting_sessions WHERE origin_device_id IS NULL"
        )).mappings().all()
        for row in rows:
            if type(row["meeting_number"]) is int:
                last["M"] = max(last.get("M", 0), row["meeting_number"])
        numbers = assign_meeting_numbers(rows, reserved_through=last.get("M", 0))
        for row in rows:
            number = numbers.get(row["id"])
            if number is None or number == row["meeting_number"]:
                continue
            conn.execute(text(
                "UPDATE meeting_sessions SET meeting_number=:n WHERE id=:id"
            ), {"n": number, "id": row["id"]})
            last["M"] = max(last.get("M", 0), number)
        LOCAL_MEETING_REF_INDEX.create(conn, checkfirst=True)

    for prefix, number in last.items():
        conn.execute(text(
            "INSERT INTO reference_counters(prefix, last_number) VALUES (:prefix, :n) "
            "ON CONFLICT(prefix) DO UPDATE SET last_number = MAX(last_number, excluded.last_number)"
        ), {"prefix": prefix, "n": number})


# (schema version a step brings the database to, step). A step runs when the
# database is older than its version; steps run in this order. v16 needed none.
_MIGRATIONS = (
    (6, _migrate_to_v6),
    (7, _migrate_to_v7),
    (8, _migrate_to_v8),
    (9, _migrate_to_v9),
    (10, _migrate_to_v10),
    (11, _migrate_to_v11),
    (12, _migrate_to_v12),
    (13, _migrate_to_v13),
    (14, _migrate_to_v14),
    (15, _migrate_to_v15),
    (17, _migrate_to_v17),
    (18, _migrate_to_v18),
    (19, _migrate_to_v19),
    (20, _migrate_to_v20),
    (21, _migrate_to_v21),
    (22, _migrate_to_v22),
    (23, _migrate_to_v23),
    (24, _migrate_to_v24),
)


class DatabaseManager:
    """Manages SQLite database for transcription history storage."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or getattr(config, 'DATABASE_FILE', 'openwhisper.db')

        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False, "timeout": 30},
            pool_pre_ping=True,
        )

        # Enable foreign keys for every raw SQLite connection. WAL journaling
        # is required by Meeting Mode: capture-thread writes, web-server reads,
        # and Qt reads run concurrently, and DELETE-mode journaling produces
        # "database is locked" errors under that load.
        @event.listens_for(self.engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

        self._session_factory = sessionmaker(
            bind=self.engine, expire_on_commit=False,
        )
        self.Session = scoped_session(self._session_factory)

        self._init_database()
        self._migrate_from_json()

        logger.info(f"DatabaseManager initialized: {self.db_path}")

    @contextmanager
    def get_session(self):
        """Yield a thread-scoped session with auto commit/rollback."""
        session = self.Session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            self.Session.remove()

    def _init_database(self) -> None:
        # For existing databases, run migrations BEFORE create_all so that
        # ALTER TABLE statements can add columns that models expect.
        self._maybe_run_migrations()

        Base.metadata.create_all(self.engine)
        self._drop_removed_meeting_tables()
        self._ensure_meeting_fts()
        self._ensure_meeting_delivery()
        ensure_search_indexes(self.engine)

        with self.get_session() as session:
            version_row = session.get(SchemaVersion, SCHEMA_VERSION)
            if not version_row:
                session.query(SchemaVersion).delete()
                session.add(SchemaVersion(version=SCHEMA_VERSION))

        logger.info("Database schema initialized")

    def _ensure_meeting_delivery(self) -> None:
        """Track commit order for transcript delivery, including existing rows.

        Segment start times can arrive out of order when one ASR channel lags.
        SQLite AUTOINCREMENT keeps this cursor monotonic even after a segment
        is deleted; updates to an existing segment don't create another event.
        """
        with self.engine.begin() as conn:
            conn.execute(text("""
                CREATE TRIGGER IF NOT EXISTS meeting_segments_delivery_ai
                AFTER INSERT ON meeting_segments BEGIN
                    INSERT INTO meeting_segment_delivery(segment_id, meeting_id)
                    VALUES (new.id, new.meeting_id);
                END
            """))
            missing_count = conn.execute(text("""
                SELECT (SELECT count(*) FROM meeting_segments)
                     - (SELECT count(*) FROM meeting_segment_delivery)
            """)).scalar()
            if missing_count:
                # Existing databases need one deterministic backfill. Normal
                # startups avoid scanning or attempting an insert for every
                # segment; ignored inserts can consume AUTOINCREMENT values.
                conn.execute(text("""
                    INSERT INTO meeting_segment_delivery(segment_id, meeting_id)
                    SELECT s.id, s.meeting_id FROM meeting_segments AS s
                    WHERE NOT EXISTS (
                        SELECT 1 FROM meeting_segment_delivery AS d
                        WHERE d.segment_id = s.id
                    )
                    ORDER BY s.rowid
                """))

    def _drop_removed_meeting_tables(self) -> None:
        """Drop meeting-mode tables that may exist from older app versions.

        Safe to remove once schema v9 ships and all users have migrated past v8.
        Track removal target: 2026-12-01.
        """
        with self.engine.begin() as conn:
            conn.execute(text("DROP INDEX IF EXISTS idx_chunks_meeting_id"))
            conn.execute(text("DROP INDEX IF EXISTS idx_meetings_start_time"))
            conn.execute(text("DROP INDEX IF EXISTS idx_insights_unique"))
            conn.execute(text("DROP INDEX IF EXISTS idx_insights_meeting_id"))
            conn.execute(text("DROP TABLE IF EXISTS meeting_insights"))
            conn.execute(text("DROP TABLE IF EXISTS meeting_chunks"))
            conn.execute(text("DROP TABLE IF EXISTS meetings"))

    def _ensure_meeting_fts(self) -> None:
        """Create the meeting-transcript FTS5 table and its sync triggers.

        FTS virtual tables cannot be expressed as ORM models, so this runs as
        raw SQL after ``create_all`` on both fresh and migrated databases.
        """
        statements = [
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS meeting_segments_fts USING fts5(
                text, content='meeting_segments', content_rowid='rowid'
            )
            """,
            """
            CREATE TRIGGER IF NOT EXISTS meeting_segments_fts_ai
            AFTER INSERT ON meeting_segments BEGIN
                INSERT INTO meeting_segments_fts(rowid, text)
                VALUES (new.rowid, new.text);
            END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS meeting_segments_fts_ad
            AFTER DELETE ON meeting_segments BEGIN
                INSERT INTO meeting_segments_fts(meeting_segments_fts, rowid, text)
                VALUES ('delete', old.rowid, old.text);
            END
            """,
            """
            CREATE TRIGGER IF NOT EXISTS meeting_segments_fts_au
            AFTER UPDATE OF text ON meeting_segments BEGIN
                INSERT INTO meeting_segments_fts(meeting_segments_fts, rowid, text)
                VALUES ('delete', old.rowid, old.text);
                INSERT INTO meeting_segments_fts(rowid, text)
                VALUES (new.rowid, new.text);
            END
            """,
        ]
        try:
            with self.engine.begin() as conn:
                for statement in statements:
                    conn.execute(text(statement))
        except Exception as e:
            # FTS5 is compiled into every mainstream SQLite build; if it is
            # missing, meeting search degrades but nothing else breaks.
            logger.warning(f"Could not initialize meeting FTS index: {e}", exc_info=True)

    def _maybe_run_migrations(self) -> None:
        insp = inspect(self.engine)
        if not insp.has_table('schema_version'):
            return

        with self.engine.connect() as conn:
            row = conn.execute(text("SELECT version FROM schema_version LIMIT 1")).fetchone()
            if row is None:
                return
            current_version = row[0]
            if current_version < SCHEMA_VERSION:
                # Serialize schema changes and counter seeding with record writes.
                # Another instance may have completed the migration while we waited.
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                current_version = conn.execute(text("SELECT version FROM schema_version LIMIT 1")).scalar()
                if current_version is not None and current_version < SCHEMA_VERSION:
                    self._run_migrations(conn, current_version)

            conn.commit()

    def _run_migrations(self, conn, from_version: int) -> None:
        logger.info(f"Running database migrations from v{from_version} to v{SCHEMA_VERSION}")

        for version, migrate in _MIGRATIONS:
            if from_version < version:
                migrate(conn)

        conn.execute(text("UPDATE schema_version SET version = :v"), {"v": SCHEMA_VERSION})
        logger.info(f"Database migrated to schema version {SCHEMA_VERSION}")

    def _migrate_from_json(self) -> None:
        """Migrate existing JSON data to SQLite on first run."""
        history_file = getattr(config, 'HISTORY_FILE', 'transcription_history.json')
        with self.get_session() as session:
            history_count = session.query(func.count(TranscriptionHistory.id)).scalar()

        if os.path.exists(history_file) and history_count == 0:
            self._migrate_history_from_json(history_file)

    def _migrate_history_from_json(self, json_path: str) -> None:
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            entries = data.get('entries', [])
            if not entries:
                logger.info("No history entries to migrate")
                return

            with self.get_session() as session:
                for entry in entries:
                    obj = TranscriptionHistory(
                        id=entry.get('id'),
                        text=entry.get('text', ''),
                        timestamp=entry.get('timestamp', ''),
                        model=entry.get('model', ''),
                        audio_file=entry.get('audio_file'),
                        transcription_time=entry.get('transcription_time'),
                        audio_duration=entry.get('audio_duration'),
                        file_size=entry.get('file_size'),
                    )
                    session.merge(obj)

            backup_path = json_path + '.bak'
            os.rename(json_path, backup_path)
            logger.info(f"Migrated {len(entries)} history entries from JSON. Backup: {backup_path}")
        except Exception as e:
            logger.error(f"Failed to migrate history from JSON: {e}", exc_info=True)

    def add_history_entry(
        self,
        entry_id: str,
        text: str,
        timestamp: str,
        model: str,
        audio_file: Optional[str] = None,
        transcription_time: Optional[float] = None,
        audio_duration: Optional[float] = None,
        file_size: Optional[int] = None,
        raw_text: Optional[str] = None,
        cleanup_provider: Optional[str] = None,
        cleanup_model: Optional[str] = None,
        source_name: Optional[str] = None,
        ref_prefix: Optional[str] = None,
        record_number: Optional[int] = None,
        **context: Optional[str],
    ) -> Tuple[Optional[str], Optional[int]]:
        """Insert an entry; ``context`` sets any of HISTORY_CONTEXT_COLUMNS."""
        ctx = history_context(context)
        with self.get_session() as session:
            entry = TranscriptionHistory(
                id=entry_id, text=text, raw_text=raw_text,
                timestamp=timestamp, model=model,
                audio_file=audio_file, transcription_time=transcription_time,
                audio_duration=audio_duration, file_size=file_size,
                cleanup_provider=cleanup_provider, cleanup_model=cleanup_model,
                source_name=source_name,
                ref_prefix=ref_prefix,
                record_number=record_number if type(record_number) is int and record_number >= 1 else None,
                **ctx,
            )
            session.add(entry)
        return entry.ref_prefix, entry.record_number

    @staticmethod
    def _origin_filter(q, origin):
        """``origin``: a device id, None for this computer's own, or ... for all."""
        if origin is ...:
            return q
        if origin is None:
            return q.filter(TranscriptionHistory.origin_device_id.is_(None))
        return q.filter(TranscriptionHistory.origin_device_id == origin)

    def get_history_entries(self, limit: Optional[int] = None, *,
                            origin=...) -> List[TranscriptionHistory]:
        with self.get_session() as session:
            q = self._origin_filter(session.query(TranscriptionHistory), origin).order_by(
                TranscriptionHistory.timestamp.desc()
            )
            if limit:
                q = q.limit(limit)
            return q.all()

    def search_history_entries(
        self,
        query: str,
        limit: Optional[int] = None,
        *,
        origin=...,
    ) -> List[TranscriptionHistory]:
        """Search transcription text while keeping the returned page bounded."""
        needle = str(query or "").strip()
        if not needle:
            return self.get_history_entries(limit, origin=origin)
        escaped = (
            needle.replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        pattern = f"%{escaped}%"
        parsed_ref = parse_transcription_ref(needle)
        with self.get_session() as session:
            annotated_ids = select(RecordAnnotation.record_id).where(
                RecordAnnotation.record_kind == "transcription",
                or_(
                    RecordAnnotation.summary.ilike(pattern, escape="\\"),
                    RecordAnnotation.notes.ilike(pattern, escape="\\"),
                    RecordAnnotation.tags_json.ilike(pattern, escape="\\"),
                ),
            )
            formatted_ref_expr = (
                TranscriptionHistory.ref_prefix
                + "-"
                + func.printf("%03d", TranscriptionHistory.record_number)
            )
            clauses = [
                TranscriptionHistory.text.ilike(pattern, escape="\\"),
                TranscriptionHistory.raw_text.ilike(pattern, escape="\\"),
                TranscriptionHistory.timestamp.ilike(pattern, escape="\\"),
                TranscriptionHistory.source_name.ilike(pattern, escape="\\"),
                TranscriptionHistory.title.ilike(pattern, escape="\\"),
                TranscriptionHistory.origin_device_name.ilike(pattern, escape="\\"),
                TranscriptionHistory.app_name.ilike(pattern, escape="\\"),
                TranscriptionHistory.id.in_(annotated_ids),
                and_(
                    TranscriptionHistory.origin_device_id.is_(None),
                    TranscriptionHistory.ref_prefix.is_not(None),
                    TranscriptionHistory.record_number.is_not(None),
                    formatted_ref_expr.ilike(pattern, escape="\\"),
                ),
            ]
            if parsed_ref is not None:
                prefix, num = parsed_ref
                clauses.append(
                    and_(
                        TranscriptionHistory.origin_device_id.is_(None),
                        TranscriptionHistory.ref_prefix == prefix,
                        TranscriptionHistory.record_number == num,
                    )
                )
            q = self._origin_filter(session.query(TranscriptionHistory), origin).filter(
                or_(*clauses)
            ).order_by(TranscriptionHistory.timestamp.desc())
            if limit:
                q = q.limit(limit)
            return q.all()

    def get_history_entries_between(self, start: str, end: str) -> List[TranscriptionHistory]:
        """Entries whose stored timestamp sorts in ``[start, end)``, oldest first.

        Stored timestamps mix aware UTC values with legacy naive local ones,
        so callers pass bounds a day wider than they need and bucket by local
        time themselves (see services/history_calendar).
        """
        with self.get_session() as session:
            return session.query(TranscriptionHistory).filter(
                TranscriptionHistory.timestamp >= start,
                TranscriptionHistory.timestamp < end,
            ).order_by(TranscriptionHistory.timestamp).all()

    def history_calendar_rows(self) -> List[tuple]:
        """``(id, timestamp, source_name, origin_device_name, audio_duration, entry_kind)``.

        One per entry, but none of its text: what the History calendar needs
        to place each one on its day.
        """
        with self.get_session() as session:
            return [tuple(row) for row in session.query(
                TranscriptionHistory.id,
                TranscriptionHistory.timestamp,
                TranscriptionHistory.source_name,
                TranscriptionHistory.origin_device_name,
                TranscriptionHistory.audio_duration,
                TranscriptionHistory.entry_kind,
            ).all()]

    def get_history_entry_by_id(self, entry_id: str) -> Optional[TranscriptionHistory]:
        with self.get_session() as session:
            return session.get(TranscriptionHistory, entry_id)

    def get_failed_recording(self, audio_file: str) -> Optional[TranscriptionHistory]:
        with self.get_session() as session:
            return session.query(TranscriptionHistory).filter_by(
                audio_file=audio_file, origin_device_id=None, entry_kind=FAILED_RECORDING_KIND,
            ).first()

    def failed_recordings(self) -> List[TranscriptionHistory]:
        with self.get_session() as session:
            return session.query(TranscriptionHistory).filter_by(
                origin_device_id=None, entry_kind=FAILED_RECORDING_KIND, retry_kept=None,
            ).order_by(TranscriptionHistory.timestamp.desc(), TranscriptionHistory.id).all()

    def protected_recording_files(self) -> List[str]:
        """Include kept failures even though they are outside the retry queue."""
        with self.get_session() as session:
            return [name for (name,) in session.query(TranscriptionHistory.audio_file).filter_by(
                origin_device_id=None, entry_kind=FAILED_RECORDING_KIND,
            ).filter(TranscriptionHistory.audio_file.isnot(None))]

    def keep_failed_recording(self, entry_id: str) -> bool:
        with self.get_session() as session:
            return bool(session.query(TranscriptionHistory).filter_by(
                id=entry_id, origin_device_id=None, entry_kind=FAILED_RECORDING_KIND,
            ).update({"retry_kept": 1}))

    def complete_failed_recording(self, entry_id: str, fields: dict) -> Optional[TranscriptionHistory]:
        """Replace a failed result only while its local row still exists."""
        with self.get_session() as session:
            rows = session.query(TranscriptionHistory).filter_by(
                id=entry_id, origin_device_id=None, entry_kind=FAILED_RECORDING_KIND,
            ).update({**fields, "retry_kept": None})
            return session.get(TranscriptionHistory, entry_id) if rows else None

    def delete_history_entry(self, entry_id: str) -> bool:
        with self.get_session() as session:
            entry = session.get(TranscriptionHistory, entry_id)
            if entry:
                session.query(RecordAnnotation).filter_by(
                    record_kind="transcription", record_id=entry_id
                ).delete(synchronize_session=False)
                session.delete(entry)
                return True
            return False

    #: What an edit may change on a saved entry: which version of the text it
    #: shows. Everything else describes how the entry was made.
    EDITABLE_HISTORY_FIELDS = ("text", "cleaned_text")

    def update_history_entry(self, entry_id: str, **fields) -> Optional[TranscriptionHistory]:
        """Change EDITABLE_HISTORY_FIELDS on one entry; the updated entry, or None.

        Raises:
            TypeError: For a field that isn't editable.
        """
        unknown = set(fields) - set(self.EDITABLE_HISTORY_FIELDS)
        if unknown:
            raise TypeError(f"Not editable history fields: {', '.join(sorted(unknown))}")
        if fields.get("text", "") is None:
            raise TypeError("text can't be cleared")
        with self.get_session() as session:
            entry = session.get(TranscriptionHistory, entry_id)
            if entry is None:
                return None
            for name, value in fields.items():
                setattr(entry, name, value)
            return entry

    def put_history_entry(self, entry: TranscriptionHistory) -> None:
        """Insert or replace an entry by id (a record a paired computer stored)."""
        with self.get_session() as session:
            session.merge(entry)

    def history_origin_counts(self) -> dict:
        """``{device_id: entries}`` for entries paired computers stored here."""
        with self.get_session() as session:
            rows = session.query(
                TranscriptionHistory.origin_device_id, func.count(TranscriptionHistory.id)
            ).filter(TranscriptionHistory.origin_device_id.isnot(None)).group_by(
                TranscriptionHistory.origin_device_id
            ).all()
        return {device: count for device, count in rows}

    def rename_history_origin(self, device_id: str, name: str) -> int:
        """Badge the entries a paired computer stored here with its new name."""
        with self.get_session() as session:
            return session.query(TranscriptionHistory).filter(
                TranscriptionHistory.origin_device_id == device_id
            ).update({TranscriptionHistory.origin_device_name: name}, synchronize_session=False)

    def clear_history(self) -> None:
        """Clear this computer's own entries.

        Entries a paired computer stored here are its to manage, from that
        computer or by removing it under Remote engine, so a clear here never
        takes a laptop's only copy.
        """
        with self.get_session() as session:
            local_ids = select(TranscriptionHistory.id).where(
                TranscriptionHistory.origin_device_id.is_(None)
            )
            session.query(RecordAnnotation).filter(
                RecordAnnotation.record_kind == "transcription",
                RecordAnnotation.record_id.in_(local_ids),
            ).delete(synchronize_session=False)
            session.query(TranscriptionHistory).filter(
                TranscriptionHistory.origin_device_id.is_(None)
            ).delete()

    def clear_history_audio_file(self, audio_file: str) -> None:
        """Clear the audio_file reference on history entries matching a filename."""
        with self.get_session() as session:
            session.query(TranscriptionHistory).filter(
                TranscriptionHistory.audio_file == audio_file
            ).update({TranscriptionHistory.audio_file: None})

    def update_history_audio_file(
        self, entry_id: str, audio_file: Optional[str]
    ) -> bool:
        """Update the ``audio_file`` reference for one history entry."""
        with self.get_session() as session:
            entry = session.get(TranscriptionHistory, entry_id)
            if entry is None:
                return False
            entry.audio_file = audio_file
            return True

    def close(self) -> None:
        """Release all connections."""
        self.Session.remove()
        self.engine.dispose()


class _LazyDatabaseManager:
    def __init__(self) -> None:
        self._instance: Optional[DatabaseManager] = None
        self._lock = threading.Lock()

    def _get_instance(self) -> DatabaseManager:
        if self._instance is None:
            with self._lock:
                if self._instance is None:
                    self._instance = DatabaseManager()
        return self._instance

    def ensure_initialized(self) -> None:
        """Construct the manager on this thread before concurrent first use."""
        self._get_instance()

    def __getattr__(self, name: str):
        return getattr(self._get_instance(), name)

    def close(self) -> None:
        with self._lock:
            if self._instance is not None:
                self._instance.close()
                self._instance = None

db = _LazyDatabaseManager()
