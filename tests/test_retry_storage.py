"""Failure recovery shares the user's recording budget with successful dictations."""

from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from services.storage import history_manager as storage
from services.storage.database import DatabaseManager
from services.storage.history_manager import HistoryManager, RetryStorageFull
from services.storage.models import FAILED_RECORDING_KIND, TranscriptionHistory


@pytest.fixture
def manager(db, tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "db", db)
    sync = Mock()
    monkeypatch.setattr(storage, "_record_sync", lambda: sync)
    return HistoryManager(str(tmp_path / "recordings"), max_recordings=20)


def _save(manager, *, failed=True, data=b"failed"):
    source = Path(manager.recordings_folder).parent / "capture.wav"
    source.write_bytes(data)
    return manager.add_entry(
        text="" if failed else "success", model="test", source_name="Quick Record",
        entry_kind=FAILED_RECORDING_KIND if failed else "dictation", source_audio_path=str(source),
    )


def _complete(manager, entry_id):
    return manager.complete_failed_recording(
        entry_id, text="Recovered", model="test", transcription_time=1.0,
        raw_text=None, cleanup_provider=None, cleanup_model=None,
    )


def test_failure_survives_twenty_successes_and_database_reopen(manager, db, monkeypatch):
    failed = _save(manager)
    successes = [_save(manager, failed=False, data=bytes([n])) for n in range(20)]
    assert manager.get_recordings_usage()[0] == 20
    assert manager.get_entry_by_id(successes[0].id).audio_file is None
    db.close()

    reopened = DatabaseManager(db.db_path)
    monkeypatch.setattr(storage, "db", reopened)
    try:
        other = HistoryManager(manager.recordings_folder, max_recordings=20)
        (queued,) = other.retry_queue()
        assert queued.id == failed.id
        path = other.get_recording_path(queued.audio_file)
        assert Path(path).read_bytes() == b"failed"
        assert other.failed_recording_for_path(path).id == failed.id
        assert _complete(other, queued.id).ref == failed.ref
        assert len(other.get_history()) == 21
        assert other.retry_queue() == []
        assert not other.discard_failed_recording(failed.id)
        assert not other.keep_failed_recording(failed.id)
        assert Path(path).exists()
        with pytest.raises(RuntimeError):
            _complete(other, queued.id)
    finally:
        reopened.close()


def test_repeated_rotation_in_one_second_keeps_the_latest_successes(manager, monkeypatch):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 1)
    monkeypatch.setattr(storage, "datetime", clock)
    manager.set_retention(max_recordings=3)
    failed = _save(manager)
    successes = [_save(manager, failed=False, data=bytes([n])) for n in range(5)]

    assert [rec.filename for rec in manager.get_recordings()] == [
        successes[-1].audio_file, successes[-2].audio_file, failed.audio_file,
    ]
    for entry in successes[:-2]:
        assert manager.get_entry_by_id(entry.id).audio_file is None


def test_keep_survives_new_manager_and_discard_removes_only_the_requested_copy(manager):
    manager.set_retention(max_bytes=15)
    kept = _save(manager)
    pending = _save(manager)
    assert manager.keep_failed_recording(kept.id)
    other = HistoryManager(manager.recordings_folder, max_bytes=15)
    assert [entry.id for entry in other.retry_queue()] == [pending.id]
    assert other.get_entry_by_id(kept.id).retry_kept
    ordinary = _save(other, failed=False, data=b"abc")
    replacement = _save(other, failed=False, data=b"xyz")
    assert other.get_recordings_usage() == (3, 15)
    assert not other.get_entry_by_id(ordinary.id).audio_file
    assert other.get_recording_path(replacement.audio_file)
    assert other.retry_storage_exceeds(1, None)
    assert other.retry_storage_exceeds(None, 11)
    assert not other.retry_storage_exceeds(None, 12)
    assert [r.filename for r in other.recordings_over_limit(max_bytes=12)] == [replacement.audio_file]
    assert other.discard_failed_recording(pending.id)
    assert not other.discard_failed_recording(pending.id)
    assert other.get_recording_path(pending.audio_file) is None
    assert other.get_entry_by_id(pending.id) is None
    assert other.retry_queue() == []
    kept_path = other.get_recording_path(kept.audio_file)
    assert other.failed_recording_for_path(kept_path).id == kept.id
    assert not _complete(other, kept.id).retry_kept
    other.set_retention(max_recordings=1)
    assert other.get_recording_path(kept.audio_file) is None


