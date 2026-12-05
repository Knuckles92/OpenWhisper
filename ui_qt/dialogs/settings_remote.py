"""Settings → Remote engine: use a paired computer's engine, or share this one.

The page talks to ``RemoteEngineService`` (services/remote_asr/service.py).
Pairing and the tailnet search block on the network, so they run on worker
threads and report back through signals; host events arrive from server
threads and are re-posted to the UI thread the same way.
"""
from __future__ import annotations

import itertools
import logging
import sys
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from PyQt6.QtCore import QByteArray, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QIcon, QImage, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from services.remote_asr import invite as remote_invite
from services.remote_asr import protocol
from services.remote_asr.qr import render_invite_qr_svg_bytes
from services.settings import SettingsKey, settings_manager
from ui_qt.utils.palette import current_palette
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets import (
    AnimatedProgressBar,
    Button,
    DangerButton,
    ElidingComboBox,
    FieldTile,
    InfoTile,
    NoWheelSpinBox,
    PrimaryButton,
    SettingTile,
    WrappedLabel,
)
from ui_qt.widgets.buttons import compact_primary_button, neutral_button
from ui_qt.widgets.button_row import ButtonRow
from ui_qt.widgets.segmented_bar import SegmentedBar
from ui_qt.widgets.settings_switch import SettingsSwitch
from ui_qt.utils.error_messages import show_warning_dialog

logger = logging.getLogger(__name__)

#: The engine's ``config.MODEL_CHOICES`` label.
REMOTE_ENGINE_DISPLAY = "Remote computer"
TAILSCALE_DOWNLOAD_URL = "https://tailscale.com/download"
#: Showing the page again within this long reuses the last tailnet search.
TAILNET_RESCAN_S = 20.0
#: Quiet time after the last port change before sharing restarts on it.
PORT_SETTLE_MS = 600


def _paired_on(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%b %d, %Y").replace(" 0", " ")
    except (TypeError, ValueError):
        return ""


def _size(size: int) -> str:
    from services.cleanup.format_utils import format_file_size

    return format_file_size(size)


def _stored_phrase(stored: dict) -> str:
    """``12 dictations and 3 meetings (1.2 GB)``, or "" when there are none."""
    parts = []
    total = 0
    for kind, one, many in (
        ("dictation", "dictation", "dictations"),
        ("meeting", "meeting", "meetings"),
        ("walkthrough", "walkthrough", "walkthroughs"),
    ):
        summary = stored.get(kind) if isinstance(stored, dict) else None
        count = int((summary or {}).get("count") or 0)
        total += int((summary or {}).get("bytes") or 0)
        if count:
            parts.append(f"{count} {one if count == 1 else many}")
    if not parts:
        return ""
    if len(parts) <= 2:
        joined = " and ".join(parts)
    else:
        joined = f"{', '.join(parts[:-1])} and {parts[-1]}"
    return f"{joined} ({_size(total)})" if total else joined


def _ask_name(parent, title: str, text: str, current: str, own: str) -> Optional[str]:
    """The name typed in ("" goes back to ``own``), or None when canceled."""
    dialog = QDialog(parent)
    dialog.setObjectName("remoteRenameDialog")
    dialog.setWindowTitle(title)
    dialog.setMinimumWidth(360)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(18, 18, 18, 18)
    layout.setSpacing(12)
    layout.addWidget(WrappedLabel(text))
    edit = QLineEdit(current)
    edit.setObjectName("remoteRenameEdit")
    edit.setAccessibleName("Name")
    edit.setPlaceholderText(own)
    edit.setMaxLength(protocol.MAX_NAME)
    edit.setMinimumHeight(36)
    edit.selectAll()
    layout.addWidget(edit)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
    rename = buttons.addButton("Rename", QDialogButtonBox.ButtonRole.AcceptRole)
    rename.setObjectName("primaryButton")
    rename.setDefault(True)
    buttons.accepted.connect(dialog.accept)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec() != QDialog.DialogCode.Accepted:
        return None
    return edit.text()


#: The storage choices, in the order the switch shows them.
RECORD_LOCATIONS = ("local", "host", "both")


class _TileSection(QWidget):
    """Tiles that show or hide as one tab; their grids still reflow with the page."""

    def __init__(self, page: QWidget):
        super().__init__()
        self.setObjectName("remoteSection")
        self._page = page
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.column.setSpacing(8)

    def add_tile_grid(self, grid, tiles, columns) -> None:
        self._page.add_tile_grid(grid, tiles, columns)


_CLIENT_CAPABILITY_SPECS = (
    ("speech", "Speech transcription", "Remote speech engine", "microphone-blue.svg", False),
    ("text_cleanup", "AI Cleanup & Rewrites", "", "wand-purple.svg", True),
    ("fast_judgments", "Fast Judgments", "", "bolt-green.svg", True),
    ("walkthrough_writeup", "Walkthrough Write-Ups", "", "file-text-blue.svg", True),
    ("meeting_ai", "Meeting AI & Speaker ID", "", "users-amber.svg", True),
    ("agent_ask", "Agent Ask", "Assistant queries on host", "cpu-blue.svg", False),
    ("records", "Record Storage", "Host-backed history & meetings", "box-blue.svg", False),
)


class _CapabilityRow(QFrame):
    """One host service or AI capability row inside ``capabilities_tile``."""

    ICON_SIZE = 18

    def __init__(
        self,
        cap_id: str,
        title: str,
        hint: str,
        icon_obj: Optional[QIcon],
        *,
        toggleable: bool,
        first: bool = False,
        last: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.cap_id = cap_id
        self.hint = hint
        self.setObjectName("remoteCapRow")
        self.setProperty("capId", cap_id)
        self.setProperty("first", first)
        self.setProperty("last", last)
        self.setProperty("clickable", False)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(12)

        self.icon_label = QLabel()
        self.icon_label.setObjectName("remoteCapIcon")
        self.icon_label.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)
        if icon_obj is not None:
            self.icon_label.setPixmap(icon_obj.pixmap(self.ICON_SIZE, self.ICON_SIZE))
        layout.addWidget(self.icon_label, alignment=Qt.AlignmentFlag.AlignVCenter)

        text_widget = QWidget()
        text_widget.setObjectName("remoteCapText")
        text_layout = QVBoxLayout(text_widget)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(2)

        self.name_label = WrappedLabel(title)
        self.name_label.setObjectName("remoteCapName")
        self.name_label.setProperty("state", "pending")
        text_layout.addWidget(self.name_label)

        self.state_label = WrappedLabel(hint or "Checking…")
        self.state_label.setObjectName("remoteCapState")
        self.state_label.setProperty("state", "pending")
        text_layout.addWidget(self.state_label)

        layout.addWidget(text_widget, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)

        self.badge: Optional[QLabel] = None
        self.switch: Optional[SettingsSwitch] = None
        if toggleable:
            self.switch = SettingsSwitch()
            self.switch.setObjectName(f"remoteUseHost_{cap_id}")
            self.switch.setAccessibleName(f"Use host for {title}")
            layout.addWidget(self.switch, alignment=Qt.AlignmentFlag.AlignVCenter)
        else:
            self.badge = QLabel("Checking…")
            self.badge.setObjectName("remoteCapBadge")
            self.badge.setProperty("tone", "pending")
            self.badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            layout.addWidget(self.badge, alignment=Qt.AlignmentFlag.AlignVCenter)

    def set_clickable(self, clickable: bool) -> None:
        self.setCursor(
            Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor
        )
        set_style_property(self, "clickable", bool(clickable))

    def mousePressEvent(self, event) -> None:
        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.switch is not None
            and self.switch.isEnabled()
        ):
            self.switch.toggle()
            event.accept()
            return
        super().mousePressEvent(event)


def _set_tile_id(tile, tile_id: str) -> None:
    # Not setObjectName: the theme styles tiles by "settingsTile".
    tile.setProperty("tileId", tile_id)


def _records_location_description(location: str, host: str) -> str:
    return {
        "local": "History, recordings and meetings stay on this computer.",
        "host": (f"New dictations and meetings move to {host} once it has checked "
                 "them. History and Past Meetings list them from there."),
        "both": (f"New dictations and meetings stay here and are copied to {host}. "
                 "Deleting one here deletes both copies."),
    }[location]


def _records_host_problem(status, host: str) -> str:
    """Why the host won't take this computer's records yet, or ""."""
    if status.location == "local":
        return ""
    if status.host_supports is False:
        return f"Update OpenWhisper on {host} to keep records there."
    if status.host_keeps is False:
        return (
            f"{host} isn't keeping records for other computers yet. On {host}, turn on "
            "\"Keep records for paired computers\" under Settings → Remote engine."
        )
    return ""


#: Show per-file byte progress beneath a multi-record bar once one item is at least this large.
_LARGE_RECORD_DETAIL_BYTES = 5 * 1024 * 1024


def _format_storage_progress(progress, host: str) -> tuple[str, str, str]:
    """Return ``(title, meta, detail)`` for the storage tile's progress strip."""
    verb = progress.verb
    pct = progress.percent
    if progress.total > 1:
        if verb == "bringing_back":
            title = f"Bringing records back from {host}"
        else:
            label = {"moving": "Moving", "copying": "Copying"}.get(verb, "Sending")
            title = f"{label} records to {host}"
        meta = f"{progress.completed:,} of {progress.total:,}"
        if pct is not None:
            meta += f" · {pct}%"
        detail = ""
        if progress.current_total_bytes >= _LARGE_RECORD_DETAIL_BYTES:
            kind = progress.current_kind or "record"
            detail = (
                f"Current {kind}: {_size(progress.current_bytes)} / "
                f"{_size(progress.current_total_bytes)}"
            )
        return title, meta, detail

    if progress.total == 1:
        noun = (
            "a meeting" if progress.current_kind == "meeting"
            else "a dictation" if progress.current_kind == "dictation"
            else "a record"
        )
        if verb == "bringing_back":
            title = f"Bringing {noun} back from {host}"
        else:
            label = {"moving": "Moving", "copying": "Copying"}.get(verb, "Sending")
            title = f"{label} {noun} to {host}"
        if progress.current_total_bytes >= 1024 * 1024 and pct is not None:
            meta = (
                f"{_size(progress.current_bytes)} / "
                f"{_size(progress.current_total_bytes)} · {pct}%"
            )
        elif pct is not None:
            meta = f"{pct}%"
        else:
            meta = ""
        return title, meta, ""

    # Indeterminate (total == 0)
    if verb == "bringing_back":
        title = f"Bringing records back from {host}"
    else:
        label = {"moving": "Moving", "copying": "Copying"}.get(verb, "Sending")
        title = f"{label} records to {host}"
    meta = f"{progress.completed:,} done" if progress.completed else ""
    return title, meta, ""


def _sharing_address(state: dict, tailnet, on_tailnet: bool) -> str:
    """Where other computers reach this one, for the sharing status line."""
    where = protocol.format_address(state["address"] or state["host_name"], state["port"])
    if state.get("address_kind") == "vpn":
        where += " (a VPN address; computers on your network may not reach it)"
    if on_tailnet:
        where += f", and on Tailscale as {tailnet.name or tailnet.address} ({tailnet.address})"
    return where


def _sharing_status(state: dict, where: str) -> str:
    if state["error"]:
        return state["error"]
    if state["running"]:
        engine = state["engine"] or {}
        if engine.get("available"):
            return f"Sharing {_engine_phrase(engine)} at {where}."
        return (
            f"Sharing is on at {where}, but no engine is ready to serve: "
            f"{engine.get('status') or 'select a local engine'}."
        )
    if state["enabled"]:
        return "Starting..."
    return ""


def _engine_phrase(engine: dict) -> str:
    """``Whisper turbo on cuda (int8_float32)``, as the main window's status says it."""
    label = str(engine.get("label") or "")
    if not label:
        return ""
    device = str(engine.get("device") or "")
    compute = str(engine.get("compute_type") or "")
    if not device:
        return label
    return f"{label} on {device} ({compute})" if compute else f"{label} on {device}"


class _SectionRelay(QObject):
    """Brings worker and service results to the Qt thread for whichever pages exist then.

    It lives for the session, so neither a worker thread nor a server thread
    calling a listener ever emits on a page: emitting on one raced Settings
    closing, which can crash the process. Qt drops a deleted page's
    connection, and each result carries the token of the page it is for.
    """

    service_event = pyqtSignal(int, str)
    #: (token, pairing or None, the exception or None, the NearbyHost it was for or None)
    pair_finished = pyqtSignal(int, object, object, object)
    #: The six digits a pairing request shows while the host's owner decides.
    pair_code = pyqtSignal(int, str)
    scan_finished = pyqtSignal(int, object)
    records_event = pyqtSignal(int, str)
    records_job_done = pyqtSignal(int, str)
    recovery_job_done = pyqtSignal(int, str)
    capabilities_loaded = pyqtSignal(int, object)


_relay: Optional[_SectionRelay] = None
#: Page tokens, unique across Settings windows because they share the relay.
_tokens = itertools.count(1)


def _section_relay() -> _SectionRelay:
    global _relay
    if _relay is None:
        _relay = _SectionRelay()
    return _relay


