"""UI and integration tests for Settings → Models & storage → Host Mode."""
from __future__ import annotations

import gc
import hashlib
import json
import os
import shutil
import wave
import weakref
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication, QDialog, QMessageBox

from meeting.persist.repository import SqlMeetingRepository
from services.storage.database import DatabaseManager
from services.remote_asr import settings as remote_settings
from services.remote_asr.client import RemoteConnection, pair_with_host
from services.remote_asr.service import RemoteEngineService
from services.remote_records import storage_inspector
from services.remote_records.host_store import file_sha256
from services.remote_records.kinds import (
    DictationRecords,
    MeetingRecords,
    WalkthroughRecords,
)
from services.remote_records.storage_inspector import BYTES_PER_GB
from services.settings import SettingsKey, settings_manager
from tests.fakes.remote import FakeEngine, no_real_tailscale  # noqa: F401
from ui_qt.dialogs.settings_destinations import (
    HOST_MODE,
    REMOTE_ENGINE,
    resolve_destination,
)
from ui_qt.dialogs.settings_dialog import SettingsDialog
from ui_qt.dialogs.settings_host_mode import HostModeSettingsPage
from ui_qt.dialogs.settings_remote import _stored_phrase
from ui_qt.ui_controller import UIController
from ui_qt.utils.palette import DARK_PALETTE, LIGHT_PALETTE, set_current_palette
from ui_qt.widgets.host_dashboard import HOST_MODE_DESTINATION, HostDashboard

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x22" * 64


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _pump(qapp, cycles: int = 6) -> None:
    for _ in range(cycles):
        qapp.processEvents()


def _wav(path: Path, seconds: float = 0.25, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = (0.1 * np.sin(np.arange(int(seconds * rate)) / 8) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(samples.tobytes())
    return path


def _add_dictation(dict_kind: DictationRecords, tmp_path: Path, rid: str, dev: dict) -> int:
    stage = tmp_path / f"stage-{rid}"
    wav = _wav(stage / "audio" / f"{rid}.wav")
    size = wav.stat().st_size
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "kind": "dictation",
        "format": 1,
        "entry": {
            "id": rid,
            "text": "Client dictation",
            "raw_text": "Client dictation",
            "timestamp": now,
            "model": "parakeet-v3",
            "transcription_time": 0.1,
            "audio_duration": 0.25,
            "file_size": size,
            "cleanup_provider": None,
            "cleanup_model": None,
            "source_name": None,
            "title": None,
        },
        "entry_ext": {},
        "audio": f"audio/{rid}.wav",
    }
    dict_kind.import_record(rid, str(stage), record, dev)
    return size


def _add_walkthrough(wt_kind: WalkthroughRecords, tmp_path: Path, rid: str, dev: dict) -> int:
    src = tmp_path / f"wt-src-{rid}" / rid
    src.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": 1,
        "started_at": "2026-12-02T12:00:00",
        "duration_s": 10.0,
        "number": 1,
        "sections": [{"text": "Step one", "shot": "shot-1.png", "kept_at_s": 1.0, "notes": []}],
    }
    (src / "walkthrough.json").write_text(json.dumps(manifest), encoding="utf-8")
    (src / "walkthrough.md").write_text("# Guide\n\nStep one\n", encoding="utf-8")
    (src / "walkthrough.pdf").write_bytes(b"%PDF-1.4\n%test\n")
    (src / "shot-1.png").write_bytes(PNG_BYTES)
    local_wt = WalkthroughRecords(str(src.parent))
    bundle = local_wt.bundle(None, rid)
    stage = tmp_path / f"wt-stage-{rid}"
    for rel_name, file_path in bundle.files.items():
        dst = stage / Path(*rel_name.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, dst)
    wt_kind.import_record(rid, str(stage), bundle.record, dev)
    return wt_kind.summary(dev["id"])["bytes"]


