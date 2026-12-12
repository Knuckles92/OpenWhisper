"""Full-app frozen module checks combining services and lazy UI exports."""

from __future__ import annotations

import importlib
import sys

from services.system.package_checks import SERVICE_ON_DEMAND_MODULES, service_module_names

#: UI modules reached only from inside functions or by module name.
UI_ON_DEMAND_MODULES = (
    "ui_qt.dialogs.cleanup_levels",
    "ui_qt.dialogs.meeting_setup",
    "ui_qt.dialogs.settings_microphones",
    "ui_qt.dialogs.stats_dialog",
    "ui_qt.history_actions",
    "ui_qt.snap",
    "ui_qt.widgets.action_agent_card",
    "ui_qt.widgets.action_editor",
    "ui_qt.widgets.action_fields",
    "ui_qt.widgets.action_gallery",
    "ui_qt.widgets.action_list",
    "ui_qt.widgets.action_panel",
    "ui_qt.widgets.action_relay",
    "ui_qt.widgets.command_settings",
    "ui_qt.widgets.hooks_panel",
    "ui_qt.widgets.plugins_panel",
    "ui_qt.widgets.dictionary_library",
    "ui_qt.widgets.history_playback",
    "ui_qt.widgets.hotkey_row",
    "ui_qt.widgets.language_menu",
    "ui_qt.widgets.scratchpad",
    "ui_qt.widgets.snippets_panel",
    "ui_qt.widgets.walkthrough_ready",
)

ON_DEMAND_MODULES = (*SERVICE_ON_DEMAND_MODULES, *UI_ON_DEMAND_MODULES)


def app_module_names(platform: str = sys.platform) -> list[str]:
    """Return every app module the frozen self-test imports on ``platform``."""
    from ui_qt.dialogs.settings_dialog import _PAGE_MODULES

    return [
        *service_module_names(platform),
        *UI_ON_DEMAND_MODULES,
        *(path for _key, path, _icon in _PAGE_MODULES),
    ]


def import_app_modules() -> None:
    """Import every lazily loaded app module and public UI export."""
    from ui_qt import dialogs, widgets

    for package in (widgets, dialogs):
        for name in package.__all__:
            getattr(package, name)
    for name in app_module_names():
        importlib.import_module(name)
