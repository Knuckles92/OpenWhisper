"""Read and update the fields exposed by the desktop meeting editor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from meeting.interfaces import SavedMeetingRevision
from meeting.state.patches import MAX_NAME_LEN, MAX_TEXT_LEN
from meeting.stored import load_state, open_store
from services.titles import TITLE_ERROR_MESSAGE

PAGE_SIZE = 50
NOTE_CARDS = ("live_notes", "user_notes")
Cursor = tuple[float, str]


@dataclass
class EditorPage:
    revision: SavedMeetingRevision
    title: str
    participants: dict[str, dict]
    notes: list[dict]
    segments: list[dict]
    next_cursor: Cursor | None


def load_editor_page(
    repository: Any, meeting: dict, cursor: Cursor | None,
) -> EditorPage:
    meeting_id = meeting["id"]
    state = load_state(meeting, historical=True)
    rows = repository.get_segments_page(meeting_id, *(cursor or (None, None)),
                                        limit=PAGE_SIZE + 1)
    segments = rows[:PAGE_SIZE]
    next_cursor = None
    if len(rows) > PAGE_SIZE:
        last = segments[-1]
        next_cursor = (last["start_s"], last["id"])
    notes = [
        note.to_dict()
        for card in NOTE_CARDS
        for note in state.cards.get(card, [])
        if note.status != "removed"
        # A user note can encode a transcript correction; preserve the rule.
        and (card != "user_notes" or not note.data.get("kind"))
    ]
    return EditorPage(
        SavedMeetingRevision.from_row(meeting), state.title,
        {key: value.to_dict() for key, value in state.participants.items()},
        notes, segments, next_cursor,
    )


def save_editor_changes(
    repository: Any, meeting: dict, revision: SavedMeetingRevision, ops: list[dict],
    store=None,
) -> None:
    if store is None:
        store = open_store(
            repository, meeting["id"], meeting, historical=True,
            normalize_interrupted=False,
        )
    results = store.apply("host", None, ops, require_all=True, expected=revision)
    for result in results:
        if not result.ok and result.reason != "batch_rejected":
            raise ValueError(_edit_error(result.reason, result.op["op"]))


def _edit_error(reason: str | None, operation: str) -> str:
    if reason in {"meeting_changed", "unknown_item", "unknown_segment", "unknown_participant"}:
        return "This meeting changed while you were editing. Reload it before saving."
    if reason in {"invalid_text", "text_too_long"}:
        if operation == "set_title":
            return TITLE_ERROR_MESSAGE
        limit = MAX_NAME_LEN if operation in {"upsert_participant", "rename_participant"} else MAX_TEXT_LEN
        return f"Enter text between 1 and {limit} characters."
    if reason == "card_full":
        return "The meeting has reached its note limit. Remove a note before adding another."
    if reason == "participant_limit":
        return "The meeting has reached its speaker limit."
    return "The changes could not be saved. Try again."
