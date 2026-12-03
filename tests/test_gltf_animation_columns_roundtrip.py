"""Round-trip gates for animation key widths: glTF clip -> MDL -> re-read -> same keys.

Controllers without an explicit ``columns`` width used to be written one
float wide, so position and orientation keys kept only x.
"""

from __future__ import annotations

import base64
import json
import struct

import pytest

from src.core.export.gltf_importer import GLTFImporter
from src.core.game.kotor_loader import load_model_from_bytes
from src.core.geometry.model_data import Animation, GameVersion, KotorModel, ModelNode, NodeFlags
from src.core.mdl.mdl_reader_wrapper import read_mdl_safe
from src.core.mdl.mdl_writer import MDLBinaryWriter

CTRL_POSITION, CTRL_ORIENTATION, CTRL_SCALE = 8, 20, 36

TIMES = [0.0, 0.5, 1.0]
TRANSLATIONS = [(0.1, 0.2, 0.3), (0.4, -0.5, 0.6), (-0.7, 0.8, -0.9)]
ROTATIONS = [  # unit quaternions, xyzw
    (0.0, 0.0, 0.0, 1.0),
    (0.18257419, 0.36514837, 0.54772256, 0.73029674),
    (-0.5, 0.5, -0.5, 0.5),
]
SCALES = [(1.0, 1.0, 1.0), (1.25, 1.25, 1.25), (0.5, 0.5, 0.5)]


def _gltf_clip() -> bytes:
    """One node with a translation, rotation and scale clip ("cwalk")."""
    blob = b"".join(
        struct.pack(f"<{len(values)}f", *values)
        for values in (
            TIMES,
            [v for row in TRANSLATIONS for v in row],
            [v for row in ROTATIONS for v in row],
            [v for row in SCALES for v in row],
        )
    )
    views, accessors, offset = [], [], 0
    for count, kind, width in ((3, "SCALAR", 1), (3, "VEC3", 3), (3, "VEC4", 4), (3, "VEC3", 3)):
        length = count * width * 4
        views.append({"buffer": 0, "byteOffset": offset, "byteLength": length})
        accessors.append({"bufferView": len(views) - 1, "componentType": 5126, "count": count, "type": kind})
        offset += length
    accessors[0].update({"min": [TIMES[0]], "max": [TIMES[-1]]})
    gltf = {
        "asset": {"version": "2.0"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"name": "Dummy01", "translation": list(TRANSLATIONS[0])}],
        "buffers": [{"byteLength": len(blob),
                     "uri": "data:application/octet-stream;base64," + base64.b64encode(blob).decode("ascii")}],
        "bufferViews": views,
        "accessors": accessors,
        "animations": [{
            "name": "cwalk",
            "samplers": [{"input": 0, "output": i, "interpolation": "LINEAR"} for i in (1, 2, 3)],
            "channels": [
                {"sampler": 0, "target": {"node": 0, "path": "translation"}},
                {"sampler": 1, "target": {"node": 0, "path": "rotation"}},
                {"sampler": 2, "target": {"node": 0, "path": "scale"}},
            ],
        }],
    }
    return json.dumps(gltf).encode("utf-8")


def _controller(model, animation_name: str, node_name: str, controller_type: int) -> dict:
    animation = next(anim for anim in model.animations if anim.name.lower() == animation_name.lower())

    def walk(nodes):
        for node in nodes:
            yield node
            yield from walk(getattr(node, "children", []) or [])

    node = next(node for node in walk(animation.nodes) if node.name.lower() == node_name.lower())
    return next(ctrl for ctrl in node.controllers if int(ctrl.get("type", 0)) == int(controller_type))


def _assert_rows(actual, expected, *, quaternion: bool = False) -> None:
    assert len(actual) == len(expected)
    for got, want in zip(actual, expected):
        got = [float(v) for v in got]
        assert len(got) >= len(want), f"key {got} is narrower than {want}"
        got = got[: len(want)]
        if quaternion and sum(a * b for a, b in zip(got, want)) < 0.0:
            got = [-v for v in got]
        assert got == pytest.approx(list(want), abs=1e-5)


