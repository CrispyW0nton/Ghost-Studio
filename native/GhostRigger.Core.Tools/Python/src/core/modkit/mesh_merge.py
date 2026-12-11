"""Non-destructive, in-memory batching of compatible static Odyssey trimeshes."""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Iterable

from src.core.geometry.model_data import KotorModel, ModelNode, NodeFlags, _quat_rotate
from src.core.geometry.vertex_space import VertexSpace
from src.core.mdl.mdl_writer import MDL_MAX_VERTICES_PER_NODE

# The writer enforces a stricter signed-index vertex limit than the format's
# nominal unsigned 16-bit ceiling. Never produce a mesh it cannot serialize.
MAX_VERTICES = min(65_535, MDL_MAX_VERTICES_PER_NODE)
MAX_FACES = 21_845
_CHANNELS = ("normals", "tangents", "uvs", "uvs_lm")
_FACE_CHANNELS = ("face_mats", "face_surface_mats")
_MATERIALS = (
    "texture", "lightmap", "bump_map", "diffuse", "ambient", "specular", "shininess",
    "alpha", "has_shadow", "render", "selfillum", "transparency_hint", "has_lightmap",
    "beaming", "background_geometry", "rotate_texture", "animate_uv", "uv_dir_x",
    "uv_dir_y", "uv_jitter", "uv_jitter_speed", "tex_count", "texture_names",
    "dirt_enabled", "dirt_texture", "dirt_coord_space", "hide_in_holograms", "mesh_unknown0",
    "mdx_tangent_space", "_gr_raw_tex_count",
) + tuple(name for name in ModelNode.__dataclass_fields__ if name.startswith("txi_"))


@dataclass(frozen=True)
class MergeGroup:
    survivor: str
    sources: tuple[str, ...]
    vertices: int
    triangles: int


@dataclass(frozen=True)
class MergeReport:
    model: KotorModel
    draw_calls_before: int
    draw_calls_after: int
    groups: tuple[MergeGroup, ...]
    skipped: dict[str, str]
    triangles_before: int
    triangles_after: int


def _rendered(node: ModelNode) -> bool:
    return bool(node.is_mesh and node.render and not node.is_aabb and node.faces)


def _calls(model: KotorModel) -> int:
    total = 0
    for node in model.mesh_nodes():
        if _rendered(node):
            batches = getattr(node, "mesh_indices_counts", [])
            total += len(batches) if batches and sum(batches) == len(node.faces) * 3 else 1
    return total


def _triangles(model: KotorModel) -> int:
    return sum(len(getattr(node, "faces", ())) for node in model.all_nodes())


def _freeze(value):
    if isinstance(value, list) or isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, dict):
        return tuple(sorted((key, _freeze(item)) for key, item in value.items()))
    return value


def _material_key(node: ModelNode) -> tuple:
    # Matching the textures alone is insufficient for alpha, lightmap use,
    # shadow flags, differently coloured meshes or multi-material face slots.
    values = []
    for name in _MATERIALS:
        value = getattr(node, name, None)
        if name in ("texture", "lightmap", "bump_map"):
            value = str(value or "").casefold()
        elif name == "texture_names":
            value = tuple(str(item).casefold() for item in value or ())
        values.append(_freeze(value))
    values += [bool(getattr(node, name)) for name in (*_CHANNELS, *_FACE_CHANNELS)]
    values += [tuple(_freeze(ctrl) for ctrl in node.controllers if ctrl.get("type") not in (8, 20, 36))]
    return tuple(values)


def _animation_names(model: KotorModel) -> tuple[set[str], set[str]]:
    referenced, moving = set(), set()
    stack = [node for animation in model.animations for node in animation.nodes]
    seen = set()
    while stack:
        node = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        name = node.name.casefold()
        referenced.add(name)
        if node.controllers:
            moving.add(name)
        stack.extend(node.children)
    return referenced, moving


