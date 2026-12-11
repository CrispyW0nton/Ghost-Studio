"""Settings and reversible installation of the KOTOR graphics proxy."""

from __future__ import annotations

import configparser
import csv
import ctypes
import hashlib
import json
import math
import os
import stat
import struct
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import NamedTuple

from .project_store import _is_link


DLL_NAME = "opengl32.dll"
INI_NAME = "ghost_graphics.ini"
BACKUP_NAME = "ghost_graphics_backup"
DLL_MARKER = b"GhostStudio.KotorGraphics.x86.v1"


class Setting(NamedTuple):
    key: str
    label: str
    min: float
    max: float
    default: float
    group: str


SETTINGS_SCHEMA = (
    Setting("enabled", "Enable effects", 0, 1, 1, "General"),
    Setting("toggle_key", "Toggle key", 112, 123, 122, "General"),
    Setting("fxaa_on", "Enable FXAA", 0, 1, 0, "FXAA"),
    Setting("fxaa", "Strength", 0, 1, .75, "FXAA"),
    Setting("ao_on", "Enable ambient occlusion", 0, 1, 0, "Ambient occlusion"),
    Setting("ao", "Strength", 0, 1, .35, "Ambient occlusion"),
    Setting("bloom_on", "Enable bloom", 0, 1, 0, "Bloom"),
    Setting("bloom", "Strength", 0, 1, .22, "Bloom"),
    Setting("tone_on", "Enable filmic tone", 0, 1, 0, "Filmic tone"),
    Setting("tone", "Strength", 0, 1, .75, "Filmic tone"),
    Setting("exposure", "Exposure (EV)", -2, 2, 0, "Filmic tone"),
    Setting("grade_on", "Enable colour grade", 0, 1, 0, "Colour grade"),
    Setting("grade", "Strength", 0, 1, 1, "Colour grade"),
    Setting("saturation", "Saturation", 0, 2, 1, "Colour grade"),
    Setting("contrast", "Contrast", .5, 1.5, 1, "Colour grade"),
    Setting("temperature", "Temperature", -1, 1, 0, "Colour grade"),
    Setting("tint", "Tint", -1, 1, 0, "Colour grade"),
    Setting("lift", "Shadow lift", -.25, .25, 0, "Colour grade"),
    Setting("sharpen_on", "Enable sharpening", 0, 1, 0, "Sharpening"),
    Setting("sharpen", "Strength", 0, 1, .18, "Sharpening"),
    Setting("fog_on", "Enable distance fog", 0, 1, 0, "Distance fog"),
    Setting("fog", "Strength", 0, 1, .22, "Distance fog"),
    Setting("vignette_on", "Enable vignette", 0, 1, 0, "Vignette"),
    Setting("vignette", "Strength", 0, 1, .24, "Vignette"),
    Setting("grain_on", "Enable film grain", 0, 1, 0, "Film grain"),
    Setting("grain", "Strength", 0, 1, .18, "Film grain"),
    Setting("rays_on", "Enable god rays", 0, 1, 0, "God rays"),
    Setting("rays", "Strength", 0, 1, .25, "God rays"),
    Setting("day_on", "Enable time-of-day tint", 0, 1, 0, "Time of day"),
    Setting("day", "Strength", 0, 1, .45, "Time of day"),
    Setting("hour", "Hour (0–24)", 0, 24, 12, "Time of day"),
)

_DEFAULTS = {setting.key: setting.default for setting in SETTINGS_SCHEMA}
PRESETS = {
    "Off": {**_DEFAULTS},
    "Clean": {**_DEFAULTS, "fxaa_on": 1, "sharpen_on": 1},
    "Cinematic": {**_DEFAULTS, "fxaa_on": 1, "ao_on": 1, "bloom_on": 1, "tone_on": 1,
                  "grade_on": 1, "saturation": .92, "contrast": 1.08, "vignette_on": 1,
                  "grain_on": 1, "rays_on": 1},
    "Warm desert": {**_DEFAULTS, "fxaa_on": 1, "bloom_on": 1, "grade_on": 1,
                    "temperature": .48, "saturation": 1.12, "fog_on": 1, "day_on": 1, "hour": 17},
    "Cold night": {**_DEFAULTS, "ao_on": 1, "tone_on": 1, "exposure": -.35, "grade_on": 1,
                   "temperature": -.6, "saturation": .72, "fog_on": 1, "vignette_on": 1,
                   "day_on": 1, "hour": 1},
    "Performance": {**_DEFAULTS, "fxaa_on": 1, "fxaa": .45},
}


@dataclass(frozen=True)
class GraphicsStatus:
    game_dir: Path
    state: str
    description: str
    dll_sha256: str | None = None
    restores: Path | None = None


