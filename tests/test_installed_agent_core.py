"""InstalledAgentCore, the meeting-agent route, its cadence, and agent reports."""
from types import SimpleNamespace

import pytest

from meeting.agent.installed import core as core_module
from meeting.agent.installed import drivers
from meeting.agent.installed.core import InstalledAgentCore, installed_agent
from meeting.agent.installed.drivers import AgentUnavailable, PassOutcome
from meeting.agent.scheduler import INSTALLED_AGENT_CADENCE, CheckpointScheduler
from meeting.interfaces import AgentConfig, CheckpointPayload
from services.ai.installed_agents import InstalledAgent
from services.settings import MeetingAgentCore, SettingsKey
from tests.fakes.agent_core import RecordingAgentTools


class FakeDriver:
    """Plays one pass by calling the pass's tools the way an agent would."""

    tool_prefix = "mcp__openwhisper__"

    def __init__(self, calls=None, outcome=None):
        self.calls = [("patch_state", {"ops": [
            {"op": "set_topic", "text": "Beta", "evidence": ["sg_1"]}]})] if calls is None else calls
        self.outcome = outcome or PassOutcome(ok=True, usage={"total_tokens": 10})
        self.requests = []
        self.personas = None
        self.closed = False

    def start(self, server, personas=None, tools=None):
        self.personas = personas

    def healthy(self):
        return not self.closed

    def run_pass(self, request):
        self.requests.append(request)
        request.emit("start")
        for name, args in self.calls:
            request.tracked_handler()(name, args, {})
        request.emit("settled")
        return self.outcome

    def close(self):
        self.closed = True


@pytest.fixture
def agent(monkeypatch):
    found = InstalledAgent("claude_code", "claude", "2.1.281", account="Claude Team", signed_in=True)
    monkeypatch.setattr(core_module, "resolve_agent", lambda agent_id: found)
    return found


def _core(monkeypatch, driver):
    monkeypatch.setattr(core_module, "make_driver", lambda agent: driver)
    core = InstalledAgentCore("claude_code")
    tools = RecordingAgentTools()
    core.initialize(AgentConfig(meeting_id="m1", provider="claude_code", model="haiku",
                                api_key=None, system_prompt="COPILOT CHARTER"), tools)
    return core, tools


def _payload(**flags):
    segments = [{"id": "sg_1", "start_s": 1.0, "text": "Let's plan the beta.", "channel": "mic"}]
    return CheckpointPayload(request_id="r1", state_snapshot={"cards": {}}, new_segments=segments,
                             **flags)


def test_a_pass_applies_the_agents_tool_calls(monkeypatch, agent):
    driver = FakeDriver()
    core, tools = _core(monkeypatch, driver)
    activity = []
    core.set_activity_callback(activity.append)
    result = core.checkpoint(_payload())
    assert result.ok and [r.ok for r in result.op_results] == [True]
    assert tools.ops == [{"op": "set_topic", "text": "Beta", "evidence": ["sg_1"]}]
    request = driver.requests[0]
    assert request.persona == "build" and request.model == "haiku" and request.effort == "low"
    assert request.system_prompt.startswith("COPILOT CHARTER")
    assert "mcp__openwhisper__patch_state" in request.system_prompt
    assert {a.kind for a in activity} >= {"start", "tool", "settled"}
    core.shutdown()
    assert driver.closed and not core.is_healthy()


def test_a_notes_pass_is_the_note_taker_and_keeps_to_notes(monkeypatch, agent):
    driver = FakeDriver()
    core, tools = _core(monkeypatch, driver)
    result = core.checkpoint(_payload(is_notes=True))
    request = driver.requests[0]
    assert request.persona == "plan"
    assert request.system_prompt == driver.personas["plan"] != driver.personas["build"]
    # set_topic is outside a notes pass's job: refused by the shared policy.
    assert [r.reason for r in result.op_results] == ["notes_only"]
    assert tools.ops == []


def test_streamed_progress_reaches_the_card_only_when_it_changes(monkeypatch, agent):
    driver = FakeDriver(calls=[])
    core, _ = _core(monkeypatch, driver)
    lines = []
    core.set_progress_callback(lines.append)
    for _ in range(50):  # a streaming agent reports every token
        core._on_event("writing", "", "consolidation")
    core._on_event("settled", "", "consolidation")
    assert len(lines) == 2 and lines[0] != lines[1]


def test_the_final_pass_thinks_harder_and_waits_longer(monkeypatch, agent):
    driver = FakeDriver()
    core, _ = _core(monkeypatch, driver)
    core.consolidate(_payload(is_consolidation=True))
    request = driver.requests[0]
    assert request.effort == "medium" and request.timeout_s >= 600


