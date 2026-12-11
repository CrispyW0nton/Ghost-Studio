"""Map Studio's working layout: one row of steps, one panel for the current step.

The window builds every tool; this arranges them so only the current step's tools show.
Anything moved out of sight stays reachable from the More menu and the tool search.
"""

from __future__ import annotations

from typing import NamedTuple

from PySide6 import QtCore, QtGui, QtWidgets

from src.core.modules.map_studio_modeling_shelf import map_studio_modeling_shelf_command
from src.gui.modkit import ui
from src.gui.panels.module_editor.map_studio_modeling_shelf import MapStudioModelingShelfButton


class Step(NamedTuple):
    key: str
    label: str
    hint: str
    mode: str  # the window's edit mode
    page: str  # window attribute of the step's panel
    section: str = ""  # Build panel section


STEPS = (
    Step("rooms", "Rooms", "Pick a style, draw a room, then add doors. Drag walls to resize.", "Object", "builder_tab", "room"),
    Step("model", "Model", "Click a face, edge or corner in the view, then choose a tool.", "Multi-Component", "model_panel"),
    Step("terrain", "Terrain", "Add a ground patch, then drag on it to sculpt.", "Terrain", "builder_tab", "terrain"),
    Step("paint", "Paint", "Choose a texture, then paint it onto the surfaces you can see.", "Texture Paint", "texture_paint_tab"),
    Step("objects", "Objects", "Drag a creature, door or prop from the list onto the level.", "Placement", "placement_tab"),
    Step("light", "Light", "Set the sun and fog, add room lights, then bake.", "Object", "environment_tab"),
    Step("sky", "Sky", "Choose a sky, or turn your own panorama into one.", "Object", "builder_tab", "skybox"),
    Step("walk", "Walkmesh", "Check where the player can walk, and paint the exceptions.", "Walkmesh", "walkmesh_tab"),
    Step("scripts", "Scripts", "Choose the scripts that run when the player enters, fights or leaves.", "Object", "blueprints_tab"),
    Step("export", "Export", "", "Export", ""),
)
BY_KEY = {step.key: step for step in STEPS}

MODEL_TOOLS = (
    ("Shape", ("extrude", "bevel", "bridge", "insert_edge_loop", "multi_cut", "fill_hole", "make_hole", "boolean_difference")),
    ("Join", ("combine", "separate", "merge", "target_weld", "connect_components")),
    ("Deform", ("mirror", "bend", "lattice", "wrap", "shrink_wrap")),
    ("Surface", ("reverse_normals", "soften_edges", "harden_edges")),
    ("Select", ("select_triangles", "select_quads", "contained_faces")),
    ("Object", ("duplicate_special_options", "reset_transform", "center_pivot", "zero_pivot", "freeze_transform", "delete_history")),
    ("Redraw", ("make_live", "quad_draw")),
)
SHORT_NAMES = {
    "reset_transform": "Reset position",
    "freeze_transform": "Freeze position",
    "duplicate_special_options": "Duplicate…",
    "boolean_difference": "Subtract",
    "insert_edge_loop": "Edge loop",
    "contained_faces": "Faces inside",
    "select_triangles": "Triangles",
    "select_quads": "Quads",
    "reverse_normals": "Flip faces",
    "connect_components": "Connect",
}


