"""Live annotation input, screenshot boundaries and mark lifetime."""

from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, QSize, Qt
from PyQt6.QtGui import QGuiApplication, QHelpEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QToolTip, QWidget

from ui_qt.snap import live
from ui_qt.snap.annotations import Label, Redaction, RedactStyle, Stroke, Tool


@pytest.fixture
def no_focus_moves(monkeypatch):
    monkeypatch.setattr(live.affinity, "bring_to_front", lambda _: None)
    monkeypatch.setattr(live.affinity, "return_foreground", lambda *_: None)


@pytest.mark.parametrize("tool", [Tool.BOX, Tool.ELLIPSE])
@pytest.mark.parametrize("infill", [False, True])
def test_rectangle_infill_persists_for_live_drawing(no_focus_moves, infill, tool):
    from services.settings import SettingsKey, settings_manager

    settings_manager.save_setting(SettingsKey.SNAP_BOX_INFILL, not infill)
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        drawing.arm(tool)
        toolbar = drawing._toolbar
        QTest.mouseClick(toolbar, Qt.MouseButton.LeftButton,
                         pos=toolbar.button_rect("infill").center())
        assert live.resolve_snap_box_infill() is infill
        drawing.arm(Tool.PEN)
        drawing.arm(tool)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 60))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(180, 120))
        assert canvas.items()[-1].infill is infill
    finally:
        drawing.close()

    reopened = live.LiveAnnotations(owner)
    try:
        assert reopened.box_infill is infill
        assert reopened._toolbar._box_infill is infill
    finally:
        reopened.close()


@pytest.mark.parametrize("style", [RedactStyle.BLUR, RedactStyle.PIXELATE, RedactStyle.BLACKOUT])
def test_redact_style_persists_and_syncs_for_live_drawing(no_focus_moves, style):
    from services.settings import SettingsKey, settings_manager

    other = RedactStyle.BLACKOUT if style is not RedactStyle.BLACKOUT else RedactStyle.BLUR
    settings_manager.save_setting(SettingsKey.SNAP_REDACT_STYLE, other.value)
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        toolbar = drawing._toolbar
        # Disabled when another tool is armed.
        drawing.arm(Tool.PEN)
        QTest.mouseClick(toolbar, Qt.MouseButton.LeftButton,
                         pos=toolbar.button_rect("redact_style", style.value).center())
        assert drawing.redact_style is other

        drawing.arm(Tool.REDACT)
        QTest.mouseClick(toolbar, Qt.MouseButton.LeftButton,
                         pos=toolbar.button_rect("redact_style", style.value).center())
        assert live.resolve_snap_redact_style() == style.value
        assert drawing.redact_style is style
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 60))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(180, 120))
        mark = canvas.items()[-1]
        assert isinstance(mark, Redaction)
        assert mark.style is style

        # Resuming live drawing picks up changes saved from screenshots.
        drawing.set_enabled(False)
        settings_manager.save_setting(SettingsKey.SNAP_REDACT_STYLE, other.value)
        drawing.set_enabled(True)
        assert drawing.redact_style is other and drawing._toolbar._redact_style is other
    finally:
        drawing.close()


@pytest.mark.parametrize("tool", [Tool.BOX, Tool.ELLIPSE, Tool.ARROW])
def test_live_shift_drag_constrains_callouts(no_focus_moves, tool):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        assert not drawing.box_infill
        drawing.arm(tool)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 60))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.ShiftModifier, QPoint(180, 130))
        mark = canvas.items()[-1]
        assert mark.end.x() - mark.start.x() == pytest.approx(mark.end.y() - mark.start.y())
    finally:
        drawing.close()


