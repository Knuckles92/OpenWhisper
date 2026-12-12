"""Host-owned runtime choices and validation for paired computers."""
from __future__ import annotations

from services.local_asr.catalog import (
    BACKENDS,
    NVIDIA_VULKAN_RUNTIME,
    TRANSCRIBE_RUNTIME,
    WHISPER_BACKEND,
    apple_silicon,
    runtime_id,
    selected_device,
)
from services.settings import SettingsKey, settings_manager
from services.local_asr.languages import language_choices, selected_language

#: The settings a paired computer may change on the host's engine.
_RUNTIME_FIELDS = {"device", "compute_type", "language"}


def runtime_state(engine: dict) -> dict:
    """Describe saved choices separately from the device actually running."""
    from services.update.components import gpu_runtime_available, is_installed
    from services.system.gpu_info import nvidia_gpu
    from services.remote_asr.dependencies import dependency_options

    family = engine.get("family")
    if family not in (*BACKENDS, WHISPER_BACKEND):
        return {}
    settings = settings_manager.load_all_settings()
    gpu = nvidia_gpu()
    cuda = False
    compute_types = {}
    try:
        import ctranslate2

        cuda = bool(ctranslate2.get_cuda_device_count())
    except Exception:  # no CTranslate2 or no CUDA driver: judge by the GPU instead
        cuda = gpu is not None or engine.get("device") == "cuda"
    if family == WHISPER_BACKEND:
        cuda = cuda and gpu_runtime_available()
        for device in ("cpu", "cuda") if cuda else ("cpu",):
            try:
                compute_types[device] = ["auto", *sorted(ctranslate2.get_supported_compute_types(device))]
            except Exception:
                # Auto still lets the backend choose after a failed probe.
                compute_types[device] = ["auto"]
        devices = ["auto", "cpu"] + (["cuda"] if cuda else [])
        selected = {
            "device": SettingsKey.WHISPER_DEVICE.read(settings),
            "compute_type": SettingsKey.WHISPER_COMPUTE_TYPE.read(settings),
        }
        compute_types["auto"] = compute_types.get("cuda" if cuda else "cpu", ["auto"])
    elif family == "parakeet_mlx":
        devices = ["auto", "cpu"] if is_installed(runtime_id(family, "auto")) else []
        selected = {"device": selected_device(family, settings), "language": "auto"}
    elif family != "moonshine" and apple_silicon():
        # Auto is the Apple GPU, or the CPU runtime until a GPU one is
        # installed; a Mac has no CUDA.
        devices = [device for device in ("auto", "cpu") if is_installed(runtime_id(family, device))]
        if devices and devices[0] != "auto":
            devices.insert(0, "auto")
        selected = {"device": selected_device(family, settings),
                    "language": selected_language(family, SettingsKey.LOCAL_ASR_LANGUAGE.read(settings))}
    else:
        # The Vulkan runtime needs only the card, not the CUDA libraries
        # CTranslate2 counts it with.
        cuda = cuda or runtime_id(family, "cuda") in (NVIDIA_VULKAN_RUNTIME, TRANSCRIBE_RUNTIME)
        devices = [device for device in ("cpu", "cuda")
                   if (device != "cuda" or (family != "moonshine" and cuda))
                   and is_installed(runtime_id(family, device))]
        if family != "moonshine" and devices:
            devices.insert(0, "auto")
        selected = {"device": selected_device(family, settings),
                    "language": selected_language(family, SettingsKey.LOCAL_ASR_LANGUAGE.read(settings))}
    dependencies = dependency_options(family)
    if any(option["update_required"] for option in dependencies):
        devices = []
    return {
        "family": family,
        "model": engine.get("model", ""),
        "selected": selected,
        "devices": devices,
        "compute_types": compute_types,
        "languages": list(language_choices(family)),
        "gpu": {"name": gpu.name, "total_mib": gpu.total_mib} if gpu else {},
        "dependencies": dependencies,
    }


def validate_runtime(engine: dict, family: str, model: str, changes: dict) -> dict:
    """Reject stale, unsupported or arbitrary settings before persisting any."""
    if (engine.get("family"), engine.get("model")) != (family, model):
        raise ValueError("The host changed engines. Reconnect before changing its runtime.")
    if not isinstance(changes, dict) or not changes or set(changes) - _RUNTIME_FIELDS:
        raise ValueError("Choose a device or precision supported by the host.")
    state = runtime_state(engine)
    if not state:
        raise ValueError("Select a local speech engine on the host first.")
    for option in state["dependencies"]:
        if option["update_required"]:
            raise ValueError(option["reason"])
    device = changes.get("device", state["selected"]["device"])
    if not isinstance(device, str) or device not in state["devices"]:
        raise ValueError("That device isn't ready on the host. Check its hardware and installed runtimes.")
    selected = {**state["selected"], **changes}
    if family == WHISPER_BACKEND:
        return _whisper_settings(state, device, selected, changes)
    return _local_settings(state, family, device, selected, changes)


def _whisper_settings(state: dict, device: str, selected: dict, changes: dict) -> dict:
    if "language" in changes:
        raise ValueError("This engine doesn't expose a host language setting.")
    # Moving between CPU and GPU should choose an appropriate precision.
    if "device" in changes and "compute_type" not in changes:
        selected["compute_type"] = "auto"
    compute = selected["compute_type"]
    if not isinstance(compute, str) or compute not in state["compute_types"].get(device, []):
        raise ValueError("That precision isn't supported by the selected device on the host.")
    return {SettingsKey.WHISPER_DEVICE: device,
            SettingsKey.WHISPER_COMPUTE_TYPE: compute}


def _local_settings(state: dict, family: str, device: str, selected: dict, changes: dict) -> dict:
    if "compute_type" in changes:
        raise ValueError("This engine manages its own precision on the host.")
    if selected["language"] not in state["languages"]:
        raise ValueError("Choose a language supported by this engine on the host.")
    devices = dict(SettingsKey.LOCAL_ASR_DEVICES.read(settings_manager.load_all_settings()))
    devices[family] = device
    return {SettingsKey.LOCAL_ASR_DEVICES: devices,
            SettingsKey.LOCAL_ASR_LANGUAGE: selected["language"]}
