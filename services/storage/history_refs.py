"""Human-friendly history references (``R-001``, ``U-001``, ``W-001``) and lookup helpers.

Mirrors ``meeting/refs.py`` (``M-001``) and ``services/walkthrough/library.py``
(``W-001``) so every local OpenWhisper record carries an unambiguous, easy to
read short reference usable in chat and MCP tools:

* Quick records (dictation, command, transform, action, failed recording):
  ``R-001``, ``R-002``, …
* Uploads (transcribed audio/video files):
  ``U-001``, ``U-002``, …
* Walkthrough history rows (carrying the walkthrough's own number):
  ``W-001``, ``W-002``, …
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

from sqlalchemy import func, select

from services.storage.history_calendar import FILE, WALKTHROUGH_KIND, classify_source

QUICK_RECORD_PREFIX = "R"
UPLOAD_PREFIX = "U"
WALKTHROUGH_PREFIX = "W"
VALID_PREFIXES = frozenset({QUICK_RECORD_PREFIX, UPLOAD_PREFIX, WALKTHROUGH_PREFIX})
AUTO_NUMBERED_PREFIXES = frozenset({QUICK_RECORD_PREFIX, UPLOAD_PREFIX})

#: Canonical UUIDs must never be parsed as short refs.
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

#: Flexible positive integer reference syntax per kind.
_QUICK_RECORD_REF = re.compile(
    r"^#?(?:r(?:ec(?:ord)?)?|dict(?:ation)?)[-_\s#]?0*([1-9]\d{0,8})$",
    re.IGNORECASE,
)
_UPLOAD_REF = re.compile(
    r"^#?(?:u(?:pload)?|file)[-_\s#]?0*([1-9]\d{0,8})$",
    re.IGNORECASE,
)
_WALKTHROUGH_REF = re.compile(
    r"^#?(?:w(?:alkthrough|t)?)[-_\s#]?0*([1-9]\d{0,8})$",
    re.IGNORECASE,
)

_LATEST_ALIASES = frozenset({"latest", "last"})


def transcription_ref_prefix(
    source_name: Optional[str],
    entry_kind: Optional[str] = None,
) -> str:
    """Return ``'R'`` (quick record), ``'U'`` (upload), or ``'W'`` (walkthrough)."""
    kind = entry_kind.strip().lower() if isinstance(entry_kind, str) else ""
    if kind == WALKTHROUGH_KIND:
        return WALKTHROUGH_PREFIX
    bucket, _label = classify_source(source_name, entry_kind)
    return UPLOAD_PREFIX if bucket == FILE else QUICK_RECORD_PREFIX


def format_transcription_ref(prefix: Optional[str], number: int | None) -> str:
    """User-facing reference label for a local history row, e.g. ``R-001`` or ``U-001``."""
    if not isinstance(prefix, str):
        return ""
    code = prefix.strip().upper()
    if code not in VALID_PREFIXES or type(number) is not int or number < 1:
        return ""
    return f"{code}-{number:03d}"


def parse_transcription_ref(value: object) -> Optional[tuple[str, int]]:
    """Parse ``R-001``, ``U-001``, ``W-001`` (and aliases) into ``(prefix, number)``.

    Bare integers and ``#001`` are intentionally rejected here because quick
    records (``R``) and uploads (``U``) share the ``transcription_history``
    table with independent numbering sequences.
    """
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or _UUID_RE.fullmatch(token):
        return None
    for prefix, pattern in (
        (QUICK_RECORD_PREFIX, _QUICK_RECORD_REF),
        (UPLOAD_PREFIX, _UPLOAD_REF),
        (WALKTHROUGH_PREFIX, _WALKTHROUGH_REF),
    ):
        match = pattern.fullmatch(token)
        if match:
            return prefix, int(match.group(1))
    return None


def is_latest_alias(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() in _LATEST_ALIASES


def entry_ref(entry: Any) -> str:
    """Return the ``R-001`` / ``U-001`` / ``W-001`` ref for a local entry, else ``''``."""
    if entry is None:
        return ""
    if isinstance(entry, Mapping):
        if entry.get("origin_device_id") is not None or entry.get("stored_on"):
            return ""
        raw_ref = entry.get("ref")
        if isinstance(raw_ref, str) and raw_ref.strip():
            return raw_ref.strip()
        return format_transcription_ref(entry.get("ref_prefix"), entry.get("record_number"))
    if getattr(entry, "origin_device_id", None) is not None or getattr(entry, "stored_on", None):
        return ""
    return format_transcription_ref(
        getattr(entry, "ref_prefix", None),
        getattr(entry, "record_number", None),
    )


def assign_transcription_numbers(
    rows: Sequence[Mapping[str, Any]],
    *,
    reserved_through: Mapping[str, int] | None = None,
) -> dict[str, tuple[str, int]]:
    """Assign legacy numbers during migration, skipping previously issued ranges.

    Rows with a saved valid ``ref_prefix`` and positive ``record_number`` keep
    them. Unnumbered legacy or fixture local rows receive deterministic
    chronological numbers per prefix (``R`` and ``U`` independently, oldest
    first, breaking ties by ``id``) without mutating the database. Remote
    copies (``origin_device_id`` set) are excluded, and unnumbered walkthrough
    rows are left unnumbered so they never consume ``R``/``U`` numbers.
    """
    local = [row for row in rows if row.get("origin_device_id") is None]
    local.sort(
        key=lambda row: (
            str(row.get("timestamp") or ""),
            str(row.get("id") or ""),
        )
    )
    assigned: dict[str, tuple[str, int]] = {}
    used: dict[str, set[int]] = {prefix: set() for prefix in VALID_PREFIXES}
    unnumbered: list[tuple[str, str]] = []

    for row in local:
        rid = str(row.get("id") or "")
        if not rid:
            continue
        raw_prefix = row.get("ref_prefix")
        saved_prefix = (
            raw_prefix.strip().upper()
            if isinstance(raw_prefix, str) and raw_prefix.strip().upper() in VALID_PREFIXES
            else None
        )
        raw_num = row.get("record_number")
        saved_num = raw_num if type(raw_num) is int and raw_num >= 1 else None
        if saved_prefix is not None and saved_num is not None and saved_num not in used[saved_prefix]:
            assigned[rid] = (saved_prefix, saved_num)
            used[saved_prefix].add(saved_num)
            continue

        derived = saved_prefix or transcription_ref_prefix(
            row.get("source_name"),
            row.get("entry_kind"),
        )
        if derived in AUTO_NUMBERED_PREFIXES:
            unnumbered.append((rid, derived))

    next_candidate = {
        prefix: (reserved_through or {}).get(prefix, 0) + 1
        for prefix in AUTO_NUMBERED_PREFIXES
    }
    for rid, prefix in unnumbered:
        candidate = next_candidate[prefix]
        while candidate in used[prefix]:
            candidate += 1
        assigned[rid] = (prefix, candidate)
        used[prefix].add(candidate)
        next_candidate[prefix] = candidate + 1

    return assigned


def allocate_reference(execute, prefix: str, requested: int | None = None) -> int:
    """Reserve a number in the same SQLite write transaction as its record.

    The first statement takes the writer lock. Even concurrent app instances
    cannot see the same number, and rollback undoes the reservation. This
    also works on SQLite versions without RETURNING.
    """
    if requested is not None and (type(requested) is not int or requested < 1):
        raise ValueError("Expected a positive reference number")
    result = execute(
        "INSERT INTO reference_counters(prefix, last_number) VALUES (:prefix, COALESCE(:n, 1)) "
        "ON CONFLICT(prefix) DO UPDATE SET last_number = COALESCE(:n, last_number + 1) "
        "WHERE :n IS NULL OR last_number < :n",
        {"prefix": prefix, "n": requested},
    )
    if not result.rowcount:
        raise ValueError(f"{prefix}-{requested:03d} has already been reserved")
    return execute(
        "SELECT last_number FROM reference_counters WHERE prefix = ?", (prefix,)
    ).fetchone()[0]


def resolve_transcription_id_in_conn(
    conn: Any,
    table: Any,
    ref: object,
    *,
    include_remote: bool = False,
) -> Optional[str]:
    """Resolve a canonical UUID, short ref (``R-001`` / ``U-001`` / ``W-001``), or ``latest``.

    Returns the canonical ``transcription_history.id`` or ``None`` if not found.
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

    # 2. Latest / last transcription in scope.
    if is_latest_alias(token):
        order_newest = (
            func.coalesce(func.julianday(table.c.timestamp), 0.0).desc(),
            table.c.id.asc(),
        )
        latest_stmt = select(table.c.id)
        if not include_remote:
            latest_stmt = latest_stmt.where(table.c.origin_device_id.is_(None))
        latest_row = conn.execute(latest_stmt.order_by(*order_newest).limit(1)).first()
        return str(latest_row[0]) if latest_row is not None else None

    # 3. Human reference number (local rows only).
    parsed = parse_transcription_ref(token)
    if parsed is None:
        return None
    prefix, wanted = parsed
    direct = conn.execute(
        select(table.c.id)
        .where(
            table.c.origin_device_id.is_(None),
            table.c.ref_prefix == prefix,
            table.c.record_number == wanted,
        )
        .limit(1)
    ).first()
    return str(direct[0]) if direct is not None else None
