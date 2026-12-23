"""Inspect and export retained application log records."""
from __future__ import annotations

import argparse
import logging
import re
from collections import deque
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

_RECORD = re.compile(rb"^(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2},\d{3} - ")
_RECORD_LEVEL = re.compile(
    rb"^(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2},\d{3} - ([A-Z]+) - "
)

#: Default byte cap for in-app log viewer rendering (exports are always untruncated).
DEFAULT_VIEW_MAX_BYTES = 512 * 1024

LEVEL_ALL = "all"
LEVEL_WARNINGS = "warnings"
LEVEL_ERRORS = "errors"
#: Warnings without the errors, for a filter that counts the two apart.
LEVEL_WARNINGS_ONLY = "warnings_only"

_WARNING_LEVELS = frozenset({"WARNING", "WARN", "ERROR", "CRITICAL"})
_ERROR_LEVELS = frozenset({"ERROR", "CRITICAL"})

_ENTRY = re.compile(
    r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}),\d{3} - ([A-Z]+) - (.*?) - (.*)$",
    re.DOTALL,
)

#: Logger name prefixes to the part of the app they belong to, most specific
#: first. Each ends in a dot so it can't match half a name.
_AREAS = (
    ("services.runtime.transcription.", "Dictation"),
    ("services.runtime.meeting.", "Meetings"),
    ("services.runtime.models.", "Speech"),
    ("services.runtime.remote.", "Remote"),
    ("services.speech.", "Speech"),
    ("services.local_asr.", "Speech"),
    ("transcriber.", "Speech"),
    ("services.audio.", "Recorder"),
    ("services.storage.", "Storage"),
    ("services.remote_asr.", "Remote"),
    ("services.remote_history.", "Remote"),
    ("services.remote_records.", "Remote"),
    ("services.update.", "Updates"),
    ("services.ai.", "AI"),
    ("services.cleanup.", "Cleanup"),
    ("services.input.", "Shortcuts"),
    ("services.actions.", "Actions"),
    ("services.automation.", "Automation"),
    ("services.agent_api.", "Agents"),
    ("services.agent_mcp.", "Agents"),
    ("services.plugins.", "Plugins"),
    ("services.walkthrough.", "Walkthrough"),
    ("services.", "App"),
    ("meeting.", "Meetings"),
    ("ui_qt.", "Window"),
    ("root.", "App"),
    ("__main__.", "App"),
)


@dataclass(frozen=True)
class LogDaySummary:
    """Summary of retained log entries for one local calendar day."""

    day: date
    record_count: int
    line_count: int
    warning_count: int
    error_count: int
    byte_count: int = 0
    #: Size of the warning and error records alone.
    problem_bytes: int = 0


@dataclass(frozen=True)
class LogEntry:
    """One record split into the parts a list shows. ``raw`` is the text as written."""

    raw: str
    day: str
    time: str
    level: str
    area: str
    message: str
    #: Continuation lines, usually a traceback.
    detail: str

    @property
    def is_error(self) -> bool:
        return self.level in {"ERROR", "CRITICAL"}

    @property
    def is_warning(self) -> bool:
        return self.level in {"WARNING", "WARN"}


@dataclass(frozen=True)
class LogReadResult:
    """Bounded slice of log text ready for viewer display or clipboard copy."""

    text: str
    total_records: int
    shown_records: int
    total_lines: int
    shown_lines: int
    truncated: bool
    total_bytes: int


@dataclass(frozen=True)
class ExportLogsResult:
    """Outcome of exporting retained logs to a text file."""

    path: Path
    line_count: int
    byte_count: int
    included_crash_log: bool


def flush_logging_handlers() -> None:
    """Flush active root logging handlers so recent entries are readable on disk."""
    for handler in list(logging.getLogger().handlers):
        try:
            handler.flush()
        except Exception:
            continue


def iter_log_files(log_file: Path) -> list[Path]:
    """Return existing retained log files oldest-first (backups, then active log)."""
    prefix = log_file.name + "."
    backups = sorted(
        (
            p
            for p in log_file.parent.glob(prefix + "*")
            if p.is_file()
            and p.name[len(prefix) :].isascii()
            and p.name[len(prefix) :].isdigit()
        ),
        key=lambda p: int(p.name[len(prefix) :]),
        reverse=True,
    )
    files = list(backups)
    if log_file.is_file():
        files.append(log_file)
    return files


def crash_log_path(log_file: Path) -> Path:
    """Return the crash-dump file kept beside ``log_file``."""
    return log_file.with_suffix(".crash.log")


def has_crash_log(log_file: Path) -> bool:
    """Return True when a non-empty crash log exists beside ``log_file``."""
    path = crash_log_path(log_file)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def crash_report_count(log_file: Path) -> int:
    """How many crash dumps the crash log holds; it stamps none of them with a date."""
    try:
        raw = crash_log_path(log_file).read_bytes()
    except OSError:
        return 0
    return len(re.findall(rb"^(?:Windows fatal exception|Fatal Python error):", raw, re.M))


