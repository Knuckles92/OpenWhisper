"""UI font-scale resolver application and stylesheet rewriting."""
import os
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QSize
from PyQt6.QtGui import QResizeEvent
from PyQt6.QtWidgets import QApplication, QLabel, QStackedWidget, QVBoxLayout, QWidget

from services.settings import SettingsKey, UiFontScale, UiTheme
from ui_qt.dialogs.settings_dialog import SettingsDialog
from ui_qt.utils.font_scale import (
    _APP_STYLESHEET_WIDGET_LIMIT,
    _OVERLAY_ACTIVE_PROP,
    apply_scaled_font,
    apply_ui_font_scale,
    apply_ui_theme,
    current_ui_font_scale,
    current_ui_font_scale_percent,
    scale_qss_fonts,
)
from ui_qt.utils.palette import DARK_PALETTE, LIGHT_PALETTE
from ui_qt.utils.theme_manager import ThemeManager, extract_font_size_rules


class TestScaleQssFonts:
    def test_multiplies_integer_px_and_leaves_other_lengths(self):
        source = "QLabel { font-size: 14px; min-height: 14px; padding: 8px; }"
        assert scale_qss_fonts(source, 1.3) == (
            "QLabel { font-size: 18px; min-height: 14px; padding: 8px; }"
        )

    def test_identity_scale_returns_the_same_string(self):
        source = "font-size: 14px;"
        assert scale_qss_fonts(source, 1.0) is source

    def test_scales_pt_and_decimal_px(self):
        assert scale_qss_fonts("font-size: 10pt;", 1.5) == "font-size: 15pt;"
        assert scale_qss_fonts("font-size: 10.5px;", 2.0) == "font-size: 21px;"

    def test_extract_font_size_rules_keeps_only_font_size_and_order(self):
        source = (
            "/* comment with font-size: 99px; */\n"
            "QWidget { color: @text; font-size: 14px; padding: 4px; }\n"
            "QFrame { border: 1px solid @border; }\n"
            "QLabel#title { font-weight: 600; font-size: 20px; }\n"
        )
        extracted = extract_font_size_rules(source)
        assert extracted == (
            "QWidget { font-size: 14px; }\n"
            "QLabel#title { font-size: 20px; }"
        )
        manager = ThemeManager()
        s1 = manager.font_size_stylesheet(1.3)
        s2 = manager.font_size_stylesheet(1.3)
        assert s1 is s2
        assert "font-size: 18px;" in s1
        assert "background-color" not in s1


@pytest.mark.usefixtures("isolated_app_theme")
class TestApplyUiFontScale:
    @classmethod
    def setup_class(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_rewrites_widget_stylesheet_from_the_original(self):
        label = QLabel()
        label.setStyleSheet("QLabel { font-size: 10px; }")
        apply_ui_font_scale(UiFontScale.EXTRA_LARGE, app=self.app)
        assert "13px" in label.styleSheet()
        apply_ui_font_scale(UiFontScale.LARGE, app=self.app)
        assert "12px" in label.styleSheet()
        apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app)
        assert "10px" in label.styleSheet()
        label.deleteLater()

    def test_theme_stylesheet_font_sizes_scale(self):
        manager = ThemeManager()
        designed = manager.stylesheet
        assert "font-size: 14px" in designed
        scaled = manager.scaled_stylesheet(1.3)
        assert scaled.count("font-size: 18px") == designed.count("font-size: 14px")
        apply_ui_font_scale(
            UiFontScale.EXTRA_LARGE, app=self.app, theme_manager=manager
        )
        assert "font-size: 18px" in self.app.styleSheet()
        assert current_ui_font_scale_percent() == UiFontScale.EXTRA_LARGE
        assert current_ui_font_scale() == 1.3


