"""Quick Jump (Ctrl+K): type a few letters to run a command, open a workspace or load a model."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, NamedTuple

from PySide6 import QtCore, QtWidgets

_LIMIT = 60


class Entry(NamedTuple):
    text: str
    kind: str
    run: Callable[[], object]


def _menu_entries(menu: QtWidgets.QMenu, trail: str = ""):
    for action in menu.actions():
        text = action.text().replace("&", "")
        if action.menu() is not None:
            yield from _menu_entries(action.menu(), text)
        elif text and not action.isSeparator() and action.isEnabled():
            shortcut = action.shortcut().toString()
            yield Entry(f"{trail}: {text}" if trail else text, shortcut or "Command", action.trigger)


def collect_entries(window) -> list[Entry]:
    from src.gui.modkit.workspace_shell import WORKSPACES

    entries = [Entry(w.label, "Workspace", lambda k=w.key: window.open_workspace(k)) for w in WORKSPACES]
    entries.append(Entry("Play BIK or convert MP4 to Bink", "Movies", lambda: window.open_workspace("movies")))
    for top in window.menuBar().actions():
        if top.menu() is not None:
            entries.extend(_menu_entries(top.menu()))
    for row in getattr(window, "_library_rows", []) or []:
        resref, game = str(row.get("resref") or ""), str(row.get("game") or "")
        if resref:
            entries.append(Entry(resref, f"Model · {game}", lambda r=resref, g=game: window._start_resource_load(r, g)))
    return entries


def rank(entries: list[Entry], query: str) -> list[Entry]:
    words = query.lower().split()
    if not words:
        return entries[:_LIMIT]
    hits = []
    for order, entry in enumerate(entries):
        text = entry.text.lower()
        if all(word in text for word in words):
            hits.append((not text.startswith(words[0]), f" {words[0]}" not in text, order, entry))
    hits.sort(key=lambda hit: hit[:3])
    return [hit[3] for hit in hits[:_LIMIT]]


class QuickJump(QtWidgets.QDialog):
    def __init__(self, window) -> None:
        super().__init__(window, QtCore.Qt.WindowType.Popup | QtCore.Qt.WindowType.FramelessWindowHint)
        self.setObjectName("QuickJump")
        self.entries = collect_entries(window)
        self.resize(640, 440)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        self.field = QtWidgets.QLineEdit()
        self.field.setPlaceholderText("Find a command, workspace or model")
        self.field.textChanged.connect(self._refresh)
        self.field.installEventFilter(self)
        self.results = QtWidgets.QListWidget()
        self.results.setFocusPolicy(QtCore.Qt.FocusPolicy.NoFocus)
        self.results.itemClicked.connect(lambda _item: self._run())
        layout.addWidget(self.field)
        layout.addWidget(self.results, 1)
        self.move(window.mapToGlobal(QtCore.QPoint((window.width() - self.width()) // 2, 96)))
        self._refresh("")
        self.field.setFocus()

    def _refresh(self, query: str) -> None:
        self.hits = rank(self.entries, query)
        self.results.clear()
        for entry in self.hits:
            self.results.addItem(f"{entry.text}    ·    {entry.kind}")
        if not self.hits:
            self.results.addItem("Nothing matches. Try fewer letters.")
        self.results.setCurrentRow(0)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        if event.type() == QtCore.QEvent.Type.KeyPress:
            step = {QtCore.Qt.Key.Key_Down: 1, QtCore.Qt.Key.Key_Up: -1}.get(event.key())
            if step:
                self.results.setCurrentRow(max(0, min(self.results.count() - 1, self.results.currentRow() + step)))
                return True
            if event.key() in (QtCore.Qt.Key.Key_Return, QtCore.Qt.Key.Key_Enter):
                self._run()
                return True
        return super().eventFilter(watched, event)

    def _run(self) -> None:
        row = self.results.currentRow()
        if 0 <= row < len(self.hits):
            run = self.hits[row].run
            self.accept()
            QtCore.QTimer.singleShot(0, run)
