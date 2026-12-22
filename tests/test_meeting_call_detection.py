"""Unit tests for Meeting Mode automatic call detection and auto-stop."""

from __future__ import annotations

import json
import os
import tempfile
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from meeting.call_detection import (
    AUTO_STOP_GRACE_S,
    GENERIC_CALL_STABLE_S,
    KNOWN_CALL_STABLE_S,
    ActiveAudioProcess,
    BrowserContext,
    CallCandidate,
    CallDetectionWatcher,
    CallDetector,
    CallEndGraceCancelled,
    CallEndGraceStarted,
    CallEndStopDue,
    CallEndTracker,
    CallPolicy,
    CallSource,
    DetectionAutoRecord,
    DetectionOffer,
    WatchedAppStatus,
    canonical_app_id,
    candidate_from_microphone,
    only_native_call_app,
    pick_primary_process,
    provider_key_for_site,
)
from meeting.call_detection.adapters import (
    AudioActivityAdapter,
    NullAudioActivityAdapter,
    create_platform_adapter,
)
from meeting.call_detection.adapters._linux import (
    IncrementalJsonParser,
    LinuxPipeWireAdapter,
    PipeWireGraph,
)


# ---------------------------------------------------------------------------
# Catalog & Cross-Platform Normalization
# ---------------------------------------------------------------------------


class TestCatalogNormalization:
    @pytest.mark.parametrize(
        "bundle_id,name,expected",
        [
            ("us.zoom.xos", "zoom.us", "us.zoom.xos"),
            ("zoom.exe", "Zoom", "us.zoom.xos"),
            ("zoom", "zoom", "us.zoom.xos"),
            ("com.microsoft.teams2", "Microsoft Teams", "com.microsoft.teams2"),
            ("com.microsoft.teams", "Microsoft Teams", "com.microsoft.teams2"),
            ("ms-teams.exe", "ms-teams", "com.microsoft.teams2"),
            ("teams-for-linux", "teams-for-linux", "com.microsoft.teams2"),
            ("com.tinyspeck.slackmacgap.helper", "Slack Helper", "com.tinyspeck.slackmacgap"),
            ("slack.exe", "Slack", "com.tinyspeck.slackmacgap"),
            ("com.hnc.Discord.helper", "Discord Helper", "com.hnc.Discord"),
            ("vesktop", "Vesktop", "com.hnc.Discord"),
            ("com.apple.FaceTime", "FaceTime", "com.apple.FaceTime"),
            ("net.whatsapp.WhatsApp", "WhatsApp", "net.whatsapp.WhatsApp"),
            ("webex.exe", "Webex", "com.cisco.webexmeetingsapp"),
            ("com.google.Chrome.helper", "Google Chrome Helper", "com.google.Chrome"),
            ("chrome.exe", "chrome", "com.google.Chrome"),
            ("google-chrome", "Google Chrome", "com.google.Chrome"),
            ("com.apple.WebKit.GPU", "Safari Graphics and Media", "com.apple.Safari"),
            ("msedge.exe", "msedge", "com.microsoft.edgemac"),
            ("brave-browser", "Brave", "com.brave.Browser"),
            ("firefox", "Firefox", "org.mozilla.firefox"),
            ("company.thebrowser.browser.helper", "Browser Helper", "company.thebrowser.Browser"),
            ("vivaldi.exe", "vivaldi", "com.vivaldi.Vivaldi"),
        ],
    )
    def test_canonical_app_id(self, bundle_id, name, expected):
        assert canonical_app_id(bundle_id, name) == expected

    def test_unknown_app_returns_none(self):
        assert canonical_app_id("com.apple.VoiceMemos", "Voice Memos") is None
        assert canonical_app_id("audacity", "Audacity") is None
        assert canonical_app_id("com.apple.WebKit.GPU", "Mail") is None

    def test_pick_primary_process_prefers_native_call_app_over_browser(self):
        procs = [
            ActiveAudioProcess(pid=10, bundle_id="chrome.exe", name="chrome"),
            ActiveAudioProcess(pid=20, bundle_id="zoom.exe", name="zoom"),
        ]
        primary = pick_primary_process(procs)
        assert primary is not None
        assert canonical_app_id(primary.bundle_id, primary.name) == "us.zoom.xos"

    def test_only_native_call_app(self):
        assert only_native_call_app([]) is None
        assert only_native_call_app(
            [ActiveAudioProcess(pid=1, bundle_id="zoom", name="zoom")]
        ) == ("us.zoom.xos", "Zoom")
        # Helper + main process fold to one native call app
        assert only_native_call_app(
            [
                ActiveAudioProcess(pid=1, bundle_id="com.tinyspeck.slackmacgap.helper", name="Slack Helper"),
                ActiveAudioProcess(pid=2, bundle_id="com.tinyspeck.slackmacgap", name="Slack"),
            ]
        ) == ("com.tinyspeck.slackmacgap", "Slack huddle")
        # Two distinct native call apps -> ambiguous -> None
        assert only_native_call_app(
            [
                ActiveAudioProcess(pid=1, bundle_id="zoom", name="zoom"),
                ActiveAudioProcess(pid=2, bundle_id="ms-teams.exe", name="ms-teams"),
            ]
        ) is None
        # Browser alone -> None
        assert only_native_call_app(
            [ActiveAudioProcess(pid=1, bundle_id="chrome.exe", name="chrome")]
        ) is None


