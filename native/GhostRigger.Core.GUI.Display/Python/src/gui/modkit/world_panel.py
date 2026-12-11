"""Map Studio world-building dock; all authored changes use document history."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import random

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modkit import prefabs
from src.gui.modkit import ui
from src.gui.modkit.context import StudioContext


class WorldBuildingPanel(QtWidgets.QWidget):
    def __init__(self, window, parent=None) -> None:
        super().__init__(parent)
        self.window = window
        self.setObjectName("mapStudioWorldBuildingPanel")
        root = Path(getattr(window.parent(), "app_root", None)
                    or os.environ.get("GHOSTRIGGER_NATIVE_REPO_ROOT") or Path.cwd())
        self.ctx = StudioContext(window, root)
        self.ctx.toastRequested.connect(lambda message, _level: self._status(message))
        self.ctx.statusChanged.connect(self._status)
        self.directory = root / "Saved" / "Prefabs"
        self._mode = ""
        self._mode_project = None
        self._last_stamp = None
        self._points: list[tuple[float, float, float]] = []
        self._point_project = None
        self._busy = False
        self._list_generation = 0
        self._template_generation = 0
        self._rng = random.Random()
        self._template: dict | None = None

        body, head = ui.page_layout(self, "World building")
        self.state = ui.label("Open a map and select an authored object to save a prefab.", "muted", wrap=True)
        head.addWidget(self.state, 1)
        self.search = ui.search("Search prefabs", self._filter)
        self.library = QtWidgets.QListWidget()
        self.library.setObjectName("worldPrefabLibrary")
        self.library.currentItemChanged.connect(self._choose_template)
        self.prefab_name = QtWidgets.QLineEdit()
        self.prefab_name.setPlaceholderText("New prefab name")
        left = ui.panel(
            self.search, self.library, self.prefab_name,
            ui.button("Save selection", self._save, primary=True, tip="Capture selected placements or editable rooms relative to their first anchor."),
            ui.button("Refresh library", self.refresh), title="Prefabs",
        )
        # Keep the browser, rather than the last button, as the flexible row.
        left.layout().setStretch(2, 1)
        left.layout().setStretch(left.layout().count() - 1, 0)

        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setObjectName("worldBuildingTools")
        self.yaw = self._spin(-360, 360, 0, "°")
        self.scale = self._spin(.05, 20, 1, "×")
        self.yaw_jitter = self._spin(0, 180, 0, "°")
        self.scale_jitter = self._spin(0, 95, 0, "%")
        self.spacing = self._spin(0, 1000, 1, " m")
        self.align = QtWidgets.QCheckBox("Align room geometry to hit normal")
        self.align.setToolTip("Room meshes and relative offsets can tilt; KOTOR gameplay objects only support their native heading.")
        self.radius = self._spin(.1, 1000, 5, " m")
        self.count = QtWidgets.QSpinBox()
        self.count.setRange(1, 100)
        self.count.setValue(12)
        self.seed = QtWidgets.QSpinBox()
        self.seed.setRange(0, 2147483647)
        self.seed.setValue(1)
        form = self._form(("Rotation", self.yaw), ("Scale", self.scale),
                          ("Yaw jitter", self.yaw_jitter), ("Scale jitter", self.scale_jitter),
                          ("Minimum stamp spacing", self.spacing), ("", self.align))
        scatter = self._form(("Radius", self.radius), ("Copies", self.count), ("Seed", self.seed))
        stamping = ui.Card("Place and stamp")
        stamping.body.addWidget(form)
        stamping.body.addWidget(ui.button_row([ui.button("Place on surface", lambda: self._arm("place"), primary=True),
                                              ui.button("Stamp mode", lambda: self._arm("stamp"))]))
        stamping.body.addWidget(ui.label("Scale affects room geometry and relative offsets, not fixed-size retail prop models.",
                                         "muted", wrap=True))
        scattering = ui.Card("Scatter")
        scattering.body.addWidget(scatter)
        scattering.body.addWidget(ui.button("Scatter on surface", lambda: self._arm("scatter"), primary=True,
                                           tip="Choose a center on a walkable surface. Generates the requested count using the seed."))
        placement = ui.panel(stamping, scattering)
        placement.layout().setStretch(1, 0)
        placement.layout().addStretch(1)
        placement_scroll = QtWidgets.QScrollArea()
        placement_scroll.setWidgetResizable(True)
        placement_scroll.setWidget(placement)
        self.tabs.addTab(placement_scroll, "Placement")

        self.points = QtWidgets.QTableWidget(0, 3)
        self.points.setObjectName("worldSplinePoints")
        self.points.setHorizontalHeaderLabels(["X", "Y", "Z"])
        self.points.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.points.verticalHeader().hide()
        self.points.itemChanged.connect(self._edit_point)
        self.width = self._spin(.05, 100, 2, " m")
        self.path_spacing = self._spin(.05, 100, 2, " m")
        self.texture = QtWidgets.QLineEdit("LDA_flr01")
        self.texture.setToolTip("Diffuse texture resref. Choose an existing texture in the target game.")
        self.river = QtWidgets.QCheckBox("River")
        self.river.setObjectName("worldSplineRiver")
        self.river.setToolTip("Create a water ribbon and carve a bed in an authored terrain patch beneath it.")
        self.river_depth = self._spin(.05, 25, .5, " m")
        self.river_depth.setObjectName("worldSplineRiverDepth")
        self.river_depth.setToolTip("Bed depth below the path's Z elevation.")
        self.bank_slope = self._spin(1, 89, 45, "°")
        self.bank_slope.setObjectName("worldSplineBankSlope")
        self.bank_slope.setToolTip("Bank angle from horizontal. Shallow banks need a wider river.")
        self.flatten_road = QtWidgets.QCheckBox("Flatten terrain along path")
        self.flatten_road.setObjectName("worldSplineFlattenRoad")
        self.flatten_road.setToolTip("Grade terrain beneath the road to the spline's Z elevation across its width.")
        river_options = self._form(("Bed depth", self.river_depth), ("Bank slope", self.bank_slope))
        river_options.hide()
        def set_river(checked: bool) -> None:
            self.texture.setText(
                ("kor_water01" if self.window.project.game == "K2" else "lko_water01") if checked else "lda_flr01"
            )
            river_options.setVisible(checked)
            self.flatten_road.setVisible(not checked)
        self.river.toggled.connect(set_river)
        spline = ui.panel(
            ui.button_row([ui.button("Add points on surface", lambda: self._arm("path"), primary=True),
                           ui.button("Remove point", self._remove_point),
                           ui.button("Clear path", self._clear_points)]),
            self.points, self._form(("Ribbon width", self.width), ("Texture", self.texture),
                                    ("Prop spacing", self.path_spacing), ("", self.river)),
            river_options, self.flatten_road,
            ui.button_row([ui.button("Create ribbon", self._ribbon),
                           ui.button("Repeat prefab", self._repeat)]),
            ui.label("Edit XYZ cells to set the path and grade. Terrain changes require an authored heightfield.", "muted", wrap=True),
        )
        spline.layout().setStretch(1, 1)
        spline.layout().setStretch(spline.layout().count() - 1, 0)
        self.tabs.addTab(spline, "Spline")

        self.grass_texture = QtWidgets.QLineEdit()
        self.grass_texture.setMaxLength(16)
        self.grass_density = self._spin(0, 1000, 0)
        self.grass_size = self._spin(0, 100, 0, " m")
        self.grass_probs = [self._spin(0, 1, .25) for _ in range(4)]
        self.grass_ambient = QtWidgets.QLineEdit("000000")
        self.grass_diffuse = QtWidgets.QLineEdit("000000")
        for control in (self.grass_ambient, self.grass_diffuse):
            control.setMaxLength(6)
            control.setToolTip("Six hexadecimal digits (RGB); supported for preserved stock AREs.")
        self.brush_size = self._spin(.05, 100, 2, " m")
        grass = ui.panel(
            self._form(("Texture", self.grass_texture), ("Density", self.grass_density), ("Quad size", self.grass_size),
                       *zip(("Lower left", "Lower right", "Upper left", "Upper right"), self.grass_probs),
                       ("Ambient RGB", self.grass_ambient), ("Diffuse RGB", self.grass_diffuse)),
            ui.button_row([ui.button("Load area settings", self._load_grass),
                           ui.button("Apply area settings", self._apply_grass, primary=True)]),
            self._form(("Brush radius", self.brush_size)),
            ui.button("Paint grass surface", lambda: self._arm("grass"),
                      tip="Click editable imported room walkmesh faces to mark nearby walkable faces as grass."),
            ui.label("Use editable room WOKs for radius painting. Existing room-wide WOK tools remain available.", "muted", wrap=True),
        )
        grass.layout().setStretch(grass.layout().count() - 1, 0)
        grass.layout().addStretch(1)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(grass)
        self.tabs.addTab(scroll, "Grass")

        self.slot = QtWidgets.QComboBox()
        self.slot.addItems([f"View {i}" for i in range(1, 10)])
        right = ui.panel(
            ui.label("Store in this KMAP; save the map to keep views.", "muted", wrap=True), self.slot,
            ui.button_row([ui.button("Store view", lambda: self._store_view(self.slot.currentIndex() + 1), primary=True),
                           ui.button("Recall view", lambda: self._recall_view(self.slot.currentIndex() + 1))]),
            ui.label("Ctrl+1–9 stores · Alt+1–9 recalls in viewport", "muted", wrap=True),
            ui.label("SELECTION", "eyebrow"),
            ui.button_row([ui.button("Copy placements", self._copy), ui.button("Paste on surface", self._paste)]),
            ui.button_row([ui.button("Measure", self._measure), ui.button("Isolate selected", self._isolate),
                           ui.button("Unhide all", self._unhide)]),
            ui.button("Clone stock module…", self._clone, tip="Create a new KMAP and renamed source MOD beside it."),
            ui.button("Exit viewport tool", self._stop),
            ui.label("Esc also exits click tools.", "muted", wrap=True), title="Map utilities",
        )
        right.layout().setStretch(right.layout().count() - 1, 0)
        right.layout().addStretch(1)
        body.addWidget(ui.splitter(left, self.tabs, right, sizes=(260, 640, 280)), 1)
        self.tabs.currentChanged.connect(lambda _index: self._stop())
        self.library.currentItemChanged.connect(lambda *_args: self._stop())
        self.viewport_panel.placementModeExited.connect(self._stop)
        self._shortcuts = []
        for i in range(1, 10):
            self._shortcut(f"Ctrl+{i}", lambda n=i: self._store_view(n))
            self._shortcut(f"Alt+{i}", lambda n=i: self._recall_view(n))
        for key, fn in (("Ctrl+C", self._copy), ("Ctrl+V", self._paste),
                        ("Shift+H", self._isolate), ("Alt+H", self._unhide)):
            self._shortcut(key, fn)

    @property
    def viewport_panel(self):
        return self.window.viewport_panel

    @property
    def controller(self):
        return self.window.controller

    def _shortcut(self, key: str, callback) -> None:
        shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self.viewport_panel)
        shortcut.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        shortcut.activated.connect(callback)
        self._shortcuts.append(shortcut)

    @staticmethod
    def _spin(low: float, high: float, value: float, suffix: str = "") -> QtWidgets.QDoubleSpinBox:
        spin = QtWidgets.QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(3)
        spin.setValue(value)
        spin.setSuffix(suffix)
        return spin

    @staticmethod
    def _form(*rows) -> QtWidgets.QWidget:
        host = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(host)
        form.setContentsMargins(0, 0, 0, 0)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
        for title, widget in rows:
            form.addRow(title, widget)
        return host

    def _status(self, text: str) -> None:
        self.state.setText(text)
        self.window.statusBar().showMessage(text, 5000)

    def _error(self, exc) -> None:
        self.ctx.toast(str(exc), "error")

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()
        self._load_grass(quiet=True)

    def hideEvent(self, event) -> None:
        self._stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        self._list_generation += 1
        generation = self._list_generation
        def load():
            return sorted(self.directory.glob("*.json"), key=lambda path: path.name.casefold())
        def done(paths):
            if generation != self._list_generation:
                return
            previous = self.library.currentItem()
            previous_path = previous.data(QtCore.Qt.ItemDataRole.UserRole) if previous else None
            self.library.clear()
            for path in paths:
                item = QtWidgets.QListWidgetItem(path.stem.replace("-", " "))
                item.setData(QtCore.Qt.ItemDataRole.UserRole, str(path))
                item.setToolTip(path.name)
                self.library.addItem(item)
                if str(path) == previous_path:
                    self.library.setCurrentItem(item)
            self._filter(self.search.text())
        self.ctx.run_task("Read prefab library", load, done)

    def _filter(self, needle: str) -> None:
        for i in range(self.library.count()):
            item = self.library.item(i)
            item.setHidden(needle.casefold() not in item.text().casefold())

    def _choose_template(self, item, _previous) -> None:
        self._template = None
        self._template_generation += 1
        generation = self._template_generation
        if item is None:
            return
        path = Path(item.data(QtCore.Qt.ItemDataRole.UserRole))
        def done(data):
            current = self.library.currentItem()
            if generation == self._template_generation and current is not None and current.data(QtCore.Qt.ItemDataRole.UserRole) == str(path):
                self._template = data
                count = sum(len(data["placements"].get(field, ())) for field in prefabs.PLACEMENT_FIELDS.values())
                self._status(f"{data['name']} · {data['game']} · {count} placement(s) · {len(data['rooms'])} room mesh(es)")
        self.ctx.run_task("Load prefab", lambda: prefabs.decode_prefab(path.read_bytes()), done,
                          lambda error: self._error(error) if generation == self._template_generation else None)

    def _project(self):
        if getattr(self.window, "_map_studio_pie_session", None) is not None:
            raise ValueError("Stop Play before editing the map.")
        return self.controller._load_authored_project_or_raise()

    def _selection(self, *, rooms: bool = True):
        ids = tuple(self.controller.model.selected_ids)
        names = tuple(item.split(":", 1)[1] for item in ids if item.startswith("authored_room:")) if rooms else ()
        primitives = tuple(identity for item in ids if (identity := self.window._parse_map_studio_primitive_outliner_id(item))) if rooms else ()
        return ids, names, primitives

    def _save(self) -> None:
        try:
            project = self._project()
            name = self.prefab_name.text().strip()
            if not name:
                raise ValueError("Enter a name for the selected prefab.")
            selection = self._selection()
        except Exception as exc:
            self._error(exc)
            return
        def save():
            return prefabs.save_prefab(self.directory, prefabs.capture_prefab(project, name, *selection))
        self.ctx.run_task("Save selection", save, lambda path: (self._status(f"Saved {path.name}"), self.refresh()))

    def _require_template(self) -> dict:
        if self._template is None:
            raise ValueError("Choose a saved prefab first.")
        return self._template

    def _arm(self, mode: str) -> None:
        try:
            project = self._project()
            if mode in {"place", "stamp", "scatter"}:
                data = self._require_template()
                if project.game != data["game"]:
                    raise ValueError(f"This prefab is for {data['game']}; open a matching map.")
            if mode == "path" and self._point_project is not self.window.project:
                self._clear_points()
            self._point_project = self.window.project if mode == "path" else self._point_project
            viewport = self.viewport_panel
            if (getattr(viewport, "_building_tool", "select") != "select"
                or any(getattr(viewport, name, None) for name in ("_active_map_studio_modeling_tool",
                    "_component_bevel_armed", "_component_extrude_armed", "_texture_paint_enabled"))
                or viewport._terrain_brush_context_enabled()):
                raise ValueError("Exit the active modeling, building, terrain or texture tool first.")
            self.window.placement_tab.stop_placement_mode()
            self._mode, self._last_stamp = mode, None
            self._mode_project = self.window.project
            self._rng.seed(self.seed.value())
            self.viewport_panel.set_placement_tool_context({
                "enabled": True, "world_building": mode, "game": project.game,
                "template_resref": f"World {mode}", "keep_placing": True, "snap_to_walkmesh": False,
            })
            self._status(f"{mode.capitalize()} active: click a visible surface; Esc stops.")
            getattr(self.viewport_panel.viewport, "canvas", self.viewport_panel).setFocus()
        except Exception as exc:
            self._error(exc)

    def _stop(self) -> None:
        self._mode = ""
        self._last_stamp = None
        context = self.viewport_panel.placement_tool_context()
        if context.get("world_building"):
            self.viewport_panel.set_placement_tool_context({"enabled": False})

    def _submit(self, label: str, operation, *, outputs=("ARE", "GIT", "IFO", "MDL", "MDX", "WOK", "LYT", "VIS", "PTH")) -> None:
        if self._busy:
            self._status("Wait for the current world-building edit to finish.")
            return
        try:
            controller, project = self.controller, self._project()
            if getattr(controller, "_terrain_sculpt_session", None) is not None:
                raise ValueError("Finish the active terrain stroke first.")
            token = controller._map_studio_authored_state_token()
        except Exception as exc:
            self._error(exc)
            return
        self._busy = True
        def failed(message):
            self._busy = False
            self._last_stamp = None
            self._error(message)
        def done(updated):
            self._busy = False
            if getattr(controller, "_terrain_sculpt_session", None) is not None:
                self._status("A terrain stroke started while computing. Finish it and try the edit again.")
                return
            if controller._map_studio_authored_state_token() != token:
                self._status("Map changed while computing; discarded the stale result.")
                return
            if updated is project:
                self._status("No map changes.")
                return
            before = controller._capture_map_studio_command_state()
            try:
                if outputs == ("ARE",):
                    # Same ARE-only transaction as the world-lighting tool:
                    # changing grass properties does not dirty stock pathing.
                    from src.core.modules.authored_module_kmap_bridge import authored_project_to_kmap_payload

                    controller.project.extra_sections["authored_module"] = authored_project_to_kmap_payload(updated)
                    controller.project.dirty = True
                else:
                    source = controller.project.extra_sections.get("authored_module") or {}
                    controller._store_authored_project(updated)
                    if updated.placements is project.placements and "placements" in source:
                        # Geometry edits leave encoded placement fields and bearings intact.
                        controller.project.extra_sections["authored_module"]["placements"] = source["placements"]
                controller._record_map_studio_command(action_key="map_studio.world_building", label=label, before=before,
                                                      stale_outputs=outputs, summary=label)
            except Exception as exc:
                controller._restore_map_studio_command_state_without_history(before)
                self._error(exc)
                return
            try:
                if updated.placements != project.placements:
                    self.window._sync_placeable_library_resources_for_export()
                self.window._refresh_all(f"{label}. Previous exports/proofs are now stale.", defer_validation=True)
            except Exception as exc:
                self._error(f"Edit recorded; preview refresh failed: {exc}")
        self.ctx.run_task(label, lambda: operation(project), done, failed)

    def handle_hit(self, payload: dict) -> None:
        from src.core.modkit import world_building as wb

        mode = payload.get("world_building")
        if mode != self._mode or self._busy:
            return
        if self._mode_project is not self.window.project:
            self._stop()
            self._status("Map changed; choose a world-building tool again.")
            return
        try:
            point = prefabs.prefab_vector(payload["position"])
            if mode == "path":
                if self._point_project is not self.window.project:
                    self._stop()
                    raise ValueError("Map changed; start a new path.")
                self._points.append(point)
                self._show_points()
                return
            if mode == "grass":
                room, radius = str(payload.get("room_resref", "")), self.brush_size.value()
                self._submit("Paint grass surface", lambda p: wb.paint_grass(p, room, point, radius), outputs=("WOK", "PTH"))
                return
            data = self._clipboard_data() if mode == "paste" else self._require_template()
            yaw, scale = math.radians(self.yaw.value()), self.scale.value()
            yj, sj = math.radians(self.yaw_jitter.value()), self.scale_jitter.value() / 100
            if mode == "stamp" and self._last_stamp is not None and math.dist(point, self._last_stamp) < self.spacing.value():
                return
            if mode == "scatter":
                radius, count, seed = self.radius.value(), self.count.value(), self.seed.value()
                align = self.align.isChecked()
                self._stop()
                self._submit("Scatter prefab", lambda p: wb.scatter(p, data, point, radius, count, seed, yaw, scale, yj, sj, align))
                return
            context = self.viewport_panel.current_map_studio_hover_context()
            normal = getattr(context, "face_normal", (0., 0., 1.)) if self.align.isChecked() else (0., 0., 1.)
            if mode == "stamp":
                self._last_stamp = point
                yaw += self._rng.uniform(-yj, yj)
                scale *= 1 + self._rng.uniform(-sj, sj)
            else:
                self._stop()
            self._submit("Place prefab" if mode != "paste" else "Paste placements",
                         lambda p: wb.place_instance(p, data, point, yaw, scale, normal))
        except Exception as exc:
            self._error(exc)

    def _show_points(self) -> None:
        self.points.blockSignals(True)
        ui.fill_table(self.points, [[f"{value:.4f}" for value in point] for point in self._points])
        self.points.blockSignals(False)

    def _edit_point(self, item) -> None:
        try:
            point = list(self._points[item.row()])
            point[item.column()] = float(item.text())
            self._points[item.row()] = prefabs.prefab_vector(point)
        except (ValueError, IndexError) as exc:
            self._error(exc)
            QtCore.QTimer.singleShot(0, self._show_points)

    def _remove_point(self) -> None:
        row = self.points.currentRow()
        if 0 <= row < len(self._points):
            self._points.pop(row)
            self._show_points()

    def _clear_points(self) -> None:
        self._points.clear()
        self._show_points()

    def _path(self):
        if self._point_project is not self.window.project or len(self._points) < 2:
            raise ValueError("Click at least two points in the current map.")
        self._stop()
        return tuple(self._points)

    def _ribbon(self) -> None:
        from src.core.modkit import world_building as wb
        try:
            path, width, texture, river = self._path(), self.width.value(), self.texture.text().strip(), self.river.isChecked()
            depth = self.river_depth.value() if river else None
            slope, flatten = self.bank_slope.value(), not river and self.flatten_road.isChecked()
            label = "Create river and carve terrain" if river else (
                "Create road and flatten terrain" if flatten else "Create road ribbon"
            )
            self._submit(label, lambda p: wb.ribbon(p, path, width, texture, river=river,
                                                    carve_depth=depth, bank_slope=slope, flatten_terrain=flatten))
        except Exception as exc:
            self._error(exc)

    def _repeat(self) -> None:
        from src.core.modkit import world_building as wb
        try:
            path, data = self._path(), self._require_template()
            spacing, yaw, scale = self.path_spacing.value(), math.radians(self.yaw.value()), self.scale.value()
            self._submit("Repeat prefab along spline", lambda p: wb.repeat_path(p, data, path, spacing, yaw, scale))
        except Exception as exc:
            self._error(exc)

    def _load_grass(self, quiet=False) -> None:
        from src.core.modkit import world_building as wb
        try:
            properties = wb.grass_settings(self._project())
            self.grass_texture.setText(properties["texture"])
            self.grass_density.setValue(properties["density"])
            self.grass_size.setValue(properties["quad_size"])
            for widget, key in zip(self.grass_probs, wb.GRASS_PROBS):
                widget.setValue(properties[key])
            self.grass_ambient.setText(properties["ambient"])
            self.grass_diffuse.setText(properties["diffuse"])
        except Exception as exc:
            if not quiet:
                self._error(exc)

    def _apply_grass(self) -> None:
        from src.core.modkit import world_building as wb
        values = dict(texture=self.grass_texture.text().strip(), density=self.grass_density.value(),
                      quad_size=self.grass_size.value(), ambient=self.grass_ambient.text(), diffuse=self.grass_diffuse.text())
        values.update(zip(wb.GRASS_PROBS, (spin.value() for spin in self.grass_probs)))
        self._submit("Set area grass properties", lambda p: wb.set_grass(p, values), outputs=("ARE",))

    def _store_view(self, index: int) -> None:
        from src.core.modkit import world_building as wb
        try:
            self._project()
            camera = self.viewport_panel.viewport.camera
            before = self.controller._capture_map_studio_command_state()
            wb.store_camera(self.window.project, index, camera)
            self.controller._record_map_studio_command(action_key="map_studio.world_bookmark",
                                                      label=f"Store world view {index}", before=before,
                                                      stale_outputs=(), readiness_impact="editor_only")
            self.window._update_map_studio_undo_redo_actions()
            if not self.window.windowTitle().endswith("*"):
                self.window.setWindowTitle(self.window.windowTitle() + " *")
            self._status(f"Stored view {index}; save the KMAP to keep it.")
        except Exception as exc:
            self._error(exc)

    def _recall_view(self, index: int) -> None:
        from src.core.modkit import world_building as wb
        try:
            self._project()
            viewport = self.viewport_panel.viewport
            wb.recall_camera(self.window.project, index, viewport.camera)
            viewport._request_render(fast=True, reason="World camera bookmark", overlay=True, hud=True)
            self._status(f"Recalled view {index}.")
        except Exception as exc:
            self._error(exc)

    def _copy(self) -> None:
        try:
            data = prefabs.capture_prefab(self._project(), "Clipboard placements", *self._selection(rooms=False))
            mime = QtCore.QMimeData()
            raw = json.dumps(data, allow_nan=False).encode("utf-8")
            mime.setData(prefabs.PREFAB_MIME, QtCore.QByteArray(raw))
            mime.setText(raw.decode("utf-8"))
            QtWidgets.QApplication.clipboard().setMimeData(mime)
            self._status("Copied placements. Open another map of the same game and paste on a surface.")
        except Exception as exc:
            self._error(exc)

    @staticmethod
    def _clipboard_data() -> dict:
        mime = QtWidgets.QApplication.clipboard().mimeData()
        if mime is None or not mime.hasFormat(prefabs.PREFAB_MIME):
            raise ValueError("Copy Map Studio placements first.")
        data = prefabs.decode_prefab(bytes(mime.data(prefabs.PREFAB_MIME)))
        if data["rooms"]:
            raise ValueError("The placement clipboard cannot contain room geometry.")
        return data

    def _paste(self) -> None:
        try:
            self._clipboard_data()
            self._arm("paste")
        except Exception as exc:
            self._error(exc)

    def _measure(self) -> None:
        self._stop()
        self.viewport_panel.viewport.toggle_measurement_mode(True)
        self._status("Measure: use the viewport's measurement tool.")

    def _isolate(self) -> None:
        self._visibility(True)

    def _unhide(self) -> None:
        self._visibility(False)

    def _visibility(self, isolate: bool) -> None:
        try:
            self._project()
            viewport = self.viewport_panel.viewport
            if not isolate:
                viewport._unhide_all_meshes()
                self._status("Revealed preview meshes.")
                return
            selected = set(self.controller.model.selected_ids)
            nodes = viewport._all_geometry_nodes()
            def matches(node):
                primitive = str(getattr(node, "_gr_map_studio_primitive_name", "") or "")
                room = str(getattr(node, "_gr_map_studio_room_resref", "") or "")
                if f"authored_room:{room}" in selected or f"authored_primitive:{room}:{primitive}" in selected:
                    return True
                root = viewport._scene_object_selection_target_for_node(node)
                return str(getattr(root, "_gr_map_studio_placement_id", "") or "") in selected
            keep = [node for node in nodes if matches(node)]
            if not keep:
                raise ValueError("Select a room, primitive or rendered gameplay model to isolate.")
            keep_ids = {id(node) for node in keep}
            for node in nodes:
                node._gr_hidden = id(node) not in keep_ids
            viewport._invalidate_mesh_visibility_cache("World building mesh isolation")
            viewport.meshVisibilityChanged.emit()
            viewport._request_render()
            self._status("Isolated selected preview meshes; Alt+H reveals all.")
        except Exception as exc:
            self._error(exc)

    def _clone(self) -> None:
        from src.core.modkit import world_building as wb
        try:
            project = self._project()
            if getattr(self.window.project, "textures", ()):
                raise ValueError("Clone a stock import without project-local texture sidecars.")
            name, accepted = QtWidgets.QInputDialog.getText(self, "Clone stock module", "New module resref")
            if not accepted:
                return
            name = name.strip().lower()
            path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save new KMAP", f"{name}.kmap", "GhostStudio map (*.kmap)")
            if not path:
                return
            wb.validate_clone_path(Path(path))
            self.ctx.run_task("Clone stock module", lambda: wb.clone_stock_kmap(project, name, Path(path)),
                              lambda result: self._status(f"Created {result.name} and source MOD. Open the map to inspect before export."))
        except Exception as exc:
            self._error(exc)


def install_world_building(window) -> WorldBuildingPanel:
    dock = QtWidgets.QDockWidget("World building", window)
    dock.setObjectName("mapStudioWorldBuildingDock")
    panel = WorldBuildingPanel(window, dock)
    dock.setWidget(panel)
    window.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, dock)
    if getattr(window, "workflow_dock", None) is not None:
        window.tabifyDockWidget(window.workflow_dock, dock)
    dock.hide()
    trigger = QtWidgets.QToolButton(window.toolbar)
    trigger.setText("World building")
    trigger.setObjectName("mapStudioWorldBuildingButton")
    trigger.setToolTip("Open the prefab, scatter, spline and grass authoring tools.")
    trigger.clicked.connect(lambda: (dock.show(), dock.raise_()))
    window.toolbar.layout().insertWidget(0, trigger)
    return panel