def test_saved_thinking_levels_run_at_what_the_agent_takes(monkeypatch, agent):
    monkeypatch.setattr("services.settings.resolve_meeting_live_thinking", lambda: "off")
    monkeypatch.setattr("services.settings.resolve_meeting_final_thinking", lambda: "ultra")
    driver = FakeDriver()
    core, _ = _core(monkeypatch, driver)
    core.checkpoint(_payload())
    core.consolidate(_payload(is_consolidation=True))
    # Claude Code has no Off and goes up to Max.
    assert [r.effort for r in driver.requests] == ["low", "max"]


def test_tool_calls_after_the_pass_have_no_authority(monkeypatch, agent):
    driver = FakeDriver(calls=[])
    core, tools = _core(monkeypatch, driver)
    core.checkpoint(_payload())
    late = driver.requests[0].handler("patch_state", {"ops": [{"op": "set_topic", "text": "x",
                                                              "evidence": ["sg_1"]}]}, {})
    assert late[1] is True and tools.ops == []


def test_a_failed_run_reports_its_reason(monkeypatch, agent):
    driver = FakeDriver(calls=[], outcome=PassOutcome(ok=False, error="Codex: model not supported"))
    core, _ = _core(monkeypatch, driver)
    result = core.checkpoint(_payload())
    assert not result.ok and result.error == "Codex: model not supported"


@pytest.mark.parametrize("found, message", [
    (None, "not installed on this computer"),
    (InstalledAgent("claude_code", "c", "1.0", problem="OpenWhisper needs Claude Code 2.0.0"), "needs Claude Code"),
    (InstalledAgent("claude_code", "c", "2.1", signed_in=False), "not signed in"),
])
def test_an_unusable_agent_says_why(monkeypatch, found, message):
    monkeypatch.setattr(core_module, "resolve_agent", lambda agent_id: found)
    with pytest.raises(AgentUnavailable, match=message):
        installed_agent("claude_code")


def test_the_factory_builds_installed_cores():
    from meeting.agent.base import create_agent_core

    for kind in MeetingAgentCore.INSTALLED:
        assert isinstance(create_agent_core(kind), InstalledAgentCore)


# ---- cadence ----

def test_installed_agents_get_their_own_cadence():
    engine = SimpleNamespace()
    slow = CheckpointScheduler(engine, InstalledAgentCore("codex"))
    assert slow._base_interval_s == INSTALLED_AGENT_CADENCE.base_interval_s
    assert slow._pace("notes_min_interval_s", 45.0) == INSTALLED_AGENT_CADENCE.notes_min_interval_s
    fast = CheckpointScheduler(engine, SimpleNamespace())
    assert fast._base_interval_s == 15.0 and fast._pace("notes_min_interval_s", 45.0) == 45.0
    explicit = CheckpointScheduler(engine, InstalledAgentCore("codex"), base_interval_s=60.0)
    assert explicit._base_interval_s == 60.0


def test_a_mock_core_is_not_mistaken_for_a_cadence():
    from unittest.mock import MagicMock

    scheduler = CheckpointScheduler(SimpleNamespace(), MagicMock())
    assert scheduler._cadence is None and scheduler._base_interval_s == 15.0


# ---- route ----

@pytest.fixture
def no_pi(monkeypatch):
    import services.update.components as components

    monkeypatch.setattr(components, "meeting_agent_payload_dir", lambda kind="pi": None)


def test_route_for_an_installed_agent(no_pi):
    from services.ai.meeting_agent_route import resolve_meeting_agent_route

    settings = {SettingsKey.MEETING_AGENT_CORE: "codex",
                SettingsKey.MEETING_AGENT_MODELS: {"codex": "gpt-6-sol", "bogus": "x"}}
    route = resolve_meeting_agent_route(settings)
    assert (route.kind, route.provider, route.model, route.endpoint) == (
        "codex", "codex", "gpt-6-sol", None)
    assert route.installed


def test_a_meeting_recorded_with_an_agent_keeps_it(no_pi):
    from services.ai.meeting_agent_route import resolve_meeting_agent_route

    settings = {SettingsKey.MEETING_AGENT_CORE: "direct"}
    route = resolve_meeting_agent_route(settings, {"agent_provider": "opencode_cli",
                                                   "agent_model": "prov/fast"})
    assert (route.kind, route.model) == ("opencode_cli", "prov/fast")


