"""One-time consent dialog for Meeting Mode AI insights.

Shown before the first meeting with AI insights on (and again from the AI
insights switch while consent has not been given). Explains exactly where
transcript text and dashboard state go: the selected text endpoint, which may
be remote or on this computer, or the coding agent the user chose to run AI
insights, which sends them to its own provider under the user's sign-in.
Speech audio routing is configured separately.
"""
import logging
from typing import Final, Optional

from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout

from ui_qt.widgets.buttons import Button, compact_primary_button, neutral_button
from ui_qt.widgets.scrolling_body import ScrollingBody
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)


def _chosen_agent() -> str:
    """The installed or external MCP agent that runs AI insights, or "" for built-in."""
    try:
        from services.settings import (
            MeetingAgentCore,
            resolve_meeting_agent_core,
            settings_manager,
        )

        core = resolve_meeting_agent_core(settings_manager.load_all_settings())
    except Exception:
        logger.warning("Could not read who runs AI insights", exc_info=True)
        return ""
    if core in MeetingAgentCore.INSTALLED or core in (
        MeetingAgentCore.EXTERNAL_MCP,
        MeetingAgentCore.NONE,
    ):
        return core
    return ""


def _backup_agent_name() -> str:
    """The backup agent that may take over AI insights, "" if none."""
    try:
        from services.ai.installed_agents import AGENT_SPECS
        from services.settings import resolve_meeting_backup_agent, settings_manager

        backup = resolve_meeting_backup_agent(settings_manager.load_all_settings())
    except Exception:
        logger.warning("Could not read the backup agent", exc_info=True)
        return ""
    return AGENT_SPECS[backup].name if backup else ""


def _fast_judgments_elsewhere() -> str:
    """Who else receives excerpts under this consent: the Fast judgments judge, "" if none.

    Fast judgments answered on this computer need no consent and send
    nothing, so they are not named.
    """
    try:
        from services.settings import resolve_typesafe_enabled, settings_manager
        from services.ai.typesafe import route_from_settings

        settings = settings_manager.load_all_settings()
        if not resolve_typesafe_enabled(settings):
            return ""
        route = route_from_settings(settings)
    except Exception:
        logger.warning("Could not read the Fast judgments route", exc_info=True)
        return ""
    return "" if route.is_local else f"{route.name} ({route.host})"


