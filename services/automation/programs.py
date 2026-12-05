"""Running saved programs on events (Settings > Hooks), and ``run_once``.

A program receives the event's wire JSON and a newline on stdin, and
``OPENWHISPER_EVENT_TYPE``, ``OPENWHISPER_EVENT_ID`` and
``OPENWHISPER_EVENT_SEQ`` in an environment that is the user's own minus
OpenWhisper's secrets. It runs without a shell or a console window, in its
own process group, and when its time limit passes it is stopped together
with everything it started. A program that ends by itself leaves what it
started alone (an app it opened stays open), though its stdin and stdout
close a moment later. Its stderr is discarded.

Each program runs one event at a time; up to ``MAX_QUEUED`` more wait, and
the oldest is dropped beyond that. Program paths, arguments and output are
never logged. Contract: docs/design/automation/design.md.
"""

from __future__ import annotations

import functools
import logging
import os
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from services.automation.events import Event, EventBus, Subscription
    from services.automation.models import Program

logger = logging.getLogger(__name__)

#: Events waiting per program; the oldest is dropped beyond this.
MAX_QUEUED = 20
#: Recent runs kept per program (memory only).
MAX_RECORDS = 20
#: Most of a program's stdout that is kept; the rest is read and discarded.
MAX_STDOUT_BYTES = 1024 * 1024
TEST_EVENT_TYPE = "program.test"
SUBSCRIPTION_LABEL = "programs"
#: How long, after a program exits, ``run_once`` keeps reading output and
#: writing input through pipes that processes it left running hold open.
OUTPUT_GRACE_S = 1.0
#: How long, at most, a pipe's thread waits for the pipe at a time where its
#: reads and writes can't be cancelled (not Windows).
PIPE_POLL_S = 0.05
#: How often a run checks its cancel event.
CANCEL_POLL_S = 0.05
CANCELED = "Canceled"


@dataclass(frozen=True)
class RunRecord:
    event_id: str
    at: str
    ok: bool
    exit_code: Optional[int]
    elapsed_ms: int
    error: str = ""


def _iso_now() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def _load_settings() -> Mapping:
    from services import settings

    return settings.settings_manager.load_all_settings() or {}


# -- running one program --------------------------------------------------------

def child_env(extra: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """The environment for a hook program: the user's, minus OpenWhisper's secrets.

    Keys OpenWhisper loaded from its ``.env`` and its own internal tokens are
    removed (``services.installed_agents.agent_child_env``); ``extra`` is
    added on top.
    """
    from services.ai.installed_agents import agent_child_env

    return agent_child_env({str(k): str(v) for k, v in (extra or {}).items()})


def _default_cwd() -> Optional[str]:
    home = os.path.expanduser("~")
    return home if os.path.isdir(home) else None


def _start_error(exc: OSError) -> str:
    if isinstance(exc, FileNotFoundError):
        return "The program wasn't found."
    if isinstance(exc, PermissionError):
        return "The program isn't allowed to run (permission denied)."
    code = getattr(exc, "winerror", None) or exc.errno
    if code == 193:
        return "Windows can't run that file directly. Choose a program (.exe)."
    return f"The program couldn't start ({type(exc).__name__} {code})."


def run_once(argv: Sequence[str], stdin: bytes, *, timeout_s: float, cwd: str = "",
             env: Optional[Mapping[str, str]] = None,
             cancel: Optional[threading.Event] = None) -> tuple[Optional[int], bytes, str]:
    """Run ``argv`` once without a shell or a window; never raises.

    Args:
        argv: The program and its arguments, passed as they are.
        stdin: Written to the program's stdin, which is then closed.
        timeout_s: When it passes, the program and every process it started
            are stopped.
        cwd: The working folder; "" is the user's home folder.
        env: The whole environment; None is ``child_env()``.
        cancel: Set to stop the program and every process it started now.

    Returns:
        ``(exit code, stdout, error)``: stdout is at most
        ``MAX_STDOUT_BYTES``; error is "" when the program ran to its end
        (whatever its exit code), else why it didn't ("Timed out after …",
        ``CANCELED``, or why it couldn't start), and the exit code is then
        None. Processes a program that ends by itself leaves running are
        left alone; for ``OUTPUT_GRACE_S`` more at most their output is read
        and what is left of ``stdin`` written, then both pipes are closed
        (their later writes fail and the rest of ``stdin`` is dropped).
    """
    import subprocess

    from services.ai.agent_process import kill_agent_process, popen_agent

    args = [str(a) for a in (argv or ())]
    if not args or not args[0].strip():
        return None, b"", "Choose the program to run."
    try:
        timeout = max(0.05, float(timeout_s))
    except (TypeError, ValueError):
        return None, b"", "The time limit isn't a number."
    if cwd and not os.path.isdir(cwd):
        return None, b"", "The working folder doesn't exist."
    if cancel is not None and cancel.is_set():
        return None, b"", CANCELED
    kwargs = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "cwd": cwd or _default_cwd(),
        "env": {str(k): str(v) for k, v in env.items()} if env is not None else child_env(),
    }
    if sys.platform == "win32":
        # popen_agent adds CREATE_NO_WINDOW and a kill-on-close job object.
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        proc = popen_agent(args, **kwargs)
    except OSError as exc:
        return None, b"", _start_error(exc)
    except (ValueError, TypeError):
        return None, b"", "The program couldn't start (its arguments aren't valid)."

    writer, output = _Input(proc.stdin, stdin), _Output(proc.stdout)
    stopped = _wait(proc, timeout, cancel)
    if stopped:
        # Stops the whole tree, which also closes the pipes it held.
        try:
            kill_agent_process(proc)
        except Exception as exc:
            logger.warning("Could not stop a program's processes: %s", type(exc).__name__)
        deadline = time.monotonic() + 2.0
    else:
        # It ended by itself: what it started is the user's now.
        _disown(proc)
        deadline = time.monotonic() + OUTPUT_GRACE_S
    writer.finish(deadline)
    output.finish(deadline)
    return (None if stopped else proc.returncode), output.data, stopped


