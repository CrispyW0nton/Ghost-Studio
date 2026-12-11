"""KOTOR save discovery, in-memory edits, and verified slot writes."""

from __future__ import annotations

import math
import os
import re
import shutil
import struct
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any, Callable

from PIL import Image
from pykotor.common.language import Gender, Language, LocalizedString
from pykotor.common.misc import ResRef
from pykotor.resource.formats.erf import bytes_erf, read_erf
from pykotor.resource.formats.gff import GFF, GFFBinaryReader, GFFBinaryWriter, GFFFieldType, GFFList, GFFStruct, bytes_gff, read_gff
from pykotor.resource.formats.tlk import read_tlk
from pykotor.resource.formats.tpc import TPCTextureFormat, read_tpc
from pykotor.resource.formats.twoda import read_2da
from pykotor.resource.type import ResourceType

INFO, PARTY, GLOBALS, ARCHIVE = "savenfo.res", "PARTYTABLE.res", "GLOBALVARS.res", "SAVEGAME.sav"
PLAYER_IFO = "pifo.ifo"
SLOT_NUMBER = re.compile(r"^(\d{6})(?:\s*-|$)")
ABILITIES = dict(zip(("Str", "Dex", "Con", "Int", "Wis", "Cha"),
                     ("Strength", "Dexterity", "Constitution", "Intelligence", "Wisdom", "Charisma")))
SKILLS = ("Computer use", "Demolitions", "Stealth", "Awareness", "Persuade",
          "Repair", "Security", "Treat injury")
POSITION = ("XPosition", "YPosition", "ZPosition")
EQUIPMENT = {
    1: "Head", 2: "Body", 8: "Hands", 16: "Main hand", 32: "Off hand",
    128: "Left arm", 256: "Right arm", 512: "Implant", 1024: "Belt",
    262144: "Alternate main hand", 524288: "Alternate off hand",
}
ResourcePath = tuple[str, ...]
_NUMERIC_TYPES = {getattr(GFFFieldType, name): (bits, signed)
                  for signed, prefix in ((False, "UInt"), (True, "Int"))
                  for bits in (8, 16, 32, 64) for name in (f"{prefix}{bits}",)}
_FLOAT_TYPES = (GFFFieldType.Single, GFFFieldType.Double)
_SETTERS = {kind: f"set_{kind.name.lower()}" for kind in (*_NUMERIC_TYPES, *_FLOAT_TYPES)}
_SETTERS.update({GFFFieldType.String: "set_string", GFFFieldType.LocalizedString: "set_locstring",
                 GFFFieldType.ResRef: "set_resref", GFFFieldType.Binary: "set_binary",
                 GFFFieldType.List: "set_list"})


@dataclass(frozen=True)
class SaveSlot:
    folder: Path
    game: str
    name: str
    area: str
    module: str
    modified: datetime
    thumbnail: bytes = b""


def _png(image: Image.Image, size: tuple[int, int]) -> bytes:
    image.thumbnail(size)
    result = BytesIO()
    image.save(result, "PNG")
    return result.getvalue()


def _slot(folder: Path, game: str, info: GFFStruct | None) -> SaveSlot:
    values = info if info is not None else GFFStruct()
    name = values.get_string("SAVEGAMENAME") or folder.name
    screenshot = b""
    try:
        with Image.open(folder / "Screen.tga") as image:
            screenshot = _png(image.convert("RGB"), (256, 144))
    except (OSError, ValueError):
        pass
    modified = datetime.fromtimestamp((folder / INFO if info else folder).stat().st_mtime)
    stamp = values.get("TIMESTAMP", 0)
    if stamp:
        try:
            modified = datetime.fromtimestamp(stamp / 10_000_000 - 11_644_473_600)
        except (ValueError, OverflowError, OSError):
            pass
    return SaveSlot(folder, game, name, values.get_string("AREANAME"),
                    values.get_string("LASTMODULE"), modified, screenshot)


def _directories(folder: Path) -> list[Path]:
    try:
        return [child for child in folder.iterdir() if child.is_dir()]
    except OSError:
        return []


def _cloud_slot_roots(folder: Path, depth: int) -> list[Path]:
    roots = [folder]
    if depth:
        for child in _directories(folder):
            if not (child / ARCHIVE).is_file() and not (child / INFO).is_file():
                roots.extend(_cloud_slot_roots(child, depth - 1))
    return roots


