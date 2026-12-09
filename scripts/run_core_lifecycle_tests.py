"""Run the cross-platform core lifecycle regression suite for source CI legs.

Keeping the test list in one module avoids drift between the Windows and macOS
``Core lifecycle`` CI jobs and lets unit tests verify that every listed file
exists.
"""

from __future__ import annotations

import argparse
import subprocess
import sys

CORE_LIFECYCLE_TESTS: tuple[str, ...] = (
    "tests/test_recorder.py",
    "tests/test_recorder_postroll.py",
    "tests/test_recording_journal.py",
    "tests/test_isolated_cancellation.py",
    "tests/test_recording_isolation.py",
    "tests/test_audio_processor.py",
    "tests/test_cancel_after_stop.py",
    "tests/test_batch_upload.py",
    "tests/test_streaming_transcriber.py",
    "tests/test_preview_lazy_tail.py",
    "tests/test_history_scalability.py",
    "tests/test_recording_retention.py",
    "tests/test_database.py",
    "tests/test_release_health.py",
    "tests/test_diagnostics.py",
    "tests/test_main_entrypoint.py",
    "tests/test_controller_thread_hops.py",
    "tests/test_application_controller.py",
    "tests/test_incremental_dictation.py",
    "tests/test_paste_latency.py",
    "tests/test_backup.py",
    "tests/test_backup_startup.py",
    "tests/test_backup_manager.py",
    "tests/test_backup_record_sync.py",
    "tests/test_settings_backup.py",
    "tests/test_meeting_recovery.py",
    "tests/test_meeting_capture_health.py",
    "tests/test_meeting_recovery_ui.py",
    "tests/test_meeting_spool.py",
    "tests/test_meeting_asr.py",
    "tests/test_meeting_remote.py",
    "tests/test_meeting_delivery_cursor.py",
    "tests/test_remote_host_admission.py",
    "tests/test_remote_engine.py",
    "tests/test_client_history.py",
    "tests/test_walkthrough_document.py",
    "tests/test_walkthrough_library.py",
    "tests/test_walkthrough_library_ui.py",
    "tests/test_walkthrough_sections.py",
    "tests/test_walkthrough_session.py",
    "tests/test_walkthrough_storage.py",
    "tests/test_walkthrough_write_up.py",
    "tests/test_walkthrough_runtime.py",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print selected test files and exit without running pytest",
    )
    parser.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Arguments forwarded to pytest (prefix with --)",
    )
    args = parser.parse_args(argv)

    pytest_args = list(args.pytest_args)
    if pytest_args and pytest_args[0] == "--":
        pytest_args = pytest_args[1:]

    if args.dry_run:
        for path in CORE_LIFECYCLE_TESTS:
            print(path)
        return 0

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", *pytest_args, *CORE_LIFECYCLE_TESTS],
        check=False,
    )
    return int(completed.returncode)


if __name__ == "__main__":
    raise SystemExit(main())
