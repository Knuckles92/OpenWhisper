"""Tests for the local backend's CPU fallback when GPU libraries are absent.

CTranslate2 reports a CUDA device from the driver alone and resolves cuBLAS
lazily, on the first encoder pass rather than at construction. A machine with a
driver but no GPU component (Windows) or no ``requirements-gpu.txt`` (Linux)
therefore loads a GPU model successfully and then throws on every transcription.
These tests pin the pre-flight probe that prevents it, plus the construction-time
fallback behind it.
"""

import pytest

from transcriber import local_backend as module

CUBLAS_ERROR = "Library cublas64_12.dll is not found or cannot be loaded"


@pytest.fixture
def stub_backend(monkeypatch):
    """Build backends against fake models, recording every construction."""
    def install(
        model_factory=lambda device: object(),
        detected=("cuda", "float16", "turbo"),
        gpu_libraries=True,
    ):
        built = []
        probes = []

        def fake_whisper_model(name, device=None, compute_type=None, **_kwargs):
            # Record before constructing, so a factory that raises still leaves
            # evidence that this device was attempted.
            attempt = [name, device, compute_type, None]
            built.append(attempt)
            attempt[3] = model_factory(device)
            return attempt[3]

        def fake_probe():
            probes.append(True)
            return gpu_libraries

        monkeypatch.setattr(module, "WhisperModel", fake_whisper_model)
        monkeypatch.setattr(
            "services.update.components.gpu_runtime_available", fake_probe
        )
        monkeypatch.setattr(
            module.LocalWhisperBackend, "_detect_hardware", lambda self: detected
        )
        monkeypatch.setattr(
            module.LocalWhisperBackend,
            "_get_supported_compute_types",
            lambda self, device: {"int8", "float32", "float16"},
        )
        monkeypatch.setattr("services.speech.hf_access.is_model_cached", lambda name: True)
        return built, probes

    return install


def test_missing_cuda_libraries_select_cpu_up_front(stub_backend):
    """No GPU model is loaded at all when its libraries cannot be loaded.

    Loading one would succeed and then fail on the user's first transcription,
    because CTranslate2 does not touch cuBLAS until the first encoder pass.
    """
    built, probes = stub_backend(gpu_libraries=False)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert probes, "the CUDA libraries were never probed"
    assert [device for _, device, _, _ in built] == ["cpu"]
    assert backend.is_available()
    assert backend._device == "cpu"
    assert backend._compute_type == "int8"
    assert "cuBLAS" in backend.gpu_fallback_reason
    assert backend.gpu_fallback_cause == module.GpuFallbackCause.MISSING_LIBRARIES


def test_working_cuda_libraries_stay_on_gpu(stub_backend):
    """The probe must not disturb a machine where CUDA actually works."""
    built, _probes = stub_backend(gpu_libraries=True)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert [device for _, device, _, _ in built] == ["cuda"]
    assert backend._device == "cuda"
    assert backend._compute_type == "float16"
    assert backend.gpu_fallback_reason is None


def test_cpu_selection_skips_the_probe(stub_backend):
    """Nothing to validate when the CPU was already chosen."""
    _built, probes = stub_backend(detected=("cpu", "int8", "base"))

    module.LocalWhisperBackend(model_name="base")

    assert probes == []


def test_construction_failure_falls_back_to_cpu(stub_backend):
    """A GPU that passes the probe but fails to load must still recover.

    Covers driver/hardware faults the library probe cannot see.
    """
    def factory(device):
        if device == "cuda":
            raise RuntimeError(CUBLAS_ERROR)
        return object()

    built, _probes = stub_backend(factory)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert [device for _, device, _, _ in built] == ["cuda", "cpu"]
    assert backend.is_available()
    assert backend._device == "cpu"
    assert "cublas" in backend.gpu_fallback_reason


def test_cpu_fallback_keeps_the_selected_model(stub_backend):
    """Downgrading turbo to base would change output and may need a download."""
    built, _probes = stub_backend(gpu_libraries=False)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert backend.model_name == "turbo"
    assert all(name == "turbo" for name, _, _, _ in built)


def test_cpu_fallback_is_visible_in_device_info(stub_backend):
    """Without this the UI looks identical to a machine that has no GPU."""
    stub_backend(gpu_libraries=False)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert "GPU unavailable" in backend.device_info
    assert "cpu" in backend.device_info


