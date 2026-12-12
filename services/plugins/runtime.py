"""Plugin dispatch. Each enabled snapshot owns its subscriptions and cancellation."""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from services.automation import catalog, events, programs
from services.plugins import library

logger = logging.getLogger(__name__)
EVENT_TIMEOUT_S = 10
FILTER_TIMEOUT_S = 1.5
ACTION_LISTENER = "plugins.action.ran"


@dataclass(frozen=True)
class Run:
    at: str
    trigger: str
    elapsed_ms: int
    result: str
    ok: bool


_recent: deque[tuple[str, Run]] = deque(maxlen=200)
_recent_lock = threading.Lock()


def recent(plugin: library.Plugin) -> list[Run]:
    with _recent_lock:
        return [run for digest, run in _recent if digest == plugin.digest][:20]


def _command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--plugin-worker"]
    return [sys.executable, "-I", "-S", str(Path(__file__).with_name("worker.py"))]


def _environment() -> dict[str, str]:
    # Keep only standard account, locale, display and OS paths. In particular,
    # don't give downloaded scripts API keys from the user's shell or .env.
    keep = {
        "home",
        "path",
        "lang",
        "lc_all",
        "tmp",
        "tmpdir",
        "temp",
        "systemroot",
        "windir",
        "userprofile",
        "appdata",
        "localappdata",
        "display",
        "wayland_display",
        "xdg_runtime_dir",
        "pyinstaller_reset_environment",
    }
    return {key: value for key, value in programs.child_env().items() if key.lower() in keep}


def _worker(
    plugin: library.Plugin, request: dict | None, timeout_s: float, stop=None
) -> tuple[bytes, str]:
    """A missing request only checks syntax. Failures carry host-generated messages."""
    try:
        packet = dict(source=plugin.source, options=plugin.options, request=request)
        code, output, error = programs.run_once(
            _command(),
            json.dumps(packet, ensure_ascii=False).encode("utf-8"),
            timeout_s=timeout_s,
            env=_environment(),
            cancel=stop,
        )
    except Exception:
        return b"", "Couldn't run the plugin worker"
    if stop is not None and stop.is_set():
        return b"", programs.CANCELED
    if error:
        return b"", error
    if request is None and code == 3:
        return b"", "Define handle(request, options) with two positional arguments."
    if code == 2 and 0 < len(output) <= 5 and output.isdigit():
        line = int(output)
        if 0 < line <= plugin.source.count("\n") + 1:
            return b"", f"Plugin error on line {line}"
        return b"", "Plugin error"
    if code != 0:
        return b"", f"Worker exited with code {code}"
    if not output or len(output) >= programs.MAX_STDOUT_BYTES:
        return b"", "Missing or oversized plugin reply"
    return output, ""


def check_source(plugin: library.Plugin) -> library.Plugin:
    """Validate code off the UI thread without importing or executing it."""
    _, error = _worker(plugin, None, EVENT_TIMEOUT_S)
    if error:
        logger.warning("Plugin %s failed validation: %s", plugin.label, error)
        raise library.PluginError(error)
    return plugin


class _Cancel:
    def __init__(self, stopped, job):
        self.stopped, self.job = stopped, job

    def is_set(self):
        return self.stopped.is_set() or (self.job is not None and self.job.is_set())


class Handler:
    """Serial event queue, independent of the time-bounded live text filters."""

    def __init__(self, plugin: library.Plugin, bus: events.EventBus):
        self.plugin = plugin
        self.bus = bus
        self.stopped = threading.Event()
        self._lock = threading.Lock()
        self._pending: deque[events.Event] = deque()
        self._dropped: Counter[str] = Counter()
        self._running = False
        types = [t for t in plugin.triggers if t in catalog.PUBLIC_TYPES]
        label = ACTION_LISTENER if catalog.ACTION_RAN in types else "plugins"
        self.subscription = bus.subscribe(self.enqueue, types=types, label=label) if types else None
        logger.info("Plugin %s active for %s", plugin.label, ", ".join(plugin.triggers))

    def close(self):
        self.stopped.set()
        if self.subscription:
            self.subscription.close()
        with self._lock:
            self._pending.clear()

    def record(self, trigger: str, started: float, result: str, *, ok: bool = True):
        run = Run(
            datetime.now(UTC).isoformat(),
            trigger,
            int((time.monotonic() - started) * 1000),
            result,
            ok,
        )
        with _recent_lock:
            _recent.appendleft((self.plugin.digest, run))
        level = logging.INFO if ok else logging.ERROR
        if ok and trigger == catalog.TRANSCRIPTION_PREVIEW:
            level = logging.DEBUG
        logger.log(
            level, "Plugin %s · %s · %s · %d ms", self.plugin.label, trigger, result, run.elapsed_ms
        )

    def invoke(self, request: dict, timeout_s: float, cancel=None) -> tuple[bytes, str]:
        """Only return host-generated error messages, never a plugin's output on failure."""
        stop = _Cancel(self.stopped, cancel)
        if stop.is_set():
            return b"", programs.CANCELED
        return _worker(self.plugin, request, timeout_s, stop)

    def enqueue(self, event: events.Event):
        # Called by the event dispatcher. No plugin work or disk writes here.
        with self._lock:
            if self.stopped.is_set():
                return
            if len(self._pending) >= programs.MAX_QUEUED:
                self._dropped[self._pending.popleft().type] += 1
            self._pending.append(event)
            if not self._running:
                self._running = True
                threading.Thread(target=self._drain, name="plugin-events", daemon=True).start()

    def _drain(self):
        while True:
            with self._lock:
                if not self._pending:
                    self._running = False
                    return
                event = self._pending.popleft()
                dropped, self._dropped = self._dropped, Counter()
            for trigger, count in dropped.items():
                self.record(trigger, time.monotonic(), f"Queue full, dropped {count}", ok=False)
            started = time.monotonic()
            _, error = self.invoke(event.to_dict(), EVENT_TIMEOUT_S)
            self.record(
                event.type, started, error or "Completed", ok=error in ("", programs.CANCELED)
            )


_lock = threading.Lock()
_active: dict[str, Handler] = {}


def handlers(stage: str) -> list[Handler]:
    with _lock:
        return [h for h in _active.values() if stage in h.plugin.triggers]


def reload() -> None:
    """Keep unchanged subscriptions (and queued events), retire revoked snapshots."""
    from services.settings import settings_manager

    if library.safe_mode():
        logger.warning("All plugins paused by OPENWHISPER_DISABLE_PLUGINS")
        stop()
        return
    with _lock:
        plugins = library.installed(settings_manager.load_all_settings())
        bus = events.bus()
        wanted = {p.id: p for p in plugins if p.enabled}
        for key, handler in list(_active.items()):
            if handler.plugin != wanted.get(key) or handler.bus is not bus:
                handler.close()
                del _active[key]
        # Rebuild the order even if the first plugin was toggled off and on.
        ordered = {key: _active.get(key) or Handler(plugin, bus) for key, plugin in wanted.items()}
        _active.clear()
        _active.update(ordered)


def stop():
    with _lock:
        for handler in _active.values():
            handler.close()
        _active.clear()
