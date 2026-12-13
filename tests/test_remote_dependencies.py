"""Verified host dependency setup over TLS, including the client recovery UI."""

# ruff: noqa: F811
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from services.update import component_runtime, components
from services.system import gpu_info
from services.remote_asr.client import RemoteEngineError
from services.remote_asr.dependencies import HostRuntimeInstaller, dependency_options
from services.settings import SettingsKey, settings_manager
from tests.test_remote_engine import _connect, _controller, _host_controller, _wait_for
from tests.test_remote_model_management import (  # noqa: F401
    _pump_until,
    downloads,
    managed,
)


@pytest.fixture
def runtimes(monkeypatch):
    state = SimpleNamespace(
        installed=set(),
        manifests={},
        calls=[],
        entered=threading.Event(),
        release=threading.Event(),
        activation=True,
        error=False,
        incomplete=False,
    )
    state.release.set()
    coordinator = components.ComponentCoordinator()
    monkeypatch.setattr(components, "component_coordinator", coordinator)
    monkeypatch.setattr(components, "current_platform_tag", lambda: "linux_x86_64")
    monkeypatch.setattr(components, "is_installed", lambda key: key in state.installed)
    monkeypatch.setattr(components, "read_manifest", state.manifests.get)
    monkeypatch.setattr(
        components,
        "gpu_runtime_available",
        lambda: "gpu-accel" in state.installed and state.activation,
    )
    monkeypatch.setattr(
        gpu_info,
        "nvidia_gpu",
        lambda: gpu_info.NvidiaGpu("NVIDIA RTX 2060", 6144, (7, 5)),
    )
    monkeypatch.setattr(
        component_runtime,
        "activate_component",
        lambda key: (state.activation, "private-host-path"),
    )

    def install(key, entry, progress, cancel):
        state.calls.append((key, entry))
        progress("Downloading", 25, 100)
        state.entered.set()
        assert state.release.wait(5)
        if state.error:
            raise OSError("secret-token in https://secret@example.com/private/path")
        if cancel.is_set():
            raise components.ComponentCanceled()
        if not state.incomplete:
            state.installed.add(key)
            state.manifests[key] = entry
        progress("Installing", 100, 100)

    monkeypatch.setattr(components, "install_component", install)
    state.coordinator = coordinator
    yield state
    state.release.set()
    assert _wait_for(lambda: not coordinator.is_any_installing())


def test_linux_catalog_explains_cpu_gpu_and_unsupported_engines(managed, runtimes):
    managed.service.set_model_management(True)
    result = managed.service.remote_model_request("model_catalog")
    models = {item["model"]: item for item in result["models"]}
    assert result["can_install_runtime"] and result["installation"] == {}
    for model in ("nemotron-3.5", "parakeet-v3"):
        cpu, gpu = models[model]["dependencies"]
        assert cpu["installable"] and gpu["installable"]
        assert gpu["component"] == "asr-nvidia-cuda" and gpu["download_bytes"] > 0
        assert not gpu["ready"]
    cpu, gpu = models["qwen-0.6b"]["dependencies"]
    assert cpu["component"] == gpu["component"] == "asr-transcribe"
    assert cpu["installable"] and gpu["installable"]
    assert "platform" in models["moonshine-small"]["dependencies"][0]["reason"]
    assert not models["moonshine-small"]["dependencies"][0]["installable"]
    assert models["tiny"]["dependencies"][1]["component"] == "gpu-accel"


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"family": [], "model": "nemotron-3.5", "device": "cuda"},
        {"family": "nemotron", "model": "nemotron-3.5", "device": []},
        {
            "family": "nemotron",
            "model": "nemotron-3.5",
            "device": "cuda",
            "url": "https://untrusted.invalid",
        },
        {
            "family": "nemotron",
            "model": "nemotron-3.5",
            "device": "cuda",
            "component": "meeting-agent",
        },
        {"family": "nemotron", "model": "../../arbitrary", "device": "cuda"},
    ],
)
def test_install_accepts_only_bundled_model_device_requests(managed, runtimes, fields):
    managed.service.set_model_management(True)
    with pytest.raises(RuntimeError):
        managed.service.remote_model_request("install_runtime", **fields)
    assert not runtimes.calls


