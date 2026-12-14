"""SQLAlchemy persistence models."""
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean, Float, ForeignKey, Index, Integer, LargeBinary, String, Text,
    UniqueConstraint, event,
)
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column,
)

from services.cleanup.format_utils import format_timestamp
from services.storage.history_refs import (
    AUTO_NUMBERED_PREFIXES, VALID_PREFIXES, allocate_reference, transcription_ref_prefix,
)


class Base(DeclarativeBase):
    pass


class SchemaVersion(Base):
    __tablename__ = 'schema_version'

    version: Mapped[int] = mapped_column(Integer, primary_key=True)


class ReferenceCounter(Base):
    """Local references survive deletion of any or all of their records."""
    __tablename__ = "reference_counters"

    prefix: Mapped[str] = mapped_column(String, primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False)


#: Optional per-entry columns a caller may set when saving a history entry.
#: A new one is added here and as a column below (plus its migration);
#: HistoryManager.add_entry and DatabaseManager.add_history_entry pass them
#: through without listing them.
HISTORY_CONTEXT_COLUMNS = (
    "app_id",
    "app_name",
    "app_category",
    "cleanup_level",
    "entry_kind",
    "cleaned_text",
    "language",
)

FAILED_RECORDING_KIND = "failed_recording"


def history_context(values: dict) -> dict:
    """``values`` restricted to HISTORY_CONTEXT_COLUMNS, without Nones.

    Raises:
        TypeError: For a key that is not a context column.
    """
    unknown = set(values) - set(HISTORY_CONTEXT_COLUMNS)
    if unknown:
        raise TypeError(f"Not history context columns: {', '.join(sorted(unknown))}")
    return {key: value for key, value in values.items() if value is not None}


class TranscriptionHistory(Base):
    """A single transcription history entry (replaces HistoryEntry dataclass)."""
    __tablename__ = 'transcription_history'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    raw_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    timestamp: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    audio_file: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    transcription_time: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    audio_duration: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Set only when post-ASR cleanup ran successfully on this entry.
    cleanup_provider: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cleanup_model: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    source_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # User/agent display title; source_name remains the original filename.
    title: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # The paired computer this entry was stored here for (see
    # services/remote_records); NULL for this computer's own entries.
    origin_device_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    origin_device_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Schema v17 context (see HISTORY_CONTEXT_COLUMNS). The app fields stay
    # on this computer; window titles, sites and captured text are never
    # stored.
    app_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    app_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    app_category: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cleanup_level: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # NULL on legacy rows, whose kind follows from source_name.
    entry_kind: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Local-only. Kept failures remain protected but aren't retried in bulk.
    retry_kept: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # The AI output, kept beside raw_text so "Undo AI edit" never loses it.
    cleaned_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Monotonic local reference per kind (R-001 quick record, U-001 upload,
    # W-001 walkthrough); NULL on remote copies.
    ref_prefix: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    record_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index('idx_history_timestamp', 'timestamp'),
        Index('idx_history_audio_file', 'audio_file'),
        Index('idx_history_origin_timestamp', 'origin_device_id', 'timestamp'),
        Index('idx_history_ref', 'ref_prefix', 'record_number'),
    )

    @classmethod
    def create(
        cls,
        text: str,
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
    ) -> 'TranscriptionHistory':
        """Create a new entry with auto-generated id and UTC timestamp.

        ``context`` sets any of HISTORY_CONTEXT_COLUMNS.
        """
        return cls(
            id=str(uuid.uuid4()),
            text=text,
            raw_text=raw_text,
            timestamp=datetime.now(timezone.utc).isoformat(),
            model=model,
            audio_file=audio_file,
            transcription_time=transcription_time,
            audio_duration=audio_duration,
            file_size=file_size,
            cleanup_provider=cleanup_provider,
            cleanup_model=cleanup_model,
            source_name=source_name,
            ref_prefix=ref_prefix,
            record_number=record_number,
            **history_context(context),
        )

    @property
    def ref(self) -> str:
        """Human-friendly local reference (e.g. ``R-001``, ``U-001``, ``W-001``), or ``''``."""
        if self.origin_device_id is not None:
            return ""
        from services.storage.history_refs import format_transcription_ref

        return format_transcription_ref(self.ref_prefix, self.record_number)

    @property
    def formatted_timestamp(self) -> str:
        return format_timestamp(self.timestamp)

    @property
    def preview_text(self) -> str:
        body = (self.text or "").strip()
        if not body:
            return "Empty transcript"
        max_len = 100
        if len(body) <= max_len:
            return body
        return body[:max_len].rsplit(' ', 1)[0] + "..."


