"""Headless unit tests for services.lifecycle handoff and restart orchestration."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from services.lifecycle import (
    CodeChangeAction,
    MacUpdateHelperPollResult,
    MacUpdateHelperWaiter,
    busy_work_label,
    evaluate_code_change_poll,
    execute_windows_update_handoff,
)


def test_busy_work_label_priority():
    assert busy_work_label(
        is_recording=True, meeting_active=True, transcribing=True, component_installing=True
    ) == "a recording"
    assert busy_work_label(
        is_recording=False, meeting_active=True, transcribing=True, component_installing=True
    ) == "a meeting"
    assert busy_work_label(
        is_recording=False, meeting_active=False, transcribing=True, component_installing=True
    ) == "transcription"
    assert busy_work_label(
        is_recording=False, meeting_active=False, transcribing=False, component_installing=True
    ) == "a component install"
    assert busy_work_label(
        is_recording=False, meeting_active=False, transcribing=False, component_installing=False
    ) is None


def test_evaluate_code_change_poll_states():
    assert evaluate_code_change_poll(
        is_busy=False, prompt_enabled=False, changed_check=lambda: True
    ) is CodeChangeAction.STOP_POLLING
    assert evaluate_code_change_poll(
        is_busy=True, prompt_enabled=True, changed_check=lambda: True
    ) is CodeChangeAction.IDLE
    assert evaluate_code_change_poll(
        is_busy=False, prompt_enabled=True, changed_check=lambda: False
    ) is CodeChangeAction.IDLE
    assert evaluate_code_change_poll(
        is_busy=False, prompt_enabled=True, changed_check=lambda: True
    ) is CodeChangeAction.OFFER_RESTART


def test_windows_handoff_reports_journal_prep_failure():
    with patch("services.lifecycle.handoff.decode_native_result", return_value="a" * 32), \
            patch("services.lifecycle.handoff.load_journal", side_effect=RuntimeError("corrupt journal")):
        outcome = execute_windows_update_handoff("native:" + "a" * 32)
    assert not outcome.launched
    assert outcome.is_native
    assert outcome.offer_setup
    assert outcome.should_abandon
    assert "corrupt journal" in outcome.error_message


def test_mac_update_helper_waiter_transitions():
    proc = MagicMock()
    proc.poll.return_value = None
    with patch("services.update.app_update_macos.start_helper", return_value=proc), \
            patch("services.update.app_update_macos.READY_WAIT_S", 10.0), \
            patch("services.update.app_update_macos.helper_ready", side_effect=[False, True]):
        waiter = MacUpdateHelperWaiter("tx123")
        assert waiter.poll() is MacUpdateHelperPollResult.WAITING
        assert waiter.poll() is MacUpdateHelperPollResult.READY

    exited_proc = MagicMock()
    exited_proc.poll.return_value = 1
    with patch("services.update.app_update_macos.start_helper", return_value=exited_proc), \
            patch("services.update.app_update_macos.READY_WAIT_S", 10.0), \
            patch("services.update.app_update_macos.helper_ready", return_value=False):
        waiter = MacUpdateHelperWaiter("tx123")
        assert waiter.poll() is MacUpdateHelperPollResult.FAILED
