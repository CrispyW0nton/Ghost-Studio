"""Live transfer of webcam face tracking onto a KOTOR head.

Each tracked frame (MediaPipe's ARKit-style scores plus head matrix) becomes
one native ``AnimPose`` for the head:

* Mouth: the head's own KOTOR ``talk`` poses (one per LIP shape, from the head
  or its supermodel).  The strongest visible shape is blended in from neutral
  by how far the mouth moves, so the preview is exactly the shape set the game
  can play from a LIP file.
* Head turn: the tracked head rotation, relative to the calibrated neutral, is
  applied to ``Hturn_g`` (clamped).
* Extras (optional): brow bones, eyelid and eye rotations.  These go beyond
  what a LIP file stores and are a preview of the performance, not of the game.

Axis mapping: MediaPipe's face frame is +x subject's left, +y up, +z forward;
KOTOR heads face +Y with +Z up and the subject's left on -X.
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from src.adapters.facial.arkit_performance import (
    arkit_to_kotor_weights,
    best_kotor_viseme,
    normalize_arkit_name,
)
from src.core.animation import animation_engine
from src.core.animation.animation_engine import SuperModelResolver
from src.core.animation.facial_performance import blend_pose_mappings, pose_to_mapping

Quat = tuple[float, float, float, float]  # x, y, z, w

# MediaPipe face axes -> KOTOR head axes (rows: KOTOR X, Y, Z).
_BASIS = ((-1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, 1.0, 0.0))


def _qmul(a: Quat, b: Quat) -> Quat:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    )


def _axis_angle(axis: Sequence[float], angle: float) -> Quat:
    s = math.sin(angle * 0.5)
    return (axis[0] * s, axis[1] * s, axis[2] * s, math.cos(angle * 0.5))


def _quat_from_matrix(m: Sequence[Sequence[float]]) -> Quat:
    trace = m[0][0] + m[1][1] + m[2][2]
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        q = ((m[2][1] - m[1][2]) / s, (m[0][2] - m[2][0]) / s, (m[1][0] - m[0][1]) / s, 0.25 * s)
    elif m[0][0] > m[1][1] and m[0][0] > m[2][2]:
        s = math.sqrt(1.0 + m[0][0] - m[1][1] - m[2][2]) * 2.0
        q = (0.25 * s, (m[0][1] + m[1][0]) / s, (m[0][2] + m[2][0]) / s, (m[2][1] - m[1][2]) / s)
    elif m[1][1] > m[2][2]:
        s = math.sqrt(1.0 + m[1][1] - m[0][0] - m[2][2]) * 2.0
        q = ((m[0][1] + m[1][0]) / s, 0.25 * s, (m[1][2] + m[2][1]) / s, (m[0][2] - m[2][0]) / s)
    else:
        s = math.sqrt(1.0 + m[2][2] - m[0][0] - m[1][1]) * 2.0
        q = ((m[0][2] + m[2][0]) / s, (m[1][2] + m[2][1]) / s, 0.25 * s, (m[1][0] - m[0][1]) / s)
    n = math.sqrt(sum(v * v for v in q)) or 1.0
    return tuple(v / n for v in q)  # type: ignore[return-value]


def _rotation_from_flat(flat: Sequence[float]) -> list[list[float]]:
    """Orthonormal 3x3 rotation from a row-major 4x4 MediaPipe matrix."""

    cols = []
    for c in range(3):
        col = [float(flat[r * 4 + c]) for r in range(3)]
        n = math.sqrt(sum(v * v for v in col)) or 1.0
        cols.append([v / n for v in col])
    return [[cols[c][r] for c in range(3)] for r in range(3)]


def _matmul(a, b):
    return [[sum(a[r][k] * b[k][c] for k in range(3)) for c in range(3)] for r in range(3)]


def _transpose(a):
    return [[a[c][r] for c in range(3)] for r in range(3)]


_LIDS = ("eyellid", "eyerlid")
# Idle clips the game blinks in; their lid peak is the head's blink.
_BLINK_CLIPS = ("pause1", "pause2", "pause3", "listen")


def _clip_lid_peak(anim: Any) -> float:
    """Largest closing angle (deg, type-20 orientation about -X) of a clip's lid keys."""

    best = 0.0
    nodes = getattr(anim, "nodes", None) or ()
    for node in (nodes.values() if isinstance(nodes, dict) else nodes):
        if str(getattr(node, "name", "")).casefold() not in _LIDS:
            continue
        ctrls = getattr(node, "controllers", None) or ()
        for ctrl in (ctrls.values() if isinstance(ctrls, dict) else ctrls):
            if not isinstance(ctrl, Mapping) or ctrl.get("type") != 20:
                continue
            for q in ctrl.get("values") or ():
                if len(q) < 4:
                    continue
                x, y, z, w = (float(v) for v in q[:4])
                if w < 0.0:
                    x, w = -x, -w
                s = math.sqrt(x * x + y * y + z * z)
                if x < 0.0 and s > 1.0e-9:
                    best = max(best, math.degrees(2.0 * math.atan2(s, w)))
    return best


