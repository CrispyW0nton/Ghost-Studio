"""Creature port tools: posed renders and creature-node insertion for KOTOR creature models.

Two steps the Dathomir roster had to do outside Ghost (Blender 4.2 + KotorBlender) for the
DXM114 Nydak, Dec 2026:

ghostrigger_render_model_posed
    Render an MDL file at a time inside one of its animations, from several views in one call.
    ghostrigger_render_model renders the bind pose only, so foot planting, tail hang and attack
    poses could not be reviewed in Ghost. Textures are looked up in ``texture_dirs`` first (a
    model that is not installed yet keeps its textures beside it), then in the game library.

ghostrigger_insert_creature_nodes
    Add the creature utility nodes the engine expects (cutscenedummy, rootdummy, camerahook,
    impact, talkdummy) to a model that lacks some of them, and write a new MDL/MDX with Ghost's
    own binary writer. Creatures without them showed a teal (neutral) health bar instead of red,
    lost their hit effects and broke camera framing. Existing nodes are never moved; the result is
    re-read and compared against the source (nodes, animations, mesh vertex/face counts, skin bone
    maps) before the tool reports success.

The model is always given as a file path; outputs are written to a new path, never over the source.
"""

from __future__ import annotations

import logging
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from kotormcp.utils import json_content

log = logging.getLogger(__name__)

_MAX_MODEL_BYTES = 64 * 1024 * 1024
_MAX_VIEWS = 12
_MIN_SIZE, _MAX_SIZE = 64, 4096
_TEX_EXTS = (".tga", ".tpc", ".png", ".dds")

CREATURE_NODES = ("cutscenedummy", "rootdummy", "camerahook", "impact", "talkdummy")

DEFAULT_VIEWS = [
    {"name": "front", "azimuth": 90.0, "elevation": 5.0},
    {"name": "left", "azimuth": 0.0, "elevation": 5.0},
    {"name": "back", "azimuth": 270.0, "elevation": 5.0},
    {"name": "front34", "azimuth": 45.0, "elevation": 20.0},
]


# ── shared helpers ────────────────────────────────────────────────────────────

def _bootstrap_paths() -> None:
    import sys  # noqa: PLC0415

    root = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    if root not in sys.path:
        sys.path.insert(0, root)


def _read_model(model_path: str):
    """Parse an MDL file (MDX beside it) with Ghost's loader. Returns (model, mdl_bytes, mdx_bytes)."""
    p = Path(str(model_path or ""))
    if not p.is_absolute() or p.suffix.lower() != ".mdl" or not p.is_file():
        raise ValueError("model_path must be an absolute path to an existing .mdl file")
    if p.stat().st_size > _MAX_MODEL_BYTES:
        raise ValueError("model exceeds the size bound")
    mdx = p.with_suffix(".mdx")
    mdl_bytes = p.read_bytes()
    mdx_bytes = mdx.read_bytes() if mdx.is_file() else b""
    _bootstrap_paths()
    from src.core.game.kotor_loader import load_model_from_bytes  # noqa: PLC0415

    model = load_model_from_bytes(mdl_bytes, mdx_bytes)
    if model is None:
        raise ValueError("Ghost's loader could not parse the model")
    model.mdl_path, model.mdx_path = str(p), str(mdx)
    return model, mdl_bytes, mdx_bytes


def _qmul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


def _qrot(q, v):
    x, y, z, w = q
    vx, vy, vz = v
    # v' = v + 2w(q x v) + 2 q x (q x v)
    cx, cy, cz = y * vz - z * vy, z * vx - x * vz, x * vy - y * vx
    cx2, cy2, cz2 = y * cz - z * cy, z * cx - x * cz, x * cy - y * cx
    return (vx + 2 * (w * cx + cx2), vy + 2 * (w * cy + cy2), vz + 2 * (w * cz + cz2))


def _qinv(q):
    x, y, z, w = q
    n = x * x + y * y + z * z + w * w or 1.0
    return (-x / n, -y / n, -z / n, w / n)


