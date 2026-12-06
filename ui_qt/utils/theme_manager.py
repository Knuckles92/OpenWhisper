import logging
import re
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication

from config import bundle_root
from ui_qt.utils.palette import (
    DARK,
    Palette,
    palette_for,
    set_current_palette,
)

logger = logging.getLogger(__name__)

# Matches an unquoted, relative url() in the stylesheet, e.g.
# ``image: url(ui_qt/assets/check.svg);``
_RELATIVE_URL_RE = re.compile(r"url\(\s*(?!['\"]?[a-zA-Z]:)(?!['\"]?[:/])([^)]+?)\s*\)")
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_FONT_SIZE_DECL_RE = re.compile(r"font-size\s*:\s*[^;]+;?", re.IGNORECASE)
_SELECTOR_ID_RE = re.compile(r"#([A-Za-z0-9_-]+)")
_SELECTOR_PROP_RE = re.compile(r"""\[([A-Za-z0-9_-]+)\s*=\s*["']([^"']+)["']\]""")


def _index_font_size_selectors(
    font_size_qss: str,
) -> tuple[frozenset[str], dict[str, frozenset[str]]]:
    """Index subject ``#objectName`` and ``[prop="val"]`` selectors from font-size rules."""
    ids: set[str] = set()
    props: dict[str, set[str]] = {}
    for match in _CSS_RULE_RE.finditer(font_size_qss):
        for selector in match.group(1).split(","):
            selector = selector.strip()
            if not selector:
                continue
            subject = selector.split()[-1]
            if "::" in subject:
                continue
            for id_match in _SELECTOR_ID_RE.finditer(subject):
                ids.add(id_match.group(1))
            for prop_match in _SELECTOR_PROP_RE.finditer(subject):
                props.setdefault(prop_match.group(1), set()).add(prop_match.group(2))
    return frozenset(ids), {k: frozenset(v) for k, v in props.items()}


def extract_font_size_rules(stylesheet: str) -> str:
    """Return a compact stylesheet containing only ``font-size`` declarations.

    Selector order is preserved so cascade precedence matches the full theme
    stylesheet, while omitting colours, borders, padding, and other properties
    that do not change when the user switches text size.
    """
    if not stylesheet or "font-size" not in stylesheet.lower():
        return ""
    clean = _CSS_COMMENT_RE.sub("", stylesheet)
    rules: list[str] = []
    for match in _CSS_RULE_RE.finditer(clean):
        selector = match.group(1).strip()
        if not selector:
            continue
        decls = _FONT_SIZE_DECL_RE.findall(match.group(2))
        if decls:
            joined = "; ".join(decl.rstrip(";").strip() for decl in decls) + ";"
            rules.append(f"{selector} {{ {joined} }}")
    return "\n".join(rules)


