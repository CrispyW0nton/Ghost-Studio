"""Inspect known KOTOR PE images and enable Large Address Aware after backup."""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .project_store import _is_link


_LAA = 0x0020
# Fingerprints of locally verified images with the LAA bit cleared. The Steam
# wrapper (.bind) is deliberately excluded, even when its filename is correct.
_BUILDS = {
    "d58b6c3a421eea2296048aade7c78bc85a2a5424973c8b0732f4122c44d46d31": "swkotor.exe",
    "1b6a679f43295b53c593e4cf29934ad335c8f0ccbb84d0a34a4aa661cad99555": "swkotor2.exe",
    "6a522e71631dcee93467bd2010f3b23d9145326e1e2e89305f13ab104dbbffef": "swkotor2.exe",
}


@dataclass(frozen=True)
class ExecutableInfo:
    path: Path
    large_address_aware: bool
    sha256: str
    flags_offset: int


def _inspect(path: Path, data: bytes) -> ExecutableInfo:
    if len(data) < 64 or data[:2] != b"MZ":
        raise ValueError("The selected file is not a Windows PE executable.")
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if pe < 64 or pe + 24 > len(data) or data[pe:pe + 4] != b"PE\0\0":
        raise ValueError("The selected executable has an invalid PE header.")
    machine, section_count, _, _, _, optional_size, flags = struct.unpack_from("<HHIIIHH", data, pe + 4)
    optional = pe + 24
    sections = optional + optional_size
    if (
        machine != 0x14C or not flags & 0x0002 or flags & 0x2000
        or optional_size < 136 or not 1 <= section_count <= 96
        or sections + 40 * section_count > len(data)
        or struct.unpack_from("<H", data, optional)[0] != 0x10B
    ):
        raise ValueError("Expected a 32-bit Windows game executable.")
    section_names = tuple(
        data[offset:offset + 8].rstrip(b"\0").lower()
        for offset in range(sections, sections + 40 * section_count, 40)
    )
    if any(name.startswith((b".bind", b"upx", b".vmp", b".themida")) for name in section_names):
        raise ValueError("This executable is wrapped or packed. Choose a supported unwrapped game build.")
    if any(struct.unpack_from("<II", data, optional + 128)):
        raise ValueError("This executable is signed and cannot be patched here.")
    offset = pe + 22
    normalised = data[:offset] + struct.pack("<H", flags & ~_LAA) + data[offset + 2:]
    if _BUILDS.get(hashlib.sha256(normalised).hexdigest()) != path.name.casefold():
        raise ValueError("Unrecognised KOTOR executable build. No changes were made.")
    return ExecutableInfo(path, bool(flags & _LAA), hashlib.sha256(data).hexdigest(), offset)


def _read(path: Path) -> bytes:
    if _is_link(path.lstat()) or not path.is_file():
        raise ValueError("Choose the regular game executable file.")
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Unrecognised executable size.")
    return path.read_bytes()


def inspect_executable(path: Path) -> ExecutableInfo:
    return _inspect(path.absolute(), _read(path))


def enable_laa(expected: ExecutableInfo) -> Path | None:
    path = expected.path
    data = _read(path)
    current = _inspect(path, data)
    if current != expected:
        raise ValueError("The executable changed after inspection. Inspect the file again.")
    if current.large_address_aware:
        return None
    offset = current.flags_offset
    flags = struct.unpack_from("<H", data, offset)[0] | _LAA
    patched = data[:offset] + struct.pack("<H", flags) + data[offset + 2:]
    _inspect(path, patched)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = path.with_name(f"{path.name}.pre-laa-{timestamp}.bak")
    with backup.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if hashlib.sha256(backup.read_bytes()).hexdigest() != current.sha256:
        raise OSError("The executable backup failed integrity verification.")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(patched)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            shutil.copymode(path, temporary)
            if _read(path) != data:
                raise ValueError("The executable changed before replacement. The backup was retained.")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return backup
