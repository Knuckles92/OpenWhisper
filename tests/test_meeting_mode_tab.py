import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication,
    QLabel,
    QPushButton,
)

from services.settings import MeetingAgentCore, SettingsKey, settings_manager
from ui_qt.main_window import MainWindow
from ui_qt.widgets.meeting_mode_tab import (
    MeetingModeTab,
    NoteTaker,
    ai_insights_destination,
    meeting_audio_shows_platform_warning,
    meeting_audio_support_copy,
)
from ui_qt.widgets.tabbed_content import TabbedContentWidget


class TestMeetingModeTabRegistration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.load_settings = patch.object(
            settings_manager,
            "load_all_settings",
            return_value={},
        )
        self.get_setting = patch.object(
            settings_manager,
            "get",
            side_effect=lambda key, default=None: default,
        )
        self.save_setting = patch.object(settings_manager, "save_setting")
        self.intro = patch(
            "ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro",
            return_value=False,
        )
        self.load_settings.start()
        self.get_setting.start()
        self.save_setting.start()
        self.intro.start()
        self.window = MainWindow()

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.save_setting.stop()
        self.get_setting.stop()
        self.load_settings.stop()
        self.intro.stop()

    def test_meeting_mode_is_the_last_tab(self):
        self.assertEqual(TabbedContentWidget.TAB_MEETING_MODE, 2)
        self.assertEqual(self.window.tabbed_content.tab_bar.count(), 3)
        self.assertEqual(
            self.window.tabbed_content.tab_bar.tabText(
                TabbedContentWidget.TAB_MEETING_MODE
            ),
            "Meeting Mode",
        )
        meeting_tab = self.window.meeting_mode_tab
        self.assertIs(
            self.window.tabbed_content.stack.widget(
                TabbedContentWidget.TAB_MEETING_MODE
            ),
            meeting_tab,
        )
        self.assertFalse(hasattr(self.window, "meeting_panel"))

    def test_launch_controls_are_named_and_keyboard_reachable(self):
        tab = self.window.meeting_mode_tab

        self.assertEqual(tab.accessibleName(), "Meeting Mode")
        self.assertTrue(tab.accessibleDescription())
        self.assertTrue(tab.note_taker_group.accessibleDescription())
        for card in tab.note_taker_cards.values():
            self.assertNotEqual(card.focusPolicy(), Qt.FocusPolicy.NoFocus)
            self.assertTrue(card.accessibleName())
            self.assertTrue(card.accessibleDescription())
        self.assertTrue(tab.dashboard_button.accessibleDescription())
        prompt_button = tab.agent_prompt_button
        self.assertIs(prompt_button.parentWidget(), tab.note_taker_cards[NoteTaker.OWN])
        self.assertIn("MCP", prompt_button.toolTip())
        self.assertEqual(prompt_button.accessibleDescription(), prompt_button.toolTip())

        tab.set_status_text("Paused")
        self.assertEqual(
            tab.status_pill.accessibleName(),
            "Meeting status: Paused",
        )
        self.assertEqual(
            self.window.title_bar.close_btn.accessibleName(),
            "Close window",
        )

    def test_sidebar_switches_to_past_meetings_for_meeting_mode(self):
        self.assertFalse(self.window.history_sidebar.content_widget.isHidden())
        self.assertTrue(
            self.window.history_sidebar.meetings_content_widget.isHidden()
        )

        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_MEETING_MODE
        )

        self.assertTrue(self.window.history_sidebar.content_widget.isHidden())
        self.assertFalse(
            self.window.history_sidebar.meetings_content_widget.isHidden()
        )
        self.assertEqual(self.window.sidebar_action.text(), "Past Meetings")
        self.assertIn("Past Meetings", self.window.history_edge_tab.toolTip())

    def test_compact_mode_does_not_require_footer_meeting_strip(self):
        self.window.set_compact_mode(True)
        self.assertTrue(self.window._compact_mode)
        self.assertFalse(self.window.tabbed_content.isVisibleTo(self.window))
        self.window.set_compact_mode(False)
        self.assertTrue(self.window.tabbed_content.isVisibleTo(self.window))
        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_MEETING_MODE
        )
        self.assertEqual(
            self.window.tabbed_content.current_index(),
            TabbedContentWidget.TAB_MEETING_MODE,
        )

    def test_expanded_past_meetings_keeps_primary_controls_visible(self):
        """The sidebar must not clip Start, cloud copy, or the tab label."""
        self.window.show()
        self.window.resize(985, 800)
        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_MEETING_MODE
        )
        self.window.history_sidebar._set_sidebar_width(
            self.window.history_sidebar.EXPANDED_WIDTH
        )
        for _ in range(5):
            self.app.processEvents()

        tab = self.window.meeting_mode_tab
        viewport = tab.scroll_area.viewport()
        for control in (tab.note_taker_cards[NoteTaker.OWN], tab.start_button):
            top_left = control.mapTo(viewport, QPoint(0, 0))
            self.assertGreaterEqual(top_left.x(), 0)
            self.assertGreaterEqual(top_left.y(), 0)
            self.assertLessEqual(top_left.x() + control.width(), viewport.width())
            self.assertLessEqual(top_left.y() + control.height(), viewport.height())

        tab_bar = self.window.tabbed_content.tab_bar
        meeting_rect = tab_bar.tabRect(TabbedContentWidget.TAB_MEETING_MODE)
        # Three expanding tabs share the leftover width after the 380px
        # sidebar. "Meeting Mode" is the longest label; require a usable
        # tab, not a width that only fits at the window maximum.
        self.assertGreaterEqual(meeting_rect.width(), 120)
        self.assertGreaterEqual(
            meeting_rect.width(),
            tab_bar.tabRect(TabbedContentWidget.TAB_QUICK_RECORD).width() - 2,
        )


class TestMeetingModeWindowHeight(unittest.TestCase):
    """The stage changes what it shows without moving the window."""

    FINALIZATION = {
        "status": "running",
        "message": "Preparing final report...",
        "current_step": 3,
        "total_steps": 4,
        "step_details": (
            "Synthesizing executive summary, key decisions, and action "
            "items over 6 segments..."
        ),
        "steps": [
            {"id": "redecode", "name": "Audio Re-transcription", "status": "completed"},
            {"id": "polish", "name": "Transcript Cleanup", "status": "completed"},
            {"id": "consolidation", "name": "Summary & Action Items", "status": "running"},
            {"id": "finalize", "name": "State Finalization", "status": "pending"},
        ],
    }

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.load_settings = patch.object(
            settings_manager, "load_all_settings", return_value={}
        )
        self.get_setting = patch.object(
            settings_manager,
            "get",
            side_effect=lambda key, default=None: default,
        )
        self.save_setting = patch.object(settings_manager, "save_setting")
        self.intro = patch(
            "ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro",
            return_value=False,
        )
        self.load_settings.start()
        self.get_setting.start()
        self.save_setting.start()
        self.intro.start()

        self.window = MainWindow()
        self.window.show()
        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_MEETING_MODE
        )
        from PyQt6.QtCore import QRect
        self.window._available_screen_rect = lambda: QRect(0, 0, 1920, 1080)
        self.window._max_usable_height = lambda: 1080
        self._settle()

    def tearDown(self):
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.save_setting.stop()
        self.get_setting.stop()
        self.load_settings.stop()
        self.intro.stop()

    def _settle(self):
        """Wait out the window's resize animations; a tab can change both axes."""
        still = 0
        for _ in range(40):
            QTest.qWait(120)
            still = 0 if self.window._resize_animation_running() else still + 1
            if still == 3:
                break
        self.app.processEvents()

    def _step_rows(self):
        layout = self.window.meeting_mode_tab.finalization_steps_layout
        return [layout.itemAt(i).widget() for i in range(layout.count())]

    def test_stage_changes_never_resize_the_window(self):
        """Idle, live, wrap-up and back share one window size beside the column."""
        tab = self.window.meeting_mode_tab
        # Fit again now that the screen is wide enough for both panes.
        self.window._refit_page()
        self._settle()
        self.assertFalse(tab.split.stacked)
        size = self.window.size()

        tab.set_meeting_state({"active": True, "status": "active"})
        self._settle()
        self.assertEqual(tab.stage_state, "live")
        self.assertEqual(self.window.size(), size)

        for dashboard in ({}, {"dashboard_available": True}):
            with self.subTest(dashboard=dashboard):
                tab.set_meeting_state({
                    "active": False,
                    "status": "ended",
                    "finalization": self.FINALIZATION,
                    **dashboard,
                })
                self._settle()
                self.assertEqual(tab.stage_state, "result")
                self.assertEqual(self.window.size(), size)
                steps_widget = tab.finalization_steps_widget
                self.assertGreaterEqual(
                    steps_widget.height(), steps_widget.minimumSizeHint().height()
                )
                for row in self._step_rows():
                    self.assertGreaterEqual(row.height(), row.minimumSizeHint().height())
                    self.assertGreater(row.x(), 0)
                    self.assertLess(row.x() + row.width(), steps_widget.width())

                tab.set_meeting_state({
                    "status": "idle",
                    "active": False,
                    "finalization": None,
                })
                self._settle()
                self.assertEqual(tab.stage_state, "empty")
                self.assertEqual(self.window.size(), size)
                self.assertEqual(tab.scroll_area.verticalScrollBar().maximum(), 0)

    def test_narrow_window_stacks_the_column_above_the_stage(self):
        tab = self.window.meeting_mode_tab
        self.window.resize(640, self.window.height())
        self._settle()
        self.assertTrue(tab.split.stacked)
        self.assertLess(
            tab.start_button.mapTo(tab, QPoint()).y(),
            tab.stage.mapTo(tab, QPoint()).y(),
        )

    def test_switch_to_and_from_meeting_mode_adjusts_height(self):
        """Each tab brings back its own fitted height."""
        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_QUICK_RECORD
        )
        self._settle()
        resting_height = self.window.height()

        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_MEETING_MODE
        )
        self._settle()
        self.assertNotEqual(self.window.height(), resting_height)

        self.window.tabbed_content.set_current_index(
            TabbedContentWidget.TAB_QUICK_RECORD
        )
        self._settle()
        self.assertEqual(self.window.height(), resting_height)