def test_install_survives_disconnect_reports_progress_and_uses_host_archive(
    managed, runtimes
):
    managed.service.set_model_management(True)
    runtimes.release.clear()
    request = managed.service.remote_model_request
    try:
        response = request(
            "install_runtime", family="nemotron", model="nemotron-3.5", device="cuda"
        )
        assert response["installation"]["state"] == "installing"
        assert runtimes.entered.wait(2)
        status = request("model_catalog")["installation"]
        assert (status["done"], status["total"]) == (25, 100)
        assert (
            request(
                "install_runtime", family="parakeet", model="parakeet-v3", device="cuda"
            )["installation"]
            == status
        )
        with pytest.raises(RuntimeError, match="in progress"):
            request(
                "install_runtime", family="nemotron", model="nemotron-3.5", device="cpu"
            )
        managed.service.set_model_management(False)
        runtimes.release.set()
        assert _wait_for(
            lambda: managed.service._runtime_installer.job().get("state") == "complete"
        )
        assert managed.engine.model == "parakeet-v3", (
            "Installing must not switch the engine"
        )
        managed.service.set_model_management(True)
        catalog = request("model_catalog")
        model = next(
            item for item in catalog["models"] if item["model"] == "nemotron-3.5"
        )
        assert model["dependencies"][1]["ready"]
        assert runtimes.calls[0][1]["platform"] == "linux_x86_64"
        assert runtimes.calls[0][1]["archives"][0]["sha256"]
        request(
            "install_runtime", family="nemotron", model="nemotron-3.5", device="cuda"
        )
        assert len(runtimes.calls) == 1
    finally:
        runtimes.release.set()


def test_install_rechecks_permission_and_revocation_on_existing_connection(
    managed, runtimes
):
    managed.service.set_model_management(True)
    connection = _connect(managed.host, managed.pairing)
    try:
        assert connection.ready["capabilities"]["runtime_installation"] is True
        managed.service.set_model_management(False)
        with pytest.raises(RuntimeError, match="disabled"):
            connection.request(
                "install_runtime",
                family="nemotron",
                model="nemotron-3.5",
                device="cuda",
            )
        managed.service.set_model_management(True)
        managed.host.registry.remove(managed.pairing.device_id)
        with pytest.raises(RuntimeError):
            connection.request(
                "install_runtime",
                family="nemotron",
                model="nemotron-3.5",
                device="cuda",
            )
        assert not runtimes.calls
    finally:
        connection.close()


def test_legacy_host_explains_runtime_upgrade(managed, runtimes, monkeypatch):
    managed.service.set_model_management(True)
    send = managed.host._send

    def legacy(ws, message):
        message.get("capabilities", {}).pop("runtime_installation", None)
        send(ws, message)

    monkeypatch.setattr(managed.host, "_send", legacy)
    with pytest.raises(RemoteEngineError, match="Update OpenWhisper"):
        managed.service.remote_model_request(
            "install_runtime", family="nemotron", model="nemotron-3.5", device="cuda"
        )
    assert not runtimes.calls


def test_legacy_catalog_cannot_override_the_hosts_cohere_readiness(
    managed, runtimes, downloads, monkeypatch
):
    from ui_qt.dialogs.remote_models import RemoteModelsPane

    model = "cohere-transcribe-2.0"
    runtimes.installed.add("asr-transcribe")
    runtimes.manifests["asr-transcribe"] = {"version": "0.5.2-linux"}
    managed.service.set_model_management(True)
    downloads.cached.add(model)
    send = managed.host._send

    def legacy(ws, message):
        result = message.get("result") or {}
        if result.pop("engine_by_backend", None):
            entry = next(m for m in result["models"] if m["model"] == model)
            entry["runtime_ready"] = True
            for dep in entry["dependencies"]:
                dep.pop("update_required")
                dep.pop("update_available")
                dep.update(installed=True, ready=True, installable=False, reason="")
        send(ws, message)

    monkeypatch.setattr(managed.host, "_send", legacy)
    pane = RemoteModelsPane(managed.service, "studio")
    pane.show()
    try:
        assert _pump_until(lambda: pane._valid and not pane._busy)
        pane.select_model(f"cohere_transcribe:{model}")
        assert not pane._choice()["runtime_ready"]
        assert not pane.select_button.isEnabled() and not pane.install_button.isEnabled()
        assert "Update OpenWhisper" in pane.runtime_detail.text()
    finally:
        pane.close()


def test_install_rejects_missing_or_older_gpu_and_unsupported_platform(
    runtimes, monkeypatch
):
    installer = HostRuntimeInstaller()
    monkeypatch.setattr(gpu_info, "nvidia_gpu", lambda: None)
    with pytest.raises(RuntimeError, match="driver"):
        installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
    monkeypatch.setattr(
        gpu_info, "nvidia_gpu", lambda: gpu_info.NvidiaGpu("GTX 1050 Ti", 4096, (6, 1))
    )
    # Without a Vulkan release for the host's platform, older GPUs stay on CPU.
    monkeypatch.setattr(components, "current_platform_tag", lambda: "win_amd64")
    with pytest.raises(RuntimeError, match="Turing"):
        installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
    monkeypatch.setattr(components, "current_platform_tag", lambda: "linux_x86_64")
    assert dependency_options("local_whisper")[1]["installable"]
    with pytest.raises(RuntimeError, match="platform"):
        installer.install("moonshine", "moonshine-small", "cpu", "laptop")
    assert not runtimes.calls


