"""Take folders, module setup and LIP drafts for Facial MOCAP and LIP.

Layout under the module root (``settings['facial_mocap_root']`` or
``Documents/GhostStudio/FacialMocapLip``, the same however GhostStudio is started)::

    config.json                        capture setup (MediaPipe Python, model, devices)
    line_index_k1.sqlite / _k2.sqlite  dialogue line libraries
    cache/<vo>.wav|mp3                 playable copies of voice lines
    takes/<game>/<line key>/take_###/  take.json, take.mp4, capture.json, <vo>.lip

A draft LIP from the webcam is a starting point: the mouth shapes come from what
the camera can see, so audio alignment of the real voice line stays the better
source for final mouth timing.
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

CONFIG_NAME = "config.json"
TAKE_META = "take.json"
MODEL_NAME = "face_landmarker.task"


def module_root(settings_data: Mapping[str, Any] | None, app_root: Path | str | None = None) -> Path:
    configured = str((settings_data or {}).get("facial_mocap_root") or "").strip()
    root = Path(configured) if configured else Path.home() / "Documents" / "GhostStudio" / "FacialMocapLip"
    root.mkdir(parents=True, exist_ok=True)
    return root


@dataclass
class MocapConfig:
    mediapipe_python: str = ""
    face_landmarker_model: str = ""
    camera_id: str = ""
    microphone_id: str = ""
    count_in_seconds: int = 3
    tail_seconds: float = 0.75
    min_hold_ms: int = 60
    auto_extract: bool = True
    head_resref: str = ""

    @classmethod
    def load(cls, root: Path) -> "MocapConfig":
        path = Path(root) / CONFIG_NAME
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    def save(self, root: Path) -> None:
        path = Path(root) / CONFIG_NAME
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def resolve_model(config: MocapConfig, root: Path) -> Path | None:
    for candidate in (
        config.face_landmarker_model,
        os.environ.get("GHOST_FACE_LANDMARKER_MODEL", ""),
        str(Path(root) / "models" / MODEL_NAME),
    ):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def python_candidates(config: MocapConfig) -> list[tuple[str, list[str]]]:
    """Interpreters to probe for mediapipe + cv2, most specific first."""

    import shutil

    found: list[tuple[str, list[str]]] = []
    for value in (config.mediapipe_python, os.environ.get("GHOST_MEDIAPIPE_PYTHON", "")):
        if value and Path(value).is_file():
            found.append((value, []))
    executable = Path(sys.executable)
    if executable.name.lower().startswith("python") and executable.is_file():
        found.append((str(executable), []))
    launcher = shutil.which("py")
    if launcher:
        found.append((launcher, []))
    unique: list[tuple[str, list[str]]] = []
    for program, args in found:
        if all(program.lower() != other.lower() for other, _ in unique):
            unique.append((program, args))
    return unique


def worker_script() -> Path:
    return Path(__file__).with_name("capture_worker.py")


# ── Takes ─────────────────────────────────────────────────────────────────────

@dataclass
class Take:
    path: Path
    meta: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def video(self) -> Path:
        return self.path / str(self.meta.get("videoFile") or "take.mp4")

    @property
    def capture(self) -> Path:
        return self.path / "capture.json"

    @property
    def lip(self) -> Path:
        stem = str(self.meta.get("voResref") or self.meta.get("lineKey") or "draft").lower()
        return self.path / f"{stem}.lip"

    def save(self) -> None:
        (self.path / TAKE_META).write_text(json.dumps(self.meta, indent=2), encoding="utf-8")

    def summary(self) -> str:
        parts = [self.name]
        duration = self.meta.get("recordedMs")
        if duration:
            parts.append(f"{duration / 1000.0:.1f} s")
        capture = self.meta.get("capture") or {}
        if capture:
            parts.append(f"face {round(100 * float(capture.get('coverage', 0)))}%")
        elif self.video.is_file():
            parts.append("not extracted")
        else:
            parts.append("no video")
        if self.lip.is_file():
            parts.append("LIP ✓")
        return " · ".join(parts)


class TakeStore:
    def __init__(self, root: Path):
        self.root = Path(root) / "takes"

    def line_dir(self, game: str, line_key: str) -> Path:
        return self.root / game.lower() / line_key

    def takes(self, game: str, line_key: str) -> list[Take]:
        folder = self.line_dir(game, line_key)
        if not folder.is_dir():
            return []
        result = []
        for path in sorted(folder.glob("take_*")):
            try:
                meta = json.loads((path / TAKE_META).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {}
            result.append(Take(path, meta))
        return result

    def new_take(self, game: str, line: Any) -> Take:
        folder = self.line_dir(game, line.key)
        folder.mkdir(parents=True, exist_ok=True)
        number = 1 + max((int(p.name.split("_")[-1]) for p in folder.glob("take_*")
                          if p.name.split("_")[-1].isdigit()), default=0)
        path = folder / f"take_{number:03d}"
        path.mkdir()
        take = Take(path, {
            "schema": "ghoststudio.facial-take.v1",
            "game": game,
            "lineKey": line.key,
            "voResref": line.vo_resref,
            "text": line.text,
            "speaker": line.speaker,
            "module": line.module,
            "dlg": line.dlg,
            "nodeKind": line.node_kind,
            "nodeIndex": line.node_index,
            "createdAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "videoFile": "take.mp4",
        })
        take.save()
        return take


# ── LIP drafts ────────────────────────────────────────────────────────────────

def _neutral_baseline(names: list[str], samples: list[dict]) -> tuple[dict[str, float], int]:
    """Median of each channel while the actor held still during the count-in."""

    rows = [s["weights"] for s in samples if s.get("weights") is not None and s.get("time", 0) < -0.3]
    if len(rows) < 5:
        return {}, 0
    return {name: statistics.median(row[i] for row in rows) for i, name in enumerate(names)}, len(rows)


def draft_lip_from_capture(capture_path: Path, out_path: Path, duration_s: float | None = None,
                           min_hold_ms: int = 60) -> dict:
    """Write a KOTOR LIP from a webcam capture's visible mouth shapes."""

    from pykotor.resource.formats.lip import LIP, LIPShape, bytes_lip
    from src.adapters.facial.arkit_performance import (
        arkit_to_kotor_weights,
        best_kotor_viseme,
        normalize_arkit_name,
    )

    capture = json.loads(Path(capture_path).read_text(encoding="utf-8"))
    names = [normalize_arkit_name(n) for n in capture.get("blendShapeNames") or []]
    samples = capture.get("samples") or []
    if not names:
        raise ValueError("The capture found no face; record again with your face lit and in frame.")
    baseline, baseline_frames = _neutral_baseline(names, samples)
    valid = [s for s in samples if s.get("weights") is not None and s.get("time", -1) >= 0]
    if duration_s is None or duration_s <= 0:
        duration_s = max((s["time"] for s in valid), default=0.0)
    valid = [s for s in valid if s["time"] <= duration_s]
    if not valid:
        raise ValueError("No tracked face frames fall inside the voice line.")

    runs: list[list[float]] = []  # [start time, shape]
    for sample in valid:
        channels = {}
        for name, value in zip(names, sample["weights"]):
            base = baseline.get(name, 0.0)
            channels[name] = max(0.0, (float(value) - base) / max(1.0e-3, 1.0 - base))
        shape = best_kotor_viseme(arkit_to_kotor_weights(channels))
        if not runs or runs[-1][1] != shape:
            runs.append([float(sample["time"]), shape])
    hold = max(0, min_hold_ms) / 1000.0
    kept: list[list[float]] = []
    for index, run in enumerate(runs):
        end = runs[index + 1][0] if index + 1 < len(runs) else duration_s
        if kept and end - run[0] < hold:
            continue  # too short to read on screen: the previous shape carries on
        if kept and kept[-1][1] == run[1]:
            continue
        kept.append(run)
    if not kept or kept[0][0] > 0.0:
        kept.insert(0, [0.0, 0])
    lip = LIP()
    lip.length = float(duration_s)
    for start, shape in kept:
        lip.add(round(start, 4), LIPShape(int(shape)))
    if kept[-1][1] != 0:
        lip.add(round(float(duration_s), 4), LIPShape.NEUTRAL)
    Path(out_path).write_bytes(bytes(bytes_lip(lip)))
    return {
        "lip": str(out_path),
        "keyframes": len(lip.frames),
        "durationS": round(float(duration_s), 3),
        "trackedFrames": len(valid),
        "neutralFrames": baseline_frames,
        "source": "webcam draft (visible mouth shapes)",
    }