def test_non_gpu_errors_do_not_switch_devices(stub_backend):
    """A corrupt model fails the same way on CPU; do not blame the GPU."""
    def factory(device):
        raise RuntimeError("invalid model file")

    built, _probes = stub_backend(factory)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert backend.is_available() is False
    assert backend.gpu_fallback_reason is None
    assert len(built) == 1


def test_out_of_memory_is_not_reported_as_missing_libraries(stub_backend):
    """VRAM exhaustion and absent libraries need opposite actions.

    Observed on a GTX 1050 Ti: the auto-selected turbo model at float32 peaked at
    3957/4096 MiB and failed, and the old message told the user to install wheels
    they already had.
    """
    def factory(device):
        if device == "cuda":
            raise RuntimeError("CUDA failed with error out of memory")
        return object()

    stub_backend(factory)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert backend.is_available()
    assert backend._device == "cpu"
    assert backend.gpu_fallback_note == "GPU out of memory, using CPU"
    assert backend.gpu_fallback_cause == module.GpuFallbackCause.OUT_OF_MEMORY
    assert "GPU out of memory" in backend.device_info
    # Must not send the user after a packaging problem they do not have.
    assert "requirements-gpu" not in backend.device_info


def test_missing_libraries_advise_installing_them(stub_backend):
    """The other branch must still point at the packaging fix."""
    def factory(device):
        if device == "cuda":
            raise RuntimeError(CUBLAS_ERROR)
        return object()

    stub_backend(factory)

    backend = module.LocalWhisperBackend(model_name="turbo")

    assert backend.gpu_fallback_note == "GPU unavailable, using CPU"
    advice, _note, cause = backend._describe_gpu_failure(RuntimeError(CUBLAS_ERROR))
    assert "requirements-gpu.txt" in advice
    assert cause == module.GpuFallbackCause.MISSING_LIBRARIES


def test_unclassified_gpu_failure_gets_a_neutral_note(stub_backend):
    """Do not guess a cause when the error does not identify one."""
    backend_cls = module.LocalWhisperBackend
    stub_backend(gpu_libraries=False)
    backend = backend_cls(model_name="tiny")

    advice, note, cause = backend._describe_gpu_failure(
        RuntimeError("cuda broke somehow")
    )
    assert advice == ""
    assert note == "GPU load failed, using CPU"
    assert cause == module.GpuFallbackCause.UNKNOWN


def test_gpus_without_float16_prefer_int8_over_float32(stub_backend):
    """Pascal-era cards must not land on float32 and exhaust their VRAM.

    They support neither float16 variant, and float32 roughly doubles the weights
    in memory — enough that turbo OOMs on a 4 GB card and drops to the CPU.
    """
    stub_backend(gpu_libraries=False)
    backend = module.LocalWhisperBackend(model_name="tiny")

    pascal = {"float32", "int8", "int8_float32"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            module.LocalWhisperBackend,
            "_get_supported_compute_types",
            lambda self, device: pascal,
        )
        assert backend._select_best_compute_type("cuda", "float16") == "int8_float32"


def test_gpus_with_float16_are_unaffected(stub_backend):
    """The memory-driven ordering must not touch cards that support float16."""
    stub_backend(gpu_libraries=False)
    backend = module.LocalWhisperBackend(model_name="tiny")

    modern = {"float16", "int8_float16", "int8_float32", "float32", "int8"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            module.LocalWhisperBackend,
            "_get_supported_compute_types",
            lambda self, device: modern,
        )
        assert backend._select_best_compute_type("cuda", "float16") == "float16"


def test_reload_after_fixing_the_gpu_clears_the_fallback_state(stub_backend):
    """Installing the GPU component and reloading must drop the stale note.

    Without the reset in ``_load_model`` the device readout keeps saying
    "GPU unavailable, using CPU" even though the reload landed on the GPU.
    """
    _built, _probes = stub_backend(gpu_libraries=False)
    backend = module.LocalWhisperBackend(model_name="turbo")
    assert backend.gpu_fallback_note is not None

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "services.update.components.gpu_runtime_available", lambda: True
        )
        # Skip cleanup()'s CUDA-destructor sleeps; only the reload matters here.
        backend.model = None
        backend.reload_model("turbo")

    assert backend._device == "cuda"
    assert backend.gpu_fallback_reason is None
    assert backend.gpu_fallback_note is None
    assert backend.gpu_fallback_cause is None
    assert "GPU unavailable" not in backend.device_info


