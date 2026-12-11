"""GhostStudio workspace for the optional KOTOR post-processing layer."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from PySide6 import QtCore, QtWidgets

from src.core.modkit import game_graphics as graphics
from src.core.modkit.project_store import output_path
from src.gui.modkit import ui
from src.gui.modkit.context import StudioContext


_PRESET_HINTS = {
    "Off": "Original game output.",
    "Clean": "Smoother edges and light sharpening.",
    "Cinematic": "Softer highlights, darker contacts and subtle grain.",
    "Warm desert": "Late-afternoon light and warm distance haze.",
    "Cold night": "Cool shadows and muted colour.",
    "Performance": "A light edge-smoothing pass.",
}
_Result = TypeVar("_Result")


class GraphicsPage(QtWidgets.QWidget):
    def __init__(self, ctx: StudioContext, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("GraphicsPage")
        self._ctx = ctx
        self._game_dir: Path | None = None
        self._status: graphics.GraphicsStatus | None = None
        self._saved: dict[str, float] = {}
        self._drafts: dict[Path, dict[str, float]] = {}
        self._selected: dict[Path, str | None] = {}
        self._controls: dict[str, QtWidgets.QWidget] = {}
        self._values: dict[str, QtWidgets.QLabel] = {}
        self._epoch = 0
        self._busy = False

        body, header = ui.page_layout(self, "Graphics")
        header.addStretch(1)
        self._game = QtWidgets.QComboBox()
        self._game.setObjectName("GraphicsGame")
        self._game.setAccessibleName("Game installation")
        self._game.setToolTip("Choose which installation and preset to configure.")
        self._game.addItem("KOTOR I", "K1")
        self._game.addItem("KOTOR II", "K2")
        self._game.currentIndexChanged.connect(self.on_shown)
        header.addWidget(self._game)

        self._empty = ui.empty_state("Game folder unavailable", "Configure a KOTOR installation in Settings.")
        body.addWidget(self._empty, 1)
        self._panes = ui.splitter(self._presets(), self._effects(), self._inspector(), sizes=(260, 930, 350))
        self._panes.setObjectName("GraphicsPanes")
        self._panes.setStretchFactor(1, 1)
        self._panes.hide()
        body.addWidget(self._panes, 1)

    def _scroll(self, content: QtWidgets.QWidget) -> QtWidgets.QScrollArea:
        area = QtWidgets.QScrollArea()
        area.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        area.setWidgetResizable(True)
        area.setWidget(content)
        return area

    def _presets(self) -> QtWidgets.QWidget:
        host = QtWidgets.QWidget()
        column = QtWidgets.QVBoxLayout(host)
        column.setContentsMargins(0, 0, 0, 0)
        self._preset_cards: dict[str, ui.Card] = {}
        self._preset_buttons = QtWidgets.QButtonGroup(self)
        for name, hint in _PRESET_HINTS.items():
            card = ui.Card()
            select = ui.button(name, lambda name=name: self._choose_preset(name), tip=hint)
            select.setCheckable(True)
            self._preset_buttons.addButton(select)
            card.body.addWidget(select)
            card.body.addWidget(ui.label(hint, "muted", wrap=True))
            column.addWidget(card)
            self._preset_cards[name] = card
        no_match = ui.label("No matching presets.", "muted", wrap=True)
        no_match.hide()
        column.addWidget(no_match)
        column.addStretch(1)

        def filter_presets(text: str) -> None:
            any_match = False
            for name, card in self._preset_cards.items():
                match = text.casefold() in name.casefold()
                card.setVisible(match)
                any_match |= match
            no_match.setVisible(not any_match)

        search = ui.search("Find a preset", filter_presets)
        search.setObjectName("GraphicsPresetSearch")
        search.setAccessibleName("Find a graphics preset")
        return ui.panel(search, self._scroll(host), title="Presets")

    def _effects(self) -> QtWidgets.QWidget:
        self._apply = ui.button("Apply changes", self._apply_changes, primary=True,
                                tip="Save these settings to the selected game's graphics INI.")
        self._apply.setObjectName("GraphicsApply")
        self._reset = ui.button("Reset to preset", self._reset_preset,
                                tip="Replace your draft with the selected preset's settings.")
        self._draft_label = ui.label("", "muted", wrap=True)
        area = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(area)
        grid.setContentsMargins(0, 0, 0, 0)
        columns = [QtWidgets.QVBoxLayout(), QtWidgets.QVBoxLayout()]
        for index, column in enumerate(columns):
            grid.addLayout(column, 1, index)
            grid.setColumnStretch(index, 1)
        secondary = {"Sharpening", "Distance fog", "Vignette", "Film grain", "God rays", "Time of day"}
        groups: dict[str, ui.Card] = {}
        for field in graphics.SETTINGS_SCHEMA:
            if field.group not in groups:
                group = groups[field.group] = ui.Card(field.group)
                if field.group == "General":
                    grid.addWidget(group, 0, 0, 1, 2)
                else:
                    columns[int(field.group in secondary)].addWidget(group)
            card = groups[field.group]
            if field.key == "enabled" or field.key.endswith("_on"):
                control = QtWidgets.QCheckBox(field.label)
                control.toggled.connect(lambda value, key=field.key: self._edit(key, int(value)))
                card.body.addWidget(control)
            elif field.key == "toggle_key":
                control = QtWidgets.QComboBox()
                for key in range(int(field.min), int(field.max) + 1):
                    control.addItem(f"F{key - 111}", key)
                control.currentIndexChanged.connect(lambda _index, combo=control: self._edit("toggle_key", combo.currentData()))
                card.body.addWidget(self._labeled(field.label, control))
            else:
                control = QtWidgets.QSlider(QtCore.Qt.Orientation.Horizontal)
                control.setRange(round(field.min * 100), round(field.max * 100))
                control.setPageStep(10)
                value_label = ui.label("", "mono")
                value_label.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
                value_label.setMinimumWidth(value_label.fontMetrics().horizontalAdvance("24.00"))
                self._values[field.key] = value_label
                control.valueChanged.connect(lambda value, key=field.key: self._edit(key, value / 100))
                row = self._labeled(field.label, control)
                row.layout().addWidget(value_label)
                card.body.addWidget(row)
            control.setObjectName(f"Graphics_{field.key}")
            control.setAccessibleName(f"{field.group} {field.label}")
            control.setToolTip(
                "Toggle effects in the foreground game." if field.key == "toggle_key" else
                f"{field.group} · {field.label}. Apply changes to update the game."
            )
            self._controls[field.key] = control
        for column in columns:
            column.addStretch(1)
        return ui.panel(ui.button_row((self._apply, self._reset)), self._draft_label, self._scroll(area),
                        title="Effect settings")

    @staticmethod
    def _labeled(text: str, control: QtWidgets.QWidget) -> QtWidgets.QWidget:
        row = QtWidgets.QWidget()
        layout = QtWidgets.QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        name = ui.label(text)
        name.setBuddy(control)
        layout.addWidget(name)
        layout.addWidget(control, 1)
        return row

    def _inspector(self) -> QtWidgets.QWidget:
        installation = ui.Card("Installation")
        self._folder = QtWidgets.QLineEdit()
        self._folder.setObjectName("GraphicsFolder")
        self._folder.setAccessibleName("Game installation folder")
        self._folder.setReadOnly(True)
        self._status_line = ui.label("", "body", wrap=True)
        self._status_line.setObjectName("GraphicsStatus")
        self._install = ui.button("Install effects", self._install_effects, primary=True,
                                  tip="Install the built 32-bit GhostStudio OpenGL DLL.")
        self._remove = ui.button("Remove effects", self._remove_effects,
                                 tip="Remove the GhostStudio DLL and restore a backed-up original DLL.")
        installation.body.addWidget(self._folder)
        installation.body.addWidget(self._status_line)
        installation.body.addWidget(self._install)
        installation.body.addWidget(self._remove)

        compare = ui.Card("Compare in game")
        self._compare_hint = ui.label("", "body", wrap=True)
        compare.body.addWidget(self._compare_hint)
        compare.body.addWidget(ui.label("Applied settings reach the running game within about one second.", "muted", wrap=True))

        files = ui.Card("Preset files")
        self._import = ui.button("Import preset", self._import_preset, tip="Load a graphics preset JSON into the draft.")
        self._export = ui.button("Export preset", self._export_preset, tip="Save the current draft to a new JSON file.")
        files.body.addWidget(self._import)
        files.body.addWidget(self._export)
        host = QtWidgets.QWidget()
        column = QtWidgets.QVBoxLayout(host)
        column.setContentsMargins(0, 0, 0, 0)
        for card in (installation, compare, files):
            column.addWidget(card)
        column.addStretch(1)
        return ui.panel(self._scroll(host), title="Game and files")

    def on_shown(self) -> None:
        if self._busy:
            return
        game_dir = self._ctx.game_dirs().get(self._game.currentData())
        self._epoch += 1
        epoch = self._epoch
        previous_path, previous_saved = self._game_dir, self._saved
        self._game_dir, self._status, self._saved = game_dir, None, {}
        self._empty.setVisible(game_dir is None)
        self._panes.setVisible(game_dir is not None)
        if game_dir is None:
            return
        self._folder.setText(str(game_dir))
        self._folder.end(False)
        self._folder.setToolTip(str(game_dir))
        self._status_line.setText("Checking installation…")
        self._refresh()

        def loaded(result: tuple[graphics.GraphicsStatus, dict[str, float]]) -> None:
            if epoch != self._epoch:
                return
            self._status, self._saved = result
            if game_dir == previous_path and self._drafts.get(game_dir) == previous_saved:
                self._drafts[game_dir] = dict(self._saved)
            draft = self._drafts.setdefault(game_dir, dict(self._saved))
            self._selected.setdefault(game_dir, next((name for name, values in graphics.PRESETS.items()
                                                     if values == draft), None))
            self._load_controls(draft)
            self._refresh()

        def failed(message: str) -> None:
            if epoch == self._epoch:
                self._status_line.setText("Could not read the graphics installation.")
                self._ctx.toast(message, "error")

        self._ctx.run_task("Read graphics settings", lambda: (graphics.status(game_dir), graphics.read_settings(game_dir)),
                           loaded, failed)

    def _load_controls(self, values: dict[str, float]) -> None:
        for key, control in self._controls.items():
            with QtCore.QSignalBlocker(control):
                if isinstance(control, QtWidgets.QCheckBox):
                    control.setChecked(bool(values[key]))
                elif isinstance(control, QtWidgets.QComboBox):
                    control.setCurrentIndex(control.findData(int(values[key])))
                else:
                    control.setValue(round(values[key] * 100))
                    self._values[key].setText(f"{values[key]:.2f}")

    def _edit(self, key: str, value: float) -> None:
        if self._game_dir is not None and self._status is not None:
            self._drafts[self._game_dir][key] = value
            if key in self._values:
                self._values[key].setText(f"{value:.2f}")
            self._refresh()

    def _choose_preset(self, name: str) -> None:
        if self._game_dir is not None and self._status is not None:
            self._selected[self._game_dir] = name
            self._set_draft(dict(graphics.PRESETS[name]))

    def _set_draft(self, values: dict[str, float]) -> None:
        if self._game_dir is not None:
            self._drafts[self._game_dir] = values
            self._load_controls(values)
            self._refresh()

    def _reset_preset(self) -> None:
        selected = self._selected.get(self._game_dir)
        if selected is not None:
            self._choose_preset(selected)

    def _refresh(self) -> None:
        status = self._status
        draft = self._drafts.get(self._game_dir, graphics.PRESETS["Off"])
        selected = self._selected.get(self._game_dir)
        ready = status is not None and not self._busy
        dirty = draft != self._saved
        self._game.setEnabled(not self._busy)
        self._apply.setEnabled(ready and dirty and status.state != "foreign")
        self._reset.setEnabled(ready and selected is not None)
        self._install.setEnabled(ready and status.state != "installed")
        self._remove.setEnabled(ready and status.state == "installed")
        self._import.setEnabled(ready)
        self._export.setEnabled(ready)
        self._preset_buttons.setExclusive(False)
        for name, card in self._preset_cards.items():
            card.setEnabled(ready)
            card.findChild(QtWidgets.QPushButton).setChecked(name == selected)
        self._preset_buttons.setExclusive(True)
        for control in self._controls.values():
            control.setEnabled(ready)
        if status is not None:
            self._status_line.setText(status.description)
            if status.restores is not None:
                self._status_line.setText(status.description + " Removing it restores the previous OpenGL DLL.")
        key = int(self._saved.get("toggle_key", 122)) - 111
        self._compare_hint.setText(f"Keep the camera still and press F{key} to compare the scene with effects on and off.")
        self._draft_label.setText("Unsaved changes" if status is not None and dirty else "")

    def _run(self, title: str, action: Callable[[], _Result], done: Callable[[_Result], None]) -> None:
        self._busy = True
        self._refresh()

        def finished(value: _Result) -> None:
            self._busy = False
            done(value)
            self._refresh()

        def failed(message: str) -> None:
            self._busy = False
            self._ctx.toast(message, "error")
            self._refresh()

        self._ctx.run_task(title, action, finished, failed)

    def _apply_changes(self) -> None:
        root = self._game_dir
        if root is None:
            return
        draft = dict(self._drafts[root])

        def done(settings: dict[str, float]) -> None:
            self._saved = settings
            self._set_draft(dict(settings))
            self._ctx.toast("Graphics settings saved.", "success")

        self._run("Apply graphics settings", lambda: graphics.write_settings(root, draft), done)

    def _confirm(self, title: str, text: str) -> bool:
        answer = QtWidgets.QMessageBox.question(self, title, text, defaultButton=QtWidgets.QMessageBox.StandardButton.No)
        return answer == QtWidgets.QMessageBox.StandardButton.Yes

    def _install_effects(self) -> None:
        current = self._status
        if current is None:
            return
        root = current.game_dir
        binary = self._ctx.app_root / "native" / "KotorGraphics" / "build" / graphics.DLL_NAME
        if not binary.is_file():
            chosen, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose the built graphics DLL", str(binary.parent),
                                                            "OpenGL DLL (opengl32.dll)")
            if not chosen:
                return
            binary = Path(chosen)
        replace = current.state == "foreign"
        backup = root / graphics.BACKUP_NAME
        text = f"Write {root / graphics.DLL_NAME}\nRecord a timestamped installation manifest in {backup}."
        if replace:
            text += f"\n\n{current.description}\nA verified copy of the existing DLL will be saved beside the manifest."
        text += (f"\n\nThe DLL is unsigned, so antivirus may ask about it. The game writes ghost_graphics.log "
                 f"beside the DLL when it starts. Apply changes to save {graphics.INI_NAME} separately.")
        if self._confirm("Install graphics effects?", text):
            self._run("Install graphics effects",
                      lambda: graphics.install(root, binary, replace=replace, expected=current), self._installed)

    def _remove_effects(self) -> None:
        current = self._status
        if current is None:
            return
        root = current.game_dir
        target = root / graphics.DLL_NAME
        action = f"Restore {target} from {current.restores}." if current.restores else f"Remove {target}."
        text = (f"{action}\nBack up the GhostStudio DLL and record the removal in {root / graphics.BACKUP_NAME}."
                "\n\nThe GhostStudio DLL is unsigned, so antivirus may ask about it.")
        if self._confirm("Remove graphics effects?", text):
            self._run("Remove graphics effects", lambda: graphics.uninstall(root, expected=current), self._installed)

    def _installed(self, result: graphics.GraphicsStatus) -> None:
        self._status = result
        self._ctx.toast(result.description, "success")

    def _import_preset(self) -> None:
        name, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Import graphics preset", "", "JSON preset (*.json)")
        if not name:
            return

        def read() -> dict[str, float]:
            with Path(name).open("rb") as handle:
                data = handle.read(65537)
            if len(data) > 65536:
                raise ValueError("The preset exceeds 64 KiB.")
            return graphics.validate_settings(json.loads(data.decode("utf-8-sig")))

        self._run("Import graphics preset", read, self._set_draft)

    def _export_preset(self) -> None:
        name, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export graphics preset", "graphics-preset.json",
                                                        "JSON preset (*.json)", options=QtWidgets.QFileDialog.Option.DontConfirmOverwrite)
        if not name or self._game_dir is None:
            return
        text = json.dumps(self._drafts[self._game_dir], indent=2) + "\n"
        game_dirs = tuple(path for path in self._ctx.game_dirs().values() if path is not None)

        def write() -> None:
            path = output_path(Path(name), game_dirs)
            with path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)

        self._run("Export graphics preset", write, lambda _result: self._ctx.toast("Graphics preset exported.", "success"))
