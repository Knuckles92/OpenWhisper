"""The walkthrough storyboard: reorder, write-up editing, and the Walkthrough tab showing the newest."""
from unittest.mock import Mock, patch

import pytest
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication, QLabel

from services.walkthrough import library
from tests.test_walkthrough_library import capture as capture_fixture
from tests.test_walkthrough_library import noted_capture
from ui_qt.widgets.walkthrough_review import WalkthroughReview

capture = capture_fixture

WRITE_UP = (
    "# Two slow spots\n\n"
    "1. Billing stalls.\n\n"
    "   ![Billing](shot-1.png)\n\n"
    "2. Invoices hang.\n\n"
    "![Invoices](shot-2.png)\n\n"
    "Both happen after sign-in."
)


def _written(capture):
    (capture.folder / "write-up.md").write_text(WRITE_UP, encoding="utf-8")
    (capture.folder / "write-up.pdf").write_bytes(b"%PDF-1.4 old")


def _wait(review):
    for _ in range(500):
        if not review._busy:
            assert not review.notice.text().startswith("Couldn't finish:"), review.notice.text()
            return
        QTest.qWait(10)
    pytest.fail("Review worker did not finish")


# ---- the library ----

def test_saving_in_a_new_order_moves_each_screenshot_with_its_words(capture):
    library.save_review(capture.folder, ["second", "first", "last"], [True] * 3, [1, 0, 2])
    saved = library.load_document(capture.folder)
    assert [s.text for s in saved.sections] == ["second", "first", "last"]
    assert [s.shot.name if s.shot else None for s in saved.sections] == [
        "shot-2.png", "shot-1.png", None]
    assert library.load_result(capture.folder).history_text == (
        "second\n\n[Screenshot 1]\n\nfirst\n\n[Screenshot 2]\n\nlast")


def test_an_order_that_is_not_every_section_once_is_refused(capture):
    with pytest.raises(ValueError):
        library.save_review(capture.folder, ["a", "b", "c"], [True] * 3, [0, 0, 2])


def test_a_write_up_cuts_at_its_screenshots_and_joins_back_unchanged():
    parts = library.write_up_parts(WRITE_UP)
    assert parts == [
        ("# Two slow spots\n\n1. Billing stalls.", "   ![Billing](shot-1.png)"),
        ("2. Invoices hang.", "![Invoices](shot-2.png)"),
        ("Both happen after sign-in.", ""),
    ]
    assert library.join_write_up(parts) == WRITE_UP


def test_a_write_up_line_names_a_shot_only_when_it_is_this_walkthroughs(capture):
    assert library.write_up_shot(capture.folder, "  ![x](shot-2.png)") == capture.folder / "shot-2.png"
    assert library.write_up_shot(capture.folder, "![x](elsewhere.png)") is None
    assert library.write_up_shot(capture.folder, "![x](shot-9.png)") is None


def test_saving_an_edited_write_up_rebuilds_its_documents(capture):
    _written(capture)
    result = library.save_write_up(capture.folder, "# Fixed\n\nNew words.\n\n![Billing](shot-1.png)")
    assert result.written_up
    assert (capture.folder / "write-up.md").read_text(encoding="utf-8").startswith("# Fixed")
    assert (capture.folder / "write-up.pdf").read_bytes().startswith(b"%PDF")
    assert (capture.folder / "write-up.docx").is_file()
    assert "New words." in library.load_result(capture.folder).clipboard_text


# ---- the storyboard ----

def _wait_previews(widget):
    for _ in range(500):
        if all(
            row.preview is not None
            for row in widget.rows
            if row.image_path is not None and row.image_path.is_file()
        ):
            return
        QTest.qWait(10)
    pytest.fail("Walkthrough preview decoder did not finish")


@pytest.fixture
def review(capture):
    widget = WalkthroughReview(copy_files=Mock(return_value=True))
    widget.changed.connect(widget.show_folder)
    widget.show_folder(capture.folder)
    _wait_previews(widget)
    yield widget
    widget._dirty = False
    widget.close()


def test_rows_show_each_screenshot_beside_its_words(review):
    assert [row.editor.toPlainText() for row in review.rows] == ["first", "second", "last"]
    assert [row.check.isChecked() for row in review.rows] == [True, True, False]
    assert not review.version_bar.isVisible()
    assert not review.kind.isVisibleTo(review)
    assert not review.notice_row.isVisibleTo(review)


