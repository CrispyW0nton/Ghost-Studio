import importlib.util
from pathlib import Path
import struct
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("Core.Resources", "Core.Tools", "Runtime.Shared")


@pytest.fixture(scope="module", params=PACKAGES)
def library(request):
    source = ROOT / "native" / f"GhostRigger.{request.param}" / "Python/src/resources/game_library.py"
    spec = importlib.util.spec_from_file_location("rim_game_library", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[spec.name]


def make_rim(rows, table_offset=120):
    header = bytearray(table_offset)
    header[:8] = b"RIM V1.0"
    struct.pack_into("<II", header, 12, len(rows), table_offset)
    directory = bytearray()
    body = bytearray()
    payload_start = table_offset + 32 * len(rows)
    for resource_id, (name, kind, payload) in enumerate(rows, start=83):
        offset = payload_start + len(body) if payload is not None else 0
        directory += struct.pack("<16sIIII", name, kind, resource_id, offset, len(payload or b""))
        body += payload or b""
    return bytes(header + directory + body)


@pytest.mark.parametrize("filename", ("sample.rim", "SAMPLE.RIM", "rim-as-erf.erf", "no_suffix"))
def test_rim_signature_typed_keys_and_reload(library, tmp_path, filename):
    path = tmp_path / filename
    path.write_bytes(make_rim((
        (b"ShArEd", 2029, b"dialogue"),
        (b"shared", 2027, b"creature"),
        (b"FullSixteenChars", 0x10021, b"wide type"),
        (b"zero", 2029, None),
        (b"empty", 2029, b""),
    ), table_offset=144))
    reader = library.ERFReader(str(path))
    reader.load()
    reader.load()
    start = 144 + 5 * 32
    assert [(e.resref, e.res_type, e.offset, e.size, e.read()) for e in reader.list_all()] == [
        ("shared", 2029, start, 8, b"dialogue"),
        ("shared", 2027, start + 8, 8, b"creature"),
        ("fullsixteenchars", 0x10021, start + 16, 9, b"wide type"),
        ("zero", 2029, 0, 0, b""),
        ("empty", 2029, start + 25, 0, b""),
    ]
    assert reader.get("SHARED", 2029) is reader.get("shared", 2029)
    assert reader.get("Shared", 33) is None
    assert reader.list_type(2029) == [reader.get(name, 2029) for name in ("shared", "zero", "empty")]
    assert all(e.source_file == str(path) and e.data is None for e in reader.list_all())

    path.write_bytes(make_rim(((b"new", 2029, b"replacement"),)))
    reader.load()
    assert reader.get("shared", 2029) is None
    assert [e.resref for e in reader.list_type(2029)] == ["new"]


def test_rim_scan_reaches_game_library_lookup(library, tmp_path):
    modules = tmp_path / "modules"
    modules.mkdir()
    (modules / "area_s.RIM").write_bytes(make_rim(((b"DaN13_CoRt", 2029, b"DLG V3.2"),)))
    game = library.GameLibrary()
    game.scan(game_dir=str(tmp_path), auto_detect=False)
    assert game.get_resource_data("DAN13_CORT", 2029) == b"DLG V3.2"
    assert game.get_resource_data("dan13_cort", 33) is None


def test_rim_index_does_not_read_payload(library, tmp_path, monkeypatch):
    path = tmp_path / "lazy.rim"
    payload = b"x" * (512 * 1024)
    path.write_bytes(make_rim(((b"lazy", 2029, payload),)))
    reads = []

    class TracedFile:
        def __enter__(self):
            self.stream = path.open("rb")
            return self

        def __exit__(self, *exc):
            self.stream.close()

        def seek(self, *args):
            return self.stream.seek(*args)

        def read(self, size=-1):
            assert size >= 0
            reads.append((self.stream.tell(), size))
            return self.stream.read(size)

    monkeypatch.setattr(library, "open", lambda *_: TracedFile(), raising=False)
    reader = library.ERFReader(str(path))
    reader.load()
    assert reads == [(0, 8), (8, 12), (120, 32)]
    assert reader.get("lazy", 2029).read() == payload
    assert reads[-1] == (152, len(payload))


@pytest.mark.parametrize("damage", (
    "empty_file", "short_magic", "short_fields", "short_header", "short_table",
    "bad_magic", "wrong_version", "table_in_header", "table_after_eof",
    "huge_count", "row_in_table", "nonempty_zero_offset", "row_after_eof",
    "payload_truncated", "huge_size", "empty_after_eof", "bad_name", "empty_name",
    "duplicate_key", "file_removed",
))
def test_bad_rim_leaves_no_index(library, tmp_path, damage):
    path = tmp_path / "damaged.rim"
    valid = make_rim(((b"first", 2029, b"good"), (b"second", 2029, b"payload")))
    path.write_bytes(valid)
    reader = library.ERFReader(str(path))
    reader.load()
    assert reader.get("first", 2029) is not None

    damaged = bytearray(valid)
    if damage == "file_removed":
        path.rename(tmp_path / "relocated.rim")
    elif damage in ("empty_file", "short_magic", "short_fields", "short_header", "short_table",
                    "payload_truncated"):
        end = {"empty_file": 0, "short_magic": 5, "short_fields": 19,
               "short_header": 119, "short_table": 183, "payload_truncated": -1}[damage]
        path.write_bytes(damaged[:end])
    else:
        if damage == "bad_magic":
            damaged[:4] = b"RIFF"
        elif damage == "wrong_version":
            damaged[4:8] = b"V1.1"
        elif damage == "table_in_header":
            struct.pack_into("<I", damaged, 16, 119)
        elif damage == "table_after_eof":
            struct.pack_into("<I", damaged, 16, len(valid) + 1)
        elif damage == "huge_count":
            struct.pack_into("<I", damaged, 12, 0xffffffff)
        elif damage in ("row_in_table", "nonempty_zero_offset", "row_after_eof"):
            offset = {"row_in_table": 183, "nonempty_zero_offset": 0,
                      "row_after_eof": len(valid) + 1}[damage]
            struct.pack_into("<I", damaged, 152 + 24, offset)
        elif damage == "huge_size":
            struct.pack_into("<I", damaged, 152 + 28, 0xffffffff)
        elif damage == "empty_after_eof":
            struct.pack_into("<II", damaged, 152 + 24, len(valid) + 1, 0)
        elif damage == "bad_name":
            damaged[152] = 0xff
        elif damage == "empty_name":
            damaged[152] = 0
        elif damage == "duplicate_key":
            damaged[152:168] = b"FIRST".ljust(16, b"\0")
        path.write_bytes(damaged)

    reader.load()
    assert reader.list_all() == reader.list_type(2029) == []
    assert reader.get("first", 2029) is None


def test_empty_rim_is_valid(library, tmp_path, caplog):
    path = tmp_path / "empty.rim"
    path.write_bytes(make_rim(()))
    reader = library.ERFReader(str(path))
    reader.load()
    assert reader.list_all() == []
    assert not caplog.records


@pytest.mark.parametrize("magic", (b"ERF V1.0", b"MOD V1.0", b"SAV V1.0"))
def test_erf_family_dispatch_under_rim_suffix(library, tmp_path, magic):
    path = tmp_path / "not-a-rim.RIM"
    header = bytearray(160)
    header[:8] = magic
    struct.pack_into("<IIII", header, 16, 1, 160, 160, 184)
    payload = b"payload"
    path.write_bytes(header + struct.pack("<16sIHHII", b"MiXeD", 0, 2029, 0, 192, len(payload)) + payload)
    reader = library.ERFReader(str(path))
    reader.load()
    reader.load()
    entry = reader.get("MIXED", 2029)
    assert (entry.resref, entry.offset, entry.size, entry.read()) == ("mixed", 192, len(payload), payload)
    assert reader.list_all() == reader.list_type(2029) == [entry]
