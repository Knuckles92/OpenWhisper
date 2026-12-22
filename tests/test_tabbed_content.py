import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import QCoreApplication, QEvent
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QWidget

from services.settings import SettingsKey, settings_manager
from ui_qt.widgets.tabbed_content import TabbedContentWidget


@pytest.fixture
def make_tabs(monkeypatch):
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(
        "ui_qt.widgets.tabbed_content.meeting_mode_supported", lambda: True
    )
    widgets = []

    def create():
        tabs = TabbedContentWidget()
        for title in ("Quick Record", "Walkthrough", "Meeting Mode"):
            tabs.add_tab(QWidget(), title)
        tabs.resize(720, 240)
        tabs.show()
        app.processEvents()
        assert QTest.qWaitForWindowExposed(tabs)
        tabs.activateWindow()
        app.processEvents()
        widgets.append(tabs)
        return tabs

    yield create
    for tabs in widgets:
        tabs.close()
        tabs.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


TABS = list(range(3))
SAVED = TabbedContentWidget.SAVED_TAB_IDS


@pytest.mark.parametrize("selected_tab", TABS)
def test_user_tab_selection_is_saved_and_restored(make_tabs, selected_tab):
    settings_manager.save_setting(SettingsKey.LAST_TAB_INDEX, SAVED[(selected_tab + 1) % 3])
    tabs = make_tabs()

    saved = QSignalSpy(tabs._tab_save_timer.timeout)
    tabs.rail.modes[selected_tab].click()
    assert tabs.current_index() == selected_tab
    assert saved or saved.wait(2000)

    assert settings_manager.get(SettingsKey.LAST_TAB_INDEX) == SAVED[selected_tab]
    reopened = make_tabs()
    assert reopened.current_index() == selected_tab
    assert reopened.stack.currentIndex() == selected_tab


def test_a_meeting_holds_back_walkthrough_only(make_tabs):
    tabs = make_tabs()
    walkthrough = tabs.rail.modes[TabbedContentWidget.TAB_WALKTHROUGH]
    changes = []
    tabs.tab_changed.connect(changes.append)

    tabs.set_meeting_active(True)
    walkthrough.click()
    assert changes == []
    assert "meeting ends" in walkthrough.toolTip()
    assert [button.isEnabled() for button in tabs.rail.modes] == [True, False, True]

    tabs.set_meeting_active(False)
    assert walkthrough.toolTip() == ""
    walkthrough.click()
    assert changes == [TabbedContentWidget.TAB_WALKTHROUGH]


@pytest.mark.parametrize(
    ("saved", "tab"),
    [
        (0, TabbedContentWidget.TAB_QUICK_RECORD),
        (1, TabbedContentWidget.TAB_QUICK_RECORD),
        (2, TabbedContentWidget.TAB_MEETING_MODE),
        (3, TabbedContentWidget.TAB_WALKTHROUGH),
    ],
)
def test_a_tab_saved_before_walkthrough_joined_still_opens(make_tabs, saved, tab):
    """Saved tab IDs still map cleanly; legacy Upload File (1) opens Quick Record."""
    settings_manager.save_setting(SettingsKey.LAST_TAB_INDEX, saved)
    assert make_tabs().current_index() == tab


def test_the_rail_lists_the_modes_in_tab_order(make_tabs):
    names = [button.text() for button in make_tabs().rail.modes]
    assert names[TabbedContentWidget.TAB_QUICK_RECORD] == "Quick Record"
    assert names[TabbedContentWidget.TAB_WALKTHROUGH] == "Walkthrough"
    assert names[TabbedContentWidget.TAB_MEETING_MODE] == "Meeting Mode"
