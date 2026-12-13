"""Sequences workspace: play a conversation as a timeline, walk its graph, check it and edit its shots."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from PySide6 import QtCore, QtWidgets
from pykotor.resource.formats.gff import GFF
from pykotor.resource.type import ResourceType

from src.core.modkit import save_game as sg
from src.core.modkit.cutscene_player import (
    Camera, CutscenePlan, append_static_camera, build_cutscene_plan, camera_bundle, dialogue_models,
)
from src.core.modkit.dialogue_audit import DialogueLibrary, DialogueSource, audit_dialogue
from src.core.modkit.dialogue_sim import Conditions, Dialogue, build_route, decompile_conditions
from src.core.modkit.sequence_cues import read_cues, schedule, write_cues
from src.core.modkit.wave_audio import normalize_audio
from src.gui.modkit import ui
from src.gui.modkit.audio_player import AudioPlayer
from src.gui.modkit.cutscene_stage import CutsceneStage
from src.gui.modkit.graph_canvas import EdgeSpec, GraphCanvas, NodeSpec
from src.gui.modkit.sequence_preview import AudioLane, edit_cues
from src.gui.modkit.timeline_view import Shot, TimelineView

_FIELDS = (
    ("Text", "Text"), ("Speaker", "Speaker tag"), ("Listener", "Listener tag"), ("VO_ResRef", "Voice file"),
    ("Sound", "Sound file"), ("Delay", "Minimum length (seconds)"), ("CameraAngle", "Camera angle"),
    ("CameraID", "Camera ID"), ("CameraAnimation", "Camera animation"), ("CamFieldOfView", "Field of view"),
    ("CamVidEffect", "Screen effect"), ("FadeType", "Fade type"), ("FadeDelay", "Fade delay"),
    ("FadeLength", "Fade length"), ("Script", "Script"), ("Script2", "Second script"), ("Quest", "Quest tag"),
    ("QuestEntry", "Quest state"), ("PlotIndex", "Plot index"), ("PlotXPPercentage", "Plot XP share"),
    ("WaitFlags", "Wait flags"), ("NodeUnskippable", "Cannot be skipped"),
)
_ANGLES = {0: "Automatic", 1: "Counter shot", 2: "Profile", 3: "Close-up", 4: "Animated / wide",
           5: "Angle 5", 6: "Placed camera"}
_GRAPH_LIMIT = 300
_AUDIO_CACHE_BYTES = 24 * 1024 * 1024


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
        self._dialogue_library: DialogueLibrary | None = None
        self._opening = 0
        self._plan = CutscenePlan((), ())
        self._camera_git: GFF | None = None
        self._camera_module = ""
        self._camera_area = ""
        self._new_cameras = {}
        self._audio_cache: dict[str, bytes | None] = {}
        self._audio_pending: set[str] = set()
        self._preview_audio = ""
        self._cues = ()
        self._cue_dirty = False
        self._schedule = ()
        self._lanes = {name: AudioLane(self, gain, lambda text: ctx.toast(text, "warning"))
                       for name, gain in (("Voice", 1.0), ("Sound", 0.65), ("Music", 0.35))}
        self._waiting = ""
        self._started_at = 0.0
        self._playback_rate = 1.0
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
        self.game.setObjectName("SequencesGame")
        self.game.currentIndexChanged.connect(lambda _i: self._load_library())
        self.list = QtWidgets.QListWidget()
        self.list.setObjectName("SequencesConversations")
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
        self.timeline.setObjectName("SequencesTimeline")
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
            lambda: self._select(item.text()) if (item := self.checks.item(self.checks.currentRow(), 0)) else None
        )
        self.stage = CutsceneStage(ctx)
        self.stage.changed.connect(self._stage_changed)
        self.stage.toggleRequested.connect(self._toggle_play)
        self.stage.stopRequested.connect(lambda: self._seek(0.0))
        self.stage.seekRequested.connect(self._seek)
        self.stage.speedChanged.connect(self._update_speed)
        self.stage.captureRequested.connect(self._capture_camera)
        self.stage.branchRequested.connect(lambda index: self._pick_branch(index, self._waiting))
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.addTab(route, "Timeline")
        self.tabs.addTab(self.stage, "Stage")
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
        body_.addWidget(ui.button_row([
            ui.button("Preview cues…", self._edit_cues, tip="Time sound, music, lighting and effects from this line"),
            ui.button("Load cues…", self._load_cues, tip="Open a Ghost Studio preview JSON for this conversation"),
            ui.button("Save cues…", self._save_cues, tip="Export the preview tracks separately from the game dialogue"),
        ]))
        body_.addWidget(ui.label("SETTINGS", "eyebrow"))
        body_.addWidget(self.table, 1)
        body.addWidget(ui.splitter(left, self.tabs, self.inspector, sizes=(280, 900, 400)), 1)

        self._timer = QtCore.QTimer(self, interval=16)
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
            if self.game.currentText() == game:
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
        if not self._may_replace_cues():
            return
        self._stop()
        library, game = self.library, self.game.currentText()
        self._opening += 1
        request = self._opening

        def load():
            dialogue = library.dialogue(source)
            scripts = decompile_conditions(dialogue, lambda n: library.resource(source, n, ResourceType.NCS), game)
            seconds, audio, durations = {}, {}, {}
            remaining = _AUDIO_CACHE_BYTES
            for key, node in dialogue.nodes.items():
                for sound in (node.voice, node.sound):
                    if sound and sound not in durations:
                        data = library.resource(source, sound, ResourceType.WAV)
                        clip = normalize_audio(data) if data else None
                        durations[sound] = clip.seconds if clip else 0.0
                        if not data or len(data) <= remaining:
                            audio[sound] = data
                            remaining -= len(data or b"")
                duration = max(durations.get(node.voice, 0), durations.get(node.sound, 0))
                if duration:
                    seconds[key] = duration
            return dialogue, Conditions(scripts), seconds, audio

        def done(result) -> None:
            if request != self._opening or game != self.game.currentText():
                return
            self._stop()
            self._cues, self._cue_dirty = (), False
            self.source = source
            self._dialogue_library = library
            self.dialogue, self.conditions, self.seconds, self._audio_cache = result
            self._audio_pending.clear()
            self._preview_audio = ""
            self.player.load(None)
            self.choices, self.node, self.edited = {}, "", False
            self._camera_git = None
            self._camera_module = self._camera_area = ""
            self._new_cameras.clear()
            self.save_button.setText("Save a copy…")
            self.save_button.setToolTip("Writes a .dlg to a folder you choose")
            self.timeline.set_time(0.0)
            matches = tuple(sorted({item.module for item in self.libraries[game][1]
                                    if item.name == source.name and item.module}))
            self.stage.set_conversation(library, source, matches, dialogue_models(self.dialogue))
            self._rebuild()
            self._show_tab()

        self.ctx.run_task("Open conversation", load, done)

    # -- route -----------------------------------------------------------------

    def _rebuild(self) -> None:
        if self.dialogue is None:
            return
        self.route = build_route(self.dialogue, self.choices, self.conditions)
        scene = self.stage.scene
        cameras = self._new_cameras if scene and scene.module == self._camera_module else {}
        self._plan = build_cutscene_plan(
            self.dialogue, self.route, self.seconds, scene=scene, dialogue_name=self.source.name,
            camera_model=self.stage.camera_model, added_cameras=cameras, stunt_actors=self.stage.stunt_actors,
        )
        self._schedule = schedule(self._plan.shots, self._cues)
        by_node = {}
        for cue in self._schedule:
            by_node.setdefault(cue.node, []).append(cue)
        shots = []
        for shot in self._plan.shots:
            node = shot.node
            fields = {name: value for name, _kind, value in node.struct}
            angle = fields.get("CameraAngle", 0)
            camera = shot.track.clip.name if shot.track else _ANGLES.get(angle, str(angle))
            if angle == 6:
                camera += f" {fields.get('CameraID', -1)}"
            animations = [anim.name for anim in shot.cues.values()]
            if not animations:
                animations = [str(item.get_string("Participant", "")) for item in fields.get("AnimList", ())]
            tracks = {
                "Camera": camera,
                "Line": f"{node.speaker}: {node.text}" if node.text else "",
                "Animation": ", ".join(animations),
                "Script": "Skipped · " + ", ".join(node.scripts) if node.scripts else "",
                "Fade": {1: "Fade in", 2: "Fade out", 3: "Hold colour"}.get(shot.fade_type, ""),
            }
            spans = {}
            for cue in by_node.get(node.key, ()):
                if shot.start <= cue.start < shot.start + shot.duration:
                    tracks[cue.track] = cue.value
                    spans[cue.track] = (cue.start, cue.end - cue.start)
            shots.append(Shot(node.key, shot.start, shot.duration, tracks, spans))
        self.timeline.set_shots(shots)
        self.script.blockSignals(True)
        self.script.clear()
        for step in self.route.steps:
            self.script.addItem(f"{step.node.speaker}:  {step.node.text or '(no text)'}")
        self.script.addItem(self.route.end)
        self.script.blockSignals(False)
        self.state.setText(
            f"{self.source.name} · {len(self.dialogue.nodes)} lines · {self._plan.duration:.0f} s"
            + (" · Edited" if self.edited else "")
            + (" · Unsaved preview cues" if self._cue_dirty else "")
        )
        if self.node not in self.dialogue.nodes:
            self.node = shots[0].key if shots else ""
        self._show_node()
        self._display_position(self.timeline.time)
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
        self._prepare_audio(node.voice or node.sound)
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

    def _pick_branch(self, index: int, key: str = "") -> None:
        key = key or self.node
        step = next((s for s in self.route.steps if s.node.key == key), None)
        if step is None or index is None or not 0 <= index < len(step.branches):
            return
        if step.branches[index].available is False:
            self.ctx.toast("That reply is blocked by the preview conditions.", "warning")
            return
        waiting = key == self._waiting
        resume = waiting or self._timer.isActive()
        self._stop()
        self.choices[key] = index
        self._rebuild()
        if resume:
            target = step.branches[index].target
            next_shot = next((shot for shot in self.timeline.shots if shot.key == target), None)
            if next_shot:
                self._display_position(next_shot.start, select=True)
                self._toggle_play()

    # -- playing ---------------------------------------------------------------

    def _toggle_play(self) -> None:
        if self._timer.isActive():
            self._stop()
            return
        if self._waiting or not self.timeline.length:
            return
        if self.timeline.time >= self.timeline.length:
            self._display_position(0.0)
        self._started_at = self.timeline.time
        self._playback_rate = self.stage.rate
        self.player.stop()
        self._clock.start()
        self._timer.start()
        self.play_button.setText("Pause")
        self._display_position(self.timeline.time, select=True)
        self._play_audio()

    def _stop(self) -> None:
        self._timer.stop()
        self.player.stop()
        for lane in self._lanes.values():
            lane.stop()
        self._waiting = ""
        self.stage.set_choices([])
        self.play_button.setText("Play")
        self.stage.update_transport(self.timeline.time, self.timeline.length, False)

    def _seek(self, seconds: float) -> None:
        self._stop()
        self._display_position(seconds, select=True)

    def _tick(self) -> None:
        seconds = self._started_at + self._clock.elapsed() / 1000 * self._playback_rate
        for shot, step in zip(self.timeline.shots, self.route.steps):
            end = shot.start + shot.seconds
            if (self.timeline.time < end <= seconds and shot.key.startswith("E") and shot.key not in self.choices):
                choices = [(i, self.dialogue.nodes[branch.target].text or "(Continue)")
                           for i, branch in enumerate(step.branches) if branch.available is not False]
                if len(choices) > 1:
                    self._stop()
                    self._waiting = shot.key
                    self._display_position(end - min(0.001, shot.seconds / 2), select=True)
                    self.stage.set_choices(choices)
                    return
        if seconds >= self.timeline.length:
            if self.stage.loop.isChecked():
                self._started_at, seconds = 0.0, 0.0
                self._clock.restart()
                for lane in self._lanes.values():
                    lane.stop()
            else:
                self._stop()
        self._display_position(seconds, select=True)
        if self._timer.isActive():
            self._play_audio()

    def _display_position(self, seconds: float, *, select: bool = False) -> None:
        seconds = max(0.0, min(seconds, self.timeline.length))
        self.timeline.set_time(seconds)
        clock = f"{seconds:.1f} s"
        if self.clock.text() != clock:
            self.clock.setText(clock)
        self.stage.update_transport(seconds, self.timeline.length, self._timer.isActive())
        frame = self._plan.frame(seconds) if (select or self.stage.isVisible()) else None
        if select and frame:
            self._select(frame.shot.node.key)
        if self.stage.isVisible():
            active = self._active_cues()
            self.stage.set_cues(*(active[name].value if name in active else "" for name in ("Lighting", "Effect")))
        self.stage.present(frame)

    def _update_speed(self) -> None:
        self._started_at = self.timeline.time
        self._playback_rate = self.stage.rate
        self._clock.restart()
        if self._timer.isActive():
            self._play_audio()

    def _stage_changed(self) -> None:
        for lane in self._lanes.values():
            lane.stop()
        old = self.timeline.shot_at(self.timeline.time)
        offset = self.timeline.time - old.start if old else 0.0
        self._rebuild()
        if old and (shot := next((s for s in self.timeline.shots if s.key == old.key), None)):
            self._display_position(shot.start + min(offset, shot.seconds))
            self._started_at = self.timeline.time
            self._clock.restart()

    def _prepare_audio(self, sound: str) -> None:
        if self._preview_audio == sound:
            return
        self._preview_audio = sound
        self.player.load(self._audio_cache.get(sound))
        if not sound or sound in self._audio_cache or sound in self._audio_pending:
            return
        self._audio_pending.add(sound)
        library, source = self._dialogue_library, self.source

        def loaded(payload: bytes | None) -> None:
            if source is not self.source:
                return
            self._audio_pending.discard(sound)
            if self._preview_audio == sound:
                self.player.load(payload)

        self.ctx.run_task("Load voice", lambda: library.resource(source, sound, ResourceType.WAV),
                          loaded, lambda _message: loaded(None))

    def _active_cues(self):
        return {cue.track: cue for cue in self._schedule if cue.start <= self.timeline.time < cue.end}

    def _load_clip(self, cue, ready):
        library, source = self._dialogue_library, self.source
        cached = self._audio_cache

        def load():
            if cue.track == "Music":
                data = library.music_bytes(source, cue.value)
            elif cue.value in cached:
                data = cached[cue.value]
            else:
                data = library.resource(source, cue.value, ResourceType.WAV)
            return normalize_audio(data) if data else None

        self.ctx.run_task("Load " + cue.track, load, ready, lambda _message: ready(None))

    def _play_audio(self) -> None:
        active = self._active_cues()
        for name, lane in self._lanes.items():
            lane.sync(active.get(name), self.timeline.time, self._playback_rate, self._load_clip)

    def _may_replace_cues(self):
        return not self._cue_dirty or QtWidgets.QMessageBox.question(
            self, "Unsaved preview cues", "Discard your unsaved preview cues?",
            defaultButton=QtWidgets.QMessageBox.StandardButton.No) == QtWidgets.QMessageBox.StandardButton.Yes

    def _edit_cues(self):
        if not self.node:
            return
        self._stop()
        shot = next((s for s in self._plan.shots if s.node.key == self.node), None)
        result = edit_cues(self, self.dialogue.nodes[self.node], shot.duration if shot else None, self._cues)
        if result is not None and result != self._cues:
            self._cues, self._cue_dirty = result, True
            self._rebuild()

    def _load_cues(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open preview cues", "", "Preview cues (*.json)")
        if not path or not self._may_replace_cues():
            return
        try:
            cues = read_cues(Path(path).read_bytes(), self._dialogue_library.game, self.source, self.dialogue.nodes)
        except (ValueError, OSError, TypeError) as exc:
            self.ctx.toast(f"Could not load cues. {exc}", "error")
            return
        self._stop()
        self._cues, self._cue_dirty = cues, False
        self._rebuild()

    def _save_cues(self):
        start = self.ctx.saved_dir("Sequences") / f"{self.source.name}.cues.json"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export preview cues", str(start), "Preview cues (*.json)")
        if not path:
            return
        target = Path(path).resolve()
        if target.suffix.casefold() != ".json" or self._protected(target):
            self.ctx.toast("Choose a JSON file outside game and save folders.", "warning")
            return
        output = QtCore.QSaveFile(str(target))
        data = write_cues(self._dialogue_library.game, self.source, self._cues)
        if not output.open(QtCore.QIODevice.OpenModeFlag.WriteOnly) or output.write(data) != len(data) or not output.commit():
            self.ctx.toast(f"Could not export cues. {output.errorString()}", "error")
            return
        self._cue_dirty = False
        self.ctx.toast(f"Saved preview cues to {target.name}.", "success")
        self._rebuild()

    # -- graph and checks --------------------------------------------------------

    def _show_tab(self) -> None:
        if self.dialogue is None:
            return
        if self.tabs.currentWidget() is self.stage:
            self.stage.ensure_loaded()
            self._display_position(self.timeline.time)
        elif self.tabs.currentWidget() is self.canvas:
            self._draw_graph()
        elif self.tabs.currentWidget() is self.checks:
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
        library, source, dialogue = self._dialogue_library, self.source, self.dialogue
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
        self._stop()
        self.dialogue = self._dialogue_library.parse(self.dialogue.to_bytes())
        self._rebuild()

    def _capture_camera(self, camera: Camera) -> None:
        scene = self.stage.scene
        if scene is None or self.node not in self.dialogue.nodes:
            return
        if self._camera_git is not None and scene.module != self._camera_module:
            self.ctx.toast(f"Camera edits for this copy belong to {self._camera_module}.", "warning")
            return
        if self._timer.isActive():
            self._stop()
        if self._camera_git is None:
            self._camera_git = deepcopy(scene.git)
            self._camera_module, self._camera_area = scene.module, scene.area
        try:
            placement = append_static_camera(self._camera_git, self.dialogue.nodes[self.node].struct, camera)
        except (TypeError, ValueError) as exc:
            self.ctx.toast(str(exc), "error")
            return
        self._new_cameras[int(placement.camera_id)] = placement
        self.edited = True
        self.save_button.setText("Save camera bundle…")
        self.save_button.setToolTip("Saves a ZIP containing the dialogue and its area GIT")
        self._rebuild()
        self.ctx.toast(f"Added camera {placement.camera_id} to {self.node}. Save the camera bundle to export it.", "success")

    def _protected(self, destination):
        return (any(root and destination.is_relative_to(root.resolve()) for root in self.ctx.game_dirs().values())
                or any((folder / sg.INFO).is_file() or (folder / sg.ARCHIVE).is_file()
                       for folder in destination.parents))

    def _save(self) -> None:
        git, dialogue, name, area = self._camera_git, self.dialogue, self.source.name, self._camera_area
        extension = ".zip" if git is not None else ".dlg"
        start = self.ctx.saved_dir("Sequences") / f"{name}{extension}"
        file_filter = "Dialogue and area camera (*.zip)" if git is not None else "Dialogue (*.dlg)"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save conversation", str(start), file_filter)
        if not path:
            return
        destination = Path(path).resolve()
        if destination.suffix.casefold() != extension:
            self.ctx.toast(f"Use a {extension} filename for this copy.", "warning")
            return
        if self._protected(destination):
            self.ctx.toast("Choose a folder outside game installations and saved games.", "warning")
            return
        try:
            output = QtCore.QSaveFile(str(destination))
            payload = camera_bundle(git, dialogue, area, name) if git is not None else dialogue.to_bytes()
            if not output.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(output.errorString())
            if output.write(payload) != len(payload) or not output.commit():
                raise OSError(output.errorString())
        except OSError as exc:
            self.ctx.toast(f"Could not save. {exc}", "error")
            return
        self.edited = False
        self.ctx.toast(f"Saved {destination.name}.", "success")
        self._rebuild()
