"""Quick Record checks the stop-time window through final clipboard delivery."""

import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services import focus_context
from services.focus_context import FocusSnapshot, _mac
from services.focus_context._capture import CaptureService
from services.settings import SettingsKey
from services.speech import dictation_pipeline
from tests import test_personalize_foundation_runtime as runtime
from tests.fakes.personalize import assert_wrapped_labels_fit, large_fonts, settings_dialogs
from tests.test_personalize_s1_service import FakePlatform
from tests.test_personalize_s3_command_delivery import BROWSER, NOTEPAD

h = runtime.h


def _stop(h, destination, *, start=NOTEPAD):
    service = runtime.FakeService(FocusSnapshot(start), current=destination)
    focus_context.set_service(service)
    assert h.runtime.start_recording()
    service.snapshot = FocusSnapshot(destination)
    h.runtime.stop_recording()
    return service


@pytest.mark.parametrize("streaming", [False, True])
def test_paste_to_window_at_stop_keeps_profile_from_start(h, streaming):
    h.settings.values.update({
        SettingsKey.TRANSCRIPT_CLEANUP_ENABLED: True,
        SettingsKey.TRANSCRIPT_CLEANUP_PROFILES: [
            dict(id="email", name="Work mail", instructions="Write an email", targets=["Outlook"]),
        ],
    })
    h.controller._streaming_enabled = streaming
    _stop(h, BROWSER, start=runtime.OUTLOOK)
    assert h.controller.recording_destination_changed.calls[-1] == ("To Chrome · Work mail",)
    assert h.runtime._recording_profile.id == "email"
    assert h.runtime._active_job.snapshot().identity == runtime.OUTLOOK

    h.runtime.on_transcription_complete("Hello.")

    h.paste.assert_called_once_with()


@pytest.mark.parametrize("current", [
    NOTEPAD, replace(BROWSER, window="0x3"), replace(BROWSER, title_hint="Gmail"), None,
])
def test_focus_change_or_unknown_holds_result_even_if_scratchpad_took_focus(h, current, monkeypatch):
    learn = Mock()
    monkeypatch.setattr(dictation_pipeline, "after_paste", learn)
    service = _stop(h, BROWSER)
    service.current = current
    h.ui.scratchpad_focused = True
    h.runtime.on_transcription_complete("Hello.")

    h.paste.assert_not_called()
    learn.assert_not_called()
    assert h.ui.scratchpad == [] and h.ui.stages == []
    assert h.ui.copied == ["Hello."]
    assert h.ui.notices == [(h.ui.statuses[-1], False)]
    assert "manual paste" in h.ui.statuses[-1]
    assert [entry["text"] for entry in h.history.entries] == ["Hello."]


@pytest.mark.parametrize("stop", [None, replace(NOTEPAD, window="")])
def test_unverified_destination_never_falls_back_to_the_start_window(h, stop):
    h.settings.values[SettingsKey.COPY_CLIPBOARD] = False
    service = _stop(h, stop)
    service.current = NOTEPAD
    assert h.controller.recording_destination_changed.calls[-1] == ("Manual paste",)
    h.runtime.on_transcription_complete("Hello.")

    h.paste.assert_not_called()
    assert not h.ui.copied and not h.ui.stages
    assert "Copy the transcript in OpenWhisper" in h.ui.statuses[-1]


def test_last_check_is_after_clipboard_staging(h, monkeypatch):
    service = _stop(h, BROWSER)
    stage = SimpleNamespace(written=True, lease=object(), restore_unavailable=False)

    def switch_window(*args, **kwargs):
        service.current = NOTEPAD
        return stage

    monkeypatch.setattr(h.ui, "stage_transcript_for_paste", switch_window)
    commit = Mock(return_value=True)
    monkeypatch.setattr(h.ui, "commit_transcript_clipboard", commit)
    h.runtime.on_transcription_complete("Hello.")

    h.paste.assert_not_called()
    commit.assert_called_once_with(stage, "Hello.")
    assert "Window changed" in h.ui.statuses[-1]


