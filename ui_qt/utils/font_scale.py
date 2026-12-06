"""Resolve designed stylesheets to the user's theme and UI type size.

Every stylesheet in the app — the application theme and the ones widgets set
on themselves — is written at 100% with ``@token`` colours. This module turns
that source into what Qt actually receives: palette tokens substituted and
every ``font-size`` multiplied by the chosen scale. Widgets keep their source
stylesheet in a dynamic property so a later theme or size change can redo the
resolution without compounding.

When the application already has a live widget tree, replacing
``QApplication.styleSheet()`` triggers Qt's O(N * depth) repolish cascade
across every widget in the process (visible or hidden). Live font-scale
switches therefore keep the base theme stylesheet on ``QApplication`` and apply
a compact font-size-only override to visible subtrees only, syncing hidden
``QStackedWidget`` pages and hidden windows lazily on ``Show``/``Polish``.
"""
from __future__ import annotations

import re
import sys
from typing import Callable, Optional

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication, QStackedWidget, QWidget

from services.settings import UiTheme
from ui_qt.utils.palette import DARK, LIGHT, resolve_tokens

_FONT_SIZE_RE = re.compile(
    r"(font-size:\s*)(\d+(?:\.\d+)?)(px|pt)",
    re.IGNORECASE,
)
_SOURCE_PROP = "unscaledStyleSheet"
_RESOLVED_PROP = "scaledStyleSheet"
_SCALED_FONT_PROP = "scaledFontSpec"
_OVERLAY_ACTIVE_PROP = "fontScaleOverlayActive"
_SCALED_FONT_OVERLAY_PROP = "fontScaleExplicitFontOverlay"
_STYLE_GEN_PROP = "fontScaleGen"
_DEFERRED_ROOT_PROP = "fontScaleDeferred"
_SPLIT_CONTAINER_PROP = "fontScaleSplitContainer"
_BASE_APP_POINT_SIZE = 10
# Below this widget count (startup and unit tests) updating QApplication's
# stylesheet directly takes ~2 ms and keeps QApplication.styleSheet() in sync.
_APP_STYLESHEET_WIDGET_LIMIT = 25


_SEGOE_UI_RE = re.compile(r"""["']Segoe UI["']""", re.IGNORECASE)


def _default_ui_font_family() -> str:
    """Native UI font family for this platform (avoids missing-font alias scans)."""
    from services.system.desktop_session import use_omarchy_ui

    if use_omarchy_ui():
        return "Noto Sans"
    if sys.platform == "darwin":
        return ".AppleSystemUIFont"
    return "Segoe UI"


def _platform_font_stylesheet(stylesheet: str) -> str:
    """Replace missing Windows font references with macOS's native UI font."""
    if sys.platform == "darwin" and stylesheet and "segoe ui" in stylesheet.lower():
        return _SEGOE_UI_RE.sub('".AppleSystemUIFont"', stylesheet)
    return stylesheet


def ui_font_family(app: Optional[QApplication] = None) -> str:
    """Return the active UI font family, respecting platform/Omarchy setup."""
    instance = app or QApplication.instance()
    if instance is not None:
        family = instance.font().family()
        if family:
            return family
    return _default_ui_font_family()


def scaled_font(
    point_size: float,
    weight: Optional[QFont.Weight | int] = None,
    *,
    family: Optional[str] = None,
    scale: Optional[float] = None,
) -> QFont:
    """Build a ``QFont`` scaled by the active UI font scale.

    Uses the application's configured font family rather than hardcoding
    ``"Segoe UI"``, so macOS, Linux/Omarchy, and Windows stay consistent and
    respond to Settings → Text Size.
    """
    factor = current_ui_font_scale() if scale is None else float(scale)
    font = QFont(family or ui_font_family())
    font.setPointSizeF(max(6.0, round(float(point_size) * factor * 2.0) / 2.0))
    if weight is not None:
        font.setWeight(weight)
    return font


