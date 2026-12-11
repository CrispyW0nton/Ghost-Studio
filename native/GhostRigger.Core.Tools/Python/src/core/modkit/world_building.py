"""Headless generators and authored-document edits for Map Studio world building."""
from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import random
import re
from uuid import uuid4

from pykotor.resource.formats.erf import ERF, ERFType, bytes_erf, read_erf
from pykotor.resource.formats.gff import bytes_gff, read_gff
from pykotor.resource.type import ResourceType

from src.core.level.kmap_model import new_kmap_project
from src.core.level.kmap_serializer import KMapSerializer
from src.core.modkit import prefabs
from src.core.modules.authored_imported_mesh import (
    ImportedMeshRoomPrimitive, ImportedMeshSurface, authored_room_uses_unresolved_stock_geometry,
)
from src.core.modules.authored_module_export import _import_source_capsule_resources, _preserved_stock_resource
from src.core.modules.authored_module_kmap_bridge import authored_project_to_kmap_payload
from src.core.modules.authored_module_metadata import authored_area_metadata
from src.core.modules.authored_module_objects import build_git_gff
from src.core.modules.authored_module_project import AuthoredModuleProject, AuthoredRoomSpec
from src.core.modules.authored_module_walkmesh import (
    _closest_barycentric_xy, combine_authored_module_walkmesh, resolve_room_wok_module_offset,
)
from src.core.modules.authored_terrain_builder import (
    TerrainHeightfieldPrimitive, _replace_height_rows, normalised_terrain_holes,
    validate_terrain_heightfield_primitive,
)
from src.core.modules.authored_walkmesh_surfaces import is_walkable_walkmesh_surface, resolve_walkmesh_surface_id
from src.core.modules.map_studio_curve_guides import add_authored_curve_guide
from src.core.modules.module_format import WOKData

Vec3 = tuple[float, float, float]
GRASS_PROBS = ("prob_ll", "prob_lr", "prob_ul", "prob_ur")
BOOKMARK_KEY = "world_building_camera_bookmarks"
MAX_COPIES = 100
_GIT_LABELS = ("Placeable List", "Creature List", "Door List", "TriggerList", "Encounter List",
               "SoundList", "CameraList", "StoreList", "WaypointList")
_PLACEMENT_EDIT_KEYS = ("last_gameplay_placement", "last_gameplay_placement_transform",
                        "last_gameplay_placement_rename", "last_gameplay_placement_duplicate",
                        "last_gameplay_placement_remove", "last_creature_behavior_update")


def _resref(text: str, *, empty: bool = False) -> str:
    value = text.strip().lower()
    if not value and empty:
        return value
    if not re.fullmatch(r"[a-z0-9_]{1,16}", value):
        raise ValueError("Use a KOTOR resref of 1–16 letters, digits or underscores.")
    return value


def _positive(value: float, title: str) -> float:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{title} must be finite and positive.")
    return value


def _replace_stock_resource(project: AuthoredModuleProject, kind: str, raw: bytes) -> AuthoredModuleProject:
    extra = dict(project.extra)
    records = dict(extra.get("stock_resources") or {})
    records[kind] = {**records.get(kind, {}), "encoding": "base64", "restype": kind,
                     "data": base64.b64encode(raw).decode("ascii"), "size": len(raw),
                     "sha256": hashlib.sha256(raw).hexdigest()}
    extra["stock_resources"] = records
    return replace(project, extra=extra)


def _place_one(project: AuthoredModuleProject, data: dict, point: Vec3, yaw: float, scale: float,
               normal: Vec3) -> AuthoredModuleProject:
    updated = prefabs.place_prefab(project, data, point, yaw, scale, normal)
    rooms = list(updated.rooms)
    for i in range(len(project.rooms), len(rooms)):
        room = rooms[i]
        # The prefab contract predates the optional AuthoredRoomSpec composition
        # slot; its translation arrives in that slot rather than position.
        if isinstance(room.composition, tuple):
            room = replace(room, composition=None, position=prefabs.prefab_vector(room.composition))
        primitive = room.primitive
        if primitive.wok is None and primitive.metadata.get("visual_only"):
            primitive = replace(primitive, wok=WOKData(name=room.room_resref))
        rooms[i] = replace(room, primitive=replace(primitive, game=project.game))
    return replace(updated, rooms=tuple(rooms))