CRASH_LOG_HEADING = "=== Crash log (openwhisper.crash.log) ==="


def _parse_header(line: bytes) -> tuple[date, str] | None:
    """Extract ``(local_date, level)`` from a timestamped log record header."""
    level_match = _RECORD_LEVEL.match(line)
    if level_match is not None:
        try:
            return (
                date.fromisoformat(level_match[1].decode("ascii")),
                level_match[2].decode("ascii"),
            )
        except ValueError:
            return None
    match = _RECORD.match(line)
    if match is None:
        return None
    try:
        return date.fromisoformat(match[1].decode("ascii")), ""
    except ValueError:
        return None


def _date_matches(
    record_day: date | None,
    start: date | None,
    end: date | None,
    days: Collection[date] | None,
) -> bool:
    if days is not None:
        return record_day in days
    if start is None and end is None:
        return True
    if record_day is None:
        return False
    if start is not None and record_day < start:
        return False
    if end is not None and record_day > end:
        return False
    return True


def _level_matches(level: str, level_filter: str) -> bool:
    if level_filter == LEVEL_ALL or not level_filter:
        return True
    if level_filter == LEVEL_WARNINGS:
        return level in _WARNING_LEVELS
    if level_filter == LEVEL_ERRORS:
        return level in _ERROR_LEVELS
    if level_filter == LEVEL_WARNINGS_ONLY:
        return level in _WARNING_LEVELS - _ERROR_LEVELS
    return True


def _iter_records(
    log_file: Path,
) -> Iterator[tuple[date | None, str, list[bytes]]]:
    """Yield ``(day, level, lines)`` oldest-first across all retained log files."""
    current_day: date | None = None
    current_level = ""
    current_lines: list[bytes] = []

    for path in iter_log_files(log_file):
        try:
            stream = path.open("rb")
        except OSError:
            continue
        with stream:
            for line in stream:
                header = _parse_header(line)
                if header is not None:
                    if current_lines:
                        yield current_day, current_level, current_lines
                    current_day, current_level = header
                    current_lines = [line]
                else:
                    current_lines.append(line)
    if current_lines:
        yield current_day, current_level, current_lines


def area_name(logger_name: str) -> str:
    """The part of the app a logger belongs to; a library keeps its own name."""
    for prefix, area in _AREAS:
        if f"{logger_name}.".startswith(prefix):
            return area
    return logger_name.partition(".")[0]


def parse_entries(text: str) -> list[LogEntry]:
    """Split log text, such as ``LogReadResult.text``, into its records.

    Lines before the first timestamp, as when a long record was cut to fit,
    become an entry of their own with no time or level.
    """
    entries: list[LogEntry] = []
    lines: list[str] = []

    def close() -> None:
        if not lines:
            return
        raw = "\n".join(lines) + "\n"
        head = _ENTRY.match(lines[0])
        detail = "\n".join(lines[1:]).rstrip()
        if head is None:
            entries.append(LogEntry(raw, "", "", "", "", lines[0], detail))
        else:
            day, clock, level, name, message = head.groups()
            entries.append(
                LogEntry(raw, day, clock, level, area_name(name), message, detail)
            )
        lines.clear()

    # Not splitlines(): a message may hold separators only that would break on.
    for line in text.removesuffix("\n").split("\n") if text else ():
        line = line.removesuffix("\r")
        if _ENTRY.match(line):
            close()
        lines.append(line)
    close()
    return entries


def matching_text(
    log_file: Path,
    *,
    start: date | None = None,
    end: date | None = None,
    days: Collection[date] | None = None,
    level_filter: str = LEVEL_ALL,
    search: str = "",
) -> list[str]:
    """Every matching record's text, oldest first and never cut.

    Bytes that aren't UTF-8 survive a round trip through ``encode_log_text``.
    """
    return [
        b"".join(lines).decode("utf-8", errors="surrogateescape")
        for lines in _iter_matching_records(
            log_file,
            start=start,
            end=end,
            days=days,
            level_filter=level_filter,
            search=search,
        )
    ]


def encode_log_text(text: str) -> bytes:
    """Undo the decoding of ``matching_text``."""
    return text.encode("utf-8", errors="surrogateescape")


def _iter_matching_records(
    log_file: Path,
    *,
    start: date | None = None,
    end: date | None = None,
    days: Collection[date] | None = None,
    level_filter: str = LEVEL_ALL,
    search: str = "",
) -> Iterator[list[bytes]]:
    """Yield each matching record's raw lines (header + continuation lines)."""
    needle = search.strip().lower().encode("utf-8") if search.strip() else b""
    for record_day, level, lines in _iter_records(log_file):
        if not _date_matches(record_day, start, end, days):
            continue
        if not _level_matches(level, level_filter):
            continue
        if needle and not any(needle in line.lower() for line in lines):
            continue
        yield lines


