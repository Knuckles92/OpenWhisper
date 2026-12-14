"""Reversible corrections in the meeting dashboard, recall and desktop history."""

from meeting.corrections import segment_fingerprint
from meeting.recall import search_past_meetings
from meeting.state.schema import MeetingState
from meeting.state.store import MeetingStateStore
from tests.helpers import make_meeting, make_segment


def _store(repo, mid, *, shared=False):
    repo.update_meeting(mid, status="ended")
    return MeetingStateStore(
        MeetingState(meeting_id=mid, status="ended", cloud_enabled=shared),
        repository=repo, segment_exists=lambda sid: repo.segment_exists(mid, sid),
    )


def _correct(store):
    result, = store.apply("host", "host", [{
        "op": "add_item", "card": "user_notes", "text": "Fix spelling",
        "data": {"kind": "term_correction", "selected_text": "Myra", "replacement": "Maya"},
    }])
    assert result.ok
    return result.seq


def test_keyword_search_matches_either_spelling_and_preview_undo_is_immediate(repo, db):
    mid = make_meeting(repo)
    repo.add_segments([
        make_segment(mid, "sg_a", text="Myra owns the launch."),
        make_segment(mid, "sg_b", start=4, end=5, text="Myra planned the launch."),
    ])
    store = _store(repo, mid)
    note = _correct(store)
    hits = repo.search_transcripts("maya owns")
    assert len(hits) == 1
    hit, = hits
    assert hit["text"] == "Maya owns the launch."
    assert hit["original_text"] == "Myra owns the launch."
    assert hit["matched_field"] == "corrected_text" and hit["is_corrected"]
    assert "[Maya]" in hit["snippet"]
    assert hit["state_seq"] == note
    original, = repo.search_transcripts("Myra owns")
    assert original["matched_field"] == "text"
    assert original["text"] == hit["text"]
    assert "[Myra]" in original["snippet"]
    assert repo.search_transcripts("Maya", exclude_meeting_id=mid) == []
    both = repo.search_transcripts("launch", limit=2)
    assert [row["segment_id"] for row in both] == ["sg_a", "sg_b"]
    assert all(row["matched_field"] == "corrected_text" for row in both)
    assert len(repo.search_transcripts("launch", limit=1)) == 1

    summary, = repo.list_past_meeting_summaries(query="Maya owns")
    assert summary["content_summary"]["preview_text"] == hit["text"]
    assert repo.list_past_meeting_summaries(query="Myra owns")
    assert store.undo(note, "host")[0].ok
    assert not repo.search_transcripts("Maya")
    assert not repo.list_past_meeting_summaries(query="Maya")
    assert repo.get_meeting_content_summary(mid)["preview_text"] == hit["original_text"]
    assert not repo.search_transcripts("Myra")[0]["is_corrected"]
    with db.engine.connect() as conn:
        assert not conn.exec_driver_sql(
            "SELECT name FROM sqlite_temp_master WHERE name LIKE 'corrected_fts%'"
        ).all()


def test_semantic_search_uses_only_eligible_corrected_passages_and_recall_uses_corrected_text(repo, monkeypatch):
    for mid, shared in [("m_local", False), ("m_shared", True)]:
        make_meeting(repo, mid)
        repo.add_segments([make_segment(mid, f"sg_{mid}", text="Myra owns the launch timeline.")])
        _correct(_store(repo, mid, shared=shared))

    shared, = repo.search_candidates("Maya")
    assert shared["meeting_id"] == "m_shared"
    assert shared["text"] == "Maya owns the launch timeline."
    assert not repo.search_candidates("Maya", exclude_meeting_id="m_shared")
    local, = repo.search_candidates("Maya", exclude_meeting_id="m_shared", shared_only=False)
    assert local["text"] == shared["text"]
    assert repo.search_candidates("unrelated")[0]["text"] == shared["text"]
    monkeypatch.setattr("services.settings.resolve_meeting_past_recall_enabled", lambda: True)
    monkeypatch.setattr("meeting.semantic_search.resolve_typesafe_feature_enabled", lambda _: False)
    result = search_past_meetings(repo, query="Myra", current_meeting_id="m_local")
    assert "Maya" in result["text"] and "Myra" not in result["text"]


