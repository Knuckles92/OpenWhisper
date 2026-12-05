"""Settings → Models & storage → Storage & folders: local save directories.

Lets users choose a main save folder for local recordings, meetings, and
walkthroughs/screenshots, or override each category individually, with optional
safe migration of existing files.
"""
from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from typing import Callable, Dict, Optional

from PyQt6.QtCore import QObject, Qt, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from services import storage_paths
from services.format_utils import format_file_size
from services.remote_asr import invite as remote_invite
from ui_qt.dialogs.settings_destinations import HOST_MODE
from ui_qt.dialogs.settings_host_mode import (
    _AdaptiveRow,
    _FlowBox,
    _host_row_button,
    _row_actions_strip,
)
from ui_qt.utils.error_messages import show_warning_dialog
from ui_qt.utils.icons import design_icon
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets import Button, InfoTile, WrappedLabel
from ui_qt.widgets.buttons import neutral_button
from ui_qt.widgets.eliding_label import ElidingLabel

logger = logging.getLogger(__name__)


class _StorageRelay(QObject):
    """Session-lived relay so background threads never hold a widget reference."""

    snapshot_ready = pyqtSignal(int, int, object)
    action_finished = pyqtSignal(int, str, bool)


_relay: Optional[_StorageRelay] = None
_page_tokens = itertools.count(1)


def _storage_relay() -> _StorageRelay:
    global _relay
    if _relay is None:
        _relay = _StorageRelay()
    return _relay


_CATEGORY_META = {
    "recordings": (
        "Dictation recordings",
        "Saved WAV audio files from Quick Record dictations.",
        "microphone-blue.svg",
        "recording",
        "recordings",
    ),
    "meetings": (
        "Meeting recordings",
        "Audio spools saved for recorded Meeting Mode sessions.",
        "users-amber.svg",
        "meeting",
        "meetings",
    ),
    "captures": (
        "Walkthroughs & screenshots",
        "Walkthrough documents, screenshots, and standalone screen captures.",
        "file-text-blue.svg",
        "item",
        "items",
    ),
}

_SOURCE_LABELS = {
    "default": "Default",
    "main": "From main folder",
    "custom": "Custom",
}