class TestBrowserContextMatching:
    def test_google_meet_by_url_and_title(self):
        arc = ActiveAudioProcess(
            pid=5120, bundle_id="company.thebrowser.browser.helper", name="Browser Helper"
        )
        cand = candidate_from_microphone(
            arc,
            BrowserContext(
                app_name="Arc",
                url="https://meet.google.com/abc-defg-hij",
                title="Meet - Design sync - Arc",
            ),
        )
        assert cand is not None
        assert cand.source == CallSource.GOOGLE_MEET
        assert cand.application == "company.thebrowser.Browser"
        assert cand.site == "meet.google.com"
        assert cand.named is True
        assert cand.title == "Design sync"
        assert cand.call_code == "abc-defg-hij"
        assert cand.required_stability_s == KNOWN_CALL_STABLE_S
        assert cand.can_always_record() is True

    def test_google_meet_by_title_without_url(self):
        chrome = ActiveAudioProcess(pid=100, bundle_id="chrome.exe", name="chrome")
        cand = candidate_from_microphone(
            chrome, BrowserContext(app_name="Google Chrome", url=None, title="Meet - Sprint Review - Google Chrome")
        )
        assert cand is not None
        assert cand.source == CallSource.GOOGLE_MEET
        assert cand.title == "Sprint Review"
        assert cand.named is True
        assert cand.site == "meet.google.com"
        assert cand.required_stability_s == KNOWN_CALL_STABLE_S

        # Landing page stays generic browser call (20 s debounce)
        landing = candidate_from_microphone(
            chrome, BrowserContext(app_name="Google Chrome", url=None, title="Google Meet - Google Chrome")
        )
        assert landing is not None
        assert landing.source == CallSource.BROWSER_CALL
        assert landing.site is None
        assert landing.required_stability_s == GENERIC_CALL_STABLE_S
        assert landing.can_always_record() is False

    def test_teams_web_shares_teams_app_provider_key(self):
        edge = ActiveAudioProcess(pid=200, bundle_id="msedge.exe", name="msedge")
        cand = candidate_from_microphone(
            edge,
            BrowserContext(
                app_name="Microsoft Edge",
                url="https://teams.microsoft.com/v2/",
                title="Microsoft Teams",
            ),
        )
        assert cand is not None
        assert cand.source == CallSource.TEAMS
        assert provider_key_for_site("teams.microsoft.com") == "com.microsoft.teams2"
        provider = cand.provider()
        assert provider is not None
        assert provider.key == "com.microsoft.teams2"
        assert provider.label == "Microsoft Teams"
        # Teams desktop policy covers Teams web!
        assert cand.resolve_policy({"com.microsoft.teams2": "always_record"}, CallPolicy.ASK) == CallPolicy.ALWAYS_RECORD

    def test_zoom_web_and_generic_messaging_debounces(self):
        chrome = ActiveAudioProcess(pid=1, bundle_id="com.google.Chrome", name="Chrome")
        zoom_web = candidate_from_microphone(
            chrome, BrowserContext(url="https://us02web.zoom.us/wc/join/123", title="Zoom Meeting")
        )
        assert zoom_web is not None
        assert zoom_web.source == CallSource.ZOOM
        assert zoom_web.required_stability_s == KNOWN_CALL_STABLE_S

        whatsapp = candidate_from_microphone(
            ActiveAudioProcess(pid=2, bundle_id="net.whatsapp.WhatsApp", name="WhatsApp")
        )
        assert whatsapp is not None
        assert whatsapp.required_stability_s == GENERIC_CALL_STABLE_S


# ---------------------------------------------------------------------------
# CallDetector State Machine (Debounce, Policies, Snooze)
# ---------------------------------------------------------------------------


class TestCallDetector:
    @staticmethod
    def _zoom() -> CallCandidate:
        cand = candidate_from_microphone(
            ActiveAudioProcess(pid=10, bundle_id="us.zoom.xos", name="zoom.us")
        )
        assert cand is not None
        return cand

    @staticmethod
    def _generic_chrome() -> CallCandidate:
        cand = candidate_from_microphone(
            ActiveAudioProcess(pid=20, bundle_id="com.google.Chrome", name="Chrome")
        )
        assert cand is not None
        return cand

    def test_known_call_debounces_2s_and_offers(self):
        det = CallDetector()
        zoom = self._zoom()
        assert det.observe(zoom, {}, CallPolicy.ASK, now=10.0) is None
        assert det.observe(zoom, {}, CallPolicy.ASK, now=11.5) is None
        ev = det.observe(zoom, {}, CallPolicy.ASK, now=12.0)
        assert isinstance(ev, DetectionOffer)
        assert ev.candidate == zoom
        assert det.open_offer_id == ev.offer_id

        # Snoozed while still present
        assert det.observe(zoom, {}, CallPolicy.ASK, now=15.0) is None

    def test_generic_browser_requires_20s_debounce_and_cannot_auto_record(self):
        det = CallDetector()
        chrome = self._generic_chrome()
        assert det.observe(chrome, {}, CallPolicy.ALWAYS_RECORD, now=0.0) is None
        assert det.observe(chrome, {}, CallPolicy.ALWAYS_RECORD, now=10.0) is None
        assert det.observe(chrome, {}, CallPolicy.ALWAYS_RECORD, now=19.5) is None
        ev = det.observe(chrome, {}, CallPolicy.ALWAYS_RECORD, now=20.0)
        # Unresolved browser cannot auto-record; falls back to Offer
        assert isinstance(ev, DetectionOffer)

    def test_dropout_grace_preserves_pending_stability(self):
        det = CallDetector()
        zoom = self._zoom()
        assert det.observe(zoom, {}, CallPolicy.ASK, now=0.0) is None
        assert det.observe(zoom, {}, CallPolicy.ASK, now=1.0) is None
        # Brief 1.5 s dropout (<= DROPOUT_GRACE_S)
        assert det.observe(None, {}, CallPolicy.ASK, now=2.0) is None
        ev = det.observe(zoom, {}, CallPolicy.ASK, now=2.5)
        assert isinstance(ev, DetectionOffer)

    def test_large_observation_gap_restarts_stability(self):
        det = CallDetector()
        zoom = self._zoom()
        assert det.observe(zoom, {}, CallPolicy.ASK, now=0.0) is None
        # 15 s sleep gap (> MAX_OBSERVATION_GAP_S) must NOT immediately fire
        assert det.observe(zoom, {}, CallPolicy.ASK, now=15.0) is None
        ev = det.observe(zoom, {}, CallPolicy.ASK, now=17.0)
        assert isinstance(ev, DetectionOffer)

    def test_always_record_and_dont_offer_policies(self):
        det = CallDetector()
        zoom = self._zoom()
        assert det.observe(zoom, {"us.zoom.xos": "dont_offer"}, CallPolicy.ASK, now=0.0) is None
        assert det.observe(zoom, {"us.zoom.xos": "dont_offer"}, CallPolicy.ASK, now=5.0) is None

        # Always record fires DetectionAutoRecord after 2 s
        assert det.observe(zoom, {"us.zoom.xos": "always_record"}, CallPolicy.ASK, now=10.0) is None
        ev = det.observe(zoom, {"us.zoom.xos": "always_record"}, CallPolicy.ASK, now=12.0)
        assert isinstance(ev, DetectionAutoRecord)
        assert ev.candidate == zoom

    def test_offer_timeout_and_stale_timeout_safety(self):
        det = CallDetector()
        zoom = self._zoom()
        det.observe(zoom, {}, CallPolicy.ASK, now=0.0)
        ev = det.observe(zoom, {}, CallPolicy.ASK, now=2.0)
        assert isinstance(ev, DetectionOffer)

        # Recording stopped withdraws the open offer and sets Stopped snooze (3 s grace)
        det.recording_stopped(now=2.5)
        assert det.open_offer_id is None
        assert det.take_withdrawn_offers() == [ev.offer_id]

        # Late timeout for that offer must be ignored (cannot overwrite Stopped snooze)
        det.offer_timed_out(ev.offer_id)
        # Still snoozed for < 3 s of absence
        assert det.observe(None, {}, CallPolicy.ASK, now=4.0) is None
        assert det.observe(zoom, {}, CallPolicy.ASK, now=4.5) is None
        # Absent for >= 3 s clears Stopped snooze -> next call is offered
        assert det.observe(None, {}, CallPolicy.ASK, now=8.0) is None
        assert det.observe(zoom, {}, CallPolicy.ASK, now=8.5) is None
        ev2 = det.observe(zoom, {}, CallPolicy.ASK, now=10.5)
        assert isinstance(ev2, DetectionOffer)

    def test_timed_out_offer_resets_immediately_on_absence(self):
        det = CallDetector()
        zoom = self._zoom()
        det.observe(zoom, {}, CallPolicy.ASK, now=0.0)
        ev = det.observe(zoom, {}, CallPolicy.ASK, now=2.0)
        assert isinstance(ev, DetectionOffer)

        det.offer_timed_out(ev.offer_id)
        # Still on mic -> remains snoozed
        assert det.observe(zoom, {}, CallPolicy.ASK, now=5.0) is None
        # Leaves mic -> resets immediately
        assert det.observe(None, {}, CallPolicy.ASK, now=5.5) is None
        assert det.observe(zoom, {}, CallPolicy.ASK, now=6.0) is None
        ev2 = det.observe(zoom, {}, CallPolicy.ASK, now=8.0)
        assert isinstance(ev2, DetectionOffer)

    def test_switching_google_meet_rooms_not_snoozed(self):
        det = CallDetector()
        chrome = ActiveAudioProcess(pid=1, bundle_id="com.google.Chrome", name="Chrome")
        room1 = candidate_from_microphone(
            chrome, BrowserContext(url="https://meet.google.com/aaa-bbbb-ccc", title="Meet - Room 1")
        )
        room2 = candidate_from_microphone(
            chrome, BrowserContext(url="https://meet.google.com/xxx-yyyy-zzz", title="Meet - Room 2")
        )
        assert room1 is not None and room2 is not None

        det.observe(room1, {}, CallPolicy.ASK, now=0.0)
        ev1 = det.observe(room1, {}, CallPolicy.ASK, now=2.0)
        assert isinstance(ev1, DetectionOffer)
        det.mark_offer_answered(ev1.offer_id)

        # Switching to room2 is a distinct call_code and gets offered!
        assert det.observe(room2, {}, CallPolicy.ASK, now=3.0) is None
        ev2 = det.observe(room2, {}, CallPolicy.ASK, now=5.0)
        assert isinstance(ev2, DetectionOffer)
        assert ev2.candidate.call_code == "xxx-yyyy-zzz"