def test_qwen_gpu_option_uses_shared_runtime_without_an_nvidia_gpu(runtimes, monkeypatch):
    monkeypatch.setattr(gpu_info, "nvidia_gpu", lambda: None)
    cpu, gpu = dependency_options("qwen_asr")
    assert cpu["component"] == gpu["component"] == "asr-transcribe"
    assert gpu["installable"]
    runtimes.installed.add("asr-transcribe")
    assert dependency_options("qwen_asr")[1]["ready"]


def test_shared_runtime_update_is_required_only_for_models_that_need_it(runtimes, downloads):
    from services.remote_asr.model_management import HostModelManager
    from services.remote_asr.runtime import runtime_state, validate_runtime

    runtimes.installed.add("asr-transcribe")
    runtimes.manifests["asr-transcribe"] = {"version": "0.5.2-linux"}
    downloads.cached.update(("cohere-transcribe-2.0", "parakeet-unified-en", "qwen-0.6b"))
    catalog = HostModelManager().catalog()
    models = {m["model"]: m for m in catalog["models"]}
    cohere = models["cohere-transcribe-2.0"]
    assert cohere["cached"] and not cohere["runtime_ready"]
    for dep in cohere["dependencies"]:
        assert dep["installed"] and not dep["ready"] and dep["installable"]
        assert dep["update_available"] and dep["update_required"]
        assert "Update the transcribe.cpp runtime" in dep["reason"]
    assert not runtime_state(cohere)["devices"]
    with pytest.raises(ValueError, match="Update the transcribe.cpp runtime"):
        validate_runtime(cohere, cohere["family"], cohere["model"], {"device": "cpu"})
    for name in ("parakeet-unified-en", "qwen-0.6b"):
        other = models[name]
        assert catalog["engine_by_backend"][other["family"]] == "transcribe_cpp"
        assert other["runtime_ready"]
        for dep in other["dependencies"]:
            assert dep["ready"] and dep["update_available"] and not dep["update_required"]


def test_optional_update_verifies_the_new_manifest_and_can_retry(runtimes):
    runtimes.installed.add("asr-transcribe")
    runtimes.manifests["asr-transcribe"] = {"version": "0.5.2-linux"}
    runtimes.incomplete = True
    finished = threading.Event()
    installer = HostRuntimeInstaller(finished.set)
    installer.install("qwen_asr", "qwen-0.6b", "cpu", "laptop")
    assert finished.wait(2) and installer.job()["state"] == "failed"
    assert not dependency_options("cohere_transcribe")[0]["ready"]
    runtimes.incomplete = False
    finished.clear()
    installer.install("qwen_asr", "qwen-0.6b", "cpu", "laptop")
    assert finished.wait(2) and installer.job()["state"] == "complete"
    installer.install("cohere_transcribe", "cohere-transcribe-2.0", "cuda", "laptop")
    assert [key for key, _ in runtimes.calls] == ["asr-transcribe", "asr-transcribe"]
    assert all(dep["ready"] and not dep["update_available"] for dep in dependency_options("cohere_transcribe"))


