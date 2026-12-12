"""Tests for the thin Qt entrypoint import behavior and startup profiler."""
import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ui_qt.startup_profiler import StartupProfiler

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_startup_data(tmp_path, monkeypatch):
    # Importing main applies pending restores before importing the UI. Child
    # import probes must inherit a disposable root as well as the parent.
    monkeypatch.setenv("OPENWHISPER_DATA_DIR", str(tmp_path))


@pytest.mark.parametrize("module", ["ui_qt.main_window", "ui_qt.widgets"])
def test_ui_import_in_fresh_process(module):
    # Collection imports SettingsDialog first, which can hide circular imports.
    # Exercise the main-window/widget-first order on every supported platform.
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help_prints_usage_and_exits_without_opening_the_app(flag):
    result = subprocess.run(
        [sys.executable, "main.py", flag],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    usage = result.stdout
    assert usage.startswith("Usage: openwhisper")
    for option in ("--version", "--diagnostics OUTPUT.json", "--api [--database PATH] [--port N]",
                   "OPENWHISPER_API_TOKEN", "--self-test", "--workflow-smoke [REPORT.json]",
                   "OPENWHISPER_UI=omarchy|classic"):
        assert option in usage
    for internal in ("--local-asr-worker", "--isolated-worker", "--macos-update-helper", "internal"):
        assert internal not in usage


def test_help_loads_neither_qt_nor_the_speech_runtimes():
    code = """
import runpy, sys
sys.argv = ['main.py', '--help']
try:
    runpy.run_path('main.py', run_name='__main__')
except SystemExit as exit:
    assert exit.code == 0, exit.code
loaded = [name for name in sys.modules
          if name.split('.')[0] in ('PyQt6', 'ctranslate2', 'torch', 'numpy', 'services', 'ui_qt')]
assert not loaded, loaded
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_main_import_does_not_eagerly_import_application_controller():
    code = """
import sys
import main
assert hasattr(main, 'main')
assert 'services.application_controller' not in sys.modules
"""

    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr


def test_qapplication_survives_bootstrap_return_until_process_exit():
    # A separate interpreter gives the bootstrap sole ownership of QApplication.
    # The suite's shared qapp would mask the early deallocation.
    code = """
import gc, os, runpy, weakref
from types import SimpleNamespace
from ui_qt import bootstrap

def run_gui(*, on_qt_app_ready, on_main_window_shown):
    global app_ref
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    app = QApplication([])
    app_ref = weakref.ref(app)
    on_qt_app_ready(SimpleNamespace(app=app))
    QTimer.singleShot(0, lambda: QApplication.exit(17))
    return app.exec()

real_exit = os._exit
def check_exit(code):
    gc.collect()
    assert app_ref() is not None, "QApplication destroyed before process exit"
    real_exit(code)

bootstrap.main = run_gui
os._exit = check_exit
runpy.run_path("main.py", run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 17, result.stdout + result.stderr


def test_main_disables_huggingface_telemetry_for_app_and_workers_only():
    code = """
import os
import main
import huggingface_hub.constants as hf_constants
from services.system.process_env import external_env

assert os.environ.get('HF_HUB_DISABLE_TELEMETRY') == '1'
assert hf_constants.HF_HUB_DISABLE_TELEMETRY is True
assert 'HF_HUB_DISABLE_TELEMETRY' not in external_env()
"""
    env = dict(os.environ)
    env.pop("HF_HUB_DISABLE_TELEMETRY", None)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_main_respects_user_hf_telemetry_override():
    code = """
import os
import main
from services.system.process_env import external_env

assert os.environ.get('HF_HUB_DISABLE_TELEMETRY') == '0'
assert external_env().get('HF_HUB_DISABLE_TELEMETRY') == '0'
"""
    env = dict(os.environ)
    env["HF_HUB_DISABLE_TELEMETRY"] = "0"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_speech_process_disables_huggingface_telemetry_by_default(monkeypatch):
    import io
    from unittest.mock import MagicMock

    from services.local_asr import process as local_process

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs["env"]
        proc = MagicMock()
        proc.stdin = io.StringIO()
        proc.stdout = io.StringIO()
        proc.stderr = io.StringIO()
        proc.poll.return_value = 0
        return proc

    monkeypatch.delenv("HF_HUB_DISABLE_TELEMETRY", raising=False)
    monkeypatch.setattr(local_process.subprocess, "Popen", fake_popen)

    worker = local_process.SpeechProcess(sys.executable, isolated=True)
    try:
        assert captured["env"]["HF_HUB_DISABLE_TELEMETRY"] == "1"
    finally:
        worker.close()


def test_windowed_missing_stdio_becomes_writable(monkeypatch):
    # A windowed frozen build has no console: sys.stdout/sys.stderr are None
    # and any library print or tqdm bar dies on "'NoneType' object has no
    # attribute 'write'". The GUI startup guard must give them safe streams.
    import main
    from tqdm import tqdm

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    main._ensure_writable_stdio()

    assert sys.stdout is not None and sys.stderr is not None
    print("a library print")  # noqa: T201 - must not raise
    for _ in tqdm(range(3)):  # must not raise
        pass


def test_writable_stdio_guard_leaves_real_streams_untouched():
    import main

    stdout, stderr = sys.stdout, sys.stderr
    main._ensure_writable_stdio()
    assert sys.stdout is stdout
    assert sys.stderr is stderr


def test_stdio_guard_is_placed_after_every_cli_dispatch():
    # The stdio-sensitive modes (--channel, --local-asr-worker,
    # --isolated-worker) inspect a missing stream on purpose; the GUI guard
    # must only run once all of them have dispatched and exited.
    source = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
    guard_call = source.rindex("_ensure_writable_stdio()")
    for dispatch in ("_handle_early_cli()", "_handle_package_self_test()"):
        assert guard_call > source.index("\n" + dispatch), dispatch


@pytest.mark.parametrize("activation_fails", [False, True])
def test_source_startup_activates_components_before_backend_imports(activation_fails):
    code = """
import sys
import types

import services.update.components

calls = []
def prune_orphans():
    assert 'ctranslate2' not in sys.modules
    calls.append('pruned')
    if sys.argv[1] == 'broken':
        raise OSError('Component store unavailable')
services.update.components.prune_orphans = prune_orphans

activation = types.ModuleType('services.update.component_runtime')
def activate_components():
    assert 'ctranslate2' not in sys.modules
    assert 'services.application_controller' not in sys.modules
    calls.append('activated')
    if sys.argv[1] == 'broken':
        raise RuntimeError('Component unavailable')
activation.activate_components = activate_components
sys.modules['services.update.component_runtime'] = activation
assert not getattr(sys, 'frozen', False)

import main

assert calls == ['pruned', 'activated'], calls
assert hasattr(main, 'main')
"""
    result = subprocess.run(
        [sys.executable, "-c", code, "broken" if activation_fails else "ok"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr


# Startup profiling hooks.

def test_startup_profiler_records_elapsed_times():
    with patch(
        "ui_qt.startup_profiler.time.perf_counter",
        side_effect=[10.25, 10.75],
    ):
        profiler = StartupProfiler(start_time=10.0)
        profiler.mark("first")
        profiler.mark("second")

    assert profiler.events == [("first", 0.25), ("second", 0.75)]


def test_startup_profiler_logs_totals_and_deltas(caplog):
    profiler = StartupProfiler(
        start_time=0.0,
        events=[("first", 0.5), ("second", 0.8)],
    )

    with caplog.at_level(logging.INFO, logger="ui_qt.startup_profiler"):
        profiler.log_summary()

    assert "Startup timing summary:" in caplog.text
    assert "first" in caplog.text
    assert "total=  0.500s" in caplog.text
    assert "delta=  0.500s" in caplog.text
    assert "second" in caplog.text
    assert "total=  0.800s" in caplog.text
    assert "delta=  0.300s" in caplog.text