# ---------------------------------------------------------------------------
# CallEndTracker (Auto-Stop & Mute Safety)
# ---------------------------------------------------------------------------


class TestCallEndTracker:
    def test_mute_keeps_call_present_via_audio_playback(self):
        tracker = CallEndTracker("us.zoom.xos", "Zoom", started_automatically=True)
        # User mutes: off mic, but Zoom still has audio playback open
        for t in range(0, 40):
            ev = tracker.observe(
                WatchedAppStatus(present=True, on_microphone=False, playing_audio=True),
                auto_stop_enabled=True,
                now=float(t),
            )
            assert ev is None
            assert tracker.armed is False

    def test_absence_3s_arms_30s_grace_and_stops_when_due(self):
        tracker = CallEndTracker("us.zoom.xos", "Zoom", started_automatically=True)
        absent = WatchedAppStatus(present=False, on_microphone=False, playing_audio=False)

        assert tracker.observe(absent, auto_stop_enabled=True, now=10.0) is None
        assert tracker.observe(absent, auto_stop_enabled=True, now=12.5) is None
        ev = tracker.observe(absent, auto_stop_enabled=True, now=13.0)
        assert isinstance(ev, CallEndGraceStarted)
        assert ev.app_label == "Zoom"
        assert ev.grace_s == AUTO_STOP_GRACE_S
        assert ev.deadline == pytest.approx(13.0 + AUTO_STOP_GRACE_S)

        assert tracker.observe(absent, auto_stop_enabled=True, now=42.0) is None
        stop_ev = tracker.observe(absent, auto_stop_enabled=True, now=43.0)
        assert isinstance(stop_ev, CallEndStopDue)
        assert stop_ev.app_id == "us.zoom.xos"

    def test_resuming_during_grace_cancels_stop(self):
        tracker = CallEndTracker("us.zoom.xos", "Zoom", started_automatically=True)
        absent = WatchedAppStatus(present=False, on_microphone=False, playing_audio=False)

        tracker.observe(absent, auto_stop_enabled=True, now=0.0)
        ev = tracker.observe(absent, auto_stop_enabled=True, now=3.0)
        assert isinstance(ev, CallEndGraceStarted)

        # App resumes playback or mic during the 30 s grace window
        cancel_ev = tracker.observe(
            WatchedAppStatus(present=True, on_microphone=False, playing_audio=True),
            auto_stop_enabled=True,
            now=15.0,
        )
        assert isinstance(cancel_ev, CallEndGraceCancelled)
        assert cancel_ev.reason == "resumed"
        assert tracker.armed is False

    def test_keep_recording_suppresses_auto_stop_for_rest_of_session(self):
        tracker = CallEndTracker("us.zoom.xos", "Zoom", started_automatically=True)
        absent = WatchedAppStatus(present=False, on_microphone=False, playing_audio=False)

        tracker.observe(absent, auto_stop_enabled=True, now=0.0)
        assert isinstance(tracker.observe(absent, auto_stop_enabled=True, now=3.0), CallEndGraceStarted)

        cancel_ev = tracker.keep_recording()
        assert isinstance(cancel_ev, CallEndGraceCancelled)
        assert cancel_ev.reason == "user_kept"
        assert tracker.user_kept is True

        # Subsequent absence never re-arms
        for t in (10.0, 20.0, 60.0):
            assert tracker.observe(absent, auto_stop_enabled=True, now=t) is None

    def test_manual_recording_waits_until_seen_on_microphone(self):
        tracker = CallEndTracker("us.zoom.xos", "Zoom", started_automatically=False)
        absent = WatchedAppStatus(present=False, on_microphone=False, playing_audio=False)

        # Never seen on mic yet -> absence does not arm
        for t in (0.0, 5.0, 10.0):
            assert tracker.observe(absent, auto_stop_enabled=True, now=t) is None

        # Seen on mic -> subsequent absence arms after 3 s
        assert tracker.observe(
            WatchedAppStatus(present=True, on_microphone=True), auto_stop_enabled=True, now=11.0
        ) is None
        assert tracker.observe(absent, auto_stop_enabled=True, now=12.0) is None
        assert isinstance(tracker.observe(absent, auto_stop_enabled=True, now=15.0), CallEndGraceStarted)

    def test_auto_stop_disabled_never_arms_and_cancels_if_toggled_off(self):
        tracker = CallEndTracker("us.zoom.xos", "Zoom", started_automatically=True)
        absent = WatchedAppStatus(present=False, on_microphone=False, playing_audio=False)

        assert tracker.observe(absent, auto_stop_enabled=False, now=0.0) is None
        assert tracker.observe(absent, auto_stop_enabled=False, now=5.0) is None

        tracker.observe(absent, auto_stop_enabled=True, now=10.0)
        assert isinstance(tracker.observe(absent, auto_stop_enabled=True, now=13.0), CallEndGraceStarted)
        cancel_ev = tracker.observe(absent, auto_stop_enabled=False, now=15.0)
        assert isinstance(cancel_ev, CallEndGraceCancelled)
        assert cancel_ev.reason == "disabled"