def apply_scaled_font(
    widget: QWidget,
    point_size: float,
    weight: Optional[QFont.Weight | int] = None,
    *,
    family: Optional[str] = None,
) -> QFont:
    """Apply a scaled font to ``widget`` and remember its base spec for live rescaling."""
    widget.setProperty(_SCALED_FONT_PROP, (float(point_size), weight, family))
    scale = current_ui_font_scale()
    font = scaled_font(point_size, weight, family=family, scale=scale)
    if _ancestor_has_current_overlay(widget):
        _sync_explicit_font_overlay(widget, font, scale, active=True)
    widget.setFont(font)
    return font


_current_percent: int = 100
_theme_preference: str = UiTheme.DARK
_theme_manager = None
_resolving = False
_app_stylesheet_scale: Optional[int] = None
_app_stylesheet_theme_key: Optional[tuple] = None
_style_generation: int = 0
_deferred_windows: list[QWidget] = []
_deferred_after_callbacks: list[Callable[[], None]] = []
_deferred_timer: Optional[QTimer] = None


def current_ui_font_scale() -> float:
    """The active scale as a multiplier of the designed theme (1.0 = 100%)."""
    return _current_percent / 100.0


def current_ui_font_scale_percent() -> int:
    return _current_percent


def scale_qss_fonts(stylesheet: str, scale: float) -> str:
    """Multiply every ``font-size`` in ``stylesheet`` by ``scale``.

    Other length properties are left alone so padding and control sizes stay
    at their designed values. A scale of 1.0 returns ``stylesheet`` unchanged.
    """
    if not stylesheet or abs(scale - 1.0) < 1e-6:
        return stylesheet

    def _replace(match: re.Match) -> str:
        prefix, number, unit = match.group(1), match.group(2), match.group(3)
        value = float(number) * scale
        if "." in number:
            scaled = f"{value:.1f}".rstrip("0").rstrip(".")
        else:
            scaled = str(max(1, int(round(value))))
        return f"{prefix}{scaled}{unit}"

    return _FONT_SIZE_RE.sub(_replace, stylesheet)


def resolve_stylesheet(source: str, scale: Optional[float] = None) -> str:
    """Substitute palette tokens in ``source`` and scale its font sizes."""
    from ui_qt.utils.omarchy_theme import desktop_stylesheet

    if scale is None:
        scale = current_ui_font_scale()
    resolved = _platform_font_stylesheet(desktop_stylesheet(resolve_tokens(source)))
    return scale_qss_fonts(resolved, scale)


def _needs_resolution(sheet: str) -> bool:
    lowered = sheet.lower()
    return (
        "font-size" in lowered
        or "@" in sheet
        or (sys.platform == "darwin" and "segoe ui" in lowered)
    )


def _is_deleted(widget: Optional[QWidget]) -> bool:
    if widget is None:
        return True
    try:
        from PyQt6 import sip

        return sip.isdeleted(widget)
    except Exception:
        return False


def _current_theme_key(manager) -> Optional[tuple]:
    if manager is None:
        return None
    from services.system.desktop_session import use_omarchy_ui

    return (id(manager), manager.palette, use_omarchy_ui())


def _active_font_overlay(scale: Optional[float] = None) -> str:
    manager = _theme_manager
    if manager is None or _app_stylesheet_scale is None:
        return ""
    if _current_percent == _app_stylesheet_scale:
        return ""
    target = current_ui_font_scale() if scale is None else float(scale)
    return manager.font_size_stylesheet(target)


def _cancel_deferred_updates() -> None:
    global _deferred_timer
    if _deferred_timer is not None:
        try:
            _deferred_timer.stop()
        except RuntimeError:
            pass
    _deferred_windows.clear()
    _deferred_after_callbacks.clear()


