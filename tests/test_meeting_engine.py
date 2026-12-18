"""
Tests for MeetingEngine orchestration: intelligence health reporting, the
scheduler health signal, consent-revocation teardown, end-failure unwinding,
and mid-meeting diarizer degradation.

Every subsystem the engine imports lazily (capture, ASR, diarizer, web server,
agent core, scheduler) is replaced with an in-process fake, so nothing here
touches an audio device, a Whisper model, a socket, or the network.
"""
import json
import os
import sys
import threading
import time
import types

import numpy as np
import pytest

from meeting.agent.base import create_agent_core as real_agent_core_factory
from meeting.agent.scheduler import CheckpointScheduler as RealCheckpointScheduler
from meeting.interfaces import AgentResult, SpooledChunk, TranscriptSegment

# Load the real diarize package before the ``fakes`` fixture shadows its
# clustering module: importing ``meeting.diarize.*`` afterwards would run the
# package ``__init__`` against the fake and fail, but only when this file runs
# on its own.
import meeting.diarize.cloud_pass  # noqa: F401,E402

# Fakes

class FakeSource:
    """Capture source that reports itself active without opening a device."""

    def __init__(self, channel, index=0, samplerate=16000, channels=1):
        self.channel = channel
        self.device_id = index
        self.started = False
        self.stopped = False
        self.callback = None

    def start(self, callback):
        self.callback = callback
        self.started = True

    def is_active(self):
        return self.started and not self.stopped

    def stop(self):
        self.stopped = True

class FakeSpool:
    """Spool writer that swallows blocks and never produces chunks."""

    def __init__(self, meeting_id, channel, spool_dir, clock, repository,
                 on_chunk=None, initial_seq=0):
        self.channel = channel
        self.on_chunk = on_chunk
        self.flushes = 0

    def feed(self, block):
        pass

    def flush(self):
        self.flushes += 1
        return None

class FakeAsr:
    """ASR engine stand-in; records lifecycle calls."""

    instances = []

    def __init__(self, model, meeting_id, repository, language=None,
                 term_rules=None, *, defer_load=False,
                 on_backlog_status=None, on_chunk_failure=None):
        self.model = model
        self.meeting_id = meeting_id
        self.language = language
        self.term_rules = term_rules
        self.repository = repository
        self.on_backlog_status = on_backlog_status
        self.on_chunk_failure = on_chunk_failure
        self.is_available = True
        self.on_segments = None
        self.chunks = []
        self._queued_ids = set()
        self.drains = 0
        self.stops = 0
        self.requeues = 0
        self.offline_passes = 0
        self.offline_segments = []
        FakeAsr.instances.append(self)

    def load_backend(self):
        return self.is_available

    def start(self, on_segments):
        self.on_segments = on_segments

    def enqueue(self, chunk):
        if chunk.chunk_id in self._queued_ids:
            return True
        self._queued_ids.add(chunk.chunk_id)
        self.chunks.append(chunk)
        return True

    def drain(self, timeout_s):
        self.drains += 1
        return True

    def transcribe_offline_session(self, spool_dir, chunks=None, progress_cb=None):
        self.offline_passes += 1
        return list(self.offline_segments)

    def stop(self):
        self.stops += 1

    def requeue_pending(self, *, rows=None):
        self.requeues += 1
        if rows is None:
            rows = self.repository.get_pending_chunks(self.meeting_id)
        rows = sorted(rows, key=lambda row: (
            float(row.get("start_s") or 0), int(row.get("seq") or 0),
            str(row.get("channel") or ""), int(row["id"]),
        ))
        for row in rows:
            self.enqueue(SpooledChunk(
                chunk_id=row["id"], meeting_id=row["meeting_id"],
                channel=row["channel"], seq=row["seq"], file_path=row["file_path"],
                start_s=row["start_s"], duration_s=row["duration_s"], sample_rate=row["sample_rate"],
            ))

class FakeServer:
    """Web server stand-in that records broadcasts instead of sending them."""

    instances = []

    def __init__(self, engine, repository, bind="localhost", port=0):
        self.engine = engine
        self.host_url = "http://127.0.0.1:9999/h/token"
        self.guest_url = "http://127.0.0.1:9999/g/token"
        self.messages = []
        self.stopped = False
        FakeServer.instances.append(self)

    def start(self):
        return self.host_url

    def broadcast(self, message):
        self.messages.append(dict(message))

    def stop(self):
        self.stopped = True

class FakeDiarizer:
    """Diarizer whose availability and assignments the test drives."""

    def __init__(self):
        self.available = True
        self.next_participant = None
        self.assigned = []
        self.pins = []
        self.relabel_cb = None
        self.availability_probes = 0

    def is_available(self):
        self.availability_probes += 1
        return self.available

    def assign(self, segment, audio, sample_rate):
        self.assigned.append(segment.segment_id)
        return self.next_participant

    def set_relabel_callback(self, cb):
        self.relabel_cb = cb

    def pin(self, segment_id, participant_id):
        self.pins.append((segment_id, participant_id))

class FakeAgentCore:
    """Agent core stand-in with a settable health verdict."""

    def __init__(self, healthy=True):
        self.healthy = healthy
        self.config = None
        self.cancels = 0
        self.shutdowns = 0

    def initialize(self, cfg, tools):
        self.config = cfg
        self.tools = tools

    def checkpoint(self, payload):
        return AgentResult(ok=True)

    def consolidate(self, payload):
        return AgentResult(ok=True)

    def cancel(self):
        self.cancels += 1

    def is_healthy(self):
        return self.healthy

    def shutdown(self):
        self.shutdowns += 1

class FakeScheduler:
    """Checkpoint scheduler stand-in recording its construction kwargs."""

    instances = []

    def __init__(self, engine, agent_core, base_interval_s=15.0,
                 min_interval_s=5.0, max_interval_s=20.0, on_health=None, topic_judge=None):
        self.engine = engine
        self.agent_core = agent_core
        self.on_health = on_health
        self.started = False
        self.stopped = False
        self.consolidations = 0
        self.polishes = 0
        self.seeded = None
        self.guidance_notices = 0
        FakeScheduler.instances.append(self)

    def seed_sent_segments(self, segments):
        self.seeded = list(segments)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def prepare_for_end(self):
        return None

    def notify_segments(self, count):
        pass

    def notify_guidance(self):
        self.guidance_notices += 1

    def run_final_polish(self, timeout_s=60.0, progress_cb=None):
        from meeting.agent.scheduler import ConsolidationOutcome

        self.polishes += 1
        return ConsolidationOutcome(
            status="completed",
            message="Transcript cleanup is ready.",
        )

    def run_consolidation(self, timeout_s=120.0, progress_cb=None):
        from meeting.agent.scheduler import ConsolidationOutcome

        self.consolidations += 1
        return ConsolidationOutcome(
            status="completed",
            message="Final insights are ready.",
        )

# Fixtures (``db`` and ``repo`` come from conftest)

@pytest.fixture
def fakes(monkeypatch):
    """Install fake lazy-import targets for every engine subsystem.

    Returns a namespace with the stub modules (so a test can swap a class),
    the agent cores handed out by the patched factory, and the diarizer.
    """
    FakeAsr.instances = []
    FakeServer.instances = []
    FakeScheduler.instances = []

    capture_devices = types.ModuleType("meeting.capture.devices")
    capture_devices.find_mic_device = lambda device_id=None: {
        "index": 1, "samplerate": 16000, "channels": 1,
    }
    capture_devices.find_loopback_device = lambda: {
        "index": 2, "samplerate": 16000, "channels": 2,
    }

    sd_stream = types.ModuleType("meeting.capture.sd_stream")
    sd_stream.SdCaptureSource = FakeSource

    soundcard_stream = types.ModuleType("meeting.capture.soundcard_stream")
    sck_stream = types.ModuleType("meeting.capture.sck_stream")
    coreaudio_tap = types.ModuleType("meeting.capture.coreaudio_tap")

    class _UnavailableLoopback:
        @staticmethod
        def available():
            return False

    soundcard_stream.SoundcardLoopbackSource = _UnavailableLoopback
    sck_stream.ScreenCaptureKitLoopbackSource = _UnavailableLoopback
    coreaudio_tap.CoreAudioTapLoopbackSource = _UnavailableLoopback

    spool = types.ModuleType("meeting.capture.spool")
    spool.SpoolWriter = FakeSpool
    spool.QUIET_RMS = 300.0
    spool.QUIET_WINDOW_S = 0.4
    spool.find_cut_point = lambda *args, **kwargs: None
    spool.load_session_meta = lambda *args, **kwargs: None
    spool.resolve_session_wav = lambda *args, **kwargs: None
    spool.session_meta_path = lambda *args, **kwargs: ""

    asr_engine = types.ModuleType("meeting.asr.engine")
    asr_engine.MeetingAsrEngine = FakeAsr

    asr_audio = types.ModuleType("meeting.asr.audio")
    asr_audio.WHISPER_SAMPLE_RATE = 16000
    asr_audio.load_wav_int16 = lambda path: (
        np.zeros(16000 * 10, dtype=np.int16), 16000,
    )
    asr_audio.prepare_for_whisper = lambda frames, rate: (
        frames.astype(np.float32) / 32768.0
    )

    web_server = types.ModuleType("meeting.web.server")
    web_server.MeetingWebServer = FakeServer

    diarizer = FakeDiarizer()
    clustering = types.ModuleType("meeting.diarize.clustering")
    # meeting/diarize/__init__.py imports both names; when this fake is the
    # first thing the package's __init__ sees (class run alone), both must exist.
    clustering.OnlineDiarizer = FakeDiarizer
    clustering.create_diarizer = (
        lambda model_path, store, repository, meeting_id: diarizer
    )

    modules = {
        "meeting.capture.devices": capture_devices,
        "meeting.capture.sd_stream": sd_stream,
        "meeting.capture.soundcard_stream": soundcard_stream,
        "meeting.capture.sck_stream": sck_stream,
        "meeting.capture.coreaudio_tap": coreaudio_tap,
        "meeting.capture.spool": spool,
        "meeting.asr.engine": asr_engine,
        "meeting.asr.audio": asr_audio,
        "meeting.web.server": web_server,
        "meeting.diarize.clustering": clustering,
    }
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)

    cores = []
    ns = types.SimpleNamespace(
        modules=modules, cores=cores, diarizer=diarizer,
        core_healthy=True,
        asr=FakeAsr.instances, servers=FakeServer.instances,
        schedulers=FakeScheduler.instances,
    )

    def create_agent_core(kind, payload_dir=None):
        core = FakeAgentCore(healthy=ns.core_healthy)
        cores.append(core)
        return core

    monkeypatch.setattr("meeting.agent.base.create_agent_core",
                        create_agent_core, raising=True)
    monkeypatch.setattr("meeting.agent.scheduler.CheckpointScheduler",
                        FakeScheduler, raising=True)

    return ns

@pytest.fixture
def make_engine(repo, tmp_path, fakes):
    """Factory building engines wired to the fakes, torn down after the test."""
    from meeting.engine import MeetingEngine, MeetingEngineOptions

    engines = []

    def build(cloud_enabled=True, **overrides):
        options = MeetingEngineOptions(
            title="Test meeting",
            cloud_enabled=cloud_enabled,
            spool_root=str(tmp_path / "spool"),
            agent_core_kind=overrides.pop("agent_core_kind", "pi"),
            **overrides,
        )
        engine = MeetingEngine(options, repository=repo)
        # Feature tests below need ready fake consumers. Lifecycle tests opt
        # back into the real startup worker to exercise the readiness split.
        engine._start_processing = engine._processing_worker
        engine.events = []
        engine.add_listener(
            lambda kind, payload: engine.events.append((kind, dict(payload)))
        )
        engines.append(engine)
        return engine

    yield build

    for engine in engines:
        try:
            engine.shutdown()
        except Exception:
            pass
        engine._stop_heartbeat()

