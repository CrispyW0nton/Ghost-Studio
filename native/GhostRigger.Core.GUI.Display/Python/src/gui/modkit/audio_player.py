"""A play button, waveform and clock for one game sound."""

from __future__ import annotations

import numpy as np
from PySide6 import QtCore, QtGui, QtMultimedia, QtWidgets

from src.core.modkit.wave_audio import VoiceClip, normalize_audio
from src.gui.modkit import ui


class WaveformView(QtWidgets.QWidget):
    seekRequested = QtCore.Signal(float)  # 0..1

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.peaks = np.zeros(0)
        self.position = 0.0
        self.setMinimumHeight(48)

    def sizeHint(self) -> QtCore.QSize:  # noqa: N802
        return QtCore.QSize(300, 56)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), self.palette().base())
        middle, width = self.height() / 2, self.width()
        muted = self.palette().color(QtGui.QPalette.ColorRole.PlaceholderText)
        played = QtGui.QColor("#4FD1C5")
        if len(self.peaks):
            top = float(self.peaks.max()) or 1.0
            for x in range(0, width, 3):
                peak = float(self.peaks[min(len(self.peaks) - 1, x * len(self.peaks) // width)]) / top
                painter.setPen(QtGui.QPen(played if x / width <= self.position else muted, 2))
                painter.drawLine(QtCore.QPointF(x, middle - peak * middle * 0.9), QtCore.QPointF(x, middle + peak * middle * 0.9))
        else:
            painter.setPen(muted)
            painter.drawLine(QtCore.QPointF(0, middle), QtCore.QPointF(width, middle))
        painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.seekRequested.emit(max(0.0, min(1.0, event.position().x() / max(1, self.width()))))


class AudioPlayer(QtWidgets.QWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.clip: VoiceClip | None = None
        self._output = QtMultimedia.QAudioOutput(self)
        self._player = QtMultimedia.QMediaPlayer(self)
        self._player.setAudioOutput(self._output)
        self._decoder = QtMultimedia.QAudioDecoder(self)
        self._decoder.bufferReady.connect(self._read_peaks)
        self._buffers: tuple[QtCore.QBuffer, ...] = ()
        self._found: list[float] = []
        row = QtWidgets.QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        self.play_button = ui.button("Play", self.toggle)
        self.wave = WaveformView()
        self.clock = ui.label("No sound", "mono")
        row.addWidget(self.play_button)
        row.addWidget(self.wave, 1)
        row.addWidget(self.clock)
        self.play_button.setEnabled(False)
        self._player.positionChanged.connect(self._moved)
        self._player.playbackStateChanged.connect(self._state)
        self.wave.seekRequested.connect(lambda part: self._player.setPosition(int(part * self._player.duration())))

    def load(self, payload: bytes | None) -> bool:
        """Show one sound from the game files. Returns False when it is missing or not audio."""
        self._player.stop()
        self._decoder.stop()
        self.clip = normalize_audio(payload) if payload else None
        self.wave.peaks, self.wave.position, self._found = np.zeros(0), 0.0, []
        self.wave.update()
        self.play_button.setEnabled(self.clip is not None)
        if self.clip is None:
            self.clock.setText("No sound" if not payload else "Unknown format")
            return False
        self.clock.setText(f"{self.clip.seconds:.1f} s" if self.clip.seconds else "")
        buffers = []
        for target in (self._player, self._decoder):
            buffer = QtCore.QBuffer(self)
            buffer.setData(QtCore.QByteArray(self.clip.data))
            buffer.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
            target.setSourceDevice(buffer)
            buffers.append(buffer)
        for old in self._buffers:
            old.deleteLater()
        self._buffers = tuple(buffers)
        self._decoder.start()
        return True

    def toggle(self) -> None:
        if self._player.playbackState() == QtMultimedia.QMediaPlayer.PlaybackState.PlayingState:
            self._player.stop()
        else:
            self._player.play()

    def play(self) -> None:
        self._player.play()

    def stop(self) -> None:
        self._player.stop()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._player.stop()
        super().hideEvent(event)

    def _state(self, state) -> None:
        playing = state == QtMultimedia.QMediaPlayer.PlaybackState.PlayingState
        self.play_button.setText("Stop" if playing else "Play")

    def _moved(self, milliseconds: int) -> None:
        total = self._player.duration()
        self.wave.position = milliseconds / total if total else 0.0
        self.wave.update()
        if total:
            self.clock.setText(f"{milliseconds / 1000:.1f} / {total / 1000:.1f} s")

    def _read_peaks(self) -> None:
        buffer = self._decoder.read()
        kinds = {
            QtMultimedia.QAudioFormat.SampleFormat.Int16: np.int16,
            QtMultimedia.QAudioFormat.SampleFormat.Float: np.float32,
            QtMultimedia.QAudioFormat.SampleFormat.UInt8: np.uint8,
            QtMultimedia.QAudioFormat.SampleFormat.Int32: np.int32,
        }
        kind = kinds.get(buffer.format().sampleFormat())
        if kind is None:
            return
        samples = np.frombuffer(bytes(buffer.constData())[: buffer.byteCount()], dtype=kind).astype(float)
        if kind is np.uint8:
            samples -= 128
        step = max(1, len(samples) // 8)
        self._found += [float(np.abs(samples[i : i + step]).max()) for i in range(0, len(samples), step)]
        self.wave.peaks = np.array(self._found)
        self.wave.update()
