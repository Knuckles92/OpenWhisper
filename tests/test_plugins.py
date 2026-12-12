"""Untrusted install sources, activation and real out-of-process plugin runs."""

import json
import logging
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from services import settings
from services.actions.model import Action, ActionKind
from services.actions.runtime import scripts_listening
from services.automation import events, filters
from services.focus_context import AppIdentity, FocusSnapshot
from services.plugins import library, runtime
from services.settings import SettingsKey, SettingsManager
from services.speech.dictation_pipeline import DictationJob, JobMode
from services.storage import backup
from services.system import diagnostics
from tests import test_automation_foundation_pipeline as pipeline
from tests.test_automation_hooks_programs import wait_until

h = pipeline.h
ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/plugins/separate_dictations.py"
URL = "https://github.com/example/extensions"
AFTER = "after_cleanup"


def source(code="return {}", **fields):
    meta = dict(api=1, id="example.test", name="Example", version="1.2", triggers=[AFTER])
    meta.update(fields)
    return (
        f"# /// openwhisper\n# {json.dumps(meta)}\n# ///\n"
        f"def handle(request, options):\n    {code}\n"
    ).encode()


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.delenv("OPENWHISPER_DISABLE_PLUGINS", raising=False)
    runtime.stop()
    runtime._recent.clear()
    yield
    runtime.stop()


@pytest.fixture
def store(tmp_path, monkeypatch):
    manager = SettingsManager(str(tmp_path / "settings.json"))
    monkeypatch.setattr(settings, "settings_manager", manager)
    return manager


def activate(manager, plugin):
    library.install(manager, plugin)
    library.update(manager, plugin, enabled=True)
    runtime.reload()


@pytest.mark.parametrize(
    "raw",
    [
        b"print('not a plugin')",
        b"\xff",
        b"# /// openwhisper\n# {\n# ///",
        source(api=True),
        source(api=2),
        source(id="../plugin"),
        source(version="v1"),
        source(triggers=[]),
        source(triggers=["unknown"]),
        source(triggers=[{}, []]),
        source(triggers=[AFTER, AFTER]),
        source(options={"secret": []}),
        source(options={"key": 10_000_000}),
        source(enabled=True),
        source().replace(b"def handle", b"def other"),
        # The raw bytes would push PYTEST_CURRENT_TEST past Windows' 32,767-character limit.
        pytest.param(source() + b"x" * library.MAX_BYTES, id="oversized-plugin"),
    ],
)
def test_invalid_or_incompatible_files_are_rejected(raw):
    with pytest.raises(library.PluginError):
        library.parse(raw)


@pytest.mark.parametrize(
    ("url", "suffix"),
    [
        (URL, "HEAD/openwhisper_plugin.py"),
        (URL + ".git/", "HEAD/openwhisper_plugin.py"),
        (URL + "/blob/main/extras/sample.py", "main/extras/sample.py"),
        (
            "https://raw.githubusercontent.com/example/extensions/abc123/plugin.py",
            "abc123/plugin.py",
        ),
    ],
)
def test_github_install_is_a_bounded_single_snapshot(url, suffix, monkeypatch):
    @contextmanager
    def fetch(method, target, **kwargs):
        assert method == "GET"
        assert target == "https://raw.githubusercontent.com/example/extensions/" + suffix
        assert not kwargs["follow_redirects"] and not kwargs.get("auth")
        assert kwargs["verify"].check_hostname and kwargs["timeout"] > 0
        yield httpx.Response(200, stream=httpx.ByteStream(source()))

    monkeypatch.setattr(httpx, "stream", fetch)
    assert library.from_github(url) == library.parse(source(), url)


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/example/extensions",
        "file:///tmp/plugin.py",
        "https://example.net/a/b",
        "https://github.com.example.net/a/b",
        "https://github.com@evil.test/a/b",
        "https://github.com:443/a/b",
        "https://github.com/./..",
        URL + "/blob/main/../test.py",
        URL + "?token=secret",
        URL + "/blob/main/%2ftest.py",
        URL + "/issues/199",
    ],
)
def test_unexpected_sources_never_reach_network(url, monkeypatch):
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: pytest.fail("unexpected network"))
    with pytest.raises(library.PluginError):
        library.from_github(url)


