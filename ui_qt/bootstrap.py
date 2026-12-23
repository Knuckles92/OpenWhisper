"""Qt application bootstrap and startup flow."""

from __future__ import annotations

import faulthandler
import logging
import signal
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import config, data_root
from ui_qt.startup_profiler import StartupProfiler
from ui_qt.unhandled_errors import NOTICE as UNHANDLED_ERROR_NOTICE
from ui_qt.unhandled_errors import ErrorGuard

_CRASH_LOG_FILE = None
_QT_MESSAGE_HANDLER_INSTALLED = False


def log_cuda_preload_summary() -> None:
    """Report the Linux CUDA preload once logging is available.

    Startup preloads the NVIDIA wheel libraries before logging is configured,
    so it cannot report the outcome itself. This is the only signal that
    distinguishes "no CUDA wheels installed" from "wheels present but
    unloadable" when GPU transcription falls back to the CPU.
    """
    if sys.platform != "linux":
        return

    from services.update.component_runtime import PRELOADED_LIBRARIES
    from services.system.native_libraries import CUDA_PRELOADED_LIBRARIES as preloaded

    if preloaded:
        logging.info(
            "Preloaded %d CUDA library/libraries: %s",
            len(preloaded),
            ", ".join(sorted(preloaded)),
        )
    elif PRELOADED_LIBRARIES:
        logging.info(
            "Preloaded GPU Acceleration's CUDA libraries: %s",
            ", ".join(sorted(PRELOADED_LIBRARIES)),
        )
    else:
        logging.info(
            "No NVIDIA CUDA libraries preloaded — local transcription will "
            "use CPU (install GPU Acceleration from Downloads for GPU acceleration)"
        )


def setup_logging() -> None:
    """Setup application logging."""
    level = getattr(logging, config.LOG_LEVEL, logging.INFO)
    file_handler = RotatingFileHandler(
        config.LOG_FILE,
        maxBytes=config.LOG_MAX_BYTES,
        backupCount=config.LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handlers = [file_handler]
    # A windowed (--noconsole) build has no stdout, so StreamHandler would
    # raise on every log record it tried to write.
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler())

    logging.basicConfig(
        level=level,
        format=config.LOG_FORMAT,
        handlers=handlers,
        force=True,
    )
    # httpx and httpcore log every request's full URL at INFO, and URLs can
    # carry dictated words (link actions), tokens or webhook paths.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    from services.system.diagnostics import install_failure_capture

    install_failure_capture()
    _enable_crash_logging()
    _install_qt_message_handler()


def _enable_crash_logging() -> None:
    """Enable faulthandler crash logging for hard crashes."""
    global _CRASH_LOG_FILE

    try:
        crash_log_path = Path(config.LOG_FILE).with_suffix(".crash.log")
        _CRASH_LOG_FILE = open(crash_log_path, "a", buffering=1)
        faulthandler.enable(file=_CRASH_LOG_FILE, all_threads=True)

        for sig in (signal.SIGSEGV, signal.SIGABRT, signal.SIGFPE, signal.SIGILL):
            try:
                faulthandler.register(sig, file=_CRASH_LOG_FILE, all_threads=True)
            except (AttributeError, RuntimeError, ValueError):
                pass

        logging.info(f"Faulthandler enabled for crash diagnostics: {crash_log_path}")
    except Exception as exc:
        logging.warning(f"Failed to enable faulthandler: {exc}", exc_info=True)


def _qt_context_suffix(context) -> str:
    """Describe where a Qt message came from, or "" when Qt gave no location."""
    try:
        if context and (context.file or context.function or context.line):
            return f" ({context.file}:{context.line} {context.function})"
    except Exception:
        pass  # Location is optional decoration on a Qt message; never fail the log line.
    return ""


def _install_qt_message_handler() -> None:
    """Route Qt warnings/errors to the Python logger."""
    global _QT_MESSAGE_HANDLER_INSTALLED

    if _QT_MESSAGE_HANDLER_INSTALLED:
        return

    try:
        from PyQt6.QtCore import QtMsgType, qInstallMessageHandler
    except ImportError as exc:
        logging.warning(f"Failed to install Qt message handler: {exc}", exc_info=True)
        return

    log_methods = {
        QtMsgType.QtDebugMsg: "debug",
        QtMsgType.QtInfoMsg: "info",
        QtMsgType.QtWarningMsg: "warning",
        QtMsgType.QtCriticalMsg: "error",
        QtMsgType.QtFatalMsg: "critical",
    }

    def _qt_message_handler(msg_type, context, message) -> None:
        logger = logging.getLogger("qt")
        text = f"{message}{_qt_context_suffix(context)}"
        getattr(logger, log_methods.get(msg_type, "info"))(text)

    qInstallMessageHandler(_qt_message_handler)
    _QT_MESSAGE_HANDLER_INSTALLED = True
    logging.info("Qt message handler installed")


