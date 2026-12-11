"""Map Studio for agents: list, run and build level commands on saved .kmap files or the open editor."""

from __future__ import annotations

from typing import Any

import anyio

from kotormcp.utils import json_content

LIVE_URL = "http://127.0.0.1:7001/api/map_studio"
_KMAP = {"type": "string", "description": "Absolute path of the .kmap level file."}
_WITH = {"type": "object", "description": "The command's parameters by name, as listed by ghoststudio_map_commands."}


def _tool(name, description, properties, required=(), writes=False):
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "additionalProperties": False,
                        "properties": properties, "required": list(required)},
        "annotations": {"readOnlyHint": not writes, "destructiveHint": False,
                        "idempotentHint": not writes, "openWorldHint": False},
    }


def get_tools():
    return [
        _tool("ghoststudio_map_commands",
              "List the Map Studio commands an agent can run (rooms, modeling, terrain, walkmesh, objects, "
              "lights, sky, scripts), each with its parameters. Filter with words, e.g. 'light' or 'terrain brush'.",
              {"words": {"type": "string"}}),
        _tool("ghoststudio_map_new",
              "Create a new level file, optionally starting from a room, hall, doorway or terrain patch. "
              "Refuses an existing file and any folder inside a game install.",
              {"kmap_path": _KMAP, "name": {"type": "string", "description": "Module name, 16 letters/digits at most."},
               "game": {"type": "string", "enum": ["K1", "K2"]},
               "start": {"type": "string", "enum": ["room", "hall", "doorway", "terrain", "none"]}},
              ["kmap_path", "name"], writes=True),
        _tool("ghoststudio_map_look",
              "Summarise a saved level: rooms, objects, lights, walkmesh and terrain state, and problems that "
              "would stop it working in the game.",
              {"kmap_path": _KMAP}, ["kmap_path"]),
        _tool("ghoststudio_map_run",
              "Run Map Studio commands on a saved level in order, e.g. [{\"do\": \"add_authored_room_light\", "
              "\"with\": {...}}], then save once. If any step fails nothing is saved and the failed step is named.",
              {"kmap_path": _KMAP,
               "steps": {"type": "array", "items": {"type": "object", "properties": {"do": {"type": "string"}, "with": _WITH},
                                                     "required": ["do"]}},
               "save_as": {"type": "string", "description": "Optional absolute path to save a copy instead."}},
              ["kmap_path", "steps"], writes=True),
        _tool("ghoststudio_map_build",
              "Write a saved level's module files (.lyt, .vis, .are, .git, .ifo, rooms, walkmeshes) to a folder "
              "outside the game. dry_run checks without writing.",
              {"kmap_path": _KMAP, "output_dir": {"type": "string"},
               "dry_run": {"type": "boolean", "default": False}, "overwrite": {"type": "boolean", "default": False}},
              ["kmap_path", "output_dir"], writes=True),
        _tool("ghoststudio_map_live",
              "Drive the Map Studio window that is open in Ghost Studio. Give 'do' + 'with' to run a command "
              "(it can be undone in the editor), 'step' to switch the editor to rooms/model/terrain/paint/objects/"
              "light/sky/walk/scripts/export, 'save': true to save, or nothing to get a summary.",
              {"do": {"type": "string"}, "with": _WITH,
               "step": {"type": "string", "enum": ["rooms", "model", "terrain", "paint", "objects", "light", "sky",
                                                    "walk", "scripts", "export"]},
               "save": {"type": "boolean"}}, writes=True),
    ]


def _post_live(arguments: dict[str, Any]) -> dict[str, Any]:
    import requests  # noqa: PLC0415

    try:
        response = requests.post(LIVE_URL, json={"payload": arguments}, timeout=35.0)
    except requests.RequestException:
        return {"ok": False, "message": "Ghost Studio is not running, or its automation port 7001 is closed."}
    body = response.json()
    body["ok"] = body.get("status") == "ok"
    return body


def _dispatch(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from src.core.modules import map_agent

    if name == "ghoststudio_map_live":
        return _post_live(arguments)
    if name == "ghoststudio_map_commands":
        return {"ok": True, "commands": map_agent.commands(str(arguments.get("words") or ""))}
    if name == "ghoststudio_map_new":
        return {"ok": True, **map_agent.new(arguments["kmap_path"], name=arguments["name"],
                                            game=arguments.get("game", "K1"), start=arguments.get("start", "room"))}
    if name == "ghoststudio_map_look":
        return {"ok": True, **map_agent.summary(map_agent.open_level(arguments["kmap_path"]))}
    if name == "ghoststudio_map_run":
        return map_agent.run(arguments["kmap_path"], list(arguments["steps"]), save_as=arguments.get("save_as"))
    if name == "ghoststudio_map_build":
        return {"ok": True, **map_agent.build(arguments["kmap_path"], arguments["output_dir"],
                                              dry_run=bool(arguments.get("dry_run")),
                                              overwrite=bool(arguments.get("overwrite")))}
    raise ValueError(f"Unknown Map Studio tool {name}")


NAMES = frozenset(tool["name"] for tool in get_tools())


async def handle(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        payload = await anyio.to_thread.run_sync(_dispatch, name, dict(arguments or {}))
    except Exception as exc:
        payload = {"ok": False, "message": str(exc)}
    response = json_content(payload)
    response["isError"] = not payload.get("ok", False)
    return response
