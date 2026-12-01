from datetime import date

import pytest

from config import config
from services.log_export import main, records_for_day


def test_previous_day_survives_relaunch_and_rotation(tmp_path, monkeypatch):
    log = tmp_path / "openwhisper.log"
    monkeypatch.setattr(config, "LOG_FILE", str(log))
    first = b"2026-11-30 17:30:11,000 - ERROR - recorder - stopped\n"
    trace = b"Traceback (most recent call last):\n  capture failed\n"
    last = b"2026-11-30 17:31:00,000 - INFO - app - restarted\n"
    (tmp_path / "openwhisper.log.2").write_bytes(
        b"2026-11-29 18:00:00,000 - INFO - app - older\n" + first + trace)
    (tmp_path / "openwhisper.log.1").write_bytes(last)
    log.write_bytes(b"2026-12-01 08:00:00,000 - INFO - app - started again\n")
    output = tmp_path / "incident.txt"
    assert main(["2026-11-30", str(output)]) == 0
    assert output.read_bytes() == first + trace + last
    with pytest.raises(SystemExit):
        main(["2026-11-30", str(output)])
    assert list(records_for_day(log, date(2026, 11, 28))) == []
