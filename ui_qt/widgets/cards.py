"""Reusable card containers."""
from PyQt6.QtWidgets import (
    QAbstractScrollArea,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)
from PyQt6.QtCore import QPropertyAnimation, Qt, pyqtProperty, pyqtSignal

from ui_qt.widgets.collapsible_header import CollapsibleSectionToggle
from ui_qt.utils.collapse_animation import (
    SECTION_COLLAPSE_DURATION_MS,
    SECTION_COLLAPSE_EASING,
    UNLIMITED_HEIGHT,
)
from ui_qt.utils.font_scale import scaled_font


class Card(QWidget):
    """Card container styled by the application theme."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(16, 16, 16, 16)
        self.layout.setSpacing(12)
        self.setMinimumHeight(100)


class HeaderCard(Card):
    """Card with a header section.

    When ``collapsible`` is True, a chevron toggle is shown in the header and
    the body lives in a dedicated ``content_widget`` that hides on collapse,
    letting the card shrink to just its header to reclaim vertical space.
    """

    #: Emitted when the collapsed state changes (True == collapsed).
    toggled = pyqtSignal(bool)
    #: Emitted when an animated collapse/expand finishes without interruption.
    animation_finished = pyqtSignal(bool)

    #: Qt's QWIDGETSIZE_MAX — restores an unconstrained max height on expand.
    _EXPANDED_MAX_HEIGHT = UNLIMITED_HEIGHT
    #: Vertical gap between header and body inside a collapsible card.
    _COLLAPSIBLE_CONTENT_GAP = 12

    def __init__(self, title: str = "", parent=None, collapsible: bool = False):
        super().__init__(parent)

        self.collapsible = collapsible
        self._collapsed = False
        self._content_height = 0
        self._natural_content_height = 0
        self._target_content_height = 0
        self._animated_content_height = 0
        self._transitioning = False
        self._suppressed_scroll_areas: list[tuple[QAbstractScrollArea, Qt.ScrollBarPolicy]] = []

        self.header_layout = QHBoxLayout()
        self.header_layout.setContentsMargins(0, 0, 0, 0)
        self.header_layout.setSpacing(8)

        self.title_label = None
        self.section_toggle = None

        if collapsible:
            self.section_toggle = CollapsibleSectionToggle(
                title,
                expanded=False,
                expand_tooltip="Show transcription output",
                collapse_tooltip="Hide transcription output",
            )
            self.section_toggle.toggled_expanded.connect(self._on_section_toggled)

            self.header_layout.addStretch()
            self.header_layout.addWidget(self.section_toggle)
            self.header_layout.addStretch()
        else:
            self.title_label = QLabel(title)
            self.title_label.setObjectName("headerLabel")
            self.title_font = scaled_font(14)
            self.title_font.setBold(True)
            self.title_label.setFont(self.title_font)
            self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

            self.header_layout.addStretch()
            self.header_layout.addWidget(self.title_label)
            self.header_layout.addStretch()

        self.layout.insertLayout(0, self.header_layout)

        if collapsible:
            # Keep spacing inside content_widget so toggling visibility at
            # height 0 never adds or removes a sudden layout gap.
            self.layout.setSpacing(0)
            self.content_widget = QWidget()
            self.content_widget.setObjectName("cardContent")
            self.content_layout = QVBoxLayout(self.content_widget)
            self.content_layout.setContentsMargins(0, self._COLLAPSIBLE_CONTENT_GAP, 0, 0)
            self.content_layout.setSpacing(12)
            self.layout.addWidget(self.content_widget)
            self.setMinimumHeight(0)
        else:
            self.layout.insertSpacing(1, 12)

    def add_content_widget(self, widget):
        if self.collapsible:
            self.content_layout.addWidget(widget)
        else:
            self.layout.addWidget(widget)

    def set_title(self, title: str):
        if self.section_toggle is not None:
            self.section_toggle.set_title(title)
        elif self.title_label is not None:
            self.title_label.setText(title)

    @property
    def is_collapsed(self) -> bool:
        """Whether the card body is currently collapsed."""
        return self._collapsed

    @property
    def content_height(self) -> int:
        """Height of the body captured at the last collapse/expand."""
        return self._content_height

    @property
    def natural_content_height(self) -> int:
        """Natural expanded body height measured for the current transition."""
        return self._natural_content_height

    @property
    def is_animating(self) -> bool:
        """Whether a collapse or expand animation is starting or running."""
        if self._transitioning:
            return True
        anim = getattr(self, "_content_anim", None)
        return anim is not None and anim.state() == QPropertyAnimation.State.Running

    def set_target_content_height(self, height: int) -> None:
        """Override the expanded body target height (e.g. for an elastic window)."""
        if self.collapsible and not self._collapsed:
            self._target_content_height = max(0, int(height))

    def _collapsed_height(self) -> int:
        cm = self.contentsMargins()
        lm = self.layout.contentsMargins()
        header_h = max(
            self.header_layout.sizeHint().height(),
            self.header_layout.minimumSize().height(),
        )
        return cm.top() + lm.top() + header_h + lm.bottom() + cm.bottom()

    def settled_height_adjustment(self) -> int:
        """Delta from the card's live layout contribution to its settled height.

        While a collapse/expand animation is in progress, parent layouts read
        the card's live pinned height. Adding this adjustment lets callers
        (such as ``MainWindow._page_content_height``) compute the final settled
        page height immediately so window and card animate in lockstep.
        """
        if not self.collapsible or not self.is_animating:
            return 0
        current = min(
            max(
                self.sizeHint().height(),
                self.minimumSizeHint().height(),
                self.minimumHeight(),
            ),
            self.maximumHeight(),
        )
        collapsed_h = self._collapsed_height()
        settled = collapsed_h if self._collapsed else collapsed_h + self._natural_content_height
        return settled - current

    @pyqtProperty(int)
    def animatedContentHeight(self) -> int:
        return self._animated_content_height

    @animatedContentHeight.setter
    def animatedContentHeight(self, value: int) -> None:
        height = max(0, int(value))
        self._animated_content_height = height
        self.content_widget.setFixedHeight(height)
        self.setFixedHeight(self._collapsed_height() + height)

    def _on_section_toggled(self, expanded: bool):
        self.set_collapsed(not expanded)

    def _suppress_content_scrollbars(self) -> None:
        if self._suppressed_scroll_areas:
            return
        for area in self.content_widget.findChildren(QAbstractScrollArea):
            policy = area.verticalScrollBarPolicy()
            if policy != Qt.ScrollBarPolicy.ScrollBarAlwaysOff:
                self._suppressed_scroll_areas.append((area, policy))
                area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def _restore_content_scrollbars(self) -> None:
        areas, self._suppressed_scroll_areas = self._suppressed_scroll_areas, []
        for area, policy in areas:
            try:
                area.setVerticalScrollBarPolicy(policy)
            except RuntimeError:
                pass

    def set_collapsed(self, collapsed: bool, emit: bool = True):
        """Collapse or expand the card body.

        Args:
            collapsed: True to hide the body, False to show it.
            emit: Whether to emit the ``toggled`` signal (False during initial
                state restore so it doesn't trigger a window resize).
        """
        if not self.collapsible or collapsed == self._collapsed:
            return

        if emit:
            anim = getattr(self, "_content_anim", None)
            if anim is not None:
                anim.stop()
            start = (
                self.content_widget.height()
                if self.content_widget.isVisible()
                else 0
            )
            if collapsed:
                self._content_height = max(
                    start,
                    self.content_widget.sizeHint().height(),
                )
                self._natural_content_height = 0
                self._target_content_height = 0
                self._suppress_content_scrollbars()
            else:
                self._suppress_content_scrollbars()
                natural = self._content_natural_height()
                self._content_height = natural
                self._natural_content_height = natural
                self._target_content_height = natural
        elif collapsed:
            self._content_height = max(
                self.content_widget.height(),
                self.content_widget.sizeHint().height(),
            )

        self._collapsed = collapsed

        if self.section_toggle is not None:
            self.section_toggle.set_expanded(not collapsed, emit=False)

        if emit:
            self._transitioning = True
            self.content_widget.setVisible(True)
            self.animatedContentHeight = start
            try:
                self.toggled.emit(collapsed)
            finally:
                self._transitioning = False
            self._animate_content_visibility(collapsed, start=start)
        else:
            self._apply_collapsed_immediate(collapsed)

    def _apply_collapsed_immediate(self, collapsed: bool):
        if hasattr(self, "_content_anim") and self._content_anim is not None:
            self._content_anim.stop()
        self._transitioning = False
        self._restore_content_scrollbars()
        self.content_widget.setMinimumHeight(0)
        self.content_widget.setMaximumHeight(self._EXPANDED_MAX_HEIGHT)
        self.content_widget.setVisible(not collapsed)
        self._apply_card_size_policy(collapsed)

    def _content_animation(self) -> QPropertyAnimation:
        if not hasattr(self, "_content_anim") or self._content_anim is None:
            anim = QPropertyAnimation(self, b"animatedContentHeight", self)
            anim.setDuration(SECTION_COLLAPSE_DURATION_MS)
            anim.setEasingCurve(SECTION_COLLAPSE_EASING)
            self._content_anim = anim
        return self._content_anim

    def _content_natural_height(self) -> int:
        margins = self.layout.contentsMargins()
        avail_width = self.contentsRect().width() - margins.left() - margins.right()
        was_visible = self.content_widget.isVisible()
        prev_min_h = self.content_widget.minimumHeight()
        prev_max_h = self.content_widget.maximumHeight()
        self.content_widget.setMinimumHeight(0)
        self.content_widget.setMaximumHeight(self._EXPANDED_MAX_HEIGHT)
        if not was_visible:
            self.content_widget.setVisible(True)
        if avail_width > 0:
            self.content_widget.resize(avail_width, max(self.content_widget.height(), 1))
            self.content_layout.activate()
        else:
            self.content_widget.adjustSize()
        if self.content_layout.hasHeightForWidth() and avail_width > 0:
            natural = max(
                self.content_layout.heightForWidth(avail_width),
                self.content_layout.minimumHeightForWidth(avail_width),
            )
        else:
            natural = max(
                self.content_widget.sizeHint().height(),
                self.content_widget.minimumSizeHint().height(),
            )
        self.content_widget.setMinimumHeight(prev_min_h)
        self.content_widget.setMaximumHeight(prev_max_h)
        if not was_visible:
            self.content_widget.setVisible(False)
        return natural

    def _apply_card_size_policy(self, collapsed: bool):
        if collapsed:
            self.setMinimumHeight(0)
            self.layout.activate()
            self.setMaximumHeight(self._collapsed_height())
        else:
            self.setMinimumHeight(0)
            self.setMaximumHeight(self._EXPANDED_MAX_HEIGHT)
            self.updateGeometry()

    def _animate_content_visibility(self, collapsed: bool, *, start: int):
        end = 0 if collapsed else self._target_content_height

        def on_finished():
            self.content_widget.setMinimumHeight(0)
            self.content_widget.setMaximumHeight(self._EXPANDED_MAX_HEIGHT)
            if collapsed:
                self.content_widget.setVisible(False)
            self._apply_card_size_policy(collapsed)
            if not collapsed:
                self.content_layout.activate()
            self._restore_content_scrollbars()
            self.animation_finished.emit(collapsed)

        if start == end:
            on_finished()
            return

        anim = self._content_animation()
        anim.stop()
        self.animatedContentHeight = start
        anim.setStartValue(start)
        anim.setEndValue(end)
        try:
            anim.finished.disconnect()
        except (TypeError, RuntimeError):
            pass
        anim.finished.connect(on_finished, Qt.ConnectionType.SingleShotConnection)
        anim.start()
