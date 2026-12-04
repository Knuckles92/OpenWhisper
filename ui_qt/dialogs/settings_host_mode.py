"""Settings → Models & storage → Host Mode: client storage, folders, disk fullness, and quotas.

Talks to ``RemoteEngineService`` (services/remote_asr/service.py) and displays
``HostStorageSnapshot`` telemetry (services/remote_records/storage_inspector.py).
Disk scans, sharing switches, temporary cleanup, cache clearing, and orphaned
record actions run off the UI thread and report back through a module-level
``_HostModeRelay`` keyed by integer page tokens so background workers never hold
or emit signals on a destroyed page widget.
"""
from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PyQt6.QtCore import QEvent, QObject, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from config import config, user_data_path
from services.format_utils import format_file_size
from services.remote_asr import invite as remote_invite
from services.remote_asr import protocol
from services.remote_asr import settings as remote_settings
from services.remote_records.host_store import FREE_SPACE_MARGIN
from services.remote_records.storage_inspector import (
    ClientStorageDetail,
    DiskCapacityInfo,
    HostStorageSnapshot,
    StoredFolderSummary,
)
from services.walkthrough.storage import captures_root
from ui_qt.dialogs.settings_destinations import REMOTE_ENGINE
from ui_qt.dialogs.settings_remote import _ask_name, _paired_on, _stored_phrase
from ui_qt.utils.error_messages import show_warning_dialog
from ui_qt.utils.font_scale import current_ui_font_scale
from ui_qt.utils.icons import design_icon
from ui_qt.utils.palette import current_palette
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets import (
    Button,
    DangerButton,
    ElidingComboBox,
    InfoTile,
    NoWheelSpinBox,
    PrimaryButton,
    WrappedLabel,
)
from ui_qt.widgets.buttons import compact_primary_button, neutral_button
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.engine_field import EngineStatus, StatusDot
from ui_qt.widgets.settings_switch import SettingsSwitch

logger = logging.getLogger(__name__)

COALESCE_MS = 60


# ---- Module-level thread-safe Qt relay ----


class _HostModeRelay(QObject):
    """Session-lived relay so background threads never reference a QWidget."""

    service_event = pyqtSignal(int, str)
    snapshot_ready = pyqtSignal(int, int, object)
    action_finished = pyqtSignal(int, str)


_relay: Optional[_HostModeRelay] = None
_page_tokens = itertools.count(1)


def _host_mode_relay() -> _HostModeRelay:
    global _relay
    if _relay is None:
        _relay = _HostModeRelay()
    return _relay


# ---- Formatting helpers ----


