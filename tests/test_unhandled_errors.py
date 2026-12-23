"""An error in a Qt slot is logged; it doesn't end the app."""

import logging
import subprocess
import sys
import threading

import pytest
from PyQt6.QtCore import QCoreApplication
from PyQt6.QtWidgets import QPushButton

from ui_qt import unhandled_errors
from ui_qt.unhandled_errors import ErrorGuard

LOGGER = unhandled_errors.logger.name


@pytest.fixture
def guard():
    guard = ErrorGuard()
    guard.install()
    yield guard
    guard.restore()


def _broken_button():
    button = QPushButton()

    def broken():
        raise NameError("no_such_function")

    button.clicked.connect(broken)
    return button


def _errors(caplog):
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.ERROR]


def test_a_slot_that_raises_is_logged_and_the_app_carries_on(qapp, guard, caplog):
    notices = []
    guard.on_slot_error(lambda: notices.append(True))

    _broken_button().click()

    [record] = _errors(caplog)
    assert isinstance(record.exc_info[1], NameError)
    assert guard.slot_errors == 1
    assert notices == [True]


def test_pyqt_still_aborts_without_the_guard():
    """Why the guard exists. If this fails, PyQt changed and it may not be needed."""
    code = (
        "from PyQt6.QtCore import QCoreApplication, QTimer\n"
        "app = QCoreApplication([])\n"
        "QTimer.singleShot(0, lambda: 1 / 0)\n"
        "QTimer.singleShot(50, app.quit)\n"
        "print('started', flush=True)\n"
        "app.exec()\n"
        "print('survived', flush=True)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=60)
    # Not stderr: on Windows the abort comes before the traceback is written.
    assert done.returncode != 0
    assert done.stdout.split() == [b"started"]


def test_a_repeating_error_is_logged_once_a_minute(qapp, guard, caplog, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(unhandled_errors.time, "monotonic", lambda: now[0])
    notices = []
    guard.on_slot_error(lambda: notices.append(True))
    button = _broken_button()

    for _ in range(5):
        button.click()
    assert len(_errors(caplog)) == 1

    now[0] += unhandled_errors.REPEAT_INTERVAL_S
    button.click()
    assert [("4 more" in r.getMessage()) for r in _errors(caplog)] == [False, True]
    assert guard.slot_errors == 6
    assert len(notices) == 2


def test_different_errors_are_each_logged(qapp, guard, caplog):
    for error in (ValueError("a"), KeyError("b")):
        sys.excepthook(type(error), error, None)
    assert len(_errors(caplog)) == 2


def test_a_notice_that_fails_is_logged_not_raised(qapp, guard, caplog):
    def broken():
        raise RuntimeError("window is gone")

    guard.on_slot_error(broken)
    _broken_button().click()
    assert len(_errors(caplog)) == 2


def test_a_worker_threads_error_reaches_the_log(guard, caplog):
    def broken():
        raise OSError("disk went away")

    thread = threading.Thread(target=broken, name="history-save")
    thread.start()
    thread.join()

    [record] = _errors(caplog)
    assert "history-save" in record.getMessage()
    # Python threads never ended the app, so this isn't a failed startup.
    assert guard.slot_errors == 0


def test_ctrl_c_still_quits(guard, caplog, monkeypatch):
    codes = []
    monkeypatch.setattr(QCoreApplication, "exit", codes.append)
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert codes == [130]
    assert not _errors(caplog)


def test_restoring_puts_the_previous_hooks_back():
    before = (sys.excepthook, threading.excepthook)
    guard = ErrorGuard()
    guard.install()
    assert (sys.excepthook, threading.excepthook) != before
    guard.restore()
    guard.restore()
    assert (sys.excepthook, threading.excepthook) == before