def log_day_summaries(log_file: Path) -> list[LogDaySummary]:
    """Return per-day record, line, warning, and error counts (oldest first)."""
    counts: dict[date, list[int]] = {}
    for record_day, level, lines in _iter_records(log_file):
        if record_day is None:
            continue
        bucket = counts.get(record_day)
        if bucket is None:
            bucket = [0, 0, 0, 0, 0, 0]
            counts[record_day] = bucket
        size = sum(map(len, lines))
        bucket[0] += 1
        bucket[1] += len(lines)
        bucket[4] += size
        if level in _WARNING_LEVELS:
            bucket[5] += size
        if level in {"WARNING", "WARN"}:
            bucket[2] += 1
        elif level in _ERROR_LEVELS:
            bucket[3] += 1
    return [
        LogDaySummary(
            day=day,
            record_count=vals[0],
            line_count=vals[1],
            warning_count=vals[2],
            error_count=vals[3],
            byte_count=vals[4],
            problem_bytes=vals[5],
        )
        for day, vals in sorted(counts.items())
    ]


def available_log_dates(log_file: Path) -> list[date]:
    """Return sorted local calendar dates present in retained log files."""
    return [summary.day for summary in log_day_summaries(log_file)]


def records_for_dates(
    log_file: Path,
    start: date | None = None,
    end: date | None = None,
    *,
    days: Collection[date] | None = None,
) -> Iterator[bytes]:
    """Yield raw log lines oldest-first for a date range or set of local days."""
    for lines in _iter_matching_records(log_file, start=start, end=end, days=days):
        yield from lines


def records_for_day(log_file: Path, day: date) -> Iterator[bytes]:
    """Read oldest first, keeping multiline tracebacks with their timestamp."""
    return records_for_dates(log_file, days={day})


def read_logs(
    log_file: Path,
    *,
    start: date | None = None,
    end: date | None = None,
    days: Collection[date] | None = None,
    level_filter: str = LEVEL_ALL,
    search: str = "",
    max_bytes: int | None = DEFAULT_VIEW_MAX_BYTES,
) -> LogReadResult:
    """Read matching retained logs, keeping the newest records within ``max_bytes``."""
    kept: deque[tuple[bytes, int]] = deque()
    kept_bytes = 0
    kept_lines = 0
    total_records = 0
    total_lines = 0
    total_bytes = 0
    truncated = False

    for lines in _iter_matching_records(
        log_file,
        start=start,
        end=end,
        days=days,
        level_filter=level_filter,
        search=search,
    ):
        blob = b"".join(lines)
        line_count = len(lines)
        blob_len = len(blob)
        total_records += 1
        total_lines += line_count
        total_bytes += blob_len

        if max_bytes is not None and blob_len > max_bytes:
            # Keep the tail of an oversized single record so the latest lines show.
            kept.clear()
            tail = blob[-max_bytes:]
            kept.append((tail, tail.count(b"\n") + (0 if tail.endswith(b"\n") else 1)))
            kept_bytes = len(tail)
            kept_lines = kept[0][1]
            truncated = True
            continue

        kept.append((blob, line_count))
        kept_bytes += blob_len
        kept_lines += line_count
        if max_bytes is not None:
            while len(kept) > 1 and kept_bytes > max_bytes:
                dropped_blob, dropped_lines = kept.popleft()
                kept_bytes -= len(dropped_blob)
                kept_lines -= dropped_lines
                truncated = True

    text = b"".join(blob for blob, _ in kept).decode("utf-8", errors="replace")
    return LogReadResult(
        text=text,
        total_records=total_records,
        shown_records=len(kept),
        total_lines=total_lines,
        shown_lines=kept_lines,
        truncated=truncated,
        total_bytes=total_bytes,
    )


def read_crash_log(
    log_file: Path, *, max_bytes: int | None = DEFAULT_VIEW_MAX_BYTES
) -> LogReadResult:
    """Read the undated native crash log beside ``log_file``."""
    path = crash_log_path(log_file)
    try:
        raw = path.read_bytes()
    except OSError:
        return LogReadResult("", 0, 0, 0, 0, False, 0)
    if not raw:
        return LogReadResult("", 0, 0, 0, 0, False, 0)

    total_bytes = len(raw)
    total_lines = raw.count(b"\n") + (0 if raw.endswith(b"\n") else 1)
    truncated = False
    view_bytes = raw
    if max_bytes is not None and total_bytes > max_bytes:
        view_bytes = raw[-max_bytes:]
        newline = view_bytes.find(b"\n")
        if newline != -1 and newline + 1 < len(view_bytes):
            view_bytes = view_bytes[newline + 1 :]
        truncated = True
    shown_lines = view_bytes.count(b"\n") + (0 if view_bytes.endswith(b"\n") else 1)
    return LogReadResult(
        text=view_bytes.decode("utf-8", errors="replace"),
        total_records=1,
        shown_records=1,
        total_lines=total_lines,
        shown_lines=shown_lines,
        truncated=truncated,
        total_bytes=total_bytes,
    )


