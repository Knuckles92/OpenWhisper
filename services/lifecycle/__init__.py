"""Process lifecycle orchestration: update handoff, watchdogs, and restart checks."""

from services.lifecycle.handoff import (
    HANDOFF_EXIT_GRACE_S,
    HandoffOutcome,
    MacUpdateHelperPollResult,
    MacUpdateHelperWaiter,
    arm_handoff_watchdog,
    build_native_helper_command,
    build_setup_installer_command,
    can_offer_setup_fallback,
    consume_previous_apply_error,
    decode_macos_handoff,
    decode_native_handoff,
    execute_windows_update_handoff,
    recover_mutex_after_failed_setup,
    start_detached,
)
from services.lifecycle.restart import (
    CODE_CHANGE_POLL_MS,
    RESTART_EXIT_CODE,
    CodeChangeAction,
    busy_work_label,
    code_changed_since_launch,
    evaluate_code_change_poll,
)

__all__ = [
    "CODE_CHANGE_POLL_MS",
    "HANDOFF_EXIT_GRACE_S",
    "RESTART_EXIT_CODE",
    "CodeChangeAction",
    "HandoffOutcome",
    "MacUpdateHelperPollResult",
    "MacUpdateHelperWaiter",
    "arm_handoff_watchdog",
    "build_native_helper_command",
    "build_setup_installer_command",
    "busy_work_label",
    "can_offer_setup_fallback",
    "code_changed_since_launch",
    "consume_previous_apply_error",
    "decode_macos_handoff",
    "decode_native_handoff",
    "evaluate_code_change_poll",
    "execute_windows_update_handoff",
    "recover_mutex_after_failed_setup",
    "start_detached",
]
