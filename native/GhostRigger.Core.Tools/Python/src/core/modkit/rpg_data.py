"""Documents and retail lookups for the Rules workspace."""

from __future__ import annotations

import configparser
from copy import deepcopy
from dataclasses import dataclass
import io
import math
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Callable, Generic, Iterable, TypeVar

from pykotor.common.language import Gender, Language, LocalizedString
from pykotor.common.misc import ResRef
from pykotor.extract.file import FileResource
from pykotor.resource.formats.gff import GFF, GFFFieldType, GFFList, GFFStruct, bytes_gff, read_gff
from pykotor.resource.formats.ncs import read_ncs
from pykotor.resource.type import ResourceType

from src.core.modules.map_studio_pie_nwscript_vm import _function_table
from src.core.scripting.data_authoring import TalkTableDocument, TwoDADocument, TwoDASnapshot
from .quest_graph import _resources


TABLE_STUDIOS = {
    "Force powers": ("spells",),
    "Feats": ("feat",),
    "Classes and progression": ("classes",),
    "Appearance": ("appearance", "heads", "portraits"),
    "Galaxy map": ("planetary",),
    "Difficulty and XP": ("difficultyopt", "diffsettings", "exptable", "xptable"),
}
BLUEPRINT_STUDIOS = {"Items": ResourceType.UTI, "Creatures": ResourceType.UTC, "Shops": ResourceType.UTM}

_FRIENDLY_COLUMNS = {
    "spells": "label name spelldesc iconresref forcepoints goodevil usertype prerequisites masterspell "
              "guardian consular sentinel impactscript range conjtime casttime",
    "feat": "label name description icon mincharlevel minattackbonus minstr mindex minint minwis "
            "prereqfeat1 prereqfeat2 successor usesperday",
    "classes": "label name description icon hitdie forcedie skillpointbase attackbonustable savingthrowtable "
               "featstable skillstable featgain spellgaintable spellknowntable playerclass spellcaster "
               "str dex con int wis cha primaryabil",
    "appearance": "label string_ref race racetex modeltype normalhead backuphead modela texa modelb texb "
                  "walkdist rundist",
    "planetary": "label name description icon model guitag lockedoutreason module modulename moduleid "
                 "destination destmodule",
}
_FIELD_LABELS = {
    "name": "Name", "string_ref": "Name", "spelldesc": "Description", "desc": "Description",
    "forcepoints": "Force point cost", "goodevil": "Alignment", "iconresref": "Icon",
    "impactscript": "Impact script", "usertype": "User type", "mincharlevel": "Minimum level",
    "minattackbonus": "Minimum attack bonus", "minstr": "Minimum strength", "mindex": "Minimum dexterity",
    "minint": "Minimum intelligence", "minwis": "Minimum wisdom", "prereqfeat1": "Prerequisite feat 1",
    "prereqfeat2": "Prerequisite feat 2", "usesperday": "Uses per day", "hitdie": "Hit die",
    "forcedie": "Force die", "skillpointbase": "Base skill points", "attackbonustable": "Attack table",
    "savingthrowtable": "Saving throw table", "featstable": "Feat column", "skillstable": "Skill column",
    "featgain": "Feat gain column", "spellgaintable": "Force power gain table",
    "spellknowntable": "Known power table", "playerclass": "Player class", "spellcaster": "Force user",
    "primaryabil": "Primary ability", "str": "Strength", "dex": "Dexterity", "con": "Constitution",
    "int": "Intelligence", "wis": "Wisdom", "cha": "Charisma", "racetex": "Default texture",
    "normalhead": "Head", "backuphead": "Backup head", "modeltype": "Model type", "modela": "Body model A",
    "modelb": "Body model B", "texa": "Body texture A", "texb": "Body texture B",
    "walkdist": "Walk distance", "rundist": "Run distance", "headtexe": "Dark side texture",
    "baseresref": "Portrait texture", "appearancenumber": "Appearance", "guitag": "Map control tag",
    "lockedoutreason": "Lockout reason", "xp": "Experience points", "conjtime": "Conjure time (ms)",
    "casttime": "Cast time (ms)", "masterspell": "Parent power", "level": "Level",
}
_INTEGER_COLUMNS = {
    "forcepoints", "mincharlevel", "minattackbonus", "minstr", "mindex", "minint", "minwis",
    "usesperday", "hitdie", "forcedie", "skillpointbase", "str", "dex", "con", "int", "wis", "cha",
    "level", "xp", "conjtime", "casttime", "playerclass", "spellcaster",
}
_TABLE_REFERENCES = {
    "prereqfeat1": "feat", "prereqfeat2": "feat", "masterspell": "spells", "normalhead": "heads",
    "backuphead": "heads", "appearancenumber": "appearance",
}
_GFF_SETTERS = {
    GFFFieldType.ResRef: "set_resref", GFFFieldType.String: "set_string",
    GFFFieldType.LocalizedString: "set_locstring", GFFFieldType.Single: "set_single",
    GFFFieldType.Double: "set_double",
}
_BOOLEANS = (("0", "No"), ("1", "Yes"))
_TRAVEL_TYPES = (("0", "Disabled"), ("1", "Door"), ("2", "Waypoint"))
_LOC_COLUMNS = {"name", "string_ref", "description", "desc", "spelldesc", "lockedoutreason", "lower", "plural"}
_RESOURCE_COLUMNS = {"icon", "iconresref", "impactscript", "model", "module", "modulename", "destmodule"}
_RESREF = re.compile(r"[a-zA-Z0-9_!#$%&'()+,;=@\[\]{}~.-]{1,16}")