def _build_stacked_window(extra_labels: int = _APP_STYLESHEET_WIDGET_LIMIT + 10):
    """Build a visible window with a multi-page QStackedWidget and enough widgets
    to engage the live subtree-scoped font-scale fast path."""
    window = QWidget()
    layout = QVBoxLayout(window)

    header = QLabel("Header")
    header.setObjectName("settingsTileTitle")
    header.setStyleSheet("QLabel { border: 1px solid #444; }")
    layout.addWidget(header)

    stack = QStackedWidget()
    layout.addWidget(stack)

    page_a = QWidget()
    page_a_layout = QVBoxLayout(page_a)
    title_a = QLabel("Page A")
    title_a.setObjectName("settingsTileTitle")
    page_a_layout.addWidget(title_a)
    local_a = QLabel("Local A")
    local_a.setStyleSheet("QLabel { font-size: 10px; color: @text; }")
    page_a_layout.addWidget(local_a)
    scaled_a = QLabel("Scaled A")
    apply_scaled_font(scaled_a, 10.0)
    page_a_layout.addWidget(scaled_a)

    page_b = QWidget()
    page_b_layout = QVBoxLayout(page_b)
    title_b = QLabel("Page B")
    title_b.setObjectName("settingsTileTitle")
    page_b_layout.addWidget(title_b)
    local_b = QLabel("Local B")
    local_b.setStyleSheet("QLabel { font-size: 10px; color: @text; }")
    page_b_layout.addWidget(local_b)
    scaled_b = QLabel("Scaled B")
    apply_scaled_font(scaled_b, 10.0)
    page_b_layout.addWidget(scaled_b)
    for idx in range(extra_labels):
        page_b_layout.addWidget(QLabel(f"Filler {idx}"))

    stack.addWidget(page_a)
    stack.addWidget(page_b)
    stack.setCurrentWidget(page_a)
    return {
        "window": window,
        "header": header,
        "stack": stack,
        "page_a": page_a,
        "page_b": page_b,
        "title_a": title_a,
        "title_b": title_b,
        "local_a": local_a,
        "local_b": local_b,
        "scaled_a": scaled_a,
        "scaled_b": scaled_b,
    }


