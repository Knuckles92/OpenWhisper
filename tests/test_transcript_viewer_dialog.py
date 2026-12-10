import os
from unittest.mock import MagicMock, patch


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import QApplication

from services.speech.batch_upload import (
    BatchItem,
    BatchItemResult,
    BatchRelation,
    BatchResult,
    BatchUploadRequest,
)
from ui_qt.dialogs.transcript_viewer_dialog import (
    TranscriptViewerDialog,
    _ReaderView,
    _build_printable_document,
)
from ui_qt.utils.markdown_render import READER_STYLE
from ui_qt.utils.palette import DARK_PALETTE, current_palette, set_current_palette


def _first_block_heading_level(dialog):
    return dialog.view.document().begin().blockFormat().headingLevel()


def _batch_result(*, cleanup=False, second_failed=False):
    request = BatchUploadRequest(
        items=(BatchItem("a.wav"), BatchItem("b.wav")),
        relation=BatchRelation.SEPARATE,
    )
    first = BatchItemResult(
        request.items[0],
        text="Clean a" if cleanup else "Raw a",
        raw_text="Raw a" if cleanup else None,
        cleanup_provider="openai" if cleanup else None,
        cleanup_model="gpt-test" if cleanup else None,
    )
    second = BatchItemResult(
        request.items[1],
        text="Clean b" if cleanup else "Raw b",
        raw_text="Raw b" if cleanup else None,
        cleanup_provider="openai" if cleanup else None,
        cleanup_model="gpt-test" if cleanup else None,
        error="failed" if second_failed else None,
    )
    return BatchResult(request=request, items=(first, second))