class TestMeetingModeTabState(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.get_setting = patch.object(
            settings_manager,
            "get",
            side_effect=lambda key, default=None: (
                False if key == SettingsKey.MEETING_CLOUD_LAST_ENABLED else default
            ),
        )
        self.get_setting.start()
        self.tab = MeetingModeTab()

    def tearDown(self):
        self.tab.deleteLater()
        self.app.processEvents()
        self.get_setting.stop()

    def _show_result(self, finalization, status="ended", **extra):
        """Show an inactive meeting's result card and let the layout settle."""
        self.tab.set_meeting_state({
            "active": False, "status": status, "finalization": finalization, **extra,
        })
        self.app.processEvents()

    def test_finished_meeting_exposes_copy_and_step_details(self):
        self._show_result({"status": "completed", "steps": [
            {"id": "polish", "status": "skipped", "detail": "AI insights are off."},
        ]}, meeting_id="saved-meeting")
        copied = []
        self.tab.copy_transcript_requested.connect(copied.append)
        self.assertFalse(self.tab.finalization_copy_button.isHidden())
        self.tab.finalization_copy_button.click()
        self.assertEqual(copied, ["saved-meeting"])
        step = self.tab.finalization_steps_layout.itemAt(0).widget()
        self.assertEqual(step.toolTip(), "AI insights are off.")

    def test_unchanged_finalization_steps_keep_their_rows(self):
        def finalization(status):
            return {"finalization": {"status": "failed", "steps": [
                {"id": "polish", "name": "Polish", "status": status},
                {"id": "finalize", "name": "Save", "status": "completed"},
            ]}}

        def rows():
            layout = self.tab.finalization_steps_layout
            return [layout.itemAt(index).widget() for index in range(layout.count())]

        self.tab.set_meeting_state(finalization("failed"))
        first = rows()
        self.assertEqual(len(first), 2)
        self.tab.set_meeting_state({"dashboard_available": True})
        self.tab.set_meeting_state(finalization("failed"))
        self.assertEqual(rows(), first)
        self.tab.set_meeting_state(finalization("completed"))
        self.assertNotEqual(rows(), first)

    def test_an_elapsed_update_does_not_restart_a_paused_clock(self):
        self.tab.set_meeting_state({"active": True, "paused": False, "status": "active"})
        self.tab.set_meeting_state({"paused": True})
        self.tab.set_meeting_state({"paused": True, "elapsed_s": 65})
        self.assertIsNone(self.tab._running_since)
        self.assertEqual(self.tab.elapsed_label.text(), "01:05")
        self.tab.set_meeting_state({"paused": False})
        self.assertIsNotNone(self.tab._running_since)

    def test_retained_state_keeps_the_clock_through_pause_and_resume(self):
        # The main window merges each payload into the retained state and
        # passes the merge on, so every call below re-sends older fields.
        now = [1000.0]
        retained = {}

        def deliver(payload):
            retained.update(payload)
            self.tab.set_meeting_state(dict(retained))

        with patch("ui_qt.widgets.meeting_mode_tab.time.monotonic", lambda: now[0]):
            deliver({"active": True, "paused": False, "status": "active",
                     "elapsed_s": 0.0, "elapsed_at": now[0]})
            now[0] += 89
            deliver({"active": True, "paused": True, "status": "paused",
                     "elapsed_s": 89.0, "elapsed_at": now[0]})
            self.assertEqual(self.tab.elapsed_label.text(), "01:29")
            now[0] += 10
            self.tab._refresh_elapsed()
            self.assertEqual(self.tab.elapsed_label.text(), "01:29")
            deliver({"active": True, "paused": False, "status": "active",
                     "elapsed_s": 89.0, "elapsed_at": now[0]})
            now[0] += 21
            deliver({"cloud_enabled": True})
            self.assertEqual(self.tab.elapsed_label.text(), "01:50")

    def test_state_replayed_into_a_new_tab_counts_from_when_it_was_read(self):
        now = [1000.0]
        with patch("ui_qt.widgets.meeting_mode_tab.time.monotonic", lambda: now[0]):
            self.tab.set_meeting_state({"active": True, "paused": False, "status": "active",
                                        "elapsed_s": 30.0, "elapsed_at": now[0] - 60})
            self.assertEqual(self.tab.elapsed_label.text(), "01:30")
            self.tab.set_meeting_state({"paused": True, "status": "paused",
                                        "elapsed_s": 95.0, "elapsed_at": now[0] - 40})
            self.assertEqual(self.tab.elapsed_label.text(), "01:35")
            self.assertIsNone(self.tab._running_since)

    def test_idle_shows_start_controls(self):
        """Idle layout exposes Start Meeting and hides session controls."""
        self.assertFalse(self.tab.idle_card.isHidden())
        self.assertTrue(self.tab.session_card.isHidden())
        self.assertFalse(self.tab.is_meeting_active)
        self.assertTrue(self.tab.demo_button.isHidden())

    def test_platform_copy_does_not_promise_unavailable_system_audio(self):
        subtitle, linux_hint = meeting_audio_support_copy("linux")
        with patch(
            "ui_qt.widgets.meeting_mode_tab.meeting_mode_supported",
            side_effect=lambda platform=None: platform == "darwin",
        ):
            with patch("meeting.platform.uses_coreaudio_tap", return_value=True):
                _, mac_tap_hint = meeting_audio_support_copy("darwin")
            with patch("meeting.platform.uses_coreaudio_tap", return_value=False):
                _, mac_sck_hint = meeting_audio_support_copy("darwin")
        _, win_hint = meeting_audio_support_copy("win32")

        self.assertIn("when supported", subtitle)
        self.assertIn("PulseAudio", linux_hint)
        self.assertTrue(
            "is a preview" in linux_hint
            or "not a supported" in linux_hint
        )
        self.assertNotIn("publicly promoted", linux_hint)
        self.assertIn("WASAPI", win_hint)
        # macOS 14.2+ uses Core Audio Process Taps (System Audio Recording Only),
        # while macOS 13-14.1 falls back to ScreenCaptureKit (Screen Recording).
        self.assertIn("Core Audio Process Taps", mac_tap_hint)
        self.assertIn("System Audio Recording Only", mac_tap_hint)
        self.assertNotIn("not a supported", mac_tap_hint)
        self.assertIn("ScreenCaptureKit", mac_sck_hint)
        self.assertIn("Screen Recording permission", mac_sck_hint)
        self.assertNotIn("not a supported", mac_sck_hint)
        _, expected = meeting_audio_support_copy()
        self.assertEqual(self.tab.subtitle.toolTip(), expected)
        self.assertEqual(self.tab.platform_hint.text(), expected)
        self.assertEqual(
            self.tab.platform_hint.isHidden(),
            not meeting_audio_shows_platform_warning(),
        )
        self.assertFalse(meeting_audio_shows_platform_warning("win32"))
        # Linux stays warning-visible until public promotion is attested.
        self.assertTrue(meeting_audio_shows_platform_warning("linux"))
        with patch(
            "ui_qt.widgets.meeting_mode_tab.meeting_mode_supported",
            return_value=True,
        ):
            self.assertFalse(meeting_audio_shows_platform_warning("darwin"))
        with patch(
            "ui_qt.widgets.meeting_mode_tab.meeting_mode_supported",
            return_value=False,
        ):
            self.assertTrue(meeting_audio_shows_platform_warning("darwin"))

    def test_platform_copy_marks_pre_screencapturekit_macos_unsupported(self):
        with patch("ui_qt.widgets.meeting_mode_tab.meeting_mode_supported",
                   return_value=False):
            _, mac_hint = meeting_audio_support_copy("darwin")
        self.assertIn("macOS is not a supported", mac_hint)
        self.assertIn("microphone audio only", mac_hint)

    def test_developer_mode_shows_demo_meeting_control(self):
        """Developer mode reveals the demo loader on the idle Meeting tab."""
        received = []
        self.tab.demo_requested.connect(received.append)
        self.tab.set_developer_mode(True)
        self.app.processEvents()

        self.assertFalse(self.tab.demo_button.isHidden())

        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.tab.demo_button.click()
        self.assertEqual(received, [True])

        self.tab.set_meeting_state({"active": True, "status": "active"})
        self.app.processEvents()
        self.assertTrue(self.tab.demo_button.isHidden())

    def test_live_pulses_status_line_tracks_jev_and_insights(self):
        from ui_qt.widgets.meeting_mode_tab import live_pulses_status_text
        from services.settings import TypeSafeProvider

        off_settings = {
            SettingsKey.TYPESAFE_ENABLED: False,
            SettingsKey.TYPESAFE_HIGHLIGHTS_ENABLED: True,
        }
        self.assertEqual(live_pulses_status_text(off_settings, cloud_enabled=True), "")

        on_settings = {
            SettingsKey.TYPESAFE_ENABLED: True,
            SettingsKey.TYPESAFE_HIGHLIGHTS_ENABLED: True,
            SettingsKey.TYPESAFE_PROVIDER: TypeSafeProvider.TYPESAFE,
        }
        with patch("services.ai.typesafe.key_present", return_value=True):
            self.assertEqual(
                live_pulses_status_text(on_settings, cloud_enabled=True),
                "Live pulses · Jev on",
            )
            self.assertIn(
                "turn on AI insights",
                live_pulses_status_text(on_settings, cloud_enabled=False),
            )
        with patch("services.ai.typesafe.key_present", return_value=False):
            self.assertIn(
                "add API key",
                live_pulses_status_text(on_settings, cloud_enabled=True),
            )

    def test_active_payload_switches_layout(self):
        """Active state payload swaps to the in-meeting session card."""
        self.tab.set_meeting_state(
            {"active": True, "status": "active", "elapsed_s": 65}
        )
        self.app.processEvents()

        self.assertTrue(self.tab.is_meeting_active)
        self.assertTrue(self.tab.idle_card.isHidden())
        self.assertFalse(self.tab.session_card.isHidden())
        self.assertEqual(self.tab.status_pill.text(), "Active")
        self.assertEqual(self.tab.elapsed_label.text(), "01:05")

    def test_transcription_warning_survives_end_only_for_the_affected_meeting(self):
        self.tab.resize(640, 680)
        self.tab.show()
        self.tab.set_meeting_state({"active": True, "status": "active", "meeting_id": "m1"})
        label = self.tab.transcription_warning
        self.assertTrue(label.isHidden())
        for message in ("First failure", "Retry saved audio " + "a" * 150):
            warning = {"meeting_id": "m1", "message": message}
            self.tab.set_meeting_state({"transcription_warning": warning})
            self.app.processEvents()
            self.assertEqual(label.text(), message)
            self.assertTrue(label.isVisible())
            self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))
            self.assertTrue(self.tab.end_button.isEnabled())

        self.tab.set_meeting_state({"active": False, "status": "ended", "meeting_id": "m1"})
        self.assertFalse(label.isHidden())
        self.assertEqual(label.text(), warning["message"])
        self.tab.set_meeting_state({"meeting_id": "m2", "transcription_warning": warning})
        self.assertTrue(label.isHidden())
        self.assertEqual(label.text(), "")

    def test_starting_is_non_active_and_does_not_run_timer(self):
        """Startup shows progress without exposing live controls or a timer."""
        self.tab.set_meeting_state({"active": False, "status": "starting"})
        self.app.processEvents()

        self.assertFalse(self.tab.is_meeting_active)
        self.assertTrue(self.tab.idle_card.isHidden())
        self.assertFalse(self.tab.session_card.isHidden())
        self.assertEqual(self.tab.status_pill.text(), "Starting")
        self.assertFalse(self.tab._elapsed_timer.isActive())
        self.assertFalse(self.tab.pause_button.isEnabled())
        self.assertFalse(self.tab.end_button.isEnabled())
        self.assertEqual(self.tab.elapsed_label.text(), "00:00")

    def test_startup_status_does_not_flash_idle_before_active_confirmation(self):
        self.tab.set_meeting_state({"active": False, "status": "starting"})

        # Engine status can arrive before the runtime confirms startup.
        for payload in ({"status": "active"}, {"status": "active", "active": False}):
            self.tab.set_meeting_state(payload)
            self.app.processEvents()
            self.assertTrue(self.tab.idle_card.isHidden())
            self.assertFalse(self.tab.session_card.isHidden())
            self.assertEqual(self.tab.status_pill.text(), "Starting")
            self.assertFalse(self.tab.is_meeting_active)
            self.assertFalse(self.tab._elapsed_timer.isActive())
            self.assertFalse(self.tab.pause_button.isEnabled())
            self.assertFalse(self.tab.end_button.isEnabled())

        self.tab.set_meeting_state({"active": True, "status": "active"})
        self.app.processEvents()
        self.assertTrue(self.tab.idle_card.isHidden())
        self.assertFalse(self.tab.session_card.isHidden())
        self.assertEqual(self.tab.status_pill.text(), "Active")
        self.assertTrue(self.tab._elapsed_timer.isActive())
        self.assertTrue(self.tab.pause_button.isEnabled())
        self.assertTrue(self.tab.end_button.isEnabled())

    def test_startup_failure_returns_to_idle_after_early_active_status(self):
        self.tab.set_meeting_state({"active": False, "status": "starting"})
        self.tab.set_meeting_state({"status": "active"})
        self.tab.set_meeting_state({"active": False, "status": "failed"})
        self.app.processEvents()

        self.assertFalse(self.tab.idle_card.isHidden())
        self.assertTrue(self.tab.session_card.isHidden())
        self.assertFalse(self.tab._elapsed_timer.isActive())

    def test_start_emits_cloud_choice(self):
        """Start Meeting emits the current AI insights choice."""
        received = []
        self.tab.start_requested.connect(
            lambda cloud, brief: received.append((cloud, brief))
        )
        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.tab.start_button.click()
        self.assertEqual(received, [(True, "")])

    def test_start_emits_typed_meeting_brief(self):
        """The pre-meeting brief rides along with the start request."""
        received = []
        self.tab.start_requested.connect(
            lambda cloud, brief: received.append((cloud, brief))
        )
        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.tab.brief_input.setPlainText(
            "  Capture every objection to the vendor choice.  "
        )
        self.tab.start_button.click()
        self.assertEqual(
            received, [(True, "Capture every objection to the vendor choice.")]
        )

    def test_brief_is_hidden_while_ai_insights_are_off(self):
        """The brief only steers AI insights, so without them it goes away."""
        received = []
        self.tab.start_requested.connect(
            lambda cloud, brief: received.append((cloud, brief))
        )
        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.tab.brief_input.setPlainText("Capture every objection.")
        self.assertFalse(self.tab.brief_panel.isHidden())

        self.tab.choose_note_taker(NoteTaker.NONE)
        self.assertTrue(self.tab.brief_panel.isHidden())
        # Hidden text is kept for later but never sent.
        self.assertEqual(
            self.tab.brief_input.toPlainText(), "Capture every objection."
        )
        self.tab.start_button.click()
        self.assertEqual(received, [(False, "")])

        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.assertFalse(self.tab.brief_panel.isHidden())
        self.tab.start_button.click()
        self.assertEqual(received[-1], (True, "Capture every objection."))

    def test_brief_follows_choices_the_runtime_reports_back(self):
        """A declined consent dialog puts the pick back to "No one", silently."""
        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.tab.set_meeting_state({"cloud_enabled": False})
        self.assertFalse(self.tab.ai_insights_enabled)
        self.assertEqual(self.tab.note_taker, NoteTaker.NONE)
        self.assertTrue(self.tab.brief_panel.isHidden())
        self.tab.set_meeting_state({"cloud_enabled": True})
        self.assertFalse(self.tab.brief_panel.isHidden())

    def test_long_meeting_brief_shows_the_limit_and_blocks_start(self):
        from meeting.state.patches import MAX_INTENT_LEN

        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.tab.brief_input.setPlainText("b" * (MAX_INTENT_LEN + 500))
        self.assertEqual(len(self.tab.meeting_brief()), MAX_INTENT_LEN)
        self.assertIn("Remove 500 characters", self.tab.brief_hint.text())
        self.assertFalse(self.tab.start_button.isEnabled())
        self.tab.choose_note_taker(NoteTaker.NONE)
        self.assertTrue(self.tab.start_button.isEnabled())

    def test_meeting_brief_field_is_hidden_during_a_meeting(self):
        """The brief is a pre-meeting control; the dashboard owns it after."""
        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.assertFalse(self.tab.brief_panel.isHidden())
        self.tab.set_meeting_state({"active": True, "status": "active"})
        self.app.processEvents()
        self.assertTrue(self.tab.idle_card.isHidden())
        self.assertTrue(self.tab.brief_panel.isHidden())
        self.tab.set_meeting_state({"active": False, "status": "idle"})
        self.assertFalse(self.tab.brief_panel.isHidden())

    def test_stage_follows_the_meeting(self):
        self.assertEqual(self.tab.stage_state, "empty")
        self.assertTrue(self.tab.live_actions.isHidden())
        self.tab.set_meeting_state({"active": True, "status": "active"})
        self.assertEqual(self.tab.stage_state, "live")
        self.assertFalse(self.tab.live_actions.isHidden())
        self.assertEqual(self.tab.session_card.property("tone"), "live")
        self.tab.set_meeting_state({"paused": True, "status": "paused"})
        self.assertEqual(self.tab.session_card.property("tone"), "paused")
        self.assertEqual(self.tab.pause_button.text(), "Resume")
        self.tab.set_meeting_state({
            "active": False, "status": "ended", "finalization": {"status": "running"},
        })
        self.assertEqual(self.tab.stage_state, "result")
        self.assertTrue(self.tab.live_actions.isHidden())
        # Start stays in the column and says why it is waiting.
        self.assertFalse(self.tab.start_button.isHidden())
        self.assertFalse(self.tab.start_button.isEnabled())
        self.assertFalse(self.tab.slot_note.isHidden())
        self.assertIn("wrapping up", self.tab.slot_note.text())
        self.tab.set_meeting_state({"finalization": None})
        self.assertEqual(self.tab.stage_state, "empty")
        self.assertTrue(self.tab.slot_note.isHidden())

    def test_recent_meetings_open_from_the_empty_stage(self):
        opened = []
        self.tab.past_meeting_requested.connect(opened.append)
        self.assertTrue(self.tab.recent_box.isHidden())
        self.tab.set_recent_meetings([
            {"id": f"m{n}", "title": f"Meeting {n}", "status": "ended"} for n in range(5)
        ])
        self.assertFalse(self.tab.recent_box.isHidden())
        self.assertEqual([row.meeting_id for row in self.tab.recent_rows], ["m0", "m1", "m2"])
        QTest.keyClick(self.tab.recent_rows[1], Qt.Key.Key_Return)
        self.assertEqual(opened, ["m1"])
        self.tab.set_recent_meetings([])
        self.assertTrue(self.tab.recent_box.isHidden())

    def test_note_taker_cards_explain_themselves_on_hover(self):
        """Each card carries its own wrapped hover help; none needs an icon."""
        for card in self.tab.note_taker_cards.values():
            tooltip = card.toolTip()
            self.assertTrue(tooltip)
            self.assertLessEqual(max(map(len, tooltip.splitlines())), 80)

    def test_who_takes_notes_is_one_choice_of_three(self):
        """No one, OpenWhisper or the user's own agent: one card is marked."""
        cards = self.tab.note_taker_cards
        self.assertEqual(
            [card.title_label.text() for card in cards.values()],
            ["No one", "OpenWhisper", "My own agent"],
        )
        self.assertEqual(self.tab.note_taker_heading.text(), "Who takes notes?")
        self.assertIs(
            self.tab.capability_grid_widget.parentWidget(),
            self.tab.note_taker_group.parentWidget(),
        )
        self.assertEqual(self.tab.note_taker, NoteTaker.NONE)
        self.assertEqual(
            [kind for kind, card in cards.items() if card.isChecked()], [NoteTaker.NONE]
        )

        toggled = []
        self.tab.cloud_toggled.connect(toggled.append)
        cards[NoteTaker.BUILTIN].click()
        self.assertEqual(self.tab.note_taker, NoteTaker.BUILTIN)
        self.assertEqual(
            [kind for kind, card in cards.items() if card.isChecked()],
            [NoteTaker.BUILTIN],
        )
        # Clicking the pick again keeps it: these are radio cards.
        cards[NoteTaker.BUILTIN].click()
        self.assertTrue(cards[NoteTaker.BUILTIN].isChecked())
        cards[NoteTaker.NONE].click()
        self.assertEqual(toggled, [True, False])
        # The built-in note taker's model is named on its card.
        self.assertTrue(self.tab.ai_settings_button.value_text())
        self.assertTrue(self.tab.ai_settings_button.accessibleDescription())

    def test_own_agent_turns_the_builtin_note_taker_off_and_back(self):
        """Handing the notes to your own agent is saved, and OpenWhisper comes back."""
        from services.ai.meeting_agent_route import hand_notes_to_own_agent

        def saved_core():
            return SettingsKey.MEETING_AGENT_CORE.read(settings_manager.load_all_settings())

        settings_manager.save_setting(
            SettingsKey.MEETING_AGENT_CORE, MeetingAgentCore.CLAUDE_CODE
        )
        self.tab.refresh_ai_destination()
        events = []
        self.tab.own_agent_toggled.connect(lambda own: events.append(("own", own)))
        self.tab.own_agent_toggled.connect(hand_notes_to_own_agent)
        self.tab.cloud_toggled.connect(lambda on: events.append(("ai", on)))

        self.tab.note_taker_cards[NoteTaker.OWN].click()
        # The note taker is settled before AI insights (and its consent) turn on.
        self.assertEqual(events, [("own", True), ("ai", True)])
        self.assertEqual(self.tab.note_taker, NoteTaker.OWN)
        self.assertEqual(saved_core(), MeetingAgentCore.NONE)
        # The OpenWhisper card still names what choosing it brings back.
        self.assertIn("Claude Code", self.tab.ai_settings_button.value_text())

        self.tab.note_taker_cards[NoteTaker.BUILTIN].click()
        self.assertEqual(events[2:], [("own", False)])
        self.assertEqual(self.tab.note_taker, NoteTaker.BUILTIN)
        self.assertEqual(saved_core(), MeetingAgentCore.CLAUDE_CODE)

    def test_own_agent_pick_that_is_not_saved_does_not_stick(self):
        """The cards show what Settings holds, and no other note taker steps in."""
        toggled = []
        self.tab.cloud_toggled.connect(toggled.append)
        self.tab.note_taker_cards[NoteTaker.OWN].click()
        self.assertEqual(self.tab.note_taker, NoteTaker.NONE)
        self.assertEqual(toggled, [])

    def test_openwhisper_with_no_note_taker_set_up_opens_settings(self):
        settings_manager.save_setting(SettingsKey.MEETING_AGENT_CORE, MeetingAgentCore.NONE)
        self.tab.refresh_ai_destination()
        self.tab.note_taker_cards[NoteTaker.OWN].click()
        self.assertEqual(self.tab.note_taker, NoteTaker.OWN)
        self.assertEqual(self.tab.ai_settings_button.value_text(), "Choose a note taker")

        requested = []
        handed = []
        self.tab.ai_settings_requested.connect(lambda: requested.append(True))
        self.tab.own_agent_toggled.connect(handed.append)
        builtin_card = self.tab.note_taker_cards[NoteTaker.BUILTIN]
        builtin_card.click()
        self.assertEqual(requested, [True])
        self.assertEqual(handed, [])
        self.assertEqual(self.tab.note_taker, NoteTaker.OWN)
        self.assertFalse(builtin_card.isChecked())

    def test_a_running_meeting_keeps_its_note_taker(self):
        """Mid-meeting, notes can stop or resume but not change hands."""
        cards = self.tab.note_taker_cards
        cards[NoteTaker.BUILTIN].click()
        self.tab.set_meeting_state({"active": True, "status": "active"})
        handed = []
        toggled = []
        self.tab.own_agent_toggled.connect(handed.append)
        self.tab.cloud_toggled.connect(toggled.append)

        self.assertTrue(cards[NoteTaker.OWN].property("locked"))
        cards[NoteTaker.OWN].click()
        self.assertEqual(handed, [])
        self.assertEqual(self.tab.note_taker, NoteTaker.BUILTIN)
        self.assertFalse(cards[NoteTaker.OWN].isChecked())

        cards[NoteTaker.NONE].click()
        cards[NoteTaker.BUILTIN].click()
        self.assertEqual(toggled, [False, True])

        self.tab.set_meeting_state({"active": False, "status": "ended"})
        self.assertFalse(cards[NoteTaker.OWN].property("locked"))

    def test_remote_speech_status_names_actual_host_and_connection(self):
        speech = {"source": "remote", "host": "devbox", "model": "base", "connected": False,
                  "message": "Reconnecting; audio saved locally."}
        self.tab.set_meeting_state({"active": True, "status": "active", "speech": speech})
        self.assertIn("devbox", self.tab.speech_tile.toolTip())
        self.assertIn("Reconnecting", self.tab.speech_tile.value_text())
        self.assertIn("Reconnecting", self.tab.speech_tile.toolTip())
        self.tab.set_meeting_state({"speech": {**speech, "connected": True}})
        self.assertIn("devbox", self.tab.speech_tile.value_text())
        self.assertNotIn("Reconnecting", self.tab.speech_tile.toolTip())

    def test_beta_tag_marks_the_title_not_the_speech_note(self):
        """Beta labels the feature, so it shares a row with the title only."""
        title = self.tab.column.findChild(QLabel, "meetingColumnTitle")
        self.assertEqual(title.text(), "Meeting Mode")
        body = self.tab.column.layout()
        heading = body.itemAt(0).layout()
        self.assertGreaterEqual(heading.indexOf(title), 0)
        self.assertGreaterEqual(heading.indexOf(self.tab.beta_tag), 0)
        self.assertIn("inaccurate", self.tab.beta_tag.toolTip())
        self.assertIs(self.tab.speech_tile.parentWidget(), self.tab.capability_grid_widget)
        self.assertIsNone(self.tab.column.findChild(QLabel, "meetingBetaBadge"))

    def test_ai_details_show_only_while_setting_up(self):
        """Speech and the note taker's model lock during a meeting; the prompt stays live."""
        self.assertTrue(self.tab.speech_tile.isEnabled())
        self.assertTrue(self.tab.ai_settings_button.isEnabled())
        self.assertTrue(self.tab.agent_prompt_button.isEnabled())

        self.tab.set_meeting_state({"active": True, "status": "active"})
        self.app.processEvents()
        self.assertFalse(self.tab.ai_panel.isHidden())
        self.assertFalse(self.tab.speech_tile.isEnabled())
        self.assertFalse(self.tab.ai_settings_button.isEnabled())
        self.assertTrue(self.tab.pulses_tile.isEnabled())
        self.assertTrue(self.tab.agent_prompt_button.isEnabled())

        self._show_result({"status": "failed", "message": "Final insights failed."})
        # A failed result is on the stage; the column still sets up the next.
        self.assertFalse(self.tab.ai_panel.isHidden())
        self.assertTrue(self.tab.speech_tile.isEnabled())
        self.assertTrue(self.tab.ai_settings_button.isEnabled())

        self.tab.set_meeting_state({
            "finalization": {"status": "completed", "message": "Final insights are ready."},
        })
        self.app.processEvents()
        self.assertTrue(self.tab.ai_settings_button.isEnabled())

    def test_change_link_requests_intelligence_settings(self):
        requested = []
        self.tab.ai_settings_requested.connect(lambda: requested.append(True))
        self.tab.ai_settings_button.click()
        self.assertEqual(requested, [True])

    def test_pulses_tile_requests_fast_judgments_and_brief_toggles(self):
        requested = []
        self.tab.fast_judgments_requested.connect(lambda: requested.append(True))
        self.tab.pulses_tile.click()
        self.assertEqual(requested, [True])

        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self.assertTrue(self.tab.brief_body.isHidden())
        self.tab.brief_toggle.click()
        self.assertFalse(self.tab.brief_body.isHidden())
        self.tab.brief_toggle.click()
        self.assertTrue(self.tab.brief_body.isHidden())

    def test_ai_destination_holds_still_during_a_meeting(self):
        """A running meeting keeps the endpoint it started with."""
        target = "ui_qt.widgets.meeting_mode_tab.ai_insights_destination"
        local = ("Ollama on this PC · llama3.1", "transcript text stays on this computer")
        with patch(target, return_value=local):
            self.tab.refresh_ai_destination()
        self.assertEqual(
            self.tab.ai_settings_button.accessibleDescription(),
            "Ollama on this PC · llama3.1 — transcript text stays on this computer.",
        )
        self.assertEqual(
            self.tab.ai_settings_button.value_text(), "Ollama on this PC · llama3.1"
        )

        self.tab.set_meeting_state({"active": True, "status": "active"})
        remote = ("OpenAI · gpt-5-mini", "sends transcript text, never audio")
        with patch(target, return_value=remote):
            self.tab.refresh_ai_destination()
        self.assertIn("Ollama", self.tab.ai_settings_button.accessibleDescription())

    def test_brief_field_behaves_like_a_form_control(self):
        """Tab leaves the field, and its height is counted in text lines."""
        field = self.tab.brief_input
        self.assertTrue(field.tabChangesFocus())
        self.assertIs(self.tab.brief_label.buddy(), field)
        before = field.sizeHint().height()
        font = field.font()
        font.setPointSize(font.pointSize() * 2)
        field.setFont(font)
        self.assertGreater(field.sizeHint().height(), before)

    def test_running_finalization_holds_start_and_shows_indeterminate_bar(self):
        """Running finalization keeps a result card with indeterminate progress."""
        self._show_result({
            "status": "running",
            "message": "Preparing final insights…",
        }, dashboard_available=True)

        self.assertFalse(self.tab.idle_card.isHidden())
        self.assertFalse(self.tab.start_button.isHidden())
        self.assertFalse(self.tab.start_button.isEnabled())
        self.assertTrue(self.tab.session_card.isHidden())
        self.assertFalse(self.tab.finalization_card.isHidden())
        self.assertFalse(self.tab.finalization_progress.isHidden())
        self.assertFalse(self.tab.finalization_report_button.isEnabled())
        self.assertTrue(self.tab.finalization_done_button.isHidden())

    def test_completed_and_disabled_restore_start(self):
        """Terminal info outcomes keep the card and restore Start Meeting."""
        for status, message in (
            ("completed", "Final insights are ready."),
            ("disabled", "AI insights are off for this meeting."),
        ):
            with self.subTest(status=status):
                self._show_result({"status": status, "message": message}, dashboard_available=True)
                self.assertFalse(self.tab.idle_card.isHidden())
                self.assertFalse(self.tab.start_button.isHidden())
                self.assertFalse(self.tab.finalization_card.isHidden())
                self.assertTrue(self.tab.finalization_progress.isHidden())
                self.assertIn(message, self.tab.finalization_message.text())
                self.assertTrue(self.tab.finalization_active_box.isHidden())
                self.assertEqual(self.tab.insights_off_label.isHidden(), status != "disabled")
                self.assertEqual(self.tab.finalization_title.isHidden(), status == "disabled")
                self.assertFalse(self.tab.finalization_done_button.isHidden())
                self.assertTrue(self.tab.finalization_keep_later_button.isHidden())

    def test_result_rows_use_the_full_width_and_keep_actions_in_order(self):
        title = "Open Whisper System, Audio Smoke Test."
        self._show_result({
            "status": "disabled",
            "message": "Cloud intelligence is off for this meeting.",
            "content_summary": {
                "transcript_preview": title,
                "transcript_segments": 2,
                "speaker_rerun_offered": False,
            },
        }, meeting_id="smoke-test", display_title=title)
        self.tab.resize(930, 580)
        self.tab.show()
        self.app.processEvents()
        report = self.tab.finalization_report_button
        copy = self.tab.finalization_copy_button
        edit = self.tab.finalization_edit_button
        self.assertTrue(self.tab.finalization_recap_box.isHidden())
        self.assertTrue(self.tab.finalization_active_box.isHidden())
        self.assertTrue(self.tab.insights_off_label.isVisible())
        self.assertIn("2 segments", copy.accessibleDescription())
        self.assertLess(report.geometry().bottom(), copy.y())
        self.assertLess(copy.geometry().bottom(), edit.y())
        self.assertEqual(
            self.tab.finalization_done_button.geometry().right(),
            self.tab.finalization_footer.width() - 1,
        )
        for row in (report, copy, edit):
            self.assertEqual(row.width(), self.tab.identity_box.width())
            self.assertTrue(row.accessibleName())
            self.assertTrue(row.accessibleDescription())
            self.assertEqual(row.focusPolicy(), Qt.FocusPolicy.StrongFocus)

        copied = []
        self.tab.copy_transcript_requested.connect(copied.append)
        QTest.mouseClick(copy, Qt.MouseButton.LeftButton, pos=QPoint(copy.width() - 5, 10))
        QTest.keyClick(copy, Qt.Key.Key_Space)
        self.assertEqual(copied, ["smoke-test", "smoke-test"])
        self.tab.show_transcript_copy_status(True)
        self.assertEqual(copy.accessibleName(), "Copied!")
        self._show_result({"status": "completed"}, meeting_id="another")
        self.assertEqual(copy.accessibleName(), "Copy transcript")
        self.assertNotIn("2 segments", copy.accessibleDescription())
        self.assertTrue(self.tab.insights_off_label.isHidden())
        self.assertTrue(self.tab.finalization_title.isVisible())

    def test_result_rows_omit_unavailable_actions_and_keep_specific_notices(self):
        self._show_result({"status": "running"}, meeting_id="recorded")
        self.assertTrue(self.tab.finalization_report_button.isHidden())
        self.assertTrue(self.tab.finalization_copy_button.isHidden())
        self.assertTrue(self.tab.finalization_edit_button.isHidden())
        self._show_result({
            "status": "disabled",
            "message": "Audio saved without a transcript.",
            "content_summary": {"has_transcript": False},
        })
        self.assertFalse(self.tab.finalization_active_box.isHidden())
        self.assertTrue(self.tab.finalization_copy_button.isHidden())
        self.assertFalse(self.tab.finalization_edit_button.isHidden())
        self.assertFalse(self.tab.finalization_report_button.isHidden())
        self.assertNotIn("transcript", self.tab.finalization_report_button.accessibleDescription())

    def test_empty_meeting_stays_visible_and_disables_speaker_rerun(self):
        """A zero-content result cannot look successful or rerun speakers."""
        self._show_result({
            "status": "completed",
            "message": "Final insights are ready.",
            "content_summary": {
                "meeting_status": "failed",
                "is_empty": True,
                "has_audio": False,
                "has_transcript": False,
                "can_rerun_speakers": False,
            },
        }, status="failed")

        self.assertEqual(self.tab.finalization_title.text(), "Meeting Failed")
        self.assertFalse(self.tab.finalization_active_box.isHidden())
        self.assertIn("No audio or transcript", self.tab.finalization_message.text())
        self.assertFalse(
            self.tab.finalization_retry_speakers_button.isEnabled()
        )
        self.assertIn(
            "No system-audio",
            self.tab.finalization_retry_speakers_button.toolTip(),
        )

    def test_unavailable_and_failed_use_warning_tone(self):
        """Unavailable/failed stay persistent warnings without dialogs."""
        for status, message in (
            ("failed", "Final insights failed: boom"),
            ("unavailable", "Final insights could not run."),
        ):
            with self.subTest(status=status):
                self._show_result({"status": status, "message": message})
                self.assertEqual(
                    self.tab.finalization_card.property("finalizationTone"),
                    "warning",
                )
                self.assertFalse(self.tab.finalization_card.isHidden())
                self.assertFalse(self.tab.start_button.isHidden())
                self.assertTrue(self.tab.start_button.isEnabled())
                self.assertIn("Past Meetings", self.tab.slot_note.text())
                self.assertFalse(self.tab.finalization_keep_later_button.isHidden())
                self.assertTrue(self.tab.finalization_done_button.isHidden())
                self.assertIn(
                    "stay in Past Meetings",
                    self.tab.finalization_keep_hint.text(),
                )

    def test_continue_in_background_appears_after_local_pass_and_emits(self):
        clicked = []
        self.tab.background_requested.connect(lambda: clicked.append(True))
        self.tab.set_meeting_state({
            "active": False,
            "status": "ended",
            "finalization": {"status": "running"},
        })
        self.assertTrue(self.tab.finalization_background_button.isHidden())
        self.tab.set_meeting_state({"background_available": True})
        button = self.tab.finalization_background_button
        self.assertFalse(button.isHidden())
        self.assertEqual(button.text(), "Continue in the background")
        button.click()
        self.assertEqual(clicked, [True])

        # Start is usable once the wrap-up can leave the stage, and sends it
        # to the background before asking for the new meeting.
        order = []
        self.tab.background_requested.connect(lambda: order.append("background"))
        self.tab.start_requested.connect(lambda *_: order.append("start"))
        self.assertTrue(self.tab.start_button.isEnabled())
        self.assertIn("background", self.tab.slot_note.text())
        self.tab.start_button.click()
        self.assertEqual(order, ["background", "start"])

        self.tab.set_meeting_state({
            "finalization": None, "meeting_id": None,
            "background_available": False,
            "background_message": "1 meeting finishing in the background.",
        })
        self.assertFalse(self.tab.idle_card.isHidden())
        self.assertTrue(self.tab.finalization_card.isHidden())
        self.assertFalse(self.tab.background_notice.isHidden())
        self.tab.set_meeting_state({"active": True, "status": "active"})
        self.tab.set_meeting_state({"background_message": "Background meeting finished."})
        self.assertFalse(self.tab.session_card.isHidden())
        self.assertTrue(self.tab.finalization_card.isHidden())
        self.assertTrue(self.tab.end_button.isEnabled())

    def test_incomplete_result_groups_actions_by_context(self):
        self.tab.set_meeting_state({
            "display_title": "Team sync",
            "finalization": {"status": "failed"},
        })
        self.tab.resize(650, 560)
        self.tab.show()
        self.app.processEvents()

        def top(widget):
            return widget.mapTo(self.tab, QPoint()).y()

        self.assertTrue(self.tab.intro.isHidden())
        self.assertLess(
            top(self.tab.finalization_report_button), top(self.tab.finalization_title)
        )
        self.assertLess(
            top(self.tab.finalization_retry_button), top(self.tab.finalization_message)
        )
        self.assertLess(
            top(self.tab.finalization_message), top(self.tab.finalization_keep_later_button)
        )
        # The result is on the stage; the next meeting's choice stays in the column.
        self.assertEqual(self.tab.stage_state, "result")
        self.assertFalse(self.tab.note_taker_group.isHidden())
        self.assertEqual(self.tab.note_taker_heading.text(), "Who takes notes next time?")

        self.tab.set_meeting_state({"finalization": None})
        self.assertFalse(self.tab.intro.isHidden())
        self.assertEqual(self.tab.note_taker_heading.text(), "Who takes notes?")

    def test_starting_clears_previous_finalization(self):
        """A subsequent start payload clears the previous result card."""
        self.tab.set_meeting_state({
            "active": False,
            "status": "ended",
            "finalization": {
                "status": "completed",
                "message": "done",
            },
        })
        self.tab.set_meeting_state({"status": "starting", "active": False})
        self.app.processEvents()
        self.assertIsNone(self.tab.finalization_status)
        self.assertTrue(self.tab.finalization_card.isHidden())

    def test_finalization_open_report_remains_wired_after_ended(self):
        """Open report remains wired after active=False."""
        clicked = []
        self.tab.open_report_requested.connect(lambda: clicked.append(True))
        self._show_result({"status": "completed", "message": "Done"}, dashboard_available=True)
        self.tab.finalization_report_button.click()
        self.assertEqual(clicked, [True])

    def test_failed_finalization_shows_retry_button_and_emits_signal(self):
        """Failed finalization shows Retry insights button and clicking emits signal."""
        clicked = []
        self.tab.retry_insights_requested.connect(lambda: clicked.append(True))
        self._show_result({
            "status": "failed",
            "message": "Final insights failed: RPC timeout",
        }, dashboard_available=True)
        self.assertFalse(self.tab.finalization_retry_button.isHidden())
        self.assertTrue(self.tab.finalization_retry_button.isEnabled())
        self.assertEqual(
            self.tab.finalization_retry_button.text(), "Retry failed steps"
        )
        self.assertFalse(self.tab.finalization_retry_speakers_button.isHidden())
        self.tab.finalization_retry_button.click()
        self.assertEqual(clicked, [True])

        self._show_result({
            "status": "running",
            "message": "Re-running final insights…",
        })
        self.assertTrue(self.tab.finalization_retry_button.isHidden())
        self.assertTrue(self.tab.finalization_skip_button.isHidden())

    def test_skippable_running_finalization_shows_skip_button_and_emits_signal(self):
        """External MCP waiting state shows Skip & finish now button and emits signal."""
        skipped = []
        self.tab.skip_finalization_requested.connect(lambda: skipped.append(True))
        self._show_result({
            "status": "running",
            "message": "Waiting for external MCP agent to finalize insights…",
            "can_skip": True,
            "current_step": 2,
            "total_steps": 3,
        })
        self.assertFalse(self.tab.finalization_skip_button.isHidden())
        self.assertTrue(self.tab.finalization_skip_button.isEnabled())
        self.tab.finalization_skip_button.click()
        self.assertEqual(skipped, [True])
        self.assertFalse(self.tab.finalization_skip_button.isEnabled())

        self._show_result({
            "status": "completed",
            "message": "Skipped waiting for external MCP agent.",
        })
        self.assertTrue(self.tab.finalization_skip_button.isHidden())

    def _completed_with_speaker_gate(self, offered, reason, steps=None):
        self._show_result({
            "status": "completed",
            "message": "Final insights are ready.",
            "steps": steps or [],
            "content_summary": {
                "meeting_status": "ended",
                "has_audio": True,
                "has_transcript": True,
                "can_rerun_speakers": True,
                "speaker_rerun_offered": offered,
                "speaker_rerun_reason": reason,
            },
        })

    def test_on_device_labels_hide_speaker_rerun(self):
        """Nothing offers an upload the settings would refuse."""
        self._completed_with_speaker_gate(
            False, "Speaker identification is not set to OpenAI.",
        )
        self.assertTrue(self.tab.finalization_retry_speakers_button.isHidden())

    def test_missing_consent_disables_speaker_rerun_with_reason(self):
        self._completed_with_speaker_gate(
            True, "Audio-upload consent has not been given.",
        )
        button = self.tab.finalization_retry_speakers_button
        self.assertFalse(button.isHidden())
        self.assertFalse(button.isEnabled())
        self.assertEqual(
            button.toolTip(), "Audio-upload consent has not been given.",
        )

    def test_eligible_speaker_rerun_is_enabled(self):
        self._completed_with_speaker_gate(True, "")
        button = self.tab.finalization_retry_speakers_button
        self.assertFalse(button.isHidden())
        self.assertTrue(button.isEnabled())

    def test_refused_speaker_step_rerun_is_disabled_with_reason(self):
        from PyQt6.QtWidgets import QPushButton

        self._completed_with_speaker_gate(
            False, "Speaker identification is not set to OpenAI.",
            steps=[
                {"id": "speaker_id", "name": "Speaker Identification",
                 "status": "completed", "detail": "Updated 3 speaker labels"},
                {"id": "finalize", "name": "State Finalization",
                 "status": "completed", "detail": "Done"},
            ],
        )
        actions = [
            button for button in
            self.tab.finalization_steps_widget.findChildren(QPushButton)
            if button.accessibleName() == "Run again Speaker Identification"
        ]
        self.assertEqual(len(actions), 1)
        self.assertFalse(actions[0].isEnabled())
        self.assertEqual(
            actions[0].toolTip(), "Speaker identification is not set to OpenAI.",
        )

    def test_multi_step_progress_rendering(self):
        """Multi-step finalization renders step badge, determinate progress, details, and step rows."""
        steps = [
            {"id": "redecode", "name": "Audio Re-transcription", "status": "completed", "detail": "Re-decoded 8 windows"},
            {"id": "polish", "name": "Transcript Cleanup", "status": "running", "detail": "Polishing block 1 of 2"},
            {"id": "consolidation", "name": "Summary & Action Items", "status": "pending", "detail": "Queued"},
            {"id": "finalize", "name": "State Finalization", "status": "pending", "detail": "Queued"},
        ]
        self._show_result({
            "status": "running",
            "message": "Cleaning transcript…",
            "stage": "polish",
            "current_step": 2,
            "total_steps": 4,
            "step_details": "Polishing block 1 of 2 (40 segments)...",
            "steps": steps,
        }, dashboard_available=True)

        self.assertFalse(self.tab.finalization_card.isHidden())
        self.assertFalse(self.tab.finalization_progress.isHidden())
        self.assertEqual(self.tab.finalization_progress.minimum(), 0)
        self.assertEqual(self.tab.finalization_progress.maximum(), 100)
        self.assertGreater(self.tab.finalization_progress.value(), 0)
        self.assertEqual(self.tab.finalization_step_badge.text(), "Step 2 of 4")
        self.assertFalse(self.tab.finalization_step_badge.isHidden())
        self.assertFalse(self.tab.finalization_detail.isHidden())
        self.assertEqual(self.tab.finalization_detail.text(), "Polishing block 1 of 2 (40 segments)...")
        self.assertFalse(self.tab.finalization_steps_widget.isHidden())
        self.assertEqual(self.tab.finalization_steps_layout.count(), 4)

    def test_running_step_without_detail_reads_in_progress(self):
        """The blue running dot and the row's label agree even with no detail."""
        steps = [
            {"id": "redecode", "name": "Audio Re-transcription", "status": "completed"},
            {"id": "consolidation", "name": "Summary & Action Items", "status": "running"},
            {"id": "finalize", "name": "State Finalization", "status": "pending"},
        ]
        self._show_result({"status": "running", "steps": steps}, dashboard_available=True)

        details = [
            label.text()
            for label in self.tab.finalization_steps_widget.findChildren(QLabel)
            if label.objectName() == "meetingFinalizationStepDetail"
        ]
        self.assertEqual(details, ["Done", "In progress", "Queued"])

    def test_completed_hides_recap_and_keeps_checklist(self):
        """Completed finalization keeps the checklist and hides the recap boxes."""
        steps = [
            {"id": "redecode", "name": "Audio Re-transcription", "status": "completed", "detail": "Done"},
            {"id": "consolidation", "name": "Summary & Action Items", "status": "completed", "detail": "Done"},
            {"id": "finalize", "name": "State Finalization", "status": "completed", "detail": "Done"},
        ]
        self._show_result({
            "status": "completed",
            "message": "Final insights ready — 32 segments, 4 key points, 2 action items, 1 decisions.",
            "stage": "complete",
            "current_step": 3,
            "total_steps": 3,
            "step_details": "All finalization passes completed successfully.",
            "steps": steps,
            "summary_stats": {
                "duration_s": 150.0,
                "segments": 32,
                "words": 520,
                "key_points": 4,
                "action_items": 2,
                "decisions": 1,
            },
        }, dashboard_available=True)

        self.assertFalse(self.tab.finalization_card.isHidden())
        self.assertTrue(self.tab.finalization_progress.isHidden())
        self.assertTrue(self.tab.finalization_step_badge.isHidden())
        self.assertEqual(self.tab.finalization_title.text(), "Final Insights Ready")
        self.assertTrue(self.tab.finalization_active_box.isHidden())
        self.assertFalse(hasattr(self.tab, "finalization_stats_widget"))
        self.assertFalse(self.tab.finalization_steps_widget.isHidden())
        self.assertEqual(self.tab.finalization_steps_layout.count(), 3)

    def test_failed_redecode_under_completed_shows_retry_controls(self):
        """A failed checklist row stays retryable even when overall status is completed."""
        clicked = []
        self.tab.retry_step_requested.connect(clicked.append)
        steps = [
            {
                "id": "redecode",
                "name": "Audio Re-transcription",
                "status": "failed",
                "detail": "Re-decoding failed; kept live transcript",
            },
            {
                "id": "polish",
                "name": "Transcript Cleanup",
                "status": "completed",
            },
            {
                "id": "consolidation",
                "name": "Summary & Action Items",
                "status": "completed",
            },
            {
                "id": "finalize",
                "name": "State Finalization",
                "status": "completed",
            },
        ]
        self._show_result({
            "status": "completed",
            "message": "Final insights ready — 12 segments.",
            "steps": steps,
        }, dashboard_available=True)

        self.assertTrue(self.tab.finalization_step_badge.isHidden())
        self.assertEqual(
            self.tab.finalization_title.text(), "Meeting Finished With Issues"
        )
        self.assertFalse(self.tab.finalization_retry_button.isHidden())
        actions = self.tab.finalization_steps_widget.findChildren(QPushButton)
        labels = [button.text() for button in actions]
        self.assertIn("Retry", labels)
        self.assertIn("Run again", labels)
        retry = next(button for button in actions if button.text() == "Retry")
        retry.click()
        self.assertEqual(clicked, ["redecode"])

        self._show_result({
            "status": "running",
            "message": "Re-transcribing meeting…",
            "steps": steps,
        })
        self.assertTrue(self.tab.finalization_retry_button.isHidden())
        running_actions = []
        for index in range(self.tab.finalization_steps_layout.count()):
            row = self.tab.finalization_steps_layout.itemAt(index).widget()
            if row is not None:
                running_actions.extend(row.findChildren(QPushButton))
        self.assertEqual(running_actions, [])

    def test_incomplete_card_keeps_start_and_emits_keep_later(self):
        """An incomplete card never takes Start away from the column."""
        deferred = []
        started = []
        backgrounded = []
        self.tab.defer_insights_requested.connect(lambda: deferred.append(True))
        self.tab.start_requested.connect(
            lambda cloud, _brief: started.append(cloud)
        )
        self.tab.background_requested.connect(lambda: backgrounded.append(True))
        self.tab.choose_note_taker(NoteTaker.BUILTIN)
        self._show_result({
            "status": "failed",
            "message": "Final insights were interrupted.",
        })

        self.assertFalse(self.tab.start_button.isHidden())
        self.assertTrue(self.tab.start_button.isEnabled())
        self.assertFalse(self.tab.brief_panel.isHidden())
        self.assertFalse(self.tab.finalization_keep_later_button.isHidden())
        self.tab.finalization_keep_later_button.click()
        self.tab.start_button.click()
        self.assertEqual(deferred, [True])
        self.assertEqual(started, [True])
        self.assertEqual(backgrounded, [])

    def test_recording_elsewhere_holds_start_in_every_idle_state(self):
        self.tab.set_recording_active(True)
        self.assertFalse(self.tab.start_button.isEnabled())
        self.tab.set_meeting_state({"finalization": {"status": "failed"}})
        self.assertFalse(self.tab.start_button.isEnabled())
        self.tab.set_recording_active(False)
        self.assertTrue(self.tab.start_button.isEnabled())

    def test_completed_card_keeps_idle_start_and_emits_done(self):
        """A clean completed card keeps idle Start and offers Done."""
        deferred = []
        self.tab.defer_insights_requested.connect(lambda: deferred.append(True))
        self._show_result({
            "status": "completed",
            "message": "Final insights are ready.",
        })
        self.assertFalse(self.tab.start_button.isHidden())
        self.assertTrue(self.tab.slot_note.isHidden())
        self.assertTrue(self.tab.finalization_keep_later_button.isHidden())
        self.assertFalse(self.tab.finalization_done_button.isHidden())
        self.tab.finalization_done_button.click()
        self.assertEqual(deferred, [True])

    def test_disabled_card_emits_done(self):
        """An AI-insights-off leftover card can be dismissed with Done."""
        deferred = []
        self.tab.defer_insights_requested.connect(lambda: deferred.append(True))
        self._show_result({
            "status": "disabled",
            "message": "AI insights are off for this meeting.",
        })
        self.assertFalse(self.tab.start_button.isHidden())
        self.assertFalse(self.tab.finalization_done_button.isHidden())
        self.tab.finalization_done_button.click()
        self.assertEqual(deferred, [True])

    def test_leftover_card_shows_identity_and_report_button(self):
        """A selected past meeting shows title, time, and Open report."""
        opened = []
        self.tab.open_report_requested.connect(lambda: opened.append(True))
        self.tab.set_meeting_state({
            "active": False,
            "status": "ended",
            "meeting_id": "m_done",
            "display_title": "Quarterly roadmap",
            "started_at": "2025-01-02T09:30:00",
            "ended_at": "2025-01-02T10:12:00",
            "paused_total_s": 120,
            "insights_pill": "Ready",
            "insights_tone": "success",
            "finalization": {
                "status": "completed",
                "message": "Final insights are ready.",
            },
        })
        self.app.processEvents()

        self.assertFalse(self.tab.identity_box.isHidden())
        self.assertEqual(self.tab.identity_title.text(), "Quarterly roadmap")
        self.assertIn("Jan 02, 2025", self.tab.identity_meta.text())
        self.assertIn("40 min", self.tab.identity_meta.text())
        self.assertFalse(self.tab.finalization_report_button.isHidden())
        self.assertTrue(self.tab.finalization_report_button.isEnabled())
        self.tab.finalization_report_button.click()
        self.assertEqual(opened, [True])

    def test_empty_meeting_disables_open_report(self):
        """Empty leftover meetings have no report to open."""
        self.tab.set_meeting_state({
            "active": False,
            "status": "failed",
            "display_title": "Failed meeting",
            "finalization": {
                "status": "completed",
                "message": "Final insights are ready.",
                "content_summary": {
                    "meeting_status": "failed",
                    "is_empty": True,
                    "has_audio": False,
                    "has_transcript": False,
                    "can_rerun_speakers": False,
                },
            },
        })
        self.app.processEvents()

        self.assertFalse(self.tab.finalization_report_button.isEnabled())
        self.assertIn("No report", self.tab.finalization_report_button.toolTip())


