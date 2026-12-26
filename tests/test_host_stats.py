"""Persistent Host Stats, SpeechHost stat recording, StatsDialog Host view, and Host Mode toggles."""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PyQt6.QtWidgets import QAbstractButton, QApplication, QLabel, QMessageBox

from services.settings import SettingsKey, settings_manager
from tests.fakes.personalize import assert_wrapped_labels_fit, large_fonts

UTC = timezone.utc
PACIFIC = timezone(timedelta(hours=-7))
TODAY = date(2026, 10, 6)


def _host_stats():
    return importlib.import_module("services.storage.host_stats")


def _local_stats():
    return importlib.import_module("services.storage.dictation_stats")


def _db():
    return importlib.import_module("services.storage.database").db


def _dialog_module():
    return importlib.import_module("ui_qt.dialogs.stats_dialog")


def _at(day: date, hour: int = 12, tz=PACIFIC) -> str:
    return datetime(day.year, day.month, day.day, hour, tzinfo=tz).astimezone(UTC).isoformat()


def _now_offset(days_back: int = 0, hour: int = 12) -> str:
    day = date.today() - timedelta(days=days_back)
    return datetime(day.year, day.month, day.day, hour).astimezone(UTC).isoformat()


def _pump(until, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if until():
            return True
        time.sleep(0.01)
    return until()


@pytest.fixture
def synchronous(monkeypatch):
    module = _dialog_module()
    monkeypatch.setattr(
        module,
        "_run",
        lambda work, token: module._relay().loaded.emit(token, work(), ""),
    )
    return module


# ---- services/host_stats.py ----


def test_host_stats_records_services_speed_clients_and_stays_separate_from_local():
    hs = _host_stats()
    ls = _local_stats()
    hs.reset()
    ls.reset()

    hs.record(
        kind=hs.TRANSCRIBE_KIND,
        device_id="dev-mac",
        device_name="MacBook Pro",
        text="hello from the laptop today",
        audio_seconds=10.0,
        host_seconds=0.5,
        engine_label="Parakeet TDT v3",
        language="en",
        timestamp=_at(TODAY, 10),
    )
    hs.record(
        kind=hs.TRANSCRIBE_KIND,
        device_id="dev-win",
        device_name="Work PC",
        text="two words",
        audio_seconds=4.0,
        host_seconds=0.2,
        engine_label="Whisper turbo",
        language="fr",
        timestamp=_at(TODAY - timedelta(days=1), 14),
    )
    hs.record(
        kind=hs.TEXT_CLEANUP_KIND,
        device_id="dev-mac",
        device_name="MacBook Pro",
        text="Hello from the laptop today.",
        host_seconds=0.4,
        engine_label="gpt-4o-mini",
        timestamp=_at(TODAY, 10),
    )
    hs.record(
        kind=hs.FAST_JUDGE_KIND,
        device_id="dev-mac",
        device_name="MacBook Pro",
        host_seconds=0.15,
        timestamp=_at(TODAY, 10),
    )
    hs.record(
        kind=hs.RECORD_STORED_KIND,
        device_id="dev-mac",
        device_name="MacBook Pro",
        source_key="stored:dictation:rec-1",
        timestamp=_at(TODAY, 10),
    )
    # Duplicate source_key is ignored.
    hs.record(
        kind=hs.RECORD_STORED_KIND,
        device_id="dev-mac",
        device_name="MacBook Pro",
        source_key="stored:dictation:rec-1",
        timestamp=_at(TODAY, 10),
    )
    # Failed request counts as failure, not successful words/requests.
    hs.record(
        kind=hs.TRANSCRIBE_KIND,
        device_id="dev-win",
        device_name="Work PC",
        audio_seconds=2.0,
        host_seconds=0.1,
        success=False,
        timestamp=_at(TODAY, 11),
    )

    # Local dictation stats must remain completely unaffected.
    assert ls.load_summary(today=TODAY, tz=PACIFIC).entries == 0

    summary = hs.load_summary(today=TODAY, tz=PACIFIC)
    assert summary.entries == 6
    assert summary.words_all_time == 7
    assert summary.requests_all_time == 5
    assert summary.client_count == 2
    assert summary.day_streak == 2
    assert summary.longest_streak == 2
    assert summary.served_today is True

    week = summary.period("week")
    assert week.words == 7
    assert week.requests == 5
    assert week.failed_requests == 1
    assert week.transcriptions == 2
    assert week.ai_requests == 2
    assert week.audio_seconds == pytest.approx(14.0)
    assert week.speed_ratio == pytest.approx(20.0)
    assert week.average_decode_seconds == pytest.approx(0.35)
    assert [c.name for c in week.top_clients] == ["MacBook Pro", "Work PC"]
    assert week.top_clients[0].words == 5
    assert week.top_clients[0].requests == 4
    assert week.top_clients[0].speed_ratio == pytest.approx(20.0)
    assert week.top_clients[0].average_decode_seconds == pytest.approx(0.5)
    assert week.top_clients[0].last_active is not None
    assert week.top_clients[1].failed_requests == 1
    assert dict(week.engine_shares) == {"Parakeet TDT v3": 1, "Whisper turbo": 1}
    assert dict(week.language_shares) == {"en": 1, "fr": 1}
    assert week.service("transcribe").count == 2
    assert week.service("transcribe").failed == 1
    assert week.service("text_cleanup").count == 1
    assert week.service("record_stored").count == 1


def test_host_stats_backfills_stored_remote_history_and_meetings_once():
    from services.storage.models import HostStat, MeetingSegment, MeetingSession, TranscriptionHistory

    hs = _host_stats()
    # Start fresh without a marker (simulating upgrading an existing host).
    with _db().get_session() as session:
        session.query(HostStat).delete()
        session.add(TranscriptionHistory(
            id="remote-h1",
            text="Stored dictation from paired laptop.",
            raw_text="stored dictation from paired laptop",
            timestamp=_at(TODAY, 9),
            model="parakeet-v3",
            audio_duration=5.0,
            transcription_time=0.25,
            entry_kind="dictation",
            language="en",
            origin_device_id="dev-1",
            origin_device_name="MacBook Air",
        ))
        # Local entry must NOT be backfilled into host stats.
        session.add(TranscriptionHistory(
            id="local-h1",
            text="Local dictation on this PC.",
            timestamp=_at(TODAY, 9),
            model="parakeet-v3",
            entry_kind="dictation",
            origin_device_id=None,
        ))
        start = datetime(TODAY.year, TODAY.month, TODAY.day, 15, tzinfo=UTC)
        session.add(MeetingSession(
            id="remote-m1",
            title="Client Standup",
            status="ended",
            started_at=start.isoformat(),
            ended_at=(start + timedelta(minutes=20)).isoformat(),
            paused_total_s=60.0,
            host_token="h",
            guest_token="g",
            spool_dir="",
            origin_device_id="dev-1",
            origin_device_name="MacBook Air",
        ))
        session.flush()
        session.add(MeetingSegment(
            id="remote-m1-s1",
            meeting_id="remote-m1",
            channel="mic",
            start_s=0.0,
            end_s=5.0,
            text="quarterly roadmap planning session",
            created_at=start.isoformat(),
        ))

    first = hs.load_summary(today=TODAY, tz=PACIFIC)
    second = hs.load_summary(today=TODAY, tz=PACIFIC)
    assert first.entries == second.entries == 2
    assert first.words_all_time == 9  # 5 + 4
    assert first.period("all").service("transcribe").count == 1
    assert first.period("all").service("meeting").count == 1
    assert first.period("all").service("meeting").audio_seconds == pytest.approx(1140.0)

    # Reset clears host stats and ensures backfill does not re-count old records.
    hs.reset()
    after_reset = hs.load_summary(today=TODAY, tz=PACIFIC)
    assert after_reset.entries == 0


def test_host_stats_resolves_renamed_paired_devices():
    hs = _host_stats()
    hs.reset()
    hs.record(
        kind=hs.TRANSCRIBE_KIND,
        device_id="dev-renamed",
        device_name="OLD-LAPTOP-NAME",
        text="three spoken words",
        timestamp=_at(TODAY, 12),
    )
    settings_manager.save_setting(
        SettingsKey.REMOTE_HOST_DEVICES,
        [{"id": "dev-renamed", "name": "Studio MacBook", "token_sha256": "abc"}],
    )
    summary = hs.load_summary(today=TODAY, tz=PACIFIC)
    assert summary.period("week").top_clients[0].name == "Studio MacBook"


def test_host_stats_requests_only_fallback_when_zero_words():
    hs = _host_stats()
    hs.reset()
    hs.record(
        kind=hs.FAST_JUDGE_KIND,
        device_id="dev-1",
        device_name="ThinkPad",
        host_seconds=0.2,
        timestamp=_at(TODAY, 11),
    )
    summary = hs.load_summary(today=TODAY, tz=PACIFIC)
    assert summary.words_all_time == 0
    assert summary.requests_all_time == 1
    assert summary.activity_unit == "requests"
    week = summary.period("week")
    assert week.bars_unit == "requests"
    assert week.bars[-1][1] == 1


# ---- one day's transcriptions, as the Host Mode page counts them ----


def _served_at(hour: int, minute: int = 0, day: date = TODAY, **fields) -> float:
    """Save a transcription at that Pacific wall time; its epoch seconds."""
    hs = _host_stats()
    moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=PACIFIC)
    row = {"kind": hs.TRANSCRIBE_KIND, "device_id": "dev-mac", "device_name": "MacBook Pro",
           "audio_seconds": 10.0, "host_seconds": 0.5, **fields}
    hs.record(timestamp=moment.astimezone(UTC).isoformat(), **row)
    return moment.timestamp()