def _transform_problem(node: ModelNode, moving: set[str]) -> str:
    current = node
    seen = set()
    while current is not None:
        if id(current) in seen:
            return "Cyclic hierarchy"
        seen.add(id(current))
        if current.name.casefold() in moving:
            return "Animated node or ancestor"
        for ctrl in current.controllers:
            if len(ctrl.get("times", [])) > 1 or len(ctrl.get("values", [])) > 1:
                return "Keyframed node or ancestor"
            if ctrl.get("type") == 36:
                if any(abs(value - 1.0) > 1e-6 for row in ctrl.get("values", []) for value in row):
                    return "Non-unit scale controller"
        current = current.parent
    return ""


def _reason(node: ModelNode, model: KotorModel, referenced: set[str],
            moving: set[str], protected: set[str], names: Counter) -> str:
    name = node.name.casefold()
    if int(getattr(node, "flags", 0)) & ~int(NodeFlags.HEADER | NodeFlags.MESH) or not getattr(node, "is_mesh", False):
        return "Not a static trimesh"
    if node is model.root_node or node.parent is None or node.children:
        return "Root or hierarchy-bearing mesh"
    if name in protected or names[name] != 1 or name in referenced:
        return "Named attachment, skin or animation reference"
    if model.supermodel.strip().casefold() not in ("", "null", "none"):
        return "Inherited animation cannot be proven static"
    problem = _transform_problem(node, moving)
    if problem:
        return problem
    if not _rendered(node) or node.skin_data or node.dangly_constraints:
        return "Not a rendered static mesh"
    if (node.animate_uv or node.beaming or node.rotate_texture or node.alpha < 0.999999
            or node.transparency_hint or node.txi_blending or node.txi_proceduretype):
        return "Animated UV or order-sensitive rendering"
    if node.vertex_space not in (VertexSpace.NODE_LOCAL, VertexSpace.WORLD):
        return "Unknown or walkmesh coordinate space"
    if len(node.vertices) > MAX_VERTICES or len(node.faces) > MAX_FACES:
        return "Already exceeds merge batch limits"
    if not node.vertices or any(len(face) != 3 or any(not 0 <= index < len(node.vertices) for index in face)
                                for face in node.faces):
        return "Invalid triangle indices"
    if node.face_uvs and node.face_uvs != node.faces:
        return "Separate UV indices need seam expansion before binary merge"
    if node.uvs_2 or node.uvs_3:
        return "Extra UV sets are unsupported by the current binary writer"
    for name, width in (("vertices", 3), ("normals", 3), ("tangents", 3), ("uvs", 2), ("uvs_lm", 2)):
        values = getattr(node, name)
        if values and (len(values) != len(node.vertices) or any(len(row) != width or
                       not all(math.isfinite(v) for v in row) for row in values)):
            return f"Invalid {name} channel"
    for name in _FACE_CHANNELS:
        values = getattr(node, name)
        if values and len(values) != len(node.faces):
            return f"Invalid {name} channel"
    if node.has_lightmap and not node.uvs_lm:
        return "Missing lightmap UVs"
    return ""


def _merge_batch(batch: list[ModelNode]) -> MergeGroup:
    """Bake each source's node-local vertices into the survivor's node-local space."""
    target = batch[0]
    position, orientation = target.world_transform()
    inverse = (-orientation[0], -orientation[1], -orientation[2], orientation[3])
    channels: dict[str, list] = {name: [] for name in ("vertices", "faces", *_CHANNELS, *_FACE_CHANNELS)}
    has_face_uvs = any(node.face_uvs for node in batch)
    for node in batch:
        offset = len(channels["vertices"])
        source_pos, source_rot = node.world_transform()
        world = node.vertex_space == VertexSpace.WORLD
        for vertex in node.vertices:
            rotated = vertex if world else _quat_rotate(source_rot, vertex)
            point = tuple(rotated[i] + (0.0 if world else source_pos[i]) - position[i] for i in range(3))
            channels["vertices"].append(tuple(_quat_rotate(inverse, point)))
        for name in ("normals", "tangents"):
            # Rigid rotation only: vectors must never inherit translation.
            channels[name].extend(tuple(_quat_rotate(inverse, v if world else _quat_rotate(source_rot, v)))
                                  for v in getattr(node, name))
        channels["faces"].extend(tuple(index + offset for index in face) for face in node.faces)
        for name in ("uvs", "uvs_lm", *_FACE_CHANNELS):
            channels[name].extend(getattr(node, name))

    for name, values in channels.items():
        setattr(target, name, values)
    target.face_uvs = list(target.faces) if has_face_uvs else []
    target.vertex_space = VertexSpace.NODE_LOCAL
    if getattr(target, "_imported", False):
        target._imported = False
    target.compute_bounds()
    target.mesh_bb_min = target.bb_min
    target.mesh_bb_max = target.bb_max
    target.mesh_radius = target.radius
    target.mesh_average_point = tuple(sum(v[i] for v in target.vertices) / len(target.vertices) for i in range(3))
    target.mesh_total_area = 0.0  # Writer derives area from the merged triangles.
    target.mesh_indices_counts = [len(target.faces) * 3]
    for node in batch[1:]:
        node.parent.children = [child for child in node.parent.children if child is not node]
        node.parent = None
    return MergeGroup(target.name, tuple(node.name for node in batch), len(target.vertices), len(target.faces))