class ThemeManager(QObject):
    """Owns the stylesheet template and the theme it is resolved against.

    ``theme.qss`` is written once with ``@token`` colours; :meth:`set_theme`
    swaps the palette those resolve to. Applying the result to the application
    is the job of ``ui_qt.utils.font_scale.apply_ui_font_scale``, which also
    re-resolves every widget-local stylesheet, so a theme change goes through
    ``ui_qt.app.QtApplication.set_theme`` rather than this class alone.
    """

    theme_changed = pyqtSignal(str)

    def __init__(self, theme: str = DARK):
        super().__init__()
        self._template = ""
        self._font_size_template = ""
        self._font_size_ids: frozenset[str] = frozenset()
        self._font_size_props: dict[str, frozenset[str]] = {}
        self._font_size_cache: dict[float, str] = {}
        self._palette: Palette = palette_for(theme)
        set_current_palette(self._palette)
        self._load_stylesheet()

    @property
    def current_theme(self) -> str:
        return self._palette.name

    @property
    def palette(self) -> Palette:
        return self._palette

    def _load_stylesheet(self) -> Optional[str]:
        """Load, rewrite, and cache the stylesheet template.

        Returns:
            The template text, or None when it could not be loaded.
        """
        theme_path = Path(bundle_root()) / "ui_qt" / "styles" / "theme.qss"
        try:
            if not theme_path.exists():
                logger.error(f"Stylesheet not found at {theme_path}; UI will be unstyled")
                return None

            self._template = _absolutize_urls(
                theme_path.read_text(encoding="utf-8"), Path(bundle_root())
            )
            self._font_size_template = extract_font_size_rules(self._template)
            self._font_size_ids, self._font_size_props = _index_font_size_selectors(
                self._font_size_template
            )
            self._font_size_cache.clear()
            return self._template
        except Exception as e:
            logger.error(f"Error loading stylesheet from {theme_path}: {e}", exc_info=True)

        return None

    @property
    def stylesheet(self) -> str:
        """The stylesheet resolved against the current theme."""
        from ui_qt.utils.font_scale import _platform_font_stylesheet
        from ui_qt.utils.omarchy_theme import desktop_stylesheet

        return _platform_font_stylesheet(
            desktop_stylesheet(self._palette.resolve(self._template))
        )

    def scaled_stylesheet(self, scale: float) -> str:
        """The resolved theme with every ``font-size`` multiplied by ``scale``."""
        from ui_qt.utils.font_scale import scale_qss_fonts

        return scale_qss_fonts(self.stylesheet, scale)

    def font_size_stylesheet(self, scale: float) -> str:
        """Cached font-size-only QSS rules scaled by ``scale``."""
        key = round(float(scale), 4)
        cached = self._font_size_cache.get(key)
        if cached is not None:
            return cached
        from ui_qt.utils.font_scale import scale_qss_fonts

        resolved = scale_qss_fonts(self._font_size_template, float(scale))
        self._font_size_cache[key] = resolved
        return resolved

    def has_font_size_rule(self, widget) -> bool:
        """Return True when the theme stylesheet declares a specific ``font-size``
        rule targeting ``widget`` by object name or dynamic property.
        """
        name = widget.objectName()
        if name and name in self._font_size_ids:
            return True
        if self._font_size_props:
            for raw_prop in widget.dynamicPropertyNames():
                prop = bytes(raw_prop).decode("utf-8", "ignore")
                allowed = self._font_size_props.get(prop)
                if not allowed:
                    continue
                val = widget.property(prop)
                if isinstance(val, bool):
                    val_str = "true" if val else "false"
                elif val is None:
                    continue
                else:
                    val_str = str(val)
                if val_str in allowed:
                    return True
        return False

    def set_theme(self, theme_name: str, *, desktop_palette: bool = False) -> bool:
        """Switch the palette. Returns True when the theme actually changed."""
        if desktop_palette:
            from ui_qt.utils.omarchy_theme import load_omarchy_palette

            palette = load_omarchy_palette(theme_name)
        else:
            palette = palette_for(theme_name)
        if palette == self._palette:
            return False
        self._palette = palette
        set_current_palette(palette)
        self.theme_changed.emit(palette.name)
        return True

    def apply_platform_palette(
        self, app: Optional[QApplication] = None, *, pin_color_scheme: bool = True
    ) -> None:
        """Push the theme into ``QPalette`` and, optionally, the platform colour scheme.

        The stylesheet covers the widgets it names; ``QPalette`` is what the
        rest read (message boxes, calendar popups, item views' selection).
        The colour-scheme hint is what Windows uses for the title bar; it is
        left alone when the caller is following the system scheme, because
        setting it overrides the value that scheme is read from.
        """
        instance = app or QApplication.instance()
        if instance is None:
            return
        instance.setPalette(build_qpalette(self._palette))
        if not pin_color_scheme:
            return
        scheme = Qt.ColorScheme.Dark if self._palette.is_dark else Qt.ColorScheme.Light
        try:
            instance.styleHints().setColorScheme(scheme)
        except AttributeError:  # Qt < 6.8
            pass


def build_qpalette(palette: Palette) -> QPalette:
    qpalette = QPalette()
    roles = {
        QPalette.ColorRole.Window: "bg",
        QPalette.ColorRole.WindowText: "text",
        QPalette.ColorRole.Base: "surface",
        QPalette.ColorRole.AlternateBase: "bg",
        QPalette.ColorRole.Text: "text",
        QPalette.ColorRole.Button: "surface",
        QPalette.ColorRole.ButtonText: "text",
        QPalette.ColorRole.ToolTipBase: "surface-hover",
        QPalette.ColorRole.ToolTipText: "text",
        QPalette.ColorRole.PlaceholderText: "text-secondary",
        QPalette.ColorRole.Highlight: "accent",
        QPalette.ColorRole.HighlightedText: "on-accent",
        QPalette.ColorRole.Link: "accent",
        QPalette.ColorRole.LinkVisited: "accent-soft",
        QPalette.ColorRole.Mid: "border",
        QPalette.ColorRole.Dark: "border-strong",
        QPalette.ColorRole.Light: "surface-hover",
        QPalette.ColorRole.Midlight: "surface-hover",
        QPalette.ColorRole.Shadow: "shadow-rgb",
    }
    for role, token in roles.items():
        qpalette.setColor(role, palette.color(token))
    disabled = palette.color("text-muted")
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        qpalette.setColor(QPalette.ColorGroup.Disabled, role, QColor(disabled))
    return qpalette


def _absolutize_urls(stylesheet: str, root: Path) -> str:
    """Rewrite relative ``url(...)`` references to absolute paths.

    Qt resolves a relative stylesheet URL against the process working
    directory, not the location of the .qss file. That happens to work when
    the app is launched from the repository root, but breaks for an installed
    build started from a Start Menu shortcut. Rewriting the paths up front
    makes asset loading independent of the working directory.

    Args:
        stylesheet: Raw stylesheet text.
        root: Directory the relative URLs are written against.

    Returns:
        The stylesheet with every relative url() made absolute.
    """
    def _replace(match: re.Match) -> str:
        # Qt accepts forward slashes on every platform; backslashes in a
        # stylesheet url() are treated as escapes.
        resolved = (root / match.group(1).strip("'\"")).resolve().as_posix()
        return f"url({resolved})"

    return _RELATIVE_URL_RE.sub(_replace, stylesheet)
