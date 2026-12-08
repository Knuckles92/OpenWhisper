"""A settings manager a test puts in the app's place must not outlive the test."""
import sys
import types

import services.settings
from services.settings import SettingsKey, SettingsManager
from tests.fakes.settings import InMemorySettings, restore_settings_manager

LATE = "services._imported_late_by_a_test"


def _import_late(monkeypatch):
    """An app module imported now for the first time: it takes the manager by name."""
    module = types.ModuleType(LATE)
    exec("from services.settings import settings_manager", module.__dict__)
    monkeypatch.setitem(sys.modules, LATE, module)
    return module


def test_a_module_imported_under_a_stand_in_gets_the_apps_manager_back(monkeypatch, tmp_path):
    real = services.settings.settings_manager
    for stand_in in (SettingsManager(str(tmp_path / "host.json")), InMemorySettings()):
        loaded = frozenset(sys.modules) - {LATE}
        monkeypatch.setattr("services.settings.settings_manager", stand_in)
        module = _import_late(monkeypatch)
        assert module.settings_manager is stand_in
        assert restore_settings_manager(loaded) == [LATE]
        assert module.settings_manager is real


def test_a_module_already_imported_keeps_what_a_test_gave_it(monkeypatch, tmp_path):
    module = _import_late(monkeypatch)
    stand_in = SettingsManager(str(tmp_path / "host.json"))
    # Patched by name on a module already there: the test's own to undo.
    monkeypatch.setattr(module, "settings_manager", stand_in)
    assert restore_settings_manager(frozenset(sys.modules)) == []
    assert module.settings_manager is stand_in


def test_modules_outside_the_app_are_left_alone(monkeypatch):
    loaded = frozenset(sys.modules)
    theirs = object()
    other = types.ModuleType("somebody_elses")
    other.settings_manager = theirs
    monkeypatch.setitem(sys.modules, "somebody_elses", other)
    assert restore_settings_manager(loaded) == []
    assert other.settings_manager is theirs


def test_what_is_saved_is_what_a_late_module_reads_once_the_swap_is_over(monkeypatch, tmp_path):
    real = services.settings.settings_manager
    loaded = frozenset(sys.modules) - {LATE}
    monkeypatch.setattr(
        "services.settings.settings_manager", SettingsManager(str(tmp_path / "host.json")))
    module = _import_late(monkeypatch)
    monkeypatch.setattr("services.settings.settings_manager", real)
    restore_settings_manager(loaded)
    real.save_setting(SettingsKey.LOCAL_ASR_LANGUAGE, "ja")
    assert SettingsKey.LOCAL_ASR_LANGUAGE.read(module.settings_manager.load_all_settings()) == "ja"
