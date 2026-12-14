"""Regression checks for indexed agent search on real SQLite archives."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from services.agent_api.store import HistoryStore
from services.storage import search_indexes
from services.storage.database import DatabaseManager
from services.storage.models import MeetingSegment, MeetingSession, TranscriptionHistory

DATE = "2026-01-02T00:00:00Z"


@pytest.fixture
def archive(tmp_path):
    path = tmp_path / "archive.db"
    db = DatabaseManager(str(path))
    with db.get_session() as session:
        session.add_all(
            [
                TranscriptionHistory(
                    id="dictation",
                    timestamp=DATE,
                    model="test",
                    text='Launch 40%_/"v2"',
                    raw_text="offsite ÉTÉ 東京駅",
                    source_name="a.ogg",
                    title="O'Brien",
                    audio_file="sensitive",
                    ref_prefix="R",
                    record_number=1,
                ),
                TranscriptionHistory(
                    id="remote",
                    timestamp=DATE,
                    model="test",
                    text="Launch",
                    origin_device_id="other",
                ),
                MeetingSession(
                    id="room",
                    title="Launch",
                    status="ended",
                    started_at="2026-01-01T16:00:00-08:00",
                    host_token="sensitive",
                    guest_token="sensitive",
                    spool_dir="",
                    meeting_number=1,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                MeetingSegment(
                    id="line",
                    meeting_id="room",
                    text="LAUNCH date",
                    channel="mic",
                    start_s=0,
                    end_s=1,
                    created_at=DATE,
                ),
                MeetingSegment(
                    id="decoy",
                    meeting_id="room",
                    text="LAU different NCH",
                    channel="mic",
                    start_s=1,
                    end_s=2,
                    created_at=DATE,
                ),
            ]
        )
    store = HistoryStore(path)
    yield db, store
    store.close()
    db.close()


def _ids(store, query, **options):
    return [hit.id for hit in store.search(query, **options).items]


def _require_trigrams(db):
    with closing(sqlite3.connect(":memory:")) as probe:
        try:
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(t,tokenize='trigram')")
        except sqlite3.OperationalError:
            pytest.skip("SQLite lacks the optional trigram tokenizer")
    with db.engine.connect() as conn:
        assert search_indexes._ready(conn, "transcription_history_trigrams")
        assert search_indexes._ready(conn, "meeting_segments_trigrams")


def test_search_matches_original_literal_path_and_retains_cursor(archive, monkeypatch):
    db, store = archive
    terms = [
        "unc",
        "U",
        "ch",
        "40%_",
        '%_/"',
        '"v2"',
        "ÉTÉ",
        "été",
        "東京駅",
        "東京",
        "a.ogg",
        "O'Brien",
        "R-001",
        "M-001",
        "sensitive",
        "LAUNCH",
        'a"b OR *',
    ]
    hits = {q: store.search(q).model_dump() for q in terms}
    assert _ids(store, "launch") == ["room", "line", "dictation"]
    assert _ids(store, "launch", include_remote=True, origin_device_id="other") == [
        "remote"
    ]
    assert _ids(store, "launch", since=DATE, kind="meeting") == ["room", "line"]
    assert not _ids(store, "launch", before=DATE)
    assert not _ids(store, "sensitive")
    first = store.search("launch", limit=1)
    assert first.items[0].id == "room"
    # A database without the optional indexes uses the same page contract.
    monkeypatch.setattr(search_indexes, "_ready", lambda *_: False)
    assert hits == {q: store.search(q).model_dump() for q in terms}
    assert _ids(store, "launch", cursor=first.next_cursor) == ["line", "dictation"]


def test_deleted_and_changed_content_is_not_searchable(archive):
    db, store = archive
    with db.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE transcription_history SET raw_text='Falcon',source_name='Falcon.mp3',"
            "title='Falcon',text='Falcon' WHERE id='dictation'"
        )
        conn.exec_driver_sql(
            "UPDATE meeting_segments SET text='Falcon' WHERE id='line'"
        )
    assert _ids(store, "falcon") == ["line", "dictation"]
    assert _ids(store, "launch") == ["room"]
    assert not store.transcriptions(q="offsite").items
    with db.engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM meeting_sessions")
        conn.exec_driver_sql("DELETE FROM transcription_history")
    assert not _ids(store, "falcon")
    _require_trigrams(db)
    with db.engine.connect() as conn:
        for index in ("meeting_segments_trigrams", "transcription_history_trigrams"):
            assert not conn.exec_driver_sql(
                f"SELECT rowid FROM {index} WHERE {index} MATCH 'fal'"
            ).all()


def test_index_downgrade_writes_then_rebuild_on_upgrade(archive, monkeypatch):
    db, store = archive
    _require_trigrams(db)

    def unavailable(*_):
        raise OperationalError("", (), Exception("no such tokenizer: trigram"))

    with monkeypatch.context() as patch:
        patch.setattr(search_indexes, "_ensure_trigrams", unavailable)
        search_indexes.ensure_search_indexes(db.engine)
    db.add_history_entry("legacy", "reloaded", "now", "test")
    assert _ids(store, "reloaded") == ["legacy"]
    with db.engine.connect() as conn:
        assert not search_indexes._ready(conn, "transcription_history_trigrams")
    search_indexes.ensure_search_indexes(db.engine)
    with db.engine.connect() as conn:
        assert search_indexes._ready(conn, "transcription_history_trigrams")
    assert _ids(store, "reloaded") == ["legacy"]


def test_selective_search_uses_trigrams_and_common_search_merges_pages(archive):
    db, store = archive
    _require_trigrams(db)
    with db.engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO transcription_history(id,text,timestamp,model,record_number,ref_prefix) "
            "VALUES(?, 'common', ?, 'test', ?, 'R')",
            [(f"row-{i:04}", DATE, i + 2) for i in range(550)],
        )

    searches = []

    @event.listens_for(store.engine, "before_cursor_execute")
    def trace(conn, cursor, sql, params, context, many):
        if "UNION ALL" in sql:
            searches.append((sql, params))

    assert _ids(store, "aunc") == ["room", "line", "dictation"]
    assert "transcription_history_trigrams MATCH" in searches[-1][0]
    assert "meeting_segments_trigrams MATCH" in searches[-1][0]
    first = store.search("common", limit=2)
    assert [hit.id for hit in first.items] == ["row-0000", "row-0001"]
    assert _ids(store, "common", limit=2, cursor=first.next_cursor) == [
        "row-0002",
        "row-0003",
    ]
    sql, params = searches[-1]
    assert "transcription_history_trigrams MATCH" not in sql
    with db.engine.connect() as conn:
        plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)
        assert any("idx_transcription_history_search" in row[-1] for row in plan)