def test_live_redactions_leave_with_their_screenshot_like_other_marks(monkeypatch, no_focus_moves):
    now = 100.0
    monkeypatch.setattr(live, "monotonic", lambda: now)
    owner = QObject()
    drawing = live.LiveAnnotations(owner)

    def redact(modifiers=Qt.KeyboardModifier.NoModifier):
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 60))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, modifiers, QPoint(180, 120))

    try:
        drawing.arm(Tool.PEN)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.keyClick(canvas, Qt.Key.Key_R)
        assert drawing.tool is Tool.REDACT
        drawn = Mock()
        drawing.drawn.connect(drawn)
        redact()
        # The screenshot gets the cover; later automatic screenshots do not.
        (_, marks), _ = drawn.call_args
        assert isinstance(marks[0], Redaction)
        assert not drawing.pinned_on(canvas.screen)
        now += live.MARK_LIFETIME_S + 1
        canvas._expire.timeout.emit()
        assert canvas.items() == ()

        # With a capture delay it leaves as the screenshot is taken.
        redact()
        drawing.set_capture_pending(True)
        now += live.MARK_LIFETIME_S + 10
        canvas._expire.timeout.emit()
        assert len(canvas.items()) == 1
        drawing.set_capture_pending(False, captured=True)
        assert canvas.items() == ()

        # Pinning one, or Keep marks, keeps it until Clear marks.
        redact(Qt.KeyboardModifier.ControlModifier)
        redaction, = drawing.pinned_on(canvas.screen)
        now += live.MARK_LIFETIME_S + 10
        canvas._expire.timeout.emit()
        assert canvas.items() == (redaction,)
        drawing.clear()
        assert not drawing.pinned_on(canvas.screen)
    finally:
        drawing.close()


def test_live_toolbar_close_is_dimmed_when_it_has_nothing_to_do(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        toolbar = drawing._toolbar
        drop = toolbar.button_rect("drop").center()
        dropped = Mock()
        toolbar.drop_clicked.connect(dropped)
        # No tool and no screenshot coming: it is shown as unavailable.
        assert toolbar._button_at(drop) is None
        QTest.mouseClick(toolbar, Qt.MouseButton.LeftButton, pos=drop)
        dropped.assert_not_called()

        drawing.arm(Tool.PEN)
        assert toolbar._button_at(drop) is not None
        QTest.mouseClick(toolbar, Qt.MouseButton.LeftButton, pos=drop)
        dropped.assert_called_once()
        assert not drawing.armed and toolbar._button_at(drop) is None

        # A delayed screenshot of a click can be cancelled with it too.
        cancelled = Mock()
        drawing.capture_cancelled.connect(cancelled)
        drawing.set_capture_countdown(2.0, 3.0)
        QTest.mouseClick(toolbar, Qt.MouseButton.LeftButton, pos=drop)
        cancelled.assert_called_once()
        drawing.set_capture_countdown(0)
        assert toolbar._button_at(drop) is None
    finally:
        drawing.close()


def test_resuming_live_drawing_reads_the_infill_choice_from_screenshots():
    from services.settings import SettingsKey, settings_manager

    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        assert not drawing.box_infill
        drawing.set_enabled(False)
        settings_manager.save_setting(SettingsKey.SNAP_BOX_INFILL, True)
        drawing.set_enabled(True)
        assert drawing.box_infill and drawing._toolbar._box_infill
    finally:
        drawing.close()


def test_auto_region_stays_click_through_until_closed_and_survives_pause(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    changes, shots = [], []
    drawing.capture_changed.connect(lambda: changes.append(True))
    drawing.drawn.connect(lambda *args: shots.append(args))
    try:
        toolbar = drawing._toolbar
        left = Qt.MouseButton.LeftButton
        QTest.mouseClick(toolbar, left, pos=toolbar.button_rect("region").center())
        assert drawing.armed and drawing.selecting_region
        screen = live.capture.screen_under_cursor()
        canvas = drawing._canvases[screen]
        QTest.mousePress(canvas, left, pos=QPoint(180, 160))
        QTest.mouseMove(canvas, QPoint(50, 80))
        QTest.mouseRelease(canvas, left, pos=QPoint(50, 80))
        assert drawing.capture_region == (screen, QRect(50, 80, 130, 80))
        assert not drawing.armed
        assert canvas.isVisible()
        assert canvas.windowFlags() & Qt.WindowType.WindowTransparentForInput
        assert drawing._region_close.isVisible()
        assert toolbar._region_active
        assert not shots

        drawing.select_region()
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        assert drawing.capture_region == (screen, QRect(50, 80, 130, 80))
        drawing.clear()  # Clearing marks keeps the capture region.
        assert canvas.isVisible()
        drawing.set_enabled(False)
        assert not canvas.isVisible() and not drawing._region_close.isVisible()
        drawing.set_enabled(True)
        assert canvas.isVisible() and drawing._region_close.isVisible()

        QTest.mouseClick(drawing._region_close, left)
        assert drawing.capture_region is None
        assert not drawing._region_close.isVisible() and not canvas.isVisible()
        assert not toolbar._region_active
        assert len(changes) == 2
        assert not shots
    finally:
        drawing.close()


def test_tiny_region_drag_does_not_replace_region(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        drawing.select_region()
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(50, 80))
        assert drawing.capture_region is None
        assert drawing.selecting_region
        assert drawing._region_close is None
    finally:
        drawing.close()


@pytest.mark.parametrize("captured", [False, True])
def test_temporary_marks_survive_countdown_then_clear_with_successful_snap(monkeypatch, no_focus_moves, captured):
    now = 100.0
    monkeypatch.setattr(live, "monotonic", lambda: now)
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        drawing.arm(Tool.PEN)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(50, 80))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(90, 110))
        drawing.set_capture_pending(True)
        now += 10
        canvas._expire.timeout.emit()
        assert len(canvas.items()) == 1
        assert not canvas._expire.isActive()
        # Holding a temporary mark must not turn it into a pinned one.
        assert not canvas.items(pinned_only=True)
        drawing.set_capture_pending(False, captured=captured)
        assert len(canvas.items()) == (0 if captured else 1)
        assert canvas._expire.isActive() is not captured
        now += live.MARK_LIFETIME_S
        canvas._expire.timeout.emit()
        assert not canvas.items()
    finally:
        drawing.close()