def _schedule_deferred_flush(app: QApplication) -> None:
    global _deferred_timer
    if _deferred_timer is None or _is_deleted(_deferred_timer):
        _deferred_timer = QTimer(app)
        _deferred_timer.setSingleShot(True)
        _deferred_timer.timeout.connect(lambda: _flush_next_deferred_window(app))
    _deferred_timer.start(0)


def _flush_next_deferred_window(app: QApplication) -> None:
    scale = current_ui_font_scale()
    overlay = _active_font_overlay(scale)
    while _deferred_windows:
        window = _deferred_windows.pop(0)
        if _is_deleted(window):
            continue
        if not window.isVisible():
            window.setProperty(_DEFERRED_ROOT_PROP, True)
            continue
        if window.property(_STYLE_GEN_PROP) == _style_generation:
            continue
        _apply_font_scale_to_window(window, scale, overlay)
        if _deferred_windows:
            _schedule_deferred_flush(app)
            return

    callbacks = list(_deferred_after_callbacks)
    _deferred_after_callbacks.clear()
    for callback in callbacks:
        callback()


def _sync_explicit_font_overlay(
    widget: QWidget, font: QFont, scale: float, *, active: bool
) -> None:
    """Protect ``apply_scaled_font`` widgets from ancestor font-size overlays.

    In Qt, a ``QWidget { font-size: ... }`` rule on an ancestor widget's
    stylesheet takes precedence over a descendant's ``setFont()`` call, even
    though the same rule on ``QApplication`` does not. When an ancestor holds
    a font-size overlay, attach a matching ``font-size`` declaration to the
    explicitly-scaled widget itself (preserving its own local stylesheet) and
    remove it again once the overlay clears.
    """
    global _resolving
    had_guard = bool(widget.property(_SCALED_FONT_OVERLAY_PROP))
    # Widgets targeted by a specific #id or [prop=...] font-size rule in the
    # theme stylesheet (such as PrimaryButton / downloadsFlatButton /
    # tone="neutral" buttons) already receive their scaled font size from the
    # ancestor overlay; attaching an inline pt font-size would override the QSS.
    if (
        active
        and _theme_manager is not None
        and getattr(_theme_manager, "has_font_size_rule", None) is not None
        and _theme_manager.has_font_size_rule(widget)
    ):
        active = False
    if not active:
        if not had_guard:
            return
        local_source = _extract_local_source(widget)
        resolved_local = (
            resolve_stylesheet(local_source, scale)
            if local_source and _needs_resolution(local_source)
            else local_source
        )
        widget.setProperty(_SCALED_FONT_OVERLAY_PROP, False)
        widget.setProperty(_RESOLVED_PROP, resolved_local)
        if widget.styleSheet() != resolved_local:
            _resolving = True
            try:
                widget.setStyleSheet(resolved_local)
            finally:
                _resolving = False
        return

    local_source = _extract_local_source(widget)
    if local_source and "font-size" in local_source.lower():
        return
    resolved_local = (
        resolve_stylesheet(local_source, scale)
        if local_source and _needs_resolution(local_source)
        else local_source
    )
    pt = font.pointSizeF()
    pt_str = f"{pt:.1f}".rstrip("0").rstrip(".")
    if resolved_local and "{" in resolved_local:
        cls = widget.metaObject().className().replace("::", "--")
        combined = f"{resolved_local}\n{cls} {{ font-size: {pt_str}pt; }}"
    elif resolved_local:
        combined = f"{resolved_local}\nfont-size: {pt_str}pt;"
    else:
        combined = f"font-size: {pt_str}pt;"
    widget.setProperty(_SCALED_FONT_OVERLAY_PROP, True)
    widget.setProperty(_RESOLVED_PROP, combined)
    if widget.styleSheet() != combined:
        _resolving = True
        try:
            widget.setStyleSheet(combined)
        finally:
            _resolving = False


