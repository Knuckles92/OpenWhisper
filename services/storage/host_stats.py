"""Persistent statistics for work this computer performs as a remote host.

Rows live in the ``host_stats`` table, written as ``SpeechHost`` serves paired
computers and backfilled once from any remote records already stored here.
Unlike ``HostActivity`` (which resets whenever sharing stops or the app
restarts), these counts survive restarts and clients reclaiming or deleting
their stored records. The Stats window reads them over weeks and months
(``load_summary``); the Host Mode page counts today's (``load_day``).

Local dictation statistics stay strictly in ``services.storage.dictation_stats``;
nothing here alters personal dictation counts, streaks, or milestones.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Callable, Iterable, Optional

from services.storage.database import db
from services.storage.dictation_stats import (
    ACTIVITY_DAYS,
    MIN_MONTH_BARS,
    MONTH_BARS,
    PERIODS,
    count_words,
    local_time,
    next_milestone,
)
from services.storage.models import (
    FAILED_RECORDING_KIND,
    HostStat,
    MeetingSegment,
    MeetingSession,
    TranscriptionHistory,
)

logger = logging.getLogger(__name__)

TRANSCRIBE_KIND = "transcribe"
FILE_DECODE_KIND = "file_decode"
TEXT_CLEANUP_KIND = "text_cleanup"
FAST_JUDGE_KIND = "fast_judge"
WALKTHROUGH_KIND = "walkthrough"
MEETING_AI_KIND = "meeting_ai"
MEETING_KIND = "meeting"
AGENT_ASK_KIND = "agent_ask"
RECORD_STORED_KIND = "record_stored"
_MARKER_KIND = "marker"

#: Host service rows in the order the Stats window presents them.
SERVICE_KEYS = (
    TRANSCRIBE_KIND,
    TEXT_CLEANUP_KIND,
    FAST_JUDGE_KIND,
    FILE_DECODE_KIND,
    MEETING_AI_KIND,
    MEETING_KIND,
    WALKTHROUGH_KIND,
    AGENT_ASK_KIND,
    RECORD_STORED_KIND,
)

#: Kinds whose ``words`` count toward headline served speech words.
SPEECH_WORD_KINDS = (TRANSCRIBE_KIND, FILE_DECODE_KIND, MEETING_KIND)
#: Kinds that count as AI compute services provided by this host.
AI_KINDS = (TEXT_CLEANUP_KIND, FAST_JUDGE_KIND, WALKTHROUGH_KIND, MEETING_AI_KIND, AGENT_ASK_KIND)
#: Kinds whose audio_seconds / host_seconds measure real-time decode speed.
DECODE_SPEED_KINDS = (TRANSCRIBE_KIND, FILE_DECODE_KIND)

TOP_CLIENTS = 6

#: A ``HostDay`` counts its transcriptions per this many seconds, for the
#: Host Mode page's bars of how busy the host has been.
DAY_BAR_SECONDS = 900
#: Bars it gives at most: the last four hours.
DAY_BARS = 16

_write_lock = threading.Lock()
_listeners: list[Callable[[], None]] = []


@dataclass(frozen=True)
class HostServiceStats:
    """Counts for one kind of host service over a span."""

    key: str
    count: int = 0
    words: int = 0
    audio_seconds: float = 0.0
    host_seconds: float = 0.0
    failed: int = 0
    #: Successful count per bar of the span's chart, oldest first.
    trend: tuple[int, ...] = ()

    @property
    def average_host_seconds(self) -> float:
        return (self.host_seconds / self.count) if self.count and self.host_seconds > 0 else 0.0


@dataclass(frozen=True)
class ClientUsage:
    """One paired computer's usage and performance on this host during a span."""

    name: str
    device_id: str = ""
    words: int = 0
    requests: int = 0
    failed_requests: int = 0
    audio_seconds: float = 0.0
    host_seconds: float = 0.0
    decode_audio_seconds: float = 0.0
    decode_host_seconds: float = 0.0
    decode_count: int = 0
    last_active: Optional[datetime] = None

    @property
    def speed_ratio(self) -> float:
        if self.decode_audio_seconds > 0 and self.decode_host_seconds > 0:
            return self.decode_audio_seconds / self.decode_host_seconds
        return 0.0

    @property
    def average_decode_seconds(self) -> float:
        if self.decode_count > 0 and self.decode_host_seconds > 0:
            return self.decode_host_seconds / self.decode_count
        return 0.0

    @property
    def average_request_seconds(self) -> float:
        if self.requests > 0 and self.host_seconds > 0:
            return self.host_seconds / self.requests
        return 0.0