def validate_settings(values: Mapping[str, object]) -> dict[str, float]:
    """Validate preset or INI values and supply defaults for omitted keys."""
    if not isinstance(values, Mapping) or values.keys() - _DEFAULTS.keys():
        raise ValueError("Expected an object containing graphics settings only.")
    result = dict(_DEFAULTS)
    for field in SETTINGS_SCHEMA:
        if field.key not in values:
            continue
        try:
            value = float(values[field.key])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"{field.label} must be numeric.") from exc
        if not math.isfinite(value) or not field.min <= value <= field.max:
            raise ValueError(f"{field.label} must be between {field.min} and {field.max}.")
        if field.key in {"enabled", "toggle_key"} or field.key.endswith("_on"):
            if not value.is_integer():
                raise ValueError(f"{field.label} requires a whole number.")
        result[field.key] = value
    return result


def _folder(game_dir: str | Path) -> Path:
    root = Path(game_dir).resolve(strict=True)
    if not root.is_dir() or not any((root / exe).is_file() for exe in ("swkotor.exe", "swkotor2.exe")):
        raise ValueError("Choose a folder containing swkotor.exe or swkotor2.exe.")
    return root


def _file(path: Path, limit: int = 64 * 1024 * 1024) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError(f"Expected a regular file of at most {limit} bytes at {path}.")
    return path.read_bytes()


def _x86_dll(data: bytes) -> bool:
    if len(data) < 88 or data[:2] != b"MZ":
        return False
    pe = struct.unpack_from("<I", data, 60)[0]
    return (64 <= pe <= len(data) - 26 and data[pe:pe + 6] == b"PE\0\0L\x01"
            and bool(struct.unpack_from("<H", data, pe + 22)[0] & 0x2000)
            and data[pe + 24:pe + 26] == b"\x0b\x01")


def _ours(data: bytes) -> bool:
    return _x86_dll(data) and DLL_MARKER + b"\0" in data


def _foreign_name(data: bytes) -> str:
    lowered = data.lower()
    for name, signatures in (
        ("ReShade", (b"reshade",)),
        ("dgVoodoo", (b"dgvoodoo",)),
        ("OpenGL system library", (b"opengl client dll",)),
        ("widescreen patch", (b"widescreen", b"uniws", b"flawless widescreen")),
        ("community patch", (b"community patch", b"communitypatch")),
    ):
        if any(marker in lowered or marker.decode().encode("utf-16le") in lowered for marker in signatures):
            return f"Possible {name}"
    return "Unidentified OpenGL DLL"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backups(root: Path) -> Path:
    path = root / BACKUP_NAME
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a regular backup folder at {path}.")
    return path


def _snapshot(root: Path, operation: str, filename: str, data: bytes | None, **metadata: object) -> Path:
    directory = _backups(root)
    directory.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = directory / f"{operation}-{stamp}"
    backup.mkdir()
    if data is not None:
        _replace(backup / filename, data, None)
        if _file(backup / filename) != data:
            raise OSError("Could not verify the graphics backup.")
    manifest = {"operation": operation, "file": filename, "previous_sha256": None if data is None else _sha(data),
                **metadata}
    _replace(backup / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode(), None)
    return backup


def _restore_copy(root: Path, digest: str) -> Path | None:
    for entry in sorted(_backups(root).glob("install-*"), reverse=True):
        info = entry.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Invalid graphics backup folder at {entry}.")
        raw = _file(entry / "manifest.json", 65536)
        if raw is None:
            continue  # An interrupted backup cannot have reached the DLL replacement.
        manifest = json.loads(raw)
        if manifest.get("operation") != "install" or manifest.get("installed_sha256") != digest:
            continue
        previous = manifest.get("previous_sha256")
        if previous is None:
            return None
        path = entry / DLL_NAME
        data = _file(path)
        if data is None or _sha(data) != previous:
            raise ValueError(f"The original OpenGL DLL backup failed verification at {path}.")
        return path
    return None


def _describe(root: Path, data: bytes | None) -> GraphicsStatus:
    if data is None:
        return GraphicsStatus(root, "absent", "Effects DLL is ready to install.")
    digest = _sha(data)
    if _ours(data):
        return GraphicsStatus(root, "installed", "GhostStudio effects are installed.", digest,
                              _restore_copy(root, digest))
    return GraphicsStatus(root, "foreign", f"{_foreign_name(data)} is already installed.", digest)


def status(game_dir: str | Path) -> GraphicsStatus:
    root = _folder(game_dir)
    return _describe(root, _file(root / DLL_NAME))


