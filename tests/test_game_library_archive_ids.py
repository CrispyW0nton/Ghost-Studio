import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
PROJECTS = ("Core.Resources", "Core.Tools", "Runtime.Shared")
SOURCE = "Python/src/resources/game_library.py"

# IDs and signatures are literals from the wire formats, independent of game_library.
ARCHIVE_ROWS = (
    ("shared", 2002, "mdl", b"\0\0\0\0"),
    ("shared", 2009, "nss", b"void main() {}"),
    ("shared", 2010, "ncs", b"NCS V1.0"),
    ("area", 2012, "are", b"ARE V3.2"),
    ("module", 2014, "ifo", b"IFO V3.2"),
    ("room", 2016, "wok", b"BWM V1.0"),
    ("table", 2017, "2da", b"2DA V2.b"),
    ("shared", 2022, "txi", b"blending additive"),
    ("area", 2023, "git", b"GIT V3.2"),
    ("item", 2025, "uti", b"UTI V3.2"),
    ("shared", 2027, "utc", b"UTC V3.2"),
    ("conversation", 2029, "dlg", b"DLG V3.2"),
    ("trigger", 2032, "utt", b"UTT V3.2"),
    ("sound", 2035, "uts", b"UTS V3.2"),
    ("encounter", 2040, "ute", b"UTE V3.2"),
    ("door", 2042, "utd", b"UTD V3.2"),
    ("placeable", 2044, "utp", b"UTP V3.2"),
    ("merchant", 2051, "utm", b"UTM V3.2"),
    ("door", 2052, "dwk", b"BWM V1.0"),
    ("placeable", 2053, "pwk", b"BWM V1.0"),
    ("waypoint", 2058, "utw", b"UTW V3.2"),
    ("area", 3000, "lyt", b"beginlayout"),
    ("area", 3001, "vis", b"room 0"),
    ("area", 3003, "pth", b"PTH V3.2"),
    ("mesh", 3005, "bwm", b"BWM V1.0"),
    ("light", 3007, "tpc", bytes.fromhex("000000000000803f0200020004010000")),
    ("shared", 3008, "mdx", b"\x01\x02\x03\x04"),
)


