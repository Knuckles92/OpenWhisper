"""
Tests for the Meeting Mode spool: gap-fill (>120ms), quiet/hard cuts, and the
``SpoolWriter`` timeline (drift, overlap trimming, pause, atomic sequence).
"""
import os
import threading
import wave

import numpy as np
import pytest

from meeting.capture.spool import (
    DEFAULT_MAX_SEC,
    DEFAULT_TARGET_SEC,
    GAP_TOLERANCE_S,
    QUIET_WINDOW_S,
    TARGET_RATE,
    SpoolWriter,
    find_cut_point,
    gap_fill_frames,
)
from meeting.clock import MeetingClock
from meeting.interfaces import CaptureBlock

class TestGapFill:
    def test_no_fill_when_expected_is_none(self):
        fill = gap_fill_frames(None, 1.0)
        assert fill.size == 0
        assert fill.dtype == np.int16

    def test_no_fill_within_tolerance(self):
        # Gaps at or below 120ms are absorbed as timing jitter.
        assert gap_fill_frames(0.0, GAP_TOLERANCE_S).size == 0
        assert gap_fill_frames(0.0, 0.10, sample_rate=TARGET_RATE).size == 0
        assert gap_fill_frames(2.5, 2.5 + 0.05).size == 0

    def test_fills_gap_above_120ms(self):
        expected = 5.0
        actual = 5.0 + 0.25  # 250ms > 120ms
        fill = gap_fill_frames(expected, actual, sample_rate=TARGET_RATE)
        assert fill.dtype == np.int16
        assert np.all(fill == 0)
        assert fill.size == int(round(0.25 * TARGET_RATE))

    def test_gap_just_over_tolerance(self):
        # Use a clearly-over gap to avoid float edge at exactly 0.12
        gap_s = 0.121
        fill = gap_fill_frames(0.0, gap_s)
        assert fill.size == int(round(gap_s * TARGET_RATE))
        assert fill.size > 0

class TestFindCutPoint:
    def _quiet_buffer(self, duration_s, quiet_from_s=None, loud_amp=5000):
        """Synthetic int16 buffer: loud then optional quiet tail."""
        n = int(duration_s * TARGET_RATE)
        buf = np.full(n, loud_amp, dtype=np.int16)
        if quiet_from_s is not None:
            q0 = int(quiet_from_s * TARGET_RATE)
            buf[q0:] = 0
        return buf

    def test_no_cut_before_target(self):
        buf = self._quiet_buffer(4.9, quiet_from_s=3.0)
        assert find_cut_point(
            buf, TARGET_RATE,
            target_sec=DEFAULT_TARGET_SEC,
            max_sec=DEFAULT_MAX_SEC,
        ) is None

    def test_quiet_cut_after_target_at_400ms(self):
        # Loud just past the live target, then silence: cut at quiet-window end.
        quiet_from_s = DEFAULT_TARGET_SEC + 0.1
        buf = self._quiet_buffer(7.0, quiet_from_s=quiet_from_s)
        cut = find_cut_point(
            buf, TARGET_RATE,
            target_sec=DEFAULT_TARGET_SEC,
            max_sec=DEFAULT_MAX_SEC,
        )
        assert cut is not None
        # Cut lands at start_of_quiet + quiet_window
        expected = int(quiet_from_s * TARGET_RATE) + int(
            QUIET_WINDOW_S * TARGET_RATE
        )
        assert abs(cut - expected) <= int(0.05 * TARGET_RATE) + 1
        assert cut / TARGET_RATE >= (
            DEFAULT_TARGET_SEC + QUIET_WINDOW_S - 0.15
        )

    def test_hard_cut_at_max_without_quiet(self):
        buf = self._quiet_buffer(DEFAULT_MAX_SEC + 1.0)  # all loud
        cut = find_cut_point(
            buf, TARGET_RATE,
            target_sec=DEFAULT_TARGET_SEC,
            max_sec=DEFAULT_MAX_SEC,
        )
        assert cut == int(DEFAULT_MAX_SEC * TARGET_RATE)

    def test_no_hard_cut_until_max(self):
        # Between target and max with no quiet: wait for more audio
        buf = self._quiet_buffer((DEFAULT_TARGET_SEC + DEFAULT_MAX_SEC) / 2.0)
        assert find_cut_point(
            buf, TARGET_RATE,
            target_sec=DEFAULT_TARGET_SEC,
            max_sec=DEFAULT_MAX_SEC,
        ) is None

    def test_native_rate_cut_matches_16k_cut(self):
        # The writer scans at the device's native rate; the policy must not
        # shift when the same audio is presented at 44.1 kHz.
        quiet_from_s = DEFAULT_TARGET_SEC + 0.1
        n = int(7.0 * 44100)
        buf = np.full(n, 5000, dtype=np.int16)
        buf[int(quiet_from_s * 44100):] = 0
        cut = find_cut_point(
            buf, 44100,
            target_sec=DEFAULT_TARGET_SEC,
            max_sec=DEFAULT_MAX_SEC,
        )
        assert cut is not None
        assert abs(cut / 44100 - (quiet_from_s + QUIET_WINDOW_S)) <= 0.06