@pytest.mark.parametrize("ui_mode", ["classic", "omarchy"])
@pytest.mark.usefixtures("isolated_app_theme")
def test_paired_host_updates_before_confirming_a_model_switch(
    managed, runtimes, downloads, monkeypatch, ui_mode, qapp
):
    from ui_qt.dialogs.remote_models import RemoteModelsPane
    from ui_qt.utils.font_scale import apply_ui_font_scale
    from ui_qt.utils.theme_manager import ThemeManager

    monkeypatch.setenv("OPENWHISPER_UI", ui_mode)
    apply_ui_font_scale(100, app=qapp, theme_manager=ThemeManager())
    managed.service.set_model_management(True)
    runtimes.installed.add("asr-transcribe")
    runtimes.manifests["asr-transcribe"] = {"version": "0.5.2-linux"}
    family, model = "cohere_transcribe", "cohere-transcribe-2.0-nano"
    key = f"{family}:{model}"
    pane = RemoteModelsPane(managed.service, "studio")
    prompts = []

    def confirm(title, text):
        prompts.append((title, text))
        return True

    monkeypatch.setattr(pane, "_confirm", confirm)
    pane.resize(670, 500)
    pane.show()
    try:
        assert _pump_until(lambda: pane._valid and not pane._busy)
        pane.select_rail("cohere")
        row = pane._rows[key]
        row.action_button.click()
        assert _pump_until(lambda: row.is_cached and not pane._busy)
        assert downloads.calls == [model] and not runtimes.calls
        assert "Update the transcribe.cpp runtime" in pane.status.text()
        assert row.secondary_button.text() == "Update engine"
        assert row.action_button.isHidden() and not pane.select_button.isEnabled()
        assert pane.install_button.isEnabled() and "Update" in pane.install_button.text()
        for device in ("cpu", "cuda"):
            with pytest.raises(RuntimeError, match="Update the transcribe.cpp runtime"):
                managed.service.remote_model_request("select_model", family=family, model=model, device=device)
        assert managed.engine.model == "parakeet-v3"

        pane.pivot_by_engine_button.click()
        assert pane.current_rail_key() == "engine:transcribe_cpp"
        assert pane._engine_rail_items["transcribe_cpp"].count_label.property("attention")
        assert pane._rows["qwen_asr:qwen-0.6b"].isVisible()
        assert pane._rows["parakeet_unified:parakeet-unified-en"].isVisible()
        assert not pane._rows["parakeet:parakeet-v3"].isVisible()
        assert row.engine_badge.text() == "Cohere Transcribe"
        assert pane.banner_runtime_box_button.text() == "Update engine"
        assert pane.banner_runtime_box_button.isVisible()
        assert row.width() <= pane.library_scroll_area.viewport().width()
        assert pane.banner_runtime_box_button.width() >= pane.banner_runtime_box_button.sizeHint().width()
        pane.banner_device_combo.setCurrentIndex(pane.banner_device_combo.findData("cpu"))
        assert pane.device_combo.currentData() == "cpu"
        monkeypatch.setattr(pane, "_confirm", lambda *_: False)
        row.secondary_button.click()
        assert not pane._busy and not runtimes.calls
        monkeypatch.setattr(pane, "_confirm", confirm)
        runtimes.release.clear()
        pane.banner_runtime_box_button.click()
        assert _pump_until(lambda: pane._poll.isActive() and pane.install_progress.value() == 25)
        assert prompts[-1][0] == "Update engine on host?"
        assert "transcribe.cpp" in prompts[-1][1]
        assert not pane.select_button.isEnabled() and not pane.install_button.isEnabled()
        runtimes.release.set()
        assert _wait_for(lambda: managed.service._runtime_installer.job().get("state") == "complete")
        pane.refresh_host()
        assert _pump_until(lambda: not pane._busy and pane.select_button.isEnabled())
        assert not pane._engine_rail_items["transcribe_cpp"].count_label.property("attention")
        assert pane.device_combo.currentData() == "cpu"
        assert len(runtimes.calls) == 1 and runtimes.calls[0][0] == "asr-transcribe"
        assert managed.engine.model == "parakeet-v3"
        row.engine_badge.clicked.emit()
        assert pane.rail_mode() == "model" and pane.current_rail_key() == "cohere"
        assert row.action_button.text() == "Use on host"
        row.action_button.click()
        assert "every connected client" in prompts[-1][1]
        assert _pump_until(lambda: not pane._busy and managed.engine.model == model)
    finally:
        runtimes.release.set()
        pane.close()


