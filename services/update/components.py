"""Secure installation of optional downloadable components.

This file is the only catalog of component download URLs. Each archive pins an
immutable URL and SHA-256, fetched by ``services.verified_download``.

The app installer is not listed here — Check for Updates uses GitHub
``/releases/latest``. ``MEETING_AGENT_RELEASE_TAG`` hosts the sidecar zip and
does not move with that latest installer.

Regenerate pins with ``python scripts/build_component.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform as platform_module
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import urllib.error
import urllib.parse
import zipfile
import copy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Dict, Final, Mapping, Optional, Set, Tuple

from config import bundle_root, components_root, host_machine, is_frozen, local_app_dir
from services.update.component_catalog import get_component_details
from services.cleanup.format_utils import format_size_bytes
from services.update.verified_download import (
    DownloadCanceled,
    DownloadError,
    describe_network_error,
    download_verified,
    open_url,
)
from services.update.verified_files import (
    free_space_shortfall,
    retry_while_locked,
    sha256_file,
)

logger = logging.getLogger(__name__)

# Bumped when the shell changes in a way that invalidates existing component
# payloads (a Python minor upgrade, a numpy major upgrade, a new MSVC runtime).
COMPONENT_API: Final[int] = 1

# Must match ``meeting.agent.base.SIDECAR_BUNDLE_NAME`` — kept as a local
# constant so this module never imports the meeting package.
_SIDECAR_BUNDLE_NAME: Final[str] = "bundle.cjs"
_NODE_EXE_NAME: Final[str] = "node.exe"
_NODE_BIN_NAME: Final[str] = "node"
# rwxr-xr-x: the extracted Node binary must be executable by the sidecar launcher.
_NODE_BIN_MODE: Final[int] = (
    stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
    | stat.S_IRGRP | stat.S_IXGRP
    | stat.S_IROTH | stat.S_IXOTH
)

# Pi bundle versions already reported as out of date. The payload is resolved
# on every Settings open and meeting start; one warning per version is enough.
_warned_outdated_pi_versions: Set[str] = set()

_BUILTIN_GPU_ARCHIVES: Final[Tuple[dict, ...]] = (
    {
        "name": "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl",
        "url": (
            "https://files.pythonhosted.org/packages/20/e2/"
            "fc9a0e985249d873150276d5afb02e39a66817fedbf1a385724393e505ed/"
            "nvidia_cublas_cu12-12.9.2.10-py3-none-win_amd64.whl"
        ),
        "sha256": "623f43027d40d44ceadf0043f002bd25cf353e8f13ce90b9a87057019f560661",
        "size_bytes": 553_162_896,
        "extract": "nvidia-wheel",
    },
    {
        "name": "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-win_amd64.whl",
        "url": (
            "https://files.pythonhosted.org/packages/52/de/"
            "823919be3b9d0ccbf1f784035423c5f18f4267fb0123558d58b813c6ec86/"
            "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-win_amd64.whl"
        ),
        "sha256": "72972ebdcf504d69462d3bcd67e7b81edd25d0fb85a2c46d3ea3517666636349",
        "size_bytes": 76_408_187,
        "extract": "nvidia-wheel",
    },
    {
        "name": "nvidia_cuda_runtime_cu12-12.9.79-py3-none-win_amd64.whl",
        "url": (
            "https://files.pythonhosted.org/packages/59/df/"
            "e7c3a360be4f7b93cee39271b792669baeb3846c58a4df6dfcf187a7ffab/"
            "nvidia_cuda_runtime_cu12-12.9.79-py3-none-win_amd64.whl"
        ),
        "sha256": "8e018af8fa02363876860388bd10ccb89eb9ab8fb0aa749aaf58430a9f7c4891",
        "size_bytes": 3_591_604,
        "extract": "nvidia-wheel",
    },
)

# The same CUDA 12.9 releases as the Windows wheels, so GPU_COMPONENT_VERSION
# names both. Digests and sizes from PyPI's JSON API (2026-09-26); the .so files
# they extract total 1,083,186,880 bytes, measured from the identical wheels
# installed by requirements-gpu.txt on an Arch x86_64 machine.
_BUILTIN_GPU_ARCHIVES_LINUX: Final[Tuple[dict, ...]] = (
    {
        "name": "nvidia_cublas_cu12-12.9.2.10-py3-none-manylinux_2_27_x86_64.whl",
        "url": (
            "https://files.pythonhosted.org/packages/cb/c0/"
            "0a517bfe63ccd3b92eb254d264e28fca3c7cab75d07daea315250fb1bf73/"
            "nvidia_cublas_cu12-12.9.2.10-py3-none-manylinux_2_27_x86_64.whl"
        ),
        "sha256": "e4f53a8ca8c5d6e8c492d0d0a3d565ecb59a751b19cfdaa4f6da0ab2104c1702",
        "size_bytes": 581_240_110,
        "extract": "nvidia-wheel",
    },
    {
        "name": (
            "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-manylinux2010_x86_64."
            "manylinux_2_12_x86_64.whl"
        ),
        "url": (
            "https://files.pythonhosted.org/packages/b8/85/"
            "e4af82cc9202023862090bfca4ea827d533329e925c758f0cde964cb54b7/"
            "nvidia_cuda_nvrtc_cu12-12.9.86-py3-none-manylinux2010_x86_64."
            "manylinux_2_12_x86_64.whl"
        ),
        "sha256": "210cf05005a447e29214e9ce50851e83fc5f4358df8b453155d5e1918094dcb4",
        "size_bytes": 89_568_129,
        "extract": "nvidia-wheel",
    },
    {
        "name": (
            "nvidia_cuda_runtime_cu12-12.9.79-py3-none-manylinux2014_x86_64."
            "manylinux_2_17_x86_64.whl"
        ),
        "url": (
            "https://files.pythonhosted.org/packages/bc/46/"
            "a92db19b8309581092a3add7e6fceb4c301a3fd233969856a8cbf042cd3c/"
            "nvidia_cuda_runtime_cu12-12.9.79-py3-none-manylinux2014_x86_64."
            "manylinux_2_17_x86_64.whl"
        ),
        "sha256": "25bba2dfb01d48a9b59ca474a1ac43c6ebf7011f1b0b8cc44f54eb6ac48a96c3",
        "size_bytes": 3_493_179,
        "extract": "nvidia-wheel",
    },
)

# An all-zero digest marks an archive that is not published yet.
_PLACEHOLDER_SHA256: Final[str] = "0" * 64

# Version of the meeting-agent payload (portable Node LTS + the built
# Pi sidecar bundle.cjs). Versioned by its own contents, like the GPU payload.
MEETING_AGENT_COMPONENT_VERSION: Final[str] = "node22-pi2"
MEETING_AGENT_NODE_VERSION: Final[str] = "22.23.2"
# Hosting pin for the sidecar zip — not the latest app installer tag.
MEETING_AGENT_RELEASE_TAG: Final[str] = "v2.6.01"

PLATFORM_WIN_AMD64: Final[str] = "win_amd64"
PLATFORM_LINUX_X86_64: Final[str] = "linux_x86_64"
PLATFORM_LINUX_AARCH64: Final[str] = "linux_aarch64"
PLATFORM_DARWIN_ARM64: Final[str] = "darwin_arm64"
PLATFORM_DARWIN_X86_64: Final[str] = "darwin_x86_64"

# Official WeSpeaker ResNet34-LM ONNX (~26.5 MB). Input is Kaldi 80-dim
# fbank [1, T, 80] — the same tensor ``meeting.diarize.embedder`` builds.
# SHA-256 pins the Hub file so a silent upstream replace cannot load.
SPEAKER_MODEL_REPO: Final[str] = "Wespeaker/wespeaker-voxceleb-resnet34-LM"
SPEAKER_MODEL_FILENAME: Final[str] = "voxceleb_resnet34_LM.onnx"
SPEAKER_MODEL_REVISION: Final[str] = "main"
SPEAKER_MODEL_SHA256: Final[str] = (
    "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"
)
_SPEAKER_MODEL_ENV: Final[str] = "OPENWHISPER_SPEAKER_MODEL"

_MEETING_AGENT_BUNDLE_ARCHIVE: Final[dict] = {
    "name": f"meeting-agent-bundle-{MEETING_AGENT_COMPONENT_VERSION}.zip",
    "url": (
        "https://github.com/Knuckles92/OpenWhisper/releases/download/"
        f"{MEETING_AGENT_RELEASE_TAG}/"
        # Keep the published Windows asset name for existing installs; the
        # payload is the platform-neutral bundle.cjs zip.
        f"meeting-agent-win_amd64-{MEETING_AGENT_COMPONENT_VERSION}.zip"
    ),
    "sha256": "8c57c604f6e193de3b350875c6a43a8ca700ff21485d6660f480c7a61f29b95b",
    "size_bytes": 2_588_716,
    "extract": "zip",
}

_BUILTIN_MEETING_AGENT_BY_PLATFORM: Final[Dict[str, dict]] = {
    PLATFORM_WIN_AMD64: {
        "published": True,
        "version": MEETING_AGENT_COMPONENT_VERSION,
        "component_api": COMPONENT_API,
        "platform": PLATFORM_WIN_AMD64,
        "install_bytes": 101_658_517,
        "archives": (
            {
                "name": f"node-v{MEETING_AGENT_NODE_VERSION}-win-x64.zip",
                "url": (
                    f"https://nodejs.org/dist/v{MEETING_AGENT_NODE_VERSION}/"
                    f"node-v{MEETING_AGENT_NODE_VERSION}-win-x64.zip"
                ),
                "sha256": (
                    "1177b4137ba5adaa56354ae40f1080c7450e8ae09cecb47da459d1c52ac99f97"
                ),
                "size_bytes": 35_683_585,
                "extract": "node-exe",
            },
            dict(_MEETING_AGENT_BUNDLE_ARCHIVE),
        ),
    },
    PLATFORM_LINUX_X86_64: {
        "published": True,
        "version": MEETING_AGENT_COMPONENT_VERSION,
        "component_api": COMPONENT_API,
        "platform": PLATFORM_LINUX_X86_64,
        # Exact Node binary + uncompressed bundle.cjs bytes.
        "install_bytes": 139_497_605,
        "archives": (
            {
                "name": f"node-v{MEETING_AGENT_NODE_VERSION}-linux-x64.tar.xz",
                "url": (
                    f"https://nodejs.org/dist/v{MEETING_AGENT_NODE_VERSION}/"
                    f"node-v{MEETING_AGENT_NODE_VERSION}-linux-x64.tar.xz"
                ),
                "sha256": (
                    "d60acfe00a2932254bb0ad20e01b0d74397a0875595de719654b214f4b03f307"
                ),
                "size_bytes": 31_058_332,
                "extract": "node-tar",
                "member": (
                    f"node-v{MEETING_AGENT_NODE_VERSION}-linux-x64/bin/node"
                ),
            },
            dict(_MEETING_AGENT_BUNDLE_ARCHIVE),
        ),
    },
    PLATFORM_LINUX_AARCH64: {
        "published": True,
        "version": MEETING_AGENT_COMPONENT_VERSION,
        "component_api": COMPONENT_API,
        "platform": PLATFORM_LINUX_AARCH64,
        # Exact Node binary + uncompressed bundle.cjs bytes.
        "install_bytes": 136_820_317,
        "archives": (
            {
                "name": f"node-v{MEETING_AGENT_NODE_VERSION}-linux-arm64.tar.xz",
                "url": (
                    f"https://nodejs.org/dist/v{MEETING_AGENT_NODE_VERSION}/"
                    f"node-v{MEETING_AGENT_NODE_VERSION}-linux-arm64.tar.xz"
                ),
                "sha256": (
                    "fff4078c5def658577f92c88db7db3bc0072924bfb93fe52c1e744a54e94abb8"
                ),
                "size_bytes": 30_246_708,
                "extract": "node-tar",
                "member": (
                    f"node-v{MEETING_AGENT_NODE_VERSION}-linux-arm64/bin/node"
                ),
            },
            dict(_MEETING_AGENT_BUNDLE_ARCHIVE),
        ),
    },
    PLATFORM_DARWIN_ARM64: {
        "published": True,
        "version": MEETING_AGENT_COMPONENT_VERSION,
        "component_api": COMPONENT_API,
        "platform": PLATFORM_DARWIN_ARM64,
        # Exact Node binary + uncompressed bundle.cjs bytes. The official
        # darwin build is signed by the OpenJS Foundation, and urllib sets no
        # quarantine attribute, so Gatekeeper does not block the runtime.
        "install_bytes": 127_598_925,
        "archives": (
            {
                "name": f"node-v{MEETING_AGENT_NODE_VERSION}-darwin-arm64.tar.xz",
                "url": (
                    f"https://nodejs.org/dist/v{MEETING_AGENT_NODE_VERSION}/"
                    f"node-v{MEETING_AGENT_NODE_VERSION}-darwin-arm64.tar.xz"
                ),
                "sha256": (
                    "5eff7a9011895aae3f29d06f167b84a62b028a591370c7cafb59103559fd26e1"
                ),
                "size_bytes": 25_950_400,
                "extract": "node-tar",
                "member": (
                    f"node-v{MEETING_AGENT_NODE_VERSION}-darwin-arm64/bin/node"
                ),
            },
            dict(_MEETING_AGENT_BUNDLE_ARCHIVE),
        ),
    },
    # Intel Macs run OpenWhisper from source.
    PLATFORM_DARWIN_X86_64: {
        "published": True,
        "version": MEETING_AGENT_COMPONENT_VERSION,
        "component_api": COMPONENT_API,
        "platform": PLATFORM_DARWIN_X86_64,
        # Exact Node binary + uncompressed bundle.cjs bytes.
        "install_bytes": 130_101_517,
        "archives": (
            {
                "name": f"node-v{MEETING_AGENT_NODE_VERSION}-darwin-x64.tar.xz",
                "url": (
                    f"https://nodejs.org/dist/v{MEETING_AGENT_NODE_VERSION}/"
                    f"node-v{MEETING_AGENT_NODE_VERSION}-darwin-x64.tar.xz"
                ),
                "sha256": (
                    "96dff79f4e19a78715da559ec7cac2028f4985a175ea0c3454625a269c21deb7"
                ),
                "size_bytes": 27_517_304,
                "extract": "node-tar",
                "member": (
                    f"node-v{MEETING_AGENT_NODE_VERSION}-darwin-x64/bin/node"
                ),
            },
            dict(_MEETING_AGENT_BUNDLE_ARCHIVE),
        ),
    },
}

# Version of the gpu-accel payload. Derived from the CUDA libraries it carries,
# NOT from the application version: the payload is unchanged by an app release,
# and an app-derived version would report "update available" after every release.
# scripts/build_component.py imports this rather than deriving its own, so the
# emitted catalog block and the constant below can never disagree — a mismatch
# would make an installed component look outdated for no reason.
GPU_COMPONENT_VERSION: Final[str] = "cuda12.9"

def _freeze_catalog_value(value: Any) -> Any:
    """Recursively freeze nested catalog structures against mutation."""
    if isinstance(value, dict):
        return MappingProxyType(
            {key: _freeze_catalog_value(item) for key, item in value.items()}
        )
    if isinstance(value, list):
        return tuple(_freeze_catalog_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_catalog_value(item) for item in value)
    return value


def _thaw_catalog_value(value: Any) -> Any:
    """Return a deep mutable copy of a frozen or plain catalog value."""
    if isinstance(value, Mapping):
        return {key: _thaw_catalog_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        # Archive tuples should stay lists of dicts for install code that
        # mutates local working copies only.
        thawed = [_thaw_catalog_value(item) for item in value]
        if thawed and isinstance(thawed[0], dict):
            return thawed
        return tuple(thawed)
    if isinstance(value, list):
        return [_thaw_catalog_value(item) for item in value]
    return copy.copy(value)


_BUILTIN_CATALOG_RAW: Final[dict] = {
    "schema": 2,
    "components": {
        "gpu-accel": {
            "platforms": {
                PLATFORM_WIN_AMD64: {
                    "version": GPU_COMPONENT_VERSION,
                    "component_api": COMPONENT_API,
                    "platform": PLATFORM_WIN_AMD64,
                    # Sum of the DLLs the three archives above extract.
                    "install_bytes": 959_060_480,
                    "archives": _BUILTIN_GPU_ARCHIVES,
                },
                PLATFORM_LINUX_X86_64: {
                    "version": GPU_COMPONENT_VERSION,
                    "component_api": COMPONENT_API,
                    "platform": PLATFORM_LINUX_X86_64,
                    # Sum of the .so files the three archives above extract.
                    "install_bytes": 1_083_186_880,
                    "archives": _BUILTIN_GPU_ARCHIVES_LINUX,
                },
            },
        },
        "meeting-agent": {
            "platforms": dict(_BUILTIN_MEETING_AGENT_BY_PLATFORM),
        },
    },
}

# Immutable source of truth. Public APIs always return thawed defensive copies.
from services.local_asr.catalog import runtime_catalog, RUNTIME_IDS
_BUILTIN_CATALOG_RAW["components"].update(runtime_catalog())
from services.update.opencode_catalog import catalog_entry as _opencode_catalog_entry
_BUILTIN_CATALOG_RAW["components"]["meeting-agent-opencode"] = _opencode_catalog_entry()
_BUILTIN_CATALOG: Final[Any] = _freeze_catalog_value(_BUILTIN_CATALOG_RAW)

# CTranslate2 4.8 loads exactly one CUDA library by name (plus nvcuda.dll from
# the driver): cuBLAS. cuDNN is intentionally not listed — the ctranslate2 wheel
# bundles its own 266 KB cudnn64_9.dll stub in the package directory and calls
# os.add_dll_directory on that directory at import time, so probing for
# "cudnn64_9.dll" answers a different question depending on whether ctranslate2
# has been imported yet. It never gates real GPU capability.
_REQUIRED_GPU_DLLS: Final[Tuple[str, ...]] = (
    "cublas64_12.dll",
)

# Linux equivalents, from the GPU component on x86_64 or from the pip wheels
# (requirements-gpu.txt). Both are loaded by absolute path before CTranslate2
# asks for them by name; see component_runtime.preload_shared_libraries.
_REQUIRED_GPU_SHARED_OBJECTS: Final[Tuple[str, ...]] = (
    "libcublas.so.12",
    "libcublasLt.so.12",
)

_CHUNK_BYTES: Final[int] = 1 << 20
# Written last, so its presence means "this tree is complete".
_SENTINEL_NAME: Final[str] = ".installed"
_MANIFEST_NAME: Final[str] = "manifest.json"


class ComponentId:
    """Stable identifiers for downloadable components."""

    GPU_ACCEL: Final[str] = "gpu-accel"
    MEETING_AGENT: Final[str] = "meeting-agent"
    MEETING_AGENT_OPENCODE: Final[str] = "meeting-agent-opencode"
    ASR_NVIDIA_CPU: Final[str] = "asr-nvidia-cpu"
    ASR_NVIDIA_CUDA: Final[str] = "asr-nvidia-cuda"
    ASR_NVIDIA_VULKAN: Final[str] = "asr-nvidia-vulkan"
    ASR_NVIDIA_METAL: Final[str] = "asr-nvidia-metal"
    ASR_QWEN: Final[str] = "asr-qwen"
    ASR_MOONSHINE: Final[str] = "asr-moonshine"
    ASR_PARAKEET_MLX: Final[str] = "asr-parakeet-mlx"
    ASR_TRANSCRIBE: Final[str] = "asr-transcribe"


class ComponentState:
    """Lifecycle state of a component on this machine."""

    NOT_INSTALLED: Final[str] = "not_installed"
    EXTERNAL: Final[str] = "external"
    BUNDLED: Final[str] = "bundled"
    INSTALLED: Final[str] = "installed"
    UPDATE_AVAILABLE: Final[str] = "update_available"
    INCOMPATIBLE: Final[str] = "incompatible"
    BROKEN: Final[str] = "broken"


class InstallPhase:
    """Coarse phases reported while installing, for progress display."""

    RESOLVING: Final[str] = "resolving"
    DOWNLOADING: Final[str] = "downloading"
    VERIFYING: Final[str] = "verifying"
    EXTRACTING: Final[str] = "extracting"
    FINALIZING: Final[str] = "finalizing"


class ComponentError(Exception):
    """An install failed for a reason worth showing the user verbatim."""


class ComponentCanceled(Exception):
    """The user canceled an in-flight install."""


@dataclass(frozen=True)
class ComponentInfo:
    """Everything the UI needs to render one component row."""

    component_id: str
    display_name: str
    summary: str
    state: str
    installed_version: Optional[str]
    available_version: Optional[str]
    download_bytes: int
    install_bytes: int
    reason: str = ""

    @property
    def is_usable(self) -> bool:
        return self.state in (
            ComponentState.EXTERNAL,
            ComponentState.BUNDLED,
            ComponentState.INSTALLED,
            ComponentState.UPDATE_AVAILABLE,
        )


def _copy_for(component_id: str) -> Tuple[str, str]:
    """Return the bundled display name and row summary for a component."""
    try:
        details = get_component_details(component_id)
    except KeyError:
        return component_id, ""
    return details.display_name, details.summary


def current_platform_tag(
    platform: Optional[str] = None,
    machine: Optional[str] = None,
) -> Optional[str]:
    """Return the normalized component platform tag for this host."""
    host = platform or sys.platform
    arch = (machine if machine is not None else host_machine()).strip().lower()
    if host == "darwin" and arch in {"arm64", "aarch64"}:
        return PLATFORM_DARWIN_ARM64
    if host == "darwin" and arch in {"x86_64", "amd64"}:
        return PLATFORM_DARWIN_X86_64
    if host.startswith("win"):
        if arch in {"amd64", "x86_64", "x64"}:
            return PLATFORM_WIN_AMD64
        return None
    if host.startswith("linux"):
        if arch in {"amd64", "x86_64", "x64"}:
            return PLATFORM_LINUX_X86_64
        if arch in {"aarch64", "arm64"}:
            return PLATFORM_LINUX_AARCH64
        return None
    return None


def _component_root_entry(component_id: str) -> Optional[Mapping]:
    components = _BUILTIN_CATALOG.get("components") or {}
    entry = components.get(component_id) if isinstance(components, Mapping) else None
    return entry if isinstance(entry, Mapping) else None


def catalog_entry_for_platform(
    component_id: str,
    platform_tag: Optional[str] = None,
    catalog: Optional[Mapping] = None,
) -> Optional[dict]:
    """Return a defensive copy of the catalog entry for one component/platform."""
    root = None
    if catalog is not None:
        components = catalog.get("components") or {}
        candidate = components.get(component_id) if isinstance(components, Mapping) else None
        root = candidate if isinstance(candidate, Mapping) else None
    else:
        root = _component_root_entry(component_id)
    if root is None:
        return None
    platforms = root.get("platforms")
    tag = platform_tag if platform_tag is not None else current_platform_tag()
    if not isinstance(platforms, Mapping) or not tag:
        return None
    entry = platforms.get(tag)
    if not isinstance(entry, Mapping):
        return None
    return _thaw_catalog_value(entry)


def available_component_ids(
    platform_tag: Optional[str] = None,
) -> Tuple[str, ...]:
    """Components that can be installed on this platform.

    GPU Acceleration (the CUDA libraries Local Whisper loads) is offered on
    Windows x64 and Linux x86_64. The Pi and OpenCode meeting agents are
    offered on Windows x64, Linux x86_64/aarch64 and macOS. Linux
    x86_64 also offers the native NVIDIA Speech CPU and CUDA runtimes, and the
    Vulkan one to a computer whose NVIDIA GPU is older than Turing (or that
    already has it). Apple Silicon Macs offer NVIDIA Speech for the CPU and
    Metal, Parakeet MLX, and Qwen3-ASR and Moonshine wheel trees (Moonshine
    needs macOS 15). Intel Macs, which run from source, offer the meeting
    agents and NVIDIA Speech CPU.

    Returns:
        Installable component identifiers, in display order.
    """
    tag = platform_tag if platform_tag is not None else current_platform_tag()
    if tag is None:
        return ()
    if tag == PLATFORM_WIN_AMD64:
        candidates = (
            ComponentId.GPU_ACCEL,
            ComponentId.MEETING_AGENT,
            ComponentId.MEETING_AGENT_OPENCODE,
            *(key for key in RUNTIME_IDS if key != ComponentId.ASR_QWEN),
        )
        # Keep an existing PyTorch runtime visible so it can be removed.
        if platform_tag is None and is_installed(ComponentId.ASR_QWEN):
            candidates += (ComponentId.ASR_QWEN,)
    elif tag == PLATFORM_LINUX_X86_64:
        from services.local_asr.catalog import nvidia_gpu_runtime

        candidates = (
            ComponentId.GPU_ACCEL,
            ComponentId.MEETING_AGENT,
            ComponentId.MEETING_AGENT_OPENCODE,
            ComponentId.ASR_NVIDIA_CPU,
            ComponentId.ASR_NVIDIA_CUDA,
            ComponentId.ASR_TRANSCRIBE,
        )
        if (is_installed(ComponentId.ASR_NVIDIA_VULKAN)
                or nvidia_gpu_runtime() == ComponentId.ASR_NVIDIA_VULKAN):
            candidates += (ComponentId.ASR_NVIDIA_VULKAN,)
    elif tag == PLATFORM_LINUX_AARCH64:
        candidates = (ComponentId.MEETING_AGENT, ComponentId.MEETING_AGENT_OPENCODE)
    elif tag == PLATFORM_DARWIN_ARM64:
        candidates = (
            ComponentId.MEETING_AGENT,
            ComponentId.MEETING_AGENT_OPENCODE,
            ComponentId.ASR_NVIDIA_CPU,
            ComponentId.ASR_NVIDIA_METAL,
            ComponentId.ASR_PARAKEET_MLX,
            ComponentId.ASR_QWEN,
            ComponentId.ASR_MOONSHINE,
        )
    elif tag == PLATFORM_DARWIN_X86_64:
        candidates = (
            ComponentId.MEETING_AGENT,
            ComponentId.MEETING_AGENT_OPENCODE,
            ComponentId.ASR_NVIDIA_CPU,
        )
    else:
        return ()
    return tuple(
        component_id for component_id in candidates
        if component_is_published(component_id, platform_tag=tag)
        # A runtime built for a newer macOS than this one cannot load here.
        and (platform_tag is not None or not _below_macos_minimum(
            catalog_entry_for_platform(component_id, platform_tag=tag) or {}
        ))
    )


def component_is_published(
    component_id: str,
    platform_tag: Optional[str] = None,
) -> bool:
    """Whether a catalog entry has production-ready immutable artifacts."""
    entry = catalog_entry_for_platform(component_id, platform_tag=platform_tag)
    if not isinstance(entry, dict) or entry.get("published", True) is False:
        return False
    archives = entry.get("archives") or ()
    if not archives or int(entry.get("install_bytes") or 0) <= 0:
        return False
    for archive in archives:
        digest = str(archive.get("sha256") or "").lower()
        if (len(digest) != 64 or digest == _PLACEHOLDER_SHA256
                or not str(archive.get("url") or "").startswith("https://")
                or int(archive.get("size_bytes") or 0) <= 0):
            return False
    return True


def gpu_runtime_available() -> bool:
    """Return whether the CUDA libraries CTranslate2 needs can be loaded.

    This deliberately probes the native libraries rather than the managed
    component sentinel. Users may already have a working CUDA Toolkit, NVIDIA
    pip wheels, or DLLs retained from an older OpenWhisper installer.

    Returns:
        True when every library CTranslate2 loads for GPU inference resolves.
    """
    try:
        import ctypes

        if sys.platform == "win32":
            for dll_name in _REQUIRED_GPU_DLLS:
                ctypes.WinDLL(dll_name)
            return True

        if sys.platform == "linux":
            for so_name in _REQUIRED_GPU_SHARED_OBJECTS:
                ctypes.CDLL(so_name)
            return True
    except (AttributeError, OSError):
        return False

    # macOS: faster-whisper has no Metal/MPS backend.
    return False


BUNDLED_COMPONENTS_DIRNAME: Final[str] = "bundled_components"


def component_dir(component_id: str) -> str:
    return os.path.join(components_root(), component_id)


def bundled_component_dir(component_id: str) -> Optional[str]:
    """Return the read-only bundled component tree inside the app, if shipped."""
    if (
        not component_id
        or os.path.sep in component_id
        or "/" in component_id
        or component_id in (".", "..")
    ):
        return None
    candidate = os.path.join(bundle_root(), BUNDLED_COMPONENTS_DIRNAME, component_id)
    if os.path.isfile(os.path.join(candidate, _SENTINEL_NAME)):
        return candidate
    return None


def _is_user_installed(component_id: str) -> bool:
    return os.path.isfile(os.path.join(component_dir(component_id), _SENTINEL_NAME))


def is_bundled(component_id: str) -> bool:
    """True when ``component_id`` ships inside the packaged application."""
    return bundled_component_dir(component_id) is not None


def active_component_dir(component_id: str) -> str:
    """Directory of the active copy of ``component_id`` to execute from.

    Prefers a user-installed copy in ``component_dir`` so user updates can
    override a bundled runtime, unless the user copy is incompatible or older
    than a valid bundled copy matching the shipped catalog pin.
    """
    bundled = bundled_component_dir(component_id)
    if _is_user_installed(component_id):
        user_dir = component_dir(component_id)
        if bundled is not None:
            user_manifest = _read_manifest_from(user_dir)
            bundled_manifest = _read_manifest_from(bundled)
            if bundled_manifest is not None and not check_compatibility(bundled_manifest):
                if user_manifest is None or check_compatibility(user_manifest):
                    return bundled
                entry = catalog_entry_for_platform(component_id)
                expected = entry.get("version") if entry else None
                if (
                    expected
                    and bundled_manifest.get("version") == expected
                    and user_manifest.get("version") != expected
                ):
                    return bundled
        return user_dir
    if bundled is not None:
        return bundled
    return component_dir(component_id)


def staging_dir() -> str:
    """Scratch directory for extraction.

    Must sit on the same volume as the install directory: ``os.replace``
    raises across volumes on Windows, and ``shutil.move`` would silently fall
    back to copying gigabytes.
    """
    return os.path.join(components_root(), ".staging")


def cache_dir() -> str:
    return os.path.join(components_root(), ".cache")


def is_installed(component_id: str) -> bool:
    """True when a complete component tree is present (user-installed or bundled).

    Checks the sentinel rather than the directory, so a tree left behind by an
    interrupted extract is correctly reported as missing.
    """
    return _is_user_installed(component_id) or is_bundled(component_id)


def _payload_has_sidecar_bundle(payload_dir: str) -> bool:
    return os.path.isfile(os.path.join(payload_dir, _SIDECAR_BUNDLE_NAME))


#: Oldest Pi bundle revision that speaks the host-prompt, request-scoped tool
#: protocol the sidecar handshake requires (``node22-pi2``, 2026-09-14).
_MIN_PI_BUNDLE_REVISION = 2


def _pi_bundle_outdated(version: object) -> bool:
    """True for an installed ``node<N>-pi<R>`` bundle older than the protocol."""
    match = re.fullmatch(r"node\d+-pi(\d+)", str(version or ""))
    return match is not None and int(match.group(1)) < _MIN_PI_BUNDLE_REVISION


def meeting_agent_needs_update() -> bool:
    """True when the installed Pi bundle is too old for the sidecar handshake."""
    if not is_installed(ComponentId.MEETING_AGENT):
        return False
    manifest = read_manifest(ComponentId.MEETING_AGENT)
    return manifest is not None and _pi_bundle_outdated(manifest.get("version"))


def _source_sidecar_payload_dir() -> Optional[str]:
    """Repo ``sidecar/dist`` when running from source and the bundle is built.

    Frozen installs never look here — they use the downloadable meeting-agent
    component (or nothing).
    """
    if is_frozen():
        return None
    candidate = os.path.join(bundle_root(), "sidecar", "dist")
    if _payload_has_sidecar_bundle(candidate):
        return candidate
    return None


def _installed_pi_payload_dir() -> Optional[str]:
    """The installed meeting-agent tree when it can run; otherwise log why and return None."""
    installed = component_dir(ComponentId.MEETING_AGENT)
    manifest = read_manifest(ComponentId.MEETING_AGENT)
    if manifest is None:
        # Sentinel-bearing trees with missing/malformed manifests are broken;
        # never treat them as a runnable payload.
        logger.warning(
            "meeting-agent install is present but its manifest is missing "
            "or invalid; checking the source sidecar build"
        )
        return None
    if _installed_pi_payload_runnable(installed, manifest):
        return installed
    return None


def _installed_pi_payload_runnable(installed: str, manifest: dict) -> bool:
    incompatible = check_compatibility(manifest)
    runtime = os.path.join(
        installed, _node_runtime_name(manifest.get("platform"))
    )
    if incompatible:
        logger.warning(
            "meeting-agent install is incompatible: %s", incompatible
        )
        return False
    if _pi_bundle_outdated(manifest.get("version")):
        # The handshake would refuse it. AI insights need an updated
        # component or another agent; recording remains available.
        _warn_outdated_pi_once(str(manifest.get("version")))
        return False
    if not _payload_has_sidecar_bundle(installed):
        logger.warning(
            "meeting-agent component is installed but missing %s",
            _SIDECAR_BUNDLE_NAME,
        )
        return False
    if not os.path.isfile(runtime):
        logger.warning(
            "meeting-agent component is installed but missing %s",
            os.path.basename(runtime),
        )
        return False
    if not sys.platform.startswith("win") and not os.access(runtime, os.X_OK):
        logger.warning(
            "meeting-agent node runtime is not executable: %s", runtime
        )
        return False
    return True


def _warn_outdated_pi_once(version: str) -> None:
    if version in _warned_outdated_pi_versions:
        return
    _warned_outdated_pi_versions.add(version)
    logger.warning(
        "meeting-agent %s is out of date; update it from "
        "Downloads", version,
    )


def meeting_agent_payload_dir(kind: str = "pi") -> Optional[str]:
    """Resolve the selected harness payload (Pi by default).

    OpenCode uses its own strict resolver; unavailable payloads return None.
    The following legacy resolution order applies to Pi only.

    Resolution order:
        1. Installed ``meeting-agent`` component tree with ``bundle.cjs``,
           a platform-compatible Node runtime, and a bundle revision the
           sidecar handshake accepts.
        2. Source-tree ``sidecar/dist`` when ``bundle.cjs`` has been built.
        3. ``None`` — AI insights need an agent install/update; no API fallback.

    Returns:
        Absolute path to a payload directory containing ``bundle.cjs``, or
        None when no runnable sidecar is present.
    """
    if kind == "opencode":
        from services.update.opencode_component import payload_dir
        return payload_dir()
    if kind != "pi":
        return None
    if is_installed(ComponentId.MEETING_AGENT):
        installed = _installed_pi_payload_dir()
        if installed is not None:
            return installed
    return _source_sidecar_payload_dir()


def _first_onnx_file(root: str) -> Optional[str]:
    if not root or not os.path.isdir(root):
        return None
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            if name.lower().endswith(".onnx"):
                return os.path.join(dirpath, name)
    return None


def speaker_model_cache_dir() -> str:
    return os.path.join(local_app_dir(), "models", "speaker-id")


def _env_speaker_model_path() -> Optional[str]:
    raw = (os.environ.get(_SPEAKER_MODEL_ENV) or "").strip()
    if not raw:
        return None
    if os.path.isfile(raw):
        if not raw.lower().endswith(".onnx"):
            logger.warning(
                "%s must point at an .onnx file (got %s)", _SPEAKER_MODEL_ENV, raw
            )
            return None
        return os.path.abspath(raw)
    found = _first_onnx_file(raw)
    if found:
        return found
    logger.warning(
        "%s is set but no .onnx file was found at %s", _SPEAKER_MODEL_ENV, raw
    )
    return None


def _source_speaker_model_path() -> Optional[str]:
    if is_frozen():
        return None
    return _first_onnx_file(os.path.join(bundle_root(), "models", "speaker-id"))


def speaker_model_path() -> Optional[str]:
    """Path to a usable speaker-embedding ONNX model, if one is already local.

    Resolution order:
        1. ``OPENWHISPER_SPEAKER_MODEL`` (file or directory containing ``.onnx``)
        2. Per-user cache written by :func:`ensure_speaker_model`
        3. Source-tree ``models/speaker-id`` when not frozen
        4. ``None`` — callers download via :func:`ensure_speaker_model` or
           fall back to channel-level Me/Others labels

    Returns:
        Absolute path to an ``.onnx`` file, or None when none is present.
    """
    return (
        _env_speaker_model_path()
        or _first_onnx_file(speaker_model_cache_dir())
        or _source_speaker_model_path()
    )


_SPEAKER_MODEL_ENV_BLOCKED: Final[str] = (
    "Hugging Face downloads are disabled by HF_HUB_OFFLINE, so the speaker "
    "model can't download."
)
_SPEAKER_MODEL_POLICY_BLOCKED: Final[str] = (
    "Hugging Face access is set to Never connect, so the speaker model can't "
    "download."
)

#: One speaker-model download at a time, so a meeting start and Settings'
#: Download now never fetch it twice.
_speaker_model_lock = threading.Lock()
#: Why this session's last speaker-model download failed; "" once one works.
_speaker_model_error = ""


def speaker_model_download_blocked() -> str:
    """Why the speaker model may not download right now, or "" when it may."""
    try:
        from services.settings import (
            HuggingFaceAccessPolicy,
            is_hf_hub_offline_env_set,
            settings_manager,
        )
    except Exception:
        offline = os.environ.get("HF_HUB_OFFLINE", "").strip().lower() in (
            "1", "true", "yes", "on",
        )
        return _SPEAKER_MODEL_ENV_BLOCKED if offline else ""
    if is_hf_hub_offline_env_set():
        return _SPEAKER_MODEL_ENV_BLOCKED
    if settings_manager.load_hf_access_policy() == HuggingFaceAccessPolicy.NEVER:
        return _SPEAKER_MODEL_POLICY_BLOCKED
    return ""


def speaker_model_error() -> str:
    """Why this session's last speaker-model download failed, or ""."""
    return _speaker_model_error


