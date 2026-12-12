"""Doorway snapping for imported Map Studio rooms (modular maps Phase 3).

Rooms added from the catalog carry their LYT door hooks (room-local position
plus orientation). Snapping moves one room so a chosen door hook lines up
exactly with a chosen door hook on another room, so entrances meet. KOTOR LYT
rooms have no runtime rotation, so when the two doorways do not face each
other the source room's editable geometry, walkmesh, portals and hooks are
rotated about its own origin first (``transform_authored_room``); export then
writes the rotated room as new MDL/WOK data.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, replace
from typing import Any

Vec3 = tuple[float, float, float]
Vec4 = tuple[float, float, float, float]


@dataclass(frozen=True)
class RoomDoorHook:
    """One room's doorway hook resolved into module/world coordinates."""

    room_resref: str
    door: str
    world_position: Vec3
    facing_radians: float
    local_position: Vec3
    orientation: Vec4


@dataclass(frozen=True)
class RoomSnapResult:
    """Outcome of aligning one room's door hook onto another's."""

    project: Any
    translation: Vec3
    source_hook: RoomDoorHook
    target_hook: RoomDoorHook
    facing_delta_degrees: float
    opposed: bool
    warnings: tuple[str, ...] = ()
    rotation_degrees: float = 0.0


def _room_position(room: Any) -> Vec3:
    values = tuple(getattr(room, "position", ()) or ())
    if len(values) < 3:
        return (0.0, 0.0, 0.0)
    return (float(values[0]), float(values[1]), float(values[2]))


def _facing_from_quaternion(orientation: Any) -> float:
    values = tuple(float(v) for v in tuple(orientation or ())[:4]) or (0.0, 0.0, 0.0, 1.0)
    if len(values) < 4:
        values = (0.0, 0.0, 0.0, 1.0)
    x, y, z, w = values
    siny_cosp = 2.0 * ((w * z) + (x * y))
    cosy_cosp = 1.0 - 2.0 * ((y * y) + (z * z))
    return math.atan2(siny_cosp, cosy_cosp)


def authored_room_door_hooks(room: Any) -> tuple[RoomDoorHook, ...]:
    """Return a room's stored door hooks in module/world coordinates."""

    normalise = getattr(room, "normalised_resref", None)
    room_resref = str(normalise() if callable(normalise) else getattr(room, "room_resref", "") or "")
    metadata = dict(getattr(room, "metadata", {}) or {})
    stored = metadata.get("connection_points") or []
    origin = _room_position(room)
    hooks: list[RoomDoorHook] = []
    for entry in stored:
        if not isinstance(entry, dict):
            continue
        local = tuple(float(v) for v in tuple(entry.get("local_position", (0.0, 0.0, 0.0)))[:3])
        if len(local) < 3:
            continue
        orientation = tuple(float(v) for v in tuple(entry.get("orientation", (0.0, 0.0, 0.0, 1.0)))[:4])
        if len(orientation) < 4:
            orientation = (0.0, 0.0, 0.0, 1.0)
        hooks.append(
            RoomDoorHook(
                room_resref=room_resref,
                door=str(entry.get("door", "") or ""),
                world_position=(origin[0] + local[0], origin[1] + local[1], origin[2] + local[2]),
                facing_radians=_facing_from_quaternion(orientation),
                local_position=local,  # type: ignore[arg-type]
                orientation=orientation,  # type: ignore[arg-type]
            )
        )
    return tuple(hooks)


def _find_room(project: Any, resref: str) -> Any | None:
    wanted = str(resref or "").strip().lower()
    for room in tuple(getattr(project, "rooms", ()) or ()):
        normalise = getattr(room, "normalised_resref", None)
        current = str(normalise() if callable(normalise) else getattr(room, "room_resref", "") or "").strip().lower()
        if current == wanted:
            return room
    return None