def get_early_runtime_components():
    """Load only the runtime classes needed for the first visual."""
    from ui_qt.app import QtApplication
    from ui_qt.loading_screen import LoadingScreen

    return QtApplication, LoadingScreen


def get_late_runtime_components():
    """Load heavier runtime classes after the loading screen is visible."""
    from services.application_controller import ApplicationController
    from ui_qt.ui_controller import UIController

    return UIController, ApplicationController


def process_qt_events() -> None:
    """Flush pending Qt events during startup."""
    from PyQt6.QtCore import QCoreApplication

    QCoreApplication.processEvents()


def qt_thread_callback(target):
    """A callable any thread may call that runs ``target`` on the Qt thread.

    Call it from the Qt thread. A later launch's show request arrives on the
    ui-instance accept thread, which has no Qt event loop: a
    ``QTimer.singleShot`` started there never fires, so the window never
    came forward. A signal emitted there is queued to the Qt thread instead.
    """
    from PyQt6.QtCore import QObject, pyqtSignal

    class _Bridge(QObject):
        requested = pyqtSignal()

    bridge = _Bridge()
    bridge.requested.connect(lambda: target())

    def call() -> None:
        bridge.requested.emit()

    call.bridge = bridge  # keeps the QObject alive as long as the callback
    return call


def create_deferred_local_whisper_backend():
    """Construct the local Whisper backend without loading the model.

    The main window is shown first; ``notify_main_ui_ready`` loads the model
    on a worker when Local Whisper is the selected backend.
    """
    from transcriber import LocalWhisperBackend

    return LocalWhisperBackend(load=False)


def run_with_ui_pulse(fn):
    """Run ``fn`` on a worker thread while keeping the splash animation alive.

    Startup previously blocked the UI thread on model load, so QTimer-driven
    painting never ran. This spins a nested event loop on the main thread until
    the worker finishes, which lets the loading-screen glow timer fire.

    Args:
        fn: Zero-arg callable. Must not touch Qt widgets/objects.

    Returns:
        The return value of ``fn``.

    Raises:
        Exception: Re-raises whatever ``fn`` raised on the worker thread.
    """
    import threading

    from PyQt6.QtCore import QEventLoop, QTimer
    from PyQt6.QtWidgets import QApplication

    if QApplication.instance() is None:
        return fn()

    box = {"done": False, "result": None, "error": None}

    def worker() -> None:
        try:
            box["result"] = fn()
        except Exception as exc:  # noqa: BLE001 - re-raised on main thread
            box["error"] = exc
        finally:
            box["done"] = True

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    while not box["done"]:
        loop = QEventLoop()
        QTimer.singleShot(33, loop.quit)
        loop.exec()

    thread.join(timeout=1.0)

    if box["error"] is not None:
        raise box["error"]
    return box["result"]