# SpoolWriter

class FakeRepo:
    """Dict-backed stand-in for ``MeetingRepository.register_chunk``."""

    def __init__(self, fail_times=0):
        self.chunks = {}
        self.events = []          # ordered ("register"|"on_chunk", chunk_id)
        self.fail_times = fail_times
        self._next_id = 1

    def register_chunk(self, **fields):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("database is locked")
        chunk_id = self._next_id
        self._next_id += 1
        self.chunks[chunk_id] = dict(fields)
        self.events.append(("register", chunk_id, fields["asr_status"]))
        return chunk_id

class Collector:
    """``on_chunk`` sink that shares the repository's event log."""

    def __init__(self, repo):
        self.repo = repo
        self.chunks = []

    def __call__(self, chunk):
        self.chunks.append(chunk)
        self.repo.events.append(("on_chunk", chunk.chunk_id, chunk.start_s))

BLOCK = 1024

def _make_writer(tmp_path, repo, collector, clock, **kwargs):
    """SpoolWriter with a queue big enough that a test never drops blocks."""
    return SpoolWriter(
        "m_test", "mic", str(tmp_path), clock, repo, on_chunk=collector,
        queue_size=100000, **kwargs
    )

def _signal(duration_s, rate, quiet_every_s=None, quiet_len_s=0.6, amp=6000):
    """Loud int16 tone-ish signal with periodic silent stretches."""
    n = int(duration_s * rate)
    t = np.arange(n, dtype=np.float64)
    sig = (amp * np.sin(2 * np.pi * 440.0 * t / rate)).astype(np.int16)
    if quiet_every_s:
        step = int(quiet_every_s * rate)
        span = int(quiet_len_s * rate)
        for start in range(step, n, step):
            sig[start:start + span] = 0
    return sig

def _feed_stream(writer, signal, rate, t0, start_index=0, stall_s=0.0,
                 burst_blocks=0):
    """Feed ``signal`` in 1024-frame blocks with real-time timestamps.

    Args:
        writer: The ``SpoolWriter`` under test.
        signal: 1-D int16 samples to deliver.
        rate: Native sample rate of ``signal``.
        t0: Monotonic instant the stream's first sample was captured at.
        start_index: Sample offset within the meeting the stream resumes at.
        stall_s: Real-time stall inserted before ``burst_blocks`` blocks,
            which are then all stamped at the stall's end (how ``soundcard``
            behaves: it buffers instead of dropping and stamps at delivery).
        burst_blocks: Number of blocks delivered in that burst.

    Returns:
        The sample index just past the last block fed.
    """
    idx = 0
    burst_at = None
    if burst_blocks:
        burst_at = int(stall_s * rate)  # burst covers the stalled span
    while idx + BLOCK <= signal.size:
        block = signal[idx:idx + BLOCK]
        abs_index = start_index + idx
        if burst_at is not None and abs_index >= burst_at:
            # Everything in the burst is stamped at the same delivery instant.
            t_mono = t0 + burst_at / float(rate)
            burst_blocks -= 1
            if burst_blocks <= 0:
                burst_at = None
        else:
            t_mono = t0 + abs_index / float(rate)
        writer.feed(CaptureBlock(channel="mic", frames=block,
                                 sample_rate=rate, t_mono=t_mono))
        idx += BLOCK
    return idx

