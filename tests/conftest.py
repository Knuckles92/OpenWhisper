"""Shared pytest configuration and fixtures for the OpenWhisper test suite.

Putting the project root on sys.path here removes the need for the
``sys.path.insert`` boilerplate that used to be repeated in most test
modules.
"""
from __future__ import annotations

import os
import re
import sys
import ast
import tempfile
from functools import lru_cache
from pathlib import Path

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Coding-agent shells export PYTHONDONTWRITEBYTECODE, which also stops pytest
# caching its assertion-rewritten test modules in the (gitignored) __pycache__.
# Every run then rewrites all of them again: collection takes 13 s instead of
# 6.6 s, and each xdist worker pays that separately.
sys.dont_write_bytecode = False

import pytest


def _disable_tqdm_monitor() -> None:
    """Stop tqdm from starting its watchdog thread.

    The monitor is a daemon thread that wakes every few seconds. One awake
    inside native code while the interpreter finalizes takes the process down
    with an access violation, which replaces pytest's exit status after every
    test has already passed. Setting the interval on the base class before any
    bar exists also covers the subclasses huggingface_hub installs.
    """
    try:
        from tqdm import tqdm
    except ModuleNotFoundError:
        return
    tqdm.monitor_interval = 0


_disable_tqdm_monitor()


def _avoid_http_server_reverse_dns() -> None:
    """Skip reverse-DNS lookup in stdlib HTTPServer.server_bind during tests.

    Python's HTTPServer.server_bind() calls socket.getfqdn(host), which stalls
    for ~35 seconds per lookup on macOS CI runners when reverse DNS times out.
    """
    import http.server
    import socketserver

    def _fast_server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    http.server.HTTPServer.server_bind = _fast_server_bind  # type: ignore[method-assign]


_avoid_http_server_reverse_dns()


_session_status: list[int] = []


@lru_cache(maxsize=None)
def _qt_imports(path: str):
    root = Path(PROJECT_ROOT)
    source_path = Path(path)
    try:
        source = source_path.read_text(encoding="utf-8-sig")
        if "ui_qt" in source or "PyQt6" in source:
            return True, ()
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeError):
        return True, ()
    package = source_path.relative_to(root).parent.parts
    dependencies = set()
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = (".".join(package[:len(package) - node.level + 1]) + "."
                    if node.level else "") + (node.module or "")
            names = [base] + [f"{base}.{alias.name}" for alias in node.names]
        for name in names:
            parts = name.split(".")
            module = root.joinpath(*parts)
            candidates = [module.with_suffix(".py")]
            candidates.extend(root.joinpath(*parts[:i], "__init__.py")
                              for i in range(1, len(parts) + 1))
            dependencies.update(str(candidate) for candidate in candidates if candidate.is_file())
    return False, tuple(dependencies)


@lru_cache(maxsize=None)
def _requires_qt(path: str) -> bool:
    """Conservatively follow local imports, including deferred UI imports.

    Tests may also opt in explicitly with ``pytest.mark.qt``. UI references
    count for monkeypatch/importlib targets. Cache parsed modules so deciding
    fixture scope does not repeat the same import graph for each test case.
    """
    pending, visited = [path], set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        direct, dependencies = _qt_imports(current)
        if direct:
            return True
        pending.extend(dependencies)
    return False


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    """Point the data root at a throwaway folder before anything resolves it.

    Every data path comes from ``config.data_root()``: AppConfig's settings,
    database, recordings and meeting spools, plus backups, remote records and
    the host identity, which call it directly. From a git checkout the root
    is the checkout itself, so the developer's real history, recordings and
    meetings. Collection already reaches it: pytest probes test modules'
    names, which builds the lazy database singleton, and importing main takes
    a data lease and applies any pending restore. ``OPENWHISPER_DATA_DIR``
    comes first in that resolution, and child processes inherit it.

    trylast: pytest attaches its tmp_path factory in its own configure hook.
    """
    os.environ["OPENWHISPER_DATA_DIR"] = str(config._tmp_path_factory.mktemp("data"))
    # A proxy in the developer's environment would carry loopback connections
    # that the no-proxy list does not name exactly (127.0.0.2 under a
    # "127.0.0.0/8" entry, which Python does not read as a range).
    for name in list(os.environ):
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            del os.environ[name]


def pytest_collection_modifyitems(items):
    for item in items:
        if _requires_qt(str(item.path)):
            item.add_marker(pytest.mark.qt)