def _apply_scaled_font_prop(
    widget: QWidget, scale: float, *, under_overlay: bool = False
) -> None:
    font_spec = widget.property(_SCALED_FONT_PROP)
    if isinstance(font_spec, tuple) and len(font_spec) == 3:
        base_pt, weight, family = font_spec
        font = scaled_font(base_pt, weight, family=family, scale=scale)
        _sync_explicit_font_overlay(widget, font, scale, active=under_overlay)
        widget.setFont(font)


def _extract_local_source(widget: QWidget) -> str:
    """Return ``widget``'s own unscaled local stylesheet, excluding any overlay."""
    source = widget.property(_SOURCE_PROP)
    if isinstance(source, str):
        return source
    if widget.property(_OVERLAY_ACTIVE_PROP) or widget.property(_SCALED_FONT_OVERLAY_PROP):
        return ""
    sheet = widget.styleSheet()
    if not sheet:
        return ""
    last_resolved = widget.property(_RESOLVED_PROP)
    if isinstance(last_resolved, str) and sheet == last_resolved:
        return ""
    widget.setProperty(_SOURCE_PROP, sheet)
    return sheet


def _resolve_single_widget_local_stylesheet(widget: QWidget, scale: float) -> None:
    global _resolving
    source = widget.property(_SOURCE_PROP)
    if not isinstance(source, str):
        sheet = widget.styleSheet()
        if not sheet or not _needs_resolution(sheet):
            return
        last_resolved = widget.property(_RESOLVED_PROP)
        if isinstance(last_resolved, str) and sheet == last_resolved:
            return
        source = sheet
        widget.setProperty(_SOURCE_PROP, source)
    elif not source:
        return
    resolved = resolve_stylesheet(source, scale) if _needs_resolution(source) else source
    widget.setProperty(_RESOLVED_PROP, resolved)
    if widget.styleSheet() == resolved:
        return
    _resolving = True
    try:
        widget.setStyleSheet(resolved)
    finally:
        _resolving = False


def _clear_overlay_on_widget(widget: QWidget, scale: float) -> None:
    global _resolving
    if not widget.property(_OVERLAY_ACTIVE_PROP):
        return
    local_source = _extract_local_source(widget)
    resolved_local = (
        resolve_stylesheet(local_source, scale)
        if local_source and _needs_resolution(local_source)
        else local_source
    )
    widget.setProperty(_OVERLAY_ACTIVE_PROP, False)
    widget.setProperty(_RESOLVED_PROP, resolved_local)
    if widget.styleSheet() == resolved_local:
        return
    _resolving = True
    try:
        widget.setStyleSheet(resolved_local)
    finally:
        _resolving = False


def _apply_overlay_to_root(root: QWidget, scale: float, overlay: str) -> None:
    """Apply ``overlay`` (or clear it) to ``root`` and resolve its descendants."""
    global _resolving
    if _is_deleted(root):
        return

    _apply_scaled_font_prop(root, scale)

    had_overlay = bool(root.property(_OVERLAY_ACTIVE_PROP))
    if overlay or had_overlay:
        local_source = _extract_local_source(root)
        resolved_local = (
            resolve_stylesheet(local_source, scale)
            if local_source and _needs_resolution(local_source)
            else local_source
        )
        if overlay and resolved_local:
            combined = f"{overlay}\n{resolved_local}"
        else:
            combined = overlay or resolved_local
        root.setProperty(_OVERLAY_ACTIVE_PROP, bool(overlay))
        root.setProperty(_RESOLVED_PROP, combined)
        root.setProperty(_STYLE_GEN_PROP, _style_generation)
        root.setProperty(_DEFERRED_ROOT_PROP, False)
        if root.styleSheet() != combined:
            _resolving = True
            try:
                root.setStyleSheet(combined)
            finally:
                _resolving = False
    else:
        root.setProperty(_STYLE_GEN_PROP, _style_generation)
        root.setProperty(_DEFERRED_ROOT_PROP, False)
        _resolve_single_widget_local_stylesheet(root, scale)

    # Resolve custom fonts and widget-local stylesheets inside this subtree only.
    overlay_active = bool(overlay)
    for child in root.findChildren(QWidget):
        if _is_deleted(child) or child.isWindow():
            continue
        if child.property(_OVERLAY_ACTIVE_PROP):
            _clear_overlay_on_widget(child, scale)
        elif not child.property(_SCALED_FONT_OVERLAY_PROP):
            _resolve_single_widget_local_stylesheet(child, scale)
        _apply_scaled_font_prop(child, scale, under_overlay=overlay_active)
        if child.property(_DEFERRED_ROOT_PROP):
            child.setProperty(_DEFERRED_ROOT_PROP, False)