@pytest.mark.usefixtures("isolated_app_theme")
class TestLiveSubtreeFontScaling:
    @classmethod
    def setup_class(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_live_switch_skips_app_repolish_and_syncs_hidden_pages_on_show(self):
        manager = ThemeManager()
        apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app, theme_manager=manager)
        initial_app_ss = self.app.styleSheet()

        parts = _build_stacked_window()
        win = parts["window"]
        win.show()
        self.app.processEvents()
        try:
            assert parts["title_a"].font().pixelSize() == 13

            # Live switch to 130%: app.styleSheet() stays untouched; visible page updates immediately.
            apply_ui_font_scale(UiFontScale.EXTRA_LARGE, app=self.app)
            self.app.processEvents()
            assert self.app.styleSheet() == initial_app_ss
            assert parts["title_a"].font().pixelSize() == 17
            assert "13px" in parts["local_a"].styleSheet()
            assert parts["scaled_a"].font().pointSizeF() == 13.0
            # Header's non-token local stylesheet is preserved alongside the overlay.
            assert "border: 1px solid #444;" in parts["header"].styleSheet()
            assert parts["header"].font().pixelSize() == 17
            # Hidden page was deferred (not styled yet).
            assert not parts["page_b"].property(_OVERLAY_ACTIVE_PROP)

            # Switching to the hidden page syncs it automatically on Show before paint.
            parts["stack"].setCurrentWidget(parts["page_b"])
            self.app.processEvents()
            assert parts["title_b"].font().pixelSize() == 17
            assert "13px" in parts["local_b"].styleSheet()
            assert parts["scaled_b"].font().pointSizeF() == 13.0

            # Switching back to 100% while on page_b clears page_b now and page_a when revisited.
            apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app)
            self.app.processEvents()
            assert parts["title_b"].font().pixelSize() == 13
            assert "10px" in parts["local_b"].styleSheet()
            assert not parts["page_b"].property(_OVERLAY_ACTIVE_PROP)
            assert parts["header"].styleSheet() == "QLabel { border: 1px solid #444; }"

            parts["stack"].setCurrentWidget(parts["page_a"])
            self.app.processEvents()
            assert parts["title_a"].font().pixelSize() == 13
            assert "10px" in parts["local_a"].styleSheet()
            assert not parts["page_a"].property(_OVERLAY_ACTIVE_PROP)
        finally:
            win.close()

    def test_dynamic_local_stylesheet_update_preserves_active_overlay(self):
        manager = ThemeManager()
        apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app, theme_manager=manager)
        parts = _build_stacked_window()
        win = parts["window"]
        win.show()
        self.app.processEvents()
        try:
            apply_ui_font_scale(UiFontScale.EXTRA_LARGE, app=self.app)
            self.app.processEvents()
            assert parts["header"].property(_OVERLAY_ACTIVE_PROP)

            parts["header"].setStyleSheet("QLabel { color: @accent; }")
            self.app.processEvents()
            assert parts["header"].property(_OVERLAY_ACTIVE_PROP)
            assert DARK_PALETTE.css("accent") in parts["header"].styleSheet()
            assert parts["header"].font().pixelSize() == 17

            apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app)
            self.app.processEvents()
            assert not parts["header"].property(_OVERLAY_ACTIVE_PROP)
            assert parts["header"].styleSheet() == (
                f"QLabel {{ color: {DARK_PALETTE.css('accent')}; }}"
            )
        finally:
            win.close()

    def test_deferred_background_window_and_hidden_window_sync(self):
        manager = ThemeManager()
        apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app, theme_manager=manager)

        fg = _build_stacked_window()
        bg = QWidget()
        bg_label = QLabel("Background", bg)
        bg_label.setObjectName("settingsTileTitle")
        hidden = QWidget()
        hidden_label = QLabel("Hidden", hidden)
        hidden_label.setObjectName("settingsTileTitle")

        fg["window"].show()
        bg.show()
        self.app.setActiveWindow(fg["window"])
        self.app.processEvents()
        try:
            completed = []
            apply_ui_font_scale(
                UiFontScale.EXTRA_LARGE,
                app=self.app,
                defer_background=True,
                priority_window=fg["window"],
                on_complete=lambda: completed.append(True),
            )
            # Active window updated synchronously before event loop turns.
            assert fg["title_a"].font().pixelSize() == 17
            # Background window and completion callback run on the next tick.
            self.app.processEvents()
            assert bg_label.font().pixelSize() == 17
            assert completed == [True]

            # Hidden window syncs lazily when shown.
            assert not hidden.property(_OVERLAY_ACTIVE_PROP)
            hidden.show()
            self.app.processEvents()
            assert hidden_label.font().pixelSize() == 17
        finally:
            hidden.close()
            bg.close()
            fg["window"].close()

    def test_theme_switch_after_fast_font_scale_clears_overlays_and_restyles(self):
        manager = ThemeManager()
        apply_ui_theme(UiTheme.DARK, app=self.app, theme_manager=manager)
        apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app, theme_manager=manager)
        parts = _build_stacked_window()
        win = parts["window"]
        win.show()
        self.app.processEvents()
        try:
            apply_ui_font_scale(UiFontScale.EXTRA_LARGE, app=self.app)
            self.app.processEvents()
            assert parts["page_a"].property(_OVERLAY_ACTIVE_PROP)
            assert parts["title_a"].font().pixelSize() == 17

            assert apply_ui_theme(UiTheme.LIGHT, app=self.app, theme_manager=manager)
            self.app.processEvents()
            assert LIGHT_PALETTE.css("bg") in self.app.styleSheet()
            assert not parts["page_a"].property(_OVERLAY_ACTIVE_PROP)
            assert parts["title_a"].font().pixelSize() == 17
            assert LIGHT_PALETTE.css("text") in parts["local_a"].styleSheet()

            # Subsequent font-size change re-engages the fast overlay path cleanly.
            light_app_ss = self.app.styleSheet()
            apply_ui_font_scale(UiFontScale.LARGE, app=self.app)
            self.app.processEvents()
            assert self.app.styleSheet() == light_app_ss
            assert parts["title_a"].font().pixelSize() == 15
        finally:
            win.close()

    def test_theme_styled_buttons_keep_qss_font_size_under_live_overlay(self):
        from ui_qt.widgets.buttons import Button, PrimaryButton, neutral_button

        manager = ThemeManager()
        apply_ui_font_scale(UiFontScale.DEFAULT, app=self.app, theme_manager=manager)
        parts = _build_stacked_window()
        win = parts["window"]
        page_a = parts["page_a"]
        page_a.setObjectName("downloadsPage")
        primary = PrimaryButton("Download selected", page_a)
        flat = Button("Select all", page_a)
        flat.setObjectName("downloadsFlatButton")
        neutral = neutral_button(Button("Manage", page_a))
        page_a.layout().addWidget(primary)
        page_a.layout().addWidget(flat)
        page_a.layout().addWidget(neutral)
        win.show()
        self.app.processEvents()
        try:
            assert primary.font().pixelSize() == 13
            assert flat.font().pixelSize() == 12
            assert neutral.font().pixelSize() == 13

            apply_ui_font_scale(UiFontScale.LARGE, app=self.app)
            self.app.processEvents()
            # Live overlay must not clobber QSS-styled buttons with Button.__init__'s 12pt fallback.
            assert primary.styleSheet() == ""
            assert flat.styleSheet() == ""
            assert neutral.styleSheet() == ""
            assert primary.font().pixelSize() == 15
            assert flat.font().pixelSize() == 14
            assert neutral.font().pixelSize() == 15
            # Plain apply_scaled_font labels without a specific QSS rule still scale.
            assert parts["scaled_a"].font().pointSizeF() == 11.5
        finally:
            win.close()


