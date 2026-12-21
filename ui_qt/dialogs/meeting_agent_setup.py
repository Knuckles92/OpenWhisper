"""Copy a meeting-monitoring prompt for an outside MCP agent (and enable MCP if needed)."""

import logging
import socket
from typing import Any, Mapping

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication, QCheckBox, QDialog, QHBoxLayout, QVBoxLayout

from services.agent_mcp.runtime import runtime
from services.agent_mcp.setup import meeting_notes_prompt
from services.settings import SettingsKey, settings_manager
from ui_qt.widgets.buttons import Button, compact_primary_button, neutral_button
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

_MCP_MEETING_PERMISSIONS = {
    SettingsKey.MCP_ENABLED: True,
    SettingsKey.API_LIVE_EVENTS: True,
    SettingsKey.API_MEETING_INTELLIGENCE: True,
}


def mcp_meeting_ready(saved: Mapping[str, Any], status=None) -> bool:
    """True when MCP is running with the permissions needed to follow & annotate meetings."""
    if not all(key.read(saved) is True for key in _MCP_MEETING_PERMISSIONS):
        return False
    current = status if status is not None else runtime.status()
    return getattr(current, "state", "") == "running"


class MeetingAgentSetupDialog(QDialog):
    """Enable MCP meeting permissions (if not already on) and copy the agent prompt.

    Never switches ``MEETING_AGENT_CORE`` or forces built-in AI notes on: external
    MCP agents can monitor any meeting and push notes whenever invited.
    """

    def __init__(
        self,
        parent=None,
        *,
        machine_name: str | None = None,
        meeting_id: str | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("meetingAgentSetupDialog")
        self.setWindowTitle("Copy meeting agent prompt")
        self.setMinimumWidth(420)
        self._started_here = False
        self._machine_name = machine_name or socket.gethostname()
        self._meeting_id = meeting_id
        self._poll = QTimer(self)
        self._poll.setInterval(200)
        self._poll.timeout.connect(self._check_server)

        saved = settings_manager.load_all_settings()
        status = runtime.status()
        already_ready = mcp_meeting_ready(saved, status)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(WrappedLabel(
            "Ask any MCP-connected agent to listen in on your meeting and push "
            "relevant notes, decisions, and action items to the dashboard."
        ))
        if not already_ready:
            layout.addWidget(WrappedLabel(
                "This turns on MCP access with Follow live events and Act as Meeting "
                "Intelligence. Agents with your access token can follow live transcripts "
                "and push notes to meetings (your edits stay protected). Manage access "
                "anytime in Settings → Automate → API & MCP."
            ))

        try:
            from services.remote_asr.settings import load_client_pairing

            pairing = load_client_pairing()
        except Exception:
            pairing = None
        if pairing is not None:
            host_label = pairing.host_name or "your paired host"
            layout.addWidget(WrappedLabel(
                f"Paired with {host_label}: an agent connected to {host_label}'s MCP can "
                "also follow and write notes to meetings on this computer when Act as "
                "Meeting Intelligence is enabled on both computers."
            ))

        self.include_connection = QCheckBox(
            "Include one-time MCP connection details (URL && access token)"
        )
        self.include_connection.setChecked(not already_ready)
        layout.addWidget(self.include_connection)

        self.remote = QCheckBox("My agent runs on another computer over Tailscale")
        self.remote.setVisible(SettingsKey.MCP_TAILSCALE_ENABLED.read(saved))
        self.remote.setEnabled(self.include_connection.isChecked())
        self.include_connection.toggled.connect(self.remote.setEnabled)
        layout.addWidget(self.remote)

        self.status = WrappedLabel(
            "Paste the copied prompt into your agent before or during a meeting. "
            "Tweak the instructions however you like."
        )
        layout.addWidget(self.status)

        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = neutral_button(Button("Cancel"))
        cancel.clicked.connect(self.reject)
        buttons.addWidget(cancel)
        self.copy_button = compact_primary_button(Button(
            "Copy prompt" if already_ready else "Enable MCP and copy prompt"
        ))
        self.copy_button.clicked.connect(self._connect)
        self.copy_button.setDefault(True)
        buttons.addWidget(self.copy_button)
        layout.addLayout(buttons)

    def _connect(self):
        saved = settings_manager.load_all_settings()
        state = runtime.status().state
        if state == "stopping":
            self._retry("MCP is stopping. Try again in a moment.")
            return
        if state in ("stopped", "error"):
            try:
                runtime.start(
                    SettingsKey.MCP_PORT.read(saved),
                    tailscale=SettingsKey.MCP_TAILSCALE_ENABLED.read(saved),
                )
            except Exception:
                logger.warning("Could not start MCP for meeting agent prompt", exc_info=True)
                self._retry(
                    "Could not start MCP. Check the connection in Settings → Automate → API & MCP."
                )
                return
            self._started_here = not SettingsKey.MCP_ENABLED.read(saved)
        self.copy_button.setEnabled(False)
        self.include_connection.setEnabled(False)
        self.remote.setEnabled(False)
        self.status.setText("Starting the connection to OpenWhisper…")
        self._poll.start()
        self._check_server()

    def _check_server(self):
        status = runtime.status()
        if status.state == "starting":
            return
        self._poll.stop()
        if status.state != "running":
            self._started_here = False
            self._retry(status.message)
            return

        include_conn = self.include_connection.isChecked()
        url = ""
        token = ""
        if include_conn:
            url = status.remote_url if self.remote.isChecked() else status.url
            token = runtime.token()
            if not url or not token:
                self._retry(
                    "The agent address or access token is unavailable. "
                    "Check Settings → Automate → API & MCP."
                )
                return

        prompt = meeting_notes_prompt(
            url=url,
            token=token,
            include_connection=include_conn,
            machine_name=self._machine_name,
            meeting_id=self._meeting_id,
        )
        try:
            settings_manager.update_settings(_MCP_MEETING_PERMISSIONS)
        except Exception:
            logger.warning("Could not save MCP meeting permissions", exc_info=True)
            self._retry("Could not save your MCP permissions. Try again.")
            return
        self._started_here = False
        QApplication.clipboard().setText(prompt)
        self.accept()

    def _retry(self, message):
        self._stop_uncommitted_server()
        self.status.setText(message)
        self.copy_button.setText("Try again")
        self.copy_button.setEnabled(True)
        self.include_connection.setEnabled(True)
        self.remote.setEnabled(self.include_connection.isChecked())

    def _stop_uncommitted_server(self):
        if self._started_here and not SettingsKey.MCP_ENABLED.read(settings_manager.load_all_settings()):
            runtime.stop()
        self._started_here = False

    def done(self, result):
        self._poll.stop()
        self._stop_uncommitted_server()
        super().done(result)
