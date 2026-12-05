"""
PyQt6 Application base class.
Handles application initialization and event loop management.
"""
import logging
import sys
from typing import Optional
from PyQt6.QtWidgets import QApplication, QMainWindow, QStyleFactory

from services.settings import UiTheme, resolve_ui_font_scale, resolve_ui_theme
from ui_qt.clipboard import prefer_wayland_data_control
from ui_qt.utils.app_icon import app_icon
from ui_qt.utils.font_scale import (
    WidgetStyleFilter,
    apply_ui_font_scale,
    apply_ui_theme,
    current_ui_theme_preference,
    resolve_theme_preference,
)
from ui_qt.utils.theme_manager import ThemeManager
from ui_qt.utils.tooltip_filter import RoundedTooltipFilter, SnappyTooltipStyle
from services.system.desktop_session import use_omarchy_ui
from services.system.process_env import set_for_app

APP_NAME = "OpenWhisper"


def _override_macos_bundle_name(name: str) -> None:
    """Make the macOS menu bar show our name when launched via Python.app.

    Dev launches go through the framework ``Python.app`` (see
    ``scripts/openwhisper``) so Accessibility can target a real bundle.
    macOS then labels the Apple menu from that bundle's ``CFBundleName``
    ("Python") unless we rewrite the in-memory Info.plist before
    ``QApplication`` starts.
    """
    if sys.platform != "darwin":
        return

    try:
        from ctypes import c_char_p, c_uint32, c_void_p, cdll, util

        cf_path = util.find_library("CoreFoundation")
        if not cf_path:
            return

        cf = cdll.LoadLibrary(cf_path)
        kCFStringEncodingUTF8 = 0x08000100

        cf.CFBundleGetMainBundle.restype = c_void_p
        cf.CFBundleGetInfoDictionary.argtypes = [c_void_p]
        cf.CFBundleGetInfoDictionary.restype = c_void_p
        cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        cf.CFStringCreateWithCString.restype = c_void_p
        cf.CFDictionarySetValue.argtypes = [c_void_p, c_void_p, c_void_p]

        bundle = cf.CFBundleGetMainBundle()
        if not bundle:
            return
        info = cf.CFBundleGetInfoDictionary(bundle)
        if not info:
            return

        value = cf.CFStringCreateWithCString(None, name.encode("utf-8"), kCFStringEncodingUTF8)
        if not value:
            return
        for key in (b"CFBundleName", b"CFBundleDisplayName"):
            cf_key = cf.CFStringCreateWithCString(None, key, kCFStringEncodingUTF8)
            if cf_key:
                cf.CFDictionarySetValue(info, cf_key, value)
    except Exception:
        logging.debug("Could not override macOS bundle name", exc_info=True)


class QtApplication:
    def __init__(self):
        # Set before the QApplication is created so macOS shows the right name
        # in the menu bar and About panel.
        QApplication.setApplicationName(APP_NAME)
        QApplication.setApplicationDisplayName(APP_NAME)
        QApplication.setOrganizationName(APP_NAME)
        if sys.platform.startswith("linux"):
            # Must match /usr/share/applications/openwhisper.desktop so Linux
            # taskbars associate windows with the installed launcher.
            QApplication.setDesktopFileName("openwhisper")
        _override_macos_bundle_name(APP_NAME)

        self.app = QApplication.instance()
        if self.app is None:
            prefer_wayland_data_control()
            if use_omarchy_ui():
                # Keep inherited GTK/GDK scaling out of Qt style metrics. Qt
                # still uses the compositor's native per-output buffer scale.
                set_for_app("QT_QPA_PLATFORMTHEME", "")
                # Applies to later dialogs as well as the main window. Keep
                # xdg-toplevel management; only Qt's fallback titlebar is off.
                set_for_app("QT_WAYLAND_DISABLE_WINDOWDECORATION", "1")
                QApplication.setStyle("Fusion")
            self.app = QApplication([])

        # Application-wide icon: inherited by every window and dialog, and
        # used by the taskbar and alt-tab switcher.
        self.app.setWindowIcon(app_icon())
        from ui_qt.utils.desktop import DesktopWindowFilter

        self._desktop_window_filter = DesktopWindowFilter(self.app)
        self.app.installEventFilter(self._desktop_window_filter)

        # Built on the resolved palette so the loading screen, which paints
        # before any stylesheet is applied, already reads the right colours.
        preference = resolve_ui_theme()
        self.theme_manager = ThemeManager(
            resolve_theme_preference(preference, self.app)
        )
        self._tooltip_filter = RoundedTooltipFilter(self.app)
        self.app.installEventFilter(self._tooltip_filter)
        self._setup_tooltip_style()
        self._style_filter = WidgetStyleFilter(self.app)
        self.app.installEventFilter(self._style_filter)
        self.set_theme(preference)
        self.apply_font_scale(resolve_ui_font_scale())
        self.app.styleHints().colorSchemeChanged.connect(self._on_system_scheme_changed)
        if use_omarchy_ui():
            from PyQt6.QtCore import QTimer

            # Omarchy atomically replaces its current/theme directory. A file
            # watcher loses its inode; a cheap coarse check survives every swap.
            self._desktop_theme_timer = QTimer(self.app)
            self._desktop_theme_signature = None
            self._desktop_theme_timer.setInterval(2000)
            self._desktop_theme_timer.timeout.connect(self._refresh_desktop_theme)
            self._desktop_theme_timer.start()

    def _refresh_desktop_theme(self) -> None:
        from services.system.desktop_session import omarchy_theme_paths

        preference = current_ui_theme_preference()
        if preference in (UiTheme.SYSTEM, UiTheme.OMARCHY):
            signature = []
            for path in omarchy_theme_paths():
                try:
                    stat = path.stat()
                    signature.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
                except OSError:
                    signature.append(None)
            signature = (preference, tuple(signature))
            if signature != self._desktop_theme_signature:
                self._desktop_theme_signature = signature
                self.set_theme(preference)

    def _on_system_scheme_changed(self, _scheme) -> None:
        if current_ui_theme_preference() == UiTheme.SYSTEM:
            self.set_theme(UiTheme.SYSTEM)

    def _setup_tooltip_style(self):
        """Wrap the platform style so native tooltips show without the long delay."""
        base_style = QStyleFactory.create(self.app.style().objectName())
        if base_style is not None:
            # Keep a Python reference: without it the proxy can be garbage
            # collected while QApplication still points at it, crashing at exit.
            self._tooltip_style = SnappyTooltipStyle(base_style)
            self.app.setStyle(self._tooltip_style)

    def apply_font_scale(self, percent: int) -> None:
        apply_ui_font_scale(
            percent, app=self.app, theme_manager=self.theme_manager
        )

    def set_theme(self, preference: str) -> bool:
        """Apply a ``UiTheme`` preference. Returns True if the palette changed."""
        return apply_ui_theme(
            preference, app=self.app, theme_manager=self.theme_manager
        )

    def run(self, main_window: Optional[QMainWindow] = None):
        """Start the application event loop."""
        if main_window:
            main_window.show()

        logging.info("Starting PyQt6 event loop")
        return self.app.exec()

    def quit(self):
        """Quit the application."""
        self.app.quit()

    def exit(self, code: int = 0):
        """Exit the application with a code."""
        self.app.exit(code)
