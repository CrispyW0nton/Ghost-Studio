"""GhostStudio workspace page for editing model texture and lightmap UVs."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Callable

import numpy as np
from PySide6 import QtCore, QtGui, QtWidgets

from src.core.geometry.model_data import GameVersion, KotorModel, ModelNode
from src.core.geometry.vertex_space import VertexSpace
from src.core.modkit.uv_document import UvDocument
from src.core.modkit.uv_tools import UV_COMMANDS, run_uv_command, uv_tile_state
from src.gui.modkit import ui
from src.gui.modkit.context import StudioContext
from src.gui.modkit.uv_canvas import UvCanvas
from src.math.gpu_math import _matrix_from_pos_quat_np, _scene_authored_world_transform, _scene_gpu_model_matrix

Qt = QtCore.Qt
_MODES = ("vertex", "edge", "face", "island")
_TOOLS = ("move", "rotate", "scale")
_CHECKS = {
    "overlaps": "Overlapping faces", "flips": "Flipped faces", "zero_area": "Zero-area faces",
    "outside": "Outside 0–1", "stretch": "Stretch over 3×", "density": "Texel density", "missing": "Missing UVs",
}
_SELECTION = {"mode", "select", "pick", "box_select", "select_all", "select_linked", "select_issue"}


def _source_draft(model: KotorModel, selected: list[ModelNode]) -> tuple[UvDocument, dict]:
    doc = UvDocument(node for node in model.mesh_nodes() if node.faces and node.vertices)
    initial = {i for i, mesh in enumerate(doc.meshes) if any(mesh.node is node for node in selected)}
    if not initial and doc.meshes:
        initial = {next((i for i, mesh in enumerate(doc.meshes) if mesh.uv[0] is not None), 0)}
    run_uv_command(doc, "meshes", {"ids": initial})
    return doc, run_uv_command(doc, "checks", {})


class UvPage(QtWidgets.QWidget):
    def __init__(self, ctx: StudioContext, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("uvPage")
        self.ctx = ctx
        self.document: UvDocument | None = None
        self.model: KotorModel | None = None
        self._origin = ""
        self._game = "K1"
        self._report: dict = {}
        self._textures: dict[tuple[str, str], QtGui.QImage] = {}
        self._manager = None
        self._manager_checked = False
        self._draft_dirty = False
        self._busy = False

        body, header = ui.page_layout(self, "UV editor")
        header.addStretch(1)
        self.undo_button = ui.button("Undo", lambda: self._command("undo"), tip="Undo the last UV draft edit (Ctrl+Z).")
        self.redo_button = ui.button("Redo", lambda: self._command("redo"), tip="Redo a UV draft edit (Ctrl+Y).")
        header.addWidget(self.undo_button)
        header.addWidget(self.redo_button)
        self.export_button = ui.button("Export layout PNG", self._export, tip="Save the visible meshes’ 0–1 UV tile as a transparent PNG.")
        header.addWidget(self.export_button)
        self.apply_button = ui.button("Apply to model", self._apply, primary=True,
                                      tip="Commit the draft in memory. Use File > Export Binary MDL to save the model.")
        self.apply_button.setObjectName("uvApply")
        header.addWidget(self.apply_button)

        source = ui.Card("Source")
        self.source_label = ui.label("No model loaded", "heading", wrap=True)
        selected = ui.button("Selected mesh", lambda: self._load_scene(explicit=True), primary=True,
                             tip="Load the active Scene model and select the meshes picked in its viewport.")
        self.game = QtWidgets.QComboBox()
        self.game.setObjectName("uvGame")
        self.game.addItems(("K1", "K2"))
        self.game.setToolTip("Game installation to search for a model resref.")
        self.resref = ui.search("Model resref")
        self.resref.setObjectName("uvResref")
        self.resref.setToolTip("Enter a model resource name, for example PLC_bench or 001ebo1.")
        self.resref.returnPressed.connect(self._load_game)
        self.load_button = ui.button("Load game model", self._load_game, tip="Read the MDL and MDX through the resource manager.")
        source.body.addWidget(self.source_label)
        source.body.addWidget(selected)
        game_row = QtWidgets.QHBoxLayout()
        game_row.addWidget(self.game)
        game_row.addWidget(self.resref, 1)
        source.body.addLayout(game_row)
        source.body.addWidget(self.load_button)
        self.resource_hint = ui.label("", "muted", wrap=True)
        source.body.addWidget(self.resource_hint)

        meshes = ui.Card("Meshes")
        self.mesh_filter = ui.search("Filter meshes", self._filter_meshes)
        self.mesh_filter.setObjectName("uvMeshFilter")
        self.mesh_list = QtWidgets.QListWidget()
        self.mesh_list.setObjectName("uvMeshList")
        self.mesh_list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.mesh_list.setAlternatingRowColors(True)
        self.mesh_list.setToolTip("Ctrl-click to toggle meshes. Shift-click to select a range.")
        self.mesh_list.itemSelectionChanged.connect(self._choose_meshes)
        self.mesh_summary = ui.label("Load a Scene or game model.", "muted", wrap=True)
        meshes.body.addWidget(self.mesh_filter)
        meshes.body.addWidget(self.mesh_list, 1)
        meshes.body.addWidget(self.mesh_summary)
        self.left = ui.panel(source, meshes)

        self.canvas = UvCanvas()
        self.canvas.command.connect(self._command)
        self.canvas.toolChanged.connect(self._set_tool)
        self.channel = QtWidgets.QComboBox()
        self.channel.setObjectName("uvChannel")
        self.channel.addItems(("Texture (UV0)", "Lightmap (UV1)"))
        self.channel.setToolTip("Choose which UV channel to view and edit.")
        self.channel.currentIndexChanged.connect(lambda index: self._command("channel", {"channel": index}))
        self.background = QtWidgets.QComboBox()
        self.background.setObjectName("uvBackground")
        for name, key in (("Texture", "texture"), ("Checker", "checker"), ("Plain", "plain"),
                          ("Stretch heatmap", "stretch"), ("Texel density", "density")):
            self.background.addItem(name, key)
        self.background.setToolTip("Choose a texture preview, a neutral background or a diagnostic overlay.")
        self.background.currentIndexChanged.connect(self._set_background)
        self.mode = QtWidgets.QComboBox()
        self.mode.setObjectName("uvSelectionMode")
        self.mode.addItems(tuple(value.capitalize() for value in _MODES))
        self.mode.setCurrentIndex(3)
        self.mode.setToolTip("Select vertices (1), edges (2), faces (3) or islands (4).")
        self.mode.currentIndexChanged.connect(lambda index: self._command("mode", {"mode": _MODES[index]}))
        canvas_tools = ui.button_row((self.channel, self.background, self.mode,
                                      ui.button("Frame", self.canvas.frame, tip="Frame selected UVs or the entire layout (F)."),
                                      ui.button("0–1 tile", self.canvas.frame_tile, tip="Return to the unit UV tile.")))
        self.view_note = ui.label("", "muted", wrap=True)
        self.work = QtWidgets.QStackedWidget()
        self.empty_source = ui.empty_state("No model loaded", "Choose Selected mesh or load a game model by resref.")
        self.empty_mesh = ui.empty_state("No mesh selected", "Select one or more meshes in the list.")
        self.empty_uv = ui.empty_state("No UVs in this channel", "Use a projection or Auto unwrap to create this channel.")
        for widget in (self.empty_source, self.empty_mesh, self.empty_uv, self.canvas):
            self.work.addWidget(widget)
        centre = ui.panel(canvas_tools, self.view_note, self.work, title="UV layout")

        inspector = QtWidgets.QWidget()
        inspector_layout = QtWidgets.QVBoxLayout(inspector)
        inspector_layout.setContentsMargins(0, 0, 0, 0)
        inspector_layout.addWidget(self._transform_card())
        inspector_layout.addWidget(self._checks_card())
        inspector_layout.addWidget(self._tools_card())
        inspector_layout.addStretch(1)
        self.inspector = QtWidgets.QScrollArea()
        self.inspector.setObjectName("uvInspector")
        self.inspector.setWidgetResizable(True)
        self.inspector.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.inspector.setWidget(inspector)
        self.split = ui.splitter(self.left, centre, self.inspector, sizes=(248, 842, 370))
        self.split.setObjectName("uvWorkspaceSplitter")
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setStretchFactor(2, 0)
        body.addWidget(self.split, 1)
        self._set_background()
        self._set_tool("move")
        self._update_controls()

    @staticmethod
    def _spin(value: float, low: float, high: float, tip: str, step: float = 0.1) -> QtWidgets.QDoubleSpinBox:
        spin = QtWidgets.QDoubleSpinBox()
        spin.setRange(low, high)
        spin.setDecimals(4)
        spin.setSingleStep(step)
        spin.setValue(value)
        spin.setToolTip(tip)
        return spin

    def _transform_card(self) -> ui.Card:
        card = ui.Card("Transform")
        self.tool = QtWidgets.QComboBox()
        self.tool.setObjectName("uvTransformMode")
        self.tool.addItems(("Move (W)", "Rotate (E)", "Scale (R)"))
        self.tool.setToolTip("Choose which transform the canvas handles and numeric fields apply.")
        self.tool.currentIndexChanged.connect(lambda i: self._set_tool(_TOOLS[i]))
        self.snap = QtWidgets.QComboBox()
        self.snap.addItems(("Off", "Grid", "Pixel"))
        self.snap.setToolTip("Round the result to grid lines or texture pixels. Unresolved textures use 1024 × 1024.")
        self.grid = self._spin(0.125, 1 / 256, 1.0, "Grid spacing in UV units.", 0.03125)
        self.snap.currentIndexChanged.connect(self._snap_changed)
        self.grid.valueChanged.connect(self._snap_changed)
        self.fields = QtWidgets.QFormLayout()
        self.first_value = self._spin(0.0, -10000, 10000, "U offset, angle in degrees or U scale factor.")
        self.second_value = self._spin(0.0, -10000, 10000, "V offset or V scale factor.")
        self.fields.addRow("U", self.first_value)
        self.fields.addRow("V", self.second_value)
        self.fields.addRow("Snap", self.snap)
        self.fields.addRow("Grid spacing", self.grid)
        self.constrain = QtWidgets.QCheckBox("Constrain")
        self.constrain.setToolTip("Lock to the stronger axis, round angle to 15° or scale uniformly. Hold Shift during a handle drag.")
        card.body.addWidget(self.tool)
        card.body.addLayout(self.fields)
        card.body.addWidget(ui.button_row((self.constrain, ui.button("Transform", self._numeric, primary=True,
                                                                     tip="Apply the numeric transform to selected UVs."))))
        return card

    def _checks_card(self) -> ui.Card:
        card = ui.Card("Checks")
        self.checks_table = ui.table(("Check", "Result"))
        self.checks_table.setObjectName("uvChecks")
        self.checks_table.setToolTip("Click a check to select its affected faces. Texel density selects the minimum and maximum faces.")
        self.checks_table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        for column, key in enumerate(_CHECKS):
            self.checks_table.insertRow(column)
        height = self.checks_table.horizontalHeader().sizeHint().height() + self.checks_table.verticalHeader().defaultSectionSize() * len(_CHECKS)
        self.checks_table.setMinimumHeight(height + self.checks_table.frameWidth() * 2)
        self.checks_table.cellClicked.connect(self._select_issue)
        card.body.addWidget(self.checks_table)
        self._fill_checks()
        return card

    def _tools_card(self) -> ui.Card:
        card = ui.Card("Edit UVs")
        selected = (ui.button("Select all", lambda: self._command("select_all"), tip="Select all elements in the current mode (A)."),
                    ui.button("Linked", lambda: self._command("select_linked"), tip="Expand the current selection to complete islands (L)."))
        card.body.addWidget(ui.button_row(selected))
        targets = QtWidgets.QComboBox()
        for name, command, target in (("Left", "align", "left"), ("Right", "align", "right"),
                                      ("Top", "align", "top"), ("Bottom", "align", "bottom"),
                                      ("Centre U", "align", "centre_u"), ("Centre V", "align", "centre_v"),
                                      ("Distribute U", "distribute", "u"), ("Distribute V", "distribute", "v")):
            targets.addItem(name, (command, target))
        targets.setToolTip("Align selected elements or space three or more islands evenly along U or V.")
        card.body.addWidget(ui.button_row((targets, ui.button("Arrange", lambda: self._command(targets.currentData()[0], {"target": targets.currentData()[1]}),
                                                               tip="Apply the chosen alignment or distribution."))))
        actions = (
            ("flip_u", "Mirror the selection around its U centre."), ("flip_v", "Mirror the selection around its V centre."),
            ("rotate_90", "Rotate around the selection centre."), ("straighten", "Fit selected edge vertices to a straight line."),
            ("match_density", "Scale selected islands to the median texel density."),
            ("cut", "Split selected shared edges, copying all vertex channels."),
            ("sew", "Join boundary edges with matching 3D endpoints."),
            ("pin", "Keep selected UV vertices fixed during edits."), ("unpin", "Release selected pins."),
            ("relax", "Smooth the interior of affected islands with the boundary and pins fixed."),
            ("unfold", "Conformally unfold affected islands using their pins as anchors."),
        )
        card.body.addWidget(ui.button_row(ui.button(UV_COMMANDS[key]["label"], lambda key=key: self._command(key), tip=tip)
                                          for key, tip in actions))
        self.projection = QtWidgets.QComboBox()
        for key in ("planar", "box", "cylinder", "camera"):
            self.projection.addItem(UV_COMMANDS[key]["label"], key)
        self.projection.setToolTip("Project selected faces, or the entire chosen mesh if no faces are selected.")
        card.body.addWidget(ui.button_row((self.projection, ui.button("Project", self._project,
                                                                    tip="Create or replace UVs using the selected projection."))))
        self.margin = self._spin(0.01, 0, 0.24, "Spacing in UV units between packed islands.", 0.005)
        form = QtWidgets.QFormLayout()
        form.addRow("Pack margin", self.margin)
        card.body.addLayout(form)
        card.body.addWidget(ui.button_row((
            ui.button("Auto unwrap", lambda: self._command("auto_unwrap", {"margin": self.margin.value()}),
                      tip="Generate and pack new charts from mesh geometry using xatlas."),
            ui.button("Pack islands", lambda: self._command("pack", {"margin": self.margin.value()}),
                      tip="Repack selected islands. With no selection, pack all visible islands."),
            ui.button("Reset draft", self._reset, tip="Restore both UV channels and the original draft topology for chosen meshes."),
        )))
        return card

    def _set_tool(self, tool: str) -> None:
        changed = self.canvas.tool != tool
        self.canvas.tool = tool
        with QtCore.QSignalBlocker(self.tool):
            self.tool.setCurrentIndex(_TOOLS.index(tool))
        self.fields.labelForField(self.first_value).setText("Angle (°)" if tool == "rotate" else "U")
        self.fields.setRowVisible(self.second_value, tool != "rotate")
        if changed:
            self.first_value.setValue(1.0 if tool == "scale" else 0.0)
            self.second_value.setValue(1.0 if tool == "scale" else 0.0)
        self.canvas.update()

    def _snap_changed(self, *_: object) -> None:
        self.canvas.snap = self.snap.currentText().lower()
        self.canvas.grid_step = self.grid.value()
        self.canvas.update()

    def _numeric(self) -> None:
        value = self.first_value.value()
        self._command(self.canvas.tool, {"u": value, "v": self.second_value.value(), "degrees": value,
                                         "snap": self.canvas.snap, "step": self.grid.value(),
                                         "constrain": self.constrain.isChecked()})

    def _filter_meshes(self, text: str) -> None:
        for row in range(self.mesh_list.count()):
            item = self.mesh_list.item(row)
            item.setHidden(text.casefold() not in item.text().casefold())

    def _choose_meshes(self) -> None:
        ids = [item.data(Qt.ItemDataRole.UserRole) for item in self.mesh_list.selectedItems()]
        self._command("meshes", {"ids": ids})

    def _scene_model(self) -> KotorModel | None:
        main = self.ctx.main_window
        active = getattr(main, "_active_viewport_model", None)
        return getattr(main, "_current_model", None) or (active() if callable(active) else None)

    def _scene_selection(self, model: KotorModel) -> list[ModelNode]:
        viewport = getattr(self.ctx.main_window, "viewport", None)
        selected = list(getattr(viewport, "_selected_meshes", ()) or ())
        source = {getattr(node, "_gr_source_dfs_index", i): node for i, node in enumerate(model.all_nodes())}
        nodes = []
        for node in selected:
            if any(node is candidate for candidate in source.values()):
                nodes.append(node)
            elif getattr(node, "_gr_source_model_id", None) == id(model):
                match = source.get(getattr(node, "_gr_source_dfs_index", None))
                if match is not None:
                    nodes.append(match)
        return nodes

    def on_shown(self) -> None:
        if not self._busy and (not self._manager_checked or self._manager is None):
            def install(manager: object) -> None:
                self._manager, self._manager_checked = manager, True
                self._refresh_texture()
                self._show_scene_source()
                self._update_controls()

            self._run("Finding game resources", self.ctx.resource_manager, install)
            return
        self._show_scene_source()

    def _show_scene_source(self) -> None:
        self._update_controls()
        if not self._busy and not self._draft_dirty and (not self._origin or self._origin == "Scene"):
            model = self._scene_model()
            if model is not None and model is not self.model:
                self._load_scene(explicit=False)

    def _replace_allowed(self) -> bool:
        if not self._draft_dirty:
            return True
        return QtWidgets.QMessageBox.question(self, "Discard UV draft?", "Load a new source and discard unapplied UV changes?") == QtWidgets.QMessageBox.StandardButton.Yes

    def _load_scene(self, *, explicit: bool) -> None:
        if self._busy:
            return
        model = self._scene_model()
        if model is None:
            if explicit:
                self.ctx.toast("Open a model in Scene first.", "info")
            return
        if not self._replace_allowed():
            return
        game = "K2" if model.game_version == GameVersion.K2 else "K1"
        selected = self._scene_selection(model)
        self._run("Reading Scene meshes", lambda: (model, *_source_draft(model, selected)),
                  lambda data: self._install(data, "Scene", game))

    def _load_game(self) -> None:
        manager = self._manager
        if self._busy or manager is None:
            return
        resref = self.resref.text().strip().lower().removesuffix(".mdl")
        game = self.game.currentText()
        if not re.fullmatch(r"[a-z0-9_\-]{1,16}", resref):
            self.ctx.toast("Enter a KOTOR model resref of 1–16 letters, digits, underscores or hyphens.", "error")
            return
        if not self._replace_allowed():
            return

        def load() -> tuple:
            from src.core.game.kotor_loader import load_model_from_bytes

            mdl, mdx = manager.get_mdl(resref, game), manager.get_mdx(resref, game)
            if not mdl or not mdx:
                raise ValueError(f"{game}:{resref} needs both an MDL and an MDX resource.")
            model = load_model_from_bytes(mdl, mdx, game_version=GameVersion.K2 if game == "K2" else GameVersion.K1)
            if model is None:
                raise ValueError(f"Could not load {game}:{resref}.")
            return model, *_source_draft(model, [])

        self._run(f"Loading {game}:{resref}", load, lambda data: self._install(data, f"{game}:{resref}", game))

    def _install(self, data: tuple, origin: str, game: str) -> None:
        self.model, self.document, self._report = data
        self._origin, self._game = origin, game
        self._draft_dirty = False
        self._textures.clear()
        self.source_label.setText(f"{self.model.name}  ·  {origin}")
        with QtCore.QSignalBlocker(self.channel), QtCore.QSignalBlocker(self.mode), QtCore.QSignalBlocker(self.mesh_list):
            self.channel.setCurrentIndex(self.document.channel)
            self.mode.setCurrentIndex(_MODES.index(self.document.mode))
            self.mesh_list.clear()
            for i, mesh in enumerate(self.document.meshes):
                item = QtWidgets.QListWidgetItem(mesh.node.name, self.mesh_list)
                item.setData(Qt.ItemDataRole.UserRole, i)
                channels = ", ".join(f"UV{j}" for j, uv in enumerate(mesh.uv) if uv is not None) or "No UVs"
                item.setToolTip(f"{len(mesh.faces):,} triangles · {channels}")
                item.setSelected(i in self.document.active)
        self._filter_meshes(self.mesh_filter.text())
        self._refresh_view()
        self._frame_source()
        self._set_background()
        self._update_controls()
        self._refresh_texture()

    def _texture_names(self) -> dict[int, str]:
        doc = self.document
        if doc is None:
            return {}
        names = {i: str(doc.meshes[i].node.texture if doc.channel == 0 else doc.meshes[i].node.lightmap).strip()
                 for i in sorted(doc.active)}
        return {i: n for i, n in names.items() if n and n.casefold() not in ("null", "none", "*")}

    def _missing_textures(self) -> list[str]:
        return [name for name in dict.fromkeys(self._texture_names().values()) if (self._game, name.casefold()) not in self._textures]

    @staticmethod
    def _read_images(manager, game: str, names: list[str]) -> dict[str, QtGui.QImage]:
        from src.core.assets.resource_manager import _decode_texture

        result = {}
        for name in names:
            raw = manager.get_texture(name, game)
            image = _decode_texture(raw) if raw else None
            if image is None:
                result[name] = QtGui.QImage()
            else:
                image = image.convert("RGBA")
                qimage = QtGui.QImage(image.tobytes(), image.width, image.height, image.width * 4, QtGui.QImage.Format.Format_RGBA8888)
                result[name] = qimage.mirrored(False, True)
        return result

    def _refresh_texture(self) -> None:
        manager = self._manager
        missing = self._missing_textures()
        if self.document is None or self._busy or not missing or manager is None:
            return
        doc = self.document
        game = self._game
        names = self._texture_names()
        existing = dict(self._textures)

        def load() -> tuple[dict, dict]:
            images = self._read_images(manager, game, missing)
            for i, name in names.items():
                image = images.get(name) or existing.get((game, name.casefold()))
                if image is not None and not image.isNull():
                    doc.meshes[i].resolution[doc.channel] = image.width(), image.height()
            return images, run_uv_command(doc, "checks", {})

        def done(data: tuple[dict, dict]) -> None:
            images, self._report = data
            self._textures.update({(game, name.casefold()): image for name, image in images.items()})
            self._refresh_view()

        self._run("Resolving UV textures", load, done)

    def _apply_cached_resolutions(self) -> None:
        doc = self.document
        for i, name in self._texture_names().items():
            image = self._textures.get((self._game, name.casefold()))
            if image is not None and not image.isNull():
                doc.meshes[i].resolution[doc.channel] = image.width(), image.height()

    def _set_background(self, *_: object) -> None:
        kind = self.background.currentData()
        if self.document is not None:
            kind = run_uv_command(self.document, "background", {"mode": kind})["background"]
        self.canvas.background = kind
        self._update_background_caption()
        self.canvas.update()

    def _update_background_caption(self) -> None:
        names = list(dict.fromkeys(self._texture_names().values()))
        preview = next(((name, self._textures[(self._game, name.casefold())]) for name in names
                        if (self._game, name.casefold()) in self._textures
                        and not self._textures[(self._game, name.casefold())].isNull()), None)
        self.canvas.image = preview[1] if preview else QtGui.QImage()
        kind = self.canvas.background
        if kind == "stretch":
            note = "Stretch heatmap · green near 1×, red at high distortion"
        elif kind == "density":
            note = "Texel density · blue to red across the measured range"
        elif kind == "texture" and preview:
            name, image = preview
            note = f"{name} · {image.width()} × {image.height()}" + (" · First available texture" if len(names) > 1 else "")
        elif kind == "texture" and names:
            note = f"{names[0]} · Preview unavailable. Using checker."
        else:
            note = "0–1 UV tile · Wheel zooms, middle-drag pans"
        if self.document and self.document.active and self._tile_state == "outside":
            note = "UVs outside 0–1 · F frames the layout · 0–1 tile returns to the texture"
        self.view_note.setText(note if self.document and self.document.active else "")

    def _fill_checks(self) -> None:
        issues = self._report.get("issues", {})
        density = self._report.get("density_range")
        rows = []
        for key, title in _CHECKS.items():
            value = len(issues[key]) if key in issues else "—"
            if key == "density":
                value = f"{density[0]:,.1f}–{density[1]:,.1f} px/unit" if density else "—"
            rows.append((title, value))
        ui.fill_table(self.checks_table, rows)

    def _select_issue(self, row: int, _column: int) -> None:
        key = tuple(_CHECKS)[row]
        faces = self._report.get("issues", {}).get(key, [])
        if faces:
            self._command("select_issue", {"faces": faces}, frame=key != "missing")

    def _frame_source(self) -> None:
        if self._tile_state == "outside":
            self.canvas.frame()
        else:
            self.canvas.frame_tile()

    def _refresh_view(self) -> None:
        doc = self.document
        self._fill_checks()
        self._tile_state = uv_tile_state(doc) if doc is not None else "missing"
        self.canvas.set_document(doc, self._report)
        self._update_background_caption()
        if doc is None:
            self.work.setCurrentWidget(self.empty_source)
        elif not doc.active:
            self.work.setCurrentWidget(self.empty_mesh)
        else:
            self.work.setCurrentWidget(self.empty_uv if self._tile_state == "missing" else self.canvas)
        self._update_summary()

    def _update_summary(self) -> None:
        doc = self.document
        if doc is None:
            return
        vertices = sum(len(doc.selected_vertices(i)) for i in doc.active)
        self.mesh_summary.setText(f"{len(doc.active)} of {len(doc.meshes)} meshes · {vertices:,} UVs selected")

    def _update_controls(self) -> None:
        has_source = self.document is not None
        has_meshes = has_source and bool(self.document.active)
        self.split.setEnabled(not self._busy)
        self.inspector.setEnabled(has_meshes and not self._busy)
        available = self._manager is not None
        self.load_button.setEnabled(available)
        self.resource_hint.setText("Configure a game installation to browse stock models.")
        self.resource_hint.setVisible(self._manager_checked and not available)
        self.apply_button.setEnabled(has_source and self._draft_dirty and not self._busy)
        self.export_button.setEnabled(has_meshes and not self._busy)
        self.undo_button.setEnabled(has_source and bool(self.document.undo) and not self._busy)
        self.redo_button.setEnabled(has_source and bool(self.document.redo) and not self._busy)

    def _run(self, label: str, task: Callable, callback: Callable) -> None:
        self._busy = True
        self._update_controls()

        def done(result: object) -> None:
            self._busy = False
            self._update_controls()
            callback(result)

        def failed(error: str) -> None:
            self._busy = False
            self._update_controls()
            self.ctx.toast(error, "error")

        self.ctx.run_task(label, task, done, failed)

    def _command(self, key: str, params: dict | None = None, *, frame: bool = False) -> None:
        doc = self.document
        if doc is None or self._busy:
            return
        params = params or {}
        if key in _SELECTION:
            run_uv_command(doc, key, params)
            with QtCore.QSignalBlocker(self.mode):
                self.mode.setCurrentIndex(_MODES.index(doc.mode))
            self.canvas.update_selection()
            self._update_summary()
            if frame:
                self.canvas.frame()
            return

        def task() -> tuple[dict, dict]:
            result = run_uv_command(doc, key, params)
            self._apply_cached_resolutions()
            return result, run_uv_command(doc, "checks", {})

        def done(data: tuple[dict, dict]) -> None:
            _, self._report = data
            if key not in ("channel", "meshes", "pin", "unpin", "export_png"):
                self._draft_dirty = True
            self._refresh_view()
            self._update_controls()
            if key in ("channel", "meshes"):
                self._frame_source()
                self._refresh_texture()

        self._run(UV_COMMANDS[key]["label"], task, done)

    def _project(self) -> None:
        kind = self.projection.currentData()
        if kind != "camera":
            self._command(kind)
            return
        viewport = getattr(self.ctx.main_window, "viewport", None)
        camera = getattr(viewport, "camera", None)
        if camera is None or self.model is not self._scene_model():
            self.ctx.toast("Open and frame this model in Scene before projecting from its camera.", "error")
            return
        right, up, forward, eye = camera._view_matrix()
        canvas = viewport.canvas
        aspect = max(canvas.width(), 1) / max(canvas.height(), 1)
        fov = 1 / math.tan(math.radians(camera.fov) / 2)
        axes = np.asarray((right, up, forward))
        view = np.column_stack((axes, -axes @ eye))
        projection = np.vstack((view[0] * (fov / aspect), view[1] * fov, view[2], view[2]))
        matrices = {}
        viewport_nodes = getattr(viewport.model, "all_nodes", lambda: ())()
        selected_object = getattr(self.ctx.main_window, "_selected_scene_model_object", lambda: None)()
        object_id = getattr(selected_object, "id", None)
        copies = {getattr(node, "_gr_source_dfs_index", -1): node for node in viewport_nodes
                  if getattr(node, "_gr_source_model_id", None) == id(self.model)
                  and (object_id is None or node.__dict__.get("_gr_scene_object_id") == object_id)}
        source_ids = {id(node): getattr(node, "_gr_source_dfs_index", i) for i, node in enumerate(self.model.all_nodes())}
        for i in self.document.active:
            node = self.document.meshes[i].node
            related = copies.get(source_ids[id(node)], node)
            matrix = np.eye(4)
            if related.vertex_space == VertexSpace.NODE_LOCAL:
                position, rotation = _scene_authored_world_transform(related) or related.world_transform()
                matrix = _matrix_from_pos_quat_np(position, rotation)
            placement = _scene_gpu_model_matrix(related)
            if placement is not None:
                matrix = placement @ matrix
            matrices[i] = (projection @ matrix).tolist()
        self._command("camera", {"matrices": matrices})

    def _reset(self) -> None:
        answer = QtWidgets.QMessageBox.question(self, "Reset UV draft?", "Restore the loaded UVs and topology for the chosen meshes?")
        if answer == QtWidgets.QMessageBox.StandardButton.Yes:
            self._command("reset")

    def _protected_output(self, path: Path) -> bool:
        installs = [self._manager.game_dir(game) for game in ("K1", "K2")] if self._manager is not None else []
        path = path.resolve()
        return any(path.is_relative_to(Path(root).resolve()) for root in installs if root) or any(
            part.casefold() in ("saves", "cloudsaves", "currentgame", "quicksave") for part in path.parts[:-1])

    def _export(self) -> None:
        if self.document is None:
            return
        suggestion = self.ctx.app_root / "Saved" / f"{self.model.name}_uv{self.document.channel}.png"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export UV layout", str(suggestion), "PNG image (*.png)",
                                                        options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        target = Path(path)
        if self._protected_output(target):
            self.ctx.toast("Choose a folder outside game installations and save directories.", "error")
            return
        doc = self.document
        self._run("Exporting UV layout", lambda: run_uv_command(doc, "export_png", {"path": str(target)}),
                  lambda result: self.ctx.toast(f"Exported {result['faces']:,} UV faces to {target.name}.", "success"))

    def _apply(self) -> None:
        if self.document is None or self._busy:
            return
        main = self.ctx.main_window
        detached = self._origin != "Scene"
        add_model = getattr(main, "_add_loaded_model_to_scene", None)
        if not detached and self.model is not self._scene_model():
            self.ctx.toast("Select the source model in Scene again before applying this UV draft.", "error")
            return
        message = "Apply the UV draft to the loaded model?"
        if detached and callable(add_model):
            message = "Apply the UV draft and add this model to Scene for MDL export?"
        if QtWidgets.QMessageBox.question(self, "Apply UV changes?", message) != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        document = self.document
        self._run("Preparing model UVs", lambda: run_uv_command(document, "apply", {"prepare": True}), self._commit)

    def _commit(self, prepared: dict) -> None:
        main = self.ctx.main_window
        detached = self._origin != "Scene"
        add_model = getattr(main, "_add_loaded_model_to_scene", None)
        if not detached and self.model is not self._scene_model():
            self.ctx.toast("The active Scene model changed while preparing UVs.", "error")
            return
        try:
            result = run_uv_command(self.document, "apply", prepared)
            if result["meshes"]:
                from src.adapters.rendering.moderngl_resources import clear_prebuilt_static_gpu_model_data

                clear_prebuilt_static_gpu_model_data(self.model)
            if detached and result["meshes"] and callable(add_model):
                instance = add_model(self.model, self._origin, clear_scene=False)
                main._current_model = self.model
                activate = getattr(main, "_activate_scene_object_model", None)
                if instance is not None and callable(activate):
                    activate(instance)
                self._origin = "Scene"
                self.source_label.setText(f"{self.model.name}  ·  Scene")
            refresh = getattr(main, "_refresh_scene_view", None)
            if result["meshes"] and self._origin == "Scene" and callable(refresh):
                refresh()
        except (ValueError, OSError, RuntimeError) as exc:
            self.ctx.toast(str(exc), "error")
            return
        self._draft_dirty = False
        self._update_controls()
        count = result["meshes"]
        self.ctx.toast(f"Applied UVs to {count} meshes. Use File > Export Binary MDL to save." if count else "No UV changes to apply.",
                       "success" if count else "info")