def _require_game_closed() -> None:
    if os.name != "nt":
        raise OSError("Installing or removing the graphics DLL requires Windows.")
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
    result = subprocess.run([str(system), "/fo", "csv", "/nh"], check=True, capture_output=True,
                            text=True, errors="replace", timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    rows = [row for row in csv.reader(result.stdout.splitlines()) if len(row) >= 2 and row[1].isdigit()]
    if not rows:
        raise OSError("The Windows process list is unavailable. Install or removal was skipped.")
    for row in rows:
        if row[0].lower().startswith("swkotor") and row[0].lower().endswith(".exe"):
            raise OSError(f"Close {row[0]} before installing or removing the graphics DLL.")


@contextmanager
def _mutation(root: Path) -> Iterator[None]:
    if os.name != "nt":
        raise OSError("Graphics installation settings require Windows.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    for function in (kernel.CloseHandle, kernel.ReleaseMutex):
        function.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    name = "Local\\GhostStudio.Graphics." + _sha(os.path.normcase(str(root)).encode("utf-8"))
    mutex = kernel.CreateMutexW(None, False, name)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(mutex, 10000) not in (0, 0x80):
            raise OSError("Another graphics operation is using this game folder.")
        try:
            yield
        finally:
            kernel.ReleaseMutex(mutex)
    finally:
        kernel.CloseHandle(mutex)


def _replace(path: Path, data: bytes, expected: bytes | None) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".ghost-graphics-", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            if _file(path) != expected:
                raise OSError(f"{path.name} changed during the operation. The backup was retained.")
            if expected is None:
                # Windows rename refuses to overwrite a file that appeared after inspection.
                os.rename(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def install(game_dir: str | Path, dll_path: str | Path, *, replace: bool = False,
            expected: GraphicsStatus | None = None) -> GraphicsStatus:
    """Install the marked DLL following explicit approval to modify the game folder."""
    root = _folder(game_dir)
    candidate = _file(Path(dll_path))
    if candidate is None or not _ours(candidate):
        raise ValueError("Select the built 32-bit GhostStudio Graphics DLL.")
    with _mutation(root):
        _require_game_closed()
        path = root / DLL_NAME
        previous = _file(path)
        current = _describe(root, previous)
        if expected is not None and expected != current:
            raise ValueError("The graphics installation changed. Review its status and confirm again.")
        if previous == candidate:
            return current
        if current.state == "installed":
            raise ValueError("Remove the current GhostStudio graphics DLL before installing a different build.")
        if current.state == "foreign" and not replace:
            raise FileExistsError(current.description + " Explicit replacement approval is required.")
        _snapshot(root, "install", DLL_NAME, previous, installed_sha256=_sha(candidate))
        _replace(path, candidate, previous)
        return _describe(root, candidate)


def uninstall(game_dir: str | Path, *, expected: GraphicsStatus | None = None) -> GraphicsStatus:
    """Remove only this proxy and restore the previous DLL if one was backed up."""
    root = _folder(game_dir)
    with _mutation(root):
        _require_game_closed()
        path = root / DLL_NAME
        previous = _file(path)
        current = _describe(root, previous)
        if expected is not None and expected != current:
            raise ValueError("The graphics installation changed. Review its status and confirm again.")
        if current.state != "installed" or previous is None:
            return current
        restored = None if current.restores is None else _file(current.restores)
        if current.restores is not None and restored is None:
            raise OSError("The original graphics backup disappeared before restoration.")
        backup = _snapshot(root, "remove", DLL_NAME, previous)
        if restored is None:
            if _file(path) != previous:
                raise OSError("The OpenGL DLL changed during removal. The backup was retained.")
            os.replace(path, backup / DLL_NAME)
        else:
            if _restore_copy(root, _sha(previous)) != current.restores or _file(current.restores) != restored:
                raise OSError("The original graphics backup changed before restoration.")
            _replace(path, restored, previous)
        return _describe(root, restored)


def _read_ini(data: bytes | None) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    if data is not None:
        parser.read_string(data.decode("utf-8-sig"))
    return parser


def _section(parser: configparser.ConfigParser) -> str:
    return next((section for section in parser.sections() if section.casefold() == "graphics"), "graphics")


def read_settings(game_dir: str | Path) -> dict[str, float]:
    parser = _read_ini(_file(_folder(game_dir) / INI_NAME, 65536))
    name = _section(parser)
    section = parser[name] if parser.has_section(name) else {}
    return validate_settings({key: section[key] for key in _DEFAULTS if key in section})


def write_settings(game_dir: str | Path, values: Mapping[str, object]) -> dict[str, float]:
    """Save an explicitly applied preset, including while the game is running."""
    settings = validate_settings(values)
    root = _folder(game_dir)
    with _mutation(root):
        existing_dll = _file(root / DLL_NAME)
        if existing_dll is not None and not _ours(existing_dll):
            raise FileExistsError(f"{_foreign_name(existing_dll)} is already installed. Review the installation first.")
        path = root / INI_NAME
        previous = _file(path, 65536)
        parser = _read_ini(previous)
        section = _section(parser)
        if not parser.has_section(section):
            parser.add_section(section)
        for key, value in settings.items():
            parser[section][key] = f"{value:.9g}"
        buffer = StringIO()
        parser.write(buffer, space_around_delimiters=False)
        data = buffer.getvalue().encode("utf-8")
        if data != previous:
            if previous is not None:
                _snapshot(root, "settings", INI_NAME, previous)
            _replace(path, data, previous)
    return settings