GffPath = tuple[str | int, ...]
Choices = tuple[tuple[str, str], ...]
Snapshot = TypeVar("Snapshot")


def integer(value: object, default: int = -1) -> int:
    try:
        return int(str(value), 10)
    except ValueError:
        return default


def resref(value: str) -> ResRef:
    value = value.strip()
    if value and (not _RESREF.fullmatch(value) or value in {".", ".."}):
        raise ValueError("Use a resource name of up to 16 ASCII characters without spaces or path separators.")
    return ResRef(value)


def field_label(name: str) -> str:
    lower = name.lower()
    if lower in _FIELD_LABELS:
        return _FIELD_LABELS[lower]
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).replace("_", " ").capitalize()


@dataclass(frozen=True, slots=True)
class Field:
    key: str | GffPath
    label: str
    value: str
    tip: str
    choices: Choices = ()
    localized: bool = False
    preview: str = ""


@dataclass(frozen=True, slots=True)
class RuleRow:
    key: object
    name: str
    detail: str
    icon: str = ""


@dataclass(frozen=True, slots=True)
class FieldGroup:
    title: str
    fields: tuple[Field, ...] = ()
    entries: tuple[FieldGroup, ...] = ()


class History(Generic[Snapshot]):
    def __init__(self) -> None:
        self.undo_stack: list[Snapshot] = []
        self.redo_stack: list[Snapshot] = []

    def record(self, before: Snapshot) -> None:
        self.undo_stack.append(before)
        del self.undo_stack[:-24]
        self.redo_stack.clear()

    def move(self, current: Snapshot, redo: bool) -> Snapshot | None:
        source, target = self.undo_stack, self.redo_stack
        if redo:
            source, target = target, source
        if not source:
            return None
        target.append(current)
        return source.pop()


class RuleTable:
    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self.table = TwoDADocument.load(data)
        self.original = self.table.snapshot()
        self.history: History[TwoDASnapshot] = History()
        self.headers = {header.casefold(): header for header in self.table.headers}

    @property
    def filename(self) -> str:
        return f"{self.name}.2da"

    def edits(self, edits: Iterable[tuple[int, str, str]]) -> None:
        changes = []
        for row, column, text in edits:
            value = self.checked_value(column, text)
            if value != self.table.cell(row, column):
                changes.append((row, column, value))
        if changes:
            self.history.record(self.table.apply_cell_edits(changes))

    def checked_value(self, column: str, text: str) -> str:
        value = text.strip()
        if value == "****":
            return ""
        if any(c in value for c in "\0\t\n\r"):
            raise ValueError("A table cell must fit on one line.")
        lower = column.casefold()
        if value and lower in {"playerclass", "spellcaster"} and value not in {"0", "1"}:
            raise ValueError(f"{field_label(column)} must be 0 or 1.")
        numeric_xp = self.name == "xptable" and lower.removeprefix("c").isdigit()
        if value and (lower in _INTEGER_COLUMNS or numeric_xp) and not value.isdecimal():
            raise ValueError(f"{field_label(column)} needs a non-negative integer.")
        if value and lower in _TABLE_REFERENCES and integer(value, -2) < -1:
            raise ValueError(f"{field_label(column)} needs a row index, -1, or a blank cell.")
        if value and lower in _RESOURCE_COLUMNS:
            return str(resref(value))
        return value

    def append(self, copy_index: int | None = None) -> int:
        before = self.table.snapshot()
        index = self.table.add_row() if copy_index is None else self.table.copy_row(copy_index)
        self.history.record(before)
        return index

    def undo(self, redo: bool = False) -> None:
        target = self.history.move(self.table.snapshot(), redo)
        if target is not None:
            self.table.restore(target)

    def encode(self) -> bytes:
        return self.table.to_bytes(append_only_base=self.original)


