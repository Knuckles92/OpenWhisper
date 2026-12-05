"""Non-UI code-change detection, busy-state checks, and restart exit contract."""

from __future__ import annotations

from enum import Enum
from typing import Callable, Optional

# Imported up front: a restart offer must not load anything new from a disk
# that has changed under the app.
from services.storage.backup_startup import RESTART_EXIT_CODE
from services.lifecycle.code_identity import changed_since_launch
from services.settings import (
    SettingsKey,
    resolve_update_restart_prompt_enabled,
    settings_manager,
)

#: How often to look for code that changed on disk under the running app.
CODE_CHANGE_POLL_MS = 10_000


class CodeChangeAction(Enum):
    """Decision returned by a periodic on-disk code-change check."""

    STOP_POLLING = "stop_polling"
    IDLE = "idle"
    OFFER_RESTART = "offer_restart"


def busy_work_label(
    *,
    is_recording: bool,
    meeting_active: bool,
    transcribing: bool,
    component_installing: bool,
) -> Optional[str]:
    """Return a short user-facing label for active work that blocks quitting/updating."""
    if is_recording:
        return "a recording"
    if meeting_active:
        return "a meeting"
    if transcribing:
        return "transcription"
    if component_installing:
        return "a component install"
    return None


def code_changed_since_launch() -> bool:
    """Return True if the code on disk no longer matches what this process launched from."""
    return changed_since_launch()


def evaluate_code_change_poll(
    *,
    is_busy: bool,
    prompt_enabled: Optional[bool] = None,
    changed_check: Optional[Callable[[], bool]] = None,
) -> CodeChangeAction:
    """Determine whether the restart poll should stop, stay idle, or offer a restart."""
    if prompt_enabled is None:
        prompt_enabled = resolve_update_restart_prompt_enabled(
            settings_manager.load_settings(
                [SettingsKey.UPDATE_RESTART_PROMPT_ENABLED]
            )
        )
    if not prompt_enabled:
        return CodeChangeAction.STOP_POLLING
    check = changed_check if changed_check is not None else code_changed_since_launch
    if check() and not is_busy:
        return CodeChangeAction.OFFER_RESTART
    return CodeChangeAction.IDLE


__all__ = [
    "CODE_CHANGE_POLL_MS",
    "RESTART_EXIT_CODE",
    "CodeChangeAction",
    "busy_work_label",
    "code_changed_since_launch",
    "evaluate_code_change_poll",
]
