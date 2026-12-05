"""UI tests for Storage & folders page, Recording save-folder shortcut, and Host Mode folder overrides."""
from __future__ import annotations

import os
import wave
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication

from meeting.persist.repository import SqlMeetingRepository
from services.storage import storage_paths
from services.storage.database import DatabaseManager
from services.remote_asr.service import RemoteEngineService
from services.remote_records.kinds import (
    DictationRecords,
    MeetingRecords,
    WalkthroughRecords,
)
from tests.fakes.remote import FakeEngine, no_real_tailscale  # noqa: F401
from ui_qt.dialogs.settings_destinations import (
    RECORDING,
    STORAGE,
    resolve_destination,
)
from ui_qt.dialogs.settings_dialog import SettingsDialog
from ui_qt.dialogs.settings_host_mode import HostModeSettingsPage
from ui_qt.dialogs.settings_storage import StorageSettingsPage


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _wav(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    samples = (0.1 * np.sin(np.arange(4000) / 8) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(samples.tobytes())
    return path


def test_storage_destination_aliases_and_dialog_search(qapp, tmp_path):
    assert resolve_destination("storage") == STORAGE
    assert resolve_destination("save_directory") == STORAGE
    assert resolve_destination("save_folders") == STORAGE
    assert resolve_destination("storage_folders") == STORAGE

    dialog = SettingsDialog(get_loaded_model=lambda: None, background_cache_scan=False)
    try:
        assert dialog.rail.value(STORAGE) == "Default"
        entries = dialog._search_index()
        storage_entries = [e for e in entries if e.destination == STORAGE]
        assert storage_entries

        dialog.select_destination(STORAGE)
        assert STORAGE in dialog._built_pages
        assert dialog.rail.current_key() == STORAGE
        assert dialog.page_crumb.text() == "MODELS & STORAGE"
        assert isinstance(dialog.storage_page, StorageSettingsPage)

        # Cross-link from Recording page opens STORAGE
        dialog.select_destination(RECORDING)
        assert storage_paths.recordings_dir() in dialog.recordings_folder_label.text()
        dialog.open_storage_settings_button.click()
        assert dialog.rail.current_key() == STORAGE
    finally:
        dialog.close()


def test_storage_page_change_and_reset_main_and_category_folders(qapp, tmp_path):
    page = StorageSettingsPage()
    page.run_in_background = lambda work: work()
    try:
        page.refresh_now()
        assert page.main_badge.text() == "Default"
        assert not page.main_reset_button.isEnabled()

        # Change main save folder
        main_target = tmp_path / "AllLocalFiles"
        with patch(
            "ui_qt.dialogs.settings_storage.QFileDialog.getExistingDirectory",
            return_value=str(main_target),
        ):
            page.main_change_button.click()
        page.wait_for_idle()

        assert storage_paths.same_path(storage_paths.save_directory(), str(main_target))
        assert page.main_badge.text() == "Custom folder"
        assert page.main_reset_button.isEnabled()
        assert page.folder_rows["recordings"].source_badge.text() == "From main folder"
        assert page.folder_rows["meetings"].source_badge.text() == "From main folder"
        assert page.folder_rows["captures"].source_badge.text() == "From main folder"

        # Override recordings folder individually
        rec_override = tmp_path / "CustomRecsOnly"
        with patch(
            "ui_qt.dialogs.settings_storage.QFileDialog.getExistingDirectory",
            return_value=str(rec_override),
        ):
            page.folder_rows["recordings"].change_button.click()
        page.wait_for_idle()

        assert storage_paths.same_path(storage_paths.recordings_dir(), str(rec_override))
        assert page.folder_rows["recordings"].source_badge.text() == "Custom"
        assert page.folder_rows["recordings"].reset_button.isEnabled()

        # Reset recordings override -> back to "From main folder"
        page.folder_rows["recordings"].reset_button.click()
        page.wait_for_idle()
        assert storage_paths.same_path(
            storage_paths.recordings_dir(), str(main_target / "recordings")
        )
        assert page.folder_rows["recordings"].source_badge.text() == "From main folder"
        assert not page.folder_rows["recordings"].reset_button.isEnabled()

        # Reset main folder -> back to Default
        page.main_reset_button.click()
        page.wait_for_idle()
        assert storage_paths.save_directory() == ""
        assert page.main_badge.text() == "Default"
        assert not page.main_reset_button.isEnabled()
    finally:
        page.close()


def test_host_mode_page_main_and_per_client_save_folders(qapp, tmp_path):
    root = tmp_path / "host_ui"
    root.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(db_path=str(root / "openwhisper.db"))
    repo = SqlMeetingRepository(db=db)
    dict_kind = DictationRecords(str(root / "recordings"), database=db)
    meet_kind = MeetingRecords(str(root / "meetings"), repository=repo)
    wt_kind = WalkthroughRecords(str(root / "captures"))

    service = RemoteEngineService(
        lambda: FakeEngine(),
        identity_dir=str(root / "identity"),
        records_root=str(root / "remote_records"),
        bind="127.0.0.1",
        extra_record_kinds={
            "dictation": dict_kind,
            "meeting": meet_kind,
            "walkthrough": wt_kind,
        },
    )
    page = HostModeSettingsPage()
    page.run_in_background = lambda work: work()
    try:
        dev_a, _ = service._registry.add("Studio Mac")
        dev_b, _ = service._registry.add("Field Laptop")

        # Seed one dictation for dev_a
        stage = tmp_path / "stage-d1"
        wav = _wav(stage / "audio" / "d1.wav")
        now = datetime.now(timezone.utc).isoformat()
        dict_kind.import_record(
            "d1",
            str(stage),
            {
                "kind": "dictation",
                "format": 1,
                "entry": {
                    "id": "d1",
                    "text": "hello",
                    "raw_text": "hello",
                    "timestamp": now,
                    "model": "parakeet-v3",
                    "transcription_time": 0.1,
                    "audio_duration": 0.25,
                    "file_size": wav.stat().st_size,
                    "cleanup_provider": None,
                    "cleanup_model": None,
                    "source_name": None,
                    "title": None,
                },
                "entry_ext": {},
                "audio": "audio/d1.wav",
            },
            dev_a,
        )

        page.bind(service)
        page.refresh_now()
        assert page.host_main_folder_badge.text() == "Default layout"
        assert not page.reset_host_folder_button.isEnabled()

        # 1. Set main client save folder via UI button (choosing Move files = True)
        host_hub = tmp_path / "HostHub"
        with (
            patch(
                "ui_qt.dialogs.settings_host_mode.QFileDialog.getExistingDirectory",
                return_value=str(host_hub),
            ),
            patch.object(page, "_ask_move_files", return_value=True),
        ):
            page.change_host_folder_button.click()
        page.wait_for_idle()

        assert storage_paths.same_path(storage_paths.host_save_directory(), str(host_hub))
        assert page.host_main_folder_badge.text() == "Custom main folder"
        assert page.reset_host_folder_button.isEnabled()
        assert (host_hub / dev_a["id"] / "recordings" / "d1.wav").is_file()
        assert page.client_cards[dev_a["id"]].folder_badge_label.text() == "Main client folder"
        assert page.client_cards[dev_b["id"]].folder_badge_label.text() == "Main client folder"

        # 2. Override individual save folder for dev_a
        studio_drive = tmp_path / "StudioDrive"
        with (
            patch(
                "ui_qt.dialogs.settings_host_mode.QFileDialog.getExistingDirectory",
                return_value=str(studio_drive),
            ),
            patch.object(page, "_ask_move_files", return_value=True),
        ):
            page.client_cards[dev_a["id"]].change_folder_button.click()
        page.wait_for_idle()

        assert storage_paths.same_path(
            storage_paths.client_custom_dir(dev_a["id"]), str(studio_drive)
        )
        assert (studio_drive / "recordings" / "d1.wav").is_file()
        assert page.client_cards[dev_a["id"]].folder_badge_label.text() == "Custom folder"
        assert page.client_cards[dev_a["id"]].reset_folder_button is not None
        assert page.client_cards[dev_b["id"]].folder_badge_label.text() == "Main client folder"

        # 3. Reset dev_a's individual folder -> moves back under HostHub
        with patch.object(page, "_ask_move_files", return_value=True):
            page.client_cards[dev_a["id"]].reset_folder_button.click()
        page.wait_for_idle()

        assert storage_paths.client_custom_dir(dev_a["id"]) == ""
        assert (host_hub / dev_a["id"] / "recordings" / "d1.wav").is_file()
        assert page.client_cards[dev_a["id"]].folder_badge_label.text() == "Main client folder"
        assert page.client_cards[dev_a["id"]].reset_folder_button is None
    finally:
        page.close()
        service.shutdown()
        db.close()
