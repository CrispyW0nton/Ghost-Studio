"""Module travel, music/ambience settings and install-wide audio discovery."""
from __future__ import annotations

from dataclasses import dataclass, replace
import logging
import os
from pathlib import Path
from typing import Iterable

from pykotor.extract.capsule import LazyCapsule
from pykotor.extract.file import FileResource
from pykotor.resource.formats.gff import GFFList, GFFStruct, read_gff
from pykotor.resource.formats.wav import get_deobfuscation_result
from pykotor.resource.type import ResourceType

from .rpg_data import AssetRef, Field, FieldGroup, RuleGff, RuleRow, RulesData
from .wave_audio import normalize_audio

log = logging.getLogger(__name__)
_AUDIO_TYPES = (ResourceType.WAV, ResourceType.MP3)
_MODULE_TYPES = (ResourceType.ARE, ResourceType.GIT)
_BLUEPRINT_TYPES = (ResourceType.UTI, ResourceType.UTC, ResourceType.UTM)
_AUDIO_SETTINGS = {
    "MusicDay": ("Day music", "ambientmusic"),
    "MusicNight": ("Night music", "ambientmusic"),
    "MusicBattle": ("Battle music", "ambientmusic"),
    "AmbientSndDay": ("Day ambience", "ambientsound"),
    "AmbientSndNit": ("Night ambience", "ambientsound"),
    "AmbientSndNight": ("Night ambience", "ambientsound"),
}
_AUX_SETTINGS = (
    ("MusicDelay", "Delay between tracks (ms)", ()),
    ("AmbientSndDayVol", "Day ambience volume", ()),
    ("AmbientSndNitVol", "Night ambience volume", ()),
    ("AmbientSndNightVol", "Night ambience volume", ()),
    ("EnvAudio", "Environmental audio preset", ()),
)
_LINK_TYPES = (("0", "Disabled"), ("1", "Door"), ("2", "Waypoint"))


def module_name(path: Path) -> str:
    stem = path.stem.casefold()
    for suffix in ("_dlg", "_loc", "_s"):
        if stem.endswith(suffix):
            return stem.removesuffix(suffix)
    return stem


@dataclass(frozen=True, slots=True)
class SoundRef:
    name: str
    kind: ResourceType
    path: Path | None = None
    archive: AssetRef | None = None