def _partition_window_roots(
    root: QWidget,
) -> tuple[list[QWidget], list[QWidget], list[QWidget]]:
    """Split ``root`` around any multi-page ``QStackedWidget``s.

    Returns ``(visible_roots, hidden_roots, split_containers)``. When ``root``
    has no multi-page ``QStackedWidget`` inside it, returns ``([root], [], [])``.
    """
    stacks = [
        stack
        for stack in root.findChildren(QStackedWidget)
        if not _is_deleted(stack) and stack.count() > 1
    ]
    if not stacks:
        return ([root], [], [])

    split_nodes: set[QWidget] = set()
    for stack in stacks:
        node: Optional[QWidget] = stack
        while node is not None:
            split_nodes.add(node)
            if node is root:
                break
            node = node.parentWidget()

    if root not in split_nodes:
        return ([root], [], [])

    visible_roots: list[QWidget] = []
    hidden_roots: list[QWidget] = []
    split_containers: list[QWidget] = []

    def _walk(container: QWidget) -> None:
        split_containers.append(container)
        if isinstance(container, QStackedWidget):
            current = container.currentWidget()
            for index in range(container.count()):
                page = container.widget(index)
                if page is None or _is_deleted(page):
                    continue
                if page is current and page.isVisible():
                    if page in split_nodes:
                        _walk(page)
                    else:
                        visible_roots.append(page)
                else:
                    hidden_roots.append(page)
            return
        for child in container.children():
            if not isinstance(child, QWidget) or child.isWindow() or _is_deleted(child):
                continue
            if child in split_nodes:
                if child.isVisible():
                    _walk(child)
                else:
                    hidden_roots.append(child)
            elif child.isVisible():
                visible_roots.append(child)
            else:
                hidden_roots.append(child)

    _walk(root)
    return visible_roots, hidden_roots, split_containers


def _apply_font_scale_to_window(window: QWidget, scale: float, overlay: str) -> None:
    """Apply ``overlay`` to visible subtrees of ``window`` in a single paint batch."""
    if _is_deleted(window):
        return

    visible_roots, hidden_roots, split_containers = _partition_window_roots(window)
    was_enabled = window.updatesEnabled()
    window.setUpdatesEnabled(False)
    try:
        for container in split_containers:
            if _is_deleted(container):
                continue
            container.setProperty(_SPLIT_CONTAINER_PROP, True)
            container.setProperty(_STYLE_GEN_PROP, _style_generation)
            container.setProperty(_DEFERRED_ROOT_PROP, False)
            _apply_scaled_font_prop(container, scale)
            if container.property(_OVERLAY_ACTIVE_PROP):
                _clear_overlay_on_widget(container, scale)
            else:
                _resolve_single_widget_local_stylesheet(container, scale)

        for root in visible_roots:
            _apply_overlay_to_root(root, scale, overlay)

        for hidden in hidden_roots:
            if not _is_deleted(hidden):
                hidden.setProperty(_DEFERRED_ROOT_PROP, True)

        window.setProperty(_STYLE_GEN_PROP, _style_generation)
        window.setProperty(_DEFERRED_ROOT_PROP, False)

        if split_containers and window.isWindow():
            QApplication.sendEvent(window, QEvent(QEvent.Type.FontChange))
    finally:
        if was_enabled and not _is_deleted(window):
            window.setUpdatesEnabled(True)


