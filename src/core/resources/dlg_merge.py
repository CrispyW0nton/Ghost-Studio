"""Three-way merge of KOTOR dialogue (.dlg) files.

BASE is the common ancestor (for example TSLRCM's English t3m4.dlg), OURS the file we ship, THEIRS a mod built on BASE
(for example M4-78EP's t3m4.dlg). Node identity is the list index: a mod built on a base keeps the base's nodes at the
same index and appends its own, so index i < len(BASE list) is "the same node" in all three files.

diff3() reports what each side changed against BASE - node field edits, links added / removed, appended nodes - and
marks a node both sides edited differently as a CONFLICT. graft() takes chosen THEIRS links ("E40>R501": the link from
entry 40 to reply 501) into OURS together with every appended THEIRS node they reach, remapped to the end of OURS' lists;
every other OURS node, field and byte stays as it was. Reading and writing go through PyKotor's GFF reader / writer,
which round-trips a retail or TSLRCM .dlg byte-identically, so the output keeps the shape the engine loader expects.
"""
from __future__ import annotations

import copy
import re

from pykotor.resource.formats.gff import GFF, GFFList, GFFStruct, bytes_gff, read_gff

# list name, node letter, link list name inside a node, letter of the nodes its links point at
LISTS = {"E": ("EntryList", "RepliesList", "R"), "R": ("ReplyList", "EntriesList", "E")}
_PICK = re.compile(r"^([ER])(\d+)>([ER])(\d+)$")


def load(data: bytes) -> GFF:
    return read_gff(data)


def dump(gff: GFF) -> bytes:
    return bytes(bytes_gff(gff))


def _canon(value):
    if isinstance(value, GFFStruct):
        return ("struct", value.struct_id, tuple(sorted((label, _canon(v)) for label, _t, v in value)))
    if isinstance(value, GFFList):
        return ("list", tuple(_canon(s) for s in value))
    if hasattr(value, "stringref") and hasattr(value, "_substrings"):
        return ("loc", value.stringref, tuple(sorted((int(k), v) for k, v in value._substrings.items())))
    return repr(value)


def _fields(node: GFFStruct, link_list: str) -> dict:
    return {label: _canon(v) for label, _t, v in node if label != link_list}


def _links(node: GFFStruct, link_list: str) -> list:
    # a link's struct id follows its list position, so it is left out: inserting one link must not "change" the rest
    return [_canon(s)[2] for s in node.get_list(link_list)] if node.exists(link_list) else []


def _nodes(gff: GFF, kind: str) -> GFFList:
    return gff.root.get_list(LISTS[kind][0])


def _link_text(link: GFFStruct, target: str) -> str:
    conds = [("!" if link.exists(n) and link.get_uint8(n) else "") + link.get_resref(a).get()
             for a, n in (("Active", "Not"), ("Active2", "Not2")) if link.exists(a) and str(link.get_resref(a))]
    return f"{target}{link.get_uint32('Index')}" + (" [" + " & ".join(conds) + "]" if conds else "")


def diff3(base: GFF, ours: GFF, theirs: GFF) -> list[dict]:
    """One row per node that OURS or THEIRS changed against BASE (or appended)."""
    rows = []
    for kind, (_name, link_list, target) in LISTS.items():
        b, o, t = _nodes(base, kind), _nodes(ours, kind), _nodes(theirs, kind)
        for i in range(max(len(b), len(o), len(t))):
            row = {"id": f"{kind}{i}", "conflict": False}
            for side, lst in (("ours", o), ("theirs", t)):
                if i >= len(lst):
                    continue
                node = lst.at(i)
                if i >= len(b):
                    row[side] = "new"
                    row[side + "_links"] = [_link_text(s, target) for s in node.get_list(link_list)] if node.exists(link_list) else []
                    continue
                bn = b.at(i)
                f_b, f_s = _fields(bn, link_list), _fields(node, link_list)
                changed = sorted(k for k in set(f_b) | set(f_s) if f_b.get(k) != f_s.get(k))
                l_b, l_s = _links(bn, link_list), _links(node, link_list)
                added = [_link_text(node.get_list(link_list).at(j), target) for j, c in enumerate(l_s) if c not in l_b]
                removed = [_link_text(bn.get_list(link_list).at(j), target) for j, c in enumerate(l_b) if c not in l_s]
                if changed or added or removed:
                    row[side] = "edited"
                    row[side + "_fields"], row[side + "_links_added"], row[side + "_links_removed"] = changed, added, removed
            if row.get("ours") == "edited" and row.get("theirs") == "edited" and i < len(b) and i < len(o) and i < len(t):
                row["conflict"] = _fields(o.at(i), link_list) != _fields(t.at(i), link_list) or \
                    _links(o.at(i), link_list) != _links(t.at(i), link_list)
            if row.get("ours") == "new" and row.get("theirs") == "new":
                row["conflict"] = _canon(o.at(i)) != _canon(t.at(i))
            if "ours" in row or "theirs" in row:
                rows.append(row)
    return rows


