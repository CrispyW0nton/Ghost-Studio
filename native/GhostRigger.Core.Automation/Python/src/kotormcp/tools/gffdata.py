"""
Deep read tools: kotor_read_gff, kotor_read_2da, kotor_read_tlk.

Ported from the upstream KotorMCP project and adapted to use the
GhostRigger InstallationPort contract (Contract Coupling).

These tools provide full structured access to KotOR's binary formats,
complementing the lighter-weight summarization already in discovery.py.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from kotormcp.schemas import Read2daInput, ReadGffInput, ReadTlkInput
from kotormcp.state import load_installation, resolve_game
from kotormcp.utils import json_content


def get_tools() -> List[Dict[str, Any]]:
    return [
        {
            "name": "kotor_read_gff",
            "description": (
                "Read a GFF-format resource (UTC, UTP, DLG, ARE, etc.) and return "
                "its full field tree as JSON.  Supports field path filtering and "
                "depth / field-count limits to manage response size."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "game": {"type": "string"},
                    "resref": {"type": "string"},
                    "restype": {
                        "type": "string",
                        "description": "File extension, e.g. utc, utp, dlg, are, git, jrl",
                    },
                    "field_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of dot-separated field paths to extract",
                    },
                    "max_depth": {
                        "type": "integer",
                        "default": 4,
                        "description": "Maximum recursion depth (default 4)",
                    },
                    "max_fields": {
                        "type": "integer",
                        "default": 200,
                        "description": "Maximum fields returned per struct (default 200)",
                    },
                },
                "required": ["game", "resref", "restype"],
            },
        },
        {
            "name": "kotor_read_2da",
            "description": (
                "Read rows and columns from a 2DA table.  "
                "Supports row slicing and column selection."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "game": {"type": "string"},
                    "resref": {
                        "type": "string",
                        "description": "2DA table name, e.g. appearance, baseitems",
                    },
                    "row_start": {"type": "integer", "default": 0},
                    "row_end": {"type": "integer", "description": "Exclusive end row (default: 500)"},
                    "columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Column names to include (default: all)",
                    },
                },
                "required": ["game", "resref"],
            },
        },
        {
            "name": "kotor_read_tlk",
            "description": (
                "Read entries from dialog.tlk by strref range or text search. "
                "Supports batch resolution of multiple strrefs."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "game": {"type": "string"},
                    "strref_start": {
                        "type": "integer",
                        "description": "First strref (inclusive)",
                    },
                    "strref_end": {
                        "type": "integer",
                        "description": "Last strref (inclusive)",
                    },
                    "text_search": {
                        "type": "string",
                        "description": "Substring to search for in TLK entries",
                    },
                    "limit": {
                        "type": "integer",
                        "default": 100,
                        "description": "Maximum entries to return",
                    },
                },
                "required": ["game"],
            },
        },
        {
            "name": "kotor_validate_gff",
            "description": (
                "Integrity gate for a GFF resource (DLG, UTC, UTI, GIT, ...): raw GFF V3.2 structure (every index, "
                "offset and length in range), DLG start / reply / entry links, and non-English inline text (cp1251 "
                "Cyrillic runs). Use before shipping a mod or Override dialogue: catches files the engine refuses to "
                "load and leftover translated lines. Does not depend on PyKotor's parser. Read-only; returns JSON."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "A GFF file on disk."},
                    "archive": {"type": "string", "description": "Instead of path: a .erf / .mod / .rim / .sav on disk."},
                    "game": {"type": "string", "description": "Instead of path: game alias k1 or k2 (installed resource). "
                                                              "With path / archive: resolves DLG scripts."},
                    "resref": {"type": "string", "description": "With archive or game: resource name."},
                    "restype": {"type": "string", "default": "dlg", "description": "With archive or game: extension."},
                    "check_text": {"type": "boolean", "default": True, "description": "Run the non-English text check."},
                    "max_issues": {"type": "integer", "default": 50, "description": "Cap on each issue list."},
                },
            },
        },
    ]


# ── GFF integrity gate ───────────────────────────────────────────────────────

def _gff_integrity_core():
    try:
        from src.core.validation.gff_integrity import validate_gff_bytes  # noqa: PLC0415
    except ImportError:
        import sys  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415
        for parent in Path(__file__).resolve().parents:
            if (parent / "src" / "core" / "validation" / "gff_integrity.py").exists():
                if str(parent) not in sys.path:
                    sys.path.insert(0, str(parent))
                break
        from src.core.validation.gff_integrity import validate_gff_bytes  # noqa: PLC0415
    return validate_gff_bytes


async def handle_validate_gff(arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Run the GFF / DLG integrity gate on a file, an archive entry or an installed resource."""
    from pathlib import Path  # noqa: PLC0415
    try:
        restype = str(arguments.get("restype") or "dlg").lower().lstrip(".")
        resref = str(arguments.get("resref") or "").strip().lower()
        game = resolve_game(arguments.get("game") or "") if arguments.get("game") else None
        installation = load_installation(game) if game is not None else None
        if arguments.get("path"):
            name, data = Path(arguments["path"]).name, Path(arguments["path"]).read_bytes()
        elif arguments.get("archive"):
            from pykotor.extract.capsule import Capsule  # noqa: PLC0415
            hit = next((r for r in Capsule(arguments["archive"]) if str(r.resname()).lower() == resref
                        and r.restype().extension.lower() == restype), None)
            if hit is None:
                return json_content({"error": f"{resref}.{restype} not in {arguments['archive']}"})
            name, data = f"{Path(arguments['archive']).name}::{resref}.{restype}", hit.data()
        elif installation is not None and resref:
            entry = installation.get_resource(resref, restype)
            if entry is None:
                return json_content({"error": f"{resref}.{restype} not found."})
            name, data = f"{resref}.{restype}", bytes(entry.data)
        else:
            return json_content({"error": "give path, archive + resref, or game + resref"})
        exists = None
        if installation is not None:
            cache: Dict[str, bool] = {}

            def exists(script: str) -> bool:
                if script not in cache:
                    cache[script] = installation.get_resource(script, "ncs") is not None
                return cache[script]
        report = _gff_integrity_core()(data, name, script_exists=exists,
                                        check_text=bool(arguments.get("check_text", True)))
        return json_content(report.to_dict(cap=int(arguments.get("max_issues", 50) or 50)))
    except Exception as exc:
        return json_content({"error": str(exc)})


