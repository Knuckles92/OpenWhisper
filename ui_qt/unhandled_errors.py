"""Keep the app running when a Qt slot raises.

PyQt aborts the process when a slot, event handler or timer callback raises
and ``sys.excepthook`` is still Python's own. One bad button then ends a
dictation or a meeting. While ``ErrorGuard`` is installed the error goes to
the log and the app carries on.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from types import TracebackType
from typing import Callable, Optional, Type

logger = logging.getLogger(__name__)

NOTICE = "Something went wrong. Details are in Help → View Logs."

# A paint event or a fast timer can raise many times a second, which would
# rotate everything useful out of the log.
REPEAT_INTERVAL_S = 60.0


class ErrorGuard:
    """Logs errors nothing caught, on the Qt thread and on worker threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._logged_at: dict[tuple, float] = {}
        self._suppressed: dict[tuple, int] = {}
        self._notify: Optional[Callable[[], object]] = None
        self._previous: Optional[tuple] = None
        #: Errors that would have ended the app without the guard.
        self.slot_errors = 0

    def install(self) -> None:
        self._previous = (sys.excepthook, threading.excepthook)
        sys.excepthook = self._on_error
        threading.excepthook = self._on_thread_error

    def restore(self) -> None:
        """Put the previous hooks back, so an error after this ends the process."""
        if self._previous is not None:
            sys.excepthook, threading.excepthook = self._previous
            self._previous = None
        self._notify = None

    def on_slot_error(self, notify: Callable[[], object]) -> None:
        """Call ``notify``, which any thread may call, after each logged slot error."""
        self._notify = notify

    def _on_error(
        self,
        kind: Type[BaseException],
        error: BaseException,
        trace: Optional[TracebackType],
    ) -> None:
        if issubclass(kind, KeyboardInterrupt):
            _quit_for_interrupt()
            return
        self.slot_errors += 1
        if self._log("Unhandled error; the app keeps running", kind, error, trace):
            notify = self._notify
            if notify is not None:
                try:
                    notify()
                except Exception:
                    logger.exception("Could not tell the user about an unhandled error")

    def _on_thread_error(self, args: threading.ExceptHookArgs) -> None:
        if args.exc_value is None or issubclass(args.exc_type, SystemExit):
            return
        name = args.thread.name if args.thread is not None else "unknown"
        self._log(f"Unhandled error in thread {name}",
                  args.exc_type, args.exc_value, args.exc_traceback)

    def _log(
        self,
        message: str,
        kind: Type[BaseException],
        error: BaseException,
        trace: Optional[TracebackType],
    ) -> bool:
        """Log the error unless the same one was logged a moment ago."""
        last = trace
        while last is not None and last.tb_next is not None:
            last = last.tb_next
        where = (last.tb_frame.f_code.co_filename, last.tb_lineno) if last else ("", 0)
        key = (kind, *where)
        now = time.monotonic()
        with self._lock:
            logged_at = self._logged_at.get(key)
            if logged_at is not None and now - logged_at < REPEAT_INTERVAL_S:
                self._suppressed[key] = self._suppressed.get(key, 0) + 1
                return False
            self._logged_at[key] = now
            repeats = self._suppressed.pop(key, 0)
        if repeats:
            message += f" (and {repeats} more like it since the last report)"
        logger.error(message, exc_info=(kind, error, trace))
        return True


def _quit_for_interrupt() -> None:
    """Ctrl+C in a terminal still ends the app, through its normal shutdown."""
    from PyQt6.QtCore import QCoreApplication

    logger.info("Interrupted; quitting")
    QCoreApplication.exit(130)
