"""Inline remote-engine discovery & pairing card for the Quick Record engine card.

When the user switches the engine card to ``Remote computer`` while not yet
paired, this card replaces the disabled "Not paired" combos with an automatic
scan of the local network and Tailscale tailnet:

* One available host: asks directly whether to use it, showing its model,
  hardware, and route, with a one-click ``Use <host>`` button.
* Multiple available hosts: lists them compactly so the user can pick one.
* Approval pairing (LAN / other-user Tailscale): shows the 6-digit SAS code
  in place while the host's ``PairRequestDialog`` waits for Allow / Deny.
* Tailscale same-account host (``can_pair_without_code``): connects in one
  click without a code.
* No hosts found: offers Scan again, Check every address (subnet sweep), and
  Manual setup / Settings → Remote engine.

All network calls run on daemon worker threads and deliver results through a
process-scoped ``_DiscoveryRelay`` keyed by a per-widget token so late worker
replies can never emit onto a deleted Qt widget.
"""
from __future__ import annotations

import itertools
import logging
import threading
import time
from typing import Optional

from PyQt6.QtCore import QObject, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from services.remote_asr import protocol
from ui_qt.utils.icons import tabler_icon
from ui_qt.utils.palette import token_color
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets.buttons import Button, PrimaryButton, compact_primary_button, neutral_button
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)

#: Reuse a recent scan result when switching back to Remote within this window.
RESCAN_COOLDOWN_S = 20.0


def _engine_summary(engine: dict) -> str:
    """Compact model/hardware summary for a discovered host."""
    if not isinstance(engine, dict):
        return ""
    label = str(engine.get("label") or "").strip()
    if not label:
        return ""
    device = str(engine.get("device") or "").strip()
    compute = str(engine.get("compute_type") or "").strip()
    if device.lower() == "cuda":
        device_text = "CUDA"
    elif device:
        device_text = device.upper() if len(device) <= 4 else device
    else:
        device_text = ""
    if device_text and compute:
        return f"{label} · {device_text} ({compute})"
    if device_text:
        return f"{label} · {device_text}"
    return label


def _route_badge(host) -> tuple[str, str]:
    """Return ``(badge_text, route_style_key)`` for a ``NearbyHost``."""
    peer = host.tailnet.peer if getattr(host, "tailnet", None) is not None else None
    if peer is not None and getattr(peer, "mine", False):
        return "Tailscale · yours", "tailscale"
    if peer is not None and getattr(peer, "owner", ""):
        return f"Tailscale · {peer.owner}", "tailscale"
    if getattr(host, "tailnet", None) is not None:
        return "Tailscale", "tailscale"
    return "On this network", "lan"


def _host_detail_line(host, *, include_pairing_hint: bool = True) -> str:
    """Supporting metadata line for one discovered host."""
    parts: list[str] = []
    engine = getattr(host, "engine", None) or {}
    if not getattr(host, "compatible", True):
        parts.append("Needs an OpenWhisper update to pair")
    else:
        summary = _engine_summary(engine)
        if summary and engine.get("available"):
            parts.append(summary)
        elif summary:
            parts.append(f"{summary} (not ready)")
        else:
            parts.append("Sharing, no engine ready")
    lan = getattr(host, "lan", None)
    if lan is not None and getattr(lan, "address", ""):
        parts.append(lan.address)
    elif getattr(host, "address", ""):
        parts.append(host.address.split(":")[0])
    if include_pairing_hint and getattr(host, "compatible", True):
        if getattr(host, "can_pair_without_code", False):
            parts.append("Instant 1-click connect")
        elif getattr(host, "approval", False):
            parts.append("Approval on host")
        else:
            parts.append("Requires pairing code")
    return " · ".join(part for part in parts if part)


def _pair_error_message(exc: Exception, host) -> str:
    from services.remote_asr.client import PairingCanceled, RemoteUnreachable
    from services.storage.credentials import CredentialStoreError

    if isinstance(exc, CredentialStoreError):
        return "Couldn't save the connection key. Open Settings → Remote engine to retry."
    if isinstance(exc, PairingCanceled):
        return ""
    if (
        isinstance(exc, RemoteUnreachable)
        and host is not None
        and getattr(host, "lan", None) is not None
        and not getattr(exc, "refused", False)
    ):
        return (
            f"{host.name} answered the search but didn't accept the connection. "
            "Check its firewall under Settings → Remote engine → Share this computer."
        )
    return str(exc) or type(exc).__name__


