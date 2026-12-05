"""
Tests for meeting web auth: role resolve, host-only ops, token compare,
export token stripping, and the re-run-insights in-flight guard.
"""
import json
import threading

import pytest

from meeting.web.auth import (
    ROLE_GUEST,
    ROLE_HOST,
    generate_token,
    generate_token_pair,
    resolve_role,
)
from meeting.web.ws import WsHub
from tests.fakes.meeting_web import GUEST_TOKEN, HOST_TOKEN, FakeWebEngine, FakeWebRepo

@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from meeting.web.api import create_app

    engine = FakeWebEngine()
    repo = FakeWebRepo()
    hub = WsHub(engine, repo)
    app = create_app(engine, repo, hub)
    with TestClient(app) as tc:
        yield tc, engine, repo

class TestResolveRole:
    def test_host_and_guest_match(self):
        assert resolve_role(HOST_TOKEN, HOST_TOKEN, GUEST_TOKEN) == ROLE_HOST
        assert resolve_role(GUEST_TOKEN, HOST_TOKEN, GUEST_TOKEN) == ROLE_GUEST

    def test_wrong_token_rejected(self):
        assert resolve_role("nope", HOST_TOKEN, GUEST_TOKEN) is None
        assert resolve_role("", HOST_TOKEN, GUEST_TOKEN) is None
        assert resolve_role(None, HOST_TOKEN, GUEST_TOKEN) is None

    def test_host_preferred_when_tokens_collide(self):
        # Same string presented: host checked first
        assert resolve_role("same", "same", "same") == ROLE_HOST

    def test_generate_tokens_are_distinct(self):
        a, b = generate_token_pair()
        assert a != b
        assert len(generate_token()) >= 32

class TestCloudConsent:
    @pytest.fixture(autouse=True)
    def _no_settings_writes(self, monkeypatch):
        import meeting.web.api as api_mod

        self.saved = []
        monkeypatch.setattr(api_mod, "_remember_cloud_choice", self.saved.append)
        self.api_mod = api_mod

    def test_enable_without_desktop_consent_is_refused(self, client, monkeypatch):
        tc, engine, _ = client
        monkeypatch.setattr(self.api_mod, "_cloud_consent_given", lambda: False)

        r = tc.post("/api/meeting/cloud", params={"token": HOST_TOKEN},
                    json={"enabled": True})

        assert r.status_code == 403
        assert "consent" in r.json()["detail"]
        assert getattr(engine, "cloud_calls", []) == []
        assert self.saved == []

    def test_enable_with_consent_and_disable_always_allowed(
            self, client, monkeypatch):
        tc, engine, _ = client
        monkeypatch.setattr(self.api_mod, "_cloud_consent_given", lambda: True)
        assert tc.post("/api/meeting/cloud", params={"token": HOST_TOKEN},
                       json={"enabled": True}).status_code == 200

        monkeypatch.setattr(self.api_mod, "_cloud_consent_given", lambda: False)
        assert tc.post("/api/meeting/cloud", params={"token": HOST_TOKEN},
                       json={"enabled": False}).status_code == 200

        assert engine.cloud_calls == [True, False]
        assert self.saved == [True, False]


class TestDashboardPage:
    def _client(self, monkeypatch, dist_dir):
        from fastapi.testclient import TestClient
        import meeting.web.api as api_mod

        monkeypatch.setattr(api_mod, "_webui_dist_dir", lambda: str(dist_dir))
        engine, repo = FakeWebEngine(), FakeWebRepo()
        return TestClient(api_mod.create_app(engine, repo, WsHub(engine, repo)))

    def test_serves_the_built_bundle(self, monkeypatch, tmp_path):
        (tmp_path / "index.html").write_text("<div id=root></div>", encoding="utf-8")
        with self._client(monkeypatch, tmp_path) as tc:
            r = tc.get(f"/m/{GUEST_TOKEN}")
        assert r.status_code == 200
        assert r.text == "<div id=root></div>"

    def test_missing_bundle_says_how_to_build_it(self, monkeypatch, tmp_path):
        with self._client(monkeypatch, tmp_path / "missing") as tc:
            r = tc.get(f"/m/{HOST_TOKEN}")
            rejected = tc.get("/m/not-a-token")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        assert "npm run build --prefix webui" in r.text
        assert rejected.status_code == 403