@dataclass(frozen=True, slots=True)
class AssetRef:
    name: str
    restype: ResourceType
    origin: str = ""

    @property
    def filename(self) -> str:
        return f"{self.name}.{self.restype.extension}"


class RuleGff:
    def __init__(self, ref: AssetRef, data: bytes) -> None:
        self.ref = ref
        self.gff: GFF = read_gff(data)
        self.history: History[GFFStruct] = History()

    @property
    def filename(self) -> str:
        return self.ref.filename

    def node(self, path: GffPath = ()) -> GFFStruct | GFFList:
        node = self.gff.root
        for part in path:
            node = node[part]
        return node

    def change(self, operation: Callable[[], None]) -> None:
        before = deepcopy(self.gff.root)
        try:
            operation()
        except Exception:
            self.gff.root = before
            raise
        self.history.record(before)

    def edit(self, fields: Iterable[tuple[GffPath, str]], localize: Callable[[LocalizedString], str],
             language: Language) -> None:
        pending = []
        for path, text in fields:
            parent = self.node(path[:-1])
            key = path[-1]
            if not isinstance(parent, GFFStruct) or not isinstance(key, str):
                raise ValueError("The field needs a GFF structure.")
            if parent.exists(key):
                kind = parent.what_type(key)
                old = parent[key]
            elif key == "Infinite":
                kind, old = GFFFieldType.UInt8, 0
            else:
                raise ValueError(f"{key} is absent from this resource.")
            if kind.return_type() is int:
                signed = kind.name.startswith("Int")
                bits = int(kind.name.removeprefix("U").removeprefix("Int"))
                low, high = (-(2 ** (bits - 1)), 2 ** (bits - 1) - 1) if signed else (0, 2**bits - 1)
                try:
                    value = int(text.strip(), 10)
                except ValueError as exc:
                    raise ValueError(f"{key} needs an integer.") from exc
                if not low <= value <= high or (key in {"MarkUp", "MarkDown"} and value < 0):
                    raise ValueError(f"{key} is outside its valid range.")
                setter = f"set_{kind.name.lower()}"
            else:
                setter = _GFF_SETTERS[kind]
                if kind == GFFFieldType.LocalizedString:
                    if text == localize(old):
                        continue
                    value = deepcopy(old)
                    value.stringref = -1
                    value.set_data(language, Gender.MALE, text)
                elif kind == GFFFieldType.ResRef:
                    value = resref(text)
                elif kind.return_type() is float:
                    value = float(text)
                    if not math.isfinite(value) or (kind == GFFFieldType.Single and abs(value) > 3.4028235e38):
                        raise ValueError(f"{key} needs a finite number within its storage range.")
                else:
                    value = text
            if value != old:
                pending.append((getattr(parent, setter), key, value))
        if pending:
            def apply() -> None:
                for setter, key, value in pending:
                    setter(key, value)
            self.change(apply)

    def add_shop_item(self, name: str) -> int:
        if self.ref.restype != ResourceType.UTM:
            raise ValueError("Select a shop before adding inventory.")
        item_ref = resref(name)
        if not str(item_ref):
            raise ValueError("Choose an item blueprint.")
        root = self.gff.root
        index = len(root.acquire("ItemList", GFFList()))
        if index > 65535:
            raise ValueError("The shop inventory is full.")

        def append() -> None:
            if not root.exists("ItemList"):
                root.set_list("ItemList", GFFList())
            items = root["ItemList"]
            occupied = {(entry.acquire("Repos_PosX", -1), entry.acquire("Repos_PosY", 0)) for entry in items}
            position = next(i for i in range(65536) if (i, 0) not in occupied)
            entry = items.add(index)
            entry.set_resref("InventoryRes", item_ref)
            entry.set_uint16("Repos_PosX", position)
            entry.set_uint16("Repos_PosY", 0)
            entry.set_uint8("Infinite", 0)

        self.change(append)
        return index

    def undo(self, redo: bool = False) -> None:
        target = self.history.move(deepcopy(self.gff.root), redo)
        if target is not None:
            self.gff.root = target

    def encode(self) -> bytes:
        return bytes(bytes_gff(self.gff))


def _asset_name(root: GFFStruct, kind: ResourceType, localize: Callable[[LocalizedString], str]) -> str:
    keys = {ResourceType.UTC: ("FirstName", "LastName"), ResourceType.UTM: ("LocName",),
            ResourceType.UTI: ("LocalizedName",), ResourceType.ARE: ("Name",)}[kind]
    return " ".join(value for key in keys if root.exists(key) and (value := localize(root[key])))