class _ScanSpinner(QWidget):
    """Lightweight painted arc spinner; animates only while visible & active."""

    def __init__(self, size: int = 20, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._angle = 0
        self._active = False
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)

    def set_active(self, active: bool) -> None:
        self._active = bool(active)
        self._sync_timer()
        self.update()

    def _sync_timer(self) -> None:
        if self._active and self.isVisible():
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def _tick(self) -> None:
        self._angle = (self._angle + 10) % 360
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_timer()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._timer.stop()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        margin = 2.5
        rect = QRectF(margin, margin, self.width() - 2 * margin, self.height() - 2 * margin)
        track = QPen(token_color("accent", 65), 2.0)
        painter.setPen(track)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(rect)
        arc = QPen(token_color("accent"), 2.2)
        arc.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(arc)
        painter.drawArc(rect, -self._angle * 16, -95 * 16)


class _DiscoveryRelay(QObject):
    """Routes background worker and service events onto the Qt thread safely."""

    scan_finished = pyqtSignal(int, object)
    pair_code = pyqtSignal(int, str)
    pair_finished = pyqtSignal(int, object, object, object)
    service_event = pyqtSignal(int, str)


_relay: Optional[_DiscoveryRelay] = None
_tokens = itertools.count(1)


def _discovery_relay() -> _DiscoveryRelay:
    global _relay
    if _relay is None:
        _relay = _DiscoveryRelay()
    return _relay


def _link_button(text: str, object_name: str = "remoteDiscoveryLink") -> QPushButton:
    btn = QPushButton(text)
    btn.setObjectName(object_name)
    btn.setFlat(True)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    return btn