def pytest_sessionfinish(session, exitstatus):
    _session_status.append(int(exitstatus))


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config):
    """Leave on pytest's status instead of racing native teardown.

    Qt, PortAudio, and the ML runtimes are unloaded in an order Python does not
    control, and about one full-suite run in three dies with an access
    violation *after* the report is written — replacing a passing status with
    0xC0000005. This hook runs once the report and every plugin's teardown are
    done, so there is nothing left to observe. Set
    ``OPENWHISPER_TEST_FULL_TEARDOWN=1`` to keep finalization when debugging
    that crash.
    """
    if os.environ.get("OPENWHISPER_TEST_FULL_TEARDOWN"):
        return
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_session_status[-1] if _session_status else 0)


@pytest.fixture
def tmp_path(request, tmp_path_factory) -> Path:
    """pytest's ``tmp_path`` without listing every earlier test's folder.

    pytest numbers each new folder by scanning the whole base directory, so
    the cost grows with the tests already run. Every test gets one through
    ``_isolated_data_root``, which made this 38 s of a 7-minute run.
    A random suffix needs no scan.
    """
    prefix = re.sub(r"\W", "_", request.node.name)[:30]
    return Path(tempfile.mkdtemp(prefix=prefix, dir=tmp_path_factory.getbasetemp()))


@pytest.fixture(scope="session")
def _session_qt_application():
    from PyQt6.QtWidgets import QApplication
    from ui_qt.utils.font_scale import WidgetStyleFilter

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if sys.platform == "win32":
        # Qt's offscreen plugin does not discover the Windows system fonts.
        os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(os.environ["WINDIR"], "Fonts"))
    app = QApplication.instance() or QApplication([])
    # Standalone widgets need the same token resolution as QtApplication;
    # unresolved local QSS changes both their appearance and size hints.
    style_filter = WidgetStyleFilter(app)
    app.installEventFilter(style_filter)
    yield app
    app.removeEventFilter(style_filter)


@pytest.fixture
def qapp(_session_qt_application):
    """The session's QApplication, for tests that pump or query it directly."""
    return _session_qt_application


@pytest.fixture(scope="session", autouse=True)
def _session_data_root():
    """Name every config path under this process's data root, relative to it.

    The root is pytest_configure's throwaway folder, so a value inside it can
    only have come from ``data_root()``; a path added to AppConfig is moved
    per test without being listed here. Qt callbacks can outlive per-test
    patches and land back in this folder, never in the developer's data.
    """
    from config import config, data_root
    from services.storage.database import db

    root = data_root()
    assert config.SETTINGS_FILE.startswith(root + os.sep), (
        "config was imported before pytest_configure chose the test data root"
    )
    yield {
        name: os.path.relpath(value, root)
        for name, value in vars(config).items()
        if isinstance(value, str) and value.startswith(root + os.sep)
    }
    db.close()


@pytest.fixture(autouse=True)
def _isolated_qt_widgets(
    request, _isolated_data_root, _isolated_credential_store
):
    """Destroy each test's widgets before the next test can restyle them.

    close() only hides most Qt windows, and processEvents() does not flush
    DeferredDelete events without a running event loop. Signal connections
    can also keep Python wrappers alive. Leaving those widgets in allWidgets()
    made later font/theme tests repolish thousands of abandoned controls until
    CI's 20-minute guard killed the suite.

    Preserve widgets owned by broader-scoped fixtures. The data root and
    credentials remain isolated while destruction callbacks run.
    """
    if request.node.get_closest_marker("qt") is None:
        yield
        return
    from PyQt6.QtCore import QCoreApplication, QEvent

    app = request.getfixturevalue("_session_qt_application")
    existing = set(app.allWidgets())
    yield
    created = set(app.allWidgets()) - existing
    for widget in created:
        # Let Qt destroy children in ownership order; deleting controls before
        # their container can invalidate internal popup/layout pointers.
        if widget.parentWidget() not in created:
            widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    # QApplication.quit() inside app.exec() closes the last visible window and
    # can queue a second QEvent.Quit after exec() returns; delivered later via
    # processEvents() outside exec(), it latches quitNow on the worker thread
    # so every subsequent QEventLoop/QSignalSpy.wait() exits immediately.
    QCoreApplication.removePostedEvents(app, QEvent.Type.Quit)


