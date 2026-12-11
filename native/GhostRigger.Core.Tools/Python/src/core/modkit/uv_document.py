"""Editable UV drafts for the vertex-indexed Odyssey model representation."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Iterable

import numpy as np

from src.core.geometry.model_data import ModelNode, NodeFlags
from src.core.mdl.mdl_writer import MDL_MAX_VERTICES_PER_NODE

Edge = tuple[int, int]
_STREAMS = ("vertices", "normals", "tangents", "uvs", "uvs_lm", "uvs_2", "uvs_3", "skin_data")
_PROTECTED = NodeFlags.DANGLY | NodeFlags.SABER | NodeFlags.AABB | NodeFlags.ANIM


def edge(a: int, b: int) -> Edge:
    return (a, b) if a < b else (b, a)


def face_edges(face: Iterable[int]) -> tuple[Edge, Edge, Edge]:
    a, b, c = map(int, face)
    return edge(a, b), edge(b, c), edge(c, a)


class UvMesh:
    def __init__(self, node: ModelNode) -> None:
        self.node = node
        self.source = {name: deepcopy(getattr(node, name)) for name in (*_STREAMS, "faces", "face_uvs")}
        self.expected = deepcopy(self.source)
        self.expected_flags = node.flags
        count = len(node.vertices)
        self.origins = list(range(count))
        self.faces = np.array(node.faces, dtype=np.int32).reshape(-1, 3)
        if np.any((self.faces < 0) | (self.faces >= count)):
            raise ValueError(f"{node.name} has invalid triangle indices.")
        self.uv = [self._array(node.uvs), self._array(node.uvs_lm or node.uvs_2, count)]
        self.pins: list[set[int]] = [set(), set()]
        self.resolution = [(1024, 1024), (1024, 1024)]
        if node.face_uvs and node.face_uvs != node.faces and self.uv[0] is not None:
            self._expand_corner_uvs(node.face_uvs)
        elif self.uv[0] is not None and len(self.uv[0]) != count:
            raise ValueError(f"{node.name} has an incomplete texture UV channel.")

    @staticmethod
    def _array(values: list, count: int | None = None) -> np.ndarray | None:
        if not values:
            return None
        result = np.array(values, dtype=float).reshape(-1, 2)
        if not np.isfinite(result).all() or (count is not None and len(result) != count):
            raise ValueError("The mesh has an invalid UV channel.")
        return result

    def _expand_corner_uvs(self, corners: list) -> None:
        uv = self.uv[0]
        if len(corners) != len(self.faces):
            raise ValueError(f"{self.node.name} has incomplete face UV indices.")
        ids = np.asarray(corners, dtype=int).reshape(-1, 3)
        if np.any((ids < 0) | (ids >= len(uv))):
            raise ValueError(f"{self.node.name} has invalid face UV indices.")
        pairs: dict[tuple[int, int], int] = {}
        seen: set[int] = set()
        result = [tuple(uv[i]) if i < len(uv) else (0.0, 0.0) for i in self.origins]
        for face_index, face in enumerate(self.faces):
            for corner, vertex in enumerate(face):
                uv_id = int(ids[face_index, corner])
                key = int(vertex), uv_id
                if key not in pairs:
                    if vertex in seen:
                        pairs[key] = len(self.origins)
                        self.require_split(len(self.origins) + 1)
                        self.origins.append(int(vertex))
                        result.append(tuple(uv[uv_id]))
                    else:
                        seen.add(int(vertex))
                        pairs[key] = int(vertex)
                        result[vertex] = tuple(uv[uv_id])
                face[corner] = pairs[key]
        self.uv[0] = np.asarray(result, dtype=float)
        if self.uv[1] is not None:
            self.uv[1] = self.uv[1][self.origins]

    @property
    def fixed_topology(self) -> bool:
        return bool(self.node.flags & _PROTECTED)

    def require_split(self, total: int) -> None:
        if self.fixed_topology:
            raise ValueError(f"{self.node.name}: vertex splitting is unavailable for dangly, saber, AABB or animated mesh nodes.")
        if total > MDL_MAX_VERTICES_PER_NODE:
            raise ValueError(f"{self.node.name} would exceed the MDL limit of {MDL_MAX_VERTICES_PER_NODE:,} vertices.")
        if self.node.flags & NodeFlags.SKIN and not self.source["skin_data"]:
            raise ValueError(f"{self.node.name}: cannot split a skin with missing vertex weights.")
        for name in ("normals", "tangents", "uvs_2", "uvs_3", "skin_data"):
            if self.source[name] and len(self.source[name]) != len(self.source["vertices"]):
                raise ValueError(f"{self.node.name}: cannot split an incomplete {name} stream.")

    def duplicate(self, vertex: int) -> int:
        result = len(self.origins)
        self.require_split(result + 1)
        self.origins.append(self.origins[vertex])
        for channel, uv in enumerate(self.uv):
            if uv is not None:
                self.uv[channel] = np.concatenate((uv, uv[vertex:vertex + 1]))
            if vertex in self.pins[channel]:
                self.pins[channel].add(result)
        return result

    def replace_corners(self, faces: list[int], keys: np.ndarray, coords: np.ndarray, channel: int) -> None:
        """Leave unedited corners on their current rows and append only required seam rows."""
        edited = self.faces[faces].copy()
        outside = set(np.delete(self.faces, faces, axis=0).ravel())
        mapping: dict[tuple[int, int], int] = {}
        sources: list[int] = []
        values: dict[int, np.ndarray] = {}
        used = set(outside)
        count = len(self.origins)
        for row, face_id in enumerate(faces):
            for corner in range(3):
                vertex = int(edited[row, corner])
                key = vertex, int(keys[row, corner])
                if key not in mapping:
                    original_uv = self.uv[channel]
                    if vertex not in used or (vertex in outside and original_uv is not None
                                              and np.allclose(original_uv[vertex], coords[row, corner], atol=1e-9, rtol=0)):
                        index = vertex
                    else:
                        index = count + len(sources)
                        sources.append(vertex)
                    used.add(index)
                    mapping[key] = index
                    values[index] = coords[row, corner]
                self.faces[face_id, corner] = mapping[key]
        if sources:
            self.require_split(count + len(sources))
            self.origins.extend(self.origins[i] for i in sources)
            for slot, uv in enumerate(self.uv):
                if uv is not None:
                    self.uv[slot] = np.concatenate((uv, uv[sources]))
                self.pins[slot].update(count + i for i, v in enumerate(sources) if v in self.pins[slot])
        uv = self.ensure_uv(channel)
        for index, value in values.items():
            uv[index] = value

    def ensure_uv(self, channel: int) -> np.ndarray:
        if self.uv[channel] is None:
            self.uv[channel] = np.zeros((len(self.origins), 2), dtype=float)
        return self.uv[channel]

    def positions(self) -> np.ndarray:
        return np.asarray(self.source["vertices"], dtype=float)[self.origins]

    def edges(self) -> dict[Edge, list[int]]:
        result: dict[Edge, list[int]] = defaultdict(list)
        for index, face in enumerate(self.faces):
            for item in set(face_edges(face)):
                result[item].append(index)
        return dict(result)

    def islands(self, cut: set[Edge] | None = None) -> list[set[int]]:
        neighbors: dict[int, set[int]] = defaultdict(set)
        for item, group in self.edges().items():
            if cut is None or item not in cut:
                for index in group[1:]:
                    neighbors[group[0]].add(index)
                    neighbors[index].add(group[0])
        remaining = set(range(len(self.faces)))
        result = []
        for seed in range(len(self.faces)):
            if seed not in remaining:
                continue
            remaining.remove(seed)
            island, stack = {seed}, [seed]
            while stack:
                adjacent = neighbors[stack.pop()] & remaining
                stack.extend(adjacent)
                island.update(adjacent)
                remaining.difference_update(adjacent)
            result.append(island)
        return result

    def snapshot(self) -> tuple:
        return self.origins.copy(), self.faces.copy(), [None if uv is None else uv.copy() for uv in self.uv], [p.copy() for p in self.pins]

    def restore(self, state: tuple) -> None:
        self.origins, self.faces, self.uv, self.pins = state

    def writes(self) -> dict:
        original_count = len(self.source["vertices"])
        used = set(self.faces.ravel())
        keep = list(range(original_count)) + [i for i in range(original_count, len(self.origins)) if i in used]
        remap = {old: new for new, old in enumerate(keep)}
        result = {}
        if len(keep) > original_count:
            self.require_split(len(keep))
            for name in _STREAMS:
                if name not in ("uvs", "uvs_lm", "uvs_2") and self.source[name]:
                    result[name] = [deepcopy(self.source[name][self.origins[i]]) for i in keep]
        elif len(self.expected["vertices"]) != original_count:
            result.update(deepcopy({name: self.source[name] for name in _STREAMS}))
        faces = [tuple(remap[int(v)] for v in f) for f in self.faces]
        if faces != self.expected["faces"] or result.get("vertices") is not None:
            result.update(faces=faces, face_uvs=faces.copy())
        elif self.expected["face_uvs"] and self.expected["face_uvs"] != faces:
            result["face_uvs"] = faces.copy()
        for channel, name in enumerate(("uvs", "uvs_lm")):
            uv = self.uv[channel]
            if uv is not None and (not np.isfinite(uv).all() or np.max(np.abs(uv), initial=0) > np.finfo(np.float32).max):
                raise ValueError(f"{self.node.name} has UV values outside the MDX float range.")
            values = [] if uv is None else [tuple(row) for row in uv[keep].tolist()]
            if values != self.expected[name]:
                result[name] = values
            if channel == 1 and (name in result or len(keep) != original_count):
                result["uvs_2"] = values.copy()
        return {name: values for name, values in result.items() if values != self.expected[name]}


@dataclass
class UvSelection:
    vertices: set[int] = field(default_factory=set)
    edges: set[Edge] = field(default_factory=set)
    faces: set[int] = field(default_factory=set)


class UvDocument:
    def __init__(self, nodes: Iterable[ModelNode]) -> None:
        self.meshes = [UvMesh(node) for node in nodes]
        self.initial = self.snapshot()
        self.active = set(range(len(self.meshes)))
        self.channel = 0
        self.mode = "island"
        self.background = "texture"
        self.view_center = (0.5, 0.5)
        self.view_zoom = 1.0
        self.selection: dict[int, UvSelection] = {}
        self.undo: list[dict[int, tuple]] = []
        self.redo: list[dict[int, tuple]] = []
        self.edited: set[int] = set()

    def snapshot(self, ids: Iterable[int] | None = None) -> dict[int, tuple]:
        ids = range(len(self.meshes)) if ids is None else ids
        return {i: self.meshes[i].snapshot() for i in ids}

    def restore(self, states: dict[int, tuple]) -> None:
        for i, state in states.items():
            self.meshes[i].restore(state)

    def selected_vertices(self, i: int) -> set[int]:
        selection = self.selection.get(i, UvSelection())
        return selection.vertices | {v for e in selection.edges for v in e} | {
            int(v) for f in selection.faces for v in self.meshes[i].faces[f]}

    def selected_faces(self, i: int) -> list[int]:
        selection = self.selection.get(i, UvSelection())
        if selection.faces:
            return sorted(selection.faces)
        vertices = self.selected_vertices(i)
        return [f for f, row in enumerate(self.meshes[i].faces) if any(v in vertices for v in row)]

    def apply(self) -> int:
        return self.commit(self.prepare_apply())

    def prepare_apply(self) -> list[tuple[UvMesh, dict]]:
        pending = []
        for i in sorted(self.edited):
            mesh = self.meshes[i]
            writes = mesh.writes()
            if writes:
                pending.append((mesh, writes))
        return pending

    @staticmethod
    def commit(pending: list[tuple[UvMesh, dict]]) -> int:
        for mesh, _ in pending:
            if mesh.node.flags != mesh.expected_flags or any(getattr(mesh.node, name) != value for name, value in mesh.expected.items()):
                raise ValueError(f"{mesh.node.name} changed in Scene. Reload the UV source before applying.")
        for mesh, writes in pending:
            mesh.expected.update(deepcopy(writes))
            for name, values in writes.items():
                setattr(mesh.node, name, values)
        return len(pending)