@pytest.mark.parametrize("keep_marks", [False, True])
def test_delayed_snap_preserves_kept_and_individually_pinned_marks(monkeypatch, no_focus_moves, keep_marks):
    monkeypatch.setattr(live, "resolve_walkthrough_keep_marks", lambda: keep_marks)
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        drawing.arm(Tool.PEN)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(50, 80))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(90, 110))
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(70, 80))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.ControlModifier, QPoint(110, 110))
        pinned = canvas.items(pinned_only=True)
        assert len(pinned) == (2 if keep_marks else 1)
        drawing.set_capture_pending(True)
        drawing.set_capture_pending(False, captured=True)
        assert canvas.items() == pinned
        assert not canvas._expire.isActive()
    finally:
        drawing.close()


def test_live_tool_stays_selected_until_switched_or_toggled_off(monkeypatch, no_focus_moves):
    now = 100.0
    monkeypatch.setattr(live, "monotonic", lambda: now)
    # Verify Qt behavior without changing the desktop foreground in this test.
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    shots = []
    drawing.drawn.connect(lambda screen, marks: shots.append((screen, marks)))
    try:
        toolbar, = drawing.windows()
        screen = live.capture.screen_under_cursor()
        area = screen.geometry()
        assert abs(toolbar.geometry().center().x() - area.center().x()) <= 1
        assert toolbar.geometry().top() == area.top() + live.EDGE_MARGIN
        assert not drawing.armed

        left = Qt.MouseButton.LeftButton
        pen = toolbar.button_rect("tool", Tool.PEN).center()
        box = toolbar.button_rect("tool", Tool.BOX).center()
        QTest.mouseClick(toolbar, left, pos=pen)
        canvas = drawing._canvases[screen]
        assert not canvas.windowFlags() & Qt.WindowType.WindowTransparentForInput
        QTest.mousePress(canvas, left, pos=QPoint(50, 80))
        QTest.mouseRelease(canvas, left, pos=QPoint(90, 110))
        assert len(shots) == 1
        assert shots[0][0] is screen
        assert isinstance(shots[0][1][0], Stroke)
        assert drawing.tool is toolbar._tool is Tool.PEN
        assert not canvas.windowFlags() & Qt.WindowType.WindowTransparentForInput

        QTest.mousePress(canvas, left, pos=QPoint(50, 80))
        QTest.mouseRelease(canvas, left,
                           Qt.KeyboardModifier.ControlModifier, QPoint(90, 110))
        assert len(shots) == 2
        assert canvas._expire.isActive()
        now += live.MARK_LIFETIME_S
        canvas._expire.timeout.emit()
        pinned = canvas.items(pinned_only=True)
        assert len(pinned) == 1
        assert canvas.items() == pinned

        QTest.mouseClick(toolbar, left, pos=box)
        assert drawing.tool is toolbar._tool is Tool.BOX
        QTest.mouseClick(toolbar, left, pos=box)
        assert drawing.tool is toolbar._tool is None
        assert canvas.windowFlags() & Qt.WindowType.WindowTransparentForInput
        assert canvas.items() == pinned

        QTest.mouseClick(toolbar, left, pos=pen)
        QTest.keyClick(canvas, Qt.Key.Key_C)
        assert not canvas.items()
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        assert not drawing.armed
        assert not canvas.isVisible()
        assert len(shots) == 2
    finally:
        drawing.close()