def test_a_host_day_is_the_local_days_transcriptions():
    hs = _host_stats()
    hs.reset()
    _served_at(9, 5)
    _served_at(9, 10, device_id="dev-win", device_name="Work PC",
               audio_seconds=30.0, host_seconds=1.0)
    newest = _served_at(9, 40)
    _served_at(10, 20, success=False)
    # Already the 6th in UTC, but still the evening of the 5th here.
    _served_at(23, 30, day=TODAY - timedelta(days=1))
    _served_at(0, 10, day=TODAY + timedelta(days=1))
    _served_at(9, 0, kind=hs.TEXT_CLEANUP_KIND)  # Not a transcription.

    day = hs.load_day(TODAY, PACIFIC)
    assert day.day == TODAY
    assert day.transcriptions == 3 and day.failed == 1
    assert day.audio_seconds == pytest.approx(50.0)
    assert day.host_seconds == pytest.approx(2.0)
    assert day.computers == {
        "dev-mac": hs.ComputerDay(transcriptions=2, audio_seconds=20.0, last_at=newest),
        "dev-win": hs.ComputerDay(transcriptions=1, audio_seconds=30.0,
                                  last_at=newest - 30 * 60),
    }
    # Oldest first, however the rows were saved.
    assert day.speeds(24) == pytest.approx((20.0, 30.0, 20.0))
    assert day.speeds(2) == pytest.approx((30.0, 20.0))
    assert hs.load_day(TODAY + timedelta(days=2), PACIFIC).transcriptions == 0