@pytest.fixture
def isolated_app_theme(_session_qt_application):
    """Put the shared app's look back after a test themes or rescales it.

    The session QApplication runs unstyled: no theme.qss, the platform font
    and palette. apply_ui_theme and apply_ui_font_scale change that app's
    stylesheet, font and QPalette and keep the scale, theme manager and
    preference in font_scale; constructing a ThemeManager switches the
    palette @tokens resolve against. Left behind, every later test on the
    xdist worker runs themed, so size tests pass or fail by the order tests
    land on workers. (The colour-scheme hint apply_ui_theme pins is a no-op
    on the offscreen platform.)
    """
    from ui_qt.utils import font_scale, palette

    app = _session_qt_application
    sheet, font, qpalette = app.styleSheet(), app.font(), app.palette()
    percent, manager, preference = (
        font_scale._current_percent, font_scale._theme_manager, font_scale._theme_preference
    )
    tokens = palette.current_palette()
    yield
    palette.set_current_palette(tokens)
    font_scale._theme_manager = manager
    font_scale._theme_preference = preference
    # Widgets that outlive the test are re-resolved at the old scale and palette.
    font_scale.apply_ui_font_scale(percent, app=app)
    app.setStyleSheet(sheet)
    app.setFont(font)
    app.setPalette(qpalette)


@pytest.fixture(autouse=True)
def _isolated_data_root(_session_data_root, tmp_path):
    """Make tmp_path this test's data root.

    Direct ``data_root()`` callers and child processes follow the variable;
    config's paths, resolved once at import, move to the same names here.
    """
    from config import DATA_DIR_ENV, ENV_FILE_NAME, config
    from services.storage import credentials
    from services.settings import settings_manager

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setenv(DATA_DIR_ENV, str(tmp_path))
        for name, relative in _session_data_root.items():
            patcher.setattr(config, name, str(tmp_path / relative))
        # A source checkout's own .env is the lookup's fallback; it holds
        # the developer's real keys, so only this test's root may answer.
        env_file = str(tmp_path / ENV_FILE_NAME)
        patcher.setattr(credentials, "env_file_path", lambda: env_file)
        patcher.setattr(settings_manager, "settings_file", config.SETTINGS_FILE)
        # Bind the real module now: some tests swap services.database in
        # sys.modules, and teardown must still reach this manager.
        from services.storage.database import db
        from services.storage.history_manager import history_manager

        patcher.setattr(db, "_instance", None)
        patcher.setattr(history_manager, "_instance", None)
        yield
        # Release the test's SQLite handles; Windows cannot delete tmp_path
        # while the file, or its -wal and -shm siblings, is still open.
        db.close()


@pytest.fixture(autouse=True)
def _one_settings_manager():
    """Leave no module holding a settings manager a test put in the app's place.

    Without this, which tests pass depends on which ran before them in the
    same process: see ``restore_settings_manager``. A test's own patches are
    undone before this runs, so what is left is only what an import kept.
    """
    from tests.fakes.settings import restore_settings_manager

    loaded = frozenset(sys.modules)
    yield
    restore_settings_manager(loaded)


@pytest.fixture(autouse=True)
def _isolated_credential_store():
    """Point every test at an in-memory credential store.

    The real store is the developer's own Windows Credential Manager or
    Keychain; a test must neither read a real key out of it nor leave one
    behind. Also applies to unittest.TestCase classes.
    """
    from services.storage import credentials

    previous = credentials.set_store(
        credentials.CredentialStore(backend_factory=credentials.memory_backend)
    )
    try:
        yield
    finally:
        credentials.set_store(previous)


@pytest.fixture(autouse=True)
def _null_focus_capture():
    """Keep every test away from the real focused app and its text.

    The platform capture service reads the foreground window and, when
    allowed, the text around its caret through accessibility APIs. Here
    every capture comes back empty unless a test installs its own service.
    """
    from services import focus_context

    previous = focus_context._service
    focus_context.set_service(focus_context.NullCaptureService())
    try:
        yield
    finally:
        focus_context.set_service(previous)


@pytest.fixture(autouse=True)
def _no_real_network_discovery():
    """Keep every test off this computer's real network.

    A sharing host answers discovery on a fixed UDP port and a client
    broadcasts to the LAN (services/remote_asr/discovery.py); Windows also
    reads its network profiles through PowerShell. Here hosts answer on a
    free port, searches go nowhere unless a test names its targets, and
    there are no network profiles.
    """
    from services.remote_asr import discovery, reachability

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(discovery, "DISCOVERY_PORT", 0)
        patcher.setattr(discovery, "broadcast_targets", lambda: [])
        patcher.setattr(discovery, "sweep_addresses", lambda: [])
        patcher.setattr(reachability, "windows_network_profiles", lambda timeout=8.0: [])
        yield