def test_drawn_boxes_leave_snap_and_tool_toggle_reachable(no_focus_moves):
    owner = QObject()
    panel = QWidget(None, live._FLOATING | live._NO_FOCUS)
    screen = live.capture.screen_under_cursor()
    panel.setGeometry(QRect(screen.geometry().center(), QSize(80, 40)))
    panel.show()
    drawing = live.LiveAnnotations(owner, panel, auto_mode=False)
    try:
        toolbar = drawing._toolbar
        box = toolbar.button_rect("tool", Tool.BOX).center()
        snap = toolbar.button_rect("keep").center()
        left = Qt.MouseButton.LeftButton
        QTest.mouseClick(toolbar, left, pos=box)
        canvas = drawing._canvases[screen]
        for start in (QPoint(80, 200), QPoint(150, 200)):
            QTest.mousePress(canvas, left, pos=start)
            QTest.mouseRelease(canvas, left, pos=start + QPoint(40, 40))
        assert len(canvas.items()) == 2
        canvas.raise_()

        def check_target(widget, pos):
            at = widget.mapToGlobal(pos)
            assert not canvas.mask().contains(canvas.mapFromGlobal(at))
            if QGuiApplication.platformName() == "windows":
                assert QGuiApplication.topLevelAt(at) == widget.windowHandle()

        check_target(toolbar, snap)
        check_target(toolbar, box)
        previous = canvas.mapFromGlobal(panel.geometry().center())
        panel.move(panel.pos() + QPoint(100, 0))
        check_target(panel, panel.rect().center())
        assert canvas.mask().contains(previous)
        requested = Mock()
        drawing.snap_requested.connect(requested)
        QTest.mouseClick(toolbar, left, pos=snap)
        requested.assert_called_once_with(None)
        QTest.mouseClick(toolbar, left, pos=box)
        assert not drawing.armed
        assert canvas.windowFlags() & Qt.WindowType.WindowTransparentForInput
        assert len(canvas.items()) == 2
    finally:
        drawing.close()
        panel.close()