def _world(node) -> Tuple[Tuple[float, float, float], Tuple[float, float, float, float]]:
    """World (position, xyzw rotation) of a node in the bind pose."""
    chain = []
    n = node
    while n is not None:
        chain.append(n)
        n = getattr(n, "parent", None)
    pos, rot = (0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0)
    for nd in reversed(chain):
        lp = tuple(float(c) for c in (getattr(nd, "position", None) or (0.0, 0.0, 0.0)))
        lr = tuple(float(c) for c in (getattr(nd, "rotation", None) or (0.0, 0.0, 0.0, 1.0)))
        off = _qrot(rot, lp)
        pos = (pos[0] + off[0], pos[1] + off[1], pos[2] + off[2])
        rot = _qmul(rot, lr)
    return pos, rot


def _geometry_bounds(model) -> Tuple[List[float], List[float]]:
    lo, hi = [math.inf] * 3, [-math.inf] * 3
    for nd in model.all_nodes():
        verts = getattr(nd, "vertices", None) or []
        if not verts or not getattr(nd, "is_mesh", False):
            continue
        wp, wr = _world(nd)
        for v in verts:
            p = _qrot(wr, v)
            for i in range(3):
                c = p[i] + wp[i]
                lo[i] = min(lo[i], c)
                hi[i] = max(hi[i], c)
    if not all(math.isfinite(c) for c in lo + hi):
        raise ValueError("model has no mesh geometry to measure")
    return lo, hi


def _write_guard(out: Path, sources: Sequence[Path], overwrite: bool) -> Optional[str]:
    if not out.is_absolute():
        return "output paths must be absolute"
    for s in sources:
        if out.resolve() == s.resolve():
            return "refusing to write over the source model"
    if out.exists() and not overwrite:
        return f"refusing to overwrite existing {out.name} (pass overwrite: true)"
    return None


# ── posed render ──────────────────────────────────────────────────────────────

def _load_textures(model, texture_dirs: Sequence[str], game_path: Optional[str], game_tag: str) -> Tuple[Dict[str, Any], Dict[str, str]]:
    from src.core.graphics.tpc import _is_tpc_data, _load_tpc_bytes  # noqa: PLC0415

    names: List[str] = []
    for nd in model.all_nodes():
        if not getattr(nd, "is_mesh", False):
            continue
        cand = [getattr(nd, a, "") for a in ("texture", "lightmap", "bump_map")] + list(getattr(nd, "texture_names", []) or [])
        for t in cand:
            t = str(t or "").strip().lower()
            if t and t not in ("null", "none") and t not in names:
                names.append(t)
    local: Dict[str, Path] = {}
    for d in texture_dirs or []:
        dp = Path(str(d))
        if not dp.is_dir():
            continue
        for f in dp.iterdir():
            if f.suffix.lower() in _TEX_EXTS and f.stem.lower() not in local:
                local[f.stem.lower()] = f
    lib = None
    if game_path and os.path.isdir(game_path):
        try:
            from src.resources.game_library import GameLibrary  # noqa: PLC0415

            lib = GameLibrary()
            lib.scan(game_path)
        except Exception:
            log.debug("creature_port: game library unavailable", exc_info=True)
            lib = None
    textures: Dict[str, Any] = {}
    source: Dict[str, str] = {}
    for t in names:
        raw, where = None, ""
        if t in local:
            raw, where = local[t].read_bytes(), "texture_dirs"
        elif lib is not None:
            try:
                raw, where = lib.get_texture_data(t, game_tag), "game"
            except Exception:
                raw = None
        if not raw:
            source[t] = "missing"
            continue
        try:
            if _is_tpc_data(raw):
                img = _load_tpc_bytes(raw)
            else:
                import io  # noqa: PLC0415
                from PIL import Image  # noqa: PLC0415

                img = Image.open(io.BytesIO(raw)).convert("RGBA")
        except Exception:
            img = None
        if img is not None:
            textures[t] = img
            source[t] = where
        else:
            source[t] = "unreadable"
    return textures, source


def _stamp(pose, name: str, t: float):
    # The renderer's BAS attachment path reads these, as the GUI controller sets them.
    if pose is not None:
        try:
            setattr(pose, "_gr_animation_name", name)
            setattr(pose, "time", float(t))
        except Exception:
            pass
    return pose