def _finish_placement_batch(original: AuthoredModuleProject, updated: AuthoredModuleProject) -> AuthoredModuleProject:
    fields = {field: getattr(updated.placements, field)[len(getattr(original.placements, field)):]
              for field in prefabs.PLACEMENT_FIELDS.values()}
    if not any(fields.values()):
        return updated
    raw = _preserved_stock_resource(original, "git")
    if raw and not any(original.extra.get(key) for key in _PLACEMENT_EDIT_KEYS):
        # Append only newly authored rows; existing GIT fields/structs and
        # order survive, rather than replacing the stock placement lists.
        delta = replace(updated.placements, **fields)
        candidate = build_git_gff(delta, game=updated.game)
        source = read_gff(raw)
        for label in _GIT_LABELS:
            incoming = candidate.root.get(label)
            if not len(incoming):
                continue
            if label in source.root:
                existing = source.root.get(label)
                for item in incoming:
                    existing.append(item)
            else:
                source.root.set_list(label, incoming)
        return _replace_stock_resource(updated, "git", bytes_gff(source))
    # Match the existing export contract when the authored GIT is already
    # edited or when this is a new (not imported) module.
    return replace(updated, extra={**updated.extra, "last_gameplay_placement": {"source": "world_building"}})


def place_instance(project: AuthoredModuleProject, data: dict, point: Vec3, yaw: float = 0.,
                   scale: float = 1., normal: Vec3 = (0., 0., 1.)) -> AuthoredModuleProject:
    return _finish_placement_batch(project, _place_one(project, data, point, yaw, scale, normal))


def _surface_at(wok: WOKData, point: Vec3) -> tuple[Vec3, Vec3] | None:
    """Sample the nearest walkable floor vertically at the requested XY."""
    best = None
    for face in wok.faces:
        if not is_walkable_walkmesh_surface(face.surface):
            continue
        a, b, c = (wok.verts[index] for index in (face.v1, face.v2, face.v3))
        weights, inside = _closest_barycentric_xy(point[:2], a, b, c)
        if not inside:
            continue
        z = sum(v[2] * weight for v, weight in zip((a, b, c), weights))
        normal = prefabs._cross(prefabs._sub(b, a), prefabs._sub(c, a))
        if math.hypot(*normal) < 1e-8 or abs(normal[2]) < 1e-8:
            continue
        if normal[2] < 0:
            normal = tuple(-v for v in normal)
        difference = abs(z - point[2])
        if best is None or difference < best[0]:
            best = difference, (point[0], point[1], z), normal
    return (best[1], best[2]) if best else None


def scatter(project: AuthoredModuleProject, data: dict, center: Vec3, radius: float, count: int,
            seed: int, yaw: float = 0., scale: float = 1., yaw_jitter: float = 0.,
            scale_jitter: float = 0., align: bool = False) -> AuthoredModuleProject:
    center = prefabs.prefab_vector(center)
    _positive(radius, "Radius")
    if not 1 <= count <= MAX_COPIES or not 0 <= scale_jitter < 1:
        raise ValueError("Scatter needs 1–100 copies and scale jitter below 100%.")
    wok = combine_authored_module_walkmesh(project).wok
    rng = random.Random(seed)
    result, placed = project, 0
    for _ in range(max(32, count * 8)):
        angle, distance = rng.uniform(0, math.tau), radius * math.sqrt(rng.random())
        point = center[0] + distance * math.cos(angle), center[1] + distance * math.sin(angle), center[2]
        hit = _surface_at(wok, point)
        heading = yaw + rng.uniform(-yaw_jitter, yaw_jitter)
        size = scale * (1 + rng.uniform(-scale_jitter, scale_jitter))
        if hit is not None:
            point, normal = hit
            result = _place_one(result, data, point, heading, size, normal if align else (0., 0., 1.))
            placed += 1
            if placed == count:
                break
    if placed != count:
        raise ValueError(f"Only found {placed} of {count} walkable samples. Move the center or reduce the count/radius.")
    return _finish_placement_batch(project, result)