def _ancestor_has_current_overlay(widget: QWidget) -> bool:
    parent = widget.parentWidget()
    while parent is not None and not _is_deleted(parent):
        if (
            parent.property(_OVERLAY_ACTIVE_PROP)
            and parent.property(_STYLE_GEN_PROP) == _style_generation
        ):
            return True
        parent = parent.parentWidget()
    return False


def _sync_widget_on_show(widget: QWidget) -> None:
    if _resolving or _style_generation == 0 or _is_deleted(widget):
        return
    if widget.property(_STYLE_GEN_PROP) == _style_generation:
        return

    overlay = _active_font_overlay()
    is_deferred = bool(widget.property(_DEFERRED_ROOT_PROP))
    has_stale_overlay = bool(widget.property(_OVERLAY_ACTIVE_PROP))

    if not is_deferred and not has_stale_overlay:
        if not overlay:
            return
        if widget.isWindow():
            if _ancestor_has_current_overlay(widget):
                return
        else:
            parent = widget.parentWidget()
            if parent is None or _is_deleted(parent):
                return
            if not (
                parent.property(_SPLIT_CONTAINER_PROP)
                or isinstance(parent, QStackedWidget)
            ):
                return
            if _ancestor_has_current_overlay(widget):
                return

    _apply_font_scale_to_window(widget, current_ui_font_scale(), overlay)


def _sync_window_on_polish(window: QWidget) -> None:
    if _resolving or _style_generation == 0 or _is_deleted(window):
        return
    if window.property(_STYLE_GEN_PROP) == _style_generation:
        return
    overlay = _active_font_overlay()
    if not overlay and not window.property(_OVERLAY_ACTIVE_PROP):
        return
    if _ancestor_has_current_overlay(window):
        return
    _apply_font_scale_to_window(window, current_ui_font_scale(), overlay)


