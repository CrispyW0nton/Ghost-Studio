"""Pose gate: an imported glTF clip that moves bones must pose like the glTF.

KOTOR position keys, and Ghost's AnimationEngine, are offsets added to the
node's rest position; glTF translation keys are absolute local positions.
The clip is imported, written to MDL, re-read, posed with AnimationEngine and
compared, bone by bone in world space, with the glTF evaluated at the same
times.
"""

from __future__ import annotations

import base64
import json
import math
import struct

from src.core.animation.animation_engine import AnimationEngine
from src.core.export.gltf_importer import GLTFImporter
from src.core.game.kotor_loader import load_model_from_bytes
from src.core.geometry.model_data import GameVersion
from src.core.mdl.mdl_writer import MDLBinaryWriter

TOLERANCE_M = 1e-4
TIMES = [0.0, 0.5, 1.0]
ARMATURE_SCALE = 2.0  # uniform; the importer folds parent scale into child positions
HIPS_REST = (0.0, 0.0, 0.5)
SPINE_REST = (0.0, 0.0, 0.25)


def _axis_quat(axis, degrees):
    s, c = math.sin(math.radians(degrees) / 2.0), math.cos(math.radians(degrees) / 2.0)
    return tuple(s * a for a in axis) + (c,)


HIPS_T = [(0.0, 0.0, 0.5), (0.1, 0.0, 0.6), (0.2, 0.05, 0.5)]
HIPS_R = [(0.0, 0.0, 0.0, 1.0), _axis_quat((0, 0, 1), 30.0), _axis_quat((1, 0, 0), 20.0)]
SPINE_R = [(0.0, 0.0, 0.0, 1.0), _axis_quat((0, 1, 0), 45.0), (0.0, 0.0, 0.0, 1.0)]


def _qmul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


def _qrot(q, v):
    x, y, z, w = _qmul(_qmul(q, (v[0], v[1], v[2], 0.0)), (-q[0], -q[1], -q[2], q[3]))
    return (x, y, z)


def _gltf_clip() -> bytes:
    arrays = [TIMES, [v for r in HIPS_T for v in r], [v for r in HIPS_R for v in r], [v for r in SPINE_R for v in r]]
    blob = b"".join(struct.pack(f"<{len(a)}f", *a) for a in arrays)
    views, accessors, offset = [], [], 0
    for kind, width in (("SCALAR", 1), ("VEC3", 3), ("VEC4", 4), ("VEC4", 4)):
        length = 3 * width * 4
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": length})
        accessors.append({"bufferView": len(views) - 1, "componentType": 5126, "count": 3, "type": kind})
        offset += length
    accessors[0].update({"min": [TIMES[0]], "max": [TIMES[-1]]})
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [
            {"name": "Armature", "scale": [ARMATURE_SCALE] * 3, "children": [1]},
            {"name": "Hips", "translation": list(HIPS_REST), "children": [2]},
            {"name": "Spine", "translation": list(SPINE_REST)},
        ],
        "buffers": [{"byteLength": len(blob),
                     "uri": "data:application/octet-stream;base64," + base64.b64encode(blob).decode("ascii")}],
        "bufferViews": views,
        "accessors": accessors,
        "animations": [{
            "name": "cwalk",
            "samplers": [{"input": 0, "output": i, "interpolation": "LINEAR"} for i in (1, 2, 3)],
            "channels": [
                {"sampler": 0, "target": {"node": 1, "path": "translation"}},
                {"sampler": 1, "target": {"node": 1, "path": "rotation"}},
                {"sampler": 2, "target": {"node": 2, "path": "rotation"}},
            ],
        }],
    }
    return json.dumps(gltf).encode("utf-8")


def _gltf_world(key: int) -> dict:
    """World positions of the bones in the glTF at key index ``key``."""
    s = ARMATURE_SCALE
    hips = tuple(s * v for v in HIPS_T[key])
    spine_off = _qrot(HIPS_R[key], tuple(s * v for v in SPINE_REST))
    return {"hips": hips, "spine": tuple(h + o for h, o in zip(hips, spine_off))}


def _ghost_world(model, engine, t: float) -> dict:
    engine.play("cwalk", loop=False, blend=False)
    engine.seek(t)
    pose = engine.evaluate(t)
    out = {}

    def walk(node, parent_pos, parent_rot):
        np_ = None
        if pose is not None:  # the engine keys poses by lower-case name
            np_ = pose.nodes.get(node.name.lower()) or pose.nodes.get(node.name)
        local_pos = tuple(np_.position) if np_ is not None else tuple(node.position)
        local_rot = tuple(np_.rotation) if np_ is not None else tuple(node.rotation)
        world_pos = tuple(p + o for p, o in zip(parent_pos, _qrot(parent_rot, local_pos)))
        world_rot = _qmul(parent_rot, local_rot)
        out[node.name.lower()] = world_pos
        for child in node.children:
            walk(child, world_pos, world_rot)

    walk(model.root_node, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))
    return out


def test_imported_clip_poses_bones_where_the_gltf_puts_them() -> None:
    model = GLTFImporter().import_bytes(_gltf_clip(), model_name="gltf_pose", game_version=GameVersion.K2)
    assert model is not None and model.animations, "the glTF clip did not import"
    model.animations[0].anim_root = model.animations[0].anim_root or model.root_node.name

    mdl_bytes, mdx_bytes = MDLBinaryWriter().write(model)
    reloaded = load_model_from_bytes(mdl_bytes, mdx_bytes, GameVersion.K2)
    engine = AnimationEngine(reloaded)

    errors = {}
    for key, t in enumerate(TIMES):
        want, got = _gltf_world(key), _ghost_world(reloaded, engine, t)
        for bone in ("hips", "spine"):
            errors[f"{bone}@{t}"] = math.dist(want[bone], got[bone])
    worst = max(errors, key=errors.get)
    print("POSE_ERRORS_M", json.dumps({k: round(v, 6) for k, v in errors.items()}))
    assert errors[worst] <= TOLERANCE_M, (
        f"posed bones are {errors[worst]:.4f} m from the glTF at {worst}; all: "
        + ", ".join(f"{k} {v:.4f}" for k, v in errors.items())
    )
