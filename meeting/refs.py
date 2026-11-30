"""Human-friendly meeting references (``M-001``), display titles, and lookup helpers.

Mirrors the walkthrough reference model (``#001``, ``latest``) while keeping
meeting IDs unambiguous across record kinds:

* Canonical ref format: ``M-001``, ``M-002``, … (3+ zero-padded digits).
* Accepted lookup inputs: exact ``m_<12hex>`` ID, ``M-001`` / ``m-1`` /
  ``#M001`` / ``#001`` / ``1`` / ``meeting-1`` / ``mtg-1``, ``latest`` /
  ``last``, and ``active`` / ``current`` / ``live``.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import func, select

from meeting.time_utils import as_local_time

#: Live lifecycle statuses eligible for ``active`` / ``current`` / ``live``.
ACTIVE_MEETING_STATUSES = ("active", "paused", "ending")

#: Canonical random meeting IDs (``m_`` + 12 hex chars) must never be parsed as refs.
_HEX_MEETING_ID = re.compile(r"^m_[0-9a-f]{12}$", re.IGNORECASE)

#: Flexible positive integer reference syntax: M-001, m1, #M-001, #001, 1, meeting-1, mtg_001.
_REF_NUMBER = re.compile(
    r"^(?:#?m(?:eeting|tg)?[-_\s#]?|#)?0*([1-9]\d{0,8})$",
    re.IGNORECASE,
)

_ACTIVE_ALIASES = frozenset({"active", "current", "live"})
_LATEST_ALIASES = frozenset({"latest", "last"})


def format_meeting_ref(number: int | None) -> str:
    """User-facing reference label for a local meeting number, e.g. ``M-001``."""
    if type(number) is not int or number < 1:
        return ""
    return f"M-{number:03d}"


def parse_meeting_ref(value: object) -> int | None:
    """Parse ``M-001``, ``#001``, ``1``, ``meeting-1`` into its positive integer."""
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or _HEX_MEETING_ID.fullmatch(token):
        return None
    match = _REF_NUMBER.fullmatch(token)
    return int(match.group(1)) if match else None


