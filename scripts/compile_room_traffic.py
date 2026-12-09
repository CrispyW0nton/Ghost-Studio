"""Compile sampled vehicle traffic into a KOTOR room MDL/MDX/WOK that animates on its own.

Vanilla contract (docs/audits/map_studio_sky_traffic_vanilla_contract_2026-07-11.md): KOTOR traffic is
not a GIT object or a script. It is a room-local animation graph under ``animloop1``/``2``/``3``, which
the engine starts for every LYT room. This writer follows the K2 ``201TEL15`` layout:

    <room>                      static root
      <room>_wg                 AABB walkmesh copy (a tiny placeholder, out of reach)
      <room>a                   animation root dummy
        <id>_dummy              one keyed dummy per vehicle (position type 8, orientation type 20)
          <id>_ref              reference node to a standalone model (K1 m14aa_01f BrithRef pattern)

so the room carries only the flight paths; vehicle geometry stays in its own model resource. The WOK is
the same placeholder through Ghost Studio's BWM writer. Output is a structural candidate: it is read back
and passed through the vanilla-derived MDL/WOK gates, and still needs an in-game look.

Spec (JSON, ``ghoststudio.room-traffic/v1``)::

    {"room": "c954trf", "game": "K2", "animation": "animloop1", "length": 150.0, "transition": 0.25,
     "placeholder_floor": [0, -300, -400], "placeholder_surface": 4,
     "vehicles": [{"id": "r7e", "model": "kja_srspd_hover",
                   "times": [...], "positions": [[x, y, z], ...], "orientations": [[x, y, z, w], ...]}]}

Positions are room-local metres (the room sits at the LYT position, normally 0 0 0); quaternions are xyzw.
The first and last key should match so the loop is seamless.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.mcp.start_kotormcp_stdio import _python_roots

for item in reversed(_python_roots(ROOT)):
    if str(item) not in sys.path:
        sys.path.insert(0, str(item))

from src.core.geometry.model_data import Animation, GameVersion, KotorModel, ModelNode, NodeFlags
from src.core.mdl.mdl_parser import MDLBinaryParser
from src.core.mdl.mdl_writer import MDLBinaryWriter
from src.core.modules.module_format import WOKData, WOKFace
from src.core.validation.kotor_module_engine_contract import inspect_raw_mdl_structure, inspect_raw_wok_structure

SCHEMA = "ghoststudio.room-traffic/v1"
CTRL_POSITION, CTRL_ORIENTATION = 8, 20
_RESREF = re.compile(r"^[a-z0-9_]{1,16}$")
_LOOPS = ("animloop1", "animloop2", "animloop3")


def _rows(report: Any) -> list[dict[str, Any]]:
    """Gate issues as plain rows (same shape as compile_nwmax_room_candidate)."""
    rows = []
    for issue in tuple(getattr(report, "issues", ()) or ()):
        severity = getattr(getattr(issue, "severity", None), "value", getattr(issue, "severity", ""))
        rows.append({"severity": str(severity or "").lower(), "code": str(getattr(issue, "code", "") or ""),
                     "message": str(getattr(issue, "message", issue) or "")})
    return rows


def _blocking(rows: list[dict[str, Any]]) -> list[str]:
    return [f"{r['code']}: {r['message']}".strip(": ") for r in rows if r["severity"] in ("error", "blocking")]


def _unit(q: list[float]) -> list[float]:
    n = math.sqrt(sum(c * c for c in q)) or 1.0
    return [c / n for c in q]


def validate_spec(spec: dict[str, Any]) -> list[str]:
    problems = []
    room = str(spec.get("room", ""))
    if not _RESREF.match(room) or len(room) + 3 > 16:
        problems.append(f"room resref {room!r} must be 1-13 lowercase [a-z0-9_] characters (node names add 3)")
    if spec.get("animation", "animloop1") not in _LOOPS:
        problems.append("animation must be animloop1, animloop2 or animloop3 (the loops the engine starts)")
    length = float(spec.get("length", 0) or 0)
    if length <= 0:
        problems.append("length must be positive")
    ids = set()
    for v in spec.get("vehicles", []):
        vid = str(v.get("id", ""))
        if not re.match(r"^[a-z0-9_]{1,10}$", vid) or vid in ids:
            problems.append(f"vehicle id {vid!r} must be unique, 1-10 chars [a-z0-9_]")
        ids.add(vid)
        if not _RESREF.match(str(v.get("model", ""))):
            problems.append(f"{vid}: model resref {v.get('model')!r} is not a valid resref")
        t, p, q = v.get("times", []), v.get("positions", []), v.get("orientations", [])
        if not (len(t) == len(p) == len(q)) or len(t) < 2:
            problems.append(f"{vid}: times/positions/orientations must have the same length (>= 2)")
            continue
        if any(b < a for a, b in zip(t, t[1:])) or t[0] < 0 or t[-1] > length + 1e-6:
            problems.append(f"{vid}: key times must rise within 0..length")
    if not spec.get("vehicles"):
        problems.append("no vehicles")
    return problems


def build_model(spec: dict[str, Any]) -> tuple[KotorModel, WOKData]:
    room = spec["room"]
    game = str(spec.get("game", "K2")).upper()
    fx, fy, fz = (float(c) for c in spec.get("placeholder_floor", (0.0, -300.0, -400.0)))
    surface = int(spec.get("placeholder_surface", 4))       # walkable like vanilla 201TEL15 (the room WOK gate needs a floor); place it out of reach
    verts = [(fx - 0.5, fy - 0.5, fz), (fx + 0.5, fy - 0.5, fz), (fx + 0.5, fy + 0.5, fz), (fx - 0.5, fy + 0.5, fz)]
    faces = [(0, 1, 2), (0, 2, 3)]

    root = ModelNode(name=room, flags=int(NodeFlags.HEADER))
    aabb = ModelNode(name=f"{room}_wg", flags=int(NodeFlags.HEADER | NodeFlags.MESH | NodeFlags.AABB), parent=root)
    aabb.vertices = list(verts); aabb.faces = list(faces); aabb.face_mats = [0, 0]; aabb.face_surface_mats = [surface, surface]
    aabb.normals = [(0.0, 0.0, 1.0)] * 4; aabb.texture = "NULL"; aabb.render = False
    anim_root = ModelNode(name=f"{room}a", flags=int(NodeFlags.HEADER), parent=root)
    root.children = [aabb, anim_root]
    anim_nodes = []
    for v in spec["vehicles"]:
        p0 = tuple(float(c) for c in v["positions"][0]); q0 = tuple(_unit([float(c) for c in v["orientations"][0]]))
        dummy = ModelNode(name=f"{v['id']}_dummy", flags=int(NodeFlags.HEADER), position=p0, rotation=q0, parent=anim_root)
        ref = ModelNode(name=f"{v['id']}_ref", flags=int(NodeFlags.HEADER | NodeFlags.REFERENCE), parent=dummy)
        ref.reference_model = str(v["model"]); ref.reference_reattachable = False
        dummy.children = [ref]; anim_root.children.append(dummy)
        times = [float(t) for t in v["times"]]
        keyed = ModelNode(name=dummy.name, flags=int(NodeFlags.HEADER))
        keyed.controllers = [
            {"type": CTRL_POSITION, "columns": 3, "times": times, "values": [[float(c) for c in p] for p in v["positions"]], "binary_unknown0": 16},
            {"type": CTRL_ORIENTATION, "columns": 4, "times": times, "values": [_unit([float(c) for c in q]) for q in v["orientations"]], "binary_unknown0": 28},
        ]
        anim_nodes.append(keyed)
    model = KotorModel(name=room, supermodel="NULL", classification="other",
                       game_version=GameVersion.K2 if game == "K2" else GameVersion.K1, model_type=0, root_node=root)
    model.animations = [Animation(name=spec.get("animation", "animloop1"), length=float(spec["length"]),
                                  transition_time=float(spec.get("transition", 0.25)), anim_root=anim_root.name, nodes=anim_nodes)]
    wok = WOKData(name=room)
    wok.verts = list(verts); wok.faces = [WOKFace(a, b, c, surface) for a, b, c in faces]
    return model, wok


def compile_room_traffic(spec: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    problems = validate_spec(spec)
    if problems:
        raise ValueError("; ".join(problems))
    room = spec["room"]; game = str(spec.get("game", "K2")).upper()
    model, wok = build_model(spec)
    mdl, mdx = MDLBinaryWriter().write(model)
    wok_bytes = wok.to_bytes()
    report: dict[str, Any] = {"schema": SCHEMA, "room": room, "game": game, "retail_game_tested": False, "blocking_issues": []}
    mdl_fp, mdl_rep = inspect_raw_mdl_structure(room, mdl, mdx, game=game)
    wok_fp, wok_rep = inspect_raw_wok_structure(room, wok_bytes)
    report["mdl_fingerprint"] = asdict(mdl_fp); report["wok_fingerprint"] = asdict(wok_fp)
    report["mdl_validation"] = _rows(mdl_rep); report["wok_validation"] = _rows(wok_rep)
    report["blocking_issues"] += _blocking(report["mdl_validation"]) + _blocking(report["wok_validation"])
    back = MDLBinaryParser(mdl, mdx).parse()                  # semantic readback: the loop, its keys and the references survive
    if back is None:
        report["blocking_issues"].append("binary MDL could not be read back")
    else:
        anims = {a.name: a for a in back.animations}
        a = anims.get(spec.get("animation", "animloop1"))
        if a is None:
            report["blocking_issues"].append("animation missing after readback")
        else:
            report["readback_animation"] = {"name": a.name, "length": round(a.length, 3), "anim_root": a.anim_root}
        refs, keys = {}, {}
        def walk(n):
            if int(n.flags) & int(NodeFlags.REFERENCE):
                refs[n.name] = getattr(n, "reference_model", "")
            for c in n.children:
                walk(c)
        walk(back.root_node)
        def walk_anim(n):
            for c in n.controllers:
                keys.setdefault(n.name, {})[int(c.get("type", 0))] = len(c.get("times", []))
            for c in n.children:
                walk_anim(c)
        for n in (a.nodes if a else []):
            walk_anim(n)
        report["readback_references"] = refs; report["readback_keys"] = keys
        for v in spec["vehicles"]:
            want = len(v["times"])
            got = keys.get(f"{v['id']}_dummy", {})
            if got.get(CTRL_POSITION) != want or got.get(CTRL_ORIENTATION) != want:
                report["blocking_issues"].append(f"{v['id']}: keys after readback {got} != {want}")
            if refs.get(f"{v['id']}_ref", "").lower() != v["model"].lower():
                report["blocking_issues"].append(f"{v['id']}: reference model lost on readback")
    if report["blocking_issues"]:
        raise RuntimeError("room traffic candidate failed: " + "; ".join(report["blocking_issues"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    for ext, data in (("mdl", mdl), ("mdx", mdx), ("wok", wok_bytes)):
        (out_dir / f"{room}.{ext}").write_bytes(data)
        report[f"{ext}_sha256"] = sha256(data).hexdigest(); report[f"{ext}_bytes"] = len(data)
    report["vehicles"] = [{"id": v["id"], "model": v["model"], "keys": len(v["times"])} for v in spec["vehicles"]]
    (out_dir / f"{room}_traffic_receipt.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    rep = compile_room_traffic(spec, args.output)
    print(json.dumps({k: rep[k] for k in ("room", "readback_animation", "readback_references", "mdl_bytes", "wok_bytes")}, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