def test_a_host_days_bars_are_quarter_hours_up_to_now():
    hs = _host_stats()
    hs.reset()
    _served_at(0, 5)
    _served_at(9, 5)
    _served_at(9, 10)
    _served_at(9, 40)
    day = hs.load_day(TODAY, PACIFIC)

    def at(hour, minute):
        return datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, tzinfo=PACIFIC).timestamp()

    # Quiet stretches included, ending with the quarter hour now is in.
    bars = day.per_quarter_hour(at(10, 1))
    assert len(bars) == hs.DAY_BARS and bars[-5:] == (2, 0, 1, 0, 0) and sum(bars) == 3
    # Time moves the bars along without another read.
    assert day.per_quarter_hour(at(13, 16)) == (1,) + (0,) * (hs.DAY_BARS - 1)
    assert sum(day.per_quarter_hour(at(13, 31))) == 0
    # None from before the day began.
    assert day.per_quarter_hour(at(0, 20)) == (1, 0)


def test_a_host_day_reads_a_backfilled_records_local_wall_time():
    hs = _host_stats()
    hs.reset()
    # Remote records stored before Host Stats kept their own stamps, some naive.
    hs.record(kind=hs.TRANSCRIBE_KIND, device_id="dev-mac", timestamp="2026-10-06T00:05:00")
    hs.record(kind=hs.TRANSCRIBE_KIND, device_id="dev-mac", timestamp="2026-10-05T23:55:00")
    hs.record(kind=hs.TRANSCRIBE_KIND, device_id="dev-mac", timestamp="not a time")
    day = hs.load_day(TODAY, PACIFIC)
    assert day.transcriptions == 1
    assert day.served[0][0] == datetime(2026, 10, 6, 0, 5, tzinfo=PACIFIC).timestamp()