def is_active_alias(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() in _ACTIVE_ALIASES


def is_latest_alias(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() in _LATEST_ALIASES


def assign_meeting_numbers(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Stable positive number for every local meeting in ``rows``.

    Rows with a saved positive ``meeting_number`` keep it; unnumbered legacy or
    fixture rows receive deterministic chronological numbers (oldest first,
    breaking ties by ``id``) without mutating the database. Remote copies
    (``origin_device_id`` set) are excluded so they never collide with local
    ``M-001`` refs.
    """
    local = [row for row in rows if row.get("origin_device_id") is None]
    local.sort(
        key=lambda row: (
            str(row.get("started_at") or ""),
            str(row.get("id") or ""),
        )
    )
    assigned: dict[str, int] = {}
    used: set[int] = set()
    unnumbered: list[str] = []
    for row in local:
        mid = str(row.get("id") or "")
        if not mid:
            continue
        raw = row.get("meeting_number")
        num = raw if type(raw) is int and raw >= 1 else None
        if num is not None and num not in used:
            assigned[mid] = num
            used.add(num)
        else:
            unnumbered.append(mid)
    candidate = 1
    for mid in unnumbered:
        while candidate in used:
            candidate += 1
        assigned[mid] = candidate
        used.add(candidate)
        candidate += 1
    return assigned


def load_local_meeting_numbers(conn: Any, table: Any) -> dict[str, int]:
    """Load effective ``meeting_id -> number`` for all local meetings via SQLAlchemy Core."""
    rows = (
        conn.execute(
            select(
                table.c.id,
                table.c.started_at,
                table.c.meeting_number,
                table.c.origin_device_id,
            ).where(table.c.origin_device_id.is_(None))
        )
        .mappings()
        .all()
    )
    return assign_meeting_numbers(rows)


def resolve_meeting_id_in_conn(
    conn: Any,
    table: Any,
    ref: object,
    *,
    include_remote: bool = False,
) -> Optional[str]:
    """Resolve an ID, ref (``M-001`` / ``#001`` / ``1``), ``latest``, or ``active``.

    Returns the canonical ``meeting_sessions.id`` or ``None`` if not found.
    """
    if not isinstance(ref, str):
        return None
    token = ref.strip()
    if not token:
        return None

    # 1. Exact ID match always takes priority.
    exact = select(table.c.id).where(table.c.id == token)
    if not include_remote:
        exact = exact.where(table.c.origin_device_id.is_(None))
    row = conn.execute(exact).first()
    if row is not None:
        return str(row[0])

    lowered = token.casefold()
    order_newest = (
        func.coalesce(func.julianday(table.c.started_at), 0.0).desc(),
        table.c.id.asc(),
    )

    # 2. Active / current / live local meeting.
    if lowered in _ACTIVE_ALIASES:
        active_row = conn.execute(
            select(table.c.id)
            .where(
                table.c.origin_device_id.is_(None),
                table.c.status.in_(ACTIVE_MEETING_STATUSES),
            )
            .order_by(*order_newest)
            .limit(1)
        ).first()
        return str(active_row[0]) if active_row is not None else None

    # 3. Latest / last meeting in scope.
    if lowered in _LATEST_ALIASES:
        latest_stmt = select(table.c.id)
        if not include_remote:
            latest_stmt = latest_stmt.where(table.c.origin_device_id.is_(None))
        latest_row = conn.execute(
            latest_stmt.order_by(*order_newest).limit(1)
        ).first()
        return str(latest_row[0]) if latest_row is not None else None

    # 4. Human reference number (local meetings only).
    wanted = parse_meeting_ref(token)
    if wanted is None:
        return None
    direct = conn.execute(
        select(table.c.id)
        .where(
            table.c.origin_device_id.is_(None),
            table.c.meeting_number == wanted,
        )
        .limit(1)
    ).first()
    if direct is not None:
        return str(direct[0])

    # Fallback for unnumbered legacy/fixture rows.
    numbers = load_local_meeting_numbers(conn, table)
    for mid, num in numbers.items():
        if num == wanted:
            return mid
    return None


def meeting_display_title_fallback(
    row: Mapping[str, Any],
    state: Optional[Mapping[str, Any]] = None,
) -> str:
    """Return a non-empty, human-friendly display title for MCP/API responses.

    Preference order:
    1. Explicit ``row['title']``
    2. Persisted ``state['title']``
    3. Generated ``state['topic']['current']``
    4. ``'Failed meeting'`` when ``status == 'failed'``
    5. ``'Meeting YYYY-MM-DD HH:MM'`` in local time from ``started_at``
    6. ``'Meeting'``
    """
    title = str(row.get("title") or "").strip()
    if title:
        return title
    if isinstance(state, Mapping):
        state_title = str(state.get("title") or "").strip()
        if state_title:
            return state_title
        topic = state.get("topic")
        if isinstance(topic, Mapping):
            topic_text = str(topic.get("current") or "").strip()
            if topic_text:
                return topic_text
    if str(row.get("status") or "").lower() == "failed":
        return "Failed meeting"
    started = as_local_time(row.get("started_at"))
    if started is not None:
        return f"Meeting {started.strftime('%Y-%m-%d %H:%M')}"
    return "Meeting"


def meeting_preview_snippet(
    state: Optional[Mapping[str, Any]] = None,
    transcript_preview: str = "",
    *,
    max_chars: int = 240,
) -> str:
    """Return a compact single-line preview for a meeting list/detail row."""
    raw = ""
    if isinstance(state, Mapping):
        raw = str(state.get("rolling_summary") or "").strip()
        if not raw:
            topic = state.get("topic")
            if isinstance(topic, Mapping):
                raw = str(topic.get("current") or "").strip()
    if not raw:
        raw = str(transcript_preview or "").strip()
    if not raw:
        return ""
    compact = " ".join(raw.split())
    if len(compact) <= max_chars:
        return compact
    return compact[: max(1, max_chars - 1)].rstrip() + "…"
