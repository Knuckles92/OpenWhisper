import pytest
import os
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication, QPushButton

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
        assert not self.window.stats_button.isVisibleTo(self.window)
        assert self.window.settings_button.text() == "Settings"

        self.window.set_compact_mode(False)

        assert not self.window._compact_mode
        assert self.window.geometry() == full_geometry
        assert self.window.tabbed_content.isVisibleTo(self.window)
        assert self.window.stats_button.isVisibleTo(self.window)
        assert self.window.settings_button.text() == "Settings"

    def test_missing_system_tray_disables_tray_only_controls(self):
        self.window.set_tray_available(False)

        assert self.window.tray_button.isHidden()
        assert not self.window.minimize_to_tray_action.isVisible()

        with patch.object(self.window, "showMinimized") as minimize:
            self.window.minimize_to_tray()
        minimize.assert_called_once_with()

    def test_close_is_not_hidden_when_system_tray_is_unavailable(self):
        self.window.set_tray_available(False)
        event = QCloseEvent()

        self.window.closeEvent(event)

        assert event.isAccepted()

    def test_footer_has_one_settings_entry_point(self):
        """Models and downloads live in Settings, so the footer has no second door."""
        assert not hasattr(self.window, "models_button")
        labels = [
            button.text()
            for button in self.window.footer.findChildren(QPushButton)
        ]
        assert "Model Manager" not in labels
        assert "Settings" in labels

    def test_footer_settings_button_opens_settings(self):
        """Footer Settings button uses the existing open signal path."""
        opened = []
        self.window.settings_requested.connect(lambda: opened.append(True))

        self.window.settings_button.click()

        assert opened == [True]
        assert self.window.settings_button.text() == "Settings"

    def test_footer_stats_button_opens_stats(self):
        """Footer Stats button asks for the same Stats window as View → Stats."""
        opened = []
        self.window.stats_requested.connect(lambda: opened.append(True))

        self.window.stats_button.click()

        assert opened == [True]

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
        assert self.window.settings_button.text() == "Settings"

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

    def test_minimum_full_width_keeps_tabs_and_footer_controls_separate(self):
        self.window.resize(
            config.MAIN_WINDOW_MIN_WIDTH,
            config.MAIN_WINDOW_DEFAULT_HEIGHT,
        )
        self.window.show()
        self.app.processEvents()

        tab_bar = self.window.tabbed_content.tab_bar
        last_tab = tab_bar.tabRect(tab_bar.count() - 1)
        assert last_tab.right() < tab_bar.width()

        buttons = (
            self.window.tray_button,
            self.window.stats_button,
            self.window.settings_button,
            self.window.quit_button,
        )
        for left, right in zip(buttons, buttons[1:]):
            assert left.geometry().right() < right.geometry().left()

    def test_quick_record_controls_fit_at_minimum_height(self):
        """Record, Stop and Cancel fit unscrolled at the window's floor height."""
        tab = self.window.quick_record_tab
        # AI cleanup adds the profile card above the buttons.
        tab.cleanup_check.setChecked(True)
        tab.profile_card.setVisible(True)

        self.window.resize(
            config.MAIN_WINDOW_DEFAULT_WIDTH,
            config.MAIN_WINDOW_MIN_HEIGHT,
        )
        self.window.show()
        self.app.processEvents()

        scroll_bar = tab.scroll_area.verticalScrollBar()
        assert scroll_bar.maximum() == 0
        viewport = tab.scroll_area.viewport()
        for button in (tab.record_button, tab.stop_button, tab.cancel_button):
            bottom = button.mapTo(viewport, button.rect().bottomLeft()).y()
            assert 0 <= bottom < viewport.height()

    @pytest.mark.parametrize("walkthrough", [False, True])
    def test_can_switch_tabs_during_a_recording(self, walkthrough):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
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
            QTest.mouseClick(
                tabs.tab_bar, Qt.MouseButton.LeftButton,
                pos=tabs.tab_bar.tabRect(index).center(),
            )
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

    def test_result_stats_scroll_into_view_when_the_window_cannot_grow(self):
        """At 1024x640 the window is already screen-tall: the stats sat below the fold."""
        from PyQt6.QtCore import QRect
        from PyQt6.QtTest import QTest

        window = self.window
        window._available_screen_rect = lambda: QRect(0, 0, 1024, 640)
        window.setGeometry(0, 0, 680, 640)
        window.show()
        self.app.processEvents()
        tab = window.quick_record_tab
        area = tab.scroll_area
        tab.set_transcription_collapsed(False)
        # Content taller than the tab's viewport, as on a short screen; the
        # open transcript takes the extra, so the stats sit at the bottom.
        area.widget().setMinimumHeight(area.viewport().height() + 400)
        self.app.processEvents()
        assert area.verticalScrollBar().value() == 0

        tab.set_transcription_stats(1.2, 3.4, 56_000)
        stats = tab.stats_widget
        for _ in range(150):
            if area.verticalScrollBar().value() > 0:
                break
            QTest.qWait(10)

        top = stats.mapTo(area.viewport(), stats.rect().topLeft()).y()
        assert 0 <= top and top + stats.height() <= area.viewport().height()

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
