"""Non-UI update handoff, mutex coordination, and forced-exit watchdog."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, List, Optional, Tuple

from services.update.app_update import ApplyMode, UpdateCheckResult, updates_dir
from services.update.app_update_apply import (
    UpdateApplyError,
    acquire_application_mutex_or_exit,
    consume_apply_error,
    discover_install_registration,
    helper_argv,
    helper_exe_for,
    launch_update_executable,
    load_journal,
    release_application_mutex_for_setup,
    running_app_dir,
)
from services.update.update_contract import decode_native_result

logger = logging.getLogger(__name__)

HANDOFF_EXIT_GRACE_S = 10.0


def _hard_exit() -> None:
    """Leave without running another line of Python: no atexit, no thread joins."""
    os._exit(0)


def arm_handoff_watchdog(grace_s: float = HANDOFF_EXIT_GRACE_S) -> threading.Timer:
    """Hard-exit if this process is still alive ``grace_s`` after a handoff.

    The updater helper waits for this exact process and abandons the update if
    it never leaves, so leaving must not depend on every window agreeing to
    close, on cleanup returning, or on interpreter shutdown joining every
    thread. The timer is a daemon, so a normal exit kills it before it fires.
    """

    def _fire() -> None:
        try:
            logger.error(
                "Still running %.0fs after handing off to the updater; exiting hard",
                grace_s,
            )
            logging.shutdown()
        except Exception:
            pass  # Logging is best-effort here; the hard exit below must still run.
        _hard_exit()

    timer = threading.Timer(grace_s, _fire)
    timer.daemon = True
    timer.start()
    return timer


def start_detached(program: str, arguments: List[str]) -> bool:
    """Launch an updater executable detached from the current app process."""
    try:
        launch_update_executable(program, arguments)
    except UpdateApplyError:
        logger.exception("Could not launch the update")
        return False
    return True


def can_offer_setup_fallback(result: Optional[UpdateCheckResult]) -> bool:
    """Whether a failed native update can fall back to the verified setup installer."""
    return bool(
        result is not None
        and result.apply_mode == ApplyMode.NATIVE
        and result.release is not None
        and result.release.setup_asset is not None
        and result.release.setup_asset.sha256
    )


def decode_native_handoff(path: str) -> Optional[str]:
    """Return the native update transaction ID encoded in ``path``, if any."""
    return decode_native_result(path)


def decode_macos_handoff(path: str) -> Optional[str]:
    """Return the macOS update transaction ID encoded in ``path``, if any."""
    from services.update.app_update_macos import decode_result

    return decode_result(path)


def build_native_helper_command(transaction_id: str) -> Tuple[str, List[str]]:
    """Load the native update journal and return ``(helper_exe, argv)``."""
    journal = load_journal(transaction_id)
    return helper_exe_for(journal), helper_argv(journal)


def build_setup_installer_command(path: str) -> Tuple[str, List[str]]:
    """Build silent Inno Setup args for ``path`` and release the app mutex."""
    registration = discover_install_registration()
    scope = "/ALLUSERS" if registration and registration.hive == "HKLM" else "/CURRENTUSER"
    args = [
        "/SP-",
        "/SILENT",
        "/NORESTART",
        "/OPENWHISPERUPDATE=1",
        scope,
        "/DIR=" + running_app_dir(),
        "/LOG=" + os.path.join(updates_dir(), "setup.log"),
    ]
    release_application_mutex_for_setup()
    return path, args


def recover_mutex_after_failed_setup() -> None:
    """Re-acquire the single-instance mutex when launching setup fails."""
    acquire_application_mutex_or_exit()


@dataclass(frozen=True)
class HandoffOutcome:
    """Result of preparing and launching a Windows native or setup update."""

    launched: bool
    is_native: bool
    error_message: str = ""
    offer_setup: bool = False
    should_abandon: bool = False


def execute_windows_update_handoff(
    path: str,
    *,
    on_restarting: Optional[Any] = None,
) -> HandoffOutcome:
    """Prepare and launch the native helper or silent setup installer for ``path``."""
    transaction_id = decode_native_handoff(path)
    if transaction_id:
        try:
            exe, args = build_native_helper_command(transaction_id)
        except Exception as exc:
            logger.warning("Could not prepare the updater helper", exc_info=True)
            message = str(exc) or "The updater helper could not be prepared."
            return HandoffOutcome(
                launched=False,
                is_native=True,
                error_message=message,
                offer_setup=True,
                should_abandon=True,
            )
        if on_restarting is not None:
            on_restarting()
    else:
        exe, args = build_setup_installer_command(path)

    if not start_detached(exe, args):
        if not transaction_id:
            recover_mutex_after_failed_setup()
        message = (
            "The updater could not be started."
            if transaction_id
            else "The installer could not be started."
        )
        return HandoffOutcome(
            launched=False,
            is_native=bool(transaction_id),
            error_message=message,
            offer_setup=bool(transaction_id),
            should_abandon=bool(transaction_id),
        )
    return HandoffOutcome(launched=True, is_native=bool(transaction_id))


class MacUpdateHelperPollResult(Enum):
    """Readiness state of the staged macOS update helper process."""

    WAITING = "waiting"
    READY = "ready"
    FAILED = "failed"


class MacUpdateHelperWaiter:
    """Tracks a launched macOS update helper until it signals readiness or fails."""

    def __init__(self, transaction_id: str) -> None:
        from services.update.app_update_macos import READY_WAIT_S, start_helper

        self._transaction_id = transaction_id
        self._process = start_helper(transaction_id)
        self._deadline = time.monotonic() + READY_WAIT_S

    def poll(self) -> MacUpdateHelperPollResult:
        """Check whether the helper is ready, still starting, or has failed."""
        from services.update.app_update_macos import helper_ready

        if helper_ready(self._transaction_id):
            return MacUpdateHelperPollResult.READY
        if self._process.poll() is not None or time.monotonic() > self._deadline:
            logger.error(
                "The Mac update helper did not start (exit %s)", self._process.poll()
            )
            return MacUpdateHelperPollResult.FAILED
        return MacUpdateHelperPollResult.WAITING


def consume_previous_apply_error() -> Optional[str]:
    """Return and clear any leftover native-update error from the previous launch."""
    return consume_apply_error()
