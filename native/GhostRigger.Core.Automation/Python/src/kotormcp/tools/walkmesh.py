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
  kotor_jka_walk_readiness          — Kotor Academy JKA-mode walkmesh gate for a whole module (hull gaps / slivers,
                                      steep faces, seam steps, spawn / door clearance); core: src/core/validation/jka_walk_readiness.py
"""

from __future__ import annotations

import json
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
    """Return tool definitions for walkmesh validation (read-only)."""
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
