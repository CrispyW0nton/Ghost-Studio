"""Byte-level controls for Ghost Studio's TGA-to-TPC writers."""

import pytest


@pytest.mark.parametrize(
    ("depth", "descriptor", "tga_pixels", "alpha", "encoding", "tpc_pixels"),
    [
        (24, 0x00, "39 28 17 6c 5b 4a a2 91 7e d8 c7 b6",
         "00 00 80 3f", 2, "17 28 39 4a 5b 6c 7e 91 a2 b6 c7 d8"),
        (24, 0x20, "a2 91 7e d8 c7 b6 39 28 17 6c 5b 4a",
         "00 00 80 3f", 2, "7e 91 a2 b6 c7 d8 17 28 39 4a 5b 6c"),
        (32, 0x08, "39 28 17 00 6c 5b 4a 40 a2 91 7e c0 d8 c7 b6 fe",
         "00 00 00 3f", 4, "17 28 39 00 4a 5b 6c 40 7e 91 a2 c0 b6 c7 d8 fe"),
        (32, 0x28, "a2 91 7e c0 d8 c7 b6 fe 39 28 17 00 6c 5b 4a 40",
         "00 00 00 3f", 4, "7e 91 a2 c0 b6 c7 d8 fe 17 28 39 00 4a 5b 6c 40"),
    ],
    ids=["rgb-bottom", "rgb-top", "rgba-bottom", "rgba-top"],
)
def test_uncompressed_tpc_header_and_file_rows(
    tmp_path, depth, descriptor, tga_pixels, alpha, encoding, tpc_pixels,
):
    from src.converters.mesh_converter import tga_to_tpc

    tga = tmp_path / "fixture.tga"
    tpc = tmp_path / "fixture.tpc"
    # TGA type 2, 2x2. The fixture stores BGR(A) in the declared origin order.
    tga.write_bytes(
        b"\x00\x00\x02" + bytes(9) + b"\x02\x00\x02\x00"
        + bytes((depth, descriptor)) + bytes.fromhex(tga_pixels)
    )
    assert tga_to_tpc(str(tga), str(tpc), "clamp 1\n", mipmaps=False)

    raw = tpc.read_bytes()
    assert raw[:4] == b"\x00\x00\x00\x00"  # uncompressed dataSize
    assert raw[4:8] == bytes.fromhex(alpha)  # opaque RGB or mean RGBA alpha 0.5
    assert raw[8:14] == b"\x02\x00\x02\x00" + bytes((encoding, 1))
    assert raw[14:128] == bytes(114)
    assert raw[128:] == bytes.fromhex(tpc_pixels) + b"clamp 1\n"


@pytest.mark.parametrize(
    ("depth", "descriptor", "tga_pixels", "prefix", "block_size", "format_name"),
    [
        (24, 0x00, "39 28 17 6c 5b 4a a2 91 7e d8 c7 b6",
         "08 00 00 00 00 00 80 3f 02 00 02 00 02 02", 8, "DXT1"),
        (32, 0x08, "39 28 17 00 6c 5b 4a 40 a2 91 7e c0 d8 c7 b6 fe",
         "10 00 00 00 00 00 00 3f 02 00 02 00 04 02", 16, "DXT5"),
    ],
    ids=["opaque-dxt1", "alpha-dxt5"],
)
def test_compressed_tpc_keeps_block_size_and_mip_contract(
    tmp_path, depth, descriptor, tga_pixels, prefix, block_size, format_name,
):
    from src.converters.mesh_converter import tga_to_tpc_dxt

    tga = tmp_path / "fixture.tga"
    tpc = tmp_path / "fixture.tpc"
    tga.write_bytes(
        b"\x00\x00\x02" + bytes(9) + b"\x02\x00\x02\x00"
        + bytes((depth, descriptor)) + bytes.fromhex(tga_pixels)
    )
    report = tga_to_tpc_dxt(str(tga), str(tpc), "clamp 1\n")
    assert report["ok"], report
    assert report["fmt"] == format_name
    raw = tpc.read_bytes()
    assert raw[:128] == bytes.fromhex(prefix) + bytes(114)
    assert raw[128 + 2 * block_size:] == b"clamp 1\n"
