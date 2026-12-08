"""What the Omarchy interface must do as well as the classic one.

A tiling compositor decides where windows go and how wide they are, so the
same features have to survive a dialog opened beside other tiles, a window a
third of the screen wide, and Linux's reading of button text.
"""

import os
import re
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDialog,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from services.system import desktop_session, hyprland
from ui_qt.utils import desktop
from ui_qt.utils.omarchy_theme import desktop_stylesheet
from ui_qt.widgets.buttons import literal_ampersands

#: A lone ``&`` is Qt's mnemonic marker and ``&&`` is how a button shows one,
#: so "A & B" written plainly is drawn without its ampersand.
LONE_AMPERSAND = re.compile(r"(?<!&)&(?!&)\s")

MONITOR = {
    "id": 0, "x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0,
    "transform": 0, "reserved": [0, 26, 0, 0],
}


def _client(address, at, size, **changes):
    return {
        "address": address, "pid": 7, "monitor": 0, "floating": True,
        "fullscreen": 0, "at": list(at), "size": list(size), **changes,
    }


@pytest.fixture
def omarchy(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENWHISPER_UI", "omarchy")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return desktop_session.omarchy_theme_paths()


def test_only_this_apps_floating_windows_off_their_monitor_are_reported():
    clients = [
        _client("0xabove", (968, -88), (940, 760)),
        _client("0xleft", (-175, 120), (1315, 850)),
        _client("0xbar", (400, 10), (400, 300)),
        _client("0xfits", (400, 100), (400, 300)),
        _client("0xtiled", (-50, -50), (400, 300), floating=False),
        _client("0xother", (-50, -50), (400, 300), pid=8),
        _client("0xfull", (0, 0), (1920, 1080), fullscreen=2),
        _client("0xnowhere", (-50, -50), (400, 300), monitor=5),
    ]
    assert hyprland.off_screen_windows(clients, [MONITOR], 7) == [
        "0xabove", "0xleft", "0xbar",
    ]


@pytest.mark.parametrize("changes, at, hangs", [
    # 3840x2160 at 2x is 1920x1080 of window coordinates.
    ({"width": 3840, "height": 2160, "scale": 2.0}, (1500, 100), False),
    ({"width": 3840, "height": 2160, "scale": 2.0}, (1700, 100), True),
    # A monitor turned on its side swaps its width and height.
    ({"transform": 1}, (600, 1500), False),
    ({"transform": 1}, (800, 100), True),
    # A second monitor starts where the first one ends.
    ({"x": 1920}, (2000, 100), False),
    ({"x": 1920}, (1800, 100), True),
])
def test_the_monitor_area_follows_its_scale_rotation_and_position(changes, at, hangs):
    window = _client("0xa", at, (400, 300))
    found = hyprland.off_screen_windows([window], [{**MONITOR, **changes}], 7)
    assert found == (["0xa"] if hangs else [])


def test_a_window_hanging_off_the_monitor_is_centred_once_it_is_listed(monkeypatch):
    # Asked as the window is drawn, the compositor has not listed it yet.
    listings = [[], [_client("0xa", (968, -88), (940, 760))]]
    sent = []

    def query(what):
        if what == "monitors":
            return [MONITOR]
        return listings.pop(0) if len(listings) > 1 else listings[0]

    monkeypatch.setattr(hyprland, "query", query)
    monkeypatch.setattr(hyprland, "evaluate", sent.append)
    hyprland.keep_windows_on_screen(7, pause=0)
    assert sent == ['hl.dispatch(hl.dsp.window.center({window="address:0xa"}))']


def test_a_window_that_opened_on_screen_is_left_where_it_is(monkeypatch):
    asked = []

    def query(what):
        asked.append(what)
        return [MONITOR] if what == "monitors" else [_client("0xa", (400, 100), (400, 300))]

    sent = []
    monkeypatch.setattr(hyprland, "query", query)
    monkeypatch.setattr(hyprland, "evaluate", sent.append)
    hyprland.keep_windows_on_screen(7, pause=0)
    assert sent == []
    assert asked.count("clients") == 1


def _open_dialog(app):
    dialog = QDialog()
    QVBoxLayout(dialog).addWidget(QLabel("A form"))
    dialog.show()
    app.processEvents()
    return dialog


def test_each_opening_of_a_dialog_checks_it_landed_on_screen(omarchy, monkeypatch):
    app = QApplication.instance()
    checked = threading.Semaphore(0)
    monkeypatch.setattr(hyprland, "available", lambda: True)
    monkeypatch.setattr(desktop, "_keep_dialogs_on_screen", checked.release)
    window_filter = desktop.DesktopWindowFilter(app)
    app.installEventFilter(window_filter)
    dialog = _open_dialog(app)
    try:
        assert checked.acquire(timeout=5), "the first opening was not checked"
        # Redrawing a window already placed asks nothing more.
        dialog.resize(dialog.width() + 40, dialog.height())
        dialog.repaint()
        app.processEvents()
        assert not checked.acquire(timeout=0.2)
        dialog.hide()
        dialog.show()
        app.processEvents()
        assert checked.acquire(timeout=5), "reopening was not checked"
    finally:
        app.removeEventFilter(window_filter)
        dialog.close()


@pytest.mark.parametrize("mode, hyprland_runs", [("omarchy", False), ("classic", True)])
def test_no_placement_check_without_a_tiling_desktop(
    omarchy, monkeypatch, mode, hyprland_runs
):
    # Elsewhere the window manager keeps dialogs on screen itself.
    monkeypatch.setenv("OPENWHISPER_UI", mode)
    app = QApplication.instance()
    checked = threading.Semaphore(0)
    monkeypatch.setattr(hyprland, "available", lambda: hyprland_runs)
    monkeypatch.setattr(desktop, "_keep_dialogs_on_screen", checked.release)
    window_filter = desktop.DesktopWindowFilter(app)
    app.installEventFilter(window_filter)
    dialog = _open_dialog(app)
    try:
        assert not checked.acquire(timeout=0.3)
    finally:
        app.removeEventFilter(window_filter)
        dialog.close()


def test_a_failed_placement_check_is_logged_not_raised(monkeypatch, caplog):
    def refuse(_pid):
        raise RuntimeError("hyprctl is gone")

    monkeypatch.setattr(hyprland, "keep_windows_on_screen", refuse)
    desktop._keep_dialogs_on_screen()
    assert "Could not bring a dialog back on screen" in caplog.text


def test_the_desktop_look_keeps_fixed_pitch_text_fixed_pitch(omarchy, monkeypatch):
    source = (
        'QLabel { font-family: "Segoe UI", sans-serif; border-radius: 12px; }'
        ' QPlainTextEdit#logs { font-family: "Cascadia Mono", Consolas, monospace; }'
    )
    sheet = desktop_stylesheet(source)
    assert 'QLabel { font-family: "Noto Sans", "DejaVu Sans", sans-serif;' in sheet
    assert "QPlainTextEdit#logs { font-family: monospace; }" in sheet
    assert "Segoe" not in sheet and "Cascadia" not in sheet
    monkeypatch.setenv("OPENWHISPER_UI", "classic")
    assert desktop_stylesheet(source) == source


def test_literal_ampersands_show_as_written():
    assert literal_ampersands("Models & engines") == "Models && engines"
    assert literal_ampersands("Hotkeys") == "Hotkeys"
    assert not LONE_AMPERSAND.search(literal_ampersands("Sharing & AI & more"))


def _button_texts(top: QWidget) -> list:
    return [
        button.text()
        for button in top.findChildren(QAbstractButton)
        if button.text()
    ]


@pytest.mark.parametrize("mode", ["omarchy", "classic"])
def test_no_main_window_button_loses_its_ampersand(omarchy, monkeypatch, mode):
    from ui_qt.main_window import MainWindow

    monkeypatch.setenv("OPENWHISPER_UI", mode)
    monkeypatch.setattr(
        "ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro",
        lambda *a: None,
    )
    window = MainWindow()
    window.show()
    QApplication.processEvents()
    try:
        texts = _button_texts(window)
        window.set_host_mode(True, persist=False)
        QApplication.processEvents()
        texts += _button_texts(window)
        assert texts
        assert [text for text in texts if LONE_AMPERSAND.search(text)] == []
    finally:
        window._force_quit = True
        window.close()


def _engine_footer_tab(width: int):
    from ui_qt.widgets.quick_record_tab import QuickRecordTab

    tab = QuickRecordTab()
    tab.resize(width, 500)
    tab.show()
    QApplication.processEvents()
    return tab


def _options(tab) -> list:
    return [
        check
        for check in (tab.cleanup_check, tab.live_preview_check, tab.echo_cancel_check)
        if check.isVisible()
    ]


def test_engine_options_take_their_own_line_when_the_window_is_narrow():
    tab = _engine_footer_tab(360)
    try:
        assert tab.engine_footer.stacked
        options = _options(tab)
        assert len(options) >= 2
        for check in options:
            assert check.width() >= check.minimumSizeHint().width(), check.text()
        status_y = tab.status_dot.mapTo(tab, tab.status_dot.rect().topLeft()).y()
        option_y = options[0].mapTo(tab, options[0].rect().topLeft()).y()
        assert option_y > status_y
        left = options[0].mapTo(tab.engine_card, options[0].rect().topLeft()).x()
        assert left < tab.engine_card.width() // 4, "options start at the left edge"
    finally:
        tab.close()


def test_engine_options_sit_beside_the_status_when_there_is_room():
    tab = _engine_footer_tab(760)
    try:
        assert not tab.engine_footer.stacked
        options = _options(tab)
        for check in options:
            assert check.width() >= check.minimumSizeHint().width(), check.text()
        status_y = tab.status_dot.mapTo(tab, tab.status_dot.rect().center()).y()
        option_y = options[0].mapTo(tab, options[0].rect().center()).y()
        assert abs(option_y - status_y) <= 6
    finally:
        tab.close()


def test_a_dialog_from_the_send_menu_belongs_to_the_window_it_was_opened_in():
    from ui_qt.widgets.walkthrough_send import SendMenu

    window = QWidget()
    in_window = SendMenu(QLabel("Send to", window))
    # The ready card never takes focus, so a dialog it owned could not either.
    card = QWidget()
    card.setWindowFlags(
        Qt.WindowType.Tool | Qt.WindowType.WindowDoesNotAcceptFocus
    )
    on_card = SendMenu(QLabel("Send to", card))
    alone = SendMenu(None)
    try:
        assert in_window._dialog_owner() is window
        assert on_card._dialog_owner() is None
        assert alone._dialog_owner() is None
    finally:
        for widget in (in_window, on_card, alone, window, card):
            widget.deleteLater()


def _host_page(monkeypatch, mode: str, view: str, width: int):
    from PyQt6.QtWidgets import QComboBox

    from scripts.qa_omarchy_host import SampleHost, SampleMcp, cut_off
    from ui_qt.widgets.host_dashboard import HostDashboard

    monkeypatch.setenv("OPENWHISPER_UI", mode)
    page = HostDashboard()
    page.run_in_background = lambda work: work()
    page.bind(SampleHost())
    page.bind_mcp(SampleMcp())
    page.refresh()
    page.set_view(view)
    page.resize(width, 900)
    page.show()
    for _ in range(5):
        QApplication.processEvents()
    controls = sorted(
        (type(control).__name__, control.accessibleName() or getattr(control, "text", str)())
        for control in page.findChildren(QAbstractButton) + page.findChildren(QComboBox)
        if control.isVisibleTo(page)
    )
    found = page.arrangement, controls, cut_off(page)
    page.close()
    return found


@pytest.mark.parametrize("view", ["flow", "deck", "map"])
def test_each_host_look_offers_the_same_controls_in_both_interfaces(omarchy, monkeypatch, view):
    desktop = _host_page(monkeypatch, "omarchy", view, 1500)
    classic = _host_page(monkeypatch, "classic", view, 1500)
    assert desktop == classic
    arrangement, controls, out_of_reach = desktop
    assert arrangement == view and out_of_reach == []
    names = [name for _kind, name in controls]
    for control in ("Stop sharing", "Copy MCP access token", "Copy agent install prompt",
                    "Signal flow", "Bento deck", "Constellation"):
        assert control in names
    assert ("NoWheelComboBox", "") in controls or any(kind == "NoWheelComboBox" for kind, _ in controls)


@pytest.mark.parametrize("view", ["flow", "deck", "map"])
def test_a_host_look_gives_way_to_the_same_column_in_both_interfaces(omarchy, monkeypatch, view):
    # A third of a 1920 px screen: too narrow for any look in any font.
    desktop = _host_page(monkeypatch, "omarchy", view, 623)
    classic = _host_page(monkeypatch, "classic", view, 623)
    assert desktop[:2] == classic[:2]
    assert desktop[0] == "stacked"
    assert "Pair a computer" in [name for _kind, name in desktop[1]]
