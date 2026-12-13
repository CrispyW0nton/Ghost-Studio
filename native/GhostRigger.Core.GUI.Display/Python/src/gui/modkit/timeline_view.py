"""A painted timeline: one row per track, one block per shot."""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6 import QtCore, QtGui, QtWidgets

TRACKS = (
    ("Camera", "#63B3ED"), ("Line", "#4FD1C5"), ("Voice", "#48BB78"), ("Animation", "#A78BFA"),
    ("Sound", "#4FD1C5"), ("Music", "#A78BFA"), ("Lighting", "#E0B04B"), ("Effect", "#63B3ED"),
    ("Script", "#E0B04B"), ("Fade", "#F56565"),
)
_LABEL, _RULER, _ROW = 92, 26, 40


@dataclass
class Shot:
    key: str
    start: float
    seconds: float
    tracks: dict[str, str] = field(default_factory=dict)
    spans: dict[str, tuple[float, float]] = field(default_factory=dict)


class TimelineView(QtWidgets.QWidget):
    shotSelected = QtCore.Signal(str)
    scrubbed = QtCore.Signal(float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.shots: list[Shot] = []
        self.selected = ""
        self.time = 0.0
        self.scale = 48.0  # pixels per second
        self.setMinimumHeight(_RULER + _ROW * len(TRACKS) + 4)

    @property
    def length(self) -> float:
        return self.shots[-1].start + self.shots[-1].seconds if self.shots else 0.0

    def set_shots(self, shots: list[Shot]) -> None:
        self.shots = shots
        self._resize()

    def set_scale(self, pixels: int) -> None:
        self.scale = float(pixels)
        self._resize()

    def set_time(self, seconds: float) -> None:
        self.time = seconds
        self.update()

    def shot_at(self, seconds: float) -> Shot | None:
        return next((s for s in self.shots if s.start <= seconds < s.start + s.seconds), None)

    def _resize(self) -> None:
        self.setMinimumWidth(int(_LABEL + self.length * self.scale) + 60)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        colours, role = self.palette(), QtGui.QPalette.ColorRole
        text, muted = colours.color(role.Text), colours.color(role.PlaceholderText)
        painter.fillRect(self.rect(), colours.color(role.Base))
        for row, (name, _colour) in enumerate(TRACKS):
            y = _RULER + row * _ROW
            if row % 2 == 0:
                painter.fillRect(0, y, self.width(), _ROW, colours.color(role.AlternateBase))
            painter.setPen(muted)
            painter.drawText(QtCore.QRectF(10, y, _LABEL - 12, _ROW), QtCore.Qt.AlignmentFlag.AlignVCenter, name)
        step = next((s for s in (1, 2, 5, 10, 30, 60) if s * self.scale >= 56), 60)
        for second in range(0, int(self.length) + step + 1, step):
            x = _LABEL + second * self.scale
            painter.setPen(muted)
            painter.drawText(QtCore.QPointF(x + 3, 17), f"{second // 60}:{second % 60:02d}")
            faint = QtGui.QColor(muted)
            faint.setAlpha(50)
            painter.setPen(faint)
            painter.drawLine(QtCore.QPointF(x, 0), QtCore.QPointF(x, self.height()))
        fits = QtGui.QFontMetrics(self.font())
        for shot in self.shots:
            for row, (name, colour) in enumerate(TRACKS):
                value = shot.tracks.get(name)
                if not value:
                    continue
                start, seconds = shot.spans.get(name, (shot.start, shot.seconds))
                x, width = _LABEL + start * self.scale, max(3.0, seconds * self.scale - 2)
                block = QtCore.QRectF(x, _RULER + row * _ROW + 5, width, _ROW - 10)
                fill = QtGui.QColor(colour)
                fill.setAlpha(150 if shot.key == self.selected else 70)
                painter.setPen(QtGui.QPen(QtGui.QColor(colour), 2 if shot.key == self.selected else 1))
                painter.setBrush(fill)
                painter.drawRoundedRect(block, 4, 4)
                painter.setPen(text)
                label = fits.elidedText(value, QtCore.Qt.TextElideMode.ElideRight, int(width) - 10)
                painter.drawText(block.adjusted(6, 0, -4, 0), QtCore.Qt.AlignmentFlag.AlignVCenter, label)
        x = _LABEL + self.time * self.scale
        painter.setPen(QtGui.QPen(colours.color(role.Highlight).lighter(220), 2))
        painter.drawLine(QtCore.QPointF(x, 0), QtCore.QPointF(x, self.height()))
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self._scrub(event.position().x())
        if (shot := self.shot_at(self.time)) is not None:
            self.shotSelected.emit(shot.key)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        self._scrub(event.position().x())

    def _scrub(self, x: float) -> None:
        self.set_time(max(0.0, min(self.length, (x - _LABEL) / self.scale)))
        self.scrubbed.emit(self.time)