@pytest.mark.parametrize("load_error", ["", "Not enough memory to load the model."])
def test_client_update_retries_the_selected_cohere_model_without_switching(
    managed, runtimes, downloads, monkeypatch, load_error
):
    from services.local_asr import cache
    from services.remote_asr.engines import SpeechWorkerEngine
    from services.runtime.remote import RemoteRuntime
    from transcriber.optional_backend import LocalSpeechBackend
    from transcriber.remote_backend import RemoteSpeechBackend
    from ui_qt.dialogs.remote_models import RemoteModelsPane

    family, model = "cohere_transcribe", "cohere-transcribe-2.0-nano"
    runtimes.installed.add("asr-transcribe")
    runtimes.manifests["asr-transcribe"] = {"version": "0.4.1-linux"}
    downloads.cached.add(model)
    monkeypatch.setattr(cache, "is_cached", downloads.cached.__contains__)
    monkeypatch.setattr("transcriber.optional_backend.resolve_runtime", lambda *_: ("asr-transcribe", "cpu"))
    backend = LocalSpeechBackend(family, model, device="cpu")
    start_worker = Mock()
    start_worker.return_value.process.poll.return_value = None
    start_worker.return_value.request.return_value = {"device": "cpu"}
    if load_error:
        start_worker.return_value.request.side_effect = RuntimeError(load_error)
    monkeypatch.setattr("services.local_asr.process.SpeechProcess", start_worker)
    monkeypatch.setattr(components, "active_component_dir", lambda _: "runtime")
    monkeypatch.setattr(cache, "load_path", lambda _: "model")
    backend.warmup = Mock()
    backend.reload_model()
    assert "Update the transcribe.cpp runtime" in backend.last_error
    start_worker.assert_not_called()

    # Use the real failed backend in both the speech and management handshakes.
    service = managed.service
    service.set_model_management(True)
    monkeypatch.setattr(managed.engine, "describe", SpeechWorkerEngine(backend).describe)
    host = _controller(backend, [])
    host._current_model_name = family
    host.transcription_backends = {family: backend}
    host._reload_in_flight = False
    host.reload_whisper_model.side_effect = lambda: setattr(host, "_reload_pending", True)
    host._engine_settled = lambda: not host._reload_pending and not host._reload_in_flight
    host.remote.host_recovery_requested.connect(host.remote._recover_host_engine)
    service._runtime_installer._on_activated = host.remote.on_host_runtime_activated
    service._engine_settled = managed.host._engine_settled = host.remote.host_engine_settled

    remote = RemoteSpeechBackend()
    events = []
    client = _controller(remote, events)
    client.remote_engine = service
    client.remote = RemoteRuntime(client)
    client.remote.connect_signals()
    service.on_host_catalog = client.remote.remote_catalog_received.emit
    pane = RemoteModelsPane(service, "studio")
    pane._poll.setInterval(100)
    monkeypatch.setattr(pane, "_confirm", lambda *_: True)
    try:
        client._reload_worker()
        assert "Update the transcribe.cpp runtime" in remote.last_error
        client.remote.cancel_retry()
        client.remote._retry_step = 4
        client.remote._schedule_retry()
        pane.show()
        assert _pump_until(lambda: pane._valid and not pane._busy)
        pane.select_model(f"{family}:{model}")
        pane.install_button.click()
        # Even before Qt picks up the request, clients must keep polling.
        assert _wait_for(lambda: service._runtime_installer.job().get("state") == "complete")
        host.reload_whisper_model.assert_not_called()
        assert not host.remote.host_engine_settled()
        assert _pump_until(lambda: host._reload_pending and pane._catalog.get("engine_loading"))
        host.reload_whisper_model.assert_called_once()
        assert pane._poll.isActive() and "Loading" in pane.engine_label.text()
        assert not pane.select_button.isEnabled() and not remote.is_available()

        # Finish the queued reload. No Refresh or Use on host action is needed.
        host._reload_in_flight = True
        host._reload_pending = False
        host._reload_worker()
        assert backend.is_available() == (not load_error), backend.device_info
        assert _pump_until(lambda: "Update the transcribe.cpp runtime" not in remote.last_error
                           and not client.remote.restoring and not pane._busy
                           and not pane._catalog.get("engine_loading"))
        assert not pane._poll.isActive()
        assert pane._rows[f"{family}:{model}"].is_active == (not load_error)
        assert remote.model_name == model and remote.is_available() == (not load_error)
        assert ("device_info_update", remote.device_info, not load_error) in events
        if load_error:
            assert load_error in remote.last_error
            assert load_error in pane.status.text()
        else:
            assert not remote.last_error and not client.remote._retry_timer.isActive()
            assert "active on the host" in pane.status.text()
            assert pane.device_combo.currentData() == "cpu"
            assert not pane.select_button.isEnabled()
        host.remote.on_host_runtime_activated("asr-transcribe")
        assert host.remote.host_engine_settled()
        host.reload_whisper_model.assert_called_once()
        start_worker.assert_called_once()
    finally:
        pane.close()
        client.remote.stop_timers()
        host.remote.stop_timers()
        remote.cleanup()
        backend.cleanup()


def test_host_defers_recovery_until_idle_and_rechecks_the_selected_engine():
    backend = SimpleNamespace(runtime_component="asr-transcribe", waiting_for_runtime="asr-transcribe",
                              is_available=lambda: False, is_model_missing=False)
    host = _controller(backend, [])
    host._reload_in_flight = False
    host.remote.host_recovery_requested.connect(host.remote._recover_host_engine)
    host.recorder.is_recording = True
    try:
        host.remote.on_host_runtime_activated("asr-nvidia-cuda")
        assert not host.remote._recovery_timer.isActive()
        host.remote.on_host_runtime_activated("asr-transcribe")
        assert host.remote._recovery_timer.isActive()
        host.reload_whisper_model.assert_not_called()
        host.recorder.is_recording = False
        host.current_backend = None
        host.remote._recover_host_engine()
        host.reload_whisper_model.assert_not_called()
        host.current_backend = backend
        host.remote.on_host_runtime_activated("asr-transcribe")
        host.reload_whisper_model.assert_called_once()
    finally:
        host.remote.stop_timers()


