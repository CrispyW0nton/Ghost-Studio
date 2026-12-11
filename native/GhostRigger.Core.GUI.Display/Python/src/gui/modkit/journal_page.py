"""Journal workspace: dated notes for the current project, saved as you type."""

from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from src.gui.modkit import ui


class JournalPage(QtWidgets.QWidget):
    def __init__(self, ctx, parent=None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.path = ctx.saved_dir("Journal") / "journal.md"
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(10)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(ui.label("Journal", "title"))
        self.state = ui.label("", "muted")
        head.addWidget(self.state)
        head.addStretch(1)
        head.addWidget(ui.button("New entry", self._new_entry, primary=True, tip="Start a dated entry at the top"))
        layout.addLayout(head)
        self.text = QtWidgets.QPlainTextEdit()
        self.text.setPlaceholderText("What you changed, what is left, what to test next.")
        if self.path.is_file():
            self.text.setPlainText(self.path.read_text(encoding="utf-8"))
        layout.addWidget(self.text, 1)
        self._timer = QtCore.QTimer(self, singleShot=True, interval=800)
        self._timer.timeout.connect(self._save)
        self.text.textChanged.connect(self._timer.start)
        QtCore.QCoreApplication.instance().aboutToQuit.connect(self._flush)

    def _new_entry(self) -> None:
        stamp = QtCore.QDateTime.currentDateTime().toString("yyyy-MM-dd HH:mm")
        cursor = self.text.textCursor()
        cursor.setPosition(0)
        cursor.insertText(f"## {stamp}\n\n\n\n")
        cursor.setPosition(len(stamp) + 5)
        self.text.setTextCursor(cursor)
        self.text.setFocus()

    def _flush(self) -> None:
        if self._timer.isActive():
            self._save()

    def _save(self) -> None:
        temp = self.path.with_suffix(".tmp")
        try:
            temp.write_text(self.text.toPlainText(), encoding="utf-8")
            temp.replace(self.path)
        except OSError as exc:
            self.ctx.toast(f"The journal could not be saved. {exc}", "error")
        else:
            self.state.setText("Saved")