def discover_slots(game_dirs: dict[str, Path | None],
                   extra: tuple[tuple[str, Path], ...] = ()) -> list[SaveSlot]:
    roots = list(extra)
    local = os.environ.get("LOCALAPPDATA")
    for game, folder in game_dirs.items():
        if folder is not None:
            roots.append((game, folder / "saves"))
            if folder.anchor and local:
                virtual = Path(local) / "VirtualStore" / folder.relative_to(folder.anchor)
                roots.append((game, virtual / "saves"))
            if game == "K2":
                roots.extend((game, p) for p in _cloud_slot_roots(folder / "cloudsaves", 2))
    if local:
        aliases = ("swkotor2", "KOTOR2", "Knights of the Old Republic II",
                   "Star Wars Knights of the Old Republic II")
        for base in (Path(local), *(Path(local) / name for name in ("Aspyr", "LucasArts", "Obsidian"))):
            for alias in aliases:
                roots.extend(("K2", p) for p in _cloud_slot_roots(base / alias, 3))

    slots: dict[Path, SaveSlot] = {}
    for game, root in roots:
        candidates = [root] if (root / INFO).is_file() or (root / ARCHIVE).is_file() else _directories(root)
        for folder in candidates:
            if not ((folder / INFO).is_file() or (folder / ARCHIVE).is_file()):
                continue
            folder = folder.resolve()
            if folder in slots:
                continue
            try:
                info = read_gff((folder / INFO).read_bytes()).root
            except (OSError, ValueError, EOFError):
                info = None
            try:
                slots[folder] = _slot(folder, game, info)
            except OSError:
                continue
    return sorted(slots.values(), key=lambda slot: slot.modified, reverse=True)


def localized(value: Any, talk: Any = None) -> str:
    if not isinstance(value, LocalizedString):
        return str(value) if value is not None else ""
    if talk is not None and value.stringref not in (-1, 0xFFFFFFFF):
        entry = talk.get(value.stringref)
        if entry and entry.text:
            return entry.text
    return value.get(Language.ENGLISH, Gender.MALE, use_fallback=True) or ""


def item_name(item: GFFStruct, talk: Any = None, fallback: str = "") -> str:
    # Names carry a {sort key} that the game does not show.
    return (re.sub(r"\{[^}]*\}", "", localized(item.get("LocalizedName"), talk)) or item.get_string("Tag")
            or str(item.get("TemplateResRef") or "") or fallback or "Unnamed item")


def character_name(character: GFFStruct, talk: Any = None) -> str:
    return (" ".join(filter(None, (localized(character.get(key), talk) for key in ("FirstName", "LastName"))))
            or character.get_string("Tag"))


@dataclass(frozen=True)
class ItemTemplate:
    resref: str
    name: str
    root: GFFStruct


class GameResources:
    """Read-only localization and blueprint lookups for one configured game."""

    def __init__(self, manager: Any, folder: Path | None, game: str) -> None:
        self.manager, self.game = manager, game
        self.talk = None
        if folder is not None:
            try:
                self.talk = read_tlk(folder / "dialog.tlk")
            except (OSError, ValueError, EOFError):
                pass
        self.tables: dict[str, Any] = {}
        self.journal = {}
        raw = self.get("global", ResourceType.JRL)
        if raw:
            for category in read_gff(raw).root.get_list("Categories") or ():
                self.journal[category.get_string("Tag").casefold()] = localized(category.get("Name"), self.talk)

    def get(self, resref: str, restype: ResourceType) -> bytes | None:
        return self.manager.get(resref, restype.type_id, self.game) if self.manager is not None else None

    def cell(self, name: str, row: int, column: str) -> str:
        if row < 0:
            return ""
        if name not in self.tables:
            raw = self.get(name, ResourceType.TwoDA)
            self.tables[name] = read_2da(raw) if raw else None
        table = self.tables[name]
        if table is None or row >= table.get_height():
            return ""
        return table.get_row(row).get_string(column, "") or ""

    def portrait(self, portrait_id: int, fallback: str = "") -> bytes:
        resref = self.cell("portraits", portrait_id, "baseresref")
        for name in dict.fromkeys(filter(None, (resref, fallback))):
            try:
                raw = self.get(name, ResourceType.TGA)
                if raw:
                    with Image.open(BytesIO(raw)) as image:
                        return _png(image.convert("RGBA"), (128, 128))
                raw = self.get(name, ResourceType.TPC)
                if raw:
                    texture = read_tpc(raw)
                    texture.convert(TPCTextureFormat.RGBA)
                    mip = texture.get()
                    return _png(Image.frombytes("RGBA", (mip.width, mip.height), bytes(mip.data)), (128, 128))
            except (ValueError, OSError, EOFError):
                continue
        return b""

    def inventory_templates(self) -> list[ItemTemplate]:
        if self.manager is None:
            return []
        install = self.manager.get_k1() if self.game == "K1" else self.manager.get_k2()
        out = []
        for name in install.list_resrefs(ResourceType.UTI.type_id) if install is not None else ():
            raw = self.get(name, ResourceType.UTI)
            if raw:
                try:
                    root = read_gff(raw).root
                except (OSError, ValueError, EOFError):
                    continue
                out.append(ItemTemplate(name, item_name(root, self.talk, name), root))
        return sorted(out, key=lambda item: (item.name.casefold(), item.resref))

    def equipment_masks(self) -> dict[int, int]:
        self.cell("baseitems", 0, "equipableslots")
        table = self.tables["baseitems"]
        if table is None:
            return {}
        masks = {}
        for index in range(table.get_height()):
            raw = self.cell("baseitems", index, "equipableslots")
            if raw and raw != "****":
                masks[index] = int(raw, 16) if raw.lower().startswith("0x") else int(raw)
        return masks


