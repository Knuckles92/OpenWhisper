"""Typed settings view and resolvers for UI preferences, overlays, and automation flags."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from services.settings.core import SettingsKey, UiTheme, load_current_settings

resolve_recording_overlay_look = SettingsKey.RECORDING_OVERLAY_LOOK.read
resolve_streaming_overlay_layout = SettingsKey.STREAMING_OVERLAY_LAYOUT.read
resolve_recording_overlay_dot = SettingsKey.RECORDING_OVERLAY_DOT.read
resolve_recording_overlay_text = SettingsKey.RECORDING_OVERLAY_TEXT.read
resolve_recording_overlay_clock = SettingsKey.RECORDING_OVERLAY_CLOCK.read
resolve_show_transcription_progress = SettingsKey.SHOW_TRANSCRIPTION_PROGRESS.read
resolve_ui_font_scale = SettingsKey.UI_FONT_SCALE.read
resolve_streaming_overlay_font_size = SettingsKey.STREAMING_OVERLAY_FONT_SIZE.read
resolve_scratchpad_always_on_top = SettingsKey.SCRATCHPAD_ALWAYS_ON_TOP.read
resolve_developer_mode = SettingsKey.DEVELOPER_MODE.read
resolve_voice_routing_enabled = SettingsKey.VOICE_ROUTING_ENABLED.read
resolve_voice_routing_on_dictation = SettingsKey.VOICE_ROUTING_ON_DICTATION.read
resolve_mcp_events_enabled = SettingsKey.MCP_EVENTS_ENABLED.read


def resolve_ui_theme(settings: Optional[Mapping[str, Any]] = None) -> str:
    """The saved theme; with none saved, Omarchy's own on an Omarchy desktop."""
    from services.system.desktop_session import use_omarchy_ui

    resolved = load_current_settings(settings)
    if SettingsKey.UI_THEME not in resolved and use_omarchy_ui():
        return UiTheme.OMARCHY
    return SettingsKey.UI_THEME.read(resolved)


@dataclass(frozen=True)
class SystemSettings:
    """Validated snapshot of UI appearance, overlay, and system automation preferences."""

    ui_theme: str
    ui_font_scale: int
    recording_overlay_look: str
    streaming_overlay_layout: str
    recording_overlay_dot: bool
    recording_overlay_text: bool
    recording_overlay_clock: bool
    show_transcription_progress: bool
    streaming_overlay_font_size: int
    scratchpad_always_on_top: bool
    developer_mode: bool
    voice_routing_enabled: bool
    voice_routing_on_dictation: bool
    mcp_events_enabled: bool

    @classmethod
    def from_settings(
        cls, settings: Optional[Mapping[str, Any]] = None
    ) -> SystemSettings:
        resolved = load_current_settings(settings)
        return cls(
            ui_theme=resolve_ui_theme(resolved),
            ui_font_scale=resolve_ui_font_scale(resolved),
            recording_overlay_look=resolve_recording_overlay_look(resolved),
            streaming_overlay_layout=resolve_streaming_overlay_layout(resolved),
            recording_overlay_dot=resolve_recording_overlay_dot(resolved),
            recording_overlay_text=resolve_recording_overlay_text(resolved),
            recording_overlay_clock=resolve_recording_overlay_clock(resolved),
            show_transcription_progress=resolve_show_transcription_progress(resolved),
            streaming_overlay_font_size=resolve_streaming_overlay_font_size(resolved),
            scratchpad_always_on_top=resolve_scratchpad_always_on_top(resolved),
            developer_mode=resolve_developer_mode(resolved),
            voice_routing_enabled=resolve_voice_routing_enabled(resolved),
            voice_routing_on_dictation=resolve_voice_routing_on_dictation(resolved),
            mcp_events_enabled=resolve_mcp_events_enabled(resolved),
        )


__all__ = [
    "SystemSettings",
    "resolve_developer_mode",
    "resolve_mcp_events_enabled",
    "resolve_recording_overlay_clock",
    "resolve_recording_overlay_dot",
    "resolve_recording_overlay_look",
    "resolve_recording_overlay_text",
    "resolve_scratchpad_always_on_top",
    "resolve_show_transcription_progress",
    "resolve_streaming_overlay_font_size",
    "resolve_streaming_overlay_layout",
    "resolve_ui_font_scale",
    "resolve_ui_theme",
    "resolve_voice_routing_enabled",
    "resolve_voice_routing_on_dictation",
]