def test_gltf_clip_keeps_every_key_value_through_mdl_write_and_reread() -> None:
    model = GLTFImporter().import_bytes(_gltf_clip(), model_name="gltf_cols", game_version=GameVersion.K2)
    assert model is not None and model.animations, "the glTF clip did not import"
    anim = model.animations[0]
    anim.anim_root = anim.anim_root or model.root_node.name

    imported = {t: _controller(model, "cwalk", "Dummy01", t) for t in (CTRL_POSITION, CTRL_ORIENTATION, CTRL_SCALE)}
    assert {t: c.get("columns") for t, c in imported.items()} == {CTRL_POSITION: 3, CTRL_ORIENTATION: 4, CTRL_SCALE: 1}

    mdl_bytes, mdx_bytes = MDLBinaryWriter().write(model)
    reloaded = load_model_from_bytes(mdl_bytes, mdx_bytes, GameVersion.K2)

    position = _controller(reloaded, "cwalk", "Dummy01", CTRL_POSITION)
    orientation = _controller(reloaded, "cwalk", "Dummy01", CTRL_ORIENTATION)
    scale = _controller(reloaded, "cwalk", "Dummy01", CTRL_SCALE)
    for ctrl in (position, orientation, scale):
        assert [float(t) for t in ctrl["times"]] == pytest.approx(TIMES, abs=1e-6)
    # Position keys are offsets from the node's rest translation (TRANSLATIONS[0]).
    _assert_rows(position["values"], [tuple(a - b for a, b in zip(row, TRANSLATIONS[0])) for row in TRANSLATIONS])
    _assert_rows(orientation["values"], ROTATIONS, quaternion=True)
    _assert_rows([row if isinstance(row, (list, tuple)) else [row] for row in scale["values"]],
                 [(s[0],) for s in SCALES])


def test_writer_takes_key_width_from_rows_when_columns_is_missing() -> None:
    root = ModelNode(name="cols_fixture", flags=int(NodeFlags.HEADER))
    dummy = ModelNode(name="Dummy01", flags=int(NodeFlags.HEADER), parent=root)
    root.children = [dummy]
    anim_root = ModelNode(name="cols_fixture", flags=int(NodeFlags.HEADER))
    anim_dummy = ModelNode(name="Dummy01", flags=int(NodeFlags.HEADER), parent=anim_root)
    anim_root.children = [anim_dummy]
    anim_dummy.controllers = [  # no "columns", no "binary_column_count"
        {"type": CTRL_POSITION, "times": list(TIMES), "values": [list(r) for r in TRANSLATIONS]},
        {"type": CTRL_ORIENTATION, "times": list(TIMES), "values": [list(r) for r in ROTATIONS]},
    ]
    model = KotorModel(
        name="cols_fixture",
        classification="effect",
        model_type=0,
        game_version=GameVersion.K1,
        root_node=root,
        animations=[Animation(name="cwalk", length=1.0, transition_time=0.25,
                              anim_root="cols_fixture", nodes=[anim_root, anim_dummy])],
    )

    mdl_bytes, mdx_bytes = MDLBinaryWriter().write(model)
    # read_mdl_safe also covers the reader accepting skip_aabb on PyKotor 2.3.1.
    for skip in (False, True):
        parsed = read_mdl_safe(mdl_bytes, source_ext=mdx_bytes, skip_aabb=skip)
        assert any(a.name.lower() == "cwalk" for a in parsed.anims)

    reloaded = load_model_from_bytes(mdl_bytes, mdx_bytes, GameVersion.K1)
    _assert_rows(_controller(reloaded, "cwalk", "Dummy01", CTRL_POSITION)["values"], TRANSLATIONS)
    _assert_rows(_controller(reloaded, "cwalk", "Dummy01", CTRL_ORIENTATION)["values"], ROTATIONS, quaternion=True)