@dataclass(frozen=True)
class Character:
    identifier: str
    source: ResourcePath
    data: GFFStruct
    companion_id: int | None = None


@dataclass(frozen=True)
class Field:
    source: ResourcePath
    owner: GFFStruct
    key: str
    title: str
    category: str = ""
    limits: tuple[int, int] | None = None

    @property
    def value(self) -> Any:
        return self.owner.value(self.key)

    @property
    def kind(self) -> GFFFieldType:
        return self.owner.what_type(self.key)

    @property
    def editable(self) -> bool:
        return self.kind in (*_NUMERIC_TYPES, *_FLOAT_TYPES,
                             GFFFieldType.LocalizedString, GFFFieldType.String, GFFFieldType.ResRef)

    @property
    def bounds(self) -> tuple[int, int] | None:
        if self.kind not in _NUMERIC_TYPES:
            return None
        bits, signed = _NUMERIC_TYPES[self.kind]
        low, high = ((-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signed else (0, (1 << bits) - 1))
        return (max(low, self.limits[0]), min(high, self.limits[1])) if self.limits else (low, high)

    def parse(self, text: str) -> Any:
        bounds = self.bounds
        if bounds is not None:
            number = int(text)
            if not bounds[0] <= number <= bounds[1]:
                raise ValueError(f"Enter a whole number from {bounds[0]:,} to {bounds[1]:,}.")
            return number
        if self.kind in _FLOAT_TYPES:
            number = float(text)
            if not math.isfinite(number):
                raise ValueError("Enter a finite number.")
            if self.kind is GFFFieldType.Single:
                try:
                    number = struct.unpack("<f", struct.pack("<f", number))[0]
                except OverflowError as exc:
                    raise ValueError("The number exceeds the range of a 32-bit float.") from exc
            return number
        if "\0" in text:
            raise ValueError("Text cannot contain a null character.")
        if self.kind is GFFFieldType.LocalizedString:
            value = deepcopy(self.value)
            for language, gender, _ in list(value) or [(Language.ENGLISH, Gender.MALE, "")]:
                value.set_data(language, gender, text)
            value.stringref = -1
            return value
        if self.kind is GFFFieldType.ResRef:
            if text and not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", text):
                raise ValueError("Enter an ASCII resource name of at most 16 letters, digits, underscores or hyphens.")
            return ResRef(text)
        if self.kind is GFFFieldType.String:
            return text
        raise ValueError("This field is read-only.")


@dataclass(frozen=True)
class GlobalValue:
    name: str
    kind: str
    index: int
    value: bool | int | str


@dataclass
class _Edit:
    resources: frozenset[ResourcePath]
    apply: Callable[[], None]
    undo: Callable[[], None]


def _set(owner: GFFStruct, key: str, kind: GFFFieldType, value: Any) -> None:
    getattr(owner, _SETTERS[kind])(key, value)


_OUT_OF_LINE = {GFFFieldType.UInt64, GFFFieldType.Int64, GFFFieldType.Double,
                GFFFieldType.String, GFFFieldType.ResRef, GFFFieldType.LocalizedString,
                GFFFieldType.Binary, GFFFieldType.Vector3, GFFFieldType.Vector4}


@dataclass(frozen=True)
class _RawField:
    data: bytes


class _SaveGffReader(GFFBinaryReader):
    """Retain the retail field payloads that the generic writer normalizes."""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.source = data
        self.fields: dict[tuple[int, str], tuple[GFFStruct, GFFFieldType, Any, bytes]] = {}
        self.order: dict[int, list[tuple[str, GFFFieldType, _RawField | None]]] = defaultdict(list)

    def _load_field_value_by_id(self, owner, type_id, label, offset) -> None:
        kind = GFFFieldType(type_id)
        super()._load_field_value_by_id(owner, type_id, label, offset)
        if kind in (GFFFieldType.List, GFFFieldType.Struct):
            self.order[id(owner)].append((label, kind, None))
            return
        if kind in _OUT_OF_LINE:
            raw = self.source[self._field_data_offset + offset:self._reader.position()]
        else:
            raw = struct.pack("<I", offset)
        self.fields[id(owner), label] = owner, kind, owner.value(label), raw
        self.order[id(owner)].append((label, kind, _RawField(raw)))


@dataclass
class _OrderedSaveStruct:
    struct_id: int
    fields: list[tuple[str, GFFFieldType, Any]]

    def __len__(self) -> int:
        return len(self.fields)

    def __iter__(self):
        return iter(self.fields)


class _SaveGffWriter(GFFBinaryWriter):
    def __init__(self, gff: GFF, target: bytearray, source: _SaveGffReader) -> None:
        super().__init__(gff, target)
        self.source = source
        self._owner: GFFStruct = gff.root

    def _build_struct(self, owner: GFFStruct) -> None:
        previous, self._owner = self._owner, owner
        try:
            original = self.source.order.get(id(owner), ())
            last = {label: i for i, (label, _, _) in enumerate(original)}
            if len(last) == len(original):
                super()._build_struct(owner)
                return
            # Retail files can repeat a field label. PyKotor exposes the last value.
            current = {label: (label, kind, value) for label, kind, value in owner}
            fields = []
            for i, (label, kind, raw) in enumerate(original):
                if label not in current:
                    continue
                if i == last[label]:
                    fields.append(current.pop(label))
                elif raw is not None:
                    fields.append((label, kind, raw))
                else:
                    raise ValueError(f"Cannot safely rewrite a repeated GFF container: {label}")
            super()._build_struct(_OrderedSaveStruct(owner.struct_id, fields + list(current.values())))
        finally:
            self._owner = previous

    def _build_field(self, label, value, kind) -> None:
        original = self.source.fields.get((id(self._owner), label))
        if isinstance(value, _RawField):
            raw = value.data
        elif original is not None and kind == original[1] and (value is original[2] or value == original[2]):
            raw = original[3]
        else:
            super()._build_field(label, value, kind)
            return
        self._field_count += 1
        self._field_writer.write_uint32(kind.value)
        self._field_writer.write_uint32(self._label_index(label))
        if kind in _OUT_OF_LINE:
            self._field_writer.write_uint32(self._field_data_writer.size())
            self._field_data_writer.end()
            self._field_data_writer.write_bytes(raw)
        else:
            self._field_writer.write_bytes(raw)


def _encode_document(doc: GFF, source: _SaveGffReader) -> bytes:
    raw = bytearray()
    _SaveGffWriter(doc, raw, source).write()
    if bytes_gff(read_gff(raw)) != bytes_gff(doc):
        raise IOError("The edited GFF did not round-trip with its original field order and values.")
    return bytes(raw)


def _archive(data: bytes) -> Any:
    result = read_erf(data)
    count = struct.unpack_from("<I", data, 16)[0]
    if count != len(result):
        raise ValueError("The archive contains duplicate resource keys.")
    return result


def _member_name(member: Any) -> str:
    return f"{member.resref}.{member.restype.extension}"


def _archive_members(archive: Any) -> dict[str, Any]:
    return {_member_name(member).casefold(): member for member in archive}


def _rewrite_archive(data: bytes, changes: dict[str, bytes]) -> bytes:
    archive = _archive(data)
    before = _archive_members(archive)
    expected = [(str(member.resref), member.restype, changes.get(key, member.data))
                for key, member in before.items()]
    for key, payload in changes.items():
        member = before[key]
        archive.set_data(str(member.resref), member.restype, payload)
    result = bytes(bytes_erf(archive))
    if [(str(m.resref), m.restype, m.data) for m in _archive(result)] != expected:
        raise IOError("The rewritten archive did not preserve its resource keys and member bytes.")
    return result


class SaveGame:
    def __init__(self, folder: Path, game: str) -> None:
        folder = folder.resolve()
        self.files = {name: (folder / name).read_bytes() for name in (INFO, PARTY, GLOBALS, ARCHIVE)}
        if (folder / PLAYER_IFO).is_file():
            self.files[PLAYER_IFO] = (folder / PLAYER_IFO).read_bytes()
        self.documents: dict[ResourcePath, GFF] = {}
        self._gff_sources: dict[ResourcePath, _SaveGffReader] = {}
        for name in (INFO, PARTY, GLOBALS):
            self.document((name,))
        self.archives = {(ARCHIVE,): _archive_members(_archive(self.files[ARCHIVE]))}
        self.slot = _slot(folder, game, self.info)
        self.history: list[_Edit] = []
        self.cursor = 0
        self.inventory_key = (ARCHIVE, "inventory.res")
        self.characters: list[Character] = []
        self.ifo_key: ResourcePath | None = None
        self._find_characters()
        if self.exists(self.inventory_key):
            self.document(self.inventory_key)

    @property
    def info(self) -> GFFStruct:
        return self.documents[(INFO,)].root

    @property
    def party(self) -> GFFStruct:
        return self.documents[(PARTY,)].root

    @property
    def globals(self) -> GFFStruct:
        return self.documents[(GLOBALS,)].root

    @property
    def edited(self) -> bool:
        return self.cursor > 0

    def resources(self, path: ResourcePath = (ARCHIVE,)) -> list[tuple[str, ResourcePath]]:
        if path not in self.archives:
            self.archives[path] = _archive_members(_archive(self.raw(path)))
        return [(_member_name(member), (*path, key)) for key, member in self.archives[path].items()]

    def raw(self, path: ResourcePath) -> bytes:
        if len(path) == 1:
            return self.files[path[0]]
        self.resources(path[:-1])
        return self.archives[path[:-1]][path[-1]].data

    def exists(self, path: ResourcePath) -> bool:
        try:
            self.raw(path)
        except KeyError:
            return False
        return True

    def document(self, path: ResourcePath) -> GFF:
        if path not in self.documents:
            source = _SaveGffReader(self.raw(path))
            self.documents[path] = source.load()
            self._gff_sources[path] = source
        return self.documents[path]

    def _player_in(self, path: ResourcePath) -> GFFStruct | None:
        players = list(self.document(path).root.get_list("Mod_PlayerList") or ())
        return (next((p for p in players if p.get("Mod_IsPrimaryPlr")), None)
                or next((p for p in players if p.get("IsPC")), None)
                or (players[0] if players else None))

    def _find_characters(self) -> None:
        module = (ARCHIVE, f"{self.slot.module.casefold()}.sav")
        if self.exists(module):
            paths = self.resources(module)
            self.ifo_key = next((path for _, path in paths if path[-1] == "module.ifo"), None)
            self.ifo_key = self.ifo_key or next((path for _, path in paths if path[-1].endswith(".ifo")), None)
        if self.ifo_key:
            player = self._player_in(self.ifo_key)
            if player is not None:
                self.characters.append(Character("player", self.ifo_key, player))
        if not self.characters:
            for path in ((PLAYER_IFO,), (ARCHIVE, PLAYER_IFO), (ARCHIVE, "pc.utc"),
                         (*module, PLAYER_IFO), (*module, "pc.utc")):
                if (len(path) < 3 or self.exists(module)) and self.exists(path):
                    player = self._player_in(path) if path[-1].endswith(".ifo") else self.document(path).root
                    if player is not None:
                        self.characters.append(Character("player", path, player))
                        break
        for _, path in self.resources():
            match = re.fullmatch(r"availnpc(\d+)\.utc", path[-1])
            if match:
                self.characters.append(Character(path[-1], path, self.document(path).root, int(match[1])))

    def _record(self, resources: tuple[ResourcePath, ...], apply: Callable[[], None],
                undo: Callable[[], None]) -> None:
        apply()
        self.history[self.cursor:] = [_Edit(frozenset(resources), apply, undo)]
        self.cursor += 1

    def undo(self) -> None:
        if self.cursor:
            self.cursor -= 1
            self.history[self.cursor].undo()

    def redo(self) -> None:
        if self.cursor < len(self.history):
            self.history[self.cursor].apply()
            self.cursor += 1

    def _fields(self, values: list[tuple[Field, Any]]) -> None:
        changes = [(field, value, field.value) for field, value in values if field.value != value]
        if not changes:
            return

        def assign(previous: bool) -> None:
            for field, value, old in changes:
                _set(field.owner, field.key, field.kind, old if previous else value)

        self._record(tuple(field.source for field, _, _ in changes),
                     lambda: assign(False), lambda: assign(True))

    def edit(self, field: Field, text: str) -> None:
        value = field.parse(text)
        changes = [(field, value)]
        if self.characters:
            pc = self.characters[0]
            if pc.identifier == "player" and field.owner is pc.data and field.key in ("FirstName", "LastName"):
                mirror = f"Mod_{field.key}"
                if pc.data.exists(mirror):
                    changes.append((Field(pc.source, pc.data, mirror, mirror), value))
                first = localized(value if field.key == "FirstName" else pc.data.get("FirstName"))
                last = localized(value if field.key == "LastName" else pc.data.get("LastName"))
                full_name = " ".join(filter(None, (first, last)))
                for path, root, key in (((INFO,), self.info, "PCNAME"), ((PARTY,), self.party, "PT_PCNAME")):
                    if root.exists(key):
                        changes.append((Field(path, root, key, key), full_name))
        self._fields(changes)

    def character_fields(self, character: Character) -> list[Field]:
        root = character.data
        named = {
            "FirstName": ("First name", "Basics"), "LastName": ("Last name", "Basics"),
            "Gender": ("Gender ID", "Basics"), "Appearance_Type": ("Appearance ID", "Basics"),
            "Appearance_Head": ("Head ID", "Basics"), "PortraitId": ("Portrait ID", "Basics"),
            "HitPoints": ("Hit points", "HP / Force"),
            "CurrentHitPoints": ("Current hit points", "HP / Force"),
            "MaxHitPoints": ("Maximum hit points", "HP / Force"),
            "ForcePoints": ("Force points", "HP / Force"),
            "CurrentForce": ("Current Force points", "HP / Force"),
            "MaxForcePoints": ("Maximum Force points", "HP / Force"),
            "Experience": ("Experience", "XP / level"), "GoodEvil": ("Alignment", "Alignment"),
            "BaseCNPCAlignmen": ("Base companion alignment", "Alignment"),
            "SkillPoints": ("Unspent skill points", "Skills"),
            **{key: (name, "Attributes") for key, name in ABILITIES.items()},
            **{key: (key[0] + " position", "Position") for key in POSITION},
            **{f"{axis}Orientation": (axis + " orientation", "Position") for axis in "XYZ"},
        }
        out = []
        for key, (title, category) in named.items():
            if root.exists(key):
                bounds = (0, 100) if category == "Alignment" else (1, 255) if key in ABILITIES else None
                out.append(Field(character.source, root, key, title, category, bounds))
        for index, entry in enumerate(root.get_list("ClassList") or (), 1):
            for key, title in (("Class", "Class ID"), ("ClassLevel", "Class level")):
                if entry.exists(key):
                    limits = (1, 20 if self.slot.game == "K1" else 50) if key == "ClassLevel" else (0, 255)
                    out.append(Field(character.source, entry, key, f"{title} {index}", "XP / level", limits))
            for key, _, powers in entry:
                if key.startswith("KnownList") and isinstance(powers, GFFList):
                    for power_index, power in enumerate(powers, 1):
                        if power.exists("Spell"):
                            out.append(Field(character.source, power, "Spell",
                                             f"Class {index} power {key[9:]}.{power_index}", "Powers"))
        for index, skill in enumerate(root.get_list("SkillList") or ()):
            if skill.exists("Rank"):
                name = SKILLS[index] if index < len(SKILLS) else f"Skill {index}"
                out.append(Field(character.source, skill, "Rank", name, "Skills"))
        for index, feat in enumerate(root.get_list("FeatList") or (), 1):
            if feat.exists("Feat"):
                out.append(Field(character.source, feat, "Feat", f"Feat {index}", "Feats"))
        for key, _, _ in root:
            if key not in named:
                out.append(Field(character.source, root, key, key, "Raw"))
        return out

    def global_values(self) -> list[GlobalValue]:
        root = self.globals
        out = []
        for kind in ("Boolean", "Number", "String"):
            values = root.get(f"Val{kind}", ())
            for index, entry in enumerate(root.get_list(f"Cat{kind}") or ()):
                byte_index = index // 8 if kind == "Boolean" else index
                if byte_index >= len(values):
                    break
                value = values[byte_index]
                if kind == "Boolean":
                    value = bool(value & (1 << (index % 8)))
                elif kind == "String":
                    value = value.get_string("String")
                out.append(GlobalValue(entry.get_string("Name"), kind, index, value))
        return out

    def edit_global(self, variable: GlobalValue, text: str) -> None:
        root = self.globals
        key = f"Val{variable.kind}"
        index = variable.index
        if variable.kind == "String":
            self.edit(Field((GLOBALS,), root.value(key)[index], "String", variable.name), text)
            return
        values = bytearray(root.value(key))
        if variable.kind == "Number":
            number = int(text)
            if not 0 <= number <= 255:
                raise ValueError("Enter a whole number from 0 to 255.")
            values[index] = number
        else:
            byte_index, bit = divmod(index, 8)
            mask = 1 << bit
            if text == "True":
                values[byte_index] |= mask
            elif text == "False":
                values[byte_index] &= ~mask
            else:
                raise ValueError("Select true or false.")
        self._fields([(Field((GLOBALS,), root, key, variable.name), bytes(values))])

    def inventory(self) -> GFFList | None:
        if self.inventory_key in self.documents:
            return self.documents[self.inventory_key].root.get_list("ItemList")
        return None

    def equipment(self, character: Character) -> GFFList | None:
        return character.data.get_list("Equip_ItemList")

    def _replace_lists(self, changes: list[tuple[ResourcePath, GFFList, list[GFFStruct]]]) -> None:
        previous = [list(items) for _, items, _ in changes]

        def assign(values: list[list[GFFStruct]]) -> None:
            for (_, items, _), entries in zip(changes, values):
                for index in range(len(items) - 1, -1, -1):
                    del items[index]
                items.extend(entries)

        self._record(tuple(path for path, _, _ in changes),
                     lambda: assign([entries for _, _, entries in changes]), lambda: assign(previous))

    def remove_item(self, index: int) -> None:
        items = self.inventory()
        if items is None:
            raise ValueError("This save has no inventory list.")
        new = list(items)
        del new[index]
        self._replace_lists([(self.inventory_key, items, new)])

    def add_item(self, template: ItemTemplate) -> None:
        items = self.inventory()
        if items is None:
            raise ValueError("This save has no inventory list.")
        item = deepcopy(template.root)
        item.struct_id = 0
        if not item.get_string("Tag"):
            item.set_string("Tag", template.resref)
        if not item.get("StackSize"):
            item.set_uint16("StackSize", 1)
        item.set_uint8("Identified", 1)
        item.set_uint8("NewItem", 1)
        item.set_uint8("DELETING", 0)
        self._replace_lists([(self.inventory_key, items, [*items, item])])

    def equip(self, character: Character, slot: int, index: int | None,
              masks: dict[int, int]) -> None:
        items, equipment = self.inventory(), self.equipment(character)
        if items is None or equipment is None:
            raise ValueError("This save is missing an inventory or equipment list.")
        if slot not in EQUIPMENT:
            raise ValueError("This equipment slot is unrecognized.")
        available = list(items)
        old = next((item for item in equipment if item.struct_id == slot), None)
        next_equipment = list(equipment)
        if index is not None:
            source = available[index]
            mask = masks.get(source.get("BaseItem", -1), 0)
            allowed = {262144: 16, 524288: 32}.get(slot, slot)
            if source.get("NonEquippable") or not mask & allowed:
                raise ValueError("This item cannot be equipped in the selected slot.")
            item = deepcopy(source)
            item.struct_id = slot
            stack = source.get("StackSize", 1)
            if stack > 1:
                item.set_uint16("StackSize", 1)
                remainder = deepcopy(source)
                remainder.set_uint16("StackSize", stack - 1)
                available[index] = remainder
            else:
                del available[index]
            if old is None:
                next_equipment.append(item)
            else:
                next_equipment[next_equipment.index(old)] = item
        elif old is not None:
            next_equipment.remove(old)
        if old is not None:
            returned = deepcopy(old)
            returned.struct_id = 0
            if returned.exists("ObjectId"):
                returned.remove("ObjectId")
            available.append(returned)
        if index is not None or old is not None:
            self._replace_lists([(self.inventory_key, items, available),
                                 (character.source, equipment, next_equipment)])

    def party_membership(self, companion: int, join: bool) -> None:
        members = self.party.get_list("PT_MEMBERS")
        availability = self.party.get_list("PT_AVAIL_NPCS")
        if members is None or availability is None or not self.party.exists("PT_NUM_MEMBERS"):
            raise ValueError("This save is missing its party roster.")
        current = list(members)
        existing = next((row for row in current if row.get("PT_MEMBER_ID") == companion), None)
        if join == (existing is not None):
            return
        if join:
            if (not 0 <= companion < len(availability) or not availability[companion].get("PT_NPC_AVAIL")
                    or not availability[companion].get("PT_NPC_SELECT")
                    or not any(char.companion_id == companion for char in self.characters)):
                raise ValueError("This companion is unavailable or cannot be selected.")
            if sum(row.get("PT_MEMBER_ID", -1) >= 0 for row in current) >= 2:
                raise ValueError("Remove a companion before adding another.")
            row = GFFStruct(0)
            row.set_int32("PT_MEMBER_ID", companion)
            row.set_uint8("PT_IS_LEADER", 0)
            updated = [*current, row]
        else:
            if existing.get("PT_IS_LEADER") or self.party.get("PT_CONTROLLED_NP") == companion:
                raise ValueError("The currently controlled companion cannot be removed.")
            updated = [row for row in current if row is not existing]

        count = self.party.value("PT_NUM_MEMBERS")

        def assign(rows: list[GFFStruct], total: int) -> None:
            for index in range(len(members) - 1, -1, -1):
                del members[index]
            members.extend(rows)
            self.party.set_uint8("PT_NUM_MEMBERS", total)

        self._record(((PARTY,),), lambda: assign(updated, len(updated)), lambda: assign(current, count))

    def _changes(self, extra: dict[ResourcePath, bytes] | None = None) -> dict[str, bytes]:
        dirty = {path for edit in self.history[:self.cursor] for path in edit.resources}
        replacements = {path: _encode_document(self.documents[path], self._gff_sources[path]) for path in dirty}
        replacements.update(extra or {})
        nested = {path[:-1] for path in replacements if len(path) == 3}
        for path in nested:
            members = {p[-1]: data for p, data in replacements.items() if p[:-1] == path}
            replacements[path] = _rewrite_archive(self.raw(path), members)
        members = {path[-1]: data for path, data in replacements.items() if len(path) == 2}
        if members:
            replacements[(ARCHIVE,)] = _rewrite_archive(self.files[ARCHIVE], members)
        return {path[0]: data for path, data in replacements.items() if len(path) == 1}

    def _require_current(self, folder: Path) -> None:
        for name, previous in self.files.items():
            if (folder / name).read_bytes() != previous:
                raise ValueError("The save changed on disk. Reload it before writing.")

    def _backup(self, backup_root: Path) -> Path:
        source = self.slot.folder
        backup_root = backup_root.resolve()
        if backup_root.is_relative_to(source):
            raise ValueError("The backup folder must be outside the original slot.")
        self._require_current(source)
        backup_root.mkdir(parents=True, exist_ok=True)
        name = f"{source.name}-{datetime.now():%Y%m%d-%H%M%S-%f}"
        backup = backup_root / name
        with TemporaryDirectory(prefix=".backup-", dir=backup_root) as temp:
            staged = Path(temp) / name
            shutil.copytree(source, staged)
            self._require_current(staged)
            staged.rename(backup)
        return backup

    def write_copy(self, name: str, backup_root: Path) -> Path:
        name = name.strip()
        if not name or len(name) > 80 or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name):
            raise ValueError("Enter a save name of 1–80 characters without Windows filename punctuation.")
        if name.endswith("."):
            raise ValueError("The save name cannot end with a period.")
        parent = self.slot.folder.parent
        numbers = {int(match[1]) for path in parent.iterdir() if (match := SLOT_NUMBER.match(path.name))}
        number = next((value for value in range(2, 1_000_000) if value not in numbers), None)
        if number is None:
            raise ValueError("There are no free numbered slots in this folder.")
        info_source = _SaveGffReader(_encode_document(self.documents[(INFO,)], self._gff_sources[(INFO,)]))
        info = info_source.load()
        info.root.set_string("SAVEGAMENAME", name)
        if info.root.exists("SAVENUMBER"):
            info.root.set_uint32("SAVENUMBER", number)
        if info.root.exists("TIMESTAMP"):
            info.root.set_uint64("TIMESTAMP", int((datetime.now().timestamp() + 11_644_473_600) * 10_000_000))
        changes = self._changes({(INFO,): _encode_document(info, info_source)})
        backup = self._backup(backup_root)
        target = parent / f"{number:06d} - {name}"
        with TemporaryDirectory(prefix=".save-copy-", dir=parent) as temp:
            staged = Path(temp) / "slot"
            shutil.copytree(backup, staged)
            _replace_files(staged, changes)
            if any((match := SLOT_NUMBER.match(path.name)) and int(match[1]) == number for path in parent.iterdir()):
                raise FileExistsError("Another save claimed this slot number. Choose Save copy again.")
            staged.rename(target)
        return target

    def commit(self, backup_root: Path) -> Path:
        changes = self._changes()
        if not changes:
            raise ValueError("There are no draft edits to commit.")
        backup = self._backup(backup_root)
        try:
            self._require_current(self.slot.folder)
            _replace_files(self.slot.folder, changes, original=self.files)
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc}\nBackup: {backup}") from exc
        return backup