# ---------------------------------------------------------------------------
# Linux PipeWire Graph & Incremental JSON Parser
# ---------------------------------------------------------------------------


class TestLinuxPipeWireGraph:
    def test_graph_tracks_input_output_excludes_monitors_and_own_pid(self):
        graph = PipeWireGraph()
        initial_dump = [
            {
                "id": 10,
                "type": "PipeWire:Interface:Client",
                "info": {
                    "props": {
                        "application.process.id": 4242,
                        "application.process.binary": "zoom",
                        "application.name": "ZOOM VoiceEngine",
                    }
                },
            },
            {
                "id": 20,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Input/Audio",
                        "client.id": 10,
                    },
                },
            },
            # Sink monitor stream (e.g. OpenWhisper system audio capture) must be ignored!
            {
                "id": 21,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Input/Audio",
                        "stream.capture.sink": True,
                        "application.process.id": 9999,
                        "application.process.binary": "obs",
                    },
                },
            },
            # Own PID must be ignored
            {
                "id": 22,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Input/Audio",
                        "application.process.id": 1234,
                        "application.process.binary": "python3",
                    },
                },
            },
            # Output playback node for Zoom
            {
                "id": 30,
                "type": "PipeWire:Interface:Node",
                "info": {
                    "state": "running",
                    "props": {
                        "media.class": "Stream/Output/Audio",
                        "client.id": 10,
                    },
                },
            },
        ]
        graph.apply_payload(initial_dump)
        assert graph.ready is True

        mics = graph.microphone_processes(own_pid=1234)
        assert len(mics) == 1
        assert mics[0].pid == 4242
        assert mics[0].bundle_id == "zoom"
        assert graph.is_app_playing("us.zoom.xos", own_pid=1234) is True

        # Remove mic node (muted) -> off mic, still playing audio!
        graph.apply_object({"id": 20, "info": None})
        assert graph.microphone_processes(own_pid=1234) == []
        assert graph.is_app_playing("us.zoom.xos", own_pid=1234) is True

        # Remove output node (hung up) -> no longer playing
        graph.apply_object({"id": 30, "info": None})
        assert graph.is_app_playing("us.zoom.xos", own_pid=1234) is False

    def test_incremental_json_parser_handles_chunked_arrays(self):
        parser = IncrementalJsonParser()
        doc1 = json.dumps([{"id": 1, "type": "PipeWire:Interface:Node"}])
        doc2 = json.dumps([{"id": 2, "info": None}])
        combined = doc1 + "\n" + doc2 + "\n"

        parsed = []
        for i in range(0, len(combined), 7):
            parsed.extend(parser.feed(combined[i : i + 7]))
        assert len(parsed) == 2
        assert parsed[0][0]["id"] == 1
        assert parsed[1][0]["id"] == 2

    def test_platform_adapter_factory_lazy_fallback(self):
        assert isinstance(create_platform_adapter("freebsd"), NullAudioActivityAdapter)
        assert isinstance(create_platform_adapter("linux"), LinuxPipeWireAdapter)


# ---------------------------------------------------------------------------
# CallDetectionWatcher End-to-End Orchestration
# ---------------------------------------------------------------------------


class _FakeAdapter(AudioActivityAdapter):
    def __init__(self) -> None:
        self.mic_procs: list[ActiveAudioProcess] = []
        self.playing: set[str] = set()
        self.contexts: dict[str, BrowserContext] = {}
        self.mic_calls: int = 0

    def active_microphone_processes(self) -> list[ActiveAudioProcess]:
        self.mic_calls += 1
        return list(self.mic_procs)

    def is_app_playing_audio(self, canonical_id: str) -> bool:
        return canonical_id in self.playing

    def browser_context(self, canonical_browser_id: str):
        return self.contexts.get(canonical_browser_id)