def end_and_wait(engine):
    """End the meeting, wait for the end worker, and return the finalization."""
    engine.end()
    engine._end_thread.join(timeout=10.0)
    return engine.store.with_state(lambda s: s.finalization.to_dict())

def events_of(engine, kind):
    """All payloads emitted by ``engine`` for one listener event kind."""
    return [payload for k, payload in engine.events if k == kind]

def loopback_segment(meeting_id, seg_id, start=1.0, end=3.0, chunk_id=None):
    return TranscriptSegment(
        segment_id=seg_id, meeting_id=meeting_id, chunk_id=chunk_id,
        channel="loopback", start_s=start, end_s=end, text="hello there",
    )

# Required startup services

class TestDeferredProcessingStartup:
    @staticmethod
    def _async_start(engine):
        from meeting.engine import MeetingEngine
        engine._start_processing = MeetingEngine._start_processing.__get__(engine)

    @staticmethod
    def _register(engine, repo, seq, start_s, channel="mic"):
        chunk_id = repo.register_chunk(
            meeting_id=engine.meeting_id, channel=channel, seq=seq,
            file_path=os.devnull, start_s=start_s, duration_s=1.0, sample_rate=16000,
        )
        return SpooledChunk(chunk_id=chunk_id, meeting_id=engine.meeting_id,
                            channel=channel, seq=seq, file_path=os.devnull,
                            start_s=start_s, duration_s=1.0, sample_rate=16000)

    def test_capture_dashboard_and_ordered_replay_do_not_wait_for_model(
            self, make_engine, repo, fakes):
        entered, release = threading.Event(), threading.Event()

        class DelayedAsr(FakeAsr):
            def load_backend(self):
                entered.set()
                assert release.wait(5)
                return True

        fakes.modules["meeting.asr.engine"].MeetingAsrEngine = DelayedAsr
        engine = make_engine(cloud_enabled=False)
        self._async_start(engine)
        try:
            result = engine.start()
            assert entered.wait(5)
            assert result["url"]
            assert all(source.is_active() for source in engine._capture.sources)
            assert fakes.servers[0].engine is engine
            assert not engine._asr_ready
            later = self._register(engine, repo, 1, 4.0)
            earlier = self._register(engine, repo, 0, 1.0)
            loopback = self._register(engine, repo, 0, 2.0, "loopback")
            for chunk in (later, earlier, earlier, loopback):
                engine._on_chunk(chunk)
            assert fakes.asr[0].chunks == []
            assert len(repo.get_pending_chunks(engine.meeting_id)) == 3
            release.set()
            assert engine.wait_for_processing(5)
            assert [chunk.chunk_id for chunk in fakes.asr[0].chunks] == [
                earlier.chunk_id, loopback.chunk_id, later.chunk_id,
            ]
            # A registration can finish before its delayed spool notification.
            engine._on_chunk(later)
            live = self._register(engine, repo, 2, 6.0)
            engine._on_chunk(live)
            engine._on_chunk(live)
            assert [chunk.chunk_id for chunk in fakes.asr[0].chunks] == [
                earlier.chunk_id, loopback.chunk_id, later.chunk_id, live.chunk_id,
            ]
        finally:
            release.set()
            engine.wait_for_processing(5)

    def test_end_cancels_loading_and_leaves_pending_audio_recoverable(
            self, make_engine, repo, fakes):
        entered, release = threading.Event(), threading.Event()

        class CancelableAsr(FakeAsr):
            def load_backend(self):
                self.is_available = False
                entered.set()
                assert release.wait(5)
                return False

            def stop(self):
                super().stop()
                release.set()

        fakes.modules["meeting.asr.engine"].MeetingAsrEngine = CancelableAsr
        engine = make_engine(cloud_enabled=True)
        self._async_start(engine)
        try:
            engine.start()
            assert entered.wait(5)
            chunk = self._register(engine, repo, 0, 0.0)
            engine._on_chunk(chunk)
            engine.end()
            engine._end_thread.join(5)
            assert not engine._end_thread.is_alive()
            assert engine.wait_for_processing(5)
            assert repo.get_meeting(engine.meeting_id)["status"] == "needs_recovery"
            assert repo.get_pending_chunks(engine.meeting_id)[0]["id"] == chunk.chunk_id
            assert fakes.asr[0].chunks == []
            assert fakes.asr[0].stops >= 1
            assert engine._asr is None
            assert engine._scheduler is None
            assert fakes.cores == []
            assert len(events_of(engine, "asr_released")) == 1
        finally:
            release.set()
            engine.wait_for_processing(5)

    def test_failed_dashboard_preserves_audio_without_starting_models(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=False)
        self._async_start(engine)

        class FailingServer(FakeServer):
            def start(server):
                chunk = self._register(engine, repo, 0, 0.0)
                engine._on_chunk(chunk)
                raise RuntimeError("dashboard failed")

        fakes.modules["meeting.web.server"].MeetingWebServer = FailingServer
        with pytest.raises(RuntimeError, match="dashboard failed"):
            engine.start()
        assert repo.get_meeting(engine.meeting_id)["status"] == "failed"
        assert len(repo.get_pending_chunks(engine.meeting_id)) == 1
        assert all(not source.is_active() for source in engine._capture.sources)
        assert engine._processing_thread is None
        assert fakes.asr == []

    def test_end_during_speaker_resolution_keeps_asr_and_never_adopts_late(
            self, make_engine, repo, fakes):
        entered, release = threading.Event(), threading.Event()

        def resolve():
            entered.set()
            assert release.wait(5)
            return "/downloaded/speaker.onnx"

        engine = make_engine(diarization_model_resolver=resolve)
        self._async_start(engine)
        try:
            assert engine.start()["url"]
            assert entered.wait(5)
            # ASR and intelligence no longer queue behind the download.
            assert engine._processing_complete.wait(5)
            assert engine._asr_ready
            assert engine._agent_core is not None
            assert engine._scheduler is not None
            chunk = self._register(engine, repo, 0, 0.0)
            engine._on_chunk(chunk)
            assert [c.chunk_id for c in fakes.asr[0].chunks] == [chunk.chunk_id]
            engine.end()
            engine._end_thread.join(5)
            assert not engine._end_thread.is_alive()
            assert repo.get_meeting(engine.meeting_id)["status"] == "needs_recovery"
            assert repo.get_pending_chunks(engine.meeting_id)[0]["id"] == chunk.chunk_id
            assert len(events_of(engine, "asr_released")) == 1
            # The resolver finished only after End claimed the meeting; its
            # result must never adopt or flip readiness on an ended meeting.
            release.set()
            assert engine.wait_for_processing(5)
            assert engine._diarizer is None
            snapshot = engine.store.snapshot()
            assert snapshot["diarization_available"] is False
            assert snapshot["diarization_reason"] == ""
        finally:
            release.set()
            engine.wait_for_processing(5)

    def test_asr_and_intelligence_run_while_speaker_model_initializes(
            self, make_engine, repo, fakes):
        entered, release = threading.Event(), threading.Event()

        def resolve():
            entered.set()
            assert release.wait(5)
            return "/downloaded/speaker.onnx"

        engine = make_engine(diarization_model_resolver=resolve)
        self._async_start(engine)
        try:
            engine.start()
            assert entered.wait(5)
            assert engine._processing_complete.wait(5)
            # The readiness row shows the honest in-progress state meanwhile.
            snapshot = engine.store.snapshot()
            assert snapshot["diarization_available"] is False
            assert snapshot["diarization_reason"] == ""
            statuses = events_of(engine, "status")
            assert statuses and statuses[-1]["diarization_available"] is False
            # Chunks route to ASR while the speaker model still downloads.
            chunk = self._register(engine, repo, 0, 0.0)
            engine._on_chunk(chunk)
            assert engine._asr_ready
            assert [c.chunk_id for c in fakes.asr[0].chunks] == [chunk.chunk_id]
            assert snapshot["intelligence_online"] is True

            release.set()
            assert engine.wait_for_processing(5)
            assert engine._diarizer is fakes.diarizer
            snapshot = engine.store.snapshot()
            assert snapshot["diarization_available"] is True
            assert snapshot["diarization_reason"] == ""
            assert [payload for payload in events_of(engine, "status")
                    if payload["diarization_available"]]
        finally:
            release.set()
            engine.wait_for_processing(5)

    def test_end_cancels_initializing_agent_without_late_online_status(
            self, make_engine, fakes, monkeypatch):
        entered, release = threading.Event(), threading.Event()

        class DelayedCore(FakeAgentCore):
            def initialize(self, cfg, tools):
                super().initialize(cfg, tools)
                entered.set()
                assert release.wait(5)

            def shutdown(self):
                super().shutdown()
                release.set()

        core = DelayedCore()
        monkeypatch.setattr("meeting.agent.base.create_agent_core", lambda *args: core)
        engine = make_engine()
        self._async_start(engine)
        try:
            engine.start()
            assert entered.wait(5)
            engine.end()
            engine._end_thread.join(5)
            assert not engine._end_thread.is_alive()
            assert engine.wait_for_processing(5)
            assert core.shutdowns >= 1
            assert engine._agent_core is None
            assert engine._initializing_agent_core is None
            assert engine._scheduler is None
            assert not engine.agent_writes_allowed()
            assert not engine.store.snapshot()["intelligence_online"]
            assert not any(payload.get("online") for payload in events_of(engine, "intelligence"))
            assert fakes.schedulers == []
        finally:
            release.set()
            engine.wait_for_processing(5)


    @pytest.mark.parametrize("blocked_stage", ["availability", "callback"])
    def test_end_during_diarizer_probe_prevents_late_availability(
            self, make_engine, repo, fakes, blocked_stage):
        entered, release = threading.Event(), threading.Event()

        class DelayedDiarizer(FakeDiarizer):
            def is_available(self):
                if blocked_stage == "availability":
                    entered.set()
                    assert release.wait(5)
                return True

            def set_relabel_callback(self, callback):
                if blocked_stage == "callback":
                    entered.set()
                    assert release.wait(5)
                super().set_relabel_callback(callback)

        diarizer = DelayedDiarizer()
        fakes.modules["meeting.diarize.clustering"].create_diarizer = lambda *args: diarizer
        engine = make_engine(cloud_enabled=False)
        self._async_start(engine)
        try:
            engine.start()
            assert entered.wait(5)
            engine.end()
            engine._end_thread.join(5)
            assert not engine._end_thread.is_alive()
            assert engine.store.snapshot()["status"] == "ended"
            release.set()
            assert engine.wait_for_processing(5)
            assert engine._diarizer is None
            assert not engine.store.snapshot()["diarization_available"]
            persisted = repo.get_meeting(engine.meeting_id)
            assert not json.loads(persisted["state_json"])["diarization_available"]
        finally:
            release.set()
            engine.wait_for_processing(5)

    @pytest.mark.parametrize("initialization_raises", [False, True])
    @pytest.mark.parametrize("reenable", [False, True])
    def test_revoked_initializer_cannot_adopt_or_overwrite_new_consent(
            self, make_engine, fakes, monkeypatch, initialization_raises, reenable):
        entered, release, reenabled = threading.Event(), threading.Event(), threading.Event()

        class RevokedCore(FakeAgentCore):
            def initialize(self, cfg, tools):
                super().initialize(cfg, tools)
                entered.set()
                assert release.wait(5)
                if initialization_raises:
                    raise RuntimeError("initialization interrupted")

        revoked, fresh = RevokedCore(), FakeAgentCore()
        created = []

        def create(*args):
            core = revoked if not created else fresh
            created.append(core)
            return core

        monkeypatch.setattr("meeting.agent.base.create_agent_core", create)
        engine = make_engine()
        self._async_start(engine)
        enable_thread = None
        enable_errors = []
        try:
            engine.start()
            assert entered.wait(5)
            engine.set_cloud_enabled(False)
            assert engine.store.snapshot()["finalization"]["status"] == "disabled"
            if reenable:
                engine.store.subscribe(lambda seq, results: reenabled.set() if any(
                    result.op.get("op") == "set_cloud_enabled" and result.op.get("enabled")
                    for result in results) else None)

                def enable():
                    try:
                        engine.set_cloud_enabled(True)
                    except Exception as exc:
                        enable_errors.append(exc)

                enable_thread = threading.Thread(target=enable, daemon=True)
                enable_thread.start()
                assert reenabled.wait(5)
            release.set()
            assert engine.wait_for_processing(5)
            if enable_thread is not None:
                enable_thread.join(5)
                assert not enable_thread.is_alive()
                assert enable_errors == []
            assert not any(payload.get("error") for payload in events_of(engine, "intelligence"))
            denied = revoked.tools.apply_agent_ops([{
                "op": "set_rolling_summary", "text": "Late revoked write", "evidence": ["sg_audio"],
            }])[0]
            assert not denied.ok and denied.reason == "agent_writes_revoked"
            if reenable:
                assert created == [revoked, fresh]
                assert engine._agent_core is fresh
                assert engine._scheduler.agent_core is fresh
                assert engine.store.snapshot()["finalization"]["status"] == "pending"
            else:
                assert engine._agent_core is None
                assert engine._scheduler is None
                assert engine.store.snapshot()["finalization"]["status"] == "disabled"
        finally:
            release.set()
            engine.wait_for_processing(5)
            if enable_thread is not None:
                enable_thread.join(5)

    def test_committed_replay_frontier_survives_asr_startup(
            self, make_engine, repo, fakes):
        class ImmediateReplayAsr(FakeAsr):
            def requeue_pending(self, *, rows=None):
                super().requeue_pending(rows=rows)
                for chunk in self.chunks:
                    self.on_segments(chunk, [])

        fakes.modules["meeting.asr.engine"].MeetingAsrEngine = ImmediateReplayAsr
        engine = make_engine(cloud_enabled=False)
        engine._start_processing = lambda: None
        engine.start()
        chunk = self._register(engine, repo, 0, 2.0)
        engine._on_chunk(chunk)
        engine._start_asr(defer_load=True)
        assert engine._preview_frontiers == {"mic": chunk.start_s + chunk.duration_s}
        broadcasts = len(fakes.servers[0].messages)
        engine._on_speech_preview({"channel": "mic", "text": "stale draft", "start_s": 0,
                                   "end_s": 1, "final": False})
        assert len(fakes.servers[0].messages) == broadcasts