def test_v22_database_migrates_to_v23_with_host_stats_table(tmp_path):
    from services.storage.database import SCHEMA_VERSION, DatabaseManager

    path = str(tmp_path / "v22.db")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_version(version) VALUES (22)")
    manager = DatabaseManager(db_path=path)
    try:
        with manager.engine.connect() as conn:
            version = conn.exec_driver_sql("SELECT version FROM schema_version").scalar_one()
            tables = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert version == SCHEMA_VERSION == 24
        assert "host_stats" in tables
    finally:
        manager.close()


# ---- SpeechHost live stat persistence ----


def test_speech_host_persists_transcriptions_and_ai_stats_over_tls(tmp_path):
    from services.remote_asr import client, protocol
    from services.remote_asr.host import DeviceRegistry, SpeechHost
    from services.remote_asr.tls import ensure_host_identity
    from tests.fakes.remote import FakeEngine

    hs = _host_stats()
    hs.reset()
    devices = []
    registry = DeviceRegistry(lambda: list(devices), lambda items: devices.__setitem__(slice(None), items))
    identity = ensure_host_identity(str(tmp_path / "tls"))
    engine = FakeEngine()
    host = SpeechHost(
        engine_provider=lambda: engine,
        registry=registry,
        identity=identity,
        ai_handler=lambda op, header, payload, dev, cancel: {
            "text": "Hello from remote host test.", "model": "gpt-4o-mini",
        },
        ai_capabilities=lambda: {"text_cleanup": True},
        on_stat=hs.record_event,
    )
    host.start(port=0, bind="127.0.0.1", discovery_port=None)
    try:
        code = host.open_pairing()
        paired = client.pair_with_host("127.0.0.1", host.port, code, device_name="Client Mac")
        conn = client.RemoteConnection("127.0.0.1", host.port, paired.token, paired.fingerprint)
        conn.connect()
        try:
            audio = np.zeros(protocol.SAMPLE_RATE, dtype=np.float32)
            reply = conn.request("transcribe", audio=audio, language="en")
            assert reply["text"] == f"heard {protocol.SAMPLE_RATE}"
            ai_reply = conn.request("text_cleanup", text="hello from remote host test")
            assert ai_reply["text"] == "Hello from remote host test."
        finally:
            conn.close()
    finally:
        host.stop()

    summary = hs.load_summary()
    assert summary.words_all_time == 2
    assert summary.requests_all_time == 2
    week = summary.period("week")
    assert week.transcriptions == 1
    assert week.ai_requests == 1
    assert week.top_clients[0].name == "Client Mac"
    assert dict(week.engine_shares) == {"Fake Parakeet": 1}