async def handle_render_model_posed(arguments: Dict[str, Any]) -> Dict[str, Any]:
    try:
        model, _, _ = _read_model(arguments.get("model_path", ""))
    except Exception as exc:
        return json_content({"error": str(exc)[:500]})
    anim_name = str(arguments.get("animation", "") or "")
    out_dir = Path(str(arguments.get("output_dir", "") or ""))
    overwrite = arguments.get("overwrite", False) is True
    try:
        width = int(arguments.get("width", 1024))
        height = int(arguments.get("height", 1024))
    except (TypeError, ValueError):
        return json_content({"error": "width/height must be integers"})
    if not (_MIN_SIZE <= width <= _MAX_SIZE and _MIN_SIZE <= height <= _MAX_SIZE):
        return json_content({"error": f"width/height must be between {_MIN_SIZE} and {_MAX_SIZE}"})
    if not out_dir.is_absolute():
        return json_content({"error": "output_dir must be an absolute path"})
    views = arguments.get("views") or DEFAULT_VIEWS
    if not isinstance(views, list) or not views or len(views) > _MAX_VIEWS:
        return json_content({"error": f"views must be a list of 1-{_MAX_VIEWS} {{name, azimuth, elevation}}"})
    margin = float(arguments.get("frame_margin", 0.15) or 0.0)

    _bootstrap_paths()
    try:
        from src.core.animation.animation_engine import AnimationEngine  # noqa: PLC0415

        engine = AnimationEngine(model)
        names = {str(getattr(a, "name", "")) for a in (getattr(model, "animations", None) or [])}
        lister = getattr(engine, "list_all_animations", None)
        if callable(lister):
            for e in lister() or []:
                n = e.get("name") if isinstance(e, dict) else getattr(e, "name", None)
                if n:
                    names.add(str(n))
    except Exception as exc:
        return json_content({"error": f"animation engine failed: {type(exc).__name__}: {str(exc)[:300]}"})
    if anim_name not in names:
        return json_content({"error": "animation is not defined on the model or its supermodels",
                             "animations": sorted(n for n in names if n)[:200]})

    try:
        engine.play(anim_name, loop=False, blend=False)
        clip = getattr(engine, "current_animation", None)
        length = float(getattr(clip, "length", 0.0) or 0.0)
        if "phase" in arguments and arguments.get("time") is None:
            phase = float(arguments.get("phase"))
            if not (0.0 <= phase <= 1.0):
                return json_content({"error": "phase must be between 0 and 1"})
            t = phase * length
        else:
            t = float(arguments.get("time", 0.0) or 0.0)
        if not math.isfinite(t) or t < 0.0 or t > length + 1e-6:
            return json_content({"error": f"time must be between 0 and {length:g} s"})
        t = min(t, length)
        base = _stamp(engine.evaluate(0.0), anim_name, 0.0)
        engine.seek(t)
        pose = _stamp(engine.evaluate(t), anim_name, t)
    except Exception as exc:
        return json_content({"error": f"pose evaluation failed: {type(exc).__name__}: {str(exc)[:300]}"})

    game_tag = "K2" if str(arguments.get("game", "k2")).lower() in ("k2", "tsl", "kotor2") else "K1"
    textures, tex_source = _load_textures(model, arguments.get("texture_dirs") or [str(Path(model.mdl_path).parent)],
                                          arguments.get("game_path"), game_tag)

    from src.adapters.rendering.moderngl_legacy_bridge import GpuRenderer  # noqa: PLC0415
    from src.core.camera.arcball_camera import ArcBallCamera  # noqa: PLC0415
    from src.core.rendering.gpu_scene_helpers import _compute_model_bounds  # noqa: PLC0415

    rb = _compute_model_bounds(model)
    lo = [float(rb[f"min_{a}"]) for a in "xyz"]
    hi = [float(rb[f"max_{a}"]) for a in "xyz"]
    pad = [(hi[i] - lo[i]) * margin for i in range(3)]
    lo = tuple(lo[i] - pad[i] for i in range(3))
    hi = tuple(hi[i] + pad[i] for i in range(3))

    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(model.mdl_path).stem
    results = []
    renderer = GpuRenderer()
    try:
        for v in views:
            vname = re.sub(r"[^A-Za-z0-9_-]", "_", str(v.get("name", "view")))[:32]
            out = out_dir / f"{stem}_{anim_name}_{t:.3f}s_{vname}.png"
            err = _write_guard(out, [Path(model.mdl_path)], overwrite)
            if err:
                results.append({"view": vname, "error": err})
                continue
            cam = ArcBallCamera()
            cam.azimuth = float(v.get("azimuth", 90.0))
            cam.elevation = float(v.get("elevation", 5.0))
            cam.frame_bounds(lo, hi)
            img = renderer.render(model, cam, width, height, textures=textures,
                                  anim_pose=pose, anim_time=t, anim_base_pose=base)
            if img is None:
                results.append({"view": vname, "error": "renderer produced no image"})
                continue
            img.save(out)
            results.append({"view": vname, "output_path": str(out)})
        backend = renderer.perf.get("backend", "unknown")
    except Exception as exc:
        return json_content({"error": f"render failed: {type(exc).__name__}: {str(exc)[:300]}", "renders": results})
    finally:
        try:
            renderer.release()
        except Exception:
            pass
    return json_content({
        "status": "ok" if all("output_path" in r for r in results) else "partial",
        "model": model.mdl_path, "animation": anim_name, "time": t, "length": length,
        "renders": results, "backend": backend, "textures": tex_source,
    })


