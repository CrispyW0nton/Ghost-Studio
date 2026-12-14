"""Ghost Core.IO V2.b reader, independent of optional packages."""

import struct

import pytest

from src.core.templates.twoda import TwoDA


def sample():
    text = b"Jedi_Master_Robe\0N\0Miner_Uniform\0C\0"
    return (b"2DA V2.b\nlabel\tbodyvar\t\0" + struct.pack("<I", 2) +
            b"37\t103\t" + struct.pack("<5H", 0, 17, 19, 33, len(text)) + text)


def test_native_binary_reads_labels_zero_offset_and_string_size(monkeypatch):
    monkeypatch.setattr(TwoDA, "_parse_with_pykotor", classmethod(lambda *a: None))
    table = TwoDA.from_bytes(sample(), "baseitems")
    assert table._labels == ["37", "103"]
    assert table._rows == [["Jedi_Master_Robe", "N"], ["Miner_Uniform", "C"]]


def test_first_offset_need_not_be_zero():
    data = sample().replace(b"37\t103\t\x00\x00", b"37\t103\t\x13\x00")
    table = TwoDA._parse_binary(data, "alias")
    assert table.get(0, "label") == table.get(1, "label") == "Miner_Uniform"


@pytest.mark.parametrize("data", [
    sample()[:-1], sample()[:36], sample().replace(b"103\t", b"103"),
    sample().replace(struct.pack("<I", 2), struct.pack("<I", 0xffffffff), 1),
])
def test_incomplete_binary_never_returns_displaced_cells(data):
    assert not TwoDA._parse_binary(data, "incomplete")._rows
