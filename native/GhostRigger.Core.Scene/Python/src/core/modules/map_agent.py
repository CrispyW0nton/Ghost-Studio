"""Map Studio without the window: the same commands the editor runs, for MCP tools, the CLI and scripts.

Agents get every public Map Studio command that edits or reads the level. Commands that read or
write other files (the game folder, exports, proofs) are held back; those go through ``new``,
``build`` and the editor's own buttons, which check where they write.
"""

from __future__ import annotations

import dataclasses
import enum
import inspect
from pathlib import Path
from typing import Any

# Parameters that cannot come from JSON, or that reach outside the level file.
_BLOCKED_PARAMS = frozenset({
    "resource_manager", "path", "output_dir", "output_path", "modules_dir", "game_modules_dir",
    "source_path", "proof_manifest_path", "evidence_path", "progress", "progress_callback",
    "cancel_requested", "preparation", "preview", "updated", "decisions", "session",
    "readiness_result", "stroke_result",
})
_BLOCKED_NAMES = frozenset({
    "map_studio_launch_handoff", "map_studio_game_proof_recording_handoff", "record_port",
})
# The whole level and audit detail that most commands hand back; `summary` reports state instead.
_BULKY = frozenset({"project", "readiness", "metadata"})
STARTS = {"room": "rectangular_dev_room", "hall": "wide_hall", "doorway": "doorway_blockout",
          "terrain": "terrain_heightfield", "none": ""}


def _controller_class():
    from src.core.modules.module_editor_controller import ModuleEditorController

    return ModuleEditorController


def commands(words: str = "") -> list[dict[str, Any]]:
    """Every command an agent may run, with its parameters."""
    rows = []
    for name, function in inspect.getmembers(_controller_class(), inspect.isfunction):
        if name.startswith("_") or name in _BLOCKED_NAMES:
            continue
        params = [
            p for p in list(inspect.signature(function).parameters.values())[1:]
            if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)
        ]
        if any(p.name in _BLOCKED_PARAMS for p in params):
            continue
        about = (inspect.getdoc(function) or "").split("\n")[0]
        if not all(word in f"{name} {about}".lower() for word in words.lower().split()):
            continue
        rows.append({
            "name": name,
            "about": about,
            "params": {
                p.name: {"required": True} if p.default is p.empty else {"default": plain(p.default)}
                for p in params
            },
        })
    return rows


def call(controller, name: str, arguments: dict[str, Any] | None = None) -> Any:
    """Run one command on a controller, refusing anything not in ``commands()``."""
    if name not in {row["name"] for row in commands()}:
        raise ValueError(f"'{name}' is not a Map Studio command agents can run. List them with commands().")
    return brief(plain(getattr(controller, name)(**dict(arguments or {}))))


def brief(value: Any) -> Any:
    return {k: v for k, v in value.items() if k not in _BULKY} if isinstance(value, dict) else value


def plain(value: Any, depth: int = 0) -> Any:
    """Command results as JSON."""
    # shortcut: long lists are cut at 500 entries; page them if an agent ever needs more.
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if depth > 6:
        return repr(value)[:200]
    if isinstance(value, enum.Enum):
        return plain(value.value, depth + 1)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return {"bytes": len(value)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name), depth + 1) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): plain(v, depth + 1) for k, v in list(value.items())[:500]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(v, depth + 1) for v in list(value)[:500]]
    return repr(value)[:200]


def game_folder(path: Path) -> Path | None:
    """The KOTOR install a path is inside, if any."""
    for folder in (path, *path.parents):
        if (folder / "chitin.key").is_file():
            return folder
    return None


def _writable(path: str | Path, what: str) -> Path:
    target = Path(path)
    if not target.is_absolute():
        raise ValueError(f"{what} must be an absolute path.")
    target = target.resolve()
    if (game := game_folder(target)) is not None:
        raise ValueError(f"{what} is inside the game folder {game}. Choose a folder outside the game.")
    return target


