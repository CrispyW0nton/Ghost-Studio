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

import json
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
    # Inherited clips (pause1 / run / g2a1 / talk live in S_Male02 / S_Female0x) resolve through
    # SuperModelResolver. Headless callers never configured it, so only the model's own animations
    # were found. Serve supermodels from the caller's game / game_path (as ghostrigger's posed
    # render does): the requested game decides, not the model's binary layout - KJA writes K1
    # models in the K2 layout, and a K1 install refused their K1 supermodels as 'K2'.
    resolver = previous_manager = provider = None
    try:
        from kotormcp.tools import ghostrigger as _gr  # noqa: PLC0415
        from src.core.animation.animation_engine import SuperModelResolver as resolver  # noqa: PLC0415

        game_arg = "k2" if str(arguments.get("game", "k2")).lower() in ("k2", "tsl", "kotor2") else "k1"
        game_path_arg = arguments.get("game_path") or None
        provider = _gr._ANIM_PROVIDERS.setdefault(
            (game_arg, str(game_path_arg or "")),
            _gr._LocatorModelProvider(game_arg, game_path_arg, _gr._get_services()),
        )
        previous_manager = resolver._resource_manager
        if game_path_arg or previous_manager is None:
            resolver.configure(provider)
    except Exception as exc:  # noqa: BLE001 - the model's own animations still work without it
        log.warning("render_model_posed: supermodel provider not configured: %s", exc)
    try:
        return await _render_model_posed(model, arguments, anim_name, out_dir, overwrite, width, height, views, margin)
    finally:
        if resolver is not None and previous_manager is not None and previous_manager is not provider:
            resolver.configure(previous_manager)


