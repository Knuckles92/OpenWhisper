"""Host-selected speech dependencies; clients never supply installer sources."""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)


def _has_update(component: str, entry: dict | None) -> bool:
    """Compare the host's release pin without walking the installed tree for its size."""
    from services.update.components import read_manifest

    available = (entry or {}).get("version")
    installed = (read_manifest(component) or {}).get("version")
    return bool(available and installed and available != installed)


def dependency_options(family: str) -> list[dict]:
    from services.update.component_catalog import get_component_details
    from services.update.components import (
        ComponentId,
        available_component_ids,
        catalog_entry_for_platform,
        gpu_runtime_available,
        is_installed,
    )
    from services.system.gpu_info import nvidia_gpu
    from services.local_asr.catalog import (
        BACKENDS,
        CUDA_MIN_COMPUTE_CAPABILITY,
        WHISPER_BACKEND,
        apple_silicon,
        runtime_id,
        runtime_outdated,
    )

    if family not in (*BACKENDS, WHISPER_BACKEND):
        return []
    gpu = nvidia_gpu()
    available = available_component_ids()
    # One shared runtime may still run Parakeet and Qwen but predate Cohere.
    update_required = runtime_outdated(family)
    options = []
    devices = (
        ("cpu",) if family == "moonshine"
        # Auto is the Apple GPU's runtime; a Mac has no CUDA.
        else ("auto", "cpu") if family == "parakeet_mlx" or (family != WHISPER_BACKEND and apple_silicon())
        else ("cpu", "cuda")
    )
    for device in devices:
        component = (
            (ComponentId.GPU_ACCEL if device == "cuda" else "")
            if family == WHISPER_BACKEND
            else runtime_id(family, device)
        )
        installed = not component or is_installed(component)
        ready = (
            gpu_runtime_available() if component == ComponentId.GPU_ACCEL else installed
        )
        reason = ""
        if component and component not in available:
            reason = "This runtime is not available for the host's platform."
        elif device == "cuda" and gpu is None and component != ComponentId.ASR_TRANSCRIBE:
            reason = "No NVIDIA GPU detected on the host. Check its NVIDIA driver, or use CPU."
        elif (
            # Older cards get the Vulkan runtime where the host has one.
            component == ComponentId.ASR_NVIDIA_CUDA
            and gpu.compute_capability is not None
            and gpu.compute_capability < CUDA_MIN_COMPUTE_CAPABILITY
        ):
            reason = "This speech GPU runtime requires an NVIDIA Turing or newer GPU. Use CPU on this host."
        elif installed and not ready:
            reason = "Runtime installed but unavailable. Restart OpenWhisper on the host and check its NVIDIA driver."
        entry = catalog_entry_for_platform(component) if component else None
        update_available = bool(
            installed and entry and not reason and (update_required or _has_update(component, entry))
        )
        label = (
            get_component_details(component).display_name
            if component
            else "Built-in CPU runtime"
        )
        installable = bool(entry and not reason and (not ready or update_available))
        if update_required and not reason:
            reason = f"Update the {label} on the host to use {BACKENDS[family]}."
        options.append(
            dict(
                device=device,
                component=component,
                label=label,
                ready=bool(ready and not reason),
                installed=installed,
                installable=installable,
                update_available=update_available,
                update_required=update_required,
                reason=reason,
                download_bytes=sum(
                    int(a.get("size_bytes", 0))
                    for a in (entry or {}).get("archives", [])
                ),
            )
        )
    return options


def validate_model_device(family: str, model: str, device: str) -> dict:
    from services.speech.hf_access import is_model_cached
    from services.remote_asr.model_management import model_choices

    choice = next(
        (
            item
            for item in model_choices()
            if (item["family"], item["model"]) == (family, model)
        ),
        None,
    )
    if choice is None:
        raise ValueError("Choose a speech model from the host's catalog.")
    if not is_model_cached(model):
        raise RuntimeError("Download the model on the host first.")
    option = next(
        (item for item in dependency_options(family) if item["device"] == device), None
    )
    if option is None or not option["ready"]:
        raise RuntimeError(
            (option or {}).get("reason")
            or "Install the selected device's runtime on the host first."
        )
    return choice