@dataclass(frozen=True)
class PlanetScriptHit:
    planet: int | None
    operation: str
    script: str
    module: str
    archive: str


def planet_script_hits(manager, game: str) -> tuple[PlanetScriptHit, ...]:
    """Find authored unlock calls in module archives, including compiled subroutines."""
    names = {"SetPlanetAvailable", "SetPlanetSelectable"}
    routines = {i: function.name for i, function in enumerate(_function_table(game)) if function.name in names}
    markers = [b"\x05\x00" + i.to_bytes(2, "big") for i in routines]
    hits = set()
    for resource, payload in _resources(manager, game, None, module_scripts_only=True):
        if not payload or not any(marker in payload for marker in markers):
            continue
        archive = Path(resource.location).name
        try:
            instructions = read_ncs(payload).instructions
        except (OSError, ValueError, IndexError, KeyError):
            hits.add(PlanetScriptHit(None, "Unreadable planet call", resource.file, resource.module, archive))
            continue
        destinations = {id(op.jump) for op in instructions if op.jump is not None}
        for i, op in enumerate(instructions):
            if op.ins_type.name != "ACTION" or op.args[0] not in routines:
                continue
            operation = routines[op.args[0]]
            args = instructions[max(0, i - 2):i]
            if (len(args) == 2 and all(arg.ins_type.name == "CONSTI" for arg in args)
                    and id(args[1]) not in destinations and id(op) not in destinations):
                enabled, planet = (arg.args[0] for arg in args)
                if enabled:
                    hits.add(PlanetScriptHit(planet, operation, resource.file, resource.module, archive))
            else:
                hits.add(PlanetScriptHit(None, operation, resource.file, resource.module, archive))
    return tuple(sorted(hits, key=lambda hit: (hit.module, hit.script, hit.archive, hit.operation,
                                               hit.planet if hit.planet is not None else -1)))