def ask_move_existing_files(
    parent: Optional[QWidget],
    *,
    title: str,
    summary_text: str,
    target_path: str,
    extra_note: str = "",
) -> Optional[bool]:
    """Ask whether to move existing files when changing a save directory.

    Returns ``True`` to move existing files, ``False`` to keep them in place
    (new files only), or ``None`` if the user canceled.
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle(title)
    box.setText(f"Move existing files to:\n{target_path}?")
    info = summary_text
    if extra_note:
        info = f"{info}\n\n{extra_note}" if info else extra_note
    box.setInformativeText(info)
    move_btn = box.addButton("Move files", QMessageBox.ButtonRole.AcceptRole)
    keep_btn = box.addButton("New files only", QMessageBox.ButtonRole.ActionRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(move_btn)
    box.exec()
    clicked = box.clickedButton()
    if clicked is move_btn:
        return True
    if clicked is keep_btn:
        return False
    return None


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _open_local_folder(raw_path: str) -> None:
    target = os.path.abspath(raw_path)
    while target and not os.path.isdir(target):
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    if target and os.path.isdir(target):
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))


class _LocalFolderRow(QFrame):
    """One framed local category row inside ``folders_list``."""

    ICON_SIZE = 18

    def __init__(
        self,
        key: str,
        *,
        on_change: Callable[[str], None],
        on_open: Callable[[str], None],
        on_reset: Callable[[str], None],
        first: bool = False,
        last: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hostFolderRow")
        self.setProperty("folderKey", key)
        self.setProperty("first", first)
        self.setProperty("last", last)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.key = key
        self._current_path = ""
        self._source = "default"
        self._item_count = 0
        self._total_bytes = 0

        label, description, icon_name, _s, _p = _CATEGORY_META[key]

        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 11, 14, 11)
        outer.setSpacing(12)

        self.icon_label = QLabel()
        self.icon_label.setObjectName("hostFolderIcon")
        self.icon_label.setFixedSize(self.ICON_SIZE, self.ICON_SIZE)
        self.icon_label.setPixmap(design_icon(icon_name).pixmap(self.ICON_SIZE, self.ICON_SIZE))
        outer.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignTop)

        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(4)

        self.name_label = WrappedLabel(label)
        self.name_label.setObjectName("hostSubcardTitle")

        self.source_badge = QLabel("Default")
        self.source_badge.setObjectName("hostClientBadge")
        self.source_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.source_badge, "status", "offline")

        self.count_label = QLabel("0 items")
        self.count_label.setObjectName("hostFolderCount")
        self.count_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        self.size_label = QLabel("0 B")
        self.size_label.setObjectName("hostFolderSizeBadge")
        self.size_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        right_meta = QWidget()
        right_meta.setObjectName("hostFolderRightMeta")
        right_meta.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        right_meta_row = QHBoxLayout(right_meta)
        right_meta_row.setContentsMargins(0, 0, 0, 0)
        right_meta_row.setSpacing(8)
        right_meta_row.addWidget(self.source_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        right_meta_row.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        right_meta_row.addWidget(self.size_label, 0, Qt.AlignmentFlag.AlignVCenter)

        header = _AdaptiveRow([(self.name_label, 1), (right_meta, 0)], spacing=8)
        col.addWidget(header)

        self.desc_label = WrappedLabel(description)
        self.desc_label.setObjectName("hostSubcardDescription")
        col.addWidget(self.desc_label)

        self.path_label = ElidingLabel("", mode=Qt.TextElideMode.ElideMiddle)
        self.path_label.setObjectName("hostFolderPath")
        self.path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.change_button = _host_row_button(
            "Change…", object_name=f"storageChange_{key}"
        )
        self.change_button.clicked.connect(lambda _checked=False: on_change(self.key))

        self.open_button = _host_row_button(
            "Open folder", object_name=f"storageOpen_{key}"
        )
        self.open_button.clicked.connect(lambda _checked=False: on_open(self._current_path))

        self.reset_button = _host_row_button(
            "Reset", object_name=f"storageReset_{key}"
        )
        self.reset_button.clicked.connect(lambda _checked=False: on_reset(self.key))
        self.reset_button.setEnabled(False)

        actions_strip = _row_actions_strip(
            (self.change_button, self.open_button, self.reset_button), spacing=6
        )
        self.actions_row = _AdaptiveRow(
            [(self.path_label, 1), (actions_strip, 0)], spacing=8
        )
        col.addWidget(self.actions_row)
        outer.addLayout(col, 1)

    def apply_spec(self, spec: storage_paths.LocalFolderSpec, *, busy: bool = False) -> None:
        self._current_path = spec.path
        self._source = spec.source
        self._item_count = spec.usage.item_count
        self._total_bytes = spec.usage.total_bytes

        _, _, _, singular, plural = _CATEGORY_META[self.key]
        self.source_badge.setText(_SOURCE_LABELS.get(spec.source, spec.source))
        status_prop = "connected" if spec.source == "custom" else ("busy" if spec.source == "main" else "offline")
        set_style_property(self.source_badge, "status", status_prop)

        has_data = spec.usage.item_count > 0 or spec.usage.total_bytes > 0
        self.count_label.setText(
            _plural(spec.usage.item_count, singular, plural)
            if spec.usage.item_count > 0
            else f"No {plural}"
        )
        set_style_property(self.count_label, "populated", has_data)
        self.size_label.setText(format_file_size(spec.usage.total_bytes))
        set_style_property(self.size_label, "populated", spec.usage.total_bytes > 0)

        self.path_label.setText(spec.path)
        self.path_label.setToolTip(spec.path)
        self.change_button.setEnabled(not busy)
        self.open_button.setEnabled(not busy)
        self.reset_button.setEnabled(spec.source == "custom" and not busy)


class StorageSettingsPage(QWidget):
    """Settings → Models & storage → Storage & folders page."""

    navigate_requested = pyqtSignal(str)
    storage_changed = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("storageSettingsPage")
        self._snapshot: Optional[dict] = None
        self._busy = False
        self._req_seq = 0
        self._pending = 0

        relay = _storage_relay()
        relay.snapshot_ready.connect(self._on_snapshot_ready)
        relay.action_finished.connect(self._on_action_finished)
        self._token = next(_page_tokens)

        self.run_in_background: Callable[[Callable[[], None]], None] = (
            lambda work: threading.Thread(
                target=work, name="settings-storage", daemon=True
            ).start()
        )

        self._build_ui()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(12)

        # 1. Main Save Folder Tile
        self.main_tile = InfoTile(
            "Main save folder",
            "Choose one folder for all local recordings, meetings, and walkthroughs. "
            "Leave on default to store them inside OpenWhisper's data folder.",
            design_icon("box-blue.svg"),
        )
        self.main_tile.setProperty("tileId", "storageMainTile")
        self.main_tile.set_body_indented(False)

        self.main_row_frame = QFrame()
        self.main_row_frame.setObjectName("hostFoldersList")
        self.main_row_frame.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        main_frame_col = QVBoxLayout(self.main_row_frame)
        main_frame_col.setContentsMargins(0, 0, 0, 0)
        main_frame_col.setSpacing(0)

        main_inner = QFrame()
        main_inner.setObjectName("hostFolderRow")
        main_inner.setProperty("first", True)
        main_inner.setProperty("last", True)
        main_inner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        inner_col = QVBoxLayout(main_inner)
        inner_col.setContentsMargins(14, 11, 14, 11)
        inner_col.setSpacing(6)

        self.main_title_label = WrappedLabel("Save location")
        self.main_title_label.setObjectName("hostSubcardTitle")

        self.main_badge = QLabel("Default")
        self.main_badge.setObjectName("hostClientBadge")
        self.main_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        set_style_property(self.main_badge, "status", "offline")

        inner_col.addWidget(_AdaptiveRow([(self.main_title_label, 1), (self.main_badge, 0)], spacing=8))

        self.main_path_label = ElidingLabel("", mode=Qt.TextElideMode.ElideMiddle)
        self.main_path_label.setObjectName("hostFolderPath")
        self.main_path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self.main_change_button = _host_row_button(
            "Change folder…", object_name="storageMainChangeButton"
        )
        self.main_change_button.clicked.connect(self._change_main_folder)

        self.main_open_button = _host_row_button(
            "Open folder", object_name="storageMainOpenButton"
        )
        self.main_open_button.clicked.connect(self._open_main_folder)

        self.main_reset_button = _host_row_button(
            "Reset to default", object_name="storageMainResetButton"
        )
        self.main_reset_button.clicked.connect(self._reset_main_folder)
        self.main_reset_button.setEnabled(False)

        main_actions = _row_actions_strip(
            (self.main_change_button, self.main_open_button, self.main_reset_button), spacing=6
        )
        inner_col.addWidget(_AdaptiveRow([(self.main_path_label, 1), (main_actions, 0)], spacing=8))
        main_frame_col.addWidget(main_inner)
        self.main_tile.add_body(self.main_row_frame)

        self.status_label = WrappedLabel("")
        self.status_label.setObjectName("hostActionStatus")
        self.status_label.hide()
        self.main_tile.add_body(self.status_label)
        outer.addWidget(self.main_tile)

        # 2. Individual Folders Tile
        self.folders_tile = InfoTile(
            "Individual folders",
            "Override where dictation recordings, meetings, or walkthroughs are saved independently.",
            design_icon("file-music-blue.svg"),
        )
        self.folders_tile.setProperty("tileId", "storageFoldersTile")
        self.folders_tile.set_body_indented(False)

        self.folders_list = QFrame()
        self.folders_list.setObjectName("hostFoldersList")
        self.folders_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        folders_col = QVBoxLayout(self.folders_list)
        folders_col.setContentsMargins(0, 0, 0, 0)
        folders_col.setSpacing(0)

        self.folder_rows: Dict[str, _LocalFolderRow] = {}
        keys = ("recordings", "meetings", "captures")
        for idx, key in enumerate(keys):
            row = _LocalFolderRow(
                key,
                on_change=self._change_category_folder,
                on_open=_open_local_folder,
                on_reset=self._reset_category_folder,
                first=(idx == 0),
                last=(idx == len(keys) - 1),
            )
            self.folder_rows[key] = row
            folders_col.addWidget(row)

        self.folders_tile.add_body(self.folders_list)
        outer.addWidget(self.folders_tile)

        # 3. Host Mode Storage Cross-Link (full desktop builds only)
        self.host_link_tile = InfoTile(
            "Host Mode client folders",
            "When sharing this computer as a host, you can set a main save folder for all paired "
            "clients and override save locations for individual clients.",
            design_icon("server-blue.svg"),
        )
        self.host_link_tile.setProperty("tileId", "storageHostLinkTile")
        self.host_link_tile.set_body_indented(False)
        self.open_host_mode_button = neutral_button(Button("Manage host client folders…"))
        self.open_host_mode_button.setObjectName("storageOpenHostModeButton")
        self.open_host_mode_button.clicked.connect(lambda: self.navigate_requested.emit(HOST_MODE))
        link_row = _FlowBox(object_name="hostFlowRow", spacing=8)
        link_row.add_widget(self.open_host_mode_button)
        self.host_link_tile.add_body(link_row)
        self.host_link_tile.setVisible(not remote_invite.is_client_only_edition())
        outer.addWidget(self.host_link_tile)

        self.refresh_now()

    # ---- Lifecycle ----

    def on_shown(self) -> None:
        self.refresh()

    @property
    def snapshot(self) -> Optional[dict]:
        return self._snapshot

    def wait_for_idle(self, timeout: float = 3.0) -> bool:
        app = QApplication.instance()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            if self._pending <= 0 and not self._busy:
                return True
            time.sleep(0.01)
        if app is not None:
            app.processEvents()
        return self._pending <= 0 and not self._busy

    def refresh_now(self) -> dict:
        snap = storage_paths.describe_local_storage()
        self._apply_snapshot(snap)
        return snap

    def refresh(self) -> None:
        self._req_seq += 1
        seq = self._req_seq
        token = self._token
        ready_signal = _storage_relay().snapshot_ready
        self._pending += 1

        def work() -> None:
            try:
                result: object = storage_paths.describe_local_storage()
            except Exception as exc:
                logger.warning("Could not inspect local storage folders", exc_info=True)
                result = exc
            ready_signal.emit(token, seq, result)

        self.run_in_background(work)

    def _on_snapshot_ready(self, token: int, seq: int, payload: object) -> None:
        if token != self._token:
            return
        self._pending = max(0, self._pending - 1)
        if seq != self._req_seq:
            return
        if isinstance(payload, dict):
            self._apply_snapshot(payload)

    def _on_action_finished(self, token: int, message: str, changed: bool) -> None:
        if token != self._token:
            return
        self._busy = False
        self._show_status(message)
        self.refresh()
        if changed:
            self.storage_changed.emit()

    def _apply_snapshot(self, snap: dict) -> None:
        self._snapshot = snap
        main_dir = str(snap.get("main_directory") or "")
        default_root = str(snap.get("default_root") or "")
        effective_main = main_dir or default_root

        if main_dir:
            self.main_badge.setText("Custom folder")
            set_style_property(self.main_badge, "status", "connected")
            self.main_path_label.setText(main_dir)
            self.main_path_label.setToolTip(main_dir)
        else:
            self.main_badge.setText("Default")
            set_style_property(self.main_badge, "status", "offline")
            self.main_path_label.setText(f"{default_root} (default)")
            self.main_path_label.setToolTip(default_root)

        self.main_change_button.setEnabled(not self._busy)
        self.main_open_button.setEnabled(not self._busy)
        self.main_reset_button.setEnabled(bool(main_dir) and not self._busy)
        self._effective_main_path = effective_main

        for spec in snap.get("folders") or ():
            row = self.folder_rows.get(spec.key)
            if row is not None:
                row.apply_spec(spec, busy=self._busy)

    def _show_status(self, text: str) -> None:
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))

    # ---- User Actions ----

    def _open_main_folder(self) -> None:
        path = getattr(self, "_effective_main_path", "") or storage_paths.default_recordings_dir()
        _open_local_folder(path)

    def _change_main_folder(self) -> None:
        if self._busy:
            return
        start = storage_paths.save_directory() or storage_paths.default_recordings_dir()
        if not os.path.isdir(start):
            start = os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(
            self, "Choose main save folder", start
        )
        if not chosen:
            return
        self._apply_main_folder(chosen)

    def _reset_main_folder(self) -> None:
        if self._busy or not storage_paths.save_directory():
            return
        self._apply_main_folder("")

    def _apply_main_folder(self, raw_path: str) -> None:
        try:
            normalized = (
                storage_paths.ensure_writable_directory(raw_path)
                if raw_path.strip()
                else ""
            )
        except ValueError as exc:
            show_warning_dialog(self.window(), "Invalid save folder", exc)
            return

        current_main = storage_paths.save_directory()
        if storage_paths.same_path(current_main, normalized) or (not current_main and not normalized):
            return

        snap = self._snapshot or storage_paths.describe_local_storage()
        inheriting = [s for s in snap.get("folders") or () if s.source != "custom"]
        total_items = sum(s.usage.item_count for s in inheriting)
        total_bytes = sum(s.usage.total_bytes for s in inheriting)
        target_display = normalized or str(snap.get("default_root") or "the default folder")

        move_existing = False
        if total_items > 0:
            custom_count = len([s for s in snap.get("folders") or () if s.source == "custom"])
            extra = (
                f"{custom_count} folder(s) with a custom override will stay where they are."
                if custom_count
                else "Subfolders for recordings, meetings, and captures will be created inside."
            )
            choice = ask_move_existing_files(
                self.window(),
                title="Change main save folder",
                summary_text=(
                    f"You currently have {_plural(total_items, 'saved item', 'saved items')} "
                    f"({format_file_size(total_bytes)}) using the main location."
                ),
                target_path=target_display,
                extra_note=extra,
            )
            if choice is None:
                return
            move_existing = choice

        self._busy = True
        self._apply_snapshot(snap)
        self._show_status("Moving files…" if move_existing else "Updating save folder…")
        token = self._token
        done = _storage_relay().action_finished

        def work() -> None:
            try:
                res = storage_paths.apply_local_save_directory(
                    normalized, move_existing=move_existing
                )
                moved_total = (
                    int(res.get("moved_recordings") or 0)
                    + int(res.get("moved_meetings") or 0)
                    + int(res.get("moved_captures") or 0)
                )
                if not normalized:
                    msg = (
                        f"Reset to default save folder and moved {moved_total} item(s)."
                        if moved_total
                        else "Reset to default save folder."
                    )
                elif moved_total:
                    msg = f"Save folder set to {normalized} ({moved_total} item(s) moved)."
                else:
                    msg = f"Save folder set to {normalized}."
                done.emit(token, msg, True)
            except Exception as exc:
                logger.warning("Failed to update main save folder", exc_info=True)
                done.emit(token, f"Could not change save folder: {exc}", False)

        self.run_in_background(work)

    def _change_category_folder(self, category: str) -> None:
        if self._busy:
            return
        row = self.folder_rows.get(category)
        start = row._current_path if row is not None and os.path.isdir(row._current_path) else os.path.expanduser("~")
        label = _CATEGORY_META[category][0]
        chosen = QFileDialog.getExistingDirectory(
            self, f"Choose {label.lower()} folder", start
        )
        if not chosen:
            return
        self._apply_category_folder(category, chosen)

    def _reset_category_folder(self, category: str) -> None:
        if self._busy:
            return
        self._apply_category_folder(category, "")

    def _apply_category_folder(self, category: str, raw_path: str) -> None:
        try:
            normalized = (
                storage_paths.ensure_writable_directory(raw_path)
                if raw_path.strip()
                else ""
            )
        except ValueError as exc:
            show_warning_dialog(self.window(), "Invalid save folder", exc)
            return

        label, _, _, singular, plural = _CATEGORY_META[category]
        snap = self._snapshot or storage_paths.describe_local_storage()
        spec = next((s for s in snap.get("folders") or () if s.key == category), None)
        if spec is not None and normalized and storage_paths.same_path(spec.path, normalized):
            return

        target_display = normalized or (
            os.path.join(snap["main_directory"], category)
            if snap.get("main_directory")
            else (spec.default_path if spec else "the default folder")
        )
        move_existing = False
        if spec is not None and spec.usage.item_count > 0:
            choice = ask_move_existing_files(
                self.window(),
                title=f"Change {label.lower()} folder",
                summary_text=(
                    f"This folder currently has {_plural(spec.usage.item_count, singular, plural)} "
                    f"({format_file_size(spec.usage.total_bytes)})."
                ),
                target_path=target_display,
            )
            if choice is None:
                return
            move_existing = choice

        self._busy = True
        self._apply_snapshot(snap)
        self._show_status(f"Moving {label.lower()}…" if move_existing else f"Updating {label.lower()} folder…")
        token = self._token
        done = _storage_relay().action_finished

        def work() -> None:
            try:
                res = storage_paths.apply_local_category_directory(
                    category, normalized, move_existing=move_existing
                )
                moved = int(res.get("moved") or 0)
                active = str(res.get("path") or target_display)
                if not normalized:
                    msg = (
                        f"Reset {label.lower()} folder to {active} ({moved} moved)."
                        if moved
                        else f"Reset {label.lower()} folder to {active}."
                    )
                elif moved:
                    msg = f"{label} folder set to {active} ({moved} moved)."
                else:
                    msg = f"{label} folder set to {active}."
                done.emit(token, msg, True)
            except Exception as exc:
                logger.warning("Failed to update %s folder", category, exc_info=True)
                done.emit(token, f"Could not change {label.lower()} folder: {exc}", False)

        self.run_in_background(work)
