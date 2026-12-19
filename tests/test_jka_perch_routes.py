from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from pykotor.resource.formats.erf import ERF, ERFType, bytes_erf

from src.core.validation.jka_perch_routes import COLLISION_SCHEMA, REGISTRATION_SCHEMA, validate_jka_perch_routes


ARCHIVE = bytes(bytes_erf(ERF(ERFType.MOD)))
MODULE_HASH = hashlib.sha256(ARCHIVE).hexdigest()


def _json(value: dict) -> bytes:
    return json.dumps(value).encode()


def _request(route_id: str, kind: str) -> dict:
    return {"route_id": route_id, "kind": kind}


@pytest.fixture
def evidence() -> tuple[dict, dict]:
    arc = [[0, 0, 0], [2, 0, 3], [4, 0, 2]]
    route = {"id": "JS2", "takeoff": arc[0], "perch": {"center": arc[-1]},
             "jumps": [{"arc_samples_xyz": arc}], "return_floor": [6, 0, 0]}
    registration = {"schema": REGISTRATION_SCHEMA, "module_sha256": MODULE_HASH, "complete": True,
                    "routes": [dict(route, id="JS1"), route]}
    solids = [
        {"id": "approach", "min": [-2, -1, -1], "max": [1, 1, 0]},
        {"id": "shelf", "min": [3, -1, 1.8], "max": [5, 1, 2]},
        {"id": "catch", "min": [5, -1, -1], "max": [7, 1, 0]},
    ]
    collision = {"schema": COLLISION_SCHEMA, "module_sha256": MODULE_HASH, "complete": True,
                 "hull_half_width": 0.445, "hull_height": 1.9,
                 "routes": [{"id": "JS1", "solids": solids}, {"id": "js2", "solids": solids}]}
    return registration, collision


def _validate(evidence: tuple[dict, dict], *routes: dict) -> dict:
    registration, collision = evidence
    return validate_jka_perch_routes(routes, module_sha256=MODULE_HASH,
                                    registration=_json(registration), collision=_json(collision))


def test_declarative_perches_resolve_launch_landing_and_return(evidence: tuple[dict, dict]) -> None:
    result = _validate(evidence, _request("js1", "perch"), _request("JS2", "perch"))
    assert result["verdict"] == "PASS"
    assert result["module_sha256"] == MODULE_HASH
    assert result["registration_sha256"] == hashlib.sha256(_json(evidence[0])).hexdigest()
    assert result["collision_sha256"] == hashlib.sha256(_json(evidence[1])).hexdigest()
    for row in result["routes"]:
        assert row["launch_surfaces"] == [{"id": "approach", "top_z": 0}]
        assert row["landing_surfaces"] == [{"id": "shelf", "top_z": 2}]
        assert row["recovery_support"] == [{"id": "catch", "top_z": 0}]
        assert row["return_target"] == (6, 0, 0)
        assert row["flight_obstruction"] is False
        assert row["gate_state"] == "not_applicable"


def test_flight_checks_the_hull_between_samples(evidence: tuple[dict, dict]) -> None:
    evidence[1]["routes"][1]["solids"].append({"id": "beam", "min": [1, 0.4, 2], "max": [1.1, 1, 3]})
    row, = _validate(evidence, _request("JS2", "perch"))["routes"]
    assert row["verdict"] == "FAIL"
    assert row["flight_obstruction"] is True
    assert row["flight_obstructions"] == [["beam"]]


def test_clear_flight_and_landing_can_lack_recovery_support(evidence: tuple[dict, dict]) -> None:
    evidence[1]["routes"][1]["solids"].pop()
    row, = _validate(evidence, _request("JS2", "perch"))["routes"]
    assert row["verdict"] == "FAIL"
    assert row["landing_surfaces"] and not row["recovery_support"]
    assert row["flight_obstruction"] is False
    assert row["reasons"] == ["no recovery surface supports the registered hull"]