def apply_ui_font_scale(
    percent: int,
    *,
    app: Optional[QApplication] = None,
    theme_manager=None,
    defer_background: bool = False,
    priority_window: Optional[QWidget] = None,
    on_complete: Optional[Callable[[], None]] = None,
) -> None:
    """Apply ``percent`` to the application stylesheet, default font, and widgets.

    Widget-local stylesheets are re-resolved from their stored source so
    changing the size twice does not compound.

    When a populated widget tree already has the active theme on
    ``QApplication``, live font-scale switches avoid ``QApplication.setStyleSheet``
    (which repolishes every widget quadratically) and instead apply a compact
    font-size override to visible subtrees, updating hidden pages and windows
    lazily when shown. Pass ``defer_background=True`` to update the foreground
    window synchronously and finish other visible windows on the next tick.
    """
    global _current_percent, _theme_manager, _resolving
    global _app_stylesheet_scale, _app_stylesheet_theme_key, _style_generation

    _cancel_deferred_updates()

    _current_percent = int(percent)
    if theme_manager is not None:
        _theme_manager = theme_manager

    instance = app or QApplication.instance()
    if instance is None:
        if on_complete is not None:
            on_complete()
        return

    scale = _current_percent / 100.0
    manager = _theme_manager
    theme_key = _current_theme_key(manager)

    family = _default_ui_font_family()
    instance.setFont(QFont(family, max(6, int(round(_BASE_APP_POINT_SIZE * scale)))))

    all_widgets = instance.allWidgets()
    can_use_overlay = (
        manager is not None
        and bool(instance.styleSheet())
        and _app_stylesheet_scale is not None
        and _app_stylesheet_theme_key == theme_key
        and len(all_widgets) > _APP_STYLESHEET_WIDGET_LIMIT
    )

    if can_use_overlay:
        _style_generation += 1
        overlay = _active_font_overlay(scale)
        top_levels = [
            w for w in instance.topLevelWidgets() if not _is_deleted(w)
        ]
        visible_windows = [w for w in top_levels if w.isVisible()]
        hidden_windows = [w for w in top_levels if not w.isVisible()]

        for hidden in hidden_windows:
            hidden.setProperty(_DEFERRED_ROOT_PROP, True)

        first = priority_window if not _is_deleted(priority_window) else None
        if first is None or first not in visible_windows:
            first = instance.activeWindow()
        if first is not None and first in visible_windows:
            visible_windows.remove(first)
            visible_windows.insert(0, first)

        if defer_background and len(visible_windows) > 1:
            _apply_font_scale_to_window(visible_windows[0], scale, overlay)
            _deferred_windows.extend(visible_windows[1:])
            if on_complete is not None:
                _deferred_after_callbacks.append(on_complete)
            _schedule_deferred_flush(instance)
        else:
            for window in visible_windows:
                _apply_font_scale_to_window(window, scale, overlay)
            if on_complete is not None:
                on_complete()
        return

    # Full-application stylesheet path (startup, small test trees, or theme swap).
    _style_generation += 1
    visible_top = [
        w
        for w in instance.topLevelWidgets()
        if not _is_deleted(w) and w.isVisible() and w.updatesEnabled()
    ]
    for w in visible_top:
        w.setUpdatesEnabled(False)
    try:
        for widget in all_widgets:
            if _is_deleted(widget):
                continue
            if widget.property(_OVERLAY_ACTIVE_PROP):
                _clear_overlay_on_widget(widget, scale)
            if widget.property(_SCALED_FONT_OVERLAY_PROP):
                _sync_explicit_font_overlay(widget, widget.font(), scale, active=False)
            if widget.property(_DEFERRED_ROOT_PROP):
                widget.setProperty(_DEFERRED_ROOT_PROP, False)
            if widget.property(_SPLIT_CONTAINER_PROP):
                widget.setProperty(_SPLIT_CONTAINER_PROP, False)

        if manager is not None:
            sheet = manager.scaled_stylesheet(scale)
            if sheet:
                _resolving = True
                try:
                    instance.setStyleSheet(sheet)
                finally:
                    _resolving = False
                _app_stylesheet_scale = _current_percent
                _app_stylesheet_theme_key = theme_key
        else:
            _app_stylesheet_scale = None
            _app_stylesheet_theme_key = None

        _resolve_widget_stylesheets(instance, scale)
    finally:
        for w in visible_top:
            if not _is_deleted(w):
                w.setUpdatesEnabled(True)

    if on_complete is not None:
        on_complete()


def current_ui_theme_preference() -> str:
    """The ``UiTheme`` value last applied (``dark``, ``light``, or ``system``)."""
    return _theme_preference


def resolve_theme_preference(
    preference: str, app: Optional[QApplication] = None
) -> str:
    """Map a ``UiTheme`` preference to a palette name.

    "System" reads the platform colour scheme, which is only meaningful while
    no explicit scheme is pinned on the style hints.
    """
    if preference == UiTheme.LIGHT:
        return LIGHT
    if preference != UiTheme.SYSTEM:
        return DARK
    instance = app or QApplication.instance()
    if instance is None:
        return DARK
    scheme = instance.styleHints().colorScheme()
    return LIGHT if scheme == Qt.ColorScheme.Light else DARK