async def _render_model_posed(model, arguments, anim_name, out_dir, overwrite, width, height, views, margin):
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
    pelvis = _find(nodes, r"^(pelvis|hips?|cog)$|pelvis|hip")
    head_w = _world(head)[0] if head is not None else (cx, hi[1] * 0.8 + cy * 0.2, lo[2] + (hi[2] - lo[2]) * 0.85)
    root_z = _world(pelvis)[0][2] if pelvis is not None else lo[2] + (hi[2] - lo[2]) * 0.5
    # impact = where hits land (HQ ruling 3 Dec 2026): the chest, i.e. the bone the neck chain hangs from
    # (spineC on the Nydak, spine on the Borhek); else a chest/spine bone; else halfway between pelvis and head.
    neck_base = _find(nodes, r"neck")
    chest = neck_base.parent if neck_base is not None and neck_base.parent is not root else None
    chest = chest or _find(nodes, r"chest|thorax|ribcage|spine", prefer_deepest=True)
    if chest is not None:
        chest_w = _world(chest)[0]
    else:
        pw = _world(pelvis)[0] if pelvis is not None else (cx, cy, root_z)
        chest_w = tuple((pw[i] + head_w[i]) / 2.0 for i in range(3))
    plan = {
        "cutscenedummy": {"parent": root, "world": (0.0, 0.0, 0.0)},
        "rootdummy": {"parent": "cutscenedummy", "world": (cx, 0.0, root_z)},
        "camerahook": {"parent": root, "world": (head_w[0], head_w[1] + 0.06, head_w[2] + 0.05)},
        "impact": {"parent": chest or root, "world": chest_w},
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


def _add_creature_nodes(model, overrides: Dict[str, Any]):
    """Add the missing creature nodes to ``model`` in place. Returns (added, already_present, {name: node})."""
    _bootstrap_paths()
    from src.core.geometry.model_data import ModelNode, NodeFlags  # noqa: PLC0415

    present = {str(n.name).lower() for n in model.all_nodes()}
    plan = _plan_nodes(model, overrides)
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
        if next_number > 0xFFFF:
            raise ValueError("no free node number left for the new nodes")
        node.number = node.index = next_number
        next_number += 1
        node.parent = parent
        parent.children.append(node)
        made[name] = node
        added.append({"name": name, "parent": str(parent.name), "world": [round(c, 4) for c in entry["world"]],
                      "local": [round(c, 4) for c in local]})
    return added, skipped, made


def _compact_skin_binds(model) -> int:
    """Turn node-indexed skin arrays (as read from a binary MDL) into palette order, keyed by bone name.

    The loader keeps bonemap / qbones / tbones indexed by node number. Inserting nodes renumbers the tree, and the
    writer then reads those arrays as palette-indexed: every skin bound to the wrong bones (dxm_c_borhek, 3 Dec 2026).
    In palette order the writer re-resolves each bone by name, so the tree may change freely. Returns skins converted.
    """
    done = 0
    n_nodes = len(model.all_nodes())
    for nd in model.all_nodes():
        if not getattr(nd, "is_skin", False):
            continue
        names = list(getattr(nd, "bone_map", None) or [])
        ids = list(getattr(nd, "bone_node_indices", None) or [])
        q, t = list(getattr(nd, "qbone_list", None) or []), list(getattr(nd, "tbone_list", None) or [])
        if not names or len(q) == len(names) or len(ids) < len(names):
            continue  # already palette-ordered (or nothing to map)
        if not (len(q) >= n_nodes or len(q) > len(names)):
            continue
        nd.qbone_list = [tuple(q[i]) if 0 <= i < len(q) else (1.0, 0.0, 0.0, 0.0) for i in ids[:len(names)]]
        nd.tbone_list = [tuple(t[i]) if 0 <= i < len(t) else (0.0, 0.0, 0.0) for i in ids[:len(names)]]
        nd.bone_map_floats = []
        nd.bone_node_indices = []
        done += 1
    return done


def _skin_bind_error(model) -> float:
    """Worst |bone_rest_world x inverse_bind - skin_world| over every skin palette bone (0 = binds agree with the tree)."""
    worst = 0.0
    for nd in model.all_nodes():
        if not getattr(nd, "is_skin", False):
            continue
        names = list(getattr(nd, "bone_map", None) or [])
        q_all, t_all = list(getattr(nd, "qbone_list", None) or []), list(getattr(nd, "tbone_list", None) or [])
        ids = list(getattr(nd, "bone_node_indices", None) or [])
        sp, sr = _world(nd)
        for slot, name in enumerate(names):
            idx = slot if len(q_all) == len(names) else (ids[slot] if slot < len(ids) else -1)
            bn = model.find_node(name)
            if bn is None or not (0 <= idx < len(q_all)) or idx >= len(t_all):
                worst = max(worst, 1.0)
                continue
            w, x, y, z = q_all[idx]
            bp, br = _world(bn)
            rr = _qmul(br, (x, y, z, w))
            tt = _qrot(br, t_all[idx])
            pp = (bp[0] + tt[0], bp[1] + tt[1], bp[2] + tt[2])
            dq = min(sum((a - b) ** 2 for a, b in zip(rr, sr)), sum((a + b) ** 2 for a, b in zip(rr, sr))) ** 0.5
            dp = sum((a - b) ** 2 for a, b in zip(pp, sp)) ** 0.5
            worst = max(worst, dq, dp)
    return worst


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
        # The model name, the root node and every animation root must match the resref the game loads.
        old = str(model.name).lower()
        if str(model.root_node.name).lower() == old:
            model.root_node.name = out_name
        for anim in model.animations or []:
            if str(getattr(anim, "anim_root", "") or "").lower() == old:
                anim.anim_root = out_name
            for an in getattr(anim, "nodes", None) or []:
                if str(getattr(an, "name", "")).lower() == old:
                    an.name = out_name
        model.name = out_name
    before_sig = _mesh_signature(model)
    before_nodes = len(model.all_nodes())
    before_anims = [str(a.name) for a in (model.animations or [])]
    bind_before = _skin_bind_error(model)

    _bootstrap_paths()
    from src.core.mdl.mdl_writer import MDLBinaryWriter  # noqa: PLC0415

    try:
        compacted = _compact_skin_binds(model)   # before the tree changes: the arrays are keyed by today's node numbers
        added, skipped, made = _add_creature_nodes(model, arguments.get("overrides") or {})
    except Exception as exc:
        return json_content({"error": str(exc)[:500]})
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
        bind_after = _skin_bind_error(back)
        if bind_after > bind_before + 1e-3:
            problems.append(f"skin binds no longer match the bones: error {bind_after:.4f} (source {bind_before:.4f})")
    except Exception as exc:
        problems.append(f"re-read failed: {type(exc).__name__}: {str(exc)[:300]}")
        placed, lo, hi, bind_after = {}, [], [], None
    return json_content({
        "status": "ok" if not problems else "check_failed",
        "source": str(src), "source_bytes": len(mdl_bytes), "supermodel": str(getattr(model, "supermodel", "") or ""),
        "output_mdl": str(out_mdl), "output_mdx": str(out_mdl.with_suffix(".mdx")),
        "added": added, "already_present": skipped, "skins_recompacted": compacted,
        "skin_bind_error": {"source": round(bind_before, 6), "written": None if bind_after is None else round(bind_after, 6)},
        "readback": {"nodes": before_nodes + len(added), "animations": len(before_anims), "placed_world": placed,
                     "bounds_min": [round(c, 4) for c in lo], "bounds_max": [round(c, 4) for c in hi]},
        "problems": problems,
        "note": "Positions are estimated from the head / neck / pelvis bones and the mesh bounds; pass overrides "
                "({name: {world: [x,y,z], parent: node}}) to place them by hand. Check the result in game.",
    })


# ── creature export from a rigged GLB ─────────────────────────────────────────

def _np_q2m(q):
    import numpy as np  # noqa: PLC0415

    x, y, z, w = (float(c) for c in q)
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    x, y, z, w = x / n, y / n, z / n, w / n
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def _np_m2q(m) -> Tuple[float, float, float, float]:
    """Rotation matrix -> xyzw quaternion (Shepperd)."""
    tr = m[0, 0] + m[1, 1] + m[2, 2]
    if tr > 0:
        s = math.sqrt(tr + 1.0) * 2
        w, x, y, z = 0.25 * s, (m[2, 1] - m[1, 2]) / s, (m[0, 2] - m[2, 0]) / s, (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        w, x, y, z = (m[2, 1] - m[1, 2]) / s, 0.25 * s, (m[0, 1] + m[1, 0]) / s, (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        w, x, y, z = (m[0, 2] - m[2, 0]) / s, (m[0, 1] + m[1, 0]) / s, 0.25 * s, (m[1, 2] + m[2, 1]) / s
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        w, x, y, z = (m[1, 0] - m[0, 1]) / s, (m[0, 2] + m[2, 0]) / s, (m[1, 2] + m[2, 1]) / s, 0.25 * s
    n = math.sqrt(x * x + y * y + z * z + w * w) or 1.0
    return (float(x / n), float(y / n), float(z / n), float(w / n))


def _np_trs(t, q, s=(1.0, 1.0, 1.0)):
    import numpy as np  # noqa: PLC0415

    m = np.eye(4)
    m[:3, :3] = _np_q2m(q) * np.asarray(s, float)[None, :]
    m[:3, 3] = t
    return m


def _gltf_rest_trs(node: Dict[str, Any]):
    import numpy as np  # noqa: PLC0415

    if "matrix" in node:
        m = np.asarray(node["matrix"], float).reshape(4, 4).T
        sc = np.linalg.norm(m[:3, :3], axis=0)
        return m[:3, 3].copy(), _np_m2q(m[:3, :3] / np.where(sc > 0, sc, 1.0)[None, :]), sc
    return (np.asarray(node.get("translation", (0.0, 0.0, 0.0)), float),
            tuple(float(c) for c in node.get("rotation", (0.0, 0.0, 0.0, 1.0))),
            np.asarray(node.get("scale", (1.0, 1.0, 1.0)), float))


def _sample(track, t: float, rotation: bool):
    """Linear (rotation: normalised lerp with sign fix) sample of a glTF track at time t."""
    import numpy as np  # noqa: PLC0415

    times, vals = track
    if len(times) == 1 or t <= times[0]:
        return vals[0]
    if t >= times[-1]:
        return vals[-1]
    i = int(np.searchsorted(times, t, side="right")) - 1
    f = (t - times[i]) / max(times[i + 1] - times[i], 1e-12)
    a, b = vals[i], vals[i + 1]
    if rotation and float(np.dot(a, b)) < 0:
        b = -b
    v = a * (1 - f) + b * f
    if rotation:
        v = v / (np.linalg.norm(v) or 1.0)
    return v


def _parse_slots(raw) -> List[Tuple[str, str, str, Optional[float], List[Tuple[str, float]]]]:
    out = []
    for item in raw or []:
        if isinstance(item, dict):
            slot, src, mode = str(item.get("slot", "")), str(item.get("source", "")), str(item.get("mode", "") or "")
            tt, ev = item.get("transition_time"), item.get("events") or []
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            slot, src, mode = str(item[0]), str(item[1]), str(item[2]) if len(item) > 2 else ""
            tt, ev = None, []
        else:
            raise ValueError("slots entries must be {slot, source, mode?} or [slot, source]")
        if "@" in src and not mode:
            src, mode = src.split("@", 1)
        mode = mode or "all"
        if mode not in ("all", "first", "last") or not re.fullmatch(r"[A-Za-z0-9_]{1,32}", slot) or not src:
            raise ValueError(f"bad slot entry {item!r}")
        tt = None if tt is None else float(tt)
        if tt is not None and not 0 <= tt <= 10:
            raise ValueError(f"bad transition_time in {slot}")
        evs = []
        for e in ev:   # [name, seconds] or {name, time}
            name, t = (e.get("name"), e.get("time")) if isinstance(e, dict) else (e[0], e[1])
            if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", str(name)) or not float(t) >= 0:
                raise ValueError(f"bad event {e!r} in {slot}")
            evs.append((str(name), float(t)))
        out.append((slot, src, mode, tt, evs))
    if not out:
        raise ValueError("slots must map at least one KOTOR animation slot to a GLB animation")
    return out


async def handle_export_creature_mdl(arguments: Dict[str, Any]) -> Dict[str, Any]:
    import struct  # noqa: PLC0415

    import numpy as np  # noqa: PLC0415

    glb = Path(str(arguments.get("glb_path", "") or ""))
    if not glb.is_absolute() or glb.suffix.lower() != ".glb" or not glb.is_file():
        return json_content({"error": "glb_path must be an absolute path to an existing .glb"})
    if glb.stat().st_size > 4 * _MAX_MODEL_BYTES:
        return json_content({"error": "GLB exceeds the size bound"})
    resref = str(arguments.get("resref", "") or "")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", resref):
        return json_content({"error": "resref must be 1-16 letters, digits or '_'"})
    out_dir = Path(str(arguments.get("output_dir", "") or ""))
    out_mdl = out_dir / f"{resref}.mdl"
    overwrite = arguments.get("overwrite", False) is True
    for p in (out_mdl, out_mdl.with_suffix(".mdx")):
        err = _write_guard(p, [glb], overwrite)
        if err:
            return json_content({"error": err})
    try:
        S = float(arguments.get("scale", 1.0))
        facing = math.radians(float(arguments.get("facing_deg", 0.0)))
        fps = float(arguments.get("fps", 30.0))
        trans = float(arguments.get("transition_time", 0.25))
        maxb = int(arguments.get("max_bones_per_part", 16))
        slots = _parse_slots(arguments.get("slots"))
    except (TypeError, ValueError) as exc:
        return json_content({"error": str(exc)[:300]})
    if not (S > 0 and fps > 0 and 1 <= maxb <= 16):
        return json_content({"error": "scale and fps must be > 0; max_bones_per_part 1-16 (KOTOR skins hold 16)"})
    centre = str(arguments.get("centre", "xy") or "none").lower()
    ground = arguments.get("ground", True) is not False
    texture = str(arguments.get("texture", "") or "")[:32]
    textures = {str(k): str(v)[:32] for k, v in (arguments.get("textures") or {}).items()} if isinstance(arguments.get("textures"), dict) else {}
    shadow = arguments.get("shadow", True) is not False
    max_faces = int(arguments.get("max_faces_per_part", 10000))
    prefix = str(arguments.get("part_prefix", "") or f"{resref[:10]}_sk")[:28]

    _bootstrap_paths()
    from src.core.export.gltf_importer import GLBReader, _decode_accessor, _resolve_buffers  # noqa: PLC0415
    from src.core.geometry.model_data import (  # noqa: PLC0415
        AnimEvent, Animation, BoneWeight, GameVersion, KotorModel, ModelNode, NodeFlags, VertexSkinData,
    )
    from src.core.mdl.mdl_writer import MDLBinaryWriter  # noqa: PLC0415

    notes: List[str] = []
    try:
        rd = GLBReader(glb.read_bytes())
        gj = rd.json_dict
        bufs = _resolve_buffers(gj, base_dir=str(glb.parent), bin_chunk=rd.bin_chunk)

        def acc(i):
            return None if i is None else _decode_accessor(gj, bufs, i)

        gn = gj.get("nodes", [])
        parent: Dict[int, int] = {}
        for i, n in enumerate(gn):
            for c in n.get("children", []) or []:
                parent[int(c)] = i
        rest = [_gltf_rest_trs(n) for n in gn]
        local = [_np_trs(*r) for r in rest]
        wcache: Dict[int, Any] = {}

        def W(i):
            if i not in wcache:
                p = parent.get(i)
                wcache[i] = (W(p) @ local[i]) if p is not None else local[i]
            return wcache[i]

        mesh_nodes = [i for i, n in enumerate(gn) if "mesh" in n and "skin" in n]
        if not mesh_nodes:
            return json_content({"error": "the GLB has no skinned mesh"})
        skin_ids = {int(gn[i]["skin"]) for i in mesh_nodes}
        if len(skin_ids) != 1:
            return json_content({"error": "every skinned mesh must use the same skin (one armature)"})
        skin = gj["skins"][skin_ids.pop()]
        joints = [int(j) for j in skin["joints"]]
        jset = set(joints)
        jname = {j: str(gn[j].get("name") or f"bone_{j}")[:32] for j in joints}
        if len(set(n.lower() for n in jname.values())) != len(joints):
            return json_content({"error": "bone names must be unique (case-insensitive)"})
        if skin.get("inverseBindMatrices") is not None:
            ibm = np.asarray(acc(skin["inverseBindMatrices"]), float).reshape(-1, 16).reshape(-1, 4, 4).transpose(0, 2, 1)
        else:
            ibm = np.array([np.linalg.inv(W(j)) for j in joints])
        B = np.array([W(j) @ ibm[k] for k, j in enumerate(joints)])
        bind_spread = float(np.abs(B - B[0]).max())

        P, NN, UV, JJ, WW, F, FM = [], [], [], [], [], [], []
        gmats = gj.get("materials", [])
        base = 0
        for mi in mesh_nodes:
            for prim in gj["meshes"][gn[mi]["mesh"]].get("primitives", []):
                if prim.get("mode", 4) != 4:
                    notes.append("skipped a non-triangle primitive")
                    continue
                a = prim["attributes"]
                pos = np.asarray(acc(a["POSITION"]), float).reshape(-1, 3)
                n = len(pos)
                nrm = np.asarray(acc(a["NORMAL"]), float).reshape(-1, 3) if "NORMAL" in a else np.tile((0.0, 0.0, 1.0), (n, 1))
                uv = np.asarray(acc(a["TEXCOORD_0"]), float).reshape(-1, 2) if "TEXCOORD_0" in a else np.zeros((n, 2))
                if "JOINTS_1" in a:
                    notes.append("GLB carries more than 4 influences per vertex; only the strongest 4 (JOINTS_0) are used")
                jj = np.asarray(acc(a["JOINTS_0"]), int).reshape(-1, 4)
                ww = np.asarray(acc(a["WEIGHTS_0"]), float).reshape(-1, 4)
                idx = (np.asarray(acc(prim["indices"]), int).reshape(-1, 3) if "indices" in prim
                       else np.arange(n).reshape(-1, 3))
                P.append(pos); NN.append(nrm); UV.append(uv); JJ.append(jj); WW.append(ww); F.append(idx + base)
                mi_ = prim.get("material")
                FM += [str(gmats[mi_].get("name", f"material_{mi_}")) if mi_ is not None and mi_ < len(gmats) else ""] * len(idx)
                base += n
        P, NN, UV = np.vstack(P), np.vstack(NN), np.vstack(UV)
        JJ, WW, F = np.vstack(JJ), np.vstack(WW), np.vstack(F)
        WW[WW < 1e-5] = 0.0
        ssum = WW.sum(1, keepdims=True)
        WW = WW / np.where(ssum > 0, ssum, 1.0)

        # bind (rest) world positions of the skin, exactly as the glTF skinning equation gives them
        Mv = np.einsum("vk,vkab->vab", WW, B[JJ])
        Pw = np.einsum("vab,vb->va", Mv, np.hstack([P, np.ones((len(P), 1))]))[:, :3]
        Nw = np.einsum("vab,vb->va", Mv[:, :3, :3], NN)
        Nw /= np.maximum(np.linalg.norm(Nw, axis=1, keepdims=True), 1e-12)

        c, s = math.cos(facing), math.sin(facing)
        Rz = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])
        Pk = S * (Pw @ Rz.T)
        Nk = Nw @ Rz.T
        lo, hi = Pk.min(0), Pk.max(0)
        D = np.zeros(3)
        if isinstance(arguments.get("offset"), (list, tuple)) and len(arguments["offset"]) == 3:
            D = np.asarray(arguments["offset"], float)
        else:
            if ground:
                D[2] = -lo[2]
            if "x" in centre:
                D[0] = -(lo[0] + hi[0]) / 2.0
            if "y" in centre:
                D[1] = -(lo[1] + hi[1]) / 2.0
        Pk = Pk + D

        def jparent(j):
            p = parent.get(j)
            while p is not None and p not in jset:
                p = parent.get(p)
            return p

        def depth(j):
            d, p = 0, jparent(j)
            while p is not None:
                d, p = d + 1, jparent(p)
            return d

        order = sorted(joints, key=lambda j: (depth(j), joints.index(j)))
        scale_dev = 0.0

        def k2w(M):
            nonlocal scale_dev
            sc = np.linalg.norm(M[:3, :3], axis=0)
            scale_dev = max(scale_dev, float(np.abs(sc - 1.0).max()))
            R = M[:3, :3] / np.where(sc > 0, sc, 1.0)[None, :]
            return S * (Rz @ M[:3, 3]) + D, Rz @ R

        def to_local(j, wmap):
            pos, R = wmap[j]
            pj = jparent(j)
            if pj is None:
                return pos, R
            pp, pR = wmap[pj]
            return pR.T @ (pos - pp), pR.T @ R

        rest_k2 = {j: k2w(W(j)) for j in joints}

        model = KotorModel(name=resref, supermodel="NULL", classification="character", game_version=GameVersion.K2)
        root = ModelNode(name=resref, flags=int(NodeFlags.HEADER))
        model.root_node = root
        bone_node: Dict[int, Any] = {}
        for j in order:
            lp, lR = to_local(j, rest_k2)
            pj = jparent(j)
            pnode = bone_node[pj] if pj is not None else root
            nd = ModelNode(name=jname[j], flags=int(NodeFlags.HEADER), position=tuple(float(v) for v in lp),
                           rotation=_np_m2q(lR), parent=pnode)
            pnode.children.append(nd)
            bone_node[j] = nd

        # skin parts of <= maxb bones (greedy, largest bone sets first, joined to the part they overlap most)
        used_v = [frozenset(int(JJ[v, k]) for k in range(4) if WW[v, k] > 0) for v in range(len(P))]
        tri_used = [used_v[a] | used_v[b] | used_v[cc] for a, b, cc in F]
        worst = max(len(u) for u in tri_used)
        if worst > maxb:
            return json_content({"error": f"a triangle touches {worst} bones; KOTOR skin parts hold {maxb}"})
        parts: List[Dict[str, Any]] = []
        for fi in sorted(range(len(F)), key=lambda f: -len(tri_used[f])):
            u = tri_used[fi]
            fits = [g for g in parts if g["mat"] == FM[fi] and len(g["faces"]) < max_faces and len(g["bones"] | u) <= maxb]
            g = max(fits, key=lambda g: len(g["bones"] & u)) if fits else None
            if g is None:
                g = {"bones": set(), "faces": [], "mat": FM[fi]}
                parts.append(g)
            g["bones"] |= u
            g["faces"].append(fi)
        part_report = []
        flags_skin = int(NodeFlags.HEADER) | int(getattr(NodeFlags, "MESH", 0x20)) | int(getattr(NodeFlags, "SKIN", 0x40))
        for pi, g in enumerate(parts):
            fids = sorted(g["faces"])
            vids = sorted({int(v) for f in fids for v in F[f]})
            rm = {v: i for i, v in enumerate(vids)}
            pal = sorted(g["bones"], key=lambda k: jname[joints[k]].lower())
            slot = {k: i for i, k in enumerate(pal)}
            nd = ModelNode(name=f"{prefix}{pi:02d}", flags=flags_skin, parent=root)
            nd.vertices = [tuple(float(c) for c in Pk[v]) for v in vids]
            nd.normals = [tuple(float(c) for c in Nk[v]) for v in vids]
            nd.uvs = [(float(UV[v, 0]), 1.0 - float(UV[v, 1])) for v in vids]  # Ghost's internal V (as its glTF importer)
            nd.faces = [tuple(rm[int(v)] for v in F[f]) for f in fids]
            nd.face_mats = [0] * len(fids)
            tex = textures.get(g["mat"], texture)
            if tex:
                nd.texture, nd.texture_names, nd.tex_count = tex, [tex], 1
            nd.render, nd.has_shadow = True, shadow
            nd.bone_map = [jname[joints[k]] for k in pal]
            nd.skin_data = [VertexSkinData(influences=[BoneWeight(bone_index=slot[int(JJ[v, k])], weight=float(WW[v, k]))
                                                       for k in range(4) if WW[v, k] > 0]) for v in vids]
            qb, tb = [], []
            for k in pal:   # inverse binds: bone_rest_world * inverse_bind == skin world (identity at the model root)
                pos, R = rest_k2[joints[k]]
                x, y, z, w = _np_m2q(R.T)
                qb.append((w, x, y, z))
                tb.append(tuple(float(v) for v in (R.T @ (-pos))))
            nd.qbone_list, nd.tbone_list = qb, tb
            if hasattr(nd, "compute_bounds"):
                nd.compute_bounds()
            root.children.append(nd)
            part_report.append({"name": nd.name, "faces": len(fids), "vertices": len(vids), "bones": len(pal), "texture": tex or ""})

        added, _, _ = _add_creature_nodes(model, arguments.get("overrides") or {}) if arguments.get("creature_nodes", True) is not False else ([], [], {})

        # animations: every frame re-keyed in K2 space, parent-relative, quaternion signs kept continuous
        ganims = {str(a.get("name", "")): a for a in gj.get("animations", [])}
        anim_report, missing = [], []
        for slot_name, src, mode, slot_tt, slot_ev in slots:
            ga = ganims.get(src)
            if ga is None:
                missing.append(src)
                continue
            ch: Dict[int, Dict[str, Any]] = {}
            tset = set()
            for chn in ga.get("channels", []):
                tgt, path = chn.get("target", {}).get("node"), chn.get("target", {}).get("path")
                if tgt is None or path not in ("translation", "rotation", "scale"):
                    continue
                smp = ga["samplers"][chn["sampler"]]
                T = np.asarray(acc(smp["input"]), float).reshape(-1)
                V = np.asarray(acc(smp["output"]), float).reshape(len(T) * (3 if smp.get("interpolation") == "CUBICSPLINE" else 1), -1)
                if smp.get("interpolation") == "CUBICSPLINE":
                    V = V.reshape(len(T), 3, -1)[:, 1, :]
                ch.setdefault(int(tgt), {})[path] = (T, V)
                tset.update(T.tolist())
            tl = sorted(tset)
            frames = [tl[0]] if mode == "first" else [tl[-1]] if mode == "last" else tl
            keys_p = {j: [] for j in joints}
            keys_q = {j: [] for j in joints}
            for t in frames:
                wt: Dict[int, Any] = {}
                for j in order:
                    cj = ch.get(j, {})
                    tr = _sample(cj["translation"], t, False) if "translation" in cj else rest[j][0]
                    q = _sample(cj["rotation"], t, True) if "rotation" in cj else rest[j][1]
                    sc = _sample(cj["scale"], t, False) if "scale" in cj else rest[j][2]
                    Lm = _np_trs(tr, q, sc)
                    p, ja = parent.get(j), jparent(j)
                    if p is None:
                        Pm = np.eye(4)
                    elif p in jset:
                        Pm = wt[p]
                    elif ja is not None:
                        Pm = wt[ja] @ np.linalg.inv(W(ja)) @ W(p)
                    else:
                        Pm = W(p)
                    wt[j] = Pm @ Lm
                kw = {j: k2w(wt[j]) for j in joints}
                for j in joints:
                    lp, lR = to_local(j, kw)
                    q = np.asarray(_np_m2q(lR))
                    if keys_q[j] and float(np.dot(keys_q[j][-1], q)) < 0:
                        q = -q
                    # KOTOR animation position keys are offsets from the node's rest position (orientation keys are
                    # absolute): KotorBlender writes them so and Ghost's AnimationEngine adds them to the rest pose.
                    rp = bone_node[j].position
                    keys_p[j].append(tuple(float(lp[i] - rp[i]) for i in range(3)))
                    keys_q[j].append(q)
            if len(frames) == 1:
                times = [0.0, 1.0 / fps]
                for j in joints:
                    keys_p[j].append(keys_p[j][0])
                    keys_q[j].append(keys_q[j][0])
                length = 1.0 / fps
            else:
                times = [float(t - frames[0]) for t in frames]
                length = max(times[-1], 1.0 / fps)
            anim = Animation(name=slot_name, length=length, transition_time=trans if slot_tt is None else slot_tt, anim_root=resref)
            bad_ev = [n for n, t in slot_ev if t > length + 1e-6]
            if bad_ev:
                return json_content({"error": f"events past the end of {slot_name}: {bad_ev}"})
            anim.events = [AnimEvent(time=t, name=n) for n, t in sorted(slot_ev, key=lambda e: e[1])]
            for j in joints:
                an = ModelNode(name=jname[j], flags=int(NodeFlags.HEADER))
                # "columns" is the on-disk key width; the writer falls back to 1 without it and keeps only x.
                an.controllers = [
                    {"type": 8, "columns": 3, "times": list(times), "values": list(keys_p[j])},
                    {"type": 20, "columns": 4, "times": list(times), "values": [tuple(float(c) for c in q) for q in keys_q[j]]},
                ]
                anim.nodes.append(an)
            model.animations.append(anim)
            anim_report.append({"slot": slot_name, "source": src + ("" if mode == "all" else "@" + mode),
                                "frames": len(frames), "length": round(length, 4), "transition_time": anim.transition_time,
                                "events": [[e.name, round(e.time, 4)] for e in anim.events]})
        if missing:
            return json_content({"error": "GLB animations not found for some slots", "missing": missing,
                                 "available": sorted(ganims)[:200]})
        if hasattr(model, "compute_bounds"):
            model.compute_bounds()

        out_dir.mkdir(parents=True, exist_ok=True)
        mdl_out, mdx_out = MDLBinaryWriter().write(model)
        out_mdl.write_bytes(mdl_out)
        out_mdl.with_suffix(".mdx").write_bytes(mdx_out)
    except Exception as exc:
        return json_content({"error": f"export failed: {type(exc).__name__}: {str(exc)[:400]}"})

    # re-read what was written
    problems: List[str] = []
    header_mdx = struct.unpack("<I", mdl_out[188:192])[0] if len(mdl_out) >= 192 else -1
    if header_mdx != len(mdx_out):
        problems.append(f"MDX size in the model header ({header_mdx}) != .mdx size ({len(mdx_out)})")
    try:
        back, _, _ = _read_model(str(out_mdl))
        names = {str(n.name).lower() for n in back.all_nodes()}
        lost = [jname[j] for j in joints if jname[j].lower() not in names]
        if lost:
            problems.append(f"bones missing after write: {lost[:10]}")
        for cn in CREATURE_NODES:
            if arguments.get("creature_nodes", True) is not False and cn not in names:
                problems.append(f"creature node {cn} missing after write")
        got = [(str(a.name), round(float(a.length), 4)) for a in back.animations or []]
        want = [(r["slot"], r["length"]) for r in anim_report]
        if [g[0] for g in got] != [w[0] for w in want] or any(abs(g[1] - w[1]) > 1e-3 for g, w in zip(got, want)):
            problems.append("animation names or lengths changed on re-read")
        sig = _mesh_signature(back)
        for pr in part_report:
            v = sig.get(pr["name"].lower())
            if v != (pr["vertices"], pr["faces"], pr["bones"]):
                problems.append(f"skin part {pr['name']}: built {pr['vertices']}/{pr['faces']}/{pr['bones']}, read {v}")
        blo, bhi = _geometry_bounds(back)
        bind_err = _skin_bind_error(back)
        if bind_err > 1e-3:
            problems.append(f"skin binds do not match the bones after write: error {bind_err:.4f}")
    except Exception as exc:
        problems.append(f"re-read failed: {type(exc).__name__}: {str(exc)[:300]}")
        blo, bhi, bind_err = [], [], None
    report = {
        "status": "ok" if not problems else "check_failed",
        "glb": str(glb), "output_mdl": str(out_mdl), "output_mdx": str(out_mdl.with_suffix(".mdx")),
        "mdl_bytes": len(mdl_out), "mdx_bytes": len(mdx_out), "header188_mdx_ok": header_mdx == len(mdx_out),
        "scale": S, "facing_deg": round(math.degrees(facing), 3), "offset": [round(float(v), 4) for v in D],
        "bones": len(joints), "triangles": int(len(F)), "vertices": int(sum(p["vertices"] for p in part_report)),
        "skin_parts": part_report, "max_bones_per_part": max(p["bones"] for p in part_report),
        "bind_shape_spread": round(bind_spread, 6), "bone_scale_deviation": round(scale_dev, 6),
        "readback_skin_bind_error": None if bind_err is None else round(bind_err, 6),
        "creature_nodes_added": added, "animations": anim_report,
        "readback_bounds_min": [round(c, 4) for c in blo], "readback_bounds_max": [round(c, 4) for c in bhi],
        "notes": notes, "problems": problems,
    }
    try:
        (out_dir / f"EXPORT_{resref}_ghost.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    except Exception:
        problems.append("could not write the export report")
    return json_content(report)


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
        {
            "name": "ghostrigger_export_creature_mdl",
            "description": "Build a KOTOR (K2) creature MDL/MDX from a rigged, skinned and animated GLB: rest skin from the "
                           "glTF skinning equation, uniform scale + facing, ground and centre offset, skin parts of <= 16 "
                           "bones and <= 4 weights, GLB animations re-keyed per frame into KOTOR slots, the creature "
                           "nodes, Ghost's binary writer, then a re-read check. Replaces the Blender + KotorBlender export.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "glb_path": {"type": "string", "description": "Absolute path to the GLB (Blender: export_yup off, sampled actions)"},
                    "resref": {"type": "string"},
                    "output_dir": {"type": "string"},
                    "slots": {"type": "array", "description": "[{slot, source, mode: all|first|last, transition_time?, events?: [[name, seconds]]}] or [slot, 'source@last']"},
                    "texture": {"type": "string"},
                    "textures": {"type": "object", "description": "{GLB material name: texture resref}; parts never mix materials"},
                    "shadow": {"type": "boolean", "description": "false = no shadow on the skin parts (big creatures)"},
                    "max_faces_per_part": {"type": "integer", "description": "Default 10000 (KOTOR meshes hold < 32767 corners)"},
                    "scale": {"type": "number"}, "facing_deg": {"type": "number"},
                    "ground": {"type": "boolean"}, "centre": {"type": "string", "description": "xy (default), x, y or none"},
                    "offset": {"type": "array", "items": {"type": "number"}, "description": "Explicit K2 offset; replaces ground/centre"},
                    "fps": {"type": "number"}, "transition_time": {"type": "number"},
                    "max_bones_per_part": {"type": "integer"}, "part_prefix": {"type": "string"},
                    "creature_nodes": {"type": "boolean"}, "overrides": {"type": "object"},
                    "overwrite": {"type": "boolean"},
                },
                "required": ["glb_path", "resref", "output_dir", "slots"],
            },
        },
    ]