class RulesData:
    """One target game's indexed resources and independent undo histories."""

    def __init__(self, manager, game: str) -> None:
        self.manager, self.game = manager, game
        self.install = manager.get_k1() if game == "K1" else manager.get_k2()
        if self.install is None:
            raise ValueError(f"Configure a {game} installation to edit its resources.")
        self.game_dir = Path(self.install.game_dir)
        talk_path = self.game_dir / "dialog.tlk"
        self.talk = TalkTableDocument.load(talk_path) if talk_path.is_file() else None
        self.first_new_strref = len(self.talk.entries) if self.talk else 0
        self.language = Language(self.talk.language_id) if self.talk else Language.ENGLISH
        self._tables: dict[str, RuleTable | None] = {}
        self._docs: dict[AssetRef, RuleGff] = {}
        self._archive_entries: dict[AssetRef, FileResource] = {}
        self._blueprints: dict[ResourceType, tuple[RuleRow, ...]] = {}
        self._items: dict[AssetRef, tuple[str, int]] = {}
        self._choice_cache: dict[str, Choices] = {}
        self._planet_scripts: tuple[PlanetScriptHit, ...] | None = None

    def planet_scripts(self, planet: int | None) -> tuple[PlanetScriptHit, ...]:
        if self._planet_scripts is None:
            self._planet_scripts = planet_script_hits(self.manager, self.game)
        return tuple(hit for hit in self._planet_scripts if hit.planet == planet)

    def get(self, name: str, kind: ResourceType) -> bytes | None:
        getter = getattr(self.manager, "get_strict", self.manager.get)
        return getter(name, kind.type_id, self.game)

    def table(self, name: str) -> RuleTable | None:
        key = name.lower()
        if key not in self._tables:
            data = self.get(key, ResourceType.TwoDA)
            self._tables[key] = RuleTable(key, data) if data else None
        return self._tables[key]

    def tlk_text(self, index: int) -> str:
        if self.talk:
            try:
                return self.talk.entry(index).text.strip()
            except IndexError:
                pass
        return ""

    def localized(self, value: LocalizedString) -> str:
        return (self.tlk_text(value.stringref) or value.get(self.language, Gender.MALE)
                or value.get(self.language, Gender.FEMALE) or value.get(Language.ENGLISH, Gender.MALE)
                or next((text for _, _, text in value if text), ""))

    def table_row(self, name: str, index: int) -> dict[str, str]:
        table = self.table(name)
        if table and 0 <= index < table.table.row_count:
            return {key.casefold(): value for key, value in table.table.row(index).items()}
        return {}

    def row_name(self, row: dict[str, str], fallback: str) -> str:
        for key in ("name", "string_ref", "strref", "description", "desc"):
            value = row.get(key, "")
            if (text := self.tlk_text(integer(value))):
                return text
            if value and value != "****" and integer(value, -2) == -2:
                return value
        return next((row[k] for k in ("label", "head", "baseresref", "resource") if row.get(k)), fallback)

    def table_name(self, name: str, index: int) -> str:
        return self.row_name(self.table_row(name, index), f"Row {index}")

    def choices(self, name: str) -> Choices:
        if name not in self._choice_cache:
            table = self.table(name)
            count = table.table.row_count if table else 0
            self._choice_cache[name] = tuple((str(i), f"{self.table_name(name, i)}  [{i}]") for i in range(count))
        return self._choice_cache[name]

    def table_rows(self, doc: RuleTable) -> tuple[RuleRow, ...]:
        self._choice_cache.pop(doc.name, None)
        rows = []
        for i in range(doc.table.row_count):
            row = self.table_row(doc.name, i)
            icon = next((row[k] for k in ("icon", "iconresref", "baseresref", "racetex") if row.get(k)), "")
            title = self.row_name(row, f"Level {row['level']}" if row.get("level") else f"Row {i}")
            rows.append(RuleRow(i, title, row.get("label") or str(i), icon))
        return tuple(rows)

    def table_fields(self, doc: RuleTable, index: int, focus_column: str = "") -> tuple[Field, ...]:
        row = doc.table.row(index)
        preferred = _FRIENDLY_COLUMNS.get(doc.name, "").split()
        if focus_column:
            preferred = ["label", "name", "level", focus_column.casefold()]
        headers = [doc.headers[key] for key in preferred if key in doc.headers]
        if not headers:
            headers = list(doc.table.headers)
        result = []
        for key in headers:
            lower = key.casefold()
            value = row[key]
            local = lower in _LOC_COLUMNS and (not value or integer(value, -2) != -2)
            shown = self.tlk_text(integer(value)) if local else ""
            options = self.choices(_TABLE_REFERENCES[lower]) if lower in _TABLE_REFERENCES else ()
            if lower in {"playerclass", "spellcaster"}:
                options = _BOOLEANS
            tip = f"{doc.filename} · {key}"
            if local:
                tip += f" · TLK reference {value or 'unset'}. Editing appends a new string."
            result.append(Field(key, field_label(key), shown if local else value, tip, options, local))
        return tuple(result)

    def edit_table_fields(self, doc: RuleTable, index: int, fields: Iterable[tuple[Field, str]]) -> None:
        edited = [(field, value) for field, value in fields if value != field.value]
        for field, value in edited:
            if field.localized:
                if self.talk is None:
                    raise ValueError("The target game's dialog.tlk is required to add localized text.")
                value.encode(self.language.get_encoding())
                if "\0" in value:
                    raise ValueError("Localized text cannot contain a null character.")
            else:
                doc.checked_value(str(field.key), value)
        changes = []
        for field, value in edited:
            if field.localized:
                value = str(self.talk.add_entry(value)) if value else ""
            changes.append((index, str(field.key), value))
        doc.edits(changes)

    def progression(self, index: int) -> tuple[tuple[str, str, str], ...]:
        row = self.table_row("classes", index)
        references = (
            ("Feats", "featstable", "feat"), ("Skills", "skillstable", "skills"),
            ("Feats per level", "featgain", "featgain"),
            ("Saving throws", "savingthrowtable", ""), ("Attack bonus", "attackbonustable", ""),
            ("Powers per level", "spellgaintable", ""), ("Known powers", "spellknowntable", ""),
        )
        result = []
        for title, column, shared in references:
            value = row.get(column, "")
            if not value or value == "****":
                continue
            target = self.table(shared) if shared else None
            name, focus = (shared, value) if target and value.casefold() in target.headers else (value.lower(), "")
            if self.table(name):
                result.append((title, name, focus))
        return tuple(result)

    def archive_ref(self, resource: FileResource) -> AssetRef:
        ref = AssetRef(str(resource.resref()).lower(), resource.restype(), str(resource.filepath()))
        self._archive_entries[ref] = resource
        return ref

    def asset_bytes(self, ref: AssetRef) -> bytes | None:
        if not ref.origin:
            return self.get(ref.name, ref.restype)
        override = self.install._override.get(f"{ref.name}:{ref.restype.type_id}")
        return Path(override).read_bytes() if override else self._archive_entries[ref].data()

    def gff(self, ref: AssetRef) -> RuleGff:
        if ref not in self._docs:
            data = self.asset_bytes(ref)
            if not data:
                raise ValueError(f"Could not read {ref.filename}.")
            self._docs[ref] = RuleGff(ref, data)
        return self._docs[ref]

    def blueprints(self, kind: ResourceType, archive_entries: Iterable[FileResource]) -> tuple[RuleRow, ...]:
        if kind not in self._blueprints:
            refs = [AssetRef(name, kind) for name in self.install.list_resrefs(kind.type_id)]
            seen = set(refs)
            for resource in archive_entries:
                ref = self.archive_ref(resource)
                if ref not in seen and f"{ref.name}:{kind.type_id}" not in self.install._override:
                    refs.append(ref)
                    seen.add(ref)
            rows = []
            for ref in refs:
                try:
                    rows.append(self.blueprint_row(ref))
                except (OSError, ValueError, EOFError, IndexError):
                    rows.append(RuleRow(ref, ref.name, f"{ref.filename} · Unreadable"))
            self._blueprints[kind] = tuple(sorted(rows, key=lambda row: (row.name.casefold(), row.detail)))
        return self._blueprints[kind]

    def blueprint_row(self, ref: AssetRef) -> RuleRow:
        doc = self._docs.get(ref)
        raw = self.asset_bytes(ref) if doc is None else None
        if doc is None and not raw:
            raise ValueError(f"Could not read {ref.filename}.")
        root = (doc.gff if doc else read_gff(raw)).root
        title = _asset_name(root, ref.restype, self.localized) or ref.name
        icon = ""
        if ref.restype == ResourceType.UTI:
            base = self.table_row("baseitems", root.acquire("BaseItem", -1))
            variation = root.acquire("ModelVariation", 0)
            stem = base.get("itemclass", "")
            icon = f"i{stem}_{variation:03}" if stem and variation else base.get("defaulticon", "")
            self._items[ref] = (title, root.acquire("Cost", 0))
        if ref.restype == ResourceType.UTC:
            icon = self.table_row("portraits", root.acquire("PortraitId", -1)).get("baseresref", "")
        detail = ref.filename + (f" · {Path(ref.origin).name}" if ref.origin else "")
        return RuleRow(ref, title, detail, icon)

    def item_details(self, name: str, origin: str = "") -> tuple[str, int | None]:
        origins = (origin, str(Path(origin).with_suffix(".mod"))) if origin else ()
        for source in (*origins, ""):
            ref = AssetRef(name.lower(), ResourceType.UTI, source)
            if ref in self._items:
                return self._items[ref]
            if source and ref not in self._archive_entries:
                continue
            try:
                self.blueprint_row(ref)
            except (OSError, ValueError, EOFError, IndexError):
                continue
            return self._items[ref]
        return name, None

    def gff_fields(self, doc: RuleGff, path: GffPath, specs: Iterable[tuple[str, str, Choices]]) -> tuple[Field, ...]:
        node = doc.node(path)
        fields = []
        for key, title, choices in specs:
            if not node.exists(key) and key != "Infinite":
                continue
            value = node.acquire(key, 0)
            localized = isinstance(value, LocalizedString)
            shown = self.localized(value) if localized else str(int(value) if isinstance(value, bool) else value)
            tip = f"{doc.filename} · {key}"
            if localized:
                tip += " · Editing stores text in this blueprint."
            fields.append(Field((*path, key), title, shown, tip, choices, localized))
        return tuple(fields)

    def property_text(self, prop: GFFStruct) -> str:
        index = prop.acquire("PropertyName", -1)
        definition = self.table_row("itempropdef", index)
        title = self.row_name(definition, f"Property {index}")
        subtype = definition.get("subtyperesref", "")
        if subtype:
            title += f" · {self.table_name(subtype, prop.acquire('Subtype', 0))}"
        table_index = prop.acquire("CostTable", 255)
        cost_table = self.table_row("iprp_costtable", table_index).get("name", "")
        if not cost_table and table_index != 255:
            cost_table = self.table_row("iprp_costtable", integer(definition.get("costtableresref"))).get("name", "")
        if cost_table:
            cost_index = prop.acquire("CostValue", 0)
            cost = self.table_row(cost_table, cost_index)
            if cost:
                title += f" · {self.row_name(cost, cost.get('value') or str(cost_index))}"
        chance = prop.acquire("ChanceAppear", 100)
        return title if chance == 100 else f"{title} ({chance}% chance)"

    def blueprint_fields(self, doc: RuleGff) -> tuple[FieldGroup, ...]:
        root = doc.gff.root
        if doc.ref.restype == ResourceType.UTI:
            summary = self.gff_fields(doc, (), (
                ("LocalizedName", "Name", ()), ("Tag", "Tag", ()),
                ("BaseItem", "Base item", self.choices("baseitems")),
                ("ModelVariation", "Model variation", ()), ("BodyVariation", "Body variation", ()),
                ("TextureVar", "Texture variation", ()), ("Cost", "Blueprint value", ()),
                ("AddCost", "Additional cost", ()), ("StackSize", "Stack size", ()),
                ("Charges", "Charges", ()), ("Plot", "Plot item", _BOOLEANS),
                ("DescIdentified", "Identified description", ()),
            ))
            entries = tuple(
                FieldGroup(self.property_text(prop), self.gff_fields(
                    doc, ("PropertiesList", i), (
                        ("PropertyName", "Property", self.choices("itempropdef")),
                        ("Subtype", "Subtype row", ()), ("CostTable", "Cost table", self.choices("iprp_costtable")),
                        ("CostValue", "Cost row", ()), ("ChanceAppear", "Chance to appear", ()),
                    )))
                for i, prop in enumerate(root.acquire("PropertiesList", GFFList()))
            )
            return (FieldGroup("Item", summary), FieldGroup("Properties", entries=entries))
        if doc.ref.restype == ResourceType.UTM:
            summary = self.gff_fields(doc, (), (
                ("LocName", "Name", ()), ("Tag", "Tag", ()), ("MarkUp", "Sell markup (%)", ()),
                ("MarkDown", "Buy markdown (%)", ()), ("OnOpenStore", "On open script", ()),
                ("BuySellFlag", "Trade mode", (("1", "Buys"), ("2", "Sells"), ("3", "Buys and sells"))),
            ))
            entries = []
            for i, item in enumerate(root.acquire("ItemList", GFFList())):
                name = str(item.acquire("InventoryRes", ""))
                title, cost = self.item_details(name, doc.ref.origin)
                price = "price unavailable" if cost is None else (
                    f"{cost * root.acquire('MarkUp', 0) // 100} sell / "
                    f"{cost * root.acquire('MarkDown', 0) // 100} buy"
                )
                stock = "Unlimited" if item.acquire("Infinite", 0) else "Limited"
                entries.append(FieldGroup(f"{title} · {price} · {stock}", self.gff_fields(doc, ("ItemList", i), (
                    ("InventoryRes", "Item blueprint", ()), ("Infinite", "Infinite stock", _BOOLEANS),
                ))))
            return (FieldGroup("Shop", summary), FieldGroup("Inventory", entries=tuple(entries)))
        return self._creature_fields(doc)

    def _creature_fields(self, doc: RuleGff) -> tuple[FieldGroup, ...]:
        root = doc.gff.root
        attributes = self.gff_fields(doc, (), (
            ("FirstName", "First name", ()), ("LastName", "Last name", ()), ("Tag", "Tag", ()),
            ("Appearance_Type", "Appearance", self.choices("appearance")),
            ("PortraitId", "Portrait", self.choices("portraits")),
            *((key, field_label(key), ()) for key in ("Str", "Dex", "Con", "Int", "Wis", "Cha")),
            ("HitPoints", "Base hit points", ()), ("MaxHitPoints", "Maximum hit points", ()),
            ("ForcePoints", "Force points", ()), ("ChallengeRating", "Challenge rating", ()),
        ))
        scripts = self.gff_fields(doc, (), ((key, field_label(key.removeprefix("Script")), ())
                                           for key, _, _ in root if key.startswith("Script")))
        groups = [FieldGroup("Creature", attributes), FieldGroup("Scripts", scripts)]
        classes = []
        for i, entry in enumerate(root.acquire("ClassList", GFFList())):
            path = ("ClassList", i)
            powers = tuple(FieldGroup(self.table_name("spells", power.acquire("Spell", -1)), self.gff_fields(
                doc, (*path, "KnownList0", j), (("Spell", "Power", self.choices("spells")),)
            )) for j, power in enumerate(entry.acquire("KnownList0", GFFList())))
            classes.append(FieldGroup(self.table_name("classes", entry.acquire("Class", -1)), self.gff_fields(
                doc, path, (("Class", "Class", self.choices("classes")), ("ClassLevel", "Level", ()))
            ), powers))
        groups.append(FieldGroup("Classes and powers", entries=tuple(classes)))
        feats = tuple(FieldGroup(self.table_name("feat", entry.acquire("Feat", -1)), self.gff_fields(
            doc, ("FeatList", i), (("Feat", "Feat", self.choices("feat")),)
        )) for i, entry in enumerate(root.acquire("FeatList", GFFList())))
        groups.append(FieldGroup("Feats", entries=feats))
        for title, list_key, item_key in (("Equipment", "Equip_ItemList", "EquippedRes"),
                                          ("Inventory", "ItemList", "InventoryRes")):
            entries = []
            for i, entry in enumerate(root.acquire(list_key, GFFList())):
                item = str(entry.acquire(item_key, ""))
                name, _ = self.item_details(item, doc.ref.origin)
                entries.append(FieldGroup(name or item, self.gff_fields(doc, (list_key, i), (
                    (item_key, "Item blueprint", ()), ("Dropable", "Can drop", _BOOLEANS),
                ))))
            groups.append(FieldGroup(title, entries=tuple(entries)))
        return tuple(groups)

    def new_tlk_refs(self, doc: RuleTable) -> set[int]:
        if self.talk is None:
            return set()
        end = len(self.talk.entries)
        return {
            index
            for row in range(doc.table.row_count)
            for key, value in doc.table.row(row).items()
            if key.casefold() in _LOC_COLUMNS and self.first_new_strref <= (index := integer(value)) < end
        }

    def loose_files(self, doc: RuleTable | RuleGff) -> dict[str, bytes]:
        payload = doc.encode()
        if isinstance(doc, RuleTable) and self.new_tlk_refs(doc):
            return {"dialog.tlk": self.talk.to_bytes(), doc.filename: payload}
        return {doc.filename: payload}

    def patch_files(self, doc: RuleTable) -> dict[str, bytes]:
        patch = doc.table.export_changes_ini(TwoDADocument.from_snapshot(doc.original), doc.filename)
        refs = sorted(self.new_tlk_refs(doc))
        if not refs:
            return {"changes.ini": patch.encode("utf-8")}
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read_string(patch)
        indices = {ref: i for i, ref in enumerate(refs)}
        append = TalkTableDocument(self.talk.language_id)
        for ref in refs:
            append.add_entry(self.talk.entry(ref).text)
        parser["TLKList"] = {f"StrRef{i}": str(i) for i in indices.values()}
        for section in parser.sections():
            if section in {"2DAList", "TLKList", doc.filename}:
                continue
            for key, value in parser[section].items():
                index = integer(value)
                if key.casefold() in _LOC_COLUMNS and index in indices:
                    parser[section][key] = f"StrRef{indices[index]}"
        output = io.StringIO()
        parser.write(output, space_around_delimiters=False)
        return {"append.tlk": append.to_bytes(), "changes.ini": output.getvalue().encode("utf-8")}

    def icon_data(self, name: str) -> bytes | None:
        if not name:
            return None
        from src.core.assets.resource_manager import _decode_texture

        for kind in (ResourceType.TPC, ResourceType.TGA):
            payload = self.get(name, kind)
            if payload and (image := _decode_texture(payload)) is not None:
                image.thumbnail((48, 48))
                output = io.BytesIO()
                image.save(output, format="PNG")
                return output.getvalue()
        return None


