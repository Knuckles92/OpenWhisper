"""The main window has one size for every mode, and keeps the one the user gives it."""
import os
import time
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QObject, QPoint, QPropertyAnimation, QRect
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QWidget

from config import config
from services.settings import settings_manager
from ui_qt.main_window import MainWindow
from ui_qt.utils.font_scale import apply_ui_font_scale
from ui_qt.utils.theme_manager import ThemeManager
from ui_qt.widgets.studio import page_size
from ui_qt.widgets.tabbed_content import TabbedContentWidget

TABS = (
    TabbedContentWidget.TAB_QUICK_RECORD,
    TabbedContentWidget.TAB_WALKTHROUGH,
    TabbedContentWidget.TAB_MEETING_MODE,
)


@pytest.fixture
def window(_session_qt_application):
    with patch.object(settings_manager, "load_all_settings", return_value={}), \
            patch.object(settings_manager, "get", side_effect=lambda key, default=None: default), \
            patch.object(settings_manager, "save_setting"), \
            patch("ui_qt.widgets.tabbed_content.meeting_mode_supported", return_value=True), \
            patch("ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro"):
        window = MainWindow()
        window._available_screen_rect = lambda: QRect(0, 0, 1920, 1080)
        window._max_usable_height = lambda: 1080
        window.show()
        _settle(window)
        yield window
        window._force_quit = True
        window.close()
        QApplication.processEvents()


def _animations_pending(window) -> bool:
    if window._resize_animation_running():
        return True
    if window._page_fit_timer.isActive():
        return True
    if window.history_sidebar.animation.state() == QPropertyAnimation.State.Running:
        return True
    if any(
        anim.state() == QPropertyAnimation.State.Running
        for anim in window.findChildren(QPropertyAnimation)
    ):
        return True
    return False


def _settle(window, timeout_ms: int = 5000):
    # Two window animations can run back to back,
    # with zero-ms timers chaining follow-up fits once an animation finishes.
    deadline = time.monotonic() + timeout_ms / 1000.0
    quiet_passes = 0
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if _animations_pending(window):
            quiet_passes = 0
            QTest.qWait(20)
            continue
        quiet_passes += 1
        if quiet_passes >= 3:
            break
        QTest.qWait(20)
    QApplication.processEvents()


def _open(window, tab):
    window.tabbed_content.set_current_index(tab)
    _settle(window)
    return window.tabbed_content.stack.currentWidget()


def _blank_below(page) -> int:
    """Empty height between the page's lowest visible control and its bottom."""
    viewport = page.scroll_area.viewport()
    lowest = max(
        child.mapTo(viewport, QPoint(0, child.height())).y()
        for child in page.scroll_area.widget().findChildren(QWidget)
        # Quick Record's stage is a filled panel: its bottom is the page's end.
        if child.isVisible() and (not child.findChildren(QWidget) or child.objectName() == "quickStage")
    )
    return viewport.height() - lowest


@pytest.mark.parametrize("tab", TABS)
def test_every_tab_fits_the_window_to_its_page(window, tab):
    page = _open(window, tab)

    assert page.scroll_area.verticalScrollBar().maximum() == 0
    # Only the card padding and page margin are left below the last control.
    assert _blank_below(page) < 48
    # A short page lets the window go no shorter than the page itself.
    assert window.minimumHeight() == min(window.height(), config.MAIN_WINDOW_MIN_HEIGHT)


def test_showing_the_window_again_fits_it_at_once(window):
    """A tall saved height is not kept as blank space."""
    fitted = window.height()
    window.hide()
    window.resize(window.width(), 900)
    window.show()
    QApplication.processEvents()

    assert window.height() == fitted


def test_the_walkthrough_tab_keeps_its_size_as_its_settings_change(window):
    page = _open(window, TabbedContentWidget.TAB_WALKTHROUGH)
    page.write_up_switch.setChecked(False)
    _settle(window)
    size = window.size()

    page.write_up_switch.setChecked(True)
    page.auto_switch.setChecked(True)
    _settle(window)
    assert window.size() == size
    assert page.scroll_area.verticalScrollBar().maximum() == 0

    page.write_up_switch.setChecked(False)
    _settle(window)
    assert window.size() == size


def test_a_dragged_walkthrough_height_stays(window):
    """Its stage takes the height it is given."""
    page = _open(window, TabbedContentWidget.TAB_WALKTHROUGH)
    fitted = window.height()

    _drag(window, (0, 1), QPoint(0, 120))
    page.write_up_switch.setChecked(not page.write_up_switch.isChecked())
    _settle(window)
    assert window.height() == fitted + 120
    assert page.stage.height() > 0


