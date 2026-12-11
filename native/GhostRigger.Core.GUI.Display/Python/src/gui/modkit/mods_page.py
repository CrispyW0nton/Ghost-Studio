"""Mod library, per-game profiles and reversible module archive backups."""

from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore, QtWidgets

from src.core.modkit.mod_profiles import ProfileStore, conflicts, list_modules, scan_mod
from src.gui.modkit import ui

_ROLE = QtCore.Qt.ItemDataRole.UserRole
_CHECKED = QtCore.Qt.CheckState.Checked


class ModsPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.store = ProfileStore(ctx.saved_dir("ModProfiles"))
        self.state = {"library": [], "profiles": {}}
        self.current = ""
        self.manifests = {}
        self.errors = {}
        self._generation = 0
        self._module_generation = 0
        self._backup_generation = 0
        self._busy = False

        body, head = ui.page_layout(self, "Mod profiles")
        self.game = QtWidgets.QComboBox()
        self.game.setObjectName("ModsGame")
        self.game.addItems(["K1", "K2"])
        self.game.setToolTip("Choose the installation and its independent profile library.")
        head.addStretch(1)
        head.addWidget(self.game)
        self.status = ui.label("Choose a game installation in Settings.", "muted", wrap=True)
        body.addWidget(self.status)

        self.profiles = QtWidgets.QListWidget()
        self.profiles.setObjectName("ModProfilesList")
        self.profile_search = ui.search("Filter profiles", self._filter_profiles)
        self.new = ui.button("New profile", self._new_profile, primary=True,
                             tip="Create a named profile for this game.")
        left = ui.panel(self.profile_search, self.new, self.profiles, title="Profiles")

        self.order = QtWidgets.QListWidget()
        self.order.setObjectName("ModLoadOrder")
        self.order.setDragDropMode(QtWidgets.QAbstractItemView.DragDropMode.InternalMove)
        self.order.setDefaultDropAction(QtCore.Qt.DropAction.MoveAction)
        self.order.setDragDropOverwriteMode(False)
        self.order.setToolTip("Check a mod to enable it. Drag rows to reorder; the last enabled provider wins.")
        self.apply_button = ui.button("Apply profile", lambda: self._plan(False), primary=True,
                                      tip="Preview all file changes before applying this profile.")
        self.remove_button = ui.button("Remove profile", lambda: self._plan(True),
                                       tip="Restore the active profile's original files; leave externally changed files alone.")
        profiles_pane = ui.panel(
            ui.label("LOAD ORDER", "eyebrow"),
            ui.label("Check to enable. Drag to reorder. Later enabled mods win conflicts.", "muted", wrap=True),
            ui.button_row([ui.button("Add folder", lambda: self._add_mod(False), tip="Add loose files from a mod folder."),
                           ui.button("Add ZIP", lambda: self._add_mod(True), tip="Add loose files from a ZIP archive.")]),
            ui.button_row([self.apply_button, self.remove_button]),
            self.order,
        )

        self.modules = ui.table(["Archive", "Resources", "Size"])
        self.modules.setObjectName("InstalledModuleArchives")
        self.modules.setColumnWidth(0, 240)
        self.modules.setColumnWidth(1, 100)
        self.module_search = ui.search("Filter installed module archives", self._filter_modules)
        self.backup_button = ui.button("Backup module", self._backup, primary=True,
                                       tip="Copy the selected archive to a versioned backup, with its hash.")
        self.restore_button = ui.button("Restore module backup", self._restore,
                                        tip="Preview restoring the selected backup and back up the current archive first.")
        modules_pane = ui.panel(
            self.module_search,
            ui.button_row([ui.button("Refresh", self._load_modules), self.backup_button, self.restore_button]),
            self.modules, title="Installed module archives",
        )
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(profiles_pane, "Load order")
        self.tabs.addTab(modules_pane, "Modules")

        self.inspector = ui.Card("Details")
        self.detail_title = ui.label("No mod selected", "heading", wrap=True)
        self.detail = QtWidgets.QPlainTextEdit()
        self.detail.setObjectName("ModDetails")
        self.detail.setReadOnly(True)
        self.detail.setPlaceholderText("Select a mod to see its files and conflict winners.")
        self.backups = QtWidgets.QComboBox()
        self.backups.setObjectName("ModuleBackupChoice")
        self.backups.setToolTip("Pick the versioned archive backup to restore.")
        self.backups.hide()
        self.inspector.body.addWidget(self.detail_title)
        self.inspector.body.addWidget(self.backups)
        self.inspector.body.addWidget(self.detail, 1)
        body.addWidget(ui.splitter(left, self.tabs, self.inspector, sizes=(275, 800, 490)), 1)

        self.game.currentTextChanged.connect(self._load_game)
        self.profiles.currentItemChanged.connect(self._select_profile)
        self.order.itemChanged.connect(self._order_changed)
        self.order.model().rowsMoved.connect(lambda *_: self._order_changed())
        self.order.currentItemChanged.connect(lambda *_: self._show_mod())
        self.tabs.currentChanged.connect(self._tab_changed)
        self.modules.itemSelectionChanged.connect(self._show_module)
        self.backups.currentIndexChanged.connect(lambda *_: self._buttons())
        self._buttons()

    def on_shown(self) -> None:
        if not self._busy:
            self._load_game()

    def _directory(self):
        return self.ctx.game_dirs().get(self.game.currentText())

    def _buttons(self) -> None:
        installed = self._directory() is not None
        self.apply_button.setEnabled(bool(self.current) and installed and not self._busy)
        self.remove_button.setEnabled(installed and not self._busy)
        selected = self.modules.currentRow() >= 0 and bool(self.modules.selectedItems())
        self.backup_button.setEnabled(installed and selected and not self._busy)
        self.restore_button.setEnabled(installed and selected and self.backups.count() > 0 and not self._busy)

    def _task(self, name, work, done) -> None:
        if self._busy:
            return
        self._busy = True
        self.setEnabled(False)

        def finish():
            self._busy = False
            self.setEnabled(True)
            self._buttons()

        def success(result):
            finish()
            done(result)

        def fail(message):
            finish()
            self.ctx.toast(message, "error")

        self.ctx.run_task(name, work, success, fail)

    def _load_game(self, *_args) -> None:
        if self._busy:
            return
        game = self.game.currentText()
        self._generation += 1
        self._backup_generation += 1
        self._module_generation += 1
        self.current = ""
        self.manifests, self.errors = {}, {}
        self.order.clear()
        self.backups.clear()
        self.detail.clear()
        self._task("Load mod library", lambda: self.store.load(game), self._loaded_game)

    def _loaded_game(self, state) -> None:
        self.state = state
        directory = self._directory()
        self.status.setText(f"{self.game.currentText()} · {directory}" if directory else
                            "Set the game folder in Settings to apply profiles or manage module archives.")
        self._fill_profiles()
        self._scan()
        self._load_modules()

    def _save(self) -> bool:
        try:
            self.store.save(self.game.currentText(), self.state)
        except (OSError, ValueError) as exc:
            self.ctx.toast(str(exc), "error")
            return False
        return True

    def _fill_profiles(self, selected="") -> None:
        self.profiles.blockSignals(True)
        self.profiles.clear()
        for name in self.state["profiles"]:
            self.profiles.addItem(name)
        self.profiles.blockSignals(False)
        self._filter_profiles(self.profile_search.text())
        matches = self.profiles.findItems(selected, QtCore.Qt.MatchFlag.MatchExactly)
        self.profiles.setCurrentItem(matches[0] if matches else self.profiles.item(0))
        self._select_profile(self.profiles.currentItem())

    def _filter_profiles(self, text: str) -> None:
        for i in range(self.profiles.count()):
            item = self.profiles.item(i)
            item.setHidden(text.casefold() not in item.text().casefold())

    def _new_profile(self) -> None:
        name, ok = QtWidgets.QInputDialog.getText(self, "New profile", "Profile name")
        name = name.strip()
        if not ok or not name:
            return
        if any(name.casefold() == old.casefold() for old in self.state["profiles"]):
            self.ctx.toast("A profile with that name already exists.", "warning")
            return
        self.state["profiles"][name] = [[source, False] for source in self.state["library"]]
        if self._save():
            self._fill_profiles(name)

    def _select_profile(self, item, *_args) -> None:
        self.current = item.text() if item else ""
        self._fill_order()
        self._buttons()

    def _entries(self) -> list:
        return self.state["profiles"].get(self.current, [])

    def _enabled(self) -> list[str]:
        return [source for source, enabled in self._entries() if enabled]

    def _conflicts(self) -> dict:
        return conflicts(self._enabled(), self.manifests)

    def _fill_order(self) -> None:
        selected = self.order.currentItem()
        selection = selected.data(_ROLE) if selected else None
        self.order.blockSignals(True)
        self.order.clear()
        groups = self._conflicts()
        for source, enabled in self._entries():
            item = QtWidgets.QListWidgetItem(self._mod_text(source, groups))
            item.setData(_ROLE, source)
            item.setToolTip(source)
            item.setFlags((item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable |
                           QtCore.Qt.ItemFlag.ItemIsDragEnabled) & ~QtCore.Qt.ItemFlag.ItemIsDropEnabled)
            item.setCheckState(_CHECKED if enabled else QtCore.Qt.CheckState.Unchecked)
            self.order.addItem(item)
            if source == selection:
                self.order.setCurrentItem(item)
        self.order.blockSignals(False)
        if self.order.currentRow() < 0 and self.order.count():
            self.order.setCurrentRow(0)
        self._show_mod()

    def _mod_text(self, source, groups) -> str:
        name = Path(source).name
        if source in self.errors:
            return f"{name}  ·  Unavailable"
        shared = [providers for providers in groups.values() if source in providers]
        wins = sum(providers[-1] == source for providers in shared)
        count = len(self.manifests.get(source, {}))
        status = f"{count} files" if source in self.manifests else "Scanning..."
        if shared:
            plural = "conflict" if len(shared) == 1 else "conflicts"
            status += f"  ·  {len(shared)} {plural} / {wins} won"
        return f"{name}  ·  {status}"

    def _order_changed(self, *_args) -> None:
        # Qt must finish moving/checking items before the view is refreshed.
        profile = self.current
        if not profile:
            return
        self.state["profiles"][profile] = [
            [item.data(_ROLE), item.checkState() == _CHECKED]
            for item in (self.order.item(i) for i in range(self.order.count()))
        ]
        self._save()
        QtCore.QTimer.singleShot(0, lambda: self._fill_order() if self.current == profile else None)

    def _scan(self) -> None:
        self._generation += 1
        generation = self._generation
        sources = list(self.state["library"])

        def work():
            manifests, errors = {}, {}
            for source in sources:
                try:
                    manifests[source] = scan_mod(Path(source))
                except (ValueError, OSError, RuntimeError) as exc:
                    errors[source] = str(exc)
            return manifests, errors

        def done(result):
            if generation == self._generation:
                self.manifests, self.errors = result
                self._fill_order()

        self.ctx.run_task("Scan mod library", work, done)

    def _add_mod(self, archive: bool) -> None:
        if not self.current:
            self.ctx.toast("Create or select a profile first.", "warning")
            return
        if archive:
            source, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Add mod ZIP", "", "ZIP archives (*.zip)")
        else:
            source = QtWidgets.QFileDialog.getExistingDirectory(self, "Add mod folder")
        if not source:
            return
        source = str(Path(source).absolute())

        def done(manifest):
            library = self.state["library"]
            existing = next((path for path in library if path.casefold() == source.casefold()), None)
            if existing is not None:
                self.ctx.toast("This mod is already in the library. Enable it in the load order.", "info")
                return
            library.append(source)
            for name, entries in self.state["profiles"].items():
                entries.append([source, name == self.current])
            if self._save():
                self.manifests[source] = manifest
                self._fill_order()
                self._scan()

        self._task("Validate mod files", lambda: scan_mod(Path(source)), done)

    def _show_mod(self) -> None:
        if self.tabs.currentIndex() != 0:
            return
        self.backups.hide()
        item = self.order.currentItem()
        if item is None:
            self.detail_title.setText("No mod selected")
            self.detail.setPlainText("Create a profile, then add a mod folder or ZIP.")
            return
        source = item.data(_ROLE)
        self.detail_title.setText(Path(source).name)
        if source in self.errors:
            self.detail.setPlainText(f"{source}\n\n{self.errors[source]}")
            return
        groups = self._conflicts()
        lines = [source, "", "Files and conflict winners"]
        for target in self.manifests.get(source, {}):
            providers = groups.get(target)
            suffix = (f"  —  wins: {Path(providers[-1]).name} ("
                      + ", ".join(Path(provider).name for provider in providers) + ")"
                      if providers and source in providers else "")
            lines.append(target + suffix)
        self.detail.setPlainText("\n".join(lines))

    def _plan(self, remove: bool) -> None:
        directory, game = self._directory(), self.game.currentText()
        if not directory:
            return
        profile = None if remove else self.current
        sources = [] if remove else self._enabled()
        self._task("Preview profile changes", lambda: self.store.plan(game, directory, profile, sources),
                   self._confirm)

    def _confirm(self, plan) -> None:
        description = plan.describe()
        self.detail_title.setText("File change preview")
        self.detail.setPlainText(description)
        if not plan.can_execute:
            self.ctx.toast("No safe changes to apply. See the file change preview.", "warning")
            return
        dialog = QtWidgets.QMessageBox(self)
        dialog.setWindowTitle("Confirm file changes")
        dialog.setIcon(QtWidgets.QMessageBox.Icon.Question)
        dialog.setText(plan.summary())
        dialog.setInformativeText("Every replaced or removed file is backed up first. Review the full list in Details.")
        dialog.setDetailedText(description)
        dialog.setStandardButtons(QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        if dialog.exec() != QtWidgets.QMessageBox.StandardButton.Yes:
            return

        def done(message):
            self.ctx.toast(message, "success")
            self._load_modules()

        self._task("Apply confirmed file changes", lambda: self.store.execute(plan), done)

    def _tab_changed(self, index: int) -> None:
        if index:
            self._show_module()
        else:
            self._show_mod()

    def _load_modules(self) -> None:
        self._module_generation += 1
        generation = self._module_generation
        directory = self._directory()
        if directory is None:
            self.modules.setRowCount(0)
            self._buttons()
            return

        def done(entries):
            if generation != self._module_generation or directory != self._directory():
                return
            self.modules.blockSignals(True)
            ui.fill_table(self.modules, [(entry.name, entry.resources if not entry.error else "Unreadable",
                                          f"{entry.size:,} B") for entry in entries])
            for row, entry in enumerate(entries):
                self.modules.item(row, 0).setToolTip(entry.error or entry.name)
            self.modules.blockSignals(False)
            self._filter_modules(self.module_search.text())
            self._show_module()

        self.ctx.run_task("List module archives", lambda: list_modules(directory), done)

    def _filter_modules(self, text: str) -> None:
        for row in range(self.modules.rowCount()):
            self.modules.setRowHidden(row, text.casefold() not in self.modules.item(row, 0).text().casefold())

    def _selected_module(self):
        row = self.modules.currentRow()
        item = self.modules.item(row, 0)
        return item.text() if item is not None and self.modules.selectedItems() else None

    def _show_module(self) -> None:
        self._backup_generation += 1
        generation = self._backup_generation
        self.backups.clear()
        self._buttons()
        if self.tabs.currentIndex() != 1:
            return
        self.backups.show()
        name, directory, game = self._selected_module(), self._directory(), self.game.currentText()
        self.detail_title.setText(name or "No archive selected")
        self.detail.setPlainText("Select an installed archive to back it up or restore a saved version.")
        if not name or directory is None:
            return

        def done(items):
            if generation != self._backup_generation or name != self._selected_module():
                return
            for item in items:
                self.backups.addItem(item.created, item)
            self.detail.setPlainText(f"{name}\n\n{len(items)} versioned backups available.\n"
                                     "Restoring creates a backup of the current archive before replacement.")
            self._buttons()

        self.ctx.run_task("List module backups", lambda: self.store.module_backups(game, directory, name), done)

    def _backup(self) -> None:
        name, directory, game = self._selected_module(), self._directory(), self.game.currentText()
        if not name or not directory:
            return

        def done(backup):
            self.ctx.toast(f"Backed up {name}: {backup.created}", "success")
            self._show_module()

        self._task("Backup module", lambda: self.store.backup_module(game, directory, name), done)

    def _restore(self) -> None:
        backup, directory, game = self.backups.currentData(), self._directory(), self.game.currentText()
        if backup is not None and directory is not None:
            self._task("Preview module restore", lambda: self.store.plan_restore_module(game, directory, backup),
                       self._confirm)
