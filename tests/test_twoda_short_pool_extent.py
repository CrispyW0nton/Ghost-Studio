"""Core.IO opt-in V2.b recovery with generated resources only."""

import logging
import struct
from hashlib import sha256

import pytest

from src.core.templates import twoda


def binary_table(pool, size, offsets=(0, 6, 8, 0), labels=(b"7", b"7")):
    return (
        b"2DA V2.b\nfirst\tsecond\t\0"
        + struct.pack("<I", len(labels))
        + b"".join(label + b"\t" for label in labels)
        + struct.pack(f"<{len(offsets) + 1}H", *offsets, size)
        + pool
    )


SHORT = binary_table(b"alpha\0new\0", 6)


def recover(data):
    return twoda.TwoDA.from_bytes(data, recover_short_pool_sha256=sha256(data).hexdigest())


def test_verified_read_bypasses_optional_backends_and_keeps_physical_order(monkeypatch, caplog):
    with monkeypatch.context() as patch:
        patch.setattr(twoda.TwoDA, "_parse_with_pykotor", lambda *_: None)
        patch.setattr(twoda, "native_templates", lambda: None)
        assert not list(twoda.TwoDA.from_bytes(SHORT))

    def unexpected_backend(*_):
        pytest.fail("opted-in recovery called an optional backend")

    monkeypatch.setattr(twoda.TwoDA, "_parse_with_pykotor", unexpected_backend)
    monkeypatch.setattr(twoda, "native_templates", unexpected_backend)
    with caplog.at_level(logging.INFO, logger=twoda.__name__):
        table = twoda.TwoDA.from_bytes(
            SHORT, "arbitrary", recover_short_pool_sha256=sha256(SHORT).hexdigest().upper()
        )
    assert table.name == "arbitrary"
    assert table.columns == ["first", "second"]
    assert [(row.index, row.label, row[0], row[1]) for row in table] == [
        (0, "7", "alpha", "new"), (1, "7", "w", "alpha"),
    ]
    assert "declared 6 bytes, read 10 bytes" in caplog.messages[0]


def test_count_boundary_can_split_a_referenced_string():
    data = binary_table(b"alpha\0new\0", 7, (0, 6), (b"5",))
    assert recover(data)._rows == [["alpha", "new"]]


def test_recovery_accepts_the_largest_supported_pool():
    size = 65535
    data = binary_table(b"\0" * (size - 2) + b"x\0", size - 2, (0, size - 2), (b"2",))
    assert recover(data)._rows == [["", "x"]]


@pytest.mark.parametrize("digest", ["", "g" * 64, 123])
def test_refuses_malformed_integrity(digest):
    with pytest.raises(ValueError, match="expected SHA-256 must contain 64 hexadecimal digits"):
        twoda.TwoDA.from_bytes(SHORT, recover_short_pool_sha256=digest)


@pytest.mark.parametrize("data", [SHORT[:-1], SHORT + b"trailer", SHORT.replace(b"new", b"few")])
def test_rejects_changed_bytes_even_when_locally_well_formed(data):
    with pytest.raises(ValueError, match="input SHA-256 does not match expected SHA-256"):
        twoda.TwoDA.from_bytes(data, recover_short_pool_sha256=sha256(SHORT).hexdigest())


@pytest.mark.parametrize(("data", "reason"), [
    (b"2DA V2.0\n\nlabel\n", "expected a binary V2.b header"),
    (b"2DA V2.b\n", "truncated binary header"),
    (b"2DA V2.b\ncolumn", "missing column block terminator"),
    (b"2DA V2.b\n\0" + b"\0" * 4, "column block contains no columns"),
    (b"2DA V2.b\nfirst\0\0", "truncated row count"),
    (SHORT[:-16], "truncated row labels, cell offsets or pool size word"),
    (SHORT.replace(b"7\t7\t", b"7\0X\t"), "invalid tab-terminated label at physical row 0"),
    (binary_table(b"a\0", 3, (0, 0), (b"8",)), "declared pool 3 exceeds available 2 bytes"),
    (binary_table(b"a\0", 2, (0, 0), (b"8",)), "expected a short nonzero pool"),
    (binary_table(b"a\0", 0, (0, 0), (b"8",)), "expected a short nonzero pool"),
    (binary_table(b"a\0tail\0", 2, (0, 0), (b"8",)), "all referenced strings fit"),
    (binary_table(b"a\0tail\0", 2, (), ()), "no cell offsets reference the pool"),
    pytest.param(binary_table(b"\0" * 65536, 1), "exceeds 65535-byte recovery limit", id="oversized-pool"),
    (binary_table(b"a\0", 1, (0, 2), (b"8",)), "cell offset 2 is outside"),
    (binary_table(b"a\0z", 2, (0, 2), (b"8",)), "offset 2 has no NUL terminator"),
    (SHORT + b"trailer", "bytes follow the last referenced string"),
    (SHORT + b"trailer\0", "bytes follow the last referenced string"),
])
def test_refuses_structurally_invalid_or_out_of_scope_input_even_with_matching_digest(data, reason):
    with pytest.raises(ValueError, match=reason):
        recover(data)


def test_every_truncated_prefix_is_refused_even_with_matching_digest():
    for end in range(len(SHORT)):
        with pytest.raises(ValueError):
            recover(SHORT[:end])
