"""Snap's annotation model: undo and redo, step numbers, drafts and shapes."""

import pytest
from PyQt6.QtCore import QPointF, QRect, QRectF, Qt
from PyQt6.QtGui import QColor, QImage, QPainter

from ui_qt.snap.annotations import (
    HIGHLIGHTER_WIDTH,
    PEN_WIDTH,
    SWATCHES,
    AnnotationStack,
    Arrow,
    Box,
    Ellipse,
    Label,
    Redaction,
    RedactStyle,
    Step,
    Stroke,
    Tool,
    arrow_shapes,
    extend_draft,
    ink_for,
    new_draft,
)

CORAL = QColor(SWATCHES[0].color)


def _arrow(x1, y1, x2, y2):
    return Arrow(QPointF(x1, y1), QPointF(x2, y2), CORAL)


class TestStack:
    def test_undo_and_redo_walk_back_and_forth(self):
        stack = AnnotationStack()
        first, second = _arrow(0, 0, 50, 0), _arrow(0, 10, 50, 10)
        stack.add(first)
        stack.add(second)

        assert stack.undo() is second
        assert stack.items == (first,)
        assert stack.can_undo and stack.can_redo
        assert stack.redo() is second
        assert stack.items == (first, second)
        assert not stack.can_redo

    def test_a_new_mark_after_undo_forgets_the_redo(self):
        stack = AnnotationStack()
        stack.add(_arrow(0, 0, 50, 0))
        stack.undo()
        stack.add(_arrow(0, 10, 50, 10))

        assert not stack.can_redo
        assert stack.redo() is None
        assert len(stack) == 1

    def test_undo_and_redo_with_nothing_to_do_return_none(self):
        stack = AnnotationStack()

        assert stack.undo() is None
        assert stack.redo() is None
        assert not stack.can_undo and not stack.can_redo

    def test_steps_count_up_and_undo_gives_the_number_back(self):
        stack = AnnotationStack()
        assert stack.next_step_number() == 1
        stack.add(Step(QPointF(10, 10), stack.next_step_number(), CORAL))
        stack.add(_arrow(0, 0, 50, 0))
        stack.add(Step(QPointF(30, 10), stack.next_step_number(), CORAL))

        assert [item.number for item in stack.items if isinstance(item, Step)] == [1, 2]
        assert stack.next_step_number() == 3
        stack.undo()
        assert stack.next_step_number() == 2
        stack.redo()
        assert stack.next_step_number() == 3