def open_level(kmap: str | Path):
    source = Path(kmap)
    if not source.is_absolute() or source.suffix.lower() != ".kmap" or not source.is_file():
        raise ValueError("kmap must be the absolute path of a saved .kmap file.")
    controller = _controller_class()()
    controller.open_project(source)
    return controller


def summary(controller) -> dict[str, Any]:
    project = controller.project
    return {
        "kmap": str(project.path or ""),
        "name": project.name,
        "game": project.game,
        "rooms": list(controller.authored_room_resrefs()),
        "objects": len(controller.authored_gameplay_placements()),
        "lights": len(controller.authored_room_lights()),
        "walkmesh": plain(controller.authored_walkmesh_status()),
        "terrain": plain(controller.authored_terrain_status()),
        "problems": [plain(issue) for issue in controller.validate()],
        "unsaved": bool(project.dirty),
    }


def new(kmap: str | Path, *, name: str = "new_level", game: str = "K1", start: str = "room") -> dict[str, Any]:
    target = _writable(kmap, "kmap")
    if target.suffix.lower() != ".kmap":
        raise ValueError("kmap must end in .kmap.")
    if target.exists():
        raise ValueError(f"{target} already exists. Choose a new file name.")
    if start not in STARTS:
        raise ValueError(f"start must be one of {', '.join(STARTS)}.")
    controller = _controller_class()()
    controller.new_project(name, game)
    if STARTS[start]:
        controller.create_authored_room_preset_module(preset_id=STARTS[start], module_root=controller.project.name)
    target.parent.mkdir(parents=True, exist_ok=True)
    controller.save_project(target)
    return summary(controller)


def run(kmap: str | Path, steps: list[dict[str, Any]], *, save_as: str | Path | None = None) -> dict[str, Any]:
    """Run steps in order and save once at the end. A failed step saves nothing."""
    controller = open_level(kmap)
    target = _writable(save_as, "save_as") if save_as else None
    results = []
    for index, step in enumerate(steps):
        name = str((step or {}).get("do") or "")
        try:
            results.append({"do": name, "result": call(controller, name, (step or {}).get("with"))})
        except Exception as exc:  # report which step failed; the file on disk is untouched
            return {"ok": False, "failed_step": index, "do": name, "error": str(exc), "saved": False,
                    "results": results}
    saved = bool(controller.project.dirty or target)
    if saved:
        controller.save_project(target)
    return {"ok": True, "saved": saved, "kmap": str(controller.project.path), "results": results}


def build(kmap: str | Path, output_dir: str | Path, *, dry_run: bool = False, overwrite: bool = False) -> dict[str, Any]:
    """Write the module files to a folder outside the game."""
    target = _writable(output_dir, "output_dir")
    controller = open_level(kmap)
    return {"output_dir": str(target),
            "result": brief(plain(controller.export_authored_module(target, dry_run=dry_run, overwrite=overwrite)))}


def live(window, request: dict[str, Any]) -> dict[str, Any]:
    """Drive the open Map Studio window. Each command lands in its Undo history."""
    controller = window.controller
    if step := request.get("step"):
        window.map_layout.go(str(step))
        return {"step": step}
    if name := request.get("do"):
        result = call(controller, str(name), request.get("with"))
        window._refresh_all(f"Agent ran {name}.")
        return {"do": name, "result": result, "unsaved": bool(controller.project.dirty)}
    if request.get("save"):
        if not controller.project.path:
            raise ValueError("This level has never been saved. Save it once in Map Studio first.")
        controller.save_project()
        window._refresh_all("Saved by an agent.")
    return summary(controller)


def _self_check() -> None:
    assert plain({"a": (1, Path("x"))}) == {"a": [1, "x"]}
    names = {row["name"] for row in commands()}
    assert "add_authored_room_light" in names and "export_authored_module" not in names
    assert "stage_authored_module" not in names and "open_project" not in names


if __name__ == "__main__":
    _self_check()
    print("map_agent ok:", len(commands()), "commands")
