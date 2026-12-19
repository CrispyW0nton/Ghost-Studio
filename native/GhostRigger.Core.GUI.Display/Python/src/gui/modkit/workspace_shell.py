"""Workspace tabs, header tools, Quick Jump and notices for the main window."""

from __future__ import annotations

import importlib
import logging
from typing import NamedTuple

from PySide6 import QtCore, QtGui, QtWidgets

from src.gui.modkit import ui
from src.gui.modkit.context import StudioContext

log = logging.getLogger(__name__)


class Workspace(NamedTuple):
    key: str
    label: str
    tip: str
    page: str = ""  # "module:Class" under src.gui.modkit; empty for the 3D scene


WORKSPACES = (
    Workspace("scene", "Scene", "Models, lights, cameras and materials in the 3D view"),
    Workspace("uv", "UVs", "Unwrap, edit, check and pack model UVs", "uv_page:UvPage"),
    Workspace("sequences", "Sequences", "Dialogue and cutscenes on a timeline", "sequences_page:SequencesPage"),
    Workspace("movies", "Movies", "Play BIK movies and convert MP4 cutscenes to Bink 1", "movies_page:MoviesPage"),
    Workspace("quests", "Quests", "Quest graph, simulator and journal", "quests_page:QuestsPage"),
    Workspace("rules", "Rules", "Powers, feats, items, shops, galaxy map and sound", "rules_page:RulesPage"),
    Workspace("resources", "Resources", "Find, preview and edit any game resource", "resources_page:ResourcesPage"),
    Workspace("saves", "Saves", "Inspect, edit and compare save games", "saves_page:SavesPage"),
    Workspace("mods", "Mods", "Mod profiles and module backups", "mods_page:ModsPage"),
    Workspace("graphics", "Graphics", "Better in-game graphics for KOTOR I and II, with an undo", "graphics_page:GraphicsPage"),
    Workspace("build", "Build", "Check, compare, checkpoint and package a mod", "build_page:BuildPage"),
    Workspace("journal", "Journal", "Notes for this project", "journal_page:JournalPage"),
    Workspace("hotkeys", "Hotkeys", "Change keyboard shortcuts", "hotkeys_page:HotkeysPage"),
    Workspace("guide", "Guide", "Answers to common tasks", "guide_page:GuidePage"),
)

# Studios keep their own windows.
STUDIOS = (
    ("Map Studio", "modules_action"),
    ("Characters", "character_builder_action"),
    ("Dialogue", "scripting_dialogue_studio_action"),
    ("Facial MOCAP", "facial_mocap_lip_action"),
)
MORE_STUDIOS = (
    "stock_module_editor_action",
    "head_builder_action",
    "retarget_workbench_action",
    "sequence_editor_action",
    "gui_editor_action",
    "placeable_builder_action",
    "particle_editor_action",
    "texture_tool_action",
    "blueprint_editor_action",
)

# Command bar buttons that the header and the workspace bar now carry.
_MOVED_COMMANDS = {
    "New Scene", "Open Scene", "Save", "Character Builder", "Head Builder", "Map Studio", "GUI Editor",
    "Placeables", "Particles", "Facial MOCAP and LIP", "Scripting Suite", "Module Editor", "Settings",
}
_LABELLED_COMMANDS = {
    "Auto-Rig": "Auto-rig", "Tex Dir": "Textures", "Import": "Import", "Export": "Export",
    "Create Camera": "Camera", "Create Light": "Light",
}