class _Pipe:
    """One of a program's pipes, served on a thread of its own until the run is done with it.

    A process the program leaves running may hold the other end for as long
    as it lives, so the pipe's end can't be waited for: ``finish`` stops the
    thread once the run is done with it (on Windows by cancelling the read or
    write it is blocked in; elsewhere the thread waits for the pipe at most
    ``PIPE_POLL_S`` at a time), and the thread then closes the pipe (closing
    a pipe another thread is blocked on would block too).
    """

    CHUNK = 65536
    #: What the thread waits for before each read or write (not Windows).
    EVENT = ""

    def __init__(self, pipe, name: str) -> None:
        self._pipe = pipe
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name=name, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        fd = self._pipe.fileno()
        poll = None
        if sys.platform != "win32":
            import select

            poll = select.poll()
            poll.register(fd, getattr(select, self.EVENT))
        try:
            while not self._stop.is_set():
                # Ready, or the other end is gone (the read or write then says so).
                if poll is not None and not poll.poll(int(PIPE_POLL_S * 1000)):
                    continue
                if not self._step(fd):
                    return
        except OSError:
            return  # cancelled (Windows), or every process at the other end is gone
        finally:
            _close(self._pipe)

    def _step(self, fd: int) -> bool:
        """One read or write; False once there is nothing more to do."""
        raise NotImplementedError

    def finish(self, deadline: float) -> None:
        """Stop once the pipe is done with or ``deadline`` (monotonic) has passed."""
        self._thread.join(max(0.0, deadline - time.monotonic()))
        self._stop.set()
        if self._thread.is_alive() and sys.platform == "win32":
            _cancel_io(self._thread)
        self._thread.join(timeout=1.0)


class _Input(_Pipe):
    """A program's stdin: ``data`` is written to it, then it is closed.

    What hasn't been read when the run is done with the pipe (the program
    exited, and processes it left running hold stdin without reading it) is
    dropped.
    """

    EVENT = "POLLOUT"

    def __init__(self, pipe, data: bytes) -> None:
        self._left = memoryview(data)
        if sys.platform != "win32":
            os.set_blocking(pipe.fileno(), False)
        super().__init__(pipe, "program-stdin")

    def _step(self, fd: int) -> bool:
        if self._left:
            try:
                self._left = self._left[os.write(fd, self._left[:self.CHUNK]):]
            except BlockingIOError:
                pass  # the pipe filled up since poll said it had room
        return bool(self._left)


class _Output(_Pipe):
    """A program's stdout, up to ``MAX_STDOUT_BYTES`` of it in ``data``.

    What processes left running write after the run is done with the pipe
    goes nowhere (their writes fail).
    """

    EVENT = "POLLIN"

    def __init__(self, pipe) -> None:
        self._kept = bytearray()
        super().__init__(pipe, "program-stdout")

    @property
    def data(self) -> bytes:
        return bytes(self._kept)

    def _step(self, fd: int) -> bool:
        chunk = os.read(fd, self.CHUNK)  # b"" once every writer has closed its end
        room = MAX_STDOUT_BYTES - len(self._kept)
        if room > 0:
            self._kept += chunk[:room]
        return bool(chunk)


#: The access to a thread that CancelSynchronousIo needs.
_THREAD_TERMINATE = 0x0001


