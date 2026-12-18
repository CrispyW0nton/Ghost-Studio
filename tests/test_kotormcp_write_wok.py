"""kotor_write_wok / kotor_wok_roundtrip: Map Studio's BWM writer exposed through kotormcp.

Gate: every written WOK has one AABB leaf per face (2F-1 nodes), perimeter loops, and reads back in PyKotor.
Retail round-trip: set GHOST_RETAIL_WOK_DIR to a folder of retail .wok files; each must come back
IDENTICAL or EQUIVALENT (vertices, faces, materials, adjacency, edges + transitions, perimeter loops).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_AUTOMATION = _REPO / "native" / "GhostRigger.Core.Automation" / "Python" / "src"
for _path in (_REPO, _AUTOMATION):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

walkmesh = pytest.importorskip("kotormcp.tools.walkmesh")


def _run(coro):
    result = asyncio.run(coro)
    return json.loads(result["text"])


def _grid_room(n: int = 4):
    """An n x n walkable grid (material 1) with a non-walk wall strip (material 7) and one room link."""
    verts, faces = [], []
    for j in range(n + 1):
        for i in range(n + 1):
            verts.append([float(i), float(j), 0.0])
    for j in range(n):
        for i in range(n):
            a, b, c, d = j * (n + 1) + i, j * (n + 1) + i + 1, (j + 1) * (n + 1) + i + 1, (j + 1) * (n + 1) + i
            faces.append({"v": [a, b, c], "material": 1})
            faces.append({"v": [a, c, d], "material": 1})
    top = len(verts)
    verts += [[0.0, 0.0, 3.0], [float(n), 0.0, 3.0]]
    faces.insert(3, {"v": [0, 1, top], "material": 7})  # non-walk face mid-list: exercises face_order
    faces[0]["transitions"] = [0, -1, -1]  # edge v1-v2 of the first face lies on the y=0 boundary
    return verts, faces


def test_write_wok_passes_engine_checks(tmp_path):
    verts, faces = _grid_room()
    out = tmp_path / "grid.wok"
    data = _run(walkmesh.handle_write_wok({"out_path": str(out), "vertices": verts, "faces": faces}))
    assert data.get("written") == str(out), data
    assert data["ok"] and all(value is True for value in data["checks"].values()), data["checks"]
    assert data["faces"] == len(faces) and data["walkable"] == len(faces) - 1
    assert data["aabb_nodes"] == 2 * len(faces) - 1
    assert data["perimeter_loops"] >= 1 and data["transitions"] == 1
    assert sorted(data["face_order"]) == list(range(len(faces))) and data["face_order"][-1] == 3


def test_written_wok_roundtrips_through_the_writer(tmp_path):
    verts, faces = _grid_room()
    out = tmp_path / "grid.wok"
    _run(walkmesh.handle_write_wok({"out_path": str(out), "vertices": verts, "faces": faces}))
    data = _run(walkmesh.handle_wok_roundtrip({"wok_path": str(out)}))
    assert data["verdict"] in ("IDENTICAL", "EQUIVALENT"), data["semantic"]


def test_write_wok_rejects_bad_vertex_index(tmp_path):
    data = _run(walkmesh.handle_write_wok({"out_path": str(tmp_path / "bad.wok"), "vertices": [[0, 0, 0]],
                                           "faces": [{"v": [0, 1, 2], "material": 1}]}))
    assert "error" in data and not (tmp_path / "bad.wok").exists()


_RETAIL = os.environ.get("GHOST_RETAIL_WOK_DIR")


@pytest.mark.skipif(not _RETAIL, reason="set GHOST_RETAIL_WOK_DIR to a folder of retail .wok files")
def test_retail_woks_roundtrip():
    files = sorted(Path(_RETAIL).glob("*.wok"))
    assert files, f"no .wok files in {_RETAIL}"
    failures = {}
    for path in files:
        data = _run(walkmesh.handle_wok_roundtrip({"wok_path": str(path)}))
        if data.get("verdict") not in ("IDENTICAL", "EQUIVALENT"):
            failures[path.name] = data.get("semantic", data)
    assert not failures, failures