def merge_static_meshes(model: KotorModel, nodes: Iterable[ModelNode | str] | None = None) -> MergeReport:
    """Return an independent merged model and report; the input is never modified.

    Supply selected ModelNode objects from model, or unique case-insensitive
    names. No selection means consider all rendered mesh nodes. Compatible
    meshes are greedily batched without crossing the writer's size limits.
    """
    all_nodes = model.all_nodes()
    ids = {id(node): index for index, node in enumerate(all_nodes)}
    by_name = defaultdict(list)
    for index, node in enumerate(all_nodes):
        by_name[node.name.casefold()].append(index)
    if nodes is None:
        selected = {i for i, node in enumerate(all_nodes) if getattr(node, "is_mesh", False)}
    else:
        selected = set()
        for node in nodes:
            if isinstance(node, str):
                matches = by_name[node.casefold()]
                if len(matches) != 1:
                    raise ValueError(f"Unknown or ambiguous model node: {node}")
                selected.add(matches[0])
            elif id(node) in ids:
                selected.add(ids[id(node)])
            else:
                raise ValueError("Selected node does not belong to the model.")

    model_copy = deepcopy(model)
    copied = model_copy.all_nodes()
    referenced, moving = _animation_names(model_copy)
    protected = {model_copy.super_root_node_name.casefold()}
    for node in copied:
        protected.update(str(name).casefold() for name in getattr(node, "bone_map", ()))
    names = Counter(node.name.casefold() for node in copied)
    compatible: dict[tuple, list[ModelNode]] = defaultdict(list)
    skipped = {}
    for index in sorted(selected):
        node = copied[index]
        reason = _reason(node, model_copy, referenced, moving, protected, names)
        if reason:
            skipped[node.name] = reason
        else:
            compatible[_material_key(node)].append(node)

    groups = []
    for candidates in compatible.values():
        batches: list[list[ModelNode]] = []
        for node in candidates:
            for batch in batches:
                if (sum(len(item.vertices) for item in batch) + len(node.vertices) <= MAX_VERTICES and
                        sum(len(item.faces) for item in batch) + len(node.faces) <= MAX_FACES):
                    batch.append(node)
                    break
            else:
                batches.append([node])
        for batch in batches:
            if len(batch) > 1:
                groups.append(_merge_batch(batch))
            else:
                skipped[batch[0].name] = "No compatible selected mesh within batch limits"

    if groups:
        if not model_copy.preserve_native_supernode_numbers:
            model_copy.geometry_node_count = len(model_copy.all_nodes())
        # Render batch counters depend on the new DFS mesh order. Rebuild
        # them together rather than mixing obsolete stock and new counters.
        for node in model_copy.all_nodes():
            if getattr(node, "is_mesh", False) or getattr(node, "is_aabb", False):
                node.mesh_inverted_counters = []
                node.mesh_counters = []
        model_copy.compute_bounds()
    before, after = _triangles(model), _triangles(model_copy)
    if before != after:
        raise RuntimeError("Mesh batching changed triangle count.")
    return MergeReport(model_copy, _calls(model), _calls(model_copy), tuple(groups), skipped, before, after)