@dataclass(frozen=True)
class HostLiveTelemetry:
    """Live host status, session uptime, connected clients, and storage snapshot."""

    sharing_enabled: bool = False
    sharing_running: bool = False
    sharing_error: str = ""
    engine_label: str = ""
    engine_device: str = ""
    engine_available: bool = False
    uptime_seconds: float = 0.0
    session_transcriptions: int = 0
    session_errors: int = 0
    paired_count: int = 0
    connected_count: int = 0
    connected_names: tuple[str, ...] = ()
    busy_count: int = 0
    total_client_records: int = 0
    client_records_bytes: int = 0
    usable_free_bytes: int = 0
    host_quota_bytes: int = 0
    host_quota_ratio: Optional[float] = None
    low_space_warning: bool = False
    #: Maps device_id or lowercased device_name -> (record_count, total_bytes).
    client_storage_by_id: tuple[tuple[str, int, int], ...] = ()
    client_storage_by_name: tuple[tuple[str, int, int], ...] = ()

    def storage_for(self, device_id: str = "", name: str = "") -> Optional[tuple[int, int]]:
        if device_id:
            for dev_id, count, size in self.client_storage_by_id:
                if dev_id == device_id:
                    return (count, size)
        lowered = (name or "").casefold()
        if lowered:
            for dev_name, count, size in self.client_storage_by_name:
                if dev_name.casefold() == lowered:
                    return (count, size)
        return None


@dataclass(frozen=True)
class HostPeriodStats:
    """Host statistics for one span: last 7 days, last 30 days, or all time."""

    key: str = "week"
    days: Optional[int] = 7
    words: int = 0
    previous_words: Optional[int] = None
    requests: int = 0
    previous_requests: Optional[int] = None
    failed_requests: int = 0
    transcriptions: int = 0
    ai_requests: int = 0
    audio_seconds: float = 0.0
    host_seconds: float = 0.0
    decode_audio_seconds: float = 0.0
    decode_host_seconds: float = 0.0
    decode_count: int = 0
    #: ``"words"`` when speech words exist, else ``"requests"``.
    bars_unit: str = "words"
    #: ``(start, value)``, oldest first: per day or per month for all time.
    bars: tuple[tuple[date, int], ...] = ()
    #: Activity intensity (words or requests) by weekday (Monday first) × local hour.
    grid: tuple[tuple[int, ...], ...] = ((0,) * 24,) * 7
    #: Top paired computers, highest usage first.
    top_clients: tuple[ClientUsage, ...] = ()
    #: Breakdown shares as ``(key, count)``, highest first.
    service_shares: tuple[tuple[str, int], ...] = ()
    engine_shares: tuple[tuple[str, int], ...] = ()
    language_shares: tuple[tuple[str, int], ...] = ()
    #: One per SERVICE_KEYS in order.
    services: tuple[HostServiceStats, ...] = ()

    def service(self, key: str) -> HostServiceStats:
        for item in self.services:
            if item.key == key:
                return item
        return HostServiceStats(key=key)

    @property
    def speed_ratio(self) -> float:
        """Seconds of audio covered per second of host decoding."""
        if self.decode_audio_seconds > 0 and self.decode_host_seconds > 0:
            return self.decode_audio_seconds / self.decode_host_seconds
        return 0.0

    @property
    def average_decode_seconds(self) -> float:
        if self.decode_count > 0 and self.decode_host_seconds > 0:
            return self.decode_host_seconds / self.decode_count
        return 0.0


@dataclass(frozen=True)
class HostStatsSummary:
    words_all_time: int = 0
    requests_all_time: int = 0
    audio_seconds_all_time: float = 0.0
    host_seconds_all_time: float = 0.0
    entries: int = 0
    client_count: int = 0
    day_streak: int = 0
    longest_streak: int = 0
    served_today: bool = False
    first_day: Optional[date] = None
    #: ``"words"`` when any speech words exist, else ``"requests"``.
    activity_unit: str = "words"
    #: ``(day, value)`` for the last ACTIVITY_DAYS days, oldest first.
    activity: tuple[tuple[date, int], ...] = ()
    #: One per PERIODS key, in order.
    periods: tuple[HostPeriodStats, ...] = ()

    def period(self, key: str) -> HostPeriodStats:
        for item in self.periods:
            if item.key == key:
                return item
        return HostPeriodStats(key=key, days=dict(PERIODS)[key])


@dataclass(frozen=True)
class ComputerDay:
    """One paired computer's transcriptions during a ``HostDay``."""

    transcriptions: int = 0
    audio_seconds: float = 0.0
    #: When the newest came back, in epoch seconds.
    last_at: float = 0.0