class TestTranscriptViewerDialog:
    def test_renders_markdown_and_names_the_source(self):
        dialog = TranscriptViewerDialog()
        dialog.set_transcript("## a.mp3\n\nHello **there**", title="a.mp3")
        assert _first_block_heading_level(dialog) == 2
        assert dialog.view.toPlainText() == "a.mp3\nHello there"
        assert dialog.title_label.text() == "a.mp3"
        assert "a.mp3" in dialog.windowTitle()
        assert dialog.version_toggle.isHidden()

    def test_raw_switch_appears_only_when_raw_differs(self):
        dialog = TranscriptViewerDialog()
        dialog.set_transcript("clean", raw="clean")
        assert dialog.version_toggle.isHidden()

        dialog.set_transcript("clean", raw="raw um")
        assert not dialog.version_toggle.isHidden()
        dialog.raw_btn.click()
        assert dialog.shown_text() == "raw um"
        assert dialog.view.toPlainText() == "raw um"

        # A new transcript lands on Fixed again, whatever was showing before.
        dialog.set_transcript("next", raw="next raw")
        assert dialog.fixed_btn.isChecked()
        assert dialog.shown_text() == "next"

    def test_copy_emits_the_shown_source_text_not_the_rendering(self):
        dialog = TranscriptViewerDialog()
        copied = []
        dialog.copy_requested.connect(copied.append)
        dialog.set_transcript("## head\n\n**bold** body")
        dialog.copy_btn.click()
        assert copied == ["## head\n\n**bold** body"]

    def test_copy_is_disabled_while_empty(self):
        dialog = TranscriptViewerDialog()
        dialog.clear()
        assert not dialog.copy_btn.isEnabled()
        copied = []
        dialog.copy_requested.connect(copied.append)
        dialog._copy_shown_text()
        assert copied == []

    def test_zoom_steps_scale_the_document_and_stop_at_the_ends(self):
        dialog = TranscriptViewerDialog()
        dialog.set_transcript("body")
        base = dialog.view.document().defaultFont().pointSizeF()
        assert base == READER_STYLE.body_pt

        dialog.zoom(1)
        assert dialog.view.document().defaultFont().pointSizeF() > base
        assert dialog.zoom_out_btn.isEnabled()

        for _ in range(len(dialog.ZOOM_STEPS)):
            dialog.zoom(1)
        assert dialog.zoom_factor == dialog.ZOOM_STEPS[-1]
        assert not dialog.zoom_in_btn.isEnabled()

        dialog.reset_zoom()
        assert dialog.zoom_factor == 1.0
        assert dialog.view.document().defaultFont().pointSizeF() == base

    def test_zoom_survives_the_next_transcript(self):
        dialog = TranscriptViewerDialog()
        dialog.set_transcript("one")
        dialog.zoom(1)
        zoomed = dialog.view.document().defaultFont().pointSizeF()
        dialog.set_transcript("two")
        assert dialog.view.document().defaultFont().pointSizeF() == zoomed

    def test_batch_tabs_show_overview_and_each_completed_transcript(self):
        dialog = TranscriptViewerDialog()
        copied = []
        dialog.copy_requested.connect(copied.append)
        dialog.set_batch_result(
            _batch_result(),
            "## a.wav\n\nRaw a\n\n## b.wav\n\nRaw b",
            title="2 files",
        )

        assert not dialog.page_tabs.isHidden()
        assert [
            dialog.page_tabs.tabText(index)
            for index in range(dialog.page_tabs.count())
        ] == ["Overview", "Trans. 1", "Trans. 2"]
        assert dialog.shown_text().startswith("## a.wav")

        dialog.page_tabs.setCurrentIndex(1)
        assert dialog.shown_text() == "## a.wav\n\nRaw a"
        assert dialog.view.toPlainText() == "a.wav\nRaw a"
        assert dialog.page_tabs.tabToolTip(1) == "a.wav"
        dialog.copy_btn.click()
        assert copied == ["## a.wav\n\nRaw a"]

        dialog.page_tabs.setCurrentIndex(2)
        assert dialog.shown_text() == "## b.wav\n\nRaw b"

    def test_ai_output_tab_appears_only_when_cleanup_ran(self):
        dialog = TranscriptViewerDialog()
        overview = "## a.wav\n\nClean a\n\n## b.wav\n\nClean b"
        raw = "## a.wav\n\nRaw a\n\n## b.wav\n\nRaw b"
        dialog.set_batch_result(
            _batch_result(cleanup=True),
            overview,
            raw,
            title="2 files",
        )

        labels = [
            dialog.page_tabs.tabText(index)
            for index in range(dialog.page_tabs.count())
        ]
        assert labels == ["Overview", "Trans. 1", "Trans. 2", "AI Output"]

        dialog.page_tabs.setCurrentIndex(1)
        assert not dialog.version_toggle.isHidden()
        dialog.raw_btn.click()
        assert dialog.shown_text() == "## a.wav\n\nRaw a"

        dialog.page_tabs.setCurrentIndex(3)
        assert dialog.shown_text() == overview
        assert dialog.version_toggle.isHidden()

    def test_stitched_batch_keeps_source_parts_beside_ai_output(self):
        request = BatchUploadRequest(
            items=(BatchItem("part-1.wav"), BatchItem("part-2.wav")),
            relation=BatchRelation.SEQUENTIAL,
        )
        result = BatchResult(
            request=request,
            items=(
                BatchItemResult(request.items[0], text="Raw first part"),
                BatchItemResult(request.items[1], text="Raw second part"),
            ),
            combined_text="One cleaned transcript.",
            combined_raw_text="Raw first part\n\nRaw second part",
            combined_cleanup_provider="openai",
            combined_cleanup_model="gpt-test",
        )
        dialog = TranscriptViewerDialog()
        dialog.set_batch_result(
            result,
            result.combined_text,
            result.combined_raw_text,
            title="2 files",
        )

        dialog.page_tabs.setCurrentIndex(1)
        assert dialog.shown_text() == "## part-1.wav\n\nRaw first part"
        dialog.page_tabs.setCurrentIndex(2)
        assert dialog.shown_text() == "## part-2.wav\n\nRaw second part"
        dialog.page_tabs.setCurrentIndex(3)
        assert dialog.shown_text() == "One cleaned transcript."

    def test_tabs_stay_hidden_without_multiple_completed_transcriptions(self):
        dialog = TranscriptViewerDialog()
        dialog.set_batch_result(
            _batch_result(second_failed=True),
            "## a.wav\n\nRaw a\n\n## b.wav\n\nError: failed",
            title="2 files",
        )
        assert dialog.page_tabs.isHidden()
        assert dialog.page_tabs.count() == 1

    def test_is_a_resizable_non_modal_window(self):
        dialog = TranscriptViewerDialog()
        assert not dialog.isModal()
        assert dialog.minimumWidth() < dialog.width()

    def test_long_title_never_cuts_off_toolbar_buttons_or_page_tabs(self):
        app = QApplication.instance() or QApplication([])
        dialog = TranscriptViewerDialog()
        dialog.set_meeting_document(
            {
                "meeting_id": "m_long",
                "ref": "M-108",
                "title": (
                    "Weekly Cross-Functional Engineering Architecture Sync & "
                    "Quarterly Release Readiness Planning Review With External Partners"
                ),
                "pages": [
                    {
                        "label": "Summary & Notes",
                        "text": "# Summary\n\n## Decisions\n\nShip.",
                    },
                    {
                        "label": "Transcript",
                        "text": "Alice: Ship it.",
                        "raw": "Alice ship it",
                    },
                    {"label": "Full Document", "text": "# Full\n\nComplete record."},
                ],
            }
        )
        dialog.resize(940, 720)
        dialog.show()
        app.processEvents()

        # Page tabs live on their own row below the title toolbar and keep full room.
        assert dialog.nav_bar.y() >= dialog.toolbar.geometry().bottom()
        assert dialog.page_tabs.width() >= dialog.page_tabs.sizeHint().width()
        assert dialog.page_tabs.tabText(0) == "Summary && Notes"

        # Every right-side toolbar button stays inside bounds at full natural width
        # and never overlaps a neighbor, even with a very long title.
        buttons = [
            dialog.find_btn,
            dialog.zoom_out_btn,
            dialog.zoom_reset_btn,
            dialog.zoom_in_btn,
            dialog.save_btn,
            dialog.copy_btn,
            dialog.more_btn,
        ]
        prev_right = dialog.title_label.geometry().right()
        for btn in buttons:
            geom = btn.geometry()
            assert geom.left() >= prev_right
            assert geom.right() <= dialog.toolbar.width()
            expected_width = min(btn.maximumWidth(), btn.sizeHint().width())
            assert geom.width() >= expected_width
            prev_right = geom.right()

        dialog.close()
        dialog.deleteLater()
        app.processEvents()

    def test_in_document_search_highlights_navigates_and_respects_options(self):
        dialog = TranscriptViewerDialog()
        dialog.set_meeting_document(
            {
                "meeting_id": "m_search",
                "title": "Search Test",
                "pages": [
                    {
                        "label": "Summary & Notes",
                        "text": (
                            "# Notes\n\n"
                            "Alpha testing starts Monday. "
                            "alpha-beta builds and ALPHA review follow."
                        ),
                    }
                ],
            }
        )
        # Opening a meeting shows the find bar by default.
        assert not dialog.find_bar.isHidden()
        assert dialog.find_btn.isChecked()

        dialog.find_input.setText("alpha")
        assert len(dialog.view.extraSelections()) == 3
        assert dialog.find_status_label.text() == "1 of 3"
        assert dialog.find_next_btn.isEnabled()
        assert dialog.find_prev_btn.isEnabled()

        dialog.find_next()
        assert dialog.find_status_label.text() == "2 of 3"
        dialog.find_next()
        assert dialog.find_status_label.text() == "3 of 3"
        dialog.find_next()
        assert dialog.find_status_label.text() == "1 of 3"
        dialog.find_prev()
        assert dialog.find_status_label.text() == "3 of 3"

        # Match case narrows to exact uppercase match.
        dialog.case_btn.setChecked(True)
        assert dialog.find_status_label.text() == "1 of 1"
        dialog.case_btn.setChecked(False)
        assert dialog.find_status_label.text() == "1 of 3"

        # Whole word excludes substring matches inside longer words.
        dialog.find_input.setText("test")
        assert dialog.find_status_label.text() == "1 of 1"
        dialog.whole_word_btn.setChecked(True)
        assert dialog.find_status_label.text() == "No matches"
        assert dialog.view.extraSelections() == []
        dialog.whole_word_btn.setChecked(False)

        # Zoom keeps search highlights and active match index intact.
        dialog.find_input.setText("alpha")
        dialog.find_next()
        assert dialog.find_status_label.text() == "2 of 3"
        dialog.zoom(1)
        assert len(dialog.view.extraSelections()) == 3
        assert dialog.find_status_label.text() == "2 of 3"

        # Closing find bar hides it and clears highlights.
        dialog.close_find_bar()
        assert dialog.find_bar.isHidden()
        assert not dialog.find_btn.isChecked()
        assert dialog.find_input.text() == ""
        assert dialog.view.extraSelections() == []

    def test_search_offers_cross_page_jump_when_current_tab_has_no_matches(self):
        dialog = TranscriptViewerDialog()
        dialog.set_meeting_document(
            {
                "meeting_id": "m_xpage",
                "title": "Cross Page",
                "pages": [
                    {"label": "Summary & Notes", "text": "# Summary\n\nGeneral recap."},
                    {
                        "label": "Transcript",
                        "text": (
                            "Alice: Check telemetry.\n"
                            "Bob: Telemetry looks healthy."
                        ),
                    },
                ],
            }
        )
        dialog.find_input.setText("telemetry")
        assert dialog.find_status_label.text() == "No matches"
        assert not dialog.find_other_page_btn.isHidden()
        assert dialog.find_other_page_btn.text() == "2 in Transcript →"

        dialog.find_other_page_btn.click()
        assert dialog.page_tabs.currentIndex() == 1
        assert dialog.find_status_label.text() == "1 of 2"
        assert dialog.find_other_page_btn.isHidden()
        assert len(dialog.view.extraSelections()) == 2

    def test_copy_shortcut_copies_selection_and_plain_text_copy_strips_markdown(self):
        dialog = TranscriptViewerDialog()
        copied = []
        dialog.copy_requested.connect(copied.append)
        dialog.set_transcript("## Heading\n\nHello **world** here.")

        # Plain text copy strips Markdown formatting.
        dialog.copy_plain_text()
        assert copied[-1] == "Heading\nHello world here."

        # Ctrl+C with a selection copies only the selection.
        cursor = dialog.view.textCursor()
        cursor.setPosition(8)
        cursor.setPosition(19, QTextCursor.MoveMode.KeepAnchor)
        dialog.view.setTextCursor(cursor)
        dialog._copy_shortcut()
        assert copied[-1] == "Hello world"

        # Ctrl+C without a selection falls back to the shown Markdown text.
        cursor.clearSelection()
        dialog.view.setTextCursor(cursor)
        dialog._copy_shortcut()
        assert copied[-1] == "## Heading\n\nHello **world** here."

    def test_sections_menu_extracts_headings_and_jumps(self):
        dialog = TranscriptViewerDialog()
        dialog.set_transcript("Just plain text without headings.")
        assert dialog.sections_btn.isHidden()
        assert dialog.headings() == []

        dialog.set_transcript(
            "# Title\n\nIntro\n\n## Decisions\n\nBody\n\n## Action Items\n\nNext"
        )
        assert not dialog.sections_btn.isHidden()
        titles = [text for text, _level, _pos in dialog.headings()]
        assert titles == ["Title", "Decisions", "Action Items"]

        target_pos = dialog.headings()[2][2]
        dialog.jump_to_heading(target_pos)
        assert dialog.view.textCursor().position() == target_pos

    def test_save_as_markdown_text_and_html_write_expected_files(self, tmp_path):
        dialog = TranscriptViewerDialog()
        dialog.set_meeting_document(
            {
                "meeting_id": "m_save",
                "title": "Q4: Plan / Review?",
                "pages": [
                    {
                        "label": "Summary & Notes",
                        "text": "# Q4 Plan\n\n**Bold** summary.",
                    },
                    {
                        "label": "Full Document",
                        "text": "# Q4 Plan\n\nFull content here.",
                    },
                ],
            }
        )

        md_path = tmp_path / "meeting.md"
        with patch(
            "ui_qt.dialogs.transcript_viewer_dialog.QFileDialog.getSaveFileName",
            return_value=(str(md_path), "Markdown Files (*.md)"),
        ):
            saved = dialog.save_as_markdown()
        assert saved == md_path
        assert md_path.read_text(encoding="utf-8") == "# Q4 Plan\n\n**Bold** summary.\n"

        txt_path = tmp_path / "meeting.txt"
        with patch(
            "ui_qt.dialogs.transcript_viewer_dialog.QFileDialog.getSaveFileName",
            return_value=(str(txt_path), "Text Files (*.txt)"),
        ):
            dialog.save_as_text()
        assert "Bold summary." in txt_path.read_text(encoding="utf-8")
        assert "**" not in txt_path.read_text(encoding="utf-8")

        html_path = tmp_path / "meeting.html"
        with patch(
            "ui_qt.dialogs.transcript_viewer_dialog.QFileDialog.getSaveFileName",
            return_value=(str(html_path), "HTML Files (*.html *.htm)"),
        ):
            dialog.save_as_html()
        html_content = html_path.read_text(encoding="utf-8")
        assert "Q4 Plan" in html_content
        assert "max-width:780px" in html_content

        full_path = tmp_path / "meeting_full.md"
        with patch(
            "ui_qt.dialogs.transcript_viewer_dialog.QFileDialog.getSaveFileName",
            return_value=(str(full_path), "Markdown Files (*.md)"),
        ):
            dialog.save_full_meeting_markdown()
        assert "Full content here." in full_path.read_text(encoding="utf-8")

    def test_printable_document_uses_light_ink_even_in_dark_theme(self):
        previous = current_palette()
        try:
            set_current_palette(DARK_PALETTE)
            doc = _build_printable_document("# Heading\n\nBody text.")
            # Dark theme stays active after building the printable document.
            assert current_palette() is DARK_PALETTE
            # Heading uses dark ink (light-palette text-heading), not white ink.
            cursor = QTextCursor(doc.begin())
            cursor.movePosition(QTextCursor.MoveOperation.Right)
            heading_color = cursor.charFormat().foreground().color()
            assert heading_color.lightness() < 60
        finally:
            set_current_palette(previous)

    def test_meeting_metadata_actions_and_keep_page_reload(self):
        dialog = TranscriptViewerDialog()
        copied = []
        edited = []
        notes = []
        opened_web = []
        reloaded = []
        dialog.copy_requested.connect(copied.append)
        dialog.edit_meeting_requested.connect(edited.append)
        dialog.notes_requested.connect(notes.append)
        dialog.open_web_requested.connect(opened_web.append)
        dialog.reload_requested.connect(reloaded.append)

        doc = {
            "meeting_id": "m_act",
            "ref": "M-007",
            "title": "Design Review",
            "started_at": "Dec 8, 2026 1:05 PM",
            "duration": "30m",
            "participants": ["Alice", "Bob"],
            "can_edit": True,
            "can_annotate": True,
            "has_annotation": True,
            "web_available": True,
            "pages": [
                {"label": "Summary & Notes", "text": "# Design Review\n\nNotes text."},
                {"label": "Transcript", "text": "Alice: Hello everyone."},
            ],
        }
        dialog.set_meeting_document(doc)

        assert not dialog.ref_badge.isHidden()
        assert dialog.ref_badge.text() == "M-007"
        assert not dialog.edit_btn.isHidden()
        assert not dialog.notes_btn.isHidden()
        assert dialog.notes_btn.text() == "✦ Agent Notes"
        assert not dialog.web_btn.isHidden()
        assert "Dec 8, 2026 1:05 PM" in dialog.stats_label.text()
        assert "30m" in dialog.stats_label.text()
        assert "2 speakers" in dialog.stats_label.text()

        dialog.ref_badge.click()
        dialog.edit_btn.click()
        dialog.notes_btn.click()
        dialog.web_btn.click()
        dialog._on_reload_requested()
        assert copied == ["M-007"]
        assert edited == ["m_act"]
        assert notes == ["m_act"]
        assert opened_web == ["m_act"]
        assert reloaded == ["m_act"]

        # Reloading with keep_page=True keeps the active tab and search query.
        dialog.page_tabs.setCurrentIndex(1)
        dialog.find_input.setText("Hello")
        dialog.set_meeting_document(doc, keep_page=True)
        assert dialog.page_tabs.currentIndex() == 1
        assert dialog.find_input.text() == "Hello"

        # Switching to a different meeting resets to tab 0 and clears stale search.
        dialog.set_meeting_document(
            {
                "meeting_id": "m_other",
                "title": "Other",
                "pages": [{"label": "Transcript", "text": "Hi"}],
            }
        )
        assert dialog.page_tabs.currentIndex() == 0
        assert dialog.find_input.text() == ""
        assert dialog.ref_badge.isHidden()
        assert dialog.edit_btn.isHidden()

    def test_ui_controller_wires_meeting_reader_actions(self):
        from ui_qt.ui_controller import UIController

        docs = {
            "m1": {
                "meeting_id": "m1",
                "title": "Initial Title",
                "can_edit": True,
                "can_annotate": True,
                "web_available": True,
                "pages": [
                    {"label": "Summary & Notes", "text": "# Initial\n\nBody"},
                    {"label": "Transcript", "text": "Alice: hi"},
                ],
            }
        }

        class _StubController:
            def __init__(self):
                self.main_window = None
                self._meeting_viewer_dialog = None
                self.on_meeting_read_document = MagicMock(
                    side_effect=lambda mid: docs.get(mid)
                )
                self.copy_to_clipboard = MagicMock(return_value=True)
                self.set_meeting_status = MagicMock()
                self._on_meeting_edit_requested = MagicMock()
                self._on_past_meeting_web_requested = MagicMock()
                self._on_meeting_reader_notes_requested = MagicMock()

            _on_meeting_reader_reload_requested = (
                UIController._on_meeting_reader_reload_requested
            )
            open_meeting_reader = UIController.open_meeting_reader

        ctrl = _StubController()
        ctrl.open_meeting_reader("m1")
        dlg = ctrl._meeting_viewer_dialog
        assert dlg is not None
        assert dlg.title_label.text() == "Initial Title"

        dlg.edit_btn.click()
        dlg.web_btn.click()
        dlg.notes_btn.click()
        ctrl._on_meeting_edit_requested.assert_called_once_with("m1")
        ctrl._on_past_meeting_web_requested.assert_called_once_with("m1")
        ctrl._on_meeting_reader_notes_requested.assert_called_once_with("m1")

        # Reload updates document while preserving current tab.
        dlg.page_tabs.setCurrentIndex(1)
        docs["m1"] = dict(docs["m1"], title="Updated Title")
        dlg.reload_requested.emit("m1")
        assert dlg.title_label.text() == "Updated Title"
        assert dlg.page_tabs.currentIndex() == 1

        dlg.close()
        dlg.deleteLater()


class TestReaderView:
    # Qt delivers a hidden widget's resize on show, so the views are shown.
    def test_wide_views_center_a_capped_column(self):
        view = _ReaderView()
        view.resize(1600, 600)
        view.show()
        margins = view.viewportMargins()
        expected = (1600 - _ReaderView.MAX_MEASURE) // 2
        assert margins.left() == margins.right() == expected
        assert view.viewport().width() <= _ReaderView.MAX_MEASURE

    def test_narrow_views_keep_the_minimum_gutter(self):
        view = _ReaderView()
        view.resize(500, 600)
        view.show()
        assert view.viewportMargins().left() == _ReaderView.MIN_SIDE_MARGIN

    def test_wide_layout_uses_minimum_gutter(self):
        view = _ReaderView()
        view.resize(1600, 600)
        view.show()
        view.set_wide_layout(True)
        assert view.viewportMargins().left() == _ReaderView.MIN_SIDE_MARGIN
        assert view.viewportMargins().right() == _ReaderView.MIN_SIDE_MARGIN
        view.set_wide_layout(False)
        expected = (1600 - _ReaderView.MAX_MEASURE) // 2
        assert view.viewportMargins().left() == expected
