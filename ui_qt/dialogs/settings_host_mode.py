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

from PyQt6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QMouseEvent, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from config import config, user_data_path
from services.cleanup.format_utils import format_file_size
from services.storage import storage_paths
from services.system.desktop_session import use_omarchy_ui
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
    ElidingComboBox,
    InfoTile,
    NoWheelSpinBox,
    PrimaryButton,
    WrappedLabel,
)
from ui_qt.widgets.buttons import compact_primary_button, neutral_button
from ui_qt.widgets.eliding_label import ElidingLabel
from ui_qt.widgets.engine_field import EngineStatus, StatusDot
from ui_qt.widgets.flow_layout import FlowLayout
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
    host_main = storage_paths.host_save_directory()
    rec_devices = host_main or os.path.abspath(os.path.join(storage_paths.recordings_dir(), "devices"))
    meet_root = host_main or os.path.abspath(storage_paths.meetings_dir())
    cap_devices = host_main or os.path.abspath(os.path.join(str(captures_root()), "devices"))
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


_FOLDER_ICONS: Dict[str, str] = {
    "dictation_audio": "microphone-blue.svg",
    "meeting_spools": "users-amber.svg",
    "walkthrough_captures": "file-text-blue.svg",
    "staging_exports": "cloud-upload-blue.svg",
    "invite_cache": "download-blue.svg",
    "database": "stack-purple.svg",
}


def _host_row_button(
    text: str,
    *,
    object_name: str,
    danger: bool = False,
) -> QPushButton:
    """Compact secondary/danger action button sized cleanly for framed list rows."""
    btn = QPushButton(text)
    btn.setObjectName(object_name)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    set_style_property(btn, "hostRowAction", "danger" if danger else "neutral")
    return btn


