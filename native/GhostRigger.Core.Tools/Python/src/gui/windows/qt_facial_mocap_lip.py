"""Facial MOCAP and LIP: dialogue line library plus webcam capture booth.

Left: a searchable library of every K1/K2 dialogue line (text, speaker, module,
dialog, voice file, LIP status) with playback.  Right: the capture booth.  Pick a
line, press Record: the webcam and microphone start, a count-in runs (hold a
neutral face), the voice line plays and you perform it, and recording stops when
the line ends.  Each take is then run through MediaPipe (in a separate Python
that has it installed) for 52 expression scores per frame, and can be turned
into a draft KOTOR LIP.

A face video can be imported as a take instead of recording one, and any take
can be played back through the head (video frames are tracked live).

Wear headphones: the microphone track is kept for later alignment with the
voice line and should hold only your own voice.
"""

from __future__ import annotations

import gc
import json
import shutil
import struct
import threading
from types import SimpleNamespace
from pathlib import Path
from typing import Optional

from PySide6 import QtCore, QtGui, QtMultimedia, QtWidgets
from PySide6.QtMultimediaWidgets import QVideoWidget

from src.core.facial_mocap import line_index
from src.core.facial_mocap.takes import (
    MocapConfig,
    Take,
    TakeStore,
    draft_lip_from_capture,
    module_root,
    python_candidates,
    resolve_model,
    worker_script,
)

_COLUMNS = ("Line", "Speaker", "Module", "Dialog", "Voice", "LIP")
_LIVE_WIDTH = 384
_AUTO_CALIBRATION_FRAMES = 20


class _LiveTracker(QtCore.QObject):
    """Streams booth camera frames to the MediaPipe worker (``--live``).

    One frame is in flight at a time: the next frame goes out only when the
    previous answer arrived, so the head never lags behind a queue.
    """

    result = QtCore.Signal(dict)
    stateChanged = QtCore.Signal(str)

    def __init__(self, parent: QtCore.QObject):
        super().__init__(parent)
        self._process: Optional[QtCore.QProcess] = None
        self._ready = False
        self._busy = False
        self._buffer = b""
        self._clock = QtCore.QElapsedTimer()

    @property
    def active(self) -> bool:
        return self._process is not None

    def start(self, python: str, model: Path) -> None:
        self.stop()
        process = QtCore.QProcess(self)
        process.setProgram(python)
        process.setArguments([str(worker_script()), "--live", "--model", str(model)])
        process.readyReadStandardOutput.connect(self._read)
        process.finished.connect(self._finished)
        self._process = process
        self._ready = False
        self._busy = False
        self._buffer = b""
        self._clock.start()
        self.stateChanged.emit("starting")
        process.start()

    def stop(self) -> None:
        process = self._process
        self._process = None
        self._ready = False
        if process is not None:
            process.finished.disconnect(self._finished)
            process.kill()
            process.waitForFinished(1000)
            process.deleteLater()
            self.stateChanged.emit("stopped")

    def submit(self, image: QtGui.QImage) -> bool:
        if not self._ready or self._busy or self._process is None or image.isNull():
            return False
        frame = image.scaledToWidth(_LIVE_WIDTH, QtCore.Qt.SmoothTransformation).convertToFormat(
            QtGui.QImage.Format.Format_RGB888
        )
        width, height, stride = frame.width(), frame.height(), frame.bytesPerLine()
        raw = bytes(frame.constBits())[: frame.sizeInBytes()]
        if stride != width * 3:
            raw = b"".join(raw[row * stride: row * stride + width * 3] for row in range(height))
        header = struct.pack("<4sIIq", b"GSF1", width, height, int(self._clock.elapsed()))
        self._process.write(header + raw)
        self._busy = True
        return True

    def _read(self) -> None:
        if self._process is None:
            return
        self._buffer += bytes(self._process.readAllStandardOutput())
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            line = line.strip()
            if not line:
                continue
            if line == b"READY":
                self._ready = True
                self.stateChanged.emit("ready")
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            self._busy = False
            self.result.emit(record)

    def _finished(self, code: int, _status) -> None:
        errors = b""
        if self._process is not None:
            errors = bytes(self._process.readAllStandardError())
            self._process.deleteLater()
        self._process = None
        self._ready = False
        last = errors.decode("utf-8", "replace").strip().splitlines()
        self.stateChanged.emit(f"stopped: {last[-1] if last else f'exit code {code}'}")


