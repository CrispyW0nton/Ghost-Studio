"""Shared services handed to every GhostStudio workspace page."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from PySide6 import QtCore, QtWidgets

log = logging.getLogger(__name__)


class _TaskSignals(QtCore.QObject):
    done = QtCore.Signal(object)
    failed = QtCore.Signal(str)


class _Task(QtCore.QRunnable):
    def __init__(self, fn: Callable[[], Any]) -> None:
        super().__init__()
        self.fn = fn
        self.signals = _TaskSignals()

    def run(self) -> None:
        try:
            result = self.fn()
        except Exception as exc:
            log.exception("Workspace task failed")
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")
        else:
            self.signals.done.emit(result)


class StudioContext(QtCore.QObject):
    """What a workspace page may ask of the main window."""

    toastRequested = QtCore.Signal(str, str)  # message, level: info | success | warning | error
    statusChanged = QtCore.Signal(str)

    def __init__(self, main_window: QtWidgets.QWidget | None = None, app_root: str | Path = ".") -> None:
        super().__init__(main_window)
        self.main_window = main_window
        self.app_root = Path(app_root)
        self._tasks: set[_Task] = set()

    def resource_manager(self):
        """The running ResourceManager (get / get_k1 / get_k2 / game_dir), or None."""
        get_manager = getattr(self.main_window, "_get_resource_manager", None)
        try:
            return get_manager() if callable(get_manager) else None
        except Exception:
            log.warning("Resource manager unavailable", exc_info=True)
            return None

    def game_dirs(self) -> dict[str, Path | None]:
        """Configured installation folders as {"K1": Path | None, "K2": Path | None}."""
        manager = self.resource_manager()
        out: dict[str, Path | None] = {}
        for game in ("K1", "K2"):
            value = manager.game_dir(game) if manager is not None else None
            out[game] = Path(value) if value else None
        return out

    def saved_dir(self, name: str) -> Path:
        """A writable per-feature folder: <app>/Saved/<name>."""
        path = self.app_root / "Saved" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def toast(self, message: str, level: str = "info") -> None:
        self.toastRequested.emit(str(message), level)

    def run_task(
        self,
        label: str,
        fn: Callable[[], Any],
        on_done: Callable[[Any], None],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        """Run ``fn`` on a worker thread and deliver the result on the UI thread."""
        task = _Task(fn)
        task.setAutoDelete(False)
        timer = QtCore.QElapsedTimer()
        timer.start()
        self._tasks.add(task)
        self.statusChanged.emit(f"{label}...")

        def done(result: Any) -> None:
            self._tasks.discard(task)
            self.statusChanged.emit(f"Last: {label} · {timer.elapsed() / 1000:.1f} s")
            on_done(result)

        def failed(message: str) -> None:
            self._tasks.discard(task)
            self.statusChanged.emit(f"{label} failed")
            if on_error is not None:
                on_error(message)
            else:
                self.toast(f"{label} failed. {message}", "error")

        # _TaskSignals lives on this thread, so queued calls land back here.
        task.signals.done.connect(done, QtCore.Qt.ConnectionType.QueuedConnection)
        task.signals.failed.connect(failed, QtCore.Qt.ConnectionType.QueuedConnection)
        QtCore.QThreadPool.globalInstance().start(task)
