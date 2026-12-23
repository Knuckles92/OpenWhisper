"""Details the selected remote computer reports to Quick Record."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QVBoxLayout, QWidget

from ui_qt.widgets.quick_record_stage import IconLabel, eliding_label, text_label
from ui_qt.widgets.remote_link import RemoteLinkGlyph
from ui_qt.widgets.studio import scaled


def divider() -> QFrame:
    line = QFrame()
    line.setObjectName("quickDivider")
    line.setFixedHeight(1)
    return line


def icon_label(filename: str, size: int, color: str = "text-secondary") -> IconLabel:
    label = IconLabel(size)
    label.set_icon(filename, color)
    return label


class RemoteDetails(QWidget):
    """Only shown for a live link. Optional rows disappear on older or CPU-only hosts."""

    def __init__(self):
        super().__init__()
        self.setObjectName("quickPlain")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 6, 0, 3)
        layout.addWidget(divider())
        head = QHBoxLayout()
        head.addWidget(text_label("Remote host", "quickCardTitle"))
        head.addStretch()
        head.addWidget(text_label("●  Connected", "quickConnected"))
        layout.addLayout(head)

        diagram = QGridLayout()
        diagram.setVerticalSpacing(3)
        diagram.setHorizontalSpacing(8)
        diagram.setColumnStretch(1, 1)
        for column, icon, color in ((0, "laptop-gray.svg", "text-body"), (2, "server-blue.svg", "accent-soft")):
            diagram.addWidget(icon_label(icon, 28, color), 0, column, 2, 1, Qt.AlignmentFlag.AlignCenter)
        self.host = eliding_label("quickCardTitle")
        self.route = eliding_label("quickNote")
        self.latency = eliding_label("quickNote")
        self.wire = RemoteLinkGlyph(wire_only=True)
        for label in (self.route, self.host, self.latency):
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        diagram.addWidget(text_label("This PC", "quickCardTitle"), 2, 0)
        diagram.addWidget(self.route, 0, 1)
        diagram.addWidget(self.wire, 1, 1)
        diagram.addWidget(self.latency, 2, 1)
        diagram.addWidget(self.host, 2, 2)
        layout.addLayout(diagram)

        self.hardware_line = divider()
        layout.addWidget(self.hardware_line)
        rows = QGridLayout()
        rows.setVerticalSpacing(10)
        rows.setHorizontalSpacing(12)
        rows.setColumnStretch(1, 1)
        self.facts = {}
        for i, key in enumerate(("GPU", "GPU memory", "Compute")):
            caption = text_label(key, "quickNote")
            value = eliding_label("quickValue")
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.facts[key] = (caption, value)
            rows.addWidget(caption, i, 0)
            rows.addWidget(value, i, 1)
        layout.addLayout(rows)
        self.hide()

    def apply_sizes(self) -> None:
        self.layout().setSpacing(scaled(10))
        # Keep the route and latency readable even for a fully qualified hostname.
        self.host.setMaximumWidth(scaled(100))

    def show_link(self, link) -> None:
        self.host.setText(link.host or "Host")
        self.route.setText(link.route)
        ms = link.latency_ms
        self.latency.setText("" if ms is None else ("<1" if ms < 1 else f"{ms:.0f}") + " ms latency")
        self.wire.set_link(link.state, busy=link.busy, replies=link.replies, beat=link.beat)
        gpu = link.gpu_name if link.device == "cuda" else ""
        memory = f"{link.gpu_memory_mib / 1024:g} GB" if gpu and link.gpu_memory_mib else ""
        precision = {"float16": "FP16", "float32": "FP32"}.get(link.compute_type, link.compute_type)
        compute = " · ".join(filter(None, (link.device.upper(), precision)))
        for key, detail in (("GPU", gpu), ("GPU memory", memory), ("Compute", compute)):
            caption, value = self.facts[key]
            value.setText(detail)
            value.setVisible(bool(detail))
            caption.setVisible(bool(detail))
        self.hardware_line.setVisible(bool(gpu or compute))
        self.show()
