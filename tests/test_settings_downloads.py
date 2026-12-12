"""Qt tests for Settings → Downloads: catalog, filters, actions, inspector.

The page is built standalone here; ``test_settings_unified`` covers how the
Settings window hosts it.
"""
import gc
import os
import threading
import weakref
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QMessageBox,
    QScrollArea,
    QWidget,
)

from services.speech.model_catalog import WHISPER_REVISIONS
from services.update.component_catalog import PI_HOME_URL, get_component_details
from services.update.components import (
    ComponentId,
    ComponentInfo,
    ComponentState,
    component_coordinator,
)
from services.speech.hf_access import CachedModelInfo, get_hf_cache_dir
from services.settings import SettingsKey
from tests.fakes.settings import InMemorySettings
from ui_qt.dialogs import settings_downloads as dialog_module
from ui_qt.dialogs import component_details_dialog as component_dialog_module
from ui_qt.dialogs.component_details_dialog import ComponentDetailsDialog
from ui_qt.dialogs.settings_downloads import BatchDownloadDialog, DownloadsPage
from ui_qt.utils.theme_manager import ThemeManager
from ui_qt.widgets import Button
from ui_qt.widgets.component_row_widget import ComponentRowWidget
from ui_qt.widgets.model_row_widget import ModelRowWidget


def _cached(repo_id, size_bytes):
    return CachedModelInfo(
        repo_id=repo_id,
        size_bytes=size_bytes,
        path=f"/hub/models--{repo_id.replace('/', '--')}",
        revision_hashes=(WHISPER_REVISIONS.get(repo_id, "abc"),),
    )


def _pick(combo, data):
    combo.setCurrentIndex(combo.findData(data))


BASE_REPO = "Systran/faster-whisper-base"
TINY_REPO = "Systran/faster-whisper-tiny"


class _DialogTestCase:
    @pytest.fixture(scope="class", autouse=True)
    @classmethod
    def _qapp(cls):
        cls.app = QApplication.instance() or QApplication([])

    @pytest.fixture(autouse=True)
    def _patch_stack(self):
        self._started = []
        yield
        for patcher in reversed(self._started):
            patcher.stop()

    def _make_dialog(
        self,
        cached=None,
        active_model="base",
        meeting_model="auto",
        loaded_model=None,
        env_blocked=False,
    ):
        values = {
            SettingsKey.WHISPER_MODEL: active_model,
            SettingsKey.SELECTED_MODEL: "local_whisper",
            SettingsKey.MEETING_SPEECH_SEPARATE: True,
            SettingsKey.MEETING_WHISPER_MODEL: meeting_model,
        }
        patchers = [
            patch.object(
                dialog_module, "scan_cached_models", return_value=cached or {}
            ),
            patch.object(
                dialog_module, "settings_manager", InMemorySettings(values)
            ),
            patch.object(
                dialog_module,
                "is_hf_hub_offline_env_set",
                return_value=env_blocked,
            ),
            # The optional-backend inventory reads the real local cache; a
            # machine with Parakeet or Moonshine installed would otherwise
            # change counts, sort order, and status-filter results.
            patch("services.local_asr.cache.inventory", return_value={}),
        ]
        for patcher in patchers:
            patcher.start()
            self._started.append(patcher)
        page = DownloadsPage(
            get_loaded_model=lambda: loaded_model,
            background_cache_scan=False,
        )
        # Settings refreshes the page it hosts; standalone, the test does.
        page.refresh()
        return page, values


class TestPageShell(_DialogTestCase):
    """The page fills Settings' body; only the two content columns scroll."""

    #: A compact body: what Settings gave the page at its former 1120px
    #: default, kept narrower than today's default so clipping still shows.
    SETTINGS_BODY = (1120 - 258 - 56, 560)

    def test_dragging_the_rail_gives_it_space_from_the_catalog(self):
        page, _values = self._make_dialog()
        page.resize(1000, 560)
        page.show()
        self.app.processEvents()
        before = page.engine_rail.width()
        catalog = page.right_pane.width()
        handle = page._split.handle(1)
        center = handle.rect().center()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
        QTest.mouseMove(handle, center + QPoint(60, 0))
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=center)
        self.app.processEvents()

        wider = page.engine_rail.width()
        assert wider > before
        assert page.right_pane.width() == catalog - (wider - before)
        page.pivot_by_engine_button.click()
        page.resize(1100, 560)
        self.app.processEvents()
        assert page.rail_mode() == "engine"
        assert page.engine_rail.width() == wider
        page.pivot_by_model_button.click()
        assert page.engine_rail.width() == wider

    @pytest.mark.usefixtures("isolated_app_theme")
    @pytest.mark.parametrize("ui_mode", ["classic", "omarchy"])
    def test_large_rail_labels_fit_beside_counts_and_wrap_when_narrow(
        self, monkeypatch, ui_mode
    ):
        from ui_qt.utils.font_scale import apply_ui_font_scale

        monkeypatch.setenv("OPENWHISPER_UI", ui_mode)
        monkeypatch.setattr(
            "services.update.components.current_platform_tag", lambda: "win_amd64"
        )
        apply_ui_font_scale(130, app=self.app, theme_manager=ThemeManager())
        page, _values = self._make_dialog()
        page.select_rail("cohere")
        page.resize(1000, 560)
        page.show()
        self.app.processEvents()
        item = page._rail_items["cohere"]
        label = item.name_label
        assert label.width() >= label.fontMetrics().horizontalAdvance(label.text())

        page.resize(1000, 320)
        page._split.setSizes([0, 1000])
        self.app.processEvents()
        assert page.engine_rail_scroll.verticalScrollBar().isVisible()
        needed = label.heightForWidth(label.width())
        assert label.height() >= needed > label.fontMetrics().height()
        assert item.count_label.width() >= item.count_label.sizeHint().width()
        assert not label.geometry().intersects(item.count_label.geometry())
        for button in (page.pivot_by_model_button, page.pivot_by_engine_button):
            assert button.width() >= button.sizeHint().width()

    @pytest.mark.usefixtures("isolated_app_theme")
    @pytest.mark.parametrize("scale", [115, 130])
    def test_shared_model_and_download_fit_at_minimum_catalog_width(self, scale):
        from ui_qt.utils.font_scale import apply_ui_font_scale

        apply_ui_font_scale(scale, app=self.app, theme_manager=ThemeManager())
        page, _values = self._make_dialog(active_model="base", meeting_model="base")
        page.select_rail("whisper")
        page.resize(700, 360)
        page.show()
        page._split.setSizes([1000, 0])
        self.app.processEvents()

        scroll = page.library_scroll_area
        row = page.rows["base"]
        usage = row.usage_label
        button = row.download_button
        assert usage.isVisible() and button.isVisible()
        assert usage.height() >= usage.heightForWidth(usage.width())
        assert button.width() >= button.sizeHint().width()
        assert scroll.widget().minimumSizeHint().width() <= scroll.viewport().width()
        assert page.right_pane.minimumSizeHint().width() <= page.right_pane.width()

    def test_rows_are_not_clipped_at_the_settings_minimum_width(self):
        from ui_qt.dialogs.settings_dialog import SettingsDialog

        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            dialog.show()
            dialog.resize(SettingsDialog.MINIMUM_SIZE.width() - 258 - 56, 480)
            self.app.processEvents()

            container = dialog.library_scroll_area.widget()
            assert (
                container.minimumSizeHint().width()
                <= dialog.library_scroll_area.viewport().width()
            )
        finally:
            self.app.setStyleSheet(previous_stylesheet)

    def test_inspector_stays_hidden_until_a_model_is_picked(self):
        dialog, _values = self._make_dialog()
        dialog.show()
        dialog.resize(1400, 640)
        self.app.processEvents()

        assert not dialog.inspector_docked()
        assert not dialog.inspector.isVisible()

        dialog.select_model("tiny")
        self.app.processEvents()
        assert dialog.inspector.isVisible()
        assert dialog.inspector.property("overlay") is True
        assert dialog.inspector_close_button.isVisibleTo(dialog)
        catalog_right = (
            dialog.catalog_column.mapTo(dialog, QPoint(dialog.catalog_column.width(), 0)).x() - 1
        )
        assert dialog.inspector.geometry().right() == catalog_right

        dialog.inspector_close_button.click()
        assert not dialog.inspector.isVisible()

    def test_clicking_selected_row_again_closes_inspector(self):
        dialog, _values = self._make_dialog()
        dialog.show()
        dialog.resize(1000, 600)
        self.app.processEvents()

        dialog.rows["tiny"].details_requested.emit("tiny")
        assert dialog.inspector.isVisible()

        dialog.rows["tiny"].details_requested.emit("tiny")
        assert not dialog.inspector.isVisible()

    def test_only_the_designated_regions_scroll(self):
        """The engine rail, catalog, inspector, and components view; never the page."""
        dialog, _values = self._make_dialog()
        scrollers = dialog.findChildren(QScrollArea)
        assert set(scrollers) == {
            dialog.engine_rail_scroll,
            dialog.library_scroll_area,
            dialog.inspector_detail_scroll,
            dialog.components_scroll,
        }
        assert dialog.engine_rail_scroll.widgetResizable()
        assert dialog.library_scroll_area.widgetResizable()
        assert dialog.inspector_detail_scroll.widgetResizable()
        assert dialog.components_scroll.widgetResizable()

    def test_rows_share_the_right_edge_with_the_toolbar(self):
        """The list's scroll bar must not pull its rows in past the filters."""
        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            dialog.show()
            dialog.resize(*self.SETTINGS_BODY)
            self.app.processEvents()

            def right_edge(widget):
                return widget.mapTo(dialog, QPoint(widget.width(), 0)).x()

            assert dialog.library_scroll_area.verticalScrollBar().isVisible()
            assert (
                abs(right_edge(dialog.rows["tiny"]) - right_edge(dialog.sort_combo))
                <= 1
            )
        finally:
            self.app.setStyleSheet(previous_stylesheet)

    def test_catalog_column_and_selection_bar_have_transparent_surface(self):
        """The catalog column and selection bar must not paint a mismatched box."""
        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            dialog.show()
            self.app.processEvents()

            bar = dialog.findChild(QWidget, "downloadsSelectionBar")
            col = dialog.findChild(QWidget, "downloadsCatalogColumn")
            assert bar is not None
            assert col is not None
            assert not bar.autoFillBackground()
            assert not col.autoFillBackground()
            theme = ThemeManager().stylesheet
            assert (
                "QWidget#downloadsCatalogColumn,\n"
                "QWidget#downloadsSelectionBar,"
            ) in theme
            catalog_rule = theme.split("QWidget#downloadsCatalogColumn", 1)[1]
            catalog_rule = catalog_rule.split("}", 1)[0]
            assert "background-color: transparent" in catalog_rule
        finally:
            self.app.setStyleSheet(previous_stylesheet)

    def test_open_folder_button_fits_its_label(self):
        dialog, _values = self._make_dialog()
        open_folder = next(
            button
            for button in dialog.findChildren(Button)
            if button.text() == "Open folder"
        )
        open_folder.ensurePolished()
        needed = open_folder.sizeHint().width()
        assert open_folder.minimumWidth() >= needed
        assert open_folder.minimumWidth() == open_folder.maximumWidth()