def _cancel_io(thread: threading.Thread) -> None:
    """Cancel the read or write ``thread`` is blocked in until it ends; Windows only. Never raises."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenThread(_THREAD_TERMINATE, False, thread.native_id)
    if not handle:
        logger.debug("Could not stop a program's pipe (error %d)", ctypes.get_last_error())
        return
    try:
        # A cancel that lands between two calls is lost; the next one isn't.
        deadline = time.monotonic() + 1.0
        while thread.is_alive() and time.monotonic() < deadline:
            kernel32.CancelSynchronousIo(handle)
            thread.join(0.01)
    finally:
        kernel32.CloseHandle(handle)


def _wait(proc, timeout: float, cancel: Optional[threading.Event]) -> str:
    """Wait for ``proc``; "" once it exits, else why it must be stopped."""
    import subprocess

    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return f"Timed out after {round(timeout, 3):g} s"
        try:
            proc.wait(timeout=min(remaining, CANCEL_POLL_S) if cancel is not None else remaining)
            return ""
        except subprocess.TimeoutExpired:
            if cancel is not None and cancel.is_set():
                return CANCELED


def _close(pipe) -> None:
    try:
        if pipe is not None:
            pipe.close()
    except (OSError, ValueError):
        pass


_EXTENDED_LIMIT_INFORMATION = 9


def _disown(proc) -> None:
    """Stop owning what a program that exited by itself left running.

    On Windows ``popen_agent`` puts the program in a kill-on-close job so
    that nothing it starts is orphaned if OpenWhisper dies mid-run; clearing
    that limit before closing the job's handle leaves the job's remaining
    processes running. Elsewhere the program's process group is simply not
    signalled. Never raises.
    """
    job = getattr(proc, "_agent_job", None)
    if job is None:
        return
    with job._lock:
        handle, job._handle = job._handle, None
    if not handle:
        return
    try:
        import ctypes

        limits = _job_limits_type()()  # all zero: no limits, no kill on close
        if not job._api.SetInformationJobObject(
                handle, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)):
            logger.debug("Could not release a program's job (error %d)", ctypes.get_last_error())
    except Exception as exc:
        logger.debug("Could not release a program's job: %s", type(exc).__name__)
    finally:
        job._api.CloseHandle(handle)


@functools.lru_cache(maxsize=1)
def _job_limits_type():
    """``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                    ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class Limits(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6),
                    ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                    ("peak_process_memory", ctypes.c_size_t),
                    ("peak_job_memory", ctypes.c_size_t)]

    return Limits