def lid_close_angle(model: Any, default: float = 40.0) -> float:
    """Degrees a full blink turns this head's lids: the lid peak of its idle
    clips (pause1-3 / listen, first found by name through the supermodel chain,
    as the game resolves them).  Heads differ a lot: retail S_Female03 heads
    blink at ~21 deg, the S_Female02 / S_Male chains at ~34 deg, heads with big
    eyeballs at 90-110 deg (KJA lid-class supermodels).  Falls back to the
    largest lid key of any clip, then to ``default``."""

    game = getattr(model, "game_version", None)
    game = getattr(game, "value", game)
    game = str(game) if game else None
    peaks: dict[str, float] = {}
    seen, current = set(), model
    while current is not None and len(seen) < 8:
        name = str(getattr(current, "name", "") or "").casefold()
        if name in seen:
            break
        seen.add(name)
        for anim in getattr(current, "animations", None) or ():
            clip = str(getattr(anim, "name", "") or "").casefold()
            if clip and clip not in peaks:
                peaks[clip] = _clip_lid_peak(anim)
        ref = str(getattr(current, "supermodel", "") or "")
        current = None
        if ref.casefold() not in ("", "null", "none"):
            try:
                current = SuperModelResolver.load_supermodel(ref, game)
            except Exception:
                current = None
    idle = max((peaks.get(c, 0.0) for c in _BLINK_CLIPS), default=0.0)
    if idle > 1.0:
        return idle
    anywhere = max(peaks.values(), default=0.0)
    return anywhere if anywhere > 1.0 else float(default)


def _clamp_quat(q: Quat, max_angle: float, strength: float) -> Quat:
    x, y, z, w = q
    if w < 0.0:
        x, y, z, w = -x, -y, -z, -w
    angle = 2.0 * math.acos(max(-1.0, min(1.0, w)))
    s = math.sqrt(max(0.0, 1.0 - w * w))
    if s < 1.0e-6:
        return (0.0, 0.0, 0.0, 1.0)
    axis = (x / s, y / s, z / s)
    return _axis_angle(axis, min(max_angle, angle * strength))