class TestModelRows(_DialogTestCase):
    """Per-row status, size, and action availability."""

    def test_catalog_excludes_auto(self):
        dialog, _values = self._make_dialog()
        assert "auto" not in dialog.rows
        assert "base" in dialog.rows

    def test_uncached_row_offers_download_with_estimate(self):
        dialog, _values = self._make_dialog()
        row = dialog.rows["tiny"]
        assert row.download_button.isVisibleTo(dialog)
        assert not row.delete_button.isVisibleTo(dialog)
        assert row.badge.text() == "Not downloaded"
        # The Download button already says so; the chip would only repeat it.
        assert not row.badge.isVisibleTo(dialog)
        assert row.size_label.text() == "~76 MB"

    def test_legacy_qwen_row_explains_why_a_new_download_is_needed(self, tmp_path, monkeypatch):
        from services.local_asr import cache

        monkeypatch.setattr("services.update.components.current_platform_tag", lambda: "win_amd64")
        monkeypatch.setattr(cache, "local_app_dir", lambda: str(tmp_path))
        target = cache.model_dir("qwen-0.6b")
        target.mkdir(parents=True)
        (target / "model.safetensors").touch()
        dialog, _values = self._make_dialog()
        dialog.show_backend("qwen_asr")
        row = dialog.rows["qwen-0.6b"]
        assert row.download_button.isVisibleTo(dialog)
        assert row.usage_label.isVisibleTo(dialog)
        assert row.usage_label.text() == "New GGUF download required"
        assert not dialog.rows["qwen-1.7b"].usage_label.isVisibleTo(dialog)

    def test_cached_row_shows_real_size_and_delete(self):
        dialog, _values = self._make_dialog(
            cached={TINY_REPO: _cached(TINY_REPO, 76_000_000)}
        )
        row = dialog.rows["tiny"]
        assert not row.download_button.isVisibleTo(dialog)
        assert row.delete_button.isEnabled()
        assert row.badge.text() == "Downloaded"
        assert row.badge.isVisibleTo(dialog)
        assert row.size_label.text() == "76 MB"

    def test_assignment_is_reported_but_not_offered(self):
        """Set Active belongs to Model Manager; this window only shows usage."""
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)},
            active_model="base",
        )
        row = dialog.rows["base"]
        assert not row.set_active_button.isVisibleTo(dialog)
        assert row.usage_label.text() == "Dictation"
        assert row.usage_label.isVisibleTo(dialog)
        assert not dialog.rows["tiny"].usage_label.isVisibleTo(dialog)

    def test_usage_chip_combines_both_modes(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)},
            active_model="base",
            meeting_model="base",
        )
        assert dialog.rows["base"].usage_label.text() == "Dictation · Meetings"

    def test_loaded_model_delete_is_disabled(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)},
            loaded_model="base",
        )
        row = dialog.rows["base"]
        assert not row.delete_button.isEnabled()
        assert "In use" in row.delete_button.toolTip()

    def test_refresh_moves_delete_lock_when_loaded_model_changes(self):
        """After a Set Active reload, Delete must follow the newly loaded model."""
        loaded = {"name": "base"}
        dialog, _values = self._make_dialog(
            cached={
                BASE_REPO: _cached(BASE_REPO, 145_000_000),
                TINY_REPO: _cached(TINY_REPO, 76_000_000),
            },
            active_model="tiny",
            loaded_model="base",
        )
        dialog._get_loaded_model = lambda: loaded["name"]
        dialog.refresh()
        assert not dialog.rows["base"].delete_button.isEnabled()
        assert dialog.rows["tiny"].delete_button.isEnabled()

        loaded["name"] = "tiny"
        dialog.refresh()
        assert dialog.rows["base"].delete_button.isEnabled()
        assert not dialog.rows["tiny"].delete_button.isEnabled()

    def test_header_reports_count_disk_usage_and_folder(self):
        dialog, _values = self._make_dialog(
            cached={
                BASE_REPO: _cached(BASE_REPO, 145_000_000),
                TINY_REPO: _cached(TINY_REPO, 76_000_000),
            }
        )
        text = dialog.stats_label.text()
        assert text.startswith(f"2 of {len(dialog.rows)} speech models")
        assert "221 MB used" in text