def test_live_toolbar_keeps_new_marks_and_clears_them_without_arming(monkeypatch, no_focus_moves):
    now = 100.0
    monkeypatch.setattr(live, "monotonic", lambda: now)
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    shots = []
    drawing.drawn.connect(lambda _, marks: shots.append(marks))
    try:
        toolbar, = drawing.windows()
        keep = toolbar.button_rect("keep_marks").center()
        clear = toolbar.button_rect("clear").center()
        left = Qt.MouseButton.LeftButton
        assert not live.resolve_walkthrough_keep_marks()
        QTest.mouseClick(toolbar, left, pos=keep)
        assert live.resolve_walkthrough_keep_marks()
        assert not drawing.armed

        drawing.arm(Tool.PEN)
        screen = live.capture.screen_under_cursor()
        canvas = drawing._canvases[screen]
        QTest.mousePress(canvas, left, pos=QPoint(50, 80))
        QTest.mouseRelease(canvas, left, pos=QPoint(90, 110))
        (pinned,) = canvas.items(pinned_only=True)
        assert not canvas._expire.isActive()

        QTest.keyClick(canvas, Qt.Key.Key_K)
        assert not live.resolve_walkthrough_keep_marks()
        QTest.mousePress(canvas, left, pos=QPoint(60, 90))
        QTest.mouseRelease(canvas, left, pos=QPoint(100, 120))
        assert canvas._expire.isActive()
        assert len(canvas.items()) == 2
        now += live.MARK_LIFETIME_S
        canvas._expire.timeout.emit()
        assert canvas.items() == (pinned,)

        QTest.mouseClick(toolbar, left, pos=clear)
        assert drawing.tool is Tool.PEN
        assert canvas.isVisible()
        assert not canvas.items()
        assert not canvas._expire.isActive()
        assert len(shots) == 2
    finally:
        drawing.close()


def test_live_toolbar_tooltips_show_the_active_shortcuts(monkeypatch):
    show_tooltip = Mock()
    monkeypatch.setattr(QToolTip, "showText", show_tooltip)
    owner = QObject()
    drawing = live.LiveAnnotations(
        owner, mark_shortcuts={"keep_marks": "F8", "clear": "F9"}
    )
    try:
        toolbar, = drawing.windows()
        assert toolbar.testAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
        for button, tip in (("keep_marks", "Keep marks (F8)"), ("clear", "Clear marks (F9)")):
            pos = toolbar.button_rect(button).center()
            QApplication.sendEvent(
                toolbar, QHelpEvent(QEvent.Type.ToolTip, pos, toolbar.mapToGlobal(pos))
            )
            assert show_tooltip.call_args.args[1] == tip
    finally:
        drawing.close()


def test_live_tool_survives_focus_loss_while_capturing(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        drawing.arm(Tool.PEN)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QApplication.setActiveWindow(canvas)

        drawing.set_busy(True)
        canvas.hide()
        QApplication.setActiveWindow(None)
        drawing.check_focus()
        assert drawing.tool is Tool.PEN

        canvas.show()
        drawing.set_busy(False)
        QGuiApplication.processEvents()
        assert QApplication.activeWindow() is canvas
        assert drawing.tool is Tool.PEN
    finally:
        drawing.close()


def test_live_text_saves_on_commit(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    shots = []
    drawing.drawn.connect(lambda _, marks: shots.append(marks))
    try:
        drawing.arm(Tool.TEXT)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(90, 110))
        assert not shots
        editor = canvas.label_editor
        QTest.keyClicks(editor, "This field")
        QTest.keyClick(editor, Qt.Key.Key_Return)
        (marks,) = shots
        (label,) = marks
        assert isinstance(label, Label)
        assert label.text == "This field"
        assert drawing.tool is Tool.TEXT
    finally:
        drawing.close()
        QGuiApplication.processEvents()


def test_pinned_marks_follow_the_clicked_screen_and_are_rendered_once(monkeypatch, no_focus_moves):
    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtWidgets import QApplication, QWidget

    from ui_qt.snap import export, session, support

    monkeypatch.setattr(support, "_platform", lambda: "darwin")
    monkeypatch.setattr(session, "snap_support", lambda: (True, ""))
    panel = QWidget()
    panel.show()
    drawing = live.LiveAnnotations(panel, panel)
    snap = None
    try:
        screen = live.capture.screen_under_cursor()
        monkeypatch.setattr(live.capture, "screen_at_click", lambda _: screen)
        drawing.arm(Tool.PEN)
        canvas = drawing._canvases[screen]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(50, 80))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.ControlModifier, QPoint(90, 110))
        assert drawing.tool is Tool.PEN
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        assert not drawing.armed
        (mark,) = drawing.pinned_at((-120, 25))
        windows = (panel, *drawing.windows())
        visible = []

        def grab(target):
            assert target is screen
            visible.extend(w for w in windows if w.isVisible())
            image = QImage(screen.geometry().size() * 2, QImage.Format.Format_RGB32)
            image.fill(QColor("#194754"))
            return image

        monkeypatch.setattr(live.capture, "_grab_screen", grab)
        snap = session.start_snap(take=session.SCREEN, click_at=(-120, 25), keep_out=windows)
        kept = []
        snap.kept.connect(kept.append)
        QTest.qWait(100)
        QApplication.processEvents()
        (raw,) = kept
        assert not visible
        assert raw.devicePixelRatio() == 2
        assert all(w.isVisible() for w in windows)
        result = export.render(raw, export.logical_rect(raw), (mark,))
        assert result.pixelColor(140, 190) != raw.pixelColor(140, 190)
        assert result.devicePixelRatio() == 2
    finally:
        if snap is not None and snap.active:
            snap.drop()
        drawing.close()
        panel.close()


