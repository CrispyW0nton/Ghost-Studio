"""Set the text or strref of CExoLocString fields in a GFF (DLG, UTC, UTI, ...) without changing its structure.

Use for translation fixes in shipped mod files (Kotor Academy RUSS63, Dec 8 2026: Russian lines left in M4-78EP
dialogue). Only the field-data block changes: the new CExoLocString goes back into its old slot when it fits, otherwise
it is appended to the end of the field-data block and the field is pointed at it (the blocks after field data move,
their header offsets with them). Structs, fields, labels, field indices and list indices keep their order and values,
so node indices, links and scripts are untouched. Works on raw GFF V3.2 bytes, without PyKotor's writer (which
re-serializes the whole file).

Paths address a field from the root struct: ``EntryList[3].Text``, ``ReplyList[0].Text``, ``FirstName`` (UTC).
"""
from __future__ import annotations

import re
import struct
from typing import Optional

_STEP = re.compile(r"([A-Za-z0-9_]+)(?:\[(\d+)\])?$")


def _header(b: bytes):
    return list(struct.unpack_from("<12I", b, 8))


def _label(b: bytes, h, li: int) -> str:
    lo = h[4]
    return b[lo + 16 * li: lo + 16 * li + 16].split(b"\0", 1)[0].decode("latin-1")


def _struct_fields(b: bytes, h, si: int) -> dict:
    so, fo, fio = h[0], h[2], h[8]
    _t, d, n = struct.unpack_from("<iII", b, so + 12 * si)
    idx = [d] if n == 1 else [struct.unpack_from("<I", b, fio + d + 4 * k)[0] for k in range(n)]
    out = {}
    for fi in idx:
        t, li, v = struct.unpack_from("<3I", b, fo + 12 * fi)
        out[_label(b, h, li)] = (t, v, fi)
    return out


def resolve_field(data: bytes, path: str) -> int:
    """Return the field index that ``path`` (e.g. ``EntryList[3].Text``) names, starting at the root struct."""
    b, h = bytes(data), _header(data)
    si, steps = 0, path.split(".")
    for n, step in enumerate(steps):
        m = _STEP.match(step)
        if not m:
            raise ValueError(f"bad path step {step!r}")
        name, idx = m.group(1), m.group(2)
        fields = _struct_fields(b, h, si)
        if name not in fields:
            raise KeyError(f"{'.'.join(steps[:n + 1])}: no field {name!r}")
        t, v, fi = fields[name]
        if idx is not None:
            if t != 15:
                raise ValueError(f"{name} is type {t}, not a list")
            lio = h[10]
            count = struct.unpack_from("<I", b, lio + v)[0]
            k = int(idx)
            if k >= count:
                raise IndexError(f"{name}[{k}] but the list has {count}")
            si = struct.unpack_from("<I", b, lio + v + 4 + 4 * k)[0]
        elif n == len(steps) - 1:
            return fi
        elif t == 14:
            si = v
        else:
            raise ValueError(f"{name} is type {t}, not a struct")
    raise ValueError(f"{path} ends at a struct, not a field")


def read_locstring(data: bytes, field_index: int) -> tuple[int, list[tuple[int, bytes]]]:
    """(strref, [(language id * 2 + gender, raw text bytes), ...]) of a CExoLocString field."""
    h = _header(data)
    t, _li, v = struct.unpack_from("<3I", data, h[2] + 12 * field_index)
    if t != 12:
        raise ValueError(f"field {field_index} is type {t}, not CExoLocString")
    p = h[6] + v
    _total, strref, count = struct.unpack_from("<IiI", data, p)
    q, subs = p + 12, []
    for _ in range(count):
        sid, n = struct.unpack_from("<II", data, q)
        subs.append((sid, bytes(data[q + 8: q + 8 + n])))
        q += 8 + n
    return strref, subs


def set_locstring(data: bytes, field_index: int, *, text: Optional[str] = None, strref: Optional[int] = None,
                  string_id: int = 0, encoding: str = "cp1252") -> bytes:
    """Return a copy of ``data`` with one CExoLocString replaced.

    text=None and strref=N  -> strref N, no inline sub-strings (the game shows TLK line N).
    text="..."              -> one inline sub-string (string_id 0 = English male) and strref (default -1).
    """
    if text is None and strref is None:
        raise ValueError("give text, strref or both")
    b = bytearray(data)
    h = _header(b)
    fo, do, ds = h[2], h[6], h[7]
    t, li, v = struct.unpack_from("<3I", b, fo + 12 * field_index)
    if t != 12:
        raise ValueError(f"field {field_index} is type {t}, not CExoLocString")
    old_len = 4 + struct.unpack_from("<I", b, do + v)[0]
    body = struct.pack("<iI", -1 if strref is None else int(strref), 0 if text is None else 1)
    if text is not None:
        raw = text.encode(encoding)
        body += struct.pack("<II", string_id, len(raw)) + raw
    blob = struct.pack("<I", len(body)) + body
    if len(blob) <= old_len:
        b[do + v: do + v + old_len] = blob + b"\0" * (old_len - len(blob))  # old slot; the tail becomes an unused gap
        return bytes(b)
    insert_at = do + ds
    b[insert_at:insert_at] = blob
    delta = len(blob)
    for k in (0, 2, 4, 6, 8, 10):  # move every block that started after the field data
        if h[k] >= insert_at and not (k == 6):
            h[k] += delta
    h[7] = ds + delta
    struct.pack_into("<12I", b, 8, *h)
    struct.pack_into("<3I", b, h[2] + 12 * field_index, t, li, ds)
    return bytes(b)


__all__ = ["resolve_field", "read_locstring", "set_locstring"]