def path_points(points) -> tuple[Vec3, ...]:
    result = []
    for value in points:
        point = prefabs.prefab_vector(value)
        if not result or math.dist(result[-1], point) > 1e-5:
            result.append(point)
    if len(result) < 2:
        raise ValueError("A path needs two distinct points.")
    if any(math.dist(a[:2], b[:2]) < 1e-5 for a, b in zip(result, result[1:])):
        raise ValueError("Spline segments must have non-zero horizontal length.")
    return tuple(result)


def _segments(points: tuple[Vec3, ...]):
    return [(a, b, math.dist(a, b), math.atan2(b[1]-a[1], b[0]-a[0])) for a, b in zip(points, points[1:])]


def repeat_path(project: AuthoredModuleProject, data: dict, points, spacing: float, yaw: float = 0.,
                scale: float = 1.) -> AuthoredModuleProject:
    _positive(spacing, "Spacing")
    path = path_points(points)
    segments = _segments(path)
    total = sum(length for _a, _b, length, _heading in segments)
    count = int(total / spacing) + 1
    if count > MAX_COPIES:
        raise ValueError("Increase spacing: a single repeat command supports up to 100 copies.")
    result, offset, index = project, 0., 0
    for n in range(count):
        distance = n * spacing
        while index < len(segments) - 1 and distance >= offset + segments[index][2]:
            offset += segments[index][2]
            index += 1
        a, b, length, heading = segments[index]
        t = (distance - offset) / length
        point = tuple(x + (y-x)*t for x, y in zip(a, b))
        result = _place_one(result, data, point, heading + yaw, scale, (0., 0., 1.))
    result = _finish_placement_batch(project, result)
    return add_authored_curve_guide(result, name="prop_path", points=path, purpose="prop_path")


def _triangle_crosses_patch(corners: tuple[Vec3, ...], left: float, right: float,
                            bottom: float, top: float) -> bool:
    # The box axes are checked by the caller. Test the three inward triangle normals.
    for a, b in zip(corners, (*corners[1:], corners[0])):
        dx, dy = b[0]-a[0], b[1]-a[1]
        x, y = (left if dy > 0 else right), (top if dx > 0 else bottom)
        if dx * (y-a[1]) - dy * (x-a[0]) < 0:
            return False
    return True


