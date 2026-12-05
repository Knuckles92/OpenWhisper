"""Typed settings view and resolvers for Walkthrough recording and Snap capture."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.settings.core import SettingsKey, load_current_settings

resolve_walkthrough_show_details = SettingsKey.WALKTHROUGH_SHOW_DETAILS.read
resolve_walkthrough_show_about = SettingsKey.WALKTHROUGH_SHOW_ABOUT.read
resolve_walkthrough_show_captions = SettingsKey.WALKTHROUGH_SHOW_CAPTIONS.read
resolve_walkthrough_page_size = SettingsKey.WALKTHROUGH_PAGE_SIZE.read
resolve_walkthrough_copy_format = SettingsKey.WALKTHROUGH_COPY_FORMAT.read
resolve_walkthrough_intro_seen = SettingsKey.WALKTHROUGH_INTRO_SEEN.read
resolve_walkthrough_minimize_to_tray = SettingsKey.WALKTHROUGH_MINIMIZE_TO_TRAY.read
resolve_walkthrough_write_up = SettingsKey.WALKTHROUGH_WRITE_UP.read
resolve_walkthrough_write_up_agent = SettingsKey.WALKTHROUGH_WRITE_UP_AGENT.read
resolve_walkthrough_write_up_notes = SettingsKey.WALKTHROUGH_WRITE_UP_NOTES.read
resolve_walkthrough_snap_mode = SettingsKey.WALKTHROUGH_SNAP_MODE.read
resolve_walkthrough_auto_mode = SettingsKey.WALKTHROUGH_AUTO_MODE.read
resolve_walkthrough_keep_marks = SettingsKey.WALKTHROUGH_KEEP_MARKS.read
resolve_snap_to_edges = SettingsKey.SNAP_TO_EDGES.read
resolve_snap_box_infill = SettingsKey.SNAP_BOX_INFILL.read
resolve_snap_redact_style = SettingsKey.SNAP_REDACT_STYLE.read
resolve_walkthrough_capture_delay = SettingsKey.WALKTHROUGH_CAPTURE_DELAY.read
resolve_walkthrough_title = SettingsKey.WALKTHROUGH_TITLE.read
resolve_walkthrough_write_up_instructions = (
    SettingsKey.WALKTHROUGH_WRITE_UP_INSTRUCTIONS.read
)


@dataclass(frozen=True)
class WalkthroughSettings:
    """Validated snapshot of Walkthrough and Snap settings."""

    show_details: bool
    show_about: bool
    show_captions: bool
    page_size: str
    copy_format: str
    intro_seen: bool
    minimize_to_tray: bool
    write_up: bool
    write_up_agent: str
    write_up_notes: bool
    write_up_instructions: str
    snap_mode: str
    auto_mode: bool
    keep_marks: bool
    snap_to_edges: bool
    snap_box_infill: bool
    snap_redact_style: str
    capture_delay: int
    title: str

    @classmethod
    def from_settings(
        cls, settings: Optional[Mapping[str, Any]] = None
    ) -> WalkthroughSettings:
        resolved = load_current_settings(settings)
        return cls(
            show_details=resolve_walkthrough_show_details(resolved),
            show_about=resolve_walkthrough_show_about(resolved),
            show_captions=resolve_walkthrough_show_captions(resolved),
            page_size=resolve_walkthrough_page_size(resolved),
            copy_format=resolve_walkthrough_copy_format(resolved),
            intro_seen=resolve_walkthrough_intro_seen(resolved),
            minimize_to_tray=resolve_walkthrough_minimize_to_tray(resolved),
            write_up=resolve_walkthrough_write_up(resolved),
            write_up_agent=resolve_walkthrough_write_up_agent(resolved),
            write_up_notes=resolve_walkthrough_write_up_notes(resolved),
            write_up_instructions=resolve_walkthrough_write_up_instructions(resolved),
            snap_mode=resolve_walkthrough_snap_mode(resolved),
            auto_mode=resolve_walkthrough_auto_mode(resolved),
            keep_marks=resolve_walkthrough_keep_marks(resolved),
            snap_to_edges=resolve_snap_to_edges(resolved),
            snap_box_infill=resolve_snap_box_infill(resolved),
            snap_redact_style=resolve_snap_redact_style(resolved),
            capture_delay=resolve_walkthrough_capture_delay(resolved),
            title=resolve_walkthrough_title(resolved),
        )


__all__ = [
    "WalkthroughSettings",
    "resolve_snap_box_infill",
    "resolve_snap_redact_style",
    "resolve_snap_to_edges",
    "resolve_walkthrough_auto_mode",
    "resolve_walkthrough_capture_delay",
    "resolve_walkthrough_copy_format",
    "resolve_walkthrough_intro_seen",
    "resolve_walkthrough_keep_marks",
    "resolve_walkthrough_minimize_to_tray",
    "resolve_walkthrough_page_size",
    "resolve_walkthrough_show_about",
    "resolve_walkthrough_show_captions",
    "resolve_walkthrough_show_details",
    "resolve_walkthrough_snap_mode",
    "resolve_walkthrough_title",
    "resolve_walkthrough_write_up",
    "resolve_walkthrough_write_up_agent",
    "resolve_walkthrough_write_up_instructions",
    "resolve_walkthrough_write_up_notes",
]