def _exception_chain(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _describe_speaker_download_error(exc: BaseException) -> str:
    """Turn a Hugging Face download failure into one sentence for the user.

    huggingface_hub wraps the transport error, so the useful part is found
    by walking the exception chain.
    """
    import httpx

    chain = list(_exception_chain(exc))
    if any(isinstance(err, httpx.TimeoutException) for err in chain):
        return ("Hugging Face did not respond in time, so the speaker model "
                "did not download.")
    if any(isinstance(err, httpx.TransportError) for err in chain):
        return ("Could not reach Hugging Face to download the speaker model "
                "(network error).")
    for err in chain:
        status = getattr(getattr(err, "response", None), "status_code", None)
        if isinstance(status, int):
            return (f"Hugging Face refused the speaker model download "
                    f"(HTTP {status}).")
    for err in chain:
        if isinstance(err, OSError) and err.strerror:
            return f"Could not save the speaker model: {err.strerror}."
    detail = (str(exc).splitlines() or [""])[0][:160]
    return f"Could not download the speaker model: {detail or type(exc).__name__}."


def _verify_speaker_model(path: str) -> None:
    if not os.path.isfile(path):
        raise ComponentError("The speaker model download produced no file.")
    if sha256_file(path) != SPEAKER_MODEL_SHA256:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise ComponentError(
            "The speaker model failed its integrity check and was discarded."
        )


def _quiet_hub_tqdm_class() -> type:
    """A tqdm class that never paints a progress bar.

    A windowed (PyInstaller) build has ``sys.stderr is None``, and the hub's
    default progress bar writes there, so the first speaker-model download
    dies with ``'NoneType' object has no attribute 'write'`` and every
    meeting loses speaker separation. Downloads run unattended inside a
    meeting, so the bar is disabled outright — the same guard the isolated
    speech worker applies to its own streams.
    """
    try:
        from faster_whisper.utils import disabled_tqdm

        return disabled_tqdm
    except ImportError:
        from tqdm import tqdm

        class _DisabledTqdm(tqdm):
            def __init__(self, *args, **kwargs):
                kwargs["disable"] = True
                super().__init__(*args, **kwargs)

        return _DisabledTqdm


def _download_speaker_model() -> str:
    try:
        from huggingface_hub import hf_hub_download
    except ImportError as exc:
        raise ComponentError(
            "huggingface_hub is required to download the speaker model."
        ) from exc

    cache_dir = speaker_model_cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    logger.info(
        "Downloading speaker embedding model %s/%s",
        SPEAKER_MODEL_REPO, SPEAKER_MODEL_FILENAME,
    )
    try:
        path = hf_hub_download(
            repo_id=SPEAKER_MODEL_REPO,
            filename=SPEAKER_MODEL_FILENAME,
            revision=SPEAKER_MODEL_REVISION,
            local_dir=cache_dir,
            tqdm_class=_quiet_hub_tqdm_class(),
        )
    except Exception as exc:
        raise ComponentError(_describe_speaker_download_error(exc)) from exc

    resolved = os.path.abspath(path)
    _verify_speaker_model(resolved)
    logger.info("Speaker embedding model ready: %s", resolved)
    return resolved


def ensure_speaker_model() -> str:
    """Return a local speaker-embedding model, downloading it when allowed.

    Safe to call from a worker thread (meeting start, Settings). A caller
    that arrives during another's download waits and reuses its file.

    Returns:
        Absolute path to an ONNX model.

    Raises:
        ComponentError: With a sentence for the user when downloads are
            blocked or the download failed. A failure is also kept for
            :func:`speaker_model_error` until a later download works.
    """
    global _speaker_model_error
    with _speaker_model_lock:
        existing = speaker_model_path()
        if existing:
            return existing
        blocked = speaker_model_download_blocked()
        if blocked:
            raise ComponentError(blocked)
        try:
            path = _download_speaker_model()
        except Exception as exc:
            logger.warning("Speaker embedding model download failed",
                           exc_info=True)
            reason = (str(exc) if isinstance(exc, ComponentError)
                      else _describe_speaker_download_error(exc))
            _speaker_model_error = reason
            raise ComponentError(reason) from exc
        _speaker_model_error = ""
        return path


def _read_manifest_from(directory: str) -> Optional[dict]:
    """Load a component manifest from ``directory``, rejecting unsafe field types."""
    path = os.path.join(directory, _MANIFEST_NAME)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    # Compatibility fields must be simple JSON scalars when present.
    # Reject bool explicitly: isinstance(True, int) is True in Python.
    platform = data.get("platform")
    if platform is not None and not isinstance(platform, str):
        return None
    api = data.get("component_api")
    if api is not None and (isinstance(api, bool) or not isinstance(api, int)):
        return None
    abi = data.get("python_abi")
    if abi is not None and not isinstance(abi, str):
        return None
    version = data.get("version")
    if version is not None:
        if isinstance(version, bool) or not isinstance(version, (str, int, float)):
            return None
    return data


def read_manifest(component_id: str) -> Optional[dict]:
    """Load the active component manifest, rejecting non-dict or unsafe field types."""
    return _read_manifest_from(active_component_dir(component_id))


#: Tree sizes keyed by install path, valid while the install fingerprint holds.
_installed_size_cache: Dict[str, Tuple[tuple, int]] = {}
_installed_size_lock = threading.Lock()


def _install_fingerprint(directory: str) -> Optional[tuple]:
    """Identify one committed install of ``directory``, or None if uncommitted.

    Installs and removals swap the whole tree with ``os.replace`` and every
    install writes a fresh sentinel, so the directory and sentinel stats
    change whenever the tree's contents can have.
    """
    try:
        tree = os.stat(directory)
        sentinel = os.stat(os.path.join(directory, _SENTINEL_NAME))
    except OSError:
        return None
    return (
        tree.st_ino, tree.st_mtime_ns,
        sentinel.st_ino, sentinel.st_mtime_ns, sentinel.st_size,
    )


def installed_size_bytes(component_id: str) -> int:
    """Bytes on disk for a component tree.

    Walking a multi-gigabyte runtime costs thousands of ``lstat`` calls, and
    Settings asks for every component each time it redraws, so a committed
    install's size is remembered until its fingerprint changes.
    """
    directory = component_dir(component_id)
    fingerprint = _install_fingerprint(directory)
    if fingerprint is not None:
        with _installed_size_lock:
            cached = _installed_size_cache.get(directory)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
    total = _walk_size_bytes(directory)
    if fingerprint is not None:
        with _installed_size_lock:
            _installed_size_cache[directory] = (fingerprint, total)
    return total


def _walk_size_bytes(directory: str) -> int:
    # Sizes come from the directory listing itself: on Windows a scandir entry
    # carries them, where an lstat per file cost ~2.5 s on the Qwen runtime's
    # 32k files. Native Mac libraries have multiple symlink aliases; count each
    # link itself, rather than counting its target repeatedly.
    total = 0
    pending = [directory]
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def prune_orphans() -> None:
    """Recover or delete staging/rollback directories left by an interrupted install.

    When a complete ``.old`` tree remains and the destination is absent, the
    previous install is restored. Incomplete rollbacks and staging dirs are
    removed. Safe to call at startup.
    """
    _rmtree(staging_dir())
    root = components_root()
    if not os.path.isdir(root):
        return
    for name in list(os.listdir(root)):
        if not name.endswith(".old"):
            continue
        old_path = os.path.join(root, name)
        destination = old_path[: -len(".old")]
        complete = os.path.isfile(os.path.join(old_path, _SENTINEL_NAME))
        if complete and not os.path.isdir(destination):
            try:
                os.replace(old_path, destination)
                logger.info(
                    "Restored component tree from interrupted swap: %s",
                    os.path.basename(destination),
                )
                continue
            except OSError:
                logger.exception(
                    "Could not restore component tree from %s; preserving "
                    ".old rollback for a later retry", old_path
                )
                # Never delete the only complete rollback after a failed restore.
                continue
        if complete and os.path.isdir(destination):
            # Destination already committed; the rollback is superseded.
            _rmtree(old_path)
            continue
        # Incomplete rollback / staging leftovers only.
        _rmtree(old_path)


def _current_abi() -> str:
    return f"cp{sys.version_info.major}{sys.version_info.minor}"


def _macos_version() -> Optional[Tuple[int, ...]]:
    """This Mac's version, or None off macOS or when it cannot be read."""
    if sys.platform != "darwin":
        return None
    try:
        return tuple(int(part) for part in platform_module.mac_ver()[0].split("."))
    except ValueError:
        return None


def _below_macos_minimum(manifest: Mapping) -> Optional[str]:
    """The ``macos_min`` a runtime needs when this Mac is older, else None."""
    minimum = manifest.get("macos_min")
    if not isinstance(minimum, str) or not minimum:
        return None
    host = _macos_version()
    try:
        required = tuple(int(part) for part in minimum.split("."))
    except ValueError:
        return None
    if host is None or host >= required:
        return None
    return minimum


def check_compatibility(manifest: dict) -> Optional[str]:
    """Return why a manifest is incompatible, or None."""
    api = manifest.get("component_api")
    if api is not None and api != COMPONENT_API:
        return (
            f"Built for a different version of OpenWhisper "
            f"(component API {api}, this app uses {COMPONENT_API})"
        )

    platform_tag = manifest.get("platform")
    host_tag = current_platform_tag()
    if platform_tag:
        if host_tag is None or platform_tag != host_tag:
            return f"Built for {platform_tag}, which this app cannot use"

    minimum = _below_macos_minimum(manifest)
    if minimum:
        return f"Requires macOS {minimum} or later"

    # Only components that put Python packages on sys.path carry an ABI tag.
    # A DLL-only payload such as gpu-accel omits it.
    abi = manifest.get("python_abi")
    if abi and abi != _current_abi():
        return (
            f"Built for Python {abi.replace('cp', '')[:1]}."
            f"{abi.replace('cp', '')[1:]}, this app uses "
            f"{sys.version_info.major}.{sys.version_info.minor}"
        )

    return None


def _node_runtime_name(platform_tag: Optional[str] = None) -> str:
    tag = platform_tag if platform_tag is not None else current_platform_tag()
    if tag == PLATFORM_WIN_AMD64 or (tag is None and sys.platform.startswith("win")):
        return _NODE_EXE_NAME
    return _NODE_BIN_NAME


# Called as (phase, done bytes, total bytes), always off the Qt thread.
ProgressCallback = Callable[[str, int, int], None]


def _open(url: str, extra_headers: Optional[Dict[str, str]] = None):
    from services.system.http_tls import verified_context

    return open_url(url, extra_headers, context=verified_context())


def _rmtree(path: str) -> None:
    if path and os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


def _download_verified(
    url: str,
    sha256_hex: str,
    size_bytes: int,
    destination: str,
    progress: ProgressCallback,
    cancel: threading.Event,
    offset_base: int = 0,
    grand_total: int = 0,
) -> None:
    """Fetch ``url`` to ``destination``, resuming and verifying its hash.

    A canceled transfer stays in ``<destination>.part`` so the next attempt
    resumes it; see :func:`services.verified_download.download_verified`.

    Args:
        url: Archive URL.
        sha256_hex: Expected SHA-256, lowercase hex.
        size_bytes: Exact expected size.
        destination: Final path for the verified archive.
        progress: Progress sink.
        cancel: Set to abort; checked once per chunk.
        offset_base: Bytes already accounted for by earlier archives.
        grand_total: Total bytes across all archives, for overall progress.

    Raises:
        ComponentCanceled: The cancel event was set.
        ComponentError: The download was incomplete or failed verification.
    """
    def overall(phase: str, done: int, _total: int) -> None:
        progress(phase, offset_base + done, grand_total)

    # Name the host being contacted: payloads come from PyPI, nodejs.org,
    # GitHub and Hugging Face, so a fixed list would send a blocked user to
    # allowlist hosts this download never touches.
    host = urllib.parse.urlsplit(url).hostname
    try:
        download_verified(
            url,
            sha256_hex,
            size_bytes,
            destination,
            overall,
            cancel,
            opener=_open,
            describe_error=lambda exc: describe_network_error(
                exc, hosts=(host,) if host else ()
            ),
            keep_partial_on_cancel=True,
        )
    except DownloadCanceled:
        raise ComponentCanceled() from None
    except DownloadError as exc:
        raise ComponentError(str(exc)) from exc.__cause__


def _safe_extract(
    archive_path: str,
    target_dir: str,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> None:
    """Extract a zip, rejecting entries that escape ``target_dir``.

    Used for the sidecar ``bundle.cjs`` zip. NVIDIA wheels and the official
    Node zip have dedicated extractors that pull only the files we keep.
    """
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        for index, member in enumerate(members):
            if cancel.is_set():
                raise ComponentCanceled()

            name = member.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ComponentError(f"Archive contains an unsafe path: {name}")

            archive.extract(member, target_dir)
            progress(InstallPhase.EXTRACTING, index + 1, len(members))


def _safe_extract_nvidia_wheel(
    archive_path: str,
    target_dir: str,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> None:
    """Extract only the native NVIDIA libraries from an official PyPI wheel.

    Windows wheels keep DLLs in ``nvidia/<package>/bin``, Linux wheels keep
    shared objects in ``nvidia/<package>/lib``. The component flattens them
    into one ``bin`` or ``lib`` directory: one registration on the Windows
    loader path, and on Linux every library's ``$ORIGIN`` RUNPATH still finds
    its siblings (libcublas needs libcublasLt). The wheel's Python package
    metadata and import shims are not needed by CTranslate2.

    Args:
        archive_path: Verified NVIDIA wheel downloaded from PyPI.
        target_dir: Component staging directory.
        progress: Progress sink.
        cancel: Set to abort; checked before every member.

    Raises:
        ComponentCanceled: The cancel event was set.
        ComponentError: The wheel contains unsafe paths or no NVIDIA libraries.
    """
    with zipfile.ZipFile(archive_path) as archive:
        library_members = []
        for member in archive.infolist():
            name = member.filename.replace(chr(92), "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ComponentError(f"Archive contains an unsafe path: {name}")
            folder = _nvidia_library_folder(name)
            if folder:
                library_members.append((member, folder))

        if not library_members:
            raise ComponentError(
                "The NVIDIA package did not contain the expected CUDA libraries."
            )

        for index, (member, folder) in enumerate(library_members):
            if cancel.is_set():
                raise ComponentCanceled()
            library_dir = os.path.join(target_dir, folder)
            os.makedirs(library_dir, exist_ok=True)
            destination = os.path.join(
                library_dir, member.filename.replace(chr(92), "/").split("/")[-1]
            )
            with archive.open(member) as source, open(destination, "wb") as out:
                shutil.copyfileobj(source, out)
            progress(InstallPhase.EXTRACTING, index + 1, len(library_members))


def _nvidia_library_folder(name: str) -> str:
    """``bin`` for a wheel's DLL, ``lib`` for its shared object, else ""."""
    parts = name.split("/")
    if len(parts) < 4 or parts[0].lower() != "nvidia":
        return ""
    folder, filename = parts[-2].lower(), parts[-1].lower()
    if folder == "bin" and filename.endswith(".dll"):
        return "bin"
    if folder == "lib" and (filename.endswith(".so") or ".so." in filename):
        return "lib"
    return ""


def _safe_extract_node_exe(
    archive_path: str,
    target_dir: str,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> None:
    """Extract only ``node.exe`` from an official Node.js Windows zip.

    The official win-x64 zip nests the binary under ``node-vX.Y.Z-win-x64/``
    along with npm, corepack, and docs. The sidecar only needs the runtime
    next to ``bundle.cjs``.

    Args:
        archive_path: Verified Node.js zip downloaded from nodejs.org.
        target_dir: Component staging directory.
        progress: Progress sink.
        cancel: Set to abort; checked before writing.

    Raises:
        ComponentCanceled: The cancel event was set.
        ComponentError: The zip contains unsafe paths or no ``node.exe``.
    """
    with zipfile.ZipFile(archive_path) as archive:
        node_members = []
        for member in archive.infolist():
            name = member.filename.replace(chr(92), "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ComponentError(f"Archive contains an unsafe path: {name}")
            if member.is_dir():
                continue
            lowered = name.lower()
            if lowered == _NODE_EXE_NAME or lowered.endswith("/" + _NODE_EXE_NAME):
                node_members.append(member)

        if not node_members:
            raise ComponentError("The Node package did not contain node.exe.")
        if len(node_members) > 1:
            raise ComponentError(
                "The Node package contained more than one node.exe."
            )

        if cancel.is_set():
            raise ComponentCanceled()

        destination = os.path.join(target_dir, _NODE_EXE_NAME)
        with archive.open(node_members[0]) as source, open(destination, "wb") as out:
            shutil.copyfileobj(source, out)
        progress(InstallPhase.EXTRACTING, 1, 1)


def _checked_node_member_name(member_name: str) -> str:
    raw_member = (member_name or "").replace("\\", "/")
    # Reject absolute configured names before any stripping so the contract is
    # exact against the archive member path.
    if (
        not raw_member
        or raw_member.startswith("/")
        or raw_member.startswith("~/")
        or ".." in raw_member.split("/")
    ):
        raise ComponentError("The Node package path is invalid.")
    return raw_member


def _select_node_tar_member(archive: tarfile.TarFile, expected: str) -> tarfile.TarInfo:
    """The one regular, non-empty member named ``expected``; every path is checked first."""
    selected = None
    for member in archive.getmembers():
        name = str(member.name or "").replace("\\", "/")
        if name.startswith("/") or ".." in name.split("/"):
            raise ComponentError(f"Archive contains an unsafe path: {name}")
        if name != expected:
            continue
        if selected is not None:
            raise ComponentError("The Node package contained duplicate node binaries.")
        if not member.isfile() or member.issym() or member.islnk():
            raise ComponentError("The Node package node member is not a regular file.")
        if member.size <= 0:
            raise ComponentError("The Node package node member is empty.")
        selected = member

    if selected is None:
        raise ComponentError("The Node package did not contain the expected node binary.")
    return selected


def _copy_node_binary(
    source,
    tmp_fd: int,
    total: int,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> None:
    copied = 0
    with os.fdopen(tmp_fd, "wb") as out:
        while True:
            if cancel.is_set():
                raise ComponentCanceled()
            chunk = source.read(_CHUNK_BYTES)
            if not chunk:
                break
            out.write(chunk)
            copied += len(chunk)
            progress(InstallPhase.EXTRACTING, min(copied, total), total)


def _close_quietly(stream) -> None:
    try:
        stream.close()
    except Exception:
        pass


def _unlink_if_exists(path: str) -> None:
    if os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


def _safe_extract_node_tar(
    archive_path: str,
    target_dir: str,
    progress: ProgressCallback,
    cancel: threading.Event,
    *,
    member_name: str,
) -> None:
    """Extract only the Node binary from an official Linux or macOS tar.xz."""
    expected = _checked_node_member_name(member_name)

    with tarfile.open(archive_path, mode="r:*") as archive:
        selected = _select_node_tar_member(archive, expected)
        if cancel.is_set():
            raise ComponentCanceled()

        source = archive.extractfile(selected)
        if source is None:
            raise ComponentError("Could not read the Node binary from the archive.")

        os.makedirs(target_dir, exist_ok=True)
        destination = os.path.join(target_dir, _NODE_BIN_NAME)
        tmp_fd, tmp_path = tempfile.mkstemp(prefix="node.", dir=target_dir)
        try:
            total = int(selected.size)
            _copy_node_binary(source, tmp_fd, total, progress, cancel)
            os.chmod(tmp_path, _NODE_BIN_MODE)
            os.replace(tmp_path, destination)
            progress(InstallPhase.EXTRACTING, total, total)
        finally:
            _close_quietly(source)
            _unlink_if_exists(tmp_path)


def _safe_extract_native_tar(
    archive_path: str,
    target_dir: str,
    progress: ProgressCallback,
    cancel: threading.Event,
    root: str = "nemo-speech",
    folder: str = "nemo-speech",
) -> None:
    """Extract a native speech release (NeMo-Speech.cpp, transcribe.cpp) under ``folder/``.

    ``root`` is the archive's own top folder: ``nemo-speech`` on macOS, a
    versioned name such as ``nemo-speech-0.1.0-linux-x86_64-cpu`` on Linux,
    or a platform name such as ``transcribe-native-linux-x86_64-cpu-vulkan``.
    It is renamed to ``folder`` so the library path is the same for every
    release.
    """
    # The upstream libraries use relative symlinks. The data filter rejects
    # links outside staging, special files and unsafe permissions before
    # extraction.
    with tarfile.open(archive_path, "r:gz") as archive:
        members = archive.getmembers()
        for index, member in enumerate(members):
            if cancel.is_set():
                raise ComponentCanceled()
            parts = member.name.split("/")
            if parts[0] != root or ".." in parts:
                raise ComponentError(f"Archive contains an unsafe path: {member.name}")
            if root != folder:
                member.name = "/".join([folder, *parts[1:]])
                if member.islnk():
                    # Hard links name another member by its archive path.
                    link = member.linkname.split("/")
                    if link[0] != root or ".." in link:
                        raise ComponentError(f"Archive contains an unsafe link: {member.linkname}")
                    member.linkname = "/".join([folder, *link[1:]])
            try:
                archive.extract(member, target_dir, filter="data")
            except tarfile.FilterError as exc:
                raise ComponentError(f"Unsafe speech runtime archive: {exc}") from exc
            progress(InstallPhase.EXTRACTING, index + 1, len(members))


#: Files that prove a macOS wheel-tree speech runtime extracted completely.
_MACOS_WHEEL_RUNTIME_FILES: Final[Mapping[str, Tuple[str, ...]]] = MappingProxyType({
    ComponentId.ASR_MOONSHINE: (
        "moonshine_voice/__init__.py",
        "_sounddevice_data/portaudio-binaries/libportaudio.dylib",
    ),
    ComponentId.ASR_QWEN: (
        "qwen_asr/__init__.py",
        "torch/__init__.py",
        "torch/lib/libtorch_cpu.dylib",
        "transformers/__init__.py",
    ),
})


_SPEECH_RUNTIME_INCOMPLETE: Final[str] = "The speech runtime is missing required files."
#: transcribe.cpp's binding wheel tree and native release on Linux.
_LINUX_TRANSCRIBE_FILES: Final[Tuple[str, ...]] = (
    "site-packages/transcribe_cpp/__init__.py",
    "transcribe-native/libtranscribe.so",
    "transcribe-native/libggml-vulkan.so",
)
_MLX_RUNTIME_FILES: Final[Tuple[str, ...]] = (
    "parakeet_mlx/__init__.py",
    "mlx/nn/__init__.py",
    "mlx/lib/libmlx.dylib",
    "mlx/lib/mlx.metallib",
    "librosa/__init__.py",
    "dacite/__init__.py",
)
_NODE_PROBE_TIMEOUT_S: Final[int] = 10


def _require_files(root: str, names, message: str) -> None:
    if any(not os.path.isfile(os.path.join(root, name)) for name in names):
        raise ComponentError(message)


def _validate_component_payload(component_id: str, target_dir: str) -> None:
    if component_id == ComponentId.MEETING_AGENT_OPENCODE:
        from services.update.opencode_component import validate_payload
        validate_payload(target_dir)
        return
    if component_id in RUNTIME_IDS:
        _validate_speech_runtime(component_id, target_dir)
        return
    if component_id == ComponentId.GPU_ACCEL:
        _validate_gpu_payload(target_dir)
        return
    if component_id != ComponentId.MEETING_AGENT:
        return
    _validate_meeting_agent_payload(target_dir)


def _validate_speech_runtime(component_id: str, target_dir: str) -> None:
    tag = current_platform_tag()
    if tag in (PLATFORM_DARWIN_ARM64, PLATFORM_DARWIN_X86_64):
        _validate_macos_speech_runtime(component_id, target_dir)
        return
    if tag == PLATFORM_LINUX_X86_64:
        if component_id == ComponentId.ASR_TRANSCRIBE:
            _require_files(target_dir, _LINUX_TRANSCRIBE_FILES, _SPEECH_RUNTIME_INCOMPLETE)
            return
        library = os.path.join(target_dir, "nemo-speech", "lib", "libnemo_speech_asr_c.so")
        if not component_id.startswith("asr-nvidia") or not os.path.isfile(library):
            raise ComponentError(_SPEECH_RUNTIME_INCOMPLETE)
        return
    _validate_windows_speech_runtime(component_id, target_dir)


def _validate_macos_speech_runtime(component_id: str, target_dir: str) -> None:
    if component_id in _MACOS_WHEEL_RUNTIME_FILES:
        packages = os.path.join(target_dir, "site-packages")
        _require_files(packages, _MACOS_WHEEL_RUNTIME_FILES[component_id], _SPEECH_RUNTIME_INCOMPLETE)
        return
    if component_id == ComponentId.ASR_PARAKEET_MLX:
        _validate_mlx_runtime(target_dir)
        return
    lib_dir = os.path.join(target_dir, "nemo-speech", "lib")
    required = ["libnemo_speech_asr_c.dylib"]
    if component_id == ComponentId.ASR_NVIDIA_METAL:
        required.append("libggml-metal.dylib")
    elif component_id != ComponentId.ASR_NVIDIA_CPU:
        raise ComponentError(_SPEECH_RUNTIME_INCOMPLETE)
    _require_files(lib_dir, required, _SPEECH_RUNTIME_INCOMPLETE)


def _validate_mlx_runtime(target_dir: str) -> None:
    packages = os.path.join(target_dir, "site-packages")
    _require_files(packages, _MLX_RUNTIME_FILES, "The MLX speech runtime is missing required files.")
    mlx_files = os.listdir(os.path.join(packages, "mlx"))
    if not any(name.startswith("core.") and name.endswith(".so") for name in mlx_files):
        raise ComponentError("The MLX speech runtime is missing its native extension.")


def _validate_windows_speech_runtime(component_id: str, target_dir: str) -> None:
    required = ["python.exe", "python312.dll", "python312.zip"]
    if component_id.startswith("asr-nvidia"):
        required.append("bin/nemo_speech_asr_c.dll")
    elif component_id == ComponentId.ASR_TRANSCRIBE:
        required.extend(["transcribe_cpp/__init__.py", "transcribe-native/transcribe.dll",
                         "transcribe-native/ggml-vulkan.dll"])
    elif component_id == "asr-qwen":
        required.extend(["qwen_asr/__init__.py", "torch/__init__.py"])
    else:
        required.append("moonshine_voice/__init__.py")
    _require_files(target_dir, required, _SPEECH_RUNTIME_INCOMPLETE)
    # Embedded Python searches only the verified component, never the
    # application's site-packages or PYTHONPATH.
    with open(os.path.join(target_dir, "python312._pth"), "w", encoding="utf-8") as output:
        output.write("python312.zip\n.\nimport site\n")


def _validate_gpu_payload(target_dir: str) -> None:
    linux = current_platform_tag() == PLATFORM_LINUX_X86_64
    library_dir = os.path.join(target_dir, "lib" if linux else "bin")
    required = _REQUIRED_GPU_SHARED_OBJECTS if linux else _REQUIRED_GPU_DLLS
    try:
        names = {name.casefold() for name in os.listdir(library_dir)}
    except OSError as exc:
        raise ComponentError("The GPU component has no library folder.") from exc

    missing = [name for name in required if name.casefold() not in names]
    if missing:
        raise ComponentError(
            "The GPU component is missing required libraries: "
            + ", ".join(missing)
        )


def _validate_meeting_agent_payload(target_dir: str) -> None:
    runtime_name = _node_runtime_name()
    runtime_path = os.path.join(target_dir, runtime_name)
    bundle_path = os.path.join(target_dir, _SIDECAR_BUNDLE_NAME)
    _check_meeting_agent_files(runtime_name, runtime_path, bundle_path)

    # Bounded structural probes — never start the sidecar or leak secrets.
    version = _run_node_probe(
        [runtime_path, "--version"], "Could not start the bundled Node runtime"
    )
    if version.returncode != 0:
        raise ComponentError("The bundled Node runtime failed --version.")
    reported = (version.stdout or "").strip()
    # node --version prints a single line like "v22.23.2". Require exact match
    # (allowing only surrounding whitespace) — substring checks would accept
    # v22.23.20 for a pin of 22.23.2.
    expected_version = f"v{MEETING_AGENT_NODE_VERSION}"
    if reported != expected_version:
        raise ComponentError(
            f"The bundled Node runtime reported {reported or 'an unexpected version'}."
        )
    checked = _run_node_probe(
        [runtime_path, "--check", bundle_path], "Could not validate the sidecar bundle"
    )
    if checked.returncode != 0:
        raise ComponentError("The sidecar bundle failed Node syntax validation.")


def _check_meeting_agent_files(runtime_name: str, runtime_path: str, bundle_path: str) -> None:
    missing = [
        name for name, path in (
            (runtime_name, runtime_path),
            (_SIDECAR_BUNDLE_NAME, bundle_path),
        )
        if not os.path.isfile(path)
    ]
    if missing:
        raise ComponentError(
            "The meeting agent is missing required files: " + ", ".join(missing)
        )
    if os.path.islink(runtime_path) or os.path.islink(bundle_path):
        raise ComponentError("The meeting agent payload must not contain symlinks.")
    if os.path.getsize(runtime_path) <= 0 or os.path.getsize(bundle_path) <= 0:
        raise ComponentError("The meeting agent payload contains an empty file.")
    if not sys.platform.startswith("win") and not os.access(runtime_path, os.X_OK):
        raise ComponentError("The meeting agent node runtime is not executable.")


def _run_node_probe(command: list, failure: str) -> subprocess.CompletedProcess:
    """Run one bounded Node check; failing to start it raises ``ComponentError("<failure>: <exc>")``."""
    try:
        return subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=_NODE_PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        raise ComponentError(f"{failure}: {exc}") from exc


def _replace_speech_runtime(source: str, destination: str, cancel: threading.Event) -> None:
    # Windows scanners held newly extracted runtime files for about six seconds
    # in installer validation. Retry the atomic swap without exposing a partial tree.
    def replace() -> None:
        if cancel.is_set():
            raise ComponentCanceled()
        os.replace(source, destination)

    retry_while_locked(
        destination,
        replace,
        timeout_s=15.0,
        poll_s=0.5,
        locked=lambda exc: isinstance(exc, PermissionError),
        wait=cancel.wait,
    )


def install_component(component_id: str, entry: dict, progress: ProgressCallback, cancel: threading.Event) -> None:
    if component_id != ComponentId.MEETING_AGENT_OPENCODE:
        return _install_component(component_id, entry, progress, cancel)
    from services.update.component_leases import component_mutation
    with component_mutation(component_id):
        _install_component(component_id, entry, progress, cancel)


def uninstall_component(component_id: str) -> None:
    if component_id != ComponentId.MEETING_AGENT_OPENCODE:
        return _uninstall_component(component_id)
    from services.update.component_leases import component_mutation
    with component_mutation(component_id):
        _uninstall_component(component_id)


def _install_component(
    component_id: str,
    entry: dict,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> None:
    """Download, verify, and atomically install a component.

    The tree is assembled in staging and swapped in with two atomic renames,
    so an interruption leaves either the previous install or the new one
    intact — never a half-written mixture.

    """
    archives = entry.get("archives") or []
    if not archives:
        raise ComponentError("The catalog entry lists no files to download.")

    incompatible = check_compatibility(entry)
    if incompatible:
        raise ComponentError(incompatible)

    os.makedirs(cache_dir(), exist_ok=True)
    os.makedirs(staging_dir(), exist_ok=True)

    progress(InstallPhase.RESOLVING, 0, 0)

    download_total = sum(int(a.get("size_bytes", 0)) for a in archives)
    install_bytes = int(entry.get("install_bytes", 0))
    _check_free_space(download_total + install_bytes)

    archive_paths = _download_archives(component_id, archives, download_total, progress, cancel)

    staging = os.path.join(staging_dir(), f"{component_id}.{os.getpid()}")
    _rmtree(staging)
    os.makedirs(staging, exist_ok=True)

    destination = component_dir(component_id)
    rollback = destination + ".old"
    try:
        for archive, archive_path in zip(archives, archive_paths):
            _extract_archive(archive, archive_path, staging, progress, cancel)

        _validate_component_payload(component_id, staging)
        if cancel.is_set():
            raise ComponentCanceled()

        progress(InstallPhase.FINALIZING, 0, 0)
        _write_install_markers(staging, entry)

        _rmtree(rollback)
        _swap_into_place(component_id, staging, destination, rollback, cancel)

        # Only drop the previous tree and cached archives once the new install
        # is committed in place.
        _rmtree(rollback)
        _discard_cached_archives(archive_paths)

        logger.info(f"Installed component '{component_id}' version {entry.get('version')}")
    except ComponentError:
        raise
    except OSError as exc:
        raise ComponentError(_describe_disk_error(exc)) from exc
    finally:
        if os.path.isdir(staging):
            _rmtree(staging)


def _download_archives(
    component_id: str,
    archives: list,
    download_total: int,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> list:
    """Fetch every archive not already cached; returns their cache paths in order."""
    # Speech runtimes and OpenCode re-check a cached archive before reusing it.
    recheck_cached = (
        component_id in RUNTIME_IDS or component_id == ComponentId.MEETING_AGENT_OPENCODE
    )
    archive_paths = []
    consumed = 0
    for archive in archives:
        target = os.path.join(cache_dir(), archive["name"])
        if recheck_cached and os.path.exists(target):
            _discard_mismatched_archive(target, archive)
        if not os.path.exists(target):
            _download_verified(
                archive["url"],
                archive["sha256"],
                int(archive.get("size_bytes", 0)),
                target,
                progress,
                cancel,
                offset_base=consumed,
                grand_total=download_total,
            )
        consumed += int(archive.get("size_bytes", 0))
        archive_paths.append(target)
    return archive_paths


def _discard_mismatched_archive(target: str, archive: Mapping) -> None:
    with open(target, "rb") as cached_archive:
        digest = hashlib.file_digest(cached_archive, "sha256").hexdigest()
    if digest != archive["sha256"] or os.path.getsize(target) != archive["size_bytes"]:
        os.unlink(target)


def _discard_cached_archives(archive_paths: list) -> None:
    for archive_path in archive_paths:
        try:
            os.unlink(archive_path)
        except OSError:
            pass


#: Where each native release archive type extracts to, inside the component.
_NATIVE_TAR_FOLDERS: Final[Mapping[str, str]] = MappingProxyType({
    "nemo-tar": "nemo-speech",
    "transcribe-tar": "transcribe-native",
})


def _extract_archive(
    archive: Mapping,
    archive_path: str,
    staging: str,
    progress: ProgressCallback,
    cancel: threading.Event,
) -> None:
    extract = archive.get("extract")
    if extract == "nvidia-wheel":
        _safe_extract_nvidia_wheel(
            archive_path, staging, progress, cancel
        )
    elif extract == "python-wheel":
        _safe_extract(archive_path, os.path.join(staging, "site-packages"), progress, cancel)
    elif extract == "node-exe":
        _safe_extract_node_exe(
            archive_path, staging, progress, cancel
        )
    elif extract == "node-tar":
        _safe_extract_node_tar(
            archive_path,
            staging,
            progress,
            cancel,
            member_name=str(archive.get("member") or ""),
        )
    elif extract in _NATIVE_TAR_FOLDERS:
        folder = _NATIVE_TAR_FOLDERS[extract]
        _safe_extract_native_tar(
            archive_path,
            staging,
            progress,
            cancel,
            root=str(archive.get("root") or folder),
            folder=folder,
        )
    else:
        _safe_extract(archive_path, staging, progress, cancel)


def _write_install_markers(staging: str, entry: dict) -> None:
    with open(os.path.join(staging, _MANIFEST_NAME), "w", encoding="utf-8") as out:
        json.dump(entry, out, indent=2)
    # Sentinel last: its presence is what makes the tree count as complete.
    with open(os.path.join(staging, _SENTINEL_NAME), "w", encoding="utf-8") as out:
        out.write(str(entry.get("version", "")))


def _move_component_tree(
    component_id: str, source: str, destination: str, cancel: threading.Event
) -> None:
    if component_id in RUNTIME_IDS:
        _replace_speech_runtime(source, destination, cancel)
    else:
        os.replace(source, destination)


def _swap_into_place(
    component_id: str,
    staging: str,
    destination: str,
    rollback: str,
    cancel: threading.Event,
) -> None:
    """Move the live tree to ``rollback`` and ``staging`` into its place."""
    moved_aside = False
    try:
        if os.path.isdir(destination):
            _move_component_tree(component_id, destination, rollback, cancel)
            moved_aside = True
        _move_component_tree(component_id, staging, destination, cancel)
    except (OSError, ComponentCanceled) as exc:
        # Second rename failed after the live tree was moved aside: restore
        # the previous install before surfacing the error.
        if moved_aside and os.path.isdir(rollback) and not os.path.isdir(destination):
            _restore_previous_install(component_id, rollback, destination)
        if isinstance(exc, ComponentCanceled):
            raise
        raise ComponentError(_describe_disk_error(exc)) from exc


def _restore_previous_install(component_id: str, rollback: str, destination: str) -> None:
    try:
        _move_component_tree(component_id, rollback, destination, threading.Event())
    except OSError:
        logger.exception(
            "Failed to restore previous %s install after swap error",
            component_id,
        )


def _uninstall_component(component_id: str) -> None:
    """Remove an installed component from disk.

    Raises:
        ComponentError: When rename/delete leaves the target or rollback behind.
    """
    target = component_dir(component_id)
    rollback = target + ".old"
    target_present = os.path.isdir(target)
    rollback_present = os.path.isdir(rollback)
    if not target_present and not rollback_present:
        return

    if target_present:
        # Rename first so the tree stops counting as installed even if deleting
        # the (very large) contents is slow or partially blocked by antivirus.
        if rollback_present:
            _rmtree(rollback)
        try:
            os.replace(target, rollback)
            rollback_present = True
            target_present = False
        except OSError as exc:
            _rmtree(target)
            target_present = os.path.isdir(target)
            rollback_present = os.path.isdir(rollback)
            if target_present or rollback_present:
                raise ComponentError(
                    f"Could not fully remove '{component_id}': {_describe_disk_error(exc)}"
                ) from exc
            logger.info(f"Removed component '{component_id}'")
            return

    if rollback_present or os.path.isdir(rollback):
        _rmtree(rollback)

    if os.path.isdir(target) or os.path.isdir(rollback):
        raise ComponentError(
            f"Could not fully remove '{component_id}'; leftover files remain."
        )
    logger.info(f"Removed component '{component_id}'")


def _check_free_space(required_bytes: int) -> None:
    shortfall = free_space_shortfall(components_root(), required_bytes)
    if shortfall:
        needed, free = shortfall
        raise ComponentError(
            f"Not enough disk space: {format_size_bytes(needed)} needed, "
            f"{format_size_bytes(free)} free on this drive."
        )


def _describe_disk_error(exc: OSError) -> str:
    """Translate a filesystem error into something a user can act on."""
    import errno

    if exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) == 112:
        return "The drive ran out of space while installing."
    if exc.errno == errno.EACCES or getattr(exc, "winerror", None) == 5:
        return (
            "A file could not be written, which usually means antivirus "
            "software blocked it. Try adding an exclusion for "
            f"{components_root()}."
        )
    return f"Installation failed: {exc}"


class ComponentCoordinator:
    """Owns the catalog and serializes installs.

    Thread-safe: installs run on a worker thread while dialogs run on the Qt
    main thread. ``begin_install``/``end_install`` are claim tokens matching
    :class:`services.hf_access.HuggingFaceAccessCoordinator`'s model, so a
    second request for a component already installing is refused rather than
    starting a duplicate download.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: Set[str] = set()
        self._cancel_flags: Dict[str, threading.Event] = {}

    def begin_install(
        self, component_id: str, *, cancel: Optional[threading.Event] = None,
    ) -> Optional[threading.Event]:
        """Claim an install and return its cancel event, or None if busy."""
        with self._lock:
            if component_id in self._active:
                logger.debug(f"Install for '{component_id}' already in flight")
                return None
            self._active.add(component_id)
            event = cancel if cancel is not None else threading.Event()
            self._cancel_flags[component_id] = event
            return event

    def end_install(self, component_id: str) -> None:
        with self._lock:
            self._active.discard(component_id)
            self._cancel_flags.pop(component_id, None)

    def is_installing(self, component_id: str) -> bool:
        with self._lock:
            return component_id in self._active

    def is_any_installing(self) -> bool:
        with self._lock:
            return bool(self._active)

    def cancel_install(self, component_id: str) -> None:
        with self._lock:
            event = self._cancel_flags.get(component_id)
        if event is not None:
            logger.info(f"Cancelling install of '{component_id}'")
            event.set()

    def cancel_all(self) -> None:
        """Cancel every in-flight install.

        Called before the executor is shut down: a running multi-gigabyte
        download would otherwise hold shutdown open for many minutes, because
        ``cancel_futures`` only cancels futures that have not started.
        """
        with self._lock:
            events = list(self._cancel_flags.values())
        for event in events:
            event.set()

    def fetch_catalog(self) -> Optional[Mapping]:
        """Return a read-only view of the built-in component catalog.

        :meth:`catalog_entry` returns a mutable copy of one entry; copying the
        whole catalog here instead cost Settings a deep copy per component.
        The catalog ships in the application and needs no network access: its
        entries pin immutable upstream URLs and SHA-256 digests.
        """
        return _BUILTIN_CATALOG

    def catalog_entry(self, component_id: str) -> Optional[dict]:
        catalog = self.fetch_catalog()
        if not catalog:
            return None
        return catalog_entry_for_platform(component_id, catalog=catalog)

    def describe(self, component_id: str) -> ComponentInfo:
        """Summarize a component's state for the UI.

        What is on disk decides whether a component counts as installed; the
        catalog only supplies the version and sizes to compare against. A
        component with no catalog entry is therefore still reported as installed
        rather than missing.
        """
        display_name, summary = _copy_for(component_id)
        entry = self.catalog_entry(component_id)
        available_version = entry.get("version") if entry else None
        download_bytes = (
            sum(int(a.get("size_bytes", 0)) for a in entry.get("archives", []))
            if entry else 0
        )

        bundled = bundled_component_dir(component_id)
        active_dir = active_component_dir(component_id)
        using_bundled = bundled is not None and active_dir == bundled
        installed_manifest = read_manifest(component_id)
        present = is_installed(component_id)

        if present and installed_manifest is None:
            return ComponentInfo(
                component_id=component_id,
                display_name=display_name,
                summary=summary,
                state=ComponentState.BROKEN,
                installed_version=None,
                available_version=available_version,
                download_bytes=download_bytes,
                install_bytes=int(entry.get("install_bytes", 0)) if entry else 0,
                reason="The component manifest is missing or invalid.",
            )

        if not present:
            if component_id == ComponentId.GPU_ACCEL and gpu_runtime_available():
                return ComponentInfo(
                    component_id=component_id,
                    display_name=display_name,
                    summary=summary,
                    state=ComponentState.EXTERNAL,
                    installed_version=None,
                    available_version=available_version,
                    download_bytes=download_bytes,
                    install_bytes=0,
                    reason=(
                        "CUDA libraries are already available from your "
                        "existing setup."
                    ),
                )

            # A directory without the sentinel is a partial install.
            state = (
                ComponentState.BROKEN
                if os.path.isdir(component_dir(component_id))
                else ComponentState.NOT_INSTALLED
            )
            reason = "The previous installation did not finish." if state == ComponentState.BROKEN else ""
            return ComponentInfo(
                component_id=component_id,
                display_name=display_name,
                summary=summary,
                state=state,
                installed_version=None,
                available_version=available_version,
                download_bytes=download_bytes,
                install_bytes=int(entry.get("install_bytes", 0)) if entry else 0,
                reason=reason,
            )

        installed_version = (installed_manifest or {}).get("version")
        incompatible = check_compatibility(installed_manifest or {})
        # The catalog is a release pin, so a version difference always means the
        # shipped payload really changed. (A previous guard suppressed this when
        # a remote catalog fetch had failed — which was always, so no install was
        # ever offered an update.)
        outdated = (
            available_version
            and installed_version
            and available_version != installed_version
        )

        from services.update.opencode_component import runnable as opencode_runnable
        if incompatible:
            state, reason = ComponentState.INCOMPATIBLE, incompatible
        elif (
            component_id == ComponentId.MEETING_AGENT_OPENCODE
            and not opencode_runnable(component_dir(component_id))
        ):
            state = ComponentState.BROKEN
            reason = "OpenCode files are missing or incompatible. Reinstall this component."
        elif outdated:
            # Say what the user gets, since an update is their choice: a slimmer
            # payload reclaims disk, and the row already shows the download size.
            reclaimed = (
                0
                if using_bundled
                else installed_size_bytes(component_id)
                - int((entry or {}).get("install_bytes", 0) or 0)
            )
            state = ComponentState.UPDATE_AVAILABLE
            reason = (
                f"Update frees {format_size_bytes(reclaimed)} of disk space."
                if reclaimed > 0
                else ""
            )
        elif using_bundled:
            state, reason = ComponentState.BUNDLED, ""
        else:
            state, reason = ComponentState.INSTALLED, ""

        return ComponentInfo(
            component_id=component_id,
            display_name=display_name,
            summary=summary,
            state=state,
            installed_version=installed_version,
            available_version=available_version,
            download_bytes=download_bytes,
            install_bytes=0 if using_bundled else installed_size_bytes(component_id),
            reason=reason,
        )

    def list_components(self) -> Tuple[ComponentInfo, ...]:
        """Describe every component installable on this platform.

        Empty on platforms with no component payload, so callers can hide the
        whole section rather than render an unusable row.
        """
        return tuple(self.describe(cid) for cid in available_component_ids())


component_coordinator = ComponentCoordinator()