@pytest.mark.parametrize("limits", [{"max_recordings": 1}, {"max_bytes": 8}])
def test_full_retry_storage_creates_neither_dangling_audio_nor_a_duplicate_failure(manager, limits):
    manager.set_retention(**limits)
    failed = _save(manager)
    with pytest.raises(RetryStorageFull):
        _save(manager, data=b"second")
    assert manager.get_recordings_usage() == (1, 6)
    assert [entry.id for entry in manager.get_history()] == [failed.id]
    assert not manager.preserve_recording(str(Path(manager.recordings_folder).parent / "capture.wav"))
    ordinary = _save(manager, failed=False, data=b"audio")
    assert ordinary.audio_retention_limited
    assert manager.get_entry_by_id(ordinary.id).audio_file is None
    assert Path(manager.get_recording_path(failed.audio_file)).read_bytes() == b"failed"
    _complete(manager, failed.id)
    assert _save(manager).audio_file
    assert not manager.get_entry_by_id(failed.id).audio_file


def test_oversize_first_failure_asks_before_evicting_any_audio(manager):
    manager.set_retention(max_bytes=5)
    saved = _save(manager, failed=False, data=b"first")
    with pytest.raises(RetryStorageFull):
        _save(manager, data=b"oversize")
    assert manager.retry_queue() == []
    assert Path(manager.get_recording_path(saved.audio_file)).read_bytes() == b"first"
    assert manager.get_recordings_usage() == (1, 5)


def test_failed_retry_persistence_stays_queued(manager, db, monkeypatch):
    failed = _save(manager)
    with monkeypatch.context() as patch:
        patch.setattr(db, "complete_failed_recording", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            _complete(manager, failed.id)
    assert [entry.id for entry in manager.retry_queue()] == [failed.id]
    assert Path(manager.get_recording_path(failed.audio_file)).read_bytes() == b"failed"
    assert _complete(manager, failed.id).text == "Recovered"
    assert len(manager.get_history()) == 1


def test_retry_after_changing_recording_folder_uses_absolute_path(manager, db, tmp_path):
    failed = _save(manager)
    path = manager.get_recording_path(failed.audio_file)
    db.update_history_audio_file(failed.id, path)
    other = HistoryManager(str(tmp_path / "new"), max_recordings=1)
    assert other.failed_recording_for_path(path).id == failed.id
    assert not other.retry_storage_exceeds(None, 1)
    assert _save(other).audio_file


@pytest.mark.parametrize("limit", [None, 1])
def test_missing_retry_audio_cannot_be_replaced_by_an_unrelated_wav(manager, monkeypatch, limit):
    clock = Mock(wraps=datetime)
    clock.now.return_value = datetime(2026, 12, 1)
    monkeypatch.setattr(storage, "datetime", clock)
    manager.set_retention(max_recordings=limit)
    missing = _save(manager)
    Path(manager.get_recording_path(missing.audio_file)).unlink()
    later = _save(manager, data=b"different recording")
    assert later.audio_file != missing.audio_file
    assert manager.get_recording_path(missing.audio_file) is None
    assert manager.failed_recording_for_path(manager.get_recording_path(later.audio_file)).id == later.id


def test_remote_failures_cannot_be_kept_or_discarded_locally(manager, db):
    entry = TranscriptionHistory.create(text="", model="test", entry_kind=FAILED_RECORDING_KIND)
    entry.origin_device_id = "other"
    db.put_history_entry(entry)
    assert manager.retry_queue() == []
    assert not manager.keep_failed_recording(entry.id)
    assert not manager.discard_failed_recording(entry.id)
    assert manager.get_entry_by_id(entry.id)


def test_overflow_export_uses_a_new_file_outside_rotation(manager, tmp_path):
    source = tmp_path / "new.wav"
    source.write_bytes(b"new")
    dest = tmp_path / "export.wav"
    manager.save_retry_copy(str(source), str(dest))
    assert dest.read_bytes() == b"new"
    source.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        manager.save_retry_copy(str(source), str(dest))
    assert dest.read_bytes() == b"new"
    with pytest.raises(ValueError):
        manager.save_retry_copy(str(source), str(Path(manager.recordings_folder) / "copy.wav"))