class TestDrafts:
    @pytest.mark.parametrize("tool", [Tool.BOX, Tool.ELLIPSE])
    @pytest.mark.parametrize("infill", [False, True])
    def test_infill_controls_interior_without_changing_outline(self, tool, infill):
        box = new_draft(tool, QPointF(20, 20), CORAL, box_infill=infill)
        box.extend(QPointF(100, 80))
        image = QImage(120, 100, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        box.paint(painter)
        painter.end()

        assert box.infill is infill
        assert (image.pixelColor(60, 50).alpha() > 0) is infill
        assert image.pixelColor(60, 20).alpha() > 0

    @pytest.mark.parametrize("tool", [Tool.BOX, Tool.ELLIPSE])
    def test_shapes_have_no_infill_by_default(self, tool):
        assert not new_draft(tool, QPointF(20, 20), CORAL).infill

    def test_redactions_start_as_a_drag_and_ignore_colour_and_infill(self):
        cover = new_draft(Tool.REDACT, QPointF(10, 20), CORAL, box_infill=False)
        assert isinstance(cover, Redaction)
        assert cover.style is RedactStyle.BLACKOUT
        assert not cover.meaningful()
        cover.extend(QPointF(50, 40))
        assert cover.meaningful()
        assert cover.rect() == QRectF(10, 20, 40, 20)

    @pytest.mark.parametrize("style", list(RedactStyle))
    def test_redactions_record_chosen_style(self, style):
        cover = new_draft(Tool.REDACT, QPointF(10, 20), CORAL, redact_style=style)
        assert isinstance(cover, Redaction)
        assert cover.style is style

    @pytest.mark.parametrize(
        ("tool", "kind"),
        [
            (Tool.ARROW, Arrow),
            (Tool.BOX, Box),
            (Tool.ELLIPSE, Ellipse),
            (Tool.PEN, Stroke),
            (Tool.HIGHLIGHTER, Stroke),
        ],
    )
    def test_drag_tools_start_a_draft_at_the_press(self, tool, kind):
        draft = new_draft(tool, QPointF(4, 5), CORAL)

        assert isinstance(draft, kind)
        assert draft.color == CORAL

    @pytest.mark.parametrize("tool", [Tool.TEXT, Tool.STEP])
    def test_click_tools_have_no_draft(self, tool):
        assert new_draft(tool, QPointF(4, 5), CORAL) is None

    def test_short_drags_are_clicks_but_a_pen_dot_counts(self):
        arrow = new_draft(Tool.ARROW, QPointF(0, 0), CORAL)
        arrow.extend(QPointF(3, 2))
        box = new_draft(Tool.BOX, QPointF(0, 0), CORAL)
        box.extend(QPointF(40, 2))
        dot = new_draft(Tool.PEN, QPointF(0, 0), CORAL)

        assert not arrow.meaningful()
        assert not box.meaningful()
        assert dot.meaningful()
        arrow.extend(QPointF(30, 0))
        box.extend(QPointF(40, 30))
        assert arrow.meaningful() and box.meaningful()

    def test_the_highlighter_is_a_wide_stroke(self):
        pen = new_draft(Tool.PEN, QPointF(0, 0), CORAL)
        marker = new_draft(Tool.HIGHLIGHTER, QPointF(0, 0), CORAL)

        assert (pen.width, marker.width) == (PEN_WIDTH, HIGHLIGHTER_WIDTH)
        assert marker.highlighter and not pen.highlighter

    def test_pen_skips_sub_pixel_jitter(self):
        stroke = new_draft(Tool.PEN, QPointF(0, 0), CORAL)
        stroke.extend(QPointF(0.5, 0.5))
        stroke.extend(QPointF(10, 0))

        assert stroke.points == [QPointF(0, 0), QPointF(10, 0)]

    def test_drafts_copy_the_colour(self):
        color = QColor(CORAL)
        draft = new_draft(Tool.BOX, QPointF(0, 0), color)
        color.setRed(0)

        assert draft.color == CORAL

    def test_an_empty_label_is_not_a_mark(self):
        assert not Label(QPointF(0, 0), "   ", CORAL).meaningful()
        assert Label(QPointF(0, 0), "Click here", CORAL).meaningful()


@pytest.mark.parametrize("tool", [Tool.BOX, Tool.ELLIPSE])
@pytest.mark.parametrize("end", [(160, 125), (40, 125), (160, 75), (40, 75)])
def test_shift_drag_makes_squares_and_circles_in_every_direction(tool, end):
    draft = new_draft(tool, QPointF(100, 100), CORAL)
    point = QPointF(*end)
    extend_draft(draft, point, constrained=True)
    assert draft.rect().width() == draft.rect().height() == 60
    # Releasing Shift restores a free-form rectangle or oval on the next move.
    extend_draft(draft, point)
    assert draft.rect().width() == 60 and draft.rect().height() == 25


@pytest.mark.parametrize("tool", [Tool.BOX, Tool.ELLIPSE, Tool.ARROW])
def test_constrained_shapes_fit_inside_the_capture_bounds(tool):
    bounds = QRectF(0, 0, 120, 120)
    draft = new_draft(tool, QPointF(110, 100), CORAL)
    extend_draft(draft, QPointF(160, 150), constrained=True, bounds=bounds)
    assert bounds.contains(draft.end)
    assert draft.end.x() - draft.start.x() == pytest.approx(draft.end.y() - draft.start.y())


@pytest.mark.parametrize(
    ("end", "axis"), [((150, 110), "horizontal"), ((110, 150), "vertical"), ((150, 140), "diagonal")],
)
def test_shift_arrows_align_to_45_degree_bearings(end, axis):
    draft = new_draft(Tool.ARROW, QPointF(100, 100), CORAL)
    extend_draft(draft, QPointF(*end), constrained=True)
    dx, dy = draft.end.x() - 100, draft.end.y() - 100
    if axis == "horizontal":
        assert dy == pytest.approx(0)
    elif axis == "vertical":
        assert dx == pytest.approx(0)
    else:
        assert dx == pytest.approx(dy)


class TestArrowShape:
    def test_the_head_points_at_the_end(self):
        _, head = arrow_shapes(QPointF(0, 100), QPointF(200, 100), 4.0)

        assert head[0] == QPointF(200, 100)

    @pytest.mark.parametrize(
        ("start", "end"),
        [((0, 100), (200, 100)), ((200, 100), (0, 100))],
        ids=["rightward", "leftward"],
    )
    def test_horizontal_arrows_bow_upward_either_way(self, start, end):
        shaft, _ = arrow_shapes(QPointF(*start), QPointF(*end), 4.0)

        assert shaft.boundingRect().top() < 100 - 5
        assert shaft.boundingRect().bottom() <= 100 + 0.01

    @pytest.mark.parametrize(
        ("start", "end"),
        [((100, 0), (100, 200)), ((100, 200), (100, 0))],
        ids=["down", "up"],
    )
    def test_vertical_arrows_bow_left(self, start, end):
        shaft, _ = arrow_shapes(QPointF(*start), QPointF(*end), 4.0)

        assert shaft.boundingRect().left() < 100 - 5

    def test_the_shaft_ends_inside_the_head(self):
        shaft, head = arrow_shapes(QPointF(0, 100), QPointF(200, 100), 4.0)

        assert head.containsPoint(shaft.currentPosition(), Qt.FillRule.OddEvenFill)
        assert shaft.currentPosition().x() < 200

    def test_a_zero_length_arrow_has_no_head(self):
        _, head = arrow_shapes(QPointF(5, 5), QPointF(5, 5), 4.0)

        assert head.isEmpty()


def test_badge_ink_is_white_on_dark_fills_and_dark_on_amber():
    inks = [ink_for(QColor(swatch.color)).lightness() for swatch in SWATCHES]
    names = [swatch.name for swatch in SWATCHES]

    assert dict(zip(names, (ink > 128 for ink in inks), strict=True)) == {
        "Coral": True,
        "Amber": False,
        "Blue": True,
        "Green": True,
    }


def _painted_rect(image: QImage) -> QRect:
    """The box around every pixel with any alpha, on a premultiplied ARGB image."""
    data = image.constBits().asstring(image.sizeInBytes())
    stride = image.bytesPerLine()
    rows = [
        y
        for y in range(image.height())
        if any(data[y * stride + 3 : (y + 1) * stride : 4])
    ]
    columns = [
        x
        for x in range(image.width())
        if any(data[x * 4 + 3 + y * stride] for y in rows)
    ]
    return QRect(
        min(columns),
        min(rows),
        max(columns) - min(columns) + 1,
        max(rows) - min(rows) + 1,
    )


@pytest.mark.parametrize(
    "item",
    [
        Arrow(QPointF(40, 120), QPointF(200, 60), CORAL),
        Arrow(QPointF(200, 60), QPointF(40, 140), CORAL),
        Box(QPointF(30, 30), QPointF(120, 90), CORAL),
        Box(QPointF(30, 30), QPointF(120, 90), CORAL, infill=True),
        Ellipse(QPointF(30, 30), QPointF(120, 90), CORAL, infill=True),
        Redaction(QPointF(30, 30), QPointF(120, 90)),
        Redaction(QPointF(30, 30), QPointF(120, 90), style=RedactStyle.BLUR),
        Redaction(QPointF(30, 30), QPointF(120, 90), style=RedactStyle.PIXELATE),
        Stroke(
            [QPointF(30, 100), QPointF(60, 40), QPointF(90, 120), QPointF(140, 50)],
            CORAL,
        ),
        Stroke([QPointF(30, 100), QPointF(160, 104)], CORAL, highlighter=True),
        Step(QPointF(100, 100), 7, CORAL),
        Label(QPointF(20, 20), "Click here first", CORAL),
    ],
    ids=[
        "arrow",
        "arrow-back",
        "box",
        "box-filled",
        "ellipse",
        "redact-blackout",
        "redact-blur",
        "redact-pixelate",
        "pen",
        "highlighter",
        "step",
        "label",
    ],
)
def test_marks_paint_inside_their_bounds(item):
    # The overlay repaints only bounds() while drawing; ink outside it smears.
    image = QImage(260, 200, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    item.paint(painter)
    painter.end()

    assert item.bounds().adjusted(-1, -1, 1, 1).contains(QRectF(_painted_rect(image)))


@pytest.mark.parametrize("style", [RedactStyle.BLACKOUT, RedactStyle.BLUR, RedactStyle.PIXELATE])
def test_redaction_fallback_preview_is_fully_opaque(style):
    # Even when no screen backdrop is available, redactions must completely
    # obscure what sits behind them rather than letting text show through.
    item = Redaction(QPointF(30, 30), QPointF(120, 90), style=style)
    image = QImage(160, 120, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    item.paint(painter)
    painter.end()

    rect = item.rect().toAlignedRect()
    for x in range(rect.left(), rect.right() + 1, 3):
        for y in range(rect.top(), rect.bottom() + 1, 3):
            assert image.pixelColor(x, y).alpha() == 255
    assert image.pixelColor(5, 5).alpha() == 0
