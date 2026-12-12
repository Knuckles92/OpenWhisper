"""Small non-UI runtime checks used by the frozen application's --self-test."""

import importlib
import multiprocessing
import sys

#: Service and meeting modules reached only from inside functions or by name.
#: Freeze analysis finds the first kind only while the import stays a literal
#: statement, so the self-test imports each to prove the build shipped it.
SERVICE_ON_DEMAND_MODULES = (
    "meeting.agent.installed.acp",
    "services.actions.agents",
    "services.actions.launch",
    "services.actions.routing",
    "services.agent_mcp.app_tools",
    "services.agent_mcp.events_ext",
    "services.automation.api",
    "services.automation.app_control",
    "services.automation.app_control_ext",
    "services.automation.channel_bridge",
    "services.automation.filters",
    "services.automation.meeting_events",
    "services.automation.models",
    "services.automation.programs",
    "services.automation.service",
    "services.automation.signing",
    "services.automation.webhooks",
    "services.plugins.library",
    "services.plugins.runtime",
    "services.plugins.worker",
    "services.audio.audio_devices",
    "services.system.process_env",
    "services.audio.audio_player",
    "services.storage.dictation_stats",
    "services.storage.host_stats",
    "services.focus_context._capture",
    "services.input.synthetic_keys",
    "services.cleanup.text_rewrite",
    "services.cleanup.vocabulary",
    "services.walkthrough.document",
    "services.walkthrough.finish",
    "services.walkthrough.storage",
)
_PLATFORM_MODULES = {
    "win32": (
        "services.input._keyboard_hook_win",
        "services.input._mouse_hook_win",
        "services.input._win_hook_api",
        "services.focus_context._win",
        "services.focus_context._win_uia",
    ),
    "darwin": ("services.input._mouse_monitor_mac", "services.focus_context._mac"),
    "linux": ("services.focus_context._linux",),
}


def service_module_names(platform: str = sys.platform) -> list[str]:
    """Return the non-UI modules the self-test imports on ``platform``."""
    key = platform if platform in ("win32", "darwin") else "linux"
    return [
        *SERVICE_ON_DEMAND_MODULES,
        *_PLATFORM_MODULES[key],
    ]


def import_service_modules(platform: str = sys.platform) -> None:
    """Import every lazily loaded non-UI module for ``platform``."""
    for name in service_module_names(platform):
        importlib.import_module(name)


def check_plugin_worker() -> None:
    """Exercise the bundled Python and binary pipes without reading user plugins."""
    import json

    from services.plugins import library, runtime

    example = library.parse(b'''# /// openwhisper
# {"api":1,"id":"probe","name":"Probe","version":"1","triggers":["after_cleanup"]}
# ///
def handle(request, options):
    return {"text": request["text"] + "!"}
''')
    runtime.check_source(example)
    output, error = runtime._worker(example, {"text": "caf\u00e9"}, timeout_s=10)
    if error or json.loads(output) != {"text": "caf\u00e9!"}:
        raise RuntimeError(f"Plugin worker self-test failed ({error or 'unexpected reply'})")


def _multiprocessing_probe(connection, lock):
    """A spawned worker must never run the application bootstrap."""
    try:
        with lock:
            connection.send([
                name for name in ("config", "ui_qt.bootstrap", "services.application_controller")
                if name in sys.modules
            ])
    finally:
        connection.close()


def check_multiprocessing() -> None:
    """Exercise spawn and the resource tracker without opening an app window."""
    context = multiprocessing.get_context("spawn")
    # A spawn-context lock starts the POSIX resource tracker, including the
    # same path used by tqdm during Whisper's first transcription.
    lock = context.RLock()
    reader, writer = context.Pipe(duplex=False)
    worker = context.Process(target=_multiprocessing_probe, args=(writer, lock))
    try:
        worker.start()
        writer.close()
        if not reader.poll(20):
            raise RuntimeError("Multiprocessing worker did not respond")
        imported = reader.recv()
        worker.join(timeout=5)
        if worker.exitcode != 0:
            raise RuntimeError(f"Multiprocessing worker did not exit cleanly: {worker.exitcode}")
        if imported:
            raise RuntimeError(f"Multiprocessing worker initialized the app: {imported}")
    finally:
        reader.close()
        writer.close()
        if worker.pid is not None:
            if worker.is_alive():
                worker.kill()
            worker.join(timeout=5)
            worker.close()