@pytest.mark.parametrize("registered,collision_exists", [(False, False), (True, False), (False, True), (True, True)])
def test_removed_route_requires_absence_in_both_inventories(evidence, registered, collision_exists) -> None:
    if registered:
        evidence[0]["routes"].append({"id": "js5"})
    if collision_exists:
        evidence[1]["routes"].append({"id": "JS5"})
    row, = _validate(evidence, _request("JS5", "removed"))["routes"]
    assert row["registry_match_count"] == int(registered)
    assert row["collision_payload_present"] is collision_exists
    assert row["verdict"] == ("FAIL" if registered or collision_exists else "PASS")


def test_incomplete_inventory_cannot_prove_removal(evidence: tuple[dict, dict]) -> None:
    evidence[1]["complete"] = False
    row, = _validate(evidence, _request("JS5", "removed"))["routes"]
    assert row["verdict"] == "FAIL"
    assert row["registry_match_count"] == 0
    assert row["collision_payload_present"] is None


def test_overlay_for_another_mod_is_rejected(evidence: tuple[dict, dict]) -> None:
    evidence[1]["module_sha256"] = "0" * 64
    result = _validate(evidence, _request("JS2", "perch"), _request("JS5", "removed"))
    assert result["collision_sha256"] == hashlib.sha256(_json(evidence[1])).hexdigest()
    assert all(row["verdict"] == "FAIL" and "JKA collision MOD SHA-256 mismatch" in row["reasons"]
               for row in result["routes"])
    assert result["routes"][1]["collision_payload_present"] is None


def test_gate_requires_open_passage_and_all_closed_bypasses_blocked(evidence: tuple[dict, dict]) -> None:
    registration, collision = evidence
    registration["routes"].append({"id": "gate", "passage_xyz": [[0, 0, 0], [4, 0, 0]],
                                   "bypass_xyz": [[[0, 0, 5], [4, 0, 5]]]})
    door = {"id": "door", "min": [1.9, -2, -1], "max": [2.1, 2, 6], "state": "closed"}
    collision["routes"].append({"id": "gate", "solids": [door]})
    row, = _validate(evidence, _request("gate", "gate"))["routes"]
    assert row["verdict"] == "PASS"
    assert row["gate_state"] == {"closed": "blocked", "open": "clear", "closed_bypasses": ["blocked"]}
    door["max"][2] = 4
    row, = _validate(evidence, _request("gate", "gate"))["routes"]
    assert row["verdict"] == "FAIL"
    assert row["gate_state"]["closed_bypasses"] == ["clear"]


def test_tool_registry_dispatches_read_only_packed_mod_validation(tmp_path: Path, evidence) -> None:
    from kotormcp.tools import get_all_tools, handle_tool

    name = "kotor_jka_perch_routes"
    assert [tool["name"] for tool in get_all_tools()].count(name) == 1
    archive, registry, collision = (tmp_path / filename for filename in ("test.mod", "registry.json", "collision.json"))
    inputs = {archive: ARCHIVE, registry: _json(evidence[0]), collision: _json(evidence[1])}
    for path, data in inputs.items():
        path.write_bytes(data)
    arguments = dict(module_path=str(archive), registration_path=str(registry), collision_path=str(collision),
                     routes=[_request("JS2", "perch")])
    reply = asyncio.run(handle_tool(name, arguments))
    assert json.loads(reply["text"])["verdict"] == "PASS"
    assert {path: path.read_bytes() for path in tmp_path.iterdir()} == inputs


def test_missing_or_unsupported_inputs_produce_explicit_failures() -> None:
    result = validate_jka_perch_routes([_request("gate", "gate")], module_sha256=MODULE_HASH,
                                     registration=b"{}")
    row, = result["routes"]
    assert result["collision_sha256"] is None
    assert result["registration_sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert row["verdict"] == "FAIL" and row["gate_state"] == "unverified"
    assert row["reasons"] == [f"unsupported JKA registration format (expected {REGISTRATION_SCHEMA})",
                              "effective JKA collision input is missing"]