class TestRequiredStartupServices:
    def test_server_failure_aborts_and_discards_empty_meeting(
            self, make_engine, repo, fakes):
        class FailingServer(FakeServer):
            def start(self):
                raise ModuleNotFoundError(
                    "Meeting Mode needs the dashboard dependencies "
                    "(missing module: uvicorn)."
                )

        fakes.modules["meeting.web.server"].MeetingWebServer = FailingServer
        engine = make_engine(cloud_enabled=False)

        with pytest.raises(RuntimeError, match="dashboard dependencies"):
            engine.start()

        assert engine.is_active() is False
        assert repo.get_meeting(engine.meeting_id) is None
        assert all("server_started" != kind for kind, _ in engine.events)

    def test_zero_capture_sources_fail_before_dashboard_start(
            self, make_engine, repo, fakes):
        devices = fakes.modules["meeting.capture.devices"]
        devices.find_mic_device = lambda device_id=None: None
        devices.find_loopback_device = lambda: None
        engine = make_engine(cloud_enabled=False)

        with pytest.raises(RuntimeError, match="No audio devices"):
            engine.start()

        assert engine.is_active() is False
        assert repo.get_meeting(engine.meeting_id) is None
        assert fakes.servers == []

    def test_quick_record_inputs_only_during_live_capture(self, make_engine):
        engine = make_engine(cloud_enabled=False)
        assert engine.quick_record_inputs() is None
        engine.start()
        capture, decoder = engine.quick_record_inputs()
        assert capture is engine._capture
        assert decoder is engine._asr and decoder is not None
        engine.pause()
        assert engine.quick_record_inputs() == (capture, decoder)
        engine.end()
        assert engine.quick_record_inputs() is None

    def test_missing_loopback_still_allows_mic_only_start(
            self, make_engine, fakes):
        fakes.modules["meeting.capture.devices"].find_loopback_device = lambda: None
        engine = make_engine(cloud_enabled=False)

        result = engine.start()

        assert result["host_url"]
        assert engine.is_active() is True
        assert {source.channel for source in engine._capture.sources} == {"mic"}

    def test_required_system_audio_fails_when_loopback_missing(
            self, make_engine, fakes, repo):
        fakes.modules["meeting.capture.devices"].find_loopback_device = lambda: None
        engine = make_engine(
            cloud_enabled=False, system_audio_policy="required",
        )

        with pytest.raises(RuntimeError, match="LINUX_SYSTEM_AUDIO_REQUIRED"):
            engine.start()

        assert engine.is_active() is False
        assert repo.get_meeting(engine.meeting_id) is None

    def test_disabled_system_audio_skips_loopback_and_watchdog(
            self, make_engine, fakes):
        engine = make_engine(
            cloud_enabled=False, system_audio_policy="disabled",
        )

        result = engine.start()

        assert result["host_url"]
        assert engine.is_active() is True
        assert {source.channel for source in engine._capture.sources} == {"mic"}
        capture = engine.store.snapshot()["capture"]
        assert capture["loopback_available"] is False
        assert "microphone-only choice" in capture["message"]
        # Watchdog should not reopen loopback while disabled.
        engine._capture.restart_channel("loopback")
        assert engine._capture.source("loopback") is None


# Intelligence health

