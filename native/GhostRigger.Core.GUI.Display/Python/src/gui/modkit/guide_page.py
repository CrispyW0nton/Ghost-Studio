"""Guide workspace: a searchable list of short answers that open the right tool."""

from __future__ import annotations

from typing import NamedTuple

from PySide6 import QtCore, QtWidgets

from src.gui.modkit import ui


class Topic(NamedTuple):
    title: str
    steps: str
    opens: str  # a workspace key, or the name of a main-window action
    button: str


TOPICS = (
    Topic(
        "Set up the game folders",
        "Open Settings and choose your KOTOR I and KOTOR II folders, or press Detect.\n"
        "GhostStudio reads the games but never writes to them unless you ask it to.",
        "settings_action",
        "Open Settings",
    ),
    Topic(
        "Play a BIK movie or convert an MP4 cutscene",
        "In Movies, double-click a KOTOR I or II cutscene or open a local .bik or .mp4.\n"
        "To export an MP4, install RAD Video Tools separately. Use Locate to choose radvideo64.exe. "
        "Pick a size and export to a new .bik file outside the game. Play the saved copy to check sound and timing.\n"
        "For a replacement, use the original movie filename under Movies in your mod. "
        "A new name needs a matching in-game script call. Test with a backup.",
        "movies",
        "Open Movies",
    ),
    Topic(
        "Find anything quickly",
        "Press Ctrl+K and type a few letters. Quick Jump finds commands, workspaces and every model in both games.",
        "",
        "",
    ),
    Topic(
        "Load a model",
        "Press Ctrl+K and type the model name, or double-click it in the Content Browser.\n"
        "F frames it, W shows wireframe, B shows bones and T shows textures.",
        "scene",
        "Open Scene",
    ),
    Topic(
        "Build a new area",
        "Map Studio makes areas from rooms: lay out a floor plan, model the walls, sculpt terrain, paint textures, "
        "bake lightmaps and place objects.\n"
        "The World building panel adds prefabs, stamping, paths and rivers, grass and camera bookmarks.",
        "modules_action",
        "Open Map Studio",
    ),
    Topic(
        "Fix or redo a model's UVs",
        "UVs opens the model in the Scene or any game model by name. Cut and sew seams, unwrap, straighten, pack "
        "and check stretch and overlaps, then apply the result to the model or export a layout picture.",
        "uv",
        "Open UVs",
    ),
    Topic(
        "Make the games look better",
        "Graphics installs GhostStudio's own OpenGL add-on into KOTOR I or II, with presets. It backs up whatever "
        "OpenGL file was there, and Remove puts it back. Close the game first.",
        "graphics",
        "Open Graphics",
    ),
    Topic(
        "Change a retail area",
        "The Module Editor opens a stock MOD or RIM and saves your changes as a new MOD.",
        "stock_module_editor_action",
        "Open Module Editor",
    ),
    Topic(
        "Make a character or head",
        "Character Studio builds bodies and heads, fits outfits and checks the rig before export.",
        "character_builder_action",
        "Open Characters",
    ),
    Topic(
        "Bring in animations",
        "The retarget workbench moves Unreal and Mixamo clips onto KOTOR skeletons and back.",
        "retarget_workbench_action",
        "Open Retargeting",
    ),
    Topic(
        "Write a conversation",
        "The Scripting Suite edits dialogue trees, scripts and packages, and checks them as you work.",
        "scripting_dialogue_studio_action",
        "Open Dialogue",
    ),
    Topic(
        "Time a cutscene",
        "Sequences lays a dialogue out on a timeline with cameras, lines, animation and sound.",
        "sequences",
        "Open Sequences",
    ),
    Topic(
        "Lip sync and facial capture",
        "Record a face with a webcam or draft lip sync from a voice line.",
        "facial_mocap_lip_action",
        "Open Facial MOCAP",
    ),
    Topic(
        "Design a quest",
        "Quests shows every state, choice and script that moves a quest forward, and lets you play through it "
        "without the game.",
        "quests",
        "Open Quests",
    ),
    Topic(
        "Change powers, feats, items or shops",
        "Rules turns the game tables into forms. Saves go to a folder you choose as loose files.",
        "rules",
        "Open Rules",
    ),
    Topic(
        "Look inside a game file",
        "Resources searches every file in the game, shows which copy wins, and opens tables, creatures, dialogue, "
        "textures and sounds.",
        "resources",
        "Open Resources",
    ),
    Topic(
        "Fix or change a save game",
        "Saves edits characters, inventory, globals and party. It makes a full backup before it writes.",
        "saves",
        "Open Saves",
    ),
    Topic(
        "Check a mod before release",
        "Build looks for broken references, conflicts, oversized textures and K1/K2 differences, then writes a "
        "patcher package.",
        "build",
        "Open Build",
    ),
    Topic(
        "Switch between sets of mods",
        "Mods keeps named profiles and puts back every file it replaced.",
        "mods",
        "Open Mods",
    ),
    Topic(
        "Change a keyboard shortcut",
        "Hotkeys lists every command, shows clashes and lets you export your set.",
        "hotkeys",
        "Open Hotkeys",
    ),
)


class GuidePage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(10)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(ui.label("Guide", "title"))
        head.addStretch(1)
        head.addWidget(
            ui.button("Step-by-step tutorials", lambda: ctx.main_window.getting_started_action.trigger(), tip="F1")
        )
        layout.addLayout(head)

        split = QtWidgets.QSplitter()
        left = QtWidgets.QWidget()
        column = QtWidgets.QVBoxLayout(left)
        column.setContentsMargins(0, 0, 8, 0)
        column.addWidget(ui.search("What do you want to do?", self._filter))
        self.list = QtWidgets.QListWidget()
        self.list.currentRowChanged.connect(self._show)
        column.addWidget(self.list, 1)
        split.addWidget(left)

        self.card = ui.Card()
        self.title = ui.label("", "heading")
        self.steps = ui.label("", wrap=True)
        self.open = ui.button("", self._open, primary=True)
        self.card.body.addWidget(self.title)
        self.card.body.addWidget(self.steps)
        self.card.body.addWidget(self.open, 0, QtCore.Qt.AlignmentFlag.AlignLeft)
        self.card.body.addStretch(1)
        split.addWidget(self.card)
        split.setSizes([380, 900])
        layout.addWidget(split, 1)
        self._filter("")

    def _filter(self, text: str) -> None:
        words = text.lower().split()
        self.shown = [t for t in TOPICS if all(w in f"{t.title} {t.steps}".lower() for w in words)]
        self.list.clear()
        self.list.addItems([topic.title for topic in self.shown])
        self.list.setCurrentRow(0)
        self.card.setVisible(bool(self.shown))

    def _show(self, row: int) -> None:
        if 0 <= row < len(self.shown):
            topic = self.shown[row]
            self.title.setText(topic.title)
            self.steps.setText(topic.steps)
            self.open.setText(topic.button)
            self.open.setVisible(bool(topic.opens))

    def _open(self) -> None:
        topic = self.shown[self.list.currentRow()]
        if topic.opens.endswith("_action"):
            getattr(self.ctx.main_window, topic.opens).trigger()
        else:
            self.ctx.main_window.open_workspace(topic.opens)