def test_mac_live_toolbar_explains_command_to_pin(monkeypatch):
    from types import SimpleNamespace

    from ui_qt.snap import toolbar

    monkeypatch.setattr(toolbar, "sys", SimpleNamespace(platform="darwin"))
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        tooltips = [button.tip for button in drawing._toolbar._buttons if button.kind == "tool"]
        assert tooltips and all("Hold Cmd to pin" in tip for tip in tooltips)
    finally:
        drawing.close()


def test_delay_chip_cancel_keeps_the_tool_and_label_escape_cancels_the_shot(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        cancelled = Mock()
        drawing.capture_cancelled.connect(cancelled)
        drawing.arm(Tool.PEN)
        drawing._toolbar.capture_delay.cancelled.emit()
        cancelled.assert_called_once()
        assert drawing.tool is Tool.PEN

        drawing.arm(Tool.TEXT)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 60))
        canvas.label_editor.cancelled.emit()
        assert cancelled.call_count == 2
        assert not drawing.armed
    finally:
        drawing.close()


def test_a_captured_delayed_shot_clears_only_its_own_monitors_marks(no_focus_moves):
    owner = QObject()
    drawing = live.LiveAnnotations(owner)
    try:
        drawing.arm(Tool.PEN)
        canvas = drawing._canvases[live.capture.screen_under_cursor()]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(80, 60))
        QTest.mouseMove(canvas, QPoint(120, 90))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(180, 120))
        drawing.set_capture_pending(True)
        # The screenshot was of another monitor: this one's marks were not in it.
        drawing.set_capture_pending(False, captured=True, screen=object())
        assert len(canvas.items()) == 1
        drawing.set_capture_pending(True)
        drawing.set_capture_pending(False, captured=True, screen=canvas.screen)
        assert canvas.items() == ()
    finally:
        drawing.close()