class ModuleLibrary:
    """Resource identities are scoped to their source capsule, not just a resref."""

    def __init__(self, data: RulesData) -> None:
        self.data = data
        self.install = data.install
        self.root = data.game_dir
        self._indexed = False
        self._entries: dict[ResourceType, list[FileResource]] = {}
        self._areas: dict[str, dict[ResourceType, dict[str, AssetRef]]] = {}
        self._module_labels: dict[str, str] = {}
        self._sounds: tuple[RuleRow, ...] | None = None
        self._loose_sounds: dict[str, list[SoundRef]] = {}

    def _index_modules(self) -> None:
        if self._indexed:
            return
        folder = self.root / "modules"
        if not folder.is_dir():
            self._indexed = True
            return
        paths = sorted(folder.iterdir(), key=lambda p: (
            {".mod": 0, ".rim": 1, ".erf": 2}.get(p.suffix.casefold(), 3), p.name.casefold()
        ))
        for path in paths:
            if path.suffix.casefold() not in {".mod", ".rim", ".erf"}:
                continue
            try:
                resources = LazyCapsule(path)
                for resource in resources:
                    kind = resource.restype()
                    if kind not in (*_MODULE_TYPES, *_BLUEPRINT_TYPES, *_AUDIO_TYPES):
                        continue
                    self._entries.setdefault(kind, []).append(resource)
                    if kind in _MODULE_TYPES:
                        ref = self.data.archive_ref(resource)
                        self._areas.setdefault(module_name(path), {}).setdefault(kind, {}).setdefault(ref.name, ref)
            except (OSError, ValueError, EOFError):
                log.warning("Could not index module capsule %s", path.name, exc_info=True)
        self._indexed = True

    def archive_entries(self, kind: ResourceType) -> Iterable[FileResource]:
        self._index_modules()
        return self._entries.get(kind, ())

    def _module_for(self, ref: AssetRef) -> str:
        return module_name(Path(ref.origin)) if ref.origin else ref.name

    def _area_name(self, module: str, area: str) -> str:
        ref = self._areas.get(module, {}).get(ResourceType.ARE, {}).get(area)
        if ref is None:
            return area
        raw = self.data.asset_bytes(ref)
        if raw:
            root = read_gff(raw).root
            if root.exists("Name"):
                return self.data.localized(root["Name"]) or area
        return area

    def module_rows(self, studio: str) -> tuple[RuleRow, ...]:
        self._index_modules()
        rows = []
        for module, kinds in sorted(self._areas.items()):
            for area, ref in kinds.get(ResourceType.GIT, {}).items():
                try:
                    name = self._area_name(module, area)
                except (ValueError, OSError, EOFError):
                    name = area
                self._module_labels.setdefault(module, name)
                rows.append(RuleRow(ref, name, f"{module} · {ref.filename}"))
            if studio == "Module music and ambience":
                # The standard location is GIT.AreaProperties; include any ARE
                # carrying sound settings too, without reconstructing either GFF.
                for area, ref in kinds.get(ResourceType.ARE, {}).items():
                    try:
                        payload = self.data.asset_bytes(ref)
                        if payload and self._audio_paths(read_gff(payload).root):
                            rows.append(RuleRow(ref, self._area_name(module, area), f"{module} · {ref.filename}"))
                    except (OSError, ValueError, EOFError):
                        continue
        return tuple(rows)

    @staticmethod
    def _audio_paths(root: GFFStruct) -> tuple[tuple[str, ...], ...]:
        paths = []
        if any(root.exists(key) for key in _AUDIO_SETTINGS):
            paths.append(())
        if root.exists("AreaProperties") and any(root["AreaProperties"].exists(key) for key in _AUDIO_SETTINGS):
            paths.append(("AreaProperties",))
        return tuple(paths)

    def _music_fields(self, doc: RuleGff) -> tuple[FieldGroup, ...]:
        groups = []
        for path in self._audio_paths(doc.gff.root):
            fields = []
            for key, (title, table) in _AUDIO_SETTINGS.items():
                if not doc.node(path).exists(key):
                    continue
                choices = (("-1", "None"), *self.data.choices(table))
                field = self.data.gff_fields(doc, path, ((key, title, choices),))[0]
                try:
                    index = int(field.value)
                except ValueError:
                    index = -1
                resource = self.data.table_row(table, index).get("resource", "") if index >= 0 else ""
                fields.append(replace(field, preview=resource if resource != "****" else "",
                                      tip=f"{field.tip} · Row in {table}.2da"))
            fields.extend(self.data.gff_fields(doc, path, _AUX_SETTINGS))
            groups.append(FieldGroup("Area audio", tuple(fields)))
        return tuple(groups)

    def _destination_status(self, module: str, tag: str, flag: int) -> str:
        if not flag:
            return "Disabled"
        areas = self._areas.get(module)
        if not areas:
            return "Broken: target module is missing"
        if not tag:
            return "Broken: destination tag is empty"
        if flag not in (1, 2):
            return "Unknown transition type"
        key = "Door List" if flag == 1 else "WaypointList"
        other_key = "WaypointList" if flag == 1 else "Door List"
        alternate = False
        try:
            for ref in areas.get(ResourceType.GIT, {}).values():
                root = self.data.gff(ref).gff.root
                if any(str(entry.acquire("Tag", "")).casefold() == tag.casefold()
                       for entry in root.acquire(key, GFFList())):
                    return "Target found"
                alternate |= any(str(entry.acquire("Tag", "")).casefold() == tag.casefold()
                                 for entry in root.acquire(other_key, GFFList()))
        except (OSError, ValueError, EOFError):
            return "Could not read target area"
        if alternate:
            return "Warning: tag exists, but transition type differs"
        return "Broken: destination tag not found" if areas.get(ResourceType.GIT) else "Could not find target GIT"

    def _travel_fields(self, doc: RuleGff) -> tuple[FieldGroup, ...]:
        self._index_modules()
        current = self._module_for(doc.ref)
        module_choices = (("", "This module"), *((module, f"{label} [{module}]")
                          for module in self._areas for label in (self._module_labels.get(module, module),)))
        groups = []
        for list_key, title in (("Door List", "Door"), ("TriggerList", "Trigger")):
            for i, entry in enumerate(doc.gff.root.acquire(list_key, GFFList())):
                module = str(entry.acquire("LinkedToModule", "")).casefold()
                tag = str(entry.acquire("LinkedTo", ""))
                flag = entry.acquire("LinkedToFlags", 0)
                if not (flag or module or tag):
                    continue
                name = str(entry.acquire("Tag", "")) or str(entry.acquire("TemplateResRef", "")) or f"#{i}"
                status = self._destination_status(module or current, tag, flag)
                fields = self.data.gff_fields(doc, (list_key, i), (
                    ("LinkedToModule", "Destination module", module_choices),
                    ("LinkedTo", "Destination tag", ()),
                    ("LinkedToFlags", "Transition type", _LINK_TYPES),
                    ("TransitionDestin", "Transition text", ()),
                ))
                groups.append(FieldGroup(f"{title}: {name} · {module or current} · {status}", fields))
        return tuple(groups)

    def module_fields(self, doc: RuleGff, studio: str) -> tuple[FieldGroup, ...]:
        return self._music_fields(doc) if studio == "Module music and ambience" else self._travel_fields(doc)

    def sounds(self) -> tuple[RuleRow, ...]:
        """Discover all loose WAV/MP3 paths, then archive and indexed resources."""
        if self._sounds is not None:
            return self._sounds
        self._index_modules()
        rows = []
        seen: set[tuple[str, ResourceType]] = set()
        extensions = {".wav": ResourceType.WAV, ".mp3": ResourceType.MP3}
        for directory, children, files in os.walk(self.root):
            # Backups, mod-manager checkpoints and saves are not active game assets.
            children[:] = [name for name in children if not name.startswith(".") and name.casefold() != "saves"]
            for filename in files:
                path = Path(directory) / filename
                kind = extensions.get(path.suffix.casefold())
                if kind is None:
                    continue
                sound = SoundRef(path.stem, kind, path)
                name = sound.name.casefold()
                self._loose_sounds.setdefault(name, []).append(sound)
                seen.add((name, kind))
                rows.append(RuleRow(sound, filename, str(path.relative_to(self.root).parent)))
        for kind in _AUDIO_TYPES:
            for entry in self.archive_entries(kind):
                ref = self.data.archive_ref(entry)
                sound = SoundRef(ref.name, kind, archive=ref)
                rows.append(RuleRow(sound, ref.filename, Path(ref.origin).name))
                seen.add((ref.name, kind))
            for name in self.install.list_resrefs(kind.type_id):
                if (name.casefold(), kind) not in seen:
                    sound = SoundRef(name, kind)
                    rows.append(RuleRow(sound, f"{name}.{kind.extension}", "Game resources"))
        self._sounds = tuple(sorted(rows, key=lambda row: (row.name.casefold(), row.detail.casefold())))
        return self._sounds

    def sound_bytes(self, sound: SoundRef) -> bytes:
        if sound.path is not None:
            payload = sound.path.read_bytes()
        elif sound.archive:
            payload = self.data.asset_bytes(sound.archive)
        else:
            payload = self.data.get(sound.name, sound.kind)
        if not payload:
            raise ValueError(f"Sound {sound.name} could not be read.")
        # PyKotor identifies the 58-byte RIFF placeholder before the shared
        # waveform helper sees it; otherwise wrapped MP3s look like empty WAVs.
        return get_deobfuscation_result(payload)[0]

    def audio_for_field(self, field: Field) -> bytes | None:
        if not field.preview:
            return None
        key = field.preview.casefold()
        for kind in _AUDIO_TYPES:
            if self.install._override.get(f"{key}:{kind.type_id}"):
                if payload := self.data.get(key, kind):
                    return get_deobfuscation_result(payload)[0]
        folder = "streammusic" if str(field.key[-1]).startswith("Music") else "streamsounds"
        for kind in _AUDIO_TYPES:
            path = self.root / folder / f"{key}.{kind.extension}"
            if path.is_file():
                return self.sound_bytes(SoundRef(key, kind, path))
        for kind in _AUDIO_TYPES:
            if payload := self.data.get(key, kind):
                return get_deobfuscation_result(payload)[0]
        self.sounds()
        sounds = self._loose_sounds.get(key, ())
        for sound in sounds:
            if folder in {part.casefold() for part in sound.path.relative_to(self.root).parts[:-1]}:
                return self.sound_bytes(sound)
        return self.sound_bytes(sounds[0]) if sounds else None

    @staticmethod
    def sound_export(sound: SoundRef, payload: bytes) -> dict[str, bytes]:
        clip = normalize_audio(get_deobfuscation_result(payload)[0])
        if clip is None:
            raise ValueError("This sound has no supported WAV or MP3 payload.")
        return {f"{sound.name}.{clip.extension}": clip.data}