class TestCallDetectionWatcher:
    def test_skips_os_polling_when_disabled_with_no_overrides(self):
        adapter = _FakeAdapter()
        watcher = CallDetectionWatcher(
            adapter=adapter,
            get_default_policy=lambda: CallPolicy.DONT_OFFER,
            get_app_policies=lambda: {},
        )
        watcher.step(now=1.0)
        watcher.step(now=2.0)
        assert adapter.mic_calls == 0

    def test_end_to_end_offer_seen_provider_and_auto_stop(self):
        adapter = _FakeAdapter()
        offers = []
        seen = []
        grace_started = []
        grace_cancelled = []
        stop_due = []
        busy = {"active": False}

        watcher = CallDetectionWatcher(
            adapter=adapter,
            get_default_policy=lambda: CallPolicy.ASK,
            get_app_policies=lambda: {},
            get_auto_stop_enabled=lambda: True,
            is_meeting_busy=lambda: busy["active"],
            on_offer=lambda cand, oid: offers.append((cand, oid)),
            on_provider_seen=lambda k, lbl: seen.append((k, lbl)),
            on_call_end_grace_started=lambda lbl, g: grace_started.append((lbl, g)),
            on_call_end_grace_cancelled=lambda r: grace_cancelled.append(r),
            on_call_end_stop_due=lambda lbl: stop_due.append(lbl),
        )

        # Zoom takes mic -> seen immediately, offered after 2 s
        adapter.mic_procs = [ActiveAudioProcess(pid=1, bundle_id="zoom", name="zoom")]
        watcher.step(now=0.0)
        watcher.step(now=2.0)
        assert seen == [("us.zoom.xos", "Zoom")]
        assert len(offers) == 1
        cand, oid = offers[0]
        assert cand.source == CallSource.ZOOM

        # User accepts offer -> meeting becomes active
        watcher.mark_offer_answered(oid)
        busy["active"] = True
        watcher.notify_meeting_started(
            app_id=cand.application, app_label=cand.app_label(), started_automatically=False
        )
        # First pass during meeting sees Zoom on mic
        watcher.step(now=3.0)

        # User mutes (off mic, still playing audio) -> no grace countdown!
        adapter.mic_procs = []
        adapter.playing = {"us.zoom.xos"}
        watcher.step(now=5.0)
        watcher.step(now=10.0)
        assert grace_started == []

        # User hangs up (off mic and off playback) -> 3 s later grace starts
        adapter.playing = set()
        watcher.step(now=11.0)
        watcher.step(now=14.0)
        assert grace_started == [("Zoom", 30)]

        # 30 s later -> stop due!
        watcher.step(now=44.0)
        assert stop_due == ["Zoom"]


# ---------------------------------------------------------------------------
# UI Toast & Settings Integration Tests (Offscreen Qt)
# ---------------------------------------------------------------------------


