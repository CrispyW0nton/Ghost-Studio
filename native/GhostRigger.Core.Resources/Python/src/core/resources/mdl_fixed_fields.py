"""Fixed-width field edits on binary KOTOR I / II MDLs, with no change to geometry, UVs, weights or layout.

- iter_mesh_texture_fields: every mesh node's diffuse texture and lightmap field (32-byte fixed strings), found by walking
  the node tree (same walk as core.stock_modules.stock_module_mdl_patch, standard library only).
- set_fixed_resref: overwrite one 32-byte field.
- rename_model: same-length rename of the geometry name (model header +8), of the matching name-table string(s) and of
  every animation root (animation header +88) that named the old model, so a copy saved under a new resref carries its
  own name and keeps its animations (a character's animations are usually rooted at the model name). The MDX holds no
  names and stays byte-identical.
- changed_ranges: byte ranges that differ between two equal-size files (for readback gates).
"""
from __future__ import annotations

import struct

BASE = 12
NODE_HEADER_SIZE = 80
NODE_FLAG_MESH = 32
MODEL_NAME_ABS = BASE + 8
MODEL_ROOT_OFFSET_ABS = BASE + 40
NAME_TABLE_OFFSET_ABS = BASE + 80 + 104
NAME_COUNT_ABS = BASE + 80 + 108
ANIM_ARRAY_ABS = BASE + 80 + 8
ANIM_ROOT_OFFSET = 88
MESH_TEXTURE_OFFSET = 88
MESH_LIGHTMAP_OFFSET = 120
FIXED = 32


def _u16(d, o):
    return struct.unpack_from("<H", d, o)[0] if 0 <= o and o + 2 <= len(d) else 0


def _u32(d, o):
    return struct.unpack_from("<I", d, o)[0] if 0 <= o and o + 4 <= len(d) else 0


def _abs(d, rel):
    a = BASE + rel
    return a if 0 <= rel < 0xFFFFFFFF and BASE <= a < len(d) else None


def _cstr(d, o, n=None):
    end = d.find(b"\0", o, None if n is None else o + n)
    end = (o + n if n is not None else len(d)) if end < 0 else end
    return d[o:end].decode("latin-1")


def name_table(d: bytes) -> list[tuple[str, int]]:
    """(name, absolute string offset) for every entry of the node-name table."""
    t = _abs(d, _u32(d, NAME_TABLE_OFFSET_ABS))
    n = min(_u32(d, NAME_COUNT_ABS), 10000)
    out = []
    for i in range(n if t is not None else 0):
        s = _abs(d, _u32(d, t + 4 * i))
        out.append(("", -1) if s is None else (_cstr(d, s), s))
    return out


def anim_root_fields(d: bytes) -> list[tuple[str, int]]:
    """(animation root name, absolute offset of its 32-byte field) for every animation header."""
    arr = _abs(d, _u32(d, ANIM_ARRAY_ABS))
    n = min(_u32(d, ANIM_ARRAY_ABS + 4), 10000)
    out = []
    for i in range(n if arr is not None else 0):
        a = _abs(d, _u32(d, arr + 4 * i))
        if a is not None and a + ANIM_ROOT_OFFSET + FIXED <= len(d):
            out.append((_cstr(d, a + ANIM_ROOT_OFFSET, FIXED), a + ANIM_ROOT_OFFSET))
    return out


def model_name(d: bytes) -> str:
    return _cstr(d, MODEL_NAME_ABS, FIXED)


def iter_mesh_texture_fields(d: bytes) -> list[dict]:
    names = [n for n, _ in name_table(d)]
    root = _abs(d, _u32(d, MODEL_ROOT_OFFSET_ABS))
    out, stack, seen = [], [root] if root is not None else [], set()
    while stack:
        node = stack.pop()
        if node in seen or node + NODE_HEADER_SIZE > len(d):
            continue
        seen.add(node)
        idx = _u16(d, node + 4)
        nm = names[idx] if idx < len(names) else f"node_{idx}"
        if _u16(d, node) & NODE_FLAG_MESH:
            t, lm = node + NODE_HEADER_SIZE + MESH_TEXTURE_OFFSET, node + NODE_HEADER_SIZE + MESH_LIGHTMAP_OFFSET
            if lm + FIXED <= len(d):
                out.append({"node": nm, "node_offset": node, "texture_offset": t, "lightmap_offset": lm,
                            "texture": _cstr(d, t, FIXED), "lightmap": _cstr(d, lm, FIXED)})
        arr = _abs(d, _u32(d, node + 44))
        for i in range(min(_u32(d, node + 48), 10000) if arr is not None else 0):
            c = _abs(d, _u32(d, arr + 4 * i))
            if c is not None:
                stack.append(c)
    return out


def set_fixed_resref(buf: bytearray, offset: int, value: str) -> None:
    raw = value.encode("ascii")
    if len(raw) > 16 or not value or value != value.lower():
        raise ValueError(f"bad resref {value!r}")
    buf[offset:offset + FIXED] = raw + b"\0" * (FIXED - len(raw))


def rename_model(buf: bytearray, old: str, new: str) -> list[int]:
    """Same-length rename: geometry name field + every name-table string and animation root equal to old.
    Returns changed offsets."""
    if len(old) != len(new):
        raise ValueError("rename_model needs a same-length name (keeps every offset)")
    if model_name(buf).lower() != old.lower():
        raise ValueError(f"model name is {model_name(buf)!r}, expected {old!r}")
    set_fixed_resref(buf, MODEL_NAME_ABS, new.lower())
    hits = [MODEL_NAME_ABS]
    for nm, off in name_table(bytes(buf)):
        if off >= 0 and nm.lower() == old.lower():
            buf[off:off + len(new)] = new.lower().encode("ascii")
            hits.append(off)
    for nm, off in anim_root_fields(bytes(buf)):
        if nm.lower() == old.lower():
            buf[off:off + len(new)] = new.lower().encode("ascii")
            hits.append(off)
    return hits


def changed_ranges(a: bytes, b: bytes) -> list[tuple[int, int]]:
    if len(a) != len(b):
        raise ValueError(f"size differs {len(a)} vs {len(b)}")
    out, start = [], None
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y and start is None:
            start = i
        elif x == y and start is not None:
            out.append((start, i)); start = None
    if start is not None:
        out.append((start, len(a)))
    return out