def test_manual_live_drawing_waits_for_blue_check_or_enter_and_supports_undo_redo(
    monkeypatch, no_focus_moves
):
    now = 100.0
    monkeypatch.setattr(live, "monotonic", lambda: now)
    owner = QObject()
    drawing = live.LiveAnnotations(owner, auto_mode=False, snap_shortcut="Ctrl+Alt+S")
    drawn, snapped = [], []
    drawing.drawn.connect(lambda *args: drawn.append(args))
    drawing.snap_requested.connect(snapped.append)
    try:
        toolbar = drawing._toolbar
        assert toolbar.capture_delay is None
        assert not toolbar.button_rect("keep").isNull()
        assert not toolbar.button_rect("region").isNull()
        left = Qt.MouseButton.LeftButton

        # Drawing marks does not auto-capture and marks stay until snapped or cleared.
        QTest.mouseClick(toolbar, left, pos=toolbar.button_rect("tool", Tool.PEN).center())
        screen = live.capture.screen_under_cursor()
        canvas = drawing._canvases[screen]
        QTest.mousePress(canvas, left, pos=QPoint(40, 50))
        QTest.mouseRelease(canvas, left, pos=QPoint(100, 90))
        QTest.mousePress(canvas, left, pos=QPoint(120, 60))
        QTest.mouseRelease(canvas, left, Qt.KeyboardModifier.ControlModifier, QPoint(180, 110))
        assert not drawn and not snapped
        assert len(canvas.items()) == 2
        assert not canvas._expire.isActive()
        now += live.MARK_LIFETIME_S + 30
        canvas._expire_marks()
        assert len(canvas.items()) == 2

        # Undo and redo work via toolbar buttons and keyboard shortcuts.
        QTest.mouseClick(toolbar, left, pos=toolbar.button_rect("undo").center())
        assert len(canvas.items()) == 1
        QTest.mouseClick(toolbar, left, pos=toolbar.button_rect("redo").center())
        assert len(canvas.items()) == 2
        QTest.keyClick(canvas, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert len(canvas.items()) == 1
        QTest.keyClick(
            canvas,
            Qt.Key.Key_Z,
            Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier,
        )
        assert len(canvas.items()) == 2

        # Clicking the blue check commits any active text label and requests a snap.
        drawing.arm(Tool.TEXT)
        QTest.mouseClick(canvas, left, pos=QPoint(90, 140))
        QTest.keyClicks(canvas.label_editor, "Click here")
        QTest.mouseClick(toolbar, left, pos=toolbar.button_rect("keep").center())
        assert canvas.label_editor is None
        assert len(canvas.items()) == 3
        assert snapped == [None]

        # Enter while drawing requests a snap on that canvas's screen.
        QTest.keyClick(canvas, Qt.Key.Key_Return)
        assert snapped == [None, screen]

        # Completing the capture clears temporary marks while preserving Ctrl-pinned marks.
        drawing.set_capture_pending(True)
        drawing.set_capture_pending(False, captured=True, screen=screen)
        assert len(canvas.items()) == 1
        assert canvas.items() == canvas.items(pinned_only=True)
    finally:
        drawing.close()


def test_window_picker_highlights_and_locks_clicked_window_until_closed(
    monkeypatch, no_focus_moves
):
    window_rect = QRect(120, 80, 320, 200)
    monkeypatch.setattr(live.pointed, "supported", lambda: True)
    monkeypatch.setattr(live.pointed, "window_targets", lambda screen, ours=(): (window_rect,))
    owner = QObject()
    drawing = live.LiveAnnotations(owner, auto_mode=False)
    try:
        toolbar = drawing._toolbar
        left = Qt.MouseButton.LeftButton
        assert not toolbar.button_rect("window").isNull()

        QTest.mouseClick(toolbar, left, pos=toolbar.button_rect("window").center())
        assert drawing.armed and drawing.selecting_window
        assert toolbar._window_active and not toolbar._region_active

        screen = live.capture.screen_under_cursor()
        canvas = drawing._canvases[screen]
        QTest.mouseMove(canvas, QPoint(200, 150))
        assert canvas._window_hover == window_rect.intersected(canvas.rect())

        QTest.mousePress(canvas, left, pos=QPoint(200, 150))
        QTest.mouseRelease(canvas, left, pos=QPoint(200, 150))
        assert drawing.capture_region == (screen, window_rect.intersected(canvas.rect()))
        assert not drawing.armed and not drawing.selecting_window
        assert toolbar._window_active and not toolbar._region_active
        assert drawing._region_close.isVisible()

        QTest.mouseClick(drawing._region_close, left)
        assert drawing.capture_region is None
        assert not toolbar._window_active
        assert not drawing._region_close.isVisible()
    finally:
        drawing.close()


def test_manual_toolbar_snap_targets_the_monitor_drawn_on(monkeypatch, no_focus_moves):
    from types import SimpleNamespace

    from ui_qt.snap.annotations import Step

    primary = live.capture.screen_under_cursor()
    secondary = object()
    monkeypatch.setattr(live.QGuiApplication, "screens", staticmethod(lambda: [primary, secondary]))
    monkeypatch.setattr(live.capture, "screen_under_cursor", lambda: primary)
    owner = QObject()
    drawing = live.LiveAnnotations(owner, auto_mode=False)
    try:
        # With no marks, toolbar snap defaults to the pointer's screen.
        assert drawing.target_screen() is primary

        # Simulate a mark drawn on the secondary monitor.
        mark = Step(live.QPointF(30, 40), 1, live.QColor("blue"))
        fake_canvas = SimpleNamespace(
            screen=secondary,
            _marks=[(mark, float("inf"))],
            items=lambda *, pinned_only=False: (mark,) if not pinned_only else (),
        )
        drawing._canvases[secondary] = fake_canvas
        drawing._last_drawn_screen = secondary

        # Clicking the toolbar camera on primary still captures secondary where the mark is.
        assert drawing.target_screen() is secondary
        # Hotkey while pointing at primary also catches unpinned marks on secondary.
        assert drawing.target_screen(from_hotkey=True) is secondary
        # Once cleared, it returns to the pointer's screen.
        drawing._canvases.pop(secondary)
        drawing._last_drawn_screen = None
        assert drawing.target_screen() is primary
    finally:
        drawing.close()


@pytest.mark.parametrize("style", [RedactStyle.BLUR, RedactStyle.PIXELATE])
def test_live_blur_and_pixelate_capture_backdrop_and_cover_screen(
    monkeypatch, no_focus_moves, style
):
    from PyQt6.QtGui import QColor, QImage, QPainter

    from ui_qt.snap.annotations import REDACTION_COLOR

    screen = live.capture.screen_under_cursor()
    size = screen.geometry().size()
    desktop = QImage(size, QImage.Format.Format_RGB32)
    desktop.fill(QColor("#FFFFFF"))
    painter = QPainter(desktop)
    for x in range(0, size.width(), 4):
        painter.fillRect(x, 0, 2, size.height(), QColor("#000000"))
    painter.end()

    monkeypatch.setattr(live.capture, "_grab_screen", lambda s: desktop.copy())
    owner = QObject()
    drawing = live.LiveAnnotations(owner, auto_mode=False)
    try:
        drawing.arm(Tool.REDACT)
        drawing.set_redact_style(style)
        canvas = drawing._canvases[screen]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(40, 40))
        QTest.mouseMove(canvas, pos=QPoint(160, 110))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(160, 110))

        assert canvas._backdrop is not None
        # Paint onto a transparent buffer just like the live translucent canvas.
        surface = QImage(200, 150, QImage.Format.Format_ARGB32_Premultiplied)
        surface.fill(Qt.GlobalColor.transparent)
        p = QPainter(surface)
        for mark in canvas.items():
            live.paint_annotation(mark, p, canvas._backdrop)
        p.end()

        mid = surface.pixelColor(100, 75)
        assert mid.alpha() == 255
        assert 30 < mid.red() < 225
        assert mid != QColor(REDACTION_COLOR)
        assert surface.pixelColor(10, 10).alpha() == 0

        # Disarming keeps the backdrop while the redaction remains visible,
        # and clearing releases it.
        drawing.disarm()
        assert canvas._backdrop is not None
        drawing.clear()
        assert canvas._backdrop is None
    finally:
        drawing.close()


@pytest.mark.parametrize("style", [RedactStyle.BLUR, RedactStyle.PIXELATE])
def test_live_blur_and_pixelate_stay_opaque_when_backdrop_unavailable(
    monkeypatch, no_focus_moves, style
):
    from PyQt6.QtGui import QImage, QPainter

    screen = live.capture.screen_under_cursor()
    monkeypatch.setattr(live.capture, "_grab_screen", lambda s: None)
    owner = QObject()
    drawing = live.LiveAnnotations(owner, auto_mode=False)
    try:
        drawing.arm(Tool.REDACT)
        drawing.set_redact_style(style)
        canvas = drawing._canvases[screen]
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(40, 40))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(160, 110))

        assert canvas._backdrop is None
        surface = QImage(200, 150, QImage.Format.Format_ARGB32_Premultiplied)
        surface.fill(Qt.GlobalColor.transparent)
        p = QPainter(surface)
        for mark in canvas.items():
            live.paint_annotation(mark, p, canvas._backdrop)
        p.end()

        assert surface.pixelColor(100, 75).alpha() == 255
        assert surface.pixelColor(10, 10).alpha() == 0
    finally:
        drawing.close()
