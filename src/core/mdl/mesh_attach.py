"""Attach a rigid triangle mesh under an existing node of a binary KOTOR model, keeping every source byte.

The new node is a non-skin trimesh child of PARENT, so it follows PARENT through every animation (a launcher on a
forearm, a scope on a rifle). It takes PARENT's material settings (texture, diffuse / ambient, render flags) unless told
otherwise, identity position / orientation (the mesh coordinates are PARENT's local space) and no shadow by default.

The write goes through MDLBinaryWriter.append_branch_meshes_bytes: the source MDL / MDX stay byte-identical at their
original offsets (animations included) and only the header counts, the name table and PARENT's child array are
re-pointed. Rename the result with core.resources.mdl_fixed_fields.rename_model to save it under a new resref.
"""
from __future__ import annotations

import math
import struct

BASE = 12
GEOMETRY_NODE_COUNT_ABS = BASE + 44
MODEL_ROOT_OFFSET_ABS = BASE + 40
NAME_TABLE_OFFSET_ABS = BASE + 184


def read_obj(path: str) -> tuple[list, list, list]:
    """Minimal OBJ reader: positions, UVs and triangles (v/vt per corner). Polygons are fanned into triangles.
    Every distinct (v, vt) corner becomes one mesh vertex, as KOTOR meshes keep one UV per vertex."""
    pos, uv, verts, uvs, faces, index = [], [], [], [], [], {}
    for line in open(path, encoding="utf-8"):
        p = line.split()
        if not p:
            continue
        if p[0] == "v":
            pos.append(tuple(float(x) for x in p[1:4]))
        elif p[0] == "vt":
            uv.append((float(p[1]), float(p[2])))
        elif p[0] == "f":
            corners = []
            for c in p[1:]:
                s = c.split("/")
                key = (int(s[0]) - 1, int(s[1]) - 1 if len(s) > 1 and s[1] else -1)
                if key not in index:
                    index[key] = len(verts)
                    verts.append(pos[key[0]])
                    uvs.append(uv[key[1]] if key[1] >= 0 else (0.0, 0.0))
                corners.append(index[key])
            for k in range(1, len(corners) - 1):
                faces.append((corners[0], corners[k], corners[k + 1]))
    return verts, faces, uvs


def vertex_normals(verts: list, faces: list) -> list:
    acc = [[0.0, 0.0, 0.0] for _ in verts]
    for a, b, c in faces:
        u = [verts[b][i] - verts[a][i] for i in range(3)]
        v = [verts[c][i] - verts[a][i] for i in range(3)]
        n = (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])
        for i in (a, b, c):
            for k in range(3):
                acc[i][k] += n[k]
    out = []
    for n in acc:
        length = math.sqrt(sum(x * x for x in n)) or 1.0
        out.append(tuple(x / length for x in n))
    return out


def build_rigid_node(model, parent_name: str, name: str, verts: list, faces: list, uvs: list, *,
                     normals: list | None = None, texture: str | None = None, template_name: str | None = None,
                     shadow: bool = False):
    """A new trimesh node NAME for PARENT (not yet linked into the model tree)."""
    parent = model.find_node(parent_name)
    if parent is None:
        raise ValueError(f"no node {parent_name!r}")
    if model.find_node(name) is not None:
        raise ValueError(f"node {name!r} already exists")
    template = model.find_node(template_name) if template_name else parent
    if template is None or not template.is_mesh or template.is_skin:
        raise ValueError(f"template {template_name or parent_name!r} must be a plain trimesh")
    if len(uvs) != len(verts) or not faces:
        raise ValueError("one UV per vertex and at least one face are required")
    if any(max(f) >= len(verts) for f in faces):
        raise ValueError("a face points past the vertex list")
    node = template.clone_shallow()
    node.name = name
    node.children = []
    node.parent = parent
    node.vertices = [tuple(map(float, v)) for v in verts]
    node.faces = [tuple(f) for f in faces]
    node.face_uvs = [tuple(f) for f in faces]
    node.face_mats = [0] * len(faces)
    node.face_surface_mats = [0] * len(faces)
    node.uvs = [tuple(map(float, t)) for t in uvs]
    node.uvs_2, node.uvs_3 = [], []
    node.normals = normals or vertex_normals(node.vertices, node.faces)
    node.tangents = []
    node.has_shadow = shadow
    if texture:
        node.texture = texture
        node.texture_names = [texture]
    ctl = []
    for c in template.controllers or []:
        c = dict(c)
        if c.get("name") == "position":
            c["times"], c["values"] = [0.0], [[0.0, 0.0, 0.0]]
        elif c.get("name") == "orientation":
            c["times"], c["values"] = [0.0], [[0.0, 0.0, 0.0, 1.0]]
        ctl.append(c)
    node.controllers = ctl
    node.position = (0.0, 0.0, 0.0)
    node.rotation = (0.0, 0.0, 0.0, 1.0)
    if callable(getattr(node, "compute_bounds", None)):
        node.compute_bounds()
    return node