def test_older_gpu_linux_host_installs_the_vulkan_runtime(runtimes, monkeypatch):
    monkeypatch.setattr(
        gpu_info,
        "nvidia_gpu",
        lambda: gpu_info.NvidiaGpu("NVIDIA GeForce GTX 1050 Ti", 4096, (6, 1)),
    )
    for family in ("parakeet", "nemotron"):
        _cpu, gpu = dependency_options(family)
        assert (gpu["device"], gpu["component"], gpu["label"]) == (
            "cuda", "asr-nvidia-vulkan", "NVIDIA Speech GPU (Vulkan)"
        )
        assert gpu["installable"] and not gpu["reason"]
        assert gpu["download_bytes"] == 18_014_113
    finished = threading.Event()
    installer = HostRuntimeInstaller(finished.set)
    installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
    assert finished.wait(2) and installer.job()["state"] == "complete"
    assert [key for key, _entry in runtimes.calls] == ["asr-nvidia-vulkan"]
    _cpu, gpu = dependency_options("nemotron")
    assert gpu["ready"] and not gpu["installable"]


def test_local_install_claim_prevents_duplicate_remote_install(runtimes):
    installer = HostRuntimeInstaller()
    assert runtimes.coordinator.begin_install("asr-nvidia-cuda")
    try:
        with pytest.raises(RuntimeError, match="already"):
            installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
        assert not runtimes.calls
    finally:
        runtimes.coordinator.end_install("asr-nvidia-cuda")


@pytest.mark.parametrize("failure", ["error", "incomplete", "cancel", "activation"])
def test_install_failure_releases_claim_and_reports_recovery(runtimes, failure):
    finished = threading.Event()
    activated = []
    installer = HostRuntimeInstaller(finished.set, on_activated=activated.append)
    if failure in ("error", "incomplete"):
        setattr(runtimes, failure, True)
    elif failure == "activation":
        runtimes.activation = False
    else:
        runtimes.release.clear()
    installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
    if failure == "cancel":
        assert runtimes.entered.wait(2)
        runtimes.coordinator.cancel_install("asr-nvidia-cuda")
        runtimes.release.set()
    assert finished.wait(2)
    job = installer.job()
    assert job["state"] == ("restart_required" if failure == "activation" else "failed")
    assert not activated
    assert "secret" not in job["error"] and "private-host" not in job["error"]
    assert not runtimes.coordinator.is_any_installing()
    if failure == "error":
        runtimes.error = False
        finished.clear()
        installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
        assert finished.wait(2) and installer.job()["state"] == "complete"
        assert activated == ["asr-nvidia-cuda"]


def test_thread_start_failure_is_recoverable(runtimes, monkeypatch):
    installer = HostRuntimeInstaller()
    monkeypatch.setattr(
        threading.Thread,
        "start",
        lambda _: (_ for _ in ()).throw(RuntimeError("private error")),
    )
    with pytest.raises(RuntimeError, match="Couldn't start"):
        installer.install("nemotron", "nemotron-3.5", "cuda", "laptop")
    assert installer.job()["state"] == "failed"
    assert not runtimes.coordinator.is_any_installing()


def test_select_device_requires_cached_model_ready_runtime_and_permission(
    managed, runtimes, downloads
):
    request = managed.service.remote_model_request
    managed.service.set_model_management(True)
    with pytest.raises(RuntimeError, match="Download"):
        request("select_model", family="nemotron", model="nemotron-3.5", device="cuda")
    downloads.cached.add("nemotron-3.5")
    with pytest.raises(RuntimeError, match="Install"):
        request("select_model", family="nemotron", model="nemotron-3.5", device="cuda")
    runtimes.installed.add("asr-nvidia-cuda")
    result = request(
        "select_model", family="nemotron", model="nemotron-3.5", device="cuda"
    )
    assert result["engine"]["model"] == "nemotron-3.5"
    managed.service.set_model_management(False)
    connection = _connect(managed.host, managed.pairing)
    try:
        with pytest.raises(RuntimeError, match="disabled"):
            connection.request(
                "select_model", family="nemotron", model="nemotron-3.5", device="cuda"
            )
    finally:
        connection.close()


def test_controller_applies_target_device_and_refuses_activity(runtimes, downloads):
    runtimes.installed.add("asr-nvidia-cuda")
    downloads.cached.add("nemotron-3.5")
    controller = _host_controller("nemotron")
    controller._reload_in_flight = False
    assert (
        controller._switch_engine_to(
            "nemotron", "nemotron-3.5", "laptop", target_device="cuda"
        )
        is None
    )
    assert settings_manager.get(SettingsKey.LOCAL_ASR_DEVICES)["nemotron"] == "cuda"
    controller.reload_whisper_model.assert_called_once()
    controller.recorder.is_recording = True
    assert "transcribing" in controller._switch_engine_to(
        "nemotron", "nemotron-3.5", "laptop", target_device="cpu"
    )
    assert settings_manager.get(SettingsKey.LOCAL_ASR_DEVICES)["nemotron"] == "cuda"