@pytest.fixture
def host_env(tmp_path, monkeypatch):
    root = tmp_path / "host_ui_env"
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "openwhisper.db"
    db = DatabaseManager(db_path=str(db_path))
    repo = SqlMeetingRepository(db=db)
    recordings_dir = root / "recordings"
    meetings_dir = root / "meetings"
    captures_dir = root / "captures"
    records_root = root / "remote_records"
    cache_dir = root / "invite_cache"

    monkeypatch.setattr(
        storage_inspector,
        "default_invite_cache_dir",
        lambda: cache_dir,
    )

    dict_kind = DictationRecords(str(recordings_dir), database=db)
    meet_kind = MeetingRecords(str(meetings_dir), repository=repo)
    wt_kind = WalkthroughRecords(str(captures_dir))

    # Parallel workers may already own the default port. Let the OS assign
    # one at bind time and use the actual port reported by host_state().
    monkeypatch.setattr(remote_settings, "host_port", lambda: 0)
    service = RemoteEngineService(
        lambda: None,
        identity_dir=str(root / "identity"),
        records_root=str(records_root),
        bind="127.0.0.1",
        extra_record_kinds={
            "dictation": dict_kind,
            "meeting": meet_kind,
            "walkthrough": wt_kind,
        },
    )
    fake_engine = FakeEngine()
    monkeypatch.setattr(service, "_engine", lambda: fake_engine)

    yield SimpleNamespace(
        root=root,
        db=db,
        db_path=db_path,
        repo=repo,
        recordings_dir=recordings_dir,
        meetings_dir=meetings_dir,
        captures_dir=captures_dir,
        records_root=records_root,
        cache_dir=cache_dir,
        dict_kind=dict_kind,
        meet_kind=meet_kind,
        wt_kind=wt_kind,
        service=service,
    )

    settings_manager.save_setting(SettingsKey.REMOTE_HOST_ENABLED, False)
    settings_manager.save_setting(SettingsKey.REMOTE_HOST_KEEP_RECORDS, False)
    settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_STORAGE_GB, 0)
    settings_manager.save_setting(SettingsKey.REMOTE_HOST_MAX_CLIENT_STORAGE_GB, 0)
    service.shutdown()
    db.close()


# ---- 1. Stored Phrase & Destination Aliases ----


def test_stored_phrase_includes_walkthroughs_and_destination_aliases():
    assert resolve_destination("host_mode") == HOST_MODE
    assert resolve_destination("host_storage") == HOST_MODE
    assert resolve_destination("client_storage") == HOST_MODE

    assert _stored_phrase({}) == ""
    assert _stored_phrase({"walkthrough": {"count": 1, "bytes": 2048}}) == "1 walkthrough (2.0 KB)"
    assert (
        _stored_phrase(
            {
                "dictation": {"count": 4, "bytes": 1024},
                "walkthrough": {"count": 2, "bytes": 3072},
            }
        )
        == "4 dictations and 2 walkthroughs (4.0 KB)"
    )
    assert (
        _stored_phrase(
            {
                "dictation": {"count": 12, "bytes": 1024},
                "meeting": {"count": 3, "bytes": 1024},
                "walkthrough": {"count": 2, "bytes": 2048},
            }
        )
        == "12 dictations, 3 meetings and 2 walkthroughs (4.0 KB)"
    )


# ---- 2. SettingsDialog Routing, Search (Ctrl+K) & Cross-Links ----


