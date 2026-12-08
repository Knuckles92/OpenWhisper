"""An in-memory stand-in for ``services.settings.settings_manager``, and its undoing."""
import sys

from services.settings import SettingsKey

#: Where the app's own modules are: the ones that take its settings manager by name.
_APP_PACKAGES = frozenset({"services", "ui_qt", "transcriber", "meeting", "main"})


def restore_settings_manager(loaded_before) -> list:
    """Give the app's settings manager back to modules imported under a stand-in.

    A test may put its own manager in place of
    ``services.settings.settings_manager``: a host's beside the client's, or
    an ``InMemorySettings``. An app module imported for the first time while
    it is there keeps it (``from services.settings import settings_manager``
    binds the name once) and reads it in every later test of the process,
    after the test's folder is gone. Only a module imported since
    ``loaded_before``, the names in ``sys.modules`` then, can have done that.

    Returns the names of the modules it corrected.
    """
    from services.settings import core

    real = core.settings_manager
    corrected = []
    for name in set(sys.modules) - loaded_before:
        if name.split(".", 1)[0] not in _APP_PACKAGES:
            continue
        module = sys.modules.get(name)
        if getattr(module, "settings_manager", real) is not real:
            module.settings_manager = real
            corrected.append(name)
    return sorted(corrected)


class InMemorySettings:
    """Keeps every setting in ``values``, which a test may read and edit directly.

    A dict passed in is kept, not copied, so the caller sees every save.
    """

    def __init__(self, values=None):
        self.values = {} if values is None else values

    def get(self, key, default=None):
        return self.values.get(key, default)

    def save_setting(self, key, value):
        self.values[key] = value

    def load_all_settings(self):
        return dict(self.values)

    def load_settings(self, keys):
        return {key: self.values[key] for key in keys if key in self.values}

    def save_all_settings(self, settings):
        self.values.clear()
        self.values.update(settings)

    def update_settings(self, updates, *, remove=()):
        self.values.update(updates)
        for key in remove:
            self.values.pop(key, None)
        return dict(self.values)

    def mutate_settings(self, mutator):
        return mutator(self.values)

    def load_hotkey_settings(self):
        return self.values.get(SettingsKey.HOTKEYS, {})

    def load_model_selection(self):
        return self.values.get(SettingsKey.SELECTED_MODEL, "local_whisper")
