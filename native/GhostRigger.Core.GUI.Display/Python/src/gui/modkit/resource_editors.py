"""Editors and previews for the resource workbench's staged document."""

from __future__ import annotations

import json
from typing import Sequence

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit.resource_compare import ResourceDocument
from src.gui.modkit import ui
from src.gui.modkit.audio_player import AudioPlayer


class _ValueDelegate(QtWidgets.QStyledItemDelegate):
    def createEditor(self, parent, option, index):  # noqa: N802
        if index.column() != 2:
            return None
        return super().createEditor(parent, option, index)


class _DocumentTable(QtCore.QAbstractTableModel):
    edited = QtCore.Signal()

    def __init__(self, doc: ResourceDocument, error, parent=None) -> None:
        super().__init__(parent)
        self.doc = doc
        self.value = doc.value
        self.error = error
        self.is_tlk = doc.kind == "tlk"
        self.headers = ("StrRef", "Voiceover", "Text") if self.is_tlk else ("Row", *self.value.headers)
        self.labels = () if self.is_tlk else self.value.labels
        self.rows = range(len(self.value.entries) if self.is_tlk else self.value.row_count)
        self.needle = ""

    def rowCount(self, parent=QtCore.QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == QtCore.Qt.ItemDataRole.DisplayRole and orientation == QtCore.Qt.Orientation.Horizontal:
            return self.headers[section]
        return None

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (QtCore.Qt.ItemDataRole.DisplayRole, QtCore.Qt.ItemDataRole.EditRole,
                                                QtCore.Qt.ItemDataRole.ToolTipRole):
            return None
        row, column = self.rows[index.row()], index.column()
        if self.is_tlk:
            entry = self.value.entry(row)
            return (str(entry.strref), entry.voiceover, entry.text)[column]
        if column == 0:
            return self.labels[row]
        return self.value.cell(row, self.headers[column])

    def flags(self, index):
        flags = super().flags(index)
        if index.isValid() and (index.column() == 2 if self.is_tlk else index.column() > 0):
            flags |= QtCore.Qt.ItemFlag.ItemIsEditable
        return flags

    def setData(self, index, value, role=QtCore.Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        if role != QtCore.Qt.ItemDataRole.EditRole or not index.isValid() or not self.flags(index) & QtCore.Qt.ItemFlag.ItemIsEditable:
            return False
        text = str(value)
        if text == self.data(index):
            return True
        try:
            if "\0" in text:
                raise ValueError("Text cannot contain a null character.")
            row = self.rows[index.row()]
            if self.is_tlk:
                self.value.update_entry(row, text=text)
            else:
                text.encode("cp1252")
                self.value.set_cell(row, self.headers[index.column()], text)
        except (ValueError, TypeError, OverflowError, KeyError) as exc:
            self.error(str(exc))
            return False
        self.doc.dirty = True
        self.dataChanged.emit(index, index)
        self.edited.emit()
        return True

    def filter(self, text: str) -> None:
        self.needle = text
        self.beginResetModel()
        self.rows = self.value.search(text) if text else range(
            len(self.value.entries) if self.is_tlk else self.value.row_count)
        self.endResetModel()

    def add_row(self) -> None:
        self.value.add_row()
        self.labels = self.value.labels
        self.doc.dirty = True
        self.filter(self.needle)
        self.edited.emit()


class ResultTableModel(QtCore.QAbstractTableModel):
    """Read-only results without allocating one widget item per diff or match."""
    def __init__(self, headers: Sequence[str], rows: Sequence[Sequence[str]], parent=None) -> None:
        super().__init__(parent)
        self.headers, self.rows = headers, rows

    def rowCount(self, parent=QtCore.QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QtCore.QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=QtCore.Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role == QtCore.Qt.ItemDataRole.DisplayRole and orientation == QtCore.Qt.Orientation.Horizontal:
            return self.headers[section]
        return None

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role in (QtCore.Qt.ItemDataRole.DisplayRole, QtCore.Qt.ItemDataRole.ToolTipRole):
            return str(self.rows[index.row()][index.column()])
        return None


class ResourceEditor(QtWidgets.QWidget):
    changed = QtCore.Signal()

    def __init__(self, document: ResourceDocument, ctx, parent=None) -> None:
        super().__init__(parent)
        self.doc = document
        self.ctx = ctx
        self.setObjectName("ResourceEditor")
        self.body = QtWidgets.QVBoxLayout(self)
        self.body.setContentsMargins(0, 0, 0, 0)
        if document.detail:
            self.body.addWidget(ui.label(document.detail, "muted", wrap=True))
        build = {
            "gff": self._gff, "2da": self._table, "tlk": self._table,
            "text": self._text, "readonly": self._text, "lip": self._lip,
            "image": self._image, "audio": self._audio, "model": self._model,
            "hex": self._hex,
        }
        build[document.kind]()

    def _error(self, message: str) -> None:
        self.ctx.toast(message, "error")

    def _mark(self) -> None:
        self.doc.dirty = True
        self.changed.emit()

    def _gff(self) -> None:
        tree = self.tree = QtWidgets.QTreeWidget()
        tree.setObjectName("GFFFieldTree")
        tree.setHeaderLabels(["Field", "Type", "Value"])
        tree.setUniformRowHeights(True)
        tree.setAlternatingRowColors(True)
        tree.setItemDelegate(_ValueDelegate(tree))
        tree.setColumnWidth(0, 260)
        tree.setColumnWidth(1, 130)
        self._items: dict[tuple, QtWidgets.QTreeWidgetItem] = {}
        for i, row in enumerate(self.doc.field_rows or []):
            parent = self._items.get(row.path[:-1], tree)
            item = QtWidgets.QTreeWidgetItem(parent, [row.name, row.type_name, row.value])
            item.setData(0, QtCore.Qt.ItemDataRole.UserRole, i)
            if row.edit:
                item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsEditable)
            item.setToolTip(2, row.detail or row.value)
            self._items[row.path] = item
        tree.expandToDepth(0)
        tree.itemChanged.connect(self._field_changed)
        self.body.addWidget(ui.search("Find fields, types or values", self._filter_gff))
        self.body.addWidget(tree, 1)

    def _field_changed(self, item, column: int) -> None:
        if column != 2:
            return
        row = self.doc.field_rows[item.data(0, QtCore.Qt.ItemDataRole.UserRole)]
        if row.edit is None or row.value == item.text(2):
            return
        try:
            row.value = row.edit(item.text(2))
        except (ValueError, TypeError, OverflowError) as exc:
            self._error(str(exc))
        else:
            self._mark()
        with QtCore.QSignalBlocker(self.tree):
            item.setText(2, row.value)
            item.setToolTip(2, row.detail or row.value)
        if row.refresh is not None:
            self._refresh_related(row.path[:-1])

    def _refresh_related(self, path: tuple) -> None:
        with QtCore.QSignalBlocker(self.tree):
            for row in self.doc.field_rows or []:
                if row.refresh and (row.path == path or row.path[:-1] == path):
                    row.value = row.refresh()
                    item = self._items[row.path]
                    item.setText(2, row.value)
                    item.setToolTip(2, row.detail or row.value)

    def _filter_gff(self, text: str) -> None:
        needle = text.casefold()

        def visit(item, ancestor=False) -> bool:
            own = ancestor or not needle or any(needle in item.text(i).casefold() for i in range(3))
            matches = [visit(item.child(i), own) for i in range(item.childCount())]
            visible = own or any(matches)
            item.setHidden(not visible)
            if needle and any(matches):
                item.setExpanded(True)
            return visible

        for i in range(self.tree.topLevelItemCount()):
            visit(self.tree.topLevelItem(i))

    def _table(self) -> None:
        model = self.table_model = _DocumentTable(self.doc, self._error, self)
        model.edited.connect(self.changed)
        table = self.table = QtWidgets.QTableView()
        table.setObjectName("ResourceDataTable")
        table.setModel(model)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setDefaultSectionSize(140)
        table.setColumnWidth(0, 90)
        if model.is_tlk:
            table.horizontalHeader().setStretchLastSection(True)
            table.setColumnWidth(1, 150)
        find = ui.search("Find StrRef or text" if model.is_tlk else "Find cells", self._schedule_table_search)
        self.find = find
        self._table_timer = QtCore.QTimer(self, singleShot=True, interval=160)
        self._table_timer.timeout.connect(lambda: model.filter(find.text()))
        tools = ui.button_row([
            ui.button("Edit selected text…", self._edit_tlk, tip="Edit the complete text, including line breaks")
            if model.is_tlk else ui.button("Add row", self._add_row, tip="Append a new row to the staged table"),
        ])
        self.body.addWidget(find)
        self.body.addWidget(tools)
        self.body.addWidget(table, 1)

    def _schedule_table_search(self, _text: str) -> None:
        self._table_timer.start()

    def _add_row(self) -> None:
        self.find.clear()
        self.table_model.needle = ""
        self.table_model.add_row()
        index = self.table_model.index(self.table_model.rowCount() - 1, 1)
        self.table.setCurrentIndex(index)
        self.table.scrollTo(index)

    def _edit_tlk(self) -> None:
        current = self.table.currentIndex()
        if not current.isValid():
            self.ctx.toast("Select a StrRef first.", "info")
            return
        index = self.table_model.index(current.row(), 2)
        text, accepted = QtWidgets.QInputDialog.getMultiLineText(self, "Edit talk table entry", "Text", self.table_model.data(index))
        if accepted:
            self.table_model.setData(index, text)

    def _text(self) -> None:
        editor = QtWidgets.QPlainTextEdit(self.doc.value)
        editor.setObjectName("ResourceTextEditor")
        editor.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        editor.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        editor.setReadOnly(self.doc.kind == "readonly")

        def changed() -> None:
            self.doc.value = editor.toPlainText()
            self._mark()

        if not editor.isReadOnly():
            editor.textChanged.connect(changed)
        self.body.addWidget(editor, 1)

    def _lip(self) -> None:
        lip = self.doc.value
        self.body.addWidget(ui.label(f"{lip.duration:.3f} s · {len(lip.keyframes)} keyframes", "heading"))
        names = lip.shape_names()
        grid = ui.table(["Time (seconds)", "Shape", "Viseme"])
        ui.fill_table(grid, [(f"{row.time:.4f}", row.shape, names[row.shape] if 0 <= row.shape < len(names) else "Unknown")
                             for row in lip.keyframes])
        self.body.addWidget(grid, 1)

    def _image(self) -> None:
        pixmap = QtGui.QPixmap()
        if not pixmap.loadFromData(self.doc.value, "PNG"):
            raise ValueError("Could not display the decoded texture.")
        image = QtWidgets.QLabel()
        image.setPixmap(pixmap)
        image.adjustSize()
        scroll = QtWidgets.QScrollArea()
        scroll.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        scroll.setWidget(image)
        self.body.addWidget(scroll, 1)

    def _audio(self) -> None:
        player = AudioPlayer()
        player.load(self.doc.original)
        self.body.addWidget(ui.label("Audition", "heading"))
        self.body.addWidget(player)
        self.body.addStretch(1)

    def _model(self) -> None:
        text = QtWidgets.QPlainTextEdit(json.dumps(self.doc.value, indent=2, ensure_ascii=False))
        text.setReadOnly(True)
        text.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.body.addWidget(text, 1)

    def _hex(self) -> None:
        data = self.doc.original
        page_size = 16 * 1024
        pages = max(1, (len(data) + page_size - 1) // page_size)
        display = QtWidgets.QPlainTextEdit()
        display.setReadOnly(True)
        display.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        display.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        page = QtWidgets.QSpinBox()
        page.setRange(1, pages)
        page.setToolTip("Choose a 16 KiB block of the resource")

        def show(number: int) -> None:
            start = (number - 1) * page_size
            lines = []
            for offset in range(start, min(start + page_size, len(data)), 16):
                block = data[offset:offset + 16]
                characters = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in block)
                lines.append(f"{offset:08X}  {block.hex(' ').upper():47}  {characters}")
            display.setPlainText("\n".join(lines))

        page.valueChanged.connect(show)
        self.body.addWidget(ui.button_row([
            ui.label("Block", "muted"), page, ui.label(f"of {pages:,}", "muted"),
            ui.button("Previous", lambda: page.stepDown()), ui.button("Next", lambda: page.stepUp()),
        ]))
        self.body.addWidget(display, 1)
        show(1)