class QtFacialMocapLipWindow(QtWidgets.QMainWindow):
    """Standalone Facial MOCAP and LIP module window."""

    indexProgress = QtCore.Signal(str, int, int)
    indexFinished = QtCore.Signal(str, object)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None, *,
                 settings_data: Optional[dict] = None, app_root: Optional[Path] = None):
        super().__init__(parent)
        self.setObjectName("FacialMocapLipWindow")
        self.setProperty("ghostLayoutId", "facialMocapLip")
        self.setWindowTitle("Facial MOCAP and LIP")
        self.resize(1500, 900)

        self._settings = dict(settings_data or {})
        self._root = module_root(self._settings, Path(app_root or Path.cwd()))
        self._config = MocapConfig.load(self._root)
        self._store = TakeStore(self._root)
        self._lines: list[line_index.DialogueLine] = []
        self._line: Optional[line_index.DialogueLine] = None
        self._index_thread: Optional[threading.Thread] = None

        # Recording state machine: idle -> arming -> countin -> line -> tail -> stopping -> idle
        self._rec_state = "idle"
        self._take: Optional[Take] = None
        self._rec_t0 = 0
        self._rec_clock = QtCore.QElapsedTimer()
        self._vo_start_ms: Optional[float] = None
        self._vo_request_ms: Optional[float] = None
        self._countdown = 0
        self._last_duration = 0
        self._extract_queue: list[Take] = []
        self._process: Optional[QtCore.QProcess] = None
        self._probe_queue: list[tuple[str, list[str]]] = []

        # Live head preview
        self._resource_manager = None
        self._head_view = None
        self._driver = None
        self._live_names: list[str] = []
        self._auto_calibration = 0
        self._live_frames = 0
        self._live_face = False
        self._fps_clock = QtCore.QElapsedTimer()
        self._fps_clock.start()

        # PySide GC guard (same rule as the Particle Editor): no automatic GC on
        # the worker thread while the index builds; the GUI thread collects.
        self._gc_guard_count = 0
        self._gc_was_enabled = True
        self._gc_timer = QtCore.QTimer(self)
        self._gc_timer.setInterval(2000)
        self._gc_timer.timeout.connect(lambda: gc.collect())

        self._build_media()
        self._tracker = _LiveTracker(self)
        self._tracker.result.connect(self._on_live_result)
        self._tracker.stateChanged.connect(self._on_live_state)
        self._build_ui()
        self.indexProgress.connect(self._on_index_progress)
        self.indexFinished.connect(self._on_index_finished)
        self._search_timer = QtCore.QTimer(self, singleShot=True, interval=200)
        self._search_timer.timeout.connect(self._run_search)
        self._countin_timer = QtCore.QTimer(self, interval=1000)
        self._countin_timer.timeout.connect(self._on_countin_tick)
        self._on_game_changed()

    # ── Media objects ────────────────────────────────────────────────────────
    def _build_media(self) -> None:
        self._audio_out = QtMultimedia.QAudioOutput(self)
        self._player = QtMultimedia.QMediaPlayer(self)
        self._player.setAudioOutput(self._audio_out)
        self._player.positionChanged.connect(self._on_player_position)
        self._player.mediaStatusChanged.connect(self._on_player_status)
        self._player.errorOccurred.connect(lambda _e, text: self._status(f"Playback error: {text}"))

        # Take / imported video playback through the head (shares the camera pane).
        self._video_audio = QtMultimedia.QAudioOutput(self)
        self._video_player = QtMultimedia.QMediaPlayer(self)
        self._video_player.setAudioOutput(self._video_audio)
        self._video_player.mediaStatusChanged.connect(self._on_video_player_status)
        self._video_player.errorOccurred.connect(lambda _e, text: self._status(f"Video playback error: {text}"))
        self._playing_take = False

        self._session = QtMultimedia.QMediaCaptureSession(self)
        self._camera: Optional[QtMultimedia.QCamera] = None
        self._audio_in: Optional[QtMultimedia.QAudioInput] = None
        self._recorder = QtMultimedia.QMediaRecorder(self)
        self._session.setRecorder(self._recorder)
        media_format = QtMultimedia.QMediaFormat(QtMultimedia.QMediaFormat.FileFormat.MPEG4)
        media_format.setVideoCodec(QtMultimedia.QMediaFormat.VideoCodec.H264)
        media_format.setAudioCodec(QtMultimedia.QMediaFormat.AudioCodec.AAC)
        self._recorder.setMediaFormat(media_format)
        self._recorder.setQuality(QtMultimedia.QMediaRecorder.Quality.HighQuality)
        self._recorder.durationChanged.connect(self._on_rec_duration)
        self._recorder.recorderStateChanged.connect(self._on_recorder_state)
        self._recorder.errorOccurred.connect(self._on_recorder_error)

    # ── UI ───────────────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        central = QtWidgets.QWidget(self)
        outer = QtWidgets.QVBoxLayout(central)
        outer.setContentsMargins(8, 8, 8, 8)

        top = QtWidgets.QHBoxLayout()
        top.addWidget(QtWidgets.QLabel("Game"))
        self.game_combo = QtWidgets.QComboBox()
        self.game_combo.addItems(["K1", "K2"])
        default = str(self._settings.get("default_game") or "K1").upper()
        self.game_combo.setCurrentText("K2" if default == "K2" else "K1")
        self.game_combo.currentTextChanged.connect(self._on_game_changed)
        top.addWidget(self.game_combo)
        self.build_button = QtWidgets.QPushButton("Build Line Library")
        self.build_button.setToolTip("Scan the game install (read-only) and index every dialogue line")
        self.build_button.clicked.connect(self._start_index_build)
        top.addWidget(self.build_button)
        self.index_label = QtWidgets.QLabel()
        top.addWidget(self.index_label, 1)
        self.index_progress = QtWidgets.QProgressBar()
        self.index_progress.setMaximumWidth(260)
        self.index_progress.hide()
        top.addWidget(self.index_progress)
        outer.addLayout(top)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        splitter.addWidget(self._build_library_panel())
        splitter.addWidget(self._build_booth_panel())
        splitter.setSizes([820, 680])
        outer.addWidget(splitter, 1)
        self.setCentralWidget(central)
        self.setStatusBar(QtWidgets.QStatusBar(self))

    def _build_library_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QGroupBox("Line Library")
        layout = QtWidgets.QVBoxLayout(panel)
        filters = QtWidgets.QHBoxLayout()
        self.search_edit = QtWidgets.QLineEdit()
        self.search_edit.setPlaceholderText("Search line text, speaker, dialog or voice resref…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _t: self._search_timer.start())
        filters.addWidget(self.search_edit, 3)
        self.speaker_edit = QtWidgets.QLineEdit()
        self.speaker_edit.setPlaceholderText("Speaker")
        self.speaker_edit.textChanged.connect(lambda _t: self._search_timer.start())
        filters.addWidget(self.speaker_edit, 1)
        self.voiced_check = QtWidgets.QCheckBox("Voiced only")
        self.voiced_check.setChecked(True)
        self.voiced_check.toggled.connect(lambda _c: self._run_search())
        filters.addWidget(self.voiced_check)
        self.missing_lip_check = QtWidgets.QCheckBox("Missing LIP")
        self.missing_lip_check.toggled.connect(lambda _c: self._run_search())
        filters.addWidget(self.missing_lip_check)
        layout.addLayout(filters)

        self.table = QtWidgets.QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.setWordWrap(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.Stretch)
        for column in range(1, len(_COLUMNS)):
            header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._on_line_selected)
        self.table.doubleClicked.connect(lambda _i: self._play_line())
        layout.addWidget(self.table, 1)

        row = QtWidgets.QHBoxLayout()
        self.play_button = QtWidgets.QPushButton("▶ Play line")
        self.play_button.clicked.connect(self._play_line)
        row.addWidget(self.play_button)
        stop = QtWidgets.QPushButton("■ Stop")
        stop.clicked.connect(self._player.stop)
        row.addWidget(stop)
        self.count_label = QtWidgets.QLabel()
        row.addWidget(self.count_label, 1)
        layout.addLayout(row)
        return panel

    def _build_booth_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QGroupBox("Capture Booth")
        layout = QtWidgets.QVBoxLayout(panel)

        self.line_text = QtWidgets.QLabel("Pick a line in the library.")
        self.line_text.setWordWrap(True)
        font = self.line_text.font()
        font.setPointSizeF(font.pointSizeF() * 1.35)
        self.line_text.setFont(font)
        self.line_text.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        layout.addWidget(self.line_text)
        self.line_meta = QtWidgets.QLabel()
        self.line_meta.setWordWrap(True)
        layout.addWidget(self.line_meta)

        self.banner = QtWidgets.QLabel("")
        self.banner.setAlignment(QtCore.Qt.AlignCenter)
        banner_font = self.banner.font()
        banner_font.setPointSizeF(banner_font.pointSizeF() * 2.0)
        banner_font.setBold(True)
        self.banner.setFont(banner_font)
        self.banner.setMinimumHeight(40)
        layout.addWidget(self.banner)

        views = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        self.video_widget = QVideoWidget()
        self.video_widget.setMinimumSize(320, 240)
        self._session.setVideoOutput(self.video_widget)
        self.video_widget.videoSink().videoFrameChanged.connect(self._on_video_frame)
        views.addWidget(self.video_widget)
        views.addWidget(self._build_head_panel())
        views.setSizes([360, 440])
        layout.addWidget(views, 1)

        devices = QtWidgets.QFormLayout()
        self.camera_combo = QtWidgets.QComboBox()
        self.mic_combo = QtWidgets.QComboBox()
        devices.addRow("Camera", self.camera_combo)
        devices.addRow("Microphone", self.mic_combo)
        layout.addLayout(devices)
        self._fill_devices()
        self.camera_combo.currentIndexChanged.connect(self._on_camera_changed)
        self.mic_combo.currentIndexChanged.connect(self._on_mic_changed)

        controls = QtWidgets.QHBoxLayout()
        controls.addWidget(QtWidgets.QLabel("Count-in"))
        self.countin_spin = QtWidgets.QSpinBox()
        self.countin_spin.setRange(0, 10)
        self.countin_spin.setSuffix(" s")
        self.countin_spin.setValue(int(self._config.count_in_seconds))
        self.countin_spin.setToolTip("Hold a neutral face during the count-in: it calibrates the capture")
        self.countin_spin.valueChanged.connect(self._save_config)
        controls.addWidget(self.countin_spin)
        self.record_button = QtWidgets.QPushButton("● Record take")
        self.record_button.clicked.connect(self._start_take)
        controls.addWidget(self.record_button)
        self.stop_button = QtWidgets.QPushButton("■ Stop")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop_recording)
        controls.addWidget(self.stop_button)
        controls.addStretch(1)
        layout.addLayout(controls)

        takes_box = QtWidgets.QGroupBox("Takes for this line")
        takes_layout = QtWidgets.QVBoxLayout(takes_box)
        self.takes_list = QtWidgets.QListWidget()
        self.takes_list.setMaximumHeight(130)
        takes_layout.addWidget(self.takes_list)
        take_buttons = QtWidgets.QHBoxLayout()
        self.extract_button = QtWidgets.QPushButton("Extract face (MediaPipe)")
        self.extract_button.clicked.connect(self._extract_selected)
        take_buttons.addWidget(self.extract_button)
        self.lip_button = QtWidgets.QPushButton("Draft LIP from face")
        self.lip_button.setToolTip("Mouth shapes from the webcam; a starting point, not final mouth timing")
        self.lip_button.clicked.connect(self._draft_lip_selected)
        take_buttons.addWidget(self.lip_button)
        folder = QtWidgets.QPushButton("Open folder")
        folder.clicked.connect(self._open_take_folder)
        take_buttons.addWidget(folder)
        takes_layout.addLayout(take_buttons)
        video_buttons = QtWidgets.QHBoxLayout()
        import_video = QtWidgets.QPushButton("Import video…")
        import_video.setToolTip(
            "Use a face video as a take: for the selected line, or on its own when no line is selected"
        )
        import_video.clicked.connect(self._import_video)
        video_buttons.addWidget(import_video)
        self.play_take_button = QtWidgets.QPushButton("▶ Play take on head")
        self.play_take_button.setToolTip("Play the selected take's video and drive the head from it live")
        self.play_take_button.clicked.connect(self._toggle_take_playback)
        video_buttons.addWidget(self.play_take_button)
        video_buttons.addStretch(1)
        takes_layout.addLayout(video_buttons)
        self.auto_extract_check = QtWidgets.QCheckBox("Extract the face automatically after each take")
        self.auto_extract_check.setChecked(bool(self._config.auto_extract))
        self.auto_extract_check.toggled.connect(self._save_config)
        takes_layout.addWidget(self.auto_extract_check)
        layout.addWidget(takes_box)

        setup = QtWidgets.QGroupBox("Capture setup")
        form = QtWidgets.QFormLayout(setup)
        python_row = QtWidgets.QHBoxLayout()
        self.python_edit = QtWidgets.QLineEdit(self._config.mediapipe_python)
        self.python_edit.setPlaceholderText("Python with mediapipe + opencv (Detect finds it)")
        self.python_edit.editingFinished.connect(self._save_config)
        python_row.addWidget(self.python_edit, 1)
        detect = QtWidgets.QPushButton("Detect")
        detect.clicked.connect(self._detect_python)
        python_row.addWidget(detect)
        form.addRow("MediaPipe Python", python_row)
        model_row = QtWidgets.QHBoxLayout()
        model = resolve_model(self._config, self._root)
        self.model_edit = QtWidgets.QLineEdit(str(model) if model else self._config.face_landmarker_model)
        self.model_edit.setPlaceholderText(f"face_landmarker.task (or put it in {self._root / 'models'})")
        self.model_edit.editingFinished.connect(self._save_config)
        model_row.addWidget(self.model_edit, 1)
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self._browse_model)
        model_row.addWidget(browse)
        form.addRow("Face model", model_row)
        layout.addWidget(setup)
        return panel

    def _build_head_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        row = QtWidgets.QHBoxLayout()
        self.head_edit = QtWidgets.QLineEdit(self._config.head_resref)
        self.head_edit.setPlaceholderText("Head resref, e.g. pmhc01")
        self.head_edit.returnPressed.connect(self._load_head_resref)
        row.addWidget(self.head_edit, 1)
        load = QtWidgets.QPushButton("Load head")
        load.clicked.connect(self._load_head_resref)
        row.addWidget(load)
        main_model = QtWidgets.QPushButton("Use main window model")
        main_model.setToolTip("Use the head open in Ghost Studio's main viewport (the one you are working on)")
        main_model.clicked.connect(self._use_main_window_head)
        row.addWidget(main_model)
        layout.addLayout(row)
        self._head_holder = QtWidgets.QStackedLayout()
        placeholder = QtWidgets.QLabel("Load a head to see the performance on it live.")
        placeholder.setAlignment(QtCore.Qt.AlignCenter)
        placeholder.setWordWrap(True)
        self._head_holder.addWidget(placeholder)
        holder = QtWidgets.QWidget()
        holder.setLayout(self._head_holder)
        holder.setMinimumSize(320, 240)
        layout.addWidget(holder, 1)
        live = QtWidgets.QHBoxLayout()
        self.live_check = QtWidgets.QCheckBox("Live")
        self.live_check.setChecked(True)
        self.live_check.setToolTip("Track the camera live and drive the head")
        self.live_check.toggled.connect(self._sync_live_tracker)
        live.addWidget(self.live_check)
        self.turn_check = QtWidgets.QCheckBox("Head turn")
        self.turn_check.setChecked(True)
        self.turn_check.toggled.connect(self._sync_driver_options)
        live.addWidget(self.turn_check)
        self.extras_check = QtWidgets.QCheckBox("Brows, lids, eyes")
        self.extras_check.setChecked(True)
        self.extras_check.setToolTip(
            "Experimental: brow bones, eyelids and eye look. A LIP file stores only the mouth."
        )
        self.extras_check.toggled.connect(self._sync_driver_options)
        live.addWidget(self.extras_check)
        neutral = QtWidgets.QPushButton("Set neutral")
        neutral.setToolTip("Look at the camera with a relaxed face, then press")
        neutral.clicked.connect(lambda: self._start_calibration(_AUTO_CALIBRATION_FRAMES))
        live.addWidget(neutral)
        self.live_label = QtWidgets.QLabel()
        live.addWidget(self.live_label, 1)
        layout.addLayout(live)
        return panel

    # ── Live head ────────────────────────────────────────────────────────────
    def _manager(self):
        if self._resource_manager is not None:
            return self._resource_manager
        getter = getattr(self.parent(), "_get_resource_manager", None)
        if callable(getter):
            try:
                self._resource_manager = getter()
            except Exception:
                self._resource_manager = None
        if self._resource_manager is None:
            try:
                from src.core.assets.resource_manager import ResourceManager

                manager = ResourceManager()
                if self._settings.get("k1_dir"):
                    manager.set_k1_dir(self._settings["k1_dir"])
                if self._settings.get("k2_dir"):
                    manager.set_k2_dir(self._settings["k2_dir"])
                self._resource_manager = manager
            except Exception:
                self._resource_manager = None
        return self._resource_manager

    def _load_head_resref(self) -> None:
        resref = self.head_edit.text().strip().lower()
        if not resref:
            return
        manager = self._manager()
        if manager is None:
            self._status("No game resource manager: set the K1/K2 folders in Settings.")
            return
        game = self._game()
        model = manager.load_model(resref, game)
        if model is None:
            self._status(f"Head not found: {game}:{resref}", 8000)
            return
        self._use_head(model, game, f"{game}:{resref}")

    def _use_main_window_head(self) -> None:
        parent = self.parent()
        model = getattr(parent, "_current_model", None)
        if model is None:
            self._status("The main window has no loaded model.", 8000)
            return
        game = "K2" if str(getattr(parent, "_current_game", "K1") or "K1").upper().startswith("K2") else "K1"
        self._use_head(model, game, str(getattr(model, "name", "main window model")))

    def _ensure_head_view(self):
        if self._head_view is None:
            from src.gui.qt_lib.viewports.qt_viewport import QtMainViewportWidget

            view = QtMainViewportWidget(self, map_studio_authoring_chrome=False)
            view.setObjectName("facialMocapHeadViewport")
            set_settings = getattr(view, "set_renderer_settings", None)
            if callable(set_settings):
                try:
                    from src.core.rendering.renderer_settings import RendererSettings

                    set_settings(RendererSettings.from_settings(self._settings))
                except Exception:
                    pass
            self._head_holder.addWidget(view)
            self._head_view = view
        self._head_holder.setCurrentWidget(self._head_view)
        return self._head_view

    def _use_head(self, model, game: str, label: str) -> None:
        from src.core.animation.animation_engine import SuperModelResolver
        from src.core.characters.character_builder import LIPPlayback
        from src.core.facial_mocap.live_head import LiveHeadDriver

        manager = self._manager()
        if manager is not None:
            SuperModelResolver.configure(manager)
        playback = LIPPlayback()
        has_talk = playback.load_talk_animation(model)
        try:
            driver = LiveHeadDriver(model, playback if has_talk else None)
        except Exception as error:
            self._status(f"Cannot drive {label}: {error}")
            return
        view = self._ensure_head_view()
        set_manager = getattr(view, "set_resource_manager", None)
        if manager is not None and callable(set_manager):
            set_manager(manager, game)
        view.load_model(model, "")
        frame_all = getattr(view, "frame_all", None)
        if callable(frame_all):
            try:
                frame_all()
            except Exception:
                pass
        if hasattr(view, "set_anim_base_pose"):
            view.set_anim_base_pose(driver.neutral_pose())
        if self._live_names:
            driver.set_names(self._live_names)
        self._driver = driver
        self._sync_driver_options()
        self._config.head_resref = self.head_edit.text().strip()
        self._save_config()
        self._start_calibration(_AUTO_CALIBRATION_FRAMES)
        self._sync_live_tracker()
        note = "" if has_talk else " (no talk animation found: the mouth cannot move)"
        self._status(f"Live head: {label}{note}. Hold a relaxed face for a moment to calibrate.", 10000)

    def _sync_driver_options(self, *_args) -> None:
        if self._driver is not None:
            self._driver.head_turn = self.turn_check.isChecked()
            self._driver.extras = self.extras_check.isChecked()

    def _start_calibration(self, frames: int = 0) -> None:
        if self._driver is None:
            return
        self._driver.begin_calibration()
        self._auto_calibration = int(frames)

    def _finish_calibration(self) -> None:
        if self._driver is not None and self._driver.end_calibration():
            self._status("Neutral face calibrated.", 4000)
        self._auto_calibration = 0

    def _sync_live_tracker(self, *_args) -> None:
        want = self.live_check.isChecked() and self.isVisible()
        python = self.python_edit.text().strip()
        model = resolve_model(self._config, self._root)
        if want and (not python or not Path(python).is_file() or model is None):
            self.live_label.setText("Live needs the MediaPipe Python and face model (Capture setup).")
            return
        if want and not self._tracker.active:
            self._tracker.start(python, model)
        elif not want and self._tracker.active:
            self._tracker.stop()

    def _on_live_state(self, state: str) -> None:
        if state == "starting":
            self.live_label.setText("Live: starting MediaPipe…")
        elif state == "ready":
            self.live_label.setText("Live: tracking")
        else:
            self.live_label.setText(f"Live {state}")

    def _on_video_frame(self, frame) -> None:
        if not self._tracker.active or not self.live_check.isChecked():
            return
        try:
            image = frame.toImage()
        except Exception:
            return
        self._tracker.submit(image)

    def _on_live_result(self, record: dict) -> None:
        names = record.get("names")
        if names:
            self._live_names = list(names)
            if self._driver is not None:
                self._driver.set_names(self._live_names)
        self._live_frames += 1
        self._live_face = record.get("w") is not None
        if self._fps_clock.elapsed() >= 1000:
            fps = self._live_frames * 1000.0 / max(1, self._fps_clock.elapsed())
            self.live_label.setText(f"Live: {fps:.0f} fps · {'face found' if self._live_face else 'no face'}"
                                    + ("" if self._driver is None or self._driver.calibrated else " · calibrating"))
            self._live_frames = 0
            self._fps_clock.restart()
        if self._driver is None or not self._live_face:
            return
        pose = self._driver.pose(record.get("w"), record.get("m"), float(record.get("t", 0)) / 1000.0)
        if self._auto_calibration > 0:
            self._auto_calibration -= 1
            if self._auto_calibration == 0:
                self._finish_calibration()
        if pose is not None and self._head_view is not None and hasattr(self._head_view, "set_animation_pose"):
            self._head_view.set_animation_pose(pose, name="facial_mocap_live", time=0.0, length=1.0)

    # ── Window hooks ─────────────────────────────────────────────────────────
    def apply_ghost_theme(self, theme) -> None:  # GhostStudio theme surface
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._camera is None:
            self._on_camera_changed()
            self._on_mic_changed()
        QtCore.QTimer.singleShot(0, self._sync_live_tracker)

    def closeEvent(self, event) -> None:
        if self._rec_state != "idle":
            self._stop_recording()
        self._player.stop()
        self._stop_take_playback()
        self._tracker.stop()
        if self._camera is not None:
            self._camera.stop()
            self._camera = None
        if self._process is not None and self._process.state() != QtCore.QProcess.NotRunning:
            self._process.kill()
        super().closeEvent(event)

    def _status(self, text: str, timeout: int = 0) -> None:
        self.statusBar().showMessage(text, timeout)

    def _save_config(self, *_args) -> None:
        self._config.mediapipe_python = self.python_edit.text().strip()
        self._config.face_landmarker_model = self.model_edit.text().strip()
        self._config.count_in_seconds = int(self.countin_spin.value())
        self._config.auto_extract = self.auto_extract_check.isChecked()
        camera = self.camera_combo.currentData()
        mic = self.mic_combo.currentData()
        self._config.camera_id = bytes(camera.id()).hex() if camera is not None else ""
        self._config.microphone_id = bytes(mic.id()).hex() if mic is not None else ""
        try:
            self._config.save(self._root)
        except OSError as error:
            self._status(f"Could not save capture setup: {error}")

    # ── Line library ─────────────────────────────────────────────────────────
    def _game(self) -> str:
        return self.game_combo.currentText()

    def _index_path(self) -> Path:
        return line_index.default_index_path(self._root, self._game())

    def _on_game_changed(self, *_args) -> None:
        info = line_index.index_info(self._index_path())
        if info:
            self.index_label.setText(
                f"{info.get('lines', 0):,} lines · {info.get('voicedLines', 0):,} voiced · "
                f"{info.get('voicedWithLip', 0):,} with LIP · built {info.get('builtAt', '?')}"
            )
            self.build_button.setText("Rebuild Line Library")
        else:
            self.index_label.setText("No line library yet for this game: press Build.")
            self.build_button.setText("Build Line Library")
        self._run_search()

    def _game_dir(self, game: str) -> Optional[Path]:
        value = str(self._settings.get("k1_dir" if game == "K1" else "k2_dir") or "").strip()
        if value and (Path(value) / "dialog.tlk").is_file():
            return Path(value)
        chosen = QtWidgets.QFileDialog.getExistingDirectory(
            self, f"Choose the {game} game folder (the one with dialog.tlk)"
        )
        if chosen and (Path(chosen) / "dialog.tlk").is_file():
            self._settings["k1_dir" if game == "K1" else "k2_dir"] = chosen
            return Path(chosen)
        return None

    def _start_index_build(self) -> None:
        if self._index_thread is not None and self._index_thread.is_alive():
            return
        game = self._game()
        game_dir = self._game_dir(game)
        if game_dir is None:
            self._status(f"No {game} folder with dialog.tlk was chosen.")
            return
        self.build_button.setEnabled(False)
        self.game_combo.setEnabled(False)
        self.index_progress.setRange(0, 0)
        self.index_progress.show()
        self._gc_guard_enter()
        out = self._index_path()

        def work() -> None:
            try:
                summary = line_index.build_index(
                    game, game_dir, out, lambda stage, done, total: self.indexProgress.emit(stage, done, total)
                )
                self.indexFinished.emit(game, summary)
            except Exception as error:  # reported on the GUI thread
                self.indexFinished.emit(game, f"{type(error).__name__}: {error}")

        self._index_thread = threading.Thread(target=work, name="facial-line-index", daemon=True)
        self._index_thread.start()

    def _on_index_progress(self, stage: str, done: int, total: int) -> None:
        self.index_progress.setRange(0, max(1, total))
        self.index_progress.setValue(done)
        self.index_progress.setFormat(f"{stage} %v/%m")
        self._status(f"{self._game()}: {stage}…")

    def _on_index_finished(self, game: str, result) -> None:
        self._gc_guard_exit()
        self.index_progress.hide()
        self.build_button.setEnabled(True)
        self.game_combo.setEnabled(True)
        if isinstance(result, dict):
            self._status(f"{game} line library: {result['lines']:,} lines in {result['seconds']} s", 8000)
        else:
            self._status(f"{game} line library failed: {result}")
        self._on_game_changed()

    def _gc_guard_enter(self) -> None:
        if self._gc_guard_count == 0:
            self._gc_was_enabled = gc.isenabled()
            gc.disable()
            self._gc_timer.start()
        self._gc_guard_count += 1

    def _gc_guard_exit(self) -> None:
        self._gc_guard_count = max(0, self._gc_guard_count - 1)
        if self._gc_guard_count == 0:
            self._gc_timer.stop()
            if self._gc_was_enabled:
                gc.enable()

    def _run_search(self) -> None:
        try:
            self._lines = line_index.search(
                self._index_path(),
                self.search_edit.text(),
                voiced_only=self.voiced_check.isChecked(),
                missing_lip_only=self.missing_lip_check.isChecked(),
                speaker=self.speaker_edit.text(),
                limit=1000,
            )
        except Exception as error:
            self._lines = []
            self._status(f"Search failed: {error}")
        self.table.setUpdatesEnabled(False)
        self.table.setRowCount(len(self._lines))
        for row, line in enumerate(self._lines):
            values = (
                line.text,
                line.speaker or ("(owner)" if line.node_kind == "entry" else ""),
                line.module,
                line.dlg,
                line.vo_resref + ("" if line.vo_path or not line.vo_resref else " (no file)"),
                "✓" if line.has_lip else ("—" if line.vo_resref else ""),
            )
            for column, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                if column == 0:
                    item.setToolTip(line.text)
                self.table.setItem(row, column, item)
        self.table.setUpdatesEnabled(True)
        shown = len(self._lines)
        self.count_label.setText(f"{shown:,} lines shown" + (" (first 1,000)" if shown >= 1000 else ""))

    def _on_line_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows or self._rec_state != "idle":
            return
        self._line = self._lines[rows[0].row()]
        line = self._line
        self.line_text.setText(f"“{line.text}”")
        details = [
            line.speaker or "(dialog owner)" if line.node_kind == "entry" else "Player",
            f"{line.module}/{line.dlg} {line.node_kind} {line.node_index}",
            f"voice {line.vo_resref}" if line.vo_resref else "no voice resref",
            "voice file found" if line.vo_path else "no voice file",
            f"LIP in {line.lip_source}" if line.has_lip else "no LIP yet",
        ]
        if line.emotion_id or line.facial_id:
            details.append(f"emotion {line.emotion_id} · facial anim {line.facial_id}")
        self.line_meta.setText(" · ".join(details))
        self._refresh_takes()

    # ── Voice playback ───────────────────────────────────────────────────────
    def _playable_file(self, line: line_index.DialogueLine) -> Optional[Path]:
        if not line.vo_path:
            return None
        source = Path(line.vo_path)
        cache = self._root / "cache"
        cache.mkdir(parents=True, exist_ok=True)
        for suffix in (".wav", ".mp3"):
            cached = cache / f"{line.vo_resref.lower()}{suffix}"
            if cached.is_file() and cached.stat().st_mtime >= source.stat().st_mtime:
                return cached
        raw = source.read_bytes()
        try:
            from pykotor.resource.formats.wav import get_playable_bytes, read_wav

            data = bytes(get_playable_bytes(read_wav(raw)))
        except Exception:
            data = raw
        is_mp3 = data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0)
        cached = cache / f"{line.vo_resref.lower()}{'.mp3' if is_mp3 else '.wav'}"
        cached.write_bytes(data)
        return cached

    def _load_line_audio(self) -> bool:
        if self._line is None:
            return False
        try:
            path = self._playable_file(self._line)
        except OSError as error:
            self._status(f"Could not read the voice file: {error}")
            return False
        if path is None:
            return False
        self._player.setSource(QtCore.QUrl.fromLocalFile(str(path)))
        return True

    def _play_line(self) -> None:
        if self._rec_state != "idle":
            return
        if self._load_line_audio():
            self._player.play()
        else:
            self._status("This line has no voice file to play.", 5000)

    # ── Devices ──────────────────────────────────────────────────────────────
    def _fill_devices(self) -> None:
        for combo, devices, saved in (
            (self.camera_combo, QtMultimedia.QMediaDevices.videoInputs(), self._config.camera_id),
            (self.mic_combo, QtMultimedia.QMediaDevices.audioInputs(), self._config.microphone_id),
        ):
            combo.blockSignals(True)
            combo.clear()
            for device in devices:
                combo.addItem(device.description(), device)
                if saved and bytes(device.id()).hex() == saved:
                    combo.setCurrentIndex(combo.count() - 1)
            if not devices:
                combo.addItem("(none found)", None)
            combo.blockSignals(False)

    def _on_camera_changed(self, *_args) -> None:
        device = self.camera_combo.currentData()
        if self._camera is not None:
            self._camera.stop()
            self._camera.deleteLater()
            self._camera = None
        if device is None:
            self._status("No camera found.")
            return
        camera = QtMultimedia.QCamera(device, self)
        best = None
        for fmt in device.videoFormats():
            size = fmt.resolution()
            score = (fmt.maxFrameRate() >= 29, -abs(size.width() - 1280) - abs(size.height() - 720))
            if best is None or score > best[0]:
                best = (score, fmt)
        if best is not None:
            camera.setCameraFormat(best[1])
        camera.errorOccurred.connect(lambda _e, text: self._status(f"Camera error: {text}"))
        self._session.setCamera(camera)
        camera.start()
        self._camera = camera
        self._save_config()

    def _on_mic_changed(self, *_args) -> None:
        device = self.mic_combo.currentData()
        if device is None:
            self._session.setAudioInput(None)
            self._audio_in = None
            return
        self._audio_in = QtMultimedia.QAudioInput(device, self)
        self._session.setAudioInput(self._audio_in)
        self._save_config()

    # ── Recording ────────────────────────────────────────────────────────────
    def _rec_now(self) -> float:
        return float(self._rec_t0 + self._rec_clock.elapsed())

    def _set_recording_ui(self, active: bool) -> None:
        self.record_button.setEnabled(not active)
        self.stop_button.setEnabled(active)
        self.table.setEnabled(not active)
        self.game_combo.setEnabled(not active)
        self.camera_combo.setEnabled(not active)
        self.mic_combo.setEnabled(not active)

    def _start_take(self) -> None:
        if self._rec_state != "idle":
            return
        if self._playing_take:
            self._status("Stop the take playback first.", 5000)
            return
        if self._line is None:
            self._status("Pick a line first.", 5000)
            return
        if self._camera is None:
            self._status("No camera is running.", 5000)
            return
        self._player.stop()
        has_audio = self._load_line_audio()
        self._take = self._store.new_take(self._game(), self._line)
        self._take.meta.update({
            "camera": self.camera_combo.currentText(),
            "microphone": self.mic_combo.currentText(),
            "countInS": int(self.countin_spin.value()),
            "voFile": self._line.vo_path,
            "hasVoice": has_audio,
        })
        self._vo_start_ms = None
        self._vo_request_ms = None
        self._last_duration = 0
        self._recorder.setOutputLocation(QtCore.QUrl.fromLocalFile(str(self._take.path / "take.mp4")))
        self._rec_state = "arming"
        self._set_recording_ui(True)
        self.banner.setStyleSheet("color: #ffd84d;")
        self.banner.setText("Starting camera…")
        self._recorder.record()

    def _on_rec_duration(self, duration: int) -> None:
        self._last_duration = int(duration)
        if self._rec_state == "arming" and duration > 0:
            self._rec_t0 = int(duration)
            self._rec_clock.start()
            self._rec_state = "countin"
            self._countdown = int(self.countin_spin.value())
            if self._countdown > 0:
                self._start_calibration(0)
            if self._countdown <= 0:
                self._start_line()
            else:
                self.banner.setText(f"{self._countdown}  — neutral face")
                self._countin_timer.start()

    def _on_countin_tick(self) -> None:
        self._countdown -= 1
        if self._countdown > 0:
            self.banner.setText(f"{self._countdown}  — neutral face")
            return
        self._countin_timer.stop()
        self._start_line()

    def _start_line(self) -> None:
        if self._driver is not None and self._auto_calibration == 0:
            self._finish_calibration()
        self._rec_state = "line"
        self.banner.setStyleSheet("color: #ff2f45;")
        if self._take is not None and self._take.meta.get("hasVoice"):
            self.banner.setText("● Perform the line")
            self._vo_request_ms = self._rec_now()
            self._player.play()
        else:
            self.banner.setText("● Recording — press Stop when done")
            self._vo_start_ms = self._rec_now()

    def _on_player_position(self, position: int) -> None:
        if self._rec_state == "line" and self._vo_start_ms is None and position > 0:
            self._vo_start_ms = self._rec_now() - float(position)

    def _on_player_status(self, status) -> None:
        if status == QtMultimedia.QMediaPlayer.MediaStatus.EndOfMedia and self._rec_state == "line":
            self._rec_state = "tail"
            self.banner.setText("● …")
            QtCore.QTimer.singleShot(int(float(self._config.tail_seconds) * 1000), self._stop_recording)

    def _stop_recording(self) -> None:
        if self._rec_state in ("idle", "stopping"):
            return
        self._countin_timer.stop()
        if self._take is not None and self._take.meta.get("hasVoice"):
            self._take.meta["voDurationMs"] = int(self._player.duration())
        self._player.stop()
        self._rec_state = "stopping"
        self.banner.setStyleSheet("")
        self.banner.setText("Saving take…")
        if self._recorder.recorderState() != QtMultimedia.QMediaRecorder.RecorderState.StoppedState:
            self._recorder.stop()
        else:
            self._finish_take()

    def _on_recorder_state(self, state) -> None:
        if state == QtMultimedia.QMediaRecorder.RecorderState.StoppedState and self._rec_state != "idle":
            self._finish_take()

    def _on_recorder_error(self, _error, text: str) -> None:
        self._status(f"Recording error: {text}")
        if self._rec_state != "idle":
            self._countin_timer.stop()
            self._player.stop()
            self._finish_take(failed=text)

    def _finish_take(self, failed: str = "") -> None:
        take = self._take
        self._rec_state = "idle"
        self._take = None
        self._set_recording_ui(False)
        self.banner.setStyleSheet("")
        self.banner.setText("")
        if take is None:
            return
        actual = self._recorder.actualLocation().toLocalFile()
        if actual:
            take.meta["videoFile"] = Path(actual).name
        vo_start = self._vo_start_ms if self._vo_start_ms is not None else self._vo_request_ms
        take.meta.update({
            "recordedMs": int(self._last_duration),
            "voStartMs": round(float(vo_start), 1) if vo_start is not None else None,
            "syncMethod": "player position vs recorder clock" if self._vo_start_ms is not None
                          else "play request vs recorder clock",
        })
        if failed:
            take.meta["error"] = failed
        take.save()
        self._refresh_takes(select=take.name)
        if failed:
            return
        self._status(f"Saved {take.name} ({take.meta['recordedMs'] / 1000.0:.1f} s).", 6000)
        if self.auto_extract_check.isChecked() and take.video.is_file():
            self._queue_extract(take)

    # ── Takes ────────────────────────────────────────────────────────────────
    def _refresh_takes(self, select: str = "") -> None:
        self.takes_list.clear()
        if self._line is None:
            return
        for take in self._store.takes(self._game(), self._line.key):
            item = QtWidgets.QListWidgetItem(take.summary())
            item.setData(QtCore.Qt.UserRole, str(take.path))
            self.takes_list.addItem(item)
            if take.name == select or (not select):
                self.takes_list.setCurrentItem(item)

    def _selected_take(self) -> Optional[Take]:
        item = self.takes_list.currentItem()
        if item is None:
            return None
        path = Path(item.data(QtCore.Qt.UserRole))
        try:
            meta = json.loads((path / "take.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        return Take(path, meta)

    def _open_take_folder(self) -> None:
        take = self._selected_take()
        target = take.path if take else (self._store.line_dir(self._game(), self._line.key) if self._line else self._root)
        target.mkdir(parents=True, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(target)))

    # ── Video takes ──────────────────────────────────────────────────────────
    def _import_video(self) -> None:
        if self._rec_state != "idle":
            return
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Choose a face video", "",
            "Videos (*.mp4 *.mov *.m4v *.avi *.mkv *.webm *.wmv);;All files (*)",
        )
        if not path:
            return
        source = Path(path)
        line = self._line
        if line is None:
            line = SimpleNamespace(
                key=f"video_{line_index._safe(source.stem)}", vo_resref="", vo_path="", text=source.name,
                speaker="", module="", dlg="", node_kind="video", node_index=0,
            )
            start_s, ok = 0.0, True
        else:
            start_s, ok = QtWidgets.QInputDialog.getDouble(
                self, "Voice line start",
                "Seconds into the video where the voice line starts\n(0 if it starts with the line):",
                0.0, 0.0, 36000.0, 2,
            )
        if not ok:
            return
        take = self._store.new_take(self._game(), line)
        target = take.path / f"take{source.suffix.lower() or '.mp4'}"
        self._status(f"Copying {source.name}…")
        QtWidgets.QApplication.processEvents()
        try:
            shutil.copy2(source, target)
        except OSError as error:
            self._status(f"Could not copy the video: {error}")
            return
        take.meta.update({
            "source": "video",
            "sourceVideo": str(source),
            "videoFile": target.name,
            "voStartMs": round(float(start_s) * 1000.0, 1),
            "syncMethod": "set by hand on import",
            "voFile": line.vo_path,
            "hasVoice": bool(line.vo_path),
        })
        take.save()
        if self._line is None:
            # Show the standalone video take in the booth so it can be played, extracted and LIP-drafted.
            self._line = line
            self.line_text.setText(source.name)
            self.line_meta.setText("Standalone video take (not tied to a dialogue line)")
            self._status(f"Imported {source.name} as {take.name}.", 8000)
        else:
            self._status(f"Imported {source.name} as {take.name} for this line.", 8000)
        self._refresh_takes(select=take.name)
        if self.auto_extract_check.isChecked():
            self._queue_extract(take)

    def _toggle_take_playback(self) -> None:
        if self._playing_take:
            self._stop_take_playback()
            return
        if self._rec_state != "idle":
            return
        take = self._selected_take()
        if take is None or not take.video.is_file():
            self._status("Select a take with a video first.", 5000)
            return
        if self._driver is None:
            self._status("Load a head first to see the take on it.", 5000)
        elif not self.live_check.isChecked():
            self._status("Turn on Live to drive the head from the video.", 5000)
        self._player.stop()
        self._session.setVideoOutput(None)
        self._video_player.setVideoOutput(self.video_widget)
        self._video_player.setSource(QtCore.QUrl.fromLocalFile(str(take.video)))
        self._playing_take = True
        if take.meta.get("source") == "video":
            # Someone else's face: learn its neutral from the opening frames.
            self._start_calibration(_AUTO_CALIBRATION_FRAMES)
        self.play_take_button.setText("■ Stop playback")
        self.record_button.setEnabled(False)
        self.banner.setStyleSheet("color: #38d9ff;")
        self.banner.setText(f"▶ {take.name}")
        self._video_player.play()

    def _stop_take_playback(self) -> None:
        if not self._playing_take:
            return
        self._playing_take = False
        self._video_player.stop()
        self._video_player.setVideoOutput(None)
        self._session.setVideoOutput(self.video_widget)
        self.play_take_button.setText("▶ Play take on head")
        self.record_button.setEnabled(True)
        self.banner.setStyleSheet("")
        self.banner.setText("")

    def _on_video_player_status(self, status) -> None:
        if status in (QtMultimedia.QMediaPlayer.MediaStatus.EndOfMedia,
                      QtMultimedia.QMediaPlayer.MediaStatus.InvalidMedia):
            if status == QtMultimedia.QMediaPlayer.MediaStatus.InvalidMedia:
                self._status("This video cannot be played here (the face extraction may still read it).", 8000)
            self._stop_take_playback()

    # ── MediaPipe extraction (separate Python process) ───────────────────────
    def _extract_selected(self) -> None:
        take = self._selected_take()
        if take is None or not take.video.is_file():
            self._status("Select a recorded take first.", 5000)
            return
        self._queue_extract(take)

    def _queue_extract(self, take: Take) -> None:
        python = self.python_edit.text().strip()
        model = resolve_model(self._config, self._root)
        if not python or not Path(python).is_file():
            self._status("Set the MediaPipe Python first (press Detect).", 8000)
            return
        if model is None:
            self._status("Set the face model (face_landmarker.task) first.", 8000)
            return
        self._extract_queue.append(take)
        if self._process is None:
            self._run_next_extract()

    def _run_next_extract(self) -> None:
        if not self._extract_queue:
            self._process = None
            return
        take = self._extract_queue.pop(0)
        model = resolve_model(self._config, self._root)
        process = QtCore.QProcess(self)
        process.setProgram(self.python_edit.text().strip())
        process.setArguments([
            str(worker_script()), "--video", str(take.video), "--model", str(model),
            "--out", str(take.capture), "--vo-start-ms", str(take.meta.get("voStartMs") or 0),
        ])
        output: list[str] = []

        def read() -> None:
            text = bytes(process.readAllStandardOutput()).decode("utf-8", "replace")
            for line in text.splitlines():
                output.append(line)
                if line.startswith("PROGRESS\t"):
                    _tag, done, total = line.split("\t")
                    self._status(f"Extracting face from {take.name}: frame {done}/{total}")

        def finished(code: int, _status) -> None:
            read()
            errors = bytes(process.readAllStandardError()).decode("utf-8", "replace").strip()
            done = next((l for l in reversed(output) if l.startswith("DONE\t")), "")
            if code == 0 and done:
                summary = json.loads(done.split("\t", 1)[1])
                take.meta["capture"] = summary
                take.save()
                self._status(
                    f"{take.name}: face tracked in {round(100 * summary['coverage'])}% of "
                    f"{summary['frames']} frames.", 8000
                )
            else:
                last = errors.splitlines()[-1] if errors else f"exit code {code}"
                self._status(f"Face extraction failed for {take.name}: {last}")
            self._refresh_takes(select=take.name)
            process.deleteLater()
            self._process = None
            self._run_next_extract()

        process.readyReadStandardOutput.connect(read)
        process.finished.connect(finished)
        self._process = process
        self._status(f"Extracting face from {take.name}…")
        process.start()

    def _detect_python(self) -> None:
        if self._process is not None:
            self._status("Wait for the running extraction to finish.", 5000)
            return
        self._probe_queue = python_candidates(self._config)
        self._status("Looking for a Python with mediapipe and opencv…")
        self._probe_next()

    def _probe_next(self) -> None:
        if not self._probe_queue:
            self._status("No Python with mediapipe + opencv found. Install them (pip install mediapipe "
                         "opencv-python) and press Detect again, or type the path.")
            return
        program, args = self._probe_queue.pop(0)
        process = QtCore.QProcess(self)
        process.setProgram(program)
        process.setArguments([*args, str(worker_script()), "--probe"])

        def finished(code: int, _status) -> None:
            text = bytes(process.readAllStandardOutput()).decode("utf-8", "replace")
            process.deleteLater()
            found = next((l.split("\t", 1)[1].strip() for l in text.splitlines() if l.startswith("OK\t")), "")
            if code == 0 and found:
                self.python_edit.setText(found)
                self._save_config()
                self._tracker.stop()
                self._sync_live_tracker()
                self._status(f"MediaPipe Python: {found}", 8000)
            else:
                self._probe_next()

        process.finished.connect(finished)
        def failed(error) -> None:
            if error == QtCore.QProcess.ProcessError.FailedToStart:  # no finished() follows
                process.deleteLater()
                self._probe_next()

        process.errorOccurred.connect(failed)
        process.start()

    def _browse_model(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Choose the MediaPipe face model", str(self._root), "MediaPipe task (*.task)"
        )
        if path:
            self.model_edit.setText(path)
            self._save_config()
            self._tracker.stop()
            self._sync_live_tracker()

    # ── LIP draft ────────────────────────────────────────────────────────────
    def _draft_lip_selected(self) -> None:
        take = self._selected_take()
        if take is None or not take.capture.is_file():
            self._status("Extract the face from a take first.", 5000)
            return
        duration_ms = take.meta.get("voDurationMs")
        try:
            summary = draft_lip_from_capture(
                take.capture, take.lip,
                duration_s=(float(duration_ms) / 1000.0) if duration_ms else None,
                min_hold_ms=int(self._config.min_hold_ms),
            )
        except Exception as error:
            self._status(f"LIP draft failed: {error}")
            return
        take.meta["lipDraft"] = summary
        take.save()
        self._refresh_takes(select=take.name)
        self._status(f"Draft LIP written: {take.lip} ({summary['keyframes']} keyframes).", 10000)