class RemoteEngineSection(QObject):
    """Builds the page's tiles and keeps them in step with the service."""

    def __init__(self, parent=None, records=None):
        super().__init__(parent)
        self._service = None
        # The record sync (services/remote_records/sync.py); tests pass their own.
        if records is None:
            from services.remote_records.sync import record_sync

            records = record_sync
        self._records = records
        self._records_busy = ""
        self._records_note = ""
        self._records_transferring = False
        self._recovery_busy = False
        self._select_engine: Optional[Callable[[str], None]] = None
        self._set_rail_value: Optional[Callable[[str], None]] = None
        self._pairing_busy = False
        self._built = False
        self._scan = None
        self._scan_busy = False
        self._scan_at = 0.0
        self._sweeping = False
        #: The address-and-code row is open (asked for, or "Use a code").
        self._manual = False
        #: While a pairing request waits on the host: {"name", "sas", "canceled"}.
        self._request = None
        self._invite_server: Optional[remote_invite.HostInviteServer] = None
        self._custom_invite_server = False
        self._active_invite_url = ""
        self._host_caps: dict = {}
        self._host_ai_meta: dict = {}
        self._caps_busy = False
        self._caps_loaded_for = ""
        #: Marks what the shared relay brings back for this page.
        self._token = token = next(_tokens)
        relay = _section_relay()
        # The service and the record sync call these on their own threads.
        service_event, records_event = relay.service_event, relay.records_event
        self._listener = lambda kind: service_event.emit(token, kind)
        self._records_listener = lambda kind: records_event.emit(token, kind)
        relay.service_event.connect(self._on_service_event)
        relay.records_event.connect(self._on_records_event)
        relay.records_job_done.connect(self._on_records_job_done)
        relay.recovery_job_done.connect(self._on_recovery_job_done)
        relay.pair_finished.connect(self._on_pair_finished)
        relay.pair_code.connect(self._on_pair_code)
        relay.scan_finished.connect(self._on_scan_finished)
        relay.capabilities_loaded.connect(self._on_capabilities_loaded)
        self._countdown = QTimer(self)
        self._countdown.setInterval(1000)
        self._countdown.timeout.connect(self._refresh_pairing_code)

    # ---- construction ----

    def build(self, dialog, layout: QVBoxLayout, icon: Callable[[str], QIcon]) -> None:
        self._set_rail_value = lambda text: dialog.rail.set_value("remote_engine", text)

        # Two audiences share this page: someone using another computer's
        # engine, and someone sharing this one. Tabs keep each to one screen.
        page = layout.parentWidget()
        self.tabs = SegmentedBar(
            (("Use another computer", "Not paired"), ("Share this computer", "Off"))
        )
        self.tabs.setAccessibleName("Remote engine role")
        self.client_container = _TileSection(page)
        self.host_container = _TileSection(page)
        self.host_container.hide()
        self._tab_chosen = False
        self.tabs.activated.connect(lambda _index: setattr(self, "_tab_chosen", True))
        self.tabs.currentIndexChanged.connect(self._show_section)
        layout.addWidget(self.tabs)
        layout.addWidget(self.client_container)
        layout.addWidget(self.host_container)

        # Client, before pairing: the computers nearby that share their
        # engine, found on this network and the tailnet; or an address and
        # code typed in.
        self.find_tile = InfoTile(
            "Find a computer",
            "",
            icon("world-blue.svg"),
        )
        _set_tile_id(self.find_tile, "remoteFindTile")
        self.find_list = QWidget()
        self.find_list.setObjectName("remoteFindList")
        self._find_layout = QVBoxLayout(self.find_list)
        self._find_layout.setContentsMargins(0, 0, 0, 0)
        self._find_layout.setSpacing(6)
        self.find_tile.add_body(self.find_list)

        # While the host's owner decides on a pairing request: the number
        # both screens show, and a way to stop waiting.
        self.wait_box = QWidget()
        self.wait_box.setObjectName("remoteWaitBox")
        wait_layout = QHBoxLayout(self.wait_box)
        wait_layout.setContentsMargins(0, 0, 0, 0)
        wait_layout.setSpacing(12)
        self.wait_code_label = QLabel("")
        self.wait_code_label.setObjectName("remoteWaitCode")
        self.wait_code_label.setAccessibleName("Pairing number")
        self.wait_label = WrappedLabel("")
        self.wait_label.setObjectName("remoteWaitLabel")
        self.wait_cancel_button = Button("Cancel")
        self.wait_cancel_button.setObjectName("remoteWaitCancelButton")
        self.wait_cancel_button.clicked.connect(self._cancel_request)
        wait_layout.addWidget(self.wait_code_label)
        wait_layout.addWidget(self.wait_label, stretch=1)
        wait_layout.addWidget(self.wait_cancel_button)
        self.wait_box.hide()
        self.find_tile.add_body(self.wait_box)

        find_actions = QHBoxLayout()
        find_actions.setContentsMargins(0, 0, 0, 0)
        self.search_button = Button("Search again")
        self.search_button.setObjectName("remoteSearchButton")
        self.search_button.clicked.connect(lambda: self.scan_nearby(force=True))
        self.sweep_button = Button("Check every address")
        self.sweep_button.setObjectName("remoteSweepButton")
        self.sweep_button.setToolTip(
            "Try each address on this network, for routers that hide computers from a search"
        )
        self.sweep_button.clicked.connect(lambda: self.scan_nearby(force=True, sweep=True))
        self.manual_button = Button("Enter an address")
        self.manual_button.setObjectName("remoteManualButton")
        self.manual_button.clicked.connect(self._show_manual)
        find_actions.addWidget(self.search_button)
        find_actions.addWidget(self.sweep_button)
        find_actions.addWidget(self.manual_button)
        find_actions.addStretch(1)
        self.find_tile.add_body_layout(find_actions)

        # Client: pair with a host, then select the engine.
        self.client_tile = InfoTile(
            "Paired host",
            "",
            icon("server-blue.svg"),
        )
        _set_tile_id(self.client_tile, "remoteClientTile")
        self.pair_row = QWidget()
        self.pair_row.setObjectName("remotePairRow")
        pair_layout = QHBoxLayout(self.pair_row)
        pair_layout.setContentsMargins(0, 0, 0, 0)
        pair_layout.setSpacing(8)
        self.address_edit = QLineEdit()
        self.address_edit.setObjectName("remoteAddressEdit")
        self.address_edit.setPlaceholderText("Host address, e.g. 192.168.1.20 or devbox.local")
        self.address_edit.setMinimumHeight(36)
        self.code_edit = QLineEdit()
        self.code_edit.setObjectName("remoteCodeEdit")
        self.code_edit.setPlaceholderText("Pairing code")
        self.code_edit.setMaxLength(12)
        self.code_edit.setMinimumHeight(36)
        self.code_edit.setMaximumWidth(150)
        self.code_edit.returnPressed.connect(self._pair)
        self.pair_button = PrimaryButton("Pair")
        self.pair_button.setObjectName("remotePairButton")
        self.pair_button.clicked.connect(self._pair)
        pair_layout.addWidget(self.address_edit, stretch=1)
        pair_layout.addWidget(self.code_edit)
        pair_layout.addWidget(self.pair_button)
        self.pair_row.hide()
        self.find_tile.add_body(self.pair_row)

        # Paste an openwhisper://pair?... invite link or .openwhisper-invite JSON.
        self.invite_link_row = QWidget()
        self.invite_link_row.setObjectName("remoteInviteLinkRow")
        invite_link_layout = QHBoxLayout(self.invite_link_row)
        invite_link_layout.setContentsMargins(0, 4, 0, 0)
        invite_link_layout.setSpacing(8)
        self.invite_link_edit = QLineEdit()
        self.invite_link_edit.setObjectName("remoteInviteLinkEdit")
        self.invite_link_edit.setPlaceholderText("Paste invite link (openwhisper://pair?...)")
        self.invite_link_edit.setAccessibleName("Paste host invite link")
        self.invite_link_edit.setMinimumHeight(36)
        self.invite_link_edit.returnPressed.connect(self._pair_invite_link)
        self.invite_link_button = Button("Use invite link")
        self.invite_link_button.setObjectName("remoteInviteLinkButton")
        self.invite_link_button.clicked.connect(self._pair_invite_link)
        invite_link_layout.addWidget(self.invite_link_edit, stretch=1)
        invite_link_layout.addWidget(self.invite_link_button)
        self.find_tile.add_body(self.invite_link_row)

        self.find_message = WrappedLabel("")
        self.find_message.setObjectName("remoteFindMessage")
        self.find_tile.add_body(self.find_message)

        self.credential_recovery = QWidget()
        self.credential_recovery.setObjectName("remoteCredentialRecovery")
        recovery_layout = QVBoxLayout(self.credential_recovery)
        recovery_layout.setContentsMargins(0, 0, 0, 0)
        recovery_layout.setSpacing(8)
        self.credential_help = WrappedLabel("")
        self.credential_help.setObjectName("remoteCredentialHelp")
        self.credential_help.setTextFormat(Qt.TextFormat.PlainText)
        recovery_layout.addWidget(self.credential_help)
        self.retry_key_button = neutral_button(Button(
            "Retry Keychain access" if sys.platform == "darwin" else "Retry saving key"
        ))
        self.retry_key_button.setObjectName("remoteRetryKeyButton")
        self.retry_key_button.clicked.connect(self._retry_pairing_save)
        self.open_keychain_button = neutral_button(Button("Open Keychain Access"))
        self.open_keychain_button.setObjectName("remoteOpenKeychainButton")
        self.open_keychain_button.clicked.connect(self._open_keychain)
        self.open_keychain_button.setVisible(sys.platform == "darwin")
        credential_actions = ButtonRow([self.retry_key_button, self.open_keychain_button])
        credential_actions.setObjectName("remoteCredentialActions")
        recovery_layout.addWidget(credential_actions)
        self.credential_recovery.hide()
        self.find_tile.add_body(self.credential_recovery)

        self.paired_row = QWidget()
        self.paired_row.setObjectName("remotePairedRow")
        paired_layout = QVBoxLayout(self.paired_row)
        paired_layout.setContentsMargins(0, 0, 0, 0)
        paired_layout.setSpacing(8)
        self.use_button = PrimaryButton("Use for dictation")
        self.use_button.setObjectName("remoteUseButton")
        self.use_button.clicked.connect(self._use_engine)
        self.manage_button = Button("Manage host models")
        self.manage_button.setObjectName("remoteManageModelsButton")
        self.manage_button.clicked.connect(self._manage_models)
        self.rename_host_button = Button("Rename host")
        self.rename_host_button.setObjectName("remoteRenameHostButton")
        self.rename_host_button.setToolTip("Change the name this computer shows for the host")
        self.rename_host_button.clicked.connect(self._rename_host)
        self.forget_button = Button("Forget host")
        self.forget_button.setObjectName("remoteForgetButton")
        self.forget_button.clicked.connect(self._forget)
        use_row = QHBoxLayout()
        use_row.addWidget(self.use_button)
        self.meeting_use_button = Button("Use for meetings")
        self.meeting_use_button.setObjectName("remoteUseForMeetingsButton")
        def use_for_meetings():
            from ui_qt.dialogs.settings_destinations import MEETING_VOICE
            dialog.models.use_remote_for_meetings()
            dialog.select_destination(MEETING_VOICE)
        self.meeting_use_button.clicked.connect(use_for_meetings)
        use_row.addWidget(self.meeting_use_button)
        use_row.addStretch(1)
        paired_layout.addLayout(use_row)
        manage_row = QHBoxLayout()
        manage_row.addWidget(self.manage_button)
        manage_row.addWidget(self.rename_host_button)
        manage_row.addWidget(self.forget_button)
        manage_row.addStretch(1)
        paired_layout.addLayout(manage_row)
        self.client_tile.add_body(self.paired_row)

        self.client_message = WrappedLabel("")
        self.client_message.setObjectName("remoteClientMessage")
        self.client_tile.add_body(self.client_message)
        # Paired on this network only: how to keep using it away from home.
        self.tailscale_hint = WrappedLabel("")
        self.tailscale_hint.setObjectName("remoteTailscaleHint")
        self.tailscale_hint.setTextFormat(Qt.TextFormat.RichText)
        self.tailscale_hint.setOpenExternalLinks(True)
        self.tailscale_hint.hide()
        self.client_tile.add_body(self.tailscale_hint)

        # Client: where this computer's history, recordings and meetings go.
        self.storage_tile = InfoTile(
            "Where records are kept",
            "",
            icon("box-blue.svg"),
        )
        _set_tile_id(self.storage_tile, "remoteStorageTile")
        switch = QFrame()
        switch.setObjectName("recordsLocationSwitch")
        switch_layout = QHBoxLayout(switch)
        switch_layout.setContentsMargins(2, 2, 2, 2)
        switch_layout.setSpacing(2)
        self._location_group = QButtonGroup(self)
        self.location_buttons = {}
        for location, label in zip(RECORD_LOCATIONS, ("This computer", "Host", "Both")):
            button = QPushButton(label)
            button.setObjectName("recordsLocationBtn")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setMinimumHeight(30)
            button.clicked.connect(lambda _checked=False, value=location: self._choose_location(value))
            self._location_group.addButton(button)
            switch_layout.addWidget(button)
            self.location_buttons[location] = button
        switch_row = QHBoxLayout()
        switch_row.setContentsMargins(0, 0, 0, 0)
        switch_row.addWidget(switch)
        switch_row.addStretch(1)
        self.storage_tile.add_body_layout(switch_row)
        self.storage_progress_box = QWidget()
        self.storage_progress_box.setObjectName("remoteStorageProgressBox")
        progress_layout = QVBoxLayout(self.storage_progress_box)
        progress_layout.setContentsMargins(0, 4, 0, 2)
        progress_layout.setSpacing(6)
        progress_header = QHBoxLayout()
        progress_header.setContentsMargins(0, 0, 0, 0)
        progress_header.setSpacing(8)
        self.storage_progress_title = WrappedLabel("")
        self.storage_progress_title.setObjectName("remoteStorageProgressTitle")
        self.storage_progress_meta = QLabel("")
        self.storage_progress_meta.setObjectName("remoteStorageProgressMeta")
        self.storage_progress_meta.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        progress_header.addWidget(self.storage_progress_title, stretch=1)
        progress_header.addWidget(self.storage_progress_meta)
        progress_layout.addLayout(progress_header)
        self.storage_progress_bar = AnimatedProgressBar(bar_height=6)
        self.storage_progress_bar.setObjectName("remoteStorageProgressBar")
        progress_layout.addWidget(self.storage_progress_bar)
        self.storage_progress_detail = WrappedLabel("")
        self.storage_progress_detail.setObjectName("remoteStorageProgressDetail")
        self.storage_progress_detail.hide()
        progress_layout.addWidget(self.storage_progress_detail)
        self.storage_progress_box.hide()
        self.storage_tile.add_body(self.storage_progress_box)
        self.storage_status = WrappedLabel("")
        self.storage_status.setObjectName("remoteStorageStatus")
        self.storage_tile.add_body(self.storage_status)
        storage_actions = QHBoxLayout()
        storage_actions.setContentsMargins(0, 0, 0, 0)
        self.send_existing_button = Button("Move existing records")
        self.send_existing_button.setObjectName("remoteSendExistingButton")
        self.send_existing_button.clicked.connect(self._send_existing)
        self.bring_back_button = Button("Bring records back")
        self.bring_back_button.setObjectName("remoteBringBackButton")
        self.bring_back_button.clicked.connect(self._bring_back)
        self.retry_records_button = Button("Try again")
        self.retry_records_button.setObjectName("remoteRetryRecordsButton")
        self.retry_records_button.clicked.connect(lambda: self._records.wake(now=True))
        storage_actions.addWidget(self.send_existing_button)
        storage_actions.addWidget(self.bring_back_button)
        storage_actions.addWidget(self.retry_records_button)
        storage_actions.addStretch(1)
        self.storage_tile.add_body_layout(storage_actions)

        # Client: live capabilities advertised by the paired host (ready.capabilities) + quick toggles.
        self.capabilities_tile = InfoTile(
            "Host services & AI capabilities",
            "Features offered by your paired host. Using host services needs no API keys on this computer.",
            icon("wand-purple.svg"),
        )
        _set_tile_id(self.capabilities_tile, "remoteCapabilitiesTile")
        self.capabilities_status_label = WrappedLabel("")
        self.capabilities_status_label.setObjectName("remoteCapabilitiesStatus")
        self.capabilities_tile.add_body(self.capabilities_status_label)
        self.capabilities_list = QFrame()
        self.capabilities_list.setObjectName("remoteCapabilitiesList")
        caps_list_layout = QVBoxLayout(self.capabilities_list)
        caps_list_layout.setContentsMargins(0, 0, 0, 0)
        caps_list_layout.setSpacing(0)
        self._client_cap_rows: dict = {}
        self.client_use_host_switches: dict = {}
        last_idx = len(_CLIENT_CAPABILITY_SPECS) - 1
        for idx, (cap_id, label_text, hint_text, icon_name, toggleable) in enumerate(
            _CLIENT_CAPABILITY_SPECS
        ):
            cap_row = _CapabilityRow(
                cap_id,
                label_text,
                hint_text,
                icon(icon_name),
                toggleable=toggleable,
                first=(idx == 0),
                last=(idx == last_idx),
            )
            if cap_row.switch is not None:
                cap_row.switch.toggled.connect(
                    lambda checked, cid=cap_id: self._on_client_use_host_toggled(cid, checked)
                )
                self.client_use_host_switches[cap_id] = cap_row.switch
            self._client_cap_rows[cap_id] = (cap_row, cap_row.state_label, cap_row.switch)
            caps_list_layout.addWidget(cap_row)
        self.capabilities_tile.add_body(self.capabilities_list)
        cap_actions = QHBoxLayout()
        cap_actions.setContentsMargins(0, 4, 0, 0)
        self.refresh_caps_button = Button("Refresh host capabilities")
        self.refresh_caps_button.setObjectName("remoteRefreshCapsButton")
        self.refresh_caps_button.clicked.connect(lambda: self._fetch_capabilities(force=True))
        cap_actions.addWidget(self.refresh_caps_button)
        cap_actions.addStretch(1)
        self.capabilities_tile.add_body_layout(cap_actions)
        self.capabilities_tile.hide()

        dialog._tile_group(
            self.client_container.column,
            "",
            [self.find_tile, self.client_tile, self.capabilities_tile, self.storage_tile],
            columns=1,
            intro=(
                "Dictate or record meetings here while a faster computer does the transcription. "
                "On that computer, open Share this computer and turn on sharing; it then shows "
                "up below."
            ),
        )

        # Host: share the engine selected on this computer.
        self.share_tile = SettingTile(
            "Share this computer's engine",
            "Paired computers can dictate or transcribe meetings with the engine selected here, "
            "and switch it to any model downloaded here. The connection is encrypted and only "
            "computers you pair can use it. Windows may ask once to allow private networks.",
            icon("server-blue.svg"),
        )
        _set_tile_id(self.share_tile, "remoteShareTile")
        self.share_tile.checkbox.toggled.connect(self._on_share_toggled)
        self.host_status = WrappedLabel("")
        self.host_status.setObjectName("remoteHostStatus")
        self.share_tile.add_body(self.host_status)
        self.host_identity = WrappedLabel("")
        self.host_identity.setObjectName("remoteHostIdentity")
        self.host_identity.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.share_tile.add_body(self.host_identity)
        # What may keep other computers out (services/remote_asr/reachability.py).
        self.host_notes = QWidget()
        self.host_notes.setObjectName("remoteHostNotes")
        self._host_notes_layout = QVBoxLayout(self.host_notes)
        self._host_notes_layout.setContentsMargins(0, 0, 0, 0)
        self._host_notes_layout.setSpacing(6)
        self._host_notes_shown: tuple = ()
        self.host_notes.hide()
        self.share_tile.add_body(self.host_notes)

        self.tailscale_tile = SettingTile(
            "Pair my Tailscale computers without a code",
            "",
            icon("world-blue.svg"),
        )
        _set_tile_id(self.tailscale_tile, "remoteTailscaleTile")
        self.tailscale_tile.checkbox.toggled.connect(self._on_tailscale_trust_toggled)

        self.management_tile = SettingTile(
            "Allow paired computers to manage models",
            "Paired computers can browse the model catalog and download models and verified "
            "speech runtimes here, using this computer's network and storage. Its Hugging Face "
            "download policy still applies. Turning this off blocks new requests; downloads "
            "already started continue. Choosing an already-downloaded model never needs it.",
            icon("server-blue.svg"),
        )
        _set_tile_id(self.management_tile, "remoteModelManagementTile")
        self.management_tile.checkbox.toggled.connect(self._on_model_management_toggled)

        self.keep_records_tile = SettingTile(
            "Keep records for paired computers",
            "Paired computers can keep their dictation history, recordings and meetings here. "
            "They show in History and Past Meetings, marked with the computer they came from, "
            "and each computer can see and delete only its own. Turning this off stops new "
            "ones; what's kept stays until that computer brings it back or you remove it below.",
            icon("box-blue.svg"),
        )
        _set_tile_id(self.keep_records_tile, "remoteKeepRecordsTile")
        self.keep_records_tile.checkbox.toggled.connect(self._on_keep_records_toggled)

        self.manage_mcp_tile = SettingTile(
            "Allow paired computers to manage MCP",
            "Paired computers can turn this computer's MCP server on or off, change what "
            "assistants may do, and copy its access token. That token can read every saved "
            "dictation and meeting here, including other computers' records. Turning this off "
            "blocks new requests at once.",
            icon("key-blue.svg"),
        )
        _set_tile_id(self.manage_mcp_tile, "remoteManageMcpTile")
        self.manage_mcp_tile.checkbox.toggled.connect(self._on_manage_mcp_toggled)

        # Opt-in Host AI service toggles (Phase 1 contracts).
        self.host_ai_tiles: dict = {}
        _ai_icons = {
            "text_cleanup": "wand-purple.svg",
            "fast_judgments": "bolt-green.svg",
            "walkthrough_writeup": "file-text-blue.svg",
            "meeting_ai": "users-amber.svg",
            "agent_ask": "cpu-blue.svg",
        }
        for cap_id, attr_name, fallback_key, title, desc in remote_invite.HOST_CAPABILITY_SPECS:
            tile = SettingTile(title, desc, icon(_ai_icons.get(cap_id, "wand-purple.svg")))
            _set_tile_id(tile, f"remoteHostAi_{cap_id}")
            tile.checkbox.toggled.connect(
                lambda checked, c=cap_id, a=attr_name, fk=fallback_key: self._on_host_ai_toggled(
                    c, a, fk, checked
                )
            )
            self.host_ai_tiles[cap_id] = tile
        self.text_cleanup_tile = self.host_ai_tiles["text_cleanup"]
        self.fast_judgments_tile = self.host_ai_tiles["fast_judgments"]
        self.walkthrough_writeup_tile = self.host_ai_tiles["walkthrough_writeup"]
        self.meeting_ai_tile = self.host_ai_tiles["meeting_ai"]
        self.agent_ask_tile = self.host_ai_tiles["agent_ask"]

        # Share Client Invite Link card (HostInviteServer + QR + optional LAN cache).
        self.invite_tile = InfoTile(
            "Share Client Invite Link",
            "Create a temporary 15-minute link on your LAN or Tailscale that downloads "
            "OpenWhisper Client and pairs with this computer's verified certificate in one click.",
            icon("world-blue.svg"),
        )
        _set_tile_id(self.invite_tile, "remoteInviteTile")
        self.invite_url_label = WrappedLabel("No active invite link.")
        self.invite_url_label.setObjectName("remoteInviteUrlLabel")
        self.invite_url_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.invite_tile.add_body(self.invite_url_label)
        invite_actions = QHBoxLayout()
        invite_actions.setContentsMargins(0, 0, 0, 0)
        invite_actions.setSpacing(8)
        self.invite_generate_button = PrimaryButton("Generate invite link")
        self.invite_generate_button.setObjectName("remoteInviteGenerateButton")
        self.invite_generate_button.clicked.connect(self._generate_invite)
        self.invite_copy_button = Button("Copy link")
        self.invite_copy_button.setObjectName("remoteInviteCopyButton")
        self.invite_copy_button.clicked.connect(self._copy_invite_link)
        self.invite_copy_button.setEnabled(False)
        self.invite_qr_button = Button("Show QR")
        self.invite_qr_button.setObjectName("remoteInviteQrButton")
        self.invite_qr_button.clicked.connect(self._show_invite_qr)
        self.invite_qr_button.setEnabled(False)
        self.invite_revoke_button = Button("Revoke")
        self.invite_revoke_button.setObjectName("remoteInviteRevokeButton")
        self.invite_revoke_button.clicked.connect(self._revoke_invite)
        self.invite_revoke_button.setEnabled(False)
        invite_actions.addWidget(self.invite_generate_button)
        invite_actions.addWidget(self.invite_copy_button)
        invite_actions.addWidget(self.invite_qr_button)
        invite_actions.addWidget(self.invite_revoke_button)
        invite_actions.addStretch(1)
        self.invite_tile.add_body_layout(invite_actions)

        self.invite_cache_tile = SettingTile(
            "Cache Client installers on LAN",
            "Serve SHA-256-verified Client installers directly from this host instead of "
            "linking to GitHub Releases. Useful for offline or bandwidth-limited networks.",
            icon("download-blue.svg"),
        )
        _set_tile_id(self.invite_cache_tile, "remoteInviteCacheTile")
        self.invite_cache_tile.checkbox.toggled.connect(self._on_invite_cache_toggled)

        self.port_spin = NoWheelSpinBox()
        self.port_spin.setObjectName("remotePortSpin")
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(protocol.DEFAULT_PORT)
        self.port_spin.setMinimumHeight(40)
        self.port_spin.setMinimumWidth(120)
        self.port_spin.setKeyboardTracking(False)
        self.port_spin.valueChanged.connect(self._on_port_changed)
        self._saved_port: Optional[int] = None
        self._port_timer = QTimer(self.port_spin)
        self._port_timer.setSingleShot(True)
        self._port_timer.setInterval(PORT_SETTLE_MS)
        self._port_timer.timeout.connect(self._apply_port)
        self.port_tile = FieldTile(
            "Port",
            f"Clients connect to this port. {protocol.DEFAULT_PORT} unless "
            "something else already uses it.",
            self.port_spin,
            icon("bolt-green.svg"),
            compact=True,
        )

        self.devices_tile = InfoTile(
            "Paired computers",
            "Computers that can use this engine. One that finds this computer can ask to pair, "
            "and you're asked here to allow it. Removing one cuts it off at once.",
            icon("key-blue.svg"),
        )
        _set_tile_id(self.devices_tile, "remoteDevicesTile")
        self.pairing_box = QWidget()
        self.pairing_box.setObjectName("remotePairingBox")
        pairing_layout = QHBoxLayout(self.pairing_box)
        pairing_layout.setContentsMargins(0, 0, 0, 0)
        pairing_layout.setSpacing(12)
        self.pairing_code_label = QLabel("")
        self.pairing_code_label.setObjectName("remotePairingCode")
        for label in (self.pairing_code_label, self.wait_code_label):
            font = label.font()
            font.setPointSizeF(font.pointSizeF() * 1.8)
            font.setBold(True)
            font.setLetterSpacing(font.SpacingType.AbsoluteSpacing, 3)
            label.setFont(font)
        self.pairing_expiry_label = WrappedLabel("")
        self.pairing_expiry_label.setObjectName("remotePairingExpiry")
        self.cancel_pairing_button = Button("Cancel")
        self.cancel_pairing_button.setObjectName("remoteCancelPairingButton")
        self.cancel_pairing_button.clicked.connect(self._cancel_pairing)
        pairing_layout.addWidget(self.pairing_code_label)
        pairing_layout.addWidget(self.pairing_expiry_label, stretch=1)
        pairing_layout.addWidget(self.cancel_pairing_button)
        self.devices_tile.add_body(self.pairing_box)
        self.pair_device_button = PrimaryButton("Show a pairing code")
        self.pair_device_button.setToolTip(
            "For a computer that enters this one's address, or runs an older OpenWhisper"
        )
        self.pair_device_button.setObjectName("remotePairDeviceButton")
        self.pair_device_button.clicked.connect(self._open_pairing)
        self.open_host_mode_button = Button("Host storage && folders…")
        self.open_host_mode_button.setObjectName("remoteOpenHostModeButton")
        self.open_host_mode_button.setToolTip(
            "Inspect client folders, disk fullness, and storage quotas in Host Mode settings"
        )
        self.open_host_mode_button.clicked.connect(self._open_host_mode)
        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addWidget(self.pair_device_button)
        button_row.addWidget(self.open_host_mode_button)
        button_row.addStretch(1)
        self.devices_tile.add_body_layout(button_row)
        self.devices_list = QWidget()
        self.devices_list.setObjectName("remoteDevicesList")
        self._devices_layout = QVBoxLayout(self.devices_list)
        self._devices_layout.setContentsMargins(0, 0, 0, 0)
        self._devices_layout.setSpacing(6)
        self.devices_tile.add_body(self.devices_list)
        self.recover_records_button = Button("Recover stored records…")
        self.recover_records_button.setObjectName("remoteRecoverRecordsButton")
        self.recover_records_button.setToolTip("Reconnect records from an old pairing to a paired computer")
        self.recover_records_button.clicked.connect(self._recover_records)
        recover_row = QHBoxLayout()
        recover_row.setContentsMargins(0, 0, 0, 0)
        recover_row.addWidget(self.recover_records_button)
        recover_row.addStretch(1)
        self.devices_tile.add_body_layout(recover_row)
        self.recovery_message = WrappedLabel("")
        self.recovery_message.setObjectName("infoLabel")
        self.recovery_message.setTextFormat(Qt.TextFormat.PlainText)
        self.recovery_message.hide()
        self.devices_tile.add_body(self.recovery_message)

        dialog._tile_group(
            self.host_container.column,
            "",
            [
                self.share_tile,
                self.invite_tile,
                self.invite_cache_tile,
                self.text_cleanup_tile,
                self.fast_judgments_tile,
                self.walkthrough_writeup_tile,
                self.meeting_ai_tile,
                self.agent_ask_tile,
                self.management_tile,
                self.keep_records_tile,
                self.manage_mcp_tile,
                self.tailscale_tile,
                self.port_tile,
                self.devices_tile,
            ],
            columns=1,
        )
        for button in (self.pair_button, self.use_button, self.pair_device_button, self.invite_generate_button):
            compact_primary_button(button)
        for button in (
            self.manage_button, self.rename_host_button, self.forget_button, self.meeting_use_button,
            self.send_existing_button, self.bring_back_button, self.retry_records_button,
            self.search_button, self.sweep_button, self.manual_button, self.wait_cancel_button,
            self.cancel_pairing_button, self.recover_records_button,
            self.open_host_mode_button,
            self.invite_link_button, self.refresh_caps_button,
            self.invite_copy_button, self.invite_qr_button, self.invite_revoke_button,
        ):
            neutral_button(button)
        if remote_invite.is_client_only_edition():
            self.tabs.hide()
            self.host_container.hide()
            self.client_container.show()
        self._built = True
        self.refresh()

    _UI_ATTRIBUTES = frozenset({
        '_set_rail_value',
        'storage_status',
        'find_list',
        'cancel_pairing_button',
        'manage_button',
        'meeting_use_button',
        'client_tile',
        'paired_row',
        'pair_row',
        'share_tile',
        'code_edit',
        'devices_list',
        'search_button',
        'sweep_button',
        'manual_button',
        'find_message',
        'wait_box',
        'wait_code_label',
        'wait_label',
        'wait_cancel_button',
        'tailscale_hint',
        'host_notes',
        '_host_notes_layout',
        '_host_notes_shown',
        'send_existing_button',
        'pairing_code_label',
        'client_message',
        'tailscale_tile',
        'pairing_expiry_label',
        'retry_records_button',
        'use_button',
        '_find_layout',
        'devices_tile',
        'forget_button',
        'rename_host_button',
        'pair_device_button',
        'bring_back_button',
        'storage_tile',
        'storage_progress_box',
        'storage_progress_title',
        'storage_progress_meta',
        'storage_progress_bar',
        'storage_progress_detail',
        'host_status',
        'keep_records_tile',
        'manage_mcp_tile',
        'tabs',
        'client_container',
        'host_container',
        'find_tile',
        'host_identity',
        'management_tile',
        'address_edit',
        '_built',
        '_location_group',
        '_devices_layout',
        'pairing_box',
        'pair_button',
        'port_tile',
        'location_buttons',
        'port_spin',
    })

    _UI_ATTRIBUTES |= frozenset({
        'credential_recovery', 'credential_help', 'retry_key_button', 'open_keychain_button',
        'invite_link_row', 'invite_link_edit', 'invite_link_button',
        'capabilities_tile', 'capabilities_status_label', 'capabilities_list',
        'client_use_host_switches', 'refresh_caps_button',
        'host_ai_tiles', 'text_cleanup_tile', 'fast_judgments_tile',
        'walkthrough_writeup_tile', 'meeting_ai_tile', 'agent_ask_tile',
        'invite_tile', 'invite_url_label', 'invite_generate_button',
        'invite_copy_button', 'invite_qr_button', 'invite_revoke_button',
        'invite_cache_tile', 'open_host_mode_button',
    })

    def __getattr__(self, name):
        if name in self._UI_ATTRIBUTES and not self.__dict__.get("_built", False):
            host = self.parent()
            if host is not None and hasattr(host, "ensure_page"):
                from ui_qt.dialogs.settings_destinations import REMOTE_ENGINE
                host.ensure_page(REMOTE_ENGINE)
                if name in self.__dict__:
                    return self.__dict__[name]
        raise AttributeError(name)

    def bind(self, service, select_engine: Optional[Callable[[str], None]] = None) -> None:
        """Attach the controller's service (the page is built before one exists)."""
        self._select_engine = select_engine
        if service is not self._service:
            if self._service is not None:
                self._service.remove_listener(self._listener)
                self._records.remove_listener(self._records_listener)
            self._service = service
            self._scan = None
            self._scan_at = 0.0
            if service is not None:
                service.add_listener(self._listener)
                self._records.add_listener(self._records_listener)
        self.refresh()
        host = self.parent()
        if host is not None and hasattr(host, "bind_remote_service") and service is not None:
            host.bind_remote_service(service)
        if self._built and self.client_container.isVisible():
            self.on_shown()

    def bind_invite_server(self, server: Optional[remote_invite.HostInviteServer]) -> None:
        """Attach an externally-managed ``HostInviteServer`` for the Invite card."""
        self._invite_server = server
        self._custom_invite_server = server is not None
        if self._built:
            self._refresh_invite_card()

    def on_shown(self) -> None:
        """The page came into view: ask the host what it keeps, or look for hosts."""
        if self._service is None:
            return
        pending = remote_invite.consume_pending_startup_invite()
        if pending is not None:
            self.handle_invite_link(pending)
            return
        if self._service.client_pairing() is not None:
            threading.Thread(target=self._records.refresh_summary,
                             name="remote-records-summary", daemon=True).start()
            self._fetch_capabilities()
            return
        if time.monotonic() - self._scan_at > TAILNET_RESCAN_S:
            self.scan_nearby()

    # ---- state ----

    def refresh(self) -> None:
        if not self._built:
            return
        client_only = remote_invite.is_client_only_edition()
        self.tabs.setVisible(not client_only)
        if client_only:
            self.client_container.show()
            self.host_container.hide()
        service = self._service
        for widget in (
            self.client_tile,
            self.find_tile,
            self.capabilities_tile,
            self.share_tile,
            self.invite_tile,
            self.invite_cache_tile,
            *self.host_ai_tiles.values(),
            self.management_tile,
            self.keep_records_tile,
            self.manage_mcp_tile,
            self.tailscale_tile,
            self.port_tile,
            self.devices_tile,
        ):
            widget.setEnabled(service is not None)
        if service is None:
            self.client_tile.show()
            self.client_tile.set_description("The remote engine isn't available in this window.")
            self.paired_row.hide()
            self.pairing_box.hide()
            self.find_tile.hide()
            self.capabilities_tile.hide()
            self.tailscale_tile.hide()
            self.storage_tile.hide()
            return
        self._refresh_client(service)
        self._refresh_capabilities(service)
        self._refresh_records()
        self._refresh_find(service)
        self._refresh_host(service)

    def _refresh_records(self) -> None:
        """The storage tile: the choice, progress bar, what's on the host."""
        if not self._built:
            return
        try:
            status = self._records.status()
        except Exception as exc:
            self.storage_tile.hide()
            logger.warning("Record sync status failed: %s", exc, exc_info=True)
            return
        self.storage_tile.setVisible(self._service is not None and status.paired)
        if not status.paired:
            self.storage_progress_box.hide()
            self.storage_progress_bar.reset()
            self._records_transferring = False
            return
        host = status.host_name or "the host"
        host_button = self.location_buttons["host"]
        host_button.setText(host_button.fontMetrics().elidedText(
            host, Qt.TextElideMode.ElideMiddle, 160))
        host_button.setToolTip(f"Keep records on {host}")
        for location, button in self.location_buttons.items():
            button.setChecked(location == status.location)
            button.setEnabled(not self._records_busy)
        self.storage_tile.set_description(_records_location_description(status.location, host))

        transferring = self._refresh_storage_progress(status, host)
        if transferring and not self._records_transferring and status.progress is not None:
            # Drop stale one-shot notes once a live transfer takes over the card.
            self._records_note = ""
        self._records_transferring = transferring

        stored = _stored_phrase(status.stored)
        lines = self._records_status_lines(status, host, stored, transferring=transferring)
        self.storage_status.setText("\n".join(lines))
        self.storage_status.setVisible(bool(lines))
        self._show_record_actions(status, host, stored, transferring=transferring)

    def _refresh_storage_progress(self, status, host: str) -> bool:
        """Show a smooth progress bar while records are being queued, moved, copied or fetched."""
        progress = getattr(status, "progress", None)
        if progress is not None:
            title, meta, detail = _format_storage_progress(progress, host)
            self.storage_progress_title.setText(title)
            self.storage_progress_meta.setText(meta)
            self.storage_progress_meta.setVisible(bool(meta))
            self.storage_progress_detail.setText(detail)
            self.storage_progress_detail.setVisible(bool(detail))
            fraction = progress.fraction
            if fraction is None:
                self.storage_progress_bar.set_indeterminate()
            else:
                self.storage_progress_bar.set_fraction(fraction)
            self.storage_progress_box.show()
            return True
        if self._records_busy or status.active:
            self.storage_progress_title.setText(self._records_busy or status.active)
            self.storage_progress_meta.setText("")
            self.storage_progress_meta.hide()
            self.storage_progress_detail.setText("")
            self.storage_progress_detail.hide()
            self.storage_progress_bar.set_indeterminate()
            self.storage_progress_box.show()
            return True
        self.storage_progress_box.hide()
        self.storage_progress_bar.reset()
        return False

    def _records_status_lines(self, status, host: str, stored: str, *,
                              transferring: bool = False) -> list:
        lines = []
        host_problem = _records_host_problem(status, host)
        if host_problem:
            lines.append(host_problem)
        elif status.waiting and not transferring:
            lines.append(status.waiting)
        if status.pending and not transferring:
            lines.append(f"{status.pending:,} waiting to be sent.")
        if status.error and status.pending and not transferring:
            lines.append(status.error)
        if stored:
            lines.append(f"On {host}: {stored}.")
        if self._records_note:
            lines.append(self._records_note)
        return lines

    def _show_record_actions(self, status, host: str, stored: str, *,
                             transferring: bool = False) -> None:
        blocked = bool(transferring)
        self.send_existing_button.setVisible(status.location != "local")
        self.send_existing_button.setText(
            "Move existing records" if status.location == "host" else "Copy existing records"
        )
        self.send_existing_button.setToolTip(
            f"Send the records already on this computer to {host} too"
        )
        self.send_existing_button.setEnabled(not blocked and status.host_keeps is not False)
        has_stored = bool(stored)
        self.bring_back_button.setVisible(has_stored)
        self.bring_back_button.setToolTip(f"Move everything {host} keeps for this computer back here")
        self.bring_back_button.setEnabled(not blocked)
        self.retry_records_button.setVisible(bool(status.pending and status.error and not transferring))

    def _refresh_client(self, service) -> None:
        pairing = service.client_pairing()
        self.client_tile.setVisible(pairing is not None)
        self.find_tile.setVisible(pairing is None)
        if pairing is None:
            self.paired_row.hide()
            self.tailscale_hint.hide()
        else:
            identity = protocol.short_fingerprint(pairing.fingerprint)
            if pairing.over_tailscale:
                where = f"over Tailscale at {pairing.address}"
            else:
                where = f"at {pairing.address}"
                if pairing.tailscale_fallback:
                    where += f", or over Tailscale at {pairing.tailscale_fallback} when away"
            name = f"{pairing.host_name} ({pairing.paired_name})" if pairing.renamed else pairing.host_name
            self.client_tile.set_description(
                f"Paired with {name} {where}. Its identity is {identity}."
            )
            self.paired_row.show()
            # Paired on this network only. Away from home is Tailscale's job;
            # say so once it's clear the home network works.
            home_only = (pairing.via != "tailscale" and not pairing.over_tailscale
                         and not pairing.tailscale_fallback)
            self.tailscale_hint.setVisible(home_only)
            if home_only:
                self.tailscale_hint.setText(
                    f"Works while both computers are on the same network. To use "
                    f"{pairing.host_name} away from home too, {self._tailscale_link('get Tailscale')} "
                    "on both computers and sign in with the same account."
                )
        self.pair_button.setEnabled(not self._pairing_busy)
        pending_name = getattr(service, "pending_pairing_name", lambda: "")()
        self.credential_recovery.setVisible(pairing is None and bool(pending_name))
        self.retry_key_button.setEnabled(not self._pairing_busy)
        if pending_name:
            if sys.platform == "darwin":
                self.credential_help.setText(
                    f"Finish pairing with {pending_name}. macOS Keychain couldn't save the "
                    "connection key. Click Retry Keychain "
                    "access, then choose Allow or Always Allow if macOS asks. If no prompt "
                    "appears, open Keychain Access, unlock the login keychain and check the "
                    "OpenWhisper item's Access Control, then retry."
                )
            else:
                from services.storage.credentials import platform_backend_name

                self.credential_help.setText(
                    f"Finish pairing with {pending_name}. Unlock or enable "
                    f"{platform_backend_name()}, then click Retry saving key."
                )

    @staticmethod
    def _tailscale_link(text: str) -> str:
        return (f'<a href="{TAILSCALE_DOWNLOAD_URL}" style="color: '
                f'{current_palette().css("accent")}; text-decoration: underline;">{text}</a>')

    # ---- finding a computer ----

    def scan_nearby(self, force: bool = False, sweep: bool = False) -> None:
        """Look for computers sharing their engine, here and on the tailnet."""
        if self._service is None or self._scan_busy:
            return
        if not force and time.monotonic() - self._scan_at <= TAILNET_RESCAN_S:
            return
        self._scan_busy = True
        self._sweeping = sweep
        service, token = self._service, self._token
        finished = _section_relay().scan_finished

        def work():
            try:
                scan = service.scan_nearby(sweep=sweep)
            except Exception as exc:
                logger.warning("Looking for computers to pair with failed: %s", exc, exc_info=True)
                scan = exc
            finished.emit(token, scan)

        threading.Thread(target=work, name="remote-engine-nearby-scan", daemon=True).start()
        self.refresh()

    def _on_scan_finished(self, token: int, scan) -> None:
        if token != self._token:
            return
        self._scan_busy = False
        self._sweeping = False
        self._scan_at = time.monotonic()
        self._scan = None if isinstance(scan, Exception) else scan
        self.refresh()

    def _clear_find_rows(self) -> None:
        while self._find_layout.count():
            item = self._find_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                # Hidden now: deleteLater waits for the event loop, and a row
                # taken out of the layout would paint over the new ones until then.
                widget.hide()
                widget.deleteLater()

    def _find_note(self, text: str, link: bool = False) -> None:
        note = WrappedLabel(text)
        note.setObjectName("remoteFindNote")
        if link:
            note.setTextFormat(Qt.TextFormat.RichText)
            note.setOpenExternalLinks(True)
        self._find_layout.addWidget(note)

    def _refresh_find(self, service) -> None:
        if service.client_pairing() is not None:
            return
        self._clear_find_rows()
        waiting = self._request is not None
        self.wait_box.setVisible(waiting and bool(self._request.get("sas")))
        self.pair_row.setVisible(self._manual and not waiting)
        self.manual_button.setVisible(not self._manual and not waiting)
        self.search_button.setEnabled(not self._scan_busy and not self._pairing_busy)
        self.sweep_button.setEnabled(not self._scan_busy and not self._pairing_busy)
        scan = self._scan
        status = scan.status if scan is not None else service.tailscale_status()
        tailnet = status is not None and status.running
        where = "on this network and your tailnet" if tailnet else "on this network"
        if self._scan_busy:
            self.find_tile.set_description(
                "Checking every address on this network..." if self._sweeping
                else f"Looking for computers {where}..."
            )
        else:
            description = f"Computers {where} that share their engine."
            if tailnet and status.owner:
                description += f" Signed in to Tailscale as {status.owner}."
            self.find_tile.set_description(description)
        hosts = scan.hosts if scan is not None else ()
        self.sweep_button.setVisible(scan is not None and not hosts and not scan.swept)
        for host in hosts:
            self._find_layout.addWidget(self._find_row(host))
        if scan is None or hosts or self._scan_busy:
            return
        self._find_note(
            "None found. On the computer you want to use, open Settings → Remote engine → "
            "Share this computer and turn on sharing."
            + (" Checked every address on this network as well." if scan.swept else
               " If it's on, your router may be hiding it from the search: try Check every "
               "address, or enter its address.")
        )
        if status is not None and not tailnet:
            reason = {
                "stopped": "Tailscale is installed but turned off; turn it on to find your "
                           "computers on other networks too.",
                "needs_login": "Tailscale is installed but not signed in; sign in to find your "
                               "computers on other networks too.",
                "starting": "Tailscale is still starting.",
            }.get(status.state)
            if reason is None and status.state == "not_installed":
                self._find_note(
                    f"On a different network? {self._tailscale_link('Get Tailscale')} on both "
                    "computers and sign in with the same account.",
                    link=True,
                )
            elif reason is not None:
                self._find_note(reason)

    def _find_row(self, host) -> QWidget:
        row = QWidget()
        row.setObjectName("remoteFindRow")
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(8)
        details = [host.name]
        engine = _engine_phrase(host.engine)
        if not host.compatible:
            details.append("needs an OpenWhisper update to pair")
        elif engine and host.engine.get("available"):
            details.append(engine)
        else:
            details.append("sharing, but no engine is ready")
        peer = host.tailnet.peer if host.tailnet is not None else None
        if peer is not None and peer.mine:
            details.append("your computer")
        elif peer is not None and peer.owner:
            details.append(f"shared by {peer.owner}")
        elif host.lan is not None:
            details.append("on this network")
        label = WrappedLabel(" · ".join(details))
        label.setObjectName("remoteFindLabel")
        label.setToolTip(host.address)
        row_layout.addWidget(label, stretch=1)
        if host.compatible and (host.can_pair_without_code or host.approval):
            button = compact_primary_button(PrimaryButton("Connect"))
            button.setObjectName("remoteFindConnectButton")
            button.clicked.connect(lambda _checked=False, h=host: self._connect(h))
        else:
            button = neutral_button(Button("Use a code"))
            button.setObjectName("remoteFindCodeButton")
            button.clicked.connect(lambda _checked=False, h=host: self._use_code(h))
        button.setEnabled(host.compatible and not self._pairing_busy)
        row_layout.addWidget(button)
        return row

    def _refresh_host(self, service) -> None:
        state = service.host_state()
        self._sync_host_switches(state)

        running = state["running"]
        tailnet = state.get("tailscale")
        on_tailnet = tailnet is not None and tailnet.running and bool(tailnet.address)
        status = _sharing_status(state, _sharing_address(state, tailnet, on_tailnet))
        self.host_status.setText(status)
        self.host_status.setVisible(bool(status))
        if running and state["fingerprint"]:
            self.host_identity.setText(
                f"This computer's identity: {protocol.short_fingerprint(state['fingerprint'])}. "
                "A computer that pairs should show the same."
            )
            self.host_identity.show()
        else:
            self.host_identity.hide()
        self._show_host_notes(state.get("notes") or [] if running else [])

        self._show_tailscale_trust(state, tailnet, on_tailnet)

        self.pair_device_button.setEnabled(running)
        self._show_pairing(state["pairing"] if running else None)
        self._rebuild_devices(state["devices"], {c["device_id"] for c in state["clients"]})
        self.recover_records_button.setEnabled(
            not self._recovery_busy and hasattr(service, "recover_device_records")
        )

        pairing = service.client_pairing()
        if remote_invite.is_client_only_edition():
            rail = f"Paired · {pairing.host_name}" if pairing is not None else "Not paired"
        elif running:
            rail = f"Sharing · {len(state['devices'])} paired"
        elif pairing is not None:
            rail = f"Paired · {pairing.host_name}"
        else:
            rail = "Off"
        if self._set_rail_value is not None:
            self._set_rail_value(rail)
        self._refresh_invite_card(state)
        self._refresh_tabs(pairing, state, running)

    def _sync_host_switches(self, state: dict) -> None:
        """Show the saved sharing choices without re-saving them."""
        checkbox = self.share_tile.checkbox
        blocked = checkbox.blockSignals(True)
        checkbox.setChecked(bool(state["enabled"]))
        self.share_tile._sync_checked_property(bool(state["enabled"]))
        checkbox.blockSignals(blocked)
        port = int(state["port"] or protocol.DEFAULT_PORT)
        # Only a new saved port is shown: one being typed is saved once the
        # field settles, and a refresh meanwhile must not put the old one back.
        if port != self._saved_port:
            self._saved_port = port
            blocked = self.port_spin.blockSignals(True)
            self.port_spin.setValue(port)
            self.port_spin.blockSignals(blocked)

        for tile, key in ((self.management_tile, "model_management"),
                          (self.keep_records_tile, "keep_records"),
                          (self.manage_mcp_tile, "manage_mcp")):
            checkbox = tile.checkbox
            blocked = checkbox.blockSignals(True)
            checkbox.setChecked(state.get(key) is True)
            tile._sync_checked_property(checkbox.isChecked())
            checkbox.blockSignals(blocked)

        settings_snap = settings_manager.load_all_settings()
        for cap_id, attr_name, fallback_key, _title, _desc in remote_invite.HOST_CAPABILITY_SPECS:
            tile = self.host_ai_tiles[cap_id]
            checked = (
                state.get(cap_id) is True
                if cap_id in state
                else bool(remote_invite.read_setting_compat(attr_name, fallback_key, False, settings_snap))
            )
            cb = tile.checkbox
            blk = cb.blockSignals(True)
            cb.setChecked(checked)
            tile._sync_checked_property(checked)
            cb.blockSignals(blk)

        cache_checked = (
            state.get("invite_cache") is True
            if "invite_cache" in state
            else bool(
                remote_invite.read_setting_compat(
                    *remote_invite.HOST_INVITE_CACHE_SPEC, False, settings_snap
                )
            )
        )
        cb_cache = self.invite_cache_tile.checkbox
        blk = cb_cache.blockSignals(True)
        cb_cache.setChecked(cache_checked)
        self.invite_cache_tile._sync_checked_property(cache_checked)
        cb_cache.blockSignals(blk)

    def _show_tailscale_trust(self, state: dict, tailnet, on_tailnet: bool) -> None:
        # Only offered where it can work: Tailscale running under a person's
        # account (tagged servers have no owner to compare against).
        self.tailscale_tile.setVisible(on_tailnet and bool(tailnet.owner))
        if not (on_tailnet and tailnet.owner):
            return
        checkbox = self.tailscale_tile.checkbox
        blocked = checkbox.blockSignals(True)
        checkbox.setChecked(bool(state["tailscale_trust"]))
        self.tailscale_tile._sync_checked_property(bool(state["tailscale_trust"]))
        checkbox.blockSignals(blocked)
        self.tailscale_tile.set_description(
            f"Computers signed in to Tailscale as {tailnet.owner} can pair by "
            "picking this one from their tailnet. Anyone else on your tailnet "
            "still asks first, and you allow it here."
        )

    def _refresh_tabs(self, pairing, state, running: bool) -> None:
        """Say on each tab what is going on there, and open on the one in use."""
        if remote_invite.is_client_only_edition():
            self.tabs.hide()
            self.client_container.show()
            self.host_container.hide()
            return
        self.tabs.set_detail(0, f"Paired · {pairing.host_name}" if pairing else "Not paired")
        self.tabs.set_detail(1, (
            f"Sharing · {len(state['devices'])} paired" if running
            else "Starting…" if state["enabled"] else "Off"
        ))
        if not self._tab_chosen and pairing is None and (running or state["enabled"]):
            # Sharing and not using another computer: the host side is the one in use.
            self.tabs.setCurrentIndex(1)

    def reveal_target(self, target: QWidget) -> None:
        if remote_invite.is_client_only_edition():
            self.client_container.show()
            self.host_container.hide()
            if target is self.client_tile and target.isHidden():
                self._show_manual()
            return
        self._tab_chosen = True
        self.tabs.setCurrentIndex(int(self.host_container.isAncestorOf(target)))
        if target is self.client_tile and target.isHidden():
            self._show_manual()

    def _show_section(self, index: int) -> None:
        if remote_invite.is_client_only_edition():
            self.client_container.show()
            self.host_container.hide()
            return
        self.client_container.setVisible(index == 0)
        self.host_container.setVisible(index == 1)
        if index == 0 and self._service is not None and self._service.client_pairing() is None:
            # The page may have opened on the sharing tab; search on first look here.
            self.scan_nearby()

    def _show_host_notes(self, notes: list) -> None:
        """What may keep other computers out, each with its fix (rebuilt only on change)."""
        shown = tuple((note.kind, note.message, note.action, note.url) for note in notes)
        if shown == self._host_notes_shown:
            return
        self._host_notes_shown = shown
        while self._host_notes_layout.count():
            item = self._host_notes_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        for note in notes:
            row = QWidget()
            row.setObjectName("remoteHostNoteRow")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            label = WrappedLabel(note.message)
            label.setObjectName("remoteHostNote")
            row_layout.addWidget(label, stretch=1)
            if note.action and note.url:
                button = neutral_button(Button(note.action))
                button.setObjectName("remoteHostNoteButton")
                button.clicked.connect(lambda _checked=False, url=note.url: self._open_url(url))
                row_layout.addWidget(button, alignment=Qt.AlignmentFlag.AlignTop)
            self._host_notes_layout.addWidget(row)
        self.host_notes.setVisible(bool(notes))

    @staticmethod
    def _open_url(url: str) -> None:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl(url))

    def _show_pairing(self, pairing) -> None:
        # The code replaces the button while it is valid.
        self.pair_device_button.setVisible(pairing is None)
        if pairing is None:
            self.pairing_box.hide()
            self._countdown.stop()
            return
        code, left = pairing
        self.pairing_code_label.setText(f"{code[:3]} {code[3:]}")
        minutes, seconds = divmod(int(left), 60)
        self.pairing_expiry_label.setText(
            f"Enter this code on the other computer. Expires in {minutes}:{seconds:02d}."
        )
        self.pairing_box.show()
        if not self._countdown.isActive():
            self._countdown.start()

    def _refresh_pairing_code(self) -> None:
        if self._service is None:
            self._countdown.stop()
            return
        state = self._service.host_state()
        self._show_pairing(state["pairing"] if state["running"] else None)

    def _rebuild_devices(self, devices: list, connected: set) -> None:
        while self._devices_layout.count():
            item = self._devices_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not devices:
            empty = WrappedLabel("No computers are paired yet.")
            empty.setObjectName("infoLabel")
            self._devices_layout.addWidget(empty)
            return
        for device in devices:
            row = QWidget()
            row.setObjectName("remoteDeviceRow")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)
            details = [device.get("name") or "Unnamed computer"]
            if device.get("id") in connected:
                details.append("connected now")
            paired = _paired_on(device.get("paired_at", ""))
            if paired:
                as_name = f" as {device['paired_name']}" if device.get("paired_name") else ""
                via = " over Tailscale" if device.get("via") == "tailscale" else ""
                details.append(f"paired {paired}{as_name}{via}")
            stored = _stored_phrase(self._device_records(device.get("id")))
            if stored:
                details.append(f"keeps {stored} here")
            label = WrappedLabel(" · ".join(details))
            label.setObjectName("remoteDeviceLabel")
            rename = neutral_button(Button("Rename"))
            rename.setObjectName("remoteRenameDeviceButton")
            rename.setToolTip("Change the name this computer shows for it")
            rename.clicked.connect(lambda _checked=False, d=device: self._rename_device(d))
            remove = DangerButton("Remove")
            # Not setObjectName: the theme styles it by "dangerButton".
            remove.setProperty("buttonId", "remoteRemoveDeviceButton")
            device_id = device.get("id")
            remove.clicked.connect(lambda _checked=False, d=device_id: self._remove_device(d))
            row_layout.addWidget(label, stretch=1)
            row_layout.addWidget(rename)
            row_layout.addWidget(remove)
            self._devices_layout.addWidget(row)

    # ---- actions ----

    def _say(self, text: str) -> None:
        # One line in each state's tile, so a message survives the switch
        # between finding a computer and being paired with one.
        self.client_message.setText(text)
        self.find_message.setText(text)

    def _show_manual(self) -> None:
        self._manual = True
        self.refresh()
        self.address_edit.setFocus()

    def _pair(self) -> None:
        if self._service is None or self._pairing_busy:
            return
        address = self.address_edit.text()
        code = self.code_edit.text()
        try:
            protocol.parse_address(address)
        except ValueError as exc:
            self._say(str(exc))
            return
        if not "".join(ch for ch in code if ch.isdigit()):
            self._say("Enter the pairing code shown on the host.")
            return
        self._start_pairing(address, code, tailscale=False)

    def _start_pairing(self, address: str, code: Optional[str], *, tailscale: bool,
                       host=None) -> None:
        self._pairing_busy = True
        self.pair_button.setEnabled(False)
        self._say("Pairing...")
        service, token = self._service, self._token
        finished = _section_relay().pair_finished

        def work():
            try:
                pairing = service.pair(address, code, tailscale=tailscale)
            except Exception as exc:
                logger.warning("Pairing with a host failed", exc_info=True)
                finished.emit(token, None, exc, host)
            else:
                finished.emit(token, pairing, None, host)

        threading.Thread(target=work, name="remote-engine-pair", daemon=True).start()
        self.refresh()

    def _connect(self, host) -> None:
        """Pair with a computer from the list: through Tailscale, or by asking it."""
        if self._service is None or self._pairing_busy:
            return
        if host.can_pair_without_code:
            self._start_pairing(host.address, None, tailscale=True, host=host)
        else:
            self._request_pairing(host)

    def _retry_pairing_save(self) -> None:
        if self._service is None or self._pairing_busy:
            return
        self._pairing_busy = True
        self._say("Requesting access to save the connection key...")
        service, token = self._service, self._token
        finished = _section_relay().pair_finished

        def work():
            try:
                pairing = service.retry_pairing_save()
            except Exception as exc:
                logger.warning("Saving the pairing key failed", exc_info=True)
                finished.emit(token, None, exc, None)
            else:
                finished.emit(token, pairing, None, None)

        threading.Thread(target=work, name="remote-engine-key-retry", daemon=True).start()
        self.refresh()

    def _open_keychain(self) -> None:
        from PyQt6.QtCore import QProcess

        started, _pid = QProcess.startDetached("/usr/bin/open", ["-b", "com.apple.keychainaccess"])
        if not started:
            self._say("Open Keychain Access from Applications → Utilities, then retry here.")

    def _request_pairing(self, host) -> None:
        """Ask the host's owner to allow this computer; both screens show a number."""
        canceled = threading.Event()
        self._pairing_busy = True
        self._request = {"name": host.name, "sas": "", "canceled": canceled}
        self.pair_button.setEnabled(False)
        self._say(f"Asking {host.name}...")
        service, token = self._service, self._token
        relay = _section_relay()
        finished, code_shown = relay.pair_finished, relay.pair_code

        def work():
            try:
                pairing = service.request_pairing(
                    host.address, on_code=lambda sas: code_shown.emit(token, sas),
                    canceled=canceled,
                )
            except Exception as exc:
                from services.remote_asr.client import PairingCanceled

                if isinstance(exc, PairingCanceled):
                    logger.debug("Pairing request canceled")
                else:
                    logger.warning("Requesting to pair with a host failed", exc_info=True)
                finished.emit(token, None, exc, host)
            else:
                finished.emit(token, pairing, None, host)

        threading.Thread(target=work, name="remote-engine-pair-request", daemon=True).start()
        self.refresh()

    def _on_pair_code(self, token: int, sas: str) -> None:
        if token != self._token or self._request is None:
            return
        self._request["sas"] = sas
        name = self._request["name"]
        self.wait_code_label.setText(protocol.format_sas(sas))
        self.wait_label.setText(
            f"On {name}, click Allow if it shows this number. If it shows a different "
            "one, click Deny there: something else is answering for it."
        )
        self._say(f"Waiting for {name} to allow this computer...")
        self.refresh()

    def _cancel_request(self) -> None:
        if self._request is not None:
            self._request["canceled"].set()
            self._say("Canceling...")

    def _use_code(self, host) -> None:
        """A host that can't take requests (an older OpenWhisper): type its code."""
        self._manual = True
        self.address_edit.setText(host.address)
        self.refresh()
        self.code_edit.setFocus()
        self._say(
            f"On {host.name}, click \"Show a pairing code\" under Settings → Remote engine → "
            "Share this computer (\"Pair a device\" in older versions), then enter the code "
            "here and click Pair."
        )

    def _pair_error(self, exc, host) -> str:
        from services.storage.credentials import CredentialStoreError
        from services.remote_asr.client import PairingCanceled, RemoteUnreachable

        if isinstance(exc, CredentialStoreError):
            return "Couldn't save the connection key. Retry access below to finish pairing."
        if isinstance(exc, PairingCanceled):
            return "Pairing canceled."
        if isinstance(exc, RemoteUnreachable) and host is not None and host.lan is not None \
                and not exc.refused:
            # It answered the search, so it is on this network; the
            # connection itself is what's being stopped.
            return (
                f"{host.name} answered the search but didn't accept the connection. Its "
                f"firewall may be blocking OpenWhisper: on {host.name}, open Settings → Remote "
                "engine → Share this computer to see what to change."
            )
        return str(exc) or type(exc).__name__

    def _on_pair_finished(self, token: int, pairing, error, host) -> None:
        if token != self._token:
            return
        self._pairing_busy = False
        self._request = None
        self.wait_box.hide()
        self.pair_button.setEnabled(True)
        self.invite_link_button.setEnabled(True)
        if error is not None:
            self._say(self._pair_error(error, host))
        elif pairing.via == "tailscale":
            self.invite_link_edit.clear()
            self._say(
                f"Paired with {pairing.host_name} through your Tailscale account. "
                "Click \"Use for dictation\" to start using it."
            )
            self._fetch_capabilities(force=True)
        elif pairing.via == "approval":
            self._manual = False
            self.invite_link_edit.clear()
            self._say(
                f"Paired with {pairing.host_name}. Click \"Use for dictation\" to start using it."
            )
            self._fetch_capabilities(force=True)
        else:
            self._manual = False
            self.code_edit.clear()
            self.invite_link_edit.clear()
            self._say(
                f"Paired with {pairing.host_name}. Check that its identity, "
                f"{protocol.short_fingerprint(pairing.fingerprint)}, matches the one "
                "shown there."
            )
            self._fetch_capabilities(force=True)
        self.refresh()

    def _use_engine(self) -> None:
        if self._select_engine is not None:
            self._select_engine(REMOTE_ENGINE_DISPLAY)
            pairing = self._service.client_pairing() if self._service else None
            if pairing is not None:
                self._say(f"Dictation now uses {pairing.host_name}'s engine.")

    def _manage_models(self) -> None:
        if self._service is None:
            return
        pairing = self._service.client_pairing()
        if pairing is None:
            return
        host = self.parent()
        if host is not None and hasattr(host, "show_host_models"):
            host.show_host_models()

    def _rename_host(self) -> None:
        pairing = self._service.client_pairing() if self._service is not None else None
        if pairing is None:
            return
        own = pairing.paired_name or pairing.host_name
        name = _ask_name(
            self.client_tile.window(), "Rename host",
            f"The name this computer shows for its host. Leave it empty to go back to "
            f"{own}, the name it gave when pairing.",
            pairing.host_name, own,
        )
        if name is None:
            return
        try:
            renamed = self._service.rename_host(name)
        except Exception as exc:
            logger.warning("Could not rename the remote host", exc_info=True)
            show_warning_dialog(self.client_tile.window(), "Could not rename host", exc)
            return
        if renamed is not None:
            self._say(f"This computer now calls the host {renamed.host_name}.")
        self.refresh()

    def _forget(self) -> None:
        if self._service is not None:
            status = self._records.status()
            stored = _stored_phrase(status.stored)
            if stored:
                host = status.host_name or "the host"
                answer = QMessageBox.question(
                    self.client_tile.window(),
                    "Forget host",
                    f"{host} keeps {stored} of this computer's. Once you forget it, "
                    f"this computer can't list or bring them back; they stay on {host}. "
                    "Forget it anyway?",
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
            self._service.forget_host()
            self._say("Forgot the host. Pair again to use it.")
            self.scan_nearby(force=True)

    def _on_share_toggled(self, checked: bool) -> None:
        if self._service is None:
            return
        service = self._service

        def change() -> None:
            service.set_host_enabled(checked)
            state = service.host_state() if checked else None
            if state is not None and state["running"] and not state["devices"] and not state["pairing"]:
                # Someone turning sharing on is about to pair a computer; have a
                # code ready for one that types it, as well as for its request.
                service.open_pairing()

        self._apply_sharing(change)

    def _apply_sharing(self, change: Callable[[], None]) -> None:
        """Run ``change`` on a worker: stopping the server waits for connected
        computers' requests, and starting can create the TLS certificate."""
        token, done = self._token, _section_relay().service_event

        def run() -> None:
            try:
                change()
            except Exception:
                logger.exception("Couldn't change sharing")
            done.emit(token, "state")

        threading.Thread(target=run, name="remote-host-apply", daemon=True).start()

    def _on_model_management_toggled(self, checked: bool) -> None:
        if self._service is not None:
            self._service.set_model_management(checked)

    def _on_keep_records_toggled(self, checked: bool) -> None:
        if self._service is not None:
            self._service.set_keep_records(checked)

    def _on_manage_mcp_toggled(self, checked: bool) -> None:
        if self._service is not None:
            self._service.set_manage_mcp(checked)

    # ---- host AI services, invite server & client capabilities ----

    def _on_host_ai_toggled(
        self, cap_id: str, attr_name: str, fallback_key: str, checked: bool
    ) -> None:
        setter = getattr(self._service, f"set_{cap_id}", None) if self._service is not None else None
        if callable(setter):
            setter(checked)
        else:
            remote_invite.save_setting_compat(
                attr_name, fallback_key, checked, manager=settings_manager
            )
            if self._service is not None and hasattr(self._service, "_notify"):
                self._service._notify("state")

    def _on_invite_cache_toggled(self, checked: bool) -> None:
        setter = getattr(self._service, "set_invite_cache", None) if self._service is not None else None
        if callable(setter):
            setter(checked)
        else:
            remote_invite.save_setting_compat(
                *remote_invite.HOST_INVITE_CACHE_SPEC, checked, manager=settings_manager
            )

    def _ensure_invite_server(self) -> remote_invite.HostInviteServer:
        if self._invite_server is None:
            service = self._service
            factory = getattr(service, "invite_server", None) if service is not None else None
            if callable(factory):
                self._invite_server = factory()
            else:
                self._invite_server = remote_invite.HostInviteServer(
                    host_info_provider=lambda: remote_invite.build_host_info_for_service(
                        service, settings_manager.load_all_settings()
                    ),
                    pairing_code_provider=(
                        service.open_pairing if service is not None and hasattr(service, "open_pairing") else None
                    ),
                    cache_enabled_provider=lambda: bool(
                        remote_invite.read_setting_compat(
                            *remote_invite.HOST_INVITE_CACHE_SPEC, False, manager=settings_manager
                        )
                    ),
                )
                if service is not None and hasattr(service, "register_invite_server"):
                    try:
                        service.register_invite_server(self._invite_server)
                    except Exception:
                        logger.debug("Could not register HostInviteServer on service", exc_info=True)
        return self._invite_server

    def _refresh_invite_card(self, state: Optional[dict] = None) -> None:
        if not self._built:
            return
        running = bool(state.get("running")) if isinstance(state, dict) else False
        self.invite_generate_button.setEnabled(self._service is not None and running)
        invite_state_fn = (
            getattr(self._service, "invite_state", None)
            if self._service is not None
            else None
        )
        if not self._custom_invite_server and callable(invite_state_fn):
            inv_state = invite_state_fn()
            if inv_state.get("active") and inv_state.get("url"):
                self._active_invite_url = str(inv_state["url"])
                if self._invite_server is None:
                    factory = getattr(self._service, "invite_server", None)
                    if callable(factory):
                        self._invite_server = factory()
            elif not running or not inv_state.get("active"):
                self._active_invite_url = ""
        session = self._invite_server.active_invite() if self._invite_server is not None else None
        has_active = session is not None and bool(self._active_invite_url)
        self.invite_copy_button.setEnabled(has_active)
        self.invite_qr_button.setEnabled(has_active)
        self.invite_revoke_button.setEnabled(has_active)
        if has_active and session is not None:
            mins = max(1, int((session.remaining_seconds(time.monotonic()) + 59) // 60))
            self.invite_url_label.setText(
                f"{self._active_invite_url}\nExpires in ~{mins} min."
            )
        elif not running:
            self.invite_url_label.setText("Turn on sharing above to generate a client invite link.")
        else:
            self.invite_url_label.setText("No active invite link. Click Generate invite link to share.")

    def _generate_invite(self) -> None:
        if self._service is None:
            return
        generate_fn = getattr(self._service, "generate_invite", None)
        if not self._custom_invite_server and callable(generate_fn):
            try:
                generated = generate_fn()
                self._active_invite_url = str(generated["url"])
                factory = getattr(self._service, "invite_server", None)
                if callable(factory):
                    self._invite_server = factory()
            except Exception as exc:
                logger.warning("Could not generate client invite link", exc_info=True)
                self.invite_url_label.setText(f"Could not start invite server: {exc}")
                return
            self._copy_invite_link()
            self._refresh_invite_card(self._service.host_state())
            return
        server = self._ensure_invite_server()
        port = int(
            remote_invite.read_setting_compat(
                *remote_invite.HOST_INVITE_PORT_SPEC,
                remote_invite.DEFAULT_INVITE_PORT,
                manager=settings_manager,
            )
        )
        try:
            if not server.running:
                server.start(port=port)
            session = server.create_invite()
            info = remote_invite.build_host_info_for_service(
                self._service, settings_manager.load_all_settings()
            )
            addr = info.get("address") or "127.0.0.1"
            self._active_invite_url = server.invite_url(str(addr), session.token)
            setter = getattr(self._service, "set_invite_enabled", None)
            if callable(setter):
                setter(True)
            else:
                remote_invite.save_setting_compat(
                    *remote_invite.HOST_INVITE_ENABLED_SPEC, True, manager=settings_manager
                )
        except Exception as exc:
            logger.warning("Could not generate client invite link", exc_info=True)
            self.invite_url_label.setText(f"Could not start invite server: {exc}")
            return
        self._copy_invite_link()
        self._refresh_invite_card(self._service.host_state())

    def _copy_invite_link(self) -> None:
        if not self._active_invite_url:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._active_invite_url)
        self.invite_url_label.setText(f"{self._active_invite_url}\nCopied to clipboard.")

    def _show_invite_qr(self) -> None:
        if not self._active_invite_url:
            return
        dialog = QDialog(self.invite_tile.window())
        dialog.setObjectName("remoteInviteQrDialog")
        dialog.setWindowTitle("Client Invite QR Code")
        dialog.setMinimumWidth(340)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(20, 20, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(
            WrappedLabel("Scan with a phone or laptop camera, or open this URL in a browser on the same network:")
        )
        qr_holder = QFrame()
        qr_holder.setObjectName("remoteInviteQrFrame")
        qr_holder.setStyleSheet("QFrame#remoteInviteQrFrame { background: #ffffff; border-radius: 10px; }")
        qr_layout = QVBoxLayout(qr_holder)
        qr_layout.setContentsMargins(12, 12, 12, 12)
        qr_label = QLabel()
        qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        svg_bytes = render_invite_qr_svg_bytes(self._active_invite_url, module_size=6, quiet_zone=4)
        img = QImage()
        if img.loadFromData(QByteArray(svg_bytes), "SVG"):
            qr_label.setPixmap(
                QPixmap.fromImage(img).scaled(
                    240, 240, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation
                )
            )
        qr_layout.addWidget(qr_label)
        layout.addWidget(qr_holder, alignment=Qt.AlignmentFlag.AlignHCenter)
        url_lbl = WrappedLabel(self._active_invite_url)
        url_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(url_lbl)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        copy_btn = buttons.addButton("Copy link", QDialogButtonBox.ButtonRole.ActionRole)
        copy_btn.clicked.connect(self._copy_invite_link)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def _revoke_invite(self) -> None:
        revoke_fn = (
            getattr(self._service, "revoke_invite", None)
            if self._service is not None
            else None
        )
        if callable(revoke_fn):
            revoke_fn()
        if self._invite_server is not None:
            self._invite_server.revoke_invite()
        self._active_invite_url = ""
        if not callable(revoke_fn):
            setter = getattr(self._service, "set_invite_enabled", None) if self._service is not None else None
            if callable(setter):
                setter(False)
            else:
                remote_invite.save_setting_compat(
                    *remote_invite.HOST_INVITE_ENABLED_SPEC, False, manager=settings_manager
                )
        self._refresh_invite_card(self._service.host_state() if self._service is not None else None)

    def _pair_invite_link(self) -> None:
        raw = self.invite_link_edit.text().strip()
        try:
            invite = remote_invite.parse_invite_input(raw)
        except remote_invite.InviteValidationError as exc:
            self._say(str(exc))
            return
        self.handle_invite_link(invite)

    def handle_invite_link(self, invite: remote_invite.InviteLink) -> None:
        """Pair with a validated ``InviteLink`` (confirming before replacing a different host)."""
        if self._service is None or self._pairing_busy:
            return
        existing = self._service.client_pairing()
        if existing is not None:
            existing_fp = str(getattr(existing, "fingerprint", "") or "").upper()
            if existing_fp and existing_fp != invite.fingerprint.upper():
                if not remote_invite._qt_confirm_replace_host(self.client_tile.window(), existing, invite):
                    self._say(f"Kept existing pairing with {existing.host_name}.")
                    return

        self._pairing_busy = True
        self.pair_button.setEnabled(False)
        self.invite_link_button.setEnabled(False)
        self._say(f"Verifying {invite.name} ({invite.short_fingerprint}) and pairing...")
        service, token = self._service, self._token
        finished = _section_relay().pair_finished

        def work():
            try:
                pairing = remote_invite.pair_with_invite(
                    service,
                    invite,
                    confirm_replace=lambda _old, _new: True,
                )
            except Exception as exc:
                logger.warning("Invite pairing failed", exc_info=True)
                finished.emit(token, None, exc, None)
            else:
                finished.emit(token, pairing, None, None)

        threading.Thread(target=work, name="remote-engine-invite-pair", daemon=True).start()
        self.refresh()

    def _fetch_capabilities(self, *, force: bool = False) -> None:
        service = self._service
        if service is None or self._caps_busy:
            return
        pairing = service.client_pairing()
        if pairing is None:
            return
        fp = pairing.fingerprint
        if not force and self._caps_loaded_for == fp and self._host_caps:
            return
        self._caps_busy = True
        token = self._token
        loaded = _section_relay().capabilities_loaded

        def work():
            try:
                info = remote_invite.fetch_host_capabilities(service)
            except Exception as exc:
                logger.debug("Could not fetch paired host capabilities: %s", exc)
                info = {"error": str(exc), "fingerprint": fp}
            else:
                info["fingerprint"] = fp
            loaded.emit(token, info)

        threading.Thread(target=work, name="remote-host-caps", daemon=True).start()
        self._refresh_capabilities(service)

    def _on_capabilities_loaded(self, token: int, info) -> None:
        if token != self._token:
            return
        self._caps_busy = False
        if isinstance(info, dict) and "error" not in info:
            self._host_caps = dict(info.get("capabilities") or {})
            self._host_ai_meta = dict(info.get("ai") or {})
            self._caps_loaded_for = str(info.get("fingerprint") or "")
        if self._service is not None:
            self._refresh_capabilities(self._service)

    def _refresh_capabilities(self, service) -> None:
        if not self._built:
            return
        pairing = service.client_pairing()
        self.capabilities_tile.setVisible(pairing is not None)
        if pairing is None:
            return
        self.refresh_caps_button.setEnabled(not self._caps_busy)
        if self._caps_busy:
            self.capabilities_status_label.setText(f"Checking services offered by {pairing.host_name}…")
        elif self._host_caps:
            self.capabilities_status_label.setText(
                f"Services reported by {pairing.host_name}. Toggle any enabled capability to route it through the host."
            )
        else:
            self.capabilities_status_label.setText(
                f"Click Refresh host capabilities to check which AI services {pairing.host_name} offers."
            )
        settings_snap = settings_manager.load_all_settings()
        active_checks = {
            "text_cleanup": (
                settings_snap.get(SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER) == remote_invite.REMOTE_HOST_PROVIDER
                and bool(settings_snap.get(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED))
            ),
            "fast_judgments": (
                settings_snap.get(SettingsKey.TYPESAFE_PROVIDER) == remote_invite.REMOTE_HOST_PROVIDER
                and bool(settings_snap.get(SettingsKey.TYPESAFE_ENABLED))
            ),
            "walkthrough_writeup": (
                settings_snap.get(SettingsKey.WALKTHROUGH_WRITE_UP_AGENT) == remote_invite.REMOTE_HOST_PROVIDER
                and bool(settings_snap.get(SettingsKey.WALKTHROUGH_WRITE_UP))
            ),
            "meeting_ai": (
                settings_snap.get(SettingsKey.MEETING_AGENT_CORE) == remote_invite.REMOTE_HOST_PROVIDER
                or settings_snap.get(SettingsKey.MEETING_SPEAKER_ID_BACKEND) == remote_invite.REMOTE_HOST_PROVIDER
            ),
        }
        for cap_id, (row, state_lbl, sw) in self._client_cap_rows.items():
            if cap_id == "speech":
                offered = True
            elif cap_id == "meeting_ai":
                offered = bool(self._host_caps.get("meeting_ai") or self._host_caps.get("speaker_diarization"))
            else:
                offered = bool(self._host_caps.get(cap_id))
            ai_info = self._host_ai_meta.get(cap_id) if isinstance(self._host_ai_meta.get(cap_id), dict) else {}
            provider_label = str(ai_info.get("label") or "")
            if sw is not None:
                active = bool(active_checks.get(cap_id))
                can_toggle = offered or active
                if offered and active:
                    state_lbl.setText(f"Using host · {provider_label}" if provider_label else "Using host")
                    tone = "active"
                elif offered:
                    state_lbl.setText(
                        f"Available on host · {provider_label}" if provider_label else "Available on host"
                    )
                    tone = "available"
                elif active:
                    state_lbl.setText("Off on host · toggle off to stop routing")
                    tone = "warning"
                elif self._caps_busy:
                    state_lbl.setText("Checking…")
                    tone = "pending"
                elif self._host_caps:
                    state_lbl.setText("Off on host")
                    tone = "off"
                else:
                    state_lbl.setText("Not checked yet")
                    tone = "pending"
                set_style_property(row.name_label, "state", tone)
                set_style_property(state_lbl, "state", tone)
                blk = sw.blockSignals(True)
                sw.setChecked(active)
                sw.setEnabled(can_toggle)
                sw.blockSignals(blk)
                row.set_clickable(can_toggle)
            else:
                subtitle = provider_label if (offered and provider_label) else row.hint
                if offered:
                    badge_text, tone = "Available", "available"
                elif self._caps_busy:
                    badge_text, tone = "Checking…", "pending"
                elif self._host_caps:
                    badge_text, tone = "Off on host", "off"
                else:
                    badge_text, tone = "Not checked", "pending"
                state_lbl.setText(subtitle)
                set_style_property(row.name_label, "state", tone)
                set_style_property(state_lbl, "state", "muted")
                if row.badge is not None:
                    row.badge.setText(badge_text)
                    set_style_property(row.badge, "tone", tone)

    def _on_client_use_host_toggled(self, cap_id: str, checked: bool) -> None:
        if cap_id == "text_cleanup":
            if checked:
                settings_manager.update_settings({
                    SettingsKey.TRANSCRIPT_CLEANUP_ENABLED: True,
                    SettingsKey.TRANSCRIPT_CLEANUP_PROVIDER: remote_invite.REMOTE_HOST_PROVIDER,
                })
            else:
                settings_manager.save_setting(SettingsKey.TRANSCRIPT_CLEANUP_ENABLED, False)
        elif cap_id == "fast_judgments":
            if checked:
                settings_manager.update_settings({
                    SettingsKey.TYPESAFE_ENABLED: True,
                    SettingsKey.TYPESAFE_PROVIDER: remote_invite.REMOTE_HOST_PROVIDER,
                })
            else:
                settings_manager.save_setting(SettingsKey.TYPESAFE_ENABLED, False)
        elif cap_id == "walkthrough_writeup":
            if checked:
                settings_manager.update_settings({
                    SettingsKey.WALKTHROUGH_WRITE_UP: True,
                    SettingsKey.WALKTHROUGH_WRITE_UP_AGENT: remote_invite.REMOTE_HOST_PROVIDER,
                })
            else:
                settings_manager.save_setting(SettingsKey.WALKTHROUGH_WRITE_UP, False)
        elif cap_id == "meeting_ai":
            if checked:
                updates = {}
                if self._host_caps.get("meeting_ai"):
                    updates[SettingsKey.MEETING_AGENT_CORE] = remote_invite.REMOTE_HOST_PROVIDER
                if self._host_caps.get("speaker_diarization"):
                    updates[SettingsKey.MEETING_SPEAKER_ID_BACKEND] = remote_invite.REMOTE_HOST_PROVIDER
                if updates:
                    settings_manager.update_settings(updates)
            else:
                snap = settings_manager.load_all_settings()
                updates = {}
                if snap.get(SettingsKey.MEETING_AGENT_CORE) == remote_invite.REMOTE_HOST_PROVIDER:
                    updates[SettingsKey.MEETING_AGENT_CORE] = "pi"
                if snap.get(SettingsKey.MEETING_SPEAKER_ID_BACKEND) == remote_invite.REMOTE_HOST_PROVIDER:
                    updates[SettingsKey.MEETING_SPEAKER_ID_BACKEND] = "off"
                if updates:
                    settings_manager.update_settings(updates)
        if self._service is not None:
            self._refresh_capabilities(self._service)

    # ---- where records are kept ----

    def _choose_location(self, location: str) -> None:
        try:
            current = self._records.location()
            if location == current:
                return
            self._records.set_location(location)
        except Exception as exc:
            logger.warning("Couldn't change where records are kept", exc_info=True)
            self._records_note = f"Couldn't change where records are kept: {exc}"
        else:
            status = self._records.status()
            host = status.host_name or "the host"
            self._records_note = {
                "local": (f"New records stay here. Those already on {host} stay there "
                          "until you bring them back."),
                "host": f"New records will move to {host}.",
                "both": f"New records will also be copied to {host}.",
            }[location]
        self._refresh_records()

    def _run_records_job(self, busy: str, work: Callable[[], str]) -> None:
        if self._records_busy:
            return
        self._records_busy = busy
        self._records_note = ""
        self._refresh_records()
        token, done = self._token, _section_relay().records_job_done

        def run():
            try:
                message = work()
            except Exception as exc:
                logger.warning("Remote records job failed", exc_info=True)
                message = str(exc) or type(exc).__name__
            done.emit(token, message)

        threading.Thread(target=run, name="remote-records-job", daemon=True).start()

    def _on_records_event(self, token: int, kind: str) -> None:
        if token != self._token:
            return
        if kind.startswith("progress:") and self._records_busy:
            self._records_busy = kind[len("progress:"):]
        self._refresh_records()

    def _on_records_job_done(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._records_busy = ""
        self._records_note = message
        self._refresh_records()

    def _send_existing(self) -> None:
        records = self._records

        def work() -> str:
            queued = records.send_existing()
            if not queued:
                return "Everything here is already on the host."
            return ""

        self._run_records_job("Queuing records…", work)

    def _bring_back(self) -> None:
        records = self._records
        status = records.status()
        host = status.host_name or "the host"
        if status.location != "local":
            answer = QMessageBox.question(
                self.storage_tile.window(),
                "Bring records back",
                f"Bring every record on {host} back to this computer, and keep new ones "
                "here from now on?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
            records.set_location("local")
        listener = self._records_listener

        def work() -> str:
            moved = records.bring_back(lambda text: listener("progress:" + text))
            return f"Brought {moved} record{'s' if moved != 1 else ''} back from {host}."

        self._run_records_job(f"Bringing records back from {host}…", work)

    def _on_tailscale_trust_toggled(self, checked: bool) -> None:
        if self._service is not None:
            self._service.set_tailscale_trust(checked)

    def _on_port_changed(self, _port: int) -> None:
        # Each arrow click is a new port, and each one restarts the server.
        self._port_timer.start()

    def _apply_port(self) -> None:
        if self._service is not None:
            service, port = self._service, self.port_spin.value()
            self._apply_sharing(lambda: service.set_host_port(port))

    def _open_pairing(self) -> None:
        if self._service is not None:
            self._service.open_pairing()
            self.refresh()

    def _cancel_pairing(self) -> None:
        if self._service is not None:
            self._service.cancel_pairing()
            self.refresh()

    def _open_host_mode(self) -> None:
        host = self.parent()
        if host is not None and hasattr(host, "select_destination"):
            from ui_qt.dialogs.settings_destinations import HOST_MODE

            host.select_destination(HOST_MODE)

    def _device_records(self, device_id) -> dict:
        if self._service is None or not device_id:
            return {}
        try:
            return self._service.records_summary(device_id)
        except Exception:
            logger.debug("Could not count a paired computer's records", exc_info=True)
            return {}

    def _rename_device(self, device: dict) -> None:
        device_id = device.get("id")
        if self._service is None or not device_id:
            return
        current = str(device.get("name") or "")
        own = str(device.get("paired_name") or current)
        name = _ask_name(
            self.devices_tile.window(), "Rename paired computer",
            f"The name this computer shows for it here, on the host dashboard and in "
            f"History. Leave it empty to go back to {own}, the name it paired with.",
            current, own,
        )
        if name is None:
            return
        try:
            self._service.rename_device(device_id, name)
        except Exception as exc:
            logger.warning("Could not rename a paired computer", exc_info=True)
            show_warning_dialog(self.devices_tile.window(), "Could not rename computer", exc)
        self.refresh()

    def _remove_device(self, device_id: str) -> None:
        if self._service is None or not device_id:
            return
        stored = _stored_phrase(self._device_records(device_id))
        delete_records = False
        if stored:
            name = next((d.get("name") for d in self._service.host_state()["devices"]
                         if d.get("id") == device_id), None) or "This computer"
            box = QMessageBox(self.devices_tile.window())
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Remove paired computer")
            box.setText(f"{name} keeps {stored} here.")
            box.setInformativeText(
                "Keep them in this computer's History and Past Meetings, or delete them "
                "for good? Deleted records can't be recovered, and that computer can't "
                "bring them back."
            )
            keep = box.addButton("Keep its records", QMessageBox.ButtonRole.AcceptRole)
            delete = box.addButton("Delete its records", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(keep)
            box.exec()
            clicked = box.clickedButton()
            if clicked not in (keep, delete):
                return
            delete_records = clicked is delete
        try:
            self._service.remove_device(device_id, delete_records=delete_records)
        except Exception as exc:
            logger.warning("Could not remove a paired computer", exc_info=True)
            show_warning_dialog(self.devices_tile.window(), "Could not remove computer", exc)
        self.refresh()

    def _recover_records(self) -> None:
        service = self._service
        if service is None or self._recovery_busy:
            return
        try:
            owners = service.recoverable_record_owners()
            devices = service.host_state()["devices"]
        except Exception as exc:
            logger.warning("Could not load stored records to recover", exc_info=True)
            show_warning_dialog(self.devices_tile.window(), "Could not load stored records", exc)
            return
        if not owners or not devices:
            QMessageBox.information(
                self.devices_tile.window(), "Recover stored records",
                "Pair the original computer again, then assign its old records here."
                if not devices else "No records from unpaired computers need recovery.",
            )
            return
        dialog = QDialog(self.devices_tile.window())
        dialog.setObjectName("remoteRecordRecoveryDialog")
        dialog.setWindowTitle("Recover stored records")
        dialog.setMinimumWidth(300)
        dialog.resize(460, 280)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)
        layout.addWidget(WrappedLabel(
            "Choose the old computer's records and its new pairing. "
            "The selected paired computer will be able to read, edit, and delete these records."
        ))
        source = ElidingComboBox()
        source.setObjectName("remoteRecoveryOwnerCombo")
        source.setAccessibleName("Stored records from old computer")
        for owner in owners:
            counts = {kind: {"count": count} for kind, count in owner["counts"].items()}
            source.addItem(f"{owner['name']} · {owner['id'][:8]} · {_stored_phrase(counts)}", owner["id"])
        layout.addWidget(QLabel("Stored records from"))
        layout.addWidget(source)
        target = ElidingComboBox()
        target.setObjectName("remoteRecoveryDeviceCombo")
        target.setAccessibleName("Paired computer to receive access")
        for device in devices:
            target.addItem(f"{device['name']} · {device['id'][:8]}", device["id"])
        layout.addWidget(QLabel("Assign to paired computer"))
        layout.addWidget(target)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        recover = buttons.addButton("Recover records", QDialogButtonBox.ButtonRole.AcceptRole)
        recover.setObjectName("primaryButton")
        recover.setDefault(False)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        owner_id, device_id = source.currentData(), target.currentData()
        self._recovery_busy = True
        self.recovery_message.setText("Recovering stored records…")
        self.recovery_message.show()
        self.refresh()
        token, done = self._token, _section_relay().recovery_job_done

        def work():
            try:
                service.recover_device_records(owner_id, device_id)
                message = (
                    "Stored records are available to the paired computer. "
                    "Refresh its history to see them."
                )
            except Exception as exc:
                logger.warning("Could not recover a paired computer's records", exc_info=True)
                message = f"Could not recover records: {exc}"
            done.emit(token, message)

        threading.Thread(target=work, name="remote-record-recovery", daemon=True).start()

    def _on_recovery_job_done(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._recovery_busy = False
        self.recovery_message.setText(message)
        self.recovery_message.show()
        self.refresh()

    def _on_service_event(self, token: int, kind: str) -> None:
        # "activity" fires around every request a paired computer makes, and
        # nothing on this page shows it.
        if token == self._token and kind != "activity":
            self.refresh()