@pytest.fixture(autouse=True)
def _no_real_local_text_servers():
    """Keep tests off the Ollama, LM Studio or vLLM this computer may run.

    Catalog loads, cleanup and Settings ask local servers about their models
    over HTTP. Here nothing answers unless a test hands over a transport.
    """
    import httpx

    from services.ai import local_text_servers, text_model_catalog

    def refused(request):
        raise httpx.ConnectError("no local server in tests", request=request)

    def http(base_url, api_key, timeout):
        return httpx.Client(base_url=local_text_servers.server_root(base_url),
                            transport=httpx.MockTransport(refused))

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(local_text_servers, "_http", http)
        patcher.setattr(text_model_catalog, "_server_specs", {})
        yield


@pytest.fixture
def local_server(monkeypatch):
    """Answer local text server HTTP with a handler; returns requests seen.

    ``local_server(handler)`` routes every probe and catalog request to
    ``handler(httpx.Request) -> httpx.Response``.
    """
    import httpx

    from services.ai import local_text_servers

    def install(handler):
        seen = []

        def record(request):
            seen.append(request)
            return handler(request)

        def http(base_url, api_key, timeout):
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            return httpx.Client(base_url=local_text_servers.server_root(base_url),
                                headers=headers, transport=httpx.MockTransport(record))

        monkeypatch.setattr(local_text_servers, "_http", http)
        return seen

    return install


@pytest.fixture(autouse=True)
def _no_installed_agent_probes(request):
    """Keep Qt tests from running the user's real coding agents.

    Opening Meeting Mode → Intelligence scans for Claude Code, Codex, and
    OpenCode. Showing a walkthrough also prefetches T3 Code threads and
    caches the result across tests. Tests can opt in with their own mocks.
    """
    if request.node.get_closest_marker("qt") is None:
        yield
        return
    from services.ai import t3_code
    from services.ai.installed_agents import AGENT_ORDER, AGENT_SPECS, AgentModel
    from ui_qt.widgets import agent_picker

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(t3_code, "installed", lambda: False)
        patcher.setattr(agent_picker, "scan_installed_agents",
                        lambda refresh=False: dict.fromkeys(AGENT_ORDER))
        patcher.setattr(agent_picker, "cached_agents", lambda: None)
        patcher.setattr(agent_picker, "list_agent_models", lambda agent: [
            AgentModel("", f"{AGENT_SPECS[agent.id].name} default")
        ])
        yield


@pytest.fixture(autouse=True)
def _no_real_portaudio_refresh(request):
    """Keep Qt tests from tearing down the host's real PortAudio driver.

    Opening Quick Record's microphone menu or Settings → Recording re-reads
    PortAudio off-thread when idle so hot-plugged USB microphones appear.
    Tests that pass a fake sounddevice or patch ``refresh_portaudio`` keep
    their own behavior.
    """
    if request.node.get_closest_marker("qt") is None:
        yield
        return
    from services.audio import audio_devices

    real_refresh = audio_devices.refresh_portaudio

    def fake_refresh(sd=None):
        if sd is not None:
            return real_refresh(sd)
        return audio_devices.open_stream_count(include_cached=False) == 0

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(audio_devices, "refresh_portaudio", fake_refresh)
        yield


@pytest.fixture(autouse=True)
def _before_openai_transcription_shutdown():
    """Pin the OpenAI retirement clock to before 2027-02-26.

    Tests that select a retiring OpenAI model must not start failing when the
    real date passes. Tests of the post-shutdown behavior pass ``today`` or
    re-pin ``openai_retirement._today``.
    """
    from datetime import date

    from services.speech import openai_retirement

    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(openai_retirement, "_today", lambda: date(2026, 9, 26))
        yield


@pytest.fixture
def db(tmp_path):
    """A DatabaseManager backed by a throwaway sqlite file."""
    from services.storage.database import DatabaseManager

    manager = DatabaseManager(db_path=str(tmp_path / "test.db"))
    yield manager
    manager.close()


@pytest.fixture
def repo(db):
    """A SqlMeetingRepository on top of the shared ``db`` fixture."""
    from meeting.persist.repository import SqlMeetingRepository

    return SqlMeetingRepository(db=db)