LOCAL_RETRY_INDEX = Index(
    "idx_history_retries", TranscriptionHistory.entry_kind,
    sqlite_where=(
        TranscriptionHistory.origin_device_id.is_(None)
        & (TranscriptionHistory.entry_kind == FAILED_RECORDING_KIND)
    ),
)


LOCAL_HISTORY_REF_INDEX = Index(
    "uq_local_history_ref", TranscriptionHistory.ref_prefix, TranscriptionHistory.record_number,
    unique=True,
    sqlite_where=(
        TranscriptionHistory.origin_device_id.is_(None)
        & TranscriptionHistory.ref_prefix.in_(AUTO_NUMBERED_PREFIXES)
    ),
)


@event.listens_for(TranscriptionHistory, "before_insert")
def _number_transcription(mapper, conn, row: TranscriptionHistory) -> None:
    if row.origin_device_id is not None:
        row.ref_prefix = row.record_number = None
        return
    prefix = (row.ref_prefix or "").strip().upper()
    if prefix not in VALID_PREFIXES:
        prefix = transcription_ref_prefix(row.source_name, row.entry_kind)
    if prefix in AUTO_NUMBERED_PREFIXES:
        row.record_number = allocate_reference(conn.exec_driver_sql, prefix, row.record_number)
    # Walkthrough numbers come from the captures library.
    row.ref_prefix = prefix if row.record_number is not None else None


class DictationStat(Base):
    """One counted dictation, file, walkthrough or meeting for the Stats window.

    Local only, and deliberately not linked to transcription_history by a
    foreign key: stats survive Clear history and moving history to a host.
    """
    __tablename__ = 'dictation_stats'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # The history entry it came from, while that entry exists.
    entry_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # ISO 8601 UTC, like TranscriptionHistory.timestamp.
    timestamp: Mapped[str] = mapped_column(String, nullable=False)
    entry_kind: Mapped[str] = mapped_column(String, nullable=False)
    app_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    app_category: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    cleanup_level: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    spoken_words: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    final_words: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    words_edited: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    audio_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Schema v18. The action the words were sent to; on a marker row, what
    # the marker covers.
    target: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    snippets: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')
    # Words the snippets wrote, beyond their triggers.
    snippet_words: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default='0')
    # Words the dictionary replaced in the speech engine's transcript.
    corrections: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default='0')
    # Screenshots kept in a walkthrough.
    shots: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default='0')

    __table_args__ = (
        Index('idx_dictation_stats_timestamp', 'timestamp'),
        Index('idx_dictation_stats_entry_id', 'entry_id'),
    )


class HostStat(Base):
    """One counted request or backfilled client record served by this host.

    Persisted independently of transcription_history and meeting_sessions so
    host usage survives restarts, stopping sharing, and clients deleting or
    reclaiming their stored records.
    """
    __tablename__ = 'host_stats'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Optional deduplication key for backfilled or committed records
    # (e.g. "history:<id>", "meeting:<id>", "stored:<kind>:<id>").
    source_key: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # ISO 8601 UTC timestamp.
    timestamp: Mapped[str] = mapped_column(String, nullable=False)
    # transcribe | file_decode | text_cleanup | fast_judge | walkthrough |
    # meeting_ai | meeting | agent_ask | record_stored | marker
    kind: Mapped[str] = mapped_column(String, nullable=False)
    device_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    device_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    words: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    audio_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    host_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    engine_label: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    language: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (
        Index('idx_host_stats_timestamp', 'timestamp'),
        Index('idx_host_stats_source_key', 'source_key'),
        Index('idx_host_stats_device', 'device_id'),
    )


# Meeting Mode
#
# Table names are deliberately distinct from the legacy meetings /
# meeting_chunks / meeting_insights tables, which DatabaseManager still drops
# on startup for users migrating from older versions.

