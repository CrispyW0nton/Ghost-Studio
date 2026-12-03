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
from typing import Any, Dict, List

import sys
from pathlib import Path

from kotormcp.state import load_installation, resolve_game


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
                },
            },
        },
    ]


# ── Handler ───────────────────────────────────────────────────────────────────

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
        from pykotor.tools.walkmesh_render_diagram import render_bwm_validation_diagram_lines  # type: ignore[import]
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
        use_color = bool(arguments.get("use_color", False))
        lines = render_bwm_validation_diagram_lines(bwm, use_color=use_color)

        # Prepend a stats header so LLM has quick numeric context without parsing ASCII
        try:
            face_count = len(bwm.faces)
            walkable_count = len(bwm.walkable_faces())
            edge_count = len(bwm.edges())
            stats_line = (
                f"# stats: {face_count} faces, "
                f"{walkable_count} walkable, "
                f"{edge_count} perimeter edges"
            )
            lines = [stats_line] + lines
        except Exception:
            pass  # stats are best-effort; don't let them break the output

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
        return {"type": "text", "text": json.dumps(data)}
    except Exception as e:
        return _err(str(e))
