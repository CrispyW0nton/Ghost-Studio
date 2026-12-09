#!/usr/bin/env python
"""Texture-variant copies of binary KOTOR MDLs: same geometry / UVs / weights, new resref, chosen mesh leaves re-textured.

  mdl_texture_copies.py SPEC.json
  SPEC = {"src_dir": ..., "out_dir": ..., "node_prefix": "kja_cap", "texture": "kja_capblood",
          "expect_texture": "kja_dsm_burn" or a list (optional), "rename": ["kja_", "kjg_"], "collision_dirs": [...],
          "models": ["kja_3dab9d9e1l", ...]}
Per model: same-length rename (geometry name + name-table string), every mesh leaf whose node name starts with
node_prefix gets the new texture, the MDX is copied byte-identical. Readback gate per copy: same MDL size, changed bytes
only inside the name fields and the leaf texture fields, every other mesh texture unchanged, MDX sha identical, new name
absent from every collision dir. Writes <out_dir>/MANIFEST.json. Exit 1 on any FAIL.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("ghost_mdl_fixed_fields", ROOT / "src/core/resources/mdl_fixed_fields.py")
mff = importlib.util.module_from_spec(_spec); sys.modules["ghost_mdl_fixed_fields"] = mff; _spec.loader.exec_module(mff)

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def copy_one(src_dir: Path, out_dir: Path, name: str, spec: dict) -> dict:
    old_p, new_p = spec["rename"]
    if not name.startswith(old_p):
        raise ValueError(f"{name} does not start with {old_p}")
    new = new_p + name[len(old_p):]
    for d in spec.get("collision_dirs", []):
        for ext in ("mdl", "mdx"):
            if (Path(d) / f"{new}.{ext}").exists():
                raise ValueError(f"collision: {d}/{new}.{ext} exists")
    mdl, mdx = (src_dir / f"{name}.mdl").read_bytes(), (src_dir / f"{name}.mdx").read_bytes()
    buf = bytearray(mdl)
    allowed = [(o, o + mff.FIXED) for o in mff.rename_model(buf, name, new)]
    leaves = [f for f in mff.iter_mesh_texture_fields(mdl) if f["node"].lower().startswith(spec["node_prefix"])]
    if not leaves:
        raise ValueError(f"{name}: no {spec['node_prefix']}* mesh leaf")
    expect = spec.get("expect_texture") or []
    expect = [expect] if isinstance(expect, str) else expect
    for f in leaves:
        if expect and f["texture"].lower() not in [e.lower() for e in expect]:
            raise ValueError(f"{name}.{f['node']}: texture {f['texture']!r}, expected {spec['expect_texture']!r}")
        mff.set_fixed_resref(buf, f["texture_offset"], spec["texture"])
        allowed.append((f["texture_offset"], f["texture_offset"] + mff.FIXED))
    out = bytes(buf)
    (out_dir / f"{new}.mdl").write_bytes(out)
    (out_dir / f"{new}.mdx").write_bytes(mdx)
    # readback from disk
    rb, rbx = (out_dir / f"{new}.mdl").read_bytes(), (out_dir / f"{new}.mdx").read_bytes()
    bad = [r for r in mff.changed_ranges(mdl, rb) if not any(a <= r[0] and r[1] <= b for a, b in allowed)]
    src_f = {f["node_offset"]: f for f in mff.iter_mesh_texture_fields(mdl)}
    for f in mff.iter_mesh_texture_fields(rb):
        want = spec["texture"] if f["node"].lower().startswith(spec["node_prefix"]) else src_f[f["node_offset"]]["texture"]
        if f["texture"] != want or f["lightmap"] != src_f[f["node_offset"]]["lightmap"]:
            bad.append(("field", f["node"], f["texture"]))
    if mff.model_name(rb) != new or sha(rbx) != sha(mdx) or len(rb) != len(mdl) or bad:
        raise ValueError(f"{new}: readback FAIL {bad[:3]}")
    return {"resref": new, "source": name, "leaves": len(leaves), "old_texture": leaves[0]["texture"],
            "mdl_sha": sha(rb), "mdx_sha": sha(rbx), "mdl_bytes": len(rb), "mdx_bytes": len(rbx)}


def main() -> int:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    src, out = Path(spec["src_dir"]), Path(spec["out_dir"])
    out.mkdir(parents=True, exist_ok=True)
    man, fails = [], []
    for name in spec["models"]:
        try:
            man.append(copy_one(src, out, name.lower(), spec))
        except (ValueError, OSError) as e:
            fails.append(str(e)); print("FAIL", e)
    (out / "MANIFEST.json").write_text(json.dumps(man, indent=1), encoding="utf-8")
    mb = sum(m["mdl_bytes"] + m["mdx_bytes"] for m in man) / 2 ** 20
    print(f"{len(man)} copies PASS, {len(fails)} FAIL, {mb:.1f} MB -> {out}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