class TestIntelligenceHealth:
    def test_unhealthy_core_reports_offline_and_meeting_still_starts(
            self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True)
        fakes.core_healthy = False

        result = engine.start()

        assert result["meeting_id"]
        # The meeting itself is unaffected: transcript-only, still active.
        assert engine.is_active()
        assert fakes.asr and fakes.asr[0].on_segments is not None
        assert engine._scheduler is None

        online = engine.store.with_state(lambda s: s.intelligence_online)
        assert online is False

        intel = events_of(engine, "intelligence")
        assert intel and intel[-1]["online"] is False
        assert intel[-1].get("error")  # a reason is reported, not silence

        statuses = events_of(engine, "status")
        assert statuses[-1]["intelligence_online"] is False
        # The unusable core is released so a later retry rebuilds it.
        assert fakes.cores[0].shutdowns == 1
        assert engine._agent_core is None

    def test_start_seeds_report_views(self, make_engine, fakes):
        default_engine = make_engine(cloud_enabled=True)
        default_engine.start()
        assert default_engine.store.with_state(lambda s: s.report_views) == [
            "ribbon", "brief", "signal",
        ]

        engine = make_engine(
            cloud_enabled=True,
            report_views=("ribbon",),
        )
        engine.start()
        assert engine.store.with_state(lambda s: s.report_views) == ["ribbon"]

    def test_healthy_core_reports_online(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()

        assert engine.store.with_state(lambda s: s.intelligence_online) is True
        assert events_of(engine, "intelligence")[-1]["online"] is True
        assert fakes.schedulers and fakes.schedulers[0].started

    def test_start_persists_and_passes_llm_endpoint(
            self, make_engine, fakes, repo):
        import json

        endpoint = {
            "profile_id": "custom_abcd1234",
            "name": "LM Studio",
            "kind": "custom",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key_env": "",
        }
        engine = make_engine(
            cloud_enabled=True,
            llm_provider="custom_abcd1234",
            llm_model="local-qwen",
            llm_endpoint=endpoint,
        )
        result = engine.start()
        meeting = repo.get_meeting(result["meeting_id"])
        stored = meeting["agent_endpoint_json"]
        if isinstance(stored, str):
            stored = json.loads(stored)
        assert stored["base_url"] == endpoint["base_url"]
        assert fakes.cores[0].config.endpoint["base_url"] == endpoint["base_url"]
        assert fakes.cores[0].config.provider == "custom_abcd1234"

    def test_cloud_disabled_starts_no_intelligence(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=False)
        engine.start()

        assert fakes.cores == []
        assert fakes.schedulers == []
        assert engine.store.with_state(lambda s: s.intelligence_online) is False

    @pytest.mark.parametrize("kind", ["pi", "direct"])
    def test_missing_pi_keeps_recording_without_starting_an_api_fallback(
            self, make_engine, fakes, monkeypatch, kind):
        monkeypatch.setattr("meeting.agent.base.create_agent_core", real_agent_core_factory)
        engine = make_engine(cloud_enabled=True, agent_core_kind=kind)
        result = engine.start()

        assert result["meeting_id"] == engine.meeting_id
        assert engine.store.with_state(lambda s: s.status) == "active"
        assert engine.store.with_state(lambda s: s.intelligence_online) is False
        assert fakes.asr and fakes.servers and not fakes.servers[0].stopped
        assert fakes.cores == [] and fakes.schedulers == []
        assert engine._agent_core is None
        assert "Pi is unavailable" in events_of(engine, "intelligence")[-1]["error"]

    def test_asr_receives_pinned_meeting_language(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=False, asr_language="en")

        engine.start()

        assert fakes.asr[0].language == "en"

    def test_scheduler_health_signal_is_wired_and_propagates(
            self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()

        scheduler = fakes.schedulers[0]
        assert callable(scheduler.on_health), (
            "CheckpointScheduler must receive an on_health callback"
        )

        before = len(events_of(engine, "intelligence"))
        scheduler.on_health(False)

        assert engine.store.with_state(lambda s: s.intelligence_online) is False
        intel = events_of(engine, "intelligence")
        assert len(intel) == before + 1
        assert intel[-1]["online"] is False
        assert intel[-1].get("error")
        # Dashboard clients learn about it too.
        broadcasts = [
            m for m in fakes.servers[0].messages
            if m.get("type") == "status" and m.get("intelligence_online") is False
        ]
        assert broadcasts

        scheduler.on_health(True)
        assert engine.store.with_state(lambda s: s.intelligence_online) is True

    def test_rejected_key_is_named_in_the_offline_message(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()

        fakes.schedulers[0].on_health(False, '401: {"message":"User not found."}')

        assert "rejected the API key (401)" in events_of(engine, "intelligence")[-1]["error"]
        assert "rejected the API key (401)" in engine._intelligence_offline_message()
        fakes.schedulers[0].on_health(True)
        assert engine._intelligence_offline_message().endswith("could not run.")


def _wait_for_backup_switch():
    for thread in threading.enumerate():
        if thread.name == "meeting-backup-agent":
            thread.join(timeout=10)


class TestBackupAgent:
    def test_no_backup_stays_transcript_only(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()

        fakes.schedulers[0].on_health(False, "401: nope")
        _wait_for_backup_switch()

        assert len(fakes.cores) == 1
        assert engine.store.with_state(lambda s: s.intelligence_online) is False

    def test_backup_takes_over_when_insights_go_offline(self, make_engine, fakes, repo):
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex",
                             backup_agent_model="gpt-x")
        engine.start()

        fakes.schedulers[0].on_health(False, "401: nope")
        _wait_for_backup_switch()

        assert fakes.schedulers[0].stopped and fakes.cores[0].shutdowns == 1
        assert fakes.cores[1].config.provider == "codex"
        assert fakes.cores[1].config.model == "gpt-x"
        assert fakes.cores[1].config.endpoint is None
        # The backup catches up on what was said before the switch.
        assert fakes.schedulers[1].started and fakes.schedulers[1].seeded is None
        assert engine.store.with_state(lambda s: s.intelligence_online) is True
        finalization = engine.store.with_state(lambda s: s.finalization)
        assert finalization.status == "pending"
        assert "backup agent took over" in finalization.message
        assert "rejected the API key" in finalization.message
        # Re-runs and reports on this meeting use the backup.
        meeting = repo.get_meeting(engine.meeting_id)
        assert meeting["agent_provider"] == "codex"
        assert meeting["agent_model"] == "gpt-x"
        assert meeting["agent_endpoint_json"] is None

    def test_real_scheduler_failures_hand_over_to_the_backup(
            self, make_engine, fakes, monkeypatch):
        monkeypatch.setattr("meeting.agent.scheduler.CheckpointScheduler",
                            RealCheckpointScheduler)
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex")
        engine.start()
        first = engine._scheduler

        try:
            for _ in range(3):
                first._record_failure(1, "401: nope", request_id="r")
            _wait_for_backup_switch()

            assert engine._scheduler is not first
            assert isinstance(engine._scheduler, RealCheckpointScheduler)
            assert engine._scheduler._thread.is_alive()
            assert not first._thread.is_alive()
            assert fakes.cores[-1].config.provider == "codex"
            assert engine.store.with_state(lambda s: s.intelligence_online) is True
        finally:
            engine._scheduler.stop()

    def test_backup_only_gets_transcript_since_insights_were_turned_back_on(
            self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex")
        engine.start()
        engine.set_cloud_enabled(False)
        engine.set_cloud_enabled(True)

        fakes.schedulers[-1].on_health(False, "boom")
        _wait_for_backup_switch()

        assert fakes.schedulers[-1].seeded is not None

    def test_backup_is_tried_once(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex")
        engine.start()

        fakes.schedulers[0].on_health(False, "boom")
        _wait_for_backup_switch()
        fakes.schedulers[1].on_health(False, "boom again")
        _wait_for_backup_switch()

        assert len(fakes.cores) == 2
        assert engine.store.with_state(lambda s: s.intelligence_online) is False

    def test_backup_covers_a_core_that_is_unusable_at_start(self, make_engine, fakes, monkeypatch):
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex")

        def create_agent_core(kind, payload_dir=None):
            core = FakeAgentCore(healthy=kind == "codex")
            fakes.cores.append(core)
            return core

        monkeypatch.setattr("meeting.agent.base.create_agent_core", create_agent_core)
        engine.start()
        _wait_for_backup_switch()

        assert fakes.cores[-1].config.provider == "codex"
        assert engine.store.with_state(lambda s: s.intelligence_online) is True

    def test_failed_backup_reports_both_reasons(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex")
        engine.start()
        fakes.core_healthy = False

        fakes.schedulers[0].on_health(False, "401: nope")
        _wait_for_backup_switch()

        assert engine.store.with_state(lambda s: s.intelligence_online) is False
        finalization = engine.store.with_state(lambda s: s.finalization)
        assert finalization.status == "unavailable"
        assert "rejected the API key" in finalization.message
        assert "could not take over" in finalization.message

    def test_backup_never_starts_once_the_meeting_is_ending(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True, backup_agent_kind="codex")
        engine.start()
        engine._end_thread = threading.current_thread()
        try:
            fakes.schedulers[0].on_health(False, "boom")
            _wait_for_backup_switch()
            assert len(fakes.cores) == 1
        finally:
            engine._end_thread = None


class TestCloudToggle:
    def test_stop_intelligence_shuts_the_agent_core_down(
            self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()
        core = fakes.cores[0]
        scheduler = fakes.schedulers[0]

        engine.set_cloud_enabled(False)

        assert scheduler.stopped
        assert core.cancels == 1
        assert core.shutdowns == 1, (
            "revoking consent must not leave the agent process alive"
        )
        assert engine._agent_core is None
        assert engine.store.with_state(lambda s: s.intelligence_online) is False
        assert events_of(engine, "intelligence")[-1]["online"] is False

    def test_reenabling_does_not_resend_the_whole_transcript(
            self, make_engine, fakes, repo):
        engine = make_engine(cloud_enabled=True)
        engine.start()
        meeting_id = engine.meeting_id
        repo.add_segments([
            loopback_segment(meeting_id, "sg_a", 1.0, 3.0),
            loopback_segment(meeting_id, "sg_b", 4.0, 6.0),
        ])

        engine.set_cloud_enabled(False)
        engine.set_cloud_enabled(True)

        assert len(fakes.schedulers) == 2
        seeded = fakes.schedulers[1].seeded
        assert seeded is not None, "the rebuilt scheduler was not seeded"
        assert {s["id"] for s in seeded} == {"sg_a", "sg_b"}
        # A brand-new core is built, since the old one was shut down.
        assert len(fakes.cores) == 2
        assert engine.store.with_state(lambda s: s.intelligence_online) is True

# End / lifecycle

class TestEndLifecycle:
    def test_spool_loss_is_visible_and_never_ends_as_complete(
            self, make_engine, repo):
        from meeting.state.schema import MeetingState

        engine = make_engine(cloud_enabled=False)
        engine.start()
        engine._capture.spools["mic"].health_error = (
            "mic audio blocks were dropped because storage fell behind."
        )
        engine._capture.check_spool_health()
        capture = engine.store.snapshot()["capture"]
        assert capture["audio_incomplete"] is True
        assert "dropped" in capture["integrity_error"]
        assert MeetingState.from_dict(engine.store.snapshot()).capture[
            "audio_incomplete"
        ] is True
        assert [event["code"] for event in events_of(engine, "error")][-1] == (
            "capture_incomplete"
        )

        engine.end()
        engine.wait_for_end()
        assert repo.get_meeting(engine.meeting_id)["status"] == "needs_recovery"
        ended = events_of(engine, "ended")[-1]
        assert "dropped" in ended["capture_error"]

    def test_remote_connection_update_keeps_backlog_and_chunk_error(
            self, make_engine):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        engine._on_asr_backlog_status("Captions are catching up", True)
        engine._on_asr_chunk_failure("Saved chunk cannot be read")
        engine._on_asr_connection_status("Remote link restored", True)

        speech = engine.store.snapshot()["speech"]
        assert speech["backlog"] is True
        assert speech["chunk_error"] == "Saved chunk cannot be read"
        assert speech["connected"] is True
        engine.end()
        engine.wait_for_end()

    def test_end_failure_still_emits_ended(self, make_engine, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        meeting_id = engine.meeting_id

        def boom():
            raise RuntimeError("spool flush exploded")

        engine._capture.flush = boom

        end_and_wait(engine)
        assert not engine._end_thread.is_alive()

        errors = events_of(engine, "error")
        assert errors and errors[-1]["code"] == "end_failed"
        ended = events_of(engine, "ended")
        assert ended, "a failed end must still emit 'ended' so the app unwinds"
        assert ended[-1]["meeting_id"] == meeting_id
        assert engine.is_active() is False
        assert repo.get_meeting(meeting_id)["status"] == "needs_recovery"

    def test_failure_after_terminal_write_keeps_the_meeting_ended(
            self, make_engine, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        meeting_id = engine.meeting_id

        def boom():
            raise RuntimeError("highlight finalization exploded")

        engine._finalize_highlights = boom

        end_and_wait(engine)

        assert events_of(engine, "error")[-1]["code"] == "end_failed"
        assert repo.get_meeting(meeting_id)["status"] == "ended"
        assert engine.store.with_state(lambda s: s.status) == "ended"
        assert engine.store.with_state(
            lambda s: s.finalization.status
        ) == "failed"
        ended = events_of(engine, "ended")
        assert len(ended) == 1
        assert ended[0]["status"] == "ended"

    def test_summary_stats_use_the_clock_and_skip_removed_items(
            self, make_engine):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        added = engine.store.apply("host", None, [
            {"op": "add_item", "card": "key_points", "text": "Keep this"},
            {"op": "add_item", "card": "key_points", "text": "Drop that"},
        ])
        dropped = added[1].effect["item"]
        engine.store.apply("host", None, [{
            "op": "remove_item", "id": dropped["id"],
            "base_revision": dropped["revision"],
        }])
        engine.clock.now_s = lambda: 42.0

        stats = engine._finalization_summary_stats()

        assert stats["duration_s"] == 42.0
        assert stats["key_points"] == 1

    def test_normal_end_emits_ended_and_marks_the_meeting(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()
        meeting_id = engine.meeting_id

        end_and_wait(engine)

        assert events_of(engine, "ended")[-1]["canceled"] is False
        assert repo.get_meeting(meeting_id)["status"] == "ended"
        assert fakes.schedulers[0].consolidations == 1
        assert fakes.cores[0].shutdowns == 1

    def test_asr_released_follows_the_stop_and_trails_ended(
            self, make_engine, repo, fakes):
        """``asr_released`` is the app's cue to reload its own Whisper model.

        It must land only once the ASR engine has actually released the
        weights — which is *after* ``ended``, because the offline final pass
        still decodes on that model. Reloading on ``ended`` instead would put
        two copies in memory at once.
        """
        engine = make_engine(cloud_enabled=True)
        engine.start()

        end_and_wait(engine)

        kinds = [kind for kind, _payload in engine.events]
        assert "asr_released" in kinds, "the app never learns the model is free"
        assert kinds.index("asr_released") > kinds.index("ended")
        assert FakeAsr.instances[-1].stops == 1
        assert events_of(engine, "asr_released")[-1]["meeting_id"] == (
            engine.meeting_id
        )

    def test_end_event_precedes_slow_consolidation(
            self, make_engine, repo, fakes):
        from meeting.agent.scheduler import ConsolidationOutcome

        engine = make_engine(cloud_enabled=True)
        engine.start()
        scheduler = fakes.schedulers[0]
        consolidation_entered = threading.Event()
        consolidation_release = threading.Event()

        def slow_consolidation(timeout_s=120.0, progress_cb=None):
            scheduler.consolidations += 1
            consolidation_entered.set()
            consolidation_release.wait(timeout=5.0)
            return ConsolidationOutcome(
                status="completed",
                message="Final insights are ready.",
            )

        scheduler.run_consolidation = slow_consolidation
        try:
            engine.end()
            assert consolidation_entered.wait(timeout=5.0)

            assert events_of(engine, "background_ready")
            assert engine._asr is None
            assert FakeAsr.instances[-1].stops == 1

            ended = events_of(engine, "ended")
            assert ended, "end must be published before final insight polish"
            assert engine.is_active() is False
            assert repo.get_meeting(engine.meeting_id)["status"] == "ended"
            # running must be persisted/broadcast before the ended event while
            # consolidation is still blocked.
            fin = engine.store.with_state(lambda s: s.finalization.to_dict())
            assert fin["status"] == "running"
            status_events = events_of(engine, "status")
            assert any(
                (e.get("finalization") or {}).get("status") == "running"
                for e in status_events
            )
        finally:
            consolidation_release.set()
            engine._end_thread.join(timeout=10.0)

        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "completed"
        assert repo.get_meeting(engine.meeting_id)["status"] == "ended"

    def test_end_unhealthy_intelligence_finalization(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()
        fakes.cores[0].healthy = False
        fin = end_and_wait(engine)
        assert fin["status"] == "unavailable"
        assert repo.get_meeting(engine.meeting_id)["status"] == "ended"

    def test_end_needs_recovery_blocks_consolidation(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()

        def unfinished(_meeting_id):
            return 2

        engine.repository.count_unfinished_chunks = unfinished
        end_and_wait(engine)
        assert fakes.schedulers[0].consolidations == 0
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "unavailable"
        assert "recovery" in fin["message"].lower()
        assert repo.get_meeting(engine.meeting_id)["status"] == "needs_recovery"

    def test_end_needs_recovery_after_redecode_reaches_a_terminal_state(
            self, make_engine, repo, fakes, monkeypatch):
        engine = make_engine(cloud_enabled=True, end_redecode=True)
        engine.start()
        engine.repository.count_unfinished_chunks = lambda _meeting_id: 2
        monkeypatch.setattr(engine, "_run_offline_final_pass", lambda **kwargs: True)
        end_and_wait(engine)
        assert fakes.schedulers[0].consolidations == 0
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "unavailable"
        assert "recovery" in fin["message"].lower()
        assert not [s for s in fin["steps"] if s["status"] in ("pending", "running")]
        assert repo.get_meeting(engine.meeting_id)["status"] == "needs_recovery"

    def test_end_failed_consolidation_outcome(self, make_engine, repo, fakes):
        from meeting.agent.scheduler import ConsolidationOutcome

        engine = make_engine(cloud_enabled=True)
        engine.start()
        scheduler = fakes.schedulers[0]

        def boom(timeout_s=120.0, progress_cb=None):
            scheduler.consolidations += 1
            return ConsolidationOutcome(
                status="failed", message="Final insights failed: boom",
            )

        scheduler.run_consolidation = boom
        fin = end_and_wait(engine)
        assert fin["status"] == "failed"
        assert repo.get_meeting(engine.meeting_id)["status"] == "ended"

    def test_end_failed_polish_marks_step_failed(self, make_engine, repo, fakes):
        from meeting.agent.scheduler import ConsolidationOutcome

        engine = make_engine(cloud_enabled=True)
        engine.start()
        scheduler = fakes.schedulers[0]

        def boom(timeout_s=60.0, progress_cb=None):
            scheduler.polishes += 1
            return ConsolidationOutcome(
                status="failed", message="Transcript cleanup failed: boom",
            )

        scheduler.run_final_polish = boom
        fin = end_and_wait(engine)
        polish = next(step for step in fin["steps"] if step["id"] == "polish")
        assert polish["status"] == "failed"
        assert fin["status"] == "failed"
        assert scheduler.consolidations == 1

    def test_ended_precedes_slow_offline_pass(self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=False, end_redecode=True)
        engine.start()
        asr = fakes.asr[0]
        entered = threading.Event()
        release = threading.Event()

        def slow_offline(spool_dir, chunks=None, progress_cb=None):
            asr.offline_passes += 1
            entered.set()
            release.wait(timeout=5.0)
            return []

        asr.transcribe_offline_session = slow_offline
        try:
            engine.end()
            assert entered.wait(timeout=5.0)
            ended = events_of(engine, "ended")
            assert ended, "ended must fire before the offline re-decode"
            assert engine.is_active() is False
            assert repo.get_meeting(engine.meeting_id)["status"] == "ended"
        finally:
            release.set()
            engine._end_thread.join(timeout=10.0)
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "disabled"

    def test_cloud_off_keeps_draft_when_offline_commit_disabled(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        meeting_id = engine.meeting_id
        repo.add_segments([
            TranscriptSegment(
                segment_id="sg_draft", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=1.0, text="draft",
            )
        ])
        asr = fakes.asr[0]
        asr.offline_segments = [
            TranscriptSegment(
                segment_id="sg_clean", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=1.2, text="clean",
            )
        ]
        end_and_wait(engine)
        ids = {row["id"] for row in repo.get_segments(meeting_id)}
        assert "sg_draft" in ids
        assert "sg_clean" not in ids
        assert asr.offline_passes == 0
        assert not fakes.schedulers
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "disabled"

    def test_cloud_off_replaces_transcript_when_redecode_enabled(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=False, end_redecode=True)
        engine.start()
        meeting_id = engine.meeting_id
        repo.add_segments([
            TranscriptSegment(
                segment_id="sg_draft", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=1.0, text="draft",
            )
        ])
        asr = fakes.asr[0]
        asr.offline_segments = [
            TranscriptSegment(
                segment_id="sg_clean", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=1.2, text="clean",
            )
        ]
        end_and_wait(engine)
        ids = {row["id"] for row in repo.get_segments(meeting_id)}
        assert "sg_clean" in ids
        assert "sg_draft" not in ids
        assert not fakes.schedulers
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "disabled"

    def test_redecode_labels_speakers_with_the_meetings_own_diarizer(
            self, make_engine, repo, fakes, monkeypatch):
        created = []
        fakes.modules["meeting.diarize.clustering"].create_diarizer = (
            lambda *args, **kwargs: created.append(args) or fakes.diarizer
        )
        monkeypatch.setattr(
            "meeting.asr.offline.load_channel_session",
            lambda spool_dir, channel, chunks=None: (
                np.zeros(16000 * 4, dtype=np.int16), 16000, 0.0,
            ),
        )
        engine = make_engine(cloud_enabled=False, end_redecode=True)
        engine.start()
        # The live diarizer must have landed before End so the speaker pass
        # never builds a second one behind its back.
        assert engine.wait_for_processing(5)
        meeting_id = engine.meeting_id
        fakes.diarizer.next_participant = "p_guest"
        fakes.asr[0].offline_segments = [
            TranscriptSegment(
                segment_id="sg_mic", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=1.0, text="from me",
            ),
            TranscriptSegment(
                segment_id="sg_sys", meeting_id=meeting_id, chunk_id=None,
                channel="loopback", start_s=1.0, end_s=2.0, text="from them",
            ),
        ]

        end_and_wait(engine)

        rows = {row["id"]: row for row in repo.get_segments(meeting_id)}
        assert rows["sg_mic"]["speaker_participant_id"] == engine._me_participant_id
        assert rows["sg_sys"]["speaker_participant_id"] == "p_guest"
        assert fakes.diarizer.assigned == ["sg_sys"]
        assert len(created) == 1  # the live one; End never builds another
        redecode_steps = [
            step
            for payload in events_of(engine, "status")
            for step in (payload.get("finalization") or {}).get("steps") or []
            if step["id"] == "redecode"
        ]
        assert redecode_steps[-1] == {
            "id": "redecode", "name": "Audio Re-transcription",
            "status": "completed",
            "detail": "High-accuracy re-decoding complete",
        }
        segment_events = events_of(engine, "segments")
        assert segment_events and {
            row["id"] for row in segment_events[-1]["items"]
        } == {"sg_mic", "sg_sys"}

    def test_cloud_on_polishes_draft_without_offline_replace(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True)
        engine.start()
        meeting_id = engine.meeting_id
        repo.add_segments([
            TranscriptSegment(
                segment_id="sg_draft", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=1.0, text="draft",
            )
        ])
        asr = fakes.asr[0]
        asr.offline_segments = [
            TranscriptSegment(
                segment_id="sg_final", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=2.0, text="final",
            )
        ]
        end_and_wait(engine)
        assert asr.offline_passes == 0
        assert fakes.schedulers[0].polishes == 1
        assert fakes.schedulers[0].consolidations == 1
        ids = {row["id"] for row in repo.get_segments(meeting_id)}
        assert "sg_draft" in ids
        assert "sg_final" not in ids
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "completed"

    def test_offline_redecode_runs_polish_then_consolidation(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True, end_redecode=True)
        engine.start()
        meeting_id = engine.meeting_id
        asr = fakes.asr[0]
        asr.offline_segments = [
            TranscriptSegment(
                segment_id="sg_final", meeting_id=meeting_id, chunk_id=None,
                channel="mic", start_s=0.0, end_s=2.0, text="final",
            )
        ]
        end_and_wait(engine)
        assert asr.offline_passes == 1
        assert fakes.schedulers[0].polishes == 1
        assert fakes.schedulers[0].consolidations == 1
        ids = {row["id"] for row in repo.get_segments(meeting_id)}
        assert "sg_final" in ids
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        assert fin["status"] == "completed"

    def test_end_skips_polish_when_disabled(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True, end_polish=False, end_report=True)
        engine.start()
        end_and_wait(engine)
        assert fakes.schedulers[0].polishes == 0
        assert fakes.schedulers[0].consolidations == 1

    def test_end_skips_report_when_disabled(self, make_engine, fakes):
        engine = make_engine(cloud_enabled=True, end_polish=True, end_report=False)
        engine.start()
        fin = end_and_wait(engine)
        assert fakes.schedulers[0].polishes == 1
        assert fakes.schedulers[0].consolidations == 0
        assert fin["status"] == "completed"
        assert "cleanup" in (fin.get("message") or "").lower()

    def test_end_skips_llm_when_both_disabled(self, make_engine, fakes):
        engine = make_engine(
            cloud_enabled=True, end_polish=False, end_report=False,
        )
        engine.start()
        fin = end_and_wait(engine)
        assert fakes.schedulers[0].polishes == 0
        assert fakes.schedulers[0].consolidations == 0
        assert fin["status"] == "completed"

    def test_end_racing_start_waits_for_the_pipeline(self, make_engine, fakes):
        entered = threading.Event()
        release = threading.Event()

        class BlockingAsr(FakeAsr):
            def __init__(self, model, meeting_id, repository, **kwargs):
                super().__init__(model, meeting_id, repository, **kwargs)
                entered.set()
                release.wait(timeout=10.0)

        fakes.modules["meeting.asr.engine"].MeetingAsrEngine = BlockingAsr

        engine = make_engine(cloud_enabled=False)
        starter = threading.Thread(target=engine.start, name="test-start")
        starter.start()
        try:
            assert entered.wait(timeout=5.0)
            ender = threading.Thread(target=engine.end, name="test-end")
            ender.start()
            try:
                # The end must not run against the half-built pipeline.
                ender.join(timeout=0.5)
                assert engine._end_thread is None
                assert ender.is_alive()
            finally:
                release.set()
                ender.join(timeout=10.0)
        finally:
            release.set()
            starter.join(timeout=10.0)

        assert not starter.is_alive()
        end_thread = engine._end_thread
        assert end_thread is not None
        end_thread.join(timeout=10.0)
        assert events_of(engine, "ended")
        # The pipeline that start() built was fully torn down by the end.
        assert engine.is_active() is False
        assert fakes.servers[0].stopped is False  # server outlives end()

    def test_double_end_reuses_the_same_worker(self, make_engine):
        engine = make_engine(cloud_enabled=False)
        engine.start()

        engine.end()
        first = engine._end_thread
        engine.end()
        assert engine._end_thread is first
        first.join(timeout=10.0)
        assert len(events_of(engine, "ended")) == 1

# Capture recovery

class TestCaptureRecovery:
    def test_open_portaudio_stream_without_callbacks_is_restarted(
            self, make_engine, fakes, monkeypatch):
        import meeting.capture.health as health
        import meeting.capture_session as capture_module

        monkeypatch.setattr(FakeSource, "requires_audio_blocks", True, raising=False)
        monkeypatch.setattr(health, "FIRST_BLOCK_GRACE_S", 0.08)
        monkeypatch.setattr(capture_module, "CAPTURE_WATCHDOG_INTERVAL_S", 0.01)
        monkeypatch.setattr(capture_module, "CAPTURE_RETRY_INTERVAL_S", 0.0)
        engine = make_engine(cloud_enabled=False)
        engine.start()
        original = engine._capture.source("mic")
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and engine._capture.source("mic") is original:
            time.sleep(0.01)
        assert engine._capture.source("mic") is not original
        assert original.stopped is True
        assert "mic" in engine._capture.stall_channels

    def test_quiet_callbacks_keep_capture_live_without_signal_claim(
            self, make_engine, monkeypatch):
        from meeting.interfaces import CaptureBlock
        import meeting.capture.health as health
        import meeting.capture_session as capture_module

        # Host scheduling can pause this test longer than its accelerated
        # 80 ms stall threshold. Advance only the monitor's clock with audio,
        # while the real watchdog still runs and inspects the quiet callbacks.
        capture_clock = [100.0]
        monkeypatch.setattr(
            health, "time", types.SimpleNamespace(monotonic=lambda: capture_clock[0])
        )
        monkeypatch.setattr(FakeSource, "requires_audio_blocks", True, raising=False)
        monkeypatch.setattr(health, "FIRST_BLOCK_GRACE_S", 0.08)
        monkeypatch.setattr(health, "BLOCK_STALL_S", 0.08)
        monkeypatch.setattr(capture_module, "CAPTURE_WATCHDOG_INTERVAL_S", 0.01)
        engine = make_engine(cloud_enabled=False)
        engine.start()
        mic = engine._capture.source("mic")
        for _ in range(10):
            mic.callback(CaptureBlock(
                channel="mic", frames=np.zeros(1600, np.int16),
                sample_rate=16000, t_mono=capture_clock[0],
            ))
            capture_clock[0] += 0.02
            time.sleep(0.02)
            assert engine._capture.source("mic") is mic
        engine._capture.update_status()
        capture = engine.store.snapshot()["capture"]
        assert capture["mic_receiving"] is True
        assert capture["mic_signal_windows"] == 0

    def test_microphone_stall_guidance_survives_microphone_only_message(
            self, make_engine):
        engine = make_engine(cloud_enabled=False, system_audio_policy="disabled")
        engine.start()
        engine._capture.stall_channels.add("mic")
        engine._capture.update_status()
        message = engine.store.snapshot()["capture"]["message"]
        assert "microphone-only choice" in message
        assert "no audio blocks are arriving" in message

    def test_default_loopback_change_restarts_only_that_channel(
            self, make_engine, fakes, monkeypatch):
        import meeting.capture_session as capture_module

        loopback_index = [2]
        fakes.modules["meeting.capture.devices"].find_loopback_device = lambda: {
            "index": loopback_index[0], "samplerate": 16000, "channels": 2,
        }
        monkeypatch.setattr(capture_module, "CAPTURE_WATCHDOG_INTERVAL_S", 0.01)
        monkeypatch.setattr(capture_module, "CAPTURE_RETRY_INTERVAL_S", 0.0)
        engine = make_engine(cloud_enabled=False)
        engine.start()
        original_mic = engine._capture.source("mic")
        original_loopback = engine._capture.source("loopback")
        original_spool = engine._capture.spools["loopback"]

        loopback_index[0] = 9
        deadline = time.monotonic() + 2.0
        replacement = original_loopback
        while time.monotonic() < deadline:
            candidate = engine._capture.source("loopback")
            if candidate is not None and candidate is not original_loopback:
                replacement = candidate
                break
            time.sleep(0.01)

        assert replacement is not original_loopback
        assert replacement.device_id == 9
        assert original_loopback.stopped is True
        assert engine._capture.source("mic") is original_mic
        assert original_mic.is_active() is True
        # Source swap must keep the same channel spool writer.
        assert engine._capture.spools["loopback"] is original_spool
        capture = engine.store.snapshot()["capture"]
        assert capture["mic_available"] is True
        assert capture["loopback_available"] is True
        assert capture["message"] == ""

    def test_loopback_source_restart_preserves_spooled_session_audio(
            self, make_engine, fakes, tmp_path, monkeypatch):
        """Audio before and after sink recovery must remain in the session WAV."""
        import importlib
        import time as _time
        import wave

        import numpy as np

        from meeting.interfaces import CHANNEL_LOOPBACK, CaptureBlock

        # Always load the real spool implementation from disk so the fakes
        # fixture's stub module cannot shadow it.
        import meeting.capture as capture_pkg
        path = os.path.join(os.path.dirname(capture_pkg.__file__), "spool.py")
        spec = importlib.util.spec_from_file_location(
            "meeting_capture_spool_real", path
        )
        spool_mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(spool_mod)

        SpoolWriter = spool_mod.SpoolWriter
        resolve_session_wav = spool_mod.resolve_session_wav
        target_rate = spool_mod.TARGET_RATE

        class _HybridSpool:
            def __init__(self, meeting_id, channel, spool_dir, clock, repository,
                         on_chunk=None, initial_seq=0, **kwargs):
                self.channel = channel
                self.on_chunk = on_chunk
                self.flushes = 0
                self._real = None
                if channel == CHANNEL_LOOPBACK:
                    self._real = SpoolWriter(
                        meeting_id, channel, spool_dir, clock, repository,
                        on_chunk=on_chunk, initial_seq=initial_seq,
                        target_sec=0.2, max_sec=0.5,
                    )

            def feed(self, block):
                if self._real is not None:
                    self._real.feed(block)

            def flush(self):
                self.flushes += 1
                if self._real is None:
                    return None
                return self._real.flush()

        fakes.modules["meeting.capture.spool"].SpoolWriter = _HybridSpool
        monkeypatch.setitem(
            sys.modules, "meeting.capture.spool", fakes.modules["meeting.capture.spool"]
        )

        loopback_index = [2]
        fakes.modules["meeting.capture.devices"].find_loopback_device = lambda: {
            "index": loopback_index[0], "samplerate": 16000, "channels": 1,
        }
        engine = make_engine(cloud_enabled=False)
        engine.start()
        old_source = engine._capture.source(CHANNEL_LOOPBACK)
        old_spool = engine._capture.spools[CHANNEL_LOOPBACK]
        assert old_spool is not None

        frames_a = (np.ones(3200, dtype=np.float32) * 0.25)
        old_spool.feed(CaptureBlock(
            channel=CHANNEL_LOOPBACK,
            frames=(frames_a * 32767).astype(np.int16),
            sample_rate=16000,
            t_mono=_time.monotonic(),
        ))
        time.sleep(0.25)

        loopback_index[0] = 9
        assert engine._capture.restart_channel(CHANNEL_LOOPBACK) is True
        assert engine._capture.spools[CHANNEL_LOOPBACK] is old_spool
        assert engine._capture.source(CHANNEL_LOOPBACK) is not old_source

        frames_b = (np.ones(3200, dtype=np.float32) * 0.5)
        old_spool.feed(CaptureBlock(
            channel=CHANNEL_LOOPBACK,
            frames=(frames_b * 32767).astype(np.int16),
            sample_rate=16000,
            t_mono=_time.monotonic(),
        ))
        chunk = old_spool.flush()
        if chunk is not None:
            engine._on_chunk(chunk)

        chunks = engine.repository.get_audio_chunks(engine.meeting_id)
        wav = resolve_session_wav(engine._spool_dir, CHANNEL_LOOPBACK, chunks)
        assert wav is not None
        with wave.open(wav, "rb") as reader:
            assert reader.getframerate() == target_rate
            assert reader.getnchannels() == 1
            data = reader.readframes(reader.getnframes())
        # Pre- and post-restart audio both contributed samples.
        assert len(data) >= 3200

# Diarization degradation

class TestDiarizationDegradation:
    def _prime(self, engine, repo):
        """Register a chunk the loopback segments can be sliced out of."""
        seq = repo.next_chunk_seq(engine.meeting_id, "loopback")
        chunk_id = repo.register_chunk(
            meeting_id=engine.meeting_id, channel="loopback", seq=seq,
            file_path=os.devnull, start_s=0.0, duration_s=10.0,
            sample_rate=16000,
        )
        engine._chunk_index[chunk_id] = SpooledChunk(
            chunk_id=chunk_id, meeting_id=engine.meeting_id,
            channel="loopback", seq=seq, file_path=os.devnull, start_s=0.0,
            duration_s=10.0, sample_rate=16000,
        )
        return chunk_id

    def test_failed_model_download_reason_reaches_the_dashboard(
            self, make_engine, fakes):
        reason = "Could not reach Hugging Face to download the speaker model (network error)."

        def resolve():
            raise RuntimeError(reason)

        engine = make_engine(cloud_enabled=False, diarization_model_resolver=resolve)
        engine.start()
        assert engine.wait_for_processing(5)
        snapshot = engine.store.snapshot()
        assert snapshot["diarization_available"] is False
        assert snapshot["diarization_reason"] == reason
        assert engine._diarizer is None
        statuses = [m for m in fakes.servers[0].messages if m.get("type") == "status"]
        # The worker's own status and the init thread's can interleave; the
        # reason reaches the dashboard as soon as the outcome lands.
        assert any(m["diarization_reason"] == reason for m in statuses)

    @pytest.mark.parametrize("backend, expected", [
        ("off", "DIARIZATION_OFF"),
        ("local", None),
    ])
    def test_diarization_reason_follows_the_outcome(
            self, make_engine, backend, expected):
        import meeting.engine as engine_module

        engine = make_engine(cloud_enabled=False, speaker_id_backend=backend)
        engine.start()
        assert engine.wait_for_processing(5)
        assert engine.store.snapshot()["diarization_reason"] == (
            getattr(engine_module, expected) if expected else ""
        )

    def test_none_assignment_while_available_keeps_diarization_on(
            self, make_engine, fakes, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        assert engine.wait_for_processing(5)
        chunk_id = self._prime(engine, repo)
        fakes.diarizer.next_participant = None  # short segment: normal None

        engine._on_chunk_result(engine._chunk_index[chunk_id], [
            loopback_segment(engine.meeting_id, "sg_short", chunk_id=chunk_id),
        ])

        assert engine.store.with_state(lambda s: s.diarization_available) is True
        assert engine._degraded_diarization is False
        assert repo.get_segments(engine.meeting_id)  # really persisted

    def test_degradation_flips_availability_once(self, make_engine, fakes, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        assert engine.wait_for_processing(5)
        chunk_id = self._prime(engine, repo)
        assert engine.store.with_state(lambda s: s.diarization_available) is True
        initial_events = len(engine.events)
        initial_broadcasts = len(fakes.servers[0].messages)

        fakes.diarizer.available = False
        fakes.diarizer.next_participant = None

        engine._on_chunk_result(engine._chunk_index[chunk_id], [
            loopback_segment(engine.meeting_id, "sg_1", chunk_id=chunk_id),
        ])
        # A second chunk is needed because chunk commits are idempotent.
        second_id = self._prime(engine, repo)
        engine._on_chunk_result(engine._chunk_index[second_id], [
            loopback_segment(engine.meeting_id, "sg_2", 4.0, 6.0,
                             chunk_id=second_id),
        ])

        assert engine.store.with_state(lambda s: s.diarization_available) is False
        assert engine.store.with_state(lambda s: s.diarization_reason) == (
            "Speaker separation stopped working during the meeting."
        )
        assert engine._degraded_diarization is True

        notices = [
            payload for kind, payload in engine.events[initial_events:]
            if kind == "status"
            if payload.get("diarization_available") is False
        ]
        assert len(notices) == 1
        assert notices[0]["diarization_available"] is False

        broadcasts = [
            m for m in fakes.servers[0].messages[initial_broadcasts:]
            if m.get("type") == "status"
            and m.get("diarization_available") is False
        ]
        assert len(broadcasts) == 1
        # Only probed until it latched; the second batch does not re-probe.
        assert fakes.diarizer.availability_probes == 2  # startup + degradation
        # The diarizer object stays so human corrections still reach pin().
        assert engine._diarizer is fakes.diarizer

    def test_pin_still_works_after_degradation(self, make_engine, fakes, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        assert engine.wait_for_processing(5)
        chunk_id = self._prime(engine, repo)
        repo.add_segments([loopback_segment(engine.meeting_id, "sg_p")])
        fakes.diarizer.available = False
        engine._on_chunk_result(engine._chunk_index[chunk_id], [
            loopback_segment(engine.meeting_id, "sg_1", chunk_id=chunk_id),
        ])
        assert engine._degraded_diarization is True

        participant = engine.add_guest("Riley")
        results = engine.apply_client_action("host", None, {
            "op": "reassign_segment_speaker", "segment_id": "sg_p",
            "participant_id": participant["id"],
        })

        assert results[0].ok, results[0].reason
        assert fakes.diarizer.pins == [("sg_p", participant["id"])]

# Store wiring

class TestStoreWiring:
    def test_pre_meeting_brief_is_live_before_the_first_word(
            self, make_engine):
        """The desktop field seeds the state, not a later host op."""
        brief = "Flag anything about the Q3 budget, especially the numbers."
        engine = make_engine(cloud_enabled=False, intent=f"  {brief}  ")

        engine.start()

        intent = engine.store.snapshot()["intent"]
        assert intent["text"] == brief
        assert intent["updated_at"]

    def test_no_brief_leaves_the_field_empty_and_unstamped(self, make_engine):
        engine = make_engine(cloud_enabled=False)

        engine.start()

        assert engine.store.snapshot()["intent"] == {
            "text": "", "updated_at": "", "author_id": "",
        }

    def test_pinned_segments_are_protected_from_the_diarizer(
            self, make_engine, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        repo.add_segments([loopback_segment(engine.meeting_id, "sg_pinned")])
        participant = engine.add_guest("Alex")
        human = engine.apply_client_action("host", None, {
            "op": "reassign_segment_speaker", "segment_id": "sg_pinned",
            "participant_id": participant["id"],
        })
        assert human[0].ok

        other = engine.add_guest("Sam")
        [rejected] = engine.store.apply("system", "diarizer", [{
            "op": "reassign_segment_speaker", "segment_id": "sg_pinned",
            "participant_id": other["id"],
        }])

        assert rejected.ok is False
        assert rejected.reason == "segment_pinned"
        assert repo.get_segment(
            engine.meeting_id, "sg_pinned"
        )["speaker_participant_id"] == (
            participant["id"]
        )

    def test_relabel_batch_skips_segments_not_yet_committed(
            self, make_engine, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        repo.add_segments([loopback_segment(engine.meeting_id, "sg_saved")])
        participant = engine.add_guest("Alex")

        engine._on_diarizer_relabel([
            {"op": "reassign_segment_speaker", "segment_id": "sg_saved",
             "participant_id": participant["id"]},
            {"op": "reassign_segment_speaker", "segment_id": "sg_in_flight",
             "participant_id": participant["id"]},
        ])

        assert repo.get_segment(
            engine.meeting_id, "sg_saved"
        )["speaker_participant_id"] == participant["id"]

class TestDemoMeeting:
    def test_demo_mode_skips_live_audio_and_seeds_transcript(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True, demo_mode=True)
        result = engine.start()

        assert result["meeting_id"]
        assert engine.is_active()
        assert engine.options.demo_mode is True
        assert fakes.asr == []
        assert engine._capture.sources == []
        assert engine._asr is None
        assert engine._diarizer is None
        assert fakes.schedulers and fakes.schedulers[0].started

        segments = repo.get_segments(engine.meeting_id)
        assert len(segments) >= 10
        assert any("June" in (row.get("text") or "") for row in segments)

        snapshot = engine.store.snapshot()
        assert snapshot["title"]
        assert snapshot["topic"]["current"]
        assert snapshot["cards"]["key_points"]
        assert snapshot["cards"]["decisions"]
        assert snapshot["capture"]["mic_available"] is False
        assert snapshot["capture"]["loopback_available"] is False

    def test_demo_mode_end_runs_polish_and_report(
            self, make_engine, repo, fakes):
        engine = make_engine(cloud_enabled=True, demo_mode=True)
        engine.start()
        meeting_id = engine.meeting_id

        end_and_wait(engine)

        assert events_of(engine, "ended")[-1]["status"] == "ended"
        assert repo.get_meeting(meeting_id)["status"] == "ended"
        assert fakes.schedulers[0].polishes == 1
        assert fakes.schedulers[0].consolidations == 1
        assert engine.store.with_state(
            lambda s: s.finalization.status
        ) == "completed"

class TestCloudSpeakerStep:
    def test_local_backend_omits_speaker_step(self, make_engine, repo):
        engine = make_engine(cloud_enabled=False)
        engine.start()
        fin = end_and_wait(engine)
        ids = [step["id"] for step in fin.get("steps") or []]
        assert "speaker_id" not in ids
        assert fin["status"] == "disabled"
        assert repo.get_meeting(engine.meeting_id)["status"] == "ended"

    def test_off_backend_omits_speaker_step_and_diarizer(
            self, make_engine, fakes):
        created = []
        fakes.modules["meeting.diarize.clustering"].create_diarizer = (
            lambda *args, **kwargs: created.append(True) or fakes.diarizer
        )
        engine = make_engine(cloud_enabled=False, speaker_id_backend="off")
        engine.start()
        assert engine._diarizer is None
        assert created == []
        assert engine.store.with_state(
            lambda s: s.diarization_available
        ) is False
        fin = end_and_wait(engine)
        ids = [step["id"] for step in fin.get("steps") or []]
        assert "speaker_id" not in ids
        assert fin["status"] == "disabled"

    def test_openai_without_consent_skips_honestly(self, make_engine):
        engine = make_engine(
            cloud_enabled=False,
            speaker_id_backend="openai",
            speaker_id_audio_consent=False,
        )
        engine.start()
        fin = end_and_wait(engine)
        steps = {step["id"]: step for step in fin.get("steps") or []}
        assert "speaker_id" in steps
        assert steps["speaker_id"]["status"] == "completed"
        assert "consent" in (steps["speaker_id"].get("detail") or "").lower()

    def test_openai_pass_success(self, make_engine):
        engine = make_engine(
            cloud_enabled=False,
            speaker_id_backend="openai",
            speaker_id_audio_consent=True,
        )
        engine._run_cloud_speaker_pass = lambda **_kw: {
            "ok": True, "skipped": False, "applied": 3, "error": None,
        }
        engine.start()
        fin = end_and_wait(engine)
        steps = {step["id"]: step for step in fin.get("steps") or []}
        assert steps["speaker_id"]["status"] == "completed"
        assert fin["status"] == "completed"

    def test_openai_pass_failure_does_not_break_end(self, make_engine, repo):
        engine = make_engine(
            cloud_enabled=False,
            speaker_id_backend="openai",
            speaker_id_audio_consent=True,
        )

        def boom(**_kw):
            raise RuntimeError("api down")

        engine._run_cloud_speaker_pass = boom
        engine.start()
        fin = end_and_wait(engine)
        steps = {step["id"]: step for step in fin.get("steps") or []}
        assert steps["speaker_id"]["status"] == "failed"
        assert repo.get_meeting(engine.meeting_id)["status"] == "ended"

    def test_openai_model_retired_early_is_skipped(self, make_engine, monkeypatch):
        from services.speech import openai_retirement

        message = openai_retirement.SPEAKER_MODEL_RETIRED_MESSAGE
        monkeypatch.setattr(
            "meeting.diarize.cloud_pass.run_cloud_speaker_pass",
            lambda *args, **kwargs: {
                "ok": False, "retired": True, "applied": 0, "created": 0,
                "error": message,
            },
        )
        engine = make_engine(
            cloud_enabled=False,
            speaker_id_backend="openai",
            speaker_id_audio_consent=True,
        )
        engine.start()
        result = engine._run_cloud_speaker_pass(transcribe_fn=lambda *a, **k: [])
        end_and_wait(engine)
        assert result["ok"] is False
        assert result["skipped"] is True
        assert result["error"] == message

    def test_eligible_end_uploads_once_and_reports_labels(
            self, make_engine, monkeypatch):
        uploads = []
        monkeypatch.setattr(
            "meeting.diarize.cloud_pass.run_cloud_speaker_pass",
            lambda *args, **kwargs: uploads.append(kwargs) or {
                "ok": True, "applied": 2, "created": 1, "windows": 1,
            },
        )
        monkeypatch.setattr(
            "services.cleanup.transcript_cleanup.find_api_key", lambda provider: "sk-test",
        )
        engine = make_engine(
            cloud_enabled=False,
            speaker_id_backend="openai",
            speaker_id_audio_consent=True,
        )
        engine.start()
        end_and_wait(engine)

        assert [call["api_key"] for call in uploads] == ["sk-test"]
        fin = engine.store.with_state(lambda s: s.finalization.to_dict())
        steps = {step["id"]: step for step in fin["steps"]}
        assert steps["speaker_id"]["status"] == "completed"
        assert steps["speaker_id"]["detail"] == "Updated 2 speaker labels"
        assert fin["status"] == "completed"
        assert fin["message"] == (
            "Speaker identification finished. "
            "AI insights are off for this meeting."
        )

    @pytest.mark.parametrize("backend,consent,reason", [
        ("openai", False, "consent"),
        ("local", True, "not set to OpenAI"),
    ])
    def test_refused_gate_never_uploads_or_claims_to(
            self, make_engine, monkeypatch, backend, consent, reason):
        uploads = []
        monkeypatch.setattr(
            "meeting.diarize.cloud_pass.run_cloud_speaker_pass",
            lambda *args, **kwargs: uploads.append(kwargs) or {"ok": True},
        )
        monkeypatch.setattr(
            "services.cleanup.transcript_cleanup.find_api_key", lambda provider: "sk-test",
        )
        engine = make_engine(
            cloud_enabled=False,
            speaker_id_backend=backend,
            speaker_id_audio_consent=consent,
        )
        engine.start()
        announced = []
        result = engine._run_cloud_speaker_pass(
            on_start=lambda: announced.append(True),
        )

        assert uploads == []
        assert announced == []
        assert result["skipped"] is True
        assert reason in result["error"]

class TestAgentToolHost:
    """The live agent acts through the same host as a re-run's agent."""

    def test_live_writes_follow_the_engine_gate(self, make_engine, fakes, repo):
        engine = make_engine(cloud_enabled=True)
        engine.start()
        repo.add_segments([TranscriptSegment(
            segment_id="sg_said", meeting_id=engine.meeting_id, chunk_id=None,
            channel="mic", start_s=0.0, end_s=1.0, text="Ship it Friday",
        )])
        tools = fakes.cores[0].tools

        [landed] = tools.apply_agent_ops([
            {"op": "set_topic", "text": "Launch", "evidence": ["sg_said"]},
        ])
        assert landed.ok
        assert engine.store.snapshot()["topic"]["current"] == "Launch"
        assert tools.segment_exists("sg_said") is True
        assert tools.segment_exists("sg_never") is False

        engine.revoke_agent_writes()
        [refused] = tools.apply_agent_ops([
            {"op": "set_topic", "text": "Too late", "evidence": ["sg_said"]},
        ])
        assert refused.reason == "agent_writes_revoked"
        assert tools.ask_question("Why?", ["sg_said"]).reason == (
            "agent_writes_revoked"
        )
        assert engine.store.snapshot()["topic"]["current"] == "Launch"


def test_engine_module_has_no_dead_recent_text_api():
    """The unused topic-shift buffer is gone (the scheduler reads the DB)."""
    from meeting.engine import MeetingEngine

    assert not hasattr(MeetingEngine, "get_recent_text")


def test_terminal_finalization_adopts_topic_as_title(make_engine):
    engine = make_engine(cloud_enabled=False)
    engine.options.title = ""
    engine.start()
    engine.store.apply("system", "seed", [
        {"op": "set_topic", "text": "Q3 roadmap"},
    ])
    assert engine.store.snapshot()["title"] == ""

    engine._set_finalization(
        "completed",
        "Final insights are ready.",
        emit=False,
    )

    assert engine.store.snapshot()["title"] == "Q3 roadmap"


def test_set_finalization_preserves_card_deferred(make_engine):
    engine = make_engine(cloud_enabled=False)
    engine.start()
    fin = engine.store.with_state(lambda state: state.finalization)
    fin.card_deferred = True
    engine.store.update_runtime_fields(finalization=fin)

    engine._set_finalization(
        "unavailable",
        "Final insights are unavailable.",
        emit=False,
    )

    assert engine.store.with_state(lambda state: state.finalization.card_deferred) is True

class TestDirectAgentCapabilities:
    def test_json_mode_retries_without_response_format(self):
        from unittest.mock import MagicMock

        from meeting.agent.openrouter_direct import DirectOpenRouterAgent

        agent = DirectOpenRouterAgent()
        agent._model = "local-qwen"
        agent._use_json_response_format = True
        agent._tools = MagicMock()
        agent._tools.apply_agent_ops.return_value = []
        client = MagicMock()
        timed = MagicMock()
        client.with_options.return_value = timed

        def _create(**kwargs):
            if "response_format" in kwargs:
                raise RuntimeError("unknown field response_format / json_object")
            return MagicMock(
                choices=[
                    MagicMock(message=MagicMock(content='{"ops": []}'))
                ],
                usage=None,
            )

        timed.chat.completions.create.side_effect = _create
        result = agent._run_json_mode(client, "sys", "user", timeout_s=5)
        assert result.ok is True
        assert agent._use_json_response_format is False
        assert timed.chat.completions.create.call_count == 2


def test_capture_recovery_budget_fits_twelve_seconds():
    import meeting.capture_session as capture_module
    import meeting.capture.soundcard_stream as sc

    # Worst phase: one failed retry interval wait + one poll + SoundCard start.
    worst = (
        float(capture_module.CAPTURE_RETRY_INTERVAL_S)
        + float(capture_module.CAPTURE_WATCHDOG_INTERVAL_S)
        + float(sc._START_TIMEOUT_S)
    )
    assert worst <= float(capture_module.CAPTURE_RECOVERY_BUDGET_S)
    assert float(capture_module.CAPTURE_RECOVERY_BUDGET_S) <= 12.0


def test_background_ready_waits_for_offline_pass(make_engine, fakes, monkeypatch):
    engine = make_engine(cloud_enabled=True, end_redecode=True)
    engine.start()
    entered, released = threading.Event(), threading.Event()

    def offline_pass(**kwargs):
        entered.set()
        assert released.wait(5)
        assert FakeAsr.instances[-1].stops == 0
        return True

    monkeypatch.setattr(engine, "_run_offline_final_pass", offline_pass)
    try:
        engine.end()
        assert entered.wait(5)
        assert not events_of(engine, "background_ready")
        assert not events_of(engine, "asr_released")
    finally:
        released.set()
        engine.wait_for_end()
    kinds = [kind for kind, _ in engine.events]
    assert kinds.index("background_ready") > kinds.index("asr_released")


def test_background_end_persists_report_while_next_meeting_runs(
    make_engine, repo, fakes, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from meeting.agent.scheduler import ConsolidationOutcome
    from services.runtime.meeting import MeetingRuntime

    controller = SimpleNamespace(
        meeting_active=False, restore_local_engine=MagicMock(),
    )
    runtime = MeetingRuntime(controller)
    for name in ("meeting_status_update", "meeting_state_changed", "meeting_server_started",
                 "meeting_error", "past_meetings_refresh_requested"):
        setattr(runtime, name, MagicMock())
    runtime._repo = repo
    old = make_engine(cloud_enabled=True)
    runtime._engine = old
    old.add_listener(lambda kind, payload: runtime._route_engine_event(old, kind, payload))
    old.start()
    entered, released = threading.Event(), threading.Event()

    def consolidate(**kwargs):
        entered.set()
        assert released.wait(10)
        return ConsolidationOutcome(status="completed", message="Report ready")

    fakes.schedulers[0].run_consolidation = consolidate
    worker = None
    try:
        old.end()
        assert entered.wait(5)
        assert runtime.continue_in_background()
        worker = runtime._background_workers[old.meeting_id]
        new = make_engine(cloud_enabled=False)
        runtime._engine = new
        new.add_listener(lambda kind, payload: runtime._route_engine_event(new, kind, payload))
        new.start()
        # Speaker readiness emits status from its own startup thread. Let it
        # settle before observing only the old meeting's completion signals.
        assert new.wait_for_processing(5)
        controller.meeting_active = True
        runtime.meeting_state_changed.reset_mock()
        controller.restore_local_engine.reset_mock()
        released.set()
        worker.join(5)
        assert not worker.is_alive()
        assert new.is_active()
        assert controller.meeting_active is True
        controller.restore_local_engine.assert_not_called()
        for call in runtime.meeting_state_changed.emit.call_args_list:
            assert set(call.args[0]) == {"background_message"}
        stored = repo.get_meeting(old.meeting_id)
        import json
        finalization = json.loads(stored["state_json"])["finalization"]
        assert finalization["status"] == "completed"
        assert finalization["card_deferred"] is True
        assert old._server is None
    finally:
        released.set()
        if worker is not None:
            worker.join(5)


@pytest.mark.parametrize("guard", [False, True])
def test_sparse_redecode_explains_preserved_transcript(make_engine, repo, fakes, guard):
    engine = make_engine(cloud_enabled=True, end_redecode=True,
                         **({"redecode_coverage_guard": True} if guard else {}))
    engine.start()
    meeting_id = engine.meeting_id
    repo.add_segments([TranscriptSegment(
        segment_id="sg_draft", meeting_id=meeting_id, chunk_id=None,
        channel="mic", start_s=0.0, end_s=2.0, text="one two three four five",
    )])
    fakes.asr[0].offline_segments = [TranscriptSegment(
        segment_id="sg_sparse", meeting_id=meeting_id, chunk_id=None,
        channel="mic", start_s=0.0, end_s=2.0, text="one two",
    )]
    engine.end()
    engine.wait_for_end()
    fin = engine.store.with_state(lambda state: state.finalization.to_dict())
    step = next(s for s in fin["steps"] if s["id"] == "redecode")
    assert step["status"] == ("failed" if guard else "completed")
    if guard:
        assert "2 words versus 5" in step["detail"]
        assert "80% coverage threshold" in step["detail"]
    assert [r["id"] for r in repo.get_segments(meeting_id)] == [
        "sg_draft" if guard else "sg_sparse"
    ]


def test_optional_review_starts_after_meeting_is_saved(make_engine, monkeypatch):
    from unittest.mock import Mock
    from meeting.insight_review import CONSENT
    start = Mock(return_value={"ok": True})
    monkeypatch.setattr("meeting.insight_review.start_review", start)
    engine = make_engine(cloud_enabled=True, end_polish=False, end_report=False,
                         insight_review={"enabled": True, "consent": CONSENT})
    engine.start()
    engine.end()
    engine._end_thread.join(3)
    assert not engine._end_thread.is_alive()
    start.assert_called_once_with(engine.store, engine.repository)
    assert engine.store.snapshot()["status"] == "ended"


@pytest.mark.parametrize("end_report", [True, False])
def test_final_highlights_run_after_transcript_edits(make_engine, fakes, end_report):
    engine = make_engine(end_report=end_report)
    engine.start()
    scheduler = fakes.schedulers[0]
    checks = []

    def finalize_highlights():
        assert engine._asr is None
        assert getattr(engine, "_live_signals", None) is None
        assert engine.store.snapshot()["status"] == "ended"
        assert scheduler.polishes == 1
        assert scheduler.consolidations == int(end_report)
        checks.append(True)

    engine._finalize_highlights = finalize_highlights
    engine.end()
    engine._end_thread.join(timeout=10)
    assert not engine._end_thread.is_alive()
    assert checks == [True]


class TestOptionalWebUiAndLiveSignals:
    def test_start_with_web_ui_disabled_skips_server_and_runs_pipeline(
        self, make_engine, fakes
    ):
        engine = make_engine(cloud_enabled=False, web_ui_enabled=False)
        result = engine.start()

        assert result == {
            "meeting_id": engine.meeting_id,
            "url": None,
            "host_url": None,
            "guest_url": None,
        }
        assert fakes.servers == []
        assert engine._server is None
        assert events_of(engine, "server_started") == []
        assert engine.is_active() is True
        assert all(source.is_active() for source in engine._capture.sources)
        assert engine._asr is not None
        assert engine.store is not None

        digests = events_of(engine, "state_changed")
        assert digests
        assert digests[-1]["meeting_id"] == engine.meeting_id
        assert digests[-1]["title"] == "Test meeting"

    def test_live_title_and_user_note_emit_state_changed_and_persist(
        self, make_engine, fakes
    ):
        engine = make_engine(cloud_enabled=False, web_ui_enabled=False)
        engine.start()
        initial_count = len(events_of(engine, "state_changed"))

        assert engine.set_live_title("Weekly Architecture Sync") is True
        digests = events_of(engine, "state_changed")
        assert len(digests) > initial_count
        assert digests[-1]["title"] == "Weekly Architecture Sync"
        assert engine.store.snapshot()["title"] == "Weekly Architecture Sync"

        assert engine.add_live_user_note("   ") is False
        assert engine.add_live_user_note("Confirm Q3 rollout dates") is True
        digests = events_of(engine, "state_changed")
        user_notes = digests[-1]["cards"]["user_notes"]
        assert len(user_notes) == 1
        assert user_notes[0]["text"] == "Confirm Q3 rollout dates"
        assert isinstance(user_notes[0]["data"]["start_s"], float)

    def test_speech_preview_and_chunk_clear_emit_listener_events(
        self, make_engine, repo, fakes
    ):
        engine = make_engine(cloud_enabled=False, web_ui_enabled=False)
        engine.start()

        preview = {
            "channel": "mic",
            "text": "checking live caption",
            "start_s": 0.0,
            "end_s": 1.25,
            "final": False,
        }
        engine._on_speech_preview(preview)
        previews = events_of(engine, "speech_preview")
        assert previews[-1] == preview

        chunk_id = repo.register_chunk(
            meeting_id=engine.meeting_id,
            channel="mic",
            seq=0,
            file_path=os.devnull,
            start_s=0.0,
            duration_s=2.0,
            sample_rate=16000,
        )
        chunk = SpooledChunk(
            chunk_id=chunk_id,
            meeting_id=engine.meeting_id,
            channel="mic",
            seq=0,
            file_path=os.devnull,
            start_s=0.0,
            duration_s=2.0,
            sample_rate=16000,
        )
        seg = TranscriptSegment(
            segment_id="sg_live_1",
            meeting_id=engine.meeting_id,
            chunk_id=chunk_id,
            channel="mic",
            start_s=0.0,
            end_s=2.0,
            text="checking live caption committed",
        )
        engine._on_chunk_result(chunk, [seg])

        previews = events_of(engine, "speech_preview")
        assert previews[-1] == {
            "channel": "mic",
            "text": "",
            "start_s": 0.0,
            "end_s": 2.0,
            "final": True,
        }
        seg_events = events_of(engine, "segments")
        assert seg_events and seg_events[-1]["items"][0]["text"] == "checking live caption committed"

    def test_set_web_ui_enabled_toggles_server_mid_meeting(
        self, make_engine, fakes
    ):
        engine = make_engine(cloud_enabled=False, web_ui_enabled=False)
        engine.start()
        assert fakes.servers == []

        started = engine.set_web_ui_enabled(True)
        assert started is not None
        assert started["meeting_id"] == engine.meeting_id
        assert started["host_url"] == fakes.servers[0].host_url
        assert started["guest_url"] == fakes.servers[0].guest_url
        assert len(fakes.servers) == 1
        assert len(events_of(engine, "server_started")) == 1

        # Calling enable while already running reuses the active server.
        reused = engine.set_web_ui_enabled(True)
        assert reused is not None
        assert reused["host_url"] == fakes.servers[0].host_url
        assert len(fakes.servers) == 1

        assert engine.set_web_ui_enabled(False) is None
        assert fakes.servers[0].stopped is True
        assert engine._server is None
        assert events_of(engine, "server_stopped") == [{"meeting_id": engine.meeting_id}]

