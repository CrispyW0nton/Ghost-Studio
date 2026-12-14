"""Resource workbench: browse all installed copies and edit a staged copy."""

from __future__ import annotations

import json
from pathlib import Path
from threading import Event

from PySide6 import QtCore, QtWidgets

from src.core.modkit.resource_index import ResourceIndex, ResourceEntry, TYPE_GROUPS, write_copy
from src.core.modkit.resource_compare import load_document, compare_copies, find_references
from src.gui.modkit import ui
from src.gui.modkit.resource_editors import ResourceEditor, ResultTableModel


class ResourceListModel(QtCore.QAbstractListModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.rows: list[ResourceEntry] = []

    def rowCount(self, parent=QtCore.QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=QtCore.Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        entry = self.rows[index.row()]
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return entry.filename
        if role == QtCore.Qt.ItemDataRole.ToolTipRole:
            return f"{entry.filename} · {len(entry.copies)} copies\n{entry.copies[0].location}"
        return None

    def replace(self, rows: list[ResourceEntry]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()


class ResourcesPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.indexes: dict[str, ResourceIndex] = {}
        self._index_ticket = 0
        self._load_ticket = 0
        self._scan: Event | None = None
        self._staged = {}
        self._lists = {"favorites": [], "recent": []}
        self._lists_loaded = False
        self.entry: ResourceEntry | None = None
        self.source = None
        self.document = None
        self.editor = None
        self.group = "All"

        body, head = ui.page_layout(self, "Resources")
        self.status = ui.label("Choose a game to browse its resources.", "muted")
        head.addWidget(self.status, 1)
        head.addStretch()
        head.addWidget(ui.button("Refresh index", lambda: self._load_index(refresh=True),
                                 tip="Reindex the selected installation without changing game files"))

        self.game = QtWidgets.QComboBox()
        self.game.setObjectName("ResourceGame")
        self.game.addItems(["K1", "K2"])
        self.game.setCurrentText("K2")
        self.game.currentTextChanged.connect(lambda _text: self._load_index())
        self.scope = QtWidgets.QComboBox()
        self.scope.setObjectName("ResourceScope")
        self.scope.addItems(["All resources", "Favorites", "Recently opened"])
        self.scope.currentIndexChanged.connect(lambda _i: self._filter())
        self.query = ui.search("ResRef, type:utc, module:001ebo", self._schedule_filter)
        self.query.setObjectName("ResourceSearch")
        self.query.setToolTip("Search names; combine type:extension and module:archive filters")
        chips = []
        self.chips = QtWidgets.QButtonGroup(self)
        for name in TYPE_GROUPS:
            chip = ui.button(name, tip=f"Show {name.lower()} resources")
            chip.setCheckable(True)
            chip.setChecked(name == "All")
            self.chips.addButton(chip)
            chip.clicked.connect(lambda _checked, name=name: self._set_group(name))
            chips.append(chip)
        self.count = ui.label("No resources indexed", "muted")
        self.model = ResourceListModel(self)
        self.list = QtWidgets.QListView()
        self.list.setObjectName("ResourceList")
        self.list.setUniformItemSizes(True)
        self.list.setModel(self.model)
        self.list.selectionModel().currentChanged.connect(self._choose)
        left = ui.panel(self.game, self.scope, self.query, ui.button_row(chips), self.count,
                        self.list, title="Library")

        self.preview_title = ui.label("No resource selected", "heading")
        self.preview = QtWidgets.QStackedWidget()
        self.preview.setObjectName("ResourcePreview")
        self.blank = ui.empty_state("Choose a resource", "Search the library to inspect a resource and its source copies.")
        self.preview.addWidget(self.blank)
        center = ui.panel(self.preview_title, self.preview, title="Preview / editor")

        inspector = ui.Card("Inspector")
        self.identity = ui.label("Nothing selected", "heading", wrap=True)
        self.details = ui.label("Type, size and source will appear here.", "muted", wrap=True)
        self.details.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        self.copies = QtWidgets.QListWidget()
        self.copies.setObjectName("ResourceCopies")
        self.copies.setWordWrap(True)
        self.copies.currentRowChanged.connect(lambda _i: self._update_actions())
        self.inspect_button = ui.button("Inspect copy", self._inspect_copy, tip="Preview the selected source, not the winning copy")
        self.compare_button = ui.button("Compare copy", self._compare, tip="Compare the selected source against the open original")
        self.favorite = ui.button("Add favorite", self._favorite, tip="Keep this resource in the Favorites view")
        self.save_button = ui.button("Save a copy…", lambda: self._save("edited"), primary=True,
                                     tip="Write a staged copy to a chosen location; never modify the game")
        self.export_button = ui.button("Export original…", lambda: self._save("original"))
        self.convert_button = ui.button("Export converted…", lambda: self._save("converted"))
        self.open_scene = ui.button("Open in Scene", self._open_scene, tip="Load the resolved model through the main scene workflow")
        self.used_button = ui.button("Where is this used?", self._find_used, tip="Scan GFF ResRefs and 2DA cells in this game")
        self.cancel_button = ui.button("Cancel scan", self._cancel_scan)
        for widget in (self.identity, self.details, ui.label("SOURCE COPIES", "eyebrow")):
            inspector.body.addWidget(widget)
        inspector.body.addWidget(self.copies, 1)
        inspector.body.addWidget(ui.button_row([self.inspect_button, self.compare_button]))
        inspector.body.addWidget(ui.label("ACTIONS", "eyebrow"))
        inspector.body.addWidget(self.favorite)
        inspector.body.addWidget(self.save_button)
        inspector.body.addWidget(self.export_button)
        inspector.body.addWidget(self.convert_button)
        inspector.body.addWidget(self.open_scene)
        inspector.body.addWidget(ui.button_row([self.used_button, self.cancel_button]))
        body.addWidget(ui.splitter(left, center, inspector, sizes=(340, 880, 360)), 1)
        self._filter_timer = QtCore.QTimer(self, singleShot=True, interval=120)
        self._filter_timer.timeout.connect(self._filter)
        self._update_actions()

    def on_shown(self) -> None:
        if not self._lists_loaded:
            self._lists_loaded = True
            try:
                data = json.loads((self.ctx.saved_dir("Resources") / "lists.json").read_text(encoding="utf-8"))
                for key in self._lists:
                    self._lists[key] = [str(value) for value in data.get(key, [])]
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                self.ctx.toast(f"Could not read resource lists: {exc}", "warning")
        self._load_index()

    def _load_index(self, refresh: bool = False) -> None:
        game = self.game.currentText()
        self._index_ticket += 1
        ticket = self._index_ticket
        self._cancel_scan()
        self._clear_selection()
        manager = self.ctx.resource_manager()
        if manager is None or not self.ctx.game_dirs().get(game):
            self.indexes.pop(game, None)
            self.model.replace([])
            self.count.setText("No installation configured")
            self.status.setText(f"Set the {game} installation folder in Settings.")
            return
        if not refresh and game in self.indexes and self.indexes[game].manager is manager:
            self._filter()
            self.status.setText(f"{game} library ready")
            return
        self.indexes.pop(game, None)
        self.model.replace([])
        self.count.setText("Indexing…")
        self.status.setText(f"Indexing {game} resource locations…")

        def done(index: ResourceIndex) -> None:
            if ticket != self._index_ticket:
                return
            self.indexes[game] = index
            warning = f" · {len(index.skipped)} unreadable sources" if index.skipped else ""
            self.status.setText(f"{game} library ready{warning}")
            self._filter()

        def failed(message: str) -> None:
            if ticket == self._index_ticket:
                self.count.setText("Index unavailable")
                self.status.setText("Could not index the installation.")
                self.ctx.toast(message, "error")

        self.ctx.run_task(f"Index {game} resources", lambda: ResourceIndex.build(manager, game), done, failed)

    def _schedule_filter(self, _text: str) -> None:
        self._filter_timer.start()

    def _set_group(self, name: str) -> None:
        self.group = name
        self._filter()

    def _key(self, entry: ResourceEntry) -> str:
        return f"{self.game.currentText()}:{entry.filename}"

    def _filter(self) -> None:
        index = self.indexes.get(self.game.currentText())
        if index is None:
            return
        scope = self.scope.currentIndex()
        keys = set(self._lists["favorites" if scope == 1 else "recent"]) if scope else None
        entries = index.search(self.query.text(), self.group)
        if keys is not None:
            entries = [entry for entry in entries if self._key(entry) in keys]
        if scope == 2:
            order = {key: i for i, key in enumerate(self._lists["recent"])}
            entries.sort(key=lambda entry: order.get(self._key(entry), len(order)))
        previous = self.entry
        self.list.selectionModel().blockSignals(True)
        self.model.replace(entries)
        row = next((i for i, entry in enumerate(entries) if entry is previous), -1)
        if row >= 0:
            self.list.setCurrentIndex(self.model.index(row, 0))
        self.list.selectionModel().blockSignals(False)
        if row < 0:
            self._clear_selection()
        self.count.setText(f"{len(entries):,} / {len(index.entries):,} resources")

    def _clear_selection(self) -> None:
        self._load_ticket += 1
        self._cancel_scan()
        self.entry = self.source = self.document = None
        self.copies.clear()
        self.identity.setText("Nothing selected")
        self.details.setText("Type, size and source will appear here.")
        self.preview_title.setText("No resource selected")
        self._show_widget(None)
        self._update_actions()

    def _show_widget(self, widget) -> None:
        if self.editor is not None:
            self.preview.removeWidget(self.editor)
            self.editor.hide()
            self.editor.deleteLater()
        self.editor = widget
        if widget is None:
            self.preview.setCurrentWidget(self.blank)
        else:
            self.preview.addWidget(widget)
            self.preview.setCurrentWidget(widget)

    def _choose(self, current, _previous) -> None:
        if not current.isValid():
            self._clear_selection()
            return
        self._cancel_scan()
        self.entry = self.model.rows[current.row()]
        self.identity.setText(self.entry.filename)
        self.copies.clear()
        for i, source in enumerate(self.entry.copies):
            item = QtWidgets.QListWidgetItem(f"{'Resolved' if i == 0 else 'Alternate'} · {source.location}\n{source.size:,} bytes")
            item.setToolTip(str(source.path))
            self.copies.addItem(item)
        picked = self.indexes[self.game.currentText()].preferred_copy(self.entry, self.query.text())
        self.copies.setCurrentRow(self.entry.copies.index(picked))
        self._load_copy(picked)

    def _inspect_copy(self) -> None:
        if self.entry and self.copies.currentRow() >= 0:
            self._load_copy(self.entry.copies[self.copies.currentRow()])

    def _load_copy(self, source) -> None:
        entry = self.entry
        if entry is None:
            return
        self._cancel_scan()
        self._load_ticket += 1
        ticket = self._load_ticket
        game = self.game.currentText()
        index = self.indexes[game]
        self.source, self.document = source, None
        self.details.setText(f"{entry.extension.upper()} · {source.size:,} bytes\n{source.location}\n{'Resolved copy' if source == entry.copies[0] else 'Alternate copy'}")
        self.preview_title.setText(entry.filename)
        self._show_widget(ui.empty_state("Loading resource", "Reading and decoding the selected source…"))
        self._update_actions()
        key = (game, entry.filename, source)

        def done(document) -> None:
            if ticket != self._load_ticket:
                return
            self.document = document
            try:
                editor = ResourceEditor(document, self.ctx)
                editor.changed.connect(lambda: self._mark_staged(key, document))
                self._show_widget(editor)
                if document.dirty:
                    self.preview_title.setText(f"{entry.filename} · edited copy")
                self._record_recent(entry)
                self._update_actions()
            except Exception as exc:
                self._show_widget(ui.empty_state("Preview failed", str(exc)))
                self.ctx.toast(str(exc), "error")
                self._update_actions()

        def failed(message: str) -> None:
            if ticket == self._load_ticket:
                self._show_widget(ui.empty_state("Could not read resource", message))
                self.ctx.toast(message, "error")

        if key in self._staged:
            done(self._staged[key])
        else:
            self.ctx.run_task(f"Read {entry.filename}", lambda: load_document(index, entry, source), done, failed)

    def _mark_staged(self, key, document) -> None:
        self._staged[key] = document
        self.preview_title.setText(f"{key[1]} · edited copy")

    def _update_actions(self) -> None:
        ready = self.document is not None
        entry = self.entry
        row = self.copies.currentRow()
        alternate = entry is not None and 0 <= row < len(entry.copies) and entry.copies[row] != self.source
        for widget in (self.save_button, self.export_button, self.used_button):
            widget.setEnabled(ready)
        self.convert_button.setEnabled(ready and bool(self.document.convert_extension))
        self.convert_button.setText(f"Export as {self.document.convert_extension.upper()}…" if ready and self.document.convert_extension else "Export converted…")
        self.inspect_button.setEnabled(ready and alternate)
        self.compare_button.setEnabled(ready and alternate)
        self.open_scene.setEnabled(ready and entry.extension == "mdl" and self.source == entry.copies[0])
        self.favorite.setEnabled(entry is not None)
        saved = entry is not None and self._key(entry) in self._lists["favorites"]
        self.favorite.setText("Remove favorite" if saved else "Add favorite")
        self.cancel_button.setEnabled(self._scan is not None and not self._scan.is_set())

    def _write_lists(self) -> None:
        try:
            path = self.ctx.saved_dir("Resources") / "lists.json"
            write_copy(path, json.dumps(self._lists, indent=2).encode("utf-8"), ())
        except (OSError, ValueError) as exc:
            self.ctx.toast(f"Could not save resource lists: {exc}", "warning")

    def _record_recent(self, entry: ResourceEntry) -> None:
        key = self._key(entry)
        recent = self._lists["recent"]
        self._lists["recent"] = [key] + [old for old in recent if old != key][:99]
        if self._lists["recent"] != recent:
            self._write_lists()

    def _favorite(self) -> None:
        if self.entry is None:
            return
        key = self._key(self.entry)
        favorites = self._lists["favorites"]
        if key in favorites:
            favorites.remove(key)
        else:
            favorites.append(key)
        self._write_lists()
        self._update_actions()
        if self.scope.currentIndex() == 1:
            self._filter()

    def _save(self, mode: str) -> None:
        if self.entry is None or self.document is None:
            return
        doc = self.document
        extension = doc.convert_extension if mode == "converted" else self.entry.extension
        filename = f"{self.entry.resref}.{extension}"
        filters = [f"{extension.upper()} files (*.{extension})"]
        text_filter = "2DA V2.0 text for loose Override tables (*.2da)"
        if mode == "edited" and doc.kind == "2da":
            filters.append(text_filter)
        name, selected_filter = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save resource copy", str(self.ctx.saved_dir("Resources") / filename),
            ";;".join([*filters, "All files (*)"]),
            options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite)
        if not name:
            return
        target = Path(name)
        if target.exists() and QtWidgets.QMessageBox.question(
            self, "Replace exported copy?", f"Replace {target.name}?") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        protected = tuple(path for path in self.ctx.game_dirs().values() if path)
        self.setEnabled(False)

        def write():
            if mode == "original":
                data = doc.original
            elif mode == "converted":
                data = doc.converted_bytes()
            else:
                data = doc.to_bytes(text_2da=selected_filter == text_filter)
            return write_copy(target, data, protected)

        def done(path) -> None:
            self.setEnabled(True)
            self.ctx.toast(f"Saved {path.name}", "success")

        def failed(message: str) -> None:
            self.setEnabled(True)
            self.ctx.toast(message, "error")

        self.ctx.run_task("Save resource copy", write, done, failed)

    def _open_scene(self) -> None:
        if self.entry:
            loader = getattr(self.ctx.main_window, "_start_resource_load", None)
            if callable(loader):
                loader(self.entry.resref, self.game.currentText())
            else:
                self.ctx.toast("Scene loading is not available.", "warning")

    def _compare(self) -> None:
        if self.entry is None or self.document is None:
            return
        alternate = self.entry.copies[self.copies.currentRow()]
        ticket = self._load_ticket
        doc = self.document
        ext = self.entry.extension
        self.ctx.run_task("Compare resource copies", lambda: compare_copies(ext, doc.original, alternate.read()),
                          lambda rows: self._show_rows("Copy differences", ("Field / cell", "Open original", "Other copy"), rows)
                          if ticket == self._load_ticket else None,
                          lambda message: self.ctx.toast(message, "error") if ticket == self._load_ticket else None)

    def _find_used(self) -> None:
        if self.entry is None:
            return
        self._cancel_scan()
        index = self.indexes[self.game.currentText()]
        name = self.entry.resref
        ticket = self._load_ticket
        token = Event()
        self._scan = token
        self._update_actions()

        def done(result) -> None:
            if self._scan is not token:
                return
            self._scan = None
            self._update_actions()
            if ticket == self._load_ticket and not token.is_set():
                rows, skipped = result
                self._show_rows(f"References to {name} · {skipped} unreadable copies", ("Resource", "Source", "Field / cell"), rows)

        def failed(message: str) -> None:
            if self._scan is token:
                self._scan = None
                self._update_actions()
                self.ctx.toast(message, "error")

        self.ctx.run_task(f"Find references to {name}", lambda: find_references(index, name, token.is_set), done, failed)

    def _cancel_scan(self) -> None:
        if self._scan is not None:
            self._scan.set()
            self._scan = None
            self.cancel_button.setEnabled(False)

    def _show_rows(self, title: str, headers, rows) -> None:
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(950, 620)
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(ui.label(f"{len(rows):,} results", "heading"))
        grid = QtWidgets.QTableView()
        grid.setModel(ResultTableModel(headers, rows, grid))
        grid.setAlternatingRowColors(True)
        grid.verticalHeader().setVisible(False)
        grid.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        grid.setWordWrap(False)
        grid.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Interactive)
        for column in range(len(headers)):
            grid.setColumnWidth(column, 280)
        layout.addWidget(grid)
        layout.addWidget(ui.button("Close", dialog.accept))
        dialog.exec()
