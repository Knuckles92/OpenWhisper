"""Install, inspect and control third-party plugins from the desktop only."""

from __future__ import annotations

import logging
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from services.plugins import library, runtime
from ui_qt.utils.icons import design_icon
from ui_qt.utils.restyle import set_style_property
from ui_qt.widgets import hooks_panel as hooks
from ui_qt.widgets.empty_state import EmptyState
from ui_qt.widgets.engine_field import EngineStatus
from ui_qt.widgets.no_wheel import NoWheelSpinBox
from ui_qt.widgets.setting_tile import InfoTile
from ui_qt.widgets.settings_switch import SettingsSwitch
from ui_qt.widgets.wrapped_label import WrappedLabel

logger = logging.getLogger(__name__)


def _trigger(key):
    return hooks.STAGE_LABELS.get(key, hooks.event_label(key))


def _text(text, style="hooksHint"):
    label = WrappedLabel(break_long_words=True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setObjectName(style)
    label.setText(text)
    return label


class Installer(InfoTile):
    ready = pyqtSignal(object)

    def __init__(self, title, description):
        super().__init__(title, description, design_icon("download-blue.svg"))
        self.setAcceptDrops(True)
        self.url = QLineEdit()
        self.url.setAccessibleName("GitHub plugin URL")
        self.url.setPlaceholderText("https://github.com/owner/repository")
        self.url.setAcceptDrops(False)
        self.url.setMaxLength(500)
        self.add_body(self.url)
        self.download = hooks._small_button("Add from GitHub", primary=True)
        self.choose = hooks._small_button("Choose file…")
        self.add_body(hooks._AdaptiveButtons([self.download, self.choose, None]))
        self.add_body(_text("New plugins stay off until you enable them. Only run code you trust."))
        self.message = _text("", "hooksMessage")
        self.message.hide()
        self.add_body(self.message)
        self._requests = hooks._Requests(self)
        self.download.clicked.connect(self._download)
        self.url.returnPressed.connect(self._download)
        self.choose.clicked.connect(self._choose)

    def _on_engine_answer(self, token, result, error):
        self._requests.answer(token, result, error)

    def _busy(self, busy):
        for field in (self.url, self.download, self.choose):
            field.setEnabled(not busy)
        self.message.setText("Reading plugin…" if busy else "")
        set_style_property(self.message, "tone", "")
        self.message.setVisible(busy)

    def cancel(self):
        self._requests.forget()
        self._busy(False)

    def _download(self):
        url = self.url.text()
        self._read(lambda: library.from_github(url))

    def _choose(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Add a plugin", "", "OpenWhisper plugins (*.py)"
        )
        if path:
            self._read(lambda: library.from_file(Path(path)))

    def _drop_path(self, event):
        urls = event.mimeData().urls()
        if (
            self.choose.isEnabled()
            and event.possibleActions() & Qt.DropAction.CopyAction
            and len(urls) == 1
            and urls[0].isLocalFile()
            and urls[0].toLocalFile().lower().endswith(".py")
        ):
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            return Path(urls[0].toLocalFile())
        return None

    def dragEnterEvent(self, event):
        self._drop_path(event)

    def dropEvent(self, event):
        path = self._drop_path(event)
        if path:
            self._read(lambda: library.from_file(path))

    def _read(self, fetch):
        self._busy(True)
        self._requests.in_background(
            lambda: runtime.check_source(fetch()), "plugin-install", self._done
        )

    def _done(self, plugin, error):
        self._busy(False)
        if error:
            logger.warning("Could not load a plugin for installation")
            self.message.setText(error)
            set_style_property(self.message, "tone", "error")
            self.message.show()
            return
        self.url.clear()
        self.ready.emit(plugin)


class PluginDetails(QDialog):
    """Review the installed copy and recent activity. Options are saved together."""

    REMOVE = 2

    def __init__(self, plugin, parent):
        super().__init__(parent)
        self.setWindowTitle("Plugin details")
        self.resize(540, 550)
        self.plugin = plugin
        self.fields = {}
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        layout.addWidget(scroll)
        body = QFrame()
        body.setObjectName("hooksEditor")
        scroll.setWidget(body)
        column = QVBoxLayout(body)
        column.setSpacing(8)
        column.addWidget(_text(f"{plugin.name}  ·  {plugin.version}", "hooksRowName"))
        if plugin.description:
            column.addWidget(_text(plugin.description))
        column.addWidget(_text("Runs on " + ", ".join(map(_trigger, plugin.triggers))))
        column.addWidget(_text(f"{plugin.id}  ·  {plugin.origin}"))
        digest = _text("SHA-256  " + plugin.digest)
        digest.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        column.addWidget(digest)
        source = QPlainTextEdit()
        source.setObjectName("hooksArgs")
        source.setAccessibleName("Installed plugin source")
        source.setReadOnly(True)
        source.setPlainText(plugin.source)
        source.setMinimumHeight(220)
        source.hide()
        view = hooks._small_button("View code")
        view.setCheckable(True)
        view.toggled.connect(source.setVisible)
        view.toggled.connect(lambda on: view.setText("Hide code" if on else "View code"))
        column.addWidget(view, alignment=Qt.AlignmentFlag.AlignLeft)
        column.addWidget(source)
        if plugin.options:
            column.addWidget(_text("Options", "hooksSectionLabel"))
            column.addWidget(_text("Options are saved as plain text. Keep passwords and keys out."))
        for key, value in plugin.options.items():
            title = key.replace("_", " ").capitalize()
            field: SettingsSwitch | NoWheelSpinBox | QLineEdit
            if isinstance(value, bool):
                field = SettingsSwitch()
                field.setChecked(value)
            elif isinstance(value, int):
                field = NoWheelSpinBox()
                field.setRange(*plugin.ranges.get(key, library.INTEGER_LIMITS))
                field.setValue(value)
            else:
                field = QLineEdit(value)
                field.setMaxLength(1000)
                field.setCursorPosition(0)
            field.setAccessibleName(title)
            self.fields[key] = field
            label = _text(title, "textModelFieldLabel")
            label.setBuddy(field)
            column.addWidget(label)
            column.addWidget(field)
        column.addWidget(_text("Recent runs this session", "hooksSectionLabel"))
        self.recent = hooks.RecentList("No runs yet")
        column.addWidget(self.recent)
        column.addStretch()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(hooks.LIVE_INTERVAL_MS)
        self.refresh()
        remove = hooks._small_button("Remove…")
        remove.clicked.connect(self._remove)
        dismiss = hooks._small_button("Cancel" if self.fields else "Close")
        dismiss.clicked.connect(self.reject)
        save = hooks._small_button("Save options", primary=True)
        save.setVisible(bool(self.fields))
        save.clicked.connect(self.accept)
        layout.addWidget(hooks._AdaptiveButtons([remove, None, dismiss, save]))

    def refresh(self):
        self.recent.set_rows(
            [
                (
                    hooks.clock(run.at),
                    _trigger(run.trigger),
                    f"{run.result} · {run.elapsed_ms} ms",
                    run.ok,
                )
                for run in runtime.recent(self.plugin)
            ]
        )

    def options(self):
        return {
            key: field.isChecked()
            if isinstance(field, SettingsSwitch)
            else field.value()
            if isinstance(field, NoWheelSpinBox)
            else field.text()
            for key, field in self.fields.items()
        }

    def _remove(self):
        if (
            QMessageBox.question(
                self,
                "Remove plugin?",
                f"Remove {self.plugin.id} and its options?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.done(self.REMOVE)


class PluginList(InfoTile):
    changed = pyqtSignal()

    def __init__(self, title, description, manager):
        super().__init__(title, description, design_icon("layout-grid-blue.svg"))
        self.manager = manager
        self.set_body_indented(False)
        self.items = {}
        self.rows = {}
        self.disable = hooks._small_button("Disable all")
        self.disable.clicked.connect(lambda: self._save(library.disable_all))
        self.add_trailing(self.disable)
        if library.safe_mode():
            self.add_body(
                _text("Plugins are paused for this session by OPENWHISPER_DISABLE_PLUGINS.")
            )
        self.message = _text("", "hooksMessage")
        self.message.hide()
        self.add_body(self.message)
        self.empty = EmptyState("No plugins yet", "Add one above to review its code and options.")
        self.add_body(self.empty)
        listing = QWidget()
        listing.setObjectName("hooksList")
        self.listing = QVBoxLayout(listing)
        self.listing.setContentsMargins(0, 0, 0, 0)
        self.add_body(listing)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._results)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()
        self._timer.start(hooks.LIVE_INTERVAL_MS)

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def refresh(self, settings=None):
        items = library.installed(
            self.manager.load_all_settings() if settings is None else settings
        )
        self.items = {p.id: p for p in items}
        self.empty.setVisible(not items)
        self.disable.setVisible(any(p.enabled for p in items))
        for key in list(self.rows):
            if key not in self.items:
                row = self.rows.pop(key)
                self.listing.removeWidget(row)
                row.hide()
                row.deleteLater()
        for plugin in items:
            if plugin.id not in self.rows:
                row = hooks._HookRow(plugin.id)
                row.name.setTextFormat(Qt.TextFormat.PlainText)
                row.edit_requested.connect(self.details)
                row.enabled_changed.connect(self._toggle)
                self.listing.addWidget(row)
                self.rows[plugin.id] = row
        self._results()

    def _results(self):
        for key, plugin in self.items.items():
            row = self.rows[key]
            runs = runtime.recent(plugin)
            status = EngineStatus.UNKNOWN
            detail = _trigger(plugin.triggers[0])
            if len(plugin.triggers) > 1:
                detail += f" +{len(plugin.triggers) - 1}"
            if runs:
                detail += " · " + runs[0].result
                status = EngineStatus.READY if runs[0].ok else EngineStatus.ATTENTION
            if library.safe_mode() and plugin.enabled:
                detail = "Paused · " + detail
            row.show_item(f"{plugin.name}  ·  {plugin.version}", detail, plugin.enabled, status)
            row.edit_button.setText("Details")
            row.edit_button.setAccessibleName(f"Details for {plugin.name}")
            row.switch.setEnabled(plugin.enabled or not library.safe_mode())

    def _save(self, operation, *args, message="", **kwargs):
        try:
            operation(self.manager, *args, **kwargs)
        except Exception as exc:
            logger.warning("Plugin change failed (%s)", type(exc).__name__)
            message = (
                str(exc)
                if isinstance(exc, library.PluginError)
                else "Couldn't save plugins. Try again."
            )
            set_style_property(self.message, "tone", "error")
        else:
            set_style_property(self.message, "tone", "")
            self.changed.emit()
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self.refresh()

    def install(self, plugin):
        self._save(
            library.install,
            plugin,
            message=f"Added {plugin.name}. Review Details before enabling it.",
        )

    def _toggle(self, key, enabled):
        plugin = self.items[key]
        if enabled:
            prompts = ", ".join(map(_trigger, plugin.triggers))
            answer = QMessageBox.warning(
                self,
                "Trust and enable plugin?",
                f"{plugin.label}\n{plugin.origin}\n\nRuns on {prompts}.\n\n"
                "This Python code runs with your account's permissions. It can read files, "
                "change text and send transcripts over the network. Only enable code you trust. "
                "You can review it in Details.\n\nEnable this copy?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._results()
                return
        self._save(library.update, plugin, enabled=enabled)

    def details(self, key):
        plugin = self.items[key]
        dialog = PluginDetails(plugin, self)
        result = dialog.exec()
        if result == dialog.REMOVE:
            self._save(library.update, plugin, remove=True)
        elif result == dialog.DialogCode.Accepted:
            self._save(library.update, plugin, options=dialog.options(), message="Options saved.")
        dialog.deleteLater()
