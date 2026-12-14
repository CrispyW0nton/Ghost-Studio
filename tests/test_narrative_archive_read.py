"""Tiny narrative archive controls and an opt-in check of the signed K1 MOD."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import struct
import sys
from pathlib import Path

import pytest
from pykotor.resource.type import ResourceType

from src.core.scripting.packaging import (
    NarrativePackagingService,
    PackageResource,
    inspect_narrative_archive,
)


def _archive(*members: tuple[bytes, int, bytes]) -> bytes:
    start = 160 + 32 * len(members)
    header = struct.pack("<4s4s6I", b"MOD ", b"V1.0", 0, 0, len(members), 0, 160, 160 + 24 * len(members))
    keys = bytearray()
    resources = bytearray()
    body = bytearray()
    for index, (name, type_id, data) in enumerate(members):
        assert len(name) <= 16
        keys.extend(struct.pack("<16sIHH", name, index, type_id, 0))
        resources.extend(struct.pack("<II", start + len(body), len(data)))
        body.extend(data)
    return header.ljust(160, b"\0") + keys + resources + body


def test_hyphenated_keys_keep_type_and_bytes_and_are_read_only(tmp_path: Path) -> None:
    archive = _archive(
        (b"legacy-one", 2009, b"source"),
        (b"legacy-one", 2010, b"compiled"),
        (b"legacy_one", 2010, b"different identity"),
    )
    rows = inspect_narrative_archive(archive).resources
    assert [(row.resref, row.restype, row.data) for row in rows] == [
        ("legacy-one", "ncs", b"compiled"),
        ("legacy-one", "nss", b"source"),
        ("legacy_one", "ncs", b"different identity"),
    ]
    with pytest.raises(ValueError):
        PackageResource("legacy-one", "ncs", b"compiled")
    with pytest.raises(ValueError, match="read-only"):
        NarrativePackagingService.build_archive(rows, tmp_path / "denied.mod")
    with pytest.raises(ValueError, match="read-only"):
        NarrativePackagingService.stage_override(rows, tmp_path / "denied-stage")
    assert list(tmp_path.iterdir()) == []
    original = {("legacy-one", "ncs"): b"compiled"}
    preserved = PackageResource.from_archive_member("legacy-one", "ncs", b"compiled", original)
    assert preserved.identity == ("legacy-one", "ncs")
    assert not NarrativePackagingService.build_archive((preserved,), tmp_path / "denied.mod").ok
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(ValueError, match="unchanged preimage"):
        PackageResource.from_archive_member("legacy-one", "ncs", b"changed", original)


@pytest.mark.parametrize("kind", ["MOD", "SAV", "ERF"])
def test_standard_archive_controls(kind: str, tmp_path: Path) -> None:
    expected = (PackageResource("standard_ref", "ncs", b"normal bytes"),)
    path = tmp_path / f"standard.{kind.lower()}"
    assert NarrativePackagingService.build_archive(expected, path, archive_type=kind).ok
    contents = path.read_bytes()
    file_inspection = inspect_narrative_archive(path)
    assert file_inspection.resources == expected
    assert file_inspection.archive_type == kind
    assert file_inspection.byte_count == len(contents)
    assert file_inspection.sha256 == hashlib.sha256(contents).hexdigest()
    buffer_inspection = inspect_narrative_archive(bytearray(contents))
    assert buffer_inspection.resources == expected
    assert buffer_inspection.archive_type == ("MOD" if kind == "SAV" else kind)


@pytest.mark.parametrize("name", [b"../bad", b"a\\b", b"c:bad", b" a-b", b"a-b ", b"a-b\0tail", b"a-\xff", b""])
def test_unsafe_or_lossy_stored_names_are_rejected(name: bytes) -> None:
    with pytest.raises(ValueError):
        inspect_narrative_archive(_archive((name, 2010, b"sample")))


def test_duplicate_unsupported_and_oversize_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        inspect_narrative_archive(_archive((b"same-ref", 2010, b"one"), (b"SAME-ref", 2010, b"two")))
    with pytest.raises(ValueError):
        inspect_narrative_archive(_archive((b"unmapped", 65535, b"sample")))
    with pytest.raises(ValueError):
        PackageResource("a" * 17, "ncs", b"sample")
    payload = bytearray(_archive((b"a" * 15 + b"-", 2010, b"sample")))
    assert len(inspect_narrative_archive(payload).resources[0].resref) == 16
    with pytest.raises(ValueError):
        inspect_narrative_archive(payload[:-1])
    struct.pack_into("<I", payload, 16, 65537)
    with pytest.raises(ValueError):
        inspect_narrative_archive(payload)


def test_signed_k1_mod_matches_ghost_core_resources() -> None:
    fixture = os.environ.get("GHOST_NARRATIVE_MOD")
    if not fixture:
        pytest.skip("Set GHOST_NARRATIVE_MOD to the retained signed K1 fixture")
    path = Path(fixture)
    payload = path.read_bytes()
    assert hashlib.sha256(payload).hexdigest() == "d239b913139c32d81f8b4966a392fbf255e70fe308f09bdcd59b99dc04d2cb30"
    reader_file = Path(__file__).resolve().parents[1] / (
        "native/GhostRigger.Core.Resources/Python/src/resources/game_library.py"
    )
    spec = importlib.util.spec_from_file_location("narrative_ghost_core_reader", reader_file)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    reader = module.ERFReader(str(path))
    reader.load()
    expected = sorted(
        (row.resref, row.res_type, row.size, hashlib.sha256(row.read()).hexdigest())
        for row in reader.list_all()
    )
    result = inspect_narrative_archive(path)
    actual = sorted(
        (row.resref, ResourceType.from_extension(row.restype).type_id, len(row.data), row.sha256)
        for row in result.resources
    )
    assert result.archive_type == "MOD"
    assert actual == expected
    assert len(actual) == 614
    special = [row for row in actual if row[0] == "k_ebo_sasha10-40"]
    assert [row[1] for row in special] == [2009, 2010]
    assert result == inspect_narrative_archive(payload)
    digest = hashlib.sha256(json.dumps(actual, separators=(",", ":")).encode("ascii")).hexdigest()
    print(f"Ghost Core parity: {len(actual)}/{len(expected)} rows, tuple SHA-256 {digest}")
    print(f"Typed hyphen rows: {special}")
