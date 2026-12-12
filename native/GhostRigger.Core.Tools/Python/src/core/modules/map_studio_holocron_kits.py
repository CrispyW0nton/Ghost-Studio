"""Holocron Toolset indoor-map kits and ``.indoor`` layouts for Map Studio.

Holocron Toolset's Indoor Map Builder snaps kit "components" (room models with
door hooks) into new layouts.  A kits folder holds one ``<kit>.json`` per kit:

* ``name``/``id``, ``doors`` (``utd_k1``, ``utd_k2``, ``width``, ``height``) and
  ``components`` (``name``, ``id``, ``doorhooks`` of ``x``/``y``/``z``,
  ``rotation`` in degrees, ``edge`` and ``door`` index);
* ``<id>/<component id>.mdl|.mdx|.wok|.png`` for each component;
* ``<kit file stem>/textures`` and ``/lightmaps`` with ``.tga`` (+ ``.txi``).

A saved layout (``.indoor``, JSON) lists rooms by kit and component name with
``position``, ``rotation`` (degrees), ``flip_x`` and ``flip_y``.  Holocron
applies flip, then rotation, then translation; Map Studio bakes the same
transform into the editable room (see ``map_studio_room_snapping``).

This module only parses files and builds catalog rows: no Qt and no resource
manager mutation.  The kit folder itself is mounted as a loose resource
overlay when a room is added, so models, walkmeshes and textures resolve from
the user's own kit files.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .map_studio_room_catalog import RoomCatalogEntry, RoomConnectionPoint

Vec3 = tuple[float, float, float]
Vec4 = tuple[float, float, float, float]

HOLOCRON_KIT_SOURCE_KIND = "holocron_kit"


@dataclass(frozen=True)
class HolocronKitHook:
    """One component door hook, in component-local coordinates."""

    position: Vec3
    rotation_degrees: float
    edge: int
    door_index: int


@dataclass(frozen=True)
class HolocronKitComponent:
    name: str
    component_id: str
    hooks: tuple[HolocronKitHook, ...] = ()


@dataclass(frozen=True)
class HolocronKit:
    name: str
    kit_id: str
    json_path: str
    component_dir: str
    asset_dir: str
    components: tuple[HolocronKitComponent, ...] = ()
    door_sizes: tuple[tuple[float, float], ...] = ()

    def texture_files(self) -> dict[str, Path]:
        """Kit textures and lightmaps (``.tga``) keyed by lower-case resref."""

        files: dict[str, Path] = {}
        for folder in ("textures", "lightmaps"):
            directory = Path(self.asset_dir) / folder
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir()):
                if path.is_file() and path.suffix.lower() == ".tga":
                    files.setdefault(path.stem.lower(), path)
        return files


@dataclass(frozen=True)
class HolocronKitLoad:
    kits: tuple[HolocronKit, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class HolocronIndoorRoom:
    kit_name: str
    component_name: str
    position: Vec3
    rotation_degrees: float = 0.0
    flip_x: bool = False
    flip_y: bool = False


@dataclass(frozen=True)
class HolocronIndoorLayout:
    module_id: str
    rooms: tuple[HolocronIndoorRoom, ...]
    skybox: str = ""
    lighting: Vec3 = (0.5, 0.5, 0.5)


def _vec3(values: Any, label: str) -> Vec3:
    items = tuple(float(v) for v in tuple(values or ())[:3])
    if len(items) != 3 or not all(math.isfinite(v) for v in items):
        raise ValueError(f"{label} must be three finite numbers.")
    return items  # type: ignore[return-value]


def holocron_hook_orientation(rotation_degrees: float) -> Vec4:
    """Quaternion (x, y, z, w) for a yaw of ``rotation_degrees`` about +Z."""

    half = math.radians(float(rotation_degrees)) / 2.0
    return (0.0, 0.0, math.sin(half), math.cos(half))


def _load_one_kit(json_path: Path) -> HolocronKit:
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    name = str(data.get("name") or "").strip()
    kit_id = str(data.get("id") or "").strip()
    if not name or not kit_id:
        raise ValueError("kit JSON needs both 'name' and 'id'.")
    kits_dir = json_path.parent
    component_dir = kits_dir / kit_id
    if not component_dir.is_dir():
        raise ValueError(f"component folder '{kit_id}' is missing.")
    door_sizes = tuple(
        (float(door.get("width", 0.0) or 0.0), float(door.get("height", 0.0) or 0.0))
        for door in tuple(data.get("doors") or ())
    )
    components: list[HolocronKitComponent] = []
    for raw in tuple(data.get("components") or ()):
        component_id = str(raw.get("id") or "").strip()
        if not component_id:
            raise ValueError("a component has no 'id'.")
        missing = [ext for ext in ("mdl", "mdx", "wok") if not (component_dir / f"{component_id}.{ext}").is_file()]
        if missing:
            raise ValueError(f"component '{component_id}' is missing {', '.join('.' + ext for ext in missing)}.")
        hooks = []
        for hook in tuple(raw.get("doorhooks") or ()):
            door_index = int(hook.get("door", 0) or 0)
            if door_sizes and not 0 <= door_index < len(door_sizes):
                raise ValueError(f"component '{component_id}' hook uses door {door_index}, which the kit does not define.")
            hooks.append(
                HolocronKitHook(
                    position=_vec3((hook.get("x"), hook.get("y"), hook.get("z")), f"Hook on '{component_id}'"),
                    rotation_degrees=float(hook.get("rotation", 0.0) or 0.0),
                    edge=int(hook.get("edge", -1) if hook.get("edge") is not None else -1),
                    door_index=door_index,
                )
            )
        components.append(
            HolocronKitComponent(name=str(raw.get("name") or component_id), component_id=component_id, hooks=tuple(hooks))
        )
    return HolocronKit(
        name=name,
        kit_id=kit_id,
        json_path=str(json_path),
        component_dir=str(component_dir),
        asset_dir=str(kits_dir / json_path.stem),
        components=tuple(components),
        door_sizes=door_sizes,
    )


def load_holocron_kits(kits_dir: str | Path) -> HolocronKitLoad:
    """Read every ``*.json`` kit in a Holocron kits folder.

    A broken kit is skipped with a warning instead of failing the folder.
    """

    directory = Path(kits_dir)
    if not directory.is_dir():
        return HolocronKitLoad(warnings=(f"Kits folder not found: {directory}",))
    kits: list[HolocronKit] = []
    warnings: list[str] = []
    for json_path in sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == ".json"):
        try:
            kits.append(_load_one_kit(json_path))
        except Exception as exc:
            warnings.append(f"Skipped kit {json_path.name}: {exc}")
    if not kits and not warnings:
        warnings.append(f"No Holocron kit .json files in {directory}.")
    return HolocronKitLoad(kits=tuple(kits), warnings=tuple(warnings))


def holocron_component_connection_points(component: HolocronKitComponent) -> tuple[RoomConnectionPoint, ...]:
    return tuple(
        RoomConnectionPoint(
            door=f"hook{index}",
            local_position=hook.position,
            orientation=holocron_hook_orientation(hook.rotation_degrees),
        )
        for index, hook in enumerate(component.hooks)
    )


def holocron_kit_catalog_entries(kits: Iterable[HolocronKit], *, game: str = "") -> tuple[RoomCatalogEntry, ...]:
    """Catalog rows for every component; ``source_path`` is the kit's component folder."""

    entries: list[RoomCatalogEntry] = []
    for kit in kits:
        for component in kit.components:
            hooks = holocron_component_connection_points(component)
            entries.append(
                RoomCatalogEntry(
                    source_kind=HOLOCRON_KIT_SOURCE_KIND,
                    source_path=kit.component_dir,
                    module_resref=kit.kit_id.strip().lower(),
                    room_resref=component.component_id.strip().lower(),
                    game=str(game or "").upper(),
                    label=f"{kit.name} / {component.name} [{component.component_id}]",
                    connection_points=hooks,
                    area_name=kit.name,
                )
            )
    return tuple(entries)


