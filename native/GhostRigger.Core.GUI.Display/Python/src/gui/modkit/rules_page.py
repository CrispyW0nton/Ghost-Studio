"""Rules workspace: friendly editors for RPG tables, blueprints and module audio."""
from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit import rpg_data as rd
from src.gui.modkit import ui
from src.gui.modkit.audio_player import AudioPlayer

_STUDIOS = (
    "Force powers", "Feats", "Classes and progression", "Items", "Creatures",
    "Appearance", "Shops", "Galaxy map", "Module travel", "Module music and ambience",
    "Difficulty and XP", "Sound browser",
)
_ROLE = QtCore.Qt.ItemDataRole.UserRole


class _RawTable(QtCore.QAbstractTableModel):
    def __init__(self, doc, error, parent=None):
        super().__init__(parent)
        self.doc, self.error = doc, error

    def rowCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else self.doc.table.row_count

    def columnCount(self, parent=QtCore.QModelIndex()):
        return 0 if parent.isValid() else len(self.doc.table.headers)

    def headerData(self, section, orientation, role):
        if role == QtCore.Qt.ItemDataRole.DisplayRole:
            return self.doc.table.headers[section] if orientation == QtCore.Qt.Orientation.Horizontal else str(section)
        return None

    def data(self, index, role):
        if index.isValid() and role in (QtCore.Qt.ItemDataRole.DisplayRole, QtCore.Qt.ItemDataRole.EditRole):
            return self.doc.table.cell(index.row(), self.doc.table.headers[index.column()])
        return None

    def flags(self, index):
        return super().flags(index) | QtCore.Qt.ItemFlag.ItemIsEditable

    def setData(self, index, value, role=QtCore.Qt.ItemDataRole.EditRole):
        if not index.isValid() or role != QtCore.Qt.ItemDataRole.EditRole:
            return False
        try:
            self.doc.edits([(index.row(), self.doc.table.headers[index.column()], str(value))])
        except (ValueError, TypeError, OverflowError) as exc:
            self.error(str(exc))
            return False
        self.dataChanged.emit(index, index)
        return True


class RulesPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self._libraries = {}
        self._serial = 0
        self._running = False
        self._pending = None
        self.data = self.library = self.doc = self.key = self.sound = None
        self._rows: tuple[rd.RuleRow, ...] = ()
        self._groups: list[rd.FieldGroup] = []
        self._fields: tuple[rd.Field, ...] = ()
        self._focus = ""
        self._progression = ()
        self._row_edits = {}
        self._icons = {}
        self._icon_busy = False
        body, head = ui.page_layout(self, "Rules and audio")
        self.status = ui.label("Choose a game and studio.", "muted", wrap=True)
        head.addWidget(self.status, 1)
        self.save = ui.button("Export files…", self._export, primary=True, tip="Write loose resources to a folder outside the game")
        self.patch = ui.button("Export patch…", lambda: self._export(True), tip="Export changes.ini and appended TLK strings for this table")
        head.addWidget(self.patch)
        head.addWidget(self.save)

        self.game = QtWidgets.QComboBox()
        self.game.addItems(["K1", "K2"])
        self.game.setCurrentText("K2")
        self.studios = QtWidgets.QListWidget()
        self.studios.setObjectName("RulesStudios")
        self.studios.addItems(_STUDIOS)
        self.studios.setCurrentRow(0)
        left = ui.panel(self.game, self.studios, title="Studios")

        self.source = QtWidgets.QComboBox()
        self.source.setToolTip("Select a rules table or a class progression table")
        self.rows = QtWidgets.QListWidget()
        self.rows.setObjectName("RulesRows")
        self.rows.setUniformItemSizes(True)
        self.rows.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.rows.setIconSize(QtCore.QSize(32, 32))
        self._icon_timer = QtCore.QTimer(self, singleShot=True, interval=100)
        self._icon_timer.timeout.connect(self._visible_icons)
        self.rows.verticalScrollBar().valueChanged.connect(lambda *_: self._icon_timer.start())
        self.filter = ui.search("Search names and resource IDs", self._filter)
        self.new = ui.button("Append row", self._append, primary=True, tip="Append a new row without renumbering existing rows")
        self.raw = ui.button("Open raw table", self._raw, tip="Edit exact 2DA values and string references")
        self.progress = ui.button("Class progression…", self._open_progression, tip="Open a progression table for the selected class")
        middle = ui.panel(self.source, self.filter, ui.button_row([self.new, self.raw, self.progress]), self.rows, title="Records")

        inspector = ui.Card("Inspector")
        title_row = QtWidgets.QHBoxLayout()
        self.icon = QtWidgets.QLabel()
        self.title = ui.label("Nothing selected", "heading", wrap=True)
        title_row.addWidget(self.icon)
        title_row.addWidget(self.title, 1)
        inspector.body.addLayout(title_row)
        self.group = QtWidgets.QComboBox()
        self.group.setToolTip("Choose a section, inventory entry, property, class or travel link")
        inspector.body.addWidget(self.group)
        self.fields = ui.EditTable(["Field", "Meaning", "Value"], self._edit_field, self._error)
        self.fields.setObjectName("RulesFields")
        self.fields.setColumnWidth(0, 160)
        self.fields.setColumnWidth(1, 210)
        inspector.body.addWidget(self.fields, 1)
        self.planet_sources = ui.table(("Module and archive", "Script", "Call"))
        self.planet_sources.setObjectName("PlanetUnlockScripts")
        self.planet_sources.setToolTip("Module scripts that make this planet available or selectable.")
        self.planet_sources.setColumnWidth(0, 195)
        self.planet_sources.setColumnWidth(1, 175)
        self.planet_heading = ui.label("SCRIPT UNLOCKS", "eyebrow")
        inspector.body.addWidget(self.planet_heading)
        inspector.body.addWidget(self.planet_sources, 1)
        self.planet_heading.hide()
        self.planet_sources.hide()
        self.choose = ui.button("Choose value…", self._choose_value, tip="Search the valid choices for the selected field")
        self.batch = QtWidgets.QCheckBox("Apply field to all selected rows")
        self.batch.setToolTip("Apply the next field edit to the selected rows of the current table")
        self.add_item = ui.button("Add shop item…", self._add_shop_item, tip="Search item blueprints and append one to the inventory")
        inspector.body.addWidget(self.batch)
        inspector.body.addWidget(ui.button_row([self.choose, self.add_item]))
        self.player = AudioPlayer()
        self.player.setObjectName("RulesAudioPlayer")
        self.audio_info = ui.label("Select a sound to inspect and play it.", "body", wrap=True)
        self.audio_info.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        self.audition = ui.button("Load sound", self._audition, tip="Load the audio resource referenced by the selected setting")
        inspector.body.addWidget(self.audition)
        inspector.body.addWidget(self.player)
        inspector.body.addWidget(self.audio_info, 1)
        self.undo = ui.button("Undo", lambda: self._undo(False))
        self.redo = ui.button("Redo", lambda: self._undo(True))
        inspector.body.addWidget(ui.button_row([self.undo, self.redo]))
        body.addWidget(ui.splitter(left, middle, inspector, sizes=(220, 650, 580)), 1)

        self.game.currentIndexChanged.connect(self._switch)
        self.studios.currentRowChanged.connect(self._switch)
        self.source.currentIndexChanged.connect(self._load_rows)
        self.rows.currentItemChanged.connect(self._select)
        self.group.currentIndexChanged.connect(self._show_group)
        self.fields.currentCellChanged.connect(lambda *_: self._buttons())
        self._buttons()

    @property
    def studio(self) -> str:
        return _STUDIOS[max(0, self.studios.currentRow())]

    def on_shown(self) -> None:
        if self.data is None:
            self._switch()

    def _error(self, message) -> None:
        self.ctx.toast(str(message), "error")

    def _task(self, name, work, done) -> None:
        """Serialise reads of shared document caches and ignore superseded selections."""
        self._serial += 1
        self._pending = (self._serial, name, work, done)
        self._pump()

    def _pump(self) -> None:
        if self._running or self._pending is None:
            return
        serial, name, work, done = self._pending
        self._pending = None
        self._running = True
        self.status.setText(f"{name}…")
        self._buttons()

        def finish(result, error=False):
            self._running = False
            if serial == self._serial:
                if error:
                    self.status.setText("Could not complete the operation.")
                    self._error(result)
                else:
                    self.status.setText("")
                    done(result)
            self._pump()
            self._buttons()

        self.ctx.run_task(name, work, finish, lambda message: finish(message, True))

    def _clear_inspector(self) -> None:
        self.doc = self.key = self.sound = None
        self._progression = ()
        self._groups = []
        self.group.clear()
        self._fields = ()
        self.fields.load([])
        self.title.setText("Select a record to edit it.")
        self.icon.clear()
        self.player.load(None)
        self.audio_info.setText("Select a sound to inspect and play it.")
        self.planet_heading.hide()
        self.planet_sources.hide()
        self._buttons()

    def _switch(self, *_):
        self._serial += 1
        self._pending = None
        self.data = self.library = None
        self.rows.clear()
        self._clear_inspector()
        self.source.blockSignals(True)
        self.source.clear()
        for name in rd.TABLE_STUDIOS.get(self.studio, ()):
            self.source.addItem(f"{name}.2da", (name, ""))
        self.source.blockSignals(False)
        self.source.setVisible(self.source.count() > 0)
        self._load_rows()

    def _load_rows(self, *_):
        self._serial += 1
        self._pending = None
        self.rows.clear()
        self._rows = ()
        self._clear_inspector()
        manager, game, studio = self.ctx.resource_manager(), self.game.currentText(), self.studio
        if manager is None or not self.ctx.game_dirs().get(game):
            self.status.setText(f"Configure the {game} installation in Settings.")
            return
        source = self.source.currentData()
        self._focus = source[1] if source else ""

        def work():
            from src.core.modkit.module_sound import ModuleLibrary
            if game not in self._libraries:
                data = rd.RulesData(manager, game)
                self._libraries[game] = data, ModuleLibrary(data)
            data, library = self._libraries[game]
            doc = None
            if source:
                doc = data.table(source[0])
                records = data.table_rows(doc) if doc else ()
            elif studio in rd.BLUEPRINT_STUDIOS:
                kind = rd.BLUEPRINT_STUDIOS[studio]
                records = data.blueprints(kind, library.archive_entries(kind))
                records = tuple(self._row_edits.get((game, r.key), r) for r in records)
            elif studio == "Sound browser":
                records = library.sounds()
            else:
                records = library.module_rows(studio)
            return data, library, doc, records

        def done(result):
            self.data, self.library, self.doc, self._rows = result
            self._fill_rows()
            self.status.setText(f"{len(self._rows):,} records" if self._rows else "No matching resources in this installation.")
        self._task("Load records", work, done)

    def _fill_rows(self, keep=None) -> None:
        self.rows.blockSignals(True)
        self.rows.clear()
        default = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_FileIcon)
        for record in self._rows:
            item = QtWidgets.QListWidgetItem(default, f"{record.name}  —  {record.detail}")
            item.setData(_ROLE, record)
            item.setToolTip(record.detail + (f" · Icon: {record.icon}" if record.icon else ""))
            self.rows.addItem(item)
            if record.key == keep:
                self.rows.setCurrentItem(item)
        self.rows.blockSignals(False)
        self._filter(self.filter.text(), select=False)
        if self.rows.currentItem() is None and self.rows.count():
            self.rows.setCurrentRow(next((i for i in range(self.rows.count()) if not self.rows.item(i).isHidden()), -1))
        elif self.rows.currentItem():
            self._select(self.rows.currentItem())

    def _filter(self, text: str, select=True) -> None:
        needle = text.casefold()
        first = -1
        for i in range(self.rows.count()):
            item = self.rows.item(i)
            item.setHidden(needle not in item.text().casefold())
            if first < 0 and not item.isHidden():
                first = i
        if select and (self.rows.currentItem() is None or self.rows.currentItem().isHidden()):
            self.rows.setCurrentRow(first)
        self._icon_timer.start()

    def _visible_icons(self):
        data = self.data
        if data is None or self._icon_busy or not self.rows.count():
            return
        start = max(0, self.rows.indexAt(QtCore.QPoint(1, 1)).row())
        visible = []
        for i in range(start, self.rows.count()):
            item = self.rows.item(i)
            if not item.isHidden():
                visible.append(item)
                if len(visible) >= 32:
                    break
        pending = set()
        for item in visible:
            icon = item.data(_ROLE).icon
            if icon and icon != "****":
                cache_key = (id(data), icon)
                if cache_key not in self._icons:
                    pending.add(icon)
                elif self._icons[cache_key] is not None:
                    item.setIcon(self._icons[cache_key])
        if not pending:
            return
        self._icon_busy = True

        def work():
            return {icon: data.icon_data(icon) for icon in pending}

        def done(result):
            self._icon_busy = False
            for name, payload in result.items():
                pixmap = QtGui.QPixmap()
                self._icons[id(data), name] = QtGui.QIcon(pixmap) if payload and pixmap.loadFromData(payload) else None
            self._icon_timer.start()

        def failed(_message):
            self._icon_busy = False
            self._icons.update({(id(data), icon): None for icon in pending})
        self.ctx.run_task("Load record icons", work, done, failed)

    def _select(self, item, *_):
        self._serial += 1
        self._pending = None
        self._clear_inspector()
        if item is None or self.data is None:
            return
        record = item.data(_ROLE)
        self.key = record.key
        self.title.setText(record.name)
        data, library, studio, key, focus = self.data, self.library, self.studio, self.key, self._focus
        source = self.source.currentData()

        def work():
            planet_sources = None
            if source:
                doc = data.table(source[0])
                groups = (rd.FieldGroup("Settings", data.table_fields(doc, key, focus)),)
                progression = data.progression(key) if source[0] == "classes" else ()
                if source[0] == "planetary":
                    planet_sources = data.planet_scripts(key), data.planet_scripts(None)
            elif studio in rd.BLUEPRINT_STUDIOS:
                doc = data.gff(key)
                groups, progression = data.blueprint_fields(doc), ()
            elif studio == "Sound browser":
                return None, (), (), None, library.sound_bytes(key), None
            else:
                doc = data.gff(key)
                groups, progression = library.module_fields(doc, studio), ()
            return doc, groups, progression, data.icon_data(record.icon), None, planet_sources

        def done(result):
            self.doc, groups, self._progression, icon, self.sound, planet_sources = result
            if icon:
                pixmap = QtGui.QPixmap()
                if pixmap.loadFromData(icon):
                    self.icon.setPixmap(pixmap)
                    item.setIcon(QtGui.QIcon(pixmap))
            self._set_groups(groups)
            if planet_sources is not None:
                hits, unresolved = planet_sources
                rows = [(f"{hit.module} · {hit.archive}", hit.script, hit.operation) for hit in hits]
                if not rows:
                    rows.append(("No confirmed module calls", "", ""))
                rows.extend((f"{hit.module} · {hit.archive}", hit.script, f"{hit.operation} · dynamic arguments")
                            for hit in unresolved)
                ui.fill_table(self.planet_sources, rows)
                self.planet_heading.show()
                self.planet_sources.show()
            if self.sound is not None and not self.player.load(self.sound):
                self.status.setText(f"{record.detail} · Unsupported audio format")
                self.audio_info.setText(f"Source: {record.detail}\n\nThis resource could not be decoded.")
            elif self.sound is not None:
                clip = self.player.clip
                duration = f"{clip.seconds:.1f} seconds" if clip.seconds else "Detected on playback"
                self.audio_info.setText(
                    f"Source: {record.detail}\n\nExport format: {clip.extension.upper()}\n"
                    f"Length: {duration}\nSize: {len(clip.data):,} bytes\n\n"
                    "Use Play to audition the clip. Click the waveform to seek."
                )
                self.status.setText(record.detail)
            elif self.doc and not groups:
                self.status.setText(f"{record.detail} · No editable settings or travel links")
            else:
                self.status.setText(record.detail)
        self._task("Open record", work, done)

    def _set_groups(self, groups) -> None:
        self.group.blockSignals(True)
        self.group.clear()
        self._groups = []

        def add(group, prefix=""):
            title = prefix + group.title
            if group.fields:
                self._groups.append(group)
                self.group.addItem(title)
            for entry in group.entries:
                add(entry, title + " / ")
        for group in groups:
            add(group)
        self.group.blockSignals(False)
        self._show_group()

    def _show_group(self, *_):
        i = self.group.currentIndex()
        self._fields = self._groups[i].fields if 0 <= i < len(self._groups) else ()
        rows = [(field.label, " · ".join(filter(None, (dict(field.choices).get(field.value, ""), field.preview))),
                 field.value) for field in self._fields]
        self.fields.load(rows)
        for i, field in enumerate(self._fields):
            for col in range(3):
                self.fields.item(i, col).setToolTip(f"{field.tip}\n{rows[i][1]}\n{field.value}".strip())
        self._buttons()

    def _edit_field(self, index: int, value: str) -> None:
        if self.doc is None or self._running:
            raise ValueError("Wait for the record to finish loading.")
        field = self._fields[index]
        if value == field.value:
            return
        doc = self.doc
        if isinstance(doc, rd.RuleTable):
            keys = [item.data(_ROLE).key for item in self.rows.selectedItems() if not item.isHidden()] if self.batch.isChecked() else [self.key]
            keys = list(dict.fromkeys([self.key, *keys]))
            if field.localized and len(keys) > 1:
                before, history = doc.table.snapshot(), list(doc.history.undo_stack)
                self.data.edit_table_fields(doc, self.key, [(field, value)])
                new_value = doc.table.cell(self.key, str(field.key))
                doc.edits((key, str(field.key), new_value) for key in keys[1:])
                doc.history.undo_stack[:] = history
                doc.history.record(before)
            elif field.localized:
                self.data.edit_table_fields(doc, self.key, [(field, value)])
            else:
                doc.edits((key, str(field.key), value) for key in keys)
        else:
            if field.choices and field.key[-1] != "LinkedToModule" and value not in dict(field.choices):
                raise ValueError("Choose a valid field value.")
            doc.edit([(field.key, value)], self.data.localized, self.data.language)
        QtCore.QTimer.singleShot(0, self._refresh_record)

    def _refresh_record(self):
        if self.doc is None:
            return
        group_index = self.group.currentIndex()
        data, library, doc, key, studio, focus = self.data, self.library, self.doc, self.key, self.studio, self._focus

        def work():
            if isinstance(doc, rd.RuleTable):
                return (rd.FieldGroup("Settings", data.table_fields(doc, key, focus)),), data.table_rows(doc)
            if studio in rd.BLUEPRINT_STUDIOS:
                row = data.blueprint_row(key)
                return data.blueprint_fields(doc), tuple(row if r.key == key else r for r in self._rows)
            return library.module_fields(doc, studio), None

        def done(result):
            groups, records = result
            if records is not None:
                self._rows = records
                by_key = {r.key: r for r in records}
                if not isinstance(doc, rd.RuleTable):
                    self._row_edits[data.game, key] = by_key[key]
                for i in range(self.rows.count()):
                    item = self.rows.item(i)
                    row = by_key.get(item.data(_ROLE).key)
                    if row:
                        item.setData(_ROLE, row)
                        item.setText(f"{row.name}  —  {row.detail}")
                self.title.setText(by_key[key].name)
                self._filter(self.filter.text(), select=False)
            self._set_groups(groups)
            if 0 <= group_index < self.group.count():
                self.group.setCurrentIndex(group_index)
        self._task("Refresh record", work, done)

    def _choose_value(self):
        i = self.fields.currentRow()
        if not 0 <= i < len(self._fields):
            return
        field = self._fields[i]
        choices = {f"{title}  ({key})": key for key, title in field.choices}
        text, ok = QtWidgets.QInputDialog.getItem(self, field.label, "Choose a value:", list(choices), 0, True)
        if ok:
            if text not in choices:
                self._error("Choose an available value.")
            else:
                try:
                    self._edit_field(i, choices[text])
                except (ValueError, TypeError, OverflowError) as exc:
                    self._error(exc)

    def _append(self):
        data = self.data
        doc = data.table(self.source.currentData()[0])
        self.filter.clear()
        key = doc.append()
        def done(records):
            self._rows = records
            self._fill_rows(key)
        self._task("Append row", lambda: data.table_rows(doc), done)

    def _raw(self):
        doc = self.data.table(self.source.currentData()[0])
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle(doc.filename)
        layout = QtWidgets.QVBoxLayout(dialog)
        view = QtWidgets.QTableView(dialog)
        view.setModel(_RawTable(doc, self._error, view))
        layout.addWidget(view)
        layout.addWidget(ui.button("Done", dialog.accept, primary=True))
        dialog.resize(1000, 620)
        dialog.exec()
        self._rows = self.data.table_rows(doc)
        self._fill_rows(self.key)

    def _open_progression(self):
        options = {f"{title} — {name}.2da": (name, focus) for title, name, focus in self._progression}
        text, ok = QtWidgets.QInputDialog.getItem(self, "Class progression", "Open table:", list(options), 0, False)
        if ok:
            target = options[text]
            index = next((i for i in range(self.source.count()) if self.source.itemData(i) == target), -1)
            if index < 0:
                self.source.addItem(text, target)
                index = self.source.count() - 1
            self.source.setCurrentIndex(index)

    def _add_shop_item(self):
        data, library, doc = self.data, self.library, self.doc
        def done(records):
            choices = {f"{row.name} — {row.detail}": row.key.name for row in records}
            text, ok = QtWidgets.QInputDialog.getItem(self, "Add item", "Search item blueprints:", list(choices), 0, True)
            if ok and text in choices:
                try:
                    doc.add_shop_item(choices[text])
                except (ValueError, TypeError, OverflowError) as exc:
                    self._error(exc)
                self._refresh_record()
        kind = rd.BLUEPRINT_STUDIOS["Items"]
        self._task("List shop items", lambda: data.blueprints(kind, library.archive_entries(kind)), done)

    def _audition(self):
        i = self.fields.currentRow()
        if 0 <= i < len(self._fields):
            field, library = self._fields[i], self.library
            def done(payload):
                if self.player.load(payload):
                    self.player.play()
                else:
                    self._error("This setting has no playable sound.")
            self._task("Load sound", lambda: library.audio_for_field(field), done)

    def _undo(self, redo):
        self.doc.undo(redo)
        self._refresh_record()

    def _export(self, patch=False):
        data, doc, key, sound = self.data, self.doc, self.key, self.sound
        library = self.library

        def payloads():
            if sound is not None:
                return library.sound_export(key, sound)
            return data.patch_files(doc) if patch else data.loose_files(doc)

        def choose(files):
            folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Export to folder", str(self.ctx.saved_dir("Rules")))
            if not folder:
                return
            root = Path(folder)
            protected = tuple(path for path in self.ctx.game_dirs().values() if path)
            try:
                targets = rd.export_targets(root, files, protected)
            except (ValueError, OSError) as exc:
                self._error(exc)
                return
            existing = frozenset(p for p in targets if p.exists())
            if existing and QtWidgets.QMessageBox.question(
                self, "Replace export files?", "Replace these existing files?\n" + "\n".join(p.name for p in existing)
            ) != QtWidgets.QMessageBox.StandardButton.Yes:
                return
            self._task("Write export", lambda: rd.write_exports(root, files, protected, replace=existing),
                       lambda paths: self.ctx.toast(f"Exported {len(paths)} file(s).", "success"))
        self._task("Prepare export", payloads, choose)

    def _buttons(self):
        ready = not self._running and self._pending is None
        doc = self.doc if ready else None
        current_table = ready and self.data is not None and self.source.currentData() is not None
        table = isinstance(doc, rd.RuleTable)
        self.new.setEnabled(bool(current_table and self._rows))
        self.raw.setEnabled(bool(current_table and self._rows))
        self.progress.setVisible(self.studio == "Classes and progression")
        self.progress.setEnabled(bool(doc and self._progression))
        self.save.setEnabled(bool(doc or (ready and self.player.clip is not None and self.sound is not None)))
        self.patch.setEnabled(table)
        self.batch.setVisible(self.source.count() > 0)
        self.batch.setEnabled(table)
        self.add_item.setVisible(self.studio == "Shops")
        self.add_item.setEnabled(bool(doc and self.studio == "Shops"))
        i = self.fields.currentRow()
        self.choose.setEnabled(bool(doc and 0 <= i < len(self._fields) and self._fields[i].choices))
        self.fields.setEnabled(doc is not None)
        self.undo.setEnabled(bool(doc and doc.history.undo_stack))
        self.redo.setEnabled(bool(doc and doc.history.redo_stack))
        audio = self.studio in ("Module music and ambience", "Sound browser")
        self.audition.setVisible(self.studio == "Module music and ambience")
        self.audition.setEnabled(bool(doc and 0 <= i < len(self._fields) and self._fields[i].preview))
        self.player.setVisible(audio)
        sound_browser = self.studio == "Sound browser"
        self.audio_info.setVisible(sound_browser)
        self.group.setVisible(not sound_browser)
        self.fields.setVisible(not sound_browser)
        self.choose.setVisible(not sound_browser)
        self.undo.setVisible(not sound_browser)
        self.redo.setVisible(not sound_browser)
