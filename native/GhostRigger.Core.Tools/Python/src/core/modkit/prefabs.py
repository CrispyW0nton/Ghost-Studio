"""Portable Map Studio selections in module space."""

from __future__ import annotations

from dataclasses import replace
import json
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

from src.core.modules.authored_imported_mesh import (
    ImportedMeshRoomPrimitive, ImportedMeshSurface, authored_room_uses_unresolved_stock_geometry,
    imported_mesh_primitive_from_payload, imported_mesh_primitive_payload,
)
from src.core.modules.authored_module_kmap_bridge import _placement, _placement_payload
from src.core.modules.authored_module_objects import (
    AuthoredGameplayPlacement, camera_heading_degrees, camera_orientation_for_heading,
)
from src.core.modules.authored_module_placements import authored_gameplay_placement_id, new_authored_gameplay_instance_id
from src.core.modules.authored_module_project import AuthoredModuleProject, AuthoredRoomSpec, compile_authored_room_spec
from src.core.modules.authored_module_walkmesh import resolve_room_wok_module_offset
from src.core.modules.authored_room_composition import AuthoredRoomComposition

Vec3 = tuple[float, float, float]
PREFAB_SCHEMA = "ghoststudio.world-prefab/1"
PREFAB_MIME = "application/x-ghoststudio-world-placements+json"
PLACEMENT_FIELDS = {
    "placeable": "placeables", "creature": "creatures", "door": "doors", "trigger": "triggers",
    "encounter": "encounters", "sound": "sounds", "camera": "cameras", "store": "stores", "waypoint": "waypoints",
}


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return a[0] - b[0], a[1] - b[1], a[2] - b[2]


def _add(a: Vec3, b: Vec3) -> Vec3:
    return a[0] + b[0], a[1] + b[1], a[2] + b[2]


def prefab_vector(value: object) -> Vec3:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError("Expected three coordinates.")
    x, y, z = (float(component) for component in value)
    if not all(math.isfinite(component) for component in (x, y, z)):
        raise ValueError("Coordinates must be finite.")
    return x, y, z


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]


def _unit(v: Vec3) -> Vec3:
    length = math.hypot(*v)
    if length < 1e-8:
        raise ValueError("Surface normal has zero length.")
    return v[0] / length, v[1] / length, v[2] / length


def _basis(yaw: float, normal: Vec3):
    up = _unit(normal)
    c, s = math.cos(yaw), math.sin(yaw)
    heading = (c, s, 0.0)
    left = _cross(up, heading)
    if math.hypot(*left) < 1e-8:
        left = _cross(up, (-s, c, 0.0))
    left = _unit(left)
    forward = _cross(left, up)

    def rotate(v: Vec3, scale: float = 1.0) -> Vec3:
        x, y, z = v
        return tuple(scale * (x * a + y * b + z * d) for a, b, d in zip(forward, left, up))

    return rotate


def static_room_mesh(room: AuthoredRoomSpec) -> ImportedMeshRoomPrimitive:
    """Take a static editable snapshot in render-room local coordinates."""
    if authored_room_uses_unresolved_stock_geometry(room):
        raise ValueError(f"Convert {room.room_resref} to editable room geometry first.")
    primitive = room.primitive
    if isinstance(primitive, ImportedMeshRoomPrimitive):
        surfaces, wok = primitive.surfaces, primitive.wok
    else:
        geometry = compile_authored_room_spec(room, audit_imported_topology=False)
        surfaces = tuple(
            ImportedMeshSurface(
                mesh.name, mesh.texture, mesh.vertices, mesh.faces, uvs=mesh.uvs,
                normals=mesh.normals, diffuse=mesh.diffuse, ambient=mesh.ambient,
            )
            for mesh in (geometry.room_mesh, *geometry.helper_meshes) if mesh.vertices and mesh.faces
        )
        wok = geometry.wok
    if not surfaces:
        raise ValueError(f"Room {room.room_resref} has no authored render mesh.")
    if wok is not None:
        offset, _ = resolve_room_wok_module_offset(room, wok)
        correction = _sub(offset, room.position)
        wok = replace(
            wok, raw=None, verts=[_add(v, correction) for v in wok.verts],
            faces=[replace(face, trans1=-1, trans2=-1, trans3=-1, surface=4 if face.surface == 18 else face.surface)
                   for face in wok.faces],
            relative_hook1=(0.0, 0.0, 0.0), relative_hook2=(0.0, 0.0, 0.0),
            absolute_hook1=(0.0, 0.0, 0.0), absolute_hook2=(0.0, 0.0, 0.0),
            position=(0.0, 0.0, 0.0),
        )
    metadata = {"wok_coordinate_space": "room_local"}
    if wok is None or not wok.faces:
        metadata["visual_only"] = True
    return ImportedMeshRoomPrimitive(room.room_resref, surfaces, wok=wok, metadata=metadata)


