"""The signing transition is specific to existing users of packaged Mac apps."""

from types import SimpleNamespace

import pytest
from PyQt6.QtCore import QProcess
from PyQt6.QtWidgets import QPushButton, QWidget

from config import config
from services.settings import SettingsKey, SettingsManager
from ui_qt.utils.theme_manager import ThemeManager
from ui_qt.widgets import macos_signing_notice as notice
from ui_qt.widgets import tabbed_content as tabs
from ui_qt.widgets.setting_tile import InfoTile

SIGNED = b"Authority=Developer ID Application: Example (TEAM)\nTeamIdentifier=TEAM\n"


@pytest.fixture
def profile(qapp, tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    manager = SettingsManager(str(path))
    monkeypatch.setattr(notice, "settings_manager", manager)
    monkeypatch.setattr(notice, "running_bundle", lambda: "/Applications/OpenWhisper.app")
    monkeypatch.setattr(QProcess, "start", lambda self, program, args: None)
    monkeypatch.setattr(QProcess, "readAllStandardError", lambda self: SIGNED)
    return path


def relaunch(profile, monkeypatch):
    manager = SettingsManager(str(profile))
    monkeypatch.setattr(notice, "settings_manager", manager)
    return manager


def test_first_install_does_not_show_notice_on_second_launch(profile, monkeypatch):
    first = notice.MacSigningNotice()
    first._check.finished.emit(0, QProcess.ExitStatus.NormalExit)
    assert first.isHidden()
    relaunch(profile, monkeypatch)
    monkeypatch.setattr(notice, "running_bundle", lambda: pytest.fail("already handled"))
    assert notice.MacSigningNotice().isHidden()


@pytest.mark.parametrize("details,exit_code", [
    (b"Signature=adhoc\nTeamIdentifier=not set", 0),
    (b"Authority=Apple Development: Example\nTeamIdentifier=TEAM", 0),
    (SIGNED, 1),
])
def test_unsigned_or_failed_probe_preserves_future_notice(profile, monkeypatch, details, exit_code):
    profile.write_text("{}", encoding="utf-8")
    manager = relaunch(profile, monkeypatch)
    monkeypatch.setattr(QProcess, "readAllStandardError", lambda self: details)
    widget = notice.MacSigningNotice()
    widget._check.finished.emit(exit_code, QProcess.ExitStatus.NormalExit)
    assert widget.isHidden()
    assert SettingsKey.MACOS_SIGNING_NOTICE_SEEN not in manager.load_all_settings()


@pytest.mark.parametrize("platform,frozen", [("darwin", False), ("win32", True), ("linux", True)])
def test_other_builds_skip_the_probe(profile, monkeypatch, platform, frozen):
    monkeypatch.setattr(tabs, "sys", SimpleNamespace(platform=platform, frozen=frozen))
    widget = tabs.TabbedContentWidget()
    assert widget.findChild(notice.MacSigningNotice) is None


@pytest.mark.usefixtures("isolated_app_theme")
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_upgrade_notice_fits_and_dismissal_is_independent(profile, monkeypatch, qapp, theme):
    monkeypatch.setattr(notice, "is_accessibility_trusted", lambda: False)
    profile.write_text('{"macos_accessibility_granted": true, "whats_new_seen": "2026-12-11"}')
    manager = relaunch(profile, monkeypatch)
    original = manager.load_all_settings()
    monkeypatch.setattr(tabs, "sys", SimpleNamespace(platform="darwin", frozen=True))
    widget = tabs.TabbedContentWidget()
    widget.setStyleSheet(ThemeManager(theme).stylesheet)
    widget.add_tab(QWidget(), "Quick Record")
    widget.resize(config.MAIN_WINDOW_MIN_WIDTH, 420)
    widget.show()
    qapp.processEvents()
    banner = widget.findChild(notice.MacSigningNotice)
    assert banner.isHidden()
    banner._check.finished.emit(0, QProcess.ExitStatus.NormalExit)
    qapp.processEvents()
    tile = banner.findChild(InfoTile)
    button = banner.findChild(QPushButton)
    assert tile.isVisible() and button.isVisible()
    assert banner.setup_button.isVisible()
    assert widget.tab_bar.mapTo(widget, widget.tab_bar.rect().bottomLeft()).y() < banner.y()
    assert banner.geometry().bottom() < widget.stack.y()
    assert "Developer ID" in tile.title_label.text()
    assert "Accessibility" in tile.description_label.text()
    assert "should" in tile.description_label.text()
    for label in (tile.title_label, tile.description_label):
        assert label.height() >= label.heightForWidth(label.width())
    assert SettingsKey.MACOS_SIGNING_NOTICE_SEEN not in manager.load_all_settings()
    monkeypatch.setattr(notice, "is_accessibility_trusted", lambda: True)
    banner._refresh_access()
    assert banner.setup_button.isHidden()
    button.click()
    assert banner.isHidden()
    widget.close()
    stored = relaunch(profile, monkeypatch).load_all_settings()
    assert stored == {**original, SettingsKey.MACOS_SIGNING_NOTICE_SEEN: True}
    assert notice.MacSigningNotice().isHidden()