# ── creature-node insertion ───────────────────────────────────────────────────

def _find(nodes, pattern: str, prefer_deepest: bool = False):
    rx = re.compile(pattern, re.IGNORECASE)
    hits = [n for n in nodes if not getattr(n, "is_mesh", False) and rx.search(str(getattr(n, "name", "")))]
    if not hits:
        return None

    def depth(n):
        d = 0
        while getattr(n, "parent", None) is not None:
            n = n.parent
            d += 1
        return d

    return max(hits, key=depth) if prefer_deepest else min(hits, key=depth)


def _plan_nodes(model, overrides: Dict[str, Any]) -> List[Dict[str, Any]]:
    """World positions and parents for the missing creature nodes."""
    nodes = model.all_nodes()
    root = model.root_node
    lo, hi = _geometry_bounds(model)
    cx, cy = (lo[0] + hi[0]) / 2.0, (lo[1] + hi[1]) / 2.0
    head = _find(nodes, r"^head$") or _find(nodes, r"head(?!hook)")
    neck = _find(nodes, r"neck", prefer_deepest=True)
    pelvis = _find(nodes, r"^(pelvis|hips?|cog)$|pelvis|hip")
    head_w = _world(head)[0] if head is not None else (cx, hi[1] * 0.8 + cy * 0.2, lo[2] + (hi[2] - lo[2]) * 0.85)
    neck_w = _world(neck)[0] if neck is not None else head_w
    root_z = _world(pelvis)[0][2] if pelvis is not None else lo[2] + (hi[2] - lo[2]) * 0.5
    plan = {
        "cutscenedummy": {"parent": root, "world": (0.0, 0.0, 0.0)},
        "rootdummy": {"parent": "cutscenedummy", "world": (cx, 0.0, root_z)},
        "camerahook": {"parent": root, "world": (head_w[0], head_w[1] + 0.06, head_w[2] + 0.05)},
        "impact": {"parent": neck or head or root,
                   "world": tuple((neck_w[i] + head_w[i]) / 2.0 for i in range(3))},
        "talkdummy": {"parent": head or root, "world": head_w},
    }
    out = []
    for name in CREATURE_NODES:
        entry = dict(plan[name])
        ov = overrides.get(name) if isinstance(overrides, dict) else None
        if isinstance(ov, dict):
            if isinstance(ov.get("world"), (list, tuple)) and len(ov["world"]) == 3:
                entry["world"] = tuple(float(c) for c in ov["world"])
            if ov.get("parent"):
                p = model.find_node(str(ov["parent"]))
                if p is None:
                    raise ValueError(f"override parent {ov['parent']!r} not in the model")
                entry["parent"] = p
        entry["name"] = name
        out.append(entry)
    return out