@dataclass(frozen=True)
class HostDay:
    """One local day's transcriptions for paired computers, from the saved rows.

    What the Host Mode page counts. It reads the saved rows and not
    ``HostActivity`` so that restarting the app, for an update say, doesn't
    start its numbers over.
    """

    day: date
    #: When the day began, in epoch seconds.
    began: float = 0.0
    #: Each transcription that came back, oldest first: when (epoch seconds),
    #: its seconds of audio, and the seconds this computer took over it.
    served: tuple[tuple[float, float, float], ...] = ()
    failed: int = 0
    #: By device id.
    computers: dict[str, ComputerDay] = field(default_factory=dict)

    @property
    def transcriptions(self) -> int:
        return len(self.served)

    @property
    def audio_seconds(self) -> float:
        return sum(audio for _at, audio, _host in self.served)

    @property
    def host_seconds(self) -> float:
        return sum(host for _at, _audio, host in self.served)

    def per_quarter_hour(self, now: float) -> tuple[int, ...]:
        """Transcriptions per ``DAY_BAR_SECONDS``, oldest first, ending with the bar ``now`` is in.

        At most ``DAY_BARS`` of them, and none from before the day began.
        """
        current = int(now // DAY_BAR_SECONDS)
        first = max(current - DAY_BARS + 1, int(self.began // DAY_BAR_SECONDS))
        bars = [0] * max(0, current - first + 1)
        for at, _audio, _host in self.served:
            index = int(at // DAY_BAR_SECONDS) - first
            if 0 <= index < len(bars):
                bars[index] += 1
        return tuple(bars)

    def speeds(self, count: int) -> tuple[float, ...]:
        """Seconds of audio per second of decoding, for the newest ``count`` requests, oldest first."""
        measured = [audio / host for _at, audio, host in self.served if audio > 0 and host > 0]
        return tuple(measured[max(0, len(measured) - count):])


@dataclass(frozen=True)
class _Row:
    moment: datetime
    kind: str
    device_id: str
    device_name: str
    words: int
    audio_seconds: float
    host_seconds: float
    engine_label: str
    language: str
    success: bool


def add_listener(callback: Callable[[], None]) -> None:
    """Call ``callback`` (on a worker/server thread) whenever a host stat is recorded."""
    if callback not in _listeners:
        _listeners.append(callback)


def remove_listener(callback: Callable[[], None]) -> None:
    if callback in _listeners:
        _listeners.remove(callback)


def _notify_listeners() -> None:
    for listener in tuple(_listeners):
        try:
            listener()
        except Exception:
            logger.debug("Host stats listener raised", exc_info=True)


def _clean_float(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if val >= 0.0 else 0.0


def _clean_text(value, limit: int = 160) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).strip()
    if not cleaned:
        return None
    return cleaned[:limit]


def extract_transcript_words(result) -> int:
    """Count words from a host engine's ``transcribe`` result dict."""
    if not isinstance(result, dict):
        return 0
    text = result.get("text")
    if isinstance(text, str) and text.strip():
        return count_words(text)
    segments = result.get("segments")
    if isinstance(segments, list):
        parts = [
            str(seg.get("text") or "")
            for seg in segments
            if isinstance(seg, dict) and seg.get("text")
        ]
        if parts:
            return count_words(" ".join(parts))
    return 0


def record(
    *,
    kind: str,
    device_id: Optional[str] = None,
    device_name: Optional[str] = None,
    words: int = 0,
    text: Optional[str] = None,
    audio_seconds: Optional[float] = None,
    host_seconds: Optional[float] = None,
    engine_label: Optional[str] = None,
    language: Optional[str] = None,
    success: bool = True,
    source_key: Optional[str] = None,
    timestamp: Optional[str] = None,
) -> None:
    """Persist one host service event to ``host_stats``."""
    if kind not in SERVICE_KEYS:
        return
    word_count = max(0, int(words)) if isinstance(words, (int, float)) and not isinstance(words, bool) else 0
    if word_count == 0 and isinstance(text, str) and text:
        word_count = count_words(text)
    stat = HostStat(
        source_key=_clean_text(source_key, 200),
        timestamp=timestamp or datetime.now(timezone.utc).isoformat(),
        kind=kind,
        device_id=_clean_text(device_id, 128),
        device_name=_clean_text(device_name, 120) or "Paired computer",
        words=word_count,
        audio_seconds=_clean_float(audio_seconds),
        host_seconds=_clean_float(host_seconds),
        engine_label=_clean_text(engine_label, 120),
        language=_clean_text(language, 32),
        success=bool(success),
    )
    with _write_lock, db.get_session() as session:
        if stat.source_key and session.query(HostStat.id).filter(
            HostStat.source_key == stat.source_key
        ).first() is not None:
            return
        session.add(stat)
    _notify_listeners()


def record_event(payload: dict) -> None:
    """Record a host stat from a dict payload (used by ``SpeechHost`` callbacks)."""
    if not isinstance(payload, dict):
        return
    try:
        record(
            kind=str(payload.get("kind") or ""),
            device_id=payload.get("device_id"),
            device_name=payload.get("device_name"),
            words=payload.get("words", 0),
            text=payload.get("text"),
            audio_seconds=payload.get("audio_seconds"),
            host_seconds=payload.get("host_seconds"),
            engine_label=payload.get("engine_label"),
            language=payload.get("language"),
            success=payload.get("success", True),
            source_key=payload.get("source_key"),
            timestamp=payload.get("timestamp"),
        )
    except Exception:
        logger.debug("Could not persist host stat", exc_info=True)


def _marker() -> HostStat:
    return HostStat(
        timestamp=datetime.now(timezone.utc).isoformat(),
        kind=_MARKER_KIND,
        words=0,
        success=True,
    )


def _utc(timestamp: Optional[str]) -> Optional[datetime]:
    try:
        moment = datetime.fromisoformat(str(timestamp or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment


def _history_entry_host_kind(entry: TranscriptionHistory) -> str:
    kind = entry.entry_kind
    if kind == "walkthrough":
        return WALKTHROUGH_KIND
    if kind == "file":
        return FILE_DECODE_KIND
    if kind in ("dictation", "command", "transform", "action"):
        return TRANSCRIBE_KIND
    source = entry.source_name or ""
    if source and not source.startswith("Quick Record"):
        return FILE_DECODE_KIND
    return TRANSCRIBE_KIND


def _ensure_backfilled() -> None:
    """Backfill host_stats once from remote records already stored on this host."""
    with _write_lock:
        with db.get_session() as session:
            if session.query(HostStat.id).filter(HostStat.kind == _MARKER_KIND).first() is not None:
                return
            counted = {
                key
                for (key,) in session.query(HostStat.source_key).filter(
                    HostStat.source_key.isnot(None)
                )
            }
            added = 0

            # Backfill stored remote transcription history entries.
            remote_entries = session.query(TranscriptionHistory).filter(
                TranscriptionHistory.origin_device_id.isnot(None),
            ).all()
            for entry in remote_entries:
                if entry.entry_kind == FAILED_RECORDING_KIND:
                    continue
                source_key = f"history:{entry.id}"
                if source_key in counted:
                    continue
                word_source = entry.raw_text or entry.text or ""
                session.add(HostStat(
                    source_key=source_key,
                    timestamp=entry.timestamp or datetime.now(timezone.utc).isoformat(),
                    kind=_history_entry_host_kind(entry),
                    device_id=_clean_text(entry.origin_device_id, 128),
                    device_name=_clean_text(entry.origin_device_name, 120) or "Paired computer",
                    words=count_words(word_source),
                    audio_seconds=_clean_float(entry.audio_duration),
                    host_seconds=_clean_float(entry.transcription_time),
                    engine_label=_clean_text(entry.model, 120),
                    language=_clean_text(entry.language, 32),
                    success=True,
                ))
                added += 1

            # Backfill stored remote ended meetings.
            remote_meetings = session.query(MeetingSession).filter(
                MeetingSession.origin_device_id.isnot(None),
                MeetingSession.ended_at.isnot(None),
                ~MeetingSession.status.in_(("active", "paused", "ending")),
            ).all()
            for meeting in remote_meetings:
                source_key = f"meeting:{meeting.id}"
                if source_key in counted:
                    continue
                start, end = _utc(meeting.started_at), _utc(meeting.ended_at)
                duration = (
                    max(0.0, (end - start).total_seconds() - float(meeting.paused_total_s or 0.0))
                    if start is not None and end is not None
                    else None
                )
                spoken = sum(
                    count_words(seg_text)
                    for (seg_text,) in session.query(MeetingSegment.text).filter(
                        MeetingSegment.meeting_id == meeting.id
                    )
                )
                session.add(HostStat(
                    source_key=source_key,
                    timestamp=meeting.started_at or datetime.now(timezone.utc).isoformat(),
                    kind=MEETING_KIND,
                    device_id=_clean_text(meeting.origin_device_id, 128),
                    device_name=_clean_text(meeting.origin_device_name, 120) or "Paired computer",
                    words=spoken,
                    audio_seconds=_clean_float(duration),
                    host_seconds=None,
                    engine_label=_clean_text(meeting.asr_model, 120),
                    language=None,
                    success=True,
                ))
                added += 1

            session.add(_marker())
    if added:
        logger.info("Backfilled %d stored remote record(s) for Host Stats", added)


def _known_device_names() -> dict[str, str]:
    """Current paired device display names keyed by device id (and aliases)."""
    names: dict[str, str] = {}
    try:
        from services.remote_asr import settings as remote_settings

        for device in remote_settings.load_host_devices():
            if not isinstance(device, dict):
                continue
            name = _clean_text(device.get("name"), 120)
            dev_id = _clean_text(device.get("id"), 128)
            if dev_id and name:
                names[dev_id] = name
                for old_id in device.get("record_owner_ids") or ():
                    cleaned = _clean_text(old_id, 128)
                    if cleaned:
                        names.setdefault(cleaned, name)
    except Exception:
        logger.debug("Could not load paired host device names for Host Stats", exc_info=True)
    return names


def _rows(tz: tzinfo | None, *, anonymize_for: str | None = None) -> list[_Row]:
    device_names = _known_device_names() if anonymize_for is None else {}
    aliases: dict[tuple[str, str], str] = {}
    with db.get_session() as session:
        found = session.query(HostStat).filter(HostStat.kind.in_(SERVICE_KEYS)).all()
        rows: list[_Row] = []
        for stat in found:
            moment = local_time(stat.timestamp, tz)
            if moment is None:
                continue
            dev_id = stat.device_id or ""
            resolved_name = device_names.get(dev_id) or stat.device_name or "Paired computer"
            if anonymize_for is not None:
                # Group before ranking so two devices with the same name stay distinct.
                if dev_id and dev_id == anonymize_for:
                    resolved_name = "This computer"
                else:
                    key = ("id", dev_id) if dev_id else ("name", resolved_name)
                    resolved_name = aliases.setdefault(key, f"Computer {len(aliases) + 1}")
                dev_id = ""
            rows.append(_Row(
                moment=moment,
                kind=stat.kind,
                device_id=dev_id,
                device_name=resolved_name,
                words=max(0, int(stat.words or 0)),
                audio_seconds=max(0.0, float(stat.audio_seconds or 0.0)),
                host_seconds=max(0.0, float(stat.host_seconds or 0.0)),
                engine_label=stat.engine_label or "",
                language=stat.language or "",
                success=bool(stat.success),
            ))
    return rows


def _speech_words(row: _Row) -> int:
    return row.words if row.success and row.kind in SPEECH_WORD_KINDS else 0


def _days_back(today: date, count: int) -> list[date]:
    return [today - timedelta(days=offset) for offset in range(count - 1, -1, -1)]


def _streak(days: Iterable[date], today: date) -> int:
    active = set(days)
    day = today if today in active else today - timedelta(days=1)
    streak = 0
    while day in active:
        streak += 1
        day -= timedelta(days=1)
    return streak


def _longest_streak(days: Iterable[date]) -> int:
    longest = run = 0
    previous = None
    for day in sorted(days):
        run = run + 1 if previous is not None and day - previous == timedelta(days=1) else 1
        longest = max(longest, run)
        previous = day
    return longest


def _month_bars(by_day: dict[date, int], today: date) -> tuple[tuple[date, int], ...]:
    by_month: dict[date, int] = {}
    for day, val in by_day.items():
        month = day.replace(day=1)
        by_month[month] = by_month.get(month, 0) + val
    first = min(by_month, default=today.replace(day=1))
    months = [today.replace(day=1)]
    while len(months) < MONTH_BARS and (months[-1] > first or len(months) < MIN_MONTH_BARS):
        months.append((months[-1] - timedelta(days=1)).replace(day=1))
    return tuple((month, by_month.get(month, 0)) for month in reversed(months))


def _shares(rows: Iterable[_Row], key: Callable[[_Row], str]) -> tuple[tuple[str, int], ...]:
    by_key: dict[str, int] = {}
    for row in rows:
        if not row.success:
            continue
        k = key(row)
        if k:
            by_key[k] = by_key.get(k, 0) + 1
    if not by_key:
        return ()
    return tuple(sorted(by_key.items(), key=lambda item: (-item[1], item[0].casefold())))


def _top_clients(rows: Iterable[_Row], use_words: bool) -> tuple[ClientUsage, ...]:
    agg: dict[str, dict] = {}
    for row in rows:
        name = row.device_name or "Paired computer"
        bucket = agg.get(name)
        if bucket is None:
            bucket = agg[name] = {
                "device_id": row.device_id,
                "words": 0,
                "requests": 0,
                "failed": 0,
                "audio": 0.0,
                "host": 0.0,
                "decode_audio": 0.0,
                "decode_host": 0.0,
                "decode_count": 0,
                "last_active": None,
            }
        if row.device_id and not bucket["device_id"]:
            bucket["device_id"] = row.device_id
        if not row.success:
            bucket["failed"] += 1
            continue
        bucket["words"] += _speech_words(row)
        bucket["requests"] += 1
        bucket["audio"] += row.audio_seconds
        bucket["host"] += row.host_seconds
        if row.kind in DECODE_SPEED_KINDS and row.audio_seconds > 0 and row.host_seconds > 0:
            bucket["decode_audio"] += row.audio_seconds
            bucket["decode_host"] += row.host_seconds
            bucket["decode_count"] += 1
        last = bucket["last_active"]
        if last is None or row.moment > last:
            bucket["last_active"] = row.moment
    clients = [
        ClientUsage(
            name=name,
            device_id=vals["device_id"],
            words=vals["words"],
            requests=vals["requests"],
            failed_requests=vals["failed"],
            audio_seconds=vals["audio"],
            host_seconds=vals["host"],
            decode_audio_seconds=vals["decode_audio"],
            decode_host_seconds=vals["decode_host"],
            decode_count=vals["decode_count"],
            last_active=vals["last_active"],
        )
        for name, vals in agg.items()
        if vals["requests"] > 0 or vals["failed"] > 0
    ]
    clients.sort(
        key=lambda c: (
            -(c.words if use_words else c.requests),
            -c.requests,
            c.name.casefold(),
        )
    )
    return tuple(clients[:TOP_CLIENTS])


def _services(
    rows: list[_Row], bars: tuple[tuple[date, int], ...], monthly: bool
) -> tuple[HostServiceStats, ...]:
    slots = {start: index for index, (start, _value) in enumerate(bars)}

    def slot(row: _Row) -> Optional[int]:
        day = row.moment.date()
        return slots.get(day.replace(day=1) if monthly else day)

    result = []
    for key in SERVICE_KEYS:
        chosen = [row for row in rows if row.kind == key]
        succeeded = [row for row in chosen if row.success]
        failed = len(chosen) - len(succeeded)
        trend = [0] * len(bars)
        for row in succeeded:
            idx = slot(row)
            if idx is not None:
                trend[idx] += 1
        result.append(HostServiceStats(
            key=key,
            count=len(succeeded),
            words=sum(row.words for row in succeeded),
            audio_seconds=sum(row.audio_seconds for row in succeeded),
            host_seconds=sum(row.host_seconds for row in succeeded),
            failed=failed,
            trend=tuple(trend),
        ))
    return tuple(result)


def _period(
    rows: list[_Row],
    words_by_day: dict[date, int],
    requests_by_day: dict[date, int],
    use_words_globally: bool,
    key: str,
    days: Optional[int],
    today: date,
) -> HostPeriodStats:
    if days is None:
        every = rows
        previous_words = None
        previous_requests = None
    else:
        start = today - timedelta(days=days - 1)
        every = [row for row in rows if start <= row.moment.date() <= today]
        previous_words = sum(
            words_by_day.get(start - timedelta(days=back), 0) for back in range(1, days + 1)
        )
        previous_requests = sum(
            requests_by_day.get(start - timedelta(days=back), 0) for back in range(1, days + 1)
        )

    succeeded = [row for row in every if row.success]
    failed_count = len(every) - len(succeeded)
    span_words = sum(_speech_words(row) for row in succeeded)
    use_words = span_words > 0 or (use_words_globally and not succeeded)
    bar_series = words_by_day if use_words else requests_by_day
    if days is None:
        bars = _month_bars(bar_series, today)
    else:
        bars = tuple((day, bar_series.get(day, 0)) for day in _days_back(today, days))

    grid = [[0] * 24 for _weekday in range(7)]
    for row in succeeded:
        weight = _speech_words(row) if use_words else 1
        if weight <= 0 and not use_words:
            weight = 1
        grid[row.moment.weekday()][row.moment.hour] += weight

    transcriptions = sum(1 for row in succeeded if row.kind == TRANSCRIBE_KIND)
    ai_requests = sum(1 for row in succeeded if row.kind in AI_KINDS)
    decode_rows = [
        row for row in succeeded
        if row.kind in DECODE_SPEED_KINDS and row.audio_seconds > 0 and row.host_seconds > 0
    ]
    speech_rows = [row for row in succeeded if row.kind in SPEECH_WORD_KINDS]

    return HostPeriodStats(
        key=key,
        days=days,
        words=span_words,
        previous_words=previous_words,
        requests=len(succeeded),
        previous_requests=previous_requests,
        failed_requests=failed_count,
        transcriptions=transcriptions,
        ai_requests=ai_requests,
        audio_seconds=sum(row.audio_seconds for row in succeeded),
        host_seconds=sum(row.host_seconds for row in succeeded),
        decode_audio_seconds=sum(row.audio_seconds for row in decode_rows),
        decode_host_seconds=sum(row.host_seconds for row in decode_rows),
        decode_count=len(decode_rows),
        bars_unit="words" if use_words else "requests",
        bars=bars,
        grid=tuple(tuple(day) for day in grid),
        top_clients=_top_clients(every, use_words=span_words > 0),
        service_shares=_shares(succeeded, lambda row: row.kind),
        engine_shares=_shares(speech_rows, lambda row: row.engine_label),
        language_shares=_shares(speech_rows, lambda row: row.language),
        services=_services(every, bars, days is None),
    )


def load_summary(today: date | None = None, tz: tzinfo | None = None, *,
                 anonymize_for: str | None = None) -> HostStatsSummary:
    """Read saved stats off the UI thread. Pass a caller ID to hide client names."""
    _ensure_backfilled()
    rows = _rows(tz, anonymize_for=anonymize_for)
    if today is None:
        today = datetime.now(tz).date() if tz is not None else date.today()

    succeeded = [row for row in rows if row.success]
    words_by_day: dict[date, int] = {}
    requests_by_day: dict[date, int] = {}
    for row in succeeded:
        day = row.moment.date()
        requests_by_day[day] = requests_by_day.get(day, 0) + 1
        words_by_day[day] = words_by_day.get(day, 0) + _speech_words(row)

    words_all_time = sum(_speech_words(row) for row in succeeded)
    use_words = words_all_time > 0
    activity_source = words_by_day if use_words else requests_by_day
    active_days = set(requests_by_day)
    distinct_clients = {row.device_name for row in succeeded if row.device_name}

    return HostStatsSummary(
        words_all_time=words_all_time,
        requests_all_time=len(succeeded),
        audio_seconds_all_time=sum(row.audio_seconds for row in succeeded),
        host_seconds_all_time=sum(row.host_seconds for row in succeeded),
        entries=len(rows),
        client_count=len(distinct_clients),
        day_streak=_streak(active_days, today),
        longest_streak=_longest_streak(active_days),
        served_today=today in active_days,
        first_day=min(active_days, default=None),
        activity_unit="words" if use_words else "requests",
        activity=tuple((day, activity_source.get(day, 0)) for day in _days_back(today, ACTIVITY_DAYS)),
        periods=tuple(
            _period(rows, words_by_day, requests_by_day, use_words, key, days, today)
            for key, days in PERIODS
        ),
    )


def _local_instant(timestamp: Optional[str], tz: Optional[tzinfo]) -> Optional[datetime]:
    """A stored timestamp as an aware local time, or None if unreadable.

    Read as ``local_time`` reads it (a naive value is local wall time
    already), but kept aware, so it is a point in time as well as a day.
    """
    try:
        moment = datetime.fromisoformat(str(timestamp or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tz) if tz is not None else moment.astimezone()
    return moment.astimezone(tz)


def load_day(today: date | None = None, tz: tzinfo | None = None) -> HostDay:
    """Load ``today``'s transcriptions for paired computers; blocking, so call off the UI thread."""
    _ensure_backfilled()
    if today is None:
        today = datetime.now(tz).date() if tz is not None else date.today()
    start = datetime.combine(today, datetime.min.time())
    start = start.replace(tzinfo=tz) if tz is not None else start.astimezone()
    # The timestamp index narrows the read to two days. Stamps are UTC, but a
    # backfilled record's may be local wall time, and a day's margin covers
    # either; each row's own local day then decides.
    floor = (start - timedelta(days=1)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    with db.get_session() as session:
        found = [tuple(row) for row in session.query(
            HostStat.timestamp, HostStat.device_id, HostStat.audio_seconds,
            HostStat.host_seconds, HostStat.success,
        ).filter(HostStat.kind == TRANSCRIBE_KIND, HostStat.timestamp >= floor)]

    served = []
    failed = 0
    computers: dict[str, ComputerDay] = {}
    for timestamp, device_id, audio_seconds, host_seconds, success in found:
        moment = _local_instant(timestamp, tz)
        if moment is None or moment.date() != today:
            continue
        if not success:
            failed += 1
            continue
        at = moment.timestamp()
        audio = max(0.0, float(audio_seconds or 0.0))
        served.append((at, audio, max(0.0, float(host_seconds or 0.0))))
        if device_id:
            computer = computers.get(device_id) or ComputerDay()
            computers[device_id] = ComputerDay(
                transcriptions=computer.transcriptions + 1,
                audio_seconds=computer.audio_seconds + audio,
                last_at=max(computer.last_at, at),
            )
    served.sort()
    return HostDay(day=today, began=start.timestamp(), served=tuple(served),
                   failed=failed, computers=computers)


def load_live_telemetry(service) -> Optional[HostLiveTelemetry]:
    """Capture live host status, uptime, connected clients, and storage usage.

    Blocking (reads filesystem storage usage via ``storage_inspector``), so call
    off the UI thread. Returns None when ``service`` is None.
    """
    if service is None:
        return None
    import time as _time

    now = _time.time()
    try:
        activity = service.host_activity(0) or {}
    except Exception:
        activity = {}

    snap = None
    try:
        from services.remote_records.storage_inspector import inspect_host_storage

        snap = inspect_host_storage(service)
    except Exception:
        logger.debug("Could not inspect host storage for Stats telemetry", exc_info=True)

    if snap is not None:
        since = float(activity.get("since") or 0.0)
        uptime = max(0.0, now - since) if snap.sharing_running and since > 0 else 0.0
        connected_names = tuple(
            sorted({c.name for c in snap.clients if c.connected}, key=str.casefold)
        )
        by_id = tuple(
            (c.device_id, c.total_records, c.total_bytes)
            for c in snap.clients
            if c.device_id
        )
        by_name = tuple(
            (c.name, c.total_records, c.total_bytes)
            for c in snap.clients
            if c.name
        )
        return HostLiveTelemetry(
            sharing_enabled=snap.sharing_enabled,
            sharing_running=snap.sharing_running,
            sharing_error=snap.sharing_error,
            engine_label=snap.engine_label,
            engine_device=snap.engine_device,
            engine_available=snap.engine_available,
            uptime_seconds=uptime,
            session_transcriptions=int(activity.get("transcriptions") or 0),
            session_errors=int(activity.get("errors") or 0),
            paired_count=snap.paired_count,
            connected_count=snap.connected_count,
            connected_names=connected_names,
            busy_count=snap.busy_count,
            total_client_records=snap.total_client_records,
            client_records_bytes=snap.disk.client_records_bytes,
            usable_free_bytes=snap.disk.usable_free_bytes,
            host_quota_bytes=snap.disk.host_quota_bytes,
            host_quota_ratio=snap.disk.host_quota_ratio,
            low_space_warning=snap.disk.low_space_warning,
            client_storage_by_id=by_id,
            client_storage_by_name=by_name,
        )

    # Lightweight fallback for minimal/fake services without full record stores.
    try:
        state = service.host_state() or {}
    except Exception:
        return None
    try:
        clients = list(service.connected_clients() or [])
    except Exception:
        clients = []
    running = bool(state.get("running"))
    since = float(activity.get("since") or 0.0)
    uptime = max(0.0, now - since) if running and since > 0 else 0.0
    engine = state.get("engine") or {}
    connected_names = tuple(
        sorted(
            {str(c.get("name") or "Paired computer") for c in clients},
            key=str.casefold,
        )
    )
    devices = list(state.get("devices") or [])
    by_id_list = []
    by_name_list = []
    total_records = 0
    total_bytes = 0
    rec_fn = getattr(service, "records_summary", None)
    if callable(rec_fn):
        for dev in devices:
            dev_id = str(dev.get("id") or "")
            dev_name = str(dev.get("name") or "")
            if not dev_id:
                continue
            try:
                summary = rec_fn(dev_id) or {}
            except Exception:
                summary = {}
            rec_count = sum(int((v or {}).get("count") or 0) for v in summary.values())
            rec_bytes = sum(int((v or {}).get("bytes") or 0) for v in summary.values())
            total_records += rec_count
            total_bytes += rec_bytes
            by_id_list.append((dev_id, rec_count, rec_bytes))
            if dev_name:
                by_name_list.append((dev_name, rec_count, rec_bytes))
    quota_gb = int(state.get("max_storage_gb") or 0)
    quota_bytes = quota_gb * (1024 ** 3) if quota_gb > 0 else 0
    quota_ratio = (min(1.0, total_bytes / quota_bytes) if quota_bytes > 0 else None)
    return HostLiveTelemetry(
        sharing_enabled=bool(state.get("enabled")),
        sharing_running=running,
        sharing_error=str(state.get("error") or ""),
        engine_label=str(engine.get("label") or ""),
        engine_device=str(engine.get("device") or ""),
        engine_available=bool(engine.get("available")),
        uptime_seconds=uptime,
        session_transcriptions=int(activity.get("transcriptions") or 0),
        session_errors=int(activity.get("errors") or 0),
        paired_count=len(devices),
        connected_count=len(connected_names),
        connected_names=connected_names,
        busy_count=sum(1 for c in clients if c.get("busy")),
        total_client_records=total_records,
        client_records_bytes=total_bytes,
        usable_free_bytes=0,
        host_quota_bytes=quota_bytes,
        host_quota_ratio=quota_ratio,
        low_space_warning=False,
        client_storage_by_id=tuple(by_id_list),
        client_storage_by_name=tuple(by_name_list),
    )


def reset() -> None:
    """Delete every host stat row; local stats, history, and client records stay intact."""
    with _write_lock, db.get_session() as session:
        session.query(HostStat).delete()
        session.add(_marker())
    _notify_listeners()
    logger.info("Host stats reset")


__all__ = [
    "AGENT_ASK_KIND",
    "AI_KINDS",
    "ClientUsage",
    "ComputerDay",
    "DAY_BARS",
    "DAY_BAR_SECONDS",
    "DECODE_SPEED_KINDS",
    "FAST_JUDGE_KIND",
    "FILE_DECODE_KIND",
    "HostDay",
    "HostLiveTelemetry",
    "HostPeriodStats",
    "HostServiceStats",
    "HostStatsSummary",
    "MEETING_AI_KIND",
    "MEETING_KIND",
    "RECORD_STORED_KIND",
    "SERVICE_KEYS",
    "SPEECH_WORD_KINDS",
    "TEXT_CLEANUP_KIND",
    "TRANSCRIBE_KIND",
    "WALKTHROUGH_KIND",
    "add_listener",
    "extract_transcript_words",
    "load_day",
    "load_live_telemetry",
    "load_summary",
    "next_milestone",
    "record",
    "record_event",
    "remove_listener",
    "reset",
]
