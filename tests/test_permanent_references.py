"""Local history references must never change meaning after deletion."""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest
from sqlalchemy.exc import IntegrityError

from meeting.persist.repository import SqlMeetingRepository
from services.agent_api.store import HistoryStore, NotFound
from services.storage.database import DatabaseManager
from services.storage.models import TranscriptionHistory
from tests.helpers import make_meeting


def _save(db, entry_id, *, upload=False, number=None):
    return db.add_history_entry(
        entry_id=entry_id, text="Sample", model="base", timestamp="2026-01-01",
        entry_kind="file" if upload else "dictation", record_number=number,
    )


def test_deleted_highest_and_cleared_references_cannot_resolve_to_new_rows(db, repo):
    for i in (1, 2):
        _save(db, f"r{i}")
        _save(db, f"u{i}", upload=True)
        make_meeting(repo, f"m_{i}")
    db.delete_history_entry("r2")
    db.delete_history_entry("u2")
    repo.delete_meeting("m_2")
    assert _save(db, "r3") == ("R", 3)
    assert _save(db, "u3", upload=True) == ("U", 3)
    make_meeting(repo, "m_3")
    assert repo.get_meeting("m_3")["ref"] == "M-003"
    db.clear_history()
    repo.delete_meeting("m_1")
    repo.delete_meeting("m_3")
    db.close()

    with closing(DatabaseManager(db.db_path)) as reopened:
        assert _save(reopened, "r4") == ("R", 4)
        assert _save(reopened, "u4", upload=True) == ("U", 4)
        repo = SqlMeetingRepository(reopened)
        make_meeting(repo, "m_4")
        assert repo.get_meeting("m_4")["ref"] == "M-004"
        with closing(HistoryStore(db.db_path)) as store:
            for number in (1, 2, 3):
                for prefix in ("R", "U"):
                    with pytest.raises(NotFound):
                        store.transcription(f"{prefix}-{number:03d}")
                assert repo.resolve_meeting_id(f"M-{number:03d}") is None
                with pytest.raises(NotFound):
                    store.meeting(f"M-{number:03d}")
            assert store.transcription("R-004").id == "r4"
            assert store.transcription("U-004").id == "u4"
            assert store.meeting("M-004").id == "m_4"


def test_concurrent_writers_allocate_separate_sequences(db):
    barrier = Barrier(8)
    with closing(DatabaseManager(db.db_path)) as second:
        def write(i):
            writer = second if i % 2 else db
            repo = SqlMeetingRepository(writer)
            barrier.wait(timeout=10)
            r = _save(writer, f"r{i}")
            u = _save(writer, f"u{i}", upload=True)
            mid = make_meeting(repo, f"m_{i}")
            return r, u, repo.get_meeting(mid)["ref"]

        with ThreadPoolExecutor(max_workers=8) as workers:
            values = list(workers.map(write, range(16)))
        assert {r for r, _, _ in values} == {("R", i) for i in range(1, 17)}
        assert {u for _, u, _ in values} == {("U", i) for i in range(1, 17)}
        assert {m for _, _, m in values} == {f"M-{i:03d}" for i in range(1, 17)}


def test_explicit_refs_advance_counters_and_rollback_with_insert(db):
    _save(db, "existing", number=15)
    with pytest.raises(IntegrityError):
        _save(db, "existing", number=19)
    db.delete_history_entry("existing")
    with pytest.raises(ValueError, match="reserved"):
        _save(db, "replacement", number=15)
    assert _save(db, "new") == ("R", 16)


def test_migration_repairs_duplicates_without_filling_old_gaps_or_numbering_remote_rows(db, repo):
    for suffix in ("a", "b", "c"):
        _save(db, f"r{suffix}")
        _save(db, f"u{suffix}", upload=True)
        make_meeting(repo, f"m_{suffix}")
    db.close()
    with closing(sqlite3.connect(db.db_path)) as conn, conn:
        conn.executescript("""
            UPDATE schema_version SET version = 23;
            DROP TABLE reference_counters;
            DROP INDEX uq_local_history_ref;
            DROP INDEX uq_local_meeting_ref;
            ALTER TABLE transcription_history DROP COLUMN retry_kept;
            UPDATE transcription_history SET record_number = 10;
            UPDATE transcription_history SET origin_device_id = 'remote' WHERE id = 'uc';
            UPDATE transcription_history SET ref_prefix = NULL, record_number = NULL WHERE id = 'rc';
            UPDATE meeting_sessions SET meeting_number = 7;
            UPDATE meeting_sessions SET origin_device_id = 'remote' WHERE id = 'm_c';
        """)
    with closing(DatabaseManager(db.db_path)) as migrated:
        repo = SqlMeetingRepository(migrated)
        assert migrated.get_history_entry_by_id("ra").ref == "R-010"
        assert migrated.get_history_entry_by_id("rb").ref == "R-011"
        assert migrated.get_history_entry_by_id("rc").ref == "R-012"
        assert migrated.get_history_entry_by_id("ua").ref == "U-010"
        assert migrated.get_history_entry_by_id("ub").ref == "U-011"
        assert migrated.get_history_entry_by_id("uc").ref == ""
        assert repo.resolve_meeting_id("M-007") == "m_a"
        assert repo.resolve_meeting_id("M-008") == "m_b"
        assert repo.get_meeting("m_c")["ref"] == ""
        assert _save(migrated, "r") == ("R", 13)
        assert _save(migrated, "u", upload=True) == ("U", 12)
        make_meeting(repo, "m_new")
        assert repo.resolve_meeting_id("M-009") == "m_new"
        with pytest.raises(IntegrityError), migrated.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE transcription_history SET record_number = 10 WHERE id = 'rb'")
        with pytest.raises(IntegrityError), migrated.engine.begin() as conn:
            conn.exec_driver_sql("UPDATE meeting_sessions SET meeting_number = 7 WHERE id = 'm_b'")


def test_restoring_and_refreshing_copies_keeps_local_refs(db, repo):
    for _ in range(2):
        db.put_history_entry(TranscriptionHistory(id="t", text="Sample", timestamp="now", model="base"))
        assert db.get_history_entry_by_id("t").ref == "R-001"
    make_meeting(repo, "m_original")
    copied = repo.export_meeting_rows("m_original")["session"]
    copied["id"] = "m_copy"
    for _ in range(2):
        repo.replace_meeting_rows("m_copy", copied, {})
        assert repo.get_meeting("m_copy")["ref"] == "M-002"
    with pytest.raises(ValueError, match="cannot be changed"):
        repo.update_meeting("m_original", meeting_number=3)
    assert repo.resolve_meeting_id("M-001") == "m_original"