def export_targets(folder: Path, names: Iterable[str], protected: Iterable[Path]) -> tuple[Path, ...]:
    root = folder.resolve()
    if any(root.is_relative_to(game.resolve()) for game in protected) or any(
        (path / "chitin.key").is_file() or (path / "SAVEGAME.sav").is_file()
        for path in (root, *root.parents)
    ):
        raise ValueError("Choose an export folder outside KOTOR installations and saves.")
    targets = []
    for name in names:
        if Path(name).name != name or name in {"", ".", ".."}:
            raise ValueError("Export names must be plain filenames.")
        target = root / name
        if target.is_symlink() or target.resolve().parent != root or target.is_dir():
            raise ValueError(f"Choose a regular export file for {name}.")
        targets.append(target)
    return tuple(targets)


def write_exports(folder: Path, files: dict[str, bytes], protected: Iterable[Path], *,
                  replace: frozenset[Path] = frozenset()) -> tuple[Path, ...]:
    targets = export_targets(folder, files, protected)
    folder.resolve().mkdir(parents=True, exist_ok=True)
    staged = []
    try:
        for target, payload in zip(targets, files.values(), strict=True):
            if target.exists() and target not in replace:
                raise FileExistsError(f"{target.name} already exists.")
            with NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                staged.append(Path(handle.name))
                handle.write(payload)
        for temporary, target in zip(staged, targets, strict=True):
            if target in replace:
                os.replace(temporary, target)
            else:
                os.link(temporary, target)
    finally:
        for temporary in staged:
            temporary.unlink(missing_ok=True)
    return targets