class TestDownloadingState(_DialogTestCase):
    """Indeterminate download state: badge + one download at a time."""

    def test_downloading_row_and_other_downloads_blocked(self):
        dialog, _values = self._make_dialog()
        dialog.set_downloading("tiny")

        assert dialog.rows["tiny"].badge.text() == "Downloading…"
        assert not dialog.rows["tiny"].download_button.isEnabled()
        assert not dialog.rows["small"].download_button.isEnabled()

        dialog.finish_download("tiny", success=True)
        assert dialog.rows["small"].download_button.isEnabled()

    def test_failed_download_reports_in_message(self):
        dialog, _values = self._make_dialog()
        dialog.set_downloading("tiny")
        dialog.finish_download("tiny", success=False)
        assert "failed" in dialog.message_label.text()

    def test_download_progress_updates_row_and_footer(self):
        dialog, _values = self._make_dialog()
        dialog.set_downloading("tiny")
        dialog.set_download_progress("tiny", 40_000_000, 80_000_000)

        row = dialog.rows["tiny"]
        assert row.progress.isVisibleTo(dialog)
        assert row.progress.value() == 50
        assert "of" in row.size_label.text()
        assert "tiny" in dialog.message_label.text()


class TestEnvBlocked(_DialogTestCase):
    """HF_HUB_OFFLINE disables downloads but not deletion."""

    def test_banner_shown_and_downloads_disabled(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)},
            env_blocked=True,
        )
        assert dialog.env_banner.isVisibleTo(dialog)
        assert not dialog.rows["tiny"].download_button.isEnabled()
        assert dialog.rows["base"].delete_button.isEnabled()


