"""Saves workspace: inspect, edit, compare and copy save games."""

from __future__ import annotations

from collections import Counter

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit import save_game as sg
from src.gui.modkit import ui


def _pixmap(data: bytes) -> QtGui.QPixmap:
    pixmap = QtGui.QPixmap()
    pixmap.loadFromData(data)
    return pixmap


class SavesPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.slots: list[sg.SaveSlot] = []
        self.save: sg.SaveGame | None = None
        self.resources: dict[str, sg.GameResources] = {}
        self.fields: list[sg.Field] = []
        self.globals: list[sg.GlobalValue] = []
        self._scanned = False
        body, head = ui.page_layout(self, "Saves")
        self.state = ui.label("", "muted")
        head.addWidget(self.state)
        head.addStretch(1)
        self.undo_button = ui.button("Undo", lambda: self._step("undo"))
        self.redo_button = ui.button("Redo", lambda: self._step("redo"))
        self.commit_button = ui.button("Write to this save…", self._commit, tip="Backs the save up first")
        self.copy_button = ui.button("Save as a copy…", self._copy, primary=True, tip="Leaves the original save alone")
        for widget in (
            self.undo_button, self.redo_button, ui.button("Refresh", self._scan), self.commit_button, self.copy_button,
        ):
            head.addWidget(widget)

        self.slot_list = QtWidgets.QListWidget()
        self.slot_list.setIconSize(QtCore.QSize(96, 54))
        self.slot_list.currentRowChanged.connect(self._open)
        left = ui.panel(ui.search("Search saves", self._filter_slots), self.slot_list, title="Save games")

        self.tabs = QtWidgets.QTabWidget()
        toast = lambda text: ctx.toast(text, "warning")  # noqa: E731
        # Characters
        self.who = QtWidgets.QComboBox()
        self.who.currentIndexChanged.connect(lambda _i: self._show_character())
        self.portrait = QtWidgets.QLabel()
        self.portrait.setFixedSize(128, 128)
        self.doll = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(self.doll)
        grid.setContentsMargins(0, 0, 0, 0)
        self.slot_buttons: dict[int, QtWidgets.QPushButton] = {}
        for index, (slot, name) in enumerate(sg.EQUIPMENT.items()):
            grid.addWidget(ui.label(name, "muted"), index, 0)
            button = ui.button("Empty", lambda s=slot: self._choose_equipment(s))
            grid.addWidget(button, index, 1)
            self.slot_buttons[slot] = button
        grid.setColumnStretch(1, 1)
        grid.setRowStretch(len(sg.EQUIPMENT), 1)
        doll_card = ui.Card("Equipment")
        doll_card.body.addWidget(self.portrait)
        doll_card.body.addWidget(self.doll, 1)
        self.field_table = ui.EditTable(["Group", "Field", "Value"], self._edit_field, toast)
        self.field_table.setColumnWidth(1, 260)
        fields = ui.panel(self.who, ui.search("Search fields", self.field_table.filter), self.field_table)
        self.tabs.addTab(ui.splitter(fields, doll_card, sizes=(760, 340)), "Characters")
        # Inventory
        self.item_table = ui.EditTable(["Item", "Blueprint", "Count"], self._edit_stack, toast)
        self.item_table.setColumnWidth(0, 360)
        self.item_table.setColumnWidth(1, 220)
        buttons = ui.button_row([
            ui.button("Add item…", self._add_item, primary=True), ui.button("Remove item", self._remove_item),
        ])
        self.tabs.addTab(ui.panel(buttons, ui.search("Search items", self.item_table.filter), self.item_table), "Inventory")
        # Globals
        self.global_table = ui.EditTable(["Global", "Kind", "Value"], self._edit_global, toast)
        self.global_table.setColumnWidth(0, 360)
        self.tabs.addTab(ui.panel(ui.search("Search globals", self.global_table.filter), self.global_table), "Globals")
        # Quests
        self.quest_table = ui.EditTable(["Quest", "Tag", "State"], self._edit_quest, toast)
        self.quest_table.setColumnWidth(0, 420)
        self.quest_table.setColumnWidth(1, 260)
        self.tabs.addTab(ui.panel(ui.search("Search quests", self.quest_table.filter), self.quest_table), "Quests")
        # Party
        self.party_list = QtWidgets.QListWidget()
        self.party_list.itemChanged.connect(self._toggle_member)
        self.party_table = ui.EditTable(["Field", "Value"], self._edit_party, toast)
        self.party_table.setColumnWidth(0, 260)
        self.tabs.addTab(ui.splitter(
            ui.panel(self.party_list, title="In the active party"), ui.panel(self.party_table, title="Party values"),
            sizes=(360, 700)), "Party")
        # Locations
        self.mark_list = QtWidgets.QListWidget()
        marks = ui.button_row([
            ui.button("Bookmark this spot…", self._add_bookmark, primary=True),
            ui.button("Move player here", self._use_bookmark, tip="Only bookmarks from the save's own module apply"),
        ])
        self.tabs.addTab(ui.panel(marks, self.mark_list), "Locations")
        # Compare
        self.other = QtWidgets.QComboBox()
        self.diff_table = ui.table(["Where", "What", "This save", "Other save"])
        for column, width in enumerate((160, 320, 260)):
            self.diff_table.setColumnWidth(column, width)
        row = QtWidgets.QWidget()
        line = QtWidgets.QHBoxLayout(row)
        line.setContentsMargins(0, 0, 0, 0)
        line.addWidget(self.other, 1)
        line.addWidget(ui.button("Compare", self._compare, primary=True))
        self.tabs.addTab(ui.panel(row, self.diff_table), "Compare")

        body.addWidget(ui.splitter(left, self.tabs, sizes=(360, 1200)), 1)
        self._refresh()

    # -- slots ---------------------------------------------------------------

    def on_shown(self) -> None:
        if not self._scanned:
            self._scan()

    def _scan(self) -> None:
        self._scanned = True
        dirs = self.ctx.game_dirs()
        self.ctx.run_task("Find saves", lambda: sg.discover_slots(dirs), self._slots_found)

    def _slots_found(self, slots: list[sg.SaveSlot]) -> None:
        self.slots = slots
        self.slot_list.blockSignals(True)
        self.slot_list.clear()
        self.other.clear()
        for slot in slots:
            text = f"{slot.name or slot.folder.name}\n{slot.game}  {slot.area or slot.module}\n{slot.modified:%d %b %Y %H:%M}"
            item = QtWidgets.QListWidgetItem(text)
            item.setToolTip(str(slot.folder))
            if slot.thumbnail:
                item.setIcon(QtGui.QIcon(_pixmap(slot.thumbnail)))
            self.slot_list.addItem(item)
            self.other.addItem(f"{slot.name or slot.folder.name} ({slot.game}, {slot.modified:%d %b %H:%M})")
        self.slot_list.blockSignals(False)
        if not slots:
            self.state.setText("No saves found. Set the game folders in Settings.")
        else:
            self.state.setText(f"{len(slots)} saves")

    def _filter_slots(self, text: str) -> None:
        for row in range(self.slot_list.count()):
            item = self.slot_list.item(row)
            item.setHidden(text.lower() not in item.text().lower())

    def _open(self, row: int) -> None:
        if not 0 <= row < len(self.slots):
            return
        if self.save is not None and self.save.edited and not self._confirm("Discard the edits you have not written?"):
            return
        slot = self.slots[row]
        manager = self.ctx.resource_manager()
        folder = self.ctx.game_dirs().get(slot.game)

        def load():
            if slot.game not in self.resources:
                self.resources[slot.game] = sg.GameResources(manager, folder, slot.game)
            return sg.SaveGame(slot.folder, slot.game)

        self.ctx.run_task("Open save", load, self._loaded)

    def _loaded(self, save: sg.SaveGame) -> None:
        self.save = save
        self.who.blockSignals(True)
        self.who.clear()
        for character in save.characters:
            name = sg.character_name(character.data, self.game.talk)
            self.who.addItem("Player: " + name if character.identifier == "player" else name)
        self.who.blockSignals(False)
        self._refresh()

    @property
    def game(self) -> sg.GameResources:
        return self.resources[self.save.slot.game]

    def _confirm(self, question: str) -> bool:
        return QtWidgets.QMessageBox.question(self, "Saves", question) == QtWidgets.QMessageBox.StandardButton.Yes

    # -- showing -------------------------------------------------------------

    def _refresh(self) -> None:
        save = self.save
        self.tabs.setEnabled(save is not None)
        edited = save is not None and save.edited
        self.commit_button.setEnabled(edited)
        self.copy_button.setEnabled(edited)
        self.undo_button.setEnabled(edited)
        self.redo_button.setEnabled(save is not None and save.cursor < len(save.history))
        if save is None:
            return
        self.state.setText(f"{save.slot.name or save.slot.folder.name}" + ("  Edited, not written yet" if edited else ""))
        self._show_character()
        items = list(save.inventory() or ())
        self.item_table.load([
            (sg.item_name(i, self.game.talk), i.get("TemplateResRef") or i.get_string("Tag"), i.get("StackSize", 1))
            for i in items
        ], [not i.exists("StackSize") for i in items])
        self.globals = save.global_values()
        self.global_table.load([(g.name, g.kind, g.value) for g in self.globals])
        self.quests = [e for e in save.party.get_list("JNL_Entries") or () if e.exists("JNL_State")]
        self.quest_table.load([
            (self.game.journal.get(e.get_string("JNL_PlotID").casefold(), ""), e.get_string("JNL_PlotID"), e.get("JNL_State"))
            for e in self.quests
        ])
        self.party_fields = [
            field for key, _, _ in save.party
            if (field := sg.Field((sg.PARTY,), save.party, key, key)).editable
        ]
        self.party_table.load([(f.title, sg.localized(f.value)) for f in self.party_fields])
        members = {row.get("PT_MEMBER_ID") for row in save.party.get_list("PT_MEMBERS") or ()}
        self.party_list.blockSignals(True)
        self.party_list.clear()
        for character in save.characters:
            if character.companion_id is not None:
                item = QtWidgets.QListWidgetItem(sg.character_name(character.data, self.game.talk))
                item.setData(QtCore.Qt.ItemDataRole.UserRole, character.companion_id)
                joined = character.companion_id in members
                item.setCheckState(QtCore.Qt.CheckState.Checked if joined else QtCore.Qt.CheckState.Unchecked)
                self.party_list.addItem(item)
        self.party_list.blockSignals(False)
        self._show_bookmarks()

    def _character(self) -> sg.Character | None:
        index = self.who.currentIndex()
        return self.save.characters[index] if self.save and 0 <= index < len(self.save.characters) else None

    def _show_character(self) -> None:
        character = self._character()
        if character is None:
            self.fields = []
            self.field_table.load([])
            return
        self.fields = [f for f in self.save.character_fields(character) if f.editable]
        self.field_table.load([(f.category, f.title, sg.localized(f.value, self.game.talk)) for f in self.fields])
        self.portrait.setPixmap(_pixmap(self.game.portrait(character.data.get("PortraitId", -1))))
        worn = {item.struct_id: item for item in self.save.equipment(character) or ()}
        for slot, button in self.slot_buttons.items():
            item = worn.get(slot)
            button.setText(sg.item_name(item, self.game.talk) if item is not None else "Empty")

    # -- editing -------------------------------------------------------------

    def _try(self, change, *args) -> None:
        try:
            change(*args)
        except (ValueError, IndexError) as exc:
            self.ctx.toast(str(exc), "warning")
        self._refresh()

    def _step(self, name: str) -> None:
        getattr(self.save, name)()
        self._refresh()

    def _later(self) -> None:
        # A table must not reload itself while it is still committing a cell.
        QtCore.QTimer.singleShot(0, self._refresh)

    def _edit_field(self, row: int, text: str) -> None:
        self.save.edit(self.fields[row], text)
        self._later()

    def _edit_stack(self, row: int, text: str) -> None:
        item = list(self.save.inventory())[row]
        self.save.edit(sg.Field(self.save.inventory_key, item, "StackSize", "Count", limits=(1, 999)), text)
        self._later()

    def _edit_global(self, row: int, text: str) -> None:
        if self.globals[row].kind == "Boolean":
            text = {"1": "True", "true": "True", "0": "False", "false": "False"}.get(text.lower(), text)
        self.save.edit_global(self.globals[row], text)
        self._later()

    def _edit_quest(self, row: int, text: str) -> None:
        self.save.edit(sg.Field((sg.PARTY,), self.quests[row], "JNL_State", "State"), text)
        self._later()

    def _edit_party(self, row: int, text: str) -> None:
        self.save.edit(self.party_fields[row], text)
        self._later()

    def _toggle_member(self, item: QtWidgets.QListWidgetItem) -> None:
        join = item.checkState() == QtCore.Qt.CheckState.Checked
        companion = item.data(QtCore.Qt.ItemDataRole.UserRole)
        QtCore.QTimer.singleShot(0, lambda: self._try(self.save.party_membership, companion, join))

    def _choose_equipment(self, slot: int) -> None:
        character = self._character()
        if character is None:
            return
        masks = self.game.equipment_masks()
        wanted = {262144: 16, 524288: 32}.get(slot, slot)
        menu = QtWidgets.QMenu(self)
        menu.addAction("Take off", lambda: self._try(self.save.equip, character, slot, None, masks))
        menu.addSeparator()
        for index, item in enumerate(self.save.inventory() or ()):
            if masks.get(item.get("BaseItem", -1), 0) & wanted and not item.get("NonEquippable"):
                menu.addAction(sg.item_name(item, self.game.talk),
                               lambda i=index: self._try(self.save.equip, character, slot, i, masks))
        menu.exec(QtGui.QCursor.pos())

    def _add_item(self) -> None:
        game = self.game
        self.ctx.run_task("List items", game.inventory_templates, self._pick_item)

    def _pick_item(self, templates: list[sg.ItemTemplate]) -> None:
        if not templates:
            self.ctx.toast("No item blueprints found. Set the game folder in Settings.", "warning")
            return
        names = [f"{t.name}  ({t.resref})" for t in templates]
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Add item")
        dialog.resize(460, 520)
        column = QtWidgets.QVBoxLayout(dialog)
        listing = QtWidgets.QListWidget()
        listing.addItems(names)

        def narrow(text: str) -> None:
            for row in range(listing.count()):
                listing.item(row).setHidden(text.lower() not in names[row].lower())

        column.addWidget(ui.search("Search items", narrow))
        column.addWidget(listing, 1)
        column.addWidget(ui.button("Add", dialog.accept, primary=True))
        listing.itemDoubleClicked.connect(lambda _item: dialog.accept())
        if dialog.exec() and listing.currentRow() >= 0:
            self._try(self.save.add_item, templates[listing.currentRow()])

    def _remove_item(self) -> None:
        row = self.item_table.currentRow()
        if row >= 0:
            self._try(self.save.remove_item, row)

    # -- locations -----------------------------------------------------------

    def _bookmarks(self):
        return self.ctx.saved_dir("Saves") / "locations.json"

    def _show_bookmarks(self) -> None:
        self.marks = [m for m in sg.load_bookmarks(self._bookmarks()) if m["game"] == self.save.slot.game]
        self.mark_list.clear()
        for mark in self.marks:
            x, y, z = mark["position"]
            self.mark_list.addItem(f"{mark['name']}    {mark['module']}    {x:.1f}, {y:.1f}, {z:.1f}")

    def _add_bookmark(self) -> None:
        character = self.save.characters[0] if self.save.characters else None
        if character is None or not all(character.data.exists(k) for k in sg.POSITION):
            self.ctx.toast("This save has no player position to bookmark.", "warning")
            return
        name, ok = QtWidgets.QInputDialog.getText(self, "Bookmark", "Name this spot")
        if ok and name.strip():
            position = tuple(float(character.data.get(k)) for k in sg.POSITION)
            sg.append_bookmark(self._bookmarks(), self.save.slot.game, self.save.slot.module, name.strip(), position)
            self._show_bookmarks()

    def _use_bookmark(self) -> None:
        row = self.mark_list.currentRow()
        if not 0 <= row < len(self.marks) or not self.save.characters:
            return
        mark, player = self.marks[row], self.save.characters[0]
        if mark["module"].lower() != self.save.slot.module.lower():
            self.ctx.toast(f"That bookmark is in {mark['module']}, and this save is in {self.save.slot.module}.", "warning")
            return
        fields = [sg.Field(player.source, player.data, key, key) for key in sg.POSITION]
        self._try(self.save._fields, list(zip(fields, mark["position"])))

    # -- compare -------------------------------------------------------------

    def _compare(self) -> None:
        if not 0 <= self.other.currentIndex() < len(self.slots):
            return
        slot, talk, mine = self.slots[self.other.currentIndex()], self.game.talk, self.save
        self.ctx.run_task("Compare saves", lambda: compare(mine, sg.SaveGame(slot.folder, slot.game), talk), self._compared)

    def _compared(self, rows: list[tuple[str, str, str, str]]) -> None:
        ui.fill_table(self.diff_table, rows or [("", "These saves match in everything checked.", "", "")])

    # -- writing -------------------------------------------------------------

    def _copy(self) -> None:
        name, ok = QtWidgets.QInputDialog.getText(self, "Save as a copy", "Name for the new save", text=self.save.slot.name)
        if ok:
            self._write(lambda: self.save.write_copy(name, self.ctx.saved_dir("SaveBackups")), "Saved as {0.name}.")

    def _commit(self) -> None:
        if self._confirm("Write your edits into this save? A full backup is made first."):
            self._write(lambda: self.save.commit(self.ctx.saved_dir("SaveBackups")), "Save written. Backup: {0.name}.")

    def _write(self, action, message: str) -> None:
        try:
            result = action()
        except (OSError, ValueError) as exc:
            self.ctx.toast(str(exc), "error")
            return
        self.ctx.toast(message.format(result), "success")
        self.save = None
        self._refresh()
        self._scan()