class RemoteDiscoveryCard(QFrame):
    """Inline prompt inside ``engineCard`` for discovering and pairing a host."""

    #: (footer_message, busy_indicator)
    status_changed = pyqtSignal(str, bool)
    #: Open Settings → Remote engine (manual address, pairing code, invite link).
    manual_setup_requested = pyqtSignal()
    #: Emitted when pairing completes successfully with a ``ClientPairing``.
    pairing_succeeded = pyqtSignal(object)
    #: Emitted when pairing state changes externally (e.g. paired/forgotten in Settings).
    pairing_state_changed = pyqtSignal()
    #: Number of compatible discovered hosts (drives segment availability dot).
    hosts_available_changed = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("remoteDiscoveryCard")
        self.setProperty("tone", "scanning")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._service = None
        self._token = token = next(_tokens)
        self._scan = None
        self._scan_busy = False
        self._sweeping = False
        self._scan_at = 0.0
        self._dismissed = False
        self._pairing_busy = False
        self._pairing_host = None
        self._request: Optional[dict] = None
        self._error_text = ""
        self._available_count = 0

        relay = _discovery_relay()
        service_event = relay.service_event
        self._listener = lambda kind: service_event.emit(token, kind)
        relay.scan_finished.connect(self._on_scan_finished)
        relay.pair_code.connect(self._on_pair_code)
        relay.pair_finished.connect(self._on_pair_finished)
        relay.service_event.connect(self._on_service_event)

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(12, 10, 12, 10)
        self._root.setSpacing(8)

        # ---- 1. Scanning view ----
        self.scanning_view = QWidget()
        self.scanning_view.setObjectName("remoteDiscoveryTransparent")
        scan_row = QHBoxLayout(self.scanning_view)
        scan_row.setContentsMargins(0, 0, 0, 0)
        scan_row.setSpacing(10)
        spinner_wrap = QFrame()
        spinner_wrap.setObjectName("remoteDiscoveryIconBadge")
        spinner_wrap.setProperty("tone", "accent")
        spinner_wrap.setFixedSize(34, 34)
        spinner_wrap_layout = QHBoxLayout(spinner_wrap)
        spinner_wrap_layout.setContentsMargins(0, 0, 0, 0)
        self.spinner = _ScanSpinner(20)
        spinner_wrap_layout.addWidget(self.spinner, alignment=Qt.AlignmentFlag.AlignCenter)
        scan_copy = QVBoxLayout()
        scan_copy.setContentsMargins(0, 0, 0, 0)
        scan_copy.setSpacing(2)
        self.scan_title = WrappedLabel("Looking for remote engines…")
        self.scan_title.setObjectName("remoteDiscoveryTitle")
        self.scan_subtitle = WrappedLabel(
            "Checking your local network and Tailscale for running OpenWhisper hosts"
        )
        self.scan_subtitle.setObjectName("remoteDiscoverySubtitle")
        scan_copy.addWidget(self.scan_title)
        scan_copy.addWidget(self.scan_subtitle)
        self.scan_manual_button = neutral_button(Button("Manual setup"))
        self.scan_manual_button.setObjectName("remoteDiscoveryManualButton")
        self.scan_manual_button.clicked.connect(self.manual_setup_requested)
        scan_row.addWidget(spinner_wrap, alignment=Qt.AlignmentFlag.AlignVCenter)
        scan_row.addLayout(scan_copy, stretch=1)
        scan_row.addWidget(self.scan_manual_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._root.addWidget(self.scanning_view)

        # ---- 2. Single-host prompt view ----
        self.single_view = QWidget()
        self.single_view.setObjectName("remoteDiscoveryTransparent")
        single_layout = QVBoxLayout(self.single_view)
        single_layout.setContentsMargins(0, 0, 0, 0)
        single_layout.setSpacing(8)
        single_top = QHBoxLayout()
        single_top.setContentsMargins(0, 0, 0, 0)
        single_top.setSpacing(10)
        single_icon = QFrame()
        single_icon.setObjectName("remoteDiscoveryIconBadge")
        single_icon.setProperty("tone", "success")
        single_icon.setFixedSize(34, 34)
        single_icon_layout = QHBoxLayout(single_icon)
        single_icon_layout.setContentsMargins(0, 0, 0, 0)
        single_icon_label = QLabel()
        single_icon_label.setPixmap(tabler_icon("server-blue.svg").pixmap(QSize(18, 18)))
        single_icon_layout.addWidget(single_icon_label, alignment=Qt.AlignmentFlag.AlignCenter)

        single_copy = QVBoxLayout()
        single_copy.setContentsMargins(0, 0, 0, 0)
        single_copy.setSpacing(2)
        title_line = QHBoxLayout()
        title_line.setContentsMargins(0, 0, 0, 0)
        title_line.setSpacing(7)
        self.single_title = QLabel("")
        self.single_title.setObjectName("remoteDiscoveryTitle")
        self.single_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.single_badge = QLabel("")
        self.single_badge.setObjectName("remoteDiscoveryBadge")
        self.single_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        title_line.addWidget(self.single_title)
        title_line.addWidget(self.single_badge, alignment=Qt.AlignmentFlag.AlignVCenter)
        title_line.addStretch(1)
        self.single_detail = WrappedLabel("")
        self.single_detail.setObjectName("remoteDiscoverySubtitle")
        single_copy.addLayout(title_line)
        single_copy.addWidget(self.single_detail)
        single_top.addWidget(single_icon, alignment=Qt.AlignmentFlag.AlignTop)
        single_top.addLayout(single_copy, stretch=1)
        single_layout.addLayout(single_top)

        single_actions = QHBoxLayout()
        single_actions.setContentsMargins(0, 0, 0, 0)
        single_actions.setSpacing(8)
        self.single_use_button = compact_primary_button(PrimaryButton("Use host"))
        self.single_use_button.setObjectName("remoteDiscoveryUseButton")
        self.single_use_button.clicked.connect(self._on_single_use_clicked)
        self.single_dismiss_button = neutral_button(Button("Not now"))
        self.single_dismiss_button.setObjectName("remoteDiscoveryDismissButton")
        self.single_dismiss_button.clicked.connect(self._on_dismiss_clicked)
        self.single_manual_link = _link_button("Manual setup / invite link…")
        self.single_manual_link.clicked.connect(self.manual_setup_requested)
        single_actions.addWidget(self.single_use_button)
        single_actions.addWidget(self.single_dismiss_button)
        single_actions.addStretch(1)
        single_actions.addWidget(self.single_manual_link)
        single_layout.addLayout(single_actions)
        self._root.addWidget(self.single_view)

        # ---- 3. Multi-host picker view ----
        self.multi_view = QWidget()
        self.multi_view.setObjectName("remoteDiscoveryTransparent")
        self.multi_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        multi_layout = QVBoxLayout(self.multi_view)
        multi_layout.setContentsMargins(0, 0, 0, 0)
        multi_layout.setSpacing(7)
        self.multi_title = WrappedLabel("")
        self.multi_title.setObjectName("remoteDiscoveryTitle")
        multi_layout.addWidget(self.multi_title)

        self.multi_list_host = QWidget()
        self.multi_list_host.setObjectName("remoteDiscoveryTransparent")
        self.multi_list_host.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self._multi_rows_layout = QVBoxLayout(self.multi_list_host)
        self._multi_rows_layout.setContentsMargins(0, 0, 0, 0)
        self._multi_rows_layout.setSpacing(6)
        multi_layout.addWidget(self.multi_list_host)

        multi_actions = QHBoxLayout()
        multi_actions.setContentsMargins(0, 2, 0, 0)
        multi_actions.setSpacing(8)
        self.multi_scan_button = neutral_button(Button("Scan again"))
        self.multi_scan_button.setObjectName("remoteDiscoveryRescanButton")
        self.multi_scan_button.clicked.connect(lambda: self.scan_nearby(force=True))
        self.multi_manual_link = _link_button("Enter address or invite link…")
        self.multi_manual_link.clicked.connect(self.manual_setup_requested)
        multi_actions.addWidget(self.multi_scan_button)
        multi_actions.addStretch(1)
        multi_actions.addWidget(self.multi_manual_link)
        multi_layout.addLayout(multi_actions)
        self._root.addWidget(self.multi_view)

        # ---- 4. Pairing / Waiting for host approval view ----
        self.pairing_view = QWidget()
        self.pairing_view.setObjectName("remoteDiscoveryTransparent")
        pair_layout = QHBoxLayout(self.pairing_view)
        pair_layout.setContentsMargins(0, 0, 0, 0)
        pair_layout.setSpacing(12)
        self.sas_code_label = QLabel("")
        self.sas_code_label.setObjectName("remoteDiscoverySasCode")
        self.sas_code_label.setAccessibleName("Pairing verification number")
        self.sas_code_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sas_code_label.hide()
        self.pair_spinner = _ScanSpinner(20)
        pair_copy = QVBoxLayout()
        pair_copy.setContentsMargins(0, 0, 0, 0)
        pair_copy.setSpacing(2)
        self.pairing_title = WrappedLabel("")
        self.pairing_title.setObjectName("remoteDiscoveryTitle")
        self.pairing_detail = WrappedLabel("")
        self.pairing_detail.setObjectName("remoteDiscoverySubtitle")
        pair_copy.addWidget(self.pairing_title)
        pair_copy.addWidget(self.pairing_detail)
        self.pairing_cancel_button = neutral_button(Button("Cancel"))
        self.pairing_cancel_button.setObjectName("remoteDiscoveryCancelButton")
        self.pairing_cancel_button.clicked.connect(self.cancel_pairing)
        pair_layout.addWidget(self.sas_code_label, alignment=Qt.AlignmentFlag.AlignVCenter)
        pair_layout.addWidget(self.pair_spinner, alignment=Qt.AlignmentFlag.AlignVCenter)
        pair_layout.addLayout(pair_copy, stretch=1)
        pair_layout.addWidget(self.pairing_cancel_button, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._root.addWidget(self.pairing_view)

        # ---- 5. Empty / Dismissed view ----
        self.empty_view = QWidget()
        self.empty_view.setObjectName("remoteDiscoveryTransparent")
        empty_layout = QVBoxLayout(self.empty_view)
        empty_layout.setContentsMargins(0, 0, 0, 0)
        empty_layout.setSpacing(8)
        empty_top = QHBoxLayout()
        empty_top.setContentsMargins(0, 0, 0, 0)
        empty_top.setSpacing(10)
        empty_icon = QFrame()
        empty_icon.setObjectName("remoteDiscoveryIconBadge")
        empty_icon.setProperty("tone", "muted")
        empty_icon.setFixedSize(34, 34)
        empty_icon_layout = QHBoxLayout(empty_icon)
        empty_icon_layout.setContentsMargins(0, 0, 0, 0)
        empty_icon_label = QLabel()
        empty_icon_label.setPixmap(tabler_icon("search-slate.svg").pixmap(QSize(17, 17)))
        empty_icon_layout.addWidget(empty_icon_label, alignment=Qt.AlignmentFlag.AlignCenter)

        empty_copy = QVBoxLayout()
        empty_copy.setContentsMargins(0, 0, 0, 0)
        empty_copy.setSpacing(2)
        self.empty_title = WrappedLabel("No OpenWhisper hosts found on this network")
        self.empty_title.setObjectName("remoteDiscoveryTitle")
        self.empty_detail = WrappedLabel(
            "Turn on Host Mode or Share this computer on another machine, then scan again."
        )
        self.empty_detail.setObjectName("remoteDiscoverySubtitle")
        empty_copy.addWidget(self.empty_title)
        empty_copy.addWidget(self.empty_detail)
        empty_top.addWidget(empty_icon, alignment=Qt.AlignmentFlag.AlignTop)
        empty_top.addLayout(empty_copy, stretch=1)
        empty_layout.addLayout(empty_top)

        empty_actions = QHBoxLayout()
        empty_actions.setContentsMargins(0, 0, 0, 0)
        empty_actions.setSpacing(8)
        self.empty_scan_button = compact_primary_button(PrimaryButton("Scan again"))
        self.empty_scan_button.setObjectName("remoteDiscoveryScanAgainButton")
        self.empty_scan_button.clicked.connect(lambda: self.scan_nearby(force=True))
        self.empty_sweep_button = neutral_button(Button("Check every address"))
        self.empty_sweep_button.setObjectName("remoteDiscoverySweepButton")
        self.empty_sweep_button.setToolTip(
            "Try each address on this network, for routers that hide computers from a search"
        )
        self.empty_sweep_button.clicked.connect(lambda: self.scan_nearby(force=True, sweep=True))
        self.empty_manual_link = _link_button("Manual setup / Settings…")
        self.empty_manual_link.clicked.connect(self.manual_setup_requested)
        empty_actions.addWidget(self.empty_scan_button)
        empty_actions.addWidget(self.empty_sweep_button)
        empty_actions.addStretch(1)
        empty_actions.addWidget(self.empty_manual_link)
        empty_layout.addLayout(empty_actions)
        self._root.addWidget(self.empty_view)

        # ---- Inline error note (shown below active view when a pair attempt fails) ----
        self.error_label = WrappedLabel("")
        self.error_label.setObjectName("remoteDiscoveryError")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.hide()
        self._root.addWidget(self.error_label)

        self._single_host = None
        self._views = (
            self.scanning_view,
            self.single_view,
            self.multi_view,
            self.pairing_view,
            self.empty_view,
        )
        self._render()

    # ---- service binding & lifecycle ----

    def bind(self, service) -> None:
        if self._service is service:
            return
        if self._service is not None and hasattr(self._service, "remove_listener"):
            self._service.remove_listener(self._listener)
        self._service = service
        self._scan = None
        self._scan_at = 0.0
        self._dismissed = False
        self._error_text = ""
        if service is not None and hasattr(service, "add_listener"):
            service.add_listener(self._listener)
        self._render()

    def closeEvent(self, event):
        self.cancel_pairing()
        if self._service is not None and hasattr(self._service, "remove_listener"):
            self._service.remove_listener(self._listener)
        super().closeEvent(event)

    @property
    def is_paired(self) -> bool:
        return self._service is not None and self._service.client_pairing() is not None

    @property
    def has_service(self) -> bool:
        return self._service is not None

    @property
    def available_host_count(self) -> int:
        return self._available_count

    def activate_for_remote_tab(self) -> None:
        """Called when the user switches to the Remote computer tab while unpaired."""
        if self._service is None or self.is_paired:
            return
        self._dismissed = False
        self._error_text = ""
        self.scan_nearby(force=False)
        self._render()

    def deactivate_for_other_tab(self) -> None:
        """Stop animations and cancel any in-flight approval prompt on tab leave."""
        self.cancel_pairing()
        self.spinner.set_active(False)
        self.pair_spinner.set_active(False)

    # ---- scanning ----

    def scan_nearby(self, *, force: bool = False, sweep: bool = False) -> None:
        if self._service is None or self._scan_busy or self._pairing_busy:
            return
        if not force and self._scan is not None and time.monotonic() - self._scan_at <= RESCAN_COOLDOWN_S:
            self._render()
            return
        self._scan_busy = True
        self._sweeping = sweep
        self._dismissed = False
        self._error_text = ""
        service, token = self._service, self._token
        finished = _discovery_relay().scan_finished

        def work():
            try:
                result = service.scan_nearby(sweep=sweep)
            except Exception as exc:
                logger.warning("Quick Record remote host discovery failed: %s", exc, exc_info=True)
                result = exc
            finished.emit(token, result)

        threading.Thread(target=work, name="quick-record-remote-scan", daemon=True).start()
        self._render()

    def _on_scan_finished(self, token: int, scan) -> None:
        if token != self._token:
            return
        self._scan_busy = False
        self._sweeping = False
        self._scan_at = time.monotonic()
        self._scan = None if isinstance(scan, Exception) else scan
        hosts = self._discovered_hosts()
        compatible = sum(1 for h in hosts if getattr(h, "compatible", True))
        if compatible != self._available_count:
            self._available_count = compatible
            self.hosts_available_changed.emit(compatible)
        self._render()

    def _on_service_event(self, token: int, kind: str) -> None:
        if token != self._token:
            return
        if kind == "pairing":
            if self.is_paired:
                self._pairing_busy = False
                self._pairing_host = None
                self._request = None
                self._error_text = ""
                if self._available_count != 0:
                    self._available_count = 0
                    self.hosts_available_changed.emit(0)
            else:
                self._dismissed = False
            self._render()
            self.pairing_state_changed.emit()

    # ---- connecting / pairing ----

    def _connect_host(self, host) -> None:
        if self._service is None or self._pairing_busy or host is None:
            return
        if not getattr(host, "compatible", True):
            return
        if not (getattr(host, "can_pair_without_code", False) or getattr(host, "approval", False)):
            self.manual_setup_requested.emit()
            return
        self._error_text = ""
        self._pairing_busy = True
        self._pairing_host = host
        service, token = self._service, self._token
        relay = _discovery_relay()

        if getattr(host, "can_pair_without_code", False):
            self._request = None
            finished = relay.pair_finished

            def work():
                try:
                    pairing = service.pair(host.address, None, tailscale=True)
                except Exception as exc:
                    logger.warning("Tailscale pairing from Quick Record failed", exc_info=True)
                    finished.emit(token, None, exc, host)
                else:
                    finished.emit(token, pairing, None, host)

            threading.Thread(target=work, name="quick-record-remote-pair", daemon=True).start()
        else:
            canceled = threading.Event()
            self._request = {"name": host.name, "sas": "", "canceled": canceled}
            finished, code_shown = relay.pair_finished, relay.pair_code

            def work():
                try:
                    pairing = service.request_pairing(
                        host.address,
                        on_code=lambda sas: code_shown.emit(token, sas),
                        canceled=canceled,
                    )
                except Exception as exc:
                    from services.remote_asr.client import PairingCanceled

                    if not isinstance(exc, PairingCanceled):
                        logger.warning("Approval pairing from Quick Record failed", exc_info=True)
                    finished.emit(token, None, exc, host)
                else:
                    finished.emit(token, pairing, None, host)

            threading.Thread(target=work, name="quick-record-remote-pair-request", daemon=True).start()

        self._render()

    def _on_pair_code(self, token: int, sas: str) -> None:
        if token != self._token or self._request is None:
            return
        self._request["sas"] = sas
        self._render()

    def _on_pair_finished(self, token: int, pairing, error, host) -> None:
        if token != self._token:
            return
        self._pairing_busy = False
        self._pairing_host = None
        self._request = None
        if error is not None:
            self._error_text = _pair_error_message(error, host)
            self._render()
            return
        self._error_text = ""
        if self._available_count != 0:
            self._available_count = 0
            self.hosts_available_changed.emit(0)
        self._render()
        self.pairing_succeeded.emit(pairing)

    def cancel_pairing(self) -> None:
        if self._request is not None:
            self._request["canceled"].set()

    def _on_single_use_clicked(self) -> None:
        self._connect_host(self._single_host)

    def _on_dismiss_clicked(self) -> None:
        self._dismissed = True
        self._error_text = ""
        self._render()

    # ---- rendering ----

    def _discovered_hosts(self) -> tuple:
        if self._scan is None:
            return ()
        return tuple(getattr(self._scan, "hosts", ()) or ())

    def _show_only(self, active: QWidget, tone: str) -> None:
        for view in self._views:
            view.setVisible(view is active)
        set_style_property(self, "tone", tone)
        self.updateGeometry()

    def _clear_multi_rows(self) -> None:
        while self._multi_rows_layout.count():
            item = self._multi_rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _build_host_row(self, host) -> QFrame:
        row = QFrame()
        row.setObjectName("remoteDiscoveryHostRow")
        row.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(10)

        dot = QLabel()
        dot.setObjectName("remoteDiscoveryHostDot")
        dot.setFixedSize(8, 8)
        ready = getattr(host, "compatible", True) and bool((getattr(host, "engine", None) or {}).get("available"))
        set_style_property(dot, "ready", ready)
        layout.addWidget(dot, alignment=Qt.AlignmentFlag.AlignVCenter)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(2)
        name_row = QHBoxLayout()
        name_row.setContentsMargins(0, 0, 0, 0)
        name_row.setSpacing(6)
        name_label = QLabel(host.name)
        name_label.setObjectName("remoteDiscoveryHostName")
        badge_text, route_key = _route_badge(host)
        badge = QLabel(badge_text)
        badge.setObjectName("remoteDiscoveryBadge")
        set_style_property(badge, "route", route_key)
        badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        name_row.addWidget(name_label)
        name_row.addWidget(badge)
        name_row.addStretch(1)
        meta_label = WrappedLabel(_host_detail_line(host, include_pairing_hint=True))
        meta_label.setObjectName("remoteDiscoveryHostMeta")
        meta_label.setToolTip(getattr(host, "address", ""))
        info.addLayout(name_row)
        info.addWidget(meta_label)
        layout.addLayout(info, stretch=1)

        compatible = getattr(host, "compatible", True)
        instant = getattr(host, "can_pair_without_code", False)
        approval = getattr(host, "approval", False)
        if compatible and (instant or approval):
            cta = compact_primary_button(PrimaryButton("⚡ Use" if instant else "Use"))
            cta.setObjectName("remoteDiscoveryRowUseButton")
            cta.clicked.connect(lambda _checked=False, h=host: self._connect_host(h))
        else:
            cta = neutral_button(Button("Use a code"))
            cta.setObjectName("remoteDiscoveryRowCodeButton")
            cta.setEnabled(compatible)
            cta.clicked.connect(self.manual_setup_requested)
        layout.addWidget(cta, alignment=Qt.AlignmentFlag.AlignVCenter)
        return row

    def _render(self) -> None:
        self.error_label.setText(self._error_text)
        self.error_label.setVisible(bool(self._error_text))

        if self._pairing_busy and self._pairing_host is not None:
            host = self._pairing_host
            self.spinner.set_active(False)
            self._show_only(self.pairing_view, "waiting")
            if self._request is not None:
                sas = self._request.get("sas") or ""
                self.pairing_cancel_button.show()
                if sas:
                    formatted = protocol.format_sas(sas)
                    self.sas_code_label.setText(formatted)
                    self.sas_code_label.show()
                    self.pair_spinner.set_active(False)
                    self.pair_spinner.hide()
                    self.pairing_title.setText(f"Waiting for {host.name} to allow this computer…")
                    self.pairing_detail.setText(
                        f"On {host.name}, click Allow if it shows {formatted}."
                    )
                    self.status_changed.emit(f"Waiting for {host.name} to allow this computer…", True)
                else:
                    self.sas_code_label.hide()
                    self.pair_spinner.show()
                    self.pair_spinner.set_active(True)
                    self.pairing_title.setText(f"Asking {host.name}…")
                    self.pairing_detail.setText("Sending a pairing request over your network.")
                    self.status_changed.emit(f"Asking {host.name}…", True)
            else:
                self.sas_code_label.hide()
                self.pair_spinner.show()
                self.pair_spinner.set_active(True)
                self.pairing_cancel_button.hide()
                self.pairing_title.setText(f"Connecting to {host.name} via Tailscale…")
                self.pairing_detail.setText(
                    "Verified through your Tailscale account · No pairing code required"
                )
                self.status_changed.emit(f"Connecting to {host.name}…", True)
            return

        self.pair_spinner.set_active(False)

        if self._scan_busy:
            self._show_only(self.scanning_view, "scanning")
            self.spinner.set_active(True)
            if self._sweeping:
                self.scan_title.setText("Checking every address on this network…")
                self.scan_subtitle.setText(
                    "Trying each address on your subnet in case your router hides broadcasts"
                )
                self.status_changed.emit("Checking every address on this network…", True)
            else:
                self.scan_title.setText("Looking for remote engines…")
                self.scan_subtitle.setText(
                    "Checking your local network and Tailscale for running OpenWhisper hosts"
                )
                self.status_changed.emit("Looking for OpenWhisper hosts on your network…", True)
            return

        self.spinner.set_active(False)
        hosts = self._discovered_hosts()

        if hosts and not self._dismissed:
            if len(hosts) == 1:
                host = hosts[0]
                self._single_host = host
                self._show_only(self.single_view, "highlight")
                self.single_title.setText(f"Found {host.name} — use this remote engine?")
                badge_text, route_key = _route_badge(host)
                self.single_badge.setText(badge_text)
                set_style_property(self.single_badge, "route", route_key)
                self.single_detail.setText(_host_detail_line(host, include_pairing_hint=True))
                self.single_detail.setToolTip(getattr(host, "address", ""))
                compatible = getattr(host, "compatible", True)
                instant = getattr(host, "can_pair_without_code", False)
                approval = getattr(host, "approval", False)
                if compatible and (instant or approval):
                    self.single_use_button.setText(
                        f"⚡ Use {host.name}" if instant else f"Use {host.name}"
                    )
                    self.single_use_button.setEnabled(True)
                elif compatible:
                    self.single_use_button.setText("Enter pairing code…")
                    self.single_use_button.setEnabled(True)
                else:
                    self.single_use_button.setText("Update required")
                    self.single_use_button.setEnabled(False)
                self.status_changed.emit(
                    f"1 host found ({host.name}) · Click Use {host.name} to pair", False
                )
                return

            self._single_host = None
            self.multi_title.setText(f"{len(hosts)} remote engines available — pick one to use")
            self._clear_multi_rows()
            for host in hosts:
                self._multi_rows_layout.addWidget(self._build_host_row(host))
            self._show_only(self.multi_view, "highlight")
            self.multi_list_host.updateGeometry()
            self.multi_view.updateGeometry()
            self.updateGeometry()
            any_instant = any(getattr(h, "can_pair_without_code", False) for h in hosts)
            footer = (
                f"{len(hosts)} hosts available · Tailscale hosts on your account connect without a code"
                if any_instant
                else f"{len(hosts)} hosts available · Pick one to pair"
            )
            self.status_changed.emit(footer, False)
            return

        # Empty or dismissed state
        self._single_host = None
        self._show_only(self.empty_view, "empty")
        swept = bool(getattr(self._scan, "swept", False))
        if self._dismissed and hosts:
            self.empty_title.setText("Not paired with a remote engine")
            self.empty_detail.setText(
                "Scan again anytime to see available hosts, or enter an address in Settings."
            )
            self.empty_sweep_button.hide()
            self.status_changed.emit("Not paired · Scan again or open Settings → Remote engine", False)
        else:
            self.empty_title.setText("No OpenWhisper hosts found on this network")
            detail = "Turn on Host Mode or Share this computer on another machine, then scan again."
            if swept:
                detail = (
                    "Checked every address on this network as well. "
                    "Turn on sharing on another machine, or enter its address in Settings."
                )
            self.empty_detail.setText(detail)
            self.empty_sweep_button.setVisible(self._scan is not None and not swept)
            self.status_changed.emit(
                "No remote engine connected · Pair via scan, sweep, or invite link", False
            )