def load_holocron_indoor_layout(path: str | Path) -> HolocronIndoorLayout:
    """Parse a Holocron ``.indoor`` layout (JSON)."""

    source = Path(path)
    data = json.loads(source.read_text(encoding="utf-8-sig"))
    rooms = []
    for index, raw in enumerate(tuple(data.get("rooms") or ())):
        kit_name = str(raw.get("kit") or "").strip()
        component_name = str(raw.get("component") or "").strip()
        if not kit_name or not component_name:
            raise ValueError(f"Layout room {index} names no kit or component.")
        rooms.append(
            HolocronIndoorRoom(
                kit_name=kit_name,
                component_name=component_name,
                position=_vec3(raw.get("position"), f"Layout room {index} position"),
                rotation_degrees=float(raw.get("rotation", 0.0) or 0.0),
                flip_x=bool(raw.get("flip_x", False)),
                flip_y=bool(raw.get("flip_y", False)),
            )
        )
    if not rooms:
        raise ValueError(f"{source.name} has no rooms.")
    lighting = tuple(float(v) for v in tuple(data.get("lighting") or (0.5, 0.5, 0.5))[:3])
    module_id = str(data.get("warp") or source.stem).strip().lower()
    return HolocronIndoorLayout(
        module_id=module_id,
        rooms=tuple(rooms),
        skybox=str(data.get("skybox") or ""),
        lighting=lighting if len(lighting) == 3 else (0.5, 0.5, 0.5),  # type: ignore[arg-type]
    )


def resolve_holocron_layout_room(
    room: HolocronIndoorRoom, kits: Iterable[HolocronKit]
) -> tuple[HolocronKit, HolocronKitComponent]:
    """Find a layout room's kit and component by name, as Holocron does."""

    kit = next((item for item in kits if item.name == room.kit_name), None)
    if kit is None:
        raise ValueError(f"Required kit '{room.kit_name}' is missing from the kits folder.")
    component = next((item for item in kit.components if item.name == room.component_name), None)
    if component is None:
        raise ValueError(f"Kit '{kit.name}' has no component '{room.component_name}'.")
    return kit, component


__all__ = [
    "HOLOCRON_KIT_SOURCE_KIND",
    "HolocronIndoorLayout",
    "HolocronIndoorRoom",
    "HolocronKit",
    "HolocronKitComponent",
    "HolocronKitHook",
    "HolocronKitLoad",
    "holocron_component_connection_points",
    "holocron_hook_orientation",
    "holocron_kit_catalog_entries",
    "load_holocron_indoor_layout",
    "load_holocron_kits",
    "resolve_holocron_layout_room",
]