def test_deferred_construction_skips_model_load(stub_backend):
    built, probes = stub_backend()

    backend = module.LocalWhisperBackend(model_name="turbo", load=False)

    assert built == []
    assert probes == []
    assert backend.load_deferred is True
    assert backend.is_available() is False
    assert backend.model is None
    assert backend.device_info == "Not initialized"

    backend.reload_model()

    assert backend.load_deferred is False
    assert backend.is_available()
    assert built


def test_cpu_load_failure_still_reports_unavailable(stub_backend):
    """The fallback must not mask a genuine failure as a working backend."""
    def factory(device):
        raise RuntimeError("no backend at all")

    stub_backend(factory, detected=("cpu", "int8", "base"))

    backend = module.LocalWhisperBackend(model_name="base")

    assert backend.is_available() is False
    assert backend.gpu_fallback_reason is None


@pytest.fixture
def hardware(monkeypatch):
    """Drive the real _detect_hardware against a fake card and settings."""
    from services.system import gpu_info
    from services.settings import SettingsKey, settings_manager

    def install(settings, *, cuda=True, supported=frozenset({"float32", "int8", "int8_float32"}),
                gpu=gpu_info.NvidiaGpu("NVIDIA GeForce GTX 1050 Ti", 4096, (6, 1))):
        values = {
            SettingsKey.WHISPER_DEVICE: "auto",
            SettingsKey.WHISPER_COMPUTE_TYPE: "auto",
            SettingsKey.WHISPER_MODEL: "auto",
            **settings,
        }
        monkeypatch.setattr(settings_manager, "load_all_settings", lambda: dict(values))
        monkeypatch.setattr(module.LocalWhisperBackend, "_cuda_is_available", lambda self: cuda)
        monkeypatch.setattr(
            module.LocalWhisperBackend, "_get_supported_compute_types",
            lambda self, device: set(supported) if device == "cuda" else {"int8", "float32"},
        )
        monkeypatch.setattr(gpu_info, "nvidia_gpu", lambda: gpu)
        monkeypatch.setattr(gpu_info.sys, "platform", "linux")
        # No explicit model: the dictation backend takes it from settings.
        return module.LocalWhisperBackend(load=False)

    return install


def test_auto_on_a_pascal_card_says_int8_float32_before_loading(hardware, caplog):
    """The GTX 1050 Ti log said float16, then fell back to int8_float32."""
    backend = hardware({})

    with caplog.at_level("INFO", logger=module.__name__):
        assert backend._detect_hardware() == ("cuda", "int8_float32", "turbo")

    text = caplog.text
    assert "turbo at int8_float32" in text and "no float16" in text
    assert "float16 and turbo" not in text
    assert "Falling back" not in text


def test_auto_with_float16_keeps_float16(hardware):
    backend = hardware({}, supported={"float16", "int8_float16", "int8_float32", "int8", "float32"},
                       gpu=None)

    assert backend._detect_hardware() == ("cuda", "float16", "turbo")


def test_a_chosen_model_keeps_its_name_and_gets_a_fitting_compute_type(hardware):
    from services.system import gpu_info

    backend = hardware(
        {"whisper_model": "large-v3"},
        supported={"float16", "int8_float16", "int8_float32", "int8", "float32"},
        gpu=gpu_info.NvidiaGpu("NVIDIA GeForce GTX 1650", 4096, (7, 5)),
    )

    assert backend._detect_hardware() == ("cuda", "int8_float16", "large-v3")


def test_cpu_device_with_a_cuda_card_keeps_turbo(hardware):
    """Moving the device back after a GPU fix must not need another download."""
    backend = hardware({"whisper_device": "cpu"})

    assert backend._detect_hardware() == ("cpu", "int8", "turbo")


def test_no_cuda_is_base_on_the_cpu(hardware):
    backend = hardware({}, cuda=False)

    assert backend._detect_hardware() == ("cpu", "int8", "base")


def test_compute_type_is_public_for_the_remote_host(stub_backend):
    stub_backend()
    backend = module.LocalWhisperBackend(model_name="turbo")

    assert backend.compute_type == backend._compute_type == "float16"