def default_export_filename(
    start: date | None,
    end: date | None,
    *,
    crash_only: bool = False,
) -> str:
    """Build a descriptive default filename for an exported log text file."""
    if crash_only:
        return "openwhisper-crash-log.txt"
    if start is not None and end is not None:
        if start == end:
            return f"openwhisper-logs-{start.isoformat()}.txt"
        return f"openwhisper-logs-{start.isoformat()}_to_{end.isoformat()}.txt"
    if start is not None:
        return f"openwhisper-logs-from-{start.isoformat()}.txt"
    if end is not None:
        return f"openwhisper-logs-until-{end.isoformat()}.txt"
    return "openwhisper-logs-all.txt"


def write_log_text(output: Path, text: str, *, log_file: Path) -> ExportLogsResult:
    """Save text that was already read and checked, replacing ``output``.

    Raises:
        ValueError: ``output`` is one of the logs the text came from.
    """
    kept = [*iter_log_files(log_file), log_file, crash_log_path(log_file)]
    if output.resolve() in {path.resolve() for path in kept}:
        raise ValueError("That is one of OpenWhisper's own log files. Choose another name.")
    data = encode_log_text(text)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)
    return ExportLogsResult(
        path=output,
        line_count=text.count("\n") + (0 if not text or text.endswith("\n") else 1),
        byte_count=len(data),
        included_crash_log=CRASH_LOG_HEADING in text,
    )


def export_logs(
    log_file: Path,
    output: Path,
    *,
    start: date | None = None,
    end: date | None = None,
    days: Collection[date] | None = None,
    level_filter: str = LEVEL_ALL,
    search: str = "",
    include_crash_log: bool = False,
    crash_only: bool = False,
    overwrite: bool = False,
) -> ExportLogsResult:
    """Write all matching retained log entries to ``output`` without truncation."""
    crash_bytes = b""
    if include_crash_log or crash_only:
        cpath = crash_log_path(log_file)
        try:
            if cpath.is_file():
                crash_bytes = cpath.read_bytes()
        except OSError:
            crash_bytes = b""

    records = (
        iter(())
        if crash_only
        else _iter_matching_records(
            log_file,
            start=start,
            end=end,
            days=days,
            level_filter=level_filter,
            search=search,
        )
    )
    first_record = next(records, None)
    if first_record is None and not crash_bytes:
        raise ValueError("No retained log entries matched the selected dates and filters.")

    output.parent.mkdir(parents=True, exist_ok=True)
    mode = "wb" if overwrite else "xb"
    line_count = 0
    byte_count = 0
    included_crash = False

    destination = output.open(mode)
    try:
        with destination:
            if first_record is not None:
                for line in first_record:
                    destination.write(line)
                    line_count += 1
                    byte_count += len(line)
                for record in records:
                    for line in record:
                        destination.write(line)
                        line_count += 1
                        byte_count += len(line)
            if crash_bytes:
                header = f"{CRASH_LOG_HEADING}\n".encode("ascii")
                if byte_count:
                    header = b"\n" + header
                destination.write(header)
                destination.write(crash_bytes)
                byte_count += len(header) + len(crash_bytes)
                line_count += header.count(b"\n") + crash_bytes.count(b"\n") + (
                    0 if crash_bytes.endswith(b"\n") else 1
                )
                included_crash = True
    except OSError:
        if not overwrite:
            output.unlink(missing_ok=True)
        raise

    return ExportLogsResult(
        path=output,
        line_count=line_count,
        byte_count=byte_count,
        included_crash_log=included_crash,
    )


def main(argv=None) -> int:
    from config import config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", help="Local date (YYYY-MM-DD) or yesterday")
    parser.add_argument(
        "output", type=Path, help="New text file for the raw log records"
    )
    args = parser.parse_args(argv)
    try:
        day = (
            date.today() - timedelta(days=1)
            if args.day == "yesterday"
            else date.fromisoformat(args.day)
        )
    except ValueError:
        parser.error("Use yesterday or a date in YYYY-MM-DD format")
    try:
        export_logs(Path(config.LOG_FILE), args.output, days={day}, overwrite=False)
    except ValueError:
        parser.error(f"No retained log entries for {day}")
    except OSError as exc:
        parser.error(str(exc))
    return 0