def _mesh_signature(model) -> Dict[str, Tuple[int, int, int]]:
    sig = {}
    for nd in model.all_nodes():
        if getattr(nd, "is_mesh", False):
            bm = getattr(nd, "bone_map", None) or []
            sig[str(nd.name).lower()] = (len(getattr(nd, "vertices", []) or []), len(getattr(nd, "faces", []) or []), len(bm))
    return sig


async def handle_insert_creature_nodes(arguments: Dict[str, Any]) -> Dict[str, Any]:
    src = Path(str(arguments.get("model_path", "") or ""))
    try:
        model, mdl_bytes, _ = _read_model(str(src))
    except Exception as exc:
        return json_content({"error": str(exc)[:500]})
    out_dir = Path(str(arguments.get("output_dir", "") or ""))
    out_name = str(arguments.get("output_name", "") or src.stem)
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", out_name):
        return json_content({"error": "output_name must be 1-16 letters, digits or '_' (a KOTOR resref)"})
    overwrite = arguments.get("overwrite", False) is True
    out_mdl = out_dir / f"{out_name}.mdl"
    for p in (out_mdl, out_mdl.with_suffix(".mdx")):
        err = _write_guard(p, [src, src.with_suffix(".mdx")], overwrite)
        if err:
            return json_content({"error": err})

    present = {str(n.name).lower() for n in model.all_nodes()}
    if out_name.lower() != str(model.name).lower():
        # The model name and the root node name must match the resref the game loads.
        if str(model.root_node.name).lower() == str(model.name).lower():
            model.root_node.name = out_name
        model.name = out_name
    try:
        plan = _plan_nodes(model, arguments.get("overrides") or {})
    except Exception as exc:
        return json_content({"error": str(exc)[:500]})
    before_sig = _mesh_signature(model)
    before_nodes = len(model.all_nodes())
    before_anims = [str(a.name) for a in (model.animations or [])]

    _bootstrap_paths()
    from src.core.geometry.model_data import ModelNode, NodeFlags  # noqa: PLC0415
    from src.core.mdl.mdl_writer import MDLBinaryWriter  # noqa: PLC0415

    added, skipped = [], []
    made: Dict[str, Any] = {}
    # Native rigs keep sparse node-header numbers (animation tracks and supermodel links match on them).
    # New nodes take numbers above every number in use and above the declared geometry span, so they
    # can never pick up another node's animation track.
    next_number = max([int(getattr(n, "number", 0) or 0) for n in model.all_nodes()]
                      + [int(getattr(model, "geometry_node_count", 0) or 0) - 1]) + 1
    for entry in plan:
        name = entry["name"]
        if name in present:
            skipped.append(name)
            continue
        parent = entry["parent"]
        if isinstance(parent, str):
            parent = made.get(parent) or model.find_node(parent)
        if parent is None:
            parent = model.root_node
        pw, pr = _world(parent)
        d = tuple(entry["world"][i] - pw[i] for i in range(3))
        local = _qrot(_qinv(pr), d)
        node = ModelNode(name=name, flags=int(NodeFlags.HEADER), position=tuple(local), rotation=(0.0, 0.0, 0.0, 1.0))
        node.number = node.index = next_number
        next_number += 1
        if next_number > 0xFFFF:
            return json_content({"error": "no free node number left for the new nodes"})
        node.parent = parent
        parent.children.append(node)
        made[name] = node
        added.append({"name": name, "parent": str(parent.name), "world": [round(c, 4) for c in entry["world"]],
                      "local": [round(c, 4) for c in local]})
    if not added:
        return json_content({"status": "unchanged", "model": str(src), "present": list(CREATURE_NODES),
                             "note": "all creature nodes are already present; nothing written"})
    if getattr(model, "geometry_node_count", 0) == before_nodes:
        model.geometry_node_count = before_nodes + len(added)

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        mdl_out, mdx_out = MDLBinaryWriter().write(model)
        out_mdl.write_bytes(mdl_out)
        out_mdl.with_suffix(".mdx").write_bytes(mdx_out)
    except Exception as exc:
        return json_content({"error": f"write failed: {type(exc).__name__}: {str(exc)[:400]}"})

    # Re-read what was written and compare it with the source.
    problems: List[str] = []
    try:
        back, _, _ = _read_model(str(out_mdl))
        back_names = {str(n.name).lower() for n in back.all_nodes()}
        missing = [n for n in CREATURE_NODES if n not in back_names]
        if missing:
            problems.append(f"nodes missing after write: {missing}")
        back_anims = [str(a.name) for a in (back.animations or [])]
        if back_anims != before_anims:
            problems.append(f"animations changed: {len(before_anims)} -> {len(back_anims)}")
        after_sig = _mesh_signature(back)
        for k, v in before_sig.items():
            if after_sig.get(k) != v:
                problems.append(f"mesh {k}: {v} -> {after_sig.get(k)}")
        placed = {}
        for n in back.all_nodes():
            if str(n.name).lower() in made:
                placed[str(n.name).lower()] = [round(c, 4) for c in _world(n)[0]]
        lo, hi = _geometry_bounds(back)
    except Exception as exc:
        problems.append(f"re-read failed: {type(exc).__name__}: {str(exc)[:300]}")
        placed, lo, hi = {}, [], []
    return json_content({
        "status": "ok" if not problems else "check_failed",
        "source": str(src), "source_bytes": len(mdl_bytes), "supermodel": str(getattr(model, "supermodel", "") or ""),
        "output_mdl": str(out_mdl), "output_mdx": str(out_mdl.with_suffix(".mdx")),
        "added": added, "already_present": skipped,
        "readback": {"nodes": before_nodes + len(added), "animations": len(before_anims), "placed_world": placed,
                     "bounds_min": [round(c, 4) for c in lo], "bounds_max": [round(c, 4) for c in hi]},
        "problems": problems,
        "note": "Positions are estimated from the head / neck / pelvis bones and the mesh bounds; pass overrides "
                "({name: {world: [x,y,z], parent: node}}) to place them by hand. Check the result in game.",
    })