def capture_prefab(
    project: AuthoredModuleProject, name: str, selected_ids: tuple[str, ...],
    room_names: tuple[str, ...] = (), primitives: tuple[tuple[str, str], ...] = (),
) -> dict:
    """Capture selected rows at offsets from the first selected position."""
    selected = set(selected_ids)
    fields = {}
    provenance = {}
    source_provenance = project.placements.metadata.get("instance_provenance", {})
    behavior = project.placements.metadata.get("creature_behaviors", {})
    placement_positions = []
    for kind, field in PLACEMENT_FIELDS.items():
        items = []
        for index, item in enumerate(getattr(project.placements, field)):
            row_id = authored_gameplay_placement_id(kind, item.instance_id or index)
            if row_id not in selected:
                continue
            if kind == "creature" and row_id in behavior:
                raise ValueError("Select creatures that use an existing template. This creature has generated behavior resources.")
            items.append(item)
            placement_positions.append(item.position)
            if row_id in source_provenance:
                provenance[row_id] = dict(source_provenance[row_id])
        fields[field] = tuple(items)

    rooms = []
    for room in project.rooms:
        room_name = room.normalised_resref()
        if room_name in room_names:
            rooms.append(room)
            continue
        names = {name for owner, name in primitives if owner == room_name}
        if not names:
            continue
        composition = room.primitive
        if not isinstance(composition, AuthoredRoomComposition):
            raise ValueError("Select the whole room to capture an imported or procedural room mesh.")
        # Compile the full room only when the room is selected. For individual
        # primitives the compiler's emitted primitives carry stable editor names.
        from src.core.modules.authored_room_composition import placed_primitive_name

        floor = composition.floor
        floor_name = placed_primitive_name(floor)
        if floor_name not in names:
            from src.core.modules.authored_room_primitives import FloorPrimitive

            floor = FloorPrimitive(width=1.0, depth=1.0, walkable=False)
        chosen = tuple(item for item in composition.primitives if placed_primitive_name(item) in names)
        if floor_name not in names:
            raise ValueError("Select the full room or include its composition floor with selected primitives.")
        rooms.append(replace(room, primitive=replace(composition, floor=floor, primitives=chosen, helper_meshes=())))

    if not placement_positions and not rooms:
        raise ValueError("Select at least one gameplay placement or authored room in Map Studio.")
    origin = placement_positions[0] if placement_positions else rooms[0].position
    placements = AuthoredGameplayPlacement(
        entry_point=project.placements.entry_point, metadata={"instance_provenance": provenance}, **fields,
    )
    payload = _placement_payload(placements, module_root=project.module_root)
    payload.pop("entry_point", None)
    for field in PLACEMENT_FIELDS.values():
        for item in payload[field]:
            item["position"] = _sub(prefab_vector(item["position"]), origin)
    return {
        "schema": PREFAB_SCHEMA, "name": name.strip(), "game": project.game, "module": project.module_root,
        "placements": payload, "rooms": [
            {"offset": _sub(room.position, origin), "primitive": imported_mesh_primitive_payload(static_room_mesh(room))}
            for room in rooms
        ],
    }


def decode_prefab(raw: bytes) -> dict:
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or payload.get("schema") != PREFAB_SCHEMA
            or payload.get("game") not in {"K1", "K2"} or not isinstance(payload.get("name"), str)
            or not isinstance(payload.get("rooms"), list) or not isinstance(payload.get("placements"), dict)):
        raise ValueError("Unsupported World building prefab format.")
    return payload


