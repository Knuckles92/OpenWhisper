"""Settings → Automate → Plugins. Keep page registration cheap."""

TITLE = "Plugins (beta)"
SUBTITLE = "Let plugins edit dictation or respond to events like a meeting ending."
SEARCH_FIELDS = [
    (
        "plugin_installer",
        "Add a plugin",
        "Paste a public GitHub repository or file URL, or drop a .py plugin file here.",
    ),
    (
        "plugin_list",
        "Installed plugins",
        "Review code, change options and check recent runs. Disable all plugins to troubleshoot.",
    ),
]
CONTROL_ATTRS = ("plugin_installer", "plugin_list")


def build(dialog, layout):
    from ui_qt.dialogs import settings_dialog
    from ui_qt.widgets.plugins_panel import Installer, PluginList

    _, title, description = SEARCH_FIELDS[0]
    dialog.plugin_installer = Installer(title, description)
    _, title, description = SEARCH_FIELDS[1]
    dialog.plugin_list = PluginList(title, description, settings_dialog.settings_manager)
    dialog.plugin_installer.ready.connect(dialog.plugin_list.install)
    dialog.plugin_list.changed.connect(lambda: dialog.notify_changed("plugins"))
    dialog.finished.connect(dialog.plugin_installer.cancel)
    dialog._tile_group(layout, "", [dialog.plugin_installer, dialog.plugin_list], columns=1)


def load(dialog, settings):
    dialog.plugin_list.refresh(settings)


def refresh(dialog):
    dialog.plugin_list.refresh()


def rail_value(settings):
    from services.plugins import library

    items = library.installed(settings)
    if library.safe_mode():
        return "Paused"
    if not items:
        return "None yet"
    return f"{sum(p.enabled for p in items)} of {len(items)} on"