# ── Handlers ──────────────────────────────────────────────────────────────────

async def handle_read_gff(arguments: Dict[str, Any]) -> Dict[str, Any]:
    inp = ReadGffInput.model_validate(arguments)
    game = resolve_game(inp.game)
    if game is None:
        return json_content({"error": "Specify game (k1/k2)."})
    try:
        from pykotor.resource.formats.gff.gff_auto import read_gff  # noqa: PLC0415
        installation = load_installation(game)
        entry = installation.get_resource(inp.resref, inp.restype)
        if entry is None:
            return json_content({"error": f"{inp.resref}.{inp.restype} not found."})
        # Pass immutable bytes instead of reusing one BytesIO instance.  PyKotor's
        # format detector and binary reader each own/close their input stream, so
        # sharing a BytesIO makes the second phase fail with "I/O operation on
        # closed file" for valid installed UTC/GFF resources.
        gff = read_gff(bytes(entry.data))
        max_depth = inp.max_depth if inp.max_depth is not None else 4
        max_fields = inp.max_fields if inp.max_fields is not None else 200
        tree = _gff_struct_to_dict(gff.root, max_depth=max_depth, max_fields=max_fields)
        return json_content({
            "resref": inp.resref,
            "restype": inp.restype,
            "root": tree,
        })
    except Exception as exc:
        return json_content({"error": str(exc)})


