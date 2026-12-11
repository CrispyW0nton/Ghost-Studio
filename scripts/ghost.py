"""Ghost Studio from the command line: every MCP tool, plus short Map Studio commands.

  python scripts/ghost.py tools [words]                 list tools
  python scripts/ghost.py call <tool> [json | @file]    run any tool
  python scripts/ghost.py map commands [words]          what an agent can do to a level
  python scripts/ghost.py map new <level.kmap> <name> [K1|K2] [room|hall|doorway|terrain|none]
  python scripts/ghost.py map look <level.kmap>
  python scripts/ghost.py map do <level.kmap> <command> [key=value ...]
  python scripts/ghost.py map run <level.kmap> <steps.json>
  python scripts/ghost.py map build <level.kmap> <folder> [--dry-run] [--overwrite]
  python scripts/ghost.py map live [<command> key=value ... | --step <step> | --save]

Values are read as JSON when they can be: position=[1,2,0] radius=4 name=hall.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "mcp"))
from start_kotormcp_stdio import _prepend_path, _python_roots  # noqa: E402

for _path in reversed(_python_roots(ROOT)):
    _prepend_path(_path)


def _value(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def _pairs(items: list[str]) -> dict:
    pairs = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep:
            raise SystemExit(f"Expected key=value, got '{item}'.")
        pairs[key] = _value(value)
    return pairs


def _abs(path: str) -> str:
    return str(Path(path).resolve())


def call(tool: str, arguments: dict) -> int:
    from kotormcp.tools import handle_tool

    with contextlib.redirect_stdout(sys.stderr):  # some file readers print debug lines
        response = asyncio.run(handle_tool(tool, arguments))
    print(response.get("text", response))
    return 1 if response.get("isError") else 0


def map_command(args: list[str]) -> int:
    if not args:
        raise SystemExit(__doc__)
    verb, rest = args[0], args[1:]
    if verb == "commands":
        return call("ghoststudio_map_commands", {"words": " ".join(rest)})
    if verb == "new":
        names = ("kmap_path", "name", "game", "start")
        arguments = dict(zip(names, rest))
        arguments["kmap_path"] = _abs(arguments["kmap_path"])
        return call("ghoststudio_map_new", arguments)
    if verb == "look":
        return call("ghoststudio_map_look", {"kmap_path": _abs(rest[0])})
    if verb == "do":
        steps = [{"do": rest[1], "with": _pairs(rest[2:])}]
        return call("ghoststudio_map_run", {"kmap_path": _abs(rest[0]), "steps": steps})
    if verb == "run":
        steps = json.loads(Path(rest[1]).read_text(encoding="utf-8"))
        return call("ghoststudio_map_run", {"kmap_path": _abs(rest[0]), "steps": steps})
    if verb == "build":
        return call("ghoststudio_map_build", {"kmap_path": _abs(rest[0]), "output_dir": _abs(rest[1]),
                                              "dry_run": "--dry-run" in rest, "overwrite": "--overwrite" in rest})
    if verb == "live":
        if rest[:1] == ["--step"]:
            return call("ghoststudio_map_live", {"step": rest[1]})
        if rest[:1] == ["--save"]:
            return call("ghoststudio_map_live", {"save": True})
        return call("ghoststudio_map_live", {"do": rest[0], "with": _pairs(rest[1:])} if rest else {})
    raise SystemExit(f"Unknown map command '{verb}'.\n{__doc__}")


def main(args: list[str]) -> int:
    if not args or args[0] in {"-h", "--help", "help"}:
        print(__doc__)
        return 0
    if args[0] == "tools":
        from kotormcp.tools import get_all_tools

        words = [w.lower() for w in args[1:]]
        for tool in get_all_tools():
            line = f"{tool['name']}: {tool.get('description', '').split('. ')[0]}"
            if all(word in line.lower() for word in words):
                print(line[:160])
        return 0
    if args[0] == "call":
        raw = args[2] if len(args) > 2 else "{}"
        text = Path(raw[1:]).read_text(encoding="utf-8") if raw.startswith("@") else raw
        return call(args[1], json.loads(text))
    if args[0] == "map":
        return map_command(args[1:])
    raise SystemExit(f"Unknown command '{args[0]}'.\n{__doc__}")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