def test_controller_rechecks_runtime_before_saving_a_stale_host_selection(runtimes, downloads):
    model = "cohere-transcribe-2.0-nano"
    downloads.cached.add(model)
    runtimes.installed.add("asr-transcribe")
    runtimes.manifests["asr-transcribe"] = {"version": "0.5.2-linux"}
    controller = _host_controller()
    controller._reload_in_flight = False
    before = settings_manager.load_all_settings()
    with pytest.raises(RuntimeError, match="Update the transcribe.cpp runtime"):
        controller._switch_engine_to("cohere_transcribe", model, "laptop", target_device="cpu")
    assert settings_manager.load_all_settings() == before
    controller.ui_controller.select_transcription_backend.assert_not_called()
    controller.reload_whisper_model.assert_not_called()


def test_browser_installs_then_enables_selected_gpu_without_changing_local_settings(
    managed, runtimes, downloads, monkeypatch
):
    from PyQt6.QtWidgets import QMessageBox

    from ui_qt.dialogs.remote_models import RemoteModelsPane

    managed.service.set_model_management(True)
    downloads.cached.add("nemotron-3.5")
    before = settings_manager.load_all_settings()
    runtimes.release.clear()
    pane = RemoteModelsPane(managed.service, "linux-host")
    pane.show()
    try:
        assert _pump_until(lambda: pane._valid and not pane._busy)
        pane.select_model("nemotron:nemotron-3.5")
        pane.device_combo.setCurrentIndex(pane.device_combo.findData("cuda"))
        assert (
            pane.install_button.isEnabled() and not pane.select_button.isEnabled()
        )
        assert "NVIDIA Speech GPU" in pane.runtime_detail.text()
        monkeypatch.setattr(
            QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No
        )
        pane.install_button.click()
        assert not runtimes.calls
        monkeypatch.setattr(
            QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
        )
        pane.install_button.click()
        assert _pump_until(lambda: pane._poll.isActive())
        assert pane.install_progress.value() == 25
        assert not pane.install_button.isEnabled()
        runtimes.release.set()
        assert _wait_for(
            lambda: managed.service._runtime_installer.job().get("state") == "complete"
        )
        pane._request("model_catalog")
        assert _pump_until(lambda: not pane._busy)
        assert pane.device_combo.currentData() == "cuda"
        assert pane.select_button.isEnabled()
        assert not pane._poll.isActive()
        # TLS authentication legitimately updates the host's last-seen device
        # timestamp; installing must leave every engine/client setting alone.
        after = settings_manager.load_all_settings()
        assert {k: v for k, v in after.items() if k != "remote_host_devices"} == {
            k: v for k, v in before.items() if k != "remote_host_devices"
        }
        pane.search.setText("Nemotron")
        assert sum(not row.isHidden() for row in pane._rows.values()) == 1
    finally:
        runtimes.release.set()
        pane.close()


def test_browser_legacy_host_keeps_use_action_and_explains_setup():
    from ui_qt.dialogs.remote_models import RemoteModelsPane

    pane = RemoteModelsPane(None, "old-host")
    pane._on_finished(
        pane._request_token,
        "model_catalog",
        dict(
            models=[
                dict(
                    family="local_whisper",
                    model="tiny",
                    label="Whisper tiny",
                    cached=True,
                    runtime_ready=True,
                )
            ],
            can_select=True,
        ),
        "",
    )
    assert pane.select_button.isEnabled()
    assert "Update OpenWhisper" in pane.runtime_detail.text()
    assert not pane.install_button.isEnabled()
    pane.close()