def test_connected_stats_over_tls_use_host_names_unless_host_hides_them(tmp_path, monkeypatch):
    from services.remote_asr import client, settings
    from services.remote_asr.host import DeviceRegistry, SpeechHost
    from services.remote_asr.service import RemoteEngineService
    from services.remote_asr.tls import ensure_host_identity
    from tests.fakes.remote import FakeEngine

    hs = _host_stats()
    hs.reset()
    devices = []
    engine = FakeEngine()
    host = SpeechHost(
        engine_provider=lambda: engine, host_name="Studio",
        registry=DeviceRegistry(lambda: list(devices), lambda items: devices.__setitem__(slice(None), items)),
        identity=ensure_host_identity(str(tmp_path / "tls")),
        stats_snapshot=RemoteEngineService._host_stats_snapshot,
    )
    host.start(port=0, bind="127.0.0.1", discovery_port=None)
    service = RemoteEngineService(lambda: None)
    try:
        paired = client.pair_with_host("127.0.0.1", host.port, host.open_pairing(), device_name="Notebook")
        pairing = settings.ClientPairing("127.0.0.1", host.port, paired.fingerprint, device_id=paired.device_id)
        monkeypatch.setattr(service, "client_pairing", lambda: pairing)
        monkeypatch.setattr(settings, "load_client_token", lambda: paired.token)
        hs.record(kind=hs.TRANSCRIBE_KIND, device_id=paired.device_id, device_name="Notebook",
                  text="private dictation", audio_seconds=5, host_seconds=1)
        hs.record(kind=hs.TRANSCRIBE_KIND, device_id="other-id", device_name="Office",
                  text="another three words", audio_seconds=10, host_seconds=1)
        hs.record(kind=hs.TEXT_CLEANUP_KIND, device_id="other-id", device_name="Office",
                  timestamp=_now_offset(15))
        name, report = service.remote_host_stats()
        assert name == "Studio"
        assert report.entries == 3
        assert report.words_all_time == 5
        assert report.client_count == 2
        assert report.period("week").requests == 2
        assert report.period("month").ai_requests == 1
        assert report.period("all").speed_ratio == 7.5
        assert [c.name for c in report.period("week").top_clients] == ["Office", "Notebook"]
        local = hs.load_summary()
        assert report.activity == local.activity
        for period in local.periods:
            assert report.period(period.key).bars == period.bars
            assert report.period(period.key).grid == period.grid
            assert report.period(period.key).services == period.services

        conn = client.RemoteConnection("127.0.0.1", host.port, paired.token, paired.fingerprint)
        try:
            assert conn.connect()["capabilities"]["host_stats"] is True
            wire = json.dumps(conn.request("host_stats"))
            assert "Notebook" in wire and "Office" in wire
            for private in ("private dictation", "other-id", paired.device_id, "device_id", "last_active"):
                assert private not in wire
            settings_manager.save_setting(SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES, True)
            hidden = conn.request("host_stats")
            assert hidden["words_all_time"] == report.words_all_time
            assert [c["name"] for c in hidden["periods"][0]["top_clients"]] == ["Computer 1", "This computer"]
            assert "Notebook" not in json.dumps(hidden) and "Office" not in json.dumps(hidden)
            assert hs.load_summary().period("week").top_clients == local.period("week").top_clients
            settings_manager.save_setting(SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES, False)
            assert [c["name"] for c in conn.request("host_stats")["periods"][0]["top_clients"]] == [
                "Office", "Notebook",
            ]
            with pytest.raises(client.RemoteRequestError, match="Invalid stats request"):
                conn.request("host_stats", device_id="other-id")
            assert hs.load_summary().entries == 3
        finally:
            conn.close()
    finally:
        service.shutdown()
        host.stop()


def test_connected_stats_distinguish_older_host_from_empty_report(monkeypatch):
    from services.remote_asr import client, settings
    from services.remote_asr.service import RemoteEngineService

    service = RemoteEngineService(lambda: None)
    pairing = settings.ClientPairing("studio", 47821, "fingerprint")
    monkeypatch.setattr(service, "client_pairing", lambda: pairing)
    monkeypatch.setattr(settings, "load_client_token", lambda: "token")
    try:
        with patch.object(client, "RemoteConnection") as connection:
            conn = connection.return_value
            conn.connect.return_value = {"capabilities": {}}
            with pytest.raises(client.RemoteEngineError, match="Update OpenWhisper"):
                service.remote_host_stats()
            conn.request.assert_not_called()
            conn.close.assert_called_once()
            conn.connect.return_value = {"capabilities": {"host_stats": True}}
            conn.request.return_value = {}
            with pytest.raises(client.RemoteEngineError, match="read the host"):
                service.remote_host_stats()
    finally:
        service.shutdown()


# ---- StatsDialog Host integration ----