class MeetingSession(Base):
    """One meeting: lifecycle, access tokens, and the latest state snapshot."""
    __tablename__ = 'meeting_sessions'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # Monotonic local reference number (rendered as M-001); NULL on remote copies.
    meeting_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    title: Mapped[str] = mapped_column(String, nullable=False, default='')
    # active | paused | ended | failed | needs_recovery
    status: Mapped[str] = mapped_column(String, nullable=False)
    started_at: Mapped[str] = mapped_column(String, nullable=False)
    ended_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    paused_total_s: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    host_token: Mapped[str] = mapped_column(String, nullable=False)
    guest_token: Mapped[str] = mapped_column(String, nullable=False)
    cloud_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    asr_model: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Non-secret paired host/model snapshot. NULL means local speech.
    asr_remote_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    agent_provider: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    agent_model: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Non-secret OpenAI-compatible endpoint snapshot (JSON object).
    agent_endpoint_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    spool_dir: Mapped[str] = mapped_column(String, nullable=False)
    # Latest full MeetingState snapshot for fast reload / history view.
    state_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    state_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Crash detection: pid + heartbeat let startup recovery spot dead sessions.
    app_pid: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    app_heartbeat_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # The paired computer this meeting was stored here for; NULL when it was
    # recorded on this computer.
    origin_device_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    origin_device_name: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    __table_args__ = (
        Index('idx_msessions_started', 'started_at'),
        Index('idx_msessions_number', 'meeting_number'),
    )


LOCAL_MEETING_REF_INDEX = Index(
    "uq_local_meeting_ref", MeetingSession.meeting_number,
    unique=True, sqlite_where=MeetingSession.origin_device_id.is_(None),
)


@event.listens_for(MeetingSession, "before_insert")
def _number_meeting(mapper, conn, row: MeetingSession) -> None:
    if row.origin_device_id is None:
        row.meeting_number = allocate_reference(conn.exec_driver_sql, "M", row.meeting_number)
    else:
        row.meeting_number = None


class MeetingAudioChunk(Base):
    """A spooled WAV chunk: the durable capture and per-chunk ASR retry unit."""
    __tablename__ = 'meeting_audio_chunks'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False)
    channel: Mapped[str] = mapped_column(String, nullable=False)  # mic | loopback
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    file_path: Mapped[str] = mapped_column(String, nullable=False)
    start_s: Mapped[float] = mapped_column(Float, nullable=False)
    duration_s: Mapped[float] = mapped_column(Float, nullable=False)
    sample_rate: Mapped[int] = mapped_column(Integer, nullable=False)
    # pending | processing | done | failed
    asr_status: Mapped[str] = mapped_column(String, nullable=False, default='pending')
    asr_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    asr_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint('meeting_id', 'channel', 'seq', name='uq_mchunks_seq'),
        Index('idx_mchunks_pending', 'meeting_id', 'asr_status'),
    )


class MeetingSegment(Base):
    """A timestamped transcript segment; its id is a stable evidence anchor."""
    __tablename__ = 'meeting_segments'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False)
    chunk_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey('meeting_audio_chunks.id'), nullable=True)
    channel: Mapped[str] = mapped_column(String, nullable=False)
    start_s: Mapped[float] = mapped_column(Float, nullable=False)
    end_s: Mapped[float] = mapped_column(Float, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    speaker_participant_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # channel | diarizer | human
    speaker_source: Mapped[str] = mapped_column(String, nullable=False, default='channel')
    speaker_pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # float32 speaker-embedding bytes; lets re-clustering survive a restart.
    embedding: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        Index('idx_msegments_time', 'meeting_id', 'start_s'),
    )


class MeetingSegmentDelivery(Base):
    """Insertion order for agent delivery, independent of speech start time."""
    __tablename__ = 'meeting_segment_delivery'

    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    segment_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_segments.id', ondelete='CASCADE'), unique=True,
        nullable=False,
    )
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False,
    )

    __table_args__ = (
        Index('idx_msegment_delivery_page', 'meeting_id', 'seq'),
        {'sqlite_autoincrement': True},
    )