class HostRuntimeInstaller:
    """One background installation, coordinated with the host's Downloads page."""

    def __init__(self, on_changed=lambda: None, *, on_activated=None):
        self._lock = threading.Lock()
        self._job = {}
        self._on_changed = on_changed
        self._on_activated = on_activated

    def job(self):
        with self._lock:
            return dict(self._job)

    def install(self, family: str, model: str, device: str, device_name: str) -> dict:
        from services.update.components import component_coordinator
        from services.remote_asr.model_management import model_choices

        if not any(
            (item["family"], item["model"]) == (family, model)
            for item in model_choices()
        ):
            raise ValueError("Choose a speech model from the host's catalog.")
        option = next(
            (item for item in dependency_options(family) if item["device"] == device),
            None,
        )
        if option is None:
            raise ValueError(
                "Choose a device from the host's runtime choices."
            )
        with self._lock:
            if self._job.get("state") == "installing":
                if self._job["component"] == option["component"]:
                    return {"installation": dict(self._job)}
                raise RuntimeError(
                    "Another remote runtime installation is in progress. Wait for it to finish."
                )
            if option["ready"] and not option["update_available"]:
                return {"installation": {**option, "state": "complete"}}
            if not option["installable"]:
                raise RuntimeError(
                    option["reason"]
                    or "Install this runtime in Settings → Models & engines on the host."
                )
            component = option["component"]
            cancel = component_coordinator.begin_install(component)
            if cancel is None:
                raise RuntimeError(
                    "This runtime is already being installed on the host. Refresh when it finishes."
                )
            self._job = dict(
                component=component,
                label=option["label"],
                updating=option["update_available"],
                family=family,
                model=model,
                device=device,
                state="installing",
                phase="Starting",
                done=0,
                total=0,
                error="",
            )
            try:
                threading.Thread(
                    target=self._install,
                    args=(family, component, cancel, device_name),
                    name="remote-runtime-install",
                    daemon=True,
                ).start()
            except Exception:
                logger.warning("Could not start the remote runtime installation", exc_info=True)
                component_coordinator.end_install(component)
                self._job.update(
                    state="failed",
                    error="Couldn't start runtime installation on the host.",
                )
                raise RuntimeError(self._job["error"]) from None
            return {"installation": dict(self._job)}

    def _install(self, family, component, cancel, device_name):
        from services.local_asr.catalog import runtime_outdated
        from services.update.component_runtime import activate_component
        from services.update.components import (
            ComponentCanceled,
            component_coordinator,
            install_component,
            is_installed,
        )

        def progress(phase, done, total):
            with self._lock:
                self._job.update(
                    phase=str(phase), done=max(0, int(done)), total=max(0, int(total))
                )

        def current(entry):
            return is_installed(component) and not runtime_outdated(family) and not _has_update(component, entry)

        error, state = "", "complete"
        try:
            logger.info("Installing %s for paired computer %s", component, device_name)
            # A local install may have completed between inventory and our claim.
            entry = component_coordinator.catalog_entry(component)
            if entry is None:
                raise RuntimeError("Runtime unavailable")
            if not current(entry):
                install_component(component, entry, progress, cancel)
            if not current(entry):
                raise RuntimeError("Runtime installation is incomplete")
            activated, _reason = activate_component(component)
            if not activated:
                state = "restart_required"
                error = (
                    "Installed. Restart OpenWhisper on the host to enable this runtime."
                )
        except ComponentCanceled:
            state, error = (
                "failed",
                "Runtime installation was canceled on the host. You can retry.",
            )
        except Exception:
            logger.exception("Remote runtime installation failed for %s", component)
            state, error = (
                "failed",
                "Runtime installation failed on the host. Check its connection, free disk space and logs, then retry.",
            )
        finally:
            component_coordinator.end_install(component)
            # Tell the controller which runtime was activated before publishing
            # completion. Another client can start a different job immediately.
            if state == "complete" and self._on_activated is not None:
                try:
                    self._on_activated(component)
                except Exception:
                    logger.exception("Could not notify the host that %s is ready", component)
            with self._lock:
                self._job.update(state=state, error=error)
            self._on_changed()
