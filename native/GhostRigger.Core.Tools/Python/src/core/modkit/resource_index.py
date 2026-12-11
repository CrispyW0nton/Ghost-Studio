"""Read-only installation catalog with exact source addresses for duplicate resources."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import tempfile
from typing import Any

from pykotor.extract.capsule import Capsule
from pykotor.resource.type import ResourceType

from src.core.assets.resource_manager import EXT_TO_TYPE


TYPE_GROUPS: dict[str, frozenset[str]] = {
    "All": frozenset(),
    "Models": frozenset(("mdl", "mdx", "wok", "pwk", "dwk")),
    "Textures": frozenset(("tpc", "tga", "txi", "bmp", "dds", "plt")),
    "Creatures": frozenset(("utc",)),
    "Items": frozenset(("uti",)),
    "Placeables": frozenset(("utp",)),
    "Doors": frozenset(("utd",)),
    "Dialogues": frozenset(("dlg", "lip", "jrl")),
    "Scripts": frozenset(("nss", "ncs")),
    "Tables": frozenset(("2da", "tlk")),
    "Audio": frozenset(("wav", "mp3", "ssf")),
    "Areas": frozenset(("are", "git", "ifo", "lyt", "vis", "pth", "utw", "utt", "ute")),
}


@dataclass(frozen=True, slots=True)
class ResourceCopy:
    path: Path
    size: int
    layer: str
    offset: int = 0
    module: str = ""

    @property
    def location(self) -> str:
        return f"{self.layer} / {self.path.name}"

    def read(self) -> bytes:
        if self.layer in {"Override", "Game root", "Streamed audio"} and self.path.stat().st_size != self.size:
            raise OSError(f"Resource copy has changed; refresh the index: {self.path}")
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            data = handle.read(self.size)
        if len(data) != self.size:
            raise OSError(f"Resource copy has changed or is truncated: {self.path}")
        return data


@dataclass(frozen=True, slots=True)
class ResourceEntry:
    resref: str
    type_id: int
    extension: str
    copies: tuple[ResourceCopy, ...]
    modules: str

    @property
    def filename(self) -> str:
        return f"{self.resref}.{self.extension}"


def _module_name(path: Path) -> str:
    stem = path.stem.casefold()
    for suffix in ("_dlg", "_s", "_loc"):
        stem = stem.removesuffix(suffix)
    return stem


def _extension(type_id: int) -> str:
    return ResourceType.from_id(type_id).extension or f"type-{type_id}"


class ResourceIndex:
    def __init__(self, manager: Any, game: str, folder: Path, entries: list[ResourceEntry],
                 skipped: tuple[str, ...] = ()) -> None:
        self.manager = manager
        self.game = game
        self.folder = folder
        self.entries = entries
        self.skipped = skipped
        self.by_key = {(entry.resref, entry.type_id): entry for entry in entries}
        self.tlk_path = next((p for p in folder.iterdir() if p.name.casefold() == "dialog.tlk"), None)

    @classmethod
    def build(cls, manager: Any, game: str) -> ResourceIndex:
        install = manager.get_k1() if game == "K1" else manager.get_k2()
        if install is None:
            raise ValueError(f"No {game} installation is configured")
        folder = Path(install.game_dir)
        directories = {path.name.casefold(): path for path in folder.iterdir()}
        catalog: dict[tuple[str, int], list[ResourceCopy]] = {}
        skipped: list[str] = []

        def add(name: str, type_id: int, source: ResourceCopy) -> None:
            catalog.setdefault((name.casefold(), type_id), []).append(source)

        # os.scandir reports file sizes with the listing. Asking for each of 60,000 files takes most of a minute.
        def listing(directory: str | Path) -> dict[str, int]:
            with os.scandir(directory) as found:
                return {item.path: item.stat().st_size for item in found if item.is_file()}

        def loose(path: Path, size: int, layer: str, name: str | None = None, type_id: int | None = None) -> None:
            if type_id is None:
                extension = path.suffix.casefold().lstrip(".")
                type_id = EXT_TO_TYPE.get(extension, ResourceType.from_extension(extension).type_id)
            if type_id >= 0:
                add(name or path.stem, type_id, ResourceCopy(path, size, layer))

        override = directories.get("override")
        if override and override.is_dir():
            for name, size in sorted(listing(override).items()):
                loose(Path(name), size, "Override")
        if tlk := directories.get("dialog.tlk"):
            loose(tlk, tlk.stat().st_size, "Game root", "dialog", ResourceType.TLK.type_id)

        def capsules(directory: Path | None, layer: str) -> None:
            if directory is None or not directory.is_dir():
                return
            # MODs are authored replacements; stock RIM companions remain inspectable.
            priority = {".mod": 0, ".erf": 1, ".rim": 2}
            paths = sorted(directory.iterdir(), key=lambda p: (priority.get(p.suffix.casefold(), 3), p.name.casefold()))
            for path in paths:
                if path.suffix.casefold() not in priority:
                    continue
                try:
                    capsule = Capsule(path)
                    for resource in capsule:
                        add(resource.resname(), resource.restype().type_id,
                            ResourceCopy(path, resource.size(), layer, resource.offset(), _module_name(path)))
                except (OSError, ValueError, IndexError, RuntimeError):
                    skipped.append(str(path))

        capsules(directories.get("modules"), "Module")
        capsules(directories.get("lips"), "Lip archive")

        for archive in install._tex_erfs:
            path = Path(archive.path)
            for key, (offset, size) in archive._index.items():
                name, type_id = key.rsplit(":", 1)
                add(name, int(type_id), ResourceCopy(path, size, "Texture pack", offset))

        install._index_loose_audio()
        sizes: dict[str, int] = {}
        for directory in {os.path.dirname(path) for path, _type in install._loose_audio.values()}:
            sizes.update(listing(directory))
        for key, (path, type_id) in install._loose_audio.items():
            if path in sizes:
                loose(Path(path), sizes[path], "Streamed audio", key.rsplit(":", 1)[0], type_id)

        # KEY/BIF indexes already contain offsets, so no resource data is decoded here.
        for key, (bif_id, resource_id) in install._key_map.items():
            archive = install._bif_index.get(bif_id)
            slot = archive._table.get(resource_id) if archive is not None else None
            if slot is None:
                continue
            offset, size = slot
            name, type_id = key.rsplit(":", 1)
            add(name, int(type_id), ResourceCopy(Path(archive.path), size, "BIF", offset))

        entries = []
        for (name, type_id), copies in catalog.items():
            modules = " ".join(dict.fromkeys(copy.module for copy in copies if copy.module))
            entries.append(ResourceEntry(name, type_id, _extension(type_id), tuple(copies), modules))
        entries.sort(key=lambda entry: (entry.resref, entry.extension))
        return cls(manager, game, folder, entries, tuple(skipped))

    def search(self, query: str = "", group: str = "All") -> list[ResourceEntry]:
        terms = query.casefold().split()
        types = {term[5:].lstrip(".") for term in terms if term.startswith("type:") and term[5:]}
        modules = [term[7:] for term in terms if term.startswith("module:") and term[7:]]
        names = [term for term in terms if not term.startswith(("type:", "module:"))]
        group_types = TYPE_GROUPS.get(group, frozenset())
        if not (types or modules or names or group_types):
            return self.entries.copy()
        return [
            entry for entry in self.entries
            if (not types or entry.extension in types)
            and (not group_types or entry.extension in group_types)
            and all(module in entry.modules for module in modules)
            and all(term in entry.resref or term == entry.filename for term in names)
        ]

    def preferred_copy(self, entry: ResourceEntry, query: str) -> ResourceCopy:
        modules = [term[7:] for term in query.casefold().split() if term.startswith("module:") and term[7:]]
        if modules:
            return next((copy for copy in entry.copies if all(term in copy.module for term in modules)), entry.copies[0])
        return entry.copies[0]

    def find(self, resref: str, extension: str) -> ResourceEntry | None:
        return self.by_key.get((resref.casefold(), ResourceType.from_extension(extension).type_id))


def write_copy(path: Path, data: bytes, protected: tuple[Path, ...]) -> Path:
    """Atomic export outside game and save directories; no source file is written."""
    target = path.resolve()
    if any(target.is_relative_to(root.resolve()) for root in protected):
        raise ValueError("Choose an export folder outside installed games and their save folders.")
    for folder in target.parents:
        if (folder / "chitin.key").is_file() or (folder / "SAVEGAME.sav").is_file() or (folder / "savenfo.res").is_file():
            raise ValueError("Choose an export folder outside game installations and save slots.")
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target
