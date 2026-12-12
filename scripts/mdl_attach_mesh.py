"""Attach a rigid OBJ mesh under a node of a binary KOTOR model; every source byte (animations included) is kept.

    python scripts/mdl_attach_mesh.py SRC.mdl PART.obj OUT.mdl --parent R_lower_arm --name kja_hkwl
        [--mdx SRC.mdx] [--texture p_hk47_01] [--template R_lower_arm] [--shadow] [--rename P_HK47:p_hkwl] [--game K2]
        [--dummy kja_hkwl_rocket:-0.08,0.014,-0.24 ...]

PART.obj is in the parent node's local space (one UV per corner). --rename OLD:NEW saves the copy under its own model
name (same length; header, name table and the animation roots that named OLD). --dummy adds a marker node (muzzle, hook)
under the new mesh at a point of the same local space. OUT.mdx is written next to OUT.mdl.
Exit 0 = written and read back with the node under its parent and the source's animation count.
"""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load(name, rel):
    # by path: src.core.* resolves to the first native overlay, which may not carry these modules
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("obj")
    ap.add_argument("out")
    ap.add_argument("--mdx", default="")
    ap.add_argument("--parent", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--texture")
    ap.add_argument("--template")
    ap.add_argument("--shadow", action="store_true", help="let the new mesh cast a shadow (off by default)")
    ap.add_argument("--rename", help="OLD:NEW model name, same length")
    ap.add_argument("--game", default="K2")
    ap.add_argument("--dummy", action="append", default=[], help="NAME:x,y,z marker under the new mesh")
    a = ap.parse_args()
    from src.core.mdl.mdl_writer import MDLBinaryWriter
    from src.io.mdl_auto_import import load_mdl_auto
    ma = _load("ghost_mesh_attach", "src/core/mdl/mesh_attach.py")
    ff = _load("ghost_mdl_fixed_fields", "src/core/resources/mdl_fixed_fields.py")

    src = Path(a.src)
    src_mdx = Path(a.mdx) if a.mdx else src.with_suffix(".mdx")
    mdl_bytes, mdx_bytes = src.read_bytes(), src_mdx.read_bytes()
    model = load_mdl_auto(str(src), mdx_path=str(src_mdx), game_hint=a.game)
    anims = len(model.animations)
    verts, faces, uvs = ma.read_obj(a.obj)
    node = ma.build_rigid_node(model, a.parent, a.name, verts, faces, uvs, texture=a.texture,
                               template_name=a.template, shadow=a.shadow)
    for spec in a.dummy:
        dname, xyz = spec.split(":")
        ma.build_dummy_node(model, node, dname, [float(v) for v in xyz.split(",")])
    mdl, mdx = ma.append_rigid_mesh_bytes(mdl_bytes, mdx_bytes, model, node, MDLBinaryWriter())
    renamed, parent_name = "", a.parent
    if a.rename:
        old, new = a.rename.split(":")
        buf = bytearray(mdl)
        hits = ff.rename_model(buf, old, new)
        mdl, renamed = bytes(buf), f" | renamed {old} -> {new} at {len(hits)} fields"
        if parent_name.lower() == old.lower():  # the parent was the renamed root: read back under its new name
            parent_name = new
    out = Path(a.out)
    out.write_bytes(mdl)
    out.with_suffix(".mdx").write_bytes(mdx)
    check = load_mdl_auto(str(out), mdx_path=str(out.with_suffix(".mdx")), game_hint=a.game)
    back = check.find_node(a.name)
    ok = (back is not None and len(back.vertices or []) == len(verts) and len(back.faces or []) == len(faces)
          and back.parent is not None and back.parent.name.lower() == parent_name.lower()
          and len(check.animations) == anims
          and all(check.find_node(d.split(":")[0]) is not None for d in a.dummy))
    print(f"attached {a.name} under {a.parent}: {len(verts)} verts, {len(faces)} tris, texture {node.texture}, "
          f"shadow {node.has_shadow}, {len(a.dummy)} markers{renamed} | out {check.name}: {len(mdl)} B mdl, {len(mdx)} B mdx, "
          f"{len(check.animations)} anims | read-back {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
