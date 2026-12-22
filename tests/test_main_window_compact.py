import pytest
import os
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication

from config import config
from services.settings import SettingsKey, settings_manager
from ui_qt.dialogs.settings_dialog import is_native_wayland_session
from ui_qt.main_window import MainWindow


def test_native_wayland_session_detection():
    assert is_native_wayland_session("linux", {"XDG_SESSION_TYPE": "wayland"})
    assert is_native_wayland_session("linux", {"WAYLAND_DISPLAY": "wayland-0"})
    assert not is_native_wayland_session("linux", {"XDG_SESSION_TYPE": "x11"})
    assert not is_native_wayland_session("win32", {"XDG_SESSION_TYPE": "wayland"})


class TestMainWindowCompactMode:
    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def _qapp(cls):
        cls.app = QApplication.instance() or QApplication([])

    @pytest.fixture(autouse=True)
    def _setup(self):
        self.saved = {}
        self.load_settings = patch.object(
            settings_manager,
            "load_all_settings",
            side_effect=lambda: dict(self.saved),
        )
        self.get_setting = patch.object(
            settings_manager,
            "get",
            side_effect=lambda key, default=None: default,
        )
        self.save_setting = patch.object(settings_manager, "save_setting")
        self.load_settings.start()
        self.mock_get_setting = self.get_setting.start()
        self.saved_setting = self.save_setting.start()
        self.window = MainWindow()

    @pytest.fixture(autouse=True)
    def _teardown(self):
        yield
        self.window._force_quit = True
        self.window.close()
        self.app.processEvents()
        self.save_setting.stop()
        self.get_setting.stop()
        self.load_settings.stop()

    @pytest.mark.parametrize("last_tab", [0, 1, 2])
    def test_launch_restores_last_tab_and_reshow_keeps_current_tab(self, last_tab):
        from ui_qt.widgets.tabbed_content import TabbedContentWidget

        saved = TabbedContentWidget.SAVED_TAB_IDS[last_tab]
        with patch.object(
            settings_manager,
            "load_all_settings",
            return_value={SettingsKey.LAST_TAB_INDEX: saved},
        ), patch(
            "ui_qt.widgets.tabbed_content.meeting_mode_supported",
            return_value=True,
        ), patch(
            "ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro"
        ):
            window = MainWindow()
            try:
                window.show()
                self.app.processEvents()
                assert window.tabbed_content.current_index() == last_tab
                assert window.tabbed_content.stack.currentIndex() == last_tab

                window.tabbed_content.set_current_index(TabbedContentWidget.TAB_MEETING_MODE)
                window.hide()
                window.show()
                self.app.processEvents()
                assert window.tabbed_content.current_index() == TabbedContentWidget.TAB_MEETING_MODE
                assert window.tabbed_content.stack.currentWidget() is window.meeting_mode_tab
            finally:
                window._force_quit = True
                window.close()
                window.deleteLater()
                self.app.processEvents()

    def test_compact_mode_uses_fixed_controller_and_restores_geometry(self):
        """Compact mode swaps the workspace without losing full geometry."""
        self.window.setGeometry(40, 50, 620, 600)
        full_geometry = self.window.geometry()

        self.window.set_compact_mode(True)

        assert self.window._compact_mode
        assert self.window.size().width() == config.MAIN_WINDOW_COMPACT_WIDTH
        assert self.window.size().height() == config.MAIN_WINDOW_COMPACT_HEIGHT
        assert self.window.minimumSizeHint().width() <= config.MAIN_WINDOW_COMPACT_WIDTH, True
        assert self.window.minimumSizeHint().height() <= config.MAIN_WINDOW_COMPACT_HEIGHT
        assert self.window.compact_controller.isVisibleTo(self.window)
        assert not self.window.tabbed_content.isVisibleTo(self.window)
        assert not self.window.history_edge_tab.isVisibleTo(self.window)
        assert not self.window.rail.isVisibleTo(self.window)

        self.window.set_compact_mode(False)

        assert not self.window._compact_mode
        assert self.window.geometry() == full_geometry
        assert self.window.tabbed_content.isVisibleTo(self.window)
        assert self.window.rail.isVisibleTo(self.window)

    def test_missing_system_tray_disables_tray_only_controls(self):
        self.window.set_tray_available(False)

        assert self.window.rail.tray_button.isHidden()
        assert self.window.compact_controller.tray_button.isHidden()
        assert not self.window.minimize_to_tray_action.isVisible()

        with patch.object(self.window, "showMinimized") as minimize:
            self.window.minimize_to_tray()
        minimize.assert_called_once_with()

    def test_close_is_not_hidden_when_system_tray_is_unavailable(self):
        self.window.set_tray_available(False)
        event = QCloseEvent()

        self.window.closeEvent(event)

        assert event.isAccepted()

    def test_rail_buttons_open_settings_stats_and_the_tray(self):
        asked = []
        self.window.settings_requested.connect(lambda: asked.append("settings"))
        self.window.stats_requested.connect(lambda: asked.append("stats"))
        self.window.set_tray_available(True)
        self.window.show()

        self.window.rail.settings_button.click()
        self.window.rail.stats_button.click()
        assert asked == ["settings", "stats"]
        assert self.window.isVisible()
        self.window.rail.tray_button.click()
        assert not self.window.isVisible()

    def test_compact_mode_keeps_its_own_app_buttons(self):
        asked = []
        self.window.settings_requested.connect(lambda: asked.append("settings"))
        self.window.set_tray_available(True)
        self.window.set_compact_mode(True)
        self.window.show()
        self.app.processEvents()
        compact = self.window.compact_controller

        buttons = (compact.tray_button, compact.settings_button, compact.quit_button)
        for left, right in zip(buttons, buttons[1:]):
            assert left.geometry().right() < right.geometry().left()
        assert buttons[-1].geometry().right() < compact.width()

        compact.settings_button.click()
        assert asked == ["settings"]
        compact.tray_button.click()
        assert not self.window.isVisible()
        with patch.object(self.window, "quit_application") as leave:
            compact.quit_button.click()
        leave.assert_called_once_with()

    def test_file_menu_downloads_opens_downloads(self):
        """File → Downloads opens Settings on its Downloads destination."""
        opened = []
        self.window.settings_destination_requested.connect(opened.append)
        file_menu = self.window.title_bar.menu_bar.actions()[0].menu()
        assert "Model Manager..." not in [a.text() for a in file_menu.actions()]

        file_menu = self.window.title_bar.menu_bar.actions()[0].menu()
        downloads_action = next(
            action
            for action in file_menu.actions()
            if action.text() == "Models && engines..."
        )
        downloads_action.trigger()

        assert opened == ["downloads"]

    def test_compact_controls_delegate_to_quick_record(self):
        """Compact controls use the existing recording signal path."""
        toggles = []
        canceled = []
        self.window.record_toggled.connect(toggles.append)
        self.window.record_canceled.connect(lambda: canceled.append(True))
        self.window.set_compact_mode(True)

        self.window.compact_controller.record_button.click()
        assert toggles == [True]
        assert not self.window.is_recording

        self.window.compact_controller.cancel_button.click()
        assert canceled == [True]
        assert not self.window.is_recording

    def test_compact_mode_selection_is_persisted(self):
        self.window.set_compact_mode(True)
        self.saved_setting.assert_any_call(SettingsKey.COMPACT_MODE, True)

        self.window.set_compact_mode(False)
        self.saved_setting.assert_any_call(SettingsKey.COMPACT_MODE, False)

    def test_persisted_compact_mode_is_restored(self):
        self.saved[SettingsKey.COMPACT_MODE] = True

        self.window._restore_compact_mode()

        assert self.window._compact_mode

    def test_restore_clamps_short_saved_geometry_to_scroll_free_height(self):
        """An older saved size cannot reopen the full UI with a scrollbar."""
        saved_geometry = {
            "x": 10,
            "y": 10,
            "width": config.MAIN_WINDOW_DEFAULT_WIDTH,
            "height": 500,
            "format": self.window._geometry_format,
            "history_expanded": False,
        }
        self.saved[SettingsKey.WINDOW_GEOMETRY] = saved_geometry

        self.window._restore_window_geometry()

        assert self.window.height() == config.MAIN_WINDOW_MIN_HEIGHT

    def test_restore_clamps_narrow_saved_geometry_to_full_ui_width(self):
        """An older saved size cannot reopen with clipped full-UI controls."""
        saved_geometry = {
            "x": 10,
            "y": 10,
            "width": 500,
            "height": config.MAIN_WINDOW_DEFAULT_HEIGHT,
            "format": self.window._geometry_format,
            "history_expanded": False,
        }
        self.saved[SettingsKey.WINDOW_GEOMETRY] = saved_geometry

        self.window._restore_window_geometry()

        assert self.window.width() == config.MAIN_WINDOW_DEFAULT_WIDTH

    def test_quick_record_controls_fit_at_minimum_height(self):
        """Record, Stop and Cancel fit unscrolled at the window's floor height."""
        tab = self.window.quick_record_tab
        self.window.resize(
            config.MAIN_WINDOW_DEFAULT_WIDTH,
            config.MAIN_WINDOW_MIN_HEIGHT,
        )
        self.window.show()
        self.app.processEvents()

        viewport = tab.scroll_area.viewport()
        assert tab.scroll_area.verticalScrollBar().value() == 0
        for recording, buttons in ((False, [tab.record_button]), (True, [tab.stop_button, tab.cancel_button])):
            tab.is_recording = recording
            tab._update_recording_state()
            self.app.processEvents()
            for button in buttons:
                assert button.isVisible()
                bottom = button.mapTo(viewport, button.rect().bottomLeft()).y()
                assert 0 <= bottom < viewport.height()

    @pytest.mark.parametrize("walkthrough", [False, True])
    def test_can_switch_tabs_during_a_recording(self, walkthrough):
        from ui_qt.widgets.tabbed_content import TabbedContentWidget

        tabs = self.window.tabbed_content
        tabs.unlock_meeting_tab()
        self.window.show()
        tabs.set_current_index(TabbedContentWidget.TAB_WALKTHROUGH)
        self.window.is_recording = True
        self.window._update_recording_state()
        assert tabs.current_index() == TabbedContentWidget.TAB_QUICK_RECORD

        if walkthrough:
            self.window.set_walkthrough_active(True)
            assert tabs.current_index() == TabbedContentWidget.TAB_WALKTHROUGH
            assert self.window.walkthrough_tab.walkthrough_button.text() == "Finish Walkthrough"

        for index in (
            TabbedContentWidget.TAB_WALKTHROUGH,
            TabbedContentWidget.TAB_QUICK_RECORD,
            TabbedContentWidget.TAB_MEETING_MODE,
        ):
            tabs.rail.modes[index].click()
            assert tabs.current_index() == tabs.stack.currentIndex() == index
            assert self.window.is_recording

        assert not self.window.meeting_mode_tab.start_button.isEnabled()
        assert not self.window.quick_record_tab.model_combo.isEnabled()
        if walkthrough:
            self.window.set_walkthrough_active(False)
        self.window.is_recording = False
        self.window._update_recording_state()
        assert tabs.current_index() == TabbedContentWidget.TAB_MEETING_MODE
        assert self.window.meeting_mode_tab.start_button.isEnabled()
        assert self.window.quick_record_tab.model_combo.isEnabled()
        assert self.window.walkthrough_tab.walkthrough_button.text() == "Start Walkthrough"

    @pytest.mark.parametrize("tray_available", [True, False])
    def test_walkthrough_restores_the_window_it_minimized(self, tray_available):
        from ui_qt.widgets.tabbed_content import TabbedContentWidget

        self.saved[SettingsKey.WALKTHROUGH_MINIMIZE_TO_TRAY] = True
        self.window.set_tray_available(tray_available)
        tabs = self.window.tabbed_content
        self.window.show()
        self.window.is_recording = True
        self.window._update_recording_state()
        self.window.set_walkthrough_active(True)
        if tray_available:
            assert self.window.isHidden()
        else:
            assert self.window.isMinimized()

        # Changing the preference affects the next walkthrough.
        self.saved[SettingsKey.WALKTHROUGH_MINIMIZE_TO_TRAY] = False
        self.window.set_walkthrough_active(False)
        self.window.is_recording = False
        self.window._update_recording_state()

        assert self.window.isVisible() and not self.window.isMinimized()
        assert tabs.current_index() == TabbedContentWidget.TAB_WALKTHROUGH

    @pytest.mark.parametrize("minimized", [False, True])
    def test_walkthrough_leaves_an_already_hidden_or_minimized_window_alone(self, minimized):
        self.saved[SettingsKey.WALKTHROUGH_MINIMIZE_TO_TRAY] = True
        if minimized:
            self.window.showMinimized()
        before = self.window.isVisible(), self.window.windowState()
        self.window.set_walkthrough_active(True)
        self.window.set_walkthrough_active(False)
        assert (self.window.isVisible(), self.window.windowState()) == before

    @pytest.mark.parametrize("auto_hide", [False, True])
    def test_walkthrough_respects_a_manual_move_to_the_tray(self, auto_hide):
        self.saved[SettingsKey.WALKTHROUGH_MINIMIZE_TO_TRAY] = auto_hide
        self.window.show()
        self.window.set_walkthrough_active(True)
        assert self.window.isHidden() is auto_hide
        if auto_hide:
            self.window.restore_from_tray()
        self.window.minimize_to_tray()
        self.window.set_walkthrough_active(False)
        assert self.window.isHidden()

    def test_compact_mode_keeps_a_walkthrough_on_quick_record(self):
        from ui_qt.widgets.tabbed_content import TabbedContentWidget

        self.window.show()
        self.window.set_compact_mode(True)
        self.window.is_recording = True
        self.window.set_walkthrough_active(True)
        self.window._update_recording_state()

        assert self.window._compact_mode
        assert (self.window.tabbed_content.current_index()
                == TabbedContentWidget.TAB_QUICK_RECORD)

    def test_the_walkthrough_tab_reaches_the_window(self):
        from PyQt6.QtTest import QSignalSpy

        tab = self.window.walkthrough_tab
        started = QSignalSpy(self.window.walkthrough_requested)
        library = QSignalSpy(self.window.walkthrough_library_requested)
        destination = QSignalSpy(self.window.settings_destination_requested)

        tab.walkthrough_button.click()
        self.window.history_sidebar.walkthrough_selected.emit(None)
        tab.settings_link.click()

        assert len(started) == 1
        assert [args[0] for args in library] == [None]
        assert [args[0] for args in destination] == ["walkthroughs"]

    def test_the_walkthrough_tab_lists_walkthroughs_in_the_side_panel(self):
        from ui_qt.widgets.tabbed_content import TabbedContentWidget

        tabs, sidebar = self.window.tabbed_content, self.window.history_sidebar

        tabs.set_current_index(TabbedContentWidget.TAB_WALKTHROUGH)
        assert sidebar.page == sidebar.WALKTHROUGHS
        assert "Walkthroughs" in self.window.history_edge_tab.toolTip()

        tabs.set_current_index(TabbedContentWidget.TAB_QUICK_RECORD)
        assert sidebar.page == sidebar.HISTORY
        assert "History" in self.window.history_edge_tab.toolTip()

    def test_walkthrough_tab_fits_when_opened_at_minimum_size(self):
        """Opening Walkthrough from the window's floor fits its controls without scrolling."""
        from PyQt6.QtCore import QRect
        from PyQt6.QtTest import QTest
        from ui_qt.widgets.tabbed_content import TabbedContentWidget

        self.window._available_screen_rect = lambda: QRect(0, 0, 1920, 1080)
        self.window._max_usable_height = lambda: 1080
        self.window.resize(config.MAIN_WINDOW_MIN_WIDTH, config.MAIN_WINDOW_MIN_HEIGHT)
        self.window.show()
        self.window.tabbed_content.set_current_index(TabbedContentWidget.TAB_WALKTHROUGH)
        QTest.qWait(800)

        tab = self.window.walkthrough_tab
        assert tab.scroll_area.verticalScrollBar().maximum() == 0
        assert tab.scroll_area.horizontalScrollBar().maximum() == 0
        viewport = tab.scroll_area.viewport()
        # The window widens for the column beside the stage.
        assert not tab.split.stacked
        for widget in (tab.walkthrough_button, tab.write_up_switch, tab.agent_field,
                       tab.style_field, tab.copy_field, tab.settings_link, tab.stage):
            box = widget.rect().translated(widget.mapTo(viewport, widget.rect().topLeft()))
            assert viewport.rect().contains(box), widget

    def test_clamp_keeps_footer_on_short_screen(self):
        """1280x800 available geometry must not grow the window to 840px."""
        from PyQt6.QtCore import QRect

        self.window._available_screen_rect = lambda: QRect(0, 0, 1280, 800)
        clamped = self.window._clamp_geometry(
            0, 0, config.MAIN_WINDOW_DEFAULT_WIDTH, 840
        )
        assert clamped.height() == 800
        assert clamped.width() == config.MAIN_WINDOW_DEFAULT_WIDTH
        assert clamped.x() >= 0
        assert clamped.y() >= 0

    def test_geometry_save_waits_until_initial_show(self):
        self.window._initial_show_complete = False
        self.window._geometry_save_timer = None
        self.window._schedule_geometry_save()
        assert self.window._geometry_save_timer is None

    def test_history_toggle_preserves_height(self):
        from PyQt6.QtCore import QRect

        self.window._available_screen_rect = lambda: QRect(0, 0, 1280, 800)
        self.window.setGeometry(40, 40, 605, 580)
        self.window._sidebar_base_width = 605
        before = self.window.height()
        self.window._on_sidebar_width_animated(380)
        assert self.window.height() == before

    def test_reshow_after_snap_preserves_current_geometry(self):
        from ui_qt.snap.capture import hide_windows, restore_windows

        self.window.show()
        self.app.processEvents()
        self.window.resize(1080, 790)
        before = self.window.geometry()
        hidden = hide_windows([self.window])
        assert hidden
        restore_windows(hidden)
        assert self.window.geometry() == before
