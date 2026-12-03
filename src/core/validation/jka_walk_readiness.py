"""JKA-ready walkmesh gate for KOTOR II modules (Kotor Academy / Jedi Academy passthrough).

Kotor Academy runs a hidden Jedi Academy (OpenJK SP) under KOTOR II and moves the player with JA's box hull
(32 x 32 units at 36 JA units per metre = 0.889 m, 18-unit steps = 0.5 m, MIN_WALK_NORMAL 0.7). A module's JA collision
map is generated from its K2 walkmesh, so walkmesh shapes the hull cannot follow make the JA collision gates fail
(Dathomir DXM_101, Nov 2026: 2,681 walkable gaps narrower than the hull). This gate measures the authored walkmesh
against the hull at authoring time, before any JA conversion. Criteria (fixed before measuring; unmeasured = FAIL):

* ``map.jka.walk.gap``     patches of closing(W) - W (disk of radius hull/2) deeper than 0.14 m (a 90 degree corner
                           fillet is 0.13 m) or elongated cracks (half-perimeter >= 1 m, area >= 0.05 m2); < 0.02 m2 ignored.
* ``map.jka.walk.sliver``  patches of W - opening(W), same thresholds.
                           Ruling (HQ, 3 Dec 2026). This criterion was changed AFTER the first measurements, so the strict
                           count is always reported beside the ruled one. The disk model flags every plain right-angle outer
                           corner of a walkmesh: a 90 degree corner leaves depth R(sqrt(2)-1) = 0.184 m and about 0.042 m2,
                           above the 0.14 m threshold. A sliver that is one plain convex outer corner of W counts as INFO
                           ``map.jka.walk.sliver_convex_corner``, with its measurement, when it has two straight legs along
                           W's boundary, an opening angle >= 80 degrees and an area <= 0.05 m2. Every other sliver stays a
                           finding. ``counts['sliver']`` is the ruled count; ``counts['sliver_strict']`` is the count under
                           the original criterion.
* ``map.jka.walk.steep``   walkable faces with normal z < 0.7 (steeper than JA can walk; stairs must be ramps).
* ``map.jka.walk.step``    walkable perimeter edges coinciding in XY (1 cm) with another at more than 0.5 m height difference.
* ``map.jka.walk.clearance`` IFO entry, GIT waypoints / creatures, door approaches (1 m either side on both door axes,
                           the points inside W) and caller points must lie inside W at >= 0.45 m from its boundary.

W is the XY union of every walkable face of every room WOK (one height sheet; overlap is reported). Findings are
WARNING by default (the gate is advisory for modules that will never run in JKA mode); ``strict=True`` makes them
BLOCKING. A finding listed in ``accepted_exceptions`` (code, x, y within 0.5 m) is kept as INFO with its measurement.
Requires ``shapely``; without it the gate reports itself unmeasured (BLOCKING). Callers supply resource bytes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import struct
from typing import Any, Iterable, Mapping

from .validation_bus import ValidationIssue, ValidationReport, ValidationSeverity, ValidationSubsystem

JA_UNITS_PER_METRE = 36.0
HULL_M = 32.0 / JA_UNITS_PER_METRE
RADIUS_M = HULL_M / 2.0
STEP_M = 18.0 / JA_UNITS_PER_METRE
MIN_WALK_NORMAL_Z = 0.7
CLEARANCE_M = 0.45
DEPTH_M, CRACK_HALF_PERIMETER_M, CRACK_AREA_M2, MIN_AREA_M2 = 0.14, 1.0, 0.05, 0.02
EXCEPTION_MATCH_M = 0.5
CONVEX_CORNER_MIN_ANGLE_DEG, CONVEX_CORNER_MAX_AREA_M2 = 80.0, 0.05   # ruling, see the module docstring
_ON_BOUNDARY_M, _LEG_STRAIGHT_M = 1e-4, 0.01
_BWM_HEADER_SIZE = 136
_WALKABLE_MATERIALS = frozenset({1, 3, 4, 5, 6, 9, 10, 11, 12, 13, 14, 18, 30})
_SOURCE = "map_studio.jka_walk_readiness"


@dataclass(frozen=True)
class JkaWalkReadinessRequest:
    module_resref: str
    resources: Mapping[tuple[str, str], bytes]
    extra_points: tuple[tuple[str, str, float, float], ...] = ()          # (kind, tag, x, y)
    accepted_exceptions: tuple[tuple[str, float, float, str], ...] = ()   # (code, x, y, reason)
    strict: bool = False


@dataclass
class JkaWalkReadinessReport:
    validation: ValidationReport
    summary: dict[str, Any] = field(default_factory=dict)
    verdict: dict[str, str] = field(default_factory=dict)
    geometry: dict[str, Any] = field(default_factory=dict, repr=False)   # shapely objects for callers that draw

    @property
    def ready(self) -> bool:
        return all(value == "PASS" for value in self.verdict.values())

    def to_dict(self) -> dict[str, Any]:
        return {"ready": self.ready, "verdict": dict(self.verdict), "summary": dict(self.summary),
                "issues": [{"severity": issue.severity.value, "code": issue.code, "message": issue.message,
                            "details": issue.details, "fix_hint": issue.fix_hint} for issue in self.validation.issues]}


def _cross(a, b) -> float:
    return float(a[0] * b[1] - a[1] * b[0])


def _convex_corner(patch, inner, ref_local) -> dict[str, Any] | None:
    """Measure a sliver patch as one plain convex outer corner of W, or return None for any other shape.

    The patch must be a simple polygon. Its ring holds one tip on W's boundary, the ring point farthest from
    opening(W). On each side of the tip runs a straight leg along W's boundary: every leg vertex lies within 1 cm
    of the tip-to-end line. The rest of the ring (the opening arc) lies inside W, and the patch lies inside the
    wedge of the two legs. ``inner`` is W shrunk by 0.1 mm and prepared; ``ref_local`` is opening(W) near the patch.
    """
    import numpy as np
    import shapely

    if patch.geom_type != "Polygon" or len(patch.interiors) or ref_local.is_empty:
        return None
    ring = np.asarray(patch.exterior.coords)[:-1, :2]
    n = len(ring)
    pts = shapely.points(ring)
    on_w = ~shapely.contains(inner, pts)
    if n < 4 or on_w.all() or not on_w.any():
        return None
    tip = int(np.argmax(shapely.distance(ref_local, pts)))
    if not on_w[tip]:
        return None
    ends, legs = [], []
    for step in (1, -1):
        j, run = tip, []
        while True:
            k = (j + step) % n
            if k == tip or not on_w[k]:
                break
            run.append(k)
            j = k
        if not run:
            return None
        axis = ring[run[-1]] - ring[tip]
        length = float(np.hypot(axis[0], axis[1]))
        if length < 0.01 or any(abs(_cross(axis, ring[i] - ring[tip])) / length > _LEG_STRAIGHT_M for i in run[:-1]):
            return None
        ends.append(axis)
        legs.append(length)
    v1, v2 = ends
    turn = _cross(v1, v2)
    c = np.asarray(patch.centroid.coords[0])[:2] - ring[tip]
    if turn == 0 or _cross(v1, c) * turn <= 0 or _cross(c, v2) * turn <= 0:
        return None   # the patch is not inside the wedge of its legs: not a convex corner
    angle = math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(v1, v2)) / (legs[0] * legs[1])))))
    return {"corner_x": round(float(ring[tip][0]), 3), "corner_y": round(float(ring[tip][1]), 3),
            "opening_angle_deg": round(angle, 2), "leg_lengths_m": [round(legs[0], 3), round(legs[1], 3)]}


def read_wok_faces(data: bytes) -> list[tuple[tuple[tuple[float, float, float], ...], int]]:
    """Return ((v1, v2, v3), material) for every face of a raw BWM V1.0 area walkmesh; empty for visual-only WOKs."""
    if len(data) < _BWM_HEADER_SIZE:
        raise ValueError("BWM payload shorter than its 136-byte header")
    vcount, voff, fcount, foff, moff = struct.unpack_from("<5I", data, 72)
    if vcount == 0 or fcount == 0:
        return []
    if voff + vcount * 12 > len(data) or foff + fcount * 12 > len(data) or moff + fcount * 4 > len(data):
        raise ValueError("BWM vertex / face / material table outside the payload")
    verts = [struct.unpack_from("<3f", data, voff + 12 * i) for i in range(vcount)]
    faces = []
    for i in range(fcount):
        a, b, c = struct.unpack_from("<3I", data, foff + 12 * i)
        if max(a, b, c) >= vcount:
            raise ValueError(f"BWM face {i} indexes a missing vertex")
        faces.append(((verts[a], verts[b], verts[c]), struct.unpack_from("<I", data, moff + 4 * i)[0]))
    return faces


def _points_from_gffs(resources: Mapping[tuple[str, str], bytes], module: str, walk, report_fail) -> tuple[list, list]:
    points, doors_without_approach = [], []
    try:
        from pykotor.resource.formats.gff import read_gff
    except Exception as exc:  # pragma: no cover - pykotor is a Ghost dependency
        report_fail(f"GFF reader unavailable: {exc}")
        return points, doors_without_approach
    ifo_bytes, git_bytes = resources.get(("module", "ifo")), resources.get((module, "git"))
    if ifo_bytes is None or git_bytes is None:
        report_fail("module.ifo or the module GIT is missing, so spawn / door clearance is unmeasured")
        return points, doors_without_approach
    from shapely.geometry import Point
    ifo = read_gff(ifo_bytes).root
    points.append(("ifo_entry", "Mod_Entry", float(ifo.get("Mod_Entry_X")), float(ifo.get("Mod_Entry_Y"))))
    git = read_gff(git_bytes).root

    def rows(name):
        lst = git.get(name)
        return [lst.at(i) for i in range(len(lst))] if lst is not None else []

    for row in rows("WaypointList"):
        points.append(("waypoint", str(row.get("Tag")), float(row.get("XPosition")), float(row.get("YPosition"))))
    for row in rows("Creature List"):
        points.append(("creature", str(row.get("TemplateResRef")), float(row.get("XPosition")), float(row.get("YPosition"))))
    for index, row in enumerate(rows("Door List")):
        x, y, bearing = float(row.get("X")), float(row.get("Y")), float(row.get("Bearing") or 0.0)
        tag, found = f"{row.get('Tag') or row.get('TemplateResRef')}#{index}", 0
        for ax, ay in ((math.cos(bearing), math.sin(bearing)), (-math.sin(bearing), math.cos(bearing))):
            for sign in (1.0, -1.0):
                px, py = x + sign * ax, y + sign * ay
                if walk.contains(Point(px, py)):
                    points.append(("door_approach", tag, px, py))
                    found += 1
        if not found:
            doors_without_approach.append(tag)
    return points, doors_without_approach


def validate_jka_walk_readiness(request: JkaWalkReadinessRequest) -> JkaWalkReadinessReport:
    module = str(request.module_resref).strip().lower()
    resources = {(str(k[0]).lower(), str(k[1]).lower().lstrip(".")): bytes(v) for k, v in request.resources.items()}
    report = ValidationReport(source=_SOURCE, metadata={"schema": "ghostrigger.jka_walk_readiness.v1", "module_resref": module,
                                                         "hull_m": round(HULL_M, 4), "step_m": STEP_M, "clearance_m": CLEARANCE_M})
    out = JkaWalkReadinessReport(validation=report)
    severity = ValidationSeverity.BLOCKING if request.strict else ValidationSeverity.WARNING
    accepted = list(request.accepted_exceptions)

    def add(code, message, sev=severity, details=None, hint=None):
        report.add(ValidationIssue(severity=sev, subsystem=ValidationSubsystem.MAP, code=code, message=message,
                                   details=dict(details or {}), fix_hint=hint, source=_SOURCE))

    def accepted_exception(code, x, y):
        return next((exc for exc in accepted if exc[0] == code and math.hypot(exc[1] - x, exc[2] - y) <= EXCEPTION_MATCH_M), None)

    def finding(code, message, x, y, details, hint):
        exc = accepted_exception(code, x, y)
        if exc is not None:
            add(code, f"accepted exception: {message}", ValidationSeverity.INFO, {**details, "reason": exc[3]})
            return 0
        add(code, message, details=details, hint=hint)
        return 1

    unmeasured: list[str] = []

    def fail_unmeasured(reason):
        unmeasured.append(reason)
        add("map.jka.walk.unmeasured", reason, ValidationSeverity.BLOCKING)

    try:
        import numpy as np
        import shapely
        from shapely.geometry import Point, Polygon
        from shapely.ops import unary_union
    except Exception as exc:
        fail_unmeasured(f"shapely / numpy unavailable ({exc}); the JKA walk gate cannot measure")
        out.verdict = {k: "FAIL" for k in ("gap", "sliver", "step", "clearance")}
        return out

    woks = sorted(k for k in resources if k[1] == "wok")
    tris, steep, edges, faces_total = [], [], {}, 0
    for room, _ in woks:
        try:
            faces = read_wok_faces(resources[(room, "wok")])
        except ValueError as exc:
            fail_unmeasured(f"{room}.wok unreadable: {exc}")
            continue
        for index, (verts, material) in enumerate(faces):
            faces_total += 1
            if material not in _WALKABLE_MATERIALS:
                continue
            v = np.asarray(verts, dtype=float)
            n = np.cross(v[1] - v[0], v[2] - v[0])
            norm = float(np.linalg.norm(n))
            if norm < 1e-9:
                continue
            tris.append(v)
            if abs(n[2]) / norm < MIN_WALK_NORMAL_Z:
                steep.append((room, index, abs(n[2]) / norm, v))
            for a, b in ((0, 1), (1, 2), (2, 0)):
                key = tuple(sorted((tuple(np.round(v[a], 2)), tuple(np.round(v[b], 2)))))
                edges[key] = edges.get(key, 0) + 1
    if not tris:
        fail_unmeasured("no walkable faces found in any room WOK")
        out.verdict = {k: "FAIL" for k in ("gap", "sliver", "step", "clearance")}
        return out

    polys = [Polygon(v[:, :2]) for v in tris]
    walk = unary_union([p for p in polys if p.is_valid and p.area > 0])
    overlap = sum(p.area for p in polys) - walk.area

    def patches(geom):
        return [] if geom.is_empty else [g for g in getattr(geom, "geoms", [geom]) if g.area >= MIN_AREA_M2]

    def depth(patch, ref):
        local = ref.intersection(patch.buffer(1.0))
        if local.is_empty:
            return 99.0
        return float(np.max(shapely.distance(local, shapely.points(np.asarray(patch.exterior.coords)))))

    def counted(patch, d):
        return d > DEPTH_M or (patch.length / 2 >= CRACK_HALF_PERIMETER_M and patch.area >= CRACK_AREA_M2)

    closing = walk.buffer(RADIUS_M, quad_segs=16).buffer(-RADIUS_M, quad_segs=16)
    opening = walk.buffer(-RADIUS_M, quad_segs=16).buffer(RADIUS_M, quad_segs=16)
    counts = {"gap": 0, "sliver": 0, "sliver_convex_corner": 0, "steep": 0, "step": 0, "clearance": 0}
    found_gaps, found_slivers, found_corners = [], [], []
    inner = None
    for code, geom, ref, store, hint in (
        ("gap", closing.difference(walk), walk, found_gaps, "Close the gap in the walkmesh or widen it to at least the 0.89 m JA hull."),
        ("sliver", walk.difference(opening), opening, found_slivers, "Make the strip NonWalk or widen it to the 0.89 m JA hull; smooth jagged outlines."),
    ):
        for patch in patches(geom):
            d = depth(patch, ref) if not ref.is_empty else 99.0
            if counted(patch, d):
                c = patch.centroid
                details = {"x": round(c.x, 2), "y": round(c.y, 2), "area_m2": round(patch.area, 3), "depth_m": round(d, 3),
                           "outline_wkt": shapely.to_wkt(patch, rounding_precision=2)}
                if (code == "sliver" and patch.area <= CONVEX_CORNER_MAX_AREA_M2
                        and accepted_exception("map.jka.walk.sliver", c.x, c.y) is None):
                    if inner is None:
                        inner = walk.buffer(-_ON_BOUNDARY_M)
                        shapely.prepare(inner)
                    corner = _convex_corner(patch, inner, ref.intersection(patch.buffer(1.0)))
                    if corner is not None and corner["opening_angle_deg"] >= CONVEX_CORNER_MIN_ANGLE_DEG:
                        found_corners.append(patch)
                        counts["sliver_convex_corner"] += 1
                        add("map.jka.walk.sliver_convex_corner",
                            f"plain convex outer corner at ({corner['corner_x']:.2f}, {corner['corner_y']:.2f}), opening "
                            f"{corner['opening_angle_deg']:.1f} deg, {patch.area:.3f} m2 sliver (INFO by ruling; in the strict sliver count)",
                            ValidationSeverity.INFO, {**details, **corner})
                        continue
                store.append(patch)
                counts[code] += finding(f"map.jka.walk.{code}", f"walkable {code} narrower than the JA hull at ({c.x:.2f}, {c.y:.2f}), "
                                        f"{patch.area:.2f} m2", c.x, c.y, details, hint)
    for room, index, nz, v in steep:
        c = v.mean(axis=0)
        counts["steep"] += finding("map.jka.walk.steep", f"{room}.wok face {index} is walkable at normal z {nz:.2f} (JA walks >= 0.70)",
                                   c[0], c[1], {"room": room, "face": index, "normal_z": round(nz, 3), "x": round(c[0], 2), "y": round(c[1], 2)},
                                   "Make it NonWalk, flatten it, or build the stairs as a walkable ramp.")
    by_xy: dict[tuple, list] = {}
    perimeter = [k for k, n in edges.items() if n == 1]
    for key in perimeter:
        by_xy.setdefault(tuple(sorted((key[0][:2], key[1][:2]))), []).append(key)
    for xy, keys in by_xy.items():
        if len(keys) > 1:
            heights = [(k[0][2] + k[1][2]) / 2 for k in keys]
            dz = max(heights) - min(heights)
            if dz > STEP_M:
                mx, my = (xy[0][0] + xy[1][0]) / 2, (xy[0][1] + xy[1][1]) / 2
                counts["step"] += finding("map.jka.walk.step", f"room seam step of {dz:.2f} m at ({mx:.2f}, {my:.2f})", mx, my,
                                          {"dz_m": round(dz, 3), "a": list(xy[0]), "b": list(xy[1])}, "Keep walk seams within 0.5 m (JA step).")

    points, doors_without_approach = _points_from_gffs(resources, module, walk, fail_unmeasured)
    points += [tuple(p) for p in request.extra_points]
    boundary = walk.boundary
    for kind, tag, x, y in points:
        p = Point(x, y)
        inside = walk.contains(p)
        dist = boundary.distance(p) if inside else -walk.distance(p)
        if not (inside and dist >= CLEARANCE_M):
            counts["clearance"] += finding("map.jka.walk.clearance", f"{kind} {tag} at ({x:.2f}, {y:.2f}) has {dist:.2f} m walk clearance "
                                           f"(needs {CLEARANCE_M} m{'' if inside else ', point is off the walkmesh'})", x, y,
                                           {"kind": kind, "tag": tag, "x": round(x, 2), "y": round(y, 2), "clearance_m": round(dist, 3)},
                                           "Move the point or open the walkmesh around it.")
    for tag in doors_without_approach:
        counts["clearance"] += 1
        add("map.jka.walk.clearance", f"door {tag} has no approach point on the walkmesh (1 m either side on both axes)",
            details={"tag": tag}, hint="Check the door position / bearing against the walkmesh.")

    counts["sliver_strict"] = counts["sliver"] + counts["sliver_convex_corner"]
    out.summary = {"rooms_with_wok": len(woks), "faces": faces_total, "walkable_faces": len(tris), "walk_area_m2": round(walk.area, 2),
                   "walk_regions": len(getattr(walk, "geoms", [walk])), "xy_overlap_m2": round(overlap, 2),
                   "perimeter_edges": len(perimeter), "points_measured": len(points), "unmeasured": unmeasured,
                   "counts": counts, "steep_faces_total": len(steep)}
    out.verdict = {"gap": "PASS" if counts["gap"] == 0 else "FAIL", "sliver": "PASS" if counts["sliver"] == 0 else "FAIL",
                   "step": "PASS" if counts["steep"] + counts["step"] == 0 else "FAIL",
                   "clearance": "PASS" if counts["clearance"] == 0 and not unmeasured else "FAIL"}
    if unmeasured:
        out.verdict = {k: ("FAIL" if k == "clearance" or not tris else v) for k, v in out.verdict.items()}
    out.geometry = {"walk": walk, "gaps": found_gaps, "slivers": found_slivers, "convex_corners": found_corners,
                    "steep": [v for _, _, _, v in steep]}
    report.metadata["verdict"] = dict(out.verdict)
    report.metadata["summary"] = {k: v for k, v in out.summary.items() if k != "unmeasured"}
    return out


__all__ = ["JkaWalkReadinessRequest", "JkaWalkReadinessReport", "read_wok_faces", "validate_jka_walk_readiness",
           "HULL_M", "STEP_M", "CLEARANCE_M"]