def _seed_host_data():
    hs = _host_stats()
    hs.reset()
    hs.record(
        kind=hs.TRANSCRIBE_KIND,
        device_id="d1",
        device_name="MacBook Pro",
        text=" ".join(["word"] * 120),
        audio_seconds=45.0,
        host_seconds=1.5,
        engine_label="Parakeet TDT v3",
        language="en",
        timestamp=_now_offset(0, 14),
    )
    hs.record(
        kind=hs.TRANSCRIBE_KIND,
        device_id="d2",
        device_name="Work Laptop",
        text=" ".join(["word"] * 60),
        audio_seconds=25.0,
        host_seconds=1.0,
        engine_label="Whisper turbo",
        language="es",
        timestamp=_now_offset(1, 10),
    )
    hs.record(
        kind=hs.TEXT_CLEANUP_KIND,
        device_id="d1",
        device_name="MacBook Pro",
        text=" ".join(["cleaned"] * 40),
        host_seconds=0.5,
        engine_label="gpt-4o-mini",
        timestamp=_now_offset(0, 14),
    )
    hs.record(
        kind=hs.RECORD_STORED_KIND,
        device_id="d1",
        device_name="MacBook Pro",
        source_key="stored:dictation:demo-1",
        timestamp=_now_offset(0, 14),
    )


def test_stats_dialog_auto_opens_host_scope_when_only_host_has_data(synchronous):
    _local_stats().reset()
    _seed_host_data()
    settings_manager.save_setting(SettingsKey.HOST_MODE, False)

    dialog = synchronous.StatsDialog()
    dialog.show()
    try:
        assert dialog.scope_key == "host"
        assert dialog.scope_bar.currentIndex() == 2
        assert dialog.pages.currentIndex() == 2
        assert dialog.hero_caption.text() == "Served as host · last 7 days"
        assert dialog.hero_value.text() == "180 words"
        assert dialog.saved_card.value_label.text() == "4"
        assert dialog.dictations_card.value_label.text() == "28×"
        assert dialog.app_rows == [("MacBook Pro", 120), ("Work Laptop", 60)]
        assert dialog.host_mode_bar.isVisibleTo(dialog)
        assert not dialog.primary_host_switch.isChecked()
        assert dialog.reset_button.text() == "Reset host stats…"
        assert len(dialog.feature_rows) == 3

        # Switching to Local shows the empty local page.
        dialog.scope_bar.buttons[0].click()
        assert dialog.scope_key == "local"
        assert dialog.pages.currentIndex() == 1
        assert dialog.empty_text.text().startswith("Dictate something")
        assert not dialog.host_mode_bar.isVisibleTo(dialog)
    finally:
        dialog.close()


def test_stats_dialog_defaults_to_host_when_host_mode_is_enabled_even_with_local_data(synchronous):
    _local_stats().reset()
    _local_stats().record(
        {"text": "local dictation words", "entry_kind": "dictation", "timestamp": _now_offset(0, 9)},
        None,
    )
    _seed_host_data()
    settings_manager.save_setting(SettingsKey.HOST_MODE, True)

    dialog = synchronous.StatsDialog()
    dialog.show()
    try:
        assert dialog.scope_key == "host"
        assert dialog.primary_host_switch.isChecked()
        assert dialog.hero_value.text() == "180 words"

        # Switching to Local still shows the user's local dictations.
        dialog.scope_bar.buttons[0].click()
        assert dialog.scope_key == "local"
        assert dialog.hero_value.text() == "3 words"
    finally:
        dialog.close()


def test_stats_dialog_host_reset_only_clears_host_stats(synchronous):
    _local_stats().reset()
    _local_stats().record(
        {"text": "keep my local words", "entry_kind": "dictation", "timestamp": _now_offset(0, 9)},
        None,
    )
    _seed_host_data()

    dialog = synchronous.StatsDialog(initial_scope="host")
    dialog.show()
    try:
        assert dialog.pages.currentIndex() == 2
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog.reset_button.click()
        assert dialog.pages.currentIndex() == 1
        assert dialog.empty_title.text() == "No host activity counted yet"
        assert _host_stats().load_summary().entries == 0
        # Local stats untouched.
        assert _local_stats().load_summary().entries == 1
    finally:
        dialog.close()


