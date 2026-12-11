"""Small widget vocabulary shared by the workspace pages. Colours come from the theme stylesheet."""

from __future__ import annotations

from typing import Callable, Iterable, Sequence

from PySide6 import QtCore, QtGui, QtWidgets


def restyle(widget: QtWidgets.QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def label(text: str, role: str = "body", *, wrap: bool = False) -> QtWidgets.QLabel:
    """role: title | heading | eyebrow | body | muted | mono | badge"""
    widget = QtWidgets.QLabel(text)
    widget.setProperty("msRole", role)
    widget.setWordWrap(wrap)
    return widget


def button(
    text: str,
    on_click: Callable[[], None] | None = None,
    *,
    primary: bool = False,
    tip: str = "",
    icon: QtGui.QIcon | None = None,
) -> QtWidgets.QPushButton:
    widget = QtWidgets.QPushButton(text)
    widget.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
    if primary:
        widget.setProperty("accent", "true")
    if tip:
        widget.setToolTip(tip)
    if icon is not None:
        widget.setIcon(icon)
    if on_click is not None:
        widget.clicked.connect(lambda _checked=False: on_click())
    return widget


def search(placeholder: str, on_text: Callable[[str], None] | None = None) -> QtWidgets.QLineEdit:
    widget = QtWidgets.QLineEdit()
    widget.setPlaceholderText(placeholder)
    widget.setClearButtonEnabled(True)
    if on_text is not None:
        widget.textChanged.connect(on_text)
    return widget


class Card(QtWidgets.QFrame):
    """A bordered panel with an optional eyebrow heading. Add content to ``.body``."""

    def __init__(self, title: str = "", parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("MsCard")
        self.body = QtWidgets.QVBoxLayout(self)
        self.body.setContentsMargins(14, 12, 14, 12)
        self.body.setSpacing(8)
        if title:
            self.body.addWidget(label(title.upper(), "eyebrow"))


class FlowLayout(QtWidgets.QLayout):
    """Left-to-right layout that wraps, so button rows never force a wide window."""

    def __init__(self, parent: QtWidgets.QWidget | None = None, spacing: int = 8) -> None:
        super().__init__(parent)
        self._items: list[QtWidgets.QLayoutItem] = []
        self._gap = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):  # noqa: N802
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, index):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self):  # noqa: N802
        return QtCore.Qt.Orientation(0)

    def hasHeightForWidth(self):  # noqa: N802
        return True

    def heightForWidth(self, width):  # noqa: N802
        return self._arrange(QtCore.QRect(0, 0, width, 0), move=False)

    def setGeometry(self, rect):  # noqa: N802
        super().setGeometry(rect)
        self._arrange(rect, move=True)

    def sizeHint(self):  # noqa: N802
        return self.minimumSize()

    def minimumSize(self):  # noqa: N802
        size = QtCore.QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        return size

    def _arrange(self, rect: QtCore.QRect, *, move: bool) -> int:
        x, y, row = rect.x(), rect.y(), 0
        for item in self._items:
            hint = item.sizeHint()
            if x > rect.x() and x + hint.width() > rect.right() + 1:
                x, y, row = rect.x(), y + row + self._gap, 0
            if move:
                item.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), hint))
            x += hint.width() + self._gap
            row = max(row, hint.height())
        return y + row - rect.y()


def button_row(buttons: Iterable[QtWidgets.QWidget]) -> QtWidgets.QWidget:
    host = QtWidgets.QWidget()
    flow = FlowLayout(host)
    for widget in buttons:
        flow.addWidget(widget)
    policy = host.sizePolicy()
    policy.setHeightForWidth(True)
    host.setSizePolicy(policy)
    return host


def table(headers: Sequence[str]) -> QtWidgets.QTableWidget:
    widget = QtWidgets.QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(list(headers))
    widget.verticalHeader().setVisible(False)
    widget.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
    widget.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
    widget.setAlternatingRowColors(True)
    widget.setShowGrid(False)
    widget.horizontalHeader().setStretchLastSection(True)
    widget.horizontalHeader().setDefaultAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter)
    return widget


def fill_table(widget: QtWidgets.QTableWidget, rows: Sequence[Sequence[object]]) -> None:
    widget.setSortingEnabled(False)
    widget.setRowCount(len(rows))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            widget.setItem(r, c, QtWidgets.QTableWidgetItem("" if value is None else str(value)))