class TestFilter(_DialogTestCase):
    """Search and status filters hide rows and show the empty state."""

    def test_filter_matches_name_and_repo(self):
        dialog, _values = self._make_dialog()
        dialog.filter_edit.setText("tiny")
        assert dialog.rows["tiny"].isVisibleTo(dialog)
        assert dialog.rows["tiny.en"].isVisibleTo(dialog)
        assert not dialog.rows["base"].isVisibleTo(dialog)

    def test_no_match_shows_empty_state(self):
        dialog, _values = self._make_dialog()
        dialog.filter_edit.setText("no-such-model")
        assert dialog.empty_label.isVisibleTo(dialog)
        dialog.filter_edit.setText("")
        assert not dialog.empty_label.isVisibleTo(dialog)

    @pytest.mark.parametrize("status, base_shown, tiny_shown", [
        ("downloaded", True, False),
        ("not_downloaded", False, True),
        ("all", True, True),
    ])
    def test_status_filter_shows_matching_rows(self, status, base_shown, tiny_shown):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        _pick(dialog.status_filter_combo, status)
        assert dialog.rows["base"].isVisibleTo(dialog) is base_shown
        assert dialog.rows["tiny"].isVisibleTo(dialog) is tiny_shown

    def test_status_filter_combines_with_search(self):
        dialog, _values = self._make_dialog(
            cached={
                BASE_REPO: _cached(BASE_REPO, 145_000_000),
                TINY_REPO: _cached(TINY_REPO, 76_000_000),
            }
        )
        _pick(dialog.status_filter_combo, "downloaded")
        dialog.filter_edit.setText("tiny")
        assert dialog.rows["tiny"].isVisibleTo(dialog)
        assert not dialog.rows["base"].isVisibleTo(dialog)
        assert not dialog.rows["tiny.en"].isVisibleTo(dialog)

    # Parakeet has two runtimes only on Windows and Linux (MLX alone on a Mac).
    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_engine_rail_shows_one_family_and_hides_row_engine_badge(self, _platform):
        dialog, _values = self._make_dialog()
        dialog.select_rail("qwen")
        assert dialog.rows["qwen-0.6b"].isVisibleTo(dialog)
        assert not dialog.rows["qwen-0.6b"].engine_badge.isVisibleTo(dialog)
        assert not dialog.rows["parakeet-v3"].isVisibleTo(dialog)
        assert not dialog.rows["base"].isVisibleTo(dialog)

        # Multi-runtime families (Parakeet on Win/Linux) show per-row runtime badges.
        dialog.select_rail("parakeet")
        assert dialog.rows["parakeet-v3"].isVisibleTo(dialog)
        assert dialog.rows["parakeet-unified-en"].isVisibleTo(dialog)
        assert dialog.rows["parakeet-v3"].engine_badge.isVisibleTo(dialog)
        assert dialog.rows["parakeet-v3"].engine_badge.text() == "NeMo-Speech"
        assert dialog.rows["parakeet-unified-en"].engine_badge.text() == "transcribe.cpp"

    def test_engine_rail_whisper_covers_distilled_checkpoints(self):
        dialog, _values = self._make_dialog()
        dialog.select_rail("local_whisper")
        whisper_rows = [
            name for name, row in dialog.rows.items() if row.isVisibleTo(dialog)
        ]
        assert "base" in whisper_rows
        assert any(name.startswith("distil-") for name in whisper_rows)
        assert not any(name.startswith(("parakeet", "qwen", "nemotron", "moonshine")) for name in whisper_rows)

    def test_engine_rail_lists_every_backend_once(self):
        from services.local_asr.catalog import supported_families
        dialog, _values = self._make_dialog()
        family_keys = [
            key for key in dialog._rail_items if key not in ("all", "installed", "components")
        ]
        expected = list(supported_families())
        assert family_keys == expected
        # Active engine from _make_dialog is local_whisper -> "whisper" family.
        assert dialog.current_rail_key() == "whisper"

    # Moonshine runs on Windows and macOS only; there is no Linux runtime.
    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_engine_rail_combines_with_status_and_search(self, _platform):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        dialog.select_rail("moonshine")
        _pick(dialog.status_filter_combo, "not_downloaded")
        assert dialog.rows["moonshine-small"].isVisibleTo(dialog)
        assert dialog.rows["moonshine-medium"].isVisibleTo(dialog)
        assert not dialog.rows["base"].isVisibleTo(dialog)
        dialog.filter_edit.setText("medium")
        assert dialog.rows["moonshine-medium"].isVisibleTo(dialog)
        assert not dialog.rows["moonshine-small"].isVisibleTo(dialog)
        assert not dialog.rows["medium"].isVisibleTo(dialog)
        _pick(dialog.status_filter_combo, "downloaded")
        assert dialog.empty_label.isVisibleTo(dialog)
        assert dialog.show_all_engines_button.isVisibleTo(dialog)

    def test_engine_rail_all_and_installed_show_engine_badges(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        dialog.select_rail("all")
        assert all(row.isVisibleTo(dialog) for row in dialog.rows.values())
        assert dialog.rows["base"].engine_badge.isVisibleTo(dialog)
        assert dialog.rows["base"].engine_badge.text() == "faster-whisper"

        dialog.select_rail("installed")
        assert dialog.rows["base"].isVisibleTo(dialog)
        assert dialog.rows["base"].engine_badge.isVisibleTo(dialog)
        assert not dialog.rows["tiny"].isVisibleTo(dialog)
        assert not dialog.status_filter_combo.isVisibleTo(dialog)


class TestSorting(_DialogTestCase):
    """Built-in sort choices make common catalog scans one step."""

    @staticmethod
    def _row_order(dialog):
        order = []
        for index in range(dialog.list_layout.count()):
            widget = dialog.list_layout.itemAt(index).widget()
            if widget in dialog.rows.values():
                order.append(widget.model_name)
        return order

    def test_default_keeps_assigned_model_in_place(self):
        """Recommended sort must not pin the assigned model to the top."""
        from config import parakeet_mlx_supported
        dialog, _values = self._make_dialog(active_model="medium")
        assert self._row_order(dialog)[0] == ("parakeet-v3-mlx" if parakeet_mlx_supported() else "tiny")

    @pytest.mark.parametrize("supported,platform_tag,first", [
        (True, "darwin_arm64", "parakeet-v3-mlx"),
        (False, "win_amd64", "tiny"),
    ])
    def test_recommended_sort_prefers_mlx_only_on_supported_macs(self, monkeypatch, supported, platform_tag, first):
        monkeypatch.setattr(dialog_module, "parakeet_mlx_supported", lambda: supported)
        monkeypatch.setattr("services.update.components.current_platform_tag", lambda: platform_tag)
        dialog, _values = self._make_dialog()
        assert self._row_order(dialog)[0] == first

    def test_downloaded_first_groups_cached_models(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        _pick(dialog.sort_combo, "downloaded")
        assert self._row_order(dialog)[0] == "base"

    def test_smallest_first_uses_catalog_estimates(self):
        dialog, _values = self._make_dialog(active_model="medium")
        _pick(dialog.sort_combo, "size")
        assert self._row_order(dialog)[0] == "tiny"

    def test_name_sort_is_alphabetical(self):
        dialog, _values = self._make_dialog()
        _pick(dialog.sort_combo, "name")
        order = self._row_order(dialog)
        assert order == sorted(order, key=str.casefold)

    def test_backend_sort_keeps_each_family_contiguous(self):
        """Families follow the Engine Rail ordering."""
        dialog, _values = self._make_dialog(active_model="medium")
        dialog.select_rail("all")
        _pick(dialog.sort_combo, "backend")
        backends = [dialog.rows[name].backend for name in self._row_order(dialog)]
        first_seen = list(dict.fromkeys(backends))
        assert first_seen == list(dialog_module._engine_order())
        assert backends == sorted(backends, key=first_seen.index)
        # Inside a family the recommended order still applies.
        whisper_order = [name for name in self._row_order(dialog) if dialog.rows[name].backend == "local_whisper"]
        assert whisper_order[0] == "tiny"


class TestActions(_DialogTestCase):
    """Row actions route through the dialog callbacks."""

    def test_download_click_invokes_callback(self):
        dialog, _values = self._make_dialog()
        requested = []
        dialog.on_download_requested = requested.append
        dialog.rows["tiny"].download_button.click()
        assert requested == ["tiny"]

    def test_delete_confirm_default_no_does_nothing(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        requested = []
        dialog.on_delete_requested = requested.append
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ):
            dialog.rows["base"].delete_button.click()
        assert requested == []

    def test_delete_confirm_yes_invokes_callback(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        requested = []
        dialog.on_delete_requested = requested.append
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
        ):
            dialog.rows["base"].delete_button.click()
        assert requested == ["base"]

    def test_delete_result_is_reported_in_the_message_line(self):
        dialog, _values = self._make_dialog()
        dialog.show_delete_result("base", success=False, error="locked")
        assert "locked" in dialog.message_label.text()


class TestInspector(_DialogTestCase):
    """The side inspector replaced the separate Model Details dialog."""

    def test_inspector_is_hidden_until_a_model_is_selected(self):
        dialog, _values = self._make_dialog()
        assert not dialog.inspector.isVisibleTo(dialog)
        assert not dialog.inspector_name.isVisibleTo(dialog)
        assert not dialog.inspector_repo_button.isVisibleTo(dialog)
        assert "Select a model" in dialog.inspector_empty.text()

    def test_selecting_a_row_shows_its_bundled_profile(self):
        dialog, _values = self._make_dialog()
        dialog.select_model("base")

        assert dialog.inspector_name.text() == "base"
        assert dialog.inspector_repo_button.isVisibleTo(dialog)
        assert dialog.inspector_description.text()
        assert dialog.fact_labels["Repository"].text() == BASE_REPO
        assert dialog.fact_labels["Local format"].text()
        assert dialog.inspector_tradeoffs.text().startswith("•")

    # Fourier 2B is offered on Windows x64 and Linux x86-64 only.
    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_a_noncommercial_model_warns_before_download(self, _platform):
        dialog, _values = self._make_dialog()
        dialog.select_model("fourier-2b")
        assert dialog.inspector_notice.isVisibleTo(dialog)
        assert "Noncommercial use only" in dialog.inspector_notice.text()
        assert "license from Oruk" in dialog.inspector_notice.text()
        dialog.select_model("parakeet-v3")
        assert not dialog.inspector_notice.isVisibleTo(dialog)

    def test_tag_pill_shows_its_full_text_under_the_theme(self):
        """The themed pill pads the label; that padding must not clip the text."""
        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            dialog.show()
            dialog.select_model("parakeet-v3")
            self.app.processEvents()

            tags = dialog.inspector_tags
            assert tags.text()
            assert QLabel.text(tags) == tags.text()
            assert (
                tags.contentsRect().width()
                >= tags.fontMetrics().horizontalAdvance(tags.text())
            )
        finally:
            self.app.setStyleSheet(previous_stylesheet)

    def test_source_links_never_paint_over_each_other(self):
        """Three themed link buttons cannot share the 300 px column: they wrap."""
        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            dialog.show()
            for name in ("base", "moonshine-small"):  # "Hugging Face" and "Repository" labels
                dialog.select_model(name)
                self.app.processEvents()
                buttons = [
                    dialog.inspector_repo_button,
                    dialog.inspector_origin_button,
                    dialog.inspector_license_button,
                ]
                for index, first in enumerate(buttons):
                    for second in buttons[index + 1:]:
                        assert not first.geometry().intersects(second.geometry()), (
                            name, first.text(), second.text()
                        )
                for button in buttons:
                    assert button.width() >= button.sizeHint().width(), (name, button.text())
                    assert button.isVisibleTo(dialog)
        finally:
            self.app.setStyleSheet(previous_stylesheet)

    def test_profile_text_fits_the_scroll_area_for_every_model(self):
        """Horizontal scrolling is off: any text wider than the viewport is cut off."""
        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            dialog.resize(1000, 700)
            dialog.show()
            scroll = dialog.inspector_detail_scroll
            # A custom model shows its folder; that, and a commit hash, have nowhere to wrap.
            folder = "D:" + "\\models\\a-very-long-unbroken-model-folder-name-without-dashes_or_spaces"
            for name in dialog.rows:
                dialog.select_model(name)
                dialog.fact_labels["Origin"].setText(folder)
                self.app.processEvents()
                content = scroll.widget()
                assert content.width() == scroll.viewport().width(), name
                for label in content.findChildren(QLabel):
                    if label.isVisibleTo(content) and label.text():
                        # Its own width, not the widest word's, is what the text wraps at.
                        assert label.minimumSizeHint().width() <= label.width(), (name, label.text())
                        assert label.geometry().right() <= content.width(), (name, label.text())
        finally:
            self.app.setStyleSheet(previous_stylesheet)

    def test_row_click_signal_selects_that_model(self):
        dialog, _values = self._make_dialog()
        dialog.rows["small"].details_requested.emit("small")

        assert dialog.inspector_name.text() == "small"
        assert dialog.rows["small"].property("selected")
        assert not dialog.rows["base"].property("selected")

    def test_auto_has_no_profile_to_show(self):
        dialog, _values = self._make_dialog()
        dialog.select_model("auto")
        assert not dialog.inspector.isVisibleTo(dialog)
        assert not dialog.inspector_name.isVisibleTo(dialog)

    def test_inspector_reports_the_selected_model_usage(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)},
            active_model="base",
        )
        dialog.select_model("base")
        dialog.refresh()
        assert dialog.inspector_usage.text() == "Dictation"
        assert dialog.inspector_usage.isVisibleTo(dialog)

    def test_representative_profiles_render_expected_facts(self):
        dialog, _values = self._make_dialog()
        expected = {
            "base": ("OpenAI Whisper", "74 million", "Multilingual"),
            "base.en": ("OpenAI Whisper", "74 million", "English only"),
            "distil-large-v3": ("Distil-Whisper", "756 million", "English only"),
            "turbo": ("OpenAI Whisper", "809 million", "Multilingual"),
        }
        for model_name, (family, parameters, languages) in expected.items():
            dialog.select_model(model_name)
            assert dialog.fact_labels["Family"].text() == family, model_name
            assert dialog.fact_labels["Parameters"].text() == parameters, model_name
            assert dialog.fact_labels["Languages"].text() == languages, model_name
            assert "CTranslate2" in dialog.fact_labels["Local format"].text()
            assert dialog.fact_labels["License"].text() == "MIT"

    def test_profile_needs_no_network_under_the_hf_override(self):
        with (
            patch.dict(os.environ, {"HF_HUB_OFFLINE": "1"}),
            patch(
                "huggingface_hub.HfApi",
                side_effect=AssertionError("network metadata must not be requested"),
            ) as hf_api,
        ):
            dialog, _values = self._make_dialog()
            dialog.select_model("tiny")

        assert dialog.fact_labels["Origin"].text() == "openai/whisper-tiny"
        hf_api.assert_not_called()

    def test_repository_links_open_the_bundled_urls(self):
        dialog, _values = self._make_dialog()
        dialog.select_model("base")
        opened = []
        with patch.object(
            dialog_module.QDesktopServices,
            "openUrl",
            side_effect=lambda url: opened.append(url.toString()),
        ):
            dialog.inspector_repo_button.click()
            dialog.inspector_origin_button.click()
        assert opened[0].endswith(BASE_REPO)
        assert opened[1].startswith("http")


