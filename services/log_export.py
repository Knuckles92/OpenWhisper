"""Export retained application log records for one local calendar day."""
from __future__ import annotations

import argparse
import re
from datetime import date, timedelta
from pathlib import Path

_RECORD = re.compile(rb"^(\d{4}-\d{2}-\d{2}) \d{2}:\d{2}:\d{2},\d{3} - ")


def records_for_day(log_file: Path, day: date):
    """Read oldest first, keeping multiline tracebacks with their timestamp."""
    prefix = log_file.name + "."
    backups = sorted((p for p in log_file.parent.glob(prefix + "*")
                      if p.name[len(prefix):].isascii() and p.name[len(prefix):].isdigit()),
                     key=lambda p: int(p.name[len(prefix):]), reverse=True)
    wanted = day.isoformat().encode("ascii")
    include = False
    for path in [*backups, log_file]:
        try:
            stream = path.open("rb")
        except FileNotFoundError:
            continue
        with stream:
            for line in stream:
                match = _RECORD.match(line)
                if match:
                    include = match[1] == wanted
                if include:
                    yield line


def main(argv=None) -> int:
    from config import config

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", help="Local date (YYYY-MM-DD) or yesterday")
    parser.add_argument("output", type=Path, help="New text file for the raw log records")
    args = parser.parse_args(argv)
    try:
        day = date.today() - timedelta(days=1) if args.day == "yesterday" else date.fromisoformat(args.day)
    except ValueError:
        parser.error("Use yesterday or a date in YYYY-MM-DD format")
    lines = records_for_day(Path(config.LOG_FILE), day)
    try:
        first = next(lines, None)
        if first is None:
            parser.error(f"No retained log entries for {day}")
        destination = args.output.open("xb")
        try:
            with destination:
                destination.write(first)
                destination.writelines(lines)
        except OSError:
            args.output.unlink(missing_ok=True)
            raise
    except OSError as exc:
        parser.error(str(exc))
    finally:
        lines.close()
    return 0
