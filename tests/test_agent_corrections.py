"""Approved meeting edits remain reversible evidence on agent history surfaces."""

import json

import pytest
from fastapi.testclient import TestClient

from meeting.corrections import segment_fingerprint
from meeting.state.schema import MeetingState
from meeting.state.store import MeetingStateStore
from services.agent_api.app import create_app
from services.agent_mcp.controls import AgentControls
from services.storage.models import MeetingSegment, MeetingSession
from tests.helpers import make_meeting, make_segment


@pytest.fixture
def history(db):
    token = "correction-test-" + "b" * 32
    with TestClient(
        create_app(db.db_path, token),
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield client


def _meeting(repo, meeting_id="m_sample"):
    make_meeting(repo, meeting_id)
    repo.add_segments(
        [
            make_segment(meeting_id, f"sg_{meeting_id}_1", text="Myra and Myra"),
            make_segment(
                meeting_id, f"sg_{meeting_id}_2", start=4, end=6, text="Myra spoke"
            ),
        ]
    )
    return MeetingStateStore(
        MeetingState(meeting_id=meeting_id),
        repository=repo,
        segment_exists=lambda sid: repo.segment_exists(meeting_id, sid),
    )


def _correct(store, replacement="Maya", *, scoped=False):
    op = {
        "op": "add_item",
        "card": "user_notes",
        "text": "Correct a name",
        "data": {
            "kind": "term_correction",
            "selected_text": "Myra",
            "replacement": replacement,
        },
    }
    if scoped:
        op["evidence"] = ["sg_m_sample_1"]
        op["data"].update(
            kind="occurrence_correction",
            occurrence_index=1,
            base_fingerprint=segment_fingerprint("Myra and Myra"),
        )
    result = store.apply("host", "host", [op])[0]
    assert result.ok
    return result.seq


def _search(history, query, **params):
    result = history.get("/v1/search", params={"q": query, **params})
    assert result.status_code == 200, result.text
    return result.json()


def test_agent_corrections_align_search_citations_previews_and_digest_with_undo(
    repo, db, history
):
    store = _meeting(repo)
    seq = _correct(store)
    path = "/v1/meetings/m_sample/segments"
    first = _search(history, "maYa", kind="meeting", limit=1)
    (hit,) = first["items"]
    assert (
        hit["matched_field"] == "corrected_text" and hit["excerpt"] == "Maya and Maya"
    )
    assert hit["is_corrected"] is True and hit["state_seq"] == seq
    assert first["next_cursor"]
    second = _search(
        history, "maYa", kind="meeting", limit=1, cursor=first["next_cursor"]
    )
    assert [row["id"] for row in second["items"]] == ["sg_m_sample_2"]
    assert not second["next_cursor"]
    original = _search(history, "Myra")["items"]
    assert len(original) == 2
    assert all(
        row["matched_field"] == "text" and row["is_corrected"] for row in original
    )
    assert original[0]["resource"] == hit["resource"]
    segment = history.get(hit["resource"]).json()
    assert history.get(path, params={"limit": 1}).json()["items"] == [segment]
    assert segment["text"] == "Myra and Myra"
    assert (
        segment["corrected_text"] == repo.get_segment("m_sample", segment["id"])["text"]
    )
    assert segment["is_corrected"] is True and segment["state_seq"] == seq
    assert (
        history.get("/v1/meetings").json()["items"][0]["preview"]
        == "Maya and Maya Maya spoke"
    )
    digest = AgentControls(db.db_path, None).history_digest(kind="meeting")["items"][0]
    assert digest["text"] == digest["preview"] == "Maya and Maya Maya spoke"
    assert digest["state_seq"] == seq

    assert store.undo(seq, "host")[0].ok
    assert not _search(history, "Maya")["items"]
    undone = history.get(hit["resource"]).json()
    assert undone["corrected_text"] == undone["text"] == segment["text"]
    assert undone["is_corrected"] is False and undone["state_seq"] > seq
    assert (
        history.get("/v1/meetings/m_sample").json()["preview"]
        == "Myra and Myra Myra spoke"
    )


def test_one_occurrence_yields_only_one_hit_and_stale_anchor_suspends_edit(
    repo, db, history
):
    store = _meeting(repo)
    _correct(store, "Maya%_1", scoped=True)
    (hit,) = _search(history, "%_1")["items"]
    assert hit["excerpt"] == "Myra and Maya%_1"
    assert not _search(history, "MayaXX1")["items"]
    both = _search(history, "Myra")["items"]
    assert [(row["matched_field"], row["is_corrected"]) for row in both] == [
        ("corrected_text", True),
        ("text", False),
    ]
    assert _search(history, "Myra and Myra")["items"][0]["matched_field"] == "text"
    assert _search(history, "and Maya")["items"] == [hit]
    with db.get_session() as session:
        session.get(MeetingSegment, hit["id"]).text = "Myra spoke to Myra"
    assert not _search(history, "Maya")["items"]
    assert history.get(hit["resource"]).json()["is_corrected"] is False


def test_corrected_search_preserves_visibility_and_filters(repo, db, history):
    _correct(_meeting(repo, "m_remote"), "RemoteName")
    _meeting(repo)
    with db.get_session() as session:
        session.get(MeetingSession, "m_remote").origin_device_id = "paired"
    assert not _search(history, "RemoteName")["items"]
    assert not _search(
        history, "RemoteName", include_remote=True, kind="transcription"
    )["items"]
    assert not _search(
        history, "RemoteName", include_remote=True, before="1999-01-01T00:00:00Z"
    )["items"]
    hits = _search(history, "RemoteName", include_remote=True)["items"]
    assert len(hits) == 2 and all(row["meeting_id"] == "m_remote" for row in hits)
    assert (
        history.get(hits[0]["resource"]).json()["corrected_text"]
        == "RemoteName and RemoteName"
    )


@pytest.mark.parametrize(
    "notes",
    [
        None,
        17,
        [
            None,
            {
                "author_type": "system",
                "author_id": "voice_command",
                "data": ["term_correction"],
            },
        ],
        [
            {
                "author_type": "agent",
                "data": {
                    "kind": "term_correction",
                    "selected_text": "Myra",
                    "replacement": "NewName",
                },
            }
        ],
        [
            {
                "author_type": "user",
                "status": "removed",
                "data": {
                    "kind": "term_correction",
                    "selected_text": "Myra",
                    "replacement": "NewName",
                },
            }
        ],
    ],
)
def test_malformed_removed_and_machine_notes_leave_transcript_readable(
    repo, db, history, notes
):
    _meeting(repo)
    with db.get_session() as session:
        session.get(MeetingSession, "m_sample").state_json = json.dumps(
            {"cards": {"user_notes": notes}}
        )
    assert not _search(history, "NewName")["items"]
    hit = _search(history, "Myra")["items"][0]
    assert hit["matched_field"] == "text"
    segment = history.get(hit["resource"]).json()
    assert segment["text"] == segment["corrected_text"] == "Myra and Myra"
