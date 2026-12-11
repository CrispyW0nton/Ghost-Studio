"""Build and release workspace: inspect, compare, checkpoint and stage a mod."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6 import QtCore, QtWidgets

from src.gui.modkit import ui
from src.core.modkit.project_store import CheckpointStore, Project, load_projects, remember_project
from src.core.modkit import laa_patch, module_audit, release_tools, tslpatcher_package


_CHECKS = (
    "Health dashboard", "Validate", "Conflicts", "Module size budget",
    "Texture health", "Compare modules", "K1 / K2 compatibility", "What changed",
)


class BuildPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.project: Project | None = None
        self.reports: dict[str, list[release_tools.Finding]] = {}
        self._generation = 0
        self._busy = False
        self._writing = False
        self._recent_loaded = False
        self._compare_generation = 0
        self._visible_rows: list[release_tools.Finding] = []
        self._project_file = ctx.saved_dir("ModProjects") / "projects.json"
        self._checkpoint_dir = ctx.saved_dir("Checkpoints")
        body, head = ui.page_layout(self, "Build and release")
        self.name = ui.label("No project selected", "heading")
        head.addWidget(self.name, 1)
        head.addWidget(ui.label("Target game", "muted"))
        self.game = QtWidgets.QComboBox()
        self.game.setObjectName("BuildTargetGame")
        self.game.addItems(["K1", "K2"])
        self.game.setCurrentIndex(1)
        head.addWidget(self.game)
        self.build_button = ui.button("Build package…", self._build, primary=True,
                                      tip="Preview a patcher package before saving it")
        head.addWidget(self.build_button)

        self.recent = QtWidgets.QComboBox()
        self.recent.setObjectName("BuildRecentProjects")
        self.recent.setMinimumContentsLength(14)
        self.recent.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.recent.addItem("Choose a recent project")
        self.recent.activated.connect(self._choose_recent)
        self.folder = ui.label("Open a folder containing loose resources or modules.", "muted", wrap=True)
        self.checks = QtWidgets.QListWidget()
        self.checks.setObjectName("BuildChecks")
        for check in _CHECKS:
            self.checks.addItem(f"○  {check}")
        self.checks.currentRowChanged.connect(self._show_report)
        self.open_button = ui.button("Open mod folder…", self._pick_folder, primary=True)
        self.details_button = ui.button("Project details…", self._edit_project, tip="Edit name, author, version and description")
        left = ui.panel(
            self.recent, self.open_button,
            self.folder, self.details_button,
            ui.label("RELEASE CHECKS", "eyebrow"), self.checks, title="Project",
        )

        self.verdict = ui.label("Choose a mod folder to run release checks.", "heading", wrap=True)
        self.notice = ui.label("", "muted", wrap=True)
        self.filter = ui.search("Filter findings", self._filter)
        self.filter.setObjectName("BuildFindingFilter")
        self.results = ui.table(["Severity", "File", "Finding"])
        self.results.setObjectName("BuildFindings")
        self.results.setColumnWidth(0, 88)
        self.results.setColumnWidth(1, 230)
        self.results.itemSelectionChanged.connect(self._inspect)
        self.stack = QtWidgets.QStackedWidget()
        self.stack.addWidget(ui.empty_state("No results yet", "Choose a folder and run the release checks."))
        self.stack.addWidget(self.results)
        self.no_findings = ui.empty_state("No matching findings", "Run checks or clear the filter to see findings.")
        self.stack.addWidget(self.no_findings)
        self.run_button = ui.button("Run checks", self._refresh, primary=True)
        self.compare_button = ui.button("Compare…", self._compare, tip="Compare two archives or your folder with an archive")
        center = ui.panel(
            self.verdict, self.notice, self.filter,
            ui.button_row([self.run_button, self.compare_button]),
            self.stack, title="Results",
        )

        self.detail_title = ui.label("Select a finding", "heading", wrap=True)
        self.detail_file = ui.label("", "mono", wrap=True)
        self.detail_text = ui.label("", wrap=True)
        self.detail_fix = ui.label("", wrap=True)
        inspector = ui.Card("Finding")
        for widget in (self.detail_title, self.detail_file, self.detail_text,
                       ui.label("HOW TO FIX", "eyebrow"), self.detail_fix):
            inspector.body.addWidget(widget)
        inspector.body.addStretch(1)
        tools = ui.Card("Release actions")
        actions = (
            ("Checkpoints…", self._checkpoints, "Create, restore or delete a content-addressed checkpoint"),
            ("Backup ZIP…", self._backup, "Archive the project into a new ZIP file"),
            ("Generate readme…", self._readme, "Save a readme from the project details"),
            ("Compress TGA to TPC…", self._compress, "Write new compressed textures without editing originals"),
            ("Large Address Aware…", self._laa, "Inspect a selected game executable and optionally enable LAA"),
        )
        self.project_actions = []
        for title, slot, tip in actions:
            widget = ui.button(title, slot, tip=tip)
            tools.body.addWidget(widget)
            if slot == self._laa:
                self.laa_button = widget
            else:
                self.project_actions.append(widget)
        right = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(inspector, 1)
        right_layout.addWidget(tools)
        body.addWidget(ui.splitter(left, center, right, sizes=(280, 920, 400)), 1)
        self.game.currentTextChanged.connect(self._game_changed)
        self.checks.setCurrentRow(0)
        self._set_actions()

    def on_shown(self) -> None:
        if not self._recent_loaded:
            self._recent_loaded = True
            generation = self._generation
            self.ctx.run_task("Load recent projects", lambda: load_projects(self._project_file),
                              lambda projects: self._populate_recent(projects) if generation == self._generation else None)

    def _populate_recent(self, projects: list[Project]) -> None:
        self.recent.clear()
        self.recent.addItem("Choose a recent project")
        for project in projects:
            self.recent.addItem(f"{project.title} ({project.game})", project)
            self.recent.setItemData(self.recent.count() - 1, str(project.folder),
                                    QtCore.Qt.ItemDataRole.ToolTipRole)
        if self.project:
            for i in range(1, self.recent.count()):
                if self.recent.itemData(i).folder == self.project.folder:
                    self.recent.setCurrentIndex(i)
                    break

    def _choose_recent(self, i: int) -> None:
        project = self.recent.itemData(i)
        if project:
            self._use_project(project)

    def _pick_folder(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose mod folder")
        if path:
            self._use_project(Project(Path(path), self.game.currentText()))

    def _use_project(self, project: Project) -> None:
        self.project = project
        self.name.setText(project.title)
        self.folder.setText(f"{project.folder.parent.name} / {project.folder.name}")
        self.folder.setToolTip(str(project.folder))
        self.game.blockSignals(True)
        self.game.setCurrentText(project.game)
        self.game.blockSignals(False)
        # The recent list is bounded to twenty small records. Serialize writes in
        # the UI thread so a slow older task cannot overwrite the latest choice.
        try:
            self._populate_recent(remember_project(self._project_file, project))
        except (OSError, ValueError) as exc:
            self.ctx.toast(f"Could not remember project: {exc}", "warning")
        self._refresh()

    def _game_changed(self, game: str) -> None:
        if self.project:
            self._use_project(replace(self.project, game=game))

    def _edit_project(self) -> None:
        if not self.project:
            return
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("Project details")
        form = QtWidgets.QFormLayout(dialog)
        fields = {}
        for key in ("name", "author", "version", "description"):
            fields[key] = QtWidgets.QLineEdit(getattr(self.project, key))
            form.addRow(key.capitalize(), fields[key])
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec():
            self._use_project(replace(self.project, **{key: widget.text() for key, widget in fields.items()}))

    def _set_actions(self) -> None:
        enabled = self.project is not None and not self._busy
        self.build_button.setEnabled(enabled)
        self.details_button.setEnabled(enabled)
        self.run_button.setEnabled(enabled)
        self.compare_button.setEnabled(not self._busy)
        self.laa_button.setEnabled(not self._busy)
        self.open_button.setEnabled(not self._writing)
        self.recent.setEnabled(not self._writing)
        self.game.setEnabled(not self._writing)
        for widget in self.project_actions:
            widget.setEnabled(enabled)

    def _refresh(self) -> None:
        if self.project is None or self._writing:
            return
        self._generation += 1
        generation = self._generation
        project, manager = self.project, self.ctx.resource_manager()
        try:
            store = CheckpointStore(self._checkpoint_dir, project.folder)
        except ValueError as exc:
            self.ctx.toast(str(exc), "error")
            return
        self.reports.clear()
        self._busy = True
        self._set_actions()
        self.notice.setText("No game configured; game-dependent checks will be marked incomplete."
                            if not self.ctx.game_dirs().get(project.game) else "")
        self._show_report(self.checks.currentRow())

        def done(reports):
            if generation != self._generation:
                return
            self.reports.update(reports)
            self._busy = False
            self._set_actions()
            self._show_report(self.checks.currentRow())

        def failed(message):
            if generation == self._generation:
                self._busy = False
                self._set_actions()
                self.verdict.setText("Checks could not finish.")
                self.ctx.toast(message, "error")

        self.ctx.run_task("Run release checks", lambda: release_tools.run_checks(project, manager, store), done, failed)

    def _show_report(self, index: int) -> None:
        for i, check in enumerate(_CHECKS):
            findings = self.reports.get(check)
            icon = ("○" if findings is None else "●" if any(f.severity == "Error" for f in findings)
                    else "◐" if any(f.severity == "Warning" for f in findings) else "✓")
            self.checks.item(i).setText(f"{icon}  {check}")
            self.checks.item(i).setToolTip(
                "Not yet run" if findings is None else
                f"{sum(f.severity == 'Error' for f in findings)} errors, {sum(f.severity == 'Warning' for f in findings)} warnings"
            )
        self._visible_rows = self.reports.get(_CHECKS[index], []) if 0 <= index < len(_CHECKS) else []
        if self._busy:
            self.verdict.setText("Checking project resources…")
        elif 0 <= index < len(_CHECKS) and _CHECKS[index] in self.reports:
            rows = self._visible_rows
            errors = sum(f.severity == "Error" for f in rows)
            warnings = sum(f.severity == "Warning" for f in rows)
            score = next((f.message for f in rows if f.file == "Score"), "")
            self.verdict.setText(f"{errors} errors · {warnings} warnings · {len(rows)} findings. {score}")
            self.stack.setCurrentWidget(self.results)
        elif self.project:
            self.verdict.setText("Choose Compare… to inspect module differences." if index == 5 else "Run checks to begin.")
            self.stack.setCurrentIndex(0)
        self._filter(self.filter.text())

    def _filter(self, text: str) -> None:
        needle = text.casefold()
        self.results.blockSignals(True)
        filtered = [(i, f) for i, f in enumerate(self._visible_rows)
                    if needle in f"{f.severity} {f.file} {f.message} {f.fix}".casefold()]
        ui.fill_table(self.results, [(f.severity, f.file, f.message) for _, f in filtered])
        for row, (i, _) in enumerate(filtered):
            self.results.item(row, 0).setData(QtCore.Qt.ItemDataRole.UserRole, i)
        self.results.blockSignals(False)
        if not self._busy and self.stack.currentIndex() in (1, 2):
            self.stack.setCurrentWidget(self.results if filtered else self.no_findings)
        self._inspect()

    def _inspect(self) -> None:
        item = self.results.item(self.results.currentRow(), 0)
        index = item.data(QtCore.Qt.ItemDataRole.UserRole) if item else None
        finding = self._visible_rows[index] if index is not None and index < len(self._visible_rows) else None
        self.detail_title.setText(finding.severity if finding else "Select a finding")
        self.detail_file.setText(finding.file if finding else "")
        self.detail_text.setText(finding.message if finding else "")
        self.detail_fix.setText(finding.fix if finding else "")

    def _compare(self) -> None:
        if self._busy:
            return
        files = "KOTOR archives (*.mod *.rim *.erf)"
        first, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose baseline archive", "", files)
        if not first:
            return
        use_folder = self.project and QtWidgets.QMessageBox.question(
            self, "Compare with project", "Compare this archive with the current mod folder?"
        ) == QtWidgets.QMessageBox.StandardButton.Yes
        second = str(self.project.folder) if use_folder else QtWidgets.QFileDialog.getOpenFileName(
            self, "Choose modified archive", "", files)[0]
        if second:
            self.checks.setCurrentRow(5)
            generation = self._generation
            self._compare_generation += 1
            comparison = self._compare_generation
            def done(rows):
                if generation == self._generation and comparison == self._compare_generation:
                    self.reports["Compare modules"] = rows
                    self._show_report(self.checks.currentRow())
            self.ctx.run_task("Compare modules", lambda: module_audit.compare_modules(Path(first), Path(second)), done)

    def _game_dirs(self) -> tuple[Path, ...]:
        return tuple(path for path in self.ctx.game_dirs().values() if path)

    def _write_task(self, title, fn, refresh=False) -> None:
        self._busy = True
        self._writing = True
        self._set_actions()
        generation = self._generation
        def finish(message, level):
            if generation == self._generation:
                self._busy = False
                self._writing = False
                self._set_actions()
                if refresh and level == "success":
                    self._refresh()
            self.ctx.toast(str(message), level)
        self.ctx.run_task(title, fn, lambda result: finish(result or title, "success"),
                          lambda error: finish(error, "error"))

    def _new_path(self, title: str, name: str, filter_: str = "") -> Path | None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, title, name, filter_)
        return Path(path) if path else None

    def _backup(self) -> None:
        if self.project and (path := self._new_path("Backup project", self.project.folder.name + ".zip", "ZIP (*.zip)")):
            project, games = self.project, self._game_dirs()
            self._write_task("Backup project", lambda: release_tools.backup_project(project.folder, path, games))

    def _readme(self) -> None:
        if self.project and (path := self._new_path("Save readme", "README.txt", "Text (*.txt)")):
            project, games = self.project, self._game_dirs()
            self._write_task("Generate readme", lambda: release_tools.write_readme(project, path, games))

    def _compress(self) -> None:
        if self.project and (path := self._new_path("Name a new texture output folder", "compressed_textures")):
            project, games = self.project, self._game_dirs()
            self._write_task("Compress textures", lambda: release_tools.compress_textures(project.folder, path, games))

    def _checkpoints(self) -> None:
        if not self.project:
            return
        store = CheckpointStore(self._checkpoint_dir, self.project.folder)
        generation = self._generation
        def show(history):
            if generation != self._generation:
                return
            dialog = QtWidgets.QDialog(self)
            dialog.setWindowTitle("Project checkpoints")
            layout = QtWidgets.QVBoxLayout(dialog)
            listing = QtWidgets.QListWidget()
            for cp in history:
                listing.addItem(f"{cp.created[:19]}  {cp.label}  ({len(cp.files)} files)")
            layout.addWidget(listing)
            def act(action):
                row = listing.currentRow()
                if action != "create" and row < 0:
                    return
                games = self._game_dirs()
                if action == "create":
                    name, ok = QtWidgets.QInputDialog.getText(dialog, "Checkpoint", "Label")
                    if not ok:
                        return
                    fn = lambda: store.create(name or "Checkpoint").id
                else:
                    cp = history[row]
                    if QtWidgets.QMessageBox.question(dialog, action.capitalize(), 
                         "Restore this checkpoint? Current files will be backed up first." if action == "restore"
                         else "Delete this checkpoint record?") != QtWidgets.QMessageBox.StandardButton.Yes:
                        return
                    fn = (lambda: store.restore(cp.id, games).id) if action == "restore" else (lambda: store.delete(cp.id))
                dialog.accept()
                self._write_task(action.capitalize() + " checkpoint", fn, refresh=True)
            layout.addWidget(ui.button_row([ui.button("Create…", lambda: act("create"), primary=True),
                ui.button("Restore…", lambda: act("restore")), ui.button("Delete…", lambda: act("delete"))]))
            dialog.exec()
        self.ctx.run_task("Load checkpoints", store.list, show)

    def _build(self) -> None:
        if not self.project:
            return
        project, manager, games = self.project, self.ctx.resource_manager(), self._game_dirs()
        generation = self._generation
        self._busy = True
        self._set_actions()
        def preview(plan):
            if generation != self._generation:
                return
            self._busy = False
            self._set_actions()
            dialog = QtWidgets.QDialog(self)
            dialog.setWindowTitle("Preview changes.ini")
            layout = QtWidgets.QVBoxLayout(dialog)
            layout.addWidget(ui.label("Review the exact patch instructions. No executable is bundled.", wrap=True))
            if plan.notes:
                layout.addWidget(ui.label("\n".join(plan.notes), "muted", wrap=True))
            content = QtWidgets.QPlainTextEdit(plan.changes_ini)
            content.setReadOnly(True)
            layout.addWidget(content, 1)
            layout.addWidget(ui.button("Save package…", dialog.accept, primary=True))
            dialog.resize(760, 560)
            if dialog.exec() and (path := self._new_path("Name a new package folder", project.folder.name + "_release")):
                self._write_task("Build patch package", lambda: tslpatcher_package.write_package(plan, path, games))
        def failed(message):
            if generation == self._generation:
                self._busy = False
                self._set_actions()
                self.ctx.toast(message, "error")
        self.ctx.run_task("Prepare patch preview", lambda: tslpatcher_package.prepare_package(project, manager), preview, failed)

    def _laa(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Select KOTOR executable", "", "Executable (*.exe)")
        if not path:
            return
        def confirm(info):
            if info.large_address_aware:
                self.ctx.toast("This executable is already Large Address Aware.")
            elif QtWidgets.QMessageBox.question(self, "Enable Large Address Aware",
                f"Enable Large Address Aware on {info.path}? A complete verified backup will be created first."
            ) == QtWidgets.QMessageBox.StandardButton.Yes:
                self._write_task("Enable Large Address Aware", lambda: laa_patch.enable_laa(info))
        self.ctx.run_task("Inspect executable", lambda: laa_patch.inspect_executable(Path(path)), confirm)
