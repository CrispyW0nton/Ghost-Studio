"""Mod release for agents: a patcher package that merges a mod into the player's game instead of replacing files."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio

from kotormcp.utils import json_content


def get_tools():
    return [{
        "name": "ghoststudio_patcher_package",
        "description": (
            "Turn a mod folder into a HoloPatcher/TSLPatcher package that merges its 2DA rows, GFF fields and list "
            "entries, new dialogue lines and talk-table lines into the player's game, instead of replacing files. "
            "New rows and lines are linked with 2DAMEMORY/StrRef tokens. Every patch is replayed on the game's own "
            "files first, and the package is refused unless that rebuilds the mod's files exactly. Without "
            "output_dir it only returns the changes.ini and notes. Indexing the game takes a minute or two."),
        "inputSchema": {"type": "object", "additionalProperties": False, "required": ["project_folder", "game_folder"],
                        "properties": {
                            "project_folder": {"type": "string", "description": "The mod's folder of loose files."},
                            "game_folder": {"type": "string", "description": "The game the mod is for (has chitin.key)."},
                            "game": {"type": "string", "enum": ["K1", "K2"], "description": "Default: from the folder."},
                            "name": {"type": "string", "description": "Mod name shown by the installer."},
                            "output_dir": {"type": "string",
                                           "description": "New folder for the package, outside the mod and the game."}}},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                        "openWorldHint": False},
    }]


def _dispatch(arguments: dict[str, Any]) -> dict[str, Any]:
    from src.core.game.kotor_install import KotorInstallation
    from src.core.modkit import tslpatcher_package
    from src.core.modkit.project_store import Project

    game_dir = Path(arguments["game_folder"])
    if not game_dir.is_dir() or not any(p.name.casefold() == "chitin.key" for p in game_dir.iterdir()):
        raise ValueError(f"{game_dir} is not a KOTOR install (no chitin.key).")
    install = KotorInstallation(str(game_dir))
    if not hasattr(install, "has"):
        install.has = lambda name, kind: install.get(name, kind) is not None
    game = arguments.get("game") or ("K2" if any(p.name.casefold() == "swkotor2.exe" for p in game_dir.iterdir()) else "K1")
    manager = SimpleNamespace(get_k1=lambda: install, get_k2=lambda: install)
    project = Project(Path(arguments["project_folder"]), game, str(arguments.get("name") or ""))
    plan = tslpatcher_package.prepare_package(project, manager)
    result = {"ok": True, "game": game, "files": [name for name, _ in plan.payload], "notes": list(plan.notes),
              "changes_ini": plan.changes_ini}
    if arguments.get("output_dir"):
        result["written"] = str(tslpatcher_package.write_package(plan, Path(arguments["output_dir"]), (game_dir,)))
    return result


NAMES = frozenset(tool["name"] for tool in get_tools())


async def handle(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = await anyio.to_thread.run_sync(_dispatch, dict(arguments or {}))
    except Exception as exc:
        payload = {"ok": False, "message": str(exc)}
    response = json_content(payload)
    response["isError"] = not payload.get("ok", False)
    return response