def apply_ui_theme(
    preference: str,
    *,
    app: Optional[QApplication] = None,
    theme_manager=None,
) -> bool:
    """Apply a ``UiTheme`` preference and restyle the application and every widget.

    Returns True when the palette changed. The application stylesheet, the
    ``QPalette``, and each widget-local stylesheet are all re-resolved;
    painted widgets repaint because Qt repolishes everything when the
    application stylesheet is replaced.

    An explicit theme pins the platform colour scheme so the window frame
    matches. "System" must leave that hint alone: pinning it would replace
    the value the theme is resolved from and silence ``colorSchemeChanged``.
    """
    global _theme_manager, _theme_preference

    if theme_manager is not None:
        _theme_manager = theme_manager
    manager = _theme_manager
    if manager is None:
        return False

    _theme_preference = preference
    instance = app or QApplication.instance()
    follow_system = preference == UiTheme.SYSTEM
    if follow_system and instance is not None:
        try:
            instance.styleHints().unsetColorScheme()
        except AttributeError:  # Qt < 6.8
            pass

    from services.system.desktop_session import use_omarchy_ui

    desktop_palette = preference == UiTheme.OMARCHY or (
        follow_system and use_omarchy_ui()
    )
    changed = manager.set_theme(
        resolve_theme_preference(preference, instance), desktop_palette=desktop_palette
    )
    if instance is not None:
        manager.apply_platform_palette(instance, pin_color_scheme=not follow_system)
    if changed:
        apply_ui_font_scale(_current_percent, app=instance)
    return changed


def _resolve_widget_stylesheets(app: QApplication, scale: float) -> None:
    for widget in app.allWidgets():
        if _is_deleted(widget):
            continue
        _apply_scaled_font_prop(widget, scale)
        _resolve_single_widget_local_stylesheet(widget, scale)


def _resolve_widget_on_style_change(widget: QWidget, scale: float) -> None:
    """Treat a new widget stylesheet as designed source and resolve it."""
    global _resolving
    if _resolving or _is_deleted(widget):
        return
    sheet = widget.styleSheet()
    last_resolved = widget.property(_RESOLVED_PROP)
    if isinstance(last_resolved, str) and sheet == last_resolved:
        return

    if widget.property(_OVERLAY_ACTIVE_PROP):
        widget.setProperty(_SOURCE_PROP, sheet)
        overlay = _active_font_overlay(scale)
        resolved_local = (
            resolve_stylesheet(sheet, scale)
            if sheet and _needs_resolution(sheet)
            else sheet
        )
        combined = (
            f"{overlay}\n{resolved_local}"
            if (overlay and resolved_local)
            else (overlay or resolved_local)
        )
        widget.setProperty(_OVERLAY_ACTIVE_PROP, bool(overlay))
        widget.setProperty(_RESOLVED_PROP, combined)
        widget.setProperty(_STYLE_GEN_PROP, _style_generation)
        if combined == sheet:
            return
        _resolving = True
        try:
            widget.setStyleSheet(combined)
        finally:
            _resolving = False
        return

    if not sheet or not _needs_resolution(sheet):
        return
    widget.setProperty(_SOURCE_PROP, sheet)
    resolved = resolve_stylesheet(sheet, scale)
    widget.setProperty(_RESOLVED_PROP, resolved)
    if resolved == sheet:
        return
    _resolving = True
    try:
        widget.setStyleSheet(resolved)
    finally:
        _resolving = False


class WidgetStyleFilter(QObject):
    """Resolve widget-local stylesheets and lazily sync deferred font scaling.

    The application stylesheet is resolved in one pass. Controls that set
    their own stylesheet after that still need the same token substitution
    and font multiply, including menus and dialogs created later in the
    session. Hidden pages and windows skipped during a live font-scale switch
    are synced here right before they paint.
    """

    def eventFilter(self, obj, event):
        etype = event.type()
        if etype == QEvent.Type.StyleChange:
            if isinstance(obj, QWidget):
                _resolve_widget_on_style_change(obj, current_ui_font_scale())
        elif etype == QEvent.Type.Show:
            if isinstance(obj, QWidget):
                _sync_widget_on_show(obj)
        elif etype == QEvent.Type.Polish:
            if isinstance(obj, QWidget) and obj.isWindow():
                _sync_window_on_polish(obj)
        return False