def _hook_named(hooks: tuple[RoomDoorHook, ...], door: str) -> RoomDoorHook | None:
    wanted = str(door or "").strip().lower()
    for hook in hooks:
        if hook.door.strip().lower() == wanted:
            return hook
    return hooks[0] if hooks and not wanted else None


def _yaw_quaternion(radians: float) -> Vec4:
    return (0.0, 0.0, math.sin(radians / 2.0), math.cos(radians / 2.0))


def transform_authored_room(
    room: Any,
    *,
    yaw_degrees: float = 0.0,
    flip_x: bool = False,
    flip_y: bool = False,
) -> Any:
    """Bake a flip and/or yaw about the room's own origin into an editable room.

    Order matches Holocron's Indoor Map Builder: flip X/Y first, then rotate
    about +Z. Render surfaces (vertices, normals, winding), the room-local
    walkmesh (vertices, winding, transitions, hooks), walkmesh portal hints
    and the recorded door hooks all move together; the room position does not.
    Door hooks are treated as pure yaw. Raises ``ValueError`` for rooms that
    are not editable imported meshes or whose walkmesh is still module-space.
    """

    from .authored_imported_mesh import ImportedMeshRoomPrimitive

    primitive = getattr(room, "primitive", None)
    if not isinstance(primitive, ImportedMeshRoomPrimitive):
        raise ValueError(f"Room {getattr(room, 'room_resref', '')} is not editable geometry; make it editable before rotating it.")
    primitive_metadata = dict(primitive.metadata or {})
    if primitive.wok is not None and primitive_metadata.get("wok_coordinate_space", "room_local") != "room_local":
        raise ValueError(
            f"Room {room.room_resref} still uses its source module's walkmesh coordinates, so it cannot be rotated. "
            "Rooms added from a module or kit are rebased automatically."
        )
    angle = math.radians(float(yaw_degrees))
    if not math.isfinite(angle):
        raise ValueError("Rotation must be a finite number of degrees.")
    cos_a, sin_a = math.cos(angle), math.sin(angle)
    mirrored = bool(flip_x) != bool(flip_y)

    def point(value: Any) -> Vec3:
        x, y, z = (float(v) for v in tuple(value)[:3])
        x = -x if flip_x else x
        y = -y if flip_y else y
        return ((x * cos_a) - (y * sin_a), (x * sin_a) + (y * cos_a), z)

    def facing(radians: float) -> float:
        if flip_x:
            radians = math.pi - radians
        if flip_y:
            radians = -radians
        return radians + angle

    surfaces = []
    for surface in primitive.surfaces:
        surfaces.append(
            replace(
                surface,
                vertices=tuple(point(v) for v in surface.vertices),
                normals=tuple(point(n) for n in surface.normals),
                faces=tuple((f[0], f[2], f[1]) for f in surface.faces) if mirrored else surface.faces,
                mesh_average_point=point(surface.mesh_average_point),
            )
        )

    wok = primitive.wok
    if wok is not None:
        wok = copy.deepcopy(wok)
        wok.raw = None  # re-serialised from the transformed rows
        wok.verts = [point(v) for v in wok.verts]
        for name in ("relative_hook1", "relative_hook2", "absolute_hook1", "absolute_hook2"):
            setattr(wok, name, point(getattr(wok, name)))
        if mirrored:
            # (v1, v2, v3) -> (v1, v3, v2): new edge 0/1/2 = old edge 2/1/0.
            for face in wok.faces:
                face.v2, face.v3 = face.v3, face.v2
                face.adj1, face.adj3 = face.adj3, face.adj1
                face.trans1, face.trans3 = face.trans3, face.trans1

    portals = []
    for row in tuple(primitive_metadata.get("walkmesh_portals") or ()):
        moved = dict(row)
        for key in ("start", "end", "midpoint", "hook_position"):
            if key in moved and moved[key] is not None:
                moved[key] = list(point(moved[key]))
        if "hook_to_portal_offset" in moved and moved.get("hook_position") is not None:
            moved["hook_to_portal_offset"] = [
                float(moved["midpoint"][axis]) - float(moved["hook_position"][axis]) for axis in range(3)
            ]
        if mirrored and "start" in moved and "end" in moved:
            moved["start"], moved["end"] = moved["end"], moved["start"]
        portals.append(moved)
    if "walkmesh_portals" in primitive_metadata:
        primitive_metadata["walkmesh_portals"] = portals

    room_metadata = dict(getattr(room, "metadata", {}) or {})
    hooks = []
    for entry in tuple(room_metadata.get("connection_points") or ()):
        if not isinstance(entry, dict):
            hooks.append(entry)
            continue
        moved = dict(entry)
        moved["local_position"] = list(point(entry.get("local_position", (0.0, 0.0, 0.0))))
        moved["orientation"] = list(_yaw_quaternion(facing(_facing_from_quaternion(entry.get("orientation")))))
        hooks.append(moved)
    if "connection_points" in room_metadata:
        room_metadata["connection_points"] = hooks
    transform = dict(room_metadata.get("baked_room_transform") or {})
    room_metadata["baked_room_transform"] = {
        "yaw_degrees": float(transform.get("yaw_degrees", 0.0)) + float(yaw_degrees),
        "flip_count": int(transform.get("flip_count", 0)) + int(bool(flip_x)) + int(bool(flip_y)),
    }
    new_primitive = replace(primitive, surfaces=tuple(surfaces), wok=wok, metadata=primitive_metadata)
    return replace(room, primitive=new_primitive, metadata=room_metadata)