def empty_state(title: str, detail: str) -> QtWidgets.QWidget:
    host = QtWidgets.QWidget()
    layout = QtWidgets.QVBoxLayout(host)
    layout.addStretch(1)
    for text, role in ((title, "heading"), (detail, "muted")):
        widget = label(text, role, wrap=True)
        widget.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(widget)
    layout.addStretch(1)
    return host


class EditTable(QtWidgets.QTableWidget):
    """A table whose last column can be edited. ``on_edit(row, text)`` rejects a value by raising ValueError."""

    def __init__(
        self,
        headers: Sequence[str],
        on_edit: Callable[[int, str], None],
        on_error: Callable[[str], None],
    ) -> None:
        super().__init__(0, len(headers))
        self.setHorizontalHeaderLabels(list(headers))
        self.verticalHeader().setVisible(False)
        self.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.horizontalHeader().setStretchLastSection(True)
        self.horizontalHeader().setDefaultAlignment(
            QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignVCenter
        )
        self._on_edit, self._on_error = on_edit, on_error
        self._needle = ""
        self.itemChanged.connect(self._changed)

    def load(self, rows: Sequence[Sequence[object]], locked: Sequence[bool] | None = None) -> None:
        """Show ``rows``. ``locked[i]`` makes row i read-only."""
        self.blockSignals(True)
        current = self.currentRow()
        self.setRowCount(len(rows))
        last = self.columnCount() - 1
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                text = "" if value is None else str(value)
                item = QtWidgets.QTableWidgetItem(text)
                if c != last or (locked is not None and locked[r]):
                    item.setFlags(item.flags() & ~QtCore.Qt.ItemFlag.ItemIsEditable)
                else:
                    item.setData(QtCore.Qt.ItemDataRole.UserRole, text)
                self.setItem(r, c, item)
        self.blockSignals(False)
        if 0 <= current < len(rows):
            self.selectRow(current)
        self.filter(self._needle)

    def filter(self, text: str) -> None:
        self._needle = text
        needle = text.lower()
        for row in range(self.rowCount()):
            cells = (self.item(row, c) for c in range(self.columnCount()))
            self.setRowHidden(row, bool(needle) and not any(cell and needle in cell.text().lower() for cell in cells))

    def _changed(self, item: QtWidgets.QTableWidgetItem) -> None:
        old = item.data(QtCore.Qt.ItemDataRole.UserRole)
        if old is None or item.text() == old:
            return
        try:
            self._on_edit(item.row(), item.text())
        except (ValueError, TypeError, OverflowError) as exc:
            self._on_error(str(exc))
            self.blockSignals(True)
            item.setText(old)
            self.blockSignals(False)
        else:
            self.blockSignals(True)
            item.setData(QtCore.Qt.ItemDataRole.UserRole, item.text())
            self.blockSignals(False)


def page_layout(page: QtWidgets.QWidget, title: str) -> tuple[QtWidgets.QVBoxLayout, QtWidgets.QHBoxLayout]:
    """The standard page frame: returns (body, header row). Header widgets go after the title."""
    body = QtWidgets.QVBoxLayout(page)
    body.setContentsMargins(20, 14, 20, 14)
    body.setSpacing(10)
    head = QtWidgets.QHBoxLayout()
    head.setSpacing(8)
    head.addWidget(label(title, "title"))
    body.addLayout(head)
    return body, head


def panel(*widgets: QtWidgets.QWidget, title: str = "") -> QtWidgets.QWidget:
    """A splitter pane stacking ``widgets``; the last one stretches."""
    host = QtWidgets.QWidget()
    column = QtWidgets.QVBoxLayout(host)
    column.setContentsMargins(0, 0, 0, 0)
    if title:
        column.addWidget(label(title.upper(), "eyebrow"))
    for widget in widgets:
        column.addWidget(widget, 1 if widget is widgets[-1] else 0)
    return host


def splitter(*panes: QtWidgets.QWidget, sizes: Sequence[int]) -> QtWidgets.QSplitter:
    widget = QtWidgets.QSplitter()
    widget.setChildrenCollapsible(False)
    for pane in panes:
        widget.addWidget(pane)
    widget.setSizes(list(sizes))
    return widget
