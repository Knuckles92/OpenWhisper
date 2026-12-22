"""The main window's side rail: what it marks, and when it drops its names."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from config import config
from ui_qt.widgets.mode_rail import ModeRail
from ui_qt.widgets.tabbed_content import TabbedContentWidget

QUICK = TabbedContentWidget.TAB_QUICK_RECORD
WALK = TabbedContentWidget.TAB_WALKTHROUGH
MEET = TabbedContentWidget.TAB_MEETING_MODE


@pytest.fixture
def rail():
    app = QApplication.instance() or QApplication([])
    widget = ModeRail()
    widget.resize(widget.width(), 600)
    widget.show()
    app.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture
def window(monkeypatch):
    from ui_qt.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr("ui_qt.widgets.tabbed_content.meeting_mode_supported", lambda: True)
    monkeypatch.setattr(
        "ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro",
        lambda *args, **kwargs: None,
    )
    main = MainWindow()
    main.show()
    app.processEvents()
    yield main
    main._force_quit = True
    main.close()
    main.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def checked(rail):
    return [number for number, button in enumerate(rail.modes) if button.isChecked()]


def test_a_click_asks_and_does_not_mark_the_mode_itself(rail):
    asked = []
    rail.mode_chosen.connect(asked.append)
    rail.set_current(QUICK)
    rail.modes[MEET].click()
    rail.modes[QUICK].click()
    assert asked == [MEET, QUICK]
    assert checked(rail) == [QUICK]


def test_closing_mid_slide_stops_the_slide(rail):
    """A slide that outlived its rail crashed the app on the way out."""
    from PyQt6.QtCore import QVariantAnimation

    rail.set_current(QUICK)
    rail.set_current(MEET)
    assert rail._slide.state() == QVariantAnimation.State.Running
    rail.close()
    assert rail._slide.state() == QVariantAnimation.State.Stopped


def test_the_keyboard_opens_a_mode(rail):
    asked = []
    rail.mode_chosen.connect(asked.append)
    rail.modes[WALK].setFocus()
    QTest.keyClick(rail.modes[WALK], Qt.Key.Key_Space)
    assert asked == [WALK]


def test_a_compact_rail_names_its_buttons_in_tooltips(rail):
    full = rail.width()
    rail.stats_button.set_tip("Your words")
    assert rail.modes[QUICK].toolTip() == ""
    rail.set_compact(True)
    assert rail.width() == rail.width_when(compact=True) < full
    assert rail.modes[QUICK].toolTip() == "Quick Record"
    assert rail.stats_button.toolTip() == "Stats: Your words"
    rail.set_compact(False)
    assert rail.width() == full
    assert rail.stats_button.toolTip() == "Your words"


def test_a_live_mode_shows_its_clock_without_moving_its_neighbours(rail):
    before = [button.geometry() for button in rail.modes]
    meeting = rail.modes[MEET]
    meeting.set_live("live", "12:04")
    QApplication.processEvents()
    assert [button.geometry() for button in rail.modes] == before
    assert meeting.dot.isVisible() and meeting.dot.live
    assert meeting.accessibleDescription() == "Recording 12:04"
    meeting.set_live("paused", "12:04")
    assert meeting.dot.isVisible() and not meeting.dot.live
    meeting.set_live("")
    assert meeting.dot.isHidden() and meeting.caption == ""


def test_a_meeting_is_marked_from_any_mode(window):
    meeting = window.rail.modes[MEET]
    tab = window.meeting_mode_tab
    tab.set_meeting_state(
        {"active": True, "status": "active", "meeting_id": "m1", "elapsed_s": 724}
    )
    window.tabbed_content.set_current_index(QUICK)
    assert meeting.caption == "12:04" and meeting.dot.live
    tab.set_meeting_state({"paused": True})
    assert meeting.caption == "12:04" and not meeting.dot.live
    tab.set_meeting_state({"active": False, "status": "ended"})
    assert meeting.caption == "" and meeting.dot.isHidden()


@pytest.mark.parametrize("walkthrough", [False, True])
def test_a_recording_marks_the_mode_it_belongs_to(window, walkthrough):
    window.is_recording = True
    window._update_recording_state()
    window.set_walkthrough_active(walkthrough)
    live = [number for number, button in enumerate(window.rail.modes) if button.dot.live]
    assert live == [WALK if walkthrough else QUICK]
    window.set_walkthrough_active(False)
    window.is_recording = False
    window._update_recording_state()
    assert not any(button.dot.live for button in window.rail.modes)


def test_host_mode_marks_no_mode_and_a_click_leaves_it(window):
    window.set_host_mode(True, persist=False)
    assert checked(window.rail) == [] and window.rail.compact
    # A dictation from its shortcut opens Quick Record behind the dashboard.
    window.tabbed_content.set_current_index(WALK)
    window.tabbed_content.set_current_index(QUICK)
    assert checked(window.rail) == []
    window.rail.modes[QUICK].click()
    assert not window.host_mode
    assert checked(window.rail) == [QUICK]


@pytest.mark.parametrize("mode", [QUICK, WALK, MEET])
def test_the_narrowest_window_fits_beside_an_icons_only_rail(window, mode):
    window.tabbed_content.set_current_index(mode)
    window._page_fit_timer.stop()
    window._resize_animation.stop() if window._resize_animation_running() else None
    window.resize(config.MAIN_WINDOW_MIN_WIDTH, 700)
    QApplication.processEvents()
    assert window.width() == config.MAIN_WINDOW_MIN_WIDTH
    assert window.rail.compact
    page = window._current_page()
    assert page.scroll_area.horizontalScrollBar().maximum() == 0


def test_a_wide_window_shows_the_names(window):
    window.resize(1200, 700)
    QApplication.processEvents()
    assert not window.rail.compact
