"""Quests workspace: journal editing, evidence graph and isolated script preview."""

from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore, QtWidgets

from src.core.modkit import quest_graph as qg, quest_sim as qs
from src.core.scripting.data_authoring import JournalEntryRecord, JournalQuestRecord, LocalizedText
from src.gui.modkit import ui
from src.gui.modkit.graph_canvas import EdgeSpec, GraphCanvas, NodeSpec


class QuestsPage(QtWidgets.QWidget):
    _progress = QtCore.Signal(int, str)

    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.journal = None
        self.index = None
        self.quest_row = self.stage_row = -1
        self._generation = self._scan_id = self._sim_id = 0
        self._loading = self._scanning = False
        self._source_game = "K2"
        self._undo, self._redo = [], []
        self._saved = None
        self.sim = None
        self._sim_pending = None

        body, head = ui.page_layout(self, "Quests")
        self.status = ui.label("Open a journal or select a game.", "muted", wrap=True)
        head.addWidget(self.status, 1)
        head.addWidget(ui.button("Open…", self._open_file, tip="Open a loose mod journal (.jrl)."))
        self.save_button = ui.button("Save a copy…", self._save, primary=True,
                                     tip="Write a loose journal outside the game installation.")
        head.addWidget(self.save_button)

        self.game = QtWidgets.QComboBox()
        self.game.setObjectName("QuestGame")
        self.game.addItems(["K1", "K2"])
        self.game.setCurrentText("K2")
        self.game.currentTextChanged.connect(self._game_changed)
        self.list = QtWidgets.QListWidget()
        self.list.setObjectName("QuestList")
        self.list.setUniformItemSizes(True)
        self.list.currentItemChanged.connect(self._choose)
        self.search = ui.search("Search title or tag", self._filter)
        self.add_quest = ui.button("Add quest", self._add_quest, primary=True)
        left = ui.panel(self.game, self.search, self.add_quest, self.list, title="Journal quests")

        self.graph = GraphCanvas()
        self.graph.setObjectName("QuestGraph")
        self.graph.set_legend("Dashed: journal order · Solid: evidence path · F: fit")
        self.graph.nodeSelected.connect(self._select_stage)
        self.graph.nodeActivated.connect(lambda _id: self.stage_text.setFocus())
        self.add_stage = ui.button("Add stage", self._add_stage, primary=True)
        self.remove_stage = ui.button("Remove", self._remove_stage, tip="Remove the selected journal stage.")
        self.up = ui.button("Move up", lambda: self._move_stage(-1), tip="Move in journal order; retain stage ID.")
        self.down = ui.button("Move down", lambda: self._move_stage(1), tip="Move in journal order; retain stage ID.")
        self.undo_button = ui.button("Undo", lambda: self._history(self._undo, self._redo))
        self.redo_button = ui.button("Redo", lambda: self._history(self._redo, self._undo))
        self.scan_button = ui.button("Index evidence", self._scan, tip="Scan game and nearby mod DLG/NCS files in the background.")
        self.graph_note = ui.label("Select a quest to see its stages.", "muted", wrap=True)
        graph_pane = ui.panel(
            ui.button_row([self.add_stage, self.remove_stage, self.up, self.down]),
            ui.button_row([self.undo_button, self.redo_button, self.scan_button,
                           ui.button("Fit", self.graph.fit), ui.button("Re-layout", self.graph.auto_layout)]),
            self.graph_note, self.graph, title="Quest graph")
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(graph_pane, "Graph")
        self.tabs.addTab(self._simulation_panel(), "Simulate")
        self.tabs.currentChanged.connect(lambda i: self._load_sim() if i == 1 else None)

        self.inspector = ui.Card("Quest inspector")
        self.title = QtWidgets.QLineEdit()
        self.title.setObjectName("QuestTitle")
        self.title.setToolTip("Resolved title. Applying an edit embeds it in the journal copy.")
        self.tag = QtWidgets.QLineEdit()
        self.tag.setObjectName("QuestTag")
        self.tag.setToolTip("Quest identifier used by dialogue and scripts. Editing it does not rewrite those resources.")
        self.priority = QtWidgets.QSpinBox()
        self.priority.setRange(0, 4)
        self.priority.setToolTip("Journal priority (0–4).")
        form = QtWidgets.QFormLayout()
        form.addRow("Title", self.title)
        form.addRow("Tag", self.tag)
        form.addRow("Priority", self.priority)
        self.inspector.body.addLayout(form)
        self.stage_label = ui.label("No stage selected", "heading")
        self.stage_text = QtWidgets.QPlainTextEdit()
        self.stage_text.setObjectName("QuestStageText")
        self.stage_text.setPlaceholderText("Select a stage in the graph.")
        self.stage_text.setToolTip("Edit the resolved journal text. Apply edits to embed it in the journal copy.")
        self.stage_text.setMinimumHeight(95)
        self.end = QtWidgets.QCheckBox("Completes the quest")
        self.end.setToolTip("Mark this stage as a journal completion.")
        self.apply_button = ui.button("Apply edits", self._apply, primary=True,
                                      tip="Apply title, tag, priority, text and completion edits.")
        self.scaffold_button = ui.button("Create scripts for this quest…", self._scaffold,
                                         tip="Generate one NSS scaffold per stage into a new folder.")
        self.evidence_list = QtWidgets.QListWidget()
        self.evidence_list.setObjectName("QuestEvidence")
        self.evidence_list.setWordWrap(True)
        self.evidence_note = ui.label("Index evidence to find references to this tag.", "muted", wrap=True)
        for widget in (self.stage_label, self.stage_text, self.end, self.apply_button, self.scaffold_button,
                       ui.label("EVIDENCE · ALL REFERENCES", "eyebrow"), self.evidence_note):
            self.inspector.body.addWidget(widget)
        self.inspector.body.addWidget(self.evidence_list, 1)
        body.addWidget(ui.splitter(left, self.tabs, self.inspector, sizes=(300, 820, 440)), 1)
        self._progress.connect(self._show_progress)
        self._buttons()

    def _simulation_panel(self):
        self.sim_stage = QtWidgets.QComboBox()
        self.sim_stage.setObjectName("QuestSimulationStage")
        self.sim_stage.setToolTip("Set the preview stage without modifying the journal.")
        self.sim_stage.currentIndexChanged.connect(self._set_sim_stage)
        self.global_name = QtWidgets.QLineEdit()
        self.global_name.setPlaceholderText("Global name")
        self.global_value = QtWidgets.QLineEdit()
        self.global_value.setPlaceholderText("Value (number, true/false, text)")
        self.sim_events = QtWidgets.QListWidget()
        self.sim_events.setObjectName("QuestSimulationEvents")
        self.sim_events.setWordWrap(True)
        self.sim_summary = ui.label("Index evidence, then choose a preview stage.", "muted", wrap=True)
        self.sim_globals = ui.label("Globals: none", "mono", wrap=True)
        self.set_global_button = ui.button("Set global", self._set_global)
        self.reset_sim_button = ui.button("Reset", self._reset_sim)
        self.step_button = ui.button("Step selected event", self._step, primary=True,
                                     tip="Apply the selected event's confirmed changes to the preview.")
        self.step_button.setEnabled(False)
        return ui.panel(
            ui.label("Preview stage", "heading"), self.sim_stage,
            ui.label("Override a global", "eyebrow"), self.global_name, self.global_value,
            ui.button_row([self.set_global_button, self.reset_sim_button]),
            self.sim_globals, self.sim_summary,
            self.step_button,
            ui.label("REACHABLE LINES AND SCRIPTS", "eyebrow"), self.sim_events,
            title="Quest simulation")

    @property
    def quest(self):
        quests = self.journal.document.quests if self.journal else ()
        return quests[self.quest_row] if 0 <= self.quest_row < len(quests) else None

    @property
    def stage(self):
        quest = self.quest
        return quest.entries[self.stage_row] if quest and 0 <= self.stage_row < len(quest.entries) else None

    def on_shown(self):
        if not self.journal and not self._loading:
            self._load()

    def _game_changed(self, _game):
        if self._may_replace():
            self._load()
        else:
            with QtCore.QSignalBlocker(self.game):
                self.game.setCurrentText(self._source_game)

    def _may_replace(self):
        if not self._apply(refresh=False):
            return False
        if self.journal and self.journal.document.snapshot() != self._saved:
            return QtWidgets.QMessageBox.question(
                self, "Discard journal edits?", "Open another journal without saving these edits?"
            ) == QtWidgets.QMessageBox.StandardButton.Yes
        return True

    def _open_file(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open journal", "", "Journal (*.jrl)")
        if path and self._may_replace():
            self._load(Path(path))

    def _load(self, path=None):
        game, manager = self.game.currentText(), self.ctx.resource_manager()
        self._source_game = game
        self._generation += 1
        generation = self._generation
        self._scan_id += 1
        self._sim_id += 1
        self._loading, self._scanning = True, False
        self.journal = self.index = self.sim = None
        self.quest_row = self.stage_row = -1
        self._undo.clear()
        self._redo.clear()
        self._refresh()
        if path is None and manager is None:
            self._loading = False
            self.status.setText(f"No {game} game configured. Open a loose .jrl or configure a game folder.")
            return
        self.status.setText("Loading journal…")

        def done(journal):
            if generation != self._generation:
                return
            self._loading = False
            self._accept_journal(journal)

        def failed(message):
            if generation == self._generation:
                self._loading = False
                self.status.setText(f"No journal loaded. Set the {game} folder or open a .jrl.")
                self.ctx.toast(message, "error")
                self._buttons()

        self.ctx.run_task("Load journal", lambda: qg.load_journal(manager, game, path), done, failed)

    def _accept_journal(self, journal):
        self.journal = journal
        self._saved = journal.document.snapshot()
        self.quest_row = 0 if journal.document.quests else -1
        self.stage_row = 0 if self.quest and self.quest.entries else -1
        self._refresh(fit=True)

    def _filter(self, text):
        for row in range(self.list.count()):
            item = self.list.item(row)
            item.setHidden(text.casefold() not in item.text().casefold())

    def _fill_list(self):
        with QtCore.QSignalBlocker(self.list):
            self.list.clear()
            for quest in self.journal.document.quests if self.journal else ():
                title = self.journal.resolve(quest.name) or quest.tag
                self.list.addItem(f"{title}\n{quest.tag}  ·  {len(quest.entries)} stages")
            self.list.setCurrentRow(self.quest_row)
            self._filter(self.search.text())

    def _choose(self, current, _previous):
        row = self.list.row(current) if current else -1
        if row == self.quest_row:
            return
        if not self._apply(refresh=False):
            with QtCore.QSignalBlocker(self.list):
                self.list.setCurrentRow(self.quest_row)
            return
        self.quest_row = row
        self.stage_row = 0 if self.quest and self.quest.entries else -1
        self._refresh(fit=True)

    def _select_stage(self, node_id):
        row = int(node_id) if node_id.isdigit() else -1
        if row == self.stage_row:
            return
        snapshot = self.journal.document.snapshot() if self.journal else None
        if not self._apply(refresh=False):
            with QtCore.QSignalBlocker(self.graph):
                self.graph.select(str(self.stage_row))
            return
        self.stage_row = row
        if self.journal and self.journal.document.snapshot() != snapshot:
            self._refresh()
        else:
            self._inspect()
            self._buttons()

    def _refresh(self, fit=False, preserve_draft=False):
        self._fill_list()
        quest = self.quest
        nodes, edges = [], []
        if quest:
            by_id = {}
            references = self.index.for_quest(quest.tag) if self.index else ()
            for row, stage in enumerate(quest.entries):
                by_id.setdefault(stage.entry_id, str(row))
                count = sum(e.stage == stage.entry_id for e in references)
                text = self.journal.resolve(stage.text)
                nodes.append(NodeSpec(str(row), f"Stage {stage.entry_id}",
                                      "end" if stage.end else "stage", (text or "(Empty text)",),
                                      badge="Complete" if stage.end else "", footer=f"{count} references",
                                      x=0, y=row * 190))
                if row:
                    edges.append(EdgeSpec(str(row - 1), str(row), "next", dashed=True))
            for edge in self.index.transitions(quest.tag) if self.index else ():
                if edge.src in by_id and edge.dst in by_id:
                    edges.append(EdgeSpec(by_id[edge.src], by_id[edge.dst], "script", edge.label))
        with QtCore.QSignalBlocker(self.graph):
            self.graph.set_graph(nodes, edges)
            self.graph.select(str(self.stage_row))
            if fit:
                self.graph.fit()
            if self.graph.transform().m11() < .75 and self.stage_row >= 0:
                self.graph.set_zoom(85)
                self.graph.focus(str(self.stage_row))
        self.graph_note.setText(
            f"{len(nodes)} stages · {sum(not edge.dashed for edge in edges)} evidence paths"
            if quest else "Select a quest or open a journal.")
        self._inspect(populate=not preserve_draft)
        self._buttons()
        self._sim_id += 1
        self.sim = None
        if self.tabs.currentIndex() == 1:
            self._load_sim()

    def _inspect(self, populate=True):
        quest, stage = self.quest, self.stage
        if populate:
            self.title.setText(self.journal.resolve(quest.name) if quest else "")
            self.tag.setText(quest.tag if quest else "")
            self.priority.setValue(quest.priority if quest else 4)
            stage_title = f"Stage {stage.entry_id}" if stage else "No stage selected"
            if stage and stage.text.stringref >= 0:
                stage_title += f" · StrRef {stage.text.stringref}"
            self.stage_label.setText(stage_title)
            self.stage_text.setPlainText(self.journal.resolve(stage.text) if stage else "")
            self.end.setChecked(bool(stage and stage.end))
        self.evidence_list.clear()
        refs = self.index.for_quest(quest.tag) if self.index and quest else ()
        for event in refs:
            mark = f"Stage {event.stage}" if event.stage is not None else "Stage unknown"
            text = f"{mark} · {event.kind} · {event.module or 'Global'}\n{event.file} {event.node}\n{event.detail}"
            item = QtWidgets.QListWidgetItem(text)
            item.setToolTip(f"{event.location}\n{event.detail}")
            self.evidence_list.addItem(item)
        if self.index and quest and quest.tag.casefold() in self.index.tags:
            self.evidence_note.setText(f"{len(refs)} references found.")
        else:
            self.evidence_note.setText("Index evidence to find references to this tag.")

    def _buttons(self):
        quest, stage = self.quest, self.stage
        for widget in (self.title, self.tag, self.priority, self.apply_button, self.add_stage, self.scaffold_button):
            widget.setEnabled(quest is not None)
        for widget in (self.stage_text, self.end, self.remove_stage):
            widget.setEnabled(stage is not None)
        self.up.setEnabled(bool(stage and self.stage_row > 0))
        self.down.setEnabled(bool(stage and self.stage_row < len(quest.entries) - 1))
        self.add_quest.setEnabled(self.journal is not None)
        self.save_button.setEnabled(self.journal is not None)
        self.scan_button.setEnabled(self.journal is not None and not self._scanning)
        self.undo_button.setEnabled(bool(self._undo))
        self.redo_button.setEnabled(bool(self._redo))
        if self.journal and not self._scanning:
            dirty = self.journal.document.snapshot() != self._saved
            self.status.setText(f"{self.journal.source} · {len(self.journal.document.quests)} quests" + (" · Edited" if dirty else ""))

    def _remember(self):
        self._undo.append(self.journal.document.snapshot())
        self._redo.clear()

    def _apply(self, refresh=True):
        quest, stage = self.quest, self.stage
        if not quest:
            return True
        tag, title = self.tag.text().strip(), self.title.text()
        if not tag or any(q.tag.casefold() == tag.casefold()
                          for i, q in enumerate(self.journal.document.quests) if i != self.quest_row):
            self.ctx.toast("Use a nonempty, unique quest tag.", "error")
            return False
        qchanges = {}
        if tag != quest.tag:
            qchanges["tag"] = tag
        if title != self.journal.resolve(quest.name):
            qchanges["name"] = qg.edited_text(quest.name, title)
        if self.priority.value() != quest.priority:
            qchanges["priority"] = self.priority.value()
        schanges = {}
        if stage:
            if self.stage_text.toPlainText() != self.journal.resolve(stage.text):
                schanges["text"] = qg.edited_text(stage.text, self.stage_text.toPlainText())
            if self.end.isChecked() != stage.end:
                schanges["end"] = self.end.isChecked()
        if qchanges or schanges:
            self._remember()
            self.journal.document.update_quest(self.quest_row, **qchanges)
            if schanges:
                self.journal.document.update_entry(self.quest_row, self.stage_row, **schanges)
            if refresh:
                self._refresh()
            else:
                self._buttons()
        return True

    def _add_quest(self):
        if not self._apply(refresh=False):
            return
        tag, ok = QtWidgets.QInputDialog.getText(self, "Add quest", "Unique journal tag")
        if not ok:
            return
        tag = tag.strip()
        if not tag or any(q.tag.casefold() == tag.casefold() for q in self.journal.document.quests):
            self.ctx.toast("Use a nonempty, unique quest tag.", "error")
            return
        self._remember()
        self.quest_row = self.journal.document.add_quest(JournalQuestRecord(tag, LocalizedText.from_english(tag)))
        self.stage_row = -1
        self.search.clear()
        self._refresh()

    def _add_stage(self):
        if not self.quest or not self._apply(refresh=False):
            return
        used = {stage.entry_id for stage in self.quest.entries}
        number, ok = QtWidgets.QInputDialog.getInt(self, "Add stage", "Stage ID", min(max(used, default=0) + 10, 2147483647), 0)
        if not ok:
            return
        if number in used:
            self.ctx.toast("Stage IDs must be unique within a quest.", "error")
            return
        self._remember()
        self.stage_row = self.journal.document.add_entry(self.quest_row, JournalEntryRecord(number))
        self._refresh(fit=True)

    def _remove_stage(self):
        if not self.stage or not self._apply(refresh=False):
            return
        if QtWidgets.QMessageBox.question(self, "Remove stage?", "Remove this stage from the copy? You can undo.") != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        self._remember()
        self.journal.document.remove_entry(self.quest_row, self.stage_row)
        self.stage_row = min(self.stage_row, len(self.quest.entries) - 1)
        self._refresh(fit=True)

    def _move_stage(self, delta):
        if self.stage and self._apply(refresh=False):
            target = self.stage_row + delta
            if 0 <= target < len(self.quest.entries):
                self._remember()
                qg.move_stage(self.journal.document, self.quest_row, self.stage_row, target)
                self.stage_row = target
                self._refresh(fit=True)

    def _history(self, source, destination):
        if not self._apply(refresh=False) or not source:
            return
        destination.append(self.journal.document.snapshot())
        self.journal.document.restore(source.pop())
        self.quest_row = min(self.quest_row, len(self.journal.document.quests) - 1)
        self.stage_row = min(self.stage_row, len(self.quest.entries) - 1) if self.quest else -1
        self._refresh(fit=True)

    def _show_progress(self, scan_id, text):
        if scan_id == self._scan_id and self._scanning:
            self.status.setText(text)

    def _scan(self):
        if not self.journal or not self._apply():
            return
        self._scan_id += 1
        token = self._scan_id
        self._scanning = True
        self._buttons()
        manager, game = self.ctx.resource_manager(), self._source_game
        tags = tuple(q.tag for q in self.journal.document.quests)
        cache = self.ctx.saved_dir("QuestIndex")
        extra = self.journal.path.parent if self.journal.path else None

        def done(index):
            if token != self._scan_id:
                return
            self._scanning = False
            self.index = index
            self._refresh(preserve_draft=True)
            self.ctx.toast(f"Indexed {index.scanned} resources; {index.failures} unreadable.", "success")

        def failed(message):
            if token == self._scan_id:
                self._scanning = False
                self._buttons()
                self.ctx.toast(message, "error")

        self.ctx.run_task("Index quest evidence", lambda: qg.scan_index(
            manager, game, tags, cache, extra=extra, progress=lambda text: self._progress.emit(token, text),
            cancelled=lambda: token != self._scan_id), done, failed)

    def _load_sim(self):
        if not self.quest:
            self.sim_events.clear()
            self.sim_summary.setText("Select a quest first.")
            return
        if self.sim and self.sim.quest == self.quest and self.sim.index is self.index:
            self._update_sim()
            return
        self._sim_id += 1
        token, quest, index = self._sim_id, self.quest, self.index
        self.sim = None
        self.sim_events.clear()
        self.sim_summary.setText("Preparing preview…" if index else "Index evidence to preview scripts and dialogue.")
        manager, game = self.ctx.resource_manager(), self._source_game

        def done(sim):
            if token != self._sim_id:
                return
            self.sim = sim
            with QtCore.QSignalBlocker(self.sim_stage):
                self.sim_stage.clear()
                self.sim_stage.addItem("Not started (0)", 0)
                for stage in quest.entries:
                    if stage.entry_id == 0:
                        self.sim_stage.setItemText(0, "Stage 0")
                    else:
                        self.sim_stage.addItem(f"Stage {stage.entry_id}", stage.entry_id)
            self._update_sim()

        def failed(message):
            if token == self._sim_id:
                self.sim_summary.setText("Unable to prepare the selected quest preview.")
                self.ctx.toast(message, "error")

        self.ctx.run_task("Prepare quest preview", lambda: qs.prepare_simulator(manager, game, quest, index), done, failed)

    def _set_sim_stage(self):
        if self.sim and self.sim_stage.currentData() is not None:
            self.sim.set_stage(self.sim_stage.currentData())
            self._update_sim()

    def _set_global(self):
        if self.sim:
            try:
                self.sim.set_global(self.global_name.text(), self.global_value.text())
                self._update_sim()
            except ValueError as exc:
                self.ctx.toast(str(exc), "error")

    def _reset_sim(self):
        if self.sim:
            self.sim.reset()
            self._update_sim()

    def _step(self):
        if self.sim and (item := self.sim_events.currentItem()):
            event = item.data(QtCore.Qt.ItemDataRole.UserRole)
            try:
                self.sim.step(event)
                self._update_sim()
            except ValueError as exc:
                self.ctx.toast(str(exc), "warning")

    def _update_sim(self):
        sim = self.sim
        if self._sim_pending is sim:
            return
        with QtCore.QSignalBlocker(self.sim_stage):
            self.sim_stage.setCurrentIndex(self.sim_stage.findData(sim.stage))
        self.sim_globals.setText("Globals: " + (", ".join(f"{k}={v}" for k, v in sim.globals.items()) or "none"))
        self.sim_events.clear()
        controls = (self.sim_stage, self.set_global_button, self.reset_sim_button, self.step_button)
        for control in controls:
            control.setEnabled(False)
        self.sim_summary.setText("Evaluating preview…")
        self._sim_pending = sim

        def done(events, summary, error=""):
            if self._sim_pending is sim:
                self._sim_pending = None
            if self.sim is not sim:
                return
            self.sim_summary.setText(summary)
            self.sim_stage.setEnabled(True)
            self.set_global_button.setEnabled(True)
            self.reset_sim_button.setEnabled(True)
            self.step_button.setEnabled(any(event.can_step for event in events))
            if error:
                self.ctx.toast(error, "error")
            for event in events:
                item = QtWidgets.QListWidgetItem(f"{event.status} · {event.label}\n{event.detail}")
                item.setData(QtCore.Qt.ItemDataRole.UserRole, event)
                self.sim_events.addItem(item)

        self.ctx.run_task("Evaluate quest actions", lambda: (sim.events(), sim.summary()),
                          lambda result: done(*result),
                          lambda message: done((), "Could not evaluate the preview.", message))

    def _save(self):
        if not self.journal or not self._apply():
            return
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Save journal copy outside the game")
        if not folder:
            return
        target = Path(folder) / (self.journal.path.name if self.journal.path else "global.jrl")
        try:
            qg.check_export_target(target, self.ctx.game_dirs().values())
        except ValueError as exc:
            self.ctx.toast(str(exc), "error")
            return
        if target.exists() and QtWidgets.QMessageBox.question(
            self, "Replace journal copy?", f"Replace {target.name} in this folder?"
        ) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        journal, snapshot = self.journal, self.journal.document.snapshot()

        def done(_result):
            if journal is self.journal:
                self._saved = snapshot
                self._buttons()
            self.ctx.toast(f"Saved {target.name}.", "success")

        self.ctx.run_task("Save journal copy", lambda: qg.save_copy(journal.document, snapshot, target), done)

    def _scaffold(self):
        if not self.quest or not self._apply():
            return
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Create NSS scaffolds in a folder")
        if not folder:
            return
        quest, texts = self.quest, tuple(self.journal.resolve(s.text) for s in self.quest.entries)
        title, game = self.journal.resolve(quest.name) or quest.tag, self._source_game
        try:
            qg.check_export_target(Path(folder), self.ctx.game_dirs().values())
        except ValueError as exc:
            self.ctx.toast(str(exc), "error")
            return
        self.ctx.run_task("Create quest scripts", lambda: qg.create_scripts(quest, title, texts, game, Path(folder)),
                          lambda paths: self.ctx.toast(f"Created {len(paths)} NSS scaffolds.", "success"))