def test_held_notes_show_on_their_rows_and_stay_through_a_save(tmp_path):
    folder = noted_capture(tmp_path)
    widget = WalkthroughReview(copy_files=Mock(return_value=True))
    widget.changed.connect(widget.show_folder)
    widget.show_folder(folder)
    shown = [[label.text().split("\n")[1] for label in row.findChildren(QLabel, "wlNote")]
             for row in widget.rows]
    assert shown == [[], ["make it purple"], ["sign off warmly"]]
    widget.rows[0].editor.setPlainText("first, fixed")
    widget.save_button.click()
    _wait(widget)
    assert [s.notes for s in library.load_document(folder).sections] == [
        (), ("make it purple",), ("sign off warmly",)]
    widget.close()


def test_moving_a_row_renumbers_it_and_saving_keeps_the_new_order(review, capture):
    review._move(1, 0)
    assert review._dirty
    assert [row.step.text() for row in review.rows] == ["1", "2", "3"]
    assert review.rows[0].editor.accessibleName() == "Section 1 transcript"
    review.save_button.click()
    _wait(review)
    assert [s.text for s in library.load_document(capture.folder).sections] == [
        "second", "first", "last"]


def test_alt_arrows_in_the_words_move_their_row(review):
    last = review.rows[2]
    QTest.keyClick(last.editor, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    assert review.rows.index(last) == 1
    QTest.keyClick(review.rows[0].editor, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
    assert review.rows.index(last) == 1


def test_a_write_up_opens_on_itself_and_can_switch_to_the_words_as_spoken(review, capture):
    _written(capture)
    review.show_folder(capture.folder)
    assert review.version_bar.isVisibleTo(review)
    assert [row.editor.toPlainText() for row in review.rows][1] == "2. Invoices hang."
    assert review.rows[0].line == "   ![Billing](shot-1.png)"
    assert not review.rows[0].check.isVisibleTo(review)
    assert review._result_pdf().name == "write-up.pdf"
    review._on_version_chosen(1)
    assert [row.editor.toPlainText() for row in review.rows] == ["first", "second", "last"]
    assert review._result_pdf().name == "walkthrough.pdf"


def test_the_version_switch_sits_inside_the_header_below_the_title(review, capture):
    _written(capture)
    review.resize(900, 600)
    review.show()
    review.show_folder(capture.folder)
    QTest.qWait(20)
    bar = review.version_bar.geometry()
    assert bar.width() > 0
    assert review.version_bar.mapTo(review, bar.topRight()).x() < review.width()
    assert review.header_row.geometry().bottom() < review.version_row.geometry().top()


def test_saving_edited_write_up_rows_rebuilds_the_write_up_in_their_order(review, capture):
    _written(capture)
    review.show_folder(capture.folder)
    review._move(1, 0)
    review.rows[0].editor.setPlainText("2. Invoices hang for four seconds.")
    review.save_button.click()
    _wait(review)
    text = (capture.folder / "write-up.md").read_text(encoding="utf-8")
    assert text.index("Invoices hang for four seconds") < text.index("Billing stalls")
    assert text.index("shot-2.png") < text.index("shot-1.png")


def test_editing_the_words_as_spoken_offers_to_redo_the_write_up(review, capture, monkeypatch):
    _written(capture)
    review.show_folder(capture.folder, spoken=True)
    review.rows[0].editor.setPlainText("first, fixed")
    assert review.save_redo_button.isVisibleTo(review)
    assert review.save_button.text() == "Save changes"
    redone = Mock(side_effect=lambda folder, cancel_event: library.load_result(folder))
    monkeypatch.setattr(library, "retry_write_up", redone)
    review.save_redo_button.click()
    _wait(review)
    redone.assert_called_once()
    assert library.load_document(capture.folder).sections[0].text == "first, fixed"


def test_saving_the_words_as_spoken_keeps_the_write_up_and_stays_on_them(review, capture):
    _written(capture)
    review.show_folder(capture.folder, spoken=True)
    review.rows[0].editor.setPlainText("first, fixed")
    review.save_button.click()
    _wait(review)
    assert review._spoken and review.version_bar.isVisibleTo(review)
    assert review.version_bar.isEnabled()
    assert review.rows[0].editor.toPlainText() == "first, fixed"
    assert (capture.folder / "write-up.md").read_text(encoding="utf-8") == WRITE_UP
    review._on_version_chosen(0)
    assert review.rows[1].editor.toPlainText() == "2. Invoices hang."


def _agent_says(text):
    from types import SimpleNamespace

    from services.walkthrough import write_up

    def write(folder, *, instructions=None, cancel_event=None):
        return write_up.write_up(
            library.load_result(folder, spoken=True), [],
            run=lambda *args, **kwargs: SimpleNamespace(
                canceled=False, ok=True, error="", text=text))
    return write


def test_writing_it_up_from_the_menu_leaves_the_version_switch_working(
        review, capture, monkeypatch):
    # It finished as spoken, then More → Write up with AI.
    monkeypatch.setattr(library, "retry_write_up", _agent_says("# Written\n\nWords."))
    review.retry_button.trigger()
    _wait(review)
    assert review.version_bar.isVisibleTo(review)
    assert not review._spoken
    for widget in (review.version_bar, review.close_button, review.retry_button,
                   review.copy_button, review.copy_caret, review.save_redo_button):
        assert widget.isEnabled(), widget
    review._on_version_chosen(1)
    assert [row.editor.toPlainText() for row in review.rows] == ["first", "second", "last"]
    review._on_version_chosen(0)
    assert review.rows[0].editor.toPlainText() == "# Written\n\nWords."


def test_writing_it_up_again_keeps_the_one_before_under_a_version_picker(
        review, capture, monkeypatch):
    monkeypatch.setattr(library, "retry_write_up", _agent_says("# First"))
    review.retry_button.trigger()
    _wait(review)
    assert not review.version_picker.isVisibleTo(review)
    monkeypatch.setattr(library, "retry_write_up", _agent_says("# Second"))
    review.retry_button.trigger()
    _wait(review)
    assert review.version_picker.isVisibleTo(review)
    assert review.version_picker.isEnabled()
    assert review.version_picker.text().startswith("Version 2 of 2")
    actions = review.version_menu.actions()
    assert [a.text().split(" ·")[0] for a in actions] == ["Version 2", "Version 1"]
    assert actions[0].isChecked() and actions[0].text().endswith("(latest)")
    assert review.rows[0].editor.toPlainText() == "# Second"
    actions[1].trigger()
    assert review.rows[0].editor.toPlainText() == "# First"
    assert review._result_pdf().name == "write-up-1.pdf"
    assert review.version_picker.text().startswith("Version 1 of 2")
    review.copy_pdf_action.trigger()
    args, _kwargs = review._copy_files.call_args
    assert args == ([capture.folder / "write-up-1.pdf"],)
    # Saving an earlier one keeps it in place, and keeps it showing.
    review.rows[0].editor.setPlainText("# First, fixed")
    review.save_button.click()
    _wait(review)
    assert review._version == 1
    assert review.rows[0].editor.toPlainText() == "# First, fixed"
    assert (capture.folder / "write-up.md").read_text(encoding="utf-8").startswith("# Second")
    # The words as spoken have no versions.
    review._on_version_chosen(1)
    assert not review.version_picker.isVisibleTo(review)


def test_copying_waits_for_saved_edits_and_copies_the_version_shown(review, capture):
    review.rows[0].editor.setPlainText("corrected")
    review.copy_pdf_action.trigger()
    _wait(review)
    assert "corrected" in library.load_result(capture.folder).clipboard_text
    args, _kwargs = review._copy_files.call_args
    assert args == ([capture.folder / "walkthrough.pdf"],)
    assert review.notice_row.isVisibleTo(review)


def test_split_copy_button_follows_default_copy_format(review, capture):
    from services.settings import WalkthroughCopyFormat

    review.set_default_copy_format(WalkthroughCopyFormat.AGENT_TASK)
    assert review.copy_button.text() == "Copy for agent"
    review.copy_button.click()
    args, kwargs = review._copy_files.call_args
    assert args == ([],)
    assert "carry out the tasks and changes" in kwargs["text"]
    assert review.notice_row.isVisibleTo(review)

    review.set_default_copy_format(WalkthroughCopyFormat.PDF)
    assert review.copy_button.text() == "Copy PDF"
    review.copy_button.click()
    args, kwargs = review._copy_files.call_args
    assert args == ([capture.folder / "walkthrough.pdf"],)
    assert kwargs == {"text": ""}


# ---- the Walkthrough tab ----

@pytest.fixture
def tab(capture):
    from ui_qt.widgets import walkthrough_tab

    with patch.object(walkthrough_tab, "captures_root", return_value=capture.root):
        widget = walkthrough_tab.WalkthroughTab()
        yield widget
        widget.review._dirty = False
        widget.close()


def _recent_loaded(tab):
    for _ in range(500):
        QApplication.processEvents()
        if not tab.recent_loading:
            return
        QTest.qWait(10)
    pytest.fail("The recent walkthroughs were never read")


def test_copy_menu_stars_set_the_default_without_copying(tab, capture):
    from services.settings import (
        WalkthroughCopyFormat,
        resolve_walkthrough_copy_format,
        settings_manager,
    )

    review = tab.review
    copy_files = Mock(return_value=True)
    review.bind(copy_files=copy_files)
    review.show_folder(capture.folder)
    menu = review.copy_menu
    menu.popup(QPoint(0, 0))
    try:
        outline = review.copy_markdown_action.star.icon().cacheKey()
        filled = review.copy_pdf_action.star.icon().cacheKey()
        assert outline != filled
        QTest.mouseClick(review.copy_markdown_action.star, Qt.MouseButton.LeftButton)
        copy_files.assert_not_called()
        assert menu.isVisible()
        assert review.copy_markdown_action.star.icon().cacheKey() == filled
        assert review.copy_pdf_action.star.icon().cacheKey() == outline
        assert review.copy_button.text() == "Copy Markdown"
        assert resolve_walkthrough_copy_format(settings_manager.load_all_settings()) == (
            WalkthroughCopyFormat.AGENT
        )
        markdown = next(a for a in tab.copy_field.build_menu().actions()
                        if a.text() == "Markdown")
        assert markdown.isChecked()

        QTest.mouseClick(review.copy_pdf_action.copy, Qt.MouseButton.LeftButton)
        assert not menu.isVisible()
        copy_files.assert_called_once_with([capture.folder / "walkthrough.pdf"], text="")
        assert review.copy_button.text() == "Copy Markdown"

        review.show_folder(capture.folder)
        assert review.copy_button.text() == "Copy Markdown"
        menu.popup(QPoint(0, 0))
        QTest.keyClick(menu, Qt.Key.Key_Down)
        QTest.keyClick(menu, Qt.Key.Key_Space)
        assert review.copy_button.text() == "Copy PDF"
        copy_files.assert_called_once()
        QTest.keyClick(menu, Qt.Key.Key_Return)
        assert not menu.isVisible()
        assert copy_files.call_count == 2
    finally:
        menu.close()


def test_the_tab_opens_on_the_newest_walkthrough_beside_its_settings(tab, capture):
    assert tab.review.folder == capture.folder
    assert tab.stage_state == "review"
    assert tab.fills_height()
    assert not tab.review.isHidden()
    assert tab.empty_pane.isHidden() and tab.recording_pane.isHidden()
    # Nothing folds away: the settings stay open beside the storyboard.
    assert tab.column.isVisibleTo(tab)
    assert tab.copy_field.isVisibleTo(tab)
    assert tab.write_up_switch.isVisibleTo(tab)


def test_with_no_walkthrough_the_stage_says_how_and_offers_none(tmp_path):
    from ui_qt.widgets import walkthrough_tab

    with patch.object(walkthrough_tab, "captures_root", return_value=tmp_path / "none"):
        tab = walkthrough_tab.WalkthroughTab()
        _recent_loaded(tab)
    assert tab.review.isHidden()
    assert tab.stage_state == "empty"
    assert not tab.empty_pane.isHidden()
    assert tab.recent_rows == []
    assert tab.recent_box.isHidden()
    assert tab.empty_hint.text() == "Start one on the left."
    # The same size in every state, so the window never jumps.
    assert tab.fills_height()
    tab.close()


def test_closing_the_walkthrough_puts_the_tab_back_until_one_is_chosen(tab, capture):
    from ui_qt.widgets import walkthrough_tab

    assert tab.review.close_button.isVisibleTo(tab)
    with patch.object(walkthrough_tab, "captures_root", return_value=capture.root):
        tab.review.close_button.click()
        _recent_loaded(tab)
    assert tab.review.isHidden()
    assert tab.stage_state == "empty"
    # It is still there to open again from the stage.
    assert [row.folder for row in tab.recent_rows] == [capture.folder]
    # Still the newest, so the next launch opens without it too.
    with patch.object(walkthrough_tab, "captures_root", return_value=capture.root):
        relaunched = walkthrough_tab.WalkthroughTab()
    assert relaunched.review.isHidden()
    relaunched.close()
    assert tab.show_walkthrough(capture.folder)
    assert tab.review.folder == capture.folder


def test_a_recent_walkthrough_opens_on_the_stage(tab, capture):
    from ui_qt.widgets import walkthrough_tab

    with patch.object(walkthrough_tab, "captures_root", return_value=capture.root):
        tab.close_walkthrough()
        _recent_loaded(tab)
    row, = tab.recent_rows
    assert row.title_label.text() == "first second last"
    assert "2 screenshots" in row.accessibleName()

    QTest.keyClick(row, Qt.Key.Key_Return)

    assert tab.stage_state == "review"
    assert tab.review.folder == capture.folder


def test_a_recording_takes_the_stage_and_gives_the_storyboard_back(tab, capture):
    tab.set_recording_state(True, True)
    assert tab.stage_state == "recording"
    assert not tab.recording_pane.isHidden()
    assert tab.review.isHidden()

    # Cancelled: the walkthrough that was open is there again, edits and all.
    tab.set_recording_state(False, False)
    assert tab.stage_state == "review"
    assert tab.review.folder == capture.folder
    assert not tab.review.isHidden()


def test_a_dictation_leaves_the_stage_alone(tab):
    tab.set_recording_state(True, False)
    assert tab.stage_state == "review"


def test_closing_asks_before_letting_unsaved_edits_go(tab):
    tab.review.rows[0].editor.setPlainText("mine")
    with patch.object(tab.review, "discard_changes", return_value=False):
        tab.review.close_button.click()
    assert not tab.review.isHidden()
    assert tab.review.rows[0].editor.toPlainText() == "mine"


def test_only_the_tab_offers_to_close_its_walkthrough():
    assert WalkthroughReview().close_button.isHidden()


def test_a_finished_walkthrough_never_replaces_unsaved_edits(tab, capture):
    tab.review.rows[0].editor.setPlainText("mine")
    assert not tab.show_walkthrough(capture.folder)
    assert tab.review.rows[0].editor.toPlainText() == "mine"


def test_saving_in_the_tab_says_the_walkthrough_lists_are_stale(tab, capture):
    changed = QSignalSpy(tab.walkthroughs_changed)
    tab.review.rows[0].editor.setPlainText("fixed")
    tab.review.save_button.click()
    _wait(tab.review)
    assert len(changed) == 1
    assert tab.review.folder == capture.folder
    assert tab.review.rows[0].editor.toPlainText() == "fixed"


def test_a_side_panel_pick_opens_in_the_tab_and_open_library_opens_the_dialog(capture):
    from ui_qt.main_window import MainWindow
    from ui_qt.widgets import walkthrough_tab

    with patch("ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro"), \
            patch.object(walkthrough_tab, "captures_root", return_value=capture.root):
        window = MainWindow()
        try:
            library_spy = QSignalSpy(window.walkthrough_library_requested)
            window.history_sidebar.walkthrough_selected.emit(capture.folder)
            assert window.walkthrough_tab.review.folder == capture.folder
            assert len(library_spy) == 0
            window.history_sidebar.walkthrough_selected.emit(None)
            assert library_spy[0] == [None]
        finally:
            window._force_quit = True
            window.close()


# ---- room ----

def _large_capture(tmp_path):
    """Two screenshots as large as a real screen's, so previews can take any size."""
    from datetime import datetime
    from types import SimpleNamespace

    from PyQt6.QtGui import QColor, QImage

    from services.walkthrough import finish
    from services.walkthrough.session import WalkthroughSession

    folder = tmp_path / "captures" / "2026-10-30_14-15-02"
    folder.mkdir(parents=True)
    session = WalkthroughSession(started_at=datetime(2026, 10, 30, 14, 15, 2),
                                 make_folder=lambda _: folder)
    image = QImage(1600, 1000, QImage.Format.Format_RGB32)
    image.fill(QColor("#e8845c"))
    session.add_shot(image, 14.0)
    session.add_shot(image, 36.0)
    words = ["On billing, Change plan stalls for three seconds.",
             "Then the invoices table hangs on its last rows.", "That's it."]
    finish.build_documents(session, session.saved_shots(), words, words, duration_s=50.0)
    session.end()
    return SimpleNamespace(folder=folder, root=folder.parent)


def _settle(window):
    """Wait for the window to finish fitting itself to its page."""
    for _ in range(300):
        QTest.qWait(10)
        if not window._resize_animation_running() and not window._page_fit_timer.isActive():
            return
    pytest.fail("The window kept resizing")


@pytest.fixture
def window(tmp_path):
    from PyQt6.QtCore import QRect

    from config import config
    from ui_qt.main_window import MainWindow
    from ui_qt.widgets import walkthrough_tab

    capture = _large_capture(tmp_path)
    with patch("ui_qt.dialogs.meeting_intro_dialog.maybe_show_meeting_mode_intro"), \
            patch.object(walkthrough_tab, "captures_root", return_value=capture.root):
        window = MainWindow()
        window._available_screen_rect = lambda: QRect(0, 0, 1600, 1000)
        window.setGeometry(40, 40, config.MAIN_WINDOW_DEFAULT_WIDTH, 700)
        window.show()
        _settle(window)
        yield window
        window.walkthrough_tab.review._dirty = False
        window._force_quit = True
        window.close()


def _open_tab(window, index):
    window.tabbed_content.set_current_index(index)
    _settle(window)


def test_a_storyboard_widens_the_window_and_the_next_tab_gives_the_width_back(window):
    from config import config
    from services.settings import SettingsKey, settings_manager
    from ui_qt.widgets.tabbed_content import TabbedContentWidget
    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    tab = window.walkthrough_tab
    assert tab.scroll_area.contentsRect().width() == tab.preferred_width()
    assert not tab.split.stacked
    # The width the window keeps for next time is the user's own.
    with patch.object(settings_manager, "save_setting") as save:
        window._save_geometry()
    key, saved = save.call_args.args
    assert key == SettingsKey.WINDOW_GEOMETRY
    assert saved["width"] == config.MAIN_WINDOW_DEFAULT_WIDTH

    _open_tab(window, TabbedContentWidget.TAB_QUICK_RECORD)
    assert window.width() == config.MAIN_WINDOW_DEFAULT_WIDTH


def test_opening_a_studio_tab_resizes_the_window_in_one_move(window):
    """A narrow window measures the side-by-side page it is about to show."""
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    moves = []
    animate = window._animate_resize
    window._animate_resize = lambda width, height: (
        moves.append((width, height)), animate(width, height))
    for index in (TabbedContentWidget.TAB_WALKTHROUGH, TabbedContentWidget.TAB_MEETING_MODE):
        _open_tab(window, TabbedContentWidget.TAB_QUICK_RECORD)
        moves.clear()
        _open_tab(window, index)
        assert moves == [(window.width(), window.height())]


def test_the_window_keeps_one_size_whatever_the_stage_shows(window):
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    tab = window.walkthrough_tab
    size = window.size()
    column = tab.column.geometry()

    tab.close_walkthrough()
    _settle(window)
    assert tab.stage_state == "empty"
    assert window.size() == size

    tab.set_recording_state(True, True)
    _settle(window)
    assert window.size() == size

    tab.set_recording_state(False, False)
    tab.show_walkthrough(tab._newest())
    tab.write_up_switch.click()
    _settle(window)
    assert tab.stage_state == "review"
    assert window.size() == size
    assert tab.column.geometry() == column


def test_starting_a_walkthrough_never_bounces_through_quick_record(window):
    """recording_state_changed(True) fires before set_walkthrough_active(True);
    the window must not jump to Quick Record and shrink before snapping back."""
    from types import SimpleNamespace
    from services.application_controller import ApplicationController
    from services.speech.dictation_pipeline import JobMode
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    size = window.size()

    tabs_visited = []
    window.tabbed_content.tab_changed.connect(tabs_visited.append)
    moves = []
    animate = window._animate_resize
    window._animate_resize = lambda width, height: (
        moves.append((width, height)), animate(width, height))

    controller = SimpleNamespace(
        transcription_runtime=SimpleNamespace(
            _recording_profile=None,
            current_job=SimpleNamespace(mode=JobMode.WALKTHROUGH),
        ),
        ui_controller=SimpleNamespace(
            is_recording=False,
            main_window=window,
            on_dictation_started=lambda _profile: None,
        ),
    )

    ApplicationController._on_recording_state_changed(controller, True)
    window.set_walkthrough_active(True)
    _settle(window)

    assert tabs_visited == []
    assert moves == []
    assert window.tabbed_content.current_index() == TabbedContentWidget.TAB_WALKTHROUGH
    assert window.size() == size
    assert window.walkthrough_tab.stage_state == "recording"

    # Stopping (even before/without set_walkthrough_active(False)) clears walkthrough_active
    # and keeps the window steady on the Walkthrough tab.
    ApplicationController._on_recording_state_changed(controller, False)
    _settle(window)

    assert not window.walkthrough_active
    assert tabs_visited == []
    assert moves == []
    assert window.size() == size


def test_starting_a_walkthrough_from_another_tab_moves_once_and_dictation_still_uses_quick_record(window):
    from types import SimpleNamespace
    from services.application_controller import ApplicationController
    from services.speech.dictation_pipeline import JobMode
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    _open_tab(window, TabbedContentWidget.TAB_MEETING_MODE)

    tabs_visited = []
    window.tabbed_content.tab_changed.connect(tabs_visited.append)
    moves = []
    animate = window._animate_resize
    window._animate_resize = lambda width, height: (
        moves.append((width, height)), animate(width, height))

    runtime = SimpleNamespace(
        _recording_profile=None,
        current_job=SimpleNamespace(mode=JobMode.WALKTHROUGH),
    )
    controller = SimpleNamespace(
        transcription_runtime=runtime,
        ui_controller=SimpleNamespace(
            is_recording=False,
            main_window=window,
            on_dictation_started=lambda _profile: None,
        ),
    )

    ApplicationController._on_recording_state_changed(controller, True)
    assert tabs_visited == []
    assert moves == []

    window.set_walkthrough_active(True)
    _settle(window)
    assert tabs_visited == [TabbedContentWidget.TAB_WALKTHROUGH]
    assert moves == [(window.width(), window.height())]

    window.set_walkthrough_active(False)
    ApplicationController._on_recording_state_changed(controller, False)
    _settle(window)

    # A normal dictation started from the Walkthrough tab still switches to Quick Record.
    tabs_visited.clear()
    runtime.current_job = SimpleNamespace(mode=JobMode.DICTATION)
    ApplicationController._on_recording_state_changed(controller, True)
    _settle(window)
    assert tabs_visited == [TabbedContentWidget.TAB_QUICK_RECORD]
    assert not window.walkthrough_active


def test_a_window_already_wide_enough_keeps_its_width(window):
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    window.setGeometry(40, 40, 1100, 700)
    _settle(window)
    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    assert window.width() == 1100
    _open_tab(window, TabbedContentWidget.TAB_QUICK_RECORD)
    assert window.width() == 1100


def _toggle_panel(window):
    from PyQt6.QtCore import QPropertyAnimation

    window.toggle_history()
    for _ in range(300):
        QTest.qWait(10)
        if window.history_sidebar.animation.state() != QPropertyAnimation.State.Running:
            break
    _settle(window)


def test_the_side_panel_adds_to_the_window_and_leaves_the_page_its_width(window):
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    tab = window.walkthrough_tab
    width, page = window.width(), tab.scroll_area.contentsRect().width()

    _toggle_panel(window)
    assert window.width() == width + window.history_sidebar.EXPANDED_WIDTH
    assert tab.scroll_area.contentsRect().width() == page
    assert not tab.split.stacked

    _toggle_panel(window)
    assert window.width() == width
    assert tab.scroll_area.contentsRect().width() == page


def test_closing_the_side_panel_gives_back_what_a_small_screen_took(window):
    from PyQt6.QtCore import QRect

    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    width = window.width()
    window._available_screen_rect = lambda: QRect(0, 0, width + 100, 1000)

    _toggle_panel(window)
    assert window.width() == width + 100

    _toggle_panel(window)
    assert window.width() == width
    assert not window.walkthrough_tab.split.stacked


def test_dragged_to_its_narrowest_the_storyboard_shows_whole(window):
    """The header controls and screenshots stay inside the minimum window width."""
    from config import config
    from ui_qt.widgets.tabbed_content import TabbedContentWidget

    _open_tab(window, TabbedContentWidget.TAB_WALKTHROUGH)
    geo = window.geometry()
    window.setGeometry(geo.x(), geo.y(), config.MAIN_WINDOW_MIN_WIDTH, geo.height())
    _settle(window)

    assert window.width() == config.MAIN_WINDOW_MIN_WIDTH
    tab = window.walkthrough_tab
    viewport = tab.scroll_area.viewport()
    assert tab.scroll_area.widget().width() == viewport.width()
    review = tab.review
    edge = review.mapTo(viewport, review.rect().topRight()).x()
    assert edge < viewport.width()
    for button in (review.copy_split, review.open_button, review.more_button):
        assert button.mapTo(viewport, button.rect().topRight()).x() <= edge
    for row in review.rows:
        assert row.width() <= review.board.width()


def test_rows_fit_the_stage_at_its_narrowest(tmp_path):
    """Beside the side panel the stage can be this narrow: the switch drops under the step."""
    from ui_qt.widgets.studio import STAGE_MIN

    widget = WalkthroughReview()
    widget.show_folder(_large_capture(tmp_path).folder)
    widget.show()
    stacked = []
    for width in (STAGE_MIN.width(), 900):
        widget.resize(width, 700)
        for _ in range(3):
            QApplication.processEvents()
        assert widget.header_row.stacked == (width == STAGE_MIN.width())
        assert widget.board.width() == widget.scroll.viewport().width()
        for row in widget.rows:
            assert row.geometry().right() < widget.board.width()
            if row.check.isVisible():
                edge = row.check.mapTo(row, row.check.rect().topRight()).x()
                assert edge < row.width()
        stacked.append(widget.rows[0].top.stacked)
        # Header actions never squash or clip past the right edge.
        for button in (widget.copy_split, widget.open_button, widget.more_button):
            assert button.width() >= button.sizeHint().width()
            assert button.mapTo(widget, button.rect().topRight()).x() < widget.width()
    assert stacked == [True, False]
    assert not widget.header_row.stacked
    widget.close()


def test_changing_the_copy_default_keeps_the_header_and_storyboard_in_place(
    capture, isolated_app_theme,
):
    from ui_qt.utils.font_scale import apply_ui_font_scale
    from ui_qt.utils.theme_manager import ThemeManager

    apply_ui_font_scale(110, theme_manager=ThemeManager())
    widget = WalkthroughReview(closable=True, copy_files=Mock(return_value=True))
    widget.show_folder(capture.folder)
    widget.title.setText("Saturday, November 21 · 6:24 PM")
    widget.show()
    try:
        title_w = widget.title.fontMetrics().horizontalAdvance(widget.title.text())
        # One width in each unstacked header tier (minimal, compact, full) for the active font.
        minimal_w, compact_w, full_w = title_w + 280, title_w + 370, max(900, title_w + 640)
        for width in (minimal_w, compact_w, full_w):
            widget.resize(width, 650)
            widget.copy_pdf_action.star.click()
            QTest.qWait(10)
            board = widget.scroll.geometry()
            assert not widget.header_row.stacked

            widget.copy_both_action.star.click()
            QTest.qWait(10)
            assert not widget.header_row.stacked
            assert widget.width() == width
            assert widget.scroll.geometry() == board
            assert widget.copy_button.accessibleName() == "Copy PDF + Markdown"
            assert widget.copy_both_action.text() == "Copy PDF + Markdown"
            if width == full_w:
                assert widget.copy_button.text() == "Copy PDF + Markdown"
                assert widget.open_button.text() == "Open PDF"
            else:
                assert widget.copy_button.text() in ("Copy", "Copy PDF + MD")

            if width == minimal_w:
                widget.copy_button.click()
                args, kwargs = widget._copy_files.call_args
                assert args == ([capture.folder / "walkthrough.pdf"],)
                assert "first" in kwargs["text"]
                widget._set_notice("")
    finally:
        widget.close()


def test_a_screenshot_grows_with_its_row_and_keeps_its_shape(tmp_path):
    from PyQt6.QtWidgets import QApplication

    from ui_qt.widgets.walkthrough_review import PREVIEW_MIN_WIDTH, PREVIEW_SIZE

    widget = WalkthroughReview()
    widget.show_folder(_large_capture(tmp_path).folder)
    _wait_previews(widget)
    widget.show()
    sizes = []
    for width in (560, 900):
        widget.resize(width, 700)
        for _ in range(3):
            QApplication.processEvents()
        sizes.append(widget.rows[0].preview.size())
    narrow, wide = sizes
    assert PREVIEW_MIN_WIDTH <= narrow.width() < wide.width() <= PREVIEW_SIZE.width()
    for size in sizes:
        assert abs(size.height() - size.width() * 1000 / 1600) <= 1
    widget.close()


def test_a_screenshot_left_out_fades_and_comes_back(review):
    row = review.rows[0]
    row.check.setChecked(False)
    assert not row.preview.included
    row.check.setChecked(True)
    assert row.preview.included


def test_a_screenshot_corner_button_copies_just_that_picture(review, capture):
    from ui_qt.widgets.walkthrough_review import SHOT_COPY_INSET, SHOT_COPY_SIZE

    row = review.rows[1]
    button = row.preview.copy_button
    assert button.x() + SHOT_COPY_SIZE + SHOT_COPY_INSET <= row.preview.width()
    with patch("ui_qt.widgets.walkthrough_review.QDesktopServices.openUrl") as opened:
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    opened.assert_not_called()
    ([path],), kwargs = review._copy_files.call_args
    assert path == row.preview.image
    assert path.parent == capture.folder
    assert kwargs["text"] == str(path)
    assert not kwargs["image"].isNull()
    assert review.notice.text() == "Screenshot copied."


def test_a_screenshot_copies_even_with_unsaved_edits(review):
    review.rows[0].editor.setPlainText("unsaved")
    review.rows[0].preview.copy_button.click()
    review._copy_files.assert_called_once()
    assert review.notice.text() == "Screenshot copied."
