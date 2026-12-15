"""Play Bink cutscenes in Qt and make a legacy BIK with a local RAD compressor."""
from __future__ import annotations

from pathlib import Path

from PySide6 import QtCore as C, QtGui, QtMultimedia as M, QtWidgets as W

from src.core.modkit.bink_movies import MovieExport, find_encoder, fit_movie, movies_in
from src.gui.modkit import ui


def _time(ms: int) -> str:
    return "%02d:%02d" % divmod(max(0, ms) // 1000, 60)


class _Screen(W.QWidget):
    """Render the latest decoded frame on the same surface as the rest of the Qt workspace."""

    def __init__(self):
        super().__init__()
        self.sink = M.QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._new_frame)
        self.setSizePolicy(W.QSizePolicy.Policy.Expanding, W.QSizePolicy.Policy.Expanding)

    def _new_frame(self, _frame):
        self.update()

    def paintEvent(self, event):
        with QtGui.QPainter(self) as painter:
            painter.fillRect(self.rect(), C.Qt.GlobalColor.black)
            frame = self.sink.videoFrame()
            if frame.isValid():
                options = M.QVideoFrame.PaintOptions()
                options.aspectRatioMode = C.Qt.AspectRatioMode.KeepAspectRatio
                frame.paint(painter, C.QRectF(self.rect()), options)


