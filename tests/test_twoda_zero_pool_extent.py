"""Generated binary 2DA cases for the Core.IO fallback."""

import struct

import pytest

from src.core.templates.twoda import TwoDA


def binary_table(row_labels, offsets, pool, *, size=None):
    labels = b"".join(label + b"\t" for label in row_labels)
    return (
        b"2DA V2.b\nleft\tright\t\0"
        + struct.pack("<I", len(row_labels))
        + labels
        + struct.pack(f"<{len(offsets)}H", *offsets)
        + struct.pack("<H", len(pool) if size is None else size)
        + pool
    )


@pytest.fixture(autouse=True)
def use_core_io_fallback(monkeypatch):
    monkeypatch.setattr(TwoDA, "_parse_with_pykotor", classmethod(lambda *args: None))


@pytest.mark.parametrize("size, trailer", [(0, b""), (None, b"ignored trailer")])
def test_binary_pool_reads_suffixes_and_empty_cells(size, trailer):
    data = binary_table((b"first", b"second"), (4, 0, 9, 4), b"red blue\0\0", size=size)
    table = TwoDA.from_bytes(data + trailer)
    assert table.columns == ["left", "right"]
    assert [(row.label, row[0], row[1]) for row in table] == [
        ("first", "blue", "red blue"), ("second", "", "blue")
    ]


@pytest.mark.parametrize("size", [0, None])
def test_binary_pool_with_no_rows(size):
    table = TwoDA.from_bytes(binary_table((), (), b"", size=size))
    assert (table.columns, list(table)) == (["left", "right"], [])


@pytest.mark.parametrize("size", [0, None])
def test_binary_pool_with_only_empty_strings(size):
    table = TwoDA.from_bytes(binary_table((b"",), (0, 0), b"\0", size=size))
    assert table._labels == [""]
    assert table._rows == [["", ""]]


@pytest.mark.parametrize("offsets, pool, size", [
    ((0, 2), b"a\0", 0),     # offset at the end of the resource
    ((0, 0), b"a", 0),       # missing terminator
    ((0, 0), b"a\0b\0", 0),  # unreferenced trailing string
    ((0, 0), b"", 0),        # offsets with no string pool
    ((0, 0), b"a\0", 1),     # terminator outside the counted pool
    ((0, 0), b"a\0", 3),     # counted pool crosses the end of the resource
    ((0, 2), b"a\0", 2),     # offset outside the counted pool
])
def test_binary_pool_rejects_malformed_bounds(offsets, pool, size):
    table = TwoDA.from_bytes(binary_table((b"1",), offsets, pool, size=size))
    assert (table._labels, table._rows) == ([], [])
