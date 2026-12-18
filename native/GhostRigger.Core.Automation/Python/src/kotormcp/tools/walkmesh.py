"""Walkmesh (BWM/WOK) tools: validation diagram for LLM context.

Ported from OldRepublicDevs/KotorMCP (Tools/KotorMCP/src/kotormcp/tools/walkmesh.py)
and adapted to GhostRigger's port-contract layer (ports.py / adapters.py).

Design note (Constantine, Transform Analysis):
  Single-input single-output transform: (game + resref) → plain-text diagram.
  No UI context embedded in the tool name or description.

Improvements over upstream (from PyKotor test_bwm.py review, v3.4.1):
  - read_bwm() receives raw bytes (its actual accepted type), not BytesIO
  - resref sanitisation strips both .wok AND .bwm suffixes
  - Stats header (face_count, walkable_count, edge_count) prepended to diagram
  - JSON-safe error serialisation for all error paths

Tools exposed:
  kotor_walkmesh_validation_diagram — text validation diagram for a BWM/WOK file
  kotor_write_wok                   — write an area WOK with Map Studio's writer (AABB, adjacency, perimeters)
  kotor_wok_roundtrip               — re-serialize a WOK through that writer and compare (IDENTICAL / EQUIVALENT)
  kotor_jka_walk_readiness          — Kotor Academy JKA-mode walkmesh gate for a whole module (hull gaps / slivers,
                                      steep faces, seam steps, spawn / door clearance); core: src/core/validation/jka_walk_readiness.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List

from kotormcp.state import load_installation, resolve_game

if TYPE_CHECKING:
    from pykotor.resource.formats.bwm import BWM


def _err(msg: str) -> Dict[str, Any]:
    """Return a canonical error result in {"type":"text","text":"<json>"} format."""
    return {"type": "text", "text": json.dumps({"error": msg})}


def get_tools() -> List[Dict[str, Any]]:
    """Return walkmesh validation and collision-route tool definitions."""
    return [
        {
            "name": "kotor_walkmesh_validation_diagram",
            "description": (
                "Get a text validation diagram for a walkmesh (BWM/WOK): perimeter, "
                "transitions, outer boundary. Use when you need to understand an area's "
                "walkable layout, door links, or boundary for modding or debugging. "
                "Read-only; returns plain text (no ANSI by default)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "game": {"type": "string", "description": "Game alias: k1 or k2"},
                    "resref": {
                        "type": "string",
                        "description": "Walkmesh resref (e.g. 203tell for 203tell.wok)",
                    },
                    "use_color": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, include ANSI color codes (terminal only); default false for plain MCP text.",
                    },
                },
                "required": ["game", "resref"],
            },
        },
        {
            "name": "kotor_jka_walk_readiness",
            "description": (
                "Check a whole module's walkmesh against the Jedi Academy player hull used by Kotor Academy's JKA mode: "
                "walkable gaps and slivers narrower than 0.89 m, walkable faces steeper than JA can walk, room-seam steps over "
                "0.5 m, and spawn / waypoint / door-approach points closer than 0.45 m to the walk edge. Use while authoring a "
                "module, before its JKA collision map is generated. Read-only; returns JSON (verdict, counts, findings)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "module_path": {"type": "string", "description": "Path to a module archive (.mod / .rim / .erf) on disk."},
                    "game": {"type": "string", "description": "Instead of module_path: game alias k1 or k2 (installed module)."},
                    "module": {"type": "string", "description": "With game: module resref (e.g. dxm_101) under Modules/."},
                    "points": {"type": "array", "items": {"type": "array"},
                               "description": "Extra clearance points [[kind, tag, x, y], ...] (triggers, boarding points)."},
                    "exceptions": {"type": "array", "items": {"type": "array"},
                                   "description": "Accepted findings [[code, x, y, reason], ...]; kept as INFO with their measurement."},
                    "strict": {"type": "boolean", "default": False, "description": "Report findings as BLOCKING instead of WARNING."},
                    "max_issues": {"type": "integer", "default": 100, "description": "Cap on findings returned."},
                    "override_dirs": {"type": "array", "items": {"type": "string"},
                                      "description": "Folders laid over the module the way the engine does (Override wins over the "
                                                     "module; a later folder wins over an earlier one). Use the game's Override and any "
                                                     "staged fix folders, so rooms / LYT / GIT that live only in Override are checked."},
                },
            },
        },
        {
            "name": "kotor_jka_collision_package",
            "description": (
                "Thin wrapper over Kotor Academy's JKA collision tools. The KJA tools and route kit are installed separately. "
                "Plan the offline route, run selected stages into a work directory, or compare artifact hashes. "
                "This tool never installs or launches a game."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["plan", "run", "compare"]},
                    "request": {
                        "type": "object",
                        "description": "For plan/run: module_path, resref, route O/I, g8_brushes, g8_bytes, work_dir, "
                                       "dispositions, kja_root and route_kit (or GHOST_KJA_ROOT and GHOST_JKA_ROUTE_KIT). "
                                       "Use inputs for route paths, pinned for existing artifacts, and package_options for metadata.",
                        "properties": {
                            "module_path": {"type": "string"}, "resref": {"type": "string"},
                            "route": {"type": "string", "enum": ["O", "I"]},
                            "g8_brushes": {"type": "integer", "minimum": 1},
                            "g8_bytes": {"type": "integer", "minimum": 1},
                            "work_dir": {"type": "string"}, "dispositions": {"type": "string"},
                            "kja_root": {"type": "string"}, "route_kit": {"type": "string"},
                            "python_executable": {"type": "string", "description": "System Python path when Ghost embeds Python."},
                            "module_sha256": {"type": "string"}, "bsp_sha256": {"type": "string"},
                            "inputs": {"type": "object", "additionalProperties": {"type": "string"}},
                            "pinned": {"type": "object", "additionalProperties": {"type": "string"}},
                            "package_options": {"type": "object"},
                        },
                        "required": ["module_path", "resref", "route", "g8_brushes", "g8_bytes",
                                     "work_dir", "dispositions"],
                    },
                    "stages": {"type": "array", "items": {"type": "string", "enum":
                               ["census", "build", "wall50", "gates", "package"]}},
                    "manifest": {"type": "string", "description": "Path to the run manifest for compare."},
                    "reference": {"type": "string", "description": "Path to a SHA-256 reference JSON for compare."},
                },
                "required": ["action"],
            },
        },
        {
            "name": "kotor_write_wok",
            "description": (
                "Write an area walkmesh (WOK, BWM V1.0) with Map Studio's index-stable writer: a full AABB tree (one leaf "
                "per face), adjacency, edges with transitions and every perimeter loop. Give vertices, faces (vertex "
                "indices, surface material, optional per-edge transition indices) and the output path. Refuses to write "
                "unless every face is in the AABB tree, perimeters exist and PyKotor reads it back. Returns counts, "
                "sha256 and face_order (output face -> input face; walkable faces are stored first)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "out_path": {"type": "string", "description": "Where to write the .wok."},
                    "vertices": {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}},
                    "faces": {"type": "array", "items": {"type": "object", "properties": {
                        "v": {"type": "array", "items": {"type": "integer"}, "minItems": 3, "maxItems": 3},
                        "material": {"type": "integer", "description": "Surface material (surfacemat.2da row)."},
                        "transitions": {"type": "array", "items": {"type": "integer"}, "minItems": 3, "maxItems": 3,
                                        "description": "Per edge (v1-v2, v2-v3, v3-v1): room-link index, or -1."}},
                        "required": ["v", "material"]}},
                    "position": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                    "name": {"type": "string"},
                    "write_failing": {"type": "boolean", "default": False, "description": "Write even if a check fails (diagnostics only)."},
                },
                "required": ["out_path", "vertices", "faces"],
            },
        },
        {
            "name": "kotor_wok_roundtrip",
            "description": (
                "Round-trip gate for the WOK writer: read a WOK (file path, or game + resref from the installation), "
                "re-serialize it through Map Studio's writer (never the raw passthrough) and compare. Verdict IDENTICAL "
                "(bytes equal), EQUIVALENT (vertices, faces, materials, adjacency, edges and transitions, perimeter loops "
                "and AABB coverage equal) or DIFFERENT, with stats for both. Read-only unless out_path is given."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "wok_path": {"type": "string"},
                    "game": {"type": "string", "description": "k1 or k2 (with resref, instead of wok_path)."},
                    "resref": {"type": "string"},
                    "out_path": {"type": "string", "description": "Optional: save the rewritten bytes here."},
                },
            },
        },
    ]


# ── Handler ───────────────────────────────────────────────────────────────────

def _diagram_lines(bwm: BWM, *, use_color: bool) -> list[str]:
    edges = bwm.edges()
    lines = [
        f"# stats: {len(bwm.faces)} faces, {len(bwm.walkable_faces())} walkable, "
        f"{len(edges)} perimeter edges",
    ]
    if not edges:
        return lines + ["No walkable perimeter."]

    segments = []
    for edge in edges:
        vertices = (edge.face.v1, edge.face.v2, edge.face.v3)
        start, end = vertices[edge.index], vertices[(edge.index + 1) % 3]
        segments.append((start, end, edge.transition))

    xs = [vertex.x for start, end, _ in segments for vertex in (start, end)]
    ys = [vertex.y for start, end, _ in segments for vertex in (start, end)]
    left, right, bottom, top = min(xs), max(xs), min(ys), max(ys)
    # Monospace character cells are roughly twice as tall as they are wide.
    scale = max((right - left) / 76, (top - bottom) / 64) or 1.0
    width = round((right - left) / scale) + 1
    height = round((top - bottom) / (2 * scale)) + 1
    grid = [[" "] * width for _ in range(height)]
    transitions = []
    transition_cells = []
    for start, end, transition in segments:
        x0, y0 = round((start.x - left) / scale), round((top - start.y) / (2 * scale))
        x1, y1 = round((end.x - left) / scale), round((top - end.y) / (2 * scale))
        steps = max(abs(x1 - x0), abs(y1 - y0), 1)
        for step in range(steps + 1):
            col = round(x0 + (x1 - x0) * step / steps)
            row = round(y0 + (y1 - y0) * step / steps)
            grid[row][col] = "#"
        if transition >= 0:
            transition_cells.append((round((x0 + x1) / 2), round((y0 + y1) / 2)))
            transitions.append(
                f"Transition {transition} at ({(start.x + end.x) / 2:.2f}, {(start.y + end.y) / 2:.2f})"
            )

    for col, row in transition_cells:
        grid[row][col] = "T"
    lines.append(f"# Top-down XY, +Y up. X [{left:.2f}, {right:.2f}], Y [{bottom:.2f}, {top:.2f}].")
    lines.append("# Legend: # walkable perimeter, T transition")
    for row in grid:
        line = "".join(row).rstrip()
        if use_color:
            line = line.replace("#", "\x1b[36m#\x1b[0m").replace("T", "\x1b[93mT\x1b[0m")
        lines.append(line)
    return lines + (transitions or ["No perimeter transitions."])


async def handle_walkmesh_validation_diagram(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Load BWM from installation and return validation diagram lines as plain text."""
    game_str = arguments.get("game")
    resref = arguments.get("resref")
    if not game_str or not resref:
        return _err("game and resref are required")

    game = resolve_game(game_str)
    if game is None:
        return _err("Unknown game alias. Use k1 or k2.")

    try:
        from pykotor.resource.formats.bwm import read_bwm  # type: ignore[import]
    except ImportError as e:
        return _err(f"pykotor not available: {e}")

    try:
        installation = load_installation(game)
        # Strip both .wok and .bwm suffixes (PyKotor supports both extensions)
        resref_clean = resref.strip().lower().removesuffix(".wok").removesuffix(".bwm")
        entry = installation.get_resource(resref_clean, "WOK")
        if entry is None:
            # Fallback to BWM (interior / door walkmesh)
            entry = installation.get_resource(resref_clean, "BWM")
        if entry is None:
            return _err(f"Walkmesh {resref_clean}.wok/.bwm not found.")

        # Pass raw bytes directly — read_bwm(source) accepts bytes/bytearray/str/Path
        bwm = read_bwm(entry.data)
        lines = _diagram_lines(bwm, use_color=bool(arguments.get("use_color", False)))
        return {"type": "text", "text": "\n".join(lines)}
    except Exception as e:
        return _err(str(e))


