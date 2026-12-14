"""GFF V3.2 orientation and position use distinct wire IDs and widths."""

from struct import unpack_from

from formats import GffFieldType, GffFile, ResRef, read_gff, write_gff

ORIENTATION = (0.25, -0.5, 0.75, 1.0)
POSITION = (-12.5, 2.25, 0.5)

# Hand-encoded from the V3.2 table layout, independent of the Ghost writer.
GFF_BYTES = (
    b"GIT V3.2"
    + bytes.fromhex(
        "38000000 01000000 44000000 05000000 80000000 05000000 "
        "d0000000 20000000 f0000000 14000000 04010000 04000000"
        " ffffffff 00000000 05000000"  # Root struct
        " 0f000000 00000000 00000000"  # List, list-data offset 0
        " 10000000 01000000 00000000"  # Orientation, field-data offset 0
        " 0b000000 02000000 10000000"  # ResRef, field-data offset 16
        " 11000000 03000000 14000000"  # Position, field-data offset 20
        " 04000000 04000000 78563412"  # Inline UINT32
    )
    + b"Children" + b"\0" * 8
    + b"Orientation" + b"\0" * 5
    + b"Neighbor" + b"\0" * 8
    + b"Position" + b"\0" * 8
    + b"Marker" + b"\0" * 10
    + bytes.fromhex("0000803e 000000bf 0000403f 0000803f")
    + b"\x03abc"
    + bytes.fromhex(
        "000048c1 00001040 0000003f"  # Position ends exactly at the field-data boundary
        " 00000000 01000000 02000000 03000000 04000000"  # Field indices
        " 00000000"  # Empty list
    )
)


def assert_fields(document):
    fields = document.root.fields
    assert {label: int(field.type) for label, field in fields.items()} == {
        "Children": 15, "Orientation": 16, "Neighbor": 11, "Position": 17, "Marker": 4,
    }
    assert fields["Children"].value == []
    assert fields["Orientation"].type is GffFieldType.ROTATION
    assert fields["Orientation"].value == ORIENTATION
    assert fields["Neighbor"].value == ResRef("abc")
    assert fields["Position"].type is GffFieldType.POSITION
    assert fields["Position"].value == POSITION
    assert fields["Marker"].value == 0x12345678


def test_read_literal_vector_ids_and_field_data_boundary():
    assert_fields(read_gff(GFF_BYTES))


def test_write_vector_ids_and_payload_lengths():
    document = GffFile("GIT ")
    document.set("Children", GffFieldType.LIST, [])
    document.set("Orientation", GffFieldType.ROTATION, ORIENTATION)
    document.set("Neighbor", GffFieldType.RESREF, ResRef("abc"))
    document.set("Position", GffFieldType.POSITION, POSITION)
    document.set("Marker", GffFieldType.UINT32, 0x12345678)
    encoded = write_gff(document)

    field_start, field_count = unpack_from("<2I", encoded, 16)
    data_start, data_length, indices_start = unpack_from("<3I", encoded, 32)
    assert field_count == 5
    rows = [unpack_from("<3I", encoded, field_start + i * 12) for i in range(field_count)]
    assert rows == [(15, 0, 0), (16, 1, 0), (11, 2, 16), (17, 3, 20), (4, 4, 0x12345678)]
    orientation_offset, neighbor_offset, position_offset = (rows[i][2] for i in (1, 2, 3))
    assert data_start + data_length == indices_start
    assert neighbor_offset - orientation_offset == 16
    assert position_offset - neighbor_offset == 4
    assert data_length - position_offset == 12
    assert encoded[data_start:indices_start] == GFF_BYTES[208:240]
    assert_fields(read_gff(encoded))
