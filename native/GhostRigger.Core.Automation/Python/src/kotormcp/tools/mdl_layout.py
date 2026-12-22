"""Raw MDL/MDX layout check for model files a lane writes (KOTOR I and II binary MDL).

Why: on Dec 11 2026 a rewritten room model (m99ab_01a) crashed KOTOR I on the K2 engine
(C0000005 at swkotor2+0x5C979, Part::AccumulateLocalMeshBounds). Its .mdx had grown and the MDL
file header said so, but the MODEL header MDX size (model data +176) still held the old size. The
engine sizes the vertex buffer from that field, so every mesh stored past it read out of bounds.
PyKotor reads such a pair without complaint, so this checks the raw bytes:

- file header: MDL size == len(mdl) - 12, MDX size == len(mdx)
- model header MDX size (data +176) == len(mdx)
- every mesh node: faces index only vertices it has, its MDX range (data offset + stride * vertex
  count) lies inside the .mdx, and every per-vertex element offset lies inside the stride.
- every mesh node with the shadow flag on stays inside the K2 engine's fixed shadow arrays: at most
  4,096 vertices and 2,048 faces. Bigger shadow meshes overrun them unchecked (swkotor2 0xA1BCF0 and
  0xA738E8) and crash the game (Dec 2026, KJA Wookiee bodies and 788 other models). Clear the shadow flag or split the mesh.

An explicitly named .wok file is checked with Ghost core's raw BWM inspector instead (it is not an MDL).

CLI (exit 1 on any problem):  python -m kotormcp.tools.mdl_layout <file.mdl | file.wok | folder> [...]
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path
from typing import Any

K1_GEOMETRY_FUNCTION_POINTER0 = 0x413670  # K1 binary models; anything else is read as the K2 layout
NODE_HEADER = 80
MESH_FLAG, SABER_FLAG = 0x20, 0x800
SHADOW_MAX_VERTS, SHADOW_MAX_FACES = 4096, 2048  # K2 engine shadow arrays (unchecked by the engine)


def check_pair(mdl: bytes, mdx: bytes | None) -> list[str]:
    """Return the layout problems of one MDL + its MDX (empty list = OK)."""
    if len(mdl) < 12 + 196:
        return ["MDL too short"]
    mdx = mdx or b""
    out: list[str] = []
    _, mdl_size, mdx_size = struct.unpack_from("<3I", mdl, 0)
    if mdl_size != len(mdl) - 12:
        out.append(f"file header MDL size {mdl_size} != {len(mdl) - 12}")
    if mdx_size != len(mdx):
        out.append(f"file header MDX size {mdx_size} != .mdx length {len(mdx)}")
    d = mdl[12:]
    model_mdx = struct.unpack_from("<I", d, 176)[0]
    if model_mdx != len(mdx):
        out.append(f"model header MDX size {model_mdx} != .mdx length {len(mdx)} (the engine sizes the vertex buffer from this)")
    k1 = struct.unpack_from("<I", d, 0)[0] == K1_GEOMETRY_FUNCTION_POINTER0
    data_off = 324 if k1 else 332
    root = struct.unpack_from("<I", d, 40)[0]
    stack, seen = [root], set()
    while stack:
        o = stack.pop()
        if o in seen or o + NODE_HEADER > len(d):
            out.append(f"node offset {o} repeated or outside the MDL")
            continue
        seen.add(o)
        flags, number = struct.unpack_from("<HH", d, o)
        child_off, child_n = struct.unpack_from("<II", d, o + 44)
        stack += list(struct.unpack_from(f"<{child_n}I", d, child_off)) if child_n else []
        if not flags & MESH_FLAG or flags & SABER_FLAG:
            continue
        m = o + NODE_HEADER
        face_off, face_n = struct.unpack_from("<II", d, m + 8)
        stride, _bitmap = struct.unpack_from("<II", d, m + 252)
        elems = struct.unpack_from("<11i", d, m + 260)
        vcount = struct.unpack_from("<H", d, m + 304)[0]
        shadow = d[m + 311]  # vertex count u16, texture count u16, lightmap, rotate, background, SHADOW, beaming, render
        mdx_off = struct.unpack_from("<I", d, m + data_off)[0]
        name = f"node {number}"
        if shadow and (vcount > SHADOW_MAX_VERTS or face_n > SHADOW_MAX_FACES):
            out.append(f"{name}: shadow on with {vcount} vertices / {face_n} faces, over the K2 shadow arrays "
                       f"({SHADOW_MAX_VERTS} / {SHADOW_MAX_FACES}); clear the shadow flag or split the mesh")
        if face_n:
            top = max(max(struct.unpack_from("<3H", d, face_off + 32 * i + 26)) for i in range(face_n))
            if top >= vcount:
                out.append(f"{name}: face index {top} >= vertex count {vcount}")
        if vcount and stride:
            if mdx_off + stride * vcount > len(mdx):
                out.append(f"{name}: MDX range {mdx_off}..{mdx_off + stride * vcount} past .mdx length {len(mdx)}")
            if mdx_off + stride * vcount > model_mdx:
                out.append(f"{name}: MDX range ends at {mdx_off + stride * vcount}, past the model header MDX size {model_mdx}")
            bad = [e for e in elems if e != -1 and not 0 <= e < stride]
            if bad:
                out.append(f"{name}: element offsets {bad} outside stride {stride}")
    return out


def check_paths(paths: list[str]) -> dict[str, Any]:
    """Check MDL/MDX pairs and explicitly supplied WOK files with Ghost core available."""
    files: list[Path] = []
    for p in map(Path, paths):
        files += sorted(q for q in p.iterdir() if q.suffix.lower() == ".mdl") if p.is_dir() else [p]
    rows = []
    for f in files:
        if f.suffix.lower() == ".wok":
            from src.core.validation.kotor_module_engine_contract import inspect_raw_wok_structure
            _, report = inspect_raw_wok_structure(f.stem, f.read_bytes())
            problems = [f"{i.code}: {i.message}" for s in ("blocking", "error") for i in report.by_severity(s)]
            rows.append({"mdl": str(f), "kind": "wok", "mdx": None, "ok": not problems, "problems": problems,
                         "warnings": [f"{i.code}: {i.message}" for i in report.by_severity("warning")]})
            continue
        x = next((q for q in f.parent.glob(f.stem + ".*") if q.suffix.lower() == ".mdx"), None)
        problems = check_pair(f.read_bytes(), x.read_bytes() if x else None)
        if x is None:
            problems.insert(0, "no .mdx beside it: checked against an empty MDX; check with the MDX the game will load")
        rows.append({"mdl": str(f), "mdx": str(x) if x else None, "ok": not problems, "problems": problems})
    return {"checked": len(rows), "failed": sum(not r["ok"] for r in rows), "models": rows}


def get_tools() -> list[dict[str, Any]]:
    return [{
        "name": "kotor_check_mdl_mdx_layout",
        "description": "Raw layout check of written MDL/MDX files (file and model header MDX sizes, every mesh's MDX range and face indices, shadow meshes within the K2 limits of 4,096 vertices / 2,048 faces). Run it on every model a lane writes before handing it over.",
        "inputSchema": {
            "type": "object",
            "properties": {"paths": {"type": "array", "items": {"type": "string"}, "description": ".mdl files or folders; explicitly named .wok files get the raw BWM check"}},
            "required": ["paths"],
        },
    }]


def main(argv: list[str]) -> int:
    r = check_paths(argv)
    for row in r["models"]:
        if not row["ok"]:
            print(row["mdl"])
            for p in row["problems"]:
                print("   ", p)
    print(f"{r['checked']} models checked, {r['failed']} with problems")
    return 1 if r["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
