"""Offline validation of explicit JKA route registration and collision data.

Both UTF-8 JSON inputs are bound to the packed MOD by ``module_sha256``. They
contain a ``routes`` list keyed by case-insensitive ``id``. For removal, both
must declare ``complete: true`` to assert module-wide inventory coverage.

Registration schema ``ghost.jka-perch-registration.v1`` uses the authored perch
fields ``takeoff``, ``perch.center``, ``jumps[].arc_samples_xyz``, and
``return_floor``. Gate rows use ``passage_xyz`` and ``bypass_xyz`` (a list of
closed-gate bypass traces). Coordinates are module-space metres, Z up.

Collision schema ``ghost.jka-perch-collision.v1`` supplies ``hull_half_width``
and ``hull_height`` in metres. Each route supplies ``solids`` with named ``id``,
``min`` and ``max`` corners and optional ``state`` (``both``, ``closed`` or
``open``). This format represents axis-aligned solid volumes. A gate result
qualifies only the furnished passage and bypass traces. The adapter does not
interpret native BSP/PK3 data or infer JKA collision from KOTOR WOK.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

REGISTRATION_SCHEMA = "ghost.jka-perch-registration.v1"
COLLISION_SCHEMA = "ghost.jka-perch-collision.v1"
SUPPORT_TOLERANCE_M = 0.02
Point = tuple[float, float, float]


@dataclass(frozen=True)
class _Solid:
    id: str
    low: Point
    high: Point
    state: str


def _name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{label} must be a nonempty string without surrounding whitespace")
    return value


def _number(value: Any, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    return float(value)


def _point(value: Any, label: str) -> Point:
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError(f"{label} must be [x, y, z]")
    return _number(value[0], label), _number(value[1], label), _number(value[2], label)


def _list(value: Any, label: str, *, nonempty: bool = False) -> list:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f"{label} must be {'a nonempty list' if nonempty else 'a list'}")
    return value


def _object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key}")
        result[key] = value
    return result


def _document(payload: bytes | None, label: str, schema: str, module_sha256: str) -> dict:
    if payload is None:
        raise ValueError(f"effective JKA {label} input is missing")
    try:
        document = json.loads(payload.decode("utf-8-sig"), object_pairs_hook=_object)
    except ValueError as error:
        raise ValueError(f"JKA {label} is not valid UTF-8 JSON: {error}") from error
    if not isinstance(document, dict) or document.get("schema") != schema:
        raise ValueError(f"unsupported JKA {label} format (expected {schema})")
    if document.get("module_sha256") != module_sha256:
        raise ValueError(f"JKA {label} MOD SHA-256 mismatch")
    for row in _list(document.get("routes"), f"{label}.routes"):
        if not isinstance(row, dict):
            raise ValueError(f"{label}.routes must contain objects")
        _name(row.get("id"), f"{label} route id")
    return document


def _module_hash(path: str | Path | None, expected: str | None) -> str:
    if expected is not None:
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
            raise ValueError("module_sha256 must be a SHA-256 hex digest")
        expected = expected.lower()
    if path is None:
        if expected is None:
            raise ValueError("supply module_path or module_sha256")
        return expected
    with Path(path).open("rb") as stream:
        if stream.read(8) != b"MOD V1.0":
            raise ValueError("module_path must identify a packed MOD V1.0 archive")
        stream.seek(0)
        measured = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected is not None and expected != measured:
        raise ValueError("packed MOD SHA-256 mismatch")
    return measured


def _arc(value: Any, label: str) -> list[Point]:
    points = [_point(point, label) for point in _list(value, label)]
    if len(points) < 2 or any(start == end for start, end in zip(points, points[1:])):
        raise ValueError(f"{label} requires at least two points with nonzero segments")
    return points


def _solids(row: dict) -> list[_Solid]:
    solids = []
    seen = set()
    for item in _list(row.get("solids"), "solids", nonempty=True):
        if not isinstance(item, dict):
            raise ValueError("solids must contain objects")
        name = _name(item.get("id"), "solid id")
        low, high = _point(item.get("min"), "solid.min"), _point(item.get("max"), "solid.max")
        state = item.get("state", "both")
        if name in seen or any(lo >= hi for lo, hi in zip(low, high)) or state not in ("both", "closed", "open"):
            raise ValueError(f"duplicate id, invalid bounds or unknown state for solid {name}")
        seen.add(name)
        solids.append(_Solid(name, low, high, state))
    return solids


def _support(point: Point, solids: list[_Solid], half_width: float) -> list[dict]:
    x, y, z = point
    return [
        {"id": solid.id, "top_z": solid.high[2]}
        for solid in solids
        if solid.state == "both" and abs(solid.high[2] - z) <= SUPPORT_TOLERANCE_M
        and solid.low[0] <= x - half_width <= x + half_width <= solid.high[0]
        and solid.low[1] <= y - half_width <= y + half_width <= solid.high[1]
    ]


def _intersects(start: Point, end: Point, solid: _Solid, width: float, height: float) -> bool:
    # Expand the box by the foot-relative hull, then clip the segment to the interior.
    low = (solid.low[0] - width, solid.low[1] - width, solid.low[2] - height)
    high = (solid.high[0] + width, solid.high[1] + width, solid.high[2])
    enter, leave = 0.0, 1.0
    for origin, target, lo, hi in zip(start, end, low, high):
        delta = target - origin
        if delta == 0:
            if not lo < origin < hi:
                return False
            continue
        a, b = (lo - origin) / delta, (hi - origin) / delta
        enter, leave = max(enter, min(a, b)), min(leave, max(a, b))
        if enter >= leave:
            return False
    return True


def _obstructions(arc: list[Point], solids: list[_Solid], hull: tuple[float, float], state: str = "both") -> list[str]:
    return sorted(solid.id for solid in solids if (state == "both" or solid.state in ("both", state))
                  and any(_intersects(start, end, solid, *hull) for start, end in zip(arc, arc[1:])))


def _perch(row: dict, registration: dict, solids: list[_Solid], hull: tuple[float, float]) -> None:
    takeoff = _point(registration["takeoff"], "takeoff")
    landing = _point(registration["perch"]["center"], "perch.center")
    recovery = _point(registration["return_floor"], "return_floor")
    trajectories = []
    for jump in _list(registration["jumps"], "jumps", nonempty=True):
        arc = _arc(jump["arc_samples_xyz"], "arc_samples_xyz")
        if math.dist(arc[0], takeoff) > SUPPORT_TOLERANCE_M or math.dist(arc[-1], landing) > SUPPORT_TOLERANCE_M:
            raise ValueError("flight endpoints do not match the registered takeoff and perch")
        trajectories.append(_obstructions(arc, solids, hull))
    recovery_obstructions = _obstructions([recovery, recovery], solids, hull)
    row.update(launch_surfaces=_support(takeoff, solids, hull[0]),
               landing_surfaces=_support(landing, solids, hull[0]),
               recovery_support=_support(recovery, solids, hull[0]), return_target=recovery,
               recovery_obstructions=recovery_obstructions,
               flight_obstruction=any(trajectories), flight_obstructions=trajectories)
    for field, label in (("launch_surfaces", "launch"), ("landing_surfaces", "landing"),
                         ("recovery_support", "recovery")):
        if not row[field]:
            row["reasons"].append(f"no {label} surface supports the registered hull")
    if row["flight_obstruction"]:
        row["reasons"].append("registered flight intersects collision")
    if recovery_obstructions:
        row["reasons"].append("collision obstructs the hull at the registered return target")


def _gate(row: dict, registration: dict, solids: list[_Solid], hull: tuple[float, float]) -> None:
    passage = _arc(registration["passage_xyz"], "passage_xyz")
    bypasses = [_arc(arc, "bypass_xyz") for arc in _list(registration["bypass_xyz"], "bypass_xyz", nonempty=True)]
    closed = _obstructions(passage, solids, hull, "closed")
    opened = _obstructions(passage, solids, hull, "open")
    bypass_hits = [_obstructions(arc, solids, hull, "closed") for arc in bypasses]
    row.update(gate_state={"closed": "blocked" if closed else "clear", "open": "blocked" if opened else "clear",
                           "closed_bypasses": ["blocked" if hits else "clear" for hits in bypass_hits]},
               gate_obstructions={"closed": closed, "open": opened, "closed_bypasses": bypass_hits})
    if not closed:
        row["reasons"].append("closed gate does not block the registered passage")
    if opened:
        row["reasons"].append("open gate still blocks the registered passage")
    if not all(bypass_hits):
        row["reasons"].append("closed gate leaves a registered bypass clear")


def validate_jka_perch_routes(
    routes: Sequence[dict], *, registration: bytes | None = None, collision: bytes | None = None,
    module_path: str | Path | None = None, module_sha256: str | None = None,
) -> dict:
    """Return module/input hashes and an evidence verdict for each requested route."""
    module_hash = _module_hash(module_path, module_sha256)
    if not routes:
        raise ValueError("at least one requested route is required")
    documents, hashes, errors = {}, {}, []
    for label, payload, schema in (("registration", registration, REGISTRATION_SCHEMA),
                                   ("collision", collision, COLLISION_SCHEMA)):
        hashes[f"{label}_sha256"] = hashlib.sha256(payload).hexdigest() if payload is not None else None
        try:
            documents[label] = _document(payload, label, schema, module_hash)
        except ValueError as error:
            errors.append(str(error))

    results = []
    for route in routes:
        route_id = _name(route["route_id"], "route_id")
        kind = route["kind"]
        if kind not in ("perch", "gate", "removed"):
            raise ValueError("route kind must be perch, gate or removed")
        matches = {label: [entry for entry in doc["routes"] if entry["id"].casefold() == route_id.casefold()]
                   for label, doc in documents.items()}
        row = dict(route_id=route_id, kind=kind, reasons=list(errors), launch_surfaces=None,
                   landing_surfaces=None, recovery_support=None, return_target=None,
                   flight_obstruction=None, gate_state="unverified" if kind == "gate" else "not_applicable")
        if kind == "removed":
            for label, field in (("registration", "registry_match_count"), ("collision", "collision_payload_present")):
                count = len(matches[label]) if label in matches else None
                if count == 0 and documents[label].get("complete") is not True:
                    count = None
                    row["reasons"].append(f"JKA {label} inventory does not prove absence")
                row[field] = bool(count) if label == "collision" and count is not None else count
                if count:
                    row["reasons"].append(f"removed route still has JKA {label} entries")
        elif not errors:
            try:
                for label, entries in matches.items():
                    if len(entries) != 1:
                        raise ValueError(f"expected one JKA {label} entry, found {len(entries)}")
                width = _number(documents["collision"].get("hull_half_width"), "hull_half_width")
                height = _number(documents["collision"].get("hull_height"), "hull_height")
                if min(width, height) <= 0:
                    raise ValueError("JKA collision hull dimensions must be positive")
                solids = _solids(matches["collision"][0])
                evaluate = _perch if kind == "perch" else _gate
                evaluate(row, matches["registration"][0], solids, (width, height))
            except (KeyError, TypeError, ValueError, OverflowError) as error:
                row["reasons"].append(str(error))
        row["verdict"] = "FAIL" if row["reasons"] else "PASS"
        results.append(row)
    return dict(module_sha256=module_hash, **hashes, routes=results,
                verdict="FAIL" if any(row["reasons"] for row in results) else "PASS")