class TestAiInsightsDestination(unittest.TestCase):
    """The line under the switch says which model runs and what leaves."""

    def test_remote_provider_sends_text_but_never_audio(self):
        where, privacy = ai_insights_destination({
            "meeting_llm_provider": "openrouter",
            "meeting_llm_model": "deepseek/deepseek-v4.1-flash",
        })
        self.assertEqual(where, "OpenRouter · deepseek-v4.1-flash")
        self.assertEqual(privacy, "sends transcript text, never audio")

    def test_local_provider_runs_on_this_pc(self):
        where, privacy = ai_insights_destination({
            "meeting_llm_provider": "ollama",
            "meeting_llm_model": "llama3.1:8b",
        })
        self.assertEqual(where, "Ollama on this PC · llama3.1:8b")
        self.assertEqual(privacy, "transcript text stays on this computer")

    def test_local_provider_makes_no_privacy_claim_while_typesafe_is_on(self):
        """TypeSafe judgments are a separate service that gets excerpts."""
        _, privacy = ai_insights_destination({
            "meeting_llm_provider": "ollama",
            "meeting_llm_model": "llama3.1:8b",
            SettingsKey.TYPESAFE_ENABLED: True,
        })
        self.assertEqual(privacy, "the model runs on this computer")

    def test_local_fast_judgments_keep_the_privacy_claim(self):
        """Judgments by the same local model send nothing anywhere."""
        _, privacy = ai_insights_destination({
            "meeting_llm_provider": "ollama",
            "meeting_llm_model": "llama3.1:8b",
            SettingsKey.TYPESAFE_ENABLED: True,
            SettingsKey.TYPESAFE_PROVIDER: "text_model",
        })
        self.assertEqual(privacy, "transcript text stays on this computer")
        # The cleanup model is hosted here, so judging with it sends excerpts.
        _, privacy = ai_insights_destination({
            "meeting_llm_provider": "ollama",
            "meeting_llm_model": "llama3.1:8b",
            "transcript_cleanup_provider": "openrouter",
            "transcript_cleanup_model": "vendor/model",
            SettingsKey.TYPESAFE_ENABLED: True,
            SettingsKey.TYPESAFE_PROVIDER: "text_model",
            SettingsKey.TYPESAFE_TEXT_MODEL: "cleanup",
        })
        self.assertEqual(privacy, "the model runs on this computer")

    def test_unresolvable_profile_points_to_settings(self):
        with patch(
            "services.settings.resolve_meeting_llm_profile", return_value=None
        ):
            where, privacy = ai_insights_destination({})
        self.assertEqual(where, "No AI model chosen")
        self.assertIn("Settings → Meeting Mode → Intelligence", privacy)