def _start_clock():
    """A started ``MeetingClock`` plus the monotonic instant it started at."""
    import time
    clock = MeetingClock()
    clock.start()
    return clock, time.monotonic()

def _wait_until(predicate, timeout_s=30.0):
    """Wait for the writer thread, which works behind ``feed()``."""
    import time
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, "the writer thread never got there"
        time.sleep(0.005)

def _track_converted_seconds(monkeypatch):
    """Seconds of audio handed to each ``resample_to_16k`` call from here on."""
    import meeting.capture.spool as spool_mod

    converted_s = []
    resample = spool_mod.resample_to_16k

    def tracking(frames, src_rate):
        converted_s.append(np.asarray(frames).size / float(src_rate))
        return resample(frames, src_rate)

    monkeypatch.setattr(spool_mod, "resample_to_16k", tracking)
    return converted_s


def test_queue_overflow_marks_audio_incomplete_and_keeps_accepted_blocks(tmp_path):
    repo = FakeRepo()
    collector = Collector(repo)
    clock, t0 = _start_clock()
    writer = SpoolWriter(
        "m_test", "mic", str(tmp_path), clock, repo, on_chunk=collector,
        queue_size=1,
    )
    entered, release = threading.Event(), threading.Event()
    real_process = writer._process_block

    def slow_process(*args):
        entered.set()
        assert release.wait(3)
        real_process(*args)

    writer._process_block = slow_process
    block = CaptureBlock("mic", np.full(1600, 2000, np.int16), 16000, t0)
    writer.feed(block)
    assert entered.wait(3)
    writer.feed(block)
    writer.feed(block)
    assert writer._dropped_blocks == 1
    assert "dropped" in writer.health_error
    release.set()
    writer.flush()
    assert (tmp_path / "mic_session.wav").exists()


def test_chunk_write_failure_marks_audio_incomplete(tmp_path, monkeypatch):
    repo = FakeRepo()
    collector = Collector(repo)
    clock, _t0 = _start_clock()
    writer = _make_writer(tmp_path, repo, collector, clock)
    real_replace = os.replace

    def fail_chunk_replace(source, destination):
        if str(destination).endswith("_00000.wav"):
            raise OSError("disk full")
        return real_replace(source, destination)

    monkeypatch.setattr("meeting.capture.spool.os.replace", fail_chunk_replace)
    try:
        assert writer._emit_chunk(np.full(16000, 2000, np.int16), 0.0, 16000) is None
        assert "could not be written" in writer.health_error
        assert collector.chunks == []
    finally:
        writer.flush()