@pytest.mark.parametrize("status", [200, 302, 404])
def test_github_rejects_large_downloads_redirects_and_errors(monkeypatch, status):
    @contextmanager
    def fetch(*args, **kwargs):
        yield httpx.Response(status, stream=httpx.ByteStream(b"x" * (library.MAX_BYTES + 1)))

    monkeypatch.setattr(httpx, "stream", fetch)
    with pytest.raises(library.PluginError):
        library.from_github(URL)


def test_install_never_executes_and_approval_is_for_one_snapshot(store, tmp_path):
    marker = tmp_path / "should-not-exist"
    path = tmp_path / "plugin.py"
    path.write_bytes(
        source().replace(b"def handle", f"open({str(marker)!r}, 'w')\ndef handle".encode())
    )
    plugin = runtime.check_source(library.from_file(path))
    library.install(store, plugin)
    path.write_text("changed", encoding="utf-8")
    assert library.installed(store.load_all_settings()) == [plugin]
    with pytest.raises(library.PluginError):
        library.install(store, plugin)
    runtime.reload()
    assert not runtime.handlers(AFTER) and not marker.exists()
    library.update(store, plugin, enabled=True)
    other = SettingsManager(store.settings_file)
    saved = other.load_all_settings()
    assert library.installed(saved)[0].enabled
    assert library.KEY not in backup._sanitize_settings(saved)
    saved[library.KEY][0]["source"] += "# edited"
    other.save_all_settings(saved)
    runtime.reload()
    assert not runtime.handlers(AFTER)
    with pytest.raises(library.PluginError):
        library.update(store, plugin, enabled=True)
    (current,) = library.installed(other.load_all_settings())
    library.update(other, current, remove=True)
    assert not library.installed(store.load_all_settings())


@pytest.mark.parametrize(
    "raw",
    [
        source("syntax error"),
        source().replace(b"request, options", b"wrong"),
    ],
)
def test_worker_rejects_broken_code_before_installation(raw):
    with pytest.raises(library.PluginError):
        runtime.check_source(library.parse(raw))


@pytest.mark.parametrize(("count", "cleanup"), [(0, True), (1, False), (2, True)])
def test_example_changes_the_actual_pasted_text_only_in_writing_apps(
    h, monkeypatch, count, cleanup
):
    monkeypatch.setattr(settings, "settings_manager", h.settings)
    h.settings.values[SettingsKey.TRANSCRIPT_CLEANUP_ENABLED] = cleanup
    plugin = library.from_file(EXAMPLE)
    library.install(h.settings, plugin)
    library.update(
        h.settings, plugin, enabled=True, options={**plugin.options, "line_breaks": count}
    )
    runtime.reload()
    focus = Future()
    focus.set_result(FocusSnapshot(AppIdentity("Notepad.exe", "Notepad")))
    job = DictationJob(focus=focus, source="hotkey")
    h.controller._pending_audio_path = h.audio
    assert h.runtime._claim_job(job)
    h.runtime.transcribe_audio_file(h.audio)
    original = "ask claude what time it is"
    expected = (original.upper() if cleanup else original) + "\n" * count
    assert h.ui.stages == [expected]
    h.paste.assert_called_once_with()
    assert pipeline._events(h, "transcription.completed")[0].data["text"] == expected
    terminal = Future()
    terminal.set_result(FocusSnapshot(AppIdentity("cmd.exe", "Console")))
    for other in (
        DictationJob(focus=terminal),
        DictationJob(),
        DictationJob(mode=JobMode.ACTION, focus=focus),
    ):
        assert filters.apply(AFTER, original, other, {}).text == original