class _FlowBox(QWidget):
    """Height-for-width container wrapping children with ``FlowLayout``."""

    def __init__(
        self,
        *,
        object_name: str = "hostFlowRow",
        spacing: int = 6,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName(object_name)
        policy = QSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.flow = FlowLayout(self, spacing=spacing)

    def add_widget(self, widget: QWidget) -> None:
        self.flow.addWidget(widget)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self.flow.heightForWidth(max(1, width))

    def sizeHint(self) -> QSize:
        width = self.width() if self.width() > 0 else round(420 * current_ui_font_scale() / 100)
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:
        width = self.width() if self.width() > 0 else round(420 * current_ui_font_scale() / 100)
        return QSize(0, self.heightForWidth(max(width, 1)))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self.updateGeometry()


def _row_actions_strip(buttons: Sequence[QWidget], *, spacing: int = 6) -> QWidget:
    """Inline action button cluster that stays transparent on framed rows."""
    strip = QWidget()
    strip.setObjectName("hostRowActions")
    strip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
    row = QHBoxLayout(strip)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(spacing)
    for btn in buttons:
        row.addWidget(btn)
    return strip


class _AdaptiveRow(QWidget):
    """Horizontal row when children fit within available width, vertical stack when narrow."""

    def __init__(
        self,
        items: Sequence[Optional[Tuple[QWidget, int]]],
        *,
        spacing: int = 8,
        align_vcenter: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostAdaptiveRow")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._entries = list(items)
        self._widget_entries = [entry for entry in self._entries if entry is not None]
        self._align_vcenter = align_vcenter
        self._box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(spacing)
        for entry in self._entries:
            if entry is None:
                self._box.addStretch(1)
            else:
                self._box.addWidget(entry[0], entry[1])

    @staticmethod
    def _entry_needed_width(widget: QWidget, stretch: int) -> int:
        if stretch > 0:
            if isinstance(widget, ElidingLabel):
                return max(widget.minimumSizeHint().width(), widget.minimumWidth(), 160)
            if isinstance(widget, WrappedLabel):
                return max(widget.minimumSizeHint().width(), widget.minimumWidth(), 140)
            return max(widget.minimumSizeHint().width(), widget.minimumWidth(), 140)
        return max(widget.sizeHint().width(), widget.minimumWidth())

    def _is_narrow_for(self, avail: int) -> bool:
        visible = [(w, stretch) for w, stretch in self._widget_entries if not w.isHidden()]
        needed = sum(self._entry_needed_width(w, stretch) for w, stretch in visible)
        needed += self._box.spacing() * max(0, len(visible) - 1)
        return avail > 0 and avail < needed + 6

    def reflow(self) -> None:
        avail = self.width()
        narrow = self._is_narrow_for(avail)
        target_dir = (
            QBoxLayout.Direction.TopToBottom
            if narrow
            else QBoxLayout.Direction.LeftToRight
        )
        direction_changed = self._box.direction() != target_dir
        if direction_changed:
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
                    elif not narrow and self._align_vcenter and stretch == 0:
                        item.setAlignment(Qt.AlignmentFlag.AlignVCenter)
                    else:
                        item.setAlignment(Qt.AlignmentFlag(0))
        if direction_changed:
            self._box.invalidate()
            self.updateGeometry()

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


def _bar_radius(rounded: float) -> float:
    """A painted bar's corner: square on Omarchy, like its stylesheet's surfaces."""
    return 1.0 if use_omarchy_ui() else rounded


class HostCapacityBar(QWidget):
    """Multi-segment disk capacity bar painted strictly with theme palette tokens."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostCapacityBar")
        self.setMinimumHeight(10)
        self.setMaximumHeight(10)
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
        radius = _bar_radius(min(5.0, rect.height() / 2.0))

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
                (self._reserve, palette.color("warning", 140)),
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
        self.setMinimumHeight(4)
        self.setMaximumHeight(4)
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
        radius = _bar_radius(rect.height() / 2.0)

        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        painter.setClipPath(clip)
        painter.fillRect(rect, palette.color("slate-border"))

        if self._ratio > 0.0:
            token = self._tone if self._tone in ("accent", "warning", "danger", "purple", "success") else "accent"
            fill_w = max(4.0, rect.width() * self._ratio)
            painter.fillRect(QRectF(0.0, 0.0, min(rect.width(), fill_w), rect.height()), palette.color(token))


class _HostControlRow(QFrame):
    """One framed setting row inside ``Disk fullness & storage limits``."""

    def __init__(
        self,
        title: str,
        description: str,
        control: QWidget,
        *,
        switch: Optional[SettingsSwitch] = None,
        first: bool = False,
        last: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostControlRow")
        self.setProperty("first", first)
        self.setProperty("last", last)
        self._switch = switch
        clickable = switch is not None
        self.setProperty("clickable", clickable)
        if clickable:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 11, 14, 11)
        row.setSpacing(12)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        title_lbl = WrappedLabel(title)
        title_lbl.setObjectName("hostSubcardTitle")
        desc_lbl = WrappedLabel(description)
        desc_lbl.setObjectName("hostSubcardDescription")
        text_col.addWidget(title_lbl)
        text_col.addWidget(desc_lbl)

        row.addLayout(text_col, 1)
        row.addWidget(control, 0, Qt.AlignmentFlag.AlignVCenter)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if (
            self._switch is not None
            and event.button() == Qt.MouseButton.LeftButton
            and self._switch.isEnabled()
        ):
            self._switch.toggle()
            event.accept()
            return
        super().mousePressEvent(event)


class _StatMiniCard(QFrame):
    """One summary stat box inside Host overview."""

    def __init__(self, label: str, value: str = "0", detail: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("hostStatCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        col = QVBoxLayout(self)
        col.setContentsMargins(12, 10, 12, 10)
        col.setSpacing(3)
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
        threshold = 580 if scale <= 100 else (660 if scale <= 115 else 760)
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
        self._grid.activate()
        self.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.reflow()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._columns = 0
            self.reflow()


class _FolderSubcard(QFrame):
    """One framed host folder row inside ``folders_list``."""

    ICON_SIZE = 18

    def __init__(
        self,
        spec: StoredFolderSummary,
        *,
        on_open: Callable[[str, bool], None],
        on_copy: Callable[[str], None],
        on_clean_temp: Optional[Callable[[], None]] = None,
        on_clear_cache: Optional[Callable[[], None]] = None,
        first: bool = False,
        last: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostFolderRow")
        self.setProperty("folderKey", spec.key)
        self.setProperty("first", first)
        self.setProperty("last", last)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.folder_key = spec.key
        self._current_path = spec.path

        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 11, 14, 11)
        outer.setSpacing(12)

        self.icon_label = QLabel()
        self.icon_label.setObjectName("hostFolderIcon")
        self.icon_label.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)
        icon_name = _FOLDER_ICONS.get(spec.key, "file-music-blue.svg")
        self.icon_label.setPixmap(design_icon(icon_name).pixmap(self.ICON_SIZE, self.ICON_SIZE))
        outer.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(4)

        self.name_label = WrappedLabel(spec.label)
        self.name_label.setObjectName("hostSubcardTitle")

        self.count_label = QLabel(spec.item_summary)
        self.count_label.setObjectName("hostFolderCount")
        self.count_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self.size_label = QLabel(format_file_size(spec.bytes))
        self.size_label.setObjectName("hostFolderSizeBadge")
        self.size_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        right_meta = QWidget()
        right_meta.setObjectName("hostFolderRightMeta")
        right_meta.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_meta_row = QHBoxLayout(right_meta)
        right_meta_row.setContentsMargins(0, 0, 0, 0)
        right_meta_row.setSpacing(8)
        right_meta_row.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        right_meta_row.addWidget(self.size_label, 0, Qt.AlignmentFlag.AlignVCenter)

        header = _AdaptiveRow([(self.name_label, 1), (right_meta, 0)], spacing=8)
        col.addWidget(header)

        self.desc_label = WrappedLabel(spec.description)
        self.desc_label.setObjectName("hostSubcardDescription")
        col.addWidget(self.desc_label)

        tone = "purple" if spec.cleanable else "accent"
        self.bar = _MiniUsageBar(tone=tone)
        self.bar.hide()
        col.addWidget(self.bar)

        self.path_label = ElidingLabel(spec.path, mode=Qt.TextElideMode.ElideMiddle)
        self.path_label.setObjectName("hostFolderPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setToolTip(spec.path)

        self.open_button = _host_row_button(
            "Open folder", object_name=f"hostOpenFolder_{spec.key}"
        )
        self.open_button.clicked.connect(
            lambda _checked=False: on_open(self._current_path, self.folder_key == "database")
        )
        self.copy_button = _host_row_button(
            "Copy path", object_name=f"hostCopyPath_{spec.key}"
        )
        self.copy_button.clicked.connect(lambda _checked=False: on_copy(self._current_path))

        action_buttons: List[QWidget] = [self.open_button, self.copy_button]
        self.clean_button: Optional[QPushButton] = None
        if spec.key == "staging_exports" and on_clean_temp is not None:
            btn = _host_row_button("Clean temporary", object_name="hostCleanTempButton")
            btn.setEnabled(False)
            btn.clicked.connect(lambda _checked=False: on_clean_temp())
            self.clean_button = btn
            action_buttons.append(btn)
        elif spec.key == "invite_cache" and on_clear_cache is not None:
            btn = _host_row_button("Clear cache", object_name="hostClearCacheButton")
            btn.setEnabled(False)
            btn.clicked.connect(lambda _checked=False: on_clear_cache())
            self.clean_button = btn
            action_buttons.append(btn)

        actions_strip = _row_actions_strip(action_buttons, spacing=6)
        self.actions_row = _AdaptiveRow(
            [(self.path_label, 1), (actions_strip, 0)],
            spacing=8,
        )
        col.addWidget(self.actions_row)

        outer.addLayout(col, 1)
        self.apply_summary(spec, busy=False)

    def apply_summary(self, spec: StoredFolderSummary, *, busy: bool = False) -> None:
        self._current_path = spec.path
        self.name_label.setText(spec.label)
        self.count_label.setText(spec.item_summary)
        has_data = spec.bytes > 0 or spec.item_count > 0
        set_style_property(self.count_label, "populated", has_data)
        self.size_label.setText(format_file_size(spec.bytes))
        set_style_property(self.size_label, "populated", spec.bytes > 0)
        self.desc_label.setText(spec.description)
        self.path_label.setText(spec.path)
        self.path_label.setToolTip(spec.path)
        self.bar.set_usage(spec.share_ratio)
        self.bar.setVisible(spec.share_ratio > 0.0)
        if self.clean_button is not None:
            self.clean_button.setEnabled(has_data and not busy)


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
    """Per-client storage row inside ``clients_list``."""

    def __init__(
        self,
        client: ClientStorageDetail,
        *,
        client_quota_bytes: int,
        host_save_directory: str = "",
        busy: bool = False,
        on_open: Callable[[str], None],
        on_change_folder: Optional[Callable[[ClientStorageDetail], None]] = None,
        on_reset_folder: Optional[Callable[[ClientStorageDetail], None]] = None,
        on_rename: Callable[[ClientStorageDetail], None],
        on_remove: Callable[[ClientStorageDetail], None],
        first: bool = False,
        last: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostClientRow")
        self.setProperty("deviceId", client.device_id)
        self.setProperty("first", first)
        self.setProperty("last", last)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.client = client

        col = QVBoxLayout(self)
        col.setContentsMargins(14, 11, 14, 11)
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
        self.badge_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.badge_label, "status", status_prop)

        self.folder_badge_label = QLabel("")
        self.folder_badge_label.setObjectName("hostClientBadge")
        self.folder_badge_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        if client.uses_custom_folder:
            self.folder_badge_label.setText("Custom folder")
            set_style_property(self.folder_badge_label, "status", "busy")
        elif host_save_directory:
            self.folder_badge_label.setText("Main client folder")
            set_style_property(self.folder_badge_label, "status", "offline")
        else:
            self.folder_badge_label.hide()

        self.size_label = QLabel(format_file_size(client.total_bytes))
        self.size_label.setObjectName("hostFolderSizeBadge")
        self.size_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.size_label, "populated", client.total_bytes > 0)

        right_meta = QWidget()
        right_meta.setObjectName("hostFolderRightMeta")
        right_meta.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_meta_row = QHBoxLayout(right_meta)
        right_meta_row.setContentsMargins(0, 0, 0, 0)
        right_meta_row.setSpacing(8)
        if not self.folder_badge_label.isHidden():
            right_meta_row.addWidget(self.folder_badge_label, 0, Qt.AlignmentFlag.AlignVCenter)
        right_meta_row.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignVCenter)
        right_meta_row.addWidget(self.size_label, 0, Qt.AlignmentFlag.AlignVCenter)

        header = _AdaptiveRow([(self.name_label, 1), (right_meta, 0)], spacing=8)
        col.addWidget(header)

        ratio, tone, quota_note = self._bar_info(client, client_quota_bytes)
        self.bar = _MiniUsageBar(tone=tone)
        self.bar.set_usage(ratio, tone=tone)
        self.bar.setVisible(ratio > 0.0 or client_quota_bytes > 0)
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

        self.open_button = _host_row_button(
            "Open folder", object_name=f"hostClientOpen_{client.device_id}"
        )
        self.open_button.clicked.connect(lambda _checked=False: on_open(self.client.primary_folder))

        self.change_folder_button = _host_row_button(
            "Change folder…", object_name=f"hostClientChangeFolder_{client.device_id}"
        )
        self.change_folder_button.setEnabled(on_change_folder is not None and not busy)
        if on_change_folder is not None:
            self.change_folder_button.clicked.connect(
                lambda _checked=False: on_change_folder(self.client)
            )

        self.reset_folder_button: Optional[QPushButton] = None
        if client.uses_custom_folder and on_reset_folder is not None:
            self.reset_folder_button = _host_row_button(
                "Reset folder", object_name=f"hostClientResetFolder_{client.device_id}"
            )
            self.reset_folder_button.setEnabled(not busy)
            self.reset_folder_button.clicked.connect(
                lambda _checked=False: on_reset_folder(self.client)
            )

        self.rename_button = _host_row_button(
            "Rename", object_name=f"hostClientRename_{client.device_id}"
        )
        self.rename_button.clicked.connect(lambda _checked=False: on_rename(self.client))

        self.remove_button = _host_row_button(
            "Remove", object_name=f"hostClientRemove_{client.device_id}", danger=True
        )
        self.remove_button.clicked.connect(lambda _checked=False: on_remove(self.client))

        actions_strip = _FlowBox(object_name="hostFlowRow", spacing=6)
        actions_strip.add_widget(self.open_button)
        actions_strip.add_widget(self.change_folder_button)
        if self.reset_folder_button is not None:
            actions_strip.add_widget(self.reset_folder_button)
        actions_strip.add_widget(self.rename_button)
        actions_strip.add_widget(self.remove_button)
        self.actions_row = actions_strip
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
    """Unpaired record owner row with Recover and Delete actions."""

    def __init__(
        self,
        orphan: ClientStorageDetail,
        *,
        can_recover: bool,
        busy: bool,
        on_open: Callable[[str], None],
        on_recover: Callable[[ClientStorageDetail], None],
        on_delete: Callable[[ClientStorageDetail], None],
        first: bool = False,
        last: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostClientRow")
        self.setProperty("orphanId", orphan.device_id)
        self.setProperty("first", first)
        self.setProperty("last", last)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.orphan = orphan

        col = QVBoxLayout(self)
        col.setContentsMargins(14, 11, 14, 11)
        col.setSpacing(6)

        self.name_label = WrappedLabel(f"{orphan.name} ({orphan.device_id[:8]})")
        self.name_label.setObjectName("hostSubcardTitle")
        self.badge_label = QLabel("Unpaired")
        self.badge_label.setObjectName("hostClientBadge")
        self.badge_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.badge_label, "status", "orphan")
        self.size_label = QLabel(format_file_size(orphan.total_bytes))
        self.size_label.setObjectName("hostFolderSizeBadge")
        self.size_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.size_label, "populated", orphan.total_bytes > 0)

        right_meta = QWidget()
        right_meta.setObjectName("hostFolderRightMeta")
        right_meta.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_meta_row = QHBoxLayout(right_meta)
        right_meta_row.setContentsMargins(0, 0, 0, 0)
        right_meta_row.setSpacing(8)
        right_meta_row.addWidget(self.badge_label, 0, Qt.AlignmentFlag.AlignVCenter)
        right_meta_row.addWidget(self.size_label, 0, Qt.AlignmentFlag.AlignVCenter)

        header = _AdaptiveRow([(self.name_label, 1), (right_meta, 0)], spacing=8)
        col.addWidget(header)

        self.breakdown_label = WrappedLabel(_format_client_breakdown(orphan))
        self.breakdown_label.setObjectName("hostClientBreakdown")
        col.addWidget(self.breakdown_label)

        self.path_label = ElidingLabel(orphan.primary_folder, mode=Qt.TextElideMode.ElideMiddle)
        self.path_label.setObjectName("hostFolderPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.path_label.setToolTip(_client_paths_tooltip(orphan))

        self.open_button = _host_row_button(
            "Open folder", object_name=f"hostOrphanOpen_{orphan.device_id}"
        )
        self.open_button.clicked.connect(lambda _checked=False: on_open(self.orphan.primary_folder))

        self.recover_button = _host_row_button(
            "Recover to paired client…",
            object_name=f"hostOrphanRecover_{orphan.device_id}",
        )
        self.recover_button.setEnabled(can_recover and not busy)
        self.recover_button.setToolTip(
            "Pair the computer first before recovering its records"
            if not can_recover
            else "Assign these stored records to one of your paired computers"
        )
        self.recover_button.clicked.connect(lambda _checked=False: on_recover(self.orphan))

        self.delete_button = _host_row_button(
            "Delete records",
            object_name=f"hostOrphanDelete_{orphan.device_id}",
            danger=True,
        )
        self.delete_button.setEnabled(not busy)
        self.delete_button.clicked.connect(lambda _checked=False: on_delete(self.orphan))

        actions_strip = _FlowBox(object_name="hostFlowRow", spacing=6)
        actions_strip.add_widget(self.open_button)
        actions_strip.add_widget(self.recover_button)
        actions_strip.add_widget(self.delete_button)
        col.addWidget(self.path_label)
        self.actions_row = actions_strip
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

        self.overview_banner = QFrame()
        self.overview_banner.setObjectName("hostOverviewBanner")
        self.overview_banner.setProperty("status", "off")
        self.overview_banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        banner_col = QVBoxLayout(self.overview_banner)
        banner_col.setContentsMargins(12, 10, 12, 10)
        banner_col.setSpacing(4)

        status_row_widget = QWidget()
        status_row_widget.setObjectName("hostOverviewStatusRow")
        status_row_widget.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        status_row = QHBoxLayout(status_row_widget)
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)
        self.status_dot = StatusDot(diameter=10)
        self.status_dot.set_status(EngineStatus.UNKNOWN)
        status_row.addWidget(self.status_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.sharing_status_label = WrappedLabel("Sharing is off")
        self.sharing_status_label.setObjectName("hostOverviewStatus")
        status_row.addWidget(self.sharing_status_label, 1, Qt.AlignmentFlag.AlignVCenter)
        self.status_badge = QLabel("Off")
        self.status_badge.setObjectName("hostOverviewBadge")
        self.status_badge.setProperty("status", "off")
        self.status_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        status_row.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        banner_col.addWidget(status_row_widget)

        self.address_label = WrappedLabel(
            "Turn on sharing to let paired computers use this computer's speech engine and storage."
        )
        self.address_label.setObjectName("hostOverviewMeta")
        self.address_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        banner_col.addWidget(self.address_label)
        self.overview_tile.add_body(self.overview_banner)

        self.capabilities_label = WrappedLabel("")
        self.capabilities_label.setObjectName("hostCapabilitiesSummary")
        self.capabilities_label.hide()

        self.cap_chips_row = _FlowBox(object_name="hostCapChipsRow", spacing=6)
        self.cap_chips: Dict[str, QLabel] = {}
        for cap_key, default_text in (
            ("keep_records", "Record storage · Off"),
            ("model_management", "Model downloads · Off"),
            ("shared_ai", "Shared AI · Off"),
            ("manage_mcp", "MCP control · Off"),
            ("invite_active", "Invite link · Off"),
        ):
            chip = QLabel(default_text)
            chip.setObjectName("hostCapChip")
            chip.setProperty("active", False)
            chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self.cap_chips[cap_key] = chip
            self.cap_chips_row.add_widget(chip)
        self.overview_tile.add_body(self.cap_chips_row)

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
        primary_frame.setObjectName("hostControlsList")
        primary_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        primary_col = QVBoxLayout(primary_frame)
        primary_col.setContentsMargins(0, 0, 0, 0)
        primary_col.setSpacing(0)
        self.primary_host_switch = SettingsSwitch()
        self.primary_host_switch.setObjectName("hostPrimaryModeSwitch")
        self.primary_host_switch.setAccessibleName("Primarily use this computer as a host")
        self.primary_host_switch.toggled.connect(self._on_primary_host_toggled)
        primary_col.addWidget(
            _HostControlRow(
                "Primarily use this computer as a host",
                "Launch directly into the Host dashboard instead of recording tabs, "
                "and open Stats on the Hosting tab by default.",
                self.primary_host_switch,
                switch=self.primary_host_switch,
                first=True,
            )
        )
        privacy_title = "Hide device names in shared stats"
        self.hide_stats_names_switch = SettingsSwitch()
        self.hide_stats_names_switch.setObjectName("hostHideStatsNamesSwitch")
        self.hide_stats_names_switch.setAccessibleName(privacy_title)
        self.hide_stats_names_switch.toggled.connect(self._on_hide_stats_names_toggled)
        primary_col.addWidget(
            _HostControlRow(
                privacy_title,
                "Show numbered labels for other devices in Connected host stats. "
                "Names stay visible on this host.",
                self.hide_stats_names_switch,
                switch=self.hide_stats_names_switch,
                last=True,
            )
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

        self.all_sharing_button = neutral_button(Button("Sharing && AI settings…"))
        self.all_sharing_button.setObjectName("hostAllSharingButton")
        self.all_sharing_button.setToolTip("Open Remote engine sharing and AI host settings")
        self.all_sharing_button.clicked.connect(lambda: self.navigate_requested.emit(REMOTE_ENGINE))

        self.refresh_button = neutral_button(Button("Refresh"))
        self.refresh_button.setObjectName("hostRefreshButton")
        self.refresh_button.clicked.connect(self.refresh)

        self.overview_actions_row = _FlowBox(object_name="hostFlowRow", spacing=8)
        self.overview_actions_row.add_widget(self.share_toggle_button)
        self.overview_actions_row.add_widget(self.open_dashboard_button)
        self.overview_actions_row.add_widget(self.host_stats_button)
        self.overview_actions_row.add_widget(self.all_sharing_button)
        self.overview_actions_row.add_widget(self.refresh_button)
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

        legend_row = _FlowBox(object_name="hostDiskLegendRow", spacing=12)
        for swatch_key, swatch_text in (
            ("client", "Client records"),
            ("temp", "Temp & cache"),
            ("other", "Other disk use"),
            ("reserve", "Safety reserve"),
        ):
            item_w = QWidget()
            item_w.setObjectName("hostLegendItem")
            item_w.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            item_row = QHBoxLayout(item_w)
            item_row.setContentsMargins(0, 0, 0, 0)
            item_row.setSpacing(5)
            swatch = QFrame()
            swatch.setObjectName("hostLegendSwatch")
            swatch.setProperty("swatch", swatch_key)
            swatch.setFixedSize(8, 8)
            lbl = QLabel(swatch_text)
            lbl.setObjectName("hostLegendText")
            item_row.addWidget(swatch, 0, Qt.AlignmentFlag.AlignVCenter)
            item_row.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)
            legend_row.add_widget(item_w)
        self.storage_tile.add_body(legend_row)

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

        # Framed control list inside storage_tile (PR #172 framed-row style)
        controls_frame = QFrame()
        controls_frame.setObjectName("hostControlsList")
        controls_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        controls_col = QVBoxLayout(controls_frame)
        controls_col.setContentsMargins(0, 0, 0, 0)
        controls_col.setSpacing(0)

        self.keep_records_switch = SettingsSwitch()
        self.keep_records_switch.setObjectName("hostKeepRecordsSwitch")
        self.keep_records_switch.setAccessibleName("Keep records for paired computers")
        self.keep_records_switch.toggled.connect(self._on_keep_records_toggled)
        controls_col.addWidget(
            _HostControlRow(
                "Keep records for paired computers",
                "Allow paired computers to store dictations, meetings, and walkthroughs on this host.",
                self.keep_records_switch,
                switch=self.keep_records_switch,
                first=True,
            )
        )

        self.max_storage_spin = NoWheelSpinBox()
        self.max_storage_spin.setObjectName("hostMaxStorageSpin")
        self.max_storage_spin.setAccessibleName("Total client storage limit")
        self.max_storage_spin.setRange(0, 100_000)
        self.max_storage_spin.setSpecialValueText("Unlimited")
        self.max_storage_spin.setSuffix(" GB")
        self.max_storage_spin.setMinimumHeight(34)
        self.max_storage_spin.setMinimumWidth(136)
        self.max_storage_spin.setMaximumWidth(176)
        self.max_storage_spin.valueChanged.connect(self._on_max_storage_changed)
        controls_col.addWidget(
            _HostControlRow(
                "Total client storage limit",
                "Cap total disk space across all paired clients combined (0 = Unlimited).",
                self.max_storage_spin,
            )
        )

        self.max_client_storage_spin = NoWheelSpinBox()
        self.max_client_storage_spin.setObjectName("hostMaxClientStorageSpin")
        self.max_client_storage_spin.setAccessibleName("Per-client storage limit")
        self.max_client_storage_spin.setRange(0, 100_000)
        self.max_client_storage_spin.setSpecialValueText("Unlimited")
        self.max_client_storage_spin.setSuffix(" GB")
        self.max_client_storage_spin.setMinimumHeight(34)
        self.max_client_storage_spin.setMinimumWidth(136)
        self.max_client_storage_spin.setMaximumWidth(176)
        self.max_client_storage_spin.valueChanged.connect(self._on_max_client_storage_changed)
        controls_col.addWidget(
            _HostControlRow(
                "Per-client storage limit",
                "Cap disk space any single paired computer may store on this host (0 = Unlimited).",
                self.max_client_storage_spin,
                last=True,
            )
        )

        self.storage_tile.add_body(controls_frame)
        outer.addWidget(self.storage_tile)

        # 3. Folders Stored on This Host Tile
        self.folders_tile = InfoTile(
            "Folders stored on this host",
            "Set a main folder for all paired clients' files, or inspect where recordings, meetings, "
            "walkthroughs, staging, and cached installers live on disk.",
            design_icon("file-music-blue.svg"),
        )
        self.folders_tile.setProperty("tileId", "hostFoldersTile")
        self.folders_tile.set_body_indented(False)

        # Main client save folder framed box
        self.host_main_folder_box = QFrame()
        self.host_main_folder_box.setObjectName("hostControlsList")
        self.host_main_folder_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        main_box_col = QVBoxLayout(self.host_main_folder_box)
        main_box_col.setContentsMargins(0, 0, 0, 0)
        main_box_col.setSpacing(0)

        main_folder_row = QFrame()
        main_folder_row.setObjectName("hostFolderRow")
        main_folder_row.setProperty("first", True)
        main_folder_row.setProperty("last", True)
        main_folder_row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        mfr_col = QVBoxLayout(main_folder_row)
        mfr_col.setContentsMargins(14, 11, 14, 11)
        mfr_col.setSpacing(5)

        self.host_main_folder_title = WrappedLabel("Main client save folder")
        self.host_main_folder_title.setObjectName("hostSubcardTitle")
        self.host_main_folder_badge = QLabel("Default layout")
        self.host_main_folder_badge.setObjectName("hostClientBadge")
        self.host_main_folder_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.host_main_folder_badge, "status", "offline")
        mfr_col.addWidget(
            _AdaptiveRow([(self.host_main_folder_title, 1), (self.host_main_folder_badge, 0)], spacing=8)
        )

        self.host_main_folder_desc = WrappedLabel(
            "Houses all paired clients' dictations, meetings, and walkthroughs in one root folder. "
            "Clients given an individual folder below stay in their own location."
        )
        self.host_main_folder_desc.setObjectName("hostSubcardDescription")
        mfr_col.addWidget(self.host_main_folder_desc)

        self.host_main_folder_path = ElidingLabel(
            "Default (inside OpenWhisper's data folders)",
            mode=Qt.TextElideMode.ElideMiddle,
        )
        self.host_main_folder_path.setObjectName("hostFolderPath")
        self.host_main_folder_path.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.change_host_folder_button = _host_row_button(
            "Change folder…", object_name="hostChangeMainFolderButton"
        )
        self.change_host_folder_button.clicked.connect(self._change_host_save_folder)

        self.open_host_folder_button = _host_row_button(
            "Open folder", object_name="hostOpenMainFolderButton"
        )
        self.open_host_folder_button.clicked.connect(self._open_host_save_folder)

        self.reset_host_folder_button = _host_row_button(
            "Reset to default", object_name="hostResetMainFolderButton"
        )
        self.reset_host_folder_button.clicked.connect(self._reset_host_save_folder)
        self.reset_host_folder_button.setEnabled(False)

        host_folder_actions = _row_actions_strip(
            (
                self.change_host_folder_button,
                self.open_host_folder_button,
                self.reset_host_folder_button,
            ),
            spacing=6,
        )
        mfr_col.addWidget(
            _AdaptiveRow([(self.host_main_folder_path, 1), (host_folder_actions, 0)], spacing=8)
        )
        main_box_col.addWidget(main_folder_row)
        self.folders_tile.add_body(self.host_main_folder_box)

        self.folders_list = QFrame()
        self.folders_list.setObjectName("hostFoldersList")
        self.folders_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._folders_layout = QVBoxLayout(self.folders_list)
        self._folders_layout.setContentsMargins(0, 0, 0, 0)
        self._folders_layout.setSpacing(0)

        self.folder_rows: Dict[str, _FolderSubcard] = {}
        self.clean_temp_button: Optional[QPushButton] = None
        self.clear_cache_button: Optional[QPushButton] = None
        default_specs = _default_folder_specs()
        for idx, spec in enumerate(default_specs):
            row = _FolderSubcard(
                spec,
                on_open=self._open_local_folder,
                on_copy=self._copy_to_clipboard,
                on_clean_temp=self._clean_temporary_files if spec.key == "staging_exports" else None,
                on_clear_cache=self._clear_invite_cache if spec.key == "invite_cache" else None,
                first=(idx == 0),
                last=(idx == len(default_specs) - 1),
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
        empty_col.setContentsMargins(14, 12, 14, 12)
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

        self.clients_list = QFrame()
        self.clients_list.setObjectName("hostClientsList")
        self.clients_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._clients_layout = QVBoxLayout(self.clients_list)
        self._clients_layout.setContentsMargins(0, 0, 0, 0)
        self._clients_layout.setSpacing(0)
        self.clients_list.hide()
        self.clients_tile.add_body(self.clients_list)
        self.client_cards: Dict[str, _ClientSubcard] = {}

        self.orphaned_box = QWidget()
        self.orphaned_box.setObjectName("hostOrphanedBox")
        self.orphaned_box.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        orph_col = QVBoxLayout(self.orphaned_box)
        orph_col.setContentsMargins(0, 8, 0, 0)
        orph_col.setSpacing(6)
        self.orphaned_heading = WrappedLabel("Unpaired computers with records still stored on this host")
        self.orphaned_heading.setObjectName("hostOrphanHeading")
        self.orphaned_caption = WrappedLabel(
            "These records were kept when their computer was unpaired. Reassign them to a paired client or delete them permanently."
        )
        self.orphaned_caption.setObjectName("hostSubcardDescription")
        orph_col.addWidget(self.orphaned_heading)
        orph_col.addWidget(self.orphaned_caption)

        self.orphaned_list = QFrame()
        self.orphaned_list.setObjectName("hostOrphanedList")
        self.orphaned_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._orphaned_layout = QVBoxLayout(self.orphaned_list)
        self._orphaned_layout.setContentsMargins(0, 0, 0, 0)
        self._orphaned_layout.setSpacing(0)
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
            self.status_badge.setText("Client only")
            set_style_property(self.overview_banner, "status", "off")
            set_style_property(self.status_badge, "status", "off")
            self.address_label.setText(
                "Host sharing and client storage are available in the full OpenWhisper desktop app."
            )
            return
        if service is None:
            self.status_dot.set_status(EngineStatus.UNKNOWN)
            self.sharing_status_label.setText("Host service unavailable")
            self.status_badge.setText("Unavailable")
            set_style_property(self.overview_banner, "status", "off")
            set_style_property(self.status_badge, "status", "off")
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
            host_save_dir = (
                str(state.get("save_directory") or "")
                if self._service is not None
                else remote_settings.host_save_directory()
            )
            self._sync_main_host_folder_ui(host_save_dir)
            try:
                from services.settings import SettingsKey, settings_manager

                settings = settings_manager.load_all_settings()
                host_mode = bool(SettingsKey.HOST_MODE.read(settings))
                hide_names = SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES.read(settings)
            except Exception:
                host_mode = False
                hide_names = False
            self.primary_host_switch.setChecked(host_mode)
            self.hide_stats_names_switch.setChecked(hide_names)
        finally:
            self._syncing_controls = False

    def sync_host_mode(self, enabled: bool) -> None:
        """Keep the primary-host toggle in sync when changed outside Settings."""
        self._syncing_controls = True
        try:
            self.primary_host_switch.setChecked(bool(enabled))
        finally:
            self._syncing_controls = False

    def _sync_main_host_folder_ui(self, host_save_dir: str) -> None:
        client_only = remote_invite.is_client_only_edition()
        can_edit = self._service is not None and not client_only and not self._action_busy
        if host_save_dir:
            self.host_main_folder_badge.setText("Custom main folder")
            set_style_property(self.host_main_folder_badge, "status", "connected")
            self.host_main_folder_path.setText(host_save_dir)
            self.host_main_folder_path.setToolTip(host_save_dir)
        else:
            self.host_main_folder_badge.setText("Default layout")
            set_style_property(self.host_main_folder_badge, "status", "offline")
            default_label = os.path.abspath(os.path.join(storage_paths.recordings_dir(), "devices"))
            self.host_main_folder_path.setText("Default (inside OpenWhisper's data folders)")
            self.host_main_folder_path.setToolTip(default_label)
        self.change_host_folder_button.setEnabled(can_edit)
        self.open_host_folder_button.setEnabled(not client_only)
        self.reset_host_folder_button.setEnabled(bool(host_save_dir) and can_edit)

    def _apply_snapshot(self, snap: HostStorageSnapshot) -> None:
        self._snapshot = snap
        self._sync_controls_from_settings()

        # 1. Overview card
        client_only = remote_invite.is_client_only_edition()
        if snap.sharing_error:
            self.status_dot.set_status(EngineStatus.ATTENTION)
            self.sharing_status_label.setText(f"Sharing error — {snap.sharing_error}")
            self.status_badge.setText("Error")
            banner_status = "error"
        elif snap.sharing_running:
            self.status_dot.set_status(
                EngineStatus.READY if snap.engine_available else EngineStatus.ATTENTION
            )
            eng = snap.engine_label or "speech engine"
            dev_note = f" ({snap.engine_device})" if snap.engine_device else ""
            self.sharing_status_label.setText(f"Sharing {eng}{dev_note} on {snap.host_name or 'this computer'}")
            self.status_badge.setText("Running" if snap.engine_available else "Attention")
            banner_status = "running" if snap.engine_available else "attention"
        elif snap.sharing_enabled:
            self.status_dot.set_status(EngineStatus.ATTENTION)
            self.sharing_status_label.setText("Starting host sharing…")
            self.status_badge.setText("Starting…")
            banner_status = "attention"
        else:
            self.status_dot.set_status(EngineStatus.UNKNOWN)
            eng = snap.engine_label
            self.sharing_status_label.setText(
                f"Sharing is off · Ready to serve {eng}" if eng else "Sharing is off"
            )
            self.status_badge.setText("Off")
            banner_status = "off"
        set_style_property(self.overview_banner, "status", banner_status)
        set_style_property(self.status_badge, "status", banner_status)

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

        chip_states = (
            ("keep_records", f"Record storage · {'On' if caps.get('keep_records') else 'Off'}", bool(caps.get("keep_records"))),
            ("model_management", f"Model downloads · {'On' if caps.get('model_management') else 'Off'}", bool(caps.get("model_management"))),
            ("shared_ai", f"Shared AI · {ai_enabled_count} on" if ai_enabled_count else "Shared AI · Off", ai_enabled_count > 0),
            ("manage_mcp", f"MCP control · {'On' if caps.get('manage_mcp') else 'Off'}", bool(caps.get("manage_mcp"))),
            ("invite_active", f"Invite link · {'Active' if caps.get('invite_active') else 'Off'}", bool(caps.get("invite_active"))),
        )
        for cap_key, chip_text, is_active in chip_states:
            chip = self.cap_chips.get(cap_key)
            if chip is not None:
                chip.setText(chip_text)
                set_style_property(chip, "active", is_active)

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
        self._sync_main_host_folder_ui(snap.host_save_directory)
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
            total_clients = len(snap.clients)
            for idx, client in enumerate(snap.clients):
                card = _ClientSubcard(
                    client,
                    client_quota_bytes=snap.disk.client_quota_bytes,
                    host_save_directory=snap.host_save_directory,
                    busy=self._action_busy,
                    on_open=lambda path: self._open_local_folder(path, False),
                    on_change_folder=self._change_client_save_folder,
                    on_reset_folder=self._reset_client_save_folder,
                    on_rename=self._rename_client,
                    on_remove=self._remove_client,
                    first=(idx == 0),
                    last=(idx == total_clients - 1),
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
            total_orphans = len(snap.orphaned_clients)
            for idx, orphan in enumerate(snap.orphaned_clients):
                card = _OrphanSubcard(
                    orphan,
                    can_recover=can_recover,
                    busy=self._action_busy,
                    on_open=lambda path: self._open_local_folder(path, False),
                    on_recover=self._recover_orphan_records,
                    on_delete=self._delete_orphan_records,
                    first=(idx == 0),
                    last=(idx == total_orphans - 1),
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

    def _on_hide_stats_names_toggled(self, checked: bool) -> None:
        if self._syncing_controls:
            return
        from services.settings import SettingsKey, settings_manager

        try:
            settings_manager.save_setting(SettingsKey.REMOTE_HOST_HIDE_STATS_NAMES, checked)
        except Exception:
            logger.warning("Could not save host stats privacy preference", exc_info=True)
            self._sync_controls_from_settings()
            self._show_action_status("Couldn’t save the device name preference. Try again.")
            return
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

    def _open_host_save_folder(self) -> None:
        host_save_dir = (
            self._snapshot.host_save_directory
            if self._snapshot is not None
            else remote_settings.host_save_directory()
        )
        target = host_save_dir or os.path.abspath(os.path.join(storage_paths.recordings_dir(), "devices"))
        self._open_local_folder(target, False)

    def _ask_move_files(
        self,
        *,
        title: str,
        summary_text: str,
        target_path: str,
        extra_note: str = "",
    ) -> Optional[bool]:
        from ui_qt.dialogs.settings_storage import ask_move_existing_files

        return ask_move_existing_files(
            self.window(),
            title=title,
            summary_text=summary_text,
            target_path=target_path,
            extra_note=extra_note,
        )

    def _change_host_save_folder(self) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        current = remote_settings.host_save_directory()
        start = current if current and os.path.isdir(current) else os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose main client save folder", start
        )
        if not chosen:
            return
        self._apply_host_save_folder(chosen)

    def _reset_host_save_folder(self) -> None:
        service = self._service
        if service is None or self._action_busy or not remote_settings.host_save_directory():
            return
        self._apply_host_save_folder("")

    def _apply_host_save_folder(self, raw_path: str) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        try:
            normalized = (
                storage_paths.ensure_writable_directory(raw_path)
                if raw_path.strip()
                else ""
            )
        except ValueError as exc:
            show_warning_dialog(self.window(), "Invalid client save folder", exc)
            return

        current = remote_settings.host_save_directory()
        if storage_paths.same_path(current, normalized) or (not current and not normalized):
            return

        snap = self._snapshot
        inheriting = [
            c for c in ((snap.clients + snap.orphaned_clients) if snap is not None else ())
            if not c.uses_custom_folder
        ]
        custom_count = len(
            [c for c in ((snap.clients + snap.orphaned_clients) if snap is not None else ()) if c.uses_custom_folder]
        )
        total_records = sum(c.total_records for c in inheriting)
        total_bytes = sum(c.total_bytes for c in inheriting)

        move_existing = False
        if total_records > 0 or total_bytes > 0:
            extra = (
                f"{custom_count} client(s) with an individual custom folder will not be moved."
                if custom_count
                else "Each paired client gets its own subfolder inside this folder."
            )
            choice = self._ask_move_files(
                title="Change main client save folder",
                summary_text=(
                    f"{len(inheriting)} inheriting client(s) currently have {total_records} stored "
                    f"record(s) ({format_file_size(total_bytes)})."
                ),
                target_path=normalized or "OpenWhisper's default folders",
                extra_note=extra,
            )
            if choice is None:
                return
            move_existing = choice

        self._action_busy = True
        self._sync_controls_from_settings()
        self._show_action_status(
            "Moving client files…" if move_existing else "Updating main client save folder…"
        )
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                res = service.set_host_save_directory(normalized, move_existing=move_existing)
                moved = res.get("moved") or {}
                moved_total = sum(int(v or 0) for v in moved.values())
                if not normalized:
                    msg = (
                        f"Reset main client save folder to default ({moved_total} file(s)/folder(s) moved)."
                        if moved_total
                        else "Reset main client save folder to default."
                    )
                elif moved_total:
                    msg = f"Main client save folder set to {normalized} ({moved_total} moved)."
                else:
                    msg = f"Main client save folder set to {normalized}."
            except Exception as exc:
                logger.warning("Could not update host save directory", exc_info=True)
                msg = f"Could not change main client save folder: {exc}"
            done.emit(token, msg)

        self.run_in_background(work)

    def _change_client_save_folder(self, client: ClientStorageDetail) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        start = client.primary_folder if os.path.isdir(client.primary_folder) else os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(
            self, f"Choose save folder for {client.name}", start
        )
        if not chosen:
            return
        self._apply_client_save_folder(client, chosen)

    def _reset_client_save_folder(self, client: ClientStorageDetail) -> None:
        service = self._service
        if service is None or self._action_busy or not client.uses_custom_folder:
            return
        self._apply_client_save_folder(client, "")

    def _apply_client_save_folder(self, client: ClientStorageDetail, raw_path: str) -> None:
        service = self._service
        if service is None or self._action_busy:
            return
        try:
            normalized = (
                storage_paths.ensure_writable_directory(raw_path)
                if raw_path.strip()
                else ""
            )
        except ValueError as exc:
            show_warning_dialog(self.window(), "Invalid client save folder", exc)
            return

        if normalized and storage_paths.same_path(client.custom_folder, normalized):
            return

        host_main = remote_settings.host_save_directory()
        target_display = normalized or (
            os.path.join(host_main, client.device_id)
            if host_main
            else "OpenWhisper's default folders"
        )
        move_existing = False
        if client.total_records > 0 or client.total_bytes > 0:
            choice = self._ask_move_files(
                title=f"Change save folder for {client.name}",
                summary_text=(
                    f"{client.name} currently has {client.total_records} stored record(s) "
                    f"({format_file_size(client.total_bytes)})."
                ),
                target_path=target_display,
            )
            if choice is None:
                return
            move_existing = choice

        self._action_busy = True
        self._sync_controls_from_settings()
        self._show_action_status(
            f"Moving files for {client.name}…"
            if move_existing
            else f"Updating save folder for {client.name}…"
        )
        token = self._token
        done = _host_mode_relay().action_finished

        def work() -> None:
            try:
                if normalized:
                    res = service.set_client_save_directory(
                        client.device_id, normalized, move_existing=move_existing
                    )
                else:
                    res = service.clear_client_save_directory(
                        client.device_id, move_existing=move_existing
                    )
                moved = res.get("moved") or {}
                moved_total = sum(int(v or 0) for v in moved.values())
                if not normalized:
                    msg = (
                        f"Reset {client.name} to main/default client folder ({moved_total} moved)."
                        if moved_total
                        else f"Reset {client.name} to main/default client folder."
                    )
                elif moved_total:
                    msg = f"Save folder for {client.name} set to {normalized} ({moved_total} moved)."
                else:
                    msg = f"Save folder for {client.name} set to {normalized}."
            except Exception as exc:
                logger.warning("Could not update client save directory", exc_info=True)
                msg = f"Could not change save folder for {client.name}: {exc}"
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