class TestHostOnlyAuthz:
    def test_guest_cannot_list_meetings(self, client):
        tc, _, _ = client
        r = tc.get("/api/meetings", params={"token": GUEST_TOKEN})
        assert r.status_code == 403
        assert r.json()["detail"] == "host only"

    def test_host_can_list_meetings(self, client):
        tc, _, _ = client
        r = tc.get("/api/meetings", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        assert r.json()["meetings"][0]["id"] == "m_test"
        assert r.json()["meetings"][0]["display_title"] == "Auth Test"
        assert r.json()["meetings"][0]["has_audio"] is True
        assert r.json()["meetings"][0]["can_rerun_speakers"] is True
        # Tokens must not leak in public meeting payloads
        assert "host_token" not in r.json()["meetings"][0]
        assert "guest_token" not in r.json()["meetings"][0]

    def test_meeting_list_uses_topic_when_no_title_was_set(self, client):
        tc, _, repo = client
        repo._meetings = [{
            "id": "m_history",
            "title": "",
            "status": "ended",
            "started_at": "2026-01-02T00:00:00",
            "state_json": '{"topic":{"current":"Quarterly roadmap"}}',
        }]

        response = tc.get("/api/meetings", params={"token": HOST_TOKEN})

        assert response.status_code == 200
        meeting = response.json()["meetings"][0]
        assert meeting["title"] == ""
        assert meeting["display_title"] == "Quarterly roadmap"
        assert "state_json" not in meeting
        assert "finalization_status" in meeting
        assert "finalization_deferred" in meeting

    def test_meeting_list_exposes_compact_finalization_fields(self, client):
        tc, _, repo = client
        repo._meetings = [{
            "id": "m_saved",
            "title": "Saved meeting",
            "status": "ended",
            "started_at": "2026-01-02T00:00:00",
            "cloud_enabled": True,
            "state_json": (
                '{"meeting_id":"m_saved","status":"ended","cloud_enabled":true,'
                '"finalization":{"status":"failed","message":"interrupted",'
                '"card_deferred":true}}'
            ),
        }]

        response = tc.get("/api/meetings", params={"token": HOST_TOKEN})

        assert response.status_code == 200
        meeting = response.json()["meetings"][0]
        assert meeting["finalization_status"] == "failed"
        assert meeting["finalization_deferred"] is True
        assert meeting["insights_pill"] == "Saved for later"
        assert meeting["insights_tone"] == "warning"
        assert "state_json" not in meeting
        assert "steps" not in meeting
        assert "host_token" not in meeting

    def test_meeting_list_exposes_duration_and_digest(self, client):
        tc, _, repo = client
        repo._meetings = [{
            "id": "m_digest",
            "title": "Scope review",
            "status": "ended",
            "started_at": "2026-01-02T09:00:00Z",
            "ended_at": "2026-01-02T09:50:00Z",
            "paused_total_s": 180,
            "state_json": json.dumps({
                "participants": {
                    "p2": {"id": "p2", "display_name": "Maya Chen", "kind": "guest",
                           "created_at": "2026-01-02T09:01:00Z"},
                    "me": {"id": "me", "display_name": "Me", "kind": "me",
                           "created_at": "2026-01-02T09:05:00Z"},
                },
                "cards": {
                    "decisions": [{"id": "d1", "status": "confirmed"},
                                  {"id": "d2", "status": "removed"}],
                    "action_items": [{"id": "a1", "status": "proposed"},
                                     {"id": "a2", "status": "edited"}],
                    "risks": [],
                },
                "questions": [{"id": "q1", "status": "open"},
                              {"id": "q2", "status": "resolved"}],
            }),
        }]

        meeting = tc.get("/api/meetings", params={"token": HOST_TOKEN}).json()["meetings"][0]

        assert meeting["duration_s"] == 50 * 60 - 180
        digest = meeting["digest"]
        assert digest["decisions"] == 1, "removed cards are not counted"
        assert digest["action_items"] == 2
        assert digest["risks"] == 0
        assert digest["open_questions"] == 1
        assert digest["participant_count"] == 2
        assert [p["id"] for p in digest["participants"]] == ["me", "p2"], "me leads"
        assert "state_json" not in meeting

    def test_meeting_list_survives_corrupt_snapshot(self, client):
        tc, _, repo = client
        repo._meetings = [{
            "id": "m_corrupt", "title": "Broken", "status": "ended",
            "started_at": "not a date", "state_json": "{not json",
        }]

        response = tc.get("/api/meetings", params={"token": HOST_TOKEN})

        assert response.status_code == 200
        meeting = response.json()["meetings"][0]
        assert meeting["duration_s"] is None
        assert "digest" not in meeting

    def test_guest_cannot_end_meeting(self, client):
        tc, engine, _ = client
        r = tc.post("/api/meeting/end", params={"token": GUEST_TOKEN})
        assert r.status_code == 403
        assert engine.ended is False

    def test_host_can_end_meeting(self, client):
        tc, engine, _ = client
        r = tc.post("/api/meeting/end", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        assert engine.ended is True

    def test_slow_end_is_logged_with_where_the_time_went(
        self, client, caplog, monkeypatch
    ):
        import logging

        import meeting.web.api as api_module

        tc, engine, _ = client
        monkeypatch.setattr(api_module, "_SLOW_END_WARN_S", -1.0)
        with caplog.at_level(logging.WARNING, logger="meeting.web.api"):
            r = tc.post("/api/meeting/end", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        assert engine.ended is True
        messages = [rec.getMessage() for rec in caplog.records]
        assert any(
            "Meeting end request took" in m
            and "waiting for a worker thread" in m
            and "in engine.end" in m
            for m in messages
        ), messages

    def test_quick_end_is_not_logged(self, client, caplog):
        import logging

        tc, _, _ = client
        with caplog.at_level(logging.WARNING, logger="meeting.web.api"):
            tc.post("/api/meeting/end", params={"token": HOST_TOKEN})
        assert not any(
            "Meeting end request took" in rec.getMessage()
            for rec in caplog.records
        )

    def test_guest_cannot_search_or_export(self, client):
        tc, _, _ = client
        assert tc.get("/api/search", params={"token": GUEST_TOKEN, "q": "x"}
                      ).status_code == 403
        assert tc.get("/api/export/md", params={"token": GUEST_TOKEN}
                      ).status_code == 403

    def test_host_can_search(self, client):
        tc, _, repo = client
        r = tc.get("/api/search", params={"token": HOST_TOKEN, "q": "budget"})
        assert r.status_code == 200
        assert repo.search_calls == ["budget"]

    def test_invalid_token_is_401(self, client):
        tc, _, _ = client
        r = tc.get("/api/session", params={"token": "wrong"})
        assert r.status_code == 401

    def test_guest_can_read_session(self, client):
        tc, _, _ = client
        r = tc.get("/api/session", params={"token": GUEST_TOKEN})
        assert r.status_code == 200
        assert r.json()["role"] == "guest"
        assert "host_token" not in r.json()["meeting"]

    def test_transcript_keyset_pagination_has_no_gaps(self, client):
        tc, _, repo = client
        repo._segments = [
            {"id": f"sg_{i}", "meeting_id": "m_test", "start_s": 1.0,
             "end_s": 2.0, "text": str(i), "channel": "mic"}
            for i in range(3)
        ]
        first = tc.get("/api/transcript", params={
            "token": HOST_TOKEN, "limit": 2,
        })
        assert first.status_code == 200
        assert [row["id"] for row in first.json()["items"]] == ["sg_0", "sg_1"]
        cursor = first.json()["next_cursor"]
        assert cursor
        second = tc.get("/api/transcript", params={
            "token": HOST_TOKEN, "limit": 2, "cursor": cursor,
        })
        assert [row["id"] for row in second.json()["items"]] == ["sg_2"]
        assert second.json()["next_cursor"] is None

    def test_guest_segment_access_is_scoped_to_current_meeting(self, client):
        tc, _, repo = client
        repo._segments = [{
            "id": "sg_1", "meeting_id": "m_test", "start_s": 1.0,
            "end_s": 2.0, "text": "hello", "channel": "mic",
        }]
        allowed = tc.get("/api/meetings/m_test/segments/sg_1",
                         params={"token": GUEST_TOKEN})
        assert allowed.status_code == 200
        blocked = tc.get("/api/meetings/m_other/segments/sg_1",
                         params={"token": GUEST_TOKEN})
        assert blocked.status_code == 403

    def test_historical_state_is_upgraded_to_current_wire_shape(self, client):
        tc, engine, _ = client
        engine.store = None  # force the persisted-state branch
        response = tc.get("/api/meetings/m_test", params={"token": HOST_TOKEN})
        assert response.status_code == 200
        state = response.json()["state"]
        assert state["meeting_id"] == "m_test"
        assert state["rolling_summary_evidence"] == []
        assert state["capture"] == {
            "mic_available": False,
            "loopback_available": False,
            "message": "",
            "audio_incomplete": False,
            "integrity_error": "",
        }

    def test_activity_and_token_rotation_are_host_only(self, client):
        tc, engine, _ = client
        assert tc.get("/api/events", params={"token": GUEST_TOKEN}).status_code == 403
        events = tc.get("/api/events", params={"token": HOST_TOKEN})
        assert events.status_code == 200
        assert events.json()["events"][0]["undoable"] is True
        assert tc.post("/api/meeting/tokens/regenerate",
                       params={"token": GUEST_TOKEN}).status_code == 403
        rotated = tc.post("/api/meeting/tokens/regenerate",
                          params={"token": HOST_TOKEN})
        assert rotated.status_code == 200
        assert rotated.json()["host_url"] == "/m/new-host"
        assert engine.tokens_regenerated is True

    def test_audio_allows_current_guest_but_not_other_meetings(
        self, client, monkeypatch, tmp_path
    ):
        tc, _, _ = client
        audio = tmp_path / "playback.wav"
        audio.write_bytes(b"RIFF-test")
        monkeypatch.setattr("meeting.web.api.build_playback",
                            lambda repository, meeting_id: str(audio))
        allowed = tc.get("/api/meetings/m_test/audio",
                         params={"token": GUEST_TOKEN})
        assert allowed.status_code == 200
        assert allowed.headers["cache-control"] == "no-store"
        partial = tc.get(
            "/api/meetings/m_test/audio",
            params={"token": HOST_TOKEN},
            headers={"Range": "bytes=0-3"},
        )
        assert partial.status_code == 206
        assert partial.content == b"RIFF"
        blocked = tc.get("/api/meetings/m_other/audio",
                         params={"token": GUEST_TOKEN})
        assert blocked.status_code == 403

@pytest.mark.parametrize("endpoint", ["respeakers", "reinsights"])
@pytest.mark.parametrize("meeting_id,token,ended,status", [
    ("m_test", GUEST_TOKEN, False, 403),
    ("m_test", HOST_TOKEN, False, 409),
    ("m_gone", HOST_TOKEN, True, 404),
], ids=["guest-cannot-rerun", "active-meeting-conflicts", "unknown-meeting-is-404"])
def test_rerun_endpoints_share_their_guards(
    client, endpoint, meeting_id, token, ended, status,
):
    tc, engine, _ = client
    engine.ended = ended
    r = tc.post(f"/api/meetings/{meeting_id}/{endpoint}", params={"token": token})
    assert r.status_code == status


class TestRerunSpeakers:
    def _ended(self, client):
        tc, engine, _ = client
        engine.ended = True
        return tc

    @pytest.mark.parametrize("backend", ["local", "off"])
    def test_non_openai_backend_is_400(self, client, monkeypatch, backend):
        tc = self._ended(client)
        monkeypatch.setattr(
            "services.settings.resolve_meeting_speaker_id_backend",
            lambda settings=None, chosen=backend: chosen,
        )
        r = tc.post("/api/meetings/m_test/respeakers", params={"token": HOST_TOKEN})
        assert r.status_code == 400
        assert r.json()["detail"] == "Speaker identification is not set to OpenAI."

    def test_missing_audio_consent_is_400(self, client, monkeypatch):
        tc = self._ended(client)
        monkeypatch.setattr(
            "services.settings.resolve_meeting_speaker_id_backend",
            lambda settings=None: "openai",
        )
        monkeypatch.setattr(
            "services.settings.resolve_meeting_audio_upload_consent",
            lambda settings=None: False,
        )
        r = tc.post("/api/meetings/m_test/respeakers", params={"token": HOST_TOKEN})
        assert r.status_code == 400
        assert r.json()["detail"] == "Audio-upload consent has not been given."

    def test_missing_openai_key_is_400(self, client, monkeypatch):
        tc = self._ended(client)
        monkeypatch.setattr(
            "services.settings.resolve_meeting_speaker_id_backend",
            lambda settings=None: "openai",
        )
        monkeypatch.setattr(
            "services.settings.resolve_meeting_audio_upload_consent",
            lambda settings=None: True,
        )
        monkeypatch.setattr(
            "services.cleanup.transcript_cleanup.find_api_key",
            lambda provider: "",
        )
        r = tc.post("/api/meetings/m_test/respeakers", params={"token": HOST_TOKEN})
        assert r.status_code == 400
        assert r.json()["detail"] == "No OpenAI API key is configured."

    def test_meeting_without_system_audio_is_400(self, client):
        tc, engine, repo = client
        engine.ended = True
        repo._chunks = []

        r = tc.post(
            "/api/meetings/m_test/respeakers",
            params={"token": HOST_TOKEN},
        )

        assert r.status_code == 400
        assert "no system-audio recording" in r.json()["detail"]

    def test_host_rerun_calls_respeakers(self, client, monkeypatch):
        tc, engine, repo = client
        engine.ended = True
        monkeypatch.setattr(
            "services.settings.resolve_meeting_speaker_id_backend",
            lambda settings=None: "openai",
        )
        monkeypatch.setattr(
            "services.settings.resolve_meeting_audio_upload_consent",
            lambda settings=None: True,
        )
        monkeypatch.setattr(
            "services.cleanup.transcript_cleanup.find_api_key",
            lambda provider: "sk-test",
        )
        calls = {}

        def fake_rerun(repository, meeting_id, **kwargs):
            calls["meeting_id"] = meeting_id
            calls["repository"] = repository
            calls.update(kwargs)
            return {"ok": True, "relabeled": 3}

        monkeypatch.setattr("meeting.web.api.rerun_speakers", fake_rerun)
        r = tc.post("/api/meetings/m_test/respeakers", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "relabeled": 3}
        assert calls["meeting_id"] == "m_test"
        assert calls["repository"] is repo
        assert calls["gate"].ok is True
        assert calls["gate"].api_key == "sk-test"
        assert calls["spool_dir"] == repo._meeting.get("spool_dir")

    def test_rerun_waits_for_other_post_meeting_steps(self, client, monkeypatch):
        """The dashboard's speaker pass takes the same per-meeting claim as a retry."""
        import meeting.refinalize as refinalize

        tc = self._ended(client)
        monkeypatch.setattr(
            "services.settings.resolve_meeting_speaker_id_backend",
            lambda settings=None: "openai",
        )
        monkeypatch.setattr(
            "services.settings.resolve_meeting_audio_upload_consent",
            lambda settings=None: True,
        )
        monkeypatch.setattr(
            "services.cleanup.transcript_cleanup.find_api_key",
            lambda provider: "sk-test",
        )
        uploads = []
        monkeypatch.setattr(
            "meeting.diarize.cloud_pass.run_cloud_speaker_pass",
            lambda *args, **kwargs: uploads.append(kwargs) or {"ok": True},
        )
        monkeypatch.setattr(refinalize, "_running_meetings", {"m_test"})

        r = tc.post("/api/meetings/m_test/respeakers", params={"token": HOST_TOKEN})

        assert r.status_code == 409
        assert r.json()["detail"] == (
            "post-meeting steps are already running for this meeting"
        )
        assert uploads == []

class TestRerunInsights:
    def test_host_rerun_returns_result(self, client, monkeypatch):
        tc, engine, _ = client
        engine.ended = True
        calls = {}

        def fake_rerun(repository, meeting_id, **kwargs):
            calls["meeting_id"] = meeting_id
            calls.update(kwargs)
            return {"ok": True, "state": {"seq": 3}, "applied": 2, "error": None}

        monkeypatch.setattr("meeting.web.api.rerun_finalization", fake_rerun)
        r = tc.post("/api/meetings/m_test/reinsights", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "state": {"seq": 3}, "applied": 2,
                            "error": None}
        assert calls["meeting_id"] == "m_test"
        assert calls["provider"] == "openrouter"  # fallback when unrecorded
        assert calls["agent_core_kind"] == "pi"

    def test_rerun_uses_shared_options_and_the_host_lease(self, client, monkeypatch):
        tc, engine, _ = client
        engine.ended = True
        lease = (lambda: True, lambda: None)
        engine.model_lease = lease
        calls = {}

        def fake_rerun(repository, meeting_id, **kwargs):
            calls.update(kwargs)
            return {"ok": True, "state": {}, "applied": 0, "error": None}

        monkeypatch.setattr("meeting.web.api.rerun_finalization", fake_rerun)
        monkeypatch.setattr(
            "services.ai.meeting_rerun.rerun_options",
            lambda meeting: {"provider": "p", "model": "m", "language": "de",
                             "redecode_coverage_guard": True},
        )
        r = tc.post("/api/meetings/m_test/reinsights", params={"token": HOST_TOKEN})

        assert r.status_code == 200
        assert calls["model_lease"] is lease
        assert calls["language"] == "de"
        assert calls["redecode_coverage_guard"] is True

    def test_retry_already_running_elsewhere_is_409(self, client, monkeypatch):
        from meeting.refinalize import FinalizationBusyError

        tc, engine, _ = client
        engine.ended = True

        def fake_rerun(repository, meeting_id, **kwargs):
            raise FinalizationBusyError("already running")

        monkeypatch.setattr("meeting.web.api.rerun_finalization", fake_rerun)
        r = tc.post("/api/meetings/m_test/reinsights", params={"token": HOST_TOKEN})
        assert r.status_code == 409

    def test_live_end_still_finalizing_is_409(self, client, monkeypatch):
        tc, engine, _ = client
        engine.ended = True
        engine.store._state["finalization"] = {"status": "running"}
        monkeypatch.setattr(
            "meeting.web.api.rerun_finalization",
            lambda *a, **k: pytest.fail("must not start a second pipeline"),
        )
        r = tc.post("/api/meetings/m_test/reinsights", params={"token": HOST_TOKEN})
        assert r.status_code == 409

    def test_missing_transcript_is_400(self, client, monkeypatch):
        tc, engine, _ = client
        engine.ended = True

        def fake_rerun(repository, meeting_id, **kwargs):
            raise ValueError("meeting has no transcript")

        monkeypatch.setattr("meeting.web.api.rerun_finalization", fake_rerun)
        r = tc.post("/api/meetings/m_test/reinsights", params={"token": HOST_TOKEN})
        assert r.status_code == 400
        assert r.json()["detail"] == "meeting has no transcript"

    def test_second_rerun_while_running_is_409(self, client, monkeypatch):
        """A double-click must not start two agent cores on one meeting."""
        tc, engine, _ = client
        engine.ended = True
        running = threading.Event()
        release = threading.Event()

        def fake_rerun(repository, meeting_id, **kwargs):
            running.set()
            release.wait(timeout=10)
            return {"ok": True, "state": {"seq": 1}, "applied": 0, "error": None}

        monkeypatch.setattr("meeting.web.api.rerun_finalization", fake_rerun)
        first: dict = {}

        def run_first():
            first["response"] = tc.post("/api/meetings/m_test/reinsights",
                                        params={"token": HOST_TOKEN})

        worker = threading.Thread(target=run_first, daemon=True)
        worker.start()
        assert running.wait(timeout=10)

        second = tc.post("/api/meetings/m_test/reinsights",
                         params={"token": HOST_TOKEN})
        assert second.status_code == 409

        release.set()
        worker.join(timeout=10)
        assert first["response"].status_code == 200

        # The guard releases: a later run is accepted again.
        third = tc.post("/api/meetings/m_test/reinsights",
                        params={"token": HOST_TOKEN})
        assert third.status_code == 200

class TestExportTokenStripping:
    @pytest.mark.parametrize("fmt", ["md", "json", "txt"])
    def test_export_never_carries_capability_tokens(self, client, fmt):
        tc, _, _ = client
        r = tc.get(f"/api/export/{fmt}", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        body = r.text
        assert HOST_TOKEN not in body
        assert GUEST_TOKEN not in body
        assert "host_token" not in body
        assert "guest_token" not in body

    def test_unknown_export_format_is_404(self, client):
        tc, _, _ = client
        r = tc.get("/api/export/pdf", params={"token": HOST_TOKEN})
        assert r.status_code == 404


class TestSkipFinalizationRoute:
    def test_guest_and_anonymous_cannot_skip_finalization(self, client):
        tc, _, _ = client
        assert tc.post("/api/meeting/finalization/skip").status_code == 401
        assert tc.post(
            "/api/meeting/finalization/skip", params={"token": GUEST_TOKEN}
        ).status_code == 403

    def test_host_can_skip_external_finalization(self, client):
        tc, engine, _ = client
        calls = []
        engine.skip_external_finalization = lambda: (calls.append(True), True)[1]
        r = tc.post("/api/meeting/finalization/skip", params={"token": HOST_TOKEN})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "skipped": True}
        assert calls == [True]