def test_program_provenance_routing_and_agent_permission(store):
    agent = Action("ch", "Session", ActionKind.CHANNEL)
    saved = {SettingsKey.ACTIONS: [agent.to_dict()]}
    plugin = library.parse(source('return {"text": request["mode"]}', triggers=["before_cleanup"]))
    activate(store, plugin)
    stage = filters.StageRun("before_cleanup", saved)
    assert stage.saved("words", DictationJob()).text == "words"
    job = DictationJob(mode=JobMode.ACTION, action_id="ch")
    assert stage.leased("words", job).text == "words"
    assert not runtime.recent(plugin)
    saved[SettingsKey.API_AGENT_PROMPTS] = True
    result = stage.leased("words", job)
    assert result.text == "action" and result.program_changed


def test_crash_and_bad_reply_keep_text_continue_and_log_without_content(store, caplog, monkeypatch):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("OPENWHISPER_API_TOKEN", "private-token")
    failing = library.parse(
        source(
            'print(request["text"]); raise RuntimeError("private-error")',
            options={"name": "private-value"},
        )
    )
    bad = library.parse(source('return {"text": 37}', id="bad"))
    good = library.parse(
        source(
            'import os; assert "OPENWHISPER_API_TOKEN" not in os.environ; return {"text": request["text"] + "!"}',
            id="finish",
        )
    )
    for plugin in (failing, bad, good):
        activate(store, plugin)
    result = filters.apply(AFTER, "private-text", DictationJob(), {})
    assert result.text == "private-text!" and result.program_changed
    assert runtime.recent(failing)[0].result == "Plugin error on line 5"
    assert not runtime.recent(bad)[0].ok
    assert runtime.recent(good)[0].ok
    assert failing.label in caplog.text and AFTER in caplog.text
    assert "private-" not in caplog.text


def test_timeout_and_cancel_do_not_drop_words(store, monkeypatch):
    plugin = library.parse(source("import time; time.sleep(30)"))
    activate(store, plugin)
    monkeypatch.setattr(runtime, "FILTER_TIMEOUT_S", 0.15)
    start = time.monotonic()
    assert filters.apply(AFTER, "words", DictationJob(), {}).text == "words"
    assert time.monotonic() - start < 2
    assert not runtime.recent(plugin)[0].ok
    cancel = threading.Event()
    cancel.set()
    assert filters.apply(AFTER, "words", DictationJob(), {}, cancel=cancel).text == "words"
    assert len(runtime.recent(plugin)) == 1


def test_event_subscriptions_order_reload_and_revocation(store, tmp_path, monkeypatch):
    bus = events.EventBus()
    monkeypatch.setattr(events, "_bus", bus)
    output = tmp_path / "output.txt"
    plugin = library.parse(
        source(
            f'with open({str(output)!r}, "a") as out: out.write(request["data"]["value"])',
            triggers=["action.ran", AFTER],
        )
    )
    try:
        activate(store, plugin)
        runtime.reload()
        assert scripts_listening({})
        bus.publish("recording.started", {"value": "wrong"})
        for value in ("a", "b", "c"):
            bus.publish("action.ran", {"value": value})
        wait_until(lambda: len(runtime.recent(plugin)) == 3)
        assert output.read_text() == "abc"
        monkeypatch.setenv("OPENWHISPER_DISABLE_PLUGINS", "1")
        runtime.reload()
        assert not scripts_listening({}) and not runtime.handlers(AFTER)
        monkeypatch.delenv("OPENWHISPER_DISABLE_PLUGINS")
        runtime.reload()
        assert scripts_listening({})
        library.disable_all(store)
        runtime.reload()
        assert not scripts_listening({}) and not runtime.handlers(AFTER)
    finally:
        bus.close()


def test_diagnostics_attribute_plugin_failures_without_exporting_metadata(tmp_path, monkeypatch):
    from config import SETTINGS_FILENAME

    monkeypatch.setattr("services.system.gpu_info.nvidia_gpu", lambda: None)
    manager = SettingsManager(str(tmp_path / SETTINGS_FILENAME))
    plugin = library.parse(source(name="private name", options={"test": "private option"}), URL)
    library.install(manager, plugin)
    library.update(manager, plugin, enabled=True)
    handler = diagnostics.FailureCapture(tmp_path / diagnostics.JOURNAL_NAME)
    handler.handle(
        logging.LogRecord(
            "services.plugins.runtime", logging.ERROR, "", 1, "private error", (), None
        )
    )
    report = diagnostics.collect_report(root=tmp_path)
    assert report["plugins"] == dict(installed=1, enabled=1, safe_mode=False)
    assert report["recent_failures"][0]["component"] == "plugins"
    for forbidden in ("private", plugin.id, plugin.digest, URL):
        assert forbidden not in json.dumps(report)