class MeetingConsentDialog(QDialog):
    RESULT_CANCEL: Final[str] = "cancel"
    RESULT_ENABLE: Final[str] = "enable"

    def __init__(
        self,
        parent=None,
        destination: Optional[str] = None,
        remote: Optional[bool] = None,
        agent_id: Optional[str] = None,
    ):
        """Initialize the consent dialog.

        Args:
            parent: Parent widget (normally the main window).
            destination: Human-readable endpoint name/host. Resolved from
                the current meeting profile when omitted.
            remote: Whether transcript text would leave this machine.
                Resolved from the current meeting profile when omitted.
            agent_id: The installed agent that runs AI insights ("" for
                OpenWhisper's built-in engine). Read from settings when
                omitted. When an agent runs them, the dialog names it and
                ``destination``/``remote``, which describe the built-in
                engine's endpoint, do not apply.
        """
        super().__init__(parent)
        self.setObjectName("meetingConsentDialog")
        self.result_action = self.RESULT_CANCEL
        self.agent_id = _chosen_agent() if agent_id is None else agent_id
        from services.settings import MeetingAgentCore

        if self.agent_id == MeetingAgentCore.EXTERNAL_MCP:
            self.destination, self.remote = "your external MCP agent", True
        elif self.agent_id == MeetingAgentCore.NONE:
            judge = _fast_judgments_elsewhere()
            self.destination = judge or "this computer"
            self.remote = bool(judge)
        elif self.agent_id:
            from services.ai.installed_agents import AGENT_SPECS

            self.destination, self.remote = AGENT_SPECS[self.agent_id].name, True
        else:
            self.destination, self.remote = self._resolve_destination(
                destination, remote
            )

        self.setWindowTitle("Turn On AI Insights")
        self.setAccessibleName("Turn on AI insights for meetings")
        self.setAccessibleDescription(
            "Consent choice for sending transcript text and dashboard state "
            f"to {self.destination}. Meeting audio is not uploaded."
        )
        self.setMinimumWidth(480)
        self.setModal(True)
        self._fitted = False

        self._setup_ui()

    def setVisible(self, visible: bool) -> None:  # noqa: N802 - Qt API
        if visible and not self._fitted:
            # Before QDialog centers itself, so it centers the final size.
            self._fitted = True
            self.body_scroll.fit_dialog(self)
        super().setVisible(visible)

    @staticmethod
    def _resolve_destination(
        destination: Optional[str],
        remote: Optional[bool],
    ) -> tuple:
        """Fill destination copy from the selected meeting endpoint."""
        if destination and remote is not None:
            return destination, remote
        try:
            from services.settings import (
                resolve_meeting_llm_profile,
                settings_manager,
            )
            from services.ai.text_llm import (
                consent_destination,
                destination_is_remote,
            )

            profile = resolve_meeting_llm_profile(
                settings_manager.load_all_settings()
            )
            if not destination:
                destination = consent_destination(profile)
            if remote is None:
                remote = destination_is_remote(profile)
        except Exception:
            logger.warning("Could not read the meeting text endpoint; assuming it is remote",
                           exc_info=True)
            destination = destination or "the selected text endpoint"
            remote = True if remote is None else remote
        return destination, bool(remote)

    def _location_text(self) -> str:
        """Where transcript text goes, for the chosen engine."""
        from services.settings import MeetingAgentCore

        if self.agent_id == MeetingAgentCore.NONE:
            judge = _fast_judgments_elsewhere()
            if judge:
                return (
                    f"Built-in AI notes are off, so only short transcript excerpts go "
                    f"to {judge} for live highlight pulses and fast judgments.\n\n"
                    "No built-in notes agent runs. You can still invite your own agent "
                    "over MCP anytime."
                )
            return (
                "Built-in AI notes are off, and no remote fast-judgment route is "
                "enabled, so transcript text stays on this computer."
            )
        if self.agent_id == MeetingAgentCore.EXTERNAL_MCP:
            return (
                "To do this, the meeting transcript text and dashboard state "
                "are made available over OpenWhisper's local MCP server to any "
                "agent you have authorized with Act as Meeting Intelligence in "
                "Settings → Automate → API & MCP.\n\n"
                "That external agent uses its own model provider and tools, so "
                "transcript text may leave this computer through that agent. "
                "Prefer a restricted-tool agent session because meeting speech "
                "is untrusted input."
            )
        if self.agent_id:
            name = self.destination
            return (
                f"To do this, the meeting transcript text and the dashboard "
                f"state are sent to {name} on this computer, the coding agent "
                "chosen in Settings → Meeting Mode → Intelligence. It runs them "
                "through its own sign-in and model provider, so transcript "
                "text leaves this computer the way its other requests do.\n\n"
                f"{name} gets OpenWhisper's meeting tools and nothing else: no "
                "files, no shell."
            )
        judge = _fast_judgments_elsewhere()
        judged = (
            f" Fast judgments are on, so short transcript excerpts also go "
            f"to {judge}." if judge else ""
        )
        if self.remote:
            return (
                f"To do this, the meeting transcript text and the dashboard "
                f"state are sent to {self.destination}, using the model "
                f"chosen in Settings → Meeting Mode → Intelligence.\n\n"
                "That destination is remote, so transcript text leaves this "
                f"computer.{judged}"
            )
        if judge:
            return (
                f"To do this, the meeting transcript text and the dashboard "
                f"state are sent to {self.destination}, using the model "
                f"chosen in Settings → Meeting Mode → Intelligence.\n\n"
                f"That destination is on this computer.{judged}"
            )
        return (
            f"To do this, the meeting transcript text and the dashboard "
            f"state are sent to {self.destination}, using the model "
            f"chosen in Settings → Meeting Mode → Intelligence.\n\n"
            "That destination is on this computer, so transcript text "
            "does not leave this machine."
        )

    @staticmethod
    def _backup_text() -> str:
        """Who else may get the transcript if AI insights stop working."""
        name = _backup_agent_name()
        if not name:
            return ""
        return (
            f"If AI insights stop working during a meeting, {name}, your chosen "
            "backup, takes over and receives the transcript through its own "
            "sign-in.\n\n"
        )

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        title = QLabel("Turn on AI insights for meetings?")
        title.setObjectName("headerLabel")
        title.setWordWrap(True)
        layout.addWidget(title)

        # The copy scrolls past a comfortable height; the title and the
        # choices stay put.
        self.body_scroll = ScrollingBody()
        layout.addWidget(self.body_scroll, 1)

        body = WrappedLabel(
            "AI insights keep the meeting's topic, key points, decisions, "
            "action items, and questions updated on the dashboard while you "
            "talk.\n\n"
            f"{self._location_text()}\n\n"
            f"{self._backup_text()}"
            "AI insights do not upload audio. Recordings are saved here. "
            "If Remote computer is selected for meeting speech, microphone and "
            "system audio are sent to your paired host for transcription. "
            "Speaker identification is a "
            "separate setting and, if enabled, uploads the system-audio "
            "recording after the meeting.\n\n"
            "Past-meeting recall is also off by default. If you later "
            "enable it in Settings, excerpts from earlier meetings may "
            "be sent so the agent can recall prior names and decisions."
        )
        body.setObjectName("consentBodyLabel")
        self.body_scroll.add_widget(body)

        toggle_note = WrappedLabel(
            "You can change this for each meeting under "
            '"Who takes notes?" on the Meeting Mode tab. Choosing '
            '"No one" keeps the meeting transcript-only.'
        )
        toggle_note.setObjectName("infoLabel")
        self.body_scroll.add_widget(toggle_note)

        layout.addSpacing(8)
        button_layout = QHBoxLayout()
        button_layout.setSpacing(8)
        button_layout.addStretch()

        not_now_btn = neutral_button(Button("Not now"))
        not_now_btn.setObjectName("meetingConsentNotNowButton")
        not_now_btn.clicked.connect(self.reject)
        button_layout.addWidget(not_now_btn)

        enable_btn = compact_primary_button(Button("Turn on AI insights"))
        enable_btn.setObjectName("meetingConsentEnableButton")
        enable_btn.setProperty("buttonId", "meetingConsentEnableButton")
        enable_btn.clicked.connect(lambda: self._finish(self.RESULT_ENABLE))
        button_layout.addWidget(enable_btn)
        enable_btn.setDefault(True)

        layout.addLayout(button_layout)

    def _finish(self, action: str):
        """Record the chosen action and accept the dialog."""
        self.result_action = action
        self.accept()