def _ago_text(iso_timestamp: str, now_ts: Optional[float] = None) -> str:
    if not iso_timestamp:
        return ""
    try:
        dt = datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_val = now_ts if now_ts is not None else time.time()
        delta = max(0.0, now_val - dt.timestamp())
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    if delta < 60:
        return "just now"
    minutes = int(delta // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    if days < 30:
        return f"{days}d ago"
    return _paired_on(iso_timestamp)


def _default_folder_specs() -> Tuple[StoredFolderSummary, ...]:
    """Initial folder definitions shown before a service snapshot arrives."""
    rec_devices = os.path.abspath(os.path.join(config.RECORDINGS_FOLDER, "devices"))
    meet_root = os.path.abspath(config.MEETINGS_FOLDER)
    cap_devices = os.path.abspath(os.path.join(str(captures_root()), "devices"))
    staging_root = os.path.abspath(user_data_path("remote_records"))
    cache_dir = os.path.abspath(str(remote_invite.default_invite_cache_dir()))
    db_file = os.path.abspath(config.DATABASE_FILE)
    return (
        StoredFolderSummary(
            key="dictation_audio",
            label="Client dictation audio",
            description="Spoken dictation WAV files stored for paired computers.",
            path=rec_devices,
            exists=os.path.isdir(rec_devices),
            bytes=0,
            item_count=0,
            item_summary="No client recordings stored",
            share_ratio=0.0,
            cleanable=False,
        ),
        StoredFolderSummary(
            key="meeting_spools",
            label="Client meeting recordings",
            description="Audio spools for client-recorded meetings.",
            path=meet_root,
            exists=os.path.isdir(meet_root),
            bytes=0,
            item_count=0,
            item_summary="No client meetings stored",
            share_ratio=0.0,
            cleanable=False,
        ),
        StoredFolderSummary(
            key="walkthrough_captures",
            label="Client walkthroughs",
            description="Walkthrough documents and screenshots stored per paired computer.",
            path=cap_devices,
            exists=os.path.isdir(cap_devices),
            bytes=0,
            item_count=0,
            item_summary="No client walkthroughs stored",
            share_ratio=0.0,
            cleanable=False,
        ),
        StoredFolderSummary(
            key="staging_exports",
            label="Upload staging & exports",
            description="Temporary chunked upload staging and download export snapshots.",
            path=staging_root,
            exists=os.path.isdir(staging_root),
            bytes=0,
            item_count=0,
            item_summary="No active staged uploads or exports",
            share_ratio=0.0,
            cleanable=True,
        ),
        StoredFolderSummary(
            key="invite_cache",
            label="LAN client installer cache",
            description="SHA-256 verified Client-Only installers cached for LAN onboarding.",
            path=cache_dir,
            exists=os.path.isdir(cache_dir),
            bytes=0,
            item_count=0,
            item_summary="Empty",
            share_ratio=0.0,
            cleanable=True,
        ),
        StoredFolderSummary(
            key="database",
            label="History & meeting database",
            description="Shared SQLite database holding local and paired-computer history and meeting rows.",
            path=db_file,
            exists=os.path.isfile(db_file),
            bytes=0,
            item_count=0,
            item_summary="0 remote records in SQLite",
            share_ratio=0.0,
            cleanable=False,
        ),
    )


# ---- Adaptive & Custom Painted Widgets ----


class _AdaptiveRow(QWidget):
    """Horizontal row when children fit within available width, vertical stack when narrow."""

    def __init__(
        self,
        items: Sequence[Optional[Tuple[QWidget, int]]],
        *,
        spacing: int = 8,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostAdaptiveRow")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._entries = list(items)
        self._widget_entries = [entry for entry in self._entries if entry is not None]
        self._box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(spacing)
        for entry in self._entries:
            if entry is None:
                self._box.addStretch(1)
            else:
                self._box.addWidget(entry[0], entry[1])

    def reflow(self) -> None:
        visible = [w for w, _stretch in self._widget_entries if not w.isHidden()]
        needed = sum(max(w.sizeHint().width(), w.minimumWidth()) for w in visible)
        needed += self._box.spacing() * max(0, len(visible) - 1)
        avail = self.width()
        narrow = avail > 0 and avail < needed + 6
        target_dir = (
            QBoxLayout.Direction.TopToBottom
            if narrow
            else QBoxLayout.Direction.LeftToRight
        )
        if self._box.direction() != target_dir:
            self._box.setDirection(target_dir)
        for idx, entry in enumerate(self._entries):
            if entry is None:
                self._box.setStretch(idx, 0 if narrow else 1)
            else:
                widget, stretch = entry
                self._box.setStretch(idx, 0 if narrow else stretch)
                item = self._box.itemAt(idx)
                if item is not None:
                    if narrow and stretch == 0:
                        item.setAlignment(Qt.AlignmentFlag.AlignLeft)
                    else:
                        item.setAlignment(Qt.AlignmentFlag(0))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.reflow()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.reflow()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.LayoutRequest,
        ):
            self.reflow()


class HostCapacityBar(QWidget):
    """Multi-segment disk capacity bar painted strictly with theme palette tokens."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostCapacityBar")
        self.setMinimumHeight(14)
        self.setMaximumHeight(14)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._total = 0
        self._client = 0
        self._temp = 0
        self._other_used = 0
        self._reserve = 0

    def set_disk_info(self, disk: Optional[DiskCapacityInfo]) -> None:
        if disk is None or disk.total_bytes <= 0:
            self._total = 0
            self._client = 0
            self._temp = 0
            self._other_used = 0
            self._reserve = 0
        else:
            self._total = max(1, int(disk.total_bytes))
            self._client = max(0, int(disk.client_records_bytes))
            self._temp = max(
                0,
                int(disk.staging_bytes + disk.exports_bytes + disk.invite_cache_bytes),
            )
            self._other_used = max(
                0, int(disk.used_bytes) - self._client - self._temp
            )
            self._reserve = max(0, min(int(disk.reserve_bytes), int(disk.free_bytes)))
        self.update()

    def segments_data(self) -> Dict[str, int]:
        return {
            "total": self._total,
            "client": self._client,
            "temp": self._temp,
            "other_used": self._other_used,
            "reserve": self._reserve,
        }

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        palette = current_palette()
        rect = QRectF(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0))
        radius = min(6.0, rect.height() / 2.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        painter.save()
        painter.setClipPath(clip)
        painter.fillRect(rect, palette.color("slate-field"))

        if self._total > 0:
            x = rect.left()
            full_w = rect.width()
            segments = (
                (self._client, palette.color("accent")),
                (self._temp, palette.color("purple")),
                (self._other_used, palette.color("slate-border-strong")),
                (self._reserve, palette.color("warning", 110)),
            )
            for byte_count, color in segments:
                if byte_count <= 0:
                    continue
                seg_w = full_w * (byte_count / self._total)
                if seg_w >= 1.0:
                    painter.fillRect(
                        QRectF(x, rect.top(), min(seg_w, rect.right() - x), rect.height()),
                        color,
                    )
                    x += seg_w
                if x >= rect.right():
                    break
        painter.restore()

        pen = QPen(palette.color("slate-border"), 1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, radius, radius)


class _MiniUsageBar(QWidget):
    """Slim single-ratio indicator bar painted with palette tokens."""

    def __init__(self, *, tone: str = "accent", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostMiniUsageBar")
        self.setMinimumHeight(6)
        self.setMaximumHeight(6)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._ratio = 0.0
        self._tone = tone

    @property
    def ratio(self) -> float:
        return self._ratio

    def set_usage(self, ratio: float, *, tone: Optional[str] = None) -> None:
        self._ratio = min(1.0, max(0.0, float(ratio)))
        if tone is not None:
            self._tone = tone
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        palette = current_palette()
        rect = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        radius = rect.height() / 2.0

        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        painter.setClipPath(clip)
        painter.fillRect(rect, palette.color("slate-field"))

        if self._ratio > 0.0:
            token = self._tone if self._tone in ("accent", "warning", "danger", "purple", "success") else "accent"
            fill_w = max(4.0, rect.width() * self._ratio)
            painter.fillRect(QRectF(0.0, 0.0, min(rect.width(), fill_w), rect.height()), palette.color(token))


class _StatMiniCard(QFrame):
    """One summary stat box inside Host overview."""

    def __init__(self, label: str, value: str = "0", detail: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostStatCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        col = QVBoxLayout(self)
        col.setContentsMargins(12, 10, 12, 10)
        col.setSpacing(2)
        self.title_label = WrappedLabel(label)
        self.title_label.setObjectName("hostStatLabel")
        self.value_label = ElidingLabel(value)
        self.value_label.setObjectName("hostStatValue")
        self.value_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail_label = WrappedLabel(detail)
        self.detail_label.setObjectName("hostStatDetail")
        col.addWidget(self.title_label)
        col.addWidget(self.value_label)
        col.addWidget(self.detail_label)

    def set_stat(self, value: str, detail: str) -> None:
        self.value_label.setText(value)
        self.value_label.setToolTip(value)
        self.detail_label.setText(detail)


class _StatGrid(QWidget):
    """4-across stat grid on wide layouts, 2x2 grid on narrow or scaled layouts."""

    def __init__(self, cards: Sequence[_StatMiniCard], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostStatGrid")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._cards = list(cards)
        self._columns = 0
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(8)
        self.reflow()

    def reflow(self) -> None:
        scale = current_ui_font_scale()
        threshold = 680 if scale <= 100 else (760 if scale <= 115 else 860)
        cols = 4 if self.width() >= threshold else 2
        if cols == self._columns:
            return
        while self._grid.count():
            self._grid.takeAt(0)
        for c in range(max(self._columns, cols)):
            self._grid.setColumnStretch(c, 0)
        self._columns = cols
        for idx, card in enumerate(self._cards):
            row, col = divmod(idx, cols)
            self._grid.addWidget(card, row, col)
        for c in range(cols):
            self._grid.setColumnStretch(c, 1)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.reflow()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._columns = 0
            self.reflow()


class _FolderSubcard(QFrame):
    """One host folder row inside ``folders_tile``."""

    def __init__(
        self,
        spec: StoredFolderSummary,
        *,
        on_open: Callable[[str, bool], None],
        on_copy: Callable[[str], None],
        on_clean_temp: Optional[Callable[[], None]] = None,
        on_clear_cache: Optional[Callable[[], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostModeSubcard")
        self.setProperty("folderKey", spec.key)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.folder_key = spec.key
        self._current_path = spec.path

        col = QVBoxLayout(self)
        col.setContentsMargins(12, 10, 12, 10)
        col.setSpacing(6)

        self.name_label = WrappedLabel(spec.label)
        self.name_label.setObjectName("hostSubcardTitle")
        self.count_label = WrappedLabel(spec.item_summary)
        self.count_label.setObjectName("hostSubcardMeta")
        self.size_label = QLabel(format_file_size(spec.bytes))
        self.size_label.setObjectName("hostSubcardSize")
        header = _AdaptiveRow(
            [(self.name_label, 0), (self.count_label, 1), (self.size_label, 0)],
            spacing=8,
        )
        col.addWidget(header)

        tone = "purple" if spec.cleanable else "accent"
        self.bar = _MiniUsageBar(tone=tone)
        col.addWidget(self.bar)

        self.desc_label = WrappedLabel(spec.description)
        self.desc_label.setObjectName("hostSubcardDescription")
        col.addWidget(self.desc_label)

        self.path_label = ElidingLabel(spec.path, mode=Qt.TextElideMode.ElideMiddle)
        self.path_label.setObjectName("hostFolderPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setToolTip(spec.path)
        col.addWidget(self.path_label)

        self.open_button = neutral_button(Button("Open folder"))
        self.open_button.setObjectName(f"hostOpenFolder_{spec.key}")
        self.open_button.clicked.connect(
            lambda _checked=False: on_open(self._current_path, self.folder_key == "database")
        )
        self.copy_button = neutral_button(Button("Copy path"))
        self.copy_button.setObjectName(f"hostCopyPath_{spec.key}")
        self.copy_button.clicked.connect(lambda _checked=False: on_copy(self._current_path))

        action_items: List[Optional[Tuple[QWidget, int]]] = [
            (self.open_button, 0),
            (self.copy_button, 0),
        ]
        self.clean_button: Optional[Button] = None
        if spec.key == "staging_exports" and on_clean_temp is not None:
            btn = neutral_button(Button("Clean temporary"))
            btn.setObjectName("hostCleanTempButton")
            btn.setEnabled(False)
            btn.clicked.connect(lambda _checked=False: on_clean_temp())
            self.clean_button = btn
            action_items.append((btn, 0))
        elif spec.key == "invite_cache" and on_clear_cache is not None:
            btn = neutral_button(Button("Clear cache"))
            btn.setObjectName("hostClearCacheButton")
            btn.setEnabled(False)
            btn.clicked.connect(lambda _checked=False: on_clear_cache())
            self.clean_button = btn
            action_items.append((btn, 0))
        action_items.append(None)

        self.actions_row = _AdaptiveRow(action_items, spacing=8)
        col.addWidget(self.actions_row)
        self.apply_summary(spec, busy=False)

    def apply_summary(self, spec: StoredFolderSummary, *, busy: bool = False) -> None:
        self._current_path = spec.path
        self.name_label.setText(spec.label)
        self.count_label.setText(spec.item_summary)
        self.size_label.setText(format_file_size(spec.bytes))
        self.desc_label.setText(spec.description)
        self.path_label.setText(spec.path)
        self.path_label.setToolTip(spec.path)
        self.bar.set_usage(spec.share_ratio)
        if self.clean_button is not None:
            has_cleanable = spec.bytes > 0 or spec.item_count > 0
            self.clean_button.setEnabled(has_cleanable and not busy)


def _format_client_breakdown(client: ClientStorageDetail) -> str:
    parts = []
    labels = (
        ("dictation", "Dictations"),
        ("meeting", "Meetings"),
        ("walkthrough", "Walkthroughs"),
    )
    for key, title in labels:
        usage = client.kinds.get(key)
        if usage is None:
            continue
        parts.append(f"{title}: {usage.count} ({format_file_size(usage.bytes)})")
    for key, usage in client.kinds.items():
        if key not in ("dictation", "meeting", "walkthrough") and (usage.count or usage.bytes):
            parts.append(f"{key.title()}: {usage.count} ({format_file_size(usage.bytes)})")
    if client.staging_uploads > 0 or client.staging_bytes > 0:
        up_word = "upload" if client.staging_uploads == 1 else "uploads"
        parts.append(
            f"Staged: {client.staging_uploads} {up_word} ({format_file_size(client.staging_bytes)})"
        )
    return " · ".join(parts) if parts else "No stored records"


def _client_paths_tooltip(client: ClientStorageDetail) -> str:
    lines = [f"Primary folder: {client.primary_folder}"]
    for key, usage in client.kinds.items():
        status = "" if usage.exists else " (not created yet)"
        lines.append(f"{key.title()}: {usage.folder}{status}")
        for extra in usage.extra_folders:
            lines.append(f"  + {extra}")
    if client.staging_uploads > 0:
        lines.append(f"Staging: {client.staging_folder}")
    return "\n".join(lines)


class _ClientSubcard(QFrame):
    """Per-client storage card inside ``clients_tile``."""

    def __init__(
        self,
        client: ClientStorageDetail,
        *,
        client_quota_bytes: int,
        on_open: Callable[[str], None],
        on_rename: Callable[[ClientStorageDetail], None],
        on_remove: Callable[[ClientStorageDetail], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostModeSubcard")
        self.setProperty("deviceId", client.device_id)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.client = client

        col = QVBoxLayout(self)
        col.setContentsMargins(12, 10, 12, 10)
        col.setSpacing(6)

        title_text = (
            f"{client.name} (paired as {client.paired_name})"
            if client.paired_name
            else client.name
        )
        self.name_label = WrappedLabel(title_text)
        self.name_label.setObjectName("hostSubcardTitle")

        status_text, status_prop = self._status_info(client)
        self.badge_label = QLabel(status_text)
        self.badge_label.setObjectName("hostClientBadge")
        set_style_property(self.badge_label, "status", status_prop)

        self.size_label = QLabel(format_file_size(client.total_bytes))
        self.size_label.setObjectName("hostSubcardSize")

        header = _AdaptiveRow(
            [(self.name_label, 1), (self.badge_label, 0), (self.size_label, 0)],
            spacing=8,
        )
        col.addWidget(header)

        ratio, tone, quota_note = self._bar_info(client, client_quota_bytes)
        self.bar = _MiniUsageBar(tone=tone)
        self.bar.set_usage(ratio, tone=tone)
        col.addWidget(self.bar)

        self.quota_label = WrappedLabel(quota_note)
        self.quota_label.setObjectName("hostSubcardMeta")
        col.addWidget(self.quota_label)

        self.breakdown_label = WrappedLabel(_format_client_breakdown(client))
        self.breakdown_label.setObjectName("hostClientBreakdown")
        col.addWidget(self.breakdown_label)

        self.path_label = ElidingLabel(client.primary_folder, mode=Qt.TextElideMode.ElideMiddle)
        self.path_label.setObjectName("hostFolderPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setToolTip(_client_paths_tooltip(client))
        col.addWidget(self.path_label)

        self.open_button = neutral_button(Button("Open folder"))
        self.open_button.setObjectName(f"hostClientOpen_{client.device_id}")
        self.open_button.clicked.connect(lambda _checked=False: on_open(self.client.primary_folder))

        self.rename_button = neutral_button(Button("Rename"))
        self.rename_button.setObjectName(f"hostClientRename_{client.device_id}")
        self.rename_button.clicked.connect(lambda _checked=False: on_rename(self.client))

        self.remove_button = DangerButton("Remove")
        self.remove_button.setObjectName(f"hostClientRemove_{client.device_id}")
        self.remove_button.set_base_minimum_size(88, 34)
        self.remove_button.clicked.connect(lambda _checked=False: on_remove(self.client))

        self.actions_row = _AdaptiveRow(
            [
                (self.open_button, 0),
                (self.rename_button, 0),
                (self.remove_button, 0),
                None,
            ],
            spacing=8,
        )
        col.addWidget(self.actions_row)

    @staticmethod
    def _status_info(client: ClientStorageDetail) -> Tuple[str, str]:
        if client.busy:
            return "Busy · active", "busy"
        if client.connected:
            extra = f" ({client.connections})" if client.connections > 1 else ""
            return f"Connected now{extra}", "connected"
        ago = _ago_text(client.last_seen)
        if ago:
            return f"Seen {ago}", "offline"
        paired = _paired_on(client.paired_at)
        via = " · Tailscale" if client.via == "tailscale" else ""
        if paired:
            return f"Paired {paired}{via}", "offline"
        return "Offline", "offline"

    @staticmethod
    def _bar_info(client: ClientStorageDetail, client_quota_bytes: int) -> Tuple[float, str, str]:
        if client.quota_ratio is not None and client_quota_bytes > 0:
            pct = round(client.quota_ratio * 100)
            tone = "danger" if client.quota_ratio >= 0.95 else ("warning" if client.quota_ratio >= 0.80 else "accent")
            note = f"{pct}% of {format_file_size(client_quota_bytes)} per-client limit"
            if len(client.record_owner_ids) > 1:
                note += f" · includes {len(client.record_owner_ids) - 1} recovered pairing(s)"
            return client.quota_ratio, tone, note
        pct = round(client.share_ratio * 100)
        note = (
            f"{pct}% of stored client data"
            if client.total_bytes > 0
            else "No files stored on this host yet"
        )
        if len(client.record_owner_ids) > 1:
            note += f" · includes {len(client.record_owner_ids) - 1} recovered pairing(s)"
        return client.share_ratio, "accent", note


class _OrphanSubcard(QFrame):
    """Unpaired record owner subcard with Recover and Delete actions."""

    def __init__(
        self,
        orphan: ClientStorageDetail,
        *,
        can_recover: bool,
        busy: bool,
        on_open: Callable[[str], None],
        on_recover: Callable[[ClientStorageDetail], None],
        on_delete: Callable[[ClientStorageDetail], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostModeSubcard")
        self.setProperty("orphanId", orphan.device_id)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.orphan = orphan

        col = QVBoxLayout(self)
        col.setContentsMargins(12, 10, 12, 10)
        col.setSpacing(6)

        self.name_label = WrappedLabel(f"{orphan.name} ({orphan.device_id[:8]})")
        self.name_label.setObjectName("hostSubcardTitle")
        self.badge_label = QLabel("Unpaired")
        self.badge_label.setObjectName("hostClientBadge")
        set_style_property(self.badge_label, "status", "orphan")
        self.size_label = QLabel(format_file_size(orphan.total_bytes))
        self.size_label.setObjectName("hostSubcardSize")

        header = _AdaptiveRow(
            [(self.name_label, 1), (self.badge_label, 0), (self.size_label, 0)],
            spacing=8,
        )
        col.addWidget(header)

        self.breakdown_label = WrappedLabel(_format_client_breakdown(orphan))
        self.breakdown_label.setObjectName("hostClientBreakdown")
        col.addWidget(self.breakdown_label)

        self.path_label = ElidingLabel(orphan.primary_folder, mode=Qt.TextElideMode.ElideMiddle)
        self.path_label.setObjectName("hostFolderPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setToolTip(_client_paths_tooltip(orphan))
        col.addWidget(self.path_label)

        self.open_button = neutral_button(Button("Open folder"))
        self.open_button.setObjectName(f"hostOrphanOpen_{orphan.device_id}")
        self.open_button.clicked.connect(lambda _checked=False: on_open(self.orphan.primary_folder))

        self.recover_button = neutral_button(Button("Recover to paired client…"))
        self.recover_button.setObjectName(f"hostOrphanRecover_{orphan.device_id}")
        self.recover_button.setEnabled(can_recover and not busy)
        self.recover_button.setToolTip(
            "Pair the computer first before recovering its records"
            if not can_recover
            else "Assign these stored records to one of your paired computers"
        )
        self.recover_button.clicked.connect(lambda _checked=False: on_recover(self.orphan))

        self.delete_button = DangerButton("Delete records")
        self.delete_button.setObjectName(f"hostOrphanDelete_{orphan.device_id}")
        self.delete_button.set_base_minimum_size(110, 34)
        self.delete_button.setEnabled(not busy)
        self.delete_button.clicked.connect(lambda _checked=False: on_delete(self.orphan))

        self.actions_row = _AdaptiveRow(
            [
                (self.open_button, 0),
                (self.recover_button, 0),
                (self.delete_button, 0),
                None,
            ],
            spacing=8,
        )
        col.addWidget(self.actions_row)


# ---- Main Settings Page ----


class HostModeSettingsPage(QWidget):
    """Settings → Models & storage → Host Mode page."""

    navigate_requested = pyqtSignal(str)
    open_host_dashboard_requested = pyqtSignal()
    open_host_stats_requested = pyqtSignal()
    host_mode_toggled = pyqtSignal(bool)
    state_refreshed = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostModeSettingsPage")
        self._service = None
        self._snapshot: Optional[HostStorageSnapshot] = None
        self._syncing_controls = False
        self._action_busy = False
        self._req_seq = 0
        self._pending_snapshots = 0

        relay = _host_mode_relay()
        relay.service_event.connect(self._on_service_event)
        relay.snapshot_ready.connect(self._on_snapshot_ready)
        relay.action_finished.connect(self._on_action_finished)

        self._token = token = next(_page_tokens)
        service_event = relay.service_event
        self._service_listener = lambda kind: service_event.emit(token, kind)

        self.run_in_background: Callable[[Callable[[], None]], None] = (
            lambda work: threading.Thread(
                target=work, name="settings-host-mode", daemon=True
            ).start()
        )

        self._coalesce_timer = QTimer(self)
        self._coalesce_timer.setSingleShot(True)
        self._coalesce_timer.setInterval(COALESCE_MS)
        self._coalesce_timer.timeout.connect(self.refresh)

        self._build_ui()
        self._sync_controls_from_settings()

    # ---- Construction ----

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        # 1. Host Overview Tile
        self.overview_tile = InfoTile(
            "Host overview",
            "Live sharing status, network addresses, active capabilities, and storage summary.",
            design_icon("server-blue.svg"),
        )
        self.overview_tile.setProperty("tileId", "hostOverviewTile")
        self.overview_tile.set_body_indented(False)

        status_row_widget = QWidget()
        status_row_widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_row = QHBoxLayout(status_row_widget)
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        self.status_dot = StatusDot(diameter=10)
        self.status_dot.set_status(EngineStatus.UNKNOWN)
        status_row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignTop)
        self.sharing_status_label = WrappedLabel("Sharing is off")
        self.sharing_status_label.setObjectName("hostOverviewStatus")
        status_row.addWidget(self.sharing_status_label, 1)
        self.overview_tile.add_body(status_row_widget)

        self.address_label = WrappedLabel(
            "Turn on sharing to let paired computers use this computer's speech engine and storage."
        )
        self.address_label.setObjectName("hostOverviewMeta")
        self.address_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.overview_tile.add_body(self.address_label)

        self.capabilities_label = WrappedLabel("")
        self.capabilities_label.setObjectName("hostCapabilitiesSummary")
        self.overview_tile.add_body(self.capabilities_label)

        self.paired_stat = _StatMiniCard("Paired clients", "0", "none connected")
        self.records_stat = _StatMiniCard("Stored records", "0", "across paired clients")
        self.client_storage_stat = _StatMiniCard("Client storage", "0 B", "no host limit set")
        self.free_disk_stat = _StatMiniCard("Usable free disk", "—", "after 1 GB reserve")
        self.stat_grid = _StatGrid(
            (
                self.paired_stat,
                self.records_stat,
                self.client_storage_stat,
                self.free_disk_stat,
            )
        )
        self.overview_tile.add_body(self.stat_grid)

        primary_frame = QFrame()
        primary_frame.setObjectName("hostModeSubcard")
        primary_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        primary_col = QVBoxLayout(primary_frame)
        primary_col.setContentsMargins(12, 10, 12, 10)
        primary_col.setSpacing(6)
        primary_text_box = QWidget()
        primary_text_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        pt_col = QVBoxLayout(primary_text_box)
        pt_col.setContentsMargins(0, 0, 0, 0)
        pt_col.setSpacing(2)
        pt_title = WrappedLabel("Primarily use this computer as a host")
        pt_title.setObjectName("hostSubcardTitle")
        pt_desc = WrappedLabel(
            "Launch directly into the Host dashboard instead of recording tabs, "
            "and open Stats on the Host tab by default."
        )
        pt_desc.setObjectName("hostSubcardDescription")
        pt_col.addWidget(pt_title)
        pt_col.addWidget(pt_desc)
        self.primary_host_switch = SettingsSwitch()
        self.primary_host_switch.setObjectName("hostPrimaryModeSwitch")
        self.primary_host_switch.setAccessibleName("Primarily use this computer as a host")
        self.primary_host_switch.toggled.connect(self._on_primary_host_toggled)
        primary_col.addWidget(
            _AdaptiveRow([(primary_text_box, 1), (self.primary_host_switch, 0)], spacing=12)
        )
        self.overview_tile.add_body(primary_frame)

        self.share_toggle_button = compact_primary_button(PrimaryButton("Start sharing"))
        self.share_toggle_button.setObjectName("hostShareToggleButton")
        self.share_toggle_button.clicked.connect(self._toggle_sharing)

        self.open_dashboard_button = neutral_button(Button("Host dashboard"))
        self.open_dashboard_button.setObjectName("hostOpenDashboardButton")
        self.open_dashboard_button.setToolTip("Open the Host Mode dashboard in the main window")
        self.open_dashboard_button.clicked.connect(self.open_host_dashboard_requested.emit)

        self.host_stats_button = neutral_button(Button("Host stats…"))
        self.host_stats_button.setObjectName("hostOpenStatsButton")
        self.host_stats_button.setToolTip("Open detailed Host stats with charts, clients, and history")
        self.host_stats_button.clicked.connect(self.open_host_stats_requested.emit)

        self.all_sharing_button = neutral_button(Button("Sharing && AI…"))
        self.all_sharing_button.setObjectName("hostAllSharingButton")
        self.all_sharing_button.setToolTip("Open Remote engine sharing and AI host settings")
        self.all_sharing_button.clicked.connect(lambda: self.navigate_requested.emit(REMOTE_ENGINE))

        self.refresh_button = neutral_button(Button("Refresh"))
        self.refresh_button.setObjectName("hostRefreshButton")
        self.refresh_button.clicked.connect(self.refresh)

        self.overview_actions_row = _AdaptiveRow(
            [
                (self.share_toggle_button, 0),
                (self.open_dashboard_button, 0),
                (self.host_stats_button, 0),
                (self.all_sharing_button, 0),
                (self.refresh_button, 0),
                None,
            ],
            spacing=8,
        )
        self.overview_tile.add_body(self.overview_actions_row)

        self.action_status_label = WrappedLabel("")
        self.action_status_label.setObjectName("hostActionStatus")
        self.action_status_label.hide()
        self.overview_tile.add_body(self.action_status_label)
        outer.addWidget(self.overview_tile)

        # 2. Disk Fullness & Storage Limits Tile
        self.storage_tile = InfoTile(
            "Disk fullness & storage limits",
            "How much disk space client records, host files, and temporary staging use, plus optional quotas.",
            design_icon("box-blue.svg"),
        )
        self.storage_tile.setProperty("tileId", "hostStorageTile")
        self.storage_tile.set_body_indented(False)

        self.capacity_bar = HostCapacityBar()
        self.storage_tile.add_body(self.capacity_bar)

        self.capacity_legend_label = WrappedLabel("Inspecting disk capacity…")
        self.capacity_legend_label.setObjectName("hostCapacityLegend")
        self.storage_tile.add_body(self.capacity_legend_label)

        self.low_space_warning_label = WrappedLabel("")
        self.low_space_warning_label.setObjectName("hostLowSpaceWarning")
        self.low_space_warning_label.hide()
        self.storage_tile.add_body(self.low_space_warning_label)

        self.quota_bar_box = QWidget()
        self.quota_bar_box.setObjectName("hostQuotaBarBox")
        self.quota_bar_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        quota_box_layout = QVBoxLayout(self.quota_bar_box)
        quota_box_layout.setContentsMargins(0, 2, 0, 2)
        quota_box_layout.setSpacing(4)
        self.quota_bar_label = WrappedLabel("")
        self.quota_bar_label.setObjectName("hostQuotaLabel")
        self.quota_bar = _MiniUsageBar(tone="accent")
        self.quota_bar.setObjectName("hostQuotaBar")
        quota_box_layout.addWidget(self.quota_bar_label)
        quota_box_layout.addWidget(self.quota_bar)
        self.quota_bar_box.hide()
        self.storage_tile.add_body(self.quota_bar_box)

        # Inline control subcard inside storage_tile
        controls_frame = QFrame()
        controls_frame.setObjectName("hostModeSubcard")
        controls_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        controls_col = QVBoxLayout(controls_frame)
        controls_col.setContentsMargins(12, 10, 12, 10)
        controls_col.setSpacing(10)

        keep_text_box = QWidget()
        keep_text_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        keep_text_col = QVBoxLayout(keep_text_box)
        keep_text_col.setContentsMargins(0, 0, 0, 0)
        keep_text_col.setSpacing(2)
        keep_title = WrappedLabel("Keep records for paired computers")
        keep_title.setObjectName("hostSubcardTitle")
        keep_desc = WrappedLabel(
            "Allow paired computers to store dictations, meetings, and walkthroughs on this host."
        )
        keep_desc.setObjectName("hostSubcardDescription")
        keep_text_col.addWidget(keep_title)
        keep_text_col.addWidget(keep_desc)
        self.keep_records_switch = SettingsSwitch()
        self.keep_records_switch.setObjectName("hostKeepRecordsSwitch")
        self.keep_records_switch.setAccessibleName("Keep records for paired computers")
        self.keep_records_switch.toggled.connect(self._on_keep_records_toggled)
        controls_col.addWidget(
            _AdaptiveRow([(keep_text_box, 1), (self.keep_records_switch, 0)], spacing=12)
        )

        total_quota_text = QWidget()
        total_quota_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        tq_col = QVBoxLayout(total_quota_text)
        tq_col.setContentsMargins(0, 0, 0, 0)
        tq_col.setSpacing(2)
        tq_title = WrappedLabel("Total client storage limit")
        tq_title.setObjectName("hostSubcardTitle")
        tq_desc = WrappedLabel(
            "Cap total disk space across all paired clients combined (0 = Unlimited)."
        )
        tq_desc.setObjectName("hostSubcardDescription")
        tq_col.addWidget(tq_title)
        tq_col.addWidget(tq_desc)
        self.max_storage_spin = NoWheelSpinBox()
        self.max_storage_spin.setObjectName("hostMaxStorageSpin")
        self.max_storage_spin.setAccessibleName("Total client storage limit")
        self.max_storage_spin.setRange(0, 100_000)
        self.max_storage_spin.setSpecialValueText("Unlimited")
        self.max_storage_spin.setSuffix(" GB")
        self.max_storage_spin.setMinimumHeight(36)
        self.max_storage_spin.setMinimumWidth(136)
        self.max_storage_spin.setMaximumWidth(176)
        self.max_storage_spin.valueChanged.connect(self._on_max_storage_changed)
        controls_col.addWidget(
            _AdaptiveRow([(total_quota_text, 1), (self.max_storage_spin, 0)], spacing=12)
        )

        client_quota_text = QWidget()
        client_quota_text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        cq_col = QVBoxLayout(client_quota_text)
        cq_col.setContentsMargins(0, 0, 0, 0)
        cq_col.setSpacing(2)
        cq_title = WrappedLabel("Per-client storage limit")
        cq_title.setObjectName("hostSubcardTitle")
        cq_desc = WrappedLabel(
            "Cap disk space any single paired computer may store on this host (0 = Unlimited)."
        )
        cq_desc.setObjectName("hostSubcardDescription")
        cq_col.addWidget(cq_title)
        cq_col.addWidget(cq_desc)
        self.max_client_storage_spin = NoWheelSpinBox()
        self.max_client_storage_spin.setObjectName("hostMaxClientStorageSpin")
        self.max_client_storage_spin.setAccessibleName("Per-client storage limit")
        self.max_client_storage_spin.setRange(0, 100_000)
        self.max_client_storage_spin.setSpecialValueText("Unlimited")
        self.max_client_storage_spin.setSuffix(" GB")
        self.max_client_storage_spin.setMinimumHeight(36)
        self.max_client_storage_spin.setMinimumWidth(136)
        self.max_client_storage_spin.setMaximumWidth(176)
        self.max_client_storage_spin.valueChanged.connect(self._on_max_client_storage_changed)
        controls_col.addWidget(
            _AdaptiveRow([(client_quota_text, 1), (self.max_client_storage_spin, 0)], spacing=12)
        )

        self.storage_tile.add_body(controls_frame)
        outer.addWidget(self.storage_tile)

        # 3. Folders Stored on This Host Tile
        self.folders_tile = InfoTile(
            "Folders stored on this host",
            "Where client audio, meetings, walkthroughs, temporary uploads, and cached installers live on disk.",
            design_icon("file-music-blue.svg"),
        )
        self.folders_tile.setProperty("tileId", "hostFoldersTile")
        self.folders_tile.set_body_indented(False)

        self.folders_list = QWidget()
        self.folders_list.setObjectName("hostFoldersList")
        self.folders_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._folders_layout = QVBoxLayout(self.folders_list)
        self._folders_layout.setContentsMargins(0, 0, 0, 0)
        self._folders_layout.setSpacing(8)

        self.folder_rows: Dict[str, _FolderSubcard] = {}
        self.clean_temp_button: Optional[Button] = None
        self.clear_cache_button: Optional[Button] = None
        for spec in _default_folder_specs():
            row = _FolderSubcard(
                spec,
                on_open=self._open_local_folder,
                on_copy=self._copy_to_clipboard,
                on_clean_temp=self._clean_temporary_files if spec.key == "staging_exports" else None,
                on_clear_cache=self._clear_invite_cache if spec.key == "invite_cache" else None,
            )
            self.folder_rows[spec.key] = row
            self._folders_layout.addWidget(row)
            if spec.key == "staging_exports":
                self.clean_temp_button = row.clean_button
            elif spec.key == "invite_cache":
                self.clear_cache_button = row.clean_button

        self.folders_tile.add_body(self.folders_list)
        outer.addWidget(self.folders_tile)

        # 4. Paired Clients & Per-Client Storage Tile
        self.clients_tile = InfoTile(
            "Paired clients & per-client storage",
            "Connected status, stored records by type, folder locations, and quotas for each computer.",
            design_icon("users-amber.svg"),
        )
        self.clients_tile.setProperty("tileId", "hostClientsTile")
        self.clients_tile.set_body_indented(False)

        self.clients_empty_box = QFrame()
        self.clients_empty_box.setObjectName("hostModeSubcard")
        self.clients_empty_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        empty_col = QVBoxLayout(self.clients_empty_box)
        empty_col.setContentsMargins(12, 10, 12, 10)
        empty_col.setSpacing(8)
        self.clients_empty_label = WrappedLabel(
            "No computers are paired with this host yet. Share this computer's engine and pair a client to see its folders and usage here."
        )
        self.clients_empty_label.setObjectName("hostSubcardDescription")
        empty_col.addWidget(self.clients_empty_label)
        self.pair_client_button = neutral_button(Button("Pair or invite a client…"))
        self.pair_client_button.setObjectName("hostPairClientButton")
        self.pair_client_button.clicked.connect(lambda: self.navigate_requested.emit(REMOTE_ENGINE))
        empty_col.addWidget(_AdaptiveRow([(self.pair_client_button, 0), None], spacing=8))
        self.clients_tile.add_body(self.clients_empty_box)

        self.clients_list = QWidget()
        self.clients_list.setObjectName("hostClientsList")
        self.clients_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._clients_layout = QVBoxLayout(self.clients_list)
        self._clients_layout.setContentsMargins(0, 0, 0, 0)
        self._clients_layout.setSpacing(8)
        self.clients_list.hide()
        self.clients_tile.add_body(self.clients_list)
        self.client_cards: Dict[str, _ClientSubcard] = {}

        self.orphaned_box = QWidget()
        self.orphaned_box.setObjectName("hostOrphanedBox")
        self.orphaned_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        orph_col = QVBoxLayout(self.orphaned_box)
        orph_col.setContentsMargins(0, 6, 0, 0)
        orph_col.setSpacing(6)
        self.orphaned_heading = WrappedLabel("Unpaired computers with records still stored on this host")
        self.orphaned_heading.setObjectName("hostOrphanHeading")
        self.orphaned_caption = WrappedLabel(
            "These records were kept when their computer was unpaired. Reassign them to a paired client or delete them permanently."
        )
        self.orphaned_caption.setObjectName("hostSubcardDescription")
        orph_col.addWidget(self.orphaned_heading)
        orph_col.addWidget(self.orphaned_caption)

        self.orphaned_list = QWidget()
        self.orphaned_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._orphaned_layout = QVBoxLayout(self.orphaned_list)
        self._orphaned_layout.setContentsMargins(0, 0, 0, 0)
        self._orphaned_layout.setSpacing(8)
        orph_col.addWidget(self.orphaned_list)
        self.orphaned_box.hide()
        self.clients_tile.add_body(self.orphaned_box)
        self.orphan_cards: Dict[str, _OrphanSubcard] = {}

        outer.addWidget(self.clients_tile)

    # ---- Binding & Refresh Lifecycle ----

    def bind(self, service) -> None:
        if service is not self._service:
            if self._service is not None:
                try:
                    self._service.remove_listener(self._service_listener)
                except Exception:
                    pass
            self._service = service
            self._snapshot = None
            if service is not None:
                service.add_listener(self._service_listener)
                listener = self._service_listener
                self.destroyed.connect(lambda _obj=None, svc=service: svc.remove_listener(listener))
        self._sync_controls_from_settings()
        if service is not None and self.isVisible():
            self.refresh()

    def on_shown(self) -> None:
        self._sync_controls_from_settings()
        self.refresh()

    @property
    def snapshot(self) -> Optional[HostStorageSnapshot]:
        return self._snapshot

    def wait_for_idle(self, timeout: float = 3.0) -> bool:
        """Pump Qt events until pending background snapshots/actions complete."""
        app = QApplication.instance()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if self._pending_snapshots <= 0 and not self._action_busy:
                return True
            time.sleep(0.01)
        if app is not None:
            app.processEvents()
        return self._pending_snapshots <= 0 and not self._action_busy

    def refresh_now(self) -> Optional[HostStorageSnapshot]:
        """Compute and apply a snapshot synchronously on the current thread."""
        self._sync_controls_from_settings()
        service = self._service
        if service is None:
            return None
        snap = service.host_storage_snapshot()
        self._apply_snapshot(snap)
        self.state_refreshed.emit()
        return snap

    def refresh(self) -> None:
        """Request a background snapshot refresh without blocking the UI thread."""
        self._sync_controls_from_settings()
        service = self._service
        client_only = remote_invite.is_client_only_edition()
        self.share_toggle_button.setEnabled(service is not None and not client_only and not self._action_busy)
        self.open_dashboard_button.setEnabled(not client_only)
        if client_only:
            self.status_dot.set_status(EngineStatus.UNKNOWN)
            self.sharing_status_label.setText("Client-Only edition")
            self.address_label.setText(
                "Host sharing and client storage are available in the full OpenWhisper desktop app."
            )
            return
        if service is None:
            self.status_dot.set_status(EngineStatus.UNKNOWN)
            self.sharing_status_label.setText("Host service unavailable")
            return

        self._req_seq += 1
        seq = self._req_seq
        token = self._token
        ready_signal = _host_mode_relay().snapshot_ready
        self._pending_snapshots += 1

        def work() -> None:
            try:
                result: object = service.host_storage_snapshot()
            except Exception as exc:
                logger.warning("Host storage snapshot failed", exc_info=True)
                result = exc
            ready_signal.emit(token, seq, result)

        self.run_in_background(work)

    # ---- Relay Slots ----

    def _on_service_event(self, token: int, kind: str) -> None:
        if token != self._token or kind == "activity":
            return
        self.state_refreshed.emit()
        if self.isVisible() or self._snapshot is not None:
            self._coalesce_timer.start()

    def _on_snapshot_ready(self, token: int, seq: int, payload: object) -> None:
        if token != self._token:
            return
        self._pending_snapshots = max(0, self._pending_snapshots - 1)
        if seq != self._req_seq:
            return
        if isinstance(payload, Exception):
            self._show_action_status(f"Could not inspect host storage: {payload}")
            return
        if isinstance(payload, HostStorageSnapshot):
            self._apply_snapshot(payload)
            self.state_refreshed.emit()

    def _on_action_finished(self, token: int, message: str) -> None:
        if token != self._token:
            return
        self._action_busy = False
        if message:
            self._show_action_status(message)
        self.refresh()

    # ---- Rendering Snapshot ----

    def _sync_controls_from_settings(self) -> None:
        self._syncing_controls = True
        try:
            if self._service is not None:
                state = self._service.host_state()
                keep = bool(state.get("keep_records"))
                max_total = int(state.get("max_storage_gb") or 0)
                max_client = int(state.get("max_client_storage_gb") or 0)
            else:
                keep = remote_settings.host_keeps_records()
                max_total = remote_settings.host_max_storage_gb()
                max_client = remote_settings.host_max_client_storage_gb()
            self.keep_records_switch.setChecked(keep)
            if self.max_storage_spin.value() != max_total:
                self.max_storage_spin.setValue(max_total)
            if self.max_client_storage_spin.value() != max_client:
                self.max_client_storage_spin.setValue(max_client)
            try:
                from services.settings import SettingsKey, settings_manager

                host_mode = bool(SettingsKey.HOST_MODE.read(settings_manager.load_all_settings()))
            except Exception:
                host_mode = False
            self.primary_host_switch.setChecked(host_mode)
        finally:
            self._syncing_controls = False

    def sync_host_mode(self, enabled: bool) -> None:
        """Keep the primary-host toggle in sync when changed outside Settings."""
        self._syncing_controls = True
        try:
            self.primary_host_switch.setChecked(bool(enabled))
        finally:
            self._syncing_controls = False

    def _apply_snapshot(self, snap: HostStorageSnapshot) -> None:
        self._snapshot = snap
        self._sync_controls_from_settings()

        # 1. Overview card
        client_only = remote_invite.is_client_only_edition()
        if snap.sharing_error:
            self.status_dot.set_status(EngineStatus.ATTENTION)
            self.sharing_status_label.setText(f"Sharing error — {snap.sharing_error}")
        elif snap.sharing_running:
            self.status_dot.set_status(
                EngineStatus.READY if snap.engine_available else EngineStatus.ATTENTION
            )
            eng = snap.engine_label or "speech engine"
            dev_note = f" ({snap.engine_device})" if snap.engine_device else ""
            self.sharing_status_label.setText(f"Sharing {eng}{dev_note} on {snap.host_name or 'this computer'}")
        elif snap.sharing_enabled:
            self.status_dot.set_status(EngineStatus.ATTENTION)
            self.sharing_status_label.setText("Starting host sharing…")
        else:
            self.status_dot.set_status(EngineStatus.UNKNOWN)
            eng = snap.engine_label
            self.sharing_status_label.setText(
                f"Sharing is off · Ready to serve {eng}" if eng else "Sharing is off"
            )

        meta_parts = []
        if snap.sharing_running and snap.address:
            meta_parts.append(f"LAN: {protocol.format_address(snap.address, snap.port)}")
        elif snap.port:
            meta_parts.append(f"Port {snap.port}")
        if snap.tailscale_address:
            ts_host = f"{snap.tailscale_name} ({snap.tailscale_address})" if snap.tailscale_name else snap.tailscale_address
            meta_parts.append(f"Tailscale: {ts_host}:{snap.port}")
        if snap.fingerprint:
            meta_parts.append(f"Identity: {protocol.short_fingerprint(snap.fingerprint)}")
        self.address_label.setText(" · ".join(meta_parts) if meta_parts else "Not listening on the network")

        caps = snap.capabilities
        ai_enabled_count = sum(
            1
            for k in ("text_cleanup", "fast_judgments", "walkthrough_writeup", "meeting_ai", "agent_ask")
            if caps.get(k)
        )
        cap_parts = [
            f"Record storage {'On' if caps.get('keep_records') else 'Off'}",
            f"Model downloads {'On' if caps.get('model_management') else 'Off'}",
            f"Shared AI ({ai_enabled_count} enabled)" if ai_enabled_count else "Shared AI Off",
            f"MCP control {'On' if caps.get('manage_mcp') else 'Off'}",
            f"Invite link {'Active' if caps.get('invite_active') else 'Off'}",
        ]
        self.capabilities_label.setText("Capabilities: " + " · ".join(cap_parts))

        self.share_toggle_button.setText(
            "Stop sharing" if (snap.sharing_running or snap.sharing_enabled) else "Start sharing"
        )
        self.share_toggle_button.setEnabled(
            self._service is not None and not client_only and not self._action_busy
        )

        # Stat cards
        conn_detail = (
            f"{snap.connected_count} connected now"
            if snap.connected_count
            else "none connected"
        )
        if snap.busy_count:
            conn_detail += f" · {snap.busy_count} busy"
        self.paired_stat.set_stat(str(snap.paired_count), conn_detail)

        rec_detail = (
            f"{snap.orphaned_count} unpaired owner{'s' if snap.orphaned_count != 1 else ''}"
            if snap.orphaned_count
            else "across paired clients"
        )
        self.records_stat.set_stat(f"{snap.total_client_records:,}", rec_detail)

        disk = snap.disk
        client_footprint = disk.client_records_bytes + disk.staging_bytes
        storage_detail = (
            f"of {format_file_size(disk.host_quota_bytes)} limit"
            if disk.host_quota_bytes > 0
            else "no host limit set"
        )
        self.client_storage_stat.set_stat(format_file_size(client_footprint), storage_detail)

        if disk.total_bytes > 0:
            pct_used = round(disk.disk_fullness_ratio * 100)
            reserve_label = format_file_size(disk.reserve_bytes)
            self.free_disk_stat.set_stat(
                format_file_size(disk.usable_free_bytes),
                f"{pct_used}% disk used · {reserve_label} reserve",
            )
        else:
            self.free_disk_stat.set_stat("—", "disk capacity unavailable")

        # 2. Disk fullness & quotas card
        self.capacity_bar.set_disk_info(disk)
        temp_total = disk.staging_bytes + disk.exports_bytes + disk.invite_cache_bytes
        if disk.total_bytes > 0:
            pct_used = round(disk.disk_fullness_ratio * 100)
            vol = disk.volume_path or "Disk"
            self.capacity_legend_label.setText(
                f"Volume {vol}: {format_file_size(disk.used_bytes)} of {format_file_size(disk.total_bytes)} used ({pct_used}%) · "
                f"Client records {format_file_size(disk.client_records_bytes)} · "
                f"Host local data {format_file_size(disk.host_own_bytes)} · "
                f"Temp & cache {format_file_size(temp_total)} · "
                f"Usable free {format_file_size(disk.usable_free_bytes)}"
            )
        else:
            self.capacity_legend_label.setText(
                f"Client records {format_file_size(disk.client_records_bytes)} · "
                f"Temp & cache {format_file_size(temp_total)}"
            )

        if disk.low_space_warning:
            self.low_space_warning_label.setText(
                f"Low disk space: only {format_file_size(disk.usable_free_bytes)} usable free space remains "
                f"after the {format_file_size(FREE_SPACE_MARGIN)} upload safety reserve. Clean temporary files "
                "or set a client storage limit below."
            )
            self.low_space_warning_label.show()
        else:
            self.low_space_warning_label.hide()

        if disk.host_quota_bytes > 0 and disk.host_quota_ratio is not None:
            q_pct = round(disk.host_quota_ratio * 100)
            q_tone = (
                "danger"
                if disk.host_quota_ratio >= 0.95
                else ("warning" if disk.host_quota_ratio >= 0.80 else "accent")
            )
            self.quota_bar_label.setText(
                f"Client storage limit: {format_file_size(client_footprint)} of "
                f"{format_file_size(disk.host_quota_bytes)} ({q_pct}% full)"
            )
            self.quota_bar.set_usage(disk.host_quota_ratio, tone=q_tone)
            self.quota_bar_box.show()
        else:
            self.quota_bar_box.hide()

        # 3. Folders card
        for folder_spec in snap.folders:
            row = self.folder_rows.get(folder_spec.key)
            if row is not None:
                row.apply_summary(folder_spec, busy=self._action_busy)

        # 4. Paired & orphaned clients card
        self._rebuild_clients_list(snap)

    def _rebuild_clients_list(self, snap: HostStorageSnapshot) -> None:
        while self._clients_layout.count():
            item = self._clients_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self.client_cards.clear()

        if not snap.clients:
            self.clients_empty_box.show()
            self.clients_list.hide()
        else:
            self.clients_empty_box.hide()
            for client in snap.clients:
                card = _ClientSubcard(
                    client,
                    client_quota_bytes=snap.disk.client_quota_bytes,
                    on_open=lambda path: self._open_local_folder(path, False),
                    on_rename=self._rename_client,
                    on_remove=self._remove_client,
                )
                self.client_cards[client.device_id] = card
                self._clients_layout.addWidget(card)
            self.clients_list.show()

        while self._orphaned_layout.count():
            item = self._orphaned_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self.orphan_cards.clear()

        if not snap.orphaned_clients:
            self.orphaned_box.hide()
        else:
            can_recover = snap.paired_count > 0
            for orphan in snap.orphaned_clients:
                card = _OrphanSubcard(
                    orphan,
                    can_recover=can_recover,
                    busy=self._action_busy,
                    on_open=lambda path: self._open_local_folder(path, False),
                    on_recover=self._recover_orphan_records,
                    on_delete=self._delete_orphan_records,
                )
                self.orphan_cards[orphan.device_id] = card
                self._orphaned_layout.addWidget(card)
            self.orphaned_box.show()

    # ---- User Actions ----

    def _show_action_status(self, message: str) -> None:
        self.action_status_label.setText(message)
        self.action_status_label.setVisible(bool(message))

    def _open_local_folder(self, raw_path: str, is_file: bool = False) -> None:
        target = os.path.abspath(raw_path)
        if is_file:
            target = os.path.dirname(target)
        while target and not os.path.isdir(target):
            parent = os.path.dirname(target)
            if parent == target:
                break
            target = parent
        if target and os.path.isdir(target):
            QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _copy_to_clipboard(self, text: str) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
            self._show_action_status(f"Copied path: {text}")

    def _toggle_sharing(self) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        state = service.host_state()
        target_enabled = not bool(state.get("running") or state.get("enabled"))
        self._action_busy = True
        self.share_toggle_button.setEnabled(False)
        self._show_action_status(
            "Starting host sharing…" if target_enabled else "Stopping host sharing…"
        )
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                service.set_host_enabled(target_enabled)
                after = service.host_state()
                if after.get("error"):
                    msg = str(after["error"])
                elif target_enabled:
                    msg = "Host sharing is now running."
                else:
                    msg = "Host sharing stopped."
            except Exception as exc:
                logger.exception("Could not toggle host sharing")
                msg = f"Could not change sharing: {exc}"
            done.emit(token, msg)

        self.run_in_background(work)

    def _on_primary_host_toggled(self, checked: bool) -> None:
        if self._syncing_controls:
            return
        if self.receivers(self.host_mode_toggled) > 0:
            self.host_mode_toggled.emit(bool(checked))
        else:
            try:
                from services.settings import SettingsKey, settings_manager

                settings_manager.save_setting(SettingsKey.HOST_MODE, bool(checked))
            except Exception:
                logger.warning("Could not save host mode preference", exc_info=True)
        self.state_refreshed.emit()

    def _on_keep_records_toggled(self, checked: bool) -> None:
        if self._syncing_controls or self._service is None:
            return
        self._service.set_keep_records(bool(checked))
        self.state_refreshed.emit()
        self._coalesce_timer.start()

    def _on_max_storage_changed(self, value: int) -> None:
        if self._syncing_controls:
            return
        if self._service is not None:
            self._service.set_host_max_storage_gb(int(value))
        else:
            from services.settings import SettingsKey, settings_manager

            settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_STORAGE_GB, max(0, int(value)))
        self.state_refreshed.emit()
        self._coalesce_timer.start()

    def _on_max_client_storage_changed(self, value: int) -> None:
        if self._syncing_controls:
            return
        if self._service is not None:
            self._service.set_host_max_client_storage_gb(int(value))
        else:
            from services.settings import SettingsKey, settings_manager

            settings_manager.save_setting(
                SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB, max(0, int(value))
            )
        self.state_refreshed.emit()
        self._coalesce_timer.start()

    def _clean_temporary_files(self) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        self._action_busy = True
        if self.clean_temp_button is not None:
            self.clean_temp_button.setEnabled(False)
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                res = service.clean_host_temporary_files()
                dirs = int(res.get("removed_dirs") or 0)
                freed = int(res.get("freed_bytes") or 0)
                msg = (
                    f"Cleaned {dirs} temporary folder{'s' if dirs != 1 else ''} "
                    f"({format_file_size(freed)} freed)."
                    if dirs
                    else "No temporary staging or export folders needed cleanup."
                )
            except Exception as exc:
                logger.warning("Temporary cleanup failed", exc_info=True)
                msg = f"Could not clean temporary files: {exc}"
            done.emit(token, msg)

        self.run_in_background(work)

    def _clear_invite_cache(self) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        self._action_busy = True
        if self.clear_cache_button is not None:
            self.clear_cache_button.setEnabled(False)
        cache_row = self.folder_rows.get("invite_cache")
        cache_path = cache_row._current_path if cache_row is not None else None
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                res = service.clear_invite_cache(cache_dir=cache_path)
                removed = int(res.get("removed_files") or 0)
                freed = int(res.get("freed_bytes") or 0)
                msg = (
                    f"Cleared {removed} cached file{'s' if removed != 1 else ''} "
                    f"({format_file_size(freed)} freed)."
                    if removed
                    else "Installer cache was already empty."
                )
            except Exception as exc:
                logger.warning("Invite cache clear failed", exc_info=True)
                msg = f"Could not clear installer cache: {exc}"
            done.emit(token, msg)

        self.run_in_background(work)

    def _rename_client(self, client: ClientStorageDetail) -> None:
        service = self._service
        if service is None:
            return
        own = client.paired_name or client.name
        chosen = _ask_name(
            self.window(),
            "Rename paired computer",
            f"The name this computer shows for it here, on the Host Mode dashboard, and in "
            f"History. Leave empty to go back to {own}.",
            client.name,
            own,
        )
        if chosen is None:
            return
        try:
            service.rename_device(client.device_id, chosen)
        except Exception as exc:
            logger.warning("Could not rename paired computer", exc_info=True)
            show_warning_dialog(self.window(), "Could not rename computer", exc)
            return
        self.refresh()

    def _remove_client(self, client: ClientStorageDetail) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        stored_map = {
            kind: {"count": u.count, "bytes": u.bytes}
            for kind, u in client.kinds.items()
        }
        phrase = _stored_phrase(stored_map)
        delete_records = False
        if phrase:
            box = QMessageBox(self.window())
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Remove paired computer")
            box.setText(f"{client.name} keeps {phrase} here.")
            box.setInformativeText(
                "Keep them on this host (available for recovery later), or delete them permanently?"
            )
            keep_btn = box.addButton("Keep its records", QMessageBox.ButtonRole.AcceptRole)
            del_btn = box.addButton("Delete its records", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(keep_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked not in (keep_btn, del_btn):
                return
            delete_records = clicked is del_btn
        else:
            answer = QMessageBox.question(
                self.window(),
                "Remove paired computer",
                f"Disconnect and unpair {client.name} from this host?",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            service.remove_device(client.device_id, delete_records=delete_records)
        except Exception as exc:
            logger.warning("Could not remove paired computer", exc_info=True)
            show_warning_dialog(self.window(), "Could not remove computer", exc)
            return
        self._show_action_status(f"Removed {client.name}.")
        self.refresh()

    def _recover_orphan_records(self, orphan: ClientStorageDetail) -> None:
        service = self._service
        snap = self._snapshot
        if service is None or snap is None or not snap.clients or self._action_busy:
            return
        dialog = QDialog(self.window())
        dialog.setObjectName("hostOrphanRecoveryDialog")
        dialog.setWindowTitle("Recover stored records")
        dialog.setMinimumWidth(340)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)
        layout.addWidget(
            WrappedLabel(
                f"Assign {orphan.name} ({orphan.device_id[:8]})'s stored records "
                f"({format_file_size(orphan.total_bytes)}) to one of your paired computers:"
            )
        )
        combo = ElidingComboBox()
        combo.setObjectName("hostOrphanTargetCombo")
        for c in snap.clients:
            combo.addItem(f"{c.name} · {c.device_id[:8]}", c.device_id)
        layout.addWidget(combo)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        recover_btn = buttons.addButton("Recover records", QDialogButtonBox.ButtonRole.AcceptRole)
        recover_btn.setObjectName("primaryButton")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        target_device_id = combo.currentData()
        if not target_device_id:
            return
        self._assign_orphan_to_device(orphan.device_id, str(target_device_id))

    def _assign_orphan_to_device(self, owner_id: str, target_device_id: str) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        self._action_busy = True
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                service.recover_device_records(owner_id, target_device_id)
                msg = "Recovered stored records to the selected paired computer."
            except Exception as exc:
                logger.warning("Could not recover orphaned records", exc_info=True)
                msg = f"Could not recover records: {exc}"
            done.emit(token, msg)

        self.run_in_background(work)

    def _delete_orphan_records(self, orphan: ClientStorageDetail) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        answer = QMessageBox.question(
            self.window(),
            "Delete unpaired records",
            f"Permanently delete {orphan.total_records} kept record(s) "
            f"({format_file_size(orphan.total_bytes)}) from {orphan.name} ({orphan.device_id[:8]})?\n\n"
            "This cannot be undone.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._confirm_delete_orphan(orphan.device_id, orphan.name)

    def _confirm_delete_orphan(self, owner_id: str, owner_name: str = "") -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        self._action_busy = True
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                removed = service.delete_orphaned_records(owner_id)
                label = owner_name or owner_id[:8]
                msg = f"Deleted {removed} orphaned record{'s' if removed != 1 else ''} from {label}."
            except Exception as exc:
                logger.warning("Could not delete orphaned records", exc_info=True)
                msg = f"Could not delete records: {exc}"
            done.emit(token, msg)

        self.run_in_background(work)