class ModelPanel(QtWidgets.QWidget):
    """The modeling tools by name, grouped by what they do."""

    def __init__(self, window) -> None:
        super().__init__()
        self.setObjectName("mapStudioModelPanel")
        column = QtWidgets.QVBoxLayout(self)
        column.setContentsMargins(8, 4, 8, 8)
        column.setSpacing(4)
        column.addWidget(ui.label("SELECT BY", "eyebrow"))
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(4)
        modes = QtWidgets.QButtonGroup(self)
        for text, mode in (("Any", "Multi-Component"), ("Object", "Object"), ("Face", "Face"), ("Edge", "Edge"), ("Corner", "Vertex")):
            button = ui.button(text, lambda m=mode: window.map_layout.select_by(m))
            button.setCheckable(True)
            button.setChecked(mode == "Multi-Component")
            modes.addButton(button)
            row.addWidget(button, 1)
        column.addLayout(row)
        for title, keys in MODEL_TOOLS:
            column.addSpacing(6)
            column.addWidget(ui.label(title.upper(), "eyebrow"))
            grid = QtWidgets.QGridLayout()
            grid.setSpacing(3)
            for index, key in enumerate(keys):
                command = map_studio_modeling_shelf_command(key)
                button = MapStudioModelingShelfButton(command, self)
                button.setObjectName(f"mapStudioStepTool_{key}")
                button.setText(SHORT_NAMES.get(key, command.label))
                button.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                button.setIconSize(QtCore.QSize(20, 20))
                button.setMinimumSize(0, 30)
                button.setMaximumSize(16777215, 30)
                button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
                button.commandRequested.connect(window._run_map_studio_viewport_modeling_command)
                button.optionsRequested.connect(window._open_map_studio_modeling_tool_options)
                grid.addWidget(button, index // 2, index % 2)
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            column.addLayout(grid)
        column.addStretch(1)


class MapLayout(QtCore.QObject):
    def __init__(self, window) -> None:
        super().__init__(window)
        self.window = window
        self._busy = False
        self._build_step_panel()
        self._build_inspector()
        self._build_toolbar()
        self._build_view_bar()
        self._build_start_banner()
        self.place_docks()
        window.workflow_tabs.currentChanged.connect(lambda _index: self._follow())
        window.builder_tab.buildSectionTabs.currentChanged.connect(lambda _index: self._follow())
        self._show_step(BY_KEY["rooms"])

    # ── Building ──────────────────────────────────────────────────────────

    def _build_step_panel(self) -> None:
        window = self.window
        window.model_panel = ModelPanel(window)
        window.workflow_tabs.addTab(window.model_panel, "Model")
        window.workflow_selector.addItem("Model")
        window.workflow_selector_row.hide()
        window.builder_tab.buildSectionTabs.tabBar().hide()
        window.builder_tab.startHereGroup.hide()
        # The step hint says what to do; these paragraphs repeated it.
        builder = window.builder_tab
        for widget in (
            builder.buildingGuideLabel,
            builder.buildingWorkflowStepsLabel,
            builder.findChild(QtWidgets.QLabel, "mapStudioEnvironmentKitGuideLabel"),
        ):
            if widget is not None:
                widget.hide()
        self.hint = ui.label("", "muted", wrap=True)
        self.hint.setContentsMargins(10, 6, 10, 4)
        window.workflow_dock.widget().layout().insertWidget(0, self.hint)

    def _build_inspector(self) -> None:
        """Outliner above properties, so the left side belongs to the current step."""
        window = self.window
        layout = window.right_inspector_rail.layout()
        layout.removeWidget(window.right_tabs_scroll)
        rail = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        rail.setObjectName("mapStudioInspectorSplitter")
        rail.setChildrenCollapsible(False)
        rail.addWidget(window.left_tabs)
        rail.addWidget(window.right_tabs_scroll)
        rail.setSizes([340, 480])
        layout.addWidget(rail)
        window.left_authoring_rail.hide()
        window.right_tabs.setTabText(window.right_tabs.indexOf(window.pie_context_panel), "Play test")

    def _build_toolbar(self) -> None:
        window = self.window
        bar = window.toolbar
        row = bar.layout()
        for button in bar.findChildren(QtWidgets.QToolButton, "mapStudioWorldBuildingButton"):
            button.hide()
        for key in ("new", "open"):
            bar.buttons[key].hide()
        bar.selection_mode.hide()

        self.steps = QtWidgets.QTabBar()
        self.steps.setObjectName("WorkspaceTabs")
        self.steps.setAccessibleName("Map Studio steps")
        self.steps.setDrawBase(False)
        self.steps.setExpanding(False)
        self.steps.setElideMode(QtCore.Qt.TextElideMode.ElideNone)
        for step in STEPS:
            self.steps.setTabToolTip(self.steps.addTab(step.label), step.hint or "Check, package and test the module.")
        self.steps.tabBarClicked.connect(lambda index: self.go(STEPS[index].key) if index >= 0 else None)

        more = QtWidgets.QToolButton()
        more.setText("More ▾")
        more.setObjectName("mapStudioMoreButton")
        more.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        more.setMenu(self._more_menu(more))

        finder = window.map_studio_command_search_combo
        finder.setMinimumWidth(190)
        finder.setCurrentIndex(-1)
        finder.lineEdit().setPlaceholderText("Find a tool  (Ctrl+K)")
        finder.activated.connect(lambda _index: self._run_found_tool())

        for text, tip, key in (("validate", "", "Check"), ("build", "", "Build mod")):
            bar.buttons[text].setText(key)
            bar.buttons[text].setProperty("_gr_full_text", key)
        bar.buttons["validate"].setToolTip("Look for anything that would stop the level working in the game.")
        bar.buttons["build"].setToolTip("Write the finished module files.")

        row.insertWidget(0, self.steps)
        row.insertWidget(1, more)
        row.insertStretch(2, 1)
        row.insertWidget(3, finder)
        row.insertWidget(4, self._history_button(window.undo_action, "Undo", "Ctrl+Z"))
        row.insertWidget(5, self._history_button(window.redo_action, "Redo", "Ctrl+Y"))
        bar.setProperty("_gr_overflow_min_width", 0)
        window.map_studio_tool_belt_tabs.hide()

    @staticmethod
    def _history_button(action: QtGui.QAction, text: str, keys: str) -> QtWidgets.QToolButton:
        button = QtWidgets.QToolButton()
        button.setText(text)

        def sync() -> None:
            button.setEnabled(action.isEnabled())
            button.setToolTip(f"{action.text()} ({keys})")

        action.changed.connect(sync)
        button.clicked.connect(lambda _checked=False: action.trigger())
        sync()
        return button

    def _more_menu(self, parent: QtWidgets.QWidget) -> QtWidgets.QMenu:
        window = self.window
        menu = QtWidgets.QMenu(parent)
        world = window.findChild(QtWidgets.QDockWidget, "mapStudioWorldBuildingDock")
        menu.addAction("Prefabs, scatter, paths and grass", lambda: (world.show(), world.raise_()))
        menu.addAction("Room list and connections", lambda: self._page(window.rooms_tab, "Room list"))
        menu.addAction("Port from the other game", lambda: self._page(window.porter_tab, "Port"))
        menu.addAction("Unreal pipeline", lambda: self._page(window.unreal_pipeline_tab, "Unreal"))
        menu.addSeparator()
        shelf = window.viewport_panel.viewport.viewport_map_studio_modeling_tabs
        shelf.hide()
        spatial = window.builder_tab.findChild(QtWidgets.QGroupBox, "mapStudioSpatialIntentGroup")
        spatial.hide()
        for text, widget in (
            ("Spatial plan (rooms)", spatial),
            ("Modeling icon shelf", shelf),
            ("Tool belt", window.map_studio_tool_belt_tabs),
            ("Placement table", window.viewport_panel.scene_table),
        ):
            toggle = QtGui.QAction(text, window)
            toggle.setCheckable(True)
            toggle.toggled.connect(widget.setVisible)
            menu.addAction(toggle)
            window.view_menu.insertAction(window.reset_layout_action, toggle)
        menu.addAction(window.validation_action)
        return menu

    def _build_view_bar(self) -> None:
        """One thin row above the view: move tools left, view options right."""
        window = self.window
        panel = window.viewport_panel
        row = panel.viewport_toolbar
        panel.translate_gizmo_button.setText("Move")
        panel.focus_button.setText("Frame")
        panel.focus_button.setToolTip("Centre the view on the selection (F).")
        panel.terrain_brush_box.hide()
        for widget in (panel.snap_box, panel.grid_box, panel.focus_button):
            row.removeWidget(widget)
        for widget in (panel.snap_box, panel.grid_box, panel.focus_button):
            row.insertWidget(row.count() - 1, widget)
        # The status text shares this row, so it never pushes the view down.
        panel.marker_summary_label.parentWidget().layout().removeWidget(panel.marker_summary_label)
        panel.marker_summary_label.setWordWrap(False)
        panel.marker_summary_label.setProperty("msRole", "muted")
        panel.marker_summary_label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        row.addWidget(panel.marker_summary_label, 100)
        row.addWidget(window.toolbar.view_mode)
        row.addWidget(window.toolbar.show_skybox)
        panel.scene_table.hide()

    def _build_start_banner(self) -> None:
        window = self.window
        self.banner = QtWidgets.QFrame()
        self.banner.setObjectName("MsCard")
        row = QtWidgets.QHBoxLayout(self.banner)
        row.setContentsMargins(14, 8, 14, 8)
        row.addWidget(ui.label("This level is empty. Start with:"))
        row.addWidget(ui.button("A room", lambda: self.go("rooms", window.builder_tab._request_starter_room), primary=True))
        row.addWidget(ui.button("Outdoor ground", lambda: self.go("terrain", window.builder_tab._request_starter_terrain)))
        row.addWidget(ui.button("An area from the game", window._import_stock_module))
        row.addWidget(ui.button("A saved level", window.open_kmap))
        row.addStretch(1)
        window.viewport_host.layout().insertWidget(0, self.banner)

    # ── Using ─────────────────────────────────────────────────────────────

    def go(self, key: str, then=None) -> None:
        """Open one step. ``then`` runs once its tools are ready."""
        window, step = self.window, BY_KEY[key]
        self._busy = True
        try:
            window._set_map_studio_toolbar_edit_mode(step.mode)
            window._handle_map_studio_edit_mode_changed(step.mode)
            if step.section:
                window.builder_tab.focus_build_section(step.section)
            if step.page:
                window.workflow_tabs.setCurrentWidget(getattr(window, step.page))
                window.workflow_dock.show()
                window.workflow_dock.raise_()
            else:
                window.right_tabs.setCurrentWidget(window.map_studio_export_page)
        finally:
            self._busy = False
        self._show_step(step)
        if then is not None:
            then()

    def select_by(self, mode: str) -> None:
        window = self.window
        self._busy = True
        try:
            window._open_map_studio_mode_from_viewport(mode)
            window.workflow_tabs.setCurrentWidget(window.model_panel)
        finally:
            self._busy = False

    def refresh(self) -> None:
        """Called after the level changes."""
        project = self.window.project
        self.banner.setVisible(
            not (project.rooms or project.modules or project.objects or self.window.controller.authored_room_resrefs())
        )

    def place_docks(self) -> None:
        window = self.window
        left = QtCore.Qt.DockWidgetArea.LeftDockWidgetArea
        window.setCorner(QtCore.Qt.Corner.BottomLeftCorner, left)
        world = window.findChild(QtWidgets.QDockWidget, "mapStudioWorldBuildingDock")
        for dock in (window.workflow_dock, world):
            dock.setFloating(False)
            window.addDockWidget(left, dock)
        # Not tabified: inside the app, tabifying here deleted the window's View menu (Dec 11).
        world.hide()
        window.workflow_dock.show()
        def size() -> None:
            window.resizeDocks([window.workflow_dock], [380], QtCore.Qt.Orientation.Horizontal)
            total = sum(window.main_splitter.sizes())
            window.main_splitter.setSizes([0, max(400, total - 360), 360])

        QtCore.QTimer.singleShot(0, size)

    def _page(self, widget: QtWidgets.QWidget, title: str) -> None:
        window = self.window
        window.workflow_tabs.setCurrentWidget(widget)
        window.workflow_dock.show()
        window.workflow_dock.raise_()
        window.workflow_dock.setWindowTitle(title)
        self.hint.hide()

    def _follow(self) -> None:
        """Highlight the step another part of the window switched to."""
        if self._busy:
            return
        window = self.window
        page = window.workflow_tabs.currentWidget()
        section = ("room", "terrain", "skybox")[max(0, window.builder_tab.buildSectionTabs.currentIndex())]
        for step in STEPS:
            if step.page and getattr(window, step.page) is page and step.section in ("", section):
                self._show_step(step)
                return

    def _show_step(self, step: Step) -> None:
        self.steps.setCurrentIndex(STEPS.index(step))
        if step.page:
            self.window.workflow_dock.setWindowTitle(step.label)
            self.hint.setText(step.hint)
            self.hint.show()

    def _run_found_tool(self) -> None:
        self.window._run_selected_map_studio_command_search()
        self.window.map_studio_command_search_combo.setCurrentIndex(-1)


def install_map_layout(window) -> MapLayout:
    return MapLayout(window)
