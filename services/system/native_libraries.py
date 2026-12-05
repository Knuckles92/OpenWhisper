"""Make pip-wheel CUDA and Qt's ICU loadable before CTranslate2 and Qt load.

``main`` runs each step at its point in startup; benchmarks that must measure
the app's GPU path run the CUDA steps the same way, without starting the app.
Importing this module changes nothing. The steps run before logging is
configured, so none of them logs, and none raises: missing or broken libraries
must degrade to CPU transcription, never prevent startup.
"""

import os
import site
import sys
from pathlib import Path

# ``os.add_dll_directory`` unregisters a path when its returned handle is
# closed. Keep the handles alive for the process lifetime; relying on garbage
# collection here makes CUDA availability depend on timing.
_CUDA_DLL_DIRECTORY_HANDLES = []

# Same reasoning for Linux: a ``ctypes.CDLL`` object owns its ``dlopen`` handle
# and closes it when collected, which would unload libraries CTranslate2 is
# about to request by SONAME.
_CUDA_LIBRARY_HANDLES = []

# Names of the libraries preloaded on Linux, for ``ui_qt.bootstrap`` to log once
# logging is configured. Preloading runs before that, so it cannot log itself.
CUDA_PRELOADED_LIBRARIES: list = []

_QT_ICU_DLL_HANDLES = []


def register_cuda_dll_directories() -> None:
    if sys.platform != "win32":
        return

    if getattr(sys, "frozen", False):
        executable_root = Path(sys.executable).resolve().parent
        search_roots = [
            Path(getattr(sys, "_MEIPASS", executable_root)),
            executable_root,
            executable_root / "_internal",
        ]
    else:
        search_roots = [Path(site_dir) for site_dir in site.getsitepackages()]
        user_site = site.getusersitepackages()
        if user_site:
            search_roots.append(Path(user_site))

    nvidia_subdirs = ("cublas", "cuda_runtime", "cuda_nvrtc")
    bin_dirs = []
    for root in dict.fromkeys(search_roots):
        nvidia_root = root / "nvidia"
        if not nvidia_root.is_dir():
            continue
        for subdir in nvidia_subdirs:
            bin_dir = nvidia_root / subdir / "bin"
            if bin_dir.is_dir():
                try:
                    handle = os.add_dll_directory(str(bin_dir))
                except OSError:
                    continue
                _CUDA_DLL_DIRECTORY_HANDLES.append(handle)
                bin_dirs.append(str(bin_dir))

    if bin_dirs:
        from services.system.process_env import prepend_for_app

        prepend_for_app("PATH", bin_dirs)


def preload_cuda_libraries() -> None:
    """Preload NVIDIA pip-wheel CUDA libraries for CTranslate2 on Linux.

    Linux has no mutable equivalent of the Windows DLL search path:
    ``LD_LIBRARY_PATH`` is read by ``ld.so`` at process start, so setting it
    from inside a running process has no effect. CTranslate2 ``dlopen``s
    ``libcublas.so.12`` by bare SONAME, and glibc satisfies such a request from
    already-loaded objects first — so loading the wheel's copy from its absolute
    path with ``RTLD_GLOBAL`` here makes that later lookup resolve without any
    environment variable. PyTorch bootstraps its own NVIDIA wheels the same way.
    """
    if sys.platform != "linux":
        return

    import ctypes

    try:
        search_roots = [Path(site_dir) for site_dir in site.getsitepackages()]
        user_site = site.getusersitepackages()
        if user_site:
            search_roots.append(Path(user_site))
    except Exception:
        return

    for root in dict.fromkeys(search_roots):
        nvidia_root = root / "nvidia"
        if not nvidia_root.is_dir():
            continue
        # Load order does not matter: each wheel's libraries resolve their
        # siblings through their own RPATH, so anything that cannot load on its
        # own is not a library CTranslate2 would have found either.
        for library in sorted(nvidia_root.glob("*/lib/*.so.*")):
            try:
                handle = ctypes.CDLL(str(library), mode=ctypes.RTLD_GLOBAL)
            except OSError:
                continue
            _CUDA_LIBRARY_HANDLES.append(handle)
            CUDA_PRELOADED_LIBRARIES.append(library.name)


def register_qt_icu_directories() -> None:
    """Make Qt able to resolve ``icuuc.dll`` before ``PyQt6`` is imported.

    Qt 6.11's ``Qt6Core.dll`` imports ``icuuc.dll``, but the PyQt6 6.11
    wheel does not ship ICU. Windows 10+ provides the libraries in
    System32; a frozen onedir also keeps copies next to ``Qt6Core.dll``
    when the installer build can collect them. Either path must be on
    the Python 3.8+ DLL search list or a clean launch dies in the
    Windows loader before Python starts.
    """
    if sys.platform != "win32":
        return

    roots = []
    if getattr(sys, "frozen", False):
        executable_root = Path(sys.executable).resolve().parent
        meipass = Path(getattr(sys, "_MEIPASS", executable_root))
        roots.extend((
            meipass / "PyQt6" / "Qt6" / "bin",
            executable_root / "_internal" / "PyQt6" / "Qt6" / "bin",
        ))
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    roots.append(Path(system_root) / "System32")

    existing = os.environ.get("PATH", "")
    path_parts = existing.split(os.pathsep)
    prepend = []
    for root in roots:
        if not root.is_dir():
            continue
        path = str(root)
        try:
            _QT_ICU_DLL_HANDLES.append(os.add_dll_directory(path))
        except OSError:
            continue
        if path not in path_parts and path not in prepend:
            prepend.append(path)
    if prepend:
        from services.system.process_env import prepend_for_app

        prepend_for_app("PATH", prepend)