class TestMeetingModeLightweightQtWorkspace(unittest.TestCase):
    """Lightweight Qt Meeting Mode controls, live studio panes, and inline recap."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.load_settings = patch.object(
            settings_manager,
            "load_all_settings",
            return_value={},
        )
        self.get_setting = patch.object(
            settings_manager,
            "get",
            side_effect=lambda key, default=None: default,
        )
        self.load_settings.start()
        self.get_setting.start()
        self.tab = MeetingModeTab()

    def tearDown(self):
        self.tab.deleteLater()
        self.app.processEvents()
        self.get_setting.stop()
        self.load_settings.stop()

    def test_web_ui_toggle_defaults_off_and_adapts_live_actions(self):
        toggled = []
        copied = []
        self.tab.web_ui_toggled.connect(toggled.append)
        self.tab.copy_live_transcript_requested.connect(lambda: copied.append(True))

        self.assertFalse(self.tab.web_ui_enabled)
        self.assertTrue(self.tab.web_ui_solo_button.isChecked())
        self.assertFalse(self.tab.web_ui_share_button.isChecked())
        self.assertEqual(self.tab.web_ui_solo_button.accessibleName(), "Just me")
        self.assertEqual(self.tab.web_ui_share_button.accessibleName(), "Share in browser")
        self.assertIn("Just me:", self.tab.web_ui_solo_button.toolTip())
        self.assertIn("Share in browser:", self.tab.web_ui_share_button.toolTip())
        self.assertEqual(
            self.tab.web_ui_subtitle.text(),
            "Private in this app — no browser tab or server.",
        )
        self.assertTrue(self.tab.web_ui_solo_button.isEnabled())
        self.assertTrue(self.tab.web_ui_share_button.isEnabled())

        # Disabled only while startup is in flight.
        self.tab.set_meeting_state({"active": False, "status": "starting"})
        self.assertFalse(self.tab.web_ui_solo_button.isEnabled())
        self.assertFalse(self.tab.web_ui_share_button.isEnabled())

        # Active in private in-app mode.
        self.tab.set_meeting_state({
            "active": True,
            "status": "active",
            "dashboard_available": False,
        })
        self.app.processEvents()
        self.assertTrue(self.tab.web_ui_solo_button.isEnabled())
        self.assertTrue(self.tab.web_ui_share_button.isEnabled())
        self.assertFalse(self.tab.live_copy_button.isHidden())
        self.assertTrue(self.tab.live_copy_button.isEnabled())
        self.assertTrue(self.tab.dashboard_button.isHidden())
        self.assertTrue(self.tab.guest_link_button.isHidden())
        self.assertEqual(self.tab.live_mode_badge.text(), "Just me · In app")

        self.tab.live_copy_button.click()
        self.assertEqual(copied, [True])
        self.tab.show_live_transcript_copied(True)
        self.assertEqual(self.tab.live_copy_button.text(), "Copied!")
        self.tab.show_live_transcript_copied(False)
        self.assertEqual(self.tab.live_copy_button.text(), "No speech yet")

        # Switching to 'Share in browser' mid-meeting adapts live actions and emits signal.
        self.tab.web_ui_share_button.click()
        self.app.processEvents()
        self.assertEqual(toggled, [True])
        self.assertTrue(self.tab.web_ui_enabled)
        self.assertTrue(self.tab.web_ui_share_button.isChecked())
        self.assertFalse(self.tab.web_ui_solo_button.isChecked())
        self.assertEqual(
            self.tab.web_ui_subtitle.text(),
            "Opens a browser link — guests join with no install.",
        )
        self.assertEqual(self.tab.live_mode_badge.text(), "Shared in browser")
        self.assertTrue(self.tab.live_copy_button.isHidden())
        self.assertFalse(self.tab.dashboard_button.isHidden())
        self.assertFalse(self.tab.guest_link_button.isHidden())
        self.assertEqual(self.tab.dashboard_button.text(), "Open dashboard")
        self.assertFalse(self.tab.dashboard_button.isEnabled())
        self.assertFalse(self.tab.guest_link_button.isEnabled())

        self.tab.set_meeting_state({"dashboard_available": True})
        self.app.processEvents()
        self.assertTrue(self.tab.dashboard_button.isEnabled())
        self.assertTrue(self.tab.guest_link_button.isEnabled())

        # Switching back to 'Just me' emits False cleanly.
        self.tab.web_ui_solo_button.click()
        self.app.processEvents()
        self.assertEqual(toggled, [True, False])
        self.assertFalse(self.tab.web_ui_enabled)

    def test_refresh_ai_destination_syncs_web_ui_setting_when_idle(self):
        toggled = []
        self.tab.web_ui_toggled.connect(toggled.append)
        with patch.object(
            settings_manager,
            "load_all_settings",
            return_value={SettingsKey.MEETING_WEB_UI_ENABLED.key: True},
        ):
            self.tab.refresh_ai_destination()
        self.assertTrue(self.tab.web_ui_enabled)
        self.assertTrue(self.tab.web_ui_share_button.isChecked())
        self.assertEqual(
            self.tab.web_ui_subtitle.text(),
            "Opens a browser link — guests join with no install.",
        )
        self.assertEqual(toggled, [])

    def test_capture_badge_and_inline_live_title_editing(self):
        titles = []
        self.tab.live_title_changed.connect(titles.append)

        self.assertTrue(self.tab.capture_badge.isHidden())
        self.tab.set_meeting_state({
            "active": True,
            "status": "active",
            "meeting_id": "m_cap",
            "capture": {"mic_available": True, "loopback_available": True},
        })
        self.assertFalse(self.tab.capture_badge.isHidden())
        self.assertEqual(self.tab.capture_badge.text(), "Mic + System audio")

        self.tab.set_meeting_state({
            "capture": {"mic_available": True, "loopback_available": False},
        })
        self.assertEqual(self.tab.capture_badge.text(), "Mic only")

        self.tab.set_meeting_state({
            "capture": {"mic_available": False, "loopback_available": True},
        })
        self.assertEqual(self.tab.capture_badge.text(), "System audio")

        self.tab.live_title_input.setText("  Sprint Planning  ")
        self.tab.live_title_input.editingFinished.emit()
        self.assertEqual(titles, ["Sprint Planning"])
        # Re-firing editingFinished without changes should not duplicate signal.
        self.tab.live_title_input.editingFinished.emit()
        self.assertEqual(titles, ["Sprint Planning"])

        # Remote/state title update syncs into the field when unfocused.
        self.tab.set_meeting_state({"title": "Q4 Release Review"})
        self.assertEqual(self.tab.live_title_input.text(), "Q4 Release Review")

    def test_live_transcript_streaming_dedup_preview_and_reset(self):
        self.assertIn("Listening", self.tab.live_transcript_view.toPlainText())

        self.tab.set_meeting_state({
            "active": True,
            "status": "active",
            "meeting_id": "m_stream_1",
        })
        self.tab.append_live_segments({
            "items": [
                {"id": "sg_1", "start_s": 12, "channel": "mic", "text": "Let's review the release schedule."},
                {"id": "sg_2", "start_s": 25, "channel": "loopback", "speaker_name": "Alex", "text": "QA signs off Friday."},
            ],
            "replace": False,
        })
        text = self.tab.live_transcript_view.toPlainText()
        self.assertIn("00:12 · Me", text)
        self.assertIn("Let's review the release schedule.", text)
        self.assertIn("00:25 · Alex", text)
        self.assertIn("QA signs off Friday.", text)

        # Updating an existing segment id replaces it in place without duplicating.
        self.tab.append_live_segments({
            "items": [
                {"id": "sg_1", "start_s": 12, "channel": "mic", "text": "Let's review the updated schedule."},
            ],
            "replace": False,
        })
        text = self.tab.live_transcript_view.toPlainText()
        self.assertIn("updated schedule", text)
        self.assertNotIn("release schedule", text)
        self.assertEqual(len(self.tab._live_segments), 2)

        # Speech preview appears while non-final and clears when final.
        self.tab.set_speech_preview({
            "channel": "mic",
            "text": "Sounds good to me",
            "start_s": 31,
            "end_s": 33,
            "final": False,
        })
        self.assertIn("00:31 · Speaking: Sounds good to me", self.tab.live_transcript_view.toPlainText())
        self.tab.set_speech_preview({
            "channel": "mic",
            "text": "Sounds good to me",
            "start_s": 31,
            "end_s": 33,
            "final": True,
        })
        self.assertNotIn("Speaking: Sounds good to me", self.tab.live_transcript_view.toPlainText())

        # Starting a fresh meeting clears previous live transcript & preview state.
        self.tab.set_meeting_state({"active": False, "status": "starting"})
        self.assertEqual(self.tab._live_segments, [])
        self.assertIn("Listening", self.tab.live_transcript_view.toPlainText())

    def test_snap_uses_recording_clock_and_resets_for_new_meeting(self):
        requested = []
        self.tab.live_snap_requested.connect(lambda *args: requested.append(args))
        self.tab.set_meeting_state({"active": True, "status": "active", "meeting_id": "m_1"})
        self.tab.set_meeting_state({"elapsed_s": 62})
        self.tab.live_snap_button.click()
        self.assertEqual(requested, [("m_1", 62)])
        self.tab.set_meeting_state({"paused": True})
        self.assertFalse(self.tab.live_snap_button.isEnabled())
        self.tab.set_meeting_state({"active": True, "status": "active", "meeting_id": "m_2"})
        self.tab.show_meeting_screenshot("m_1", "gone", 62)
        self.assertTrue(self.tab.live_shots_button.isHidden())

    def test_live_digest_tabs_and_quick_note_submission(self):
        notes_submitted = []
        self.tab.live_note_submitted.connect(notes_submitted.append)

        self.tab.set_meeting_state({
            "active": True,
            "status": "active",
            "meeting_id": "m_digest",
        })
        self.tab.set_live_digest({
            "title": "Architecture Sync",
            "topic": {"current": "Storage migration"},
            "rolling_summary": "Team agreed to migrate to SQLite WAL mode.",
            "participants": {"p1": {"display_name": "Sam"}},
            "cards": {
                "user_notes": [
                    {"id": "it_1", "text": "Double-check backup retention", "data": {"start_s": 75}},
                ],
                "action_items": [
                    {"id": "it_2", "text": "Benchmark WAL writes",
                     "data": {"owner_participant_id": "p1", "deadline": "Friday", "due_date": "Monday"}},
                ],
                "decisions": [
                    {"id": "it_3", "text": "Keep local-first storage"},
                ],
                "key_points": [
                    {"id": "it_4", "text": "Zero downtime rollout required"},
                ],
                "live_notes": [
                    {"id": "it_5", "text": "Migration runs on startup", "data": {"heading": "Rollout", "start_s": 90}},
                ],
            },
        })

        self.assertEqual(self.tab.live_title_input.text(), "Architecture Sync")
        self.assertEqual(self.tab.live_notes_tab_button.text(), "Notes && Insights (5)")
        insights_text = self.tab.live_insights_view.toPlainText()
        self.assertIn("Storage migration", insights_text)
        self.assertIn("SQLite WAL mode", insights_text)
        self.assertIn("[01:15] Double-check backup retention", insights_text)
        self.assertIn("Sam: Benchmark WAL writes — Due: Friday", insights_text)
        self.assertNotIn("Monday", insights_text)
        self.assertIn("Keep local-first storage", insights_text)
        self.assertIn("Zero downtime rollout required", insights_text)
        self.assertIn("Rollout: Migration runs on startup", insights_text)

        # Switching workspace tabs.
        self.assertEqual(self.tab.live_stack.currentIndex(), 0)
        self.tab.live_notes_tab_button.click()
        self.assertEqual(self.tab.live_stack.currentIndex(), 1)
        self.tab.live_transcript_tab_button.click()
        self.assertEqual(self.tab.live_stack.currentIndex(), 0)

        # Quick note submission via button and Enter.
        self.tab.live_note_input.setText("   ")
        self.tab.live_note_add_button.click()
        self.assertEqual(notes_submitted, [])

        self.tab.live_note_input.setText("  Follow up with legal  ")
        self.tab.live_note_add_button.click()
        self.assertEqual(notes_submitted, ["Follow up with legal"])
        self.assertEqual(self.tab.live_note_input.text(), "")

        self.tab.live_note_input.setText("Confirm timeline")
        self.tab.live_note_input.returnPressed.emit()
        self.assertEqual(notes_submitted, ["Follow up with legal", "Confirm timeline"])
        self.assertEqual(self.tab.live_note_input.text(), "")

    def test_finalization_inline_recap_and_qt_report_tooltip(self):
        self.tab.set_meeting_state({
            "active": False,
            "status": "ended",
            "meeting_id": "m_recap",
            "dashboard_available": False,
            "finalization": {
                "status": "completed",
                "message": "Final insights are ready.",
                "content_summary": {
                    "has_transcript": True,
                    "summary_preview": "Agreed to ship lightweight Qt meeting mode first.",
                    "transcript_segments": 12,
                    "action_items": 3,
                    "user_notes": 2,
                },
            },
        })
        self.app.processEvents()

        self.assertFalse(self.tab.finalization_recap_box.isHidden())
        self.assertIn("lightweight Qt meeting mode", self.tab.finalization_recap_text.text())
        self.assertEqual(
            self.tab.finalization_recap_meta.text(),
            "12 segments · 3 action items · 2 notes",
        )
        self.assertEqual(
            self.tab.finalization_report_button.toolTip(),
            "Read the meeting report and transcript",
        )

        # Switching to 'Share in browser' switches report tooltip back to web dashboard copy.
        self.tab.web_ui_share_button.click()
        self.app.processEvents()
        self.assertEqual(
            self.tab.finalization_report_button.toolTip(),
            "Open the final report in the web dashboard",
        )

        # AI-off disabled finalization falls back to transcript_preview.
        self.tab.set_meeting_state({
            "active": False,
            "status": "ended",
            "meeting_id": "m_off",
            "finalization": {
                "status": "disabled",
                "message": "AI insights are off for this meeting.",
                "content_summary": {
                    "has_transcript": True,
                    "transcript_preview": "We covered Q3 goals and hiring targets.",
                    "transcript_segments": 4,
                },
            },
        })
        self.app.processEvents()
        self.assertFalse(self.tab.finalization_recap_box.isHidden())
        self.assertIn("Q3 goals", self.tab.finalization_recap_text.text())
        self.assertEqual(self.tab.finalization_recap_meta.text(), "4 segments")

        # Empty or running finalizations hide the recap box.
        self.tab.set_meeting_state({
            "active": False,
            "status": "ended",
            "finalization": {
                "status": "running",
                "message": "Preparing final insights…",
                "content_summary": {"summary_preview": "Should stay hidden while running."},
            },
        })
        self.app.processEvents()
        self.assertTrue(self.tab.finalization_recap_box.isHidden())


if __name__ == "__main__":
    unittest.main()