def _outward_facing(room: Any, hook: RoomDoorHook) -> float:
    """A hook's facing, flipped when it points into its own room.

    LYT door hooks and Holocron kit hooks store a door bearing, which may
    point either way through the doorway; the room's geometry tells outward.
    """

    points = [v for surface in tuple(getattr(getattr(room, "primitive", None), "surfaces", ()) or ()) for v in surface.vertices]
    if not points:
        return hook.facing_radians
    center = (
        (min(p[0] for p in points) + max(p[0] for p in points)) / 2.0,
        (min(p[1] for p in points) + max(p[1] for p in points)) / 2.0,
    )
    dx, dy = hook.local_position[0] - center[0], hook.local_position[1] - center[1]
    if (dx * math.cos(hook.facing_radians)) + (dy * math.sin(hook.facing_radians)) < -1.0e-6:
        return hook.facing_radians + math.pi
    return hook.facing_radians


def _angle_delta_degrees(a: float, b: float) -> float:
    return math.degrees(abs(math.atan2(math.sin(a - b), math.cos(a - b))))


def snap_authored_room_to_room(
    project: Any,
    *,
    source_room_resref: str,
    source_door: str,
    target_room_resref: str,
    target_door: str,
    allow_rotation: bool = False,
) -> RoomSnapResult:
    """Move the source room so its door hook meets the target's.

    With ``allow_rotation`` (Map Studio's Snap Rooms action), hook facings are
    read outward from each room and, when the two doorways do not face each
    other, the source room is first rotated about its own origin (baked into
    its geometry) so they do. Without it the hooks must already face each
    other, as before. Returns a :class:`RoomSnapResult` with the applied
    translation and rotation. Raises ``ValueError`` when a room or hook is
    missing or the doorways cannot be made to face each other.
    """

    if str(source_room_resref).strip().lower() == str(target_room_resref).strip().lower():
        raise ValueError("Choose two different rooms to snap together.")
    source_room = _find_room(project, source_room_resref)
    target_room = _find_room(project, target_room_resref)
    if source_room is None or target_room is None:
        raise ValueError("Both rooms must exist in the current module.")
    source_hooks = authored_room_door_hooks(source_room)
    target_hooks = authored_room_door_hooks(target_room)
    if not source_hooks:
        raise ValueError(f"Room {source_room_resref} has no recorded doorway hooks to snap from.")
    if not target_hooks:
        raise ValueError(f"Room {target_room_resref} has no recorded doorway hooks to snap to.")
    source_hook = _hook_named(source_hooks, source_door)
    target_hook = _hook_named(target_hooks, target_door)
    if source_hook is None:
        raise ValueError(f"Room {source_room_resref} has no door hook named {source_door!r}.")
    if target_hook is None:
        raise ValueError(f"Room {target_room_resref} has no door hook named {target_door!r}.")

    source_facing = _outward_facing(source_room, source_hook) if allow_rotation else source_hook.facing_radians
    target_facing = _outward_facing(target_room, target_hook) if allow_rotation else target_hook.facing_radians
    rotation_degrees = 0.0
    if abs(_angle_delta_degrees(source_facing, target_facing) - 180.0) > 20.0 and allow_rotation:
        turn = math.atan2(math.sin(target_facing + math.pi - source_facing), math.cos(target_facing + math.pi - source_facing))
        rotation_degrees = round(math.degrees(turn), 9)
        source_room = transform_authored_room(source_room, yaw_degrees=rotation_degrees)
        project = replace(
            project,
            rooms=tuple(source_room if room.normalised_resref() == source_room.normalised_resref() else room for room in project.rooms),
        )
        source_hook = _hook_named(authored_room_door_hooks(source_room), source_hook.door)
        source_facing = _outward_facing(source_room, source_hook)

    translation = (
        target_hook.world_position[0] - source_hook.world_position[0],
        target_hook.world_position[1] - source_hook.world_position[1],
        target_hook.world_position[2] - source_hook.world_position[2],
    )
    origin = _room_position(source_room)
    moved_room = replace(source_room, position=(origin[0] + translation[0], origin[1] + translation[1], origin[2] + translation[2]))
    rooms = tuple(moved_room if room is source_room else room for room in tuple(project.rooms or ()))
    updated_project = replace(project, rooms=rooms)

    # Doorways read correctly when the two hooks face opposite directions.
    delta = _angle_delta_degrees(source_facing, target_facing)
    opposed = abs(delta - 180.0) <= 20.0
    warnings: list[str] = []
    if not opposed:
        raise ValueError(
            f"Door hooks are {delta:.0f} deg apart. Turn rotation on, or choose two hooks "
            "that face each other before creating a LEGO join."
        )
    from .authored_module_walkmesh import (
        compile_authored_room_connection_walkmeshes,
        upsert_authored_walkmesh_room_connection,
    )

    updated_project = upsert_authored_walkmesh_room_connection(
        updated_project,
        source_room_resref=source_hook.room_resref,
        source_hook_name=source_hook.door,
        target_room_resref=target_hook.room_resref,
        target_hook_name=target_hook.door,
        connection_source="map_studio_imported_room_snap",
    )
    walkmesh_build = compile_authored_room_connection_walkmeshes(updated_project)
    if not walkmesh_build.ready:
        raise ValueError(" ".join(walkmesh_build.blocking_issues))
    extra = dict(getattr(updated_project, "extra", {}) or {})
    extra["last_walkmesh_build"] = {
        "operation": "snap_imported_rooms_at_doorway",
        "auto_generated": True,
        "portal_count": len(walkmesh_build.portals),
        "midpoint_gaps_m": [float(portal.midpoint_gap) for portal in walkmesh_build.portals],
        "ready": True,
    }
    updated_project = replace(updated_project, extra=extra)
    return RoomSnapResult(
        project=updated_project,
        translation=translation,
        source_hook=source_hook,
        target_hook=target_hook,
        facing_delta_degrees=delta,
        opposed=opposed,
        warnings=tuple(warnings),
        rotation_degrees=rotation_degrees,
    )


__all__ = [
    "RoomDoorHook",
    "RoomSnapResult",
    "authored_room_door_hooks",
    "snap_authored_room_to_room",
    "transform_authored_room",
]