# ── JKA walk readiness ───────────────────────────────────────────────────────

def _jka_walk_core():
    try:
        from src.core.validation.jka_walk_readiness import JkaWalkReadinessRequest, validate_jka_walk_readiness
    except ImportError:
        here = Path(__file__).resolve()
        for parent in here.parents:
            if (parent / "src" / "core" / "validation" / "jka_walk_readiness.py").exists():
                if str(parent) not in sys.path:
                    sys.path.insert(0, str(parent))
                break
        from src.core.validation.jka_walk_readiness import JkaWalkReadinessRequest, validate_jka_walk_readiness
    return JkaWalkReadinessRequest, validate_jka_walk_readiness


async def handle_jka_walk_readiness(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Run the JKA walk gate on a module archive and return its JSON report."""
    module_path = arguments.get("module_path")
    try:
        if not module_path:
            game = resolve_game(arguments.get("game") or "")
            module = str(arguments.get("module") or "").strip().lower()
            if game is None or not module:
                return _err("give module_path, or game (k1/k2) and module")
            root = Path(str(load_installation(game).path()))
            for name in (f"{module}.mod", f"{module}.rim"):
                if (root / "Modules" / name).exists():
                    module_path = str(root / "Modules" / name)
                    break
            else:
                return _err(f"Modules/{module}.mod or .rim not found")
        from pykotor.extract.capsule import Capsule  # type: ignore[import]

        resources = {}
        for res in Capsule(module_path):
            resources[(str(res.resname()).lower(), res.restype().extension.lower())] = res.data()
        resref = Path(module_path).stem.lower()
        overlay: Dict[tuple, Path] = {}
        for folder in arguments.get("override_dirs") or ():
            for f in Path(str(folder)).iterdir():
                if f.is_file() and "." in f.name:
                    overlay[tuple(f.name.lower().rsplit(".", 1))] = f
        if overlay:
            ares = [key[0] for key in resources if key[1] == "are"]
            area = resref if (resref, "are") in resources or len(ares) != 1 else ares[0]
            for key in list(resources) + [(area, "lyt"), (area, "vis"), (area, "git")]:
                if key in overlay:
                    resources[key] = overlay[key].read_bytes()
            lyt = resources.get((area, "lyt"), b"").decode("latin1").splitlines()
            start = next((i for i, line in enumerate(lyt) if line.strip().lower().startswith("roomcount")), None)
            for line in lyt[start + 1:] if start is not None else ():
                parts = line.split()
                if not parts or parts[0].lower() in ("trackcount", "obstaclecount", "doorhookcount", "donelayout"):
                    break
                if len(parts) >= 4 and (parts[0].lower(), "wok") in overlay:
                    resources[(parts[0].lower(), "wok")] = overlay[(parts[0].lower(), "wok")].read_bytes()
            resref = area
        lyts = [key[0] for key in resources if key[1] == "lyt"]
        if (resref, "lyt") not in resources and len(lyts) == 1:
            resref = lyts[0]
        Request, validate = _jka_walk_core()
        report = validate(Request(
            resref, resources,
            tuple(tuple(p) for p in arguments.get("points") or ()),
            tuple(tuple(e) for e in arguments.get("exceptions") or ()),
            bool(arguments.get("strict", False)),
        ))
        data = report.to_dict()
        cap = int(arguments.get("max_issues", 100) or 100)
        data["issue_count"] = len(data["issues"])
        data["issues"] = data["issues"][:cap]
        data["module_path"] = str(module_path)
        data["override_files_used"] = sorted(".".join(k) for k in overlay if k in resources and resources[k] == overlay[k].read_bytes()) if overlay else []
        return {"type": "text", "text": json.dumps(data)}
    except Exception as e:
        return _err(str(e))


async def handle_jka_collision_package(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch the offline collision route in a worker thread."""
    try:
        try:
            from src.core.validation import jka_collision_package as collision
        except ImportError:
            for parent in Path(__file__).resolve().parents:
                if (parent / "src/core/validation/jka_collision_package.py").is_file():
                    if str(parent) not in sys.path:
                        sys.path.insert(0, str(parent))
                    break
            from src.core.validation import jka_collision_package as collision

        action = arguments["action"]
        if action == "plan":
            result = collision.plan(arguments["request"])
        elif action == "run":
            result = await asyncio.to_thread(collision.run, arguments["request"], arguments.get("stages"))
        elif action == "compare":
            manifest, reference = (json.loads(Path(arguments[key]).read_text(encoding="utf-8-sig"))
                                   for key in ("manifest", "reference"))
            result = collision.compare(manifest, reference)
        else:
            return _err("Expected plan, run or compare")
        return {"type": "text", "text": json.dumps(result)}
    except (ImportError, KeyError, OSError, TypeError, ValueError) as error:
        return _err(str(error))


# ── WOK writer: Map Studio's index-stable BWM writer as tools ────────────────
# PyKotor's bytes_bwm is NOT used: it writes AABB split planes as an axis index,
# can drop faces from the tree and can emit zero perimeter loops (unwalkable rooms).

_AABB_NODE = 44  # 6 floats bbox, face index, unknown, plane, left, right


def _wok_core():
    """Return Ghost's module_format (Map Studio's WOKData / BWM writer)."""
    try:
        from src.core.modules import module_format
    except ImportError:
        for parent in Path(__file__).resolve().parents:
            if (parent / "src" / "core" / "modules" / "__init__.py").is_file():
                if str(parent) not in sys.path:
                    sys.path.insert(0, str(parent))
                break
        from src.core.modules import module_format
    return module_format


def _bwm_tables(data: bytes) -> Dict[str, Any]:
    """Decode the BWM tables the engine reads (header at byte 72)."""
    if len(data) < 136 or data[:8] != b"BWM V1.0":
        raise ValueError("not a BWM V1.0 walkmesh")
    (vc, vo, fc, fo, mo, _no, _po, ac, ao, _unk, wc, ado, ec, eo, pc, pof) = struct.unpack_from("<16I", data, 72)
    leaves = [struct.unpack_from("<i", data, ao + _AABB_NODE * i + 24)[0] for i in range(ac)]
    perims = list(struct.unpack_from(f"<{pc}I", data, pof)) if pc else []
    edges = [struct.unpack_from("<2i", data, eo + 8 * i) for i in range(ec)]
    loops, start = [], 0
    for end in perims:
        loops.append(frozenset(edge for edge, _ in edges[start:end]))
        start = end
    return {
        "type": struct.unpack_from("<I", data, 8)[0],
        "verts": [struct.unpack_from("<3f", data, vo + 12 * i) for i in range(vc)],
        "faces": [struct.unpack_from("<3I", data, fo + 12 * i) for i in range(fc)],
        "materials": list(struct.unpack_from(f"<{fc}I", data, mo)) if fc else [],
        "walkable": wc,
        "adjacency": [struct.unpack_from("<3i", data, ado + 12 * i) for i in range(wc)],
        "edges": edges,
        "loops": loops,
        "aabb_nodes": ac,
        "aabb_leaves": [index for index in leaves if index >= 0],
    }


def _bwm_stats(data: bytes) -> Dict[str, Any]:
    """Counts plus the engine checks: every face in the AABB tree, perimeters present."""
    t = _bwm_tables(data)
    faces = len(t["faces"])
    stats = {
        "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "bwm_type": t["type"],
        "vertices": len(t["verts"]), "faces": faces, "walkable": t["walkable"],
        "aabb_nodes": t["aabb_nodes"], "edges": len(t["edges"]), "perimeter_loops": len(t["loops"]),
        "transitions": sum(1 for _, trans in t["edges"] if trans >= 0),
    }
    stats["checks"] = {
        "aabb_every_face_once": sorted(t["aabb_leaves"]) == list(range(faces)),
        "aabb_full_tree": t["aabb_nodes"] == max(0, 2 * faces - 1),
        "perimeters_present": t["walkable"] == 0 or len(t["loops"]) > 0,
    }
    try:
        from pykotor.resource.formats.bwm import read_bwm  # type: ignore[import]
        read_bwm(data)
        stats["checks"]["pykotor_reads"] = True
    except Exception as error:  # independent reader; report, don't mask
        stats["checks"]["pykotor_reads"] = f"failed: {error}"
    stats["ok"] = all(value is True for value in stats["checks"].values())
    return stats


def _bwm_semantic_diff(a: bytes, b: bytes) -> Dict[str, bool]:
    ta, tb = _bwm_tables(a), _bwm_tables(b)
    return {
        "vertices": ta["verts"] == tb["verts"],
        "faces_in_order": ta["faces"] == tb["faces"],
        "materials": ta["materials"] == tb["materials"],
        "walkable_count": ta["walkable"] == tb["walkable"],
        "adjacency": ta["adjacency"] == tb["adjacency"],
        "edges_and_transitions": sorted(ta["edges"]) == sorted(tb["edges"]),
        "perimeter_loops": sorted(map(sorted, ta["loops"])) == sorted(map(sorted, tb["loops"])),
        "aabb_every_face_once": sorted(tb["aabb_leaves"]) == list(range(len(tb["faces"]))),
    }


def _write_wok_bytes(arguments: Dict[str, Any]) -> tuple[bytes, list[int]]:
    mf = _wok_core()
    vertices = [tuple(float(value) for value in vertex) for vertex in arguments["vertices"]]
    faces = []
    for row in arguments["faces"]:
        v1, v2, v3 = (int(index) for index in row["v"])
        trans = [int(value) for value in row.get("transitions", (-1, -1, -1))]
        faces.append(mf.WOKFace(v1, v2, v3, int(row["material"]), trans1=trans[0], trans2=trans[1], trans3=trans[2]))
    wok = mf.WOKData(name=str(arguments.get("name", "")), verts=vertices, faces=faces)
    if arguments.get("position") is not None:
        wok.position = tuple(float(value) for value in arguments["position"])
    # The writer stores walkable faces first, each group in input order; report that map.
    order = [i for i, face in enumerate(faces) if int(face.surface) in mf.WALKABLE_IDS]
    order += [i for i, face in enumerate(faces) if int(face.surface) not in mf.WALKABLE_IDS]
    return mf._serialize_wok_data(wok, source_raw=None), order


async def handle_write_wok(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Write an area WOK from vertices, faces, materials and edge transitions."""
    try:
        data, order = await asyncio.to_thread(_write_wok_bytes, arguments)
        stats = _bwm_stats(data)
        if not stats["ok"] and not arguments.get("write_failing", False):
            return {"type": "text", "text": json.dumps({"written": False, **stats})}
        out = Path(arguments["out_path"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        return {"type": "text", "text": json.dumps({"written": str(out), **stats, "face_order": order})}
    except (KeyError, IndexError, TypeError, ValueError, OSError, ImportError) as error:
        return _err(str(error))


async def handle_wok_roundtrip(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Re-serialize a WOK through the writer (never the raw passthrough) and compare."""
    try:
        if arguments.get("wok_path"):
            source = Path(arguments["wok_path"]).read_bytes()
        else:
            game = resolve_game(str(arguments.get("game", "")))
            if game is None:
                return _err("Give wok_path, or game (k1/k2) and resref.")
            resref = str(arguments["resref"]).strip().lower().removesuffix(".wok")
            entry = load_installation(game).get_resource(resref, "WOK")
            if entry is None:
                return _err(f"Walkmesh {resref}.wok not found.")
            source = bytes(entry.data)
        mf = _wok_core()
        wok = mf.WOKData.from_bytes(source)
        rewritten = await asyncio.to_thread(mf._serialize_wok_data, wok, source_raw=None)
        semantic = _bwm_semantic_diff(source, rewritten)
        identical = source == rewritten
        verdict = "IDENTICAL" if identical else ("EQUIVALENT" if all(semantic.values()) else "DIFFERENT")
        if arguments.get("out_path"):
            Path(arguments["out_path"]).write_bytes(rewritten)
        return {"type": "text", "text": json.dumps({
            "verdict": verdict, "byte_identical": identical, "semantic": semantic,
            "source": _bwm_stats(source), "rewritten": _bwm_stats(rewritten)})}
    except (KeyError, TypeError, ValueError, OSError, ImportError, struct.error) as error:
        return _err(str(error))