class TestRowActivation(_DialogTestCase):
    """Selecting a row must stay separate from its actions."""

    def test_row_body_click_selects_the_model(self):
        row = ModelRowWidget("base")
        row.resize(720, 64)
        row.show()
        requested = []
        row.details_requested.connect(requested.append)

        QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))

        assert requested == ["base"]
        row.close()

    def test_enter_and_space_select_the_model(self):
        row = ModelRowWidget("tiny")
        requested = []
        row.details_requested.connect(requested.append)

        QTest.keyClick(row, Qt.Key.Key_Return)
        QTest.keyClick(row, Qt.Key.Key_Space)

        assert requested == ["tiny", "tiny"]

    def test_action_buttons_do_not_select_the_model(self):
        row = ModelRowWidget("small")
        selected = []
        downloads = []
        deletes = []
        row.details_requested.connect(selected.append)
        row.download_clicked.connect(downloads.append)
        row.delete_clicked.connect(deletes.append)

        row.download_button.click()
        row.delete_button.click()

        assert downloads == ["small"]
        assert deletes == ["small"]
        assert selected == []


class TestBatchSelection(_DialogTestCase):
    """Multi-model selection: checkboxes, running total, confirmation."""

    def test_uncached_rows_offer_selection_cached_do_not(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        assert dialog.rows["tiny"].select_checkbox.isVisibleTo(dialog)
        assert not dialog.rows["base"].select_checkbox.isVisibleTo(dialog)

    def test_toggling_updates_summary_and_button(self):
        dialog, _values = self._make_dialog()
        dialog.rows["tiny"].select_checkbox.setChecked(True)
        assert "1 selected" in dialog.selection_summary.text()
        assert "~76 MB" in dialog.selection_summary.text()
        assert dialog.download_selected_button.text() == "Download 1 model…"

        dialog.rows["base"].select_checkbox.setChecked(True)
        assert "2 selected" in dialog.selection_summary.text()
        assert "~221 MB" in dialog.selection_summary.text()
        assert dialog.download_selected_button.text() == "Download 2 models…"

    def test_clear_empties_the_selection(self):
        dialog, _values = self._make_dialog()
        dialog.rows["tiny"].select_checkbox.setChecked(True)
        dialog._on_clear_selection_clicked()
        assert not dialog.rows["tiny"].select_checkbox.isChecked()
        assert dialog.selection_summary.text() == "Tick models to download several at once"
        assert not dialog.download_selected_button.isEnabled()
        assert dialog.download_selected_button.toolTip() == "Tick the models to download first"

        dialog.rows["tiny"].select_checkbox.setChecked(True)
        assert dialog.download_selected_button.isEnabled()
        assert dialog.download_selected_button.toolTip() == ""

    def test_disabled_download_selected_looks_disabled(self):
        """#primaryButton's accent fill outranked QPushButton:disabled."""
        previous_stylesheet = self.app.styleSheet()
        self.app.setStyleSheet(ThemeManager().stylesheet)
        try:
            dialog, _values = self._make_dialog()
            button = dialog.download_selected_button
            dialog.resize(1100, 700)
            dialog.show()
            dialog.rows["tiny"].select_checkbox.setChecked(True)
            self.app.processEvents()
            enabled = button.grab().toImage().pixelColor(button.width() // 2, 4)

            dialog._on_clear_selection_clicked()
            self.app.processEvents()
            assert not button.isEnabled()
            disabled = button.grab().toImage().pixelColor(button.width() // 2, 4)
            dialog.close()
        finally:
            self.app.setStyleSheet(previous_stylesheet)

        assert enabled.blue() > enabled.red() + 60  # the accent fill
        assert abs(disabled.blue() - disabled.red()) < 40  # a muted surface

    def test_select_all_checks_only_missing_models(self):
        dialog, _values = self._make_dialog(
            cached={BASE_REPO: _cached(BASE_REPO, 145_000_000)}
        )
        dialog._on_select_all_clicked()
        assert dialog.rows["tiny"].select_checkbox.isChecked()
        assert not dialog.rows["base"].select_checkbox.isChecked()

    def test_download_selected_confirms_and_requests_in_catalog_order(self):
        requested = []
        dialog, _values = self._make_dialog()
        dialog.on_batch_download_requested = requested.append
        dialog.rows["base"].select_checkbox.setChecked(True)
        dialog.rows["tiny"].select_checkbox.setChecked(True)

        with patch.object(
            BatchDownloadDialog,
            "exec",
            return_value=QDialog.DialogCode.Accepted,
        ):
            dialog.download_selected_button.click()

        assert requested == [["tiny", "base"]]

    def test_canceled_confirmation_requests_nothing(self):
        requested = []
        dialog, _values = self._make_dialog()
        dialog.on_batch_download_requested = requested.append
        dialog.rows["tiny"].select_checkbox.setChecked(True)

        with patch.object(
            BatchDownloadDialog,
            "exec",
            return_value=QDialog.DialogCode.Rejected,
        ):
            dialog.download_selected_button.click()

        assert requested == []

    def test_confirmation_lists_sizes_total_and_destination(self):
        box = BatchDownloadDialog(["tiny", "base"])
        assert "tiny  \u00b7  ~76 MB" in box.model_list_label.text()
        assert "base  \u00b7  ~145 MB" in box.model_list_label.text()
        assert box.total_label.text() == "Estimated total: ~221 MB"
        assert box.destination_path_label.text() == get_hf_cache_dir()
        assert box.notice_label.isHidden()

    def test_confirmation_repeats_a_models_license_notice(self):
        box = BatchDownloadDialog(["tiny", "fourier-2b"])
        assert not box.notice_label.isHidden()
        assert "Noncommercial use only" in box.notice_label.text()


class TestBatchLifecycle(_DialogTestCase):
    """Queue bookkeeping between begin_batch and finish_batch."""

    def test_begin_batch_locks_selection_and_downloads(self):
        dialog, _values = self._make_dialog()
        dialog.begin_batch(["tiny", "base"])

        assert dialog.stop_batch_button.isVisibleTo(dialog)
        assert not dialog.rows["small"].select_checkbox.isEnabled()
        assert not dialog.rows["small"].download_button.isEnabled()
        assert not dialog.select_all_button.isEnabled()
        assert not dialog.download_all_button.isEnabled()

    def test_progress_counts_each_model(self):
        dialog, _values = self._make_dialog()
        dialog.begin_batch(["tiny", "base"])

        dialog.set_downloading("tiny")
        assert "Downloading model 1 of 2: tiny" in dialog.message_label.text()
        assert dialog.rows["base"].badge.text() == "Queued"

        dialog.finish_download("tiny", success=True)
        dialog.set_downloading("base")
        assert "Downloading model 2 of 2: base" in dialog.message_label.text()

    def test_finish_batch_summarizes_failures_and_unlocks(self):
        dialog, _values = self._make_dialog()
        dialog.begin_batch(["tiny", "base"])
        dialog.set_downloading("tiny")
        dialog.finish_download("tiny", success=True)
        dialog.set_downloading("base")
        dialog.finish_download("base", success=False)

        dialog.finish_batch(1, 2)

        assert "failed" in dialog.message_label.text()
        assert not dialog.stop_batch_button.isVisibleTo(dialog)
        assert dialog.rows["small"].download_button.isEnabled()
        assert dialog.select_all_button.isEnabled()

    def test_stopped_queue_is_reported(self):
        dialog, _values = self._make_dialog()
        dialog.begin_batch(["tiny", "base", "small"])
        dialog.set_downloading("tiny")
        dialog.finish_download("tiny", success=True)

        dialog.finish_batch(1, 3)

        assert "Stopped" in dialog.message_label.text()
        assert not dialog.stop_batch_button.isVisibleTo(dialog)

    def test_single_download_message_is_unchanged(self):
        dialog, _values = self._make_dialog()
        dialog.set_downloading("tiny")
        assert 'Downloading "tiny"' in dialog.message_label.text()
        assert not dialog.stop_batch_button.isVisibleTo(dialog)

    def test_env_blocked_disables_selection_actions(self):
        dialog, _values = self._make_dialog(env_blocked=True)
        assert not dialog.rows["tiny"].select_checkbox.isEnabled()
        assert not dialog.select_all_button.isEnabled()
        assert not dialog.download_all_button.isEnabled()
        assert not dialog.download_selected_button.isEnabled()


class TestComponents(_DialogTestCase):
    """Optional components install from this window, not from Settings."""

    @staticmethod
    def _info(state, download_bytes=0, reason=""):
        return ComponentInfo(
            component_id="gpu-accel",
            display_name="GPU Acceleration",
            summary="CUDA runtime",
            state=state,
            installed_version=None,
            available_version="test",
            download_bytes=download_bytes,
            install_bytes=0,
            reason=reason,
        )

    def test_missing_component_has_enabled_install_button(self):
        row = ComponentRowWidget("gpu-accel")
        row.update_state(
            self._info(ComponentState.NOT_INSTALLED, download_bytes=1_000_000),
            installing=False,
        )

        assert not row.install_button.isHidden()
        assert row.install_button.isEnabled()
        assert row.install_button.text() == "Install"

    def test_remove_waits_a_moment_where_install_just_was(self):
        """Remove lands under the pointer when an install ends; a double-click must miss it."""
        with patch.object(ComponentRowWidget, "REMOVE_GUARD_MS", 40):
            row = ComponentRowWidget("gpu-accel")
        removes = []
        row.remove_clicked.connect(removes.append)
        row.update_state(
            self._info(ComponentState.NOT_INSTALLED, download_bytes=1_000_000),
            installing=True,
        )
        row.update_state(self._info(ComponentState.INSTALLED), installing=False)

        assert not row.remove_button.isHidden()
        assert not row.remove_button.isEnabled()
        row.remove_button.click()
        # A refresh during the pause doesn't cut it short.
        row.update_state(self._info(ComponentState.INSTALLED), installing=False)
        assert not row.remove_button.isEnabled()
        assert removes == []

        for _ in range(200):
            if row.remove_button.isEnabled():
                break
            QTest.qWait(10)
        assert row.remove_button.isEnabled()
        row.remove_button.click()
        assert removes == ["gpu-accel"]

    def test_remove_is_ready_at_once_for_a_component_already_installed(self):
        row = ComponentRowWidget("gpu-accel")
        row.update_state(self._info(ComponentState.INSTALLED), installing=False)

        assert row.remove_button.isEnabled()
        assert ComponentRowWidget.REMOVE_GUARD_MS == 600

    def test_existing_cuda_setup_is_not_reported_missing(self):
        row = ComponentRowWidget("gpu-accel")
        row.update_state(
            self._info(
                ComponentState.EXTERNAL,
                reason="CUDA libraries are already available.",
            ),
            installing=False,
        )

        assert row.badge.text() == "Available"
        assert row.size_label.text() == "Existing setup"
        assert row.install_button.isHidden()
        assert row.remove_button.isHidden()

    def test_component_progress_and_result_reach_the_row_and_message(self):
        dialog, _values = self._make_dialog()
        if not dialog._component_rows:
            pytest.skip("no installable components on this platform")
        component_id = next(iter(dialog._component_rows))

        dialog.set_component_progress(component_id, "Downloading", 1, 2)
        dialog.finish_component_install(component_id, True, "Installed")

        assert dialog.message_label.text() == "Installed"

    def test_component_removal_asks_before_deleting(self):
        dialog, _values = self._make_dialog()
        if not dialog._component_rows:
            pytest.skip("no installable components on this platform")
        component_id = next(iter(dialog._component_rows))
        requested = []
        dialog.component_remove_requested.connect(requested.append)

        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No
        ):
            dialog._confirm_component_removal(component_id)
        assert requested == []

        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes
        ):
            dialog._confirm_component_removal(component_id)
        assert requested == [component_id]

    def test_row_click_opens_the_component_profile(self):
        dialog, _values = self._make_dialog()
        if not dialog._component_rows:
            pytest.skip("no installable components on this platform")
        component_id = next(iter(dialog._component_rows))
        opened = []

        original_init = ComponentDetailsDialog.__init__

        def _init(self, requested_id, parent=None):
            opened.append(requested_id)
            original_init(self, requested_id, parent)

        with (
            patch.object(ComponentDetailsDialog, "__init__", _init),
            patch.object(ComponentDetailsDialog, "exec", return_value=0),
        ):
            dialog._component_rows[component_id].details_requested.emit(
                component_id
            )

        assert opened == [component_id]
        assert not dialog._component_rows[component_id].property("selected")

    def test_component_body_click_requests_details(self):
        row = ComponentRowWidget("gpu-accel")
        row.resize(720, 72)
        row.show()
        requested = []
        row.details_requested.connect(requested.append)

        QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=QPoint(5, 5))

        assert requested == ["gpu-accel"]
        row.close()

    def test_enter_and_space_open_component_details(self):
        row = ComponentRowWidget("meeting-agent")
        requested = []
        row.details_requested.connect(requested.append)

        QTest.keyClick(row, Qt.Key.Key_Return)
        QTest.keyClick(row, Qt.Key.Key_Space)

        assert requested == ["meeting-agent", "meeting-agent"]

    def test_action_buttons_do_not_open_component_details(self):
        row = ComponentRowWidget("gpu-accel")
        selected = []
        installs = []
        removes = []
        row.details_requested.connect(selected.append)
        row.install_clicked.connect(installs.append)
        row.remove_clicked.connect(removes.append)
        row.update_state(
            self._info(ComponentState.BROKEN, download_bytes=1_000_000),
            installing=False,
        )

        row.install_button.click()
        row.remove_button.click()

        assert installs == ["gpu-accel"]
        assert removes == ["gpu-accel"]
        assert selected == []

    def test_bundled_component_row_shows_included_without_install_or_remove(self):
        row = ComponentRowWidget("asr-transcribe")
        row.update_state(
            self._info(ComponentState.BUNDLED, download_bytes=25_000_000),
            installing=False,
        )

        assert row.badge.text() == "Included"
        assert row.size_label.text() == "Included with OpenWhisper"
        assert row.install_button.isHidden()
        assert row.remove_button.isHidden()

    def test_component_profile_renders_bundled_facts_and_links(self):
        details = get_component_details(ComponentId.MEETING_AGENT)
        popup = ComponentDetailsDialog(ComponentId.MEETING_AGENT)
        opened = []
        with patch.object(
            component_dialog_module.QDesktopServices,
            "openUrl",
            side_effect=lambda url: opened.append(url.toString()),
        ):
            popup.source_button.click()
            popup.origin_button.click()

        assert popup.name_label.text() == details.display_name
        assert popup.description_label.text() == details.description
        assert popup.fact_labels["Origin"].text() == details.origin_name
        assert popup.fact_labels["Payload"].text()
        assert popup.tradeoffs_label.text().startswith("•")
        assert popup.source_button.toolTip() == details.source_url
        assert popup.origin_button.toolTip() == details.origin_url
        assert opened == [details.source_url, PI_HOME_URL]
        popup.close()

    def test_component_profile_hides_duplicate_link_button(self):
        details = get_component_details("asr-qwen")
        assert details.origin_url == details.source_url
        popup = ComponentDetailsDialog("asr-qwen")

        assert not popup.source_button.isHidden()
        assert popup.origin_button.isHidden()
        assert popup.source_button.toolTip() == details.source_url
        popup.close()

        distinct = ComponentDetailsDialog(ComponentId.MEETING_AGENT)
        assert not distinct.origin_button.isHidden()
        distinct.close()