class TestSpoolWriterTimeline:
    def test_no_drift_over_60s_at_44100(self, tmp_path):
        """Chunk offsets must track real time, not resampled sample counts.

        Per-block ``round(n * 16000 / 44100)`` emits 372 samples where
        371.5193 is exact, so the old implementation ran ~0.9 ms/s fast:
        +54 ms after a minute, +4.7 s after an hour. Both assertions below
        fail against it.
        """
        rate = 44100
        duration = 60.0
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        signal = _signal(duration, rate, quiet_every_s=7.0)
        fed = _feed_stream(writer, signal, rate, t0)
        writer.flush()

        chunks = collector.chunks
        assert len(chunks) >= 3, "expected several quiet-point cuts in 60s"
        # Stream starts at meeting time zero.
        assert chunks[0].start_s == pytest.approx(0.0, abs=0.02)
        # Consecutive chunks are contiguous.
        for prev, nxt in zip(chunks, chunks[1:]):
            assert nxt.start_s == pytest.approx(
                prev.start_s + prev.duration_s, abs=0.005
            )
        # And the whole timeline matches the real elapsed audio.
        fed_s = fed / float(rate)
        end_s = chunks[-1].start_s + chunks[-1].duration_s
        assert end_s == pytest.approx(fed_s, abs=0.02)

    def test_negative_gap_does_not_shift_the_channel(self, tmp_path):
        """A stall + burst must not push the channel permanently forward."""
        rate = 48000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        # 5s clean, then a 0.4s stall whose buffered audio is delivered as a
        # burst of 20 same-timestamp blocks, then 25s clean.
        signal = _signal(30.0, rate, quiet_every_s=7.0)
        stall_s = 5.0
        _feed_stream(writer, signal, rate, t0, stall_s=stall_s, burst_blocks=20)
        writer.flush()

        chunks = collector.chunks
        assert chunks, "expected at least one chunk"
        end_s = chunks[-1].start_s + chunks[-1].duration_s
        fed_s = (signal.size // BLOCK) * BLOCK / float(rate)
        # Without overlap trimming the burst adds ~0.43s that never comes
        # back; the tolerance here is one GAP_TOLERANCE_S of slack.
        assert end_s == pytest.approx(fed_s, abs=GAP_TOLERANCE_S + 0.03)

    def test_positive_gap_is_zero_filled(self, tmp_path):
        """A >120ms silence is filled so the timeline stays aligned."""
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        chunk_a = _signal(1.0, rate)
        chunk_b = _signal(1.0, rate)
        _feed_stream(writer, chunk_a, rate, t0)
        # Resume 0.5s later than the stream ended: a real dropout.
        resume_index = int(1.5 * rate)
        _feed_stream(writer, chunk_b, rate, t0, start_index=resume_index)
        writer.flush()

        assert len(collector.chunks) == 1
        chunk = collector.chunks[0]
        assert chunk.start_s == pytest.approx(0.0, abs=0.02)
        with wave.open(chunk.file_path, "rb") as wav:
            data = np.frombuffer(wav.readframes(wav.getnframes()),
                                 dtype=np.int16)
        # 1s audio + 0.5s fill + 1s audio (block-quantized).
        assert chunk.duration_s == pytest.approx(2.5, abs=0.08)
        assert data.size == int(round(chunk.duration_s * TARGET_RATE))
        mid = data[int(1.05 * rate):int(1.45 * rate)]
        assert np.all(mid == 0), "the dropout must be silence, not stretched audio"
        assert np.abs(data[int(1.6 * rate):int(2.4 * rate)]).max() > 1000

    def test_blocks_fed_while_paused_are_dropped(self, tmp_path):
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        clock.pause()
        _feed_stream(writer, _signal(3.0, rate), rate, t0)
        writer.flush()

        assert collector.chunks == []
        assert repo.chunks == {}
        assert os.listdir(tmp_path) == []

class TestSpoolWriterContract:
    def test_registered_pending_before_on_chunk(self, tmp_path):
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        _feed_stream(writer, _signal(2.0, rate), rate, t0)
        writer.flush()

        assert len(collector.chunks) == 1
        chunk = collector.chunks[0]
        kinds = [event[0] for event in repo.events]
        assert kinds == ["register", "on_chunk"]
        assert repo.events[0][2] == "pending"
        assert repo.chunks[chunk.chunk_id]["sample_rate"] == TARGET_RATE
        assert repo.chunks[chunk.chunk_id]["seq"] == 0
        # Atomic write: the temp file never survives.
        assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []
        assert [
            f for f in os.listdir(tmp_path) if f.endswith(".recovery.json")
        ] == []
        assert os.path.basename(chunk.file_path) == "mic_00000.wav"
        with wave.open(chunk.file_path, "rb") as wav:
            assert wav.getframerate() == TARGET_RATE
            assert wav.getnchannels() == 1
            assert wav.getsampwidth() == 2

    def test_short_remainder_is_kept(self, tmp_path):
        # 0.5s of final speech must survive the flush (MIN_FLUSH_S = 0.25).
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        _feed_stream(writer, _signal(0.5, rate), rate, t0)
        result = writer.flush()

        assert result is not None
        assert len(collector.chunks) == 1
        assert collector.chunks[0].duration_s == pytest.approx(0.46, abs=0.05)

    def test_flush_is_idempotent(self, tmp_path):
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        _feed_stream(writer, _signal(1.0, rate), rate, t0)
        first = writer.flush()
        second = writer.flush()

        assert first is second
        assert len(collector.chunks) == 1
        # Feeding after flush is harmless.
        writer.feed(CaptureBlock(channel="mic", frames=_signal(0.1, rate),
                                 sample_rate=rate, t_mono=t0 + 5.0))
        assert len(collector.chunks) == 1

    def test_registration_failure_orphans_the_wav(self, tmp_path):
        from meeting.capture.spool import (
            chunk_recovery_meta_path,
            load_chunk_recovery_meta,
        )

        rate = 16000
        repo = FakeRepo(fail_times=2)  # both the attempt and its retry fail
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        _feed_stream(writer, _signal(1.0, rate), rate, t0)
        writer.flush()

        assert collector.chunks == []
        names = os.listdir(tmp_path)
        assert "mic_00000.wav.orphan" in names
        sidecar = chunk_recovery_meta_path(
            str(tmp_path / "mic_00000.wav.orphan")
        )
        assert os.path.isfile(sidecar)
        meta = load_chunk_recovery_meta(str(tmp_path / "mic_00000.wav.orphan"))
        assert meta is not None
        assert meta["meeting_id"] == "m_test"
        assert meta["channel"] == "mic"
        assert meta["seq"] == 0
        assert collector.chunks == []
        session_names = {
            name for name in names
            if name.startswith("mic_session") or name.endswith(".16k.pcm")
        }
        assert session_names, names

class TestSessionWav:
    def test_flush_writes_16k_session_wav(self, tmp_path):
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)
        _feed_stream(writer, _signal(2.0, rate), rate, t0)
        writer.flush()

        wav_path = os.path.join(tmp_path, "mic_session.wav")
        meta_path = os.path.join(tmp_path, "mic_session.json")
        assert os.path.isfile(wav_path)
        assert os.path.isfile(meta_path)
        with wave.open(wav_path, "rb") as wav:
            assert wav.getframerate() == TARGET_RATE
            assert wav.getnchannels() == 1
            nframes = wav.getnframes()
        assert nframes == pytest.approx(int(2.0 * TARGET_RATE), abs=BLOCK)

    def test_session_too_long_for_a_wav_keeps_its_audio(self, tmp_path, monkeypatch):
        """A WAV header cannot describe more than 37.3 h at 16 kHz. Past that
        the end of the meeting must fail at once and leave the audio alone,
        not copy gigabytes and then fail to pack the header."""
        from meeting.capture import spool

        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)
        fed = _signal(2.0, rate)
        _feed_stream(writer, fed, rate, t0)
        monkeypatch.setattr(spool, "WAV_MAX_DATA_BYTES", 1000)
        writer.flush()

        assert "session audio could not be written" in writer.health_error
        kept = np.fromfile(tmp_path / "mic_session.16k.pcm", dtype="<i2")
        usable = (fed.size // BLOCK) * BLOCK
        assert np.array_equal(kept, fed[:usable])
        assert not (tmp_path / "mic_session.wav").exists()
        assert not (tmp_path / "mic_session.wav.tmp").exists()

    def test_pause_does_not_create_session_files(self, tmp_path):
        rate = 16000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)
        clock.pause()
        _feed_stream(writer, _signal(3.0, rate), rate, t0)
        writer.flush()
        assert os.listdir(tmp_path) == []

    def test_native_rate_session_matches_timeline(self, tmp_path):
        rate = 44100
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)
        _feed_stream(writer, _signal(3.0, rate), rate, t0)
        writer.flush()
        wav_path = os.path.join(tmp_path, "mic_session.wav")
        with wave.open(wav_path, "rb") as wav:
            duration = wav.getnframes() / float(wav.getframerate())
        fed_s = (int(3.0 * rate) // BLOCK) * BLOCK / float(rate)
        assert duration == pytest.approx(fed_s, abs=0.05)

    def test_chunk_concat_fallback(self, tmp_path):
        from meeting.capture.spool import concat_channel_chunks_to_wav

        rate = TARGET_RATE
        chunk_a = tmp_path / "loopback_00000.wav"
        chunk_b = tmp_path / "loopback_00001.wav"
        for path, samples in (
            (chunk_a, _signal(0.5, rate)),
            (chunk_b, _signal(0.5, rate)),
        ):
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(rate)
                wav.writeframes(samples.tobytes())
        out = tmp_path / "loopback_session.wav"
        origin = concat_channel_chunks_to_wav(
            [
                {
                    "channel": "loopback", "seq": 0, "file_path": str(chunk_a),
                    "start_s": 0.0, "duration_s": 0.5,
                },
                {
                    "channel": "loopback", "seq": 1, "file_path": str(chunk_b),
                    "start_s": 0.5, "duration_s": 0.5,
                },
            ],
            "loopback",
            str(out),
        )
        assert origin == pytest.approx(0.0)
        with wave.open(str(out), "rb") as wav:
            assert wav.getnframes() == pytest.approx(rate, abs=2)




class TestRateChangeAndLargeGaps:
    def test_rate_change_preserves_session_origin_and_gap(self, tmp_path):
        from meeting.capture.spool import load_session_meta

        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        first = _signal(0.5, 44100)
        _feed_stream(writer, first, 44100, t0)
        first_dur = (first.size // BLOCK) * BLOCK / 44100.0

        second = _signal(0.5, 48000)
        idx = 0
        resume_t0 = t0 + first_dur + 1.0
        while idx + BLOCK <= second.size:
            block = second[idx:idx + BLOCK]
            writer.feed(
                CaptureBlock(
                    channel="mic",
                    frames=block,
                    sample_rate=48000,
                    t_mono=resume_t0 + idx / 48000.0,
                )
            )
            idx += BLOCK
        writer.flush()

        wav_path = os.path.join(tmp_path, "mic_session.wav")
        meta_path = os.path.join(tmp_path, "mic_session.json")
        assert os.path.isfile(wav_path)
        meta = load_session_meta(meta_path)
        assert meta is not None
        assert meta["origin_s"] == pytest.approx(0.0, abs=0.05)
        with wave.open(wav_path, "rb") as wav:
            duration = wav.getnframes() / float(wav.getframerate())
        assert duration == pytest.approx(2.0, abs=0.25)
        # Live chunks may span the silence gap inside one remainder; the durable
        # session timeline is the alignment contract for offline ASR.
        assert collector.chunks, "expected at least one live chunk"
        end = max(c.start_s + c.duration_s for c in collector.chunks)
        assert end == pytest.approx(first_dur + 1.0 + 0.5, abs=0.35)

    def test_large_gap_fill_uses_bounded_allocations(self, tmp_path, monkeypatch):
        """Gap silence must be written in bounded chunks, not one giant array."""
        import meeting.capture.spool as spool_mod

        allocs = []
        real_zeros = np.zeros

        def tracking_zeros(shape, dtype=float, *args, **kwargs):
            out = real_zeros(shape, dtype=dtype, *args, **kwargs)
            dt = kwargs.get("dtype", dtype)
            if dt is np.int16 or str(dt).endswith("int16"):
                try:
                    size = int(shape) if isinstance(shape, (int, np.integer)) else int(np.prod(shape))
                except Exception:
                    size = int(getattr(out, "size", 0))
                allocs.append(size)
            return out

        monkeypatch.setattr(spool_mod.np, "zeros", tracking_zeros)

        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(
            tmp_path, repo, collector, clock, target_sec=1.0, max_sec=2.0
        )

        rate = 16000
        first = _signal(0.25, rate)
        _feed_stream(writer, first, rate, t0)
        first_dur = (first.size // BLOCK) * BLOCK / float(rate)

        # 30s gap is large enough to catch a full-interval allocation regression
        # without writing multi-hour fixtures to disk.
        gap_s = 30.0
        second = _signal(0.25, rate)
        idx = 0
        resume_t0 = t0 + first_dur + gap_s
        while idx + BLOCK <= second.size:
            block = second[idx:idx + BLOCK]
            writer.feed(
                CaptureBlock(
                    channel="mic",
                    frames=block,
                    sample_rate=rate,
                    t_mono=resume_t0 + idx / float(rate),
                )
            )
            idx += BLOCK
        writer.flush()

        silence_allocs = [n for n in allocs if n >= rate // 2]
        assert silence_allocs, allocs
        assert max(silence_allocs) <= int(rate * spool_mod.GAP_FILL_CHUNK_S) + 1
        # Full-interval allocation would be ~30 * rate samples in one shot.
        assert max(silence_allocs) < int(gap_s * rate) // 2

    def test_long_gap_skips_silent_live_chunks_and_preserves_session_timeline(
        self, tmp_path
    ):
        """A multi-minute gap must not emit dozens of silent live WAV chunks."""
        from meeting.capture.spool import load_session_meta

        rate = 48000
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(
            tmp_path, repo, collector, clock, target_sec=5.0, max_sec=20.0
        )

        first = _signal(1.0, rate)
        _feed_stream(writer, first, rate, t0)
        first_dur = (first.size // BLOCK) * BLOCK / float(rate)

        gap_s = 120.0
        second = _signal(1.0, rate)
        resume_t0 = t0 + first_dur + gap_s
        idx = 0
        while idx + BLOCK <= second.size:
            writer.feed(
                CaptureBlock(
                    channel="mic",
                    frames=second[idx:idx + BLOCK],
                    sample_rate=rate,
                    t_mono=resume_t0 + idx / float(rate),
                )
            )
            idx += BLOCK
        writer.flush()

        assert writer.health_error is None
        assert writer._dropped_blocks == 0
        # Only the pre-gap and post-gap speech chunks are emitted, not ~22
        # pure-silence chunks across the 120s gap.
        assert len(collector.chunks) == 2
        assert collector.chunks[0].start_s == pytest.approx(0.0, abs=0.05)
        assert collector.chunks[1].start_s == pytest.approx(
            first_dur + gap_s, abs=0.15
        )

        wav_path = os.path.join(tmp_path, "mic_session.wav")
        with wave.open(wav_path, "rb") as wav:
            frames = np.frombuffer(
                wav.readframes(wav.getnframes()), dtype=np.int16
            )
        assert frames.size / float(TARGET_RATE) == pytest.approx(
            first_dur + gap_s + first_dur, abs=0.001
        )
        # The gap spans three whole conversion windows that are written as
        # 16 kHz silence without being resampled; the audio after them must
        # still sit where its chunk says it starts.
        meta = load_session_meta(os.path.join(tmp_path, "mic_session.json"))
        expected_at = (
            collector.chunks[1].start_s - meta["origin_s"]
        ) * TARGET_RATE
        # Search from half a second early: the resampler rings for a few
        # samples at each window edge, and one edge is a second before this.
        search_from = int(expected_at) - TARGET_RATE // 2
        resumed_at = search_from + int(
            np.flatnonzero(np.abs(frames[search_from:]) > 1000)[0]
        )
        assert resumed_at == pytest.approx(expected_at, abs=3)

    def test_session_audio_is_converted_as_it_is_recorded(
        self, tmp_path, monkeypatch
    ):
        """Ending a long meeting converts one window, not the whole recording."""
        import meeting.capture.spool as spool_mod

        converted_s = _track_converted_seconds(monkeypatch)
        rate = 48000
        window_n = int(spool_mod.SESSION_RESAMPLE_WINDOW_S * rate)
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        signal = _signal(100.0, rate, quiet_every_s=7.0)
        fed = _feed_stream(writer, signal, rate, t0)

        prefix = tmp_path / "mic_session.16k.pcm"
        three_windows = 3 * 30 * TARGET_RATE * 2
        _wait_until(
            lambda: prefix.is_file() and prefix.stat().st_size == three_windows
        )
        before_end = sum(converted_s)
        writer.flush()

        assert writer.health_error is None
        assert sum(converted_s) - before_end <= (
            spool_mod.SESSION_RESAMPLE_WINDOW_S + DEFAULT_MAX_SEC
        )
        # Window by window gives the same samples as one pass at the end did.
        expected = np.concatenate([
            spool_mod.resample_to_16k(
                signal[start:min(start + window_n, fed)], rate
            )
            for start in range(0, fed, window_n)
        ])
        with wave.open(os.path.join(tmp_path, "mic_session.wav"), "rb") as wav:
            frames = np.frombuffer(
                wav.readframes(wav.getnframes()), dtype=np.int16
            )
        assert np.array_equal(frames, expected)
        assert not list(tmp_path.glob("*.pcm"))

    def test_rate_change_converts_only_the_open_window(
        self, tmp_path, monkeypatch
    ):
        """A device switch late in a long meeting must not convert all of it."""
        import meeting.capture.spool as spool_mod

        converted_s = _track_converted_seconds(monkeypatch)
        repo = FakeRepo()
        collector = Collector(repo)
        clock, t0 = _start_clock()
        writer = _make_writer(tmp_path, repo, collector, clock)

        first = _signal(100.0, 44100, quiet_every_s=7.0)
        fed = _feed_stream(writer, first, 44100, t0)
        first_dur = fed / 44100.0
        prefix = tmp_path / "mic_session.16k.pcm"
        three_windows = 3 * 30 * TARGET_RATE * 2
        _wait_until(
            lambda: prefix.is_file() and prefix.stat().st_size == three_windows
        )
        before_change = sum(converted_s)

        second = _signal(1.0, 48000)
        idx = 0
        while idx + BLOCK <= second.size:
            writer.feed(
                CaptureBlock(
                    channel="mic",
                    frames=second[idx:idx + BLOCK],
                    sample_rate=48000,
                    t_mono=t0 + first_dur + idx / 48000.0,
                )
            )
            idx += BLOCK
        # The prefix grows past three windows once the old-rate audio that
        # was still open has been converted.
        _wait_until(lambda: prefix.stat().st_size > three_windows)
        assert sum(converted_s) - before_change <= (
            spool_mod.SESSION_RESAMPLE_WINDOW_S + DEFAULT_MAX_SEC
        )
        writer.flush()

        assert writer.health_error is None
        with wave.open(os.path.join(tmp_path, "mic_session.wav"), "rb") as wav:
            duration = wav.getnframes() / float(wav.getframerate())
        assert duration == pytest.approx(first_dur + idx / 48000.0, abs=0.001)
        assert not list(tmp_path.glob("*.pcm"))

    def test_resample_to_16k_skips_fft_for_all_zero_audio(self, monkeypatch):
        import meeting.capture.spool as spool_mod

        monkeypatch.setattr(
            spool_mod,
            "fft_resample",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("fft_resample should not run on pure silence")
            ),
        )
        out = spool_mod.resample_to_16k(np.zeros(48000, dtype=np.int16), 48000)
        assert out.dtype == np.int16
        assert out.size == 16000
        assert not np.any(out)
