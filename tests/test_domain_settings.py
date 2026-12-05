"""Tests for domain-sharded settings views and backward-compatible facade exports."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from services import settings as settings_facade
from services.ai.settings import (
    MeetingSettings,
    TypeSafeSettings,
    resolve_meeting_context_folder_path,
    resolve_meeting_report_views,
    resolve_meeting_server_port,
    resolve_typesafe_voice_command_names,
)
from services.cleanup.settings import (
    CleanupSettings,
    resolve_transcript_cleanup_level,
    resolve_transcript_cleanup_model,
    resolve_transcript_cleanup_provider,
    resolve_transcript_cleanup_rules,
)
from services.settings import RecordingRetentionMode, SettingsKey, UiTheme
from services.speech.settings import SpeechSettings, resolve_api_transcription_model
from services.storage.settings import (
    StorageSettings,
    resolve_max_saved_recordings,
    resolve_max_saved_recordings_bytes,
)
from services.system.settings import SystemSettings, resolve_ui_theme
from services.update.settings import UpdateSettings, resolve_update_check_enabled
from services.walkthrough.settings import WalkthroughSettings, resolve_walkthrough_title


def test_storage_settings_view_matches_resolvers():
    raw = {
        SettingsKey.RECORDING_RETENTION_MODE: RecordingRetentionMode.SIZE_LIMIT,
        SettingsKey.MAX_SAVED_RECORDINGS_MB: 250,
    }
    view = StorageSettings.from_settings(raw)
    assert view.retention_mode == RecordingRetentionMode.SIZE_LIMIT
    assert view.max_saved_recordings == resolve_max_saved_recordings(raw) is None
    assert (
        view.max_saved_recordings_bytes
        == resolve_max_saved_recordings_bytes(raw)
        == 250 * 1024 * 1024
    )


def test_speech_and_cleanup_settings_views_match_resolvers():
    raw = {
        SettingsKey.SELECTED_MODEL: "api",
        SettingsKey.API_TRANSCRIPTION_MODEL: "whisper-1",
        SettingsKey.TRANSCRIPT_CLEANUP_RULES: ["  Keep acronyms  ", "", "Use Oxford comma"],
    }
    speech = SpeechSettings.from_settings(raw)
    assert speech.selected_model == "api"
    assert speech.api_transcription_model == resolve_api_transcription_model(raw)

    cleanup = CleanupSettings.from_settings(raw)
    assert cleanup.provider == resolve_transcript_cleanup_provider(raw)
    assert cleanup.model == resolve_transcript_cleanup_model(raw)
    assert cleanup.level == resolve_transcript_cleanup_level(raw)
    assert list(cleanup.rules) == resolve_transcript_cleanup_rules(raw) == [
        "Keep acronyms",
        "Use Oxford comma",
    ]


def test_meeting_and_typesafe_settings_views_match_resolvers():
    raw = {
        SettingsKey.MEETING_SERVER_PORT: 8765,
        SettingsKey.MEETING_REPORT_RIBBON: False,
        SettingsKey.MEETING_REPORT_BRIEF: False,
        SettingsKey.MEETING_REPORT_SIGNAL: False,
        SettingsKey.TYPESAFE_ENABLED: True,
        SettingsKey.TYPESAFE_VOICE_COMMAND_NAMES: ["  Helper  ", "Note   Taker"],
    }
    meeting = MeetingSettings.from_settings(raw)
    assert meeting.server_port == resolve_meeting_server_port(raw) == 8765
    assert meeting.report_views == resolve_meeting_report_views(raw) == ("ribbon",)
    assert meeting.context_folder_path == resolve_meeting_context_folder_path(raw)

    ts = TypeSafeSettings.from_settings(raw)
    assert ts.enabled is True
    assert ts.voice_command_names == resolve_typesafe_voice_command_names(raw) == (
        "helper",
        "note taker",
    )


def test_system_update_and_walkthrough_views_and_settings_manager_patch():
    fake_manager = MagicMock()
    fake_manager.load_all_settings.return_value = {
        SettingsKey.UI_THEME: UiTheme.DARK,
        SettingsKey.DEVELOPER_MODE: True,
        SettingsKey.UPDATE_CHECK_ENABLED: False,
        SettingsKey.WALKTHROUGH_TITLE: "  Release Checklist  ",
    }
    with patch.object(settings_facade, "settings_manager", fake_manager):
        sys_cfg = SystemSettings.from_settings()
        upd_cfg = UpdateSettings.from_settings()
        wt_cfg = WalkthroughSettings.from_settings()

        assert sys_cfg.ui_theme == resolve_ui_theme() == UiTheme.DARK
        assert sys_cfg.developer_mode is True
        assert upd_cfg.check_enabled is resolve_update_check_enabled() is False
        assert wt_cfg.title == resolve_walkthrough_title() == "Release Checklist"