def _grade_ribbon_terrain(
    project: AuthoredModuleProject, vertices: list[Vec3], faces: list[tuple[int, int, int]],
    width: float, depth: float, bank_slope: float,
) -> AuthoredModuleProject:
    """Sample the ribbon's module-space footprint on the existing heightfields."""
    bank_rise = math.tan(math.radians(bank_slope)) if depth else 0.0
    bank_run = depth / bank_rise if depth else 0.0
    if bank_run > width / 2:
        raise ValueError("The river is too narrow for this depth and bank slope. Widen it, reduce depth, or steepen the banks.")

    triangles = []
    for face in faces:
        corners = tuple(vertices[i] for i in face)
        xs, ys, _ = zip(*corners)
        triangles.append((corners, tuple(i % 2 for i in face), min(xs), max(xs), min(ys), max(ys)))

    rooms = list(project.rooms)
    found_patch = found_samples = False
    operation = "river_carve" if depth else "road_grade"
    for index, room in enumerate(rooms):
        terrain = room.primitive
        if not isinstance(terrain, TerrainHeightfieldPrimitive):
            continue
        ox, oy, oz = room.position
        left, bottom = ox - terrain.width / 2, oy - terrain.depth / 2
        right, top = left + terrain.width, bottom + terrain.depth
        overlapping = [tri for tri in triangles if tri[2] <= right and tri[3] >= left
                       and tri[4] <= top and tri[5] >= bottom
                       and _triangle_crosses_patch(tri[0], left, right, bottom, top)]
        if not overlapping:
            continue
        found_patch = True
        check = validate_terrain_heightfield_primitive(terrain)
        if not check.ok:
            raise ValueError(f"Terrain patch {room.room_resref}: " + ". ".join(check.blocking_issues))
        dx, dy = terrain.width / (check.column_count - 1), terrain.depth / (check.row_count - 1)
        holes = set(normalised_terrain_holes(terrain.holes, row_count=check.row_count,
                                              column_count=check.column_count))
        targets: dict[tuple[int, int], float] = {}
        for corners, across, x0, x1, y0, y1 in overlapping:
            for row in range(max(0, math.ceil((y0-bottom)/dy - 1e-8)),
                             min(check.row_count, math.floor((y1-bottom)/dy + 1e-8) + 1)):
                for col in range(max(0, math.ceil((x0-left)/dx - 1e-8)),
                                 min(check.column_count, math.floor((x1-left)/dx + 1e-8) + 1)):
                    weights, inside = _closest_barycentric_xy((left + col*dx, bottom + row*dy), *corners)
                    if not inside or (holes and not any(
                        (r, c) not in holes
                        for r in range(max(0, row-1), min(row+1, check.row_count-1))
                        for c in range(max(0, col-1), min(col+1, check.column_count-1))
                    )):
                        continue
                    grade = sum(w * corner[2] for w, corner in zip(weights, corners)) - oz
                    if depth:
                        u = sum(w * side for w, side in zip(weights, across))
                        edge_distance = max(0.0, min(u, 1-u) * width)
                        bed = grade - min(depth, edge_distance * bank_rise)
                        targets[row, col] = min(targets.get((row, col), terrain.heights[row][col]), bed)
                    else:
                        targets.setdefault((row, col), grade)
        if not targets:
            continue
        found_samples = True
        rows = [list(row) for row in terrain.heights]
        for (row, col), height in targets.items():
            rows[row][col] = height
        if (heights := tuple(map(tuple, rows))) != terrain.heights:
            updated = _replace_height_rows(terrain, heights, operation=operation)
            if holes:
                check = validate_terrain_heightfield_primitive(updated)
                if not check.ok:
                    raise ValueError(f"Terrain patch {room.room_resref}: " + ". ".join(check.blocking_issues))
            rooms[index] = replace(room, primitive=updated,
                                   metadata={**room.metadata, "last_operation": operation})
    if not found_samples:
        if not found_patch:
            raise ValueError("No authored terrain patch lies beneath this spline.")
        raise ValueError("The spline covers no editable terrain samples. Try a wider spline or a denser terrain patch.")
    return replace(project, rooms=tuple(rooms))