def _run_event(program: Program, event: Event) -> RunRecord:
    at, started = _iso_now(), time.monotonic()
    env = child_env({
        "OPENWHISPER_EVENT_TYPE": event.type,
        "OPENWHISPER_EVENT_ID": event.id,
        "OPENWHISPER_EVENT_SEQ": str(event.seq),
    })
    code, _stdout, error = run_once(
        [program.program, *program.args], (event.to_json() + "\n").encode("utf-8"),
        timeout_s=program.timeout_s, env=env,
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if not error and code != 0:
        error = f"Exited with code {code}"
    return RunRecord(event.id, at, not error, code, elapsed_ms, error)


# -- records ----------------------------------------------------------------------

_records_lock = threading.Lock()
_records: dict[str, deque] = {}


def _remember(program_id: str, record: RunRecord) -> None:
    with _records_lock:
        _records.setdefault(program_id, deque(maxlen=MAX_RECORDS)).appendleft(record)


def runs(program_id: str) -> list[RunRecord]:
    """Recent runs of one program, newest first (memory only)."""
    with _records_lock:
        return list(_records.get(program_id, ()))


# -- per-program serial runners ---------------------------------------------------

@dataclass
class _Item:
    event: Event
    #: A test run carries its program and a Future; an event run looks its
    #: program up when it starts, so a change in Settings applies at once.
    program: Optional[Program] = None
    future: Optional[Future] = None


class _Runner:
    def __init__(self) -> None:
        self.events: deque = deque()
        self.tests: deque = deque()
        self.thread: Optional[threading.Thread] = None
        self.dropped = 0


_cond = threading.Condition()
_runners: dict[str, _Runner] = {}


def _enqueue(program_id: str, item: _Item) -> None:
    # Caller holds _cond.
    runner = _runners.setdefault(program_id, _Runner())
    if item.future is not None:
        runner.tests.append(item)
    else:
        if len(runner.events) >= MAX_QUEUED:
            dropped = runner.events.popleft()
            runner.dropped += 1
            if runner.dropped == 1 or runner.dropped % 20 == 0:
                logger.warning(
                    "Program hook %s is backing up; dropped its oldest event (%d so far)",
                    program_id, runner.dropped,
                )
            _remember(program_id, RunRecord(
                dropped.event.id, _iso_now(), False, None, 0,
                "Dropped: too many events were waiting.",
            ))
        runner.events.append(item)
    if runner.thread is None:
        runner.thread = threading.Thread(
            target=_drain, args=(program_id,), name="automation-program", daemon=True
        )
        runner.thread.start()


def _drain(program_id: str) -> None:
    """Run one program's waiting items one at a time until none are left."""
    while True:
        with _cond:
            runner = _runners[program_id]
            if runner.tests:
                item = runner.tests.popleft()
                program = item.program
            elif runner.events:
                item = runner.events.popleft()
                program = _current_program(program_id, item.event.type)
                if program is None:
                    continue
            else:
                runner.thread = None
                del _runners[program_id]
                return
        try:
            record = _run_event(program, item.event)
        except Exception as exc:
            logger.warning("Program hook %s failed: %s", program_id, type(exc).__name__)
            record = RunRecord(item.event.id, _iso_now(), False, None, 0,
                               f"The program couldn't run ({type(exc).__name__}).")
        _remember(program_id, record)
        if item.future is not None:
            item.future.set_result(record)


def _current_program(program_id: str, event_type: str) -> Optional[Program]:
    # Caller holds _cond.
    engine = _engine
    program = engine.programs.get(program_id) if engine is not None else None
    if program is None or event_type not in program.events:
        return None
    return program


# -- the subscription -------------------------------------------------------------

class _Engine:
    """Which programs want which events, and the bus subscription."""

    def __init__(self) -> None:
        self.programs: dict[str, Program] = {}
        self._configure_lock = threading.Lock()
        self._bus: Optional[EventBus] = None
        self._subscription: Optional[Subscription] = None
        self._types: frozenset = frozenset()
        self._last_seq = 0
        self._stopping = False

    def configure(self, programs: list, bus: EventBus) -> None:
        enabled = {p.id: p for p in programs if p.enabled and p.events}
        types = frozenset(t for p in enabled.values() for t in p.events)
        with self._configure_lock:
            with _cond:
                if self._stopping:
                    return
                self.programs = enabled
                for program_id, runner in _runners.items():
                    program = enabled.get(program_id)
                    runner.events = deque(
                        i for i in runner.events
                        if program is not None and i.event.type in program.events
                    )
                if bus is self._bus and types == self._types:
                    return
                old = self._subscription
                if bus is not self._bus:
                    self._bus, self._last_seq = bus, 0
                self._types = types
            # Subscribe before closing the old one; an event delivered to
            # both is dropped by its sequence number.
            new = (bus.subscribe(functools.partial(self._on_event, bus), types=types,
                                 label=SUBSCRIPTION_LABEL) if types else None)
            with _cond:
                self._subscription = new
            if old is not None:
                old.close()

    def stop(self) -> None:
        with self._configure_lock:
            with _cond:
                self._stopping = True
                self.programs = {}
                for runner in _runners.values():
                    runner.events.clear()
                subscription, self._subscription = self._subscription, None
            if subscription is not None:
                subscription.close()

    def _on_event(self, bus: EventBus, event: Event) -> None:
        with _cond:
            if self._stopping or bus is not self._bus or event.seq <= self._last_seq:
                return
            self._last_seq = event.seq
            for program in self.programs.values():
                if event.type in program.events:
                    _enqueue(program.id, _Item(event))


_engine: Optional[_Engine] = None


def _configure(engine: _Engine) -> None:
    from services.automation import events
    from services.automation.models import load_programs

    programs = load_programs(_load_settings())
    keep = {p.id for p in programs}
    with _records_lock:
        for program_id in [p for p in _records if p not in keep]:
            del _records[program_id]
    engine.configure(programs, events.bus())


def start() -> None:
    """Begin running enabled programs on their events; idempotent."""
    global _engine
    with _cond:
        if _engine is None:
            _engine = _Engine()
        engine = _engine
    _configure(engine)


def stop() -> None:
    """Stop; waiting events are dropped, a running program finishes within its limit."""
    global _engine
    with _cond:
        engine, _engine = _engine, None
    if engine is not None:
        engine.stop()


def reload() -> None:
    """Saved programs changed."""
    with _cond:
        engine = _engine
    if engine is not None:
        _configure(engine)


def run_test(program_id: str) -> Future:
    """Run one saved program with a ``program.test`` event; Future[RunRecord].

    Works whether or not the program is enabled. It waits for a run of the
    same program already under way, then goes ahead of its waiting events.
    The Future never holds an exception.
    """
    from services.automation.models import find_program
    from services.automation.webhooks import _synthetic_event

    future: Future = Future()
    try:
        program = find_program(_load_settings(), program_id)
    except Exception as exc:
        program = None
        logger.warning("Could not read saved programs: %s", type(exc).__name__)
    if program is None:
        future.set_result(RunRecord("", _iso_now(), False, None, 0, "Save the program first."))
        return future
    event = _synthetic_event(TEST_EVENT_TYPE, {
        "message": "This is a test run from OpenWhisper.",
        "program_id": program.id,
    })
    with _cond:
        _enqueue(program.id, _Item(event, program, future))
    return future