def main(*, on_qt_app_ready=None, on_main_window_shown=None) -> int:
    """Main application entry point."""
    profiler = StartupProfiler()
    profiler.mark("main_entered")
    summary_logged = False

    setup_logging()
    profiler.mark("logging_ready")

    from services.system.ui_instance import acquire_ui_instance, release_ui_instance

    instance = acquire_ui_instance(data_root())
    if instance is None:
        return 0

    loading_screen = None
    ui_controller = None
    app_controller = None
    error_guard = ErrorGuard()
    error_guard.install()
    try:
        logging.info("=" * 60)
        logging.info("Starting OpenWhisper")
        logging.info("=" * 60)

        _log_hf_hub_offline()
        log_cuda_preload_summary()

        profiler.mark("early_imports_started")
        QtApplication, LoadingScreen = get_early_runtime_components()
        profiler.mark("early_imports_finished")

        qt_app = QtApplication()
        profiler.mark("qt_app_created")
        if on_qt_app_ready is not None:
            on_qt_app_ready(qt_app)

        loading_screen = LoadingScreen()
        profiler.mark("loading_screen_constructed")
        loading_screen.show()
        profiler.mark("loading_screen_shown")

        loading_screen.update_status("Initializing components...")
        loading_screen.update_progress("Preparing startup...")
        loading_screen.repaint()
        process_qt_events()
        profiler.mark("first_visual_flushed")

        loading_screen.update_status("Loading application...")
        loading_screen.update_progress("Loading runtime components...")
        process_qt_events()

        profiler.mark("late_imports_started")
        UIController, ApplicationController = run_with_ui_pulse(
            get_late_runtime_components
        )
        profiler.mark("late_imports_finished")

        loading_screen.update_status("Creating interface...")
        loading_screen.update_progress("Setting up windows...")
        process_qt_events()

        # Before the main window shows the engine an existing install uses.
        from services.system.guided_setup import initialize as initialize_guided_setup
        from services.settings import keep_separate_meeting_speech, keep_unchosen_engine

        initialize_guided_setup()
        keep_unchosen_engine()
        keep_separate_meeting_speech()
        ui_controller = UIController()
        profiler.mark("ui_controller_created")

        loading_screen.update_status("Initializing audio system...")
        loading_screen.update_progress("Starting services...")
        process_qt_events()

        local_backend = create_deferred_local_whisper_backend()
        app_controller = ApplicationController(
            ui_controller, local_backend=local_backend
        )
        profiler.mark("application_controller_created")

        loading_screen.destroy()
        loading_screen = None

        ui_controller.show_main_window()
        instance.attach_activate(
            qt_thread_callback(ui_controller.main_window.restore_from_tray)
        )
        profiler.mark("main_window_shown")
        error_guard.on_slot_error(qt_thread_callback(
            lambda: ui_controller.set_ambient_status(UNHANDLED_ERROR_NOTICE)
        ))
        from services.storage.credentials import (
            UNRESPONSIVE_KEYRING_STATUS,
            keyring_did_not_respond,
        )

        if keyring_did_not_respond():
            logging.warning(UNRESPONSIVE_KEYRING_STATUS)
            ui_controller.set_ambient_status(UNRESPONSIVE_KEYRING_STATUS)
        from services.system.diagnostics import record_metrics

        record_metrics(startup_to_window_s=profiler.events[-1][1])

        from services.update.app_update_apply import (
            parse_health_token,
            write_health_acknowledgement,
        )

        health_token = parse_health_token()
        if not health_token:
            ui_controller.show_apply_error_if_any()
        else:
            ui_controller.main_window.setEnabled(False)

        # Whisper load, HF consent, meeting recovery, and streaming setup
        # run after the window is visible — never on the splash path.
        app_controller.setup_backup()
        app_controller.notify_main_ui_ready()
        if not health_token:
            ui_controller.offer_guided_setup()
            ui_controller.build_settings_when_idle()
        if on_main_window_shown is not None:
            on_main_window_shown()
        from services.agent_mcp.runtime import runtime as mcp_runtime
        from services.settings import settings_manager

        mcp_runtime.configure_controls(
            on_change=ui_controller.agent_data_changed.emit,
            meeting_renamer=app_controller.meeting_runtime.retitle_saved_meeting,
            client_history=app_controller.remote_engine.history,
        )
        mcp_runtime.restore(settings_manager)
        if health_token:
            _schedule_update_acknowledgement(
                qt_app,
                ui_controller,
                app_controller,
                health_token,
                write_health_acknowledgement,
                error_guard,
            )

        profiler.log_summary()
        summary_logged = True
        logging.info("Application initialization complete")
        logging.info("Starting event loop")
        return qt_app.run(ui_controller.main_window)
    except Exception:
        if not summary_logged:
            profiler.log_summary()
            summary_logged = True
        logging.exception("Application startup failed")
        raise
    finally:
        release_ui_instance()
        _shut_down(loading_screen, ui_controller, app_controller)
        error_guard.restore()


def _log_hf_hub_offline() -> None:
    # Model loads are cache-first (local_files_only) regardless of settings;
    # an external HF_HUB_OFFLINE=1 additionally hard-disables downloads.
    from services.settings import is_hf_hub_offline_env_set

    if is_hf_hub_offline_env_set():
        logging.info(
            "HF_HUB_OFFLINE set in environment — Hugging Face downloads disabled"
        )


def _schedule_update_acknowledgement(
    qt_app, ui_controller, app_controller, health_token, write_health_acknowledgement,
    error_guard,
) -> None:
    """Confirm a just-applied update once startup has settled, or exit with 1."""
    from PyQt6.QtCore import QTimer

    # A visible window is not enough: let the real event loop process
    # deferred runtime setup before making the helper discard rollback.
    def acknowledge_update():
        if app_controller.update_readiness_error:
            logging.error("Update readiness failed: %s", app_controller.update_readiness_error)
            qt_app.app.exit(1)
            return
        # Without the guard this error would have ended the new version, and
        # the updater would have put the old one back. It still should.
        if error_guard.slot_errors:
            logging.error("Update readiness failed: an unhandled error during startup")
            qt_app.app.exit(1)
            return
        if write_health_acknowledgement(health_token):
            ui_controller.main_window.setEnabled(True)
        else:
            logging.error("Could not acknowledge the update transaction")
            qt_app.app.exit(1)

    QTimer.singleShot(1500, acknowledge_update)


def _shut_down(loading_screen, ui_controller, app_controller) -> None:
    """Release whatever startup created, whether or not the event loop ran."""
    from services.agent_mcp.runtime import runtime as mcp_runtime

    mcp_runtime.stop(wait=True)
    try:
        if loading_screen is not None:
            loading_screen.destroy()
    except Exception:
        logging.exception("Failed to cleanup loading screen")

    try:
        if app_controller is not None:
            app_controller.cleanup()
        elif ui_controller is not None:
            ui_controller.cleanup()
    except Exception:
        logging.exception("Failed to cleanup controllers")

    logging.info("=" * 60)
    logging.info("Application shutdown complete")
    logging.info("=" * 60)