def ribbon(project: AuthoredModuleProject, points, width: float, texture: str,
           *, river: bool = False, carve_depth: float | None = None, bank_slope: float = 45.0,
           flatten_terrain: bool = False) -> AuthoredModuleProject:
    """Create a UV-mapped ribbon, optionally grading the authored terrain below it."""
    path = path_points(points)
    _positive(width, "Width")
    texture = _resref(texture)
    segments = _segments(path)
    left = [(-math.sin(heading), math.cos(heading)) for _a, _b, _length, heading in segments]
    origin = path[0]
    vertices, uvs, faces = [], [], []
    distance = 0.
    for i, point in enumerate(path):
        if i:
            distance += segments[i-1][2]
        if i == 0 or i == len(path) - 1:
            direction = left[0] if i == 0 else left[-1]
            offset = tuple(value * width / 2 for value in direction)
        else:
            a, b = left[i-1], left[i]
            dot = sum(x*y for x, y in zip(a, b))
            if dot < -.8:
                raise ValueError("Spline contains a reversal or very sharp corner. Add intermediate points.")
            miter = 1 + dot
            offset = tuple((x+y) * width / (2*miter) for x, y in zip(a, b))
        # A tiny offset prevents z-fighting against the underlying terrain.
        for sign, u in ((1, 0.), (-1, 1.)):
            vertices.append((point[0]-origin[0]+sign*offset[0],
                             point[1]-origin[1]+sign*offset[1], point[2]-origin[2]+.02))
            uvs.append((u, distance / width))
        if i:
            k = 2*i - 2
            faces.extend(((k, k+1, k+2), (k+1, k+3, k+2)))
    # Reject folded/inverted ribbon triangles at corners narrower than the
    # requested width. Do not silently emit an unusable topology.
    for a, b, c in faces:
        normal = prefabs._cross(prefabs._sub(vertices[b], vertices[a]), prefabs._sub(vertices[c], vertices[a]))
        if normal[2] < 1e-8:
            raise ValueError("Ribbon folds at this width; narrow it or space curve points farther apart.")
    if river and carve_depth is not None:
        _positive(carve_depth, "River depth")
        if not 0 < bank_slope < 90:
            raise ValueError("Bank slope must be between 0 and 90 degrees.")
    if (river and carve_depth is not None) or (not river and flatten_terrain):
        # The ribbon is lifted for rendering. Use the unlifted module-space
        # grade so road terrain and the decorative mesh stay distinct.
        footprint = [(x + origin[0], y + origin[1], path[i//2][2]) for i, (x, y, _z) in enumerate(vertices)]
        project = _grade_ribbon_terrain(project, footprint, faces, width,
                                        carve_depth if river else 0.0, bank_slope)
    name = f"{'river' if river else 'road'}_{uuid4().hex[:9]}"
    surface = ImportedMeshSurface(name, texture, tuple(vertices), tuple(faces), uvs=tuple(uvs), has_shadow=not river)
    primitive = ImportedMeshRoomPrimitive(name, (surface,), game=project.game, wok=WOKData(name=name),
                                          metadata={"visual_only": True, "wok_coordinate_space": "room_local"})
    rooms = tuple(replace(room, visible_rooms=tuple(dict.fromkeys((*room.visible_rooms, name)))) for room in project.rooms)
    room = AuthoredRoomSpec(name, primitive, position=origin, visible_rooms=tuple(r.room_resref for r in rooms))
    updated = replace(project, rooms=(*rooms, room))
    return add_authored_curve_guide(updated, name=name, points=path, purpose="river" if river else "road")


def grass_settings(project: AuthoredModuleProject) -> dict:
    area = authored_area_metadata(project.metadata)
    values = {"texture": area.grass_texture, "density": area.grass_density, "quad_size": area.grass_quad_size,
              "ambient": "000000", "diffuse": "000000", **{key: getattr(area, f"grass_{key}") for key in GRASS_PROBS}}
    raw = _preserved_stock_resource(project, "are")
    if raw:
        root = read_gff(raw).root
        for key, field in (("ambient", "Grass_Ambient"), ("diffuse", "Grass_Diffuse")):
            values[key] = f"{int(root.acquire(field, 0)) & 0xffffff:06X}"
    return values


def set_grass(project: AuthoredModuleProject, values: dict) -> AuthoredModuleProject:
    grass = {"texture": _resref(values["texture"], empty=True), "source": "map_studio:world_building"}
    for key in ("density", "quad_size", *GRASS_PROBS):
        value = float(values[key])
        if not math.isfinite(value) or value < 0 or (key in GRASS_PROBS and value > 1):
            raise ValueError(f"Grass {key} must be a finite non-negative value (probabilities: 0–1).")
        grass[key] = value
    colors = {}
    for key in ("ambient", "diffuse"):
        text = str(values[key]).strip().removeprefix("#")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", text):
            raise ValueError("Grass colors must be six hexadecimal RGB digits.")
        colors[key] = int(text, 16)
    raw = _preserved_stock_resource(project, "are")
    if not raw and any(colors.values()):
        raise ValueError("Custom grass colors require a preserved stock ARE; new AREs currently export black grass colors.")
    metadata = dict(project.metadata.metadata)
    area = dict(metadata.get("area") or (metadata.get("are") or {}).get("area") or {})
    previous = authored_area_metadata(project.metadata)
    if not area:
        area = dict(fog_color=previous.fog_color, fog_near=previous.fog_near, fog_far=previous.fog_far,
                    sun_fog_on=previous.sun_fog_on)
    area["grass"] = {**dict(area.get("grass") or {}), **grass}
    metadata["area"] = area
    result = replace(project, metadata=replace(project.metadata, metadata=metadata))
    if raw:
        source = read_gff(raw)
        source.root.set_resref("Grass_TexName", grass["texture"])
        for key, label in (("density", "Grass_Density"), ("quad_size", "Grass_QuadSize"),
                           *zip(GRASS_PROBS, ("Grass_Prob_LL", "Grass_Prob_LR", "Grass_Prob_UL", "Grass_Prob_UR"))):
            source.root.set_single(label, grass[key])
        for key, label in (("ambient", "Grass_Ambient"), ("diffuse", "Grass_Diffuse")):
            source.root.set_uint32(label, colors[key])
        result = _replace_stock_resource(result, "are", bytes_gff(source))
    return result


def paint_grass(project: AuthoredModuleProject, room_name: str, point: Vec3, radius: float) -> AuthoredModuleProject:
    """Paint a radius on editable WOK faces; only walkable materials change."""
    point = prefabs.prefab_vector(point)
    _positive(radius, "Brush radius")
    room = next((room for room in project.rooms if room.normalised_resref() == room_name.lower()), None)
    if room is None or not isinstance(room.primitive, ImportedMeshRoomPrimitive):
        raise ValueError("Radius painting requires an editable imported room WOK. Use the existing room surface tool for primitive terrain.")
    if authored_room_uses_unresolved_stock_geometry(room) or room.primitive.wok is None:
        raise ValueError("Convert the room to editable geometry with its WOK before painting.")
    wok = room.primitive.wok
    offset, _ = resolve_room_wok_module_offset(room, wok)
    local = prefabs._sub(point, offset)
    material = resolve_walkmesh_surface_id("grass")
    faces = []
    for face in wok.faces:
        if is_walkable_walkmesh_surface(face.surface) and face.surface != material:
            a, b, c = (wok.verts[index] for index in (face.v1, face.v2, face.v3))
            weights, _inside = _closest_barycentric_xy(local[:2], a, b, c)
            closest = tuple(sum(v[axis]*w for v, w in zip((a, b, c), weights)) for axis in range(3))
            if math.dist(local, closest) <= radius:
                face = replace(face, surface=material)
        faces.append(face)
    if faces == wok.faces:
        return project
    updated = replace(room, primitive=replace(room.primitive, wok=replace(wok, faces=faces, raw=None)))
    return replace(project, rooms=tuple(updated if item is room else item for item in project.rooms))


def store_camera(project, slot: int, camera) -> None:
    if not 1 <= slot <= 9:
        raise ValueError("Camera slot must be 1–9.")
    values = {"azimuth": float(camera.azimuth), "elevation": float(camera.elevation),
              "distance": _positive(float(camera.distance), "Camera distance"),
              "target": prefabs.prefab_vector(camera.target), "fov": float(camera.fov)}
    if not all(math.isfinite(values[k]) for k in ("azimuth", "elevation", "fov")):
        raise ValueError("Camera values must be finite.")
    project.extra_sections[BOOKMARK_KEY] = {**project.extra_sections.get(BOOKMARK_KEY, {}), str(slot): values}
    project.dirty = True


def recall_camera(project, slot: int, camera) -> None:
    values = project.extra_sections.get(BOOKMARK_KEY, {}).get(str(slot))
    if not values:
        raise ValueError(f"View {slot} has not been saved.")
    target = prefabs.prefab_vector(values["target"])
    azimuth, elevation, distance, fov = (float(values[key]) for key in ("azimuth", "elevation", "distance", "fov"))
    if not all(math.isfinite(value) for value in (azimuth, elevation, distance, fov)) or distance <= 0 or not 0 < fov < 180:
        raise ValueError("Invalid saved camera.")
    camera.azimuth, camera.elevation, camera.distance, camera.fov = azimuth, elevation, distance, fov
    camera.target = list(target)


def validate_clone_path(path: Path) -> None:
    if path.suffix.lower() != ".kmap" or path.exists():
        raise ValueError("Choose a new .kmap filename; existing files will not be overwritten.")
    if any((parent / "chitin.key").exists() or parent.name.lower() in {"saves", "savegame"} for parent in path.resolve().parents):
        raise ValueError("Choose a project folder outside game installations and saves.")


def clone_stock_kmap(project: AuthoredModuleProject, name: str, path: Path) -> Path:
    """Produce a separate KMAP with stock binary fields preserved and local area routing renamed."""
    validate_clone_path(path)
    name = _resref(name)
    if name == project.module_root:
        raise ValueError("The clone needs a different resref.")
    if project.extra.get("imported_from") != "stock_module" or not all(_preserved_stock_resource(project, kind) for kind in ("are", "git", "ifo")):
        raise ValueError("Import a stock module first.")
    if any(project.extra.get(key) for key in _PLACEMENT_EDIT_KEYS):
        raise ValueError("Clone an unmodified stock import before editing gameplay placements.")
    originals = {str(value).lower() for value in (project.module_root, project.placements.entry_point.area_resref,
                                                 project.extra.get("source_area_resref") or "")}
    originals.discard("")
    entry = replace(project.placements.entry_point, area_resref=name)
    fields = {field: tuple(replace(item, linked_to_module=name) if item.linked_to_module.lower() in originals else item
                           for item in getattr(project.placements, field)) for field in ("doors", "triggers")}
    md = replace(project.metadata, module_root=name, display_name=f"{name} (clone)",
                 tag=name if project.metadata.tag.lower() in originals else project.metadata.tag)
    clone = replace(project, metadata=md, placements=replace(project.placements, entry_point=entry, **fields))
    for kind in ("are", "git", "ifo"):
        source = read_gff(_preserved_stock_resource(project, kind))
        root = source.root
        if kind == "ifo":
            root.set_resref("Mod_Entry_Area", name)
            area_rows = tuple(root.acquire("Mod_Area_list", ()))
            if len(area_rows) != 1 or str(area_rows[0].acquire("Area_Name", "")).lower() not in originals:
                raise ValueError("This single-area clone tool cannot safely rename a multi-area or inconsistent IFO.")
            area_rows[0].set_resref("Area_Name", name)
            if "Mod_Tag" in root and str(root.get("Mod_Tag")).lower() in originals:
                root.set_string("Mod_Tag", name)
        elif kind == "are":
            if "Tag" in root and str(root.get("Tag")).lower() in originals:
                root.set_string("Tag", name)
        else:
            for label in ("Door List", "TriggerList"):
                for row in root.acquire(label, ()):
                    if str(row.acquire("LinkedToModule", "")).lower() in originals:
                        row.set_resref("LinkedToModule", name)
        clone = _replace_stock_resource(clone, kind, bytes_gff(source))
    # Use a renamed capsule as the new KMAP's source layer. Otherwise the
    # existing exporter would overlay the old ARE/GIT/PTH keys into the clone.
    mod_path = path.resolve().with_name(f"{name}.mod")
    if mod_path.exists():
        raise ValueError(f"Source capsule {mod_path.name} already exists.")
    resources, issues, _source, _layers = _import_source_capsule_resources(project)
    if issues:
        raise ValueError("; ".join(issues))
    if not resources:
        raise ValueError("The stock source capsule is unavailable.")
    renamed = {}
    area_types = {"are", "git", "pth", "lyt", "vis"}
    for (resref, kind), raw in resources.items():
        key = (name if resref in originals and kind in area_types else resref, kind)
        if key in renamed and renamed[key] != raw:
            raise ValueError(f"Cloning would collide at {key[0]}.{key[1]}.")
        renamed[key] = raw
    for kind in (*sorted(area_types), "ifo"):
        raw = _preserved_stock_resource(clone, kind)
        if raw:
            key = ("module" if kind == "ifo" else name, kind)
            renamed[key] = raw
    archive = ERF(ERFType.MOD)
    for (resref, kind), raw in sorted(renamed.items()):
        archive.set_data(resref, ResourceType.from_extension(kind), raw)
    mod_bytes = bytes(bytes_erf(archive, ResourceType.MOD))
    decoded = read_erf(mod_bytes)
    if any(bytes(decoded.get(resref, ResourceType.from_extension(kind)) or b"") != raw
           for (resref, kind), raw in renamed.items()):
        raise ValueError("Cloned capsule failed byte readback.")
    metadata = {**clone.metadata.metadata, "source_rim": str(mod_path), "original_entry_area": name}
    extra = {**clone.extra, "world_clone_source": project.module_root, "import_source": str(mod_path),
             "source_area_resref": name}
    clone = replace(clone, metadata=replace(clone.metadata, metadata=metadata), extra=extra)
    document = new_kmap_project(name=name, game=project.game)
    document.extra_sections["authored_module"] = authored_project_to_kmap_payload(clone)
    raw = (json.dumps(KMapSerializer.to_dict(document), indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    prefabs.write_new_file(mod_path, mod_bytes)
    try:
        return prefabs.write_new_file(path, raw)
    except Exception:
        # Only roll back the source capsule published by this operation.
        if mod_path.read_bytes() == mod_bytes:
            mod_path.unlink()
        raise
