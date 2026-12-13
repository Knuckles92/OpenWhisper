"""Deadline handling shared by live and saved meeting readers."""

from collections.abc import Mapping
from typing import Any


def action_due_date(data: Mapping[str, Any]) -> str | None:
    """Use the export precedence before trimming. Keep relative dates as spoken."""
    value = data.get("deadline") or data.get("due_date")
    if isinstance(value, str):
        return value.strip() or None
    return None


def card_data_for_agent(card: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Expose the v1 due_date field without changing the source snapshot."""
    result = dict(data)
    if card == "action_items" and ("deadline" in data or "due_date" in data):
        result["due_date"] = action_due_date(data)
        result.pop("deadline", None)
    return result


def dashboard_for_agent(snapshot: dict[str, Any]) -> dict[str, Any]:
    cards = snapshot.get("cards")
    if not isinstance(cards, dict) or not isinstance(cards.get("action_items"), list):
        return snapshot
    actions = [
        {**item, "data": card_data_for_agent("action_items", item["data"])}
        if isinstance(item, dict) and isinstance(item.get("data"), dict) else item
        for item in cards["action_items"]
    ]
    return {**snapshot, "cards": {**cards, "action_items": actions}}