def test_occurrence_search_is_scoped_and_visible_notes_remain_searchable(repo):
    mid = make_meeting(repo)
    raw = "Jordan Jordan"
    repo.add_segments([make_segment(mid, "sg_a", text=raw), make_segment(mid, "sg_b", text=raw)])
    store = _store(repo, mid)
    note, correction = store.apply("host", "host", [
        {"op": "add_item", "card": "user_notes", "text": "Ordinary memo"},
        {"op": "add_item", "card": "user_notes", "text": "Correct name", "evidence": ["sg_a"],
         "data": {"kind": "occurrence_correction", "selected_text": "Jordan",
                  "replacement": "Renée", "base_fingerprint": segment_fingerprint(raw),
                  "occurrence_index": 1}},
    ])
    assert note.ok and correction.ok
    hit, = repo.search_transcripts("renee")
    assert hit["text"] == "Jordan Renée" and hit["segment_id"] == "sg_a"
    assert len(repo.search_transcripts("Jordan")) == 2
    assert repo.list_past_meeting_summaries(query="ordinary memo")
    assert repo.list_past_meeting_summaries(query="Jordan Renée")
    assert repo.get_meeting_content_summary(mid)["preview_text"] == hit["text"]
    assert store.undo(correction.seq, "host")[0].ok
    assert not repo.search_transcripts("renee")
    assert not repo.list_past_meeting_summaries(query="Renée")


def test_external_context_and_citation_verifier_project_raw_evidence_exactly_once(repo):
    from meeting.agent.external_mcp import build_intelligence_context
    from meeting.citation_verifier import CitationVerifier

    mid = make_meeting(repo)
    repo.add_segments([make_segment(mid, "sg_a", text="Myra owns launch.")])
    store = _store(repo, mid)
    _correct(store)
    other, = store.apply("host", "host", [{
        "op": "add_item", "card": "user_notes", "text": "Another name",
        "data": {"kind": "term_correction", "selected_text": "Maya", "replacement": "May"},
    }])
    assert other.ok
    verifier = CitationVerifier(store, repo, None, lambda: False)

    def assert_evidence(expected):
        context = build_intelligence_context(store.snapshot(), repo.get_segments(mid))
        assert context["transcript"]["new_segments"][0]["text"] == expected
        assert verifier._sources({"evidence": ["sg_a"]})[0]["text"] == expected

    try:
        assert_evidence("Maya owns launch.")
        scoped, = store.apply("host", "host", [{
            "op": "add_item", "card": "user_notes", "text": "One occurrence",
            "evidence": ["sg_a"], "data": {
                "kind": "occurrence_correction", "selected_text": "launch",
                "replacement": "release", "occurrence_index": 0,
                "base_fingerprint": segment_fingerprint("Maya owns launch."),
            },
        }])
        assert scoped.ok
        assert_evidence("Maya owns release.")
    finally:
        verifier.shutdown()


def test_corrected_index_spans_multiple_batches_with_stable_rowids(repo):
    mid = make_meeting(repo)
    repo.add_segments([
        make_segment(mid, f"sg_{index:04d}", start=index, end=index+1,
                     text="Myra owns launch" if index in (0, 256, 519) else "Unchanged")
        for index in range(520)
    ])
    store = _store(repo, mid)
    seq = _correct(store)
    hits = repo.search_transcripts("Maya")
    assert [hit["segment_id"] for hit in hits] == ["sg_0000", "sg_0256", "sg_0519"]
    assert all(hit["matched_field"] == "corrected_text" for hit in hits)
    assert store.undo(seq, "host")[0].ok
    assert not repo.search_transcripts("Maya")
