from datetime import date

import pytest

from config import config
from services.system.log_export import (
    LEVEL_ERRORS,
    LEVEL_WARNINGS,
    available_log_dates,
    crash_log_path,
    default_export_filename,
    export_logs,
    has_crash_log,
    log_day_summaries,
    main,
    read_crash_log,
    read_logs,
    records_for_dates,
    records_for_day,
)


def _write_sample_logs(tmp_path):
    log = tmp_path / "openwhisper.log"
    day1 = (
        b"2026-11-29 10:00:00,000 - INFO - app - boot day 1\n"
        b"2026-11-29 10:05:00,000 - WARNING - audio - mic slow\n"
    )
    day2_first = b"2026-11-30 17:30:11,000 - ERROR - recorder - stopped\n"
    day2_trace = b"Traceback (most recent call last):\n  RuntimeError: capture failed\n"
    day2_last = b"2026-11-30 17:31:00,000 - INFO - app - restarted\n"
    day3 = (
        b"2026-12-01 08:00:00,000 - INFO - app - started again\n"
        b"2026-12-01 08:02:00,000 - ERROR - walkthrough - save failed\n"
    )
    (tmp_path / "openwhisper.log.2").write_bytes(day1 + day2_first + day2_trace)
    (tmp_path / "openwhisper.log.1").write_bytes(day2_last)
    log.write_bytes(day3)
    return log, day2_first + day2_trace + day2_last


def test_previous_day_survives_relaunch_and_rotation(tmp_path, monkeypatch):
    log, day2_expected = _write_sample_logs(tmp_path)
    monkeypatch.setattr(config, "LOG_FILE", str(log))
    output = tmp_path / "incident.txt"
    assert main(["2026-11-30", str(output)]) == 0
    assert output.read_bytes() == day2_expected
    with pytest.raises(SystemExit):
        main(["2026-11-30", str(output)])
    assert list(records_for_day(log, date(2026, 11, 28))) == []


def test_day_summaries_and_available_dates(tmp_path):
    log, _ = _write_sample_logs(tmp_path)
    assert available_log_dates(log) == [
        date(2026, 11, 29),
        date(2026, 11, 30),
        date(2026, 12, 1),
    ]
    summaries = log_day_summaries(log)
    assert [(s.day, s.record_count, s.line_count, s.warning_count, s.error_count) for s in summaries] == [
        (date(2026, 11, 29), 2, 2, 1, 0),
        (date(2026, 11, 30), 2, 4, 0, 1),
        (date(2026, 12, 1), 2, 2, 0, 1),
    ]


def test_records_for_dates_range_and_all(tmp_path):
    log, _ = _write_sample_logs(tmp_path)
    two_days = b"".join(
        records_for_dates(log, start=date(2026, 11, 29), end=date(2026, 11, 30))
    )
    assert b"boot day 1" in two_days
    assert b"capture failed" in two_days
    assert b"restarted" in two_days
    assert b"started again" not in two_days

    everything = b"".join(records_for_dates(log))
    assert b"boot day 1" in everything
    assert b"save failed" in everything


def test_read_logs_filters_level_and_search_keeping_tracebacks(tmp_path):
    log, _ = _write_sample_logs(tmp_path)

    warnings = read_logs(log, level_filter=LEVEL_WARNINGS)
    assert "mic slow" in warnings.text
    assert "capture failed" in warnings.text
    assert "save failed" in warnings.text
    assert "boot day 1" not in warnings.text

    errors = read_logs(log, level_filter=LEVEL_ERRORS)
    assert "mic slow" not in errors.text
    assert "capture failed" in errors.text
    assert "save failed" in errors.text

    # Searching inside a traceback line retains the full timestamped record header too.
    searched = read_logs(log, search="CAPTURE FAILED")
    assert searched.total_records == 1
    assert "2026-11-30 17:30:11,000 - ERROR - recorder - stopped" in searched.text
    assert "RuntimeError: capture failed" in searched.text


def test_read_logs_truncates_to_latest_records_when_over_budget(tmp_path):
    log = tmp_path / "openwhisper.log"
    lines = [
        f"2026-12-01 09:00:{i:02d},000 - INFO - app - entry number {i:02d} padding\n".encode()
        for i in range(40)
    ]
    log.write_bytes(b"".join(lines))

    result = read_logs(log, max_bytes=300)
    assert result.truncated is True
    assert result.total_records == 40
    assert result.shown_records < 40
    assert "entry number 39" in result.text
    assert "entry number 00" not in result.text


def test_crash_log_read_and_export_inclusion(tmp_path):
    log, day2_expected = _write_sample_logs(tmp_path)
    assert not has_crash_log(log)

    crash = crash_log_path(log)
    crash.write_text("Fatal Python error: Segmentation fault\nThread 0x1\n", encoding="utf-8")
    assert has_crash_log(log)

    crash_view = read_crash_log(log)
    assert "Segmentation fault" in crash_view.text
    assert crash_view.total_lines == 2

    out = tmp_path / "bundle.txt"
    exported = export_logs(
        log,
        out,
        start=date(2026, 11, 30),
        end=date(2026, 11, 30),
        include_crash_log=True,
        overwrite=True,
    )
    assert exported.included_crash_log is True
    written = out.read_bytes()
    assert written.startswith(day2_expected)
    assert b"=== Crash log (openwhisper.crash.log) ===" in written
    assert b"Segmentation fault" in written


def test_export_logs_errors_when_nothing_matches(tmp_path):
    log, _ = _write_sample_logs(tmp_path)
    out = tmp_path / "empty.txt"
    with pytest.raises(ValueError, match="No retained log entries"):
        export_logs(log, out, days={date(2025, 1, 1)}, overwrite=True)
    assert not out.exists()


def test_default_export_filename():
    assert default_export_filename(date(2026, 11, 30), date(2026, 11, 30)) == (
        "openwhisper-logs-2026-11-30.txt"
    )
    assert default_export_filename(date(2026, 11, 29), date(2026, 12, 1)) == (
        "openwhisper-logs-2026-11-29_to_2026-12-01.txt"
    )
    assert default_export_filename(None, None) == "openwhisper-logs-all.txt"
    assert default_export_filename(None, None, crash_only=True) == (
        "openwhisper-crash-log.txt"
    )


def test_parse_entries_splits_columns_and_keeps_raw_text():
    from services.system.log_export import parse_entries

    text = (
        "cut tail of a record\n"
        "2026-12-01 09:00:00,000 - ERROR - services.audio.recorder - a - b failed\n"
        "Traceback (most recent call last):\n"
        "  boom\n"
        "2026-12-01 09:00:01,000 - INFO - httpx - ok\n"
    )
    tail, error, info = parse_entries(text)
    assert (tail.message, tail.time) == ("cut tail of a record", "")
    assert (error.time, error.area, error.message) == ("09:00:00", "Recorder", "a - b failed")
    assert error.detail == "Traceback (most recent call last):\n  boom"
    assert (info.area, info.is_error) == ("httpx", False)
    assert tail.raw + error.raw + info.raw == text
    assert parse_entries("") == []