class MoviesPage(W.QWidget):
    def __init__(self, ctx, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.source = None
        self.job = None
        self.result = None
        self._roots = None
        self._refresh_timer = C.QTimer(self, singleShot=True, interval=200)
        self._refresh_timer.timeout.connect(self.on_shown)
        self.settings = C.QSettings("GhostStudio", "Movies")
        self.encoder = find_encoder(self.settings.value("encoder", "", str))
        self.setAcceptDrops(True)
        body, header = ui.page_layout(self, "Movies")
        header.addWidget(ui.label("Bink 1  /  MP4", "muted"))
        header.addStretch()
        header.addWidget(ui.button("Open movie…", self._browse, primary=True))
        library = ui.Card("Game movies")
        self.game = W.QComboBox()
        self.game.addItems(["KOTOR I", "KOTOR II"])
        self.search = ui.search("Filter movies", self._filter)
        self.files = W.QListWidget()
        self.files.setAccessibleName("Game cutscenes")
        self.files.itemActivated.connect(lambda item: self.load(item.data(C.Qt.ItemDataRole.UserRole)))
        self.count = ui.label("", "muted", wrap=True)
        library.body.addWidget(self.game)
        library.body.addWidget(self.search)
        library.body.addWidget(self.files, 1)
        library.body.addWidget(self.count)
        library.body.addWidget(ui.button("Refresh library", self._refresh))
        self.game.currentIndexChanged.connect(self._refresh)
        library.setMinimumWidth(165)

        panel = ui.Card()
        self.name = ui.label("Open or drop a .bik or .mp4 file", "heading")
        self.name.setTextFormat(C.Qt.TextFormat.PlainText)
        self.name.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Preferred)
        self.details = ui.label("Double-click a game movie to play it.", "muted")
        panel.body.addWidget(self.name)
        panel.body.addWidget(self.details)
        self.video = _Screen()
        self.player = M.QMediaPlayer(self)
        self.audio = M.QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoSink(self.video.sink)
        panel.body.addWidget(self.video, 1)
        self.seek = W.QSlider(C.Qt.Orientation.Horizontal)
        self.seek.setAccessibleName("Movie position")
        self.seek.setRange(0, 0)
        self.seek.setTracking(False)
        self.seek.valueChanged.connect(self._seek)
        panel.body.addWidget(self.seek)
        transport = W.QHBoxLayout()
        self.play = ui.button("Play", self._toggle)
        self.restart = ui.button("Restart", self._restart)
        self.clock = ui.label("00:00  /  00:00", "mono")
        self.mute = ui.button("Mute", lambda: self.audio.setMuted(not self.audio.isMuted()))
        self.audio.mutedChanged.connect(lambda muted: self.mute.setText("Unmute" if muted else "Mute"))
        volume = W.QSlider(C.Qt.Orientation.Horizontal)
        volume.setAccessibleName("Volume")
        volume.setRange(0, 100)
        volume.valueChanged.connect(lambda value: self.audio.setVolume(value / 100))
        volume.setValue(70)
        for widget in (self.play, self.restart, self.clock):
            transport.addWidget(widget)
        transport.addStretch()
        transport.addWidget(self.mute)
        transport.addWidget(volume)
        panel.body.addLayout(transport)
        self.player.positionChanged.connect(self._position)
        self.player.durationChanged.connect(self._duration)
        self.player.playbackStateChanged.connect(self._state)
        self.player.mediaStatusChanged.connect(self._update)
        self.player.metaDataChanged.connect(self._update)
        self.player.hasVideoChanged.connect(self._update)
        self.player.hasAudioChanged.connect(self._update)
        self.player.seekableChanged.connect(self._update)
        self.player.errorOccurred.connect(self._player_error)

        export = ui.Card("MP4 to BIK")
        export.body.addWidget(ui.label("KOTOR I + II", "heading"))
        export.body.addWidget(ui.label("Choose an MP4, then save a legacy Bink 1 movie for your mod.", wrap=True))
        self.size = W.QComboBox()
        self.size.setAccessibleName("Movie export dimensions")
        self.size.addItems(["Fit within 640 × 480", "Keep source size"])
        self.size.currentIndexChanged.connect(self._update)
        export.body.addWidget(self.size)
        self.output_info = ui.label("", "muted", wrap=True)
        export.body.addWidget(self.output_info)
        self.convert = ui.button("Export .bik…", self._export, primary=True)
        export.body.addWidget(self.convert)
        self.busy = W.QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.hide()
        export.body.addWidget(self.busy)
        self.cancel = ui.button("Cancel export", self._cancel)
        self.cancel.hide()
        export.body.addWidget(self.cancel)
        self.status = ui.label("", "muted", wrap=True)
        self.status.setTextFormat(C.Qt.TextFormat.PlainText)
        export.body.addWidget(self.status)
        self.review = ui.button("Play exported movie", lambda: self.load(self.result))
        self.review.hide()
        export.body.addWidget(self.review)
        export.body.addStretch()
        export.body.addWidget(ui.label("ENCODER", "eyebrow"))
        self.encoder_name = ui.label("", "muted", wrap=True)
        export.body.addWidget(self.encoder_name)
        export.body.addWidget(ui.button("Locate RAD Video Tools…", self._locate))
        export.body.addWidget(ui.button("Get RAD Video Tools ↗", lambda: QtGui.QDesktopServices.openUrl(
            C.QUrl("https://www.radgametools.com/bnkdown.htm"))))
        export.body.addWidget(ui.label("Export outside the game. Add the tested .bik to your mod’s Movies folder.",
                                       "muted", wrap=True))
        sidebar = W.QScrollArea()
        sidebar.setWidgetResizable(True)
        sidebar.setFrameShape(W.QFrame.Shape.NoFrame)
        sidebar.setWidget(export)
        sidebar.setMinimumWidth(222)
        split = ui.splitter(library, panel, sidebar, sizes=[230, 830, 265])
        split.setStretchFactor(1, 1)
        body.addWidget(split, 1)
        self.process = C.QProcess(self)
        self.process.finished.connect(self._finished)
        self.process.errorOccurred.connect(self._process_error)
        W.QApplication.instance().aboutToQuit.connect(self._shutdown)
        self._update()
        for field in ("k1_dir_edit", "k2_dir_edit"):
            editor = getattr(getattr(ctx, "main_window", None), field, None)
            if editor is not None:
                editor.textChanged.connect(self._folders_changed)

    def _folders_changed(self, _text):
        if self.isVisible():
            self._refresh_timer.start()

    def _game_dirs(self):
        # Movies are loose files. Opening this page must not index KEY/BIF or Override.
        configured = getattr(getattr(self.ctx, "main_window", None), "_configured_game_dirs", None)
        if configured:
            return {key: Path(path) if path else None for key, path in zip(("K1", "K2"), configured())}
        return self.ctx.game_dirs()

    def on_shown(self):
        roots = self._game_dirs()
        if self._roots != roots:
            self._roots = roots
            if not roots.get("K1") and roots.get("K2"):
                with C.QSignalBlocker(self.game):
                    self.game.setCurrentIndex(1)
            self._refresh()

    def _refresh(self):
        self.files.clear()
        root = self._game_dirs().get(("K1", "K2")[self.game.currentIndex()])
        try:
            for path in movies_in(root):
                item = W.QListWidgetItem(path.name, self.files)
                item.setData(C.Qt.ItemDataRole.UserRole, str(path))
                item.setToolTip(str(path))
        except OSError as exc:
            self.count.setText(str(exc))
            return
        self._filter(self.search.text())

    def _filter(self, text):
        shown = 0
        for i in range(self.files.count()):
            item = self.files.item(i)
            visible = text.casefold() in item.text().casefold()
            item.setHidden(not visible)
            shown += visible
        self.count.setText(f"{shown} of {self.files.count()} movies" if self.files.count()
                           else "No .bik files found. Check the game folder in Settings or open a file.")

    def _browse(self):
        path, _ = W.QFileDialog.getOpenFileName(self, "Open movie", "", "Cutscenes (*.bik *.mp4)")
        if path:
            self.load(path)

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile() and Path(urls[0].toLocalFile()).suffix.lower() in (".bik", ".mp4"):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.load(event.mimeData().urls()[0].toLocalFile())
        event.acceptProposedAction()

    def load(self, path):
        path = Path(path).absolute()
        if not path.is_file() or path.suffix.lower() not in (".bik", ".mp4"):
            self.ctx.toast("Select a local BIK or MP4 file.", "warning")
            return
        self.player.stop()
        if not self.job and path != self.result:
            self.result = None
            self.review.hide()
            self.status.clear()
        self.source = path
        self.name.setText(path.name)
        self.name.setToolTip(str(path))
        self.details.setText("Opening movie…")
        self.video.sink.setVideoFrame(M.QVideoFrame())
        self.player.setSource(C.QUrl.fromLocalFile(str(path)))
        self._update()
        self.player.play()

    def _toggle(self):
        if self.player.isPlaying():
            self.player.pause()
        else:
            self.player.play()

    def _restart(self):
        self.player.setPosition(0)
        self.player.play()

    def _state(self, state):
        self.play.setText("Pause" if state == M.QMediaPlayer.PlaybackState.PlayingState else "Play")

    def _duration(self, duration):
        with C.QSignalBlocker(self.seek):
            self.seek.setRange(0, min(2147483647, max(0, duration)))
        self._position(self.player.position())
        self._update()

    def _position(self, ms):
        if not self.seek.isSliderDown():
            with C.QSignalBlocker(self.seek):
                self.seek.setValue(ms)
        self.clock.setText(f"{_time(ms)}  /  {_time(self.player.duration())}")

    def _seek(self, ms):
        if self.player.isSeekable():
            self.player.setPosition(ms)

    def hideEvent(self, event):
        self.player.pause()
        super().hideEvent(event)

    def _player_error(self, error, message):
        self._update()
        self.details.setText("Cannot play this movie. " + message)

    def _dimensions(self):
        res = self.player.metaData().value(M.QMediaMetaData.Key.Resolution)
        return (res.width(), res.height()) if res and res.isValid() else (0, 0)

    def _update(self, *_):
        w, h = self._dimensions()
        valid = self.player.hasVideo() and self.player.error() == M.QMediaPlayer.Error.NoError
        self.play.setEnabled(valid)
        self.restart.setEnabled(valid)
        self.seek.setEnabled(valid and self.player.isSeekable())
        if valid and w and h:
            rate = self.player.metaData().value(M.QMediaMetaData.Key.VideoFrameRate)
            fps = f"    ·    {rate:.2f} fps" if rate else ""
            sound = "Audio" if self.player.hasAudio() else "Silent"
            self.details.setText(f"{w} × {h}{fps}    ·    {sound}")
        ready = bool(valid and self.source and self.source.suffix.lower() == ".mp4"
                     and min(w, h) >= 2 and self.player.duration() > 0)
        self.convert.setEnabled(ready and not self.job)
        if ready:
            x, y = fit_movie(w, h) if self.size.currentIndex() == 0 else (w, h)
            self.output_info.setText(f"BIKi   ·   {x} × {y}   ·   Source frame rate")
        else:
            self.output_info.setText("Load an MP4 to enable export.")
        self.encoder_name.setText("RAD Video Tools ready" if self.encoder else "Required for export only")
        self.encoder_name.setToolTip(str(self.encoder or "Choose radvideo64.exe from the official installation."))

    def _locate(self):
        filename, _ = W.QFileDialog.getOpenFileName(
            self, "Choose the RAD Video Tools compressor", "", "RAD Video Tools (radvideo64.exe)")
        if filename:
            self.encoder = find_encoder(filename)
            if self.encoder:
                self.settings.setValue("encoder", str(self.encoder))
            self._update()

    def _export(self):
        self.player.pause()
        if not self.encoder or not self.encoder.is_file():
            self._locate()
        if not self.encoder or not self.encoder.is_file():
            self.status.setText("Install RAD Video Tools and select radvideo64.exe.")
            return
        filename, _ = W.QFileDialog.getSaveFileName(
            self, "Save a new KOTOR movie", str(self.ctx.saved_dir("Movies") / self.source.with_suffix(".bik").name),
            "Bink 1 movie (*.bik)", options=W.QFileDialog.Option.DontConfirmOverwrite)
        if filename:
            self.start_export(Path(filename))

    def start_export(self, target: Path):
        if self.job or not self.convert.isEnabled() or not self.encoder:
            return
        if not target.suffix:
            target = target.with_suffix(".bik")
        try:
            self.job = MovieExport(self.source, target, protected=self._game_dirs().values(),
                                   fit=fit_movie(*self._dimensions()) if self.size.currentIndex() == 0 else None,
                                   duration_ms=self.player.duration(), audio=self.player.hasAudio())
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        self.cancelled = False
        self.result = None
        self.review.hide()
        self.busy.show()
        self.cancel.show()
        self.size.setEnabled(False)
        self.status.setText(f"Encoding {self.job.target.name}…")
        self._update()
        self.process.setWorkingDirectory(str(self.encoder.parent))
        self.process.start(str(self.encoder), self.job.args)

    def _cancel(self):
        if self.job:
            self.cancelled = True
            self.process.kill()

    def _shutdown(self):
        if self.job:
            self._cancel()
            self.process.waitForFinished(2000)

    def _process_error(self, error):
        if error == C.QProcess.ProcessError.FailedToStart:
            self._finished(-1, C.QProcess.ExitStatus.CrashExit)

    def _finished(self, code, state):
        if not self.job:
            return
        job, self.job = self.job, None
        try:
            if self.cancelled:
                self.status.setText("Export cancelled.")
            elif code or state != C.QProcess.ExitStatus.NormalExit:
                self.status.setText(f"RAD could not finish (code {code}). Check the encoder and source MP4.")
            else:
                info = job.finish()
                self.result = job.target
                self.status.setText(f"Saved {info.frames} frames to {job.target}")
                self.review.show()
        except (ValueError, OSError) as exc:
            self.status.setText(str(exc))
        finally:
            self.busy.hide()
            self.cancel.hide()
            self.size.setEnabled(True)
            self._update()
            try:
                job.cleanup()
            except OSError as exc:
                self.ctx.toast(f"Could not remove temporary movie files. {exc}", "warning")
