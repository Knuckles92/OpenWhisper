"""Which agent runs a meeting's intelligence, and with what model.

One answer for the live meeting, the archived dashboard, re-runs, and custom
reports. A meeting recorded with an installed agent (Claude Code, Codex,
OpenCode) keeps it, as a meeting recorded on a text endpoint keeps that
endpoint; otherwise the current settings decide.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from services.settings import (
    MeetingAgentCore,
    SettingsKey,
    resolve_meeting_agent_core,
    resolve_meeting_agent_model,
    resolve_meeting_llm_endpoint,
    resolve_meeting_llm_model,
    resolve_meeting_llm_provider,
    settings_manager,
)

@dataclass(frozen=True)
class MeetingAgentRoute:
    """The agent core and model for one meeting.

    Attributes:
        kind: ``MeetingAgentCore`` value.
        provider: Text-endpoint profile id; for an installed agent, its id.
        model: Model id; "" lets an installed agent use its own default.
        endpoint: Text-endpoint snapshot, or None for an installed agent.
        payload_dir: Packaged Pi or OpenCode SDK payload, when selected.
    """

    kind: str
    provider: str
    model: str
    endpoint: Optional[Dict[str, Any]]
    payload_dir: Optional[str] = None

    @property
    def installed(self) -> bool:
        return self.kind in MeetingAgentCore.INSTALLED

    @property
    def external_mcp(self) -> bool:
        return self.kind == MeetingAgentCore.EXTERNAL_MCP

    @property
    def disabled(self) -> bool:
        return self.kind == MeetingAgentCore.NONE


def builtin_notes_off(kind: str) -> bool:
    """True when no built-in note taker runs, so the notes are the user's own agent's."""
    return kind in (MeetingAgentCore.NONE, MeetingAgentCore.EXTERNAL_MCP)


def builtin_core_to_restore(settings: Optional[Mapping[str, Any]] = None) -> str:
    """The built-in note taker to go back to from the user's own agent, or ""."""
    return SettingsKey.MEETING_BUILTIN_AGENT_LAST.read(settings)


def hand_notes_to_own_agent(own: bool) -> None:
    """Give meeting notes to the user's own MCP agent, or back to the built-in one.

    Handing them over turns the built-in note taker off and remembers which
    one it was; taking them back restores it. With nothing remembered the
    built-in note taker stays off, and Settings is where one is chosen.
    """
    settings = settings_manager.load_all_settings()
    kind = resolve_meeting_agent_core(settings)
    if own:
        if builtin_notes_off(kind):
            return
        settings_manager.save_setting(SettingsKey.MEETING_BUILTIN_AGENT_LAST, kind)
        settings_manager.save_setting(SettingsKey.MEETING_AGENT_CORE, MeetingAgentCore.NONE)
        return
    restored = builtin_core_to_restore(settings)
    if restored and builtin_notes_off(kind):
        settings_manager.save_setting(SettingsKey.MEETING_AGENT_CORE, restored)


def resolve_meeting_agent_route(
    settings: Optional[Mapping[str, Any]] = None,
    meeting: Optional[Mapping[str, Any]] = None,
) -> MeetingAgentRoute:
    """The route for a new meeting, or for ``meeting`` when given.

    Args:
        settings: Loaded settings; read from disk when omitted.
        meeting: A stored meeting row, for re-runs and reports on it.
    """
    from services.update.components import meeting_agent_payload_dir

    if settings is None:
        settings = settings_manager.load_all_settings()
    meeting = meeting or {}
    recorded = str(meeting.get("agent_provider") or "")
    if recorded in (MeetingAgentCore.EXTERNAL_MCP, MeetingAgentCore.NONE):
        return MeetingAgentRoute(recorded, recorded, "", None, None)
    if recorded in MeetingAgentCore.INSTALLED:
        return MeetingAgentRoute(recorded, recorded, str(meeting.get("agent_model") or ""), None)

    kind = resolve_meeting_agent_core(settings)
    if kind in (MeetingAgentCore.EXTERNAL_MCP, MeetingAgentCore.NONE):
        return MeetingAgentRoute(kind, kind, "", None, None)
    if kind in MeetingAgentCore.INSTALLED:
        return MeetingAgentRoute(kind, kind, resolve_meeting_agent_model(kind, settings), None)

    payload_dir = meeting_agent_payload_dir(kind)
    if not meeting:
        return MeetingAgentRoute(
            kind,
            resolve_meeting_llm_provider(settings),
            resolve_meeting_llm_model(settings),
            resolve_meeting_llm_endpoint(settings),
            payload_dir,
        )
    from services.ai.text_llm import snapshot_from_meeting

    provider = recorded or resolve_meeting_llm_provider(settings)
    return MeetingAgentRoute(
        kind,
        provider,
        str(meeting.get("agent_model") or "") or resolve_meeting_llm_model(settings),
        snapshot_from_meeting(dict(meeting), settings, fallback_provider=provider).to_dict(),
        payload_dir,
    )
