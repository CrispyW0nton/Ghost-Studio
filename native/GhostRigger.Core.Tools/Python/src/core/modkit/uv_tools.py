"""Qt-free UV editor operations and diagnostics shared by the page and automation."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from io import BytesIO
from pathlib import Path

import numpy as np

from .uv_document import UvDocument, UvMesh, UvSelection, edge, face_edges

_EPS = 1e-10


def _groups(doc: UvDocument) -> list[tuple[int, list[int]]]:
    groups = []
    for i in sorted(doc.active):
        selected = doc.selected_vertices(i)
        mesh = doc.meshes[i]
        for island in mesh.islands():
            vertices = {int(v) for f in island for v in mesh.faces[f]}
            chosen = sorted((vertices & selected) - mesh.pins[doc.channel])
            if chosen:
                groups.append((i, chosen))
    return groups


def _transform(doc: UvDocument, kind: str, params: dict) -> dict:
    rows = []
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        ids = sorted(doc.selected_vertices(i) - mesh.pins[doc.channel])
        if ids and mesh.uv[doc.channel] is not None:
            rows.append((mesh, ids, mesh.uv[doc.channel][ids]))
    if not rows:
        raise ValueError("Select unpinned UVs first.")
    uv = np.concatenate([row[2] for row in rows])
    pivot = np.asarray(params.get("pivot", (uv.min(0) + uv.max(0)) / 2), dtype=float)
    if pivot.shape != (2,):
        raise ValueError("A UV pivot needs two coordinates.")
    u, v = float(params.get("u", 0)), float(params.get("v", 0))
    if kind == "move" and params.get("constrain"):
        u, v = (u, 0.0) if abs(u) >= abs(v) else (0.0, v)
    degrees = float(params.get("degrees", 90 if kind == "rotate_90" else 0))
    if params.get("constrain"):
        degrees = round(degrees / 15) * 15
    angle = np.deg2rad(degrees)
    rotation = np.array(((np.cos(angle), np.sin(angle)), (-np.sin(angle), np.cos(angle))))
    scale_u = float(params.get("u", 1))
    scale_v = scale_u if params.get("constrain") else float(params.get("v", 1))
    factors = {"scale": (scale_u, scale_v), "flip_u": (-1, 1), "flip_v": (1, -1)}
    for mesh, ids, points in rows:
        if kind in factors:
            points = (points - pivot) * factors[kind] + pivot
        elif kind.startswith("rotate"):
            points = (points - pivot) @ rotation + pivot
        else:
            points += (u, v)
        if params.get("snap") == "grid":
            step = float(params.get("step", 0.125))
            if step <= 0:
                raise ValueError("Grid spacing must be positive.")
            points = np.rint(points / step) * step
        elif params.get("snap") == "pixel":
            resolution = np.asarray(mesh.resolution[doc.channel])
            points = np.rint(points * resolution) / resolution
        mesh.uv[doc.channel][ids] = points
    return {"vertices": len(uv)}


def _arrange(doc: UvDocument, kind: str, params: dict) -> dict:
    groups = [(doc.meshes[i].uv[doc.channel], ids) for i, ids in _groups(doc)
              if doc.meshes[i].uv[doc.channel] is not None]
    if not groups:
        raise ValueError("Select UVs first.")
    target = params.get("target", "centre_u")
    axis = 1 if target in ("v", "top", "bottom", "centre_v") else 0
    low = np.array([uv[ids, axis].min() for uv, ids in groups])
    high = np.array([uv[ids, axis].max() for uv, ids in groups])
    middle = (low + high) / 2
    if kind == "distribute":
        if len(groups) < 3:
            raise ValueError("Select at least three islands to distribute.")
        order = np.argsort(middle, kind="stable")
        ordered = np.linspace(middle[order[0]], middle[order[-1]], len(groups))
        delta = np.empty(len(groups))
        delta[order] = ordered - middle[order]
    elif len(groups) == 1:
        if doc.mode == "island":
            raise ValueError("Choose at least two islands to align, or switch to vertex selection.")
        uv, ids = groups[0]
        value = low[0] if target in ("left", "bottom") else high[0] if target in ("right", "top") else middle[0]
        uv[ids, axis] = value
        return {"vertices": len(ids)}
    elif target in ("left", "bottom"):
        delta = low.min() - low
    elif target in ("right", "top"):
        delta = high.max() - high
    else:
        delta = (low.min() + high.max()) / 2 - middle
    for (uv, ids), amount in zip(groups, delta):
        uv[ids, axis] += amount
    return {"groups": len(groups)}


def _select(doc: UvDocument, kind: str, params: dict) -> dict:
    operation = params.get("operation", "replace")
    if operation not in ("replace", "add", "remove"):
        raise ValueError("Selection operation must be replace, add or remove.")
    source = doc.selection
    if operation == "replace":
        doc.selection = {}
    elements = params.get("elements", {})
    mode = params.get("mode", doc.mode)
    if mode not in ("vertex", "edge", "face", "island"):
        raise ValueError("Choose vertex, edge, face or island selection.")
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        selection = doc.selection.setdefault(i, UvSelection())
        values = elements.get(i, elements.get(str(i), ()))
        if kind == "select_linked":
            prior = source.get(i, UvSelection())
            vertices = prior.vertices | {v for e in prior.edges for v in e}
            values = [f for f, face in enumerate(mesh.faces) if f in prior.faces or any(v in vertices for v in face)]
            mode = "island"
        if mode == "vertex":
            valid = set(mesh.faces.ravel())
            field = selection.vertices
            batch = {int(x) for x in values}
        elif mode == "edge":
            valid = set(mesh.edges())
            field = selection.edges
            batch = {edge(*map(int, pair)) for pair in values}
        else:
            valid = set(range(len(mesh.faces)))
            field = selection.faces
            batch = {int(x) for x in values}
            if mode == "island" and kind != "select_all":
                batch = {f for island in mesh.islands() if island & batch for f in island}
        batch = valid if kind == "select_all" else batch & valid
        if operation == "remove":
            field.difference_update(batch)
        else:
            field.update(batch)
    return {"vertices": sum(len(doc.selected_vertices(i)) for i in doc.active)}


def _inside(tri: np.ndarray, point: np.ndarray) -> np.ndarray:
    sides = np.roll(tri, -1, axis=1) - tri
    delta = point - tri
    signs = sides[:, :, 0] * delta[:, :, 1] - sides[:, :, 1] * delta[:, :, 0]
    area = signs.sum(1)
    return (np.abs(area) > _EPS) & (np.all(signs >= -_EPS, axis=1) | np.all(signs <= _EPS, axis=1))


def _box_hits(polygons: np.ndarray, rect: np.ndarray) -> np.ndarray:
    low, high = rect.min(0), rect.max(0)
    bounds = np.all((polygons.min(1) <= high) & (polygons.max(1) >= low), axis=1)
    ids = np.flatnonzero(bounds)
    points = polygons[ids]
    sides = np.roll(points, -1, axis=1) - points
    axes = sides[:, :, ::-1] * (-1, 1)
    a = points @ axes.transpose(0, 2, 1)
    b = rect @ axes.transpose(0, 2, 1)
    return ids[np.all((a.min(1) <= b.max(1)) & (a.max(1) >= b.min(1)), axis=1)]


def _pick(doc: UvDocument, command: str, params: dict) -> dict:
    mode = doc.mode
    box = command == "box_select"
    elements = {}
    low = high = rect = None
    if box:
        corners = np.asarray(params["corners"], dtype=float).reshape(2, 2)
        low, high = corners.min(0), corners.max(0)
        rect = np.array((low, (high[0], low[1]), high, (low[0], high[1])))
        point = None
    else:
        point = np.asarray(params["point"], dtype=float).reshape(2)
    nearest = float(params.get("tolerance", 0.01))
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        uv, faces = mesh.uv[doc.channel], mesh.faces
        if uv is None or not len(faces):
            continue
        if mode == "vertex":
            ids = np.unique(faces)
            if box:
                elements[i] = ids[np.all((uv[ids] >= low) & (uv[ids] <= high), axis=1)].tolist()
            else:
                distances = np.linalg.norm(uv[ids] - point, axis=1)
                closest = int(distances.argmin())
                if distances[closest] <= nearest:
                    elements, nearest = {i: [int(ids[closest])]}, distances[closest]
        elif mode == "edge":
            edges = np.array(list(mesh.edges()), dtype=int)
            ends = uv[edges]
            if box:
                elements[i] = edges[_box_hits(ends, rect)].tolist()
            else:
                vectors = ends[:, 1] - ends[:, 0]
                t = ((point - ends[:, 0]) * vectors).sum(1) / np.maximum((vectors * vectors).sum(1), 1e-20)
                distances = np.linalg.norm(ends[:, 0] + vectors * np.clip(t, 0, 1)[:, None] - point, axis=1)
                closest = int(distances.argmin())
                if distances[closest] <= nearest:
                    elements, nearest = {i: [edges[closest].tolist()]}, distances[closest]
        else:
            ids = _box_hits(uv[faces], rect) if box else np.flatnonzero(_inside(uv[faces], point))
            if len(ids):
                if not box:
                    elements.clear()
                elements[i] = ids.tolist() if box else [int(ids[-1])]
    return _select(doc, "select", {"operation": params.get("operation", "replace"), "elements": elements})


def uv_tile_state(doc: UvDocument) -> str:
    """Test triangle vs unit square on both square axes and all triangle edge normals."""
    state = "missing"
    for index in doc.active:
        mesh = doc.meshes[index]
        uv = mesh.uv[doc.channel]
        if uv is None or not len(mesh.faces):
            continue
        state = "outside"
        triangles = uv[mesh.faces] - 0.5
        candidates = ((triangles.min(axis=1) <= 0.5) & (triangles.max(axis=1) >= -0.5)).all(axis=1)
        if not candidates.any():
            continue
        triangles = triangles[candidates]
        if (np.abs(triangles) <= 0.5).all(axis=2).any():
            return "visible"
        edges = np.roll(triangles, -1, axis=1) - triangles
        normals = np.stack((-edges[:, :, 1], edges[:, :, 0]), axis=2)
        radius = 0.5 * np.abs(normals).sum(axis=2)
        projections = triangles @ normals.transpose(0, 2, 1)
        if ((projections.min(axis=1) <= radius) & (projections.max(axis=1) >= -radius)).all(axis=1).any():
            return "visible"
    return state


def _frame(doc: UvDocument, tile: bool) -> dict:
    if tile:
        return {"center": (0.5, 0.5), "zoom": 1.0}
    points, selected = [], []
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        uv = mesh.uv[doc.channel]
        if uv is not None and len(mesh.faces):
            points.append(uv[np.unique(mesh.faces)])
            ids = sorted(doc.selected_vertices(i))
            if ids:
                selected.append(uv[ids])
    if not points:
        return {"center": (0.5, 0.5), "zoom": 1.0}
    coords = np.concatenate(selected or points)
    zoom = float(np.clip(1.0 / max(np.ptp(coords, axis=0).max(), 0.05), 1e-10, 25))
    center = tuple(((coords.min(0) + coords.max(0)) / 2).tolist())
    return {"center": center, "zoom": zoom}


def _cut(mesh: UvMesh, selected: set[tuple[int, int]]) -> int:
    edges = mesh.edges()
    cuts = {item for item in selected if len(edges.get(item, [])) > 1}
    if not cuts:
        return 0
    neighbors: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for (a, b), faces in edges.items():
        if (a, b) not in cuts:
            for f in faces[1:]:
                neighbors[a].append((faces[0], f))
                neighbors[b].append((faces[0], f))
    count = 0
    for vertex in sorted({v for item in cuts for v in item}):
        adjacent: dict[int, set[int]] = defaultdict(set)
        for a, b in neighbors[vertex]:
            adjacent[a].add(b)
            adjacent[b].add(a)
        pending = set(np.flatnonzero(np.any(mesh.faces == vertex, axis=1)))
        first = True
        while pending:
            root = min(pending)
            pending.remove(root)
            group, stack = [root], [root]
            while stack:
                shared = adjacent[stack.pop()] & pending
                pending.difference_update(shared)
                group.extend(shared)
                stack.extend(shared)
            if first:
                first = False
                continue
            new = mesh.duplicate(vertex)
            for face_id in group:
                mesh.faces[face_id, mesh.faces[face_id] == vertex] = new
            count += 1
    for (a, b) in sorted(cuts):
        faces = edges[a, b]
        # A one-edge slit can leave both endpoint fans connected around the back.
        if all(np.isin((a, b), mesh.faces[f]).all() for f in faces):
            for v in (a, b):
                new = mesh.duplicate(v)
                mesh.faces[faces[-1], mesh.faces[faces[-1]] == v] = new
                count += 1
    return count


def _sew(mesh: UvMesh, selected: set[tuple[int, int]], channel: int) -> int:
    positions = mesh.positions()
    uv = mesh.uv[channel]
    if uv is None:
        return 0
    edges = mesh.edges()
    families: dict[tuple, list[tuple[int, int]]] = defaultdict(list)
    for (a, b), faces in edges.items():
        if len(faces) == 1:
            ends = sorted(((tuple(positions[a]), a), (tuple(positions[b]), b)))
            families[tuple(end[0] for end in ends)].append(tuple(end[1] for end in ends))
    groups: dict[int, set[int]] = defaultdict(set)
    for pairs in families.values():
        chosen = [pair for pair in pairs if edge(*pair) in selected]
        if not chosen:
            continue
        if len(chosen) == 1 and len(pairs) == 2:
            chosen = pairs
        if len(chosen) != 2:
            continue
        for a, b in zip(*chosen):
            groups[a].add(b)
            groups[b].add(a)
    count = 0
    while groups:
        component = {min(groups)}
        stack = list(component)
        while stack:
            neighbors = groups.pop(stack.pop(), set()) - component
            stack.extend(neighbors)
            component.update(neighbors)
        ids = sorted(component)
        fixed = sorted(component & mesh.pins[channel])
        if fixed and not np.allclose(uv[fixed], uv[fixed[0]]):
            raise ValueError("Pinned seam endpoints disagree. Unpin one side before sewing.")
        uv[ids] = uv[fixed[0]] if fixed else uv[ids].mean(0)
        by_attributes: list[int] = []
        for vertex in ids:
            other = mesh.uv[1 - channel]
            origin = mesh.origins[vertex]
            match = next((old for old in by_attributes
                          if (other is None or np.array_equal(other[old], other[vertex]))
                          and all(not mesh.source[name] or mesh.source[name][mesh.origins[old]] == mesh.source[name][origin]
                                  for name in ("normals", "tangents", "uvs_3", "skin_data"))), None)
            if match is None or mesh.fixed_topology:
                by_attributes.append(vertex)
            else:
                old = match
                mesh.faces[mesh.faces == vertex] = old
                for pins in mesh.pins:
                    if vertex in pins:
                        pins.discard(vertex)
                        pins.add(old)
            count += 1
    return count


def _edge_command(doc: UvDocument, kind: str) -> dict:
    count = 0
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        selection = doc.selection.get(i, UvSelection())
        edges = selection.edges
        if not edges and selection.faces:
            edges = {item for item, faces in mesh.edges().items() if set(faces) & selection.faces
                     and (len(faces) == 1 or set(faces) - selection.faces)}
        if kind == "cut":
            count += _cut(mesh, edges)
        elif kind == "sew":
            count += _sew(mesh, edges, doc.channel)
        else:
            uv = mesh.uv[doc.channel]
            ids = sorted({v for item in edges for v in item})
            if uv is None or len(ids) < 3:
                continue
            fixed = sorted(set(ids) & mesh.pins[doc.channel])
            points = uv[ids]
            centre = uv[fixed[0]] if fixed else points.mean(0)
            if len(fixed) >= 2:
                direction = uv[fixed] - centre
                lengths = np.linalg.norm(direction, axis=1)
                direction = direction[lengths.argmax()] / max(lengths.max(), _EPS)
            else:
                direction = np.linalg.svd(points - centre, full_matrices=False)[2][0]
            moving = sorted(set(ids) - set(fixed))
            uv[moving] = centre + np.outer((uv[moving] - centre) @ direction, direction)
            count += len(moving)
    if not count:
        raise ValueError({"cut": "Select a shared edge to cut.", "sew": "Select matching boundary edges to sew.",
                          "straighten": "Select connected edges with at least three unpinned points."}[kind])
    if kind in ("cut", "sew"):
        doc.selection.clear()
    return {"vertices": count}


def _triangle_frame(points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    ab, ac = points[:, 1] - points[:, 0], points[:, 2] - points[:, 0]
    length = np.linalg.norm(ab, axis=1)
    area2 = np.linalg.norm(np.cross(ab, ac), axis=1)
    safe = np.maximum(length, _EPS)
    return np.stack((length, (ab * ac).sum(1) / safe, area2 / safe), axis=1), area2


def _conformal(mesh: UvMesh, faces: list[int], channel: int) -> int:
    indices = mesh.faces[faces]
    ids = sorted(set(indices.ravel()))
    if len(ids) > 900:
        raise ValueError("Unfold works on islands of up to 900 vertices. Cut this island or use Auto unwrap.")
    uv = mesh.ensure_uv(channel)
    positions = mesh.positions()
    local, area = _triangle_frame(positions[indices])
    if not np.any(area > _EPS):
        return 0
    rows = np.zeros((2 * len(indices), 2 * len(ids)))
    column = {v: j for j, v in enumerate(ids)}
    for i, (face, (x, y, z), ar) in enumerate(zip(indices, local, area)):
        if ar <= _EPS:
            continue
        dx = np.array((-z, z, 0)) / np.sqrt(ar)
        dy = np.array((y - x, -y, x)) / np.sqrt(ar)
        j = [column[v] for v in face]
        rows[2 * i, j] = rows[2 * i + 1, np.array(j) + len(ids)] = dx
        rows[2 * i + 1, j] = dy
        rows[2 * i, np.array(j) + len(ids)] = -dy
    pins = sorted(set(ids) & mesh.pins[channel])
    p0 = pins[0] if pins else ids[0]
    p1 = ids[int(np.linalg.norm(positions[ids] - positions[p0], axis=1).argmax())]
    anchors = {v: uv[v].copy() for v in pins}
    anchors.setdefault(p0, uv[p0].copy())
    if len(anchors) == 1 and p1 != p0:
        target = uv[p1].copy()
        if np.linalg.norm(target - uv[p0]) < _EPS:
            target = uv[p0] + (1.0, 0.0)
        anchors[p1] = target
    if len(anchors) < 2:
        return 0
    fixed = [column[v] + axis * len(ids) for axis in (0, 1) for v in anchors]
    values = np.concatenate([np.asarray(list(anchors.values()))[:, axis] for axis in (0, 1)])
    free = sorted(set(range(2 * len(ids))) - set(fixed))
    solved = np.concatenate((uv[ids, 0], uv[ids, 1]))
    solved[fixed] = values
    solved[free] = np.linalg.lstsq(rows[:, free], -rows[:, fixed] @ values, rcond=None)[0]
    uv[ids] = solved.reshape(2, -1).T
    return len(free) // 2


def _solve(doc: UvDocument, kind: str, params: dict) -> dict:
    count = 0
    selected_faces = {i: set(doc.selected_faces(i)) for i in doc.active}
    restrict = any(selected_faces.values())
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        selected = selected_faces[i]
        for island in mesh.islands():
            if restrict and not island & selected:
                continue
            faces = sorted(island)
            if kind == "unfold":
                count += _conformal(mesh, faces, doc.channel)
                continue
            uv = mesh.uv[doc.channel]
            if uv is None:
                continue
            neighbors: dict[int, set[int]] = defaultdict(set)
            boundary = set(mesh.pins[doc.channel])
            for (a, b), refs in mesh.edges().items():
                if set(refs) & island:
                    neighbors[a].add(b)
                    neighbors[b].add(a)
                    if len(refs) == 1:
                        boundary.update((a, b))
            moving = sorted(set(neighbors) - boundary)
            if moving:
                for _ in range(max(1, min(100, int(params.get("iterations", 10))))):
                    uv[moving] = [0.5 * uv[v] + 0.5 * uv[sorted(neighbors[v])].mean(0) for v in moving]
                count += len(moving)
    if not count:
        raise ValueError("No eligible unpinned UVs. Check the island boundary and pins.")
    return {"vertices": count}


def _project(doc: UvDocument, kind: str, params: dict) -> dict:
    count = 0
    selected_faces = {i: doc.selected_faces(i) for i in doc.active}
    restrict = any(selected_faces.values())
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        faces = selected_faces[i] if restrict else list(range(len(mesh.faces)))
        if not faces:
            continue
        indices = mesh.faces[faces]
        points = mesh.positions()[indices]
        keys = np.zeros_like(indices)
        if kind == "camera":
            projections = params.get("matrices", {})
            matrix = np.asarray(projections.get(i, projections.get(str(i), params.get("matrix"))), dtype=float)
            if matrix.shape != (4, 4):
                raise ValueError("Camera projection requires a Scene view-projection matrix.")
            clip = np.concatenate((points, np.ones((*points.shape[:2], 1))), axis=2) @ matrix.T
            if np.any(clip[:, :, 3] <= _EPS):
                raise ValueError("Frame the mesh in front of the Scene camera before projecting.")
            coords = 0.5 * (clip[:, :, :2] / clip[:, :, 3:4] + 1)
        elif kind == "cylinder":
            centre = (points.min((0, 1)) + points.max((0, 1))) / 2
            relative = points - centre
            u = np.arctan2(relative[:, :, 1], relative[:, :, 0]) / (2 * np.pi) + 0.5
            wrap = (np.ptp(u, axis=1)[:, None] > 0.5) & (u < 0.5)
            z = points[:, :, 2]
            coords = np.stack((u + wrap, (z - z.min()) / max(np.ptp(z), _EPS)), axis=2)
            keys = wrap.astype(int)
        else:
            normals = np.cross(points[:, 1] - points[:, 0], points[:, 2] - points[:, 0])
            if kind == "box":
                axes = np.abs(normals).argmax(1)
                signs = np.where(normals[np.arange(len(axes)), axes] < 0, -1, 1)
                keys[:] = (2 * axes + (signs < 0))[:, None]
                coords = np.empty((*indices.shape, 2))
                for axis in (0, 1, 2):
                    mask = axes == axis
                    coords[mask, :, 0] = points[mask, :, (axis + 1) % 3] * signs[mask, None]
                    coords[mask, :, 1] = points[mask, :, (axis + 2) % 3]
                bounds = {key: coords[keys[:, 0] == key].reshape(-1, 2) for key in np.unique(keys)}
                extent = max(max(np.ptp(chart, axis=0).max() for chart in bounds.values()), _EPS)
                for key, chart in bounds.items():
                    mask = keys[:, 0] == key
                    coords[mask] = (coords[mask] - chart.min(0)) / extent * 0.31 + (key % 3 / 3 + 0.01, key // 3 / 2 + 0.01)
            else:
                _, _, basis = np.linalg.svd(points.reshape(-1, 3) - points.mean((0, 1)), full_matrices=False)
                if np.cross(basis[0], basis[1]) @ normals.sum(0) < 0:
                    basis[1] *= -1
                coords = points @ basis[:2].T
                extent = max(np.ptp(coords.reshape(-1, 2), axis=0).max(), _EPS)
                coords = (coords - coords.min((0, 1))) / extent
        old = mesh.uv[doc.channel]
        if old is not None and mesh.pins[doc.channel]:
            pinned = np.isin(indices, sorted(mesh.pins[doc.channel]))
            coords[pinned] = old[indices[pinned]]
        mesh.replace_corners(faces, keys, coords, doc.channel)
        count += len(faces)
    return {"faces": count}


def _atlas(doc: UvDocument, kind: str, params: dict) -> dict:
    import xatlas

    atlas = xatlas.Atlas()
    entries = []
    occupied = []
    selected_faces = {i: set(doc.selected_faces(i)) for i in doc.active}
    restrict = any(selected_faces.values())
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        chosen = selected_faces[i]
        islands = mesh.islands()
        groups = [sorted({f for island in islands if not restrict or island & chosen for f in island})]
        if kind == "pack":
            groups = [sorted(island) for island in islands if not restrict or island & chosen]
            uv = mesh.uv[doc.channel]
            if uv is not None and restrict:
                for island in islands:
                    if not island & chosen:
                        coords = uv[mesh.faces[sorted(island)]].reshape(-1, 2)
                        occupied.append((*coords.min(0), *coords.max(0)))
        for faces in groups:
            if not faces:
                continue
            ids, indices = np.unique(mesh.faces[faces], return_inverse=True)
            if set(ids) & mesh.pins[doc.channel]:
                raise ValueError("Unpin the affected islands before packing or auto unwrapping.")
            indices = indices.reshape(-1, 3).astype(np.uint32)
            if kind == "pack":
                uv = mesh.uv[doc.channel]
                if uv is None:
                    raise ValueError("Create UVs before packing.")
                atlas.add_uv_mesh(uv[ids].astype(np.float32), indices)
            else:
                atlas.add_mesh(mesh.positions()[ids].astype(np.float32), indices)
            entries.append((i, faces, indices))
    if not entries:
        raise ValueError("Choose a mesh with triangles first.")
    margin = float(params.get("margin", 0.01))
    if not 0 <= margin < 0.25:
        raise ValueError("Margin must be at least 0 and less than 0.25 UV units.")
    options = xatlas.PackOptions()
    options.resolution = 1024
    options.padding = int(np.ceil(margin * options.resolution))
    atlas.generate(pack_options=options)
    if atlas.atlas_count != 1:
        raise ValueError("This selection did not fit one UV tile. Try a smaller margin or fewer islands.")
    atlas_size = np.array((atlas.width, atlas.height), dtype=float)
    u0, v0, u1, v1 = _pack_region(occupied, atlas_size, margin)
    scale = min((u1 - u0 - 2 * margin) / atlas.width, (v1 - v0 - 2 * margin) / atlas.height)
    if scale <= 0:
        raise ValueError("There is no room to pack the selection at this margin beside the unselected islands.")
    edits: dict[int, list] = defaultdict(list)
    key_offset = 0
    for slot, (i, faces, source_indices) in enumerate(entries):
        mapping, indices, uvs = atlas[slot]
        if not np.array_equal(mapping[indices], source_indices):
            raise ValueError("The atlas changed triangle order or positions.")
        coords = np.array((u0 + margin, v0 + margin)) + uvs[indices] * atlas_size * scale
        edits[i].append((faces, indices + key_offset, coords))
        key_offset += len(uvs)
    for i, groups in edits.items():
        faces = [f for group, _, _ in groups for f in group]
        keys = np.concatenate([keys for _, keys, _ in groups])
        coords = np.concatenate([coords for _, _, coords in groups])
        doc.meshes[i].replace_corners(faces, keys, coords, doc.channel)
    return {"faces": sum(len(faces) for _, faces, _ in entries)}


def _pack_region(occupied: list[tuple], atlas_size: np.ndarray, margin: float) -> tuple:
    width, height = atlas_size

    def fit(rect: tuple) -> float:
        a, b, c, d = rect
        return min((c - a - 2 * margin) / width, (d - b - 2 * margin) / height)

    regions = [(0.0, 0.0, 1.0, 1.0)]
    for left, bottom, right, top in occupied:
        next_regions = set()
        for a, b, c, d in regions:
            if left >= c or right <= a or bottom >= d or top <= b:
                next_regions.add((a, b, c, d))
                continue
            pieces = ((a, b, left, d), (right, b, c, d), (a, b, c, bottom), (a, top, c, d))
            next_regions.update(rect for rect in pieces if fit(rect) > 0)
        if not next_regions:
            raise ValueError("No empty UV region fits around the unselected islands.")
        regions = sorted(next_regions, key=lambda rect: (fit(rect), rect), reverse=True)[:64]
    return max(regions, key=fit)


def _intersection(a: np.ndarray, b: np.ndarray) -> bool:
    for tri in (a, b):
        sides = np.roll(tri, -1, axis=0) - tri
        axes = sides[:, ::-1] * (-1, 1)
        pa, pb = a @ axes.T, b @ axes.T
        tolerance = _EPS * np.linalg.norm(axes, axis=1)
        if np.any(np.minimum(pa.max(0), pb.max(0)) - np.maximum(pa.min(0), pb.min(0)) <= tolerance):
            return False
    return True


def check_uv(doc: UvDocument, stretch_limit: float = 3.0) -> dict:
    issues: dict[str, list[tuple[int, int]]] = {key: [] for key in (
        "overlaps", "flips", "zero_area", "outside", "stretch", "missing")}
    metrics = {}
    triangles: dict[tuple, list] = defaultdict(list)
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        uv = mesh.uv[doc.channel]
        if uv is None:
            issues["missing"].extend((i, f) for f in range(len(mesh.faces)))
            continue
        tri = uv[mesh.faces]
        sides = tri[:, 1:] - tri[:, :1]
        determinant = sides[:, 0, 0] * sides[:, 1, 1] - sides[:, 1, 0] * sides[:, 0, 1]
        local, area = _triangle_frame(mesh.positions()[mesh.faces])
        good = (np.abs(determinant) > _EPS) & (area > _EPS)
        x, y, z = local[good].T
        width, height = mesh.resolution[doc.channel]
        vectors = sides[good] * (width, height)
        jacobian = np.stack((vectors[:, 0] / x[:, None],
                             (vectors[:, 1] - vectors[:, 0] * (y / x)[:, None]) / z[:, None]), axis=2)
        singular = np.linalg.svd(jacobian, compute_uv=False)
        ratio = np.full(len(tri), np.nan)
        ratio[good] = singular[:, 0] / np.maximum(singular[:, 1], _EPS)
        density = np.full(len(tri), np.nan)
        density[good] = np.sqrt(np.abs(determinant[good]) * width * height / area[good])
        metrics[i] = {"stretch": ratio, "density": density, "area": area / 2}
        for key, mask in (("flips", determinant < -_EPS), ("zero_area", ~good),
                          ("outside", np.any((tri < -_EPS) | (tri > 1 + _EPS), axis=(1, 2))),
                          ("stretch", ratio > stretch_limit)):
            issues[key].extend((i, int(f)) for f in np.flatnonzero(mask))
        texture = mesh.node.texture if doc.channel == 0 else mesh.node.lightmap
        if doc.channel == 0 and len(mesh.node.texture_names) > 1:
            slots = mesh.node.texture_names
        else:
            slots = None
        for f in np.flatnonzero(good):
            material = mesh.node.face_mats[f] if slots and f < len(mesh.node.face_mats) else -1
            name = slots[material] if slots and 0 <= material < len(slots) else texture
            key = str(name).casefold() if name and name.casefold() != "null" else i
            triangles[key].append((tri[f].min(0), tri[f].max(0), (i, int(f)), tri[f]))
    overlap = set()
    for batch in triangles.values():
        active = []
        for low, high, ref, tri in sorted(batch, key=lambda row: row[0][0]):
            active = [row for row in active if row[1][0] > low[0] + _EPS]
            for lo, hi, other, candidate in active:
                if ref in overlap and other in overlap:
                    continue
                if min(high[1], hi[1]) > max(low[1], lo[1]) + _EPS and _intersection(tri, candidate):
                    overlap.update((ref, other))
            active.append((low, high, ref, tri))
    issues["overlaps"] = sorted(overlap)
    density_refs = [(i, int(f), float(values["density"][f])) for i, values in metrics.items()
                    for f in np.flatnonzero(np.isfinite(values["density"]))]
    if density_refs:
        minimum = min(density_refs, key=lambda row: row[2])
        maximum = max(density_refs, key=lambda row: row[2])
        density_range = (minimum[2], maximum[2])
        issues["density"] = list(dict.fromkeys((minimum[:2], maximum[:2])))
    else:
        density_range = None
        issues["density"] = []
    return {"issues": issues, "metrics": metrics, "density_range": density_range}


def _match_density(doc: UvDocument, params: dict) -> dict:
    metrics = check_uv(doc)["metrics"]
    groups = []
    for i, ids in _groups(doc):
        if i not in metrics:
            continue
        mesh = doc.meshes[i]
        faces = np.flatnonzero(np.all(np.isin(mesh.faces, ids), axis=1))
        density, area = (metrics[i][name][faces] for name in ("density", "area"))
        good = np.isfinite(density)
        if good.any():
            value = np.sqrt(np.average(density[good] ** 2, weights=area[good]))
            groups.append((mesh.uv[doc.channel], ids, value))
    if not groups:
        raise ValueError("Select complete, unpinned islands with valid texel density.")
    target = float(params.get("target", 0)) or float(np.median([value for _, _, value in groups]))
    if target <= 0:
        raise ValueError("Target texel density must be positive.")
    for uv, ids, density in groups:
        centre = uv[ids].mean(0)
        uv[ids] = centre + (uv[ids] - centre) * (target / density)
    return {"density": target, "islands": len(groups)}


def _export(doc: UvDocument, params: dict) -> dict:
    from PIL import Image, ImageDraw

    size = int(params.get("size", 1024))
    if not 64 <= size <= 4096:
        raise ValueError("PNG size must be between 64 and 4096 pixels.")
    path = Path(params["path"])
    if path.suffix.lower() != ".png":
        raise ValueError("Choose a .png filename.")
    if any(parent.name.casefold() in ("saves", "cloudsaves", "currentgame", "quicksave")
           or (parent / "chitin.key").is_file() for parent in path.resolve().parents):
        raise ValueError("Choose a folder outside game installations and save directories.")
    image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    count = 0
    for i in sorted(doc.active):
        mesh = doc.meshes[i]
        uv = mesh.uv[doc.channel]
        if uv is None:
            continue
        # Clip distant tiling UVs before converting to the rasterizer's integer range.
        screen = np.clip(uv * (1, -1) + (0, 1), -1e6, 1e6) * (size - 1)
        for face in mesh.faces:
            if np.any((screen[face].max(0) < 0) | (screen[face].min(0) > size - 1)):
                continue
            draw.polygon([tuple(point) for point in screen[face]], outline=(255, 255, 255, 255))
            count += 1
    if not count:
        raise ValueError("There are no UV faces in the 0–1 tile to export.")
    data = BytesIO()
    image.save(data, "PNG")
    with path.open("xb") as target:
        target.write(data.getbuffer())
    return {"path": str(path), "faces": count}


def _spec(label: str, **params: str) -> dict:
    return {"label": label, "params": params}


UV_COMMANDS: dict[str, dict] = {
    "channel": _spec("Switch channel", channel="0 or 1"),
    "meshes": _spec("Choose meshes", ids="list of mesh indices"),
    "mode": _spec("Selection mode", mode="vertex, edge, face or island"),
    "select": _spec("Select", elements="mesh index to element IDs", operation="replace, add or remove", mode="optional selection mode"),
    "pick": _spec("Pick UV", point="U and V", tolerance="UV hit radius", operation="replace, add or remove"),
    "box_select": _spec("Box select", corners="two UV corners", operation="replace, add or remove"),
    "select_all": _spec("Select all"), "select_linked": _spec("Select linked"),
    "frame": _spec("Frame UVs", tile="frame the 0–1 tile instead of the selection"),
    "zoom": _spec("Zoom UV view", factor="positive zoom multiplier", anchor="UV position held under the cursor"),
    "pan": _spec("Pan UV view", delta="delta of the view center in UV coordinates"),
    "background": _spec("UV preview", mode="texture, checker, plain, stretch or density"),
    "move": _spec("Move", u="U offset", v="V offset", snap="grid or pixel", step="grid increment", constrain="axis lock"),
    "rotate": _spec("Rotate", degrees="angle", snap="grid or pixel", step="grid increment", constrain="15-degree steps"),
    "scale": _spec("Scale", u="U factor", v="V factor", snap="grid or pixel", step="grid increment", constrain="uniform scale"),
    "align": _spec("Align", target="left, right, top, bottom, centre_u or centre_v"),
    "distribute": _spec("Distribute", target="u or v"),
    "flip_u": _spec("Flip U"), "flip_v": _spec("Flip V"), "rotate_90": _spec("Rotate 90°"),
    "straighten": _spec("Straighten edges"), "match_density": _spec("Match density", target="texels per model unit, 0 for selection median"),
    "cut": _spec("Cut seam"), "sew": _spec("Sew edges"),
    "pin": _spec("Pin"), "unpin": _spec("Unpin"),
    "relax": _spec("Relax", iterations="number of smoothing passes"), "unfold": _spec("Unfold"),
    "planar": _spec("Planar"), "box": _spec("Box"), "cylinder": _spec("Cylinder"),
    "camera": _spec("From Scene camera", matrices="mesh index to model-view-projection matrix"),
    "auto_unwrap": _spec("Auto unwrap", margin="UV padding"), "pack": _spec("Pack islands", margin="UV padding"),
    "checks": _spec("Check UVs", stretch_limit="maximum anisotropy ratio"),
    "select_issue": _spec("Select issue", faces="(mesh index, face index) pairs"),
    "undo": _spec("Undo"), "redo": _spec("Redo"), "reset": _spec("Reset"),
    "export_png": _spec("Export layout PNG", path="new PNG path", size="64 to 4096 pixels"),
    "apply": _spec("Apply to model"),
}


def run_uv_command(document: UvDocument, command: str, params: dict) -> dict:
    """Run one command. Invalid edits raise ValueError and leave the draft intact."""
    doc = document
    if command not in UV_COMMANDS:
        raise ValueError(f"Unknown UV command {command!r}.")
    if command == "channel":
        channel = int(params["channel"])
        if channel not in (0, 1):
            raise ValueError("Choose channel 0 or 1.")
        doc.channel = channel
    elif command == "meshes":
        doc.active = {int(i) for i in params["ids"]} & set(range(len(doc.meshes)))
        doc.selection.clear()
    elif command == "mode":
        mode = params["mode"]
        if mode not in ("vertex", "edge", "face", "island"):
            raise ValueError("Choose vertex, edge, face or island selection.")
        doc.mode = mode
        doc.selection.clear()
    elif command in ("select", "select_all", "select_linked"):
        return _select(doc, command, params)
    elif command in ("pick", "box_select"):
        return _pick(doc, command, params)
    elif command in ("frame", "zoom", "pan"):
        if command == "frame":
            view = _frame(doc, bool(params.get("tile", False)))
            doc.view_center, doc.view_zoom = view["center"], view["zoom"]
        elif command == "zoom":
            factor = float(params["factor"])
            if not np.isfinite(factor) or factor <= 0:
                raise ValueError("Zoom needs a positive, finite multiplier.")
            anchor = np.asarray(params["anchor"], dtype=float).reshape(2)
            new_zoom = float(np.clip(doc.view_zoom * factor, 1e-10, 500))
            doc.view_center = tuple(anchor + (np.asarray(doc.view_center) - anchor) * (doc.view_zoom / new_zoom))
            doc.view_zoom = new_zoom
        else:
            delta = np.asarray(params["delta"], dtype=float).reshape(2)
            doc.view_center = tuple(np.asarray(doc.view_center) + delta)
        return {"center": doc.view_center, "zoom": doc.view_zoom}
    elif command == "background":
        mode = params["mode"]
        if mode not in ("texture", "checker", "plain", "stretch", "density"):
            raise ValueError("Choose a supported UV background.")
        doc.background = mode
        return {"background": mode}
    elif command == "select_issue":
        elements: dict[int, list[int]] = defaultdict(list)
        for mesh, face in params["faces"]:
            elements[int(mesh)].append(int(face))
        return _select(doc, "select", {"elements": elements, "mode": "face"})
    elif command == "checks":
        return check_uv(doc, float(params.get("stretch_limit", 3)))
    elif command == "export_png":
        return _export(doc, params)
    elif command == "apply":
        if params.get("prepare"):
            return {"pending": doc.prepare_apply()}
        if "pending" in params:
            return {"meshes": doc.commit(params["pending"])}
        return {"meshes": doc.apply()}
    elif command in ("undo", "redo"):
        past, future = (doc.undo, doc.redo) if command == "undo" else (doc.redo, doc.undo)
        if past:
            state = past.pop()
            future.append(doc.snapshot(state))
            doc.restore(state)
            doc.selection.clear()
    else:
        if not doc.active:
            raise ValueError("Choose a mesh first.")
        state = doc.snapshot(doc.active)
        try:
            result = _edit(doc, command, params)
            for i in doc.active:
                uv = doc.meshes[i].uv[doc.channel]
                if uv is not None and not np.isfinite(uv).all():
                    raise ValueError("The operation produced non-finite UVs.")
        except Exception:
            doc.restore(state)
            raise
        doc.undo.append(state)
        del doc.undo[:-30]
        doc.redo.clear()
        for i, (origins, faces, channels, _) in state.items():
            mesh = doc.meshes[i]
            if origins != mesh.origins or not np.array_equal(faces, mesh.faces) or any(
                not np.array_equal(old, new) for old, new in zip(channels, mesh.uv)
            ):
                doc.edited.add(i)
        return result
    return {}


def _edit(doc: UvDocument, command: str, params: dict) -> dict:
    if command in ("move", "rotate", "scale", "flip_u", "flip_v", "rotate_90"):
        return _transform(doc, command, params)
    if command in ("align", "distribute"):
        return _arrange(doc, command, params)
    if command in ("cut", "sew", "straighten"):
        return _edge_command(doc, command)
    if command in ("relax", "unfold"):
        return _solve(doc, command, params)
    if command in ("planar", "box", "cylinder", "camera"):
        return _project(doc, command, params)
    if command in ("pack", "auto_unwrap"):
        return _atlas(doc, command, params)
    if command == "match_density":
        return _match_density(doc, params)
    if command == "reset":
        doc.restore({i: deepcopy(doc.initial[i]) for i in doc.active})
        doc.selection.clear()
    else:
        count = 0
        for i in doc.active:
            vertices = doc.selected_vertices(i)
            pins = doc.meshes[i].pins[doc.channel]
            if command == "pin":
                pins.update(vertices)
            else:
                pins.difference_update(vertices)
            count += len(vertices)
        if not count:
            raise ValueError("Select vertices to pin or unpin.")
        return {"vertices": count}
    return {}