class LiveHeadDriver:
    """Turn tracked face frames into native poses for one head model."""

    def __init__(self, head_model: Any, playback: Any):
        self.model = head_model
        self.playback = playback  # character_builder.LIPPlayback with talk loaded, or None
        self.names: list[str] = []
        self.extras = True
        self.head_turn = True
        self.smoothing = 0.45  # 0 = raw, 1 = frozen
        self.max_turn = math.radians(45.0)
        # A full blink closes the lids as far as this head's own clips do.
        self.lid_close = math.radians(lid_close_angle(head_model))
        self._baseline: dict[str, float] = {}
        self._neutral_rot: list[list[float]] | None = None
        self._calibrating: list[tuple[list[float], list[float] | None]] | None = None
        self._previous: dict[str, dict] | None = None
        self._rest: dict[str, tuple[tuple, tuple]] = {}
        for name in ("Hturn_g", "f_lbrw_g", "f_rbrw_g", "f_mdbrw_g", "eyeLlid", "eyeRlid", "eyeLA", "eyeRA"):
            node = head_model.find_node(name) if hasattr(head_model, "find_node") else None
            if node is not None:
                self._rest[name.casefold()] = (
                    tuple(float(v) for v in node.position),
                    tuple(float(v) for v in node.rotation),
                )
        self._neutral = pose_to_mapping(playback.animation_pose_for_viseme(0)) if playback is not None else {}
        self._shape_cache: dict[int, dict[str, dict]] = {}

    # ── Calibration ──────────────────────────────────────────────────────────
    def set_names(self, names: Sequence[str]) -> None:
        self.names = [normalize_arkit_name(n) for n in names]

    def begin_calibration(self) -> None:
        self._calibrating = []

    def end_calibration(self) -> bool:
        frames = self._calibrating or []
        self._calibrating = None
        if len(frames) < 3 or not self.names:
            return False
        self._baseline = {
            name: sorted(frame[0][i] for frame in frames)[len(frames) // 2]
            for i, name in enumerate(self.names)
        }
        rotations = [frame[1] for frame in frames if frame[1]]
        if rotations:
            self._neutral_rot = _rotation_from_flat(rotations[len(rotations) // 2])
        return True

    @property
    def calibrated(self) -> bool:
        return bool(self._baseline)

    # ── Per-frame transfer ───────────────────────────────────────────────────
    def _shape(self, index: int) -> dict[str, dict]:
        if self.playback is None:
            return {}
        if index not in self._shape_cache:
            self._shape_cache[index] = pose_to_mapping(self.playback.animation_pose_for_viseme(index))
        return self._shape_cache[index]

    def channels(self, weights: Sequence[float]) -> dict[str, float]:
        result = {}
        for name, value in zip(self.names, weights):
            base = self._baseline.get(name, 0.0)
            result[name] = max(0.0, min(1.0, (float(value) - base) / max(1.0e-3, 1.0 - base)))
        return result

    def pose(self, weights: Sequence[float] | None, matrix: Sequence[float] | None, time_s: float = 0.0):
        if weights is None or not self.names:
            return None
        if self._calibrating is not None:
            self._calibrating.append((list(weights), list(matrix) if matrix else None))
        ch = self.channels(weights)

        def pair(base: str) -> float:
            return (ch.get(base + "Left", 0.0) + ch.get(base + "Right", 0.0)) * 0.5

        shape = best_kotor_viseme(arkit_to_kotor_weights(ch))
        intensity = max(
            ch.get("jawOpen", 0.0) * 1.6,
            ch.get("mouthFunnel", 0.0) * 1.2,
            ch.get("mouthPucker", 0.0) * 1.2,
            ch.get("mouthClose", 0.0) * 1.5,
            pair("mouthPress") * 1.3,
            pair("mouthStretch") * 1.3,
            pair("mouthSmile") * 1.1,
            pair("mouthLowerDown") * 1.3,
        )
        intensity = max(0.0, min(1.0, intensity))
        if shape == 0 or intensity < 0.05:
            target = self._neutral
        else:
            target = blend_pose_mappings(self._neutral, self._shape(shape), intensity)
        if self._previous is not None and self.smoothing > 0.0:
            target = blend_pose_mappings(self._previous, target, 1.0 - self.smoothing)
        self._previous = target
        records = {name: dict(record) for name, record in target.items()}

        if self.head_turn and matrix:
            self._apply_head_turn(records, matrix)
        if self.extras:
            self._apply_extras(records, ch)
        return self._to_pose(records, time_s)

    def _record(self, records: dict, name: str) -> dict | None:
        key = name.casefold()
        if key in records:
            return records[key]
        rest = self._rest.get(key)
        if rest is None:
            return None
        records[key] = {"name": name, "position": rest[0], "rotation": rest[1]}
        return records[key]

    def _apply_head_turn(self, records: dict, matrix: Sequence[float]) -> None:
        record = self._record(records, "Hturn_g")
        if record is None:
            return
        current = _rotation_from_flat(matrix)
        relative = _matmul(current, _transpose(self._neutral_rot)) if self._neutral_rot else current
        kotor = _matmul(_matmul(_BASIS, relative), _transpose(_BASIS))
        turn = _clamp_quat(_quat_from_matrix(kotor), self.max_turn, 1.0)
        record["rotation"] = _qmul(turn, tuple(record.get("rotation") or (0.0, 0.0, 0.0, 1.0)))

    def _apply_extras(self, records: dict, ch: Mapping[str, float]) -> None:
        # Brows: bone offsets along the head's up axis (metres).
        inner = ch.get("browInnerUp", 0.0)
        for name, side in (("f_lbrw_g", "Left"), ("f_rbrw_g", "Right")):
            record = self._record(records, name)
            if record is None:
                continue
            up = 0.006 * max(inner, ch.get("browOuterUp" + side, 0.0)) - 0.004 * ch.get("browDown" + side, 0.0)
            x, y, z = record["position"]
            record["position"] = (x, y, z + up)
        record = self._record(records, "f_mdbrw_g")
        if record is not None:
            down = (ch.get("browDownLeft", 0.0) + ch.get("browDownRight", 0.0)) * 0.5
            x, y, z = record["position"]
            record["position"] = (x, y, z + 0.005 * inner - 0.004 * down)
        # Eyelids close by turning down about the eye's left-right axis, as far
        # as the head's own blink (lid_close), not one angle for every head.
        for name, side in (("eyeLlid", "Left"), ("eyeRlid", "Right")):
            record = self._record(records, name)
            if record is None:
                continue
            blink = ch.get("eyeBlink" + side, 0.0)
            record["rotation"] = _qmul(_axis_angle((1.0, 0.0, 0.0), -self.lid_close * blink),
                                       tuple(record["rotation"]))
        # Eyes: look left/right about +Z, up/down about +X (subject's left is -X).
        for name, side, out_sign in (("eyeLA", "Left", 1.0), ("eyeRA", "Right", -1.0)):
            record = self._record(records, name)
            if record is None:
                continue
            yaw = math.radians(25.0) * out_sign * (ch.get("eyeLookOut" + side, 0.0) - ch.get("eyeLookIn" + side, 0.0))
            pitch = math.radians(20.0) * (ch.get("eyeLookUp" + side, 0.0) - ch.get("eyeLookDown" + side, 0.0))
            turn = _qmul(_axis_angle((0.0, 0.0, 1.0), yaw), _axis_angle((1.0, 0.0, 0.0), pitch))
            record["rotation"] = _qmul(turn, tuple(record["rotation"]))

    def _to_pose(self, records: Mapping[str, Mapping], time_s: float):
        pose = animation_engine.AnimPose(time=float(time_s))
        for name, record in records.items():
            pose.nodes[name] = animation_engine.NodePose(
                name=str(record.get("name") or name),
                position=tuple(record.get("position") or (0.0, 0.0, 0.0)),
                rotation=tuple(record.get("rotation") or (0.0, 0.0, 0.0, 1.0)),
                scale=float(record.get("scale", 1.0) or 1.0),
                alpha=record.get("alpha"),
                selfillum=record.get("selfillum"),
            )
        return pose

    def neutral_pose(self):
        return self._to_pose(self._neutral, 0.0)
