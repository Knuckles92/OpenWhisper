"""Plugins in the real Settings window, using throwaway settings and no network."""

import threading
import time
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt6.QtGui import QDragEnterEvent, QDropEvent
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit

from services import settings
from services.plugins import library, runtime
from tests.fakes.personalize import (
    assert_page_ends_in_view,
    assert_wrapped_labels_fit,
    large_fonts,
    settings_dialogs,
)
from tests.test_plugins import AFTER, EXAMPLE, URL
from ui_qt.dialogs.settings_destinations import PLUGINS
from ui_qt.widgets.plugins_panel import PluginDetails


@pytest.fixture
def page(monkeypatch):
    monkeypatch.delenv("OPENWHISPER_DISABLE_PLUGINS", raising=False)
    with settings_dialogs(close=True) as make:
        dialog, manager = make()
        monkeypatch.setattr(settings, "settings_manager", manager)
        assert PLUGINS not in dialog._built_pages
        dialog.show()
        dialog.select_destination(PLUGINS)
        changes = []

        def changed(kind):
            changes.append(kind)
            if kind == "plugins":
                runtime.reload()

        dialog.on_settings_changed = changed
        QApplication.processEvents()
        yield dialog, manager, changes
        runtime.stop()


def wait_for_read(installer):
    deadline = time.monotonic() + 5
    while not installer.choose.isEnabled() and time.monotonic() < deadline:
        QTest.qWait(10)
    assert installer.choose.isEnabled()


def test_choose_file_review_enable_reconfigure_disable_and_remove(page):
    dialog, manager, changes = page
    installer, listing = dialog.plugin_installer, dialog.plugin_list
    plugin = library.from_file(EXAMPLE)
    assert listing.empty.isVisible()
    with patch("PyQt6.QtWidgets.QFileDialog.getOpenFileName", return_value=(str(EXAMPLE), "")):
        installer.choose.click()
    wait_for_read(installer)
    assert changes == ["plugins"] and not runtime.handlers(AFTER)
    row = listing.rows[plugin.id]
    assert not row.switch.isChecked()
    assert dialog.rail.value(PLUGINS) == "0 of 1 on"
    with patch.object(
        QMessageBox, "warning", return_value=QMessageBox.StandardButton.No
    ) as warning:
        row.switch.click()
    assert plugin.label in warning.call_args.args[2]
    assert not row.switch.isChecked() and not runtime.handlers(AFTER)
    with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Yes):
        row.switch.click()
    assert row.switch.isChecked() and runtime.handlers(AFTER)
    assert listing.disable.isVisible()
    assert dialog.rail.value(PLUGINS) == "1 of 1 on"

    def configure(details):
        source = details.findChild(QPlainTextEdit)
        assert source.isReadOnly() and source.toPlainText() == plugin.source
        number = details.fields["line_breaks"]
        assert (number.minimum(), number.maximum(), number.value()) == (0, 2, 2)
        number.setValue(1)
        return details.DialogCode.Accepted

    with patch.object(PluginDetails, "exec", configure):
        listing.details(plugin.id)
    assert runtime.handlers(AFTER)[0].plugin.options["line_breaks"] == 1
    listing.disable.click()
    assert not runtime.handlers(AFTER)
    assert not library.installed(manager.load_all_settings())[0].enabled
    with patch.object(PluginDetails, "exec", return_value=PluginDetails.REMOVE):
        listing.details(plugin.id)
    assert listing.empty.isVisible()
    assert not library.installed(manager.load_all_settings())
    assert dialog.rail.value(PLUGINS) == "None yet"


def test_file_drop_and_duplicate_rejection(page):
    dialog, _, changes = page
    installer = dialog.plugin_installer
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(EXAMPLE))])
    args = (
        Qt.DropAction.CopyAction,
        mime,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    for _ in range(2):
        drag = QDragEnterEvent(QPoint(5, 5), *args)
        QApplication.sendEvent(installer, drag)
        assert drag.isAccepted()
        drop = QDropEvent(QPointF(5, 5), *args)
        QApplication.sendEvent(installer, drop)
        assert drop.isAccepted()
        wait_for_read(installer)
    assert changes == ["plugins"]
    assert "already installed" in dialog.plugin_list.message.text()


def test_github_install_off_qt_thread_and_late_response_after_close(page, monkeypatch):
    dialog, manager, changes = page
    installer = dialog.plugin_installer
    threads = []
    release = threading.Event()

    def download(url):
        threads.append(threading.current_thread())
        release.wait(4)
        return library.parse(EXAMPLE.read_bytes(), url)

    monkeypatch.setattr(library, "from_github", download)
    installer.url.setText(URL)
    installer.download.click()
    assert not installer.choose.isEnabled()
    dialog.close()
    release.set()
    dialog.show()
    installer.download.click()
    wait_for_read(installer)
    assert len(threads) == 2 and all(t is not threading.main_thread() for t in threads)
    assert changes == ["plugins"]
    (plugin,) = library.installed(manager.load_all_settings())
    assert plugin.origin == URL and not plugin.enabled
    assert "already installed" not in dialog.plugin_list.message.text()


def test_invalid_file_and_read_failure_can_be_retried(page, tmp_path):
    dialog, _, changes = page
    path = tmp_path / "bad.py"
    path.write_bytes(b"not a plugin")
    installer = dialog.plugin_installer
    with patch("PyQt6.QtWidgets.QFileDialog.getOpenFileName", return_value=(str(path), "")):
        installer.choose.click()
        wait_for_read(installer)
    assert installer.message.isVisible() and installer.message.property("tone") == "error"
    assert not changes


@pytest.mark.parametrize("ui", ["classic", "omarchy"])
def test_plugins_fit_large_fonts_at_minimum_size(page, ui, monkeypatch, isolated_app_theme):
    dialog, _, _ = page
    app = large_fonts(monkeypatch, ui)
    dialog.resize(dialog.minimumSize())
    dialog.plugin_list.install(library.from_file(EXAMPLE))
    for _ in range(4):
        app.processEvents()
    assert not dialog._page_scrolls[PLUGINS].horizontalScrollBar().maximum()
    assert_wrapped_labels_fit(dialog._pages[PLUGINS])
    assert_page_ends_in_view(dialog, PLUGINS)