def test_settings_dialog_host_mode_routing_search_and_cross_links(qapp, host_env):
    service = host_env.service
    service.set_host_enabled(True)
    host_port = service.host_state()["port"]
    pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Laptop One")

    dialog = SettingsDialog(background_cache_scan=False)
    dashboard_opens = []
    dialog.on_open_host_dashboard = lambda: dashboard_opens.append(True)
    dialog.remote_section.bind(service)
    dialog.bind_remote_service(service)

    try:
        with patch.object(SettingsDialog, "_fit_to_screen", lambda self: None):
            dialog.show()
        _pump(qapp)

        # Before HOST_MODE is built, rail value reflects bound service and Ctrl+K search finds it!
        assert HOST_MODE not in dialog._built_pages
        assert dialog.rail.value(HOST_MODE) == "Sharing · 1 paired"

        entries = dialog._search_index()
        host_entries = [e for e in entries if e.destination == HOST_MODE]
        titles = {e.title for e in host_entries}
        assert "Host Mode" in titles
        assert "Disk fullness & storage limits" in titles
        assert "Folders stored on this host" in titles
        assert "Paired clients & per-client storage" in titles

        # Activating the folders search entry builds HOST_MODE, selects it, and highlights target tile!
        folders_entry = next(
            e for e in host_entries if e.target_name == "host_folders_tile"
        )
        dialog._on_search_activated(folders_entry)
        _pump(qapp, 10)
        assert HOST_MODE in dialog._built_pages
        assert dialog.rail.current_key() == HOST_MODE
        assert dialog.page_crumb.text() == "MODELS & STORAGE"
        assert dialog.page_title.text() == "Host Mode"
        assert dialog.host_folders_tile.property("searchHit") is True

        dialog.host_mode_page.wait_for_idle()
        _pump(qapp)

        # Cross-link: "Sharing & AI settings…" jumps to REMOTE_ENGINE Share tab (index 1).
        dialog.host_mode_page.all_sharing_button.click()
        _pump(qapp)
        assert dialog.rail.current_key() == REMOTE_ENGINE
        assert dialog.remote_section.tabs.currentIndex() == 1

        # Cross-link back: RemoteEngineSection's "Host storage & folders…" jumps to HOST_MODE.
        dialog.remote_section.open_host_mode_action.trigger()
        _pump(qapp)
        assert dialog.rail.current_key() == HOST_MODE

        # Cross-link: "Open Host Mode view" fires dialog.on_open_host_dashboard.
        dialog.host_mode_page.open_dashboard_button.click()
        assert dashboard_opens == [True]
    finally:
        dialog.close()


def test_host_dashboard_storage_link_and_ui_controller_callback(qapp, host_env):
    dashboard = HostDashboard()
    dashboard.run_in_background = lambda work: work()
    dashboard.bind(host_env.service)
    dashboard.refresh()
    try:
        requested = []
        dashboard.settings_requested.connect(requested.append)
        dashboard.storage_link.click()
        dashboard.manage_link.click()
        assert requested == [HOST_MODE_DESTINATION, REMOTE_ENGINE]
    finally:
        dashboard.close()

    fake_window = Mock()
    stand_in = SimpleNamespace(main_window=fake_window)
    UIController._open_host_dashboard_from_settings(stand_in)
    fake_window.set_host_mode.assert_called_once_with(True)
    fake_window.show.assert_called_once()
    fake_window.raise_.assert_called_once()
    fake_window.activateWindow.assert_called_once()


# ---- 3. Full Page Rendering, Quotas, Cleanup, Orphans & Theme Painting ----


