"""Module resource, geometry and texture budgets; structural archive comparison."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from pathlib import Path
from typing import Any

from pykotor.resource.formats.gff import GFFFieldType, read_gff

from src.core.scripting.data_authoring import TwoDADocument

from .release_tools import Finding, Resource, gff_fields, inventory, model_for, texture_details


_MIB = 1024 * 1024


def module_budget(resources: list[Resource], install: Any = None) -> list[Finding]:
    findings = []
    totals: dict[tuple[str, str], int] = defaultdict(int)
    memory: dict[str, int] = defaultdict(int)
    room_names: set[str] = set()
    for r in resources:
        if r.key[1] == "lyt":
            try:
                from pykotor.resource.formats.lyt import read_lyt
                room_names.update(str(room.model).casefold() for room in read_lyt(r.data()).rooms)
            except Exception as exc:
                findings.append(Finding("Warning", r.location, f"Room layout could not be read: {exc}", "Check the LYT."))
    for r in resources:
        group = r.location.rsplit("/", 1)[0] if r.member is not None else "Loose resources"
        totals[group, r.key[1]] += r.size
        try:
            if r.key[1] == "mdl":
                model = model_for(r, resources, install)
                triangles = sum(len(node.mesh.faces) for node in model.all_nodes() if node.mesh is not None)
                vertices = sum(len(node.mesh.vertex_positions) for node in model.all_nodes() if node.mesh is not None)
                # Position, normal, tangent, two UV sets, weights, indices: conservative vertex estimate.
                memory[group] += 64 * vertices + 12 * triangles
                kind = "Room" if r.key[0] in room_names else "Model"
                findings.append(Finding("Warning" if triangles > 100_000 else "Info", r.location,
                                        f"{kind}: {triangles:,} triangles · {vertices:,} vertices.",
                                        "Review geometry density and split oversized rooms when appropriate."))
            elif r.key[1] in {"tpc", "tga"}:
                width, height, levels, _, _, gpu_bytes = texture_details(r)
                memory[group] += gpu_bytes
                findings.append(Finding("Info", r.location,
                    f"{width} × {height}, {levels} level(s), {gpu_bytes / _MIB:.2f} MiB estimated texture memory.",
                    "Driver allocation and decompression can increase this estimate."))
        except Exception as exc:
            findings.append(Finding("Warning", r.location, f"Budget estimate unavailable: {exc}", "Repair or inspect this asset."))
    for (group, ext), size in sorted(totals.items()):
        findings.append(Finding("Info", group, f"{ext.upper()}: {size:,} bytes ({size / _MIB:.2f} MiB).",
                                "Serialized resource size; not resident process memory."))
    for group, estimate in sorted(memory.items()):
        findings.append(Finding("Warning" if estimate >= 512 * _MIB else "Info", group,
                                f"Estimated geometry + texture bytes: {estimate / _MIB:.1f} MiB.",
                                "32-bit games typically have 2 GiB user address space (up to 4 GiB with LAA on 64-bit Windows). "
                                "Allow headroom for engine, modules, decoded textures and fragmentation; estimates are not measured residency."))
    if sum(memory.values()) >= 1024 * _MIB:
        findings.append(Finding("Warning", "Project", f"Combined asset estimate is {sum(memory.values()) / _MIB:.0f} MiB.",
                                "Check actual concurrently loaded modules and reserve process headroom."))
    return findings


def _canonical_value(kind: GFFFieldType, value: Any) -> Any:
    if kind == GFFFieldType.Struct:
        return ("struct", value.struct_id)
    if kind == GFFFieldType.List:
        return ("list", tuple(s.struct_id for s in value))
    if kind == GFFFieldType.Binary:
        return ("binary", len(value), hashlib.sha256(value).hexdigest())
    if kind == GFFFieldType.LocalizedString:
        return ("localized", value.stringref, tuple(sorted((str(k), str(v)) for k, v in value.to_dict().items())))
    if kind == GFFFieldType.ResRef:
        return str(value)
    if kind in {GFFFieldType.Vector3, GFFFieldType.Vector4}:
        return tuple(value)
    return value


def gff_diff(before: bytes, after: bytes) -> list[tuple[str, Any, Any]]:
    """Compare field paths without normalizing or rebuilding either source document."""
    a, b = read_gff(before), read_gff(after)
    def flatten(document):
        return {name: (kind, _canonical_value(kind, value))
                for name, kind, value in gff_fields(document.root)}
    old, new = flatten(a), flatten(b)
    differences = []
    if a.root.struct_id != b.root.struct_id:
        differences.append(("<root struct ID>", a.root.struct_id, b.root.struct_id))
    if a.content != b.content:
        differences.append(("<GFF content>", a.content, b.content))
    for path in sorted(old.keys() | new.keys()):
        if old.get(path) != new.get(path):
            differences.append((path, old.get(path), new.get(path)))
    return differences


def twoda_diff(before: bytes, after: bytes) -> list[tuple[str, str, str]]:
    a, b = TwoDADocument.load(before), TwoDADocument.load(after)
    differences = []
    if len(set(a.labels)) != len(a.labels) or len(set(b.labels)) != len(b.labels):
        raise ValueError("Duplicate 2DA row labels make cell comparison ambiguous.")
    old = {label: i for i, label in enumerate(a.labels)}
    new = {label: i for i, label in enumerate(b.labels)}
    if tuple(a.labels) != tuple(b.labels):
        if set(a.labels) == set(b.labels):
            differences.append(("Row order", str(tuple(a.labels)), str(tuple(b.labels))))
    for label in sorted(old.keys() | new.keys()):
        if label not in old:
            differences.append((f"Row {label}", "<absent>", "<added>"))
        elif label not in new:
            differences.append((f"Row {label}", "<present>", "<removed>"))
        for header in sorted(set(a.headers) | set(b.headers)):
            x = a.cell(old[label], header) if label in old and header in a.headers else "<absent>"
            y = b.cell(new[label], header) if label in new and header in b.headers else "<absent>"
            if x != y:
                differences.append((f"Row {label} / {header}", x, y))
    return differences


def _display(value: Any) -> str:
    if value is None:
        return "<absent>"
    text = str(value)
    return text if len(text) <= 240 else text[:237] + "..."


def compare_modules(before: Path, after: Path) -> list[Finding]:
    """Compare one archive or folder on each side by resource name and type."""
    a, errors_a = inventory(before)
    b, errors_b = inventory(after)
    findings = errors_a + errors_b
    def by_key(rows: list[Resource]):
        indexed = {}
        for row in rows:
            if row.key in indexed:
                raise ValueError(f"Ambiguous resource {row.filename}; select a single module or loose folder.")
            indexed[row.key] = row
        return indexed
    left, right = by_key(a), by_key(b)
    for key in sorted(left.keys() | right.keys()):
        if key not in left:
            findings.append(Finding("Info", right[key].location, "Added resource.", "Review the new payload."))
            continue
        if key not in right:
            findings.append(Finding("Info", left[key].location, "Removed resource.", "Check that no remaining resources refer to it."))
            continue
        old, new = left[key], right[key]
        try:
            old_data, new_data = old.data(), new.data()
            if hashlib.sha256(old_data).digest() == hashlib.sha256(new_data).digest():
                continue
            findings.append(Finding("Info", new.location, f"Changed resource ({len(old_data):,} → {len(new_data):,} bytes).",
                                    f"Baseline: {old.location}"))
            details = gff_diff(old_data, new_data) if new.kind.is_gff() else (
                twoda_diff(old_data, new_data) if key[1] == "2da" else []
            )
            for path, previous, current in details:
                findings.append(Finding("Info", new.location, f"{path}: {_display(previous)} → {_display(current)}",
                                        "Review this field or cell against the baseline."))
        except Exception as exc:
            findings.append(Finding("Warning", new.location, f"Could not compare details: {exc}", "Inspect this resource manually."))
    if not findings:
        findings.append(Finding("Info", "Comparison", "No resource content differences.", "Both inputs contain the same resource bytes."))
    return findings