@pytest.mark.parametrize("sync", [True, False])
def test_lock_is_independent_of_app_awareness_and_never_reads_text(h, sync):
    h.settings.values.update({
        SettingsKey.APP_CONTEXT_ENABLED: False,
        SettingsKey.APP_CONTEXT_READ_TEXT: True,
    })
    platform = FakePlatform(BROWSER, sync=sync)
    service = CaptureService(platform)
    focus_context.set_service(service)
    try:
        assert h.runtime.start_recording()
        h.runtime.stop_recording()
        job = h.runtime._active_job
        assert job.caret.result(timeout=2).identity == BROWSER
        assert not service.recent_apps() and not platform.reads
        assert job.snapshot() is None and job.text_snapshot() is None
        h.controller._pending_audio_path = h.audio
        h.runtime.on_transcription_complete("Hello.")
        h.paste.assert_called_once_with()
        assert "app_name" not in h.history.entries[0]
    finally:
        service.shutdown()


def test_follow_focus_option_skips_the_stop_check(h):
    h.settings.values[SettingsKey.LOCK_PASTE_DESTINATION] = False
    service = _stop(h, NOTEPAD)
    service.current = BROWSER
    assert h.runtime._active_job.caret is None
    h.runtime.on_transcription_complete("Hello.")
    h.paste.assert_called_once_with()


def test_enabling_auto_paste_during_processing_cannot_redirect_a_manual_recording(h):
    h.settings.values[SettingsKey.AUTO_PASTE] = False
    service = _stop(h, NOTEPAD)
    assert h.runtime._active_job.caret is None
    h.settings.values[SettingsKey.AUTO_PASTE] = True
    service.current = BROWSER
    h.runtime.on_transcription_complete("Hello.")
    h.paste.assert_not_called()
    assert h.ui.copied == ["Hello."]


@pytest.mark.parametrize("scratchpad, same", [(False, True), (True, True), (True, False)])
def test_stopping_in_openwhisper_only_inserts_into_the_same_scratchpad(h, scratchpad, same):
    window = focus_context.AppIdentity("openwhisper", "OpenWhisper", pid=13, window="0x2", is_self=True)
    service = _stop(h, window)
    if not same:
        service.current = replace(window, window="0x3")
    h.ui.scratchpad_focused = scratchpad
    h.runtime.on_transcription_complete("Hello.")
    h.paste.assert_not_called()
    inserted = scratchpad and same
    assert h.ui.scratchpad == (["Hello."] if inserted else [])
    assert h.ui.copied == ([] if inserted else ["Hello."])


def test_macos_uses_first_normal_window_of_active_process(monkeypatch):
    windows = [
        {"pid": 3, "layer": 0, "id": 10},
        {"pid": 2, "layer": 8, "id": 11},
        {"pid": 2, "layer": 0, "id": 12},
        {"pid": 2, "layer": 0, "id": 13},
    ]
    monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=2,
        kCGNullWindowID=0, kCGWindowOwnerPID="pid", kCGWindowLayer="layer", kCGWindowNumber="id",
        CGWindowListCopyWindowInfo=lambda options, window: windows,
    ))
    assert _mac._front_window(2) == "12"
    windows.reverse()
    assert _mac._front_window(2) == "13"
    assert _mac._front_window(4) == ""


@pytest.mark.usefixtures("isolated_app_theme")
@pytest.mark.parametrize("mode", ["classic", "omarchy"])
def test_lock_setting_and_long_destination_fit_at_large_fonts(mode, monkeypatch):
    from PyQt6.QtWidgets import QWidget

    from ui_qt.dialogs.settings_destinations import GENERAL
    from ui_qt.overlays.waveform_overlay import WaveformOverlay

    app = large_fonts(monkeypatch, mode)
    with settings_dialogs(close=True, get_loaded_model=lambda: None) as build:
        dialog, store = build()
        dialog.select_destination(GENERAL)
        dialog.show()
        dialog.resize(800, 600)
        for _ in range(8):
            app.processEvents()
        assert_wrapped_labels_fit(dialog.lock_paste_destination_tile)
        check = dialog.lock_paste_destination_check
        assert check.isVisible() and check.isChecked()
        check.click()
        assert store.get(SettingsKey.LOCK_PASTE_DESTINATION) is False

        host = QWidget() if mode == "omarchy" else None
        overlay = WaveformOverlay(host)
        try:
            overlay.set_state(overlay.STATE_PROCESSING)
            overlay.set_recording_destination("To Very long application name · Weekly status report")
            overlay.grab()
            assert overlay._badge_rect.right() <= overlay.width()
            assert "To " in overlay._badge_text() and " · W" in overlay._badge_text()
        finally:
            overlay.close()
