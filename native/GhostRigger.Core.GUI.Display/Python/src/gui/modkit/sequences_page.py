"""Sequences workspace: play a conversation as a timeline, walk its graph, check it and edit its shots."""

from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore, QtWidgets
from pykotor.resource.type import ResourceType

from src.core.modkit import save_game as sg
from src.core.modkit.dialogue_audit import DialogueLibrary, DialogueSource, audit_dialogue
from src.core.modkit.dialogue_sim import Conditions, Dialogue, build_route, decompile_conditions
from src.core.modkit.wave_audio import normalize_audio
from src.gui.modkit import ui
from src.gui.modkit.audio_player import AudioPlayer
from src.gui.modkit.graph_canvas import EdgeSpec, GraphCanvas, NodeSpec
from src.gui.modkit.timeline_view import Shot, TimelineView

_FIELDS = (
    ("Text", "Text"), ("Speaker", "Speaker tag"), ("Listener", "Listener tag"), ("VO_ResRef", "Voice file"),
    ("Sound", "Sound file"), ("Delay", "Length override (ms)"), ("CameraAngle", "Camera angle"),
    ("CameraID", "Camera ID"), ("CameraAnimation", "Camera animation"), ("CamFieldOfView", "Field of view"),
    ("CamVidEffect", "Screen effect"), ("FadeType", "Fade type"), ("FadeDelay", "Fade delay"),
    ("FadeLength", "Fade length"), ("Script", "Script"), ("Script2", "Second script"), ("Quest", "Quest tag"),
    ("QuestEntry", "Quest state"), ("PlotIndex", "Plot index"), ("PlotXPPercentage", "Plot XP share"),
    ("WaitFlags", "Wait flags"), ("NodeUnskippable", "Cannot be skipped"),
)
_ANGLES = {0: "Automatic", 1: "Face", 2: "Shoulder", 3: "Wide", 4: "Animated", 5: "Unchanged", 6: "Placed camera"}
_GRAPH_LIMIT = 300


class SequencesPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.libraries: dict[str, tuple[DialogueLibrary, list[DialogueSource]]] = {}
        self.source: DialogueSource | None = None
        self.dialogue: Dialogue | None = None
        self.conditions: Conditions | None = None
        self.choices: dict[str, int] = {}
        self.seconds: dict[str, float] = {}
        self.node = ""
        self.edited = False
        self.fields: list[sg.Field] = []
        body, head = ui.page_layout(self, "Sequences")
        self.state = ui.label("Choose a conversation on the left.", "muted")
        head.addWidget(self.state)
        head.addStretch(1)
        head.addWidget(ui.button("Open file…", self._open_file, tip="Open a loose .dlg"))
        self.save_button = ui.button("Save a copy…", self._save, primary=True, tip="Writes a .dlg to a folder you choose")
        head.addWidget(self.save_button)

        self.game = QtWidgets.QComboBox()
        self.game.addItems(["K1", "K2"])
        self.game.setCurrentIndex(1)
        self.game.currentIndexChanged.connect(lambda _i: self._load_library())
        self.list = QtWidgets.QListWidget()
        self.list.setUniformItemSizes(True)
        self.list.itemSelectionChanged.connect(self._choose)
        left = ui.panel(self.game, ui.search("Search conversations", self._filter), self.list, title="Conversations")

        self.play_button = ui.button("Play", self._toggle_play, primary=True)
        self.clock = ui.label("0.0 s", "mono")
        zoom = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        zoom.setRange(12, 160)
        zoom.setValue(48)
        zoom.setFixedWidth(140)
        zoom.setToolTip("Zoom the timeline")
        bar = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 0)
        for widget in (self.play_button, ui.button("Back to start", lambda: self._seek(0.0)), self.clock):
            row.addWidget(widget)
        row.addStretch(1)
        row.addWidget(ui.label("Zoom", "muted"))
        row.addWidget(zoom)
        self.timeline = TimelineView()
        self.timeline.shotSelected.connect(self._select)
        self.timeline.scrubbed.connect(self._seek)
        zoom.valueChanged.connect(self.timeline.set_scale)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.timeline)
        self.script = QtWidgets.QListWidget()
        self.script.setWordWrap(True)
        self.script.currentRowChanged.connect(self._script_row)
        route = ui.splitter(ui.panel(bar, scroll), ui.panel(self.script, title="What plays"), sizes=(320, 360))
        route.setOrientation(QtCore.Qt.Orientation.Vertical)
        self.canvas = GraphCanvas()
        self.canvas.nodeSelected.connect(self._select)
        self.checks = ui.table(["Line", "Check", "Detail"])
        self.checks.setColumnWidth(1, 200)
        self.checks.itemSelectionChanged.connect(
            lambda: self._select(self.checks.item(self.checks.currentRow(), 0).text())
        )
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(route, "Timeline")
        self.tabs.addTab(self.canvas, "Graph")
        self.tabs.addTab(self.checks, "Checks")
        self.tabs.currentChanged.connect(lambda _i: self._show_tab())

        self.inspector = ui.Card("Shot")
        self.title = ui.label("Nothing selected", "heading")
        self.line = ui.label("", wrap=True)
        self.player = AudioPlayer()
        self.branches = QtWidgets.QListWidget()
        self.branches.setWordWrap(True)
        self.branches.setMaximumHeight(170)
        self.branches.itemClicked.connect(lambda _item: self._pick_branch(self.branches.currentRow()))
        self.table = ui.EditTable(["Field", "Value"], self._edit, lambda text: ctx.toast(text, "warning"))
        self.table.setColumnWidth(0, 150)
        body_ = self.inspector.body
        for widget in (self.title, self.line, self.player, ui.label("NEXT, CLICK TO CHOOSE", "eyebrow"), self.branches):
            body_.addWidget(widget)
        body_.addWidget(ui.label("SETTINGS", "eyebrow"))
        body_.addWidget(self.table, 1)
        body.addWidget(ui.splitter(left, self.tabs, self.inspector, sizes=(280, 900, 400)), 1)

        self._timer = QtCore.QTimer(self, interval=40)
        self._timer.timeout.connect(self._tick)
        self._clock = QtCore.QElapsedTimer()
        self._refresh_buttons()

    # -- library ---------------------------------------------------------------

    def on_shown(self) -> None:
        self._load_library()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._stop()
        super().hideEvent(event)

    def _load_library(self) -> None:
        game = self.game.currentText()
        if game in self.libraries:
            self._fill_list()
            return
        manager = self.ctx.resource_manager()
        if manager is None or not self.ctx.game_dirs().get(game):
            self.list.clear()
            self.state.setText(f"Set the {game} folder in Settings to list its conversations.")
            return

        def load():
            library = DialogueLibrary(manager, game)
            return library, library.catalog()

        def done(result) -> None:
            self.libraries[game] = result
            self._fill_list()

        self.ctx.run_task("List conversations", load, done)

    @property
    def library(self) -> DialogueLibrary:
        return self.libraries[self.game.currentText()][0]

    def _fill_list(self) -> None:
        self.list.clear()
        for source in self.libraries[self.game.currentText()][1]:
            item = QtWidgets.QListWidgetItem(f"{source.name}    {source.module}")
            item.setData(QtCore.Qt.ItemDataRole.UserRole, source)
            self.list.addItem(item)

    def _filter(self, text: str) -> None:
        for row in range(self.list.count()):
            item = self.list.item(row)
            item.setHidden(text.lower() not in item.text().lower())

    def _choose(self) -> None:
        if items := self.list.selectedItems():
            self._open(items[0].data(QtCore.Qt.ItemDataRole.UserRole))

    def _open_file(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open conversation", "", "Dialogue (*.dlg)")
        if not path:
            return
        if self.game.currentText() not in self.libraries:
            self.ctx.toast("Set the game folder in Settings first.", "warning")
            return
        self._open(DialogueSource(Path(path).stem, path=Path(path)))

    def _open(self, source: DialogueSource) -> None:
        library, game = self.library, self.game.currentText()

        def load():
            dialogue = library.dialogue(source)
            scripts = decompile_conditions(dialogue, lambda n: library.resource(source, n, ResourceType.NCS), game)
            seconds = {}
            for key, node in dialogue.nodes.items():
                data = library.resource(source, node.voice or node.sound, ResourceType.WAV)
                clip = normalize_audio(data) if data else None
                if clip and clip.seconds:
                    seconds[key] = clip.seconds
            return dialogue, Conditions(scripts), seconds

        def done(result) -> None:
            self._stop()
            self.source = source
            self.dialogue, self.conditions, self.seconds = result
            self.choices, self.node, self.edited = {}, "", False
            self._rebuild()
            self._show_tab()

        self.ctx.run_task("Open conversation", load, done)

    # -- route -----------------------------------------------------------------

    def _rebuild(self) -> None:
        self.route = build_route(self.dialogue, self.choices, self.conditions)
        shots, at = [], 0.0
        for step in self.route.steps:
            node, struct = step.node, step.node.struct
            override = struct.acquire("Delay", -1)
            spoken = max(1.5, len(node.text) / 16) if node.text else 0.2
            seconds = override / 1000 if 0 < override < 600_000 else self.seconds.get(node.key, spoken)
            if node.key.startswith("R"):
                seconds = min(seconds, 1.5)
            angle = struct.acquire("CameraAngle", 0)
            camera = _ANGLES.get(angle, str(angle)) + (f" {struct.acquire('CameraID', -1)}" if angle == 6 else "")
            animations = [str(a.acquire("Participant", "")) for a in struct.acquire("AnimList", [])]
            tracks = {
                "Camera": camera,
                "Line": f"{node.speaker}: {node.text}" if node.text else "",
                "Voice": node.voice or node.sound,
                "Animation": ", ".join(animations),
                "Script": ", ".join(node.scripts),
                "Fade": {1: "Fade in", 2: "Fade out", 3: "Black"}.get(struct.acquire("FadeType", 0), ""),
            }
            shots.append(Shot(node.key, at, seconds, tracks))
            at += seconds
        self.timeline.set_shots(shots)
        self.script.blockSignals(True)
        self.script.clear()
        for step in self.route.steps:
            self.script.addItem(f"{step.node.speaker}:  {step.node.text or '(no text)'}")
        self.script.addItem(self.route.end)
        self.script.blockSignals(False)
        self.state.setText(
            f"{self.source.name}  {len(self.dialogue.nodes)} lines, this route {at:.0f} s" + ("  Edited" if self.edited else "")
        )
        if self.node not in self.dialogue.nodes:
            self.node = shots[0].key if shots else ""
        self._show_node()
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        ready = self.dialogue is not None
        for widget in (self.play_button, self.save_button, self.tabs, self.inspector):
            widget.setEnabled(ready)

    def _script_row(self, row: int) -> None:
        if 0 <= row < len(self.route.steps):
            self._select(self.route.steps[row].node.key)

    def _select(self, key: str) -> None:
        if self.dialogue is not None and key in self.dialogue.nodes and key != self.node:
            self.node = key
            self._show_node()

    def _show_node(self) -> None:
        node = self.dialogue.nodes.get(self.node) if self.dialogue else None
        self.timeline.selected = self.node
        self.timeline.update()
        self.canvas.select(self.node)
        self.branches.clear()
        if node is None:
            return
        self.title.setText(f"{node.speaker}  {node.key}")
        self.line.setText(node.text or "(no text)")
        self.player.load(self.library.resource(self.source, node.voice or node.sound, ResourceType.WAV))
        step = next((s for s in self.route.steps if s.node.key == node.key), None)
        options = step.branches if step else ()
        for index, branch in enumerate(options):
            target = self.dialogue.nodes[branch.target]
            mark = "> " if index == step.selected else "   "
            gate = {None: "  [depends on a script]", False: "  [blocked here]"}.get(branch.available, "")
            self.branches.addItem(f"{mark}{target.text or '(continue)'}{gate}")
        if step is None:
            self.branches.addItem("This line is not on the current route.")
        known = {name for name, _ in _FIELDS}
        struct = node.struct
        pairs = [(k, t) for k, t in _FIELDS if struct.exists(k)] + [(k, k) for k, _, _ in struct if k not in known]
        self.fields = [f for k, t in pairs if (f := sg.Field((), struct, k, t)).editable]
        shown = [node.text if f.key == "Text" else sg.localized(f.value) for f in self.fields]
        self.table.load([(f.title, value) for f, value in zip(self.fields, shown)])

    def _pick_branch(self, index: int) -> None:
        step = next((s for s in self.route.steps if s.node.key == self.node), None)
        if step is not None and 0 <= index < len(step.branches):
            self.choices[self.node] = index
            self._rebuild()

    # -- playing ---------------------------------------------------------------

    def _toggle_play(self) -> None:
        if self._timer.isActive():
            self._stop()
            return
        if self.timeline.time >= self.timeline.length:
            self.timeline.set_time(0.0)
        self._started_at = self.timeline.time
        self._playing = ""
        self._clock.start()
        self._timer.start()
        self.play_button.setText("Pause")

    def _stop(self) -> None:
        self._timer.stop()
        self.player.stop()
        self.play_button.setText("Play")

    def _seek(self, seconds: float) -> None:
        self._stop()
        self.timeline.set_time(seconds)
        self.clock.setText(f"{seconds:.1f} s")

    def _tick(self) -> None:
        seconds = self._started_at + self._clock.elapsed() / 1000
        self.timeline.set_time(min(seconds, self.timeline.length))
        self.clock.setText(f"{self.timeline.time:.1f} s")
        shot = self.timeline.shot_at(seconds)
        if shot is None:
            self._stop()
        elif shot.key != self._playing:
            self._playing = shot.key
            self.node = shot.key
            self._show_node()
            self.player.play()

    # -- graph and checks --------------------------------------------------------

    def _show_tab(self) -> None:
        if self.dialogue is None:
            return
        if self.tabs.currentIndex() == 1:
            self._draw_graph()
        elif self.tabs.currentIndex() == 2:
            self._run_checks()

    def _draw_graph(self) -> None:
        starts = [link.target for link in self.dialogue.starters]
        order, todo = [], list(starts)
        while todo and len(order) < _GRAPH_LIMIT:
            key = todo.pop(0)
            if key in self.dialogue.nodes and key not in order:
                order.append(key)
                todo.extend(link.target for link in self.dialogue.nodes[key].links)
        shown = set(order)
        nodes, edges = [], []
        for key in order:
            node = self.dialogue.nodes[key]
            kind = "start" if key in starts else "line" if key.startswith("E") else "choice"
            nodes.append(NodeSpec(key, node.speaker, kind, [node.text or "(no text)"], badge=key,
                                  footer=", ".join(node.scripts), tags=[node.voice] if node.voice else []))
            for link in node.links:
                if link.target in shown:
                    gate = link.conditions[0].script if link.conditions else ""
                    edges.append(EdgeSpec(key, link.target, "condition" if gate else "next", gate, bool(gate)))
        self.canvas.set_graph(nodes, edges)
        self.canvas.auto_layout("LR")
        self.canvas.highlight(step.node.key for step in self.route.steps)
        self.canvas.fit()
        if len(nodes) > 30 and self.node in shown:
            self.canvas.set_zoom(70)
            self.canvas.focus(self.node)
        hidden = len(self.dialogue.nodes) - len(order)
        self.canvas.set_legend(f"Green starts, teal speaks, gold is a player choice.{f' {hidden} lines not drawn.' if hidden else ''}")

    def _run_checks(self) -> None:
        library, source, dialogue = self.library, self.source, self.dialogue
        self.ctx.run_task(
            "Check conversation",
            lambda: audit_dialogue(dialogue, lambda n, k: bool(library.resource(source, n, k)), library.module_context(source)),
            lambda found: ui.fill_table(self.checks, [(f.node, f.check, f.detail) for f in found]
                                        or [("", "No problems found", "")]),
        )

    # -- editing -----------------------------------------------------------------

    def _edit(self, row: int, text: str) -> None:
        field = self.fields[row]
        sg._set(field.owner, field.key, field.kind, field.parse(text))
        self.edited = True
        QtCore.QTimer.singleShot(0, self._reparse)

    def _reparse(self) -> None:
        self.dialogue = self.library.parse(self.dialogue.to_bytes())
        self._rebuild()

    def _save(self) -> None:
        start = self.ctx.saved_dir("Sequences") / f"{self.source.name}.dlg"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save conversation", str(start), "Dialogue (*.dlg)")
        if not path:
            return
        folder = Path(path).parent.resolve()
        if any(root and folder.is_relative_to(root.resolve()) for root in self.ctx.game_dirs().values()):
            self.ctx.toast("Choose a folder outside the game installation.", "warning")
            return
        try:
            Path(path).write_bytes(self.dialogue.to_bytes())
        except OSError as exc:
            self.ctx.toast(f"Could not save. {exc}", "error")
            return
        self.edited = False
        self.ctx.toast(f"Saved {Path(path).name}.", "success")
        self._rebuild()
