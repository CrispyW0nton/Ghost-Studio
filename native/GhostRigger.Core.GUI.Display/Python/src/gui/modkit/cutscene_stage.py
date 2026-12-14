"""Embedded 3D stage for the Sequences page."""

from __future__ import annotations

from dataclasses import replace
from math import atan2, degrees, hypot
from threading import Event
from typing import Any

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit.cutscene_player import (
    Camera, CutsceneFrame, StageActor, StageScene, load_camera_model, load_stage_scene, load_stunt_actors,
)
from src.core.modkit.dialogue_audit import DialogueLibrary, DialogueSource
from src.core.modkit.sequence_cues import stage_look
from src.gui.modkit import ui


class _Letterbox(QtWidgets.QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.frame: CutsceneFrame | None = None
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, _event: QtGui.QPaintEvent) -> None:
        frame = self.frame
        if frame is None:
            return
        painter = QtGui.QPainter(self)
        palette = self.palette()
        dark = palette.color(QtGui.QPalette.ColorRole.Shadow).darker(260)
        light = max((palette.color(role) for role in (QtGui.QPalette.ColorRole.WindowText,
                    QtGui.QPalette.ColorRole.Base, QtGui.QPalette.ColorRole.BrightText)), key=lambda c: c.lightness())
        width, height = self.width(), self.height()
        font_height = painter.fontMetrics().height()
        bar = max(2 * font_height, height // 9)
        painter.fillRect(0, 0, width, bar, dark)
        painter.fillRect(0, height - bar, width, bar, dark)
        if frame.fade:
            rgb = tuple(max(0.0, min(1.0, value)) for value in frame.shot.fade_color)
            painter.fillRect(self.rect(), QtGui.QColor.fromRgbF(*rgb, frame.fade))
        if frame.line:
            painter.setPen(light)
            flags = int(QtCore.Qt.AlignmentFlag.AlignCenter) | int(QtCore.Qt.TextFlag.TextWordWrap)
            margin = painter.fontMetrics().horizontalAdvance("MMMM")
            rect = QtCore.QRect(margin, height - bar, max(1, width - 2 * margin), bar)
            subtitle = painter.boundingRect(rect, flags, frame.line)
            if subtitle.height() > bar:
                rect.setTop(max(bar, height - subtitle.height() - font_height // 2))
                painter.fillRect(rect, dark)
            painter.drawText(rect, flags, frame.line)


class CutsceneStage(QtWidgets.QWidget):
    changed = QtCore.Signal()
    toggleRequested = QtCore.Signal()
    stopRequested = QtCore.Signal()
    seekRequested = QtCore.Signal(float)
    speedChanged = QtCore.Signal()
    captureRequested = QtCore.Signal(object)
    branchRequested = QtCore.Signal(int)

    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("CutsceneStage")
        self.ctx = ctx
        self.scene: StageScene | None = None
        self.camera_model: Any = None
        self.stunt_actors: tuple[StageActor, ...] = ()
        self.viewport = None
        self._library: DialogueLibrary | None = None
        self._source: DialogueSource | None = None
        self._asset_key: tuple[str, tuple[tuple[str, str], ...]] = ("", ())
        self._assets: dict[tuple, tuple[Any, tuple[StageActor, ...], tuple[str, ...]]] = {}
        self._asset_notes: tuple[str, ...] = ()
        self._static_roots: tuple = ()
        self._active_roots: tuple[int, ...] = ()
        self._cancel = Event()
        self._camera_request = 0
        self._loading_camera = False
        self._scene_key: tuple | None = None
        self._loading_key: tuple | None = None
        self._positions: dict[str, tuple[str, float]] = {}
        self._shot_camera: Camera | None = None
        self._frame: CutsceneFrame | None = None
        self._ready = False
        self._playing = False
        self._original_look = None
        self._look_cues = ("", "")

        self.module = QtWidgets.QComboBox()
        self.module.setObjectName("CutsceneModule")
        self.module.setToolTip("Choose the area used for rooms, actors and placed cameras.")
        self.module.currentIndexChanged.connect(self._module_changed)
        self.status = ui.label("", "muted", wrap=True)
        self.status.setObjectName("CutsceneStageNotes")
        self.status.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.host = QtWidgets.QStackedWidget()
        self.empty = ui.empty_state("No module loaded", "Choose a module to preview this conversation in 3D.")
        self.host.addWidget(self.empty)
        self.overlay = _Letterbox()
        self.overlay.setObjectName("CutsceneLetterbox")
        self.play = ui.button("Play", self.toggleRequested.emit, primary=True, tip="Play or pause the conversation")
        self.stop = ui.button("Stop", self.stopRequested.emit, tip="Stop and return to the first shot")
        self.seek = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
        self.seek.setObjectName("CutsceneScrub")
        self.seek.setToolTip("Seek in the current dialogue route")
        self.seek.valueChanged.connect(lambda ms: self.seekRequested.emit(ms / 1000))
        self.clock = ui.label("0.0 s", "mono")
        self.speed = QtWidgets.QComboBox()
        self.speed.setObjectName("CutsceneSpeed")
        self.speed.setToolTip("Playback speed for animation and voice")
        for value in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            self.speed.addItem(f"{value:g}×", value)
        self.speed.setCurrentIndex(2)
        self.speed.currentIndexChanged.connect(lambda _i: self.speedChanged.emit())
        self.loop = QtWidgets.QCheckBox("Loop")
        self.loop.setToolTip("Restart the selected route when it ends")
        self.free = QtWidgets.QCheckBox("Free look")
        self.free.setToolTip("Orbit and pan the stage independently of the shot camera")
        self.free.toggled.connect(self._free_look)
        self.capture = ui.button("Set camera from view", self._capture,
                                 tip="Add a new GIT camera for the selected line and save it with the DLG")
        self.capture.setObjectName("CaptureCutsceneCamera")
        self.branches = QtWidgets.QComboBox()
        self.branches.setObjectName("CutsceneChoices")
        self.branches.setToolTip("Choose the next player reply and resume playback")
        self.branches.activated.connect(lambda i: self.branchRequested.emit(self.branches.itemData(i)))
        self.branches.hide()
        controls = QtWidgets.QHBoxLayout()
        controls.addWidget(self.play)
        controls.addWidget(self.stop)
        controls.addWidget(self.seek, 1)
        controls.addWidget(self.clock)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(ui.label("MODULE", "eyebrow"))
        layout.addWidget(self.module)
        layout.addWidget(self.host, 1)
        layout.addWidget(self.branches)
        layout.addLayout(controls)
        layout.addWidget(ui.button_row((self.speed, self.loop, self.free, self.capture)))
        layout.addWidget(self.status)
        self._controls()

    @property
    def rate(self) -> float:
        return self.speed.currentData()

    def set_conversation(self, library: DialogueLibrary, source: DialogueSource, matches: tuple[str, ...],
                         asset_key: tuple[str, tuple[tuple[str, str], ...]]) -> None:
        self._library, self._source, self._asset_key = library, source, asset_key
        self.camera_model = None
        self.stunt_actors = ()
        self._asset_notes = ()
        self._ready = False
        self._camera_request += 1
        self._loading_camera = False
        current = self.module.currentData()
        preferred = source.module or (matches[0] if len(matches) == 1 else "")
        available = tuple(dict.fromkeys((*matches, *sorted(library.modules))))
        with QtCore.QSignalBlocker(self.module):
            self.module.clear()
            self.module.addItem("Choose a module…" if available else "No modules available", "")
            for name in available:
                self.module.addItem(name, name)
            self.module.setCurrentIndex(max(0, self.module.findData(preferred)))
        if current != preferred or (self._scene_key and self._scene_key[0] is not library):
            self._discard_scene()
        self._controls()

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self.ensure_loaded()

    def _discard_scene(self) -> None:
        self.set_cues("", "")
        self._cancel.set()
        self._camera_request += 1
        self._loading_camera = False
        self._scene_key = self._loading_key = None
        self.scene = self.camera_model = None
        self._ready = False
        self.stunt_actors = ()
        self._asset_notes = ()
        self._assets.clear()
        self._static_roots = self._active_roots = ()
        self._shot_camera = None
        self._positions.clear()
        self._frame = None
        self.host.setCurrentWidget(self.empty)
        if self.viewport is not None and self.viewport.model is not None:
            self.viewport.load_model(None)
        self.overlay.frame = None
        self.status.clear()

    def _module_changed(self) -> None:
        self.stopRequested.emit()
        self._discard_scene()
        self._controls()
        self.changed.emit()
        self.ensure_loaded()

    def ensure_loaded(self) -> None:
        library, module = self._library, self.module.currentData()
        if not library or not module:
            self.status.setText("Choose the module that contains the dialogue scene." if library else "")
            return
        key = (library, module, getattr(library.manager, "revision", 0))
        if key == self._scene_key:
            if not self._ready:
                self._load_camera()
            return
        if key == self._loading_key:
            return
        self._discard_scene()
        self._loading_key = key
        cancel = self._cancel = Event()
        self.status.setText(f"Loading {module} rooms and actors…")
        self._controls()

        def done(scene: StageScene | None) -> None:
            if cancel.is_set() or scene is None:
                return
            try:
                viewport = self._viewport()
                viewport.set_resource_manager(library.manager, library.game)
                viewport.load_model(scene.model)
                viewport.set_module_map_display_defaults()
            except Exception as exc:
                failed(str(exc))
                return
            self._loading_key = None
            self.scene, self._scene_key = scene, key
            self._static_roots = tuple(scene.model.root_node.children)
            self.host.setCurrentWidget(viewport)
            self._load_camera()

        def failed(message: str) -> None:
            if cancel.is_set():
                return
            self._loading_key = None
            self.status.setText(f"Could not load {module}.")
            self.ctx.toast(message, "error")

        self.ctx.run_task(f"Load stage {module}", lambda: load_stage_scene(library, module, cancel.is_set), done, failed)

    def _load_camera(self) -> None:
        scene, key = self.scene, self._asset_key
        if scene is None or self._loading_camera:
            return
        name, stunts = key
        self._camera_request += 1
        request = self._camera_request

        def ready(assets: tuple[Any, tuple[StageActor, ...], tuple[str, ...]]) -> None:
            if request != self._camera_request:
                return
            self._loading_camera = False
            self._assets[key] = assets
            self.camera_model, self.stunt_actors, self._asset_notes = assets
            self._ready = True
            self._controls()
            self.changed.emit()

        if key in self._assets or not (name or stunts):
            ready(self._assets.get(key, (None, (), ())))
        else:
            self._loading_camera = True
            self.status.setText("Loading dialogue camera and stunt models…")

            def load():
                camera = load_camera_model(scene, name) if name else None
                actors, notes = load_stunt_actors(scene, stunts)
                if name and camera is None:
                    notes += (f"Camera model {name} is unavailable.",)
                return camera, actors, notes

            self.ctx.run_task("Load dialogue models", load, ready, lambda message: ready((None, (), (message,))))

    def _viewport(self):
        if self.viewport is None:
            from src.gui.qt_lib.viewports.qt_viewport import QtViewportWidget

            viewport = self.viewport = QtViewportWidget(compact_controls=True)
            viewport.setObjectName("CutsceneViewport")
            viewport.setProperty("_gr_map_studio_pie_clean_runtime", True)
            viewport.set_viewport_chrome_visible(toolbar=False, viewcube=False, transform_typein=False)
            viewport.toggle_grid(False)
            viewport.cameraChanged.connect(self._follow_camera)
            theme_manager = getattr(self.ctx.main_window, "theme_manager", None)
            if theme_manager is not None:
                theme_manager.register_theme_aware_widget(viewport)
                viewport.apply_ghost_theme(theme_manager.get_theme())
            self.host.addWidget(viewport)
            self.overlay.setParent(viewport)
            self.overlay.setGeometry(viewport.rect())
            viewport.installEventFilter(self)
            viewport.canvas.installEventFilter(self)
            self.overlay.raise_()
            self.overlay.show()
        return self.viewport

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if watched is self.viewport and event.type() == QtCore.QEvent.Type.Resize:
            self.overlay.setGeometry(watched.rect())
        if self.viewport is not None and watched is self.viewport.canvas and not self.free.isChecked():
            if event.type() in (QtCore.QEvent.Type.MouseButtonPress, QtCore.QEvent.Type.MouseButtonDblClick,
                                QtCore.QEvent.Type.Wheel, QtCore.QEvent.Type.KeyPress):
                return True
        return super().eventFilter(watched, event)

    def _controls(self) -> None:
        for widget in (self.play, self.stop, self.seek, self.free, self.capture):
            widget.setEnabled(self._ready)

    def set_choices(self, options: list[tuple[int, str]]) -> None:
        self.branches.clear()
        self.branches.addItem("Choose a player reply…")
        self.branches.model().item(0).setEnabled(False)
        for index, text in options:
            self.branches.addItem(text, index)
        self.branches.setVisible(bool(options))

    def update_transport(self, seconds: float, duration: float, playing: bool) -> None:
        with QtCore.QSignalBlocker(self.seek):
            self.seek.setRange(0, round(duration * 1000))
            self.seek.setValue(round(seconds * 1000))
        text = f"{seconds:.1f} / {duration:.1f} s"
        if self.clock.text() != text:
            self.clock.setText(text)
        self.play.setText("Pause" if playing else "Play")
        active = playing and self.isVisible()
        if self.viewport is not None and active != self._playing:
            self._playing = active
            self.viewport.set_animation_playback_active(active, "Cutscene stage")

    def set_cues(self, lighting: str, effect: str) -> None:
        if self.viewport is None or (lighting, effect) == self._look_cues:
            return
        settings = self.viewport._renderer_settings
        if self._original_look is None:
            self._original_look = settings.look
        look = stage_look(self._original_look, lighting, effect)
        self.viewport.set_renderer_settings(replace(settings, look=look))
        self._look_cues = lighting, effect
        if not lighting and not effect:
            self._original_look = None

    def present(self, frame: CutsceneFrame | None) -> None:
        if not self._ready or self.viewport is None or not self.isVisible():
            return
        previous = self._frame
        self._frame = frame
        self.overlay.frame = frame
        self.overlay.update()
        if frame is None:
            return
        camera_changed = not self.free.isChecked() and frame.camera != self._shot_camera
        if camera_changed:
            self._apply_camera(frame.camera)
        active_roots = tuple(id(actor.actor.attachment.root_node) for actor in frame.actors)
        scene_changed = active_roots != self._active_roots and bool(
            self._active_roots or any(actor.actor.stunt for actor in frame.actors)
        )
        if scene_changed:
            active_ids = set(active_roots)
            all_actors = {id(actor.attachment.root_node) for actor in self.scene.actors}
            stunt_models = {actor.actor.template for actor in frame.actors if actor.actor.stunt}
            root = self.scene.model.root_node
            kept = [node for node in self._static_roots if (id(node) not in all_actors or id(node) in active_ids)
                    and getattr(node, "_gr_map_studio_model_resref", "") not in stunt_models]
            root.children = [actor.actor.attachment.root_node for actor in frame.actors if actor.actor.stunt] + kept
            if stunt_models:
                self.viewport._prewarm_textures(self.scene.model)
            self._positions.clear()
        self._active_roots = active_roots
        rows = []
        for actor_frame in frame.actors:
            actor = actor_frame.actor
            animation, seconds = actor_frame.animation, actor_frame.time
            prior = self._positions.get(actor.id)
            if prior == (animation, seconds):
                continue
            engine, attachment = actor.engine, actor.attachment
            if animation and (prior is None or prior[0] != animation):
                engine.play(animation, loop=actor_frame.looping, blend=False)
            pose = engine.evaluate(seconds)
            pose._gr_animation_scene_object_id = actor.id
            pose._gr_animation_source_model_id = id(actor_frame.model)
            pose._gr_animation_source_model_name = actor_frame.model.name
            pose._gr_animation_name = animation
            length = engine.current_animation.length if engine.current_animation else 0.0
            rows.append((attachment.root_node, actor.id, pose, animation, seconds, length))
            self._positions[actor.id] = (animation, seconds)
        if rows:
            self.viewport.update_runtime_character_frames(rows, camera_changed=camera_changed, scene_changed=scene_changed)
        elif camera_changed or scene_changed:
            self.viewport._request_render(fast=True, reason="Cutscene camera", camera=camera_changed,
                                          scene=scene_changed, resources=scene_changed)
        if previous is None or previous.shot is not frame.shot:
            notes = (*frame.shot.notes, *self._asset_notes, *self.scene.notes)
            self.status.setText(notes[0] + (f"  ·  {len(notes) - 1} more" if len(notes) > 1 else "")
                                if notes else f"{self.scene.module} · {len(frame.actors)} actors")
            self.status.setToolTip("\n".join(notes))

    def _apply_camera(self, shot: Camera | None) -> None:
        self._shot_camera = shot
        camera = self.viewport.camera
        if shot is None:
            self.viewport.frame_all()
            return
        x, y, z = (eye - target for eye, target in zip(shot.position, shot.target))
        camera.target = list(shot.target)
        camera.azimuth = degrees(atan2(y, x))
        camera.elevation = degrees(atan2(z, hypot(x, y)))
        camera.distance = hypot(x, y, z)
        camera.up = shot.up
        camera.fov = shot.fov

    def _free_look(self, checked: bool) -> None:
        if self.viewport is None:
            return
        self.viewport.camera.up = (0.0, 0.0, 1.0)
        if not checked and self._frame:
            self._apply_camera(self._frame.camera)
        self.viewport._request_render(fast=True, reason="Cutscene free look", camera=True)

    def _follow_camera(self) -> None:
        if not self.free.isChecked() and self._frame and self._frame.camera:
            self._apply_camera(self._frame.camera)

    def _capture(self) -> None:
        if self._ready and self.viewport is not None:
            camera = self.viewport.camera
            self.captureRequested.emit(Camera(tuple(camera.eye()), tuple(camera.target), fov=camera.fov))