class WorkspaceShellMixin:
    # -- construction, called from the layout and chrome mixins -----------------

    def _add_header_scene(self, layout: QtWidgets.QHBoxLayout) -> None:
        box = QtWidgets.QVBoxLayout()
        box.setSpacing(0)
        self.header_scene_name = QtWidgets.QLabel("Untitled scene")
        self.header_scene_name.setObjectName("ShellSceneName")
        self.header_scene_state = ui.label("All changes saved", "muted")
        self.header_scene_state.setObjectName("ShellSceneState")
        box.addWidget(self.header_scene_name)
        box.addWidget(self.header_scene_state)
        layout.addSpacing(18)
        layout.addLayout(box)

    def _add_header_tools(self, layout: QtWidgets.QHBoxLayout) -> None:
        jump = ui.button("Quick Jump    Ctrl+K", self.open_quick_jump, tip="Find any command, tool or model")
        jump.setObjectName("QuickJumpButton")
        layout.insertWidget(layout.count() - 1, jump)
        layout.insertSpacing(layout.count() - 1, 12)
        self.header_theme_combo = QtWidgets.QComboBox()
        self.header_theme_combo.setToolTip("Colour theme")
        for theme in self.theme_manager.available_themes():
            self.header_theme_combo.addItem(theme.name, theme.id)
        self._sync_header_theme(self.theme_manager.get_theme())
        self.header_theme_combo.activated.connect(
            lambda _index: self._apply_appearance_from_ipc(self.header_theme_combo.currentData())
        )
        self.theme_manager.themeChanged.connect(self._sync_header_theme)
        layout.addSpacing(8)
        layout.addWidget(self.header_theme_combo)
        for text, action, primary in (
            ("New", self.new_scene_action, False),
            ("Open", self.open_scene_action, False),
            ("Save", self.save_scene_action, True),
        ):
            tip = f"{action.text()} ({action.shortcut().toString()})"
            layout.addWidget(ui.button(text, action.trigger, primary=primary, tip=tip))

    def _make_workspace_bar(self) -> QtWidgets.QWidget:
        self._workspace_page_active = False
        self._workspace_pages: dict[str, QtWidgets.QWidget] = {}
        self.studio_context = StudioContext(self, self.app_root)
        self.studio_context.toastRequested.connect(self.show_toast)

        bar = QtWidgets.QFrame()
        bar.setObjectName("WorkspaceBar")
        row = QtWidgets.QHBoxLayout(bar)
        row.setContentsMargins(8, 0, 8, 0)
        row.setSpacing(0)
        tabs = QtWidgets.QTabBar()
        tabs.setObjectName("WorkspaceTabs")
        tabs.setAccessibleName("Workspaces")
        tabs.setDrawBase(False)
        tabs.setExpanding(False)
        tabs.setElideMode(QtCore.Qt.TextElideMode.ElideNone)
        for workspace in WORKSPACES:
            tabs.setTabToolTip(tabs.addTab(workspace.label), workspace.tip)
        tabs.currentChanged.connect(self._on_workspace_changed)
        self.workspace_tabs = tabs
        row.addWidget(tabs, 1)

        for text, name in STUDIOS:
            row.addWidget(self._studio_button(f"{text} ↗", getattr(self, name)))
        more = self._studio_button("More studios ▾", None)
        more.setPopupMode(QtWidgets.QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QtWidgets.QMenu(more)
        for name in MORE_STUDIOS:
            if (action := getattr(self, name, None)) is not None:
                menu.addAction(action)
        more.setMenu(menu)
        row.addWidget(more)
        row.addWidget(self._studio_button("Settings", self.settings_action))
        return bar

    @staticmethod
    def _studio_button(text: str, action: QtGui.QAction | None) -> QtWidgets.QToolButton:
        button = QtWidgets.QToolButton()
        button.setObjectName("StudioLauncher")
        button.setText(text)
        button.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)
        if action is not None:
            button.setToolTip(action.text())
            button.clicked.connect(action.trigger)
        return button

    def _make_workspace_stack(self, scene_page: QtWidgets.QWidget) -> QtWidgets.QWidget:
        self.workspace_stack = QtWidgets.QStackedWidget()
        self.workspace_stack.addWidget(scene_page)
        self._workspace_pages["scene"] = scene_page
        return self.workspace_stack

    def _label_command_bar(self) -> None:
        """Give the scene commands text labels and drop the ones the header now carries."""
        self.model_pill.hide()
        for button in self.command_bar.findChildren(QtWidgets.QToolButton):
            name = str(button.property("_gr_full_text") or "")
            if name in _MOVED_COMMANDS:
                button.hide()
            elif name in _LABELLED_COMMANDS:
                button.setText(_LABELLED_COMMANDS[name])
                button.setToolButtonStyle(QtCore.Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
                button.setMinimumWidth(0)
                button.setMaximumWidth(16777215)

    def _finish_workspace_shell(self) -> None:
        self.last_task_label = ui.label("", "muted")
        self.statusBar().addPermanentWidget(self.last_task_label)
        self.studio_context.statusChanged.connect(self.last_task_label.setText)
        shortcut = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+K"), self)
        shortcut.activated.connect(self.open_quick_jump)

        from src.gui.modkit.hotkeys_page import apply_saved_hotkeys

        apply_saved_hotkeys(self)
        # The saved layout is applied again after the first paint, so wait for it.

    def _show_starting_panels(self) -> None:
        if self.layout_manager.settings.selected_layout == "default" and not self._workspace_page_active:
            for key in ("scene", "content_browser", "properties"):
                self._show_workspace_dock(key)
            self.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, self.content_browser_dock)
            browser = self.content_browser_panel
            browser.sidebar_splitter.setOrientation(QtCore.Qt.Orientation.Horizontal)
            browser.sidebar_splitter.setSizes([200, 280])
            browser.splitter.setSizes([480, 1400])
            for field in self.properties_dock.findChildren(QtWidgets.QAbstractSpinBox):
                field.setMinimumWidth(72)
            self.resizeDocks([self.scene_dock, self.properties_dock], [300, 430], QtCore.Qt.Orientation.Horizontal)
            self.resizeDocks([self.content_browser_dock], [320], QtCore.Qt.Orientation.Vertical)

    # -- behaviour ---------------------------------------------------------------

    def _open_movie_file(self, path) -> None:
        self.open_workspace("movies")
        page = self._workspace_pages.get("movies")
        if hasattr(page, "load"):
            page.load(path)

    def open_workspace(self, key: str) -> None:
        for index, workspace in enumerate(WORKSPACES):
            if workspace.key == key:
                self.workspace_tabs.setCurrentIndex(index)

    def _on_workspace_changed(self, index: int) -> None:
        workspace = WORKSPACES[index]
        on_scene = workspace.key == "scene"
        page = self._workspace_page(workspace)
        if not on_scene and not self._workspace_page_active:
            self._workspace_dock_state = self.saveState()
            self._workspace_page_active = True
            for dock in self.findChildren(QtWidgets.QDockWidget):
                if not dock.isFloating() and not dock.isHidden():
                    dock.hide()
        self.workspace_stack.setCurrentWidget(page)
        for bar in (self.command_bar_host, getattr(self, "viewport_toolbar_band", None)):
            if bar is not None:
                bar.setVisible(on_scene)
        if on_scene and self._workspace_page_active:
            self.restoreState(self._workspace_dock_state)
            self._workspace_page_active = False
        self._sync_reserved_top_rows()
        on_shown = getattr(page, "on_shown", None)
        if callable(on_shown):
            on_shown()

    def _workspace_page(self, workspace: Workspace) -> QtWidgets.QWidget:
        page = self._workspace_pages.get(workspace.key)
        if page is None:
            module, _, name = workspace.page.partition(":")
            try:
                page = getattr(importlib.import_module(f"src.gui.modkit.{module}"), name)(self.studio_context)
            except Exception as exc:
                log.exception("Workspace %s failed to open", workspace.key)
                page = ui.empty_state(f"{workspace.label} could not open", f"{type(exc).__name__}: {exc}")
            self._workspace_pages[workspace.key] = page
            self.workspace_stack.addWidget(page)
        return page

    def open_quick_jump(self) -> None:
        from src.gui.modkit.quick_jump import QuickJump

        QuickJump(self).exec()

    def _sync_header_scene(self, scene) -> None:
        if not hasattr(self, "header_scene_name"):
            return
        self.header_scene_name.setText(scene.display_name)
        self.header_scene_state.setText("Unsaved changes" if scene.dirty else "All changes saved")
        self.header_scene_state.setProperty("dirty", "true" if scene.dirty else "false")
        ui.restyle(self.header_scene_state)

    def open_look_panel(self) -> None:
        if getattr(self, "look_panel", None) is None:
            from src.gui.modkit.look_panel import LookPanel

            self.look_panel = LookPanel(self.studio_context)
            self._create_detachable_panel(
                "viewport_look", "Viewport Look", self.look_panel, QtCore.Qt.RightDockWidgetArea, scroll=False
            )
            self.look_panel.setMinimumSize(900, 520)
        self._show_detachable_panel("viewport_look")
        self.look_panel.on_shown()

    def export_merged_mdl(self) -> None:
        """Export a copy with compatible static meshes joined. The open model is left alone."""
        model = self._require_model("Export MDL with Merged Meshes")
        if model is None:
            return
        from src.core.modkit.mesh_merge import merge_static_meshes

        def done(report) -> None:
            if not report.groups:
                self.show_toast("This model has no meshes that can be merged.", "info")
                return
            self.show_toast(
                f"Merged {report.draw_calls_before} draw calls into {report.draw_calls_after}. "
                "Choose where to save the copy.",
                "success",
            )
            original, self._current_model = self._current_model, report.model
            try:
                self._export_mdl_binary()
            finally:
                self._current_model = original

        self.studio_context.run_task("Merge static meshes", lambda: merge_static_meshes(model), done)

    def _sync_header_theme(self, theme) -> None:
        self.header_theme_combo.setCurrentIndex(self.header_theme_combo.findData(getattr(theme, "id", "")))

    def show_toast(self, message: str, level: str = "info") -> None:
        """One short notice in the lower right corner; the newest replaces the last."""
        if getattr(self, "_toast", None) is None:
            self._toast = QtWidgets.QFrame(self)
            self._toast.setObjectName("ShellToast")
            row = QtWidgets.QHBoxLayout(self._toast)
            row.setContentsMargins(14, 10, 14, 10)
            self._toast_text = ui.label("", wrap=True)
            row.addWidget(self._toast_text)
            self._toast_timer = QtCore.QTimer(self, singleShot=True)
            self._toast_timer.timeout.connect(self._toast.hide)
        self._toast_text.setText(message)
        self._toast.setProperty("level", level)
        ui.restyle(self._toast)
        self._toast.setFixedWidth(360)
        self._toast.adjustSize()
        self._toast.move(self.width() - self._toast.width() - 20, self.height() - self._toast.height() - 48)
        self._toast.show()
        self._toast.raise_()
        self._toast_timer.start(9000 if level == "error" else 4500)