def test_stats_dialog_primary_host_toggle_emits_signal_and_persists(synchronous):
    _seed_host_data()
    settings_manager.save_setting(SettingsKey.HOST_MODE, False)
    toggled = []

    dialog = synchronous.StatsDialog(initial_scope="host")
    dialog.host_mode_toggled.connect(toggled.append)
    dialog.show()
    try:
        dialog.primary_host_switch.click()
        assert toggled == [True]
    finally:
        dialog.close()

    # Without an external slot, toggling persists HOST_MODE directly.
    dialog2 = synchronous.StatsDialog(initial_scope="host")
    dialog2.show()
    try:
        dialog2.primary_host_switch.click()
        assert settings_manager.get(SettingsKey.HOST_MODE) is True
    finally:
        dialog2.close()


def test_stats_dialog_refreshes_live_when_host_stat_recorded(synchronous):
    _seed_host_data()
    dialog = synchronous.StatsDialog(initial_scope="host")
    dialog.show()
    try:
        assert dialog.hero_value.text() == "180 words"
        _host_stats().record(
            kind=_host_stats().TRANSCRIBE_KIND,
            device_id="d1",
            device_name="MacBook Pro",
            text="ten extra live words served right now by the host",
            audio_seconds=4.0,
            host_seconds=0.2,
            timestamp=_now_offset(0, 15),
        )
        assert _pump(lambda: dialog.hero_value.text() == "190 words")
    finally:
        dialog.close()


@pytest.mark.usefixtures("isolated_app_theme")
@pytest.mark.parametrize("ui_mode,width", [("classic", 720), ("omarchy", 460), ("classic", 460)])
def test_host_stats_dialog_fits_narrow_windows_at_large_fonts(synchronous, monkeypatch, ui_mode, width):
    _seed_host_data()
    app = large_fonts(monkeypatch, ui_mode)
    dialog = None
    try:
        dialog = synchronous.StatsDialog(
            initial_scope="host",
            remote_service=_FakeTelemetryService(),
        )
        dialog.show()
        dialog.resize(width, 680)
        for _ in range(8):
            app.processEvents()
        page = dialog.pages.currentWidget()
        assert dialog.width() == width
        for control in dialog.findChildren(QAbstractButton) + page.findChildren(QLabel):
            if not control.isVisible():
                continue
            right = control.mapTo(dialog, control.rect().bottomRight()).x()
            assert control.mapTo(dialog, control.rect().topLeft()).x() >= 0
            assert right < dialog.width(), control.objectName()
        assert_wrapped_labels_fit(page)
    finally:
        if dialog is not None:
            dialog.close()


class _FakeTelemetryService:
    def host_state(self):
        return {
            "enabled": True,
            "running": True,
            "error": "",
            "engine": {"label": "Parakeet TDT v3", "device": "cuda", "available": True},
            "devices": [
                {"id": "d1", "name": "MacBook Pro"},
                {"id": "d2", "name": "Work Laptop"},
            ],
            "max_storage_gb": 25,
        }

    def connected_clients(self):
        return [{"device_id": "d1", "name": "MacBook Pro", "busy": False}]

    def host_activity(self, events=0):
        return {"since": time.time() - 5400, "transcriptions": 19, "errors": 0}

    def records_summary(self, device_id):
        if device_id == "d1":
            return {"dictation": {"count": 120, "bytes": 400 * 1024 * 1024}}
        return {"dictation": {"count": 40, "bytes": 120 * 1024 * 1024}}


def test_stats_dialog_renders_live_host_telemetry_and_client_performance(synchronous):
    _seed_host_data()
    _local_stats().reset()
    _local_stats().record(
        {"text": "one local sentence", "entry_kind": "dictation", "timestamp": _now_offset(0, 9)},
        None,
    )
    opened = []
    dialog = synchronous.StatsDialog(
        initial_scope="host",
        remote_service=_FakeTelemetryService(),
    )
    dialog.feature_requested.connect(opened.append)
    dialog.show()
    try:
        assert dialog.host_live_section.isVisibleTo(dialog)
        assert "Parakeet TDT v3" in dialog.host_live_title.text()
        assert "1 connected" in dialog.host_live_chip.text()
        assert "19 transcriptions" == dialog.live_session_card.value_label.text()
        assert "MacBook Pro" in dialog.live_session_card.detail_label.text()
        assert "160 records" in dialog.live_storage_card.detail_label.text()
        assert dialog.live_quota_bar.isVisibleTo(dialog)

        assert dialog.client_telemetry_section.isVisibleTo(dialog)
        assert dialog.client_telemetry_title.text() == "Client performance & storage"
        assert len(dialog.client_telemetry_rows) == 2
        mac_name, mac_detail = dialog.client_telemetry_rows[0]
        assert mac_name == "MacBook Pro"
        assert "30× decode" in mac_detail
        assert "1.5 s avg" in mac_detail
        assert "120 records" in mac_detail

        dialog.manage_storage_link.click()
        assert opened == ["host:record_stored"]

        # Switching to local hides both host telemetry sections cleanly.
        dialog.scope_bar.buttons[0].click()
        assert not dialog.host_live_section.isVisibleTo(dialog)
        assert not dialog.client_telemetry_section.isVisibleTo(dialog)
    finally:
        dialog.close()