def test_host_engine_groups_follow_the_host_and_stage_device_choices_locally(runtimes, downloads, monkeypatch):
    from services.remote_asr.model_management import HostModelManager
    from ui_qt.dialogs.remote_models import RemoteModelsPane

    monkeypatch.setattr(components, "current_platform_tag", lambda: "darwin_arm64")
    mac = HostModelManager().catalog()
    monkeypatch.setattr(components, "current_platform_tag", lambda: "win_amd64")
    win = HostModelManager().catalog()
    before = settings_manager.load_all_settings()
    pane = RemoteModelsPane(None, "studio")
    pane.show()
    try:
        pane._on_finished(0, "model_catalog", mac, "")
        pane.select_rail("qwen")
        pane.pivot_by_engine_button.click()
        assert pane.current_rail_key() == "engine:pytorch"
        assert "mlx" in pane._engine_rail_items
        assert "transcribe_cpp" not in pane._engine_rail_items
        pane.select_rail("parakeet")
        assert pane.engine_runtime_combo.findData("parakeet_mlx") >= 0
        pane.engine_runtime_combo.setCurrentIndex(pane.engine_runtime_combo.findData("parakeet_mlx"))
        assert pane._banner_install_dep["component"] == "asr-parakeet-mlx"
        pane.pivot_by_engine_button.click()
        assert pane.current_rail_key() == "engine:mlx"

        pane._on_finished(0, "model_catalog", win, "")
        assert "mlx" not in pane._engine_rail_items and "pytorch" not in pane._engine_rail_items
        assert pane.current_rail_key() == "all"
        pane.search.setText("transcribe.cpp")
        assert pane._rows["qwen_asr:qwen-0.6b"].isVisible()
        assert pane._rows["local_whisper:tiny"].isHidden()
        pane._rows["qwen_asr:qwen-0.6b"].engine_badge.clicked.emit()
        assert pane.current_rail_key() == "engine:transcribe_cpp"
        pane.banner_device_combo.setCurrentIndex(pane.banner_device_combo.findData("cuda"))
        for key in ("cohere_transcribe:cohere-transcribe-2.0", "qwen_asr:qwen-0.6b",
                    "parakeet_unified:parakeet-unified-en"):
            pane.select_model(key)
            assert pane.device_combo.currentData() == "cuda"
            assert pane.inspector_engine.text() == "transcribe.cpp"
        assert settings_manager.load_all_settings() == before
    finally:
        pane.close()


def test_browser_marks_vulkan_gpu_engine_active_and_allows_cpu_switch():
    from ui_qt.dialogs.remote_models import RemoteModelsPane

    pane = RemoteModelsPane(None, "jed")
    pane._on_finished(
        pane._request_token,
        "model_catalog",
        dict(
            engine=dict(
                available=True,
                family="parakeet_unified",
                model="parakeet-unified-en-0.6b",
                label="Parakeet Unified EN 0.6B",
                device="vulkan",
            ),
            models=[
                dict(
                    family="parakeet_unified",
                    model="parakeet-unified-en-0.6b",
                    label="Parakeet Unified EN 0.6B",
                    cached=True,
                    runtime_ready=True,
                    selected_device="cuda",
                    dependencies=[
                        dict(device="cpu", label="transcribe.cpp", ready=True, installable=False),
                        dict(device="cuda", label="transcribe.cpp", ready=True, installable=False),
                    ],
                )
            ],
            can_select=True,
            can_install_runtime=True,
        ),
        "",
    )
    try:
        row = pane._rows["parakeet_unified:parakeet-unified-en-0.6b"]
        assert "Vulkan" in pane.engine_label.text()
        assert row.is_active
        assert row.badge_label.text() == "Active on host"
        assert row.action_button.isHidden()
        assert pane.select_button.text() == "Active on host"
        assert not pane.select_button.isEnabled()

        # Switching device to CPU allows switching the active model to CPU.
        pane.device_combo.setCurrentIndex(pane.device_combo.findData("cpu"))
        assert pane.select_button.text() == "Use on host"
        assert pane.select_button.isEnabled()
        assert not row.is_active
    finally:
        pane.close()


def test_management_window_cannot_follow_a_changed_pairing(managed, runtimes):
    managed.service.set_model_management(True)
    with pytest.raises(RemoteEngineError, match="paired host changed"):
        managed.service.remote_model_request(
            "install_runtime",
            expected_pairing=object(),
            family="nemotron",
            model="nemotron-3.5",
            device="cuda",
        )
    assert not runtimes.calls


def test_host_setup_navigation_opens_remote_settings_when_unpaired_and_models_when_paired():

    from ui_qt.ui_controller import UIController

    controller = SimpleNamespace(
        remote_engine=SimpleNamespace(client_pairing=lambda: None),
        open_settings_destination=Mock(),
    )
    UIController.open_engine_help_destination(controller, "remote_models")
    controller.open_settings_destination.assert_called_once_with("remote_engine")
    controller.open_settings_destination.reset_mock()
    UIController.open_engine_help_destination(controller, "remote_engine")
    controller.open_settings_destination.assert_called_once_with("remote_engine")

    fake_dialog = SimpleNamespace(refresh=Mock(), show_host_models=Mock())
    paired_controller = SimpleNamespace(
        remote_engine=SimpleNamespace(client_pairing=lambda: SimpleNamespace(host_name="jed")),
        _prepare_settings_dialog=Mock(return_value=fake_dialog),
        _raise_dialog=Mock(),
    )
    UIController.open_engine_help_destination(paired_controller, "remote_models")
    fake_dialog.refresh.assert_called_once()
    fake_dialog.show_host_models.assert_called_once()
    paired_controller._raise_dialog.assert_called_once_with(fake_dialog)