def _replace_files(folder: Path, changes: dict[str, bytes], *, original: dict[str, bytes] | None = None) -> None:
    with TemporaryDirectory(prefix=".save-write-", dir=folder) as temp:
        stage = Path(temp)
        done = []
        for name, raw in changes.items():
            with (stage / name).open("wb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            if original is not None:
                (stage / f"{name}.old").write_bytes(original[name])
        try:
            for name in changes:
                if original is not None and (folder / name).read_bytes() != original[name]:
                    raise ValueError(f"{name} changed on disk while the write was being prepared.")
                (stage / name).replace(folder / name)
                done.append(name)
            for name, raw in changes.items():
                if (folder / name).read_bytes() != raw:
                    raise IOError(f"Could not verify the written bytes of {name}.")
        except (OSError, ValueError):
            if original is not None:
                for name in reversed(done):
                    if (folder / name).read_bytes() == changes[name]:
                        (stage / f"{name}.old").replace(folder / name)
            raise


def append_bookmark(path: Path, game: str, module: str, name: str,
                    position: tuple[float, float, float]) -> None:
    import json

    bookmarks = load_bookmarks(path)
    bookmarks.append({"game": game, "module": module, "name": name, "position": position})
    with TemporaryDirectory(prefix=".bookmarks-", dir=path.parent) as temp:
        staged = Path(temp) / path.name
        staged.write_text(json.dumps(bookmarks, indent=2) + "\n", encoding="utf-8")
        staged.replace(path)


def load_bookmarks(path: Path) -> list[dict[str, Any]]:
    import json

    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
