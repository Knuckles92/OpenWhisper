"""Qt tests for the Meeting tab knowledge-folder picker."""
import os
import tempfile
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from services.settings import SettingsKey, SettingsManager
from ui_qt.dialogs import settings_dialog as settings_dialog_module


class _DialogTestCase:
    @classmethod
    def setup_class(cls):
        cls.app = QApplication.instance() or QApplication([])


class TestKnowledgeFolderSettings(_DialogTestCase):
    def _open(self, isolated):
        return patch.object(
            settings_dialog_module, "settings_manager", isolated,
        ), patch.object(
            settings_dialog_module.history_manager, "set_retention",
        )

    def test_load_save_and_clear_round_trip(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = os.path.join(temp_dir, "vault")
            os.mkdir(folder)
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            isolated.save_all_settings({
                SettingsKey.MEETING_CONTEXT_FOLDER_ENABLED: True,
                SettingsKey.MEETING_CONTEXT_FOLDER_PATH: folder,
                SettingsKey.MEETING_WHISPER_MODEL: "tiny",
            })
            settings_patch, history_patch = self._open(isolated)
            with settings_patch, history_patch:
                dialog = settings_dialog_module.SettingsDialog()
                assert dialog.meeting_context_folder_check.isChecked()
                assert dialog.meeting_context_folder_path.text() == os.path.normpath(folder)
                dialog._clear_context_folder()
                assert not dialog.meeting_context_folder_check.isChecked()
                assert dialog.meeting_context_folder_path.text() == ""

            saved = isolated.load_all_settings()
            assert not saved[SettingsKey.MEETING_CONTEXT_FOLDER_ENABLED]
            assert saved[SettingsKey.MEETING_CONTEXT_FOLDER_PATH] == ""
            assert saved[SettingsKey.MEETING_WHISPER_MODEL] == "tiny"

    def test_browse_sets_path_and_enables_search(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            folder = os.path.join(temp_dir, "notes")
            os.mkdir(folder)
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            settings_patch, history_patch = self._open(isolated)
            with settings_patch, history_patch, patch.object(
                settings_dialog_module.QFileDialog,
                "getExistingDirectory",
                return_value=folder,
            ):
                dialog = settings_dialog_module.SettingsDialog()
                assert not dialog.meeting_context_folder_check.isChecked()
                dialog._browse_context_folder()
                assert dialog.meeting_context_folder_check.isChecked()
                assert dialog.meeting_context_folder_path.text() == os.path.normpath(folder)

            saved = isolated.load_all_settings()
            assert saved[SettingsKey.MEETING_CONTEXT_FOLDER_ENABLED]
            assert saved[SettingsKey.MEETING_CONTEXT_FOLDER_PATH] == os.path.normpath(folder)

    def test_saving_preserves_unrelated_meeting_keys(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            isolated = SettingsManager(os.path.join(temp_dir, "settings.json"))
            isolated.save_all_settings({
                SettingsKey.MEETING_WHISPER_MODEL: "tiny",
                SettingsKey.MEETING_LLM_PROVIDER: "openai",
                SettingsKey.MEETING_LLM_MODEL: "gpt-4o-mini",
            })
            settings_patch, history_patch = self._open(isolated)
            with settings_patch, history_patch:
                dialog = settings_dialog_module.SettingsDialog()
                dialog.meeting_context_folder_check.setChecked(True)
                dialog.meeting_context_folder_path.setText(
                    os.path.join(temp_dir, "missing-vault")
                )
                dialog.meeting_context_folder_path.editingFinished.emit()

            saved = isolated.load_all_settings()
            assert saved[SettingsKey.MEETING_WHISPER_MODEL] == "tiny"
            assert saved[SettingsKey.MEETING_LLM_PROVIDER] == "openai"
            assert saved[SettingsKey.MEETING_LLM_MODEL] == "gpt-4o-mini"
            assert saved[SettingsKey.MEETING_CONTEXT_FOLDER_ENABLED]
            assert os.path.isabs(saved[SettingsKey.MEETING_CONTEXT_FOLDER_PATH])


class TestCoverageGuardSettings(_DialogTestCase):
    _open = TestKnowledgeFolderSettings._open
    def test_guard_defaults_off_and_persists(self, tmp_path):
        isolated = SettingsManager(str(tmp_path / "settings.json"))
        settings_patch, history_patch = self._open(isolated)
        with settings_patch, history_patch:
            dialog = settings_dialog_module.SettingsDialog()
            assert not dialog.meeting_redecode_coverage_guard_check.isChecked()
            dialog.meeting_redecode_coverage_guard_check.setChecked(True)
            dialog.close()
            reopened = settings_dialog_module.SettingsDialog()
            assert reopened.meeting_redecode_coverage_guard_check.isChecked()
            reopened.meeting_redecode_coverage_guard_check.setChecked(False)
            reopened.close()
        assert isolated.load_all_settings()[SettingsKey.MEETING_REDECODE_COVERAGE_GUARD] is False

class TestReportViews(_DialogTestCase):
    _open = TestKnowledgeFolderSettings._open

    def test_turning_off_the_last_view_persists_ribbon_fallback(self, tmp_path):
        isolated = SettingsManager(str(tmp_path / "report-settings.json"))
        isolated.save_all_settings({
            SettingsKey.MEETING_REPORT_RIBBON: False,
            SettingsKey.MEETING_REPORT_BRIEF: True,
            SettingsKey.MEETING_REPORT_SIGNAL: False,
        })
        settings_patch, history_patch = self._open(isolated)
        with settings_patch, history_patch:
            dialog = settings_dialog_module.SettingsDialog(background_cache_scan=False)
            assert not dialog.meeting_report_ribbon_check.isChecked()
            dialog.meeting_report_brief_check.setChecked(False)
            assert dialog.meeting_report_ribbon_check.isChecked()
            assert dialog.meeting_report_ribbon_tile.property("checked") is True
            dialog.close()
        assert isolated.get(SettingsKey.MEETING_REPORT_RIBBON) is True
        assert isolated.get(SettingsKey.MEETING_REPORT_BRIEF) is False


class TestInsightReviewSettings(_DialogTestCase):
    _open = TestKnowledgeFolderSettings._open

    def test_explicit_typesafe_consent_and_settings_round_trip(self, tmp_path):
        from PyQt6.QtWidgets import QMessageBox
        isolated = SettingsManager(str(tmp_path / "review-settings.json"))
        settings_patch, history_patch = self._open(isolated)
        with settings_patch, history_patch:
            dialog = settings_dialog_module.SettingsDialog()
            assert not dialog.meeting_review_check.isChecked()
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
                dialog.meeting_review_check.setChecked(True)
            assert not dialog.meeting_review_check.isChecked()
            assert dialog.meeting_review_tile.property("checked") is False
            assert not isolated.load_all_settings().get(SettingsKey.MEETING_INSIGHT_REVIEW_CONSENT)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                dialog.meeting_review_check.setChecked(True)
            dialog.meeting_review_sensitivity.setCurrentIndex(1)
            dialog.close()
            with patch.object(QMessageBox, "question") as confirm:
                reopened = settings_dialog_module.SettingsDialog()
                confirm.assert_not_called()
            assert reopened.meeting_review_check.isChecked()
            assert reopened.meeting_review_sensitivity.currentData() == "thorough"
            reopened.meeting_review_check.setChecked(False)
            reopened.close()
        saved = isolated.load_all_settings()
        assert not saved[SettingsKey.MEETING_INSIGHT_REVIEW]
        assert saved[SettingsKey.MEETING_INSIGHT_REVIEW_CONSENT] == ""


class TestMeetingWebUiSettings(_DialogTestCase):
    _open = TestKnowledgeFolderSettings._open

    def test_web_ui_defaults_off_persists_and_updates_rail_value(self, tmp_path):
        from services.settings import MeetingServerBind
        from ui_qt.dialogs import settings_metadata

        assert (
            settings_metadata.CONTROL_DESTINATIONS["meeting_web_ui_check"]
            == "meeting_dashboard"
        )
        assert (
            settings_metadata.CONTROL_DESTINATIONS["meeting_web_ui_tile"]
            == "meeting_dashboard"
        )
        search_attrs = [
            attr for attr, _title, _desc in settings_metadata.PAGE_SEARCH_FIELDS["meeting_dashboard"]
        ]
        assert "meeting_web_ui_tile" in search_attrs

        rail_val = settings_dialog_module._meeting_dashboard_rail_value
        assert rail_val({}) == "Off"
        assert rail_val({SettingsKey.MEETING_WEB_UI_ENABLED: False}) == "Off"
        assert rail_val({SettingsKey.MEETING_WEB_UI_ENABLED: True}) == "Localhost"
        assert (
            rail_val(
                {
                    SettingsKey.MEETING_WEB_UI_ENABLED: True,
                    SettingsKey.MEETING_SERVER_BIND: MeetingServerBind.LAN,
                    SettingsKey.MEETING_SERVER_PORT: 0,
                }
            )
            == "LAN · auto"
        )
        assert (
            rail_val(
                {
                    SettingsKey.MEETING_WEB_UI_ENABLED: True,
                    SettingsKey.MEETING_SERVER_BIND: MeetingServerBind.LAN,
                    SettingsKey.MEETING_SERVER_PORT: 8765,
                }
            )
            == "LAN · 8765"
        )

        isolated = SettingsManager(str(tmp_path / "web-ui-settings.json"))
        settings_patch, history_patch = self._open(isolated)
        with settings_patch, history_patch:
            dialog = settings_dialog_module.SettingsDialog(background_cache_scan=False)
            assert not dialog.meeting_web_ui_check.isChecked()
            assert dialog.meeting_web_ui_tile.property("checked") is False

            dialog.meeting_web_ui_check.setChecked(True)
            assert dialog.meeting_web_ui_tile.property("checked") is True
            dialog.close()

            assert isolated.load_all_settings()[SettingsKey.MEETING_WEB_UI_ENABLED] is True

            reopened = settings_dialog_module.SettingsDialog(background_cache_scan=False)
            assert reopened.meeting_web_ui_check.isChecked()
            assert reopened.meeting_web_ui_tile.property("checked") is True
            reopened.meeting_web_ui_check.setChecked(False)
            assert reopened.meeting_web_ui_tile.property("checked") is False
            reopened.close()

        assert isolated.load_all_settings()[SettingsKey.MEETING_WEB_UI_ENABLED] is False