async def handle_read_2da(arguments: Dict[str, Any]) -> Dict[str, Any]:
    inp = Read2daInput.model_validate(arguments)
    game = resolve_game(inp.game)
    if game is None:
        return json_content({"error": "Specify game (k1/k2)."})
    try:
        from pykotor.resource.formats.twoda.twoda_auto import read_2da  # noqa: PLC0415
        installation = load_installation(game)
        entry = installation.get_resource(inp.resref, "2da")
        if entry is None:
            return json_content({"error": f"2DA '{inp.resref}' not found."})
        table = read_2da(entry.data)
        headers = table.get_headers()
        cols = [c for c in (inp.columns or headers) if c in headers] or headers
        row_start = inp.row_start or 0
        row_end = inp.row_end if inp.row_end is not None else min(row_start + 500, table.get_height())
        rows = []
        for i in range(row_start, min(row_end, table.get_height())):
            rows.append({"row": i, "values": {h: table.get_cell_safe(i, h, "") for h in cols}})
        return json_content({
            "resref": inp.resref,
            "columns": cols,
            "total_rows": table.get_height(),
            "row_start": row_start,
            "row_end": row_end,
            "rows": rows,
        })
    except Exception as exc:
        return json_content({"error": str(exc)})


async def handle_read_tlk(arguments: Dict[str, Any]) -> Dict[str, Any]:
    inp = ReadTlkInput.model_validate(arguments)
    game = resolve_game(inp.game)
    if game is None:
        return json_content({"error": "Specify game (k1/k2)."})
    try:
        installation = load_installation(game)
        limit = min(inp.limit or 100, 500)
        entries = []

        if inp.text_search:
            # Scan for text matches — use talktable_string via port for individual lookups
            # The upper bound is set conservatively to avoid very slow scans
            text_lower = inp.text_search.lower()
            scan_end = 50_000
            for i in range(scan_end):
                if len(entries) >= limit:
                    break
                try:
                    text = installation.talktable_string(i)
                    if text and text_lower in text.lower():
                        entries.append({"strref": i, "text": text})
                except Exception:
                    pass
        else:
            start = inp.strref_start or 0
            end = inp.strref_end if inp.strref_end is not None else start + limit - 1
            for i in range(start, min(end + 1, start + limit)):
                try:
                    text = installation.talktable_string(i)
                    entries.append({"strref": i, "text": text})
                except Exception:
                    break  # past end of talktable

        return json_content({"count": len(entries), "entries": entries})
    except Exception as exc:
        return json_content({"error": str(exc)})


# ── Internal helpers ──────────────────────────────────────────────────────────

def _gff_struct_to_dict(
    struct: Any,
    depth: int = 0,
    max_depth: int = 4,
    max_fields: int = 200,
) -> Dict[str, Any]:
    """Recursively convert a GFFStruct to a JSON-serializable dict."""
    if depth > max_depth:
        return {"_truncated": f"max depth {max_depth} reached"}
    result: Dict[str, Any] = {"_struct_id": getattr(struct, "struct_id", None)}
    count = 0
    try:
        for label, field_type, value in struct:
            if count >= max_fields:
                result["_truncated"] = f"limited to {max_fields} fields"
                break
            count += 1
            value_type = value.__class__.__name__
            if isinstance(value, bytes):
                result[label] = f"<bytes:{len(value)}>"
            elif value_type == "LocalizedString":
                result[label] = {
                    "stringref": int(getattr(value, "stringref", -1)),
                    "substrings": [
                        {
                            "language": getattr(language, "name", str(language)),
                            "gender": getattr(gender, "name", str(gender)),
                            "text": str(text),
                        }
                        for language, gender, text in value
                    ],
                }
            elif value_type == "GFFList":
                result[label] = [
                    _gff_struct_to_dict(item, depth + 1, max_depth, max_fields)
                    for item in list(value)[:50]
                ]
            elif value_type == "GFFStruct" or hasattr(value, "struct_id"):
                result[label] = _gff_struct_to_dict(value, depth + 1, max_depth, max_fields)
            else:
                str_val = str(value)
                result[label] = str_val if len(str_val) <= 500 else str_val[:497] + "..."
    except Exception as exc:
        result["_error"] = str(exc)
    return result