def compare(a: sg.SaveGame, b: sg.SaveGame, talk) -> list[tuple[str, str, str, str]]:
    rows = []

    def diff(where: str, left: dict, right: dict) -> None:
        for key in sorted(left.keys() | right.keys()):
            x, y = left.get(key), right.get(key)
            if x != y:
                rows.append((where, key, "" if x is None else str(x), "" if y is None else str(y)))

    def characters(save: sg.SaveGame) -> dict[str, dict[str, str]]:
        return {
            sg.character_name(c.data, talk): {
                f.title: sg.localized(f.value) for f in save.character_fields(c) if f.editable and f.category != "Raw"
            }
            for c in save.characters
        }

    diff("Globals", {g.name: g.value for g in a.global_values()}, {g.name: g.value for g in b.global_values()})
    quests = [{e.get_string("JNL_PlotID"): e.get("JNL_State") for e in s.party.get_list("JNL_Entries") or ()} for s in (a, b)]
    diff("Quests", *quests)
    diff("Party", *({
        key: sg.localized(value) for key, _, value in s.party if isinstance(value, (int, float, str))
    } for s in (a, b)))
    bags = []
    for save in (a, b):
        bag: Counter = Counter()
        for item in save.inventory() or ():
            bag[sg.item_name(item, talk)] += item.get("StackSize", 1)
        bags.append(dict(bag))
    diff("Inventory", *bags)
    left, right = characters(a), characters(b)
    for name in sorted(left.keys() | right.keys()):
        diff(name, left.get(name, {}), right.get(name, {}))
    return rows