class TestSectionRail(_DialogTestCase):
    """Models and components are separated cleanly by the left Engine Rail."""

    def _components_dialog(self):
        dialog, values = self._make_dialog()
        if not dialog._component_rows:
            pytest.skip("no installable components on this platform")
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_components_are_not_in_the_model_list(self):
        dialog = self._components_dialog()
        for row in dialog._component_rows.values():
            assert dialog.components_section.isAncestorOf(row)
            assert not dialog.library_scroll_area.isAncestorOf(row)

    def test_opens_on_active_engine_and_rail_switches_to_components(self):
        dialog = self._components_dialog()
        assert dialog.current_rail_key() == "whisper"
        assert dialog.models_section.isVisible() and not dialog.components_section.isVisible()
        dialog._rail_items["components"].click()
        assert dialog.current_rail_key() == "components"
        assert dialog.components_section.isVisible() and not dialog.models_section.isVisible()
        # Every component is on screen at once, not behind a scroll.
        first = next(iter(dialog._component_rows.values()))
        assert first.isVisibleTo(dialog)

    def test_rail_counts_reflect_downloaded_and_installed_totals(self):
        dialog = self._components_dialog()
        assert dialog._rail_items["all"].count_label.text() == f"0/{len(dialog.rows)}"
        assert dialog._rail_items["installed"].count_label.text() == "0"
        comp_count = dialog._rail_items["components"].count_label.text()
        assert f"/{len(dialog._component_rows)}" in comp_count

    def test_an_available_update_is_visible_from_the_rail(self):
        dialog = self._components_dialog()
        target = next(iter(dialog._component_rows))
        real = component_coordinator.describe

        def describe_with(updating):
            def describe(cid):
                info = real(cid)
                state = (ComponentState.UPDATE_AVAILABLE if cid in updating
                         else ComponentState.INSTALLED)
                return ComponentInfo(
                    cid, info.display_name, info.summary, state,
                    "1", "2", info.download_bytes, info.install_bytes,
                )
            return describe

        # Pinned for every component, so the real machine's state can't change the count.
        with patch.object(component_coordinator, "describe", describe_with(set())):
            dialog.refresh_components()
        assert not dialog._rail_items["components"].count_label.property("attention")
        assert "update" not in dialog._rail_items["components"].toolTip()
        with patch.object(component_coordinator, "describe", describe_with({target})):
            dialog.refresh_components()
        assert dialog._rail_items["components"].count_label.property("attention") is True
        assert "1 update available" in dialog._rail_items["components"].toolTip()
        with patch.object(component_coordinator, "describe", describe_with(set(dialog._component_rows))):
            dialog.refresh_components()
        assert f"{len(dialog._component_rows)} updates available" in dialog._rail_items["components"].toolTip()

    def test_deep_links_switch_to_the_rail_item_that_has_what_they_want(self):
        dialog = self._components_dialog()
        component_id = next(iter(dialog._component_rows))
        dialog.focus_component(component_id)
        assert dialog.current_rail_key() == "components" and dialog.components_section.isVisible()
        assert dialog._component_rows[component_id].property("selected")
        dialog.show_backend("parakeet")
        assert dialog.current_rail_key() == "parakeet" and dialog.models_section.isVisible()
        dialog.focus_component(component_id)
        dialog.reveal_model("base")
        assert dialog.current_rail_key() == "whisper"
        assert dialog.models_section.isVisible()

    def test_a_platform_with_no_components_hides_extras_in_rail(self):
        with patch.object(component_coordinator, "list_components", return_value=[]):
            dialog, _values = self._make_dialog()
            dialog.show()
            self.app.processEvents()
        assert dialog._rail_items["components"].isHidden()
        assert dialog._rail_extras_label.isHidden()
        assert dialog.models_section.isVisible()


