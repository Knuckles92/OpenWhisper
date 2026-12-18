"""Focused tests for MeetingRuntime finalization bridging and guards."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.settings import MeetingSpeakerIdBackend, SettingsKey

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QCoreApplication, QObject, pyqtSignal

from services.runtime.meeting import MeetingRuntime

_RUNTIME_GLOBALS = MeetingRuntime.__init__.__globals__


class _Controller(QObject):
    """Minimal ApplicationController stand-in for MeetingRuntime."""

    status_update = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.meeting_active = False
        self.current_backend = None
        self.recorder = SimpleNamespace(is_recording=False)
        # The engine lease: Meeting Mode consumers release the dictation
        # model before loading their own, and restore it afterwards.
        self.engine_lease = []
        self._engine_released = False

    def release_local_engine(self) -> bool:
        self.engine_lease.append("release")
        self._engine_released = True
        return True

    def restore_local_engine(self) -> None:
        self.engine_lease.append("restore")
        self._engine_released = False


@pytest.fixture
def runtime(qapp, monkeypatch):
    runtime_settings = _RUNTIME_GLOBALS["settings_manager"]
    monkeypatch.setattr(runtime_settings, "save_setting", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        runtime_settings, "get", lambda key, default=False: default
    )
    controller = _Controller()
    rt = MeetingRuntime(controller)
    rt.meeting_engine_event.connect(rt._route_engine_event)
    return rt, controller


class _ClockedEngine:
    """The engine surface status events read: its clock and liveness."""

    def __init__(self):
        from meeting.clock import MeetingClock

        self.clock = MeetingClock()

    def is_active(self):
        return True


def _record_launch(rt, monkeypatch):
    launched = []

    def fake_launch(cloud, *, demo=False, system_audio_policy="auto"):
        launched.append({
            "cloud": cloud,
            "demo": demo,
            "system_audio_policy": system_audio_policy,
        })

    monkeypatch.setattr(rt, "_launch", fake_launch)
    return launched


@pytest.mark.parametrize("action", ["expire", "keep", "replace", "dashboard", "manual"])
def test_call_end_countdown_tracks_only_its_recording(runtime, monkeypatch, action):
    from meeting.call_detection import CallDetectionWatcher
    from meeting.call_detection.adapters import NullAudioActivityAdapter
    from ui_qt.widgets.call_detection_toast import CallDetectionCard

    rt, _ = runtime
    rt._engine = MagicMock()
    rt._engine.is_active.return_value = True
    monkeypatch.setitem(_RUNTIME_GLOBALS, "resolve_meeting_call_auto_stop", lambda: True)
    monkeypatch.setattr(CallDetectionWatcher, "start", lambda self: None)
    rt._start_call_watcher()
    watcher = rt._call_watcher
    watcher._adapter = NullAudioActivityAdapter()
    card = CallDetectionCard()
    rt.meeting_call_end_grace_started.connect(card.present_call_ended)
    rt.meeting_call_end_grace_cancelled.connect(card.cancel_call_ended)
    card.keep_recording_requested.connect(rt.keep_recording_after_call_end)
    # Hold the watcher request until after any concurrent Qt action.
    requests = []
    rt._call_end_stop_requested.connect(requests.append)
    try:
        watcher.notify_meeting_started(app_id="zoom", app_label="Zoom", started_automatically=True)
        watcher.step(now=0)
        watcher.step(now=3)
        assert card.mode == "call_ended"
        if action == "dashboard":
            rt._on_status_event({"status": "ending"})
        elif action == "manual":
            rt.end_meeting()
        else:
            watcher.step(now=33)
            assert len(requests) == 1
            if action == "keep":
                card._close_btn.click()
            elif action == "replace":
                watcher.notify_meeting_stopped()
                watcher.notify_meeting_started(app_id="zoom", app_label="Zoom")
            rt._on_call_end_stop_requested(requests[0])
        # Simulate a long transcription drain before the final ended signal.
        for now in (34, 38, 69):
            watcher.step(now=now)
            assert card.mode == "idle"
        assert rt._engine.end.call_count == int(action in {"expire", "manual"})
    finally:
        card.close()


def test_off_backend_skips_speaker_model_download(runtime, monkeypatch):
    rt, _controller = runtime
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"],
        "load_all_settings",
        lambda: {SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OFF},
    )
    called = []
    monkeypatch.setitem(
        _RUNTIME_GLOBALS,
        "ensure_speaker_model",
        lambda: called.append("download") or "/should-not-use",
    )
    monkeypatch.setitem(
        _RUNTIME_GLOBALS,
        "meeting_agent_payload_dir",
        lambda *args, **kwargs: None,
    )
    options = rt._build_options(False, demo=False)
    assert called == []
    assert options.diarization_model_path is None
    assert options.speaker_id_backend == MeetingSpeakerIdBackend.OFF


def test_launch_reports_starting_without_claiming_active(runtime, monkeypatch):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    worker = MagicMock()
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["threading"],
        "Thread",
        lambda *args, **kwargs: worker,
    )
    rt._starting = True

    rt._launch(False)

    assert controller.meeting_active is False
    assert rt.is_claimed is True
    assert states[-1]["status"] == "starting"
    assert states[-1]["active"] is False
    worker.start.assert_called_once()


def test_build_options_defers_missing_speaker_download(runtime, monkeypatch):
    rt, _controller = runtime
    monkeypatch.setattr(_RUNTIME_GLOBALS["settings_manager"], "load_all_settings",
                        lambda: {SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.LOCAL})
    monkeypatch.setitem(_RUNTIME_GLOBALS, "speaker_model_path", lambda: None)
    downloads = []
    resolver = lambda: downloads.append("download") or "/downloaded/model.onnx"
    monkeypatch.setitem(_RUNTIME_GLOBALS, "ensure_speaker_model", resolver)
    options = rt._build_options(False)
    assert downloads == []
    assert options.diarization_model_path is None
    assert options.diarization_model_resolver is resolver


def test_completed_start_does_not_reactivate_a_cancelled_engine(runtime, monkeypatch):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda payload: states.append(dict(payload)))

    class EndedEngine:
        def __init__(self, *args, **kwargs):
            self._processing_stop = threading.Event()

        def add_listener(self, listener):
            pass

        def start(self):
            self._processing_stop.set()
            return {"host_url": "http://127.0.0.1:8765/host"}

    monkeypatch.setattr("meeting.engine.MeetingEngine", EndedEngine)
    monkeypatch.setattr(rt, "_build_options", lambda *args, **kwargs: object())
    rt._starting = True
    rt._start_worker(False)
    assert not rt._starting
    assert not controller.meeting_active
    assert not any(payload.get("active") for payload in states)


def test_start_worker_failure_rolls_back_active_state(runtime, monkeypatch):
    rt, controller = runtime
    states = []
    errors = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    rt.meeting_error.connect(errors.append)

    class FailingEngine:
        def __init__(self, *args, **kwargs):
            pass

        def add_listener(self, listener):
            self.listener = listener

        def start(self):
            raise RuntimeError("No audio devices could be opened.")

    monkeypatch.setattr("meeting.engine.MeetingEngine", FailingEngine)
    monkeypatch.setattr(rt, "_build_options", lambda *args, **kwargs: object())
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "speaker_model_path", lambda: "/cached/model"
    )
    rt._starting = True
    rt._card_meeting_id = "m_partial"
    rt._finalization = {"status": "pending"}

    rt._start_worker(False)

    assert rt._starting is False
    assert controller.meeting_active is False
    assert rt._engine is None
    assert states[-1] == {
        "active": False,
        "paused": False,
        "status": "failed",
        "dashboard_available": False,
        "finalization": None,
        "meeting_id": None,
    }
    assert rt._card_meeting_id is None
    assert rt._finalization is None
    assert "No audio devices" in errors[-1]
    # The dictation model was freed before start() and must come back: this
    # start failed before any ASR engine existed, so no "asr_released" event
    # will ever arrive to do it.
    assert controller.engine_lease == ["release", "restore"]


def test_start_releases_the_dictation_engine_before_loading_its_own(
    runtime, monkeypatch
):
    """Both models resolve "auto" through the same whisper_model setting.

    Releasing after start() would mean holding two copies of identical
    weights, which is what pushes a small GPU onto the CPU fallback.
    """
    rt, controller = runtime
    order = []

    class RecordingEngine:
        def __init__(self, *args, **kwargs):
            from meeting.clock import MeetingClock

            self.clock = MeetingClock()

        def add_listener(self, listener):
            self.listener = listener

        def start(self):
            order.append("engine.start")
            return {"host_url": "http://127.0.0.1:8765/host"}

    monkeypatch.setattr("meeting.engine.MeetingEngine", RecordingEngine)
    monkeypatch.setattr(rt, "_build_options", lambda *args, **kwargs: object())
    monkeypatch.setattr(rt, "_refresh_past_meetings", lambda: None)
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "speaker_model_path", lambda: "/cached/model"
    )
    controller.release_local_engine = lambda: order.append("release") or True
    rt._starting = True

    rt._start_worker(False)

    assert order == ["release", "engine.start"]
    assert controller.meeting_active is True


def test_remote_meeting_start_does_not_release_local_dictation_model(runtime, monkeypatch):
    from types import SimpleNamespace
    rt, controller = runtime
    engine = MagicMock()
    engine.start.return_value = {"host_url": "http://127.0.0.1:8765/host"}
    monkeypatch.setattr("meeting.engine.MeetingEngine", lambda *a, **kw: engine)
    monkeypatch.setattr(rt, "_build_options", lambda *a, **kw: SimpleNamespace(asr_remote={"host_name": "devbox"}))
    monkeypatch.setattr(rt, "_refresh_past_meetings", lambda: None)
    monkeypatch.setitem(_RUNTIME_GLOBALS, "speaker_model_path", lambda: "/cached/model")
    rt._starting = True
    rt._start_worker(False)
    assert controller.meeting_active
    assert "release" not in controller.engine_lease


def test_remote_meeting_does_not_wait_for_unrelated_local_whisper_load(runtime, monkeypatch):
    rt, controller = runtime
    controller.local_whisper_loading_message = lambda: "Still loading"
    monkeypatch.setitem(_RUNTIME_GLOBALS, "resolve_meeting_asr_source", lambda: "remote")
    launched = _record_launch(rt, monkeypatch)
    rt.start_meeting(cloud_enabled=False)
    assert launched


def test_remote_connection_status_reaches_desktop(runtime):
    rt, controller = runtime
    payloads = []
    rt.meeting_state_changed.connect(payloads.append)
    speech = {"source": "remote", "host": "devbox", "model": "base", "connected": False,
              "message": "Host offline; audio saved locally."}
    rt._engine = _ClockedEngine()
    rt._on_engine_event("status", {"status": "active", "speech": speech})
    assert payloads[-1]["speech"] == speech


def test_nonfatal_engine_error_is_deferred_during_start(runtime):
    rt, controller = runtime
    errors = []
    rt.meeting_error.connect(errors.append)
    rt._starting = True

    rt._on_engine_event(
        "error",
        {"code": "asr_unavailable", "message": "Model is unavailable"},
    )

    assert errors == []
    assert rt._deferred_start_errors == ["Model is unavailable"]


def test_live_chunk_failures_update_the_tab_without_modal_errors(runtime, caplog):
    rt, _ = runtime
    rt._engine = _ClockedEngine()
    rt._engine.meeting_id = "m1"
    errors, updates = [], []
    rt.meeting_error.connect(errors.append)
    rt.meeting_state_changed.connect(updates.append)

    for message in ("Private chunk 1", "Private chunk 2"):
        rt._on_engine_event("error", {"code": "asr_chunk_failed", "message": message})
        assert updates[-1]["transcription_warning"] == {"meeting_id": "m1", "message": message}
    assert errors == []
    assert caplog.text.count("Meeting error: A saved audio segment") == 2

    rt._on_engine_event("error", {"code": "capture_incomplete", "message": "Private path"})
    assert errors == ["Private path"]
    assert "Meeting error: The audio recording is incomplete" in caplog.text
    assert "Private" not in caplog.text


def test_chunk_failure_without_a_live_meeting_still_surfaces_an_error(runtime):
    rt, _ = runtime
    errors = []
    rt.meeting_error.connect(errors.append)
    rt._on_engine_event("error", {"code": "asr_chunk_failed", "message": "Retry saved audio"})
    assert errors == ["Retry saved audio"]


def test_open_dashboard_without_url_surfaces_error(runtime):
    rt, controller = runtime
    errors = []
    statuses = []
    rt.meeting_error.connect(errors.append)
    rt.meeting_status_update.connect(statuses.append)

    rt.open_dashboard()

    assert errors == [
        "No meeting dashboard is available. Start a meeting or open one "
        "from Past Meetings."
    ]
    assert statuses == []


def test_open_dashboard_for_retained_card_uses_archive_path(runtime, monkeypatch):
    rt, _controller = runtime
    opened = []
    rt._card_meeting_id = "m_saved"
    monkeypatch.setattr(rt, "open_past_meeting", opened.append)

    rt.open_dashboard()

    assert opened == ["m_saved"]


def test_finalization_running_blocks_second_meeting_not_claim(runtime):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)

    rt._finalizing = True
    rt._finalization = {"status": "running", "message": "Preparing…"}
    rt._host_url = "http://127.0.0.1:8765/host"

    assert rt.is_claimed is False
    assert rt.is_finalizing is True

    rt.start_meeting(cloud_enabled=False)
    assert any("Final insights are still being prepared" in s for s in statuses)
    assert controller.meeting_active is False


def test_start_demo_meeting_blocked_while_finalizing(runtime):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)

    rt._finalizing = True
    rt.start_demo_meeting(cloud_enabled=True)
    assert any("Final insights are still being prepared" in s for s in statuses)
    assert controller.meeting_active is False


def test_start_meeting_blocked_while_whisper_loading(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    controller.local_whisper_loading_message = (
        lambda: "Whisper engine is still loading..."
    )
    launched = _record_launch(rt, monkeypatch)

    rt.start_meeting(cloud_enabled=False)

    assert launched == []
    assert any("still loading" in s.lower() for s in statuses)


def test_ended_unlocks_active_while_retaining_dashboard(runtime):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))

    rt._host_url = "http://127.0.0.1:8765/host"
    rt._finalizing = True
    rt._finalization = {
        "status": "running",
        "message": "Preparing final insights…",
    }
    controller.meeting_active = True

    rt._on_engine_event("ended", {"status": "ended", "meeting_id": "m1"})

    assert controller.meeting_active is False
    assert rt.is_claimed is False
    assert rt._host_url == "http://127.0.0.1:8765/host"
    assert states
    assert states[-1]["active"] is False
    assert states[-1]["finalization"]["status"] == "running"


def test_terminal_finalization_clears_guard_without_modal(runtime):
    rt, controller = runtime
    errors = []
    states = []
    rt.meeting_error.connect(errors.append)
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))

    rt._finalizing = True
    rt._finalization = {"status": "running", "message": "…"}
    controller.meeting_active = False

    rt._on_engine_event("status", {
        "status": "ended",
        "finalization": {
            "status": "completed",
            "message": "Final insights are ready.",
        },
    })

    assert rt.is_finalizing is False
    assert rt._finalization["status"] == "completed"
    assert errors == []
    assert any(
        (s.get("finalization") or {}).get("status") == "completed"
        for s in states
    )


def test_engine_pause_status_mirrors_onto_the_tab(runtime):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    rt._engine = engine = _ClockedEngine()
    engine.clock.start()

    engine.clock.pause()
    rt._on_engine_event("status", {"status": "paused"})
    engine.clock.resume()
    rt._on_engine_event("status", {"status": "active"})
    rt._on_engine_event("status", {"status": "ending"})

    assert states[0]["paused"] is True
    assert states[1]["paused"] is False
    assert "paused" not in states[2]
    # Dashboard pause and resume carry the engine clock, so the tab neither
    # resets nor counts the paused span.
    for state in states[:2]:
        assert {"elapsed_s", "elapsed_at"} <= state.keys()
    assert "elapsed_s" not in states[2]


def test_failed_finalization_is_non_modal(runtime):
    rt, controller = runtime
    errors = []
    rt.meeting_error.connect(errors.append)

    rt._on_engine_event("status", {
        "status": "ended",
        "finalization": {
            "status": "failed",
            "message": "Final insights failed: boom",
        },
    })

    assert errors == []
    assert rt._finalization["status"] == "failed"
    assert rt.is_finalizing is False


def test_retry_insights_blocked_when_active(runtime):
    rt, controller = runtime
    controller.meeting_active = True
    rt.retry_insights()
    assert rt.is_finalizing is False


def test_retry_insights_runs_and_updates_finalization(runtime, monkeypatch):
    rt, controller = runtime
    controller.meeting_active = False

    fake_engine = MagicMock()
    fake_engine.is_active.return_value = False
    fake_engine.meeting_id = "m_test_123"
    fake_engine.store = MagicMock()
    rt._engine = fake_engine
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = {"id": "m_test_123", "asr_model": "base"}
    rt._repo = fake_repo

    called = []

    def fake_rerun(*args, **kwargs):
        called.append(kwargs)
        return {
            "ok": True,
            "applied": 5,
            "error": None,
            "finalization": {
                "status": "completed",
                "message": "Final insights are ready.",
                "steps": [
                    {
                        "id": "consolidation",
                        "name": "Summary & Action Items",
                        "status": "completed",
                    }
                ],
            },
        }

    monkeypatch.setattr("meeting.refinalize.rerun_finalization", fake_rerun)
    published_completion = threading.Event()
    fake_engine.publish_finalization.side_effect = lambda snapshot: (
        published_completion.set() if snapshot.get("status") == "completed" else None
    )

    rt.retry_insights()
    assert published_completion.wait(5), "retry completion was not published"
    _wait_for_retry(rt)

    assert called
    assert called[0]["from_step"] == "failed"
    assert rt._finalization["status"] == "completed"
    assert "ready" in rt._finalization["message"]
    assert fake_engine.publish_finalization.called
    published = fake_engine.publish_finalization.call_args[0][0]
    assert published["status"] == "completed"
    assert published["message"] == "Final insights are ready."


def test_retry_waits_for_a_run_already_holding_the_meeting(runtime, monkeypatch):
    """A dashboard re-run in progress is neither duplicated nor overwritten."""
    import meeting.refinalize as refinalize

    rt, controller = runtime
    controller.meeting_active = False
    fake_engine = MagicMock()
    fake_engine.is_active.return_value = False
    fake_engine.meeting_id = "m_busy"
    rt._engine = fake_engine
    rt._repo = MagicMock()
    started = []
    monkeypatch.setattr(
        "meeting.refinalize.rerun_finalization",
        lambda *args, **kwargs: started.append(kwargs) or {"ok": True},
    )
    monkeypatch.setattr(refinalize, "_running_meetings", {"m_busy"})
    notes = []
    rt.meeting_status_update.connect(notes.append)

    rt.retry_insights()

    assert rt.is_finalizing is False
    assert started == []
    assert notes == ["Post-meeting steps are already running for this meeting."]
    fake_engine.publish_finalization.assert_not_called()


def test_retry_after_engine_teardown_uses_card_meeting(runtime, monkeypatch):
    rt, controller = runtime
    controller.meeting_active = False
    rt._engine = None
    rt._card_meeting_id = "m_card"
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = {"id": "m_card", "asr_model": "base"}
    fake_repo.list_meetings.return_value = [{"id": "m_other"}]
    rt._repo = fake_repo
    called = []

    def fake_rerun(repository, meeting_id, **kwargs):
        called.append((meeting_id, kwargs.get("from_step")))
        return {
            "ok": True,
            "applied": 1,
            "error": None,
            "finalization": {
                "status": "completed",
                "message": "Final insights are ready.",
                "steps": [],
            },
        }

    monkeypatch.setattr("meeting.refinalize.rerun_finalization", fake_rerun)
    rt.retry_finalization("polish")
    _wait_for_retry(rt)

    assert called == [("m_card", "polish")]
    fake_repo.list_meetings.assert_not_called()


def test_retry_without_card_uses_list_meetings(runtime, monkeypatch):
    rt, controller = runtime
    controller.meeting_active = False
    rt._engine = None
    rt._card_meeting_id = None
    fake_repo = MagicMock()
    fake_repo.list_meetings.return_value = [{"id": "m_latest"}]
    fake_repo.get_meeting.return_value = {"id": "m_latest", "asr_model": "base"}
    rt._repo = fake_repo
    called = []

    def fake_rerun(repository, meeting_id, **kwargs):
        called.append(meeting_id)
        return {
            "ok": True,
            "finalization": {"status": "completed", "message": "ready"},
        }

    monkeypatch.setattr("meeting.refinalize.rerun_finalization", fake_rerun)
    rt.retry_insights()
    _wait_for_retry(rt)

    fake_repo.list_meetings.assert_called_with()
    assert called == ["m_latest"]


def _ended_meeting(meeting_id, *, deferred=False, status="failed", started_at="2026-08-19T18:00:00"):
    import json

    from meeting.state.schema import FinalizationState, MeetingState

    state = MeetingState(
        meeting_id=meeting_id,
        status="ended",
        cloud_enabled=True,
        finalization=FinalizationState(
            status=status,
            message="boom",
            card_deferred=deferred,
        ),
    )
    return {
        "id": meeting_id,
        "status": "ended",
        "started_at": started_at,
        "cloud_enabled": True,
        "state_json": json.dumps(state.to_dict()),
    }


def test_restore_deferred_latest_leaves_idle_and_does_not_hydrate_older(runtime):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    fake_repo = MagicMock()
    fake_repo.list_meetings.return_value = [
        _ended_meeting("m_new", deferred=True),
        _ended_meeting("m_old", deferred=False, started_at="2026-08-18T18:00:00"),
    ]
    rt._repo = fake_repo

    rt._restore_last_finalization_worker()

    assert rt._card_meeting_id is None
    assert rt._finalization is None
    assert states == []


def test_restore_all_deferred_leaves_idle(runtime):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    fake_repo = MagicMock()
    fake_repo.list_meetings.return_value = [
        _ended_meeting("m_a", deferred=True),
        _ended_meeting("m_b", deferred=True),
    ]
    rt._repo = fake_repo

    rt._restore_last_finalization_worker()

    assert rt._card_meeting_id is None
    assert rt._finalization is None
    assert states == []


def test_hydrate_skips_pending_without_steps(runtime):
    rt, controller = runtime
    fake_repo = MagicMock()
    fake_repo.list_meetings.return_value = [
        {
            "id": "m_pending",
            "status": "canceled",
            "cloud_enabled": True,
            "state_json": (
                '{"meeting_id":"m_pending","status":"canceled",'
                '"finalization":{"status":"pending"}}'
            ),
        }
    ]
    rt._repo = fake_repo

    rt._restore_last_finalization_worker()

    assert rt._card_meeting_id is None


def test_defer_persists_flag_and_hides_card(runtime):

    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    meeting = _ended_meeting("m_card")
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = meeting
    persisted = []

    def persist(meeting_id, data):
        persisted.append((meeting_id, data))

    fake_repo.persist_state.side_effect = persist
    rt._repo = fake_repo
    rt._card_meeting_id = "m_card"
    rt._finalization = {"status": "failed", "message": "boom"}

    assert rt.defer_finalization_card() is True
    assert rt._finalization is None
    assert rt._card_meeting_id is None
    assert persisted[0][0] == "m_card"
    assert persisted[0][1]["finalization"]["card_deferred"] is True
    assert persisted[0][1]["finalization"]["status"] == "failed"
    assert states[-1]["finalization"] is None
    fake_repo.get_meeting.assert_called_with("m_card")


def test_defer_completed_card_uses_saved_status(runtime):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    meeting = _ended_meeting("m_done", status="completed")
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = meeting
    persisted = []
    fake_repo.persist_state.side_effect = lambda meeting_id, data: persisted.append(
        (meeting_id, data)
    )
    rt._repo = fake_repo
    rt._card_meeting_id = "m_done"
    rt._finalization = {"status": "completed", "message": "ready"}

    assert rt.defer_finalization_card() is True
    assert rt._finalization is None
    assert persisted[0][1]["finalization"]["card_deferred"] is True
    assert any(
        status == "Meeting saved. Open it from Past Meetings."
        for status in statuses
    )
    assert not any("for later" in status for status in statuses)


def test_begin_start_files_leftover_card(runtime, monkeypatch):
    rt, controller = runtime
    meeting = _ended_meeting("m_card", status="completed")
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = meeting
    persisted = []
    fake_repo.persist_state.side_effect = lambda meeting_id, data: persisted.append(
        (meeting_id, data)
    )
    rt._repo = fake_repo
    rt._card_meeting_id = "m_card"
    rt._finalization = {"status": "completed", "message": "ready"}
    launched = _record_launch(rt, monkeypatch)
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: True)

    rt.start_meeting(False)

    assert persisted[0][1]["finalization"]["card_deferred"] is True
    assert launched == [{"cloud": False, "demo": False, "system_audio_policy": "auto"}]
    assert rt._card_meeting_id is None


def test_defer_refused_while_finalizing(runtime):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    fake_repo = MagicMock()
    rt._repo = fake_repo
    rt._finalizing = True
    rt._card_meeting_id = "m_card"
    rt._finalization = {"status": "running", "message": "Preparing…"}

    assert rt.defer_finalization_card() is False
    fake_repo.persist_state.assert_not_called()
    assert any("still being prepared" in status for status in statuses)


def test_refresh_past_meetings_from_worker_uses_signal(runtime):
    """Opening a deferred meeting must not rebuild Qt widgets on the worker."""
    import threading

    rt, controller = runtime
    refreshed = []
    rt.past_meetings_refresh_requested.connect(lambda: refreshed.append(True))

    def worker():
        rt._refresh_past_meetings()

    thread = threading.Thread(target=worker, name="meeting-history-dashboard")
    thread.start()
    thread.join(timeout=2)
    assert thread.is_alive() is False
    assert refreshed == []
    qapp = QCoreApplication.instance()
    assert qapp is not None
    qapp.processEvents()
    assert refreshed == [True]


def test_retry_finalization_from_worker_uses_signal(runtime, monkeypatch):
    """Retry must not rebuild Qt widgets on the finalization worker."""
    rt, controller = runtime
    controller.meeting_active = False
    rt._engine = None
    rt._card_meeting_id = "m_card"
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = {"id": "m_card", "asr_model": "base"}
    rt._repo = fake_repo
    refreshed = []
    rt.past_meetings_refresh_requested.connect(lambda: refreshed.append(True))

    def fake_rerun(repository, meeting_id, **kwargs):
        return {
            "ok": True,
            "applied": 1,
            "error": None,
            "finalization": {
                "status": "completed",
                "message": "Final insights are ready.",
                "steps": [],
            },
        }

    monkeypatch.setattr("meeting.refinalize.rerun_finalization", fake_rerun)
    rt.retry_finalization("polish")
    _wait_for_retry(rt)

    assert rt.is_finalizing is False
    assert refreshed == []
    qapp = QCoreApplication.instance()
    assert qapp is not None
    qapp.processEvents()
    assert refreshed == [True]


def _speaker_retry_meeting(repo, meeting_id="m_speakers"):
    from datetime import datetime

    from meeting.interfaces import TranscriptSegment
    from meeting.state.schema import FinalizationState, MeetingState

    state = MeetingState(
        meeting_id=meeting_id, status="ended", cloud_enabled=False,
        finalization=FinalizationState(
            status="failed",
            message="Speaker Identification failed.",
            steps=[
                {"id": "speaker_id", "name": "Speaker Identification",
                 "status": "failed", "detail": "api down"},
                {"id": "finalize", "name": "State Finalization",
                 "status": "completed", "detail": "Done"},
            ],
            total_steps=2,
        ),
    )
    repo.create_meeting(
        id=meeting_id, title="Sync", status="ended",
        started_at=datetime.now().isoformat(),
        ended_at=datetime.now().isoformat(),
        host_token="h", guest_token="g", cloud_enabled=False,
        spool_dir="/tmp/spool", state_json=json.dumps(state.to_dict()),
        state_seq=0,
    )
    repo.add_segments([
        TranscriptSegment(
            segment_id="sg_lb", meeting_id=meeting_id, chunk_id=None,
            channel="loopback", start_s=0.0, end_s=2.0, text="hello",
        ),
    ])
    return meeting_id


def _wait_for_retry(rt):
    import time

    for _ in range(250):
        if not rt.is_finalizing:
            return
        time.sleep(0.02)
    raise AssertionError("retry did not finish")


@pytest.mark.parametrize("saved", [
    {SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OPENAI,
     SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: False},
    {SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.LOCAL,
     SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: True},
], ids=["openai-without-consent", "on-device-labels"])
def test_desktop_speaker_retry_never_uploads_when_ineligible(
        runtime, repo, monkeypatch, saved):
    rt, controller = runtime
    controller.meeting_active = False
    rt._engine = None
    rt._repo = repo
    rt._card_meeting_id = _speaker_retry_meeting(repo)
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"], "load_all_settings",
        lambda: dict(saved),
    )
    monkeypatch.setattr(
        "services.cleanup.transcript_cleanup.find_api_key", lambda provider: "sk-test",
    )
    uploads = []
    monkeypatch.setattr(
        "meeting.diarize.cloud_pass.run_cloud_speaker_pass",
        lambda *args, **kwargs: uploads.append(kwargs) or {"ok": True},
    )
    notes = []
    rt.meeting_status_update.connect(notes.append)

    # The Re-run speakers button refuses before starting anything.
    rt.retry_speakers()
    assert rt.is_finalizing is False
    assert notes[-1] in {
        "Audio-upload consent has not been given.",
        "Speaker identification is not set to OpenAI.",
    }

    # Retrying the failed speaker step reaches the pipeline, which skips it.
    rt.retry_finalization("failed")
    _wait_for_retry(rt)

    assert uploads == []
    steps = {step["id"]: step for step in rt._finalization["steps"]}
    assert steps["speaker_id"]["status"] == "completed"
    assert rt._finalization["status"] != "failed"


def test_desktop_speaker_retry_uploads_when_eligible(runtime, repo, monkeypatch):
    rt, controller = runtime
    controller.meeting_active = False
    rt._engine = None
    rt._repo = repo
    rt._card_meeting_id = _speaker_retry_meeting(repo)
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"], "load_all_settings",
        lambda: {
            SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OPENAI,
            SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: True,
        },
    )
    monkeypatch.setattr(
        "services.cleanup.transcript_cleanup.find_api_key", lambda provider: "sk-test",
    )
    uploads = []
    monkeypatch.setattr(
        "meeting.diarize.cloud_pass.run_cloud_speaker_pass",
        lambda *args, **kwargs: uploads.append(kwargs) or {
            "ok": True, "applied": 1,
        },
    )

    rt.retry_speakers()
    _wait_for_retry(rt)

    assert [call["api_key"] for call in uploads] == ["sk-test"]


def test_content_summary_names_what_blocks_a_speaker_rerun(runtime, monkeypatch):
    rt, _controller = runtime
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"], "load_all_settings",
        lambda: {
            SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OPENAI,
            SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: False,
        },
    )
    assert rt._speaker_rerun_fields() == {
        "speaker_rerun_offered": True,
        "speaker_rerun_reason": "Audio-upload consent has not been given.",
    }
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"], "load_all_settings",
        lambda: {SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.LOCAL},
    )
    assert rt._speaker_rerun_fields()["speaker_rerun_offered"] is False


def test_rerun_options_hand_over_the_key_only_when_eligible(monkeypatch):
    from services.ai.meeting_rerun import rerun_options

    monkeypatch.setattr(
        "services.cleanup.transcript_cleanup.find_api_key", lambda provider: "sk-test",
    )
    refused = rerun_options({}, {
        SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OPENAI,
        SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: False,
    })
    allowed = rerun_options({}, {
        SettingsKey.MEETING_SPEAKER_ID_BACKEND: MeetingSpeakerIdBackend.OPENAI,
        SettingsKey.MEETING_AUDIO_UPLOAD_CONSENT_GIVEN: True,
    })

    assert refused["speaker_api_key"] == ""
    assert refused["speaker_audio_consent"] is False
    assert allowed["speaker_api_key"] == "sk-test"
    assert allowed["speaker_id_backend"] == MeetingSpeakerIdBackend.OPENAI


def test_show_past_meeting_hydrates_without_opening_browser(runtime, monkeypatch):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    meeting = _ended_meeting("m_saved", deferred=True)
    meeting["title"] = ""
    meeting["started_at"] = "2025-01-02T09:30:00"
    meeting["ended_at"] = "2025-01-02T10:12:00"
    meeting["paused_total_s"] = 120
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = meeting
    fake_repo.persist_state.side_effect = lambda *args, **kwargs: None
    rt._repo = fake_repo
    opened = []
    monkeypatch.setattr(
        "services.runtime.meeting.webbrowser.open",
        lambda url: opened.append(url),
    )

    rt.show_past_meeting("m_saved")

    assert opened == []
    assert rt._card_meeting_id == "m_saved"
    assert states[-1]["meeting_id"] == "m_saved"
    assert states[-1]["display_title"]
    assert states[-1]["started_at"] == "2025-01-02T09:30:00"


def test_open_report_targets_history_report_view(runtime, monkeypatch):
    rt, _controller = runtime
    called = []

    def fake_open(meeting_id, *, view=""):
        called.append((meeting_id, view))

    rt._card_meeting_id = "m_done"
    monkeypatch.setattr(rt, "open_past_meeting", fake_open)

    rt.open_report()

    assert called == [("m_done", "report")]


def test_show_past_meeting_refuses_while_live(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    controller.meeting_active = True
    fake_repo = MagicMock()
    rt._repo = fake_repo
    opened = []
    monkeypatch.setattr(
        "services.runtime.meeting.webbrowser.open",
        lambda url: opened.append(url),
    )

    rt.show_past_meeting("m_saved")

    assert opened == []
    fake_repo.get_meeting.assert_not_called()
    assert statuses == ["Finish the current meeting first."]


def test_open_past_meeting_reveals_without_persisting_deferral(runtime):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    meeting = _ended_meeting("m_saved", deferred=True)
    fake_repo = MagicMock()
    fake_repo.get_meeting.return_value = meeting
    persisted = []
    fake_repo.persist_state.side_effect = lambda meeting_id, data: persisted.append(
        (meeting_id, data)
    )
    rt._repo = fake_repo

    assert rt._hydrate_finalization_card(meeting, reveal=True) is True
    assert rt._card_meeting_id == "m_saved"
    assert states[-1]["finalization"]["card_deferred"] is False
    assert persisted == []


def test_cloud_start_without_consent_emits_and_does_not_launch(runtime, monkeypatch):
    rt, controller = runtime
    launched = _record_launch(rt, monkeypatch)
    consents = []
    rt.meeting_consent_requested.connect(lambda: consents.append(True))
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: False)

    rt.start_meeting(cloud_enabled=True)

    assert consents == [True]
    assert launched == []
    assert rt._consent_pending_kind == "start"
    assert rt.is_claimed is True
    assert controller.meeting_active is False


def test_brief_survives_the_consent_round_trip(runtime, monkeypatch):
    """The consent dialog suspends the start; the typed brief must outlast it."""
    rt, _ = runtime
    _record_launch(rt, monkeypatch)
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: False)
    brief = "Flag anything about the Q3 budget."

    rt.start_meeting(cloud_enabled=True, intent=brief)
    rt.on_consent_result(True)

    assert rt._build_options(True).intent == brief


def test_a_later_meeting_does_not_inherit_the_previous_brief(runtime, monkeypatch):
    """Each start rewrites the pending brief, including back to empty."""
    rt, _ = runtime
    _record_launch(rt, monkeypatch)

    rt.start_meeting(cloud_enabled=False, intent="Yesterday's brief.")
    # The real _launch releases the start claim on the worker thread; the
    # fake one cannot, so release it here to reach a second genuine start.
    rt._starting = False
    rt.start_meeting(cloud_enabled=False)

    assert rt._build_options(False).intent == ""


def test_demo_start_without_consent_uses_start_demo_kind(runtime, monkeypatch):
    rt, controller = runtime
    _record_launch(rt, monkeypatch)
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: False)

    rt.start_demo_meeting(cloud_enabled=True)

    assert rt._consent_pending_kind == "start_demo"
    assert rt.is_claimed is True


@pytest.mark.parametrize("kind,starting,granted,demo", [
    ("start", True, False, False),
    ("start", True, True, False),
    ("start_demo", False, True, True),
], ids=["declined-starts-transcript-only", "granted", "granted-demo"])
def test_consent_result_launches_with_the_answered_cloud_choice(
    runtime, monkeypatch, kind, starting, granted, demo,
):
    rt, controller = runtime
    launched = _record_launch(rt, monkeypatch)
    rt._starting = starting
    rt._consent_pending_kind = kind

    rt.on_consent_result(granted)

    assert launched == [{"cloud": granted, "demo": demo, "system_audio_policy": "auto"}]
    assert rt._consent_pending_kind is None


def test_start_without_cloud_skips_consent(runtime, monkeypatch):
    rt, controller = runtime
    launched = _record_launch(rt, monkeypatch)
    consents = []
    rt.meeting_consent_requested.connect(lambda: consents.append(True))

    rt.start_meeting(cloud_enabled=False)

    assert consents == []
    assert launched == [{"cloud": False, "demo": False, "system_audio_policy": "auto"}]
    assert rt._consent_pending_kind is None


def test_start_with_consent_already_given_launches_cloud(runtime, monkeypatch):
    rt, controller = runtime
    launched = _record_launch(rt, monkeypatch)
    consents = []
    rt.meeting_consent_requested.connect(lambda: consents.append(True))
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: True)

    rt.start_meeting(cloud_enabled=True)

    assert consents == []
    assert launched == [{"cloud": True, "demo": False, "system_audio_policy": "auto"}]


def test_remembered_cloud_on_prompts_when_consent_missing(runtime, monkeypatch):
    rt, controller = runtime
    launched = _record_launch(rt, monkeypatch)
    consents = []
    rt.meeting_consent_requested.connect(lambda: consents.append(True))

    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"], "load_all_settings",
        lambda: {SettingsKey.MEETING_CLOUD_LAST_ENABLED: True},
    )
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: False)

    rt.start_meeting()

    assert consents == [True]
    assert launched == []
    assert rt._consent_pending_kind == "start"


def test_second_start_during_consent_is_blocked(runtime, monkeypatch):
    rt, controller = runtime
    launched = _record_launch(rt, monkeypatch)
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: False)
    rt.start_meeting(cloud_enabled=True)

    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    rt.start_meeting(cloud_enabled=False)

    assert launched == []
    assert any("already in progress" in s for s in statuses)
    assert rt._consent_pending_kind == "start"


def test_toggle_cloud_without_consent_reprompts(runtime, monkeypatch):
    rt, controller = runtime
    consents = []
    states = []
    rt.meeting_consent_requested.connect(lambda: consents.append(True))
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: False)

    rt.toggle_cloud(True)

    assert consents == [True]
    assert rt._consent_pending_kind == "toggle"
    assert states == []


def test_toggle_cloud_with_consent_applies(runtime, monkeypatch):
    rt, controller = runtime
    states = []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    monkeypatch.setattr(rt, "_cloud_consent_given", lambda: True)

    rt.toggle_cloud(True)

    assert rt._consent_pending_kind is None
    assert any(s.get("cloud_enabled") is True for s in states)


def test_recovery_scan_emits_dead_sessions(runtime, monkeypatch):
    rt, controller = runtime
    found = []
    rt.meeting_recovery_found.connect(found.append)
    meetings = [{"id": "m_dead", "status": "active"}]
    monkeypatch.setattr(rt, "_repository", lambda: object())
    monkeypatch.setattr(
        "meeting.recovery.find_recoverable_meetings",
        lambda repository: meetings,
    )

    rt._recovery_scan_worker()

    assert found == [meetings]


def test_recovery_scan_silent_when_none(runtime, monkeypatch):
    rt, controller = runtime
    found = []
    failures = []
    rt.meeting_recovery_found.connect(found.append)
    rt.meeting_recovery_scan_failed.connect(failures.append)
    monkeypatch.setattr(rt, "_repository", lambda: object())
    monkeypatch.setattr(
        "meeting.recovery.find_recoverable_meetings",
        lambda repository: [],
    )

    rt._recovery_scan_worker()

    assert found == []
    assert failures == []


def test_recovery_scan_failure_is_visible_and_retryable(runtime, monkeypatch, qapp):
    rt, controller = runtime
    found, failures = [], []
    rt.meeting_recovery_found.connect(found.append)
    rt.meeting_recovery_scan_failed.connect(failures.append)
    monkeypatch.setattr(rt, "_repository", lambda: object())

    def fail(_repository):
        raise OSError("database unavailable")

    monkeypatch.setattr("meeting.recovery.find_recoverable_meetings", fail)
    rt._recovery_scan_worker()
    assert found == []
    assert failures and "database unavailable" in failures[-1]
    assert "Retry" in failures[-1]

    monkeypatch.setattr(
        "meeting.recovery.find_recoverable_meetings",
        lambda _repository: [{"id": "m_saved"}],
    )
    rt.retry_recovery_scan()
    deadline = time.monotonic() + 2
    while not found and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert found == [[{"id": "m_saved"}]]


def test_finalize_recovered_passes_meeting_dict(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    errors = []
    rt.meeting_status_update.connect(statuses.append)
    rt.meeting_error.connect(errors.append)
    meeting = {"id": "m_dead"}
    repo = SimpleNamespace(get_meeting=lambda meeting_id: meeting)
    called = []

    def fake_finalize(repository, row, asr_model="auto", asr_language="auto",
                      on_progress=None, model_lease=None):
        called.append({
            "repository": repository,
            "meeting_id": row["id"],
            "asr_language": asr_language,
            "model_lease": model_lease,
        })
        return True

    monkeypatch.setattr(rt, "_repository", lambda: repo)
    monkeypatch.setattr("meeting.recovery.finalize_meeting", fake_finalize)
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "resolve_meeting_language", lambda settings: "en"
    )

    rt._finalize_recovered_worker("m_dead")

    assert called[0]["meeting_id"] == "m_dead"
    assert called[0]["repository"] is repo
    assert called[0]["asr_language"] == "en"
    # Recovery loads a Whisper model of its own, so it must be handed the
    # lease that frees the dictation engine first.
    acquire, release = called[0]["model_lease"]
    assert acquire == controller.release_local_engine
    assert release == controller.restore_local_engine
    assert "finalized" in statuses[-1].lower()
    assert errors == []


def test_finalize_recovered_hands_off_to_the_retry_pipeline(runtime, monkeypatch):
    rt, _controller = runtime
    meeting = {"id": "m_dead", "spool_dir": "/spool/m_dead", "cloud_enabled": True}
    monkeypatch.setattr(
        rt, "_repository",
        lambda: SimpleNamespace(get_meeting=lambda meeting_id: meeting),
    )
    monkeypatch.setattr(
        "meeting.recovery.finalize_meeting", lambda *args, **kwargs: True,
    )
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "resolve_meeting_end_redecode", lambda settings: True,
    )
    retried = []
    monkeypatch.setattr(
        rt, "retry_finalization",
        lambda step, meeting_id=None: retried.append((step, meeting_id)),
    )

    rt._finalize_recovered_worker("m_dead")

    assert retried == [("redecode", "m_dead")]


def test_finalize_recovered_keeps_incomplete_capture_warning(runtime, monkeypatch):
    rt, controller = runtime
    meeting = {"id": "m_gap", "status": "needs_recovery", "spool_dir": "/saved"}
    repo = SimpleNamespace(get_meeting=lambda meeting_id: dict(meeting))
    monkeypatch.setattr(rt, "_repository", lambda: repo)

    def finish_transcription(*_args, **_kwargs):
        meeting["status"] = "failed"
        return True

    monkeypatch.setattr(
        "meeting.recovery.finalize_meeting", finish_transcription,
    )
    statuses, retried = [], []
    rt.meeting_status_update.connect(statuses.append)
    monkeypatch.setattr(
        rt, "retry_finalization",
        lambda *args, **kwargs: retried.append((args, kwargs)),
    )
    rt._finalize_recovered_worker("m_gap")
    assert "audio remains incomplete" in statuses[-1]
    assert retried == []


@pytest.mark.parametrize(
    "meeting, redecode, polish, report, expected",
    [
        ({"spool_dir": "/s", "cloud_enabled": False}, True, True, True, "redecode"),
        ({"spool_dir": "", "cloud_enabled": False}, True, True, True, None),
        ({"spool_dir": "/s", "cloud_enabled": True}, False, True, True, "polish"),
        ({"spool_dir": "/s", "cloud_enabled": True}, False, False, True, "consolidation"),
        ({"spool_dir": "/s", "cloud_enabled": True}, False, False, False, None),
    ],
)
def test_recovered_follow_up_matches_live_end_settings(
    monkeypatch, meeting, redecode, polish, report, expected,
):
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "resolve_meeting_end_redecode", lambda s: redecode,
    )
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "resolve_meeting_end_polish", lambda s: polish,
    )
    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "resolve_meeting_end_report", lambda s: report,
    )
    assert MeetingRuntime._recovered_follow_up_step(meeting, {}) == expected


def test_finalize_recovered_reports_failure(runtime, monkeypatch):
    rt, controller = runtime
    errors = []
    rt.meeting_error.connect(errors.append)
    repo = SimpleNamespace(get_meeting=lambda meeting_id: {"id": meeting_id})
    monkeypatch.setattr(rt, "_repository", lambda: repo)
    monkeypatch.setattr(
        "meeting.recovery.finalize_meeting",
        lambda *args, **kwargs: False,
    )

    rt._finalize_recovered_worker("m_dead")

    assert errors
    assert "could not finalize" in errors[-1].lower()


def test_discard_recovered_deletes_meeting_data(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    repo = object()
    deleted = []

    def fake_delete(repository, meeting_id, root):
        deleted.append((repository, meeting_id, root))

    monkeypatch.setattr(rt, "_repository", lambda: repo)
    monkeypatch.setattr(
        "meeting.persist.data_lifecycle.delete_meeting_data", fake_delete
    )

    rt._discard_recovered_worker("m_dead")

    assert deleted[0][0] is repo
    assert deleted[0][1] == "m_dead"
    assert "discarded" in statuses[-1].lower()


def test_copy_past_meeting_transcript_exports_text(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    meeting = {
        "id": "m_copy",
        "title": "Planning",
        "started_at": "2025-01-02T09:30:00",
        "state_json": json.dumps({"title": "Planning", "participants": {}}),
    }
    repo = SimpleNamespace(
        get_meeting=lambda meeting_id: meeting,
        get_segments=lambda meeting_id: [
            {"text": "Hello team", "start_s": 0.0, "channel": "mic"},
        ],
    )
    monkeypatch.setattr(rt, "_repository", lambda: repo)

    text = rt.copy_past_meeting_transcript("m_copy")

    assert "Hello team" in text
    assert "Planning" in text


def test_copy_past_meeting_transcript_empty(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    repo = SimpleNamespace(
        get_meeting=lambda meeting_id: {"id": meeting_id, "state_json": "{}"},
        get_segments=lambda meeting_id: [],
    )
    monkeypatch.setattr(rt, "_repository", lambda: repo)

    assert rt.copy_past_meeting_transcript("m_empty") is None
    assert any("no transcript" in s.lower() for s in statuses)


def test_delete_past_meeting_refuses_while_live(runtime):
    rt, controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)
    controller.meeting_active = True
    rt._engine = SimpleNamespace(meeting_id="m_live")

    rt.delete_past_meeting("m_live")

    assert any("finish the current meeting" in s.lower() for s in statuses)


def test_delete_past_meeting_hides_card_and_deletes(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    refreshed = []
    rt.meeting_status_update.connect(statuses.append)
    rt.past_meetings_refresh_requested.connect(lambda: refreshed.append(True))
    deleted = []

    def fake_delete(repository, meeting_id, root, *, delete_spool=True):
        deleted.append((meeting_id, delete_spool))

    monkeypatch.setattr(rt, "_repository", lambda: object())
    monkeypatch.setattr(
        "meeting.persist.data_lifecycle.delete_meeting_data", fake_delete
    )
    rt._card_meeting_id = "m_old"

    rt._delete_past_meeting_worker("m_old")

    assert deleted == [("m_old", True)]
    assert rt._card_meeting_id is None
    assert any("deleted" in s.lower() for s in statuses)


def test_delete_past_meeting_can_keep_recordings(runtime, monkeypatch):
    rt, controller = runtime
    deleted = []

    def fake_delete(repository, meeting_id, root, *, delete_spool=True):
        deleted.append((meeting_id, delete_spool))

    monkeypatch.setattr(rt, "_repository", lambda: object())
    monkeypatch.setattr(
        "meeting.persist.data_lifecycle.delete_meeting_data", fake_delete
    )

    rt._delete_past_meeting_worker("m_keep", delete_recordings=False)

    assert deleted == [("m_keep", False)]


def test_clear_past_meetings_skips_live_id_and_hides_card(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    cleared = []
    rt.meeting_status_update.connect(statuses.append)
    controller.meeting_active = True
    rt._engine = SimpleNamespace(meeting_id="m_live")
    rt._card_meeting_id = "m_old"

    def fake_clear(repository, root, *, delete_spools, skip_ids):
        cleared.append((delete_spools, set(skip_ids)))

    monkeypatch.setattr(rt, "_repository", lambda: object())
    monkeypatch.setattr(
        "meeting.persist.data_lifecycle.clear_meetings", fake_clear
    )

    rt._clear_past_meetings_worker(False)

    assert cleared == [(False, {"m_live"})]
    assert rt._card_meeting_id is None
    assert statuses[-1] == "Meetings cleared"


def test_clear_past_meetings_with_recordings_status(runtime, monkeypatch):
    rt, controller = runtime
    statuses = []
    refreshed = []
    rt.meeting_status_update.connect(statuses.append)
    rt.past_meetings_refresh_requested.connect(
        lambda: refreshed.append(True)
    )

    def fake_clear(repository, root, *, delete_spools, skip_ids):
        assert delete_spools is True
        assert set(skip_ids) == set()

    monkeypatch.setattr(rt, "_repository", lambda: object())
    monkeypatch.setattr(
        "meeting.persist.data_lifecycle.clear_meetings", fake_clear
    )

    rt._clear_past_meetings_worker(True)

    assert refreshed == [True]
    assert statuses[-1] == "Meetings and recordings cleared"




@pytest.fixture
def background_meeting(runtime, monkeypatch):
    import threading

    rt, controller = runtime
    released = threading.Event()
    engine = MagicMock()
    engine.meeting_id = "m_background"
    engine.is_active.return_value = False
    engine.wait_for_end.side_effect = lambda: released.wait(10)
    engine.store.with_state.return_value = {"status": "completed", "steps": []}
    rt._engine = engine
    rt._card_meeting_id = engine.meeting_id
    rt._finalizing = True
    rt._finalization = {"status": "running"}
    rt._background_ready = True
    monkeypatch.setattr(rt, "_persist_card_deferred", MagicMock(return_value=True))
    yield rt, controller, engine, released
    with rt._lock:
        workers = list(rt._background_workers.values())
    released.set()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive()


def test_background_handoff_keeps_work_running_and_allows_start(
    background_meeting, monkeypatch
):
    rt, controller, engine, _ = background_meeting
    launched = _record_launch(rt, monkeypatch)
    states = []
    rt.meeting_state_changed.connect(states.append)

    assert rt.continue_in_background() is True
    assert rt.continue_in_background() is False
    assert rt._engine is None
    assert rt.is_finalizing is False
    assert rt._card_meeting_id is None
    assert rt._background_engines == {engine.meeting_id: engine}
    engine.shutdown.assert_not_called()
    assert states[-1]["dashboard_available"] is False
    assert "1 meeting" in states[-1]["background_message"]

    rt.start_meeting(False)
    assert len(launched) == 1


def test_background_handoff_waits_for_local_model_release(background_meeting):
    rt, _, engine, _ = background_meeting
    rt._background_ready = False

    assert rt.continue_in_background() is False
    assert rt._engine is engine
    assert rt.is_finalizing is True
    rt._persist_card_deferred.assert_not_called()


def test_background_handoff_persistence_failure_keeps_card(background_meeting):
    rt, _, engine, _ = background_meeting
    rt._persist_card_deferred.return_value = False

    assert rt.continue_in_background() is False
    assert rt._engine is engine
    assert rt._card_meeting_id == engine.meeting_id
    assert not rt._background_engines


@pytest.mark.parametrize("status,steps,attention", [
    ("completed", [], False),
    ("failed", [], True),
    ("running", [], True),
    ("completed", [{"status": "failed"}], True),
])
def test_background_outcome_does_not_replace_new_meeting(
    background_meeting, qapp, status, steps, attention
):
    rt, controller, old, released = background_meeting
    old.store.with_state.return_value = {"status": status, "steps": steps}
    assert rt.continue_in_background()
    worker = rt._background_workers[old.meeting_id]
    current = MagicMock()
    current.meeting_id = "m_new"
    current.is_active.return_value = True
    rt._engine = current
    controller.meeting_active = True
    states, errors, urls = [], [], []
    rt.meeting_state_changed.connect(states.append)
    rt.meeting_error.connect(errors.append)
    rt.meeting_server_started.connect(urls.append)
    for kind, payload in [
        ("status", {"status": "ended", "finalization": {"status": "failed"}}),
        ("ended", {"status": "ended"}),
        ("asr_released", {}),
        ("background_ready", {}),
        ("error", {"message": "old error"}),
        ("server_started", {"host_url": "old-url"}),
    ]:
        rt._route_engine_event(old, kind, payload)
    assert not states and not errors and not urls
    assert controller.engine_lease == []

    released.set()
    worker.join(5)
    qapp.processEvents()
    assert not worker.is_alive()
    assert controller.meeting_active is True
    assert rt._engine is current
    assert rt._finalization is None
    assert rt._card_meeting_id is None
    assert all(set(state) == {"background_message"} for state in states)
    assert ("needs attention" in states[-1]["background_message"]) is attention
    assert not rt._background_engines
    old.shutdown.assert_called_once()


def test_background_history_does_not_hydrate_or_delete_running_job(
    background_meeting, monkeypatch
):
    rt, _, engine, _ = background_meeting
    assert rt.continue_in_background()
    rt._repo = MagicMock()
    rt._repo.get_meeting.return_value = _ended_meeting(engine.meeting_id)
    monkeypatch.setattr(rt, "_meeting_content_summary", lambda *a, **kw: {})
    assert not rt._hydrate_finalization_card(_ended_meeting(engine.meeting_id), reveal=True)
    assert rt._card_meeting_id is None
    delete = MagicMock()
    clear = MagicMock()
    monkeypatch.setattr("meeting.persist.data_lifecycle.delete_meeting_data", delete)
    monkeypatch.setattr("meeting.persist.data_lifecycle.clear_meetings", clear)
    rt.delete_past_meeting(engine.meeting_id)
    rt._delete_past_meeting_worker(engine.meeting_id)
    rt._clear_past_meetings_worker(True)
    delete.assert_not_called()
    assert engine.meeting_id in clear.call_args.kwargs["skip_ids"]


def test_events_queued_before_background_handoff_are_discarded(
    background_meeting, qapp
):
    import threading

    rt, controller, old, _ = background_meeting
    queued = threading.Thread(target=lambda: rt.meeting_engine_event.emit(
        old, "ended", {"status": "ended"}
    ))
    queued.start()
    queued.join(5)
    assert rt.continue_in_background()
    current = MagicMock()
    current.is_active.return_value = True
    rt._engine = current
    controller.meeting_active = True
    states = []
    rt.meeting_state_changed.connect(states.append)
    qapp.processEvents()
    assert controller.meeting_active is True
    assert states == []


def test_open_background_meeting_reuses_its_processing_dashboard(
    background_meeting, monkeypatch
):
    rt, _, old, _ = background_meeting
    rt._host_url = "http://127.0.0.1:8765/h/background"
    assert rt.continue_in_background()
    rt._repo = MagicMock()
    rt._repo.get_meeting.return_value = _ended_meeting(old.meeting_id)
    opened = []
    monkeypatch.setattr("services.runtime.meeting.webbrowser.open", opened.append)
    rt._open_past_meeting_worker(old.meeting_id)
    assert opened == ["http://127.0.0.1:8765/h/background"]
    assert rt._archive_dashboard is None
    assert rt._card_meeting_id is None


def test_voice_feedback_reaches_no_desktop_surface(runtime, caplog):
    """The dashboard owns command acknowledgements; the desktop shows none.

    Both once drew the same bubble bottom-center, the desktop one always on
    top, so every acknowledgement appeared twice and drifted out of phase.
    """
    rt, controller = runtime
    current = object()
    rt._engine = current
    states, statuses, errors = [], [], []
    rt.meeting_state_changed.connect(states.append)
    rt.meeting_status_update.connect(statuses.append)
    rt.meeting_error.connect(errors.append)
    feedback = {"seq": 1, "phase": "heard", "message": "Heard you"}
    with caplog.at_level(logging.DEBUG):
        rt._route_engine_event(current, "voice_feedback", feedback)
    assert not states and not statuses and not errors
    # Handled deliberately, not by falling through to the unknown-event branch.
    assert "Unhandled meeting engine event" not in caplog.text


@pytest.fixture
def retry_publication(runtime, monkeypatch):
    import meeting.refinalize as refinalize

    rt, controller = runtime
    engine = MagicMock()
    engine.meeting_id = "m_retry_order"
    engine.is_active.return_value = False
    rt._engine = engine
    rt._card_meeting_id = engine.meeting_id
    rt._repo = MagicMock()
    rt._repo.get_meeting.return_value = {
        "id": engine.meeting_id, "status": "ended", "asr_model": "mock",
    }
    monkeypatch.setattr("services.ai.meeting_rerun.rerun_options", lambda meeting: {})
    monkeypatch.setattr(rt, "_meeting_content_summary", lambda *args, **kwargs: {})
    monkeypatch.setattr(rt, "_wake_record_sync", lambda *args: None)
    monkeypatch.setattr(rt, "_model_lease", lambda: None)
    monkeypatch.setattr(refinalize, "_running_meetings", set())
    workers = []
    releases = []
    states = []
    notes = []
    rt.meeting_state_changed.connect(lambda payload: states.append(dict(payload)))
    rt.meeting_status_update.connect(notes.append)

    def publish(snapshot):
        rt._queue_engine_event(engine, "status", {
            "status": "ended", "finalization": dict(snapshot),
        })
        return True

    engine.publish_finalization.side_effect = publish

    def tracked_thread(*args, **kwargs):
        worker = threading.Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setitem(_RUNTIME_GLOBALS, "threading", SimpleNamespace(Thread=tracked_thread))
    yield SimpleNamespace(
        rt=rt, engine=engine, workers=workers, releases=releases,
        refinalize=refinalize, states=states, notes=notes,
    )
    for release in releases:
        release.set()
    for worker in workers:
        worker.join(5)
        assert not worker.is_alive(), "retry worker did not finish"
    QCoreApplication.instance().processEvents()


def _retry_result(message="First retry completed"):
    return {"ok": True, "finalization": {"status": "completed", "message": message}}


@pytest.mark.parametrize("with_engine", [False, True])
@pytest.mark.parametrize("terminal_progress", [False, True])
def test_retry_holds_busy_until_terminal_publication(
    retry_publication, monkeypatch, qapp, with_engine, terminal_progress,
):
    p = retry_publication
    if not with_engine:
        p.rt._engine = None
    entered, release = threading.Event(), threading.Event()
    p.releases.append(release)
    original = p.rt._publish_finalization
    terminal_count = 0

    def gated_publish(meeting_id, finalization, **kwargs):
        nonlocal terminal_count
        if finalization.get("status") == "completed":
            terminal_count += 1
            if terminal_count == (2 if terminal_progress else 1):
                entered.set()
                assert release.wait(5), "terminal publication barrier timed out"
        return original(meeting_id, finalization, **kwargs)

    monkeypatch.setattr(p.rt, "_publish_finalization", gated_publish)

    @p.refinalize._one_run_per_meeting
    def pipeline(*args, **kwargs):
        if terminal_progress:
            kwargs["progress_cb"](_retry_result()["finalization"])
        return _retry_result()

    monkeypatch.setattr(p.refinalize, "rerun_finalization", pipeline)
    p.rt.retry_insights()
    assert entered.wait(5)
    qapp.processEvents()
    assert p.refinalize.is_running(p.engine.meeting_id)
    assert p.rt.is_finalizing
    assert p.rt.meeting_busy(p.engine.meeting_id)
    p.rt.retry_insights()
    assert len(p.workers) == 1

    release.set()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    qapp.processEvents()
    assert not p.rt.is_finalizing
    assert not p.rt.meeting_busy(p.engine.meeting_id)
    assert p.states[-1]["finalization"]["status"] == "completed"
    if with_engine:
        assert p.engine.publish_finalization.call_args.args[0]["status"] == "completed"


@pytest.mark.parametrize("with_engine", [False, True])
@pytest.mark.parametrize("terminal_progress", [False, True])
def test_queued_old_retry_completion_cannot_finish_new_retry(
    retry_publication, monkeypatch, qapp, with_engine, terminal_progress,
):
    p = retry_publication
    if not with_engine:
        p.rt._engine = None
    second_running, release_second = threading.Event(), threading.Event()
    p.releases.append(release_second)
    callbacks = []

    @p.refinalize._one_run_per_meeting
    def pipeline(*args, **kwargs):
        callbacks.append(kwargs["progress_cb"])
        run = len(callbacks)
        if run == 1 and terminal_progress:
            kwargs["progress_cb"](_retry_result()["finalization"])
        if run == 2:
            second_running.set()
            assert release_second.wait(5), "second retry barrier timed out"
        return _retry_result(f"Retry {run} completed")

    monkeypatch.setattr(p.refinalize, "rerun_finalization", pipeline)
    p.rt.retry_insights()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    assert not p.rt.is_finalizing
    # Leave the first worker's Qt events queued until the second retry starts.
    p.rt.retry_insights()
    assert second_running.wait(5)
    states_before = len(p.states)
    notes_before = len(p.notes)
    qapp.processEvents()
    assert all(
        state["finalization"]["status"] == "running"
        for state in p.states[states_before:]
    )
    assert not any("completed" in note for note in p.notes[notes_before:])
    assert p.rt.is_finalizing
    assert p.rt._finalization["status"] == "running"
    assert p.refinalize.is_running(p.engine.meeting_id)
    assert p.states[-1]["finalization"]["status"] == "running"

    states_before = len(p.states)
    publications_before = p.engine.publish_finalization.call_count
    callbacks[0](_retry_result("Late first retry callback")["finalization"])
    qapp.processEvents()
    assert p.engine.publish_finalization.call_count == publications_before
    assert len(p.states) == states_before
    assert p.rt.is_finalizing

    release_second.set()
    p.workers[1].join(5)
    assert not p.workers[1].is_alive()
    qapp.processEvents()
    assert not p.rt.is_finalizing
    assert p.rt._finalization["message"] == "Retry 2 completed"
    assert p.states[-1]["finalization"]["message"] == "Retry 2 completed"


def test_retry_failure_releases_ownership_after_publishing(
    retry_publication, monkeypatch, qapp,
):
    p = retry_publication

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic retry failure")

    monkeypatch.setattr(p.refinalize, "rerun_finalization", fail)
    p.rt.retry_insights()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    qapp.processEvents()
    assert not p.rt.is_finalizing
    assert not p.rt.meeting_busy(p.engine.meeting_id)
    assert p.states[-1]["finalization"]["status"] == "failed"
    assert "synthetic retry failure" in p.states[-1]["finalization"]["message"]

    monkeypatch.setattr(p.refinalize, "rerun_finalization", lambda *args, **kwargs: _retry_result())
    p.rt.retry_insights()
    p.workers[1].join(5)
    assert not p.workers[1].is_alive()
    qapp.processEvents()
    assert not p.rt.is_finalizing
    assert p.states[-1]["finalization"]["status"] == "completed"


@pytest.mark.parametrize("with_engine", [False, True])
def test_retry_keeps_shared_claim_through_publication(
    retry_publication, monkeypatch, qapp, with_engine,
):
    p = retry_publication
    if not with_engine:
        p.rt._engine = None
    entered, release = threading.Event(), threading.Event()
    p.releases.append(release)
    original = p.rt._publish_finalization

    def publish(meeting_id, finalization, **kwargs):
        if finalization.get("status") == "completed":
            entered.set()
            assert release.wait(5), "publication barrier timed out"
        return original(meeting_id, finalization, **kwargs)

    monkeypatch.setattr(p.rt, "_publish_finalization", publish)

    @p.refinalize._one_run_per_meeting
    def pipeline(*args, **kwargs):
        return _retry_result()

    monkeypatch.setattr(p.refinalize, "rerun_finalization", pipeline)
    p.rt.retry_insights()
    assert entered.wait(5)
    with pytest.raises(p.refinalize.FinalizationBusyError):
        pipeline(p.rt._repo, p.engine.meeting_id)
    assert p.rt.meeting_busy(p.engine.meeting_id)
    release.set()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    qapp.processEvents()
    assert not p.refinalize.is_running(p.engine.meeting_id)
    assert pipeline(p.rt._repo, p.engine.meeting_id)["ok"]


@pytest.mark.parametrize("with_engine", [False, True])
def test_new_dashboard_claim_discards_queued_desktop_completion(
    retry_publication, monkeypatch, qapp, with_engine,
):
    p = retry_publication
    if not with_engine:
        p.rt._engine = None
    callbacks = []

    @p.refinalize._one_run_per_meeting
    def pipeline(*args, **kwargs):
        callbacks.append(kwargs["progress_cb"])
        return _retry_result()

    monkeypatch.setattr(p.refinalize, "rerun_finalization", pipeline)
    p.rt.retry_insights()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    dashboard_claim = p.refinalize.FinalizationClaim(p.engine.meeting_id)
    try:
        states_before = len(p.states)
        publications_before = p.engine.publish_finalization.call_count
        qapp.processEvents()
        callbacks[0](_retry_result("Late desktop callback")["finalization"])
        qapp.processEvents()
        assert len(p.states) == states_before
        assert p.engine.publish_finalization.call_count == publications_before
        assert p.rt.meeting_busy(p.engine.meeting_id)
    finally:
        dashboard_claim.release()


def test_failed_retry_publication_releases_shared_claim(
    retry_publication, monkeypatch, qapp,
):
    p = retry_publication
    original = p.rt._publish_finalization

    def publish(meeting_id, finalization, **kwargs):
        if finalization.get("status") == "completed":
            raise RuntimeError("synthetic publication failure")
        return original(meeting_id, finalization, **kwargs)

    monkeypatch.setattr(p.rt, "_publish_finalization", publish)
    monkeypatch.setattr(p.refinalize, "rerun_finalization", lambda *args, **kwargs: _retry_result())
    p.rt.retry_insights()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    qapp.processEvents()
    assert not p.rt.is_finalizing
    assert not p.rt.meeting_busy(p.engine.meeting_id)
    assert not p.refinalize.is_running(p.engine.meeting_id)
    assert p.states[-1]["finalization"]["status"] == "completed"
    claim = p.refinalize.FinalizationClaim(p.engine.meeting_id)
    claim.release()


def test_lost_retry_admission_does_not_queue_an_unowned_snapshot(
    retry_publication, monkeypatch, qapp,
):
    p = retry_publication
    original_claim = p.refinalize.FinalizationClaim
    competing = []

    def lose_admission(meeting_id):
        competing.append(original_claim(meeting_id))
        raise p.refinalize.FinalizationBusyError("another dashboard won admission")

    monkeypatch.setattr(p.refinalize, "FinalizationClaim", lose_admission)
    monkeypatch.setattr(p.rt, "_stored_finalization", lambda meeting_id: _retry_result()["finalization"])
    p.rt.retry_insights()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    assert len(competing) == 1
    competing[0].release()
    newer = original_claim(p.engine.meeting_id)
    try:
        qapp.processEvents()
        p.engine.publish_finalization.assert_not_called()
        p.engine.allow_agent_writes.assert_not_called()
        p.engine.revoke_agent_writes.assert_not_called()
        assert not any("finalization" in state for state in p.states)
        assert p.rt.meeting_busy(p.engine.meeting_id)
    finally:
        newer.release()


def test_progress_after_retry_returns_cannot_reopen_finished_run(
    retry_publication, monkeypatch, qapp,
):
    p = retry_publication
    callbacks = []

    def pipeline(*args, **kwargs):
        callbacks.append(kwargs["progress_cb"])
        return _retry_result()

    monkeypatch.setattr(p.refinalize, "rerun_finalization", pipeline)
    p.rt.retry_insights()
    p.workers[0].join(5)
    assert not p.workers[0].is_alive()
    qapp.processEvents()
    publications_before = p.engine.publish_finalization.call_count
    callbacks[0]({"status": "running", "message": "Late progress"})
    qapp.processEvents()
    assert p.engine.publish_finalization.call_count == publications_before
    assert not p.rt.is_finalizing
    assert p.states[-1]["finalization"]["status"] == "completed"


def test_saved_meeting_editor_reuses_retained_store(runtime, repo, monkeypatch):
    from meeting.refinalize import FinalizationClaim
    from meeting.stored import open_store
    from tests.helpers import make_meeting

    rt, _ = runtime
    monkeypatch.setattr(rt, "_repo", repo)
    meeting_id = make_meeting(repo)
    with pytest.raises(ValueError, match="Finish or recover"):
        rt.load_meeting_editor(meeting_id)
    repo.update_meeting(meeting_id, status="ended")
    row = repo.get_meeting(meeting_id)
    store = open_store(repo, meeting_id, row, historical=True)
    rt._archive_dashboard = SimpleNamespace(meeting_id=meeting_id, store=store)
    rt._card_meeting_id = meeting_id
    received = []
    rt.meeting_state_changed.connect(received.append)
    from services.remote_records.sync import record_sync

    edited = []
    woken = []
    monkeypatch.setattr(
        record_sync,
        "_instance",
        SimpleNamespace(
            record_edited=lambda kind, record_id: edited.append((kind, record_id)),
            wake=lambda: woken.append(True),
        ),
    )
    with rt.meeting_editor(meeting_id) as (load, save):
        assert rt.meeting_in_use(meeting_id)
        page = load(None)
        pending_retry = FinalizationClaim(meeting_id)
        try:
            with pytest.raises(ValueError, match="current work"):
                save(page.revision, [{"op": "set_title", "text": "Review"}])
        finally:
            pending_retry.release()
        save(page.revision, [{"op": "set_title", "text": "Review"}])
    assert store.snapshot()["title"] == "Review"
    assert received[-1]["display_title"] == "Review"
    assert edited == [("meeting", meeting_id)]
    assert woken == [True]


def test_start_with_web_ui_disabled_succeeds_and_emits_initial_stage_data(
    runtime, monkeypatch
):
    from meeting.clock import MeetingClock
    from meeting.engine import MeetingEngineOptions

    rt, controller = runtime
    states, errors, digests, live_segments = [], [], [], []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    rt.meeting_error.connect(errors.append)
    rt.meeting_live_digest.connect(lambda d: digests.append(dict(d)))
    rt.meeting_live_segments.connect(lambda s: live_segments.append(dict(s)))

    class LiteEngine:
        def __init__(self, options, repository=None):
            self.options = options
            self.clock = MeetingClock()
            self.meeting_id = "m_lite"
            self.store = SimpleNamespace(
                with_state=lambda fn: fn(SimpleNamespace(participants={})),
            )

        def add_listener(self, listener):
            self.listener = listener

        def start(self):
            return {
                "meeting_id": self.meeting_id,
                "url": None,
                "host_url": None,
                "guest_url": None,
            }

        def live_state_digest(self):
            return {
                "meeting_id": self.meeting_id,
                "title": "Lite Sync",
                "topic": "",
                "rolling_summary": "",
                "participants": {},
                "cards": {"user_notes": []},
            }

        def get_transcript(self):
            return [
                {
                    "id": "sg_1",
                    "start_s": 0.0,
                    "end_s": 1.5,
                    "channel": "mic",
                    "text": "Hello from demo",
                }
            ]

    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"],
        "load_all_settings",
        lambda: {SettingsKey.MEETING_WEB_UI_ENABLED: False},
    )
    monkeypatch.setattr("meeting.engine.MeetingEngine", LiteEngine)
    monkeypatch.setattr(
        rt,
        "_build_options",
        lambda *args, **kwargs: MeetingEngineOptions(web_ui_enabled=False),
    )
    monkeypatch.setattr(rt, "_refresh_past_meetings", lambda: None)
    monkeypatch.setitem(_RUNTIME_GLOBALS, "speaker_model_path", lambda: "/cached/model")

    rt._starting = True
    rt._start_worker(False, demo=True)

    assert errors == []
    assert controller.meeting_active is True
    assert states[-1]["active"] is True
    assert states[-1]["web_ui_enabled"] is False
    assert states[-1]["dashboard_available"] is False
    assert digests and digests[-1]["title"] == "Lite Sync"
    assert live_segments and live_segments[-1]["replace"] is True
    assert live_segments[-1]["items"][0]["speaker"] == "Me"
    assert live_segments[-1]["items"][0]["text"] == "Hello from demo"


def test_toggle_web_ui_pre_meeting_and_mid_meeting(runtime, monkeypatch, qapp):
    rt, controller = runtime
    saved_settings = []
    monkeypatch.setattr(
        _RUNTIME_GLOBALS["settings_manager"],
        "save_setting",
        lambda key, val: saved_settings.append((key, val)),
    )
    states, statuses, server_events = [], [], []
    rt.meeting_state_changed.connect(lambda p: states.append(dict(p)))
    rt.meeting_status_update.connect(statuses.append)
    rt.meeting_server_started.connect(lambda p: server_events.append(dict(p)))

    # Pre-meeting toggle persists and updates status without touching an engine.
    rt.toggle_web_ui(True)
    assert saved_settings[-1] == (SettingsKey.MEETING_WEB_UI_ENABLED, True)
    assert states[-1] == {"web_ui_enabled": True}
    assert statuses[-1] == "Web UI on for next meeting"

    rt.toggle_web_ui(False)
    assert saved_settings[-1] == (SettingsKey.MEETING_WEB_UI_ENABLED, False)
    assert states[-1] == {"web_ui_enabled": False}
    assert statuses[-1] == "Web UI off — meetings open in OpenWhisper"

    # Mid-meeting toggle spins up and tears down the engine's web server.
    started_event = threading.Event()
    stopped_event = threading.Event()
    workers = []

    def tracked_thread(*args, **kwargs):
        worker = threading.Thread(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setitem(
        _RUNTIME_GLOBALS, "threading", SimpleNamespace(Thread=tracked_thread)
    )

    class ToggleEngine:
        meeting_id = "m_toggle"

        def is_active(self):
            return True

        def set_web_ui_enabled(self, enabled):
            if enabled:
                rt._queue_engine_event(
                    self,
                    "server_started",
                    {
                        "url": "http://127.0.0.1:9100",
                        "host_url": "http://127.0.0.1:9100/h/abc",
                        "guest_url": "http://127.0.0.1:9100/g/def",
                    },
                )
                started_event.set()
                return {"meeting_id": self.meeting_id, "host_url": "http://127.0.0.1:9100/h/abc"}
            rt._queue_engine_event(self, "server_stopped", {"meeting_id": self.meeting_id})
            stopped_event.set()
            return None

    rt._engine = ToggleEngine()
    controller.meeting_active = True

    try:
        # Clicking open_dashboard() while active with no URL starts the Web UI.
        rt.open_dashboard()
        assert started_event.wait(5)
        assert len(workers) == 1
        workers[0].join(5)
        assert not workers[0].is_alive()
        qapp.processEvents()
        assert rt._host_url == "http://127.0.0.1:9100/h/abc"
        assert rt._guest_url == "http://127.0.0.1:9100/g/def"
        assert server_events and server_events[-1]["host_url"] == "http://127.0.0.1:9100/h/abc"

        rt.toggle_web_ui(False)
        assert stopped_event.wait(5)
        assert len(workers) == 2
        workers[1].join(5)
        assert not workers[1].is_alive()
        qapp.processEvents()
        assert rt._host_url is None
        assert rt._guest_url is None
        assert any(
            s.get("dashboard_available") is False and s.get("web_ui_enabled") is False
            for s in states
        )
        assert "Web UI stopped — continuing in OpenWhisper" in statuses
    finally:
        for worker in workers:
            worker.join(5)


def test_live_engine_events_bridge_segments_preview_digest_and_capture(runtime):
    from meeting.state.schema import MeetingState, Participant
    from meeting.state.store import MeetingStateStore

    rt, _controller = runtime
    segments_out, previews_out, digests_out, states_out = [], [], [], []
    rt.meeting_live_segments.connect(segments_out.append)
    rt.meeting_speech_preview.connect(previews_out.append)
    rt.meeting_live_digest.connect(digests_out.append)
    rt.meeting_state_changed.connect(states_out.append)

    state = MeetingState(meeting_id="m_live")
    state.participants["p_alice"] = Participant(id="p_alice", display_name="Alice")
    engine = _ClockedEngine()
    engine.meeting_id = "m_live"
    engine.store = MeetingStateStore(state)
    rt._engine = engine

    rt._on_engine_event(
        "segments",
        {
            "items": [
                {
                    "id": "sg_1",
                    "start_s": 1.0,
                    "end_s": 3.0,
                    "channel": "loopback",
                    "speaker_participant_id": "p_alice",
                    "text": "Let's ship Friday",
                }
            ]
        },
    )
    assert segments_out[-1] == {
        "items": [
            {
                "id": "sg_1",
                "start_s": 1.0,
                "end_s": 3.0,
                "speaker": "Alice",
                "channel": "loopback",
                "text": "Let's ship Friday",
            }
        ],
        "replace": False,
    }

    rt._on_engine_event(
        "segments",
        {"items": [], "removed_ids": ["sg_1"]},
    )
    assert segments_out[-1]["replace"] is True

    preview = {"channel": "mic", "text": "sounds good", "start_s": 3.0, "end_s": 4.0, "final": False}
    rt._on_engine_event("speech_preview", preview)
    assert previews_out[-1] == preview

    digest = {"meeting_id": "m_live", "title": "Release Prep", "topic": "Launch"}
    rt._on_engine_event("state_changed", digest)
    assert digests_out[-1] == digest
    assert states_out[-1] == {"title": "Release Prep"}

    capture = {"mic_available": True, "loopback_available": True, "message": ""}
    rt._on_engine_event("status", {"status": "active", "capture": capture})
    assert states_out[-1]["capture"] == capture


def test_copy_live_or_past_transcript(runtime, monkeypatch):
    rt, _controller = runtime
    statuses = []
    rt.meeting_status_update.connect(statuses.append)

    class LiveEngine:
        meeting_id = "m_live_copy"

        def __init__(self, segments):
            self._segments = segments
            self.store = SimpleNamespace(
                snapshot=lambda: {"title": "Live Sync", "participants": {}}
            )

        def is_active(self):
            return True

        def get_transcript(self):
            return list(self._segments)

    rt._repo = SimpleNamespace(get_meeting=lambda mid: {"id": mid, "title": "Live Sync"})
    rt._engine = LiveEngine([])
    assert rt.copy_live_or_past_transcript() is None
    assert statuses[-1] == "No transcript to copy yet"

    rt._engine = LiveEngine([{"text": "Action item one", "start_s": 1.0, "channel": "mic"}])
    text = rt.copy_live_or_past_transcript()
    assert text is not None
    assert "Live Sync" in text
    assert "Action item one" in text

    past_calls = []
    monkeypatch.setattr(
        rt,
        "copy_past_meeting_transcript",
        lambda mid: past_calls.append(mid) or "PAST TEXT",
    )
    assert rt.copy_live_or_past_transcript("m_old") == "PAST TEXT"
    assert past_calls == ["m_old"]


def test_read_meeting_document_and_enriched_content_summary(runtime, repo):
    from datetime import datetime
    from meeting.interfaces import TranscriptSegment
    from meeting.state.schema import CardItem, MeetingState

    rt, _controller = runtime
    rt._repo = repo

    # 1. Meeting with intelligence + segments -> 3 pages
    state = MeetingState(
        meeting_id="m_full",
        title="Quarterly Review",
        status="ended",
        rolling_summary="Agreed to ship v2 next week.",
    )
    state.cards["user_notes"].append(CardItem(id="it_1", card="user_notes", text="Check pricing"))
    state.cards["action_items"].append(CardItem(id="it_2", card="action_items", text="Send recap"))
    state.cards["decisions"].append(CardItem(id="it_3", card="decisions", text="Ship Tuesday"))
    repo.create_meeting(
        id="m_full",
        title="Quarterly Review",
        status="ended",
        started_at=datetime.now().isoformat(),
        ended_at=datetime.now().isoformat(),
        host_token="h",
        guest_token="g",
        cloud_enabled=True,
        spool_dir="",
        state_json=json.dumps(state.to_dict()),
        state_seq=1,
    )
    repo.add_segments([
        TranscriptSegment(
            segment_id="sg_1",
            meeting_id="m_full",
            chunk_id=None,
            channel="mic",
            start_s=0.0,
            end_s=2.0,
            text="Let us ship v2 on Tuesday.",
        ),
    ])

    doc = rt.read_meeting_document("m_full")
    assert doc is not None
    assert doc["meeting_id"] == "m_full"
    assert doc["title"] == "Quarterly Review"
    assert [p["label"] for p in doc["pages"]] == [
        "Summary & Notes",
        "Transcript",
        "Full Document",
    ]
    assert "Agreed to ship v2 next week." in doc["pages"][0]["text"]
    assert doc["pages"][1]["raw"] is not None
    assert "Let us ship v2 on Tuesday." in doc["pages"][1]["raw"]

    summary = rt._meeting_content_summary("m_full")
    assert summary["segment_count"] == 1
    assert summary["summary_preview"] == "Agreed to ship v2 next week."
    assert "Let us ship v2 on Tuesday." in summary["transcript_preview"]
    assert summary["note_count"] == 1
    assert summary["action_count"] == 1
    assert summary["decision_count"] == 1

    # 2. Transcript-only meeting -> 1 Transcript page
    repo.create_meeting(
        id="m_tx_only",
        title="Quick Call",
        status="ended",
        started_at=datetime.now().isoformat(),
        ended_at=datetime.now().isoformat(),
        host_token="h2",
        guest_token="g2",
        cloud_enabled=False,
        spool_dir="",
        state_json=json.dumps(MeetingState(meeting_id="m_tx_only", title="Quick Call").to_dict()),
        state_seq=0,
    )
    repo.add_segments([
        TranscriptSegment(
            segment_id="sg_tx",
            meeting_id="m_tx_only",
            chunk_id=None,
            channel="mic",
            start_s=0.0,
            end_s=1.0,
            text="Just a quick hello.",
        ),
    ])
    tx_doc = rt.read_meeting_document("m_tx_only")
    assert [p["label"] for p in tx_doc["pages"]] == ["Transcript"]
    assert tx_doc["pages"][0]["raw"] is not None

    # 3. Notes-only meeting (no segments) -> 1 Summary & Notes page
    notes_only_state = MeetingState(
        meeting_id="m_notes_only",
        title="Notes Only",
        rolling_summary="Brief summary without audio.",
    )
    repo.create_meeting(
        id="m_notes_only",
        title="Notes Only",
        status="ended",
        started_at=datetime.now().isoformat(),
        ended_at=datetime.now().isoformat(),
        host_token="h3",
        guest_token="g3",
        cloud_enabled=True,
        spool_dir="",
        state_json=json.dumps(notes_only_state.to_dict()),
        state_seq=0,
    )
    notes_doc = rt.read_meeting_document("m_notes_only")
    assert [p["label"] for p in notes_doc["pages"]] == ["Summary & Notes"]


def test_app_control_start_meeting_forwards_web_ui(monkeypatch):
    from services.automation import app_control_ext as ext

    monkeypatch.setattr(
        ext.settings_manager,
        "load_all_settings",
        lambda: {
            SettingsKey.MEETING_CLOUD_LAST_ENABLED: False,
            SettingsKey.MEETING_CLOUD_CONSENT_GIVEN: True,
            SettingsKey.MEETING_WEB_UI_ENABLED: False,
        },
    )

    calls = []

    class FakeSignal:
        def connect(self, fn):
            pass

        def disconnect(self, fn):
            pass

    class FakeRuntime:
        is_finalizing = False
        is_claimed = False
        is_active = False
        meeting_status_update = FakeSignal()

        def start_meeting(self, **kwargs):
            calls.append(kwargs)
            self.is_claimed = True

    controller = SimpleNamespace(
        meeting_runtime=FakeRuntime(),
        is_meeting_active=lambda: False,
        recorder=SimpleNamespace(is_recording=False),
        transcription_runtime=SimpleNamespace(has_active_job=False),
    )

    res_default = ext.start_meeting(controller, title="Standup")
    assert res_default["started"] is True
    assert res_default["web_ui"] is False
    assert "web_ui_enabled" not in calls[-1]

    controller.meeting_runtime.is_claimed = False
    res_override = ext.start_meeting(controller, title="Demo", web_ui=True)
    assert res_override["web_ui"] is True
    assert calls[-1]["web_ui_enabled"] is True

