"""Interactive, reusable graphics view for authoring graphs."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import hypot

from PySide6 import QtCore, QtGui, QtWidgets


@dataclass(frozen=True)
class NodeSpec:
    id: str
    title: str
    kind: str
    lines: Sequence[str]
    badge: str = ""
    footer: str = ""
    tags: Sequence[str] = ()
    x: float | None = None
    y: float | None = None
    portrait: QtGui.QPixmap | QtGui.QImage | None = None


@dataclass(frozen=True)
class EdgeSpec:
    src: str
    dst: str
    kind: str = "next"
    text: str = ""
    dashed: bool = False


_ACCENTS = {
    "start": "#48BB78", "line": "#4FD1C5", "choice": "#E0B04B",
    "condition": "#A78BFA", "script": "#63B3ED", "camera": "#63B3ED",
    "animation": "#A78BFA", "end": "#F56565", "stage": "#4FD1C5",
    "success": "#48BB78", "failure": "#F56565",
}
_WIDTH = 252
_HEIGHT = 124
_HEADER = 34
_PORT = 5
_Qt = QtCore.Qt
_Role = QtGui.QPalette.ColorRole


def _accent(kind: str, palette: QtGui.QPalette) -> QtGui.QColor:
    return QtGui.QColor(_ACCENTS[kind]) if kind in _ACCENTS else palette.color(_Role.Highlight)


def _blend(first: QtGui.QColor, second: QtGui.QColor, amount: float) -> QtGui.QColor:
    return QtGui.QColor.fromRgbF(*(a + (b - a) * amount for a, b in zip(first.getRgbF(), second.getRgbF())))


class _Node(QtWidgets.QGraphicsItem):
    def __init__(self, canvas: GraphCanvas, spec: NodeSpec) -> None:
        super().__init__()
        self.canvas = canvas
        self.spec = spec
        self.card = QtCore.QRectF(0, 0, _WIDTH, _HEIGHT)
        self.edges: list[_Edge] = []
        self.highlighted = False
        flags = self.GraphicsItemFlag
        self.setFlags(flags.ItemIsSelectable | flags.ItemIsMovable | flags.ItemSendsGeometryChanges)
        self.setCacheMode(self.CacheMode.DeviceCoordinateCache)
        self.setZValue(1)
        body = (spec.lines,) if isinstance(spec.lines, str) else spec.lines
        self.setToolTip("\n".join(filter(None, (spec.title, *body, spec.footer, *spec.tags))))
        self.portrait = QtGui.QPixmap.fromImage(spec.portrait) if isinstance(spec.portrait, QtGui.QImage) else spec.portrait

    def boundingRect(self) -> QtCore.QRectF:
        return self.card.adjusted(-_PORT - 2, -_PORT - 2, _PORT + 2, _PORT + 2)

    def shape(self) -> QtGui.QPainterPath:
        shape = QtGui.QPainterPath()
        shape.addRoundedRect(self.card, 8, 8)
        for output in (False, True):
            shape.addEllipse(self.port(output), _PORT + 2, _PORT + 2)
        return shape

    def port(self, output: bool) -> QtCore.QPointF:
        if self.canvas.direction == "LR":
            return QtCore.QPointF(_WIDTH if output else 0, _HEIGHT / 2)
        return QtCore.QPointF(_WIDTH / 2, _HEIGHT if output else 0)

    def itemChange(self, change, value):
        if change == self.GraphicsItemChange.ItemPositionHasChanged and not self.canvas._placing:
            for edge in self.edges:
                edge.rebuild()
            self.canvas._invalidate_map()
        return super().itemChange(change, value)

    def paint(self, painter: QtGui.QPainter, option, widget=None) -> None:
        palette = self.canvas.palette()
        accent = _accent(self.spec.kind, palette)
        base = palette.color(_Role.Base)
        ink = palette.color(_Role.Text)
        header = _blend(base, accent, 0.24)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        frame = QtGui.QPainterPath()
        frame.addRoundedRect(self.card, 8, 8)
        painter.fillPath(frame, base)
        painter.save()
        painter.setClipPath(frame)
        painter.fillRect(QtCore.QRectF(0, 0, _WIDTH, _HEADER), header)
        painter.fillRect(QtCore.QRectF(0, 0, 4, _HEADER), accent)
        painter.restore()
        marked = self.isSelected() or self.highlighted
        painter.setPen(QtGui.QPen(palette.color(_Role.Highlight) if self.isSelected() else accent if marked else palette.color(_Role.Mid), 2.5 if marked else 1))
        painter.drawPath(frame)
        painter.setPen(QtGui.QPen(base, 1))
        painter.setBrush(accent)
        for output in (False, True):
            painter.drawEllipse(self.port(output), _PORT, _PORT)

        if option.levelOfDetailFromTransform(painter.worldTransform()) < 0.24:
            return
        font = self.canvas.font()
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(ink)
        metrics = painter.fontMetrics()
        badge = metrics.elidedText(self.spec.badge, _Qt.TextElideMode.ElideRight, 82)
        badge_width = metrics.horizontalAdvance(badge) + 14 if badge else 0
        if badge:
            badge_rect = QtCore.QRectF(_WIDTH - badge_width - 9, 7, badge_width, 20)
            painter.drawText(badge_rect, _Qt.AlignmentFlag.AlignCenter, badge)
        title_rect = QtCore.QRectF(12, 0, _WIDTH - 24 - badge_width, _HEADER)
        painter.drawText(title_rect, _Qt.AlignmentFlag.AlignVCenter, metrics.elidedText(self.spec.title, _Qt.TextElideMode.ElideRight, int(title_rect.width())))

        left = 12
        if self.portrait is not None and not self.portrait.isNull():
            painter.drawPixmap(QtCore.QRectF(12, 44, 42, 42), self.portrait, QtCore.QRectF(self.portrait.rect()))
            left = 64
        font.setBold(False)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        body = self.spec.lines if isinstance(self.spec.lines, str) else "\n".join(self.spec.lines)
        text_layout = QtGui.QTextLayout(body.replace("\n", "\u2028"), font)
        text_layout.beginLayout()
        width = _WIDTH - left - 12
        y = 0
        for row in range(3):
            line = text_layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            if row == 2:
                tail = body[line.textStart():].replace("\n", " ")
                painter.drawText(left, 43 + y + metrics.ascent(), metrics.elidedText(tail, _Qt.TextElideMode.ElideRight, width))
            else:
                line.draw(painter, QtCore.QPointF(left, 43 + y))
            y += metrics.lineSpacing()
        text_layout.endLayout()
        footer = "  ·  ".join(filter(None, (self.spec.footer, *self.spec.tags)))
        if footer:
            painter.setPen(_blend(ink, base, 0.28))
            painter.drawText(12, _HEIGHT - 10, metrics.elidedText(footer, _Qt.TextElideMode.ElideRight, _WIDTH - 24))


class _Edge(QtWidgets.QGraphicsPathItem):
    def __init__(self, src: _Node, dst: _Node, spec: EdgeSpec, lane: int) -> None:
        super().__init__()
        self.src, self.dst, self.spec, self.lane = src, dst, spec, lane
        self.setCacheMode(self.CacheMode.DeviceCoordinateCache)
        self.setAcceptedMouseButtons(_Qt.MouseButton.NoButton)
        self.setZValue(-2 if spec.dashed else -1)
        self.label = QtWidgets.QGraphicsSimpleTextItem(spec.text, self)
        self.label.setVisible(bool(spec.text))
        self.label.setAcceptedMouseButtons(_Qt.MouseButton.NoButton)
        self.setToolTip(spec.text)
        src.edges.append(self)
        if dst is not src:
            dst.edges.append(self)
        self.rebuild()

    def rebuild(self) -> None:
        horizontal = self.src.canvas.direction == "LR"
        start = self.src.mapToScene(self.src.port(True))
        end = self.dst.mapToScene(self.dst.port(False))
        sx, sy, dx, dy = (start.x(), start.y(), end.x(), end.y()) if horizontal else (start.y(), start.x(), end.y(), end.x())
        bend = 17 if self.spec.dashed else 27 + 7 * self.lane
        stop = dx - 6
        if stop - sx > 2 * bend and sy != dy:
            middle = min(stop - 8, (sx + stop) / 2 + 7 * self.lane)
            points = [(sx, sy), (middle, sy), (middle, dy), (stop, dy)]
        elif stop - sx > 2 * bend and self.spec.dashed and not self.lane:
            points = [(sx, sy), (stop, dy)]
        else:
            outside = max(sy, dy) + (_HEIGHT if horizontal else _WIDTH) / 2 + bend
            points = [(sx, sy), (sx + bend, sy), (sx + bend, outside), (stop - bend, outside), (stop - bend, dy), (stop, dy)]

        def point(axis: float, cross: float) -> QtCore.QPointF:
            return QtCore.QPointF(axis, cross) if horizontal else QtCore.QPointF(cross, axis)

        path = QtGui.QPainterPath(point(*points[0]))
        for pair in points[1:]:
            path.lineTo(point(*pair))
        center = path.pointAtPercent(0.5)
        path.moveTo(point(stop - 8, dy - 4))
        path.lineTo(point(stop, dy))
        path.lineTo(point(stop - 8, dy + 4))
        self.setPath(path)
        self.label.setPos(center + QtCore.QPointF(6, -self.label.boundingRect().height() - 3))
        self.apply_palette()

    def apply_palette(self) -> None:
        palette = self.src.canvas.palette()
        color = palette.color(_Role.Mid) if self.spec.dashed else _accent(self.spec.kind, palette)
        style = _Qt.PenStyle.DashLine if self.spec.dashed else _Qt.PenStyle.SolidLine
        self.setPen(QtGui.QPen(color, 1.6, style, _Qt.PenCapStyle.RoundCap, _Qt.PenJoinStyle.RoundJoin))
        self.label.setBrush(palette.color(_Role.Text))


class _Minimap(QtWidgets.QWidget):
    def __init__(self, canvas: GraphCanvas) -> None:
        super().__init__(canvas.viewport())
        self.canvas = canvas
        self.setFixedSize(156, 100)
        self.setToolTip("Drag to move around the graph")
        self._image = QtGui.QPixmap()
        self._bounds = QtCore.QRectF()
        self._map_rect = QtCore.QRectF()
        self._scale = 1.0
        self._drag_offset = QtCore.QPointF()
        self.hide()

    def invalidate(self) -> None:
        self._image = QtGui.QPixmap()
        self.update()

    def _build(self) -> None:
        self._bounds = self.canvas._content_bounds()
        frame = QtCore.QRectF(self.rect()).adjusted(7, 7, -7, -7)
        self._scale = min(frame.width() / self._bounds.width(), frame.height() / self._bounds.height())
        width, height = self._bounds.width() * self._scale, self._bounds.height() * self._scale
        self._map_rect = QtCore.QRectF(frame.center().x() - width / 2, frame.center().y() - height / 2, width, height)
        self._image = QtGui.QPixmap(self.size())
        self._image.fill(_Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(self._image)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setPen(self.palette().color(_Role.Mid))
        painter.setBrush(self.palette().color(_Role.Window))
        painter.drawRoundedRect(QtCore.QRectF(self.rect()).adjusted(1, 1, -1, -1), 7, 7)
        for node in self.canvas._nodes.values():
            painter.fillRect(self._project(node.mapRectToScene(node.card)), _accent(node.spec.kind, self.palette()))
        painter.end()

    def _project(self, rect: QtCore.QRectF) -> QtCore.QRectF:
        top_left = self._map_rect.topLeft() + (rect.topLeft() - self._bounds.topLeft()) * self._scale
        return QtCore.QRectF(top_left, rect.size() * self._scale)

    def _view_rect(self) -> QtCore.QRectF:
        return self._project(self.canvas.mapToScene(self.canvas.viewport().rect()).boundingRect())

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:
        if not self.canvas._nodes:
            return
        if self._image.isNull():
            self._build()
        painter = QtGui.QPainter(self)
        painter.drawPixmap(0, 0, self._image)
        painter.setClipRect(self.rect().adjusted(3, 3, -3, -3))
        color = self.palette().color(_Role.Highlight)
        painter.setPen(color)
        color.setAlpha(45)
        painter.setBrush(color)
        painter.drawRect(self._view_rect())

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.button() == _Qt.MouseButton.LeftButton and self.canvas._nodes:
            if self._image.isNull():
                self._build()
            view = self._view_rect()
            self._drag_offset = event.position() - view.center() if view.contains(event.position()) else QtCore.QPointF()
            self._recenter(event.position())

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        if event.buttons() & _Qt.MouseButton.LeftButton:
            self._recenter(event.position())

    def _recenter(self, pos: QtCore.QPointF) -> None:
        point = (pos - self._drag_offset - self._map_rect.topLeft()) / self._scale
        point += self._bounds.topLeft()
        self.canvas.centerOn(point)
        self.update()


class GraphCanvas(QtWidgets.QGraphicsView):
    nodeSelected = QtCore.Signal(str)
    nodeActivated = QtCore.Signal(str)
    connectRequested = QtCore.Signal(str, str)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ModkitGraphCanvas")
        self.setScene(QtWidgets.QGraphicsScene(self))
        self.direction = "TB"
        self._nodes: dict[str, _Node] = {}
        self._edges: list[_Edge] = []
        self._placing = False
        self._panning: QtCore.QPoint | None = None
        self._source: _Node | None = None
        self._preview: QtWidgets.QGraphicsPathItem | None = None
        self._selected = ""
        self.setFocusPolicy(_Qt.FocusPolicy.StrongFocus)
        self.setTransformationAnchor(self.ViewportAnchor.NoAnchor)
        self.setResizeAnchor(self.ViewportAnchor.AnchorViewCenter)
        # Partial updates scroll the viewport's pixels, and the minimap and legend would move with them.
        self.setViewportUpdateMode(self.ViewportUpdateMode.FullViewportUpdate)
        self.setCacheMode(self.CacheModeFlag.CacheBackground)
        self.setHorizontalScrollBarPolicy(_Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(_Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setToolTip("Wheel to zoom, middle or right drag to pan, F to fit, arrow keys to select")
        self._minimap = _Minimap(self)
        self._legend = QtWidgets.QFrame(self.viewport())
        self._legend.setObjectName("ModkitGraphLegend")
        self._legend.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
        self._legend.setAutoFillBackground(True)
        self._legend.setAttribute(_Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._legend_text = QtWidgets.QLabel(self._legend)
        box = QtWidgets.QHBoxLayout(self._legend)
        box.setContentsMargins(8, 4, 8, 4)
        box.addWidget(self._legend_text)
        self._legend.hide()
        self.scene().selectionChanged.connect(self._selection_changed)
        self.horizontalScrollBar().valueChanged.connect(self._minimap.update)
        self.verticalScrollBar().valueChanged.connect(self._minimap.update)

    def set_legend(self, text: str) -> None:
        self._legend_text.setText(text)
        self._legend.adjustSize()
        self._position_overlays()

    def set_graph(self, nodes: Iterable[NodeSpec], edges: Iterable[EdgeSpec]) -> None:
        self._source, self._preview = None, None
        blocker = QtCore.QSignalBlocker(self.scene())
        self.scene().clear()
        self._selected = ""
        self._nodes = {spec.id: _Node(self, spec) for spec in nodes}
        self._edges = []
        for node in self._nodes.values():
            self.scene().addItem(node)
        lanes: dict[tuple[str, str], int] = {}
        for spec in edges:
            src, dst = self._nodes.get(spec.src), self._nodes.get(spec.dst)
            if src is None or dst is None:
                continue
            key = spec.src, spec.dst
            lane = lanes.get(key, 0)
            lanes[key] = lane + 1
            edge = _Edge(src, dst, spec, lane)
            self.scene().addItem(edge)
            self._edges.append(edge)
        if not self._legend_text.text():
            self.set_legend("Drag to pan  ·  Wheel to zoom  ·  F to fit")
        self._minimap.setVisible(bool(self._nodes))
        self._legend.setVisible(bool(self._nodes))
        self._layout(self.direction, retain_coordinates=True)
        del blocker

    def _selection_changed(self) -> None:
        selected = self.scene().selectedItems()
        node_id = selected[0].spec.id if selected else ""
        if node_id != self._selected:
            self._selected = node_id
            self.nodeSelected.emit(node_id)

    def select(self, id: str) -> None:
        blocker = QtCore.QSignalBlocker(self.scene())
        self.scene().clearSelection()
        node = self._nodes.get(id)
        if node is not None:
            node.setSelected(True)
        del blocker
        self._selection_changed()

    def focus(self, id: str) -> None:
        node = self._nodes.get(id)
        if node is not None:
            self.select(id)
            self.centerOn(node)

    def highlight(self, ids: Iterable[str]) -> None:
        marked = set(ids)
        for key, node in self._nodes.items():
            if node.highlighted != (key in marked):
                node.highlighted = key in marked
                node.update()

    def auto_layout(self, direction: str = "TB") -> None:
        self._layout(direction, retain_coordinates=False)

    def _layout(self, direction: str, *, retain_coordinates: bool) -> None:
        if direction not in {"TB", "LR"}:
            raise ValueError("Graph layout must be TB or LR")
        self.direction = direction
        outgoing: dict[str, list[str]] = {key: [] for key in self._nodes}
        incoming = dict.fromkeys(self._nodes, 0)
        ranks = dict.fromkeys(self._nodes, 0)
        for edge in self._edges:
            if edge.src is not edge.dst:
                outgoing[edge.spec.src].append(edge.spec.dst)
                incoming[edge.spec.dst] += 1
        remaining = dict.fromkeys(self._nodes)
        queue = deque(key for key, count in incoming.items() if not count)
        while remaining:
            if not queue:
                queue.append(next(iter(remaining)))
            key = queue.popleft()
            if key not in remaining:
                continue
            del remaining[key]
            for target in outgoing[key]:
                if target in remaining:
                    ranks[target] = max(ranks[target], ranks[key] + 1)
                    incoming[target] -= 1
                    if incoming[target] == 0:
                        queue.append(target)
        counts: dict[int, int] = {}
        self._placing = True
        for key, node in self._nodes.items():
            rank = ranks[key]
            cross = counts.get(rank, 0)
            counts[rank] = cross + 1
            x, y = (rank * (_WIDTH + 100), cross * (_HEIGHT + 62)) if direction == "LR" else (cross * (_WIDTH + 82), rank * (_HEIGHT + 66))
            node.setPos(node.spec.x if retain_coordinates and node.spec.x is not None else x,
                        node.spec.y if retain_coordinates and node.spec.y is not None else y)
        self._placing = False
        for edge in self._edges:
            edge.rebuild()
        self._update_scene_rect()
        self._invalidate_map()
        self.fit()

    def _content_bounds(self) -> QtCore.QRectF:
        if not self._nodes:
            return QtCore.QRectF(0, 0, 1, 1)
        return self.scene().itemsBoundingRect().adjusted(-22, -22, 22, 22)

    def _update_scene_rect(self) -> None:
        bounds = self._content_bounds()
        margin_x = max(160, self.viewport().width() * 0.7 / self.transform().m11())
        margin_y = max(160, self.viewport().height() * 0.7 / self.transform().m11())
        self.setSceneRect(bounds.adjusted(-margin_x, -margin_y, margin_x, margin_y))

    def fit(self) -> None:
        if self._nodes and self.viewport().width() > 10 and self.viewport().height() > 10:
            bounds = self._content_bounds()
            scale = min(1.0, (self.viewport().width() - 10) / bounds.width(), (self.viewport().height() - 10) / bounds.height())
            self.setTransform(QtGui.QTransform.fromScale(scale, scale))
            self._update_scene_rect()
            self.centerOn(bounds.center())
            self._minimap.update()

    def set_zoom(self, percent: float) -> None:
        self._zoom(percent / 100, self.viewport().rect().center())

    def _zoom(self, scale: float, anchor: QtCore.QPoint) -> None:
        minimum = min(0.04, self.transform().m11())
        scale = max(minimum, min(3.0, scale))
        before = self.mapToScene(anchor)
        self.setTransform(QtGui.QTransform.fromScale(scale, scale))
        self._update_scene_rect()
        self.centerOn(self.mapToScene(self.viewport().rect().center()) + before - self.mapToScene(anchor))
        self._minimap.update()

    def _invalidate_map(self) -> None:
        self._minimap.invalidate()

    def _position_overlays(self) -> None:
        size = self.viewport().size()
        self._minimap.move(max(0, size.width() - self._minimap.width() - 10), 10)
        self._legend.move(10, max(0, size.height() - self._legend.height() - 10))

    def resizeEvent(self, event: QtGui.QResizeEvent) -> None:
        super().resizeEvent(event)
        self._position_overlays()

    def changeEvent(self, event: QtCore.QEvent) -> None:
        super().changeEvent(event)
        if event.type() in {QtCore.QEvent.Type.PaletteChange, QtCore.QEvent.Type.FontChange} and hasattr(self, "_minimap"):
            self.resetCachedContent()
            for node in self._nodes.values():
                node.update()
            for edge in self._edges:
                edge.apply_palette()
            self._invalidate_map()

    def drawBackground(self, painter: QtGui.QPainter, rect: QtCore.QRectF) -> None:
        palette = self.palette()
        base = palette.color(_Role.Base)
        painter.fillRect(rect, base)
        step = 24
        while step * self.transform().m11() < 12:
            step *= 2
        lines = [QtCore.QLineF(x, rect.top(), x, rect.bottom()) for x in range(int(rect.left()) // step * step, int(rect.right()) + 1, step)]
        lines.extend(QtCore.QLineF(rect.left(), y, rect.right(), y) for y in range(int(rect.top()) // step * step, int(rect.bottom()) + 1, step))
        painter.setPen(QtGui.QPen(_blend(base, palette.color(_Role.Text), 0.07), 0))
        painter.drawLines(lines)

    def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if delta:
            self._zoom(self.transform().m11() * 1.16 ** (delta / 120), event.position().toPoint())
            event.accept()
        else:
            super().wheelEvent(event)

    def _node_at(self, position: QtCore.QPoint) -> _Node | None:
        return next((item for item in self.items(position) if isinstance(item, _Node)), None)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        position = event.position().toPoint()
        if event.button() in {_Qt.MouseButton.MiddleButton, _Qt.MouseButton.RightButton}:
            self._panning = position
            self.viewport().setCursor(_Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        node = self._node_at(position)
        if event.button() == _Qt.MouseButton.LeftButton and node is not None:
            delta = self.mapToScene(position) - node.mapToScene(node.port(True))
            if hypot(delta.x(), delta.y()) <= _PORT + 4:
                self._source = node
                self._preview = self.scene().addPath(QtGui.QPainterPath(), QtGui.QPen(_accent(node.spec.kind, self.palette()), 1.6, _Qt.PenStyle.DashLine))
                self._preview.setZValue(4)
                self.select(node.spec.id)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QtGui.QMouseEvent) -> None:
        position = event.position().toPoint()
        if self._panning is not None:
            delta = position - self._panning
            self._panning = position
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            return
        if self._preview is not None and self._source is not None:
            start = self._source.mapToScene(self._source.port(True))
            end = self.mapToScene(position)
            path = QtGui.QPainterPath(start)
            bend = QtCore.QPointF(end.x(), start.y()) if self.direction == "LR" else QtCore.QPointF(start.x(), end.y())
            path.lineTo(bend)
            path.lineTo(end)
            self._preview.setPath(path)
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QtGui.QMouseEvent) -> None:
        if self._panning is not None:
            self._panning = None
            self.viewport().unsetCursor()
            return
        if self._preview is not None and self._source is not None:
            source = self._source
            target = self._node_at(event.position().toPoint())
            self.scene().removeItem(self._preview)
            self._preview, self._source = None, None
            if target is not None and target is not source:
                self.connectRequested.emit(source.spec.id, target.spec.id)
            return
        super().mouseReleaseEvent(event)
        if event.button() == _Qt.MouseButton.LeftButton and self._nodes:
            self._update_scene_rect()

    def mouseDoubleClickEvent(self, event: QtGui.QMouseEvent) -> None:
        node = self._node_at(event.position().toPoint())
        if event.button() == _Qt.MouseButton.LeftButton and node is not None:
            self.nodeActivated.emit(node.spec.id)
        super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:
        key = event.key()
        if key == _Qt.Key.Key_F:
            self.fit()
            return
        if key in {_Qt.Key.Key_Enter, _Qt.Key.Key_Return} and self._selected:
            self.nodeActivated.emit(self._selected)
            return
        directions = {_Qt.Key.Key_Left: (-1, 0), _Qt.Key.Key_Right: (1, 0), _Qt.Key.Key_Up: (0, -1), _Qt.Key.Key_Down: (0, 1)}
        if key in directions and self._nodes:
            current = self._nodes.get(self._selected)
            if current is None:
                self.focus(next(iter(self._nodes)))
                return
            dx, dy = directions[key]
            candidates = []
            for node in self._nodes.values():
                delta = node.pos() - current.pos()
                ahead = delta.x() * dx + delta.y() * dy
                if ahead > 0:
                    cross = abs(delta.x() * dy - delta.y() * dx)
                    candidates.append((ahead + 2 * cross, node.spec.id))
            if candidates:
                self.focus(min(candidates)[1])
            return
        super().keyPressEvent(event)