class TestInlineRuntimeControls(_DialogTestCase):
    """Per-engine Device/Quantization controls and inline runtime install states."""

    def test_whisper_device_and_quantization_persist_and_emit(self):
        dialog, values = self._make_dialog()
        dialog.select_rail("local_whisper")
        changed = []
        dialog.runtime_settings_changed.connect(lambda: changed.append(True))

        assert dialog.banner_controls_strip.isVisibleTo(dialog)
        assert dialog.engine_compute_combo.isVisibleTo(dialog)
        dialog.engine_compute_combo.setCurrentText("int8")
        assert values[SettingsKey.WHISPER_COMPUTE_TYPE] == "int8"

        dialog.engine_device_combo.setCurrentIndex(dialog.engine_device_combo.findData("cpu"))
        assert values[SettingsKey.WHISPER_DEVICE] == "cpu"
        assert len(changed) == 2

    # Moonshine runs on Windows and macOS only; there is no Linux runtime.
    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_optional_engine_device_persists_and_moonshine_is_cpu_only(self, _platform):
        dialog, values = self._make_dialog()
        dialog.select_rail("parakeet")
        assert dialog.banner_controls_strip.isVisibleTo(dialog)
        assert not dialog.engine_compute_combo.isVisibleTo(dialog)
        # Multi-runtime family offers the Runtime switcher (transcribe.cpp vs NeMo-Speech).
        if dialog.engine_runtime_combo.isVisibleTo(dialog):
            dialog.engine_runtime_combo.setCurrentIndex(
                dialog.engine_runtime_combo.findData("parakeet")
            )

        dialog.engine_device_combo.setCurrentIndex(dialog.engine_device_combo.findData("cpu"))
        assert values[SettingsKey.LOCAL_ASR_DEVICES]["parakeet"] == "cpu"

        dialog.select_rail("moonshine")
        assert dialog.engine_device_combo.currentData() == "cpu"
        assert not dialog.engine_device_combo.isEnabled()

        dialog.select_rail("all")
        assert not dialog.banner_controls_strip.isVisibleTo(dialog)

    def test_missing_runtime_box_installs_tracks_progress_and_finishes(self):
        dialog, _values = self._make_dialog()
        if "asr-nvidia-cpu" not in dialog._component_rows:
            pytest.skip("NVIDIA CPU runtime not published on this platform")
        dialog.select_rail("parakeet")
        if dialog.engine_runtime_combo.isVisibleTo(dialog):
            dialog.engine_runtime_combo.setCurrentIndex(
                dialog.engine_runtime_combo.findData("parakeet")
            )
        dialog.engine_device_combo.setCurrentIndex(dialog.engine_device_combo.findData("cpu"))

        missing = ComponentInfo(
            "asr-nvidia-cpu", "NVIDIA Speech CPU", "CPU runtime",
            ComponentState.NOT_INSTALLED, None, "1", 180_000_000, 300_000_000,
        )
        installed_calls = []
        cancel_calls = []
        dialog.component_install_requested.connect(installed_calls.append)
        dialog.component_cancel_requested.connect(cancel_calls.append)

        with patch.object(component_coordinator, "describe", return_value=missing), \
                patch.object(component_coordinator, "is_installing", return_value=False):
            dialog.refresh_components()
            assert dialog.banner_runtime_box.isVisibleTo(dialog)
            assert dialog.banner_runtime_box_button.text() == "Install engine"
            assert "required" in dialog.banner_runtime_box_title.text()

            dialog.banner_runtime_box_button.click()
            assert installed_calls == ["asr-nvidia-cpu"]
            assert dialog.banner_runtime_progress.isVisibleTo(dialog)
            assert dialog.banner_runtime_box_button.text() == "Cancel"

            dialog.set_component_progress("asr-nvidia-cpu", "Downloading", 90_000_000, 180_000_000)
            assert dialog.banner_runtime_progress.value() == 50
            assert "50%" in dialog.banner_runtime_box_title.text()

            dialog.banner_runtime_box_button.click()
            assert cancel_calls == ["asr-nvidia-cpu"]

        ready = ComponentInfo(
            "asr-nvidia-cpu", "NVIDIA Speech CPU", "CPU runtime",
            ComponentState.INSTALLED, "1", "1", 180_000_000, 300_000_000,
        )
        with patch.object(component_coordinator, "describe", return_value=ready), \
                patch.object(component_coordinator, "is_installing", return_value=False):
            dialog.finish_component_install("asr-nvidia-cpu", True, "Installed")
            assert not dialog.banner_runtime_box.isVisibleTo(dialog)
            assert dialog.banner_runtime_badge.isVisibleTo(dialog)
            assert "Ready" in dialog.banner_runtime_badge.text()