# ---- Easy Host Mode toggles across MainWindow, HostDashboard, Settings, Tray ----


def test_main_window_title_bar_host_mode_button_toggles_and_syncs():
    from ui_qt.main_window import MainWindow

    settings_manager.save_setting(SettingsKey.HOST_MODE, False)
    win = MainWindow()
    changes = []
    win.host_mode_changed.connect(changes.append)
    try:
        btn = win.title_bar.host_mode_button
        assert btn.isCheckable()
        assert not btn.isChecked()

        btn.click()
        assert win.host_mode is True
        assert btn.isChecked()
        assert win.host_mode_action.isChecked()
        assert changes == [True]

        btn.click()
        assert win.host_mode is False
        assert not btn.isChecked()
        assert changes == [True, False]

        # Hidden in compact mode, shown again when leaving compact mode.
        win.set_compact_mode(True)
        assert not btn.isVisibleTo(win)
        win.set_compact_mode(False)
        assert btn.isVisibleTo(win)
    finally:
        win._force_quit = True
        win.close()


def test_host_dashboard_shows_persisted_stats_strip_and_opens_stats():
    from ui_qt.widgets.host_dashboard import HostDashboard

    _seed_host_data()
    page = HostDashboard()
    page.run_in_background = lambda work: work()
    opened = []
    page.stats_requested.connect(lambda: opened.append(True))
    page._load_host_stats()
    QApplication.processEvents()

    assert "180 words" in page.history_summary_label.text()
    assert "4 requests served" in page.history_summary_label.text()
    page.full_stats_link.click()
    assert opened == [True]
    page.close()


def test_settings_host_mode_page_has_primary_host_switch_and_stats_button():
    from ui_qt.dialogs.settings_host_mode import HostModeSettingsPage

    settings_manager.save_setting(SettingsKey.HOST_MODE, False)
    page = HostModeSettingsPage()
    toggled = []
    stats_opened = []
    page.host_mode_toggled.connect(toggled.append)
    page.open_host_stats_requested.connect(lambda: stats_opened.append(True))

    assert not page.primary_host_switch.isChecked()
    page.primary_host_switch.click()
    assert toggled == [True]

    page.sync_host_mode(False)
    assert not page.primary_host_switch.isChecked()

    page.host_stats_button.click()
    assert stats_opened == [True]
    page.close()


def test_host_stats_name_privacy_defaults_off_and_persists():
    from ui_qt.dialogs.settings_host_mode import HostModeSettingsPage

    page = HostModeSettingsPage()
    assert not page.hide_stats_names_switch.isChecked()
    page.hide_stats_names_switch.click()
    assert SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES.read() is True
    page.close()
    reopened = HostModeSettingsPage()
    assert reopened.hide_stats_names_switch.isChecked()
    reopened.hide_stats_names_switch.click()
    assert SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES.read() is False
    reopened.close()


def test_system_tray_has_checkable_host_mode_action():
    from ui_qt.system_tray import SystemTrayManager

    tray = SystemTrayManager()
    toggled = []
    tray.host_mode_toggled.connect(toggled.append)
    assert tray.host_mode_action.isCheckable()
    tray.host_mode_action.trigger()
    assert toggled == [True]
    tray.set_host_mode(False)
    assert not tray.host_mode_action.isChecked()