def graft(base: GFF, ours: GFF, theirs: GFF, picks: list[str]) -> tuple[GFF, dict]:
    """Copy each picked THEIRS link (and the appended THEIRS nodes it reaches) into a copy of OURS.

    Returns (merged, map) where map["E295"] = "E295" style gives THEIRS node -> merged node for every grafted node.
    """
    merged = copy.deepcopy(ours)
    base_len = {k: len(_nodes(base, k)) for k in LISTS}
    for k in LISTS:
        if len(_nodes(merged, k)) < base_len[k]:
            raise ValueError(f"OURS {LISTS[k][0]} is shorter than BASE: its nodes are not index-aligned with BASE")
    mapping: dict[str, str] = {}
    todo = []

    def need(kind: str, idx: int) -> int:
        if idx < base_len[kind]:
            return idx  # a BASE node: same index in OURS
        key = f"{kind}{idx}"
        if key not in mapping:
            new_idx = len(_nodes(merged, kind)) + sum(1 for v in mapping.values() if v[0] == kind)
            mapping[key] = f"{kind}{new_idx}"
            todo.append((kind, idx, new_idx))
        return int(mapping[key][1:])

    links = []
    for pick in picks:
        m = _PICK.match(pick.strip())
        if not m or LISTS[m.group(1)][2] != m.group(3):
            raise ValueError(f"bad pick {pick!r}: use E<i>>R<j> or R<i>>E<j>")
        pk, pi, tk, ti = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
        parent = _nodes(theirs, pk).at(pi)
        lst = parent.get_list(LISTS[pk][1])
        pos = [j for j in range(len(lst)) if lst.at(j).get_uint32("Index") == ti]
        if not pos:
            raise ValueError(f"THEIRS {pk}{pi} has no link to {tk}{ti}")
        links.append((pk, pi, pos[0], copy.deepcopy(lst.at(pos[0])), need(tk, ti)))
    new_nodes: dict[str, list] = {"E": [], "R": []}
    while todo:
        kind, idx, new_idx = todo.pop(0)
        node = copy.deepcopy(_nodes(theirs, kind).at(idx))
        node.struct_id = new_idx
        link_list, target = LISTS[kind][1], LISTS[kind][2]
        if node.exists(link_list):
            for s in node.get_list(link_list):
                s.set_uint32("Index", need(target, s.get_uint32("Index")))
        new_nodes[kind].append((new_idx, node))
    # PyKotor's get_list() returns a shallow copy (the structs are shared): grown lists are written back with set_list
    for kind in LISTS:
        lst = _nodes(merged, kind)
        for new_idx, node in sorted(new_nodes[kind], key=lambda x: x[0]):
            assert new_idx == len(lst), (kind, new_idx, len(lst))
            lst.append(node)
        merged.root.set_list(LISTS[kind][0], lst)
    for pk, pi, pos, link, new_target in links:
        link.set_uint32("Index", new_target)
        parent = _nodes(merged, pk).at(pi)
        lst = parent.get_list(LISTS[pk][1])
        lst.insert(min(pos, len(lst)), link)
        parent.set_list(LISTS[pk][1], lst)
    _check_links(merged)
    for kind in LISTS:
        if len(_nodes(merged, kind)) != len(_nodes(ours, kind)) + len(new_nodes[kind]):
            raise RuntimeError(f"{LISTS[kind][0]} did not grow by {len(new_nodes[kind])}")
    return merged, mapping


def _check_links(gff: GFF) -> None:
    n = {k: len(_nodes(gff, k)) for k in LISTS}
    for kind, (_name, link_list, target) in LISTS.items():
        for i, node in enumerate(_nodes(gff, kind)):
            if node.exists(link_list):
                for s in node.get_list(link_list):
                    if s.get_uint32("Index") >= n[target]:
                        raise ValueError(f"{kind}{i} links to {target}{s.get_uint32('Index')} past the end")
    for s in gff.root.get_list("StartingList"):
        if s.get_uint32("Index") >= n["E"]:
            raise ValueError(f"StartingList links to E{s.get_uint32('Index')} past the end")


def report(rows: list[dict]) -> str:
    """The conflict view as text: one line per changed node, CONFLICT rows first."""
    out = []
    for r in sorted(rows, key=lambda r: (not r["conflict"], r["id"][0], int(r["id"][1:]))):
        parts = []
        for side in ("ours", "theirs"):
            if side not in r:
                continue
            if r[side] == "new":
                parts.append(f"{side}=new links={r.get(side + '_links')}")
            else:
                bits = [f"fields={','.join(r[side + '_fields'])}" if r[side + "_fields"] else "",
                        f"+links={r[side + '_links_added']}" if r[side + "_links_added"] else "",
                        f"-links={r[side + '_links_removed']}" if r[side + "_links_removed"] else ""]
                parts.append(f"{side}=edited " + " ".join(b for b in bits if b))
        out.append(("CONFLICT " if r["conflict"] else "         ") + f"{r['id']:<6} " + " | ".join(parts))
    return "\n".join(out)