def test_a_text_endpoint_meeting_rerun_on_a_newly_chosen_agent(no_pi):
    from services.ai.meeting_agent_route import resolve_meeting_agent_route

    settings = {SettingsKey.MEETING_AGENT_CORE: "claude_code"}
    route = resolve_meeting_agent_route(settings, {"agent_provider": "openrouter",
                                                   "agent_model": "deepseek/v4"})
    assert (route.kind, route.provider, route.model) == ("claude_code", "claude_code", "")


def test_a_new_meeting_without_pi_keeps_pi_without_a_fallback(no_pi):
    from services.ai.meeting_agent_route import resolve_meeting_agent_route

    route = resolve_meeting_agent_route({SettingsKey.MEETING_AGENT_CORE: "pi"})
    assert route.kind == "pi" and route.endpoint is not None
    assert route.payload_dir is None


@pytest.mark.parametrize("meeting", [None, {
    "agent_provider": "openrouter", "agent_model": "deepseek/saved",
}])
def test_retired_direct_route_migrates_to_pi_for_new_and_saved_meetings(no_pi, meeting):
    from services.ai.meeting_agent_route import resolve_meeting_agent_route

    settings = {SettingsKey.MEETING_AGENT_CORE: "direct",
                SettingsKey.MEETING_LLM_PROVIDER: "openrouter",
                SettingsKey.MEETING_LLM_MODEL: "deepseek/current"}
    route = resolve_meeting_agent_route(settings, meeting)
    assert route.kind == "pi" and route.payload_dir is None
    assert route.provider == "openrouter" and route.endpoint is not None
    assert route.model == ("deepseek/saved" if meeting else "deepseek/current")


def test_packaged_opencode_and_installed_opencode_have_distinct_routes(monkeypatch):
    from services.ai.meeting_agent_route import resolve_meeting_agent_route

    monkeypatch.setattr("services.update.components.meeting_agent_payload_dir",
                        lambda kind: "C:/sdk" if kind == "opencode" else None)
    settings = {SettingsKey.MEETING_AGENT_CORE: "opencode",
                SettingsKey.MEETING_LLM_PROVIDER: "openrouter",
                SettingsKey.MEETING_LLM_MODEL: "deepseek/test"}
    sdk = resolve_meeting_agent_route(settings)
    assert (sdk.kind, sdk.provider, sdk.model, sdk.payload_dir) == (
        "opencode", "openrouter", "deepseek/test", "C:/sdk")
    assert not sdk.installed and sdk.endpoint is not None
    cli = resolve_meeting_agent_route(dict(settings, meeting_agent_core="opencode_cli"))
    assert (cli.kind, cli.provider, cli.model, cli.payload_dir, cli.endpoint) == (
        "opencode_cli", "opencode_cli", "", None, None)
    assert cli.installed


def test_the_archive_ignores_a_recorded_endpoint_for_an_agent(monkeypatch):
    import meeting.web.archive as archive

    monkeypatch.setattr(archive, "open_store", lambda *a, **k: None)
    dashboard = archive.ArchivedMeetingDashboard(
        None, {"id": "m1", "agent_provider": "openrouter", "agent_model": "deepseek/v4"},
        spool_root="", llm_provider="claude_code", llm_model="haiku",
        agent_core_kind="claude_code",
    )
    assert (dashboard.options.llm_provider, dashboard.options.llm_model,
            dashboard.options.llm_endpoint) == ("claude_code", "haiku", None)


# ---- custom reports ----

def test_a_report_through_an_installed_agent(monkeypatch):
    import meeting.custom_report as report

    seen = {}

    def fake_task(agent_id, **kwargs):
        seen.update(kwargs, agent_id=agent_id)
        text, error = kwargs["handler"]("search_transcript", {"query": "beta"})
        assert "beta" in text.lower() and error is False
        return PassOutcome(ok=True, text="# Exec brief\n\nShip October 12.", usage={"total_tokens": 9})

    monkeypatch.setattr("meeting.agent.installed.core.run_agent_task", fake_task)
    segments = [{"id": "sg_1", "start_s": 1.0, "text": "We ship the beta October 12.",
                 "channel": "mic"}]
    result = report.generate_report({"id": "m1", "title": "Sync"}, {"meeting_id": "m1"},
                                    segments, "A brief", provider="claude_code", model="haiku")
    assert result["title"] == "Exec brief"
    assert result["sources"]["provider"] == "claude_code"
    assert result["sources"]["tools_used"] == {"search_transcript": 1}
    assert "finished report" in seen["closing"] and seen["agent_id"] == "claude_code"


def test_a_report_from_a_missing_agent_says_so(monkeypatch):
    import meeting.custom_report as report

    def missing(agent_id, **kwargs):
        raise AgentUnavailable("Codex is not installed on this computer.")

    monkeypatch.setattr("meeting.agent.installed.core.run_agent_task", missing)
    with pytest.raises(report.ReportUnavailable, match="not installed"):
        report.generate_report({"id": "m1"}, {}, [], "A brief", provider="codex", model="")