def test_host_mode_page_renders_clients_folders_quotas_cleanup_and_orphans(
    qapp, host_env, tmp_path, monkeypatch
):
    service = host_env.service
    service.set_keep_records(True)
    service.set_host_enabled(True)
    host_port = service.host_state()["port"]

    paired_a = pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Dev Laptop")
    paired_b = pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Old Mini")

    conn = RemoteConnection("127.0.0.1", host_port, paired_a.token, paired_a.fingerprint)
    conn.connect()

    page = HostModeSettingsPage()
    # Run background work inline for deterministic UI assertions.
    page.run_in_background = lambda work: work()
    try:
        dev_a = {"id": paired_a.device_id, "name": "Dev Laptop"}
        dev_b = {"id": paired_b.device_id, "name": "Old Mini"}
        _add_dictation(host_env.dict_kind, tmp_path, "d_lap_1", dev_a)
        _add_walkthrough(host_env.wt_kind, tmp_path, "2026-12-03_09-00-00", dev_a)

        # Orphaned records on Old Mini
        _add_dictation(host_env.dict_kind, tmp_path, "d_mini_1", dev_b)
        assert service.remove_device(paired_b.device_id, delete_records=False) is True

        # Stage temporary upload
        store = service.record_store()
        payload = b"z" * 1024
        store.begin(paired_a.device_id, "dictation", "stg_1", {"files": 2, "bytes": 2048})
        store.put(
            paired_a.device_id,
            "dictation",
            "stg_1",
            {
                "name": "audio/chunk.wav",
                "size": 2000,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "offset": 0,
            },
            payload,
        )

        # Populate invite cache
        host_env.cache_dir.mkdir(parents=True, exist_ok=True)
        cached_exe = host_env.cache_dir / "OpenWhisper-Client-Setup-1.0.0.exe"
        cached_exe.write_bytes(b"MZ" + b"\x00" * 2048)
        (host_env.cache_dir / "SHA256SUMS.txt").write_text(
            f"{file_sha256(str(cached_exe))}  {cached_exe.name}\n",
            encoding="utf-8",
        )

        # Low free space (< 5 GiB usable) triggers low_space_warning_label
        FakeUsage = namedtuple("usage", ["total", "used", "free"])
        monkeypatch.setattr(
            storage_inspector.shutil,
            "disk_usage",
            lambda _p: FakeUsage(80 * BYTES_PER_GB, 77 * BYTES_PER_GB, 3 * BYTES_PER_GB),
        )

        page.show()
        page.resize(900, 700)
        page.bind(service)
        page.refresh_now()
        _pump(qapp)

        assert "Sharing Fake Parakeet" in page.sharing_status_label.text()
        assert page.paired_stat.value_label.text() == "1"
        assert "1 connected now" in page.paired_stat.detail_label.text()
        assert page.records_stat.value_label.text() == "3"
        assert "1 unpaired owner" in page.records_stat.detail_label.text()
        assert not page.low_space_warning_label.isHidden()
        assert "Low disk space" in page.low_space_warning_label.text()

        # Verify HostCapacityBar paints cleanly under both Dark and Light palettes.
        prev_palette = storage_inspector  # keep import used
        assert prev_palette is not None
        for pal in (DARK_PALETTE, LIGHT_PALETTE):
            set_current_palette(pal)
            pix = page.capacity_bar.grab()
            assert not pix.isNull()
        set_current_palette(DARK_PALETTE)
        assert page.capacity_bar.segments_data()["client"] > 0

        # Verify client card & orphan card rendered.
        assert paired_a.device_id in page.client_cards
        lap_card = page.client_cards[paired_a.device_id]
        assert lap_card.badge_label.text() == "Connected now"
        assert "Dictations: 1" in lap_card.breakdown_label.text()
        assert "Walkthroughs: 1" in lap_card.breakdown_label.text()
        assert "Staged: 1 upload" in lap_card.breakdown_label.text()

        assert not page.orphaned_box.isHidden()
        assert paired_b.device_id in page.orphan_cards

        # Changing quota spinboxes and keep_records switch updates service settings immediately.
        page.max_storage_spin.setValue(40)
        page.max_client_storage_spin.setValue(10)
        page.keep_records_switch.setChecked(False)
        assert remote_settings.host_max_storage_gb() == 40
        assert remote_settings.host_max_client_storage_gb() == 10
        assert remote_settings.host_keeps_records() is False

        page.refresh_now()
        assert not page.quota_bar_box.isHidden()
        assert "40.0 GB" in page.quota_bar_label.text()

        # Clean temporary files button frees staging folder and disables button once empty.
        assert page.clean_temp_button is not None and page.clean_temp_button.isEnabled()
        page.clean_temp_button.click()
        _pump(qapp)
        assert store.staged_usage() == (0, 0)
        assert not page.clean_temp_button.isEnabled()
        assert "Cleaned" in page.action_status_label.text()

        # Clear invite cache button deletes cached files and disables button once empty.
        assert page.clear_cache_button is not None and page.clear_cache_button.isEnabled()
        page.clear_cache_button.click()
        _pump(qapp)
        assert not cached_exe.exists()
        assert not page.clear_cache_button.isEnabled()
        assert "Cleared" in page.action_status_label.text()

        # Copy path copies folder path to clipboard; Open folder invokes QDesktopServices.
        opened_urls = []
        monkeypatch.setattr(
            "ui_qt.dialogs.settings_host_mode.QDesktopServices.openUrl",
            lambda url: opened_urls.append(url.toLocalFile()) or True,
        )
        page.folder_rows["database"].copy_button.click()
        assert QApplication.clipboard().text() == str(host_env.db_path)
        page.folder_rows["database"].open_button.click()
        assert [Path(p) for p in opened_urls] == [host_env.root]

        # Delete orphaned records after confirmation.
        monkeypatch.setattr(
            QMessageBox,
            "question",
            lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
        )
        page.orphan_cards[paired_b.device_id].delete_button.click()
        _pump(qapp)
        assert service.recoverable_record_owners() == []
        assert page.orphaned_box.isHidden()

        # Create a second orphan and test recovery to paired_a!
        paired_c = pair_with_host("127.0.0.1", host_port, service.open_pairing(), "Travel Air")
        _add_dictation(
            host_env.dict_kind, tmp_path, "d_air_1", {"id": paired_c.device_id, "name": "Travel Air"}
        )
        service.remove_device(paired_c.device_id, delete_records=False)
        page.refresh_now()
        assert paired_c.device_id in page.orphan_cards

        monkeypatch.setattr(QDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
        page.orphan_cards[paired_c.device_id].recover_button.click()
        _pump(qapp)
        assert page.orphaned_box.isHidden()
        assert paired_c.device_id in page.client_cards[paired_a.device_id].client.record_owner_ids
    finally:
        conn.close()
        page.close()


def test_host_mode_relay_drops_destroyed_page_cleanly(qapp, host_env):
    from PyQt6.QtCore import QCoreApplication, QEvent

    page = HostModeSettingsPage()
    page.bind(host_env.service)
    ref = weakref.ref(page)
    token = page._token
    page.close()
    page.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    # PyQt releases lambda connections by a queued call, then deleteLater.
    _pump(qapp, 4)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    del page
    gc.collect()
    assert ref() is None
    # Emitting on the relay for an expired page token must be a harmless no-op.
    from ui_qt.dialogs.settings_host_mode import _host_mode_relay

    _host_mode_relay().service_event.emit(token, "state")
    _host_mode_relay().action_finished.emit(token, "done")
    _pump(qapp, 4)


@pytest.mark.usefixtures("isolated_app_theme")
def test_host_mode_populated_cards_fit_across_font_scales_and_widths(
    qapp, host_env, tmp_path
):
    from PyQt6.QtWidgets import QAbstractButton, QComboBox, QLineEdit

    from ui_qt.utils.font_scale import apply_ui_font_scale
    from ui_qt.utils.theme_manager import ThemeManager

    service = host_env.service
    service.set_host_enabled(True)
    port = service.host_state()["port"]
    p1 = pair_with_host("127.0.0.1", port, service.open_pairing(), "Engineering Workstation")
    p2 = pair_with_host("127.0.0.1", port, service.open_pairing(), "Archived Notebook")
    _add_dictation(
        host_env.dict_kind, tmp_path, "d_fit_1", {"id": p1.device_id, "name": "Engineering Workstation"}
    )
    _add_dictation(
        host_env.dict_kind, tmp_path, "d_fit_2", {"id": p2.device_id, "name": "Archived Notebook"}
    )
    service.remove_device(p2.device_id, delete_records=False)

    manager = ThemeManager()
    dialog = SettingsDialog(background_cache_scan=False)
    dialog.bind_remote_service(service)
    try:
        with patch.object(SettingsDialog, "_fit_to_screen", lambda self: None):
            dialog.show()
        dialog.select_destination(HOST_MODE)
        dialog.host_mode_page.refresh_now()
        page = dialog._pages[HOST_MODE]
        for scale in (100, 115, 130, 100):
            apply_ui_font_scale(scale, app=qapp, theme_manager=manager)
            for width in (800, 1100):
                dialog.resize(width, 600)
                _pump(qapp, 8)
                controls = (
                    page.findChildren(QAbstractButton)
                    + page.findChildren(QComboBox)
                    + page.findChildren(QLineEdit)
                )
                for control in controls:
                    if not control.isVisible():
                        continue
                    assert control.mapTo(page, control.rect().topLeft()).x() >= 0, (
                        scale, width, control.objectName()
                    )
                    assert control.mapTo(page, control.rect().bottomRight()).x() < page.width(), (
                        scale, width, control.objectName()
                    )
    finally:
        dialog.close()


def test_host_mode_polish_framed_rows_badges_and_theme_tokens(qapp, host_env):
    from PyQt6.QtCore import QPointF, Qt
    from PyQt6.QtGui import QMouseEvent

    theme_path = Path(__file__).resolve().parents[1] / "ui_qt" / "styles" / "theme.qss"
    theme = theme_path.read_text(encoding="utf-8")
    for selector in (
        "QFrame#hostOverviewBanner",
        "QLabel#hostOverviewBadge",
        "QLabel#hostCapChip",
        "QFrame#hostControlsList",
        "QFrame#hostControlRow",
        "QFrame#hostFoldersList",
        "QFrame#hostFolderRow",
        "QFrame#hostClientsList",
        "QFrame#hostClientRow",
        "QLabel#hostFolderSizeBadge",
        'QPushButton[hostRowAction="neutral"]',
        'QPushButton[hostRowAction="danger"]',
        "QWidget#hostOverviewStatusRow",
        "QWidget#hostAdaptiveRow",
    ):
        assert selector in theme
    # Both dark and light palettes must resolve every token cleanly.
    DARK_PALETTE.resolve(theme)
    LIGHT_PALETTE.resolve(theme)

    service = host_env.service
    page = HostModeSettingsPage()
    page.run_in_background = lambda work: work()
    try:
        page.bind(service)
        page.refresh_now()
        _pump(qapp)

        # Escaped ampersand so Qt renders literal '&' instead of a mnemonic space.
        assert page.all_sharing_button.text() == "Sharing && AI settings…"

        # Overview banner and badge reflect off -> running transitions.
        assert page.overview_banner.property("status") == "off"
        assert page.status_badge.text() == "Off"
        assert page.cap_chips["keep_records"].property("active") is False

        # Folder rows carry first/last framing properties and hide empty mini bars.
        rows = list(page.folder_rows.values())
        assert rows[0].property("first") is True
        assert rows[0].property("last") is False
        assert rows[-1].property("first") is False
        assert rows[-1].property("last") is True
        assert rows[0].bar.isHidden()

        # Clicking the clickable "Keep records for paired computers" control row toggles the switch.
        keep_row = page.keep_records_switch.parentWidget()
        assert keep_row.objectName() == "hostControlRow"
        assert keep_row.property("clickable") is True
        assert not page.keep_records_switch.isChecked()
        press = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress,
            QPointF(8.0, 8.0),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        keep_row.mousePressEvent(press)
        assert page.keep_records_switch.isChecked()

        service.set_host_enabled(True)
        page.refresh_now()
        _pump(qapp)
        assert page.overview_banner.property("status") == "running"
        assert page.status_badge.text() == "Running"
        assert page.cap_chips["keep_records"].property("active") is True
    finally:
        page.close()