class TestEngineDualPivot(_DialogTestCase):
    """By Model / By Engine dual-pivot navigation, cross-family engine views, and badges."""

    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_pivot_switches_to_by_engine_and_lists_all_engine_models(self, _platform):
        dialog, values = self._make_dialog()
        dialog.show()
        self.app.processEvents()

        assert dialog.rail_mode() == "model"
        assert dialog.pivot_by_model_button.isChecked()
        assert not dialog.pivot_by_engine_button.isChecked()

        # Pivot to By Engine and focus transcribe.cpp.
        dialog.pivot_by_engine_button.click()
        assert dialog.rail_mode() == "engine"
        assert list(dialog._engine_rail_items) == [
            "transcribe_cpp", "nemo_speech", "faster_whisper", "moonshine",
        ]
        dialog.select_rail("transcribe_cpp")
        assert dialog.current_rail_key() == "engine:transcribe_cpp"
        assert dialog.banner_title.text() == "transcribe.cpp"
        assert ".gguf" in dialog.banner_device.text()
        assert not dialog.engine_runtime_combo.isVisibleTo(dialog)

        # Every transcribe.cpp model across Parakeet, Cohere, and Qwen appears together.
        visible = {name for name, row in dialog.rows.items() if row.isVisibleTo(dialog)}
        assert {
            "parakeet-unified-en", "parakeet-110m-en",
            "cohere-transcribe-2.0-nano", "cohere-transcribe-2.0",
            "qwen-0.6b", "qwen-1.7b", "fourier-2b",
        }.issubset(visible)
        assert "parakeet-v3" not in visible
        assert "base" not in visible

        # Rows inside a multi-family engine show clickable Family badges.
        assert dialog.rows["cohere-transcribe-2.0-nano"].engine_badge.text() == "Cohere Transcribe"
        assert dialog.rows["parakeet-unified-en"].engine_badge.text() == "Parakeet"

        # Device change in transcribe.cpp persists across all backends it powers.
        dialog.engine_device_combo.setCurrentIndex(dialog.engine_device_combo.findData("cpu"))
        saved_devices = values[SettingsKey.LOCAL_ASR_DEVICES]
        for bid in ("parakeet_unified", "cohere_transcribe", "qwen_asr"):
            assert saved_devices[bid] == "cpu"

    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_clicking_row_pills_pivots_between_engine_and_family_views(self, _platform):
        dialog, _values = self._make_dialog()
        dialog.show()
        self.app.processEvents()

        dialog.select_rail("all")
        assert dialog.rows["parakeet-unified-en"].engine_badge.text() == "transcribe.cpp"
        # Clicking the engine pill jumps to By Engine -> transcribe.cpp.
        dialog.rows["parakeet-unified-en"].engine_badge.clicked.emit()
        assert dialog.rail_mode() == "engine"
        assert dialog.current_rail_key() == "engine:transcribe_cpp"

        # Clicking the family pill jumps back to By Model -> cohere.
        dialog.rows["cohere-transcribe-2.0-nano"].engine_badge.clicked.emit()
        assert dialog.rail_mode() == "model"
        assert dialog.current_rail_key() == "cohere"

    @patch("services.update.components.current_platform_tag", return_value="win_amd64")
    def test_search_sort_and_inspector_use_real_engine_names(self, _platform):
        dialog, _values = self._make_dialog()
        dialog.show()
        self.app.processEvents()

        dialog.select_rail("all")
        dialog.filter_edit.setText("transcribe.cpp")
        assert dialog.rows["parakeet-unified-en"].isVisibleTo(dialog)
        assert dialog.rows["cohere-transcribe-2.0-nano"].isVisibleTo(dialog)
        assert not dialog.rows["base"].isVisibleTo(dialog)
        dialog.filter_edit.clear()

        # By engine sort groups rows contiguously by inference engine.
        from services.local_asr.catalog import engine_of
        _pick(dialog.sort_combo, "engine")
        ordered = [
            dialog.list_layout.itemAt(i).widget().model_name
            for i in range(dialog.list_layout.count())
            if dialog.list_layout.itemAt(i).widget() in dialog.rows.values()
        ]
        engines = [engine_of(dialog.rows[name].backend) for name in ordered]
        first_seen = list(dict.fromkeys(engines))
        assert engines == sorted(engines, key=first_seen.index)

        # Slide-over inspector displays the real inference engine.
        dialog.select_model("parakeet-unified-en")
        assert dialog.inspector_engine.text() == "transcribe.cpp"
        assert dialog.fact_labels["Engine"].text() == "transcribe.cpp"
        dialog.select_model("base")
        assert dialog.inspector_engine.text() == "faster-whisper"
        assert dialog.fact_labels["Engine"].text() == "faster-whisper"


@pytest.mark.parametrize("parented", [False, True])
def test_a_page_closed_mid_scan_is_not_held_by_the_worker(parented):
    # The worker used to emit on the page from its own thread, which raced
    # Settings closing; a parentless page it held could also be deleted there.
    QApplication.instance() or QApplication([])
    gate = threading.Event()

    def scan(max_age_seconds=None):
        gate.wait(5)
        return {}

    with patch.object(dialog_module, "scan_cached_models", side_effect=scan), \
            patch.object(dialog_module, "peek_cached_models", return_value={}), \
            patch.object(dialog_module, "settings_manager", InMemorySettings({})), \
            patch("services.local_asr.cache.inventory", return_value={}):
        parent = QWidget() if parented else None
        page = DownloadsPage(parent=parent, defer_build=True)
        page.refresh()
        workers = [t for t in threading.enumerate() if t.name == "downloads-cache-scan"]
        assert workers
        ref = weakref.ref(page)
        del page
        if parent is not None:
            parent.deleteLater()
            QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
            del parent
        gc.collect()
        assert ref() is None
        gate.set()
        for worker in workers:
            worker.join(5)
            assert not worker.is_alive()
        QApplication.processEvents()