# ---- reading tasks (walkthrough write-ups) ----

class ReadingDriver(drivers.ClaudeCodeDriver):
    def __init__(self, agent, *, fenced=True, outcome=None):
        super().__init__(agent)
        self.fenced = fenced
        self.outcome = outcome or PassOutcome(ok=True, text="# Write-up")
        self.requests = []

    def start(self, server, personas=None, tools=None):
        pass

    def supports_read_folder(self):
        return self.fenced

    def run_pass(self, request):
        self.requests.append(request)
        return self.outcome


def _reading_task(**overrides):
    values = dict(model="", system_prompt="charter", user_prompt="the pdf", folder=".",
                  timeout_s=60, stall_s=30)
    values.update(overrides)
    return core_module.run_reading_task("claude_code", **values)


def test_a_reading_task_hands_claude_code_the_folders_long_path(monkeypatch, agent, tmp_path):
    driver = ReadingDriver(agent)
    monkeypatch.setattr(core_module, "make_driver", lambda found: driver)
    monkeypatch.setattr(core_module.os.path, "realpath", lambda path: f"LONG:{path}")

    outcome = _reading_task(folder=str(tmp_path))

    assert outcome.text == "# Write-up"
    (request,) = driver.requests
    assert request.read_folder == f"LONG:{tmp_path}"
    assert request.tools == [] and request.user_prompt == "the pdf"
    assert request.system_prompt == "charter"


def test_a_claude_code_that_cannot_be_fenced_is_refused(monkeypatch, agent):
    monkeypatch.setattr(core_module, "make_driver", lambda found: ReadingDriver(found, fenced=False))
    with pytest.raises(AgentUnavailable, match="claude update"):
        _reading_task()


def test_other_agents_cannot_run_reading_tasks(monkeypatch, agent):
    monkeypatch.setattr(core_module, "make_driver", lambda found: FakeDriver())
    with pytest.raises(AgentUnavailable, match="Use Claude Code"):
        _reading_task()


def _viewing_task(agent_id="codex", **overrides):
    values = dict(model="", system_prompt="charter", user_prompt="the words",
                  images=["a.png", "b.png"], timeout_s=60, stall_s=30)
    values.update(overrides)
    return core_module.run_viewing_task(agent_id, **values)


def test_a_viewing_task_sends_the_pictures_and_offers_no_tools(monkeypatch, agent):
    driver = FakeDriver(calls=[], outcome=PassOutcome(ok=True, text="# Write-up"))
    monkeypatch.setattr(core_module, "make_driver", lambda found: driver)

    outcome = _viewing_task()

    assert outcome.text == "# Write-up" and driver.closed
    # OpenCode fixes its system prompt per process, so it is the build persona.
    assert driver.personas == {"build": "charter"}
    (request,) = driver.requests
    assert request.images == ["a.png", "b.png"] and request.tools == []
    assert request.read_folder == "" and request.user_prompt == "the words"


def test_claude_code_reads_the_folder_rather_than_viewing(monkeypatch, agent):
    monkeypatch.setattr(core_module, "make_driver", lambda found: ReadingDriver(found))
    with pytest.raises(AgentUnavailable, match="run_reading_task"):
        _viewing_task("claude_code")


def test_handing_notes_to_your_own_agent_remembers_the_builtin_note_taker():
    from services.ai.meeting_agent_route import (
        builtin_core_to_restore,
        builtin_notes_off,
        hand_notes_to_own_agent,
    )
    from services.settings import settings_manager

    def core():
        return SettingsKey.MEETING_AGENT_CORE.read(settings_manager.load_all_settings())

    # Nothing to go back to: taking the notes back leaves them where they are.
    settings_manager.save_setting(SettingsKey.MEETING_AGENT_CORE, MeetingAgentCore.NONE)
    hand_notes_to_own_agent(False)
    assert core() == MeetingAgentCore.NONE

    settings_manager.save_setting(SettingsKey.MEETING_AGENT_CORE, MeetingAgentCore.CODEX)
    hand_notes_to_own_agent(True)
    assert builtin_notes_off(core())
    assert builtin_core_to_restore() == MeetingAgentCore.CODEX
    # Handing them over twice does not forget which note taker it was.
    hand_notes_to_own_agent(True)
    assert builtin_core_to_restore() == MeetingAgentCore.CODEX

    hand_notes_to_own_agent(False)
    assert core() == MeetingAgentCore.CODEX