def test_worker_cli_dispatch_before_native_bootstrap():
    packet = dict(source=source('return {"text": "ok"}').decode(), options={}, request={})
    process = subprocess.run(
        [sys.executable, str(ROOT / "main.py"), "--plugin-worker"],
        input=json.dumps(packet).encode(),
        capture_output=True,
        timeout=8,
        check=True,
    )
    assert json.loads(process.stdout) == {"text": "ok"}


@pytest.mark.parametrize(
    "ranges",
    [
        {"count": [3, 1]},
        {"other": [1, 2]},
        {"count": [True, 1]},
        {"count": 2},
    ],
)
def test_ranges_have_to_match_the_option(ranges):
    with pytest.raises(library.PluginError):
        library.parse(source(options={"count": 1}, ranges=ranges))


def test_each_step_keeps_the_last_good_result_and_can_cancel(store):
    first = library.parse(source('return {"text": request["text"] + "!"}'))
    second = library.parse(source('raise Exception(request["text"])', id="second"))
    third = library.parse(source('return {"cancel": request["text"].endswith("!")}', id="third"))
    for plugin in (first, second, third):
        activate(store, plugin)
    outcome = filters.apply(AFTER, "hello", DictationJob(), {})
    assert outcome.canceled and outcome.text == "hello!" and outcome.program_changed
    assert runtime.recent(third)[0].result == "Canceled delivery"


def test_plugin_returning_the_original_words_does_not_claim_an_edit(store):
    plugin = library.parse(source('return {"text": request["text"]}'))
    activate(store, plugin)
    outcome = filters.apply(AFTER, "unchanged", DictationJob(), {})
    assert not outcome.changed and not outcome.program_changed
    assert runtime.recent(plugin)[0].result == "Kept text"


def test_before_cleanup_plugins_receive_timings_until_the_first_edit(store):
    from transcriber.base import TimedSegment, TimedTranscript

    stage = "before_cleanup"
    text = TimedTranscript("Hello", (TimedSegment("Hello", 0.0, 0.5),))
    for key in ("first", "second"):
        plugin = library.parse(
            source(
                'return {"text": request["text"] + "!"} if request.get("segments") else {}',
                id=key,
                triggers=[stage],
            )
        )
        activate(store, plugin)
    result = filters.apply(stage, text, DictationJob(), {})
    assert result.text == "Hello!" and result.program_changed
    assert runtime.recent(plugin)[0].result == "Kept text"


def test_revoke_in_flight_cancels_worker_and_discards_pending_events(store, monkeypatch):
    bus = events.EventBus()
    monkeypatch.setattr(events, "_bus", bus)
    started, stopped = threading.Event(), threading.Event()
    packets = []

    def run(argv, body, *, cancel, **kwargs):
        packets.append(json.loads(body))
        started.set()
        wait_until(cancel.is_set, 5)
        stopped.set()
        return None, b"", "Canceled"

    monkeypatch.setattr(runtime.programs, "run_once", run)
    plugin = library.parse(source(triggers=["recording.started"]))
    try:
        activate(store, plugin)
        bus.publish("recording.started", {"job_id": "first"})
        assert started.wait(3)
        queued = threading.Event()
        bus.subscribe(lambda event: queued.set())
        bus.publish("recording.started", {"job_id": "second"})
        assert queued.wait(3)
        library.disable_all(store)
        runtime.reload()
        assert stopped.wait(3)
        wait_until(lambda: runtime.recent(plugin), 3)
        assert [packet["request"]["data"]["job_id"] for packet in packets] == ["first"]
        assert runtime.recent(plugin)[0].result == "Canceled"
    finally:
        bus.close()