def _drag(window, edge, delta):
    start = window.geometry().bottomRight()
    window._begin_resize(edge, start)
    window._apply_resize_delta(start + delta)
    window._finish_resize()
    _settle(window)


MODES = (
    TabbedContentWidget.TAB_WALKTHROUGH,
    TabbedContentWidget.TAB_MEETING_MODE,
    TabbedContentWidget.TAB_QUICK_RECORD,
)


class _Resizes(QObject):
    """Every size ``window`` is given from here on."""

    def __init__(self, window):
        super().__init__(window)
        self.sizes = []
        window.installEventFilter(self)

    def eventFilter(self, _window, event):
        if event.type() == QEvent.Type.Resize:
            self.sizes.append(event.size())
        return False


@pytest.mark.parametrize("scale", [100, 115, 130, 150])
def test_switching_modes_never_resizes_the_window(window, isolated_app_theme, scale):
    window._available_screen_rect = lambda: QRect(0, 0, 2560, 1400)
    apply_ui_font_scale(scale, theme_manager=ThemeManager())
    window._refit_page()
    _settle(window)
    size, resizes = window.size(), _Resizes(window)
    for mode in MODES:
        page = _open(window, mode)
        assert not page.split.stacked
        assert page.scroll_area.verticalScrollBar().maximum() == 0
        assert page.split.column.height() >= page.split.column.minimumSizeHint().height()
        assert window._page_content_height(page, page.scroll_area.contentsRect().width()) \
            == page_size().height()
    # Not even for a moment on the way.
    assert resizes.sizes == []
    assert window.size() == size


@pytest.mark.parametrize("delta", [QPoint(120, 150), QPoint(-150, -40), QPoint(-420, 0)])
def test_a_dragged_size_is_kept_in_every_mode(window, delta):
    """Taller, shorter than the page or narrow enough to stack: it is the user's size."""
    _drag(window, (1, 1), delta)
    size = window.size()
    for mode in MODES:
        _open(window, mode)
        assert window.size() == size


def test_a_dragged_width_is_kept_from_tab_to_tab(window):
    wide = window.width() + 150
    _drag(window, (1, 0), QPoint(150, 0))
    assert window.width() == wide
    for tab in (*TABS, TabbedContentWidget.TAB_QUICK_RECORD):
        _open(window, tab)
        assert window.width() == wide


def test_dragging_an_edge_of_a_maximized_window_leaves_maximized(window):
    """The platform places a maximized window, so a drag there fought it."""
    window.title_bar._toggle_maximize()
    _settle(window)
    assert window.isMaximized()

    geometry = window.geometry()
    start = geometry.topRight()
    window._begin_resize((1, 0), start)
    assert not window.isMaximized()
    assert not window.title_bar._is_maximized
    assert window.title_bar.maximize_btn.glyph == "maximize"
    assert window.geometry() == geometry

    window._apply_resize_delta(start - QPoint(100, 0))
    window._finish_resize()
    assert window.geometry().topLeft() == geometry.topLeft()
    assert window.width() == max(window.minimumWidth(), geometry.width() - 100)


def test_restoring_from_maximized_leaves_the_maximized_state(window):
    normal = window.geometry()
    window.title_bar._toggle_maximize()
    _settle(window)
    window.title_bar._toggle_maximize()
    _settle(window)

    assert not window.isMaximized()
    assert window.geometry().topLeft() == normal.topLeft()
    assert window.width() == normal.width()


def test_the_left_edge_stops_at_the_width_cap_without_sliding(window):
    right = window.geometry().right()
    start = window.geometry().topLeft()
    window._begin_resize((-1, 0), start)
    window._apply_resize_delta(start - QPoint(5000, 0))
    window._finish_resize()

    assert window.width() == window.maximumWidth()
    assert window.geometry().right() == right


def test_quick_record_keeps_one_size_whatever_its_stage_shows(window, isolated_app_theme):
    """Recording, a long result, the engine and a failure all fit the same window."""
    apply_ui_font_scale(100, theme_manager=ThemeManager())
    page = window.quick_record_tab
    _settle(window)
    size, column = window.size(), page.split.column.geometry()

    def unchanged():
        _settle(window)
        assert window.size() == size
        assert page.split.column.geometry() == column
        assert page.scroll_area.verticalScrollBar().maximum() == 0

    window.is_recording = True
    window._update_recording_state()
    unchanged()
    window.is_recording = False
    window._update_recording_state()
    page.set_transcript("A much longer transcript. " * 250, raw="heard")
    page.set_transcription_stats(0.3, 3, 100_000)
    unchanged()
    assert page.transcript_text.verticalScrollBar().maximum() > 0
    page.clear_transcription()
    page.show_recording_error("The speech model could not be loaded. " * 4)
    unchanged()
    page.engine_button.click()
    unchanged()