class TestSettingsFontScaleControl:
    @classmethod
    def setup_class(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_combo_persists_the_chosen_percent(self):
        with patch.object(SettingsDialog, "_load_settings", lambda self: None):
            dialog = SettingsDialog()
        try:
            with patch(
                "ui_qt.dialogs.settings_dialog.settings_manager.get",
                return_value=UiFontScale.DEFAULT,
            ), patch(
                "ui_qt.dialogs.settings_dialog.settings_manager.save_setting"
            ) as save:
                index = dialog.ui_font_scale_combo.findData(UiFontScale.LARGE)
                dialog.ui_font_scale_combo.setCurrentIndex(index)
                save.assert_called_once_with(
                    SettingsKey.UI_FONT_SCALE, UiFontScale.LARGE
                )
        finally:
            dialog.close()

    def test_visible_dialog_coalesces_rapid_font_scale_changes(self):
        with patch.object(SettingsDialog, "_load_settings", lambda self: None):
            dialog = SettingsDialog()
        dialog.show()
        self.app.processEvents()
        applied = []
        dialog.on_ui_font_scale_changed = applied.append
        try:
            with patch(
                "ui_qt.dialogs.settings_dialog.settings_manager.get",
                return_value=UiFontScale.DEFAULT,
            ), patch(
                "ui_qt.dialogs.settings_dialog.settings_manager.save_setting"
            ):
                dialog.ui_font_scale_combo.setCurrentIndex(
                    dialog.ui_font_scale_combo.findData(UiFontScale.LARGE)
                )
                dialog.ui_font_scale_combo.setCurrentIndex(
                    dialog.ui_font_scale_combo.findData(UiFontScale.EXTRA_LARGE)
                )
                # Deferred to next tick so the popup closes cleanly first.
                assert applied == []
                self.app.processEvents()
                assert applied == [UiFontScale.EXTRA_LARGE]
        finally:
            dialog.close()

    def test_staged_build_ignores_font_and_resize_events_before_rail_exists(self):
        with patch.object(SettingsDialog, "_load_settings", lambda self: None):
            dialog = SettingsDialog(staged=True)
            try:
                saw_partial_header = False
                while True:
                    # Simulate Qt delivering FontChange/Resize between build steps.
                    QApplication.sendEvent(dialog, QEvent(QEvent.Type.FontChange))
                    QApplication.sendEvent(
                        dialog, QResizeEvent(QSize(640, 480), dialog.size())
                    )
                    if (
                        "settings_brand" in dialog.__dict__
                        and "rail_pane" not in dialog.__dict__
                    ):
                        saw_partial_header = True
                    if dialog.build_step():
                        break
                assert saw_partial_header
                assert "rail_pane" in dialog.__dict__
            finally:
                dialog.close()


def test_macos_replaces_missing_segoe_ui_with_system_font(monkeypatch):
    from ui_qt.utils import font_scale

    monkeypatch.setattr(font_scale.sys, "platform", "darwin")
    monkeypatch.setattr("services.system.desktop_session.use_omarchy_ui", lambda: False)
    resolved = font_scale.resolve_stylesheet(
        'QWidget { font-family: "Segoe UI", "Helvetica Neue", sans-serif; }'
    )
    assert "Segoe UI" not in resolved
    assert '".AppleSystemUIFont"' in resolved
    assert font_scale._default_ui_font_family() == ".AppleSystemUIFont"
