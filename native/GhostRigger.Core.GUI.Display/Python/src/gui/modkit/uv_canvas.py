"""Interactive UV tile. Coordinates stay in UV space until paint or hit testing."""

from __future__ import annotations

import math

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit.uv_document import UvDocument
from src.core.modkit.uv_tools import run_uv_command

Qt = QtCore.Qt
Point = QtCore.QPointF
_LINE = "#4FD1C5"
_SELECT = "#E0B04B"
_PIN = "#A78BFA"
_FLIP = "#F56565"
_LOW = "#63B3ED"
_PASS = "#48BB78"


def _pen(color: QtGui.QColor, width: float = 1) -> QtGui.QPen:
    pen = QtGui.QPen(color)
    pen.setWidthF(width)
    pen.setCosmetic(True)
    return pen


def _polygon(path: QtGui.QPainterPath, triangle: np.ndarray) -> None:
    a, b, c = triangle
    ab, ac = b - a, c - a
    if ab[0] * ac[1] < ab[1] * ac[0]:
        b, c = c, b
    path.moveTo(*a)
    path.lineTo(*b)
    path.lineTo(*c)
    path.closeSubpath()


class UvCanvas(QtWidgets.QWidget):
    command = QtCore.Signal(str, dict)
    toolChanged = QtCore.Signal(str)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("uvCanvas")
        self.setAccessibleName("UV tile canvas")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(320, 300)
        self.setToolTip("Wheel zooms at the cursor. Middle-drag pans. F frames. Drag to box-select. Shift adds and Ctrl removes.")
        self.document: UvDocument | None = None
        self.background = "checker"
        self.image = QtGui.QImage()
        self.tool = "move"
        self.zoom = 0.0
        self.center = Point(0.5, 0.5)
        self.snap = "off"
        self.grid_step = 0.125
        self._meshes: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        self._paths: dict[str, QtGui.QPainterPath] = {}
        self._heat: dict[str, dict[int, QtGui.QPainterPath]] = {}
        self._selection = QtGui.QPainterPath()
        self._marks: dict[int, tuple[set[int], set[int]]] = {}
        self._mode = "island"
        self._pivot: np.ndarray | None = None
        self._start: Point | None = None
        self._end: Point | None = None
        self._last_pan: Point | None = None
        self._handle = ""

    def _path(self) -> QtGui.QPainterPath:
        path = QtGui.QPainterPath()
        path.setFillRule(Qt.FillRule.WindingFill)
        return path

    def set_document(self, doc: UvDocument | None, report: dict) -> None:
        self.document = doc
        self._meshes.clear()
        self._paths = {key: self._path() for key in ("faces", "seams", "flips", "overlap")}
        self._heat = {key: {i: self._path() for i in range(5)} for key in ("stretch", "density")}
        if doc is not None:
            issues = report.get("issues", {})
            flips = set(issues.get("flips", ()))
            overlap = set(issues.get("overlaps", ()))
            floor, ceiling = report.get("density_range") or (0.0, 0.0)
            for mesh_id in sorted(doc.active):
                mesh = doc.meshes[mesh_id]
                uv = mesh.uv[doc.channel]
                if uv is None:
                    continue
                edges = mesh.edges()
                uv = uv.copy()
                faces = mesh.faces.copy()
                self._meshes[mesh_id] = uv, faces
                for (a, b), refs in edges.items():
                    if len(refs) == 1:
                        self._paths["seams"].moveTo(*uv[a])
                        self._paths["seams"].lineTo(*uv[b])
                metrics = report.get("metrics", {}).get(mesh_id, {})
                for face_id, triangle in enumerate(uv[faces]):
                    _polygon(self._paths["faces"], triangle)
                    ref = mesh_id, face_id
                    if ref in flips:
                        _polygon(self._paths["flips"], triangle)
                    if ref in overlap:
                        _polygon(self._paths["overlap"], triangle)
                    if metrics:
                        stretch, density = metrics["stretch"][face_id], metrics["density"][face_id]
                        if np.isfinite(stretch):
                            band = int(min(4, max(0, math.log2(stretch) * 1.5)))
                            _polygon(self._heat["stretch"][band], triangle)
                        if np.isfinite(density):
                            band = 2 if ceiling <= floor else int(np.clip(4 * (density - floor) / (ceiling - floor), 0, 4))
                            _polygon(self._heat["density"][band], triangle)
        self.update_selection()

    def update_selection(self) -> None:
        self._selection = self._path()
        self._marks.clear()
        self._pivot = None
        if self.document is None:
            self.update()
            return
        self._mode = self.document.mode
        positions = []
        for mesh_id, (uv, faces) in self._meshes.items():
            mesh = self.document.meshes[mesh_id]
            pins = mesh.pins[self.document.channel]
            selection = self.document.selection.get(mesh_id)
            self._marks[mesh_id] = (pins.copy(), selection.vertices.copy() if selection else set())
            if selection is None:
                continue
            for face in selection.faces:
                _polygon(self._selection, uv[faces[face]])
            for a, b in selection.edges:
                self._selection.moveTo(*uv[a])
                self._selection.lineTo(*uv[b])
            movable = sorted(self.document.selected_vertices(mesh_id) - pins)
            if movable:
                positions.append(uv[movable])
        if positions:
            points = np.concatenate(positions)
            self._pivot = (points.min(0) + points.max(0)) / 2
        self.update()

    def _scale(self) -> float:
        return max(10.0, min(self.width(), self.height()) - 72.0) * (self.zoom or 1.0)

    def _transform(self) -> QtGui.QTransform:
        scale = self._scale()
        return QtGui.QTransform(scale, 0, 0, -scale,
                                self.width() / 2 - self.center.x() * scale,
                                self.height() / 2 + self.center.y() * scale)

    def _to_uv(self, point: Point) -> np.ndarray:
        p = self._transform().inverted()[0].map(point)
        return np.array((p.x(), p.y()))

    def frame(self, tile: bool = False) -> None:
        if self.document is None:
            self.center, self.zoom = Point(0.5, 0.5), 1.0
            self.update()
            return
        self._view("frame", {"tile": tile})

    def frame_tile(self) -> None:
        self.frame(tile=True)

    def _view(self, command: str, params: dict) -> None:
        view = run_uv_command(self.document, command, params)
        self.center, self.zoom = Point(*view["center"]), view["zoom"]
        self.update()

    def _tile(self, painter: QtGui.QPainter, transform: QtGui.QTransform) -> None:
        palette = self.palette()
        tile = QtCore.QRectF(transform.map(Point(0, 1)), transform.map(Point(1, 0)))
        painter.fillRect(tile, palette.base())
        if self.background == "texture" and not self.image.isNull():
            painter.drawImage(tile, self.image)
        elif self.background in ("checker", "texture"):
            cell = tile.width() / 8
            for row in range(8):
                for col in range(row % 2, 8, 2):
                    painter.fillRect(QtCore.QRectF(tile.x() + col * cell, tile.y() + row * cell, cell, cell), palette.alternateBase())
        line = palette.color(QtGui.QPalette.ColorRole.Mid)
        line.setAlpha(120)
        painter.setPen(_pen(line))
        step = max(self.grid_step, 1 / 256)
        if tile.width() * step >= 6:
            for i in range(1, math.ceil(1 / step)):
                uv = i * step
                painter.drawLine(transform.map(Point(uv, 0)), transform.map(Point(uv, 1)))
                painter.drawLine(transform.map(Point(0, uv)), transform.map(Point(1, uv)))
        painter.setPen(_pen(palette.color(QtGui.QPalette.ColorRole.Text)))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(tile)
        if tile.width() > 28:
            painter.drawText(tile.bottomLeft() + Point(0, 17), "0,0")
            painter.drawText(tile.topRight() + Point(-19, -8), "1,1")

    def _handles(self, pivot: Point) -> dict[str, Point]:
        if self.tool == "rotate":
            return {"rotate": pivot + Point(34, -34)}
        return {"u": pivot + Point(46, 0), "v": pivot + Point(0, -46), "both": pivot}

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), self.palette().window())
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform)
        transform = self._transform()
        self._tile(painter, transform)
        if not self._meshes:
            return
        painter.save()
        painter.setWorldTransform(transform)
        line = QtGui.QColor(_LINE)
        fill = QtGui.QColor(line)
        fill.setAlpha(68)
        painter.setBrush(fill)
        painter.setPen(_pen(line))
        painter.drawPath(self._paths["faces"])
        if self.background in self._heat:
            palette = (_PASS, _LINE, _SELECT, _PIN, _FLIP) if self.background == "stretch" else (_LOW, _LINE, _PASS, _SELECT, _FLIP)
            painter.setPen(Qt.PenStyle.NoPen)
            for color, path in zip(palette, self._heat[self.background].values()):
                fill = QtGui.QColor(color)
                fill.setAlpha(175)
                painter.setBrush(fill)
                painter.drawPath(path)
        flip = QtGui.QColor(_FLIP)
        flip.setAlpha(175)
        painter.setPen(_pen(QtGui.QColor(_FLIP)))
        painter.setBrush(flip)
        painter.drawPath(self._paths["flips"])
        painter.setBrush(QtGui.QBrush(QtGui.QColor(_PIN), Qt.BrushStyle.BDiagPattern))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPath(self._paths["overlap"])
        painter.setPen(_pen(line, 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(self._paths["seams"])
        mark = QtGui.QColor(_SELECT)
        highlight = QtGui.QColor(mark)
        highlight.setAlpha(82)
        painter.setPen(_pen(mark, 2))
        painter.setBrush(highlight)
        painter.drawPath(self._selection)
        painter.restore()
        if self._mode == "vertex" or any(pins for pins, _ in self._marks.values()):
            painter.setPen(Qt.PenStyle.NoPen)
            for i, (uv, faces) in self._meshes.items():
                pins, selected = self._marks[i]
                visible = np.unique(faces) if self._mode == "vertex" else sorted(pins)
                for v in visible:
                    pos = transform.map(Point(*uv[v]))
                    if not self.rect().contains(pos.toPoint()):
                        continue
                    color = _PIN if v in pins else _SELECT if v in selected else _LINE
                    painter.setBrush(QtGui.QColor(color))
                    painter.drawEllipse(pos, 3, 3)
        if self._pivot is not None:
            pivot = transform.map(Point(*self._pivot))
            painter.setPen(_pen(mark, 2))
            painter.setBrush(mark)
            for key, handle in self._handles(pivot).items():
                painter.drawLine(pivot, handle)
                if key == "rotate":
                    painter.drawEllipse(handle, 5, 5)
                else:
                    painter.drawRect(QtCore.QRectF(handle - Point(4, 4), handle + Point(4, 4)))
        if self._start is not None and self._end is not None:
            painter.setPen(_pen(mark))
            if self._handle:
                painter.drawLine(self._start, self._end)
            else:
                painter.setBrush(highlight)
                painter.drawRect(QtCore.QRectF(self._start, self._end).normalized())

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
        if self.document is not None:
            self._view("zoom", {"anchor": self._to_uv(event.position()).tolist(),
                                "factor": 1.2 ** (event.angleDelta().y() / 120)})
        event.accept()

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton and self.document is not None:
            self._last_pan = event.position()
        elif event.button() == Qt.MouseButton.LeftButton and self._meshes:
            self.setFocus()
            self._start = self._end = event.position()
            self._handle = ""
            if self._pivot is not None and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
                pivot = self._transform().map(Point(*self._pivot))
                for key, handle in self._handles(pivot).items():
                    if (handle - self._start).manhattanLength() <= 10:
                        self._handle = key
                        break
        self.update()

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._last_pan is not None:
            delta = (event.position() - self._last_pan) / self._scale()
            self._view("pan", {"delta": (-delta.x(), delta.y())})
            self._last_pan = event.position()
        elif self._start is not None:
            self._end = event.position()
        self.update()

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.MiddleButton:
            self._last_pan = None
        if event.button() == Qt.MouseButton.LeftButton and self._start is not None:
            end, start, handle = event.position(), self._start, self._handle
            self._start = self._end = None
            self._handle = ""
            if handle:
                if (end - start).manhattanLength() >= 3:
                    self._drag_transform(start, end, handle, event.modifiers())
            else:
                self._select_at(start, end, event.modifiers())
        self.update()

    def _drag_transform(self, start: Point, end: Point, handle: str, modifiers: Qt.KeyboardModifiers) -> None:
        a, b = self._to_uv(start), self._to_uv(end)
        delta = b - a
        params = {"pivot": self._pivot.tolist(), "snap": self.snap, "step": self.grid_step,
                  "constrain": bool(modifiers & Qt.KeyboardModifier.ShiftModifier)}
        if self.tool == "move":
            params.update(u=float(delta[0]) if handle != "v" else 0.0,
                          v=float(delta[1]) if handle != "u" else 0.0)
        elif self.tool == "rotate":
            a, b = a - self._pivot, b - self._pivot
            degrees = math.degrees(math.atan2(b[1], b[0]) - math.atan2(a[1], a[0]))
            params["degrees"] = degrees
        else:
            u, v = (end - start).x() / 46, -(end - start).y() / 46
            if handle == "both":
                u = v = u + v
            elif params["constrain"]:
                u = v if handle == "v" else u
            params.update(u=1 + (u if handle != "v" or params["constrain"] else 0),
                          v=1 + (v if handle != "u" else 0))
        self.command.emit(self.tool, params)

    def _select_at(self, start: Point, end: Point, modifiers: Qt.KeyboardModifiers) -> None:
        operation = "remove" if modifiers & Qt.KeyboardModifier.ControlModifier else "add" if modifiers & Qt.KeyboardModifier.ShiftModifier else "replace"
        if (end - start).manhattanLength() >= 5:
            self.command.emit("box_select", {"operation": operation,
                                             "corners": [self._to_uv(point).tolist() for point in (start, end)]})
        else:
            self.command.emit("pick", {"operation": operation, "point": self._to_uv(end).tolist(),
                                       "tolerance": 9 / self._scale()})

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        key = event.key()
        modes = {Qt.Key.Key_1: "vertex", Qt.Key.Key_2: "edge", Qt.Key.Key_3: "face", Qt.Key.Key_4: "island"}
        tools = {Qt.Key.Key_W: "move", Qt.Key.Key_E: "rotate", Qt.Key.Key_R: "scale"}
        if key == Qt.Key.Key_F:
            self.frame()
        elif key in tools:
            self.toolChanged.emit(tools[key])
        elif key in modes:
            self.command.emit("mode", {"mode": modes[key]})
        elif key in (Qt.Key.Key_A, Qt.Key.Key_L):
            self.command.emit("select_all" if key == Qt.Key.Key_A else "select_linked", {})
        elif event.matches(QtGui.QKeySequence.StandardKey.Undo):
            self.command.emit("undo", {})
        elif event.matches(QtGui.QKeySequence.StandardKey.Redo):
            self.command.emit("redo", {})
        else:
            super().keyPressEvent(event)