@pytest.fixture(scope="module")
def library():
    path = ROOT / "native/GhostRigger.Core.Resources" / SOURCE
    spec = importlib.util.spec_from_file_location("archive_ids_game_library", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


@pytest.fixture
def module_archive(tmp_path, library):
    keys = bytearray()
    resources = bytearray()
    data = bytearray()
    resource_offset = 160 + len(ARCHIVE_ROWS) * 24
    for index, (name, type_id, _, payload) in enumerate(ARCHIVE_ROWS):
        keys.extend(struct.pack("<16sIHH", name.encode("ascii"), index, type_id, 0))
        offset = resource_offset + len(ARCHIVE_ROWS) * 8 + len(data)
        resources.extend(struct.pack("<II", offset, len(payload)))
        data.extend(payload)
    header = bytearray(160)
    header[:8] = b"MOD V1.0"
    struct.pack_into("<IIII", header, 16, len(ARCHIVE_ROWS), 160, 160, resource_offset)
    path = tmp_path / "test.mod"
    path.write_bytes(header + keys + resources + data)
    archive = library.ERFReader(str(path))
    archive.load()
    return archive


def test_erf_labels_and_raw_typed_lookup(library, module_archive):
    assert len(module_archive.list_all()) == len(ARCHIVE_ROWS)
    for name, type_id, extension, payload in ARCHIVE_ROWS:
        entry = module_archive.get(name.upper(), type_id)
        assert entry is not None
        assert entry.res_type == type_id
        assert entry.read() == payload
        assert module_archive.list_type(type_id) == [entry]
        assert entry.filename == f"{name}.{extension}"
        assert library.res_ext(type_id) == f".{extension}"
        assert library.res_name(type_id) != f"0x{type_id:04X}"
    assert library.res_name(2027) == "Creature (UTC)"
    assert library.res_name(2010) == "Script (NCS)"
    assert library.res_name(2016) == "Walkmesh (WOK)"
    assert module_archive.get("module", 2022) is None
    assert library.res_ext(65534) == ".0xfffe"
    assert library.res_name(65534) == "0xFFFE"


def test_type_constants_and_generic_module_lookup(library, module_archive):
    symbols = (
        "MDL NSS NCS ARE IFO WOK 2DA TXI GIT UTI UTC DLG UTT UTS UTE UTD "
        "UTP UTM DWK PWK UTW LYT VIS PTH BWM TPC MDX"
    ).split()
    game = library.GameLibrary()
    game._k1_erfs = [module_archive]
    for symbol, (name, type_id, _, payload) in zip(symbols, ARCHIVE_ROWS, strict=True):
        assert getattr(library, f"RES_{symbol}") == type_id
        assert game.get_resource_data(name, type_id) == payload
    assert library.RES_TPC_ERF == 3007
    assert game.get_texture_data("shared") is None
    assert game.get_texture_data("light") == ARCHIVE_ROWS[-2][3]
    assert module_archive.get("shared", 2002).is_model
    assert not module_archive.get("shared", 2002).is_texture
    assert module_archive.get("light", 3007).is_texture
    assert not module_archive.get("light", 3007).is_model


def test_key_bif_separates_mdl_tpc_and_walkmesh_types(tmp_path, library):
    rows = ((2002, b"mdl"), (3007, b"tpc"), (3008, b"mdx"), (2017, b"2da"),
            (2016, b"wok"), (2052, b"dwk"), (2053, b"pwk"))
    bif_name = b"resources.bif\0"
    bif_entries = bytearray()
    bif_data = bytearray()
    keys = bytearray()
    for index, (type_id, payload) in enumerate(rows):
        offset = 20 + len(rows) * 16 + len(bif_data)
        bif_entries.extend(struct.pack("<IIII", index, offset, len(payload), type_id))
        bif_data.extend(payload)
        keys.extend(struct.pack("<16sHI", b"shared", type_id, index))
    bif = b"BIFFV1  " + struct.pack("<III", len(rows), 0, 20)
    (tmp_path / "resources.bif").write_bytes(bif + bif_entries + bif_data)
    key_table_offset = 64 + 12 + len(bif_name)
    header = struct.pack("<8sIIII40x", b"KEY V1  ", 1, len(rows), 64, key_table_offset)
    bif_row = struct.pack("<IIHH", len(bif) + len(bif_entries) + len(bif_data),
                          76, len(bif_name), 0)
    (tmp_path / "chitin.key").write_bytes(header + bif_row + bif_name + keys)

    reader = library.KEYBIFReader(str(tmp_path))
    reader.load()
    assert reader.list_all_types() == dict.fromkeys((row[0] for row in rows), 1)
    game = library.GameLibrary()
    game._k1_key = reader
    for type_id, payload in rows:
        entry = reader.get("SHARED", type_id)
        assert entry is not None
        assert entry.read() == payload
        assert entry.filename == f"shared.{payload.decode('ascii')}"
        assert reader.list_type(type_id) == game.list_resources(type_id) == [entry]
    assert game.get_texture_data("shared") == b"tpc"
    assert game._get_2da_raw("shared", "K1") == b"2da"
    assert game.get_model_data(library.ModelLibraryEntry(resref="shared", game="K1", source="KEY/BIF")) == (
        b"mdl", b"mdx",
    )


def test_game_library_payload_rows_match_the_owner():
    owner_bytes = (ROOT / "native/GhostRigger.Core.Resources" / SOURCE).read_bytes()
    digest = hashlib.sha256(owner_bytes).hexdigest()
    for project in PROJECTS:
        package = ROOT / "native" / f"GhostRigger.{project}"
        assert (package / SOURCE).read_bytes() == owner_bytes
        manifest = json.loads((package / "GhostRiggerPythonPayload.json").read_text(encoding="utf-8"))
        rows = [row for row in manifest["files"] if row["packaged_path"] == SOURCE]
        assert len(rows) == 1
        assert rows[0]["sha256"] == digest