class TestCallDetectionUIAndSettings:
    @pytest.fixture(autouse=True)
    def _qt_app(self):
        from PyQt6.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])

    def test_call_detection_card_offer_and_call_ended_modes(self):
        from ui_qt.widgets.call_detection_toast import CallDetectionCard

        card = CallDetectionCard()
        try:
            zoom = candidate_from_microphone(
                ActiveAudioProcess(pid=1, bundle_id="us.zoom.xos", name="zoom.us")
            )
            assert zoom is not None

            started = []
            not_now = []
            card.start_requested.connect(lambda c, oid: started.append((c, oid)))
            card.not_now_requested.connect(lambda oid: not_now.append(oid))

            card.present_offer(zoom, offer_id=42)
            assert card.mode == "offer"
            assert card.title_label.text() == "Zoom call detected"
            assert card.always_record_action.isVisible() is True

            card.start_btn.click()
            assert started == [(zoom, 42)]
            assert card.mode == "idle"

            # Unresolved browser hides "Always record"
            chrome = candidate_from_microphone(
                ActiveAudioProcess(pid=2, bundle_id="com.google.Chrome", name="Chrome")
            )
            assert chrome is not None
            card.present_offer(chrome, offer_id=43)
            assert card.always_record_action.isVisible() is False
            card.not_now_btn.click()
            assert not_now == [43]

            # Call-ended countdown mode
            kept = []
            stopped = []
            card.keep_recording_requested.connect(lambda: kept.append(True))
            card.stop_now_requested.connect(lambda: stopped.append(True))

            card.present_call_ended("Zoom", grace_s=30)
            assert card.mode == "call_ended"
            assert card.title_label.text() == "Zoom call ended"
            assert card.subtitle_label.text() == "Recording stops in 30 seconds"
            assert card._close_btn.accessibleName() == "Close and keep recording"

            card.keep_recording_btn.click()
            assert kept == [True]
            assert card.mode == "idle"

            card.present_call_ended("Zoom", grace_s=30)
            card.stop_now_btn.click()
            assert stopped == [True]
            assert card.mode == "idle"
        finally:
            card.close()

    def test_countdown_expires_without_sending_actions_or_leaving_live_buttons(self):
        from ui_qt.widgets.call_detection_toast import CallDetectionCard, EXIT_MS

        card = CallDetectionCard()
        actions = []
        card.keep_recording_requested.connect(lambda: actions.append("keep"))
        card.stop_now_requested.connect(lambda: actions.append("stop"))
        try:
            card.present_call_ended("Zoom", grace_s=2)
            card._on_countdown_tick()
            assert card.subtitle_label.text() == "Recording stops in 1 second"
            card._on_countdown_tick()
            assert card.mode == "idle"
            assert not card._countdown_timer.isActive()
            card.keep_recording_btn.click()
            card.stop_now_btn.click()
            card._exit.setCurrentTime(EXIT_MS)
            assert not card.isVisible()
            assert actions == []

            card.present_call_ended("Zoom")
            card._close_btn.click()
            assert actions == ["keep"]
            card.present_auto_started(TestCallDetector._zoom())
            assert card._close_btn.accessibleName() == "Close"
            card.cancel_call_ended("stopped")
            assert card.mode == "idle"
        finally:
            card.close()

    def test_reused_card_sizes_to_auto_started_notice_before_placement(self):
        from ui_qt.widgets.call_detection_toast import CallDetectionCard

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        card = CallDetectionCard()
        try:
            card.present_offer(zoom, offer_id=1)
            offer_width = card.width()
            card.withdraw_offer(1)
            card.present_auto_started(zoom)
            assert card.size() == card.sizeHint()
            assert card.width() < offer_width
        finally:
            card.close()

    def test_auto_started_notice_offers_stop_and_keeps_subtitle_on_one_line(self):
        from ui_qt.widgets.call_detection_toast import CallDetectionCard

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        card = CallDetectionCard()
        try:
            stopped = []
            card.stop_now_requested.connect(lambda: stopped.append(True))
            card.present_auto_started(zoom)

            assert card.stop_recording_btn.isVisibleTo(card)
            assert not card.start_btn.isVisibleTo(card)
            assert not card.keep_recording_btn.isVisibleTo(card)
            label = card.subtitle_label
            metrics = label.fontMetrics()
            assert label.width() >= metrics.horizontalAdvance(label.text())
            assert label.heightForWidth(label.width()) < 2 * metrics.lineSpacing()

            card.stop_recording_btn.click()
            assert stopped == [True]
            assert card.mode == "idle"
        finally:
            card.close()

    def test_hover_holds_timed_cards_and_leaving_restarts_the_linger(self):
        from PyQt6.QtCore import QEvent, QPointF
        from PyQt6.QtGui import QEnterEvent
        from PyQt6.QtWidgets import QApplication

        from ui_qt.widgets.call_detection_toast import (
            LINGER_MS,
            OFFER_TIMEOUT_MS,
            CallDetectionCard,
        )

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        card = CallDetectionCard()
        try:
            for present in (
                lambda: card.present_offer(zoom, offer_id=7),
                lambda: card.present_auto_started(zoom),
            ):
                present()
                assert card._dismiss_timer.isActive()
                assert not card.timeout_bar.held

                point = QPointF(5, 5)
                QApplication.sendEvent(card, QEnterEvent(point, point, point))
                assert not card._dismiss_timer.isActive()
                assert card.timeout_bar.held
                assert card.timeout_bar.remaining == 1.0

                QApplication.sendEvent(card, QEvent(QEvent.Type.Leave))
                assert card._dismiss_timer.isActive()
                assert card._dismiss_timer.interval() == LINGER_MS
                assert not card.timeout_bar.held
            assert LINGER_MS < OFFER_TIMEOUT_MS

            # The runtime owns the call-ended grace period: hovering never holds it.
            card.present_call_ended("Zoom", grace_s=30)
            point = QPointF(5, 5)
            QApplication.sendEvent(card, QEnterEvent(point, point, point))
            assert not card.timeout_bar.held
            assert card._countdown_timer.isActive()
        finally:
            card.close()

    def test_dismissed_card_resets_at_once_and_fades_out(self):
        from PyQt6.QtCore import QEventLoop, QTimer

        from ui_qt.widgets.call_detection_toast import EXIT_MS, CallDetectionCard

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        card = CallDetectionCard()
        try:
            card.present_offer(zoom, offer_id=9)
            assert card.isVisible()
            card.not_now_btn.click()
            assert card.mode == "idle"

            loop = QEventLoop()
            QTimer.singleShot(EXIT_MS + 150, loop.quit)
            loop.exec()
            assert not card.isVisible()
            assert card.windowOpacity() == 1.0

            # A new call during the fade-out brings the card straight back.
            card.present_offer(zoom, offer_id=10)
            card.withdraw_offer(10)
            card.present_auto_started(zoom)
            loop = QEventLoop()
            QTimer.singleShot(EXIT_MS + 150, loop.quit)
            loop.exec()
            assert card.isVisible()
            assert card.mode == "auto_started"
        finally:
            card.close()

    def test_fade_animations_preserve_full_window_opacity_and_clear_effect(self):
        from PyQt6.QtCore import QEventLoop, QTimer

        from ui_qt.widgets.call_detection_toast import (
            ENTER_MS,
            EXIT_MS,
            CallDetectionCard,
        )

        def _wait(ms: int) -> None:
            loop = QEventLoop()
            QTimer.singleShot(ms, loop.quit)
            loop.exec()

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        card = CallDetectionCard()
        try:
            with patch.object(
                card, "setWindowOpacity", wraps=card.setWindowOpacity
            ) as set_opacity:
                card.present_offer(zoom, offer_id=11)
                assert card.windowOpacity() == 1.0
                assert card._fade == 0.0
                assert card._surface.graphicsEffect() is not None

                _wait(ENTER_MS + 150)
                assert card.isVisible()
                assert card.windowOpacity() == 1.0
                assert card._fade == 1.0
                assert card._surface.graphicsEffect() is None

                # Switching modes while already on screen stays settled cleanly.
                card.present_auto_started(zoom)
                assert card.windowOpacity() == 1.0
                assert card._fade == 1.0
                assert card._surface.graphicsEffect() is None

                # Dismiss fades out at paint level and detaches the effect on hide.
                card.stop_recording_btn.click()
                assert card.mode == "idle"
                assert card.windowOpacity() == 1.0

                _wait(EXIT_MS + 150)
                assert not card.isVisible()
                assert card.windowOpacity() == 1.0
                assert card._fade == 1.0
                assert card._surface.graphicsEffect() is None

                # Interrupting an exit mid-fade settles cleanly back to clickable state.
                started = []
                card.start_requested.connect(lambda c, oid: started.append((c, oid)))
                card.present_offer(zoom, offer_id=12)
                _wait(ENTER_MS + 150)
                card.withdraw_offer(12)
                _wait(EXIT_MS // 2)
                card.present_offer(zoom, offer_id=13)
                _wait(ENTER_MS + 150)
                assert card.isVisible()
                assert card._fade == 1.0
                assert card._surface.graphicsEffect() is None
                card.start_btn.click()
                assert started == [(zoom, 13)]

                set_opacity.assert_not_called()
        finally:
            card.close()

    def test_card_inside_a_window_keeps_its_corner_and_every_action(self):
        """Compositor-managed desktops get the card as part of the main window."""
        from PyQt6.QtCore import QEventLoop, QTimer
        from PyQt6.QtWidgets import QWidget

        from ui_qt.widgets.call_detection_toast import ENTER_MS, CallDetectionCard

        def _wait(ms: int) -> None:
            loop = QEventLoop()
            QTimer.singleShot(ms, loop.quit)
            loop.exec()

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        host = QWidget()
        host.resize(620, 480)
        host.show()
        card = CallDetectionCard(host)
        try:
            events = []
            card.start_requested.connect(lambda c, oid: events.append(("start", oid)))
            card.not_now_requested.connect(lambda oid: events.append(("not now", oid)))
            card.keep_recording_requested.connect(lambda: events.append("keep"))
            card.stop_now_requested.connect(lambda: events.append("stop"))

            card.present_offer(zoom, offer_id=5)
            _wait(ENTER_MS + 150)
            assert card.embedded and not card.isWindow()
            assert card.isVisible()
            assert host.rect().contains(card.geometry())
            assert card.more_btn.isVisibleTo(card)

            # A narrower tile keeps the whole card, wrapping the subtitle.
            for size in ((420, 360), (900, 700)):
                host.resize(*size)
                self.app.processEvents()
                assert host.rect().contains(card.geometry()), size
                assert card.geometry().right() > host.width() - 40, size

            card.start_btn.click()
            card.present_offer(zoom, offer_id=6)
            card.not_now_btn.click()
            card.present_call_ended("Zoom", grace_s=30)
            _wait(ENTER_MS + 150)
            assert host.rect().contains(card.geometry())
            card.keep_recording_btn.click()
            card.present_auto_started(zoom)
            card.stop_recording_btn.click()
            assert events == [("start", 5), ("not now", 6), "keep", "stop"]
        finally:
            card.close()
            host.close()

    def test_card_opened_in_a_small_tile_wraps_its_subtitle_to_fit(self):
        from PyQt6.QtWidgets import QWidget

        from ui_qt.widgets.call_detection_toast import (
            SUBTITLE_MAX_WIDTH,
            CallDetectionCard,
        )

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        host = QWidget()
        host.resize(360, 320)
        host.show()
        card = CallDetectionCard(host)
        try:
            card.present_offer(zoom, offer_id=1)
            assert card.subtitle_label.maximumWidth() < SUBTITLE_MAX_WIDTH
            assert card.sizeHint().width() <= host.width()
            card.withdraw_offer(1)
            card.present_check_in(5400)
            assert card.sizeHint().width() <= host.width()
            assert card.keep_recording_btn.isVisibleTo(card)
            assert card.stop_now_btn.isVisibleTo(card)
        finally:
            card.close()
            host.close()

    @pytest.mark.parametrize("managed", [True, False], ids=["compositor", "classic"])
    def test_controller_presents_every_call_event_on_both_desktops(self, managed):
        """The same card and actions either way; only its home and the notice differ."""
        from types import SimpleNamespace
        from unittest.mock import Mock

        from PyQt6.QtWidgets import QWidget

        from ui_qt.ui_controller import UIController

        class Window(QWidget):
            active = False

            def isActiveWindow(self):
                return self.active

        zoom = candidate_from_microphone(
            ActiveAudioProcess(pid=1, bundle_id="zoom.exe", name="Zoom")
        )
        window = Window()
        window.resize(620, 480)
        window.show()
        ui = SimpleNamespace(
            main_window=window,
            tray_manager=Mock(),
            _call_detection_card=None,
            set_meeting_status=Mock(),
            on_meeting_call_offer_accept=Mock(),
            on_meeting_call_offer_dismiss=Mock(),
            on_meeting_call_provider_policy=Mock(),
            on_meeting_call_offer_timeout=Mock(),
            on_meeting_call_keep_recording=Mock(),
            on_meeting_call_stop_now=Mock(),
            _on_check_in_answered=Mock(),
        )
        ui._ensure_call_detection_card = lambda: (
            UIController._ensure_call_detection_card(ui)
        )
        ui._announce_call_card = lambda title, body: (
            UIController._announce_call_card(ui, title, body)
        )
        notify = ui.tray_manager.show_message
        try:
            with patch("ui_qt.utils.desktop.compositor_managed", return_value=managed):
                UIController.on_meeting_call_detected(ui, zoom, 7)
            card = ui._call_detection_card
            assert card.mode == "offer"
            assert card.embedded is managed
            assert (card.parentWidget() is window) is managed
            if managed:
                notify.assert_called_once_with(
                    "Zoom call detected", zoom.offer_subtitle()
                )
            else:
                notify.assert_not_called()
            card.start_btn.click()
            ui.on_meeting_call_offer_accept.assert_called_once_with(zoom, 7)

            # A focused window already shows the card: no second announcement.
            notify.reset_mock()
            window.active = True
            UIController.on_meeting_call_auto_started(ui, zoom)
            assert card.mode == "auto_started"
            notify.assert_not_called()
            card.stop_recording_btn.click()
            ui.on_meeting_call_stop_now.assert_called_once_with()

            window.active = False
            UIController.on_meeting_call_end_grace_started(ui, "Zoom", 30)
            assert card.mode == "call_ended"
            assert notify.call_count == (1 if managed else 0)
            card.keep_recording_btn.click()
            ui.on_meeting_call_keep_recording.assert_called_once_with()
        finally:
            if ui._call_detection_card is not None:
                ui._call_detection_card.close()
            window.close()

    def test_tray_notification_brings_the_main_window_up_when_clicked(self):
        from unittest.mock import Mock

        from ui_qt.system_tray import SystemTrayManager

        window = Mock()
        tray = SystemTrayManager(window)
        try:
            tray.available = True
            with (
                patch.object(tray, "supportsMessages", return_value=True),
                patch.object(tray, "showMessage") as shown,
            ):
                tray.show_message("Zoom call detected", "Start Meeting Mode?")
            assert shown.call_args[0][:2] == ("Zoom call detected", "Start Meeting Mode?")
            tray.messageClicked.emit()
            window.restore_from_tray.assert_called_once_with()

            tray.available = False
            with patch.object(tray, "showMessage") as shown:
                tray.show_message("Zoom call detected", "Start Meeting Mode?")
            shown.assert_not_called()
        finally:
            tray.hide()

    def test_settings_meeting_calls_page_persists_and_reloads(self):
        from services.settings import (
            MeetingCallDetectionPolicy,
            SettingsKey,
            SettingsManager,
        )
        from ui_qt.dialogs import settings_dialog as module
        from ui_qt.dialogs.settings_destinations import MEETING_CALLS

        with tempfile.TemporaryDirectory() as folder:
            manager = SettingsManager(os.path.join(folder, "settings.json"))
            with patch.object(module, "settings_manager", manager):
                dialog = module.SettingsDialog()
                try:
                    assert any(
                        entry.title == "Meeting check-in" and entry.destination == MEETING_CALLS
                        for entry in dialog._search_index()
                    )
                    dialog.ensure_page(MEETING_CALLS)
                    combo = dialog.meeting_call_policy_combo
                    check = dialog.meeting_call_auto_stop_check
                    reminder = dialog.meeting_check_in_combo

                    assert combo.currentData() == MeetingCallDetectionPolicy.ASK
                    assert check.isChecked() is False
                    assert f"{AUTO_STOP_GRACE_S:g}-second countdown" in check.accessibleDescription()
                    assert "Keep recording" in check.accessibleDescription()
                    assert reminder.currentText() == "Off"
                    reminder.setCurrentIndex(reminder.findData(90))
                    assert manager.get(SettingsKey.MEETING_CHECK_IN_MINUTES) == 90

                    # Change default policy & enable auto-stop
                    combo.setCurrentIndex(combo.findData(MeetingCallDetectionPolicy.ALWAYS_RECORD))
                    check.setChecked(True)
                    assert manager.get(SettingsKey.MEETING_CALL_DETECTION_POLICY) == MeetingCallDetectionPolicy.ALWAYS_RECORD
                    assert manager.get(SettingsKey.MEETING_CALL_AUTO_STOP) is True

                    # Change per-app policy for Zoom
                    zoom_combo = dialog.meeting_calls._app_combos["us.zoom.xos"]
                    zoom_combo.setCurrentIndex(zoom_combo.findData(MeetingCallDetectionPolicy.DONT_OFFER))
                    saved_apps = manager.get(SettingsKey.MEETING_CALL_DETECTION_APPS)
                    assert saved_apps["us.zoom.xos"]["policy"] == MeetingCallDetectionPolicy.DONT_OFFER
                finally:
                    dialog.close()

                # Reload in a fresh SettingsDialog and verify persistence
                dialog2 = module.SettingsDialog()
                try:
                    dialog2.ensure_page(MEETING_CALLS)
                    assert dialog2.meeting_call_policy_combo.currentData() == MeetingCallDetectionPolicy.ALWAYS_RECORD
                    assert dialog2.meeting_call_auto_stop_check.isChecked() is True
                    assert dialog2.meeting_check_in_combo.currentData() == 90
                    assert (
                        dialog2.meeting_calls._app_combos["us.zoom.xos"].currentData()
                        == MeetingCallDetectionPolicy.DONT_OFFER
                    )
                finally:
                    dialog2.close()

    @pytest.mark.parametrize("mode", ["classic", "omarchy"])
    def test_meeting_check_in_follows_recording_time_and_repeats_after_answer(self, mode, monkeypatch):
        from unittest.mock import Mock

        from PyQt6.QtWidgets import QMessageBox

        from services.settings import SettingsKey, settings_manager
        from ui_qt.ui_controller import UIController

        monkeypatch.setenv("OPENWHISPER_UI", mode)
        ui = UIController()
        ui.on_meeting_end = Mock()
        ui.on_meeting_call_keep_recording = Mock()
        ui.tray_manager.show_message = Mock()
        try:
            with patch("ui_qt.widgets.meeting_mode_tab.time") as clock:
                clock.monotonic.return_value = 0
                ui.on_meeting_state_changed({
                    "active": True, "status": "active", "elapsed_s": 0, "elapsed_at": 0,
                })
                tab = ui.main_window.meeting_mode_tab
                tick = tab._elapsed_timer.timeout.emit
                clock.monotonic.return_value = 7200
                tick()
                assert ui._call_detection_card is None  # Off by default.

                settings_manager.save_setting(SettingsKey.MEETING_CHECK_IN_MINUTES, 90)
                tick()
                card = ui._call_detection_card
                assert card.mode == "check_in"
                assert card.timeout_bar.isHidden()
                assert not card._dismiss_timer.isActive()
                assert not card._countdown_timer.isActive()
                assert card.stop_now_btn.text() == "End meeting"
                clock.monotonic.return_value = 7500
                tick()
                assert card.subtitle_label.text() == "Recording for 2h 5m"
                assert ui.tray_manager.show_message.call_count == int(card.embedded)
                ui.on_meeting_end.assert_not_called()
                card.keep_recording_btn.click()
                assert card.mode == "idle"
                ui.on_meeting_call_keep_recording.assert_not_called()

                ui.on_meeting_state_changed({
                    "paused": True, "status": "paused", "elapsed_s": 7500, "elapsed_at": 7500,
                })
                clock.monotonic.return_value += 7200
                tick()
                assert card.mode == "idle"
                ui.on_meeting_state_changed({
                    "paused": False, "status": "active", "elapsed_s": 7500, "elapsed_at": 14700,
                })
                clock.monotonic.return_value += 5399
                tick()
                assert card.mode == "idle"
                clock.monotonic.return_value += 1
                tick()
                assert card.mode == "check_in"

                with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    card.stop_now_btn.click()
                ui.on_meeting_end.assert_called_once_with()
                assert card.mode == "idle"
        finally:
            ui.cleanup()

    def test_check_in_respects_call_countdown_and_clears_on_disable_pause_and_end(self):
        from services.settings import SettingsKey, settings_manager
        from ui_qt.ui_controller import UIController

        key = SettingsKey.MEETING_CHECK_IN_MINUTES
        settings_manager.save_setting(key, 60)
        ui = UIController()
        try:
            ui.on_meeting_state_changed({"active": True, "status": "active", "elapsed_s": 3600})
            tick = ui.main_window.meeting_mode_tab._elapsed_timer.timeout.emit
            tick()
            card = ui._call_detection_card
            assert card.mode == "check_in"
            ui.on_meeting_call_end_grace_started("Zoom", 30)
            tick()
            assert card.mode == "call_ended"
            assert not card.timeout_bar.isHidden()
            assert card.stop_now_btn.text() == "Stop now"
            ui.on_meeting_call_end_grace_cancelled("resumed")
            tick()
            assert card.mode == "check_in"
            settings_manager.save_setting(key, 0)
            tick()
            assert card.mode == "idle"
            settings_manager.save_setting(key, 60)
            tick()
            assert card.mode == "check_in"
            ui.on_meeting_state_changed({"paused": True, "status": "paused"})
            assert card.mode == "idle"
            ui.on_meeting_state_changed({"paused": False, "status": "active"})
            tick()
            card._close_btn.click()
            tick()
            assert card.mode == "idle"

            ui.on_meeting_state_changed({"active": False, "status": "ended"})
            ui.on_meeting_state_changed({"active": True, "status": "active", "elapsed_s": 3600})
            tick()
            assert card.mode == "check_in"
            ui.on_meeting_state_changed({"active": True, "status": "ending"})
            tick()
            assert card.mode == "idle"
        finally:
            ui.cleanup()

    def test_settings_call_app_rows_have_their_group_to_themselves(self):
        from PyQt6.QtWidgets import QGridLayout

        from services.settings import SettingsManager
        from ui_qt.dialogs import settings_dialog as module
        from ui_qt.dialogs.settings_destinations import MEETING_CALLS

        with tempfile.TemporaryDirectory() as folder:
            manager = SettingsManager(os.path.join(folder, "settings.json"))
            with patch.object(module, "settings_manager", manager):
                dialog = module.SettingsDialog()
                try:
                    dialog.ensure_page(MEETING_CALLS)
                    rows = dialog.meeting_calls.meeting_call_apps_container
                    grids = [
                        grid
                        for grid in dialog.findChildren(QGridLayout)
                        if grid.indexOf(rows) >= 0
                    ]
                    # The hint once sat in this grid as a tile of its own, so
                    # in two columns the rows got the right half of the page.
                    assert len(grids) == 1 and grids[0].count() == 1
                finally:
                    dialog.close()