def build_dummy_node(model, parent, name: str, position, template_name: str | None = None):
    """A dummy NAME at POSITION in PARENT's local space (a marker such as a muzzle), linked under PARENT."""
    if model.find_node(name) is not None:
        raise ValueError(f"node {name!r} already exists")
    template = model.find_node(template_name) if template_name else None
    if template is None:
        stack = [model.root_node]
        while stack and template is None:
            n = stack.pop()
            if n is not model.root_node and getattr(n, "is_dummy", False) and not n.is_mesh:
                template = n
            stack.extend(n.children or [])
    if template is None or template.is_mesh:
        raise ValueError("no plain dummy node to use as a template")
    node = template.clone_shallow()
    node.name = name
    node.children = []
    node.parent = parent
    ctl = []
    for c in template.controllers or []:
        c = dict(c)
        if c.get("name") == "position":
            c["times"], c["values"] = [0.0], [[float(v) for v in position]]
        elif c.get("name") == "orientation":
            c["times"], c["values"] = [0.0], [[0.0, 0.0, 0.0, 1.0]]
        ctl.append(c)
    node.controllers = ctl
    node.position = tuple(float(v) for v in position)
    node.rotation = (0.0, 0.0, 0.0, 1.0)
    parent.children.append(node)
    return node


def node_offset(mdl: bytes, name: str) -> int:
    """Offset (relative to the 12-byte file header) of the geometry node called NAME."""
    u16 = lambda o: struct.unpack_from("<H", mdl, o)[0]
    u32 = lambda o: struct.unpack_from("<I", mdl, o)[0]
    table, count = u32(NAME_TABLE_OFFSET_ABS), u32(NAME_TABLE_OFFSET_ABS + 4)
    names = []
    for i in range(count):
        s = BASE + u32(BASE + table + 4 * i)
        names.append(mdl[s:mdl.index(b"\0", s)].decode("latin-1").lower())
    stack, seen = [u32(MODEL_ROOT_OFFSET_ABS)], set()
    while stack:
        rel = stack.pop()
        if rel in seen:
            continue
        seen.add(rel)
        idx = u16(BASE + rel + 4)
        if idx < len(names) and names[idx] == name.lower():
            return rel
        arr, n = u32(BASE + rel + 44), u32(BASE + rel + 48)
        stack.extend(u32(BASE + arr + 4 * i) for i in range(n))
    raise ValueError(f"node {name!r} not in the geometry tree")


def append_rigid_mesh_bytes(source_mdl: bytes, source_mdx: bytes, model, node, writer) -> tuple[bytes, bytes]:
    """Append NODE (from build_rigid_node on MODEL, loaded from SOURCE) under its parent. WRITER = MDLBinaryWriter().
    MODEL is consumed: its root keeps only NODE and its animations are dropped (it serves as the layer model)."""
    parent_rel = node_offset(source_mdl, node.parent.name)
    span = struct.unpack_from("<I", source_mdl, GEOMETRY_NODE_COUNT_ABS)[0]
    model.root_node.children = [node]
    model.animations = []
    # clones carry their template's supernode number; number the branch the way the appender will (span + DFS order)
    order, stack = [], [node]
    while stack:
        n = stack.pop(0)
        order.append(n)
        stack[:0] = list(n.children or [])
    for i, n in enumerate(order):
        n.number = n.index = span + i
    return writer.append_branch_meshes_bytes(source_mdl, source_mdx, model, parent_rel, span)
