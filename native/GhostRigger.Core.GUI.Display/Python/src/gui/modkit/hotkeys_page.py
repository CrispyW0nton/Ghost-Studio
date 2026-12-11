"""Hotkeys workspace: see, change, export and restore every keyboard shortcut."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from PySide6 import QtGui, QtWidgets

from src.gui.modkit import ui
from src.gui.qt_lib.dialogs.qt_settings_dialog import save_settings


def _actions(window) -> dict[str, QtGui.QAction]:
    """Window actions by attribute name, which is stable across sessions."""
    return {
        name: value
        for name, value in vars(window).items()
        if name.endswith("_action") and isinstance(value, QtGui.QAction)
    }


def apply_saved_hotkeys(window) -> None:
    actions = _actions(window)
    window._default_hotkeys = {name: action.shortcut().toString() for name, action in actions.items()}
    for name, keys in dict(window.settings_data.get("hotkeys") or {}).items():
        if name in actions:
            actions[name].setShortcut(QtGui.QKeySequence(str(keys)))


class HotkeysPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.window_ = ctx.main_window
        self.actions_ = _actions(self.window_)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(10)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(ui.label("Hotkeys", "title"))
        self.summary = ui.label("", "muted")
        head.addWidget(self.summary)
        head.addStretch(1)
        for text, slot in (("Import…", self._import), ("Export…", self._export), ("Restore defaults", self._restore)):
            head.addWidget(ui.button(text, slot))
        layout.addLayout(head)

        bar = QtWidgets.QHBoxLayout()
        self.filter = ui.search("Search commands or keys", lambda _text: self._refresh())
        self.clashes_only = QtWidgets.QCheckBox("Only clashes")
        self.clashes_only.toggled.connect(lambda _on: self._refresh())
        bar.addWidget(self.filter, 1)
        bar.addWidget(self.clashes_only)
        layout.addLayout(bar)

        self.table = ui.table(["Command", "Shortcut", "Status"])
        self.table.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(1, 220)
        self.table.itemSelectionChanged.connect(self._select)
        layout.addWidget(self.table, 1)

        edit = QtWidgets.QHBoxLayout()
        self.selected = ui.label("Select a command, then press the new keys.", "muted")
        self.keys = QtWidgets.QKeySequenceEdit()
        self.keys.setMaximumSequenceLength(1)
        self.assign = ui.button("Set shortcut", self._assign, primary=True)
        self.clear = ui.button("Remove shortcut", lambda: self._set(""))
        edit.addWidget(self.selected, 1)
        for widget in (self.keys, self.assign, self.clear):
            widget.setEnabled(False)
            edit.addWidget(widget)
        layout.addLayout(edit)
        self._refresh()

    def _clashes(self) -> set[str]:
        counts = Counter(keys for a in self.actions_.values() if (keys := a.shortcut().toString()))
        counts["Ctrl+K"] += 1  # Quick Jump
        return {keys for keys, count in counts.items() if count > 1}

    def _refresh(self) -> None:
        clashes = self._clashes()
        needle = self.filter.text().lower()
        rows, self.names = [], []
        for name, action in sorted(self.actions_.items(), key=lambda item: item[1].text().lower()):
            keys, text = action.shortcut().toString(), action.text().replace("&", "")
            clash = keys in clashes
            if not text or (needle not in text.lower() and needle not in keys.lower()):
                continue
            if self.clashes_only.isChecked() and not clash:
                continue
            changed = keys != self.window_._default_hotkeys.get(name, keys)
            rows.append((text, keys, "Clashes with another command" if clash else "Changed" if changed else ""))
            self.names.append(name)
        ui.fill_table(self.table, rows)
        bound = sum(bool(a.shortcut().toString()) for a in self.actions_.values())
        self.summary.setText(f"{bound} shortcuts, {len(clashes)} clashing")

    def _current(self) -> str:
        row = self.table.currentRow()
        return self.names[row] if 0 <= row < len(self.names) else ""

    def _select(self) -> None:
        name = self._current()
        for widget in (self.keys, self.assign, self.clear):
            widget.setEnabled(bool(name))
        if name:
            self.selected.setText(self.actions_[name].text())
            self.keys.setKeySequence(self.actions_[name].shortcut())

    def _assign(self) -> None:
        keys = self.keys.keySequence().toString()
        name = self._current()
        taken = [a.text() for n, a in self.actions_.items() if n != name and keys and a.shortcut().toString() == keys]
        self._set(keys)
        if taken:
            self.ctx.toast(f"{keys} is also used by {taken[0]}. Neither runs until one changes.", "warning")

    def _set(self, keys: str) -> None:
        if name := self._current():
            self.actions_[name].setShortcut(QtGui.QKeySequence(keys))
            self._save()

    def _save(self) -> None:
        defaults = self.window_._default_hotkeys
        self.window_.settings_data["hotkeys"] = {
            name: keys
            for name, action in self.actions_.items()
            if (keys := action.shortcut().toString()) != defaults.get(name)
        }
        try:
            save_settings(self.window_.settings_path, self.window_.settings_data)
        except OSError as exc:
            self.ctx.toast(f"Shortcuts could not be saved. {exc}", "error")
        self._refresh()

    def _apply(self, hotkeys: dict) -> None:
        for name, keys in hotkeys.items():
            if name in self.actions_:
                self.actions_[name].setShortcut(QtGui.QKeySequence(str(keys)))
        self._save()

    def _restore(self) -> None:
        self._apply(self.window_._default_hotkeys)
        self.ctx.toast("Default shortcuts restored.", "success")

    def _export(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export hotkeys", "hotkeys.json", "JSON (*.json)")
        if not path:
            return
        data = {name: action.shortcut().toString() for name, action in self.actions_.items()}
        try:
            Path(path).write_text(json.dumps(data, indent=1), encoding="utf-8")
        except OSError as exc:
            self.ctx.toast(f"Hotkeys could not be exported. {exc}", "error")
        else:
            self.ctx.toast("Hotkeys exported.", "success")

    def _import(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Import hotkeys", "", "JSON (*.json)")
        if not path:
            return
        try:
            data = dict(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as exc:
            self.ctx.toast(f"That file is not a hotkey list. {exc}", "error")
            return
        self._apply(data)
