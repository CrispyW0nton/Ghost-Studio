"""Timeline transport and shot controls for the Sequences preview."""

from __future__ import annotations

from PySide6 import QtCore, QtMultimedia, QtWidgets

from src.core.modkit.sequence_cues import Cue, EFFECTS, LIGHTING, TRACKS
from src.gui.modkit import ui


class AudioLane(QtCore.QObject):
    """One timeline-controlled output. Retire media and pending loads together."""

    def __init__(self, parent, gain, warn):
        super().__init__(parent)
        self.output = QtMultimedia.QAudioOutput(self)
        self.output.setVolume(gain)
        self.warn = warn
        self.player = None
        self.cue = None
        self.offset = 0
        self.rate = 1.0

    def stop(self):
        self.cue = None
        if self.player is not None:
            player, self.player = self.player, None
            player.stop()
            player.setAudioOutput(None)
            player.deleteLater()

    def sync(self, cue, position, rate, load):
        self.offset = round((position - cue.start) * 1000) if cue else 0
        if self.rate != rate and self.player is not None:
            self.player.setPlaybackRate(rate)
        self.rate = rate
        if self.cue is cue:
            return
        self.stop()
        if cue is None:
            return
        self.cue = cue
        # Even the same cue object can recur on seek or replay.
        request = self.request = object()

        def ready(clip):
            if self.cue is not cue or self.request is not request:
                return
            if not clip:
                self.warn(f"Cannot play {cue.track.lower()} {cue.value}.")
                return
            if clip.seconds and self.offset >= round(1000 * clip.seconds):
                return
            player = self.player = QtMultimedia.QMediaPlayer(self)
            player.setAudioOutput(self.output)
            buffer = QtCore.QBuffer(player)
            buffer.setData(clip.data)
            buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
            player.buffer = buffer

            started = False

            def status_changed(status):
                nonlocal started
                if player is not self.player:
                    return
                if status == QtMultimedia.QMediaPlayer.MediaStatus.InvalidMedia:
                    self.warn(f"Unable to decode {cue.value}.")
                elif not started and status == QtMultimedia.QMediaPlayer.MediaStatus.LoadedMedia:
                    started = True
                    if player.duration() and self.offset >= player.duration():
                        return
                    player.setPlaybackRate(self.rate)
                    player.setPosition(max(0, self.offset))
                    player.play()

            player.mediaStatusChanged.connect(status_changed)
            player.setSourceDevice(buffer)

        load(cue, ready)


def edit_cues(parent, node, duration, cues):
    dialog = QtWidgets.QDialog(parent)
    dialog.setWindowTitle(f"Preview cues · {node.key}")
    layout = QtWidgets.QVBoxLayout(dialog)
    layout.addWidget(ui.label(
        "Times start at this line. Zero length ends at the next line. Longer cues can span lines "
        "until replaced on the same track. Blank Sound uses the dialogue sound.", wrap=True))
    grid = QtWidgets.QGridLayout()
    layout.addLayout(grid)
    for col, label in enumerate(("Track", "Resource or preset", "Start (s)", "Length (s)")):
        grid.addWidget(ui.label(label, "muted"), 0, col)
    fields = {}
    for row, track in enumerate(TRACKS, 1):
        cue = next((c for c in cues if c.node == node.key and c.track == track), None)
        grid.addWidget(ui.label(track), row, 0)
        if track in ("Lighting", "Effect"):
            field = QtWidgets.QComboBox()
            field.addItem("")
            field.addItems(list(LIGHTING if track == "Lighting" else EFFECTS))
            field.setCurrentText(cue.value if cue else "")
        else:
            field = QtWidgets.QLineEdit(cue.value if cue else "")
            field.setPlaceholderText((node.sound or "Sound ResRef") if track == "Sound" else "Music ResRef")
        field.setObjectName("sequenceCue" + track)
        delay, length = QtWidgets.QDoubleSpinBox(), QtWidgets.QDoubleSpinBox()
        for spin, value in ((delay, cue.delay if cue else 0), (length, cue.duration if cue else 0)):
            spin.setDecimals(3)
            spin.setRange(0, 86400)
            spin.setSingleStep(0.1)
            spin.setValue(value)
        for col, widget in enumerate((field, delay, length), 1):
            grid.addWidget(widget, row, col)
        fields[track] = field, delay, length
    layout.addWidget(ui.label(
        "Lighting and effects use the ModernGL stage. Save cues separately for preview. "
        "They do not change the exported dialogue or game scripts.", "muted", wrap=True))
    error = ui.label("", wrap=True)
    layout.addWidget(error)
    buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok |
                                        QtWidgets.QDialogButtonBox.StandardButton.Cancel)
    result = []

    def apply():
        result.clear()
        try:
            for track, (field, delay, length) in fields.items():
                value = field.text().strip() if isinstance(field, QtWidgets.QLineEdit) else field.currentText()
                if not value:
                    continue
                if duration and delay.value() >= duration:
                    raise ValueError(f"Start {track} before the line ends at {duration:.3f} s.")
                result.append(Cue(node.key, track, value, delay.value(), length.value()))
        except ValueError as exc:
            error.setText(str(exc))
            return
        dialog.accept()

    buttons.accepted.connect(apply)
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    if dialog.exec():
        return tuple(c for c in cues if c.node != node.key) + tuple(result)
    return None
