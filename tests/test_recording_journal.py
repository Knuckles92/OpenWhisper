"""Failure injection for durable capture; no microphone or personal data."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock
import wave

import numpy as np
import pytest

from config import config
from services.audio.recording_journal import RecordingJournal, recover_recordings, recovery_directory
from services.audio.recorder import AudioRecorder


def test_active_journal_is_skipped_and_recovery_is_idempotent(tmp_path):
    output = str(tmp_path / 'recorded.wav')
    saved = str(tmp_path / 'recordings')
    journal = RecordingJournal(output, 16000, 1, 2, lambda message: None)
    pcm = np.arange(4096, dtype=np.int16).tobytes()
    journal.append(pcm)
    assert journal.finish()
    assert recover_recordings(output, saved) == []
    assert journal.close()
    recovered = recover_recordings(output, saved)
    assert len(recovered) == 1
    with wave.open(recovered[0]) as handle:
        assert handle.readframes(4096) == pcm
    assert recover_recordings(output, saved) == []


def test_recovery_after_process_is_killed(tmp_path):
    output = str(tmp_path / 'capture.wav')
    code = '''
import sys, time
from services.audio.recording_journal import RecordingJournal
j = RecordingJournal(sys.argv[1], 16000, 1, 2, print)
j.append(b'\\x10\\x00' * 16000)
j._queue.join()
print('ready', flush=True)
time.sleep(60)
'''
    child = subprocess.Popen([sys.executable, '-u', '-c', code, output],
                             cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        # read readiness with a deadline, so a child import failure cannot hang CI
        ready = threading.Event()
        lines = []
        def read():
            lines.append(child.stdout.readline())
            ready.set()
        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        assert ready.wait(10) and lines == ['ready\n']
        child.kill()
        child.wait(timeout=5)
        # Windows releases a killed process's file locks some time after it
        # exits; until then its journal still reads as a live session and is
        # skipped, as it should be. Recovery is made to be retried.
        deadline = time.monotonic() + 10
        recovered = recover_recordings(output, str(tmp_path / 'saved'))
        while not recovered and time.monotonic() < deadline:
            time.sleep(0.05)
            recovered = recover_recordings(output, str(tmp_path / 'saved'))
        assert len(recovered) == 1
        with wave.open(recovered[0]) as audio:
            assert audio.getnframes() == 16000
            assert audio.readframes(16000) == b'\x10\x00' * 16000
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)


def test_incomplete_retained_wav_is_rebuilt_before_journal_is_removed(tmp_path):
    from services.audio.recording_journal import _recovered_wav_path, _session_format

    output = str(tmp_path / "capture.wav")
    saved = str(tmp_path / "recordings")
    journal = RecordingJournal(output, 16000, 1, 2, lambda msg: None)
    pcm = np.arange(4096, dtype=np.int16).tobytes()
    journal.append(pcm)
    assert journal.close()
    meta, _ = _session_format(journal.directory)
    target = _recovered_wav_path(meta, saved, journal.directory)
    target.write_bytes(b"RIFF")
    assert recover_recordings(output, saved) == [str(target)]
    with wave.open(str(target), "rb") as wav:
        assert wav.readframes(4096) == pcm


def test_disk_full_stops_recording_and_reports_once(tmp_path, monkeypatch):
    monkeypatch.setattr('services.audio.recorder.sd.InputStream', MagicMock())
    recorder = AudioRecorder(output_file=str(tmp_path / 'capture.wav'))
    errors = []
    failed = threading.Event()
    recorder.error_callback = lambda message: (errors.append(message), failed.set())
    assert recorder.start_recording()
    journal = recorder._audio_spool
    original = journal._file
    class FullDisk:
        def write(self, payload):
            raise OSError(28, 'No space left on device')
        def close(self):
            original.close()
    journal._file = FullDisk()
    try:
        recorder._audio_callback(np.ones((1024, 1), dtype=np.int16), 1024, None, None)
        assert failed.wait(2)
        assert recorder.wait_for_stop_completion(2)
        assert not recorder.is_recording
        assert len(errors) == 1 and 'saved' in errors[0]
        assert recorder.last_capture_error
    finally:
        recorder.cleanup()


def test_slow_disk_never_blocks_enqueue_and_overflow_is_reported(tmp_path):
    errors = []
    journal = RecordingJournal(str(tmp_path / 'capture.wav'), 16000, 1, 2,
                               errors.append, queue_blocks=2)
    original = journal._file
    entered, release = threading.Event(), threading.Event()
    class SlowDisk:
        def write(self, payload):
            entered.set()
            assert release.wait(3)
            return original.write(payload)
        def fileno(self):
            return original.fileno()
        def close(self):
            original.close()
    journal._file = SlowDisk()
    try:
        assert journal.append(b'\0\0' * 1024)
        assert entered.wait(1)
        assert journal.append(b'\0\0' * 1024)
        assert journal.append(b'\0\0' * 1024)
        start = time.monotonic()
        assert not journal.append(b'\0\0' * 1024)
        assert time.monotonic() - start < 0.1
        assert journal.dropped_frames == 1024
        release.set()
        assert journal.finish()
        assert len(errors) == 1
    finally:
        release.set()
        journal.close()


def test_finish_wakes_a_writer_waiting_for_the_next_block(tmp_path, monkeypatch):
    # A poll far longer than the wait below: only finish()'s wake can end it.
    monkeypatch.setattr('services.audio.recording_journal.POLL_SECONDS', 30.0)
    journal = RecordingJournal(str(tmp_path / 'capture.wav'), 16000, 1, 2, lambda message: None)
    pcm = b'\x12\x00' * 1024
    try:
        assert journal.append(pcm)
        journal._queue.join()
        assert journal.finish(timeout=2)
        assert journal.written_bytes == len(pcm)
    finally:
        journal.close()


def test_finish_writes_every_block_queued_before_it(tmp_path, monkeypatch):
    monkeypatch.setattr('services.audio.recording_journal.POLL_SECONDS', 30.0)
    output = str(tmp_path / 'capture.wav')
    journal = RecordingJournal(output, 16000, 1, 2, lambda message: None)
    blocks = [bytes([index]) * 2048 for index in range(40)]
    for block in blocks:
        assert journal.append(block)
    assert journal.finish(timeout=2)
    assert journal.close()
    recovered = recover_recordings(output, str(tmp_path / 'saved'))
    with wave.open(recovered[0]) as audio:
        assert audio.readframes(audio.getnframes()) == b''.join(blocks)


def test_explicit_cancel_removes_journal(tmp_path):
    output = str(tmp_path / 'capture.wav')
    journal = RecordingJournal(output, 16000, 1, 2, lambda message: None)
    journal.append(b'\0\0' * 2048)
    assert journal.close(discard=True)
    assert list(recovery_directory(output).iterdir()) == []


def test_device_disconnect_without_another_microphone_is_reported_without_a_stop_press(tmp_path, monkeypatch):
    stream = MagicMock()
    stream.active = True
    monkeypatch.setattr('services.audio.recorder.sd.InputStream', lambda **kwargs: stream)
    # The only microphone: nothing to switch to (tests/test_personalize_s7_recorder.py
    # covers the switch).
    monkeypatch.setattr('services.audio.recorder.audio_devices.ranked_candidates', lambda *args, **kwargs: [])
    monkeypatch.setattr('services.audio.recorder.audio_devices.default_input', lambda *args, **kwargs: None)
    recorder = AudioRecorder(output_file=str(tmp_path / 'capture.wav'))
    error = threading.Event()
    recorder.error_callback = lambda message: error.set()
    try:
        assert recorder.start_recording()
        stream.active = False
        assert error.wait(2)
        assert recorder.wait_for_stop_completion(2)
        assert not recorder.is_recording
    finally:
        recorder.cleanup()


def test_start_keeps_previous_output_until_new_recording_is_saved(tmp_path, monkeypatch):
    output = tmp_path / 'capture.wav'
    output.write_bytes(b'previous unsaved audio')
    monkeypatch.setattr('services.audio.recorder.sd.InputStream', MagicMock())
    recorder = AudioRecorder(output_file=str(output))
    try:
        assert recorder.start_recording()
        assert output.read_bytes() == b'previous unsaved audio'
    finally:
        recorder.cleanup()


def test_partial_write_keeps_recoverable_prefix(tmp_path):
    output = str(tmp_path / 'capture.wav')
    journal = RecordingJournal(output, 16000, 1, 2, lambda message: None)
    original = journal._file
    class ShortWrite:
        def write(self, data):
            return original.write(data[:4])
        def close(self):
            original.close()
    journal._file = ShortWrite()
    journal.append(b'\x12\x00' * 8)
    assert journal.finish()
    assert journal.written_bytes == 4
    assert journal.close()
    recovered = recover_recordings(output, str(tmp_path / 'saved'))
    assert len(recovered) == 1
    with wave.open(recovered[0]) as audio:
        assert audio.readframes(100) == b'\x12\x00' * 2


def test_canceled_timed_out_writer_removes_audio_when_it_unblocks(tmp_path):
    output = str(tmp_path / 'capture.wav')
    journal = RecordingJournal(output, 16000, 1, 2, lambda message: None)
    original = journal._file
    entered, release = threading.Event(), threading.Event()
    class SlowDisk:
        def write(self, data):
            entered.set()
            assert release.wait(3)
            return original.write(data)
        def close(self):
            original.close()
    journal._file = SlowDisk()
    finish = journal.finish
    journal.finish = lambda: finish(timeout=0.01)
    try:
        journal.append(b'\x12\x00' * 8)
        assert entered.wait(1)
        assert not journal.close(discard=True)
        assert (journal.directory / 'discarded').exists()
        release.set()
        journal._thread.join(2)
        assert not journal.directory.exists()
        assert recover_recordings(output, str(tmp_path / 'saved')) == []
    finally:
        release.set()
        journal._thread.join(3)


def test_recovery_never_restores_canceled_session(tmp_path):
    output = str(tmp_path / 'capture.wav')
    journal = RecordingJournal(output, 16000, 1, 2, lambda message: None)
    journal.append(b'\x12\x00' * 8)
    assert journal.close()
    (journal.directory / 'discarded').touch()
    assert recover_recordings(output, str(tmp_path / 'saved')) == []
    assert not journal.directory.exists()


def test_old_writer_error_cannot_stop_next_recording(tmp_path, monkeypatch):
    monkeypatch.setattr('services.audio.recorder.sd.InputStream', MagicMock())
    recorder = AudioRecorder(output_file=str(tmp_path / 'capture.wav'))
    try:
        assert recorder.start_recording()
        old_error = recorder._audio_spool._on_error
        recorder.cancel_recording()
        assert recorder.wait_for_stop_completion(2)
        assert recorder.start_recording()
        old_error('a previous disk write finally failed')
        assert recorder.last_capture_error is None
        assert recorder.is_recording
    finally:
        recorder.cleanup()


def test_cancel_returns_while_cancellation_checkpoint_is_stalled(tmp_path, monkeypatch):
    monkeypatch.setattr('services.audio.recorder.sd.InputStream', MagicMock())
    recorder = AudioRecorder(output_file=str(tmp_path / 'capture.wav'))
    entered, release = threading.Event(), threading.Event()
    try:
        assert recorder.start_recording()
        journal = recorder._audio_spool
        # Stall disposal itself: even a canceled journal's marker fsync can
        # block on slow storage. Qt's cancel handler must not wait on it.
        stall = 3.0
        close = journal.close
        def slow_close(**kwargs):
            entered.set()
            assert release.wait(stall)
            return close(**kwargs)
        monkeypatch.setattr(journal, 'close', slow_close)
        started = time.monotonic()
        recorder.cancel_recording()
        # Back well before the stall ends. Not a fixed fraction of a second:
        # a loaded CI runner took 0.9 s just to get here.
        assert time.monotonic() - started < stall / 2
        assert entered.wait(1)
        assert recorder.capture_canceled
        assert not recorder.has_recording_data()
    finally:
        release.set()
        recorder.cleanup()
    assert not journal.directory.exists()


@pytest.mark.parametrize('quiet_tail', [False, True])
def test_stop_wait_allows_final_storage_checkpoint(tmp_path, monkeypatch, quiet_tail):
    monkeypatch.setattr('services.audio.recorder.sd.InputStream', MagicMock())
    monkeypatch.setattr(config, 'POST_ROLL_MS', 50)
    monkeypatch.setattr(config, 'POST_ROLL_FINALIZE_GRACE_MS', 50)
    recorder = AudioRecorder(output_file=str(tmp_path / 'capture.wav'))
    entered, release = threading.Event(), threading.Event()
    try:
        assert recorder.start_recording()
        journal = recorder._audio_spool
        audio = np.arange(1024, dtype=np.int16).reshape(-1, 1)
        recorder._audio_callback(audio, len(audio), None, None)
        journal._queue.join()
        journal_fd = journal._file.fileno()
        fsync = os.fsync

        def slow_checkpoint(fd):
            if fd == journal_fd and journal._stop.is_set():
                entered.set()
                assert release.wait(3)
            return fsync(fd)

        monkeypatch.setattr('services.audio.recording_journal.os.fsync', slow_checkpoint)
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                assert recorder.stop_recording()
                if quiet_tail:
                    recorder._end_post_roll('quiet')
                pending = executor.submit(recorder.wait_for_stop_completion)
                assert entered.wait(1)
                # Storage is still within its own deadline after the capture
                # deadline has elapsed; it must not turn valid audio into failure.
                time.sleep(0.15)
                assert not pending.done()
                assert not recorder.wait_for_stop_completion(timeout=0.01)
                release.set()
                assert pending.result(timeout=1)
            finally:
                release.set()
        assert recorder.last_capture_error is None
        assert not recorder.is_recording
        assert recorder.save_recording()
        with wave.open(recorder.output_file) as saved:
            assert saved.readframes(len(audio)) == audio.tobytes()
    finally:
        release.set()
        recorder.cleanup()