# ── registry ──────────────────────────────────────────────────────────────────

def get_tools() -> List[Dict[str, Any]]:
    view = {"type": "object", "properties": {"name": {"type": "string"}, "azimuth": {"type": "number"},
                                             "elevation": {"type": "number"}}}
    return [
        {
            "name": "ghostrigger_render_model_posed",
            "description": "Render a KOTOR MDL file at a time inside one of its animations (or its supermodel's), from "
                           "several views in one call. Textures come from texture_dirs first (default: the model's "
                           "folder), then the game. ghostrigger_render_model renders the bind pose only.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "model_path": {"type": "string", "description": "Absolute path to the .mdl (MDX beside it)"},
                    "animation": {"type": "string"},
                    "time": {"type": "number", "description": "Seconds into the animation"},
                    "phase": {"type": "number", "description": "0-1 fraction of the animation (when time is not given)"},
                    "output_dir": {"type": "string"},
                    "views": {"type": "array", "items": view},
                    "texture_dirs": {"type": "array", "items": {"type": "string"}},
                    "game": {"type": "string", "description": "k1 or k2 (default k2)"},
                    "game_path": {"type": "string"},
                    "width": {"type": "integer"}, "height": {"type": "integer"},
                    "frame_margin": {"type": "number", "description": "Extra framing around the rest bounds (default 0.15)"},
                    "overwrite": {"type": "boolean"},
                },
                "required": ["model_path", "animation", "output_dir"],
            },
        },
        {
            "name": "ghostrigger_insert_creature_nodes",
            "description": "Add the missing creature utility nodes (cutscenedummy, rootdummy, camerahook, impact, "
                           "talkdummy) to a KOTOR creature MDL and write a new MDL/MDX with Ghost's binary writer. "
                           "Existing nodes are kept; the output is re-read and compared with the source.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "model_path": {"type": "string", "description": "Absolute path to the source .mdl"},
                    "output_dir": {"type": "string"},
                    "output_name": {"type": "string", "description": "Resref of the written model (default: source name)"},
                    "overrides": {"type": "object", "description": "{node: {world: [x,y,z], parent: name}}"},
                    "overwrite": {"type": "boolean"},
                },
                "required": ["model_path", "output_dir"],
            },
        },
    ]