def write_new_file(path: Path, data: bytes) -> Path:
    """Publish a complete new file and fail if its name is already taken."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete_on_close=False) as temporary:
        temporary.write(data)
        temporary.close()
        os.link(temporary.name, path)
    return path


def save_prefab(directory: Path, data: dict) -> Path:
    slug = re.sub(r"[^a-z0-9]+", "-", data["name"].lower()).strip("-")[:70]
    if not slug:
        raise ValueError("Enter a prefab name containing letters or numbers.")
    content = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return write_new_file(directory / f"{slug}.json", content)


def place_prefab(
    project: AuthoredModuleProject, data: dict, point: Vec3, yaw: float = 0.0, scale: float = 1.0,
    normal: Vec3 = (0.0, 0.0, 1.0),
) -> AuthoredModuleProject:
    if data["game"] != project.game:
        raise ValueError(f"This prefab is for {data['game']}. Open a {data['game']} map to place it.")
    if not math.isfinite(scale) or scale <= 0.0 or not math.isfinite(yaw):
        raise ValueError("Prefab scale must be positive and rotation must be finite.")
    point = prefab_vector(point)
    rotate = _basis(yaw, normal)
    source = _placement(data["placements"], str(data.get("module") or project.module_root))
    metadata = dict(project.placements.metadata)
    provenance = dict(metadata.get("instance_provenance") or {})
    source_provenance = source.metadata.get("instance_provenance") or {}
    fields = {}
    for kind, field in PLACEMENT_FIELDS.items():
        current = getattr(project.placements, field)
        incoming = []
        used_camera_ids = {str(item.camera_id) for item in current} if kind == "camera" else set()
        for item in getattr(source, field):
            instance_id = new_authored_gameplay_instance_id()
            updates = {"instance_id": instance_id, "position": _add(point, rotate(item.position, scale))}
            if hasattr(item, "bearing"):
                updates["bearing"] = math.remainder(item.bearing + yaw, math.tau)
            if kind == "camera":
                camera_id = 1
                while str(camera_id) in used_camera_ids:
                    camera_id += 1
                used_camera_ids.add(str(camera_id))
                updates.update(camera_id=camera_id, orientation=camera_orientation_for_heading(
                    camera_heading_degrees(item.orientation) + math.degrees(yaw)))
            if kind == "trigger":
                updates["geometry"] = tuple(rotate(v, scale) for v in item.geometry)
            if kind in {"door", "trigger"} and item.linked_to_module and item.linked_to_module == data.get("module"):
                updates["linked_to_module"] = project.module_root
            old_id = authored_gameplay_placement_id(kind, item.instance_id)
            if old_id in source_provenance:
                new_id = authored_gameplay_placement_id(kind, instance_id)
                provenance[new_id] = dict(source_provenance[old_id])
            incoming.append(replace(item, **updates))
        fields[field] = current + tuple(incoming)
    metadata["instance_provenance"] = provenance
    rooms = list(project.rooms)
    new_rooms = []
    for row in data["rooms"]:
        room_name = f"wp_{uuid4().hex[:12]}"
        primitive = imported_mesh_primitive_from_payload(row["primitive"], room_name)
        surfaces = tuple(replace(
            surface, vertices=tuple(rotate(v, scale) for v in surface.vertices),
            normals=tuple(rotate(v) for v in surface.normals), mesh_average_point=rotate(surface.mesh_average_point, scale),
        ) for surface in primitive.surfaces)
        wok = primitive.wok
        if wok is not None:
            wok = replace(wok, name=room_name, raw=None, verts=[rotate(v, scale) for v in wok.verts])
        position = _add(point, rotate(prefab_vector(row["offset"]), scale))
        new_rooms.append(AuthoredRoomSpec(room_name, replace(primitive, surfaces=surfaces, wok=wok), position))
    if new_rooms:
        # Standalone placed meshes need visibility from the host room in-game.
        names = tuple(room.room_resref for room in new_rooms)
        existing_names = tuple(room.room_resref for room in rooms)
        notify = existing_names + names
        rooms = [replace(room, visible_rooms=tuple(dict.fromkeys((*room.visible_rooms, *names)))) for room in rooms]
        rooms.extend(replace(room, visible_rooms=tuple(name for name in notify if name != room.room_resref))
                     for room in new_rooms)
    return replace(project, rooms=tuple(rooms), placements=replace(project.placements, metadata=metadata, **fields))