class MeetingAgentDeliveryCursor(Base):
    """Last successful transcript delivery for each meeting agent consumer."""
    __tablename__ = 'meeting_agent_delivery_cursors'

    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), primary_key=True,
    )
    consumer: Mapped[str] = mapped_column(String, primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class MeetingParticipant(Base):
    """A person in the meeting (host, diarized remote cluster, or web guest)."""
    __tablename__ = 'meeting_participants'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # me | others_cluster | guest
    # default | human | agent_inferred — human names are never auto-overwritten.
    name_source: Mapped[str] = mapped_column(String, nullable=False, default='default')
    is_provisional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        Index('idx_mparticipants_meeting', 'meeting_id'),
    )


class MeetingStateItem(Base):
    """Write-through mirror of one dashboard card item."""
    __tablename__ = 'meeting_state_items'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False)
    card: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    data_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # proposed | edited | confirmed | removed
    status: Mapped[str] = mapped_column(String, nullable=False)
    author_type: Mapped[str] = mapped_column(String, nullable=False)
    author_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False, default='[]')
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        Index('idx_mitems_meeting', 'meeting_id'),
    )


class MeetingQuestion(Base):
    """Write-through mirror of one quiet-inbox question."""
    __tablename__ = 'meeting_questions'

    id: Mapped[str] = mapped_column(String, primary_key=True)
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)  # open | resolved | dismissed
    answer_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    answer_source: Mapped[Optional[str]] = mapped_column(String, nullable=True)  # user | audio
    answer_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    suggested_answer_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    suggested_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    thread_json: Mapped[str] = mapped_column(Text, nullable=False, default='[]')
    evidence_json: Mapped[str] = mapped_column(Text, nullable=False, default='[]')
    asked_at: Mapped[str] = mapped_column(String, nullable=False)
    resolved_at: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    resolved_by: Mapped[Optional[str]] = mapped_column(String, nullable=True)

    __table_args__ = (
        Index('idx_mquestions_meeting', 'meeting_id'),
    )


class MeetingEvent(Base):
    """Append-only audit trail; ``inverse_json`` powers host undo."""
    __tablename__ = 'meeting_events'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    meeting_id: Mapped[str] = mapped_column(
        ForeignKey('meeting_sessions.id', ondelete='CASCADE'), nullable=False)
    # == the state seq assigned when this op was applied.
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    ts: Mapped[str] = mapped_column(String, nullable=False)
    actor_type: Mapped[str] = mapped_column(String, nullable=False)
    actor_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    target_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    inverse_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index('idx_mevents_meeting', 'meeting_id', 'seq'),
    )


class RecordSync(Base):
    """A record this computer is copying to, or moving to, its paired host.

    ``action`` is ``copy`` (keep it here too), ``move`` (delete it here once
    the host has it) or ``delete`` (remove the host's copy). A finished copy
    stays as ``done`` so History knows the host has it; a finished move or
    delete leaves no row, since nothing of it remains here.
    """
    __tablename__ = 'record_sync'

    kind: Mapped[str] = mapped_column(String, primary_key=True)  # dictation | meeting
    record_id: Mapped[str] = mapped_column(String, primary_key=True)
    host_fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    # pending | done | failed
    state: Mapped[str] = mapped_column(String, nullable=False, default='pending')
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # A digest of what was uploaded, so an edited meeting is sent again.
    content_digest: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    created_at: Mapped[str] = mapped_column(String, nullable=False)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        Index('idx_record_sync_state', 'state'),
    )


class RecordAnnotation(Base):
    """Agent or user metadata attached to a transcription, meeting, or walkthrough.

    Stored separately from transcript tables so original speech remains
    immutable while agents can attach human-readable notes, tags, and links
    into their own external databases (``external_refs_json``).
    """
    __tablename__ = 'record_annotations'

    # transcription | meeting | walkthrough
    record_kind: Mapped[str] = mapped_column(String, primary_key=True)
    record_id: Mapped[str] = mapped_column(String, primary_key=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    tags_json: Mapped[str] = mapped_column(Text, nullable=False, default='[]')
    external_refs_json: Mapped[str] = mapped_column(Text, nullable=False, default='[]')
    author: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    updated_at: Mapped[str] = mapped_column(String, nullable=False)

    __table_args__ = (
        Index('idx_record_annotations_updated', 'updated_at'),
    )
