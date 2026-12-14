"""Prepare an inspectable, source-preserving TSLPatcher/HoloPatcher package."""

from __future__ import annotations

import configparser
import contextlib
import io
import itertools
import re
from dataclasses import dataclass, replace
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any

from pykotor.resource.formats.gff import GFFFieldType, read_gff
from pykotor.resource.formats.twoda import read_2da

from src.core.scripting.data_authoring import TalkTableDocument, TwoDADocument

from .module_audit import gff_diff
from .project_store import Project, project_files
from .release_tools import ARCHIVES, RESREF, Resource, _external_output, game_modules, gff_fields, inventory, install_for, readme_text, retail


@dataclass(frozen=True)
class PackagePlan:
    project: Project
    changes_ini: str
    payload: tuple[tuple[str, bytes], ...]
    notes: tuple[str, ...]


def _ini() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.optionxform = str
    return parser


def _text(value: Any) -> str:
    text = str(value)
    if "\x00" in text:
        raise ValueError("Binary values cannot be represented safely in changes.ini.")
    return text.replace("\r", "<#CR#>").replace("\n", "<#LF#>")  # the patchers' own line-break codes


_INTS = {GFFFieldType.UInt8, GFFFieldType.Int8, GFFFieldType.UInt16, GFFFieldType.Int16, GFFFieldType.UInt32,
         GFFFieldType.Int32, GFFFieldType.UInt64, GFFFieldType.Int64}
# Dialogue link lists and the node list their Index points into.
_LINK_LISTS = {"RepliesList": "ReplyList", "EntriesList": "EntryList", "StartingList": "EntryList"}


class _Links:
    """2DAMEMORY tokens, so new rows and dialogue lines are found wherever the patcher puts them."""

    def __init__(self, parser: configparser.ConfigParser) -> None:
        from pykotor.extract.twoda import TwoDARegistry

        TwoDARegistry.init_metadata()
        # GFF field label -> the 2DA its number indexes, from PyKotor's engine-derived map.
        self.fields = {label: ident.resname.casefold() for label, ident in TwoDARegistry._GFF_FIELD_TO_2DA.items()}
        self.parser = parser
        self.counter = itertools.count()
        self.rows: dict[tuple[str, int], str] = {}  # (table, row) appended by this package -> its AddRow section
        self._row_tokens: dict[tuple[str, int], int] = {}

    def row(self, ext: str, label: str, value: int) -> int | None:
        table = self.fields.get(label)
        if table is None or (label == "Appearance" and ext != "utp"):
            return None  # shortcut: a bare "Appearance" is linked only in placeables; doors use other tables
        return self.row_token(table, value)

    def row_token(self, table: str, value: int) -> int | None:
        key = (table, value)
        if key not in self.rows:
            return None
        if key not in self._row_tokens:
            token = self._row_tokens[key] = next(self.counter)
            self.parser[self.rows[key]][f"2DAMEMORY{token}"] = "RowIndex"
        return self._row_tokens[key]


def _int_token(label: str, parent_list: str, value: int, ext: str, tokens: dict[int, str], links: _Links,
               nodes: dict[tuple[str, int], int], changed: bool) -> str | None:
    """The token to write instead of a number that points at something this package adds."""
    if label.casefold() in {"strref", "stringref"} and value in tokens:
        return tokens[value]
    if not changed:
        return None
    if label == "Index" and (target := _LINK_LISTS.get(parent_list)) and (target, value) in nodes:
        return f"2DAMEMORY{nodes[target, value]}"
    token = links.row(ext, label, value)
    return None if token is None else f"2DAMEMORY{token}"


def _dialogue_nodes(old: Any, new: Any, links: _Links) -> dict[tuple[str, int], int]:
    """A token for each new dialogue line; the patcher stores the index the line lands on."""
    nodes = {}
    for name in ("EntryList", "ReplyList"):
        start, end = (len(gff.root.get_list(name)) if gff.root.exists(name) else 0 for gff in (old, new))
        for index in range(start, end):
            nodes[name, index] = next(links.counter)
    return nodes


def _gff_additions(filename: str, ext: str, before: bytes, after: bytes, tokens: dict[int, str], links: _Links,
                   nodes: dict[tuple[str, int], int]) -> tuple[list[str], dict[str, dict[str, str]]]:
    """AddField sections for new fields and list entries, in an order the patcher can apply."""
    from pykotor.common.language import LocalizedString
    from pykotor.tslpatcher.diff.analyzers import GFFDiffAnalyzer  # before writer: PyKotor's imports are circular
    from pykotor.tslpatcher import writer
    from pykotor.tslpatcher.mods.gff import (AddFieldGFF, AddStructToListGFF, FieldValue2DAMemory,
                                             FieldValueConstant, FieldValueTLKMemory, LocalizedStringDelta)

    analyzer = GFFDiffAnalyzer()
    diff = analyzer.analyze(before, after, filename)
    adds = [m for m in (diff.modifiers if diff else ()) if isinstance(m, (AddFieldGFF, AddStructToListGFF))]
    stem = re.sub(r"\W", "_", filename)
    names = itertools.count()
    node_tokens = set(nodes.values())

    def walk(mod: Any, parent_list: str, nested: bool) -> set[int]:
        """Name the section and swap tokens in; return the new dialogue lines it links to."""
        mod.identifier = f"{stem}_add{next(names)}"
        if nested:
            mod.path = PureWindowsPath()  # nested sections sit inside their parent
        kind = getattr(mod, "field_type", GFFFieldType.Struct)
        label = getattr(mod, "label", "")
        stored = getattr(mod.value, "stored", None)
        if isinstance(mod, AddFieldGFF) and not mod.modifiers:
            # A whole new struct or list field: PyKotor's diff leaves out its contents.
            if kind == GFFFieldType.Struct:
                analyzer._add_all_struct_fields(stored, mod, PurePath())
            elif kind == GFFFieldType.List:
                for item in stored:
                    entry = AddStructToListGFF("", FieldValueConstant(item), "", None, [])
                    analyzer._add_all_struct_fields(item, entry, PurePath())
                    mod.modifiers.append(entry)
        needs: set[int] = set()
        if isinstance(stored, LocalizedString) and stored.stringref in tokens:
            delta = LocalizedStringDelta(FieldValueTLKMemory(int(tokens[stored.stringref][6:])))
            for language, gender, text in stored:
                delta.set_data(language, gender, text)
            mod.value = FieldValueConstant(delta)
        elif kind in _INTS and isinstance(stored, int):
            if hit := _int_token(label, parent_list, stored, ext, tokens, links, nodes, True):
                number = int(hit[6:] if hit.startswith("StrRef") else hit[9:])
                mod.value = (FieldValueTLKMemory if hit.startswith("StrRef") else FieldValue2DAMemory)(number)
                needs |= {number} & node_tokens if hit.startswith("2DA") else set()
        inner = label if kind == GFFFieldType.List else parent_list
        for child in mod.modifiers:
            if isinstance(child, (AddFieldGFF, AddStructToListGFF)):
                needs |= walk(child, inner, True)
        return needs

    pending, rest, seen = [], [], dict.fromkeys(("EntryList", "ReplyList"), 0)
    first = {name: min((i for (n, i) in nodes if n == name), default=0) for name in seen}
    for mod in adds:
        parts = mod.path.parts
        is_list = isinstance(mod, AddStructToListGFF)
        needs = walk(mod, parts[-1] if is_list and parts else
                     (parts[-2] if len(parts) >= 2 and parts[-1].isdigit() else ""), False)
        if is_list and len(parts) == 1 and (parts[0], first.get(parts[0], 0) + seen.get(parts[0], 0)) in nodes:
            mod.index_to_token = nodes[parts[0], first[parts[0]] + seen[parts[0]]]
            seen[parts[0]] += 1
            pending.append((mod, needs))
        else:
            rest.append(mod)
    # New lines go in before anything links to them; leaves first, so each link's target already exists.
    ordered, done = [], set()
    while pending:
        ready = [item for item in pending if item[1] <= done]
        if not ready:
            raise ValueError("new dialogue lines link to each other in a loop, which a patcher cannot add. "
                             "Break the loop with a link to an existing line, or ship the dialogue whole.")
        for mod, _needs in ready:
            ordered.append(mod)
            done.add(mod.index_to_token)
        pending = [item for item in pending if item not in ready]
    ordered += sorted(rest, key=lambda mod: str(mod.path))

    class Writer(writer.TSLPatcherINISerializer):
        _format_ini_value = staticmethod(_text)  # no quote wrapping: the patchers keep quotes as text

    escape, writer.escape_ini_value = writer.escape_ini_value, str  # its backslash codes are not what patchers read
    try:
        lines = [line for mod in ordered for line in Writer()._serialize_addfield_section(mod, mod.identifier)]
    finally:
        writer.escape_ini_value = escape
    fragment = _ini()
    fragment.read_string("\n".join(lines))
    return [mod.identifier for mod in ordered], {name: dict(fragment[name]) for name in fragment.sections()}


def _flat(kind: str, blob: bytes) -> dict[str, Any]:
    """Comparable contents of a 2DA or GFF."""
    if kind == "2da":
        table = read_2da(blob)
        out: dict[str, Any] = {"rows": table.get_height()}
        for row in range(table.get_height()):
            out[f"{row}"] = table.get_label(row)
            for header in table.get_headers():
                out[f"{row}:{header}"] = table.get_cell(row, header).replace("****", "")
        return out
    gff = read_gff(blob)
    out = {"": (gff.content, gff.root.struct_id)}
    for path, field_type, value in gff_fields(gff.root):
        if field_type == GFFFieldType.Struct:
            value = value.struct_id
        elif field_type == GFFFieldType.List:
            value = tuple(item.struct_id for item in value)
        elif field_type == GFFFieldType.LocalizedString:
            value = (value.stringref, sorted(value.to_dict()["substrings"].items()))
        elif field_type in {GFFFieldType.Single, GFFFieldType.Double}:
            value = round(value, 4)
        elif field_type in {GFFFieldType.Vector3, GFFFieldType.Vector4}:
            value = tuple(round(getattr(value, axis), 4) for axis in "xyzw" if hasattr(value, axis))
        elif field_type == GFFFieldType.ResRef:
            value = str(value).casefold()
        out[path] = (field_type, value)
    return out


def _prove(changes_ini: str, proofs: list[tuple[str, bytes, bytes]], tokens: dict[int, str], game: str) -> int:
    """Apply every 2DA and GFF patch to the game's copy in memory, as HoloPatcher would.

    Refuses unless each result matches the modder's file, so a merge never installs something else.
    """
    from pykotor.common.misc import Game
    from pykotor.tslpatcher.config import PatcherConfig
    from pykotor.tslpatcher.logger import PatchLogger
    from pykotor.tslpatcher.memory import PatcherMemory
    from pykotor.tslpatcher.reader import ConfigReader

    ini = configparser.ConfigParser(delimiters=("=",), allow_no_value=True, strict=False, interpolation=None,
                                    inline_comment_prefixes=(";", "#"))
    ini.optionxform = str  # as HoloPatcher's ConfigReader reads changes.ini
    ini.read_string(changes_ini)
    for section in ("TLKList", "InstallList"):
        ini[section] = {}  # those install files; nothing to replay
    logger = PatchLogger()
    config = ConfigReader(ini, ".", logger).load(PatcherConfig())
    memory = PatcherMemory()
    memory.memory_str = {int(token[6:]): strref for strref, token in tokens.items()}
    files = {name.casefold(): (base, data) for name, base, data in proofs}
    game_id = Game.K2 if game == "K2" else Game.K1
    for patch in (*config.patches_2da, *config.patches_gff):
        name = patch.sourcefile.casefold()
        base, data = files[name]
        kind = "2da" if name.endswith(".2da") else "gff"
        with contextlib.redirect_stdout(io.StringIO()):  # PyKotor prints debug dumps while patching
            result = patch.patch_resource(base, memory, logger, game_id)
        if logger.errors:
            raise ValueError(f"{name}: the patcher would fail: {logger.errors[0]}")
        left, right = _flat(kind, result), _flat(kind, data)
        where = next((key for key in sorted(left.keys() | right.keys()) if left.get(key) != right.get(key)), None)
        if where is not None:
            raise ValueError(f"{name}: the patch would not rebuild your file (first difference at {where or 'the top'}). "
                             "Patchers add and change fields, rows and lines but cannot remove or reorder them.")
    return len(files)


def _tlk(install: Any, resource: Resource) -> tuple[bytes | None, dict[int, str]]:
    if resource.name.casefold() != "dialog":
        raise ValueError("Provide a full dialog.tlk from the selected game, with new entries appended.")
    base_path = next((p for p in Path(install.game_dir).iterdir() if p.name.casefold() == "dialog.tlk"), None)
    if base_path is None:
        raise ValueError("The target game's dialog.tlk baseline is missing.")
    old = TalkTableDocument.load(base_path)
    new = TalkTableDocument.load(resource.data())
    baseline, entries = old.entries, new.entries
    if new.language_id != old.language_id or len(entries) < len(baseline) or entries[:len(baseline)] != baseline:
        raise ValueError("dialog.tlk contains edits to existing entries, deletions or a language change. "
                         "Only appended entries can be safely packaged automatically.")
    additions = entries[len(baseline):]
    if not additions:
        return None, {}
    appendix = TalkTableDocument(new.language_id, [replace(entry, strref=i) for i, entry in enumerate(additions)])
    tokens = {entry.strref: f"StrRef{i}" for i, entry in enumerate(additions)}
    return appendix.to_bytes(), tokens


_STRREF_COLUMNS = {
    "strref", "stringref", "name", "description", "desc", "namestrref", "name_strref",
    "descriptionstrref", "descstrref", "desc_strref", "displayname", "displayname_strref",
    "textstrref", "text_strref", "title_strref", "labelstrref", "label_strref",
}


# Only fields whose values are physical row indices, never arbitrary numeric cells.
_TABLE_LINKS = {
    ("appearance", "normalhead"): "heads",
    ("appearance", "backuphead"): "heads",
    ("portraits", "appearancenumber"): "appearance",
    ("portraits", "appearance_s"): "appearance",
    ("portraits", "appearance_l"): "appearance",
    ("feat", "prereqfeat1"): "feat",
    ("feat", "prereqfeat2"): "feat",
    ("spells", "masterspell"): "spells",
}


def _link_tables(links: _Links) -> int:
    """Resolve new row references after all tables have registered their AddRow operations."""
    parser = links.parser
    tables = list(parser["2DAList"].values())
    dependencies = {filename: set() for filename in tables}
    locations = {}
    linked = 0
    for filename in tables:
        table = Path(filename).stem.casefold()
        ops = list(parser[filename].items())
        # Existing rows can refer to a row created by this same patch. Keep
        # append order stable, then run changes after their tokens are defined.
        if any(name == table and dest == table for (name, _), dest in _TABLE_LINKS.items()):
            ops.sort(key=lambda op: op[0].startswith("ChangeRow"))
            parser[filename] = dict(ops)
        # Same-table references can point to an earlier addition. Never silently
        # substitute a literal index if an operation needs a later row.
        available = set()
        for kind, section in ops:
            if not kind.startswith(("ChangeRow", "AddRow")):
                continue
            fields = parser[section]
            for column, value in list(fields.items()):
                target = _TABLE_LINKS.get((table, column.casefold()))
                if not target or not value.isdecimal():
                    continue
                row = int(value)
                token = links.row_token(target, row)
                if token is None:
                    continue
                label = fields.get("RowIndex", fields.get("RowLabel", section))
                location = f"{filename} row {label}, column {column}"
                if target == table:
                    if links.rows[target, row] not in available:
                        raise ValueError(f"{location} refers to a new row that is not available yet ({row}).")
                else:
                    dependency = f"{target}.2da"
                    dependencies[filename].add(dependency)
                    locations[filename, dependency] = location
                fields[column] = f"2DAMEMORY{token}"
                linked += 1
            available.add(section)

    # Generate positional labels from the installed height. Preserve custom
    # labels and keep authored row numbers available for diagnostics above.
    for (_, row), section in links.rows.items():
        if parser[section].get("RowLabel") == str(row):
            del parser[section]["RowLabel"]

    ordered = []
    while dependencies:
        ready = next((name for name, needs in dependencies.items() if not needs), None)
        if ready is None:
            details = [locations[name, dep] for name, needs in dependencies.items() for dep in sorted(needs)]
            raise ValueError("Circular 2DA references at " + ", ".join(details))
        ordered.append(ready)
        del dependencies[ready]
        for needs in dependencies.values():
            needs.discard(ready)
    parser["2DAList"] = {f"Table{i}": name for i, name in enumerate(ordered)}
    return linked


def _twoda_patch(parser: configparser.ConfigParser, resource: Resource, data: bytes,
                 base: bytes | None, tokens: dict[int, str], links: _Links) -> bytes | None:
    doc = TwoDADocument.load(data)
    ref = TwoDADocument.load(base if base is not None else data)
    if any(issue.severity in {"blocking", "error"} for table in (doc, ref) for issue in table.validate()):
        raise ValueError(f"Invalid 2DA structure in {resource.filename}.")
    if tuple(doc.labels[:len(ref.labels)]) != tuple(ref.labels):
        raise ValueError(f"{resource.filename}: retail row order or labels changed; cannot safely translate to a patch.")
    for column in doc.headers:
        if column.casefold() in _STRREF_COLUMNS:
            for i in range(doc.row_count):
                value = doc.cell(i, column)
                if value.isdecimal() and int(value) in tokens:
                    doc.set_cell(i, column, tokens[int(value)])
    fragment = _ini()
    fragment.read_string(doc.export_changes_ini(ref, resource.filename))
    operations = fragment[resource.filename]
    if not operations:
        return None
    parser["2DAList"][f"Table{len(parser['2DAList'])}"] = resource.filename
    for section in fragment.sections():
        if section == "2DAList":
            continue
        if parser.has_section(section):
            raise ValueError(f"Duplicate patch section {section}; rename the conflicting resource.")
        parser[section] = {key: _text(value) for key, value in fragment[section].items()}
    known = set(ref.labels)
    for number, row in enumerate(i for i, label in enumerate(doc.labels) if label not in known):
        section = operations[f"AddRow{number}"]
        links.rows[resource.name.casefold(), row] = section
    return base if base is not None else data


def _gff_patch(filename: str, data: bytes, baseline: bytes | None, tokens: dict[int, str],
               links: _Links) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Patch keys for one GFF, and AddField sections for anything it adds."""
    new = read_gff(data)
    old = read_gff(baseline if baseline is not None else data)
    before = {path: (kind, value) for path, kind, value in gff_fields(old.root)}
    after = {path: (kind, value) for path, kind, value in gff_fields(new.root)}
    if old.root.struct_id != new.root.struct_id or old.content != new.content:
        raise ValueError("GFF changes its root type; manual structural patch required.")
    if removed := sorted(before.keys() - after.keys()):
        raise ValueError(f"{removed[0]} was removed. Patchers can add and change GFF fields but not remove them.")
    ext = filename.rsplit(".", 1)[-1].casefold()
    nodes = _dialogue_nodes(old, new, links) if ext == "dlg" else {}
    changes = {}
    changed_paths = {path for path, _, _ in gff_diff(baseline if baseline is not None else data, data)}
    for path, (kind, value) in after.items():
        if path not in before:
            continue  # added fields and list entries become AddField sections below
        if any(char in path for char in ("=", ":", "[", "]", "\n", "\r")):
            raise ValueError(f"Unrepresentable GFF field path: {path}")
        old_kind, old_value = before[path]
        parts = path.split("\\")
        if kind != old_kind:
            raise ValueError(f"{path}: GFF field type changed; manual patch required.")
        if kind in {GFFFieldType.List, GFFFieldType.Struct}:
            continue
        if kind == GFFFieldType.LocalizedString:
            if value.stringref != old_value.stringref or value.stringref in tokens:
                changes[path + "(strref)"] = tokens.get(value.stringref, str(value.stringref))
            old_strings = old_value.to_dict()["substrings"]
            new_strings = value.to_dict()["substrings"]
            if old_strings.keys() - new_strings.keys():
                raise ValueError(f"{path}: deleting localized substrings requires a manual patch.")
            for language, text in new_strings.items():
                if old_strings.get(language) != text:
                    changes[f"{path}(lang{language})"] = _text(text)
        elif kind in _INTS and (token := _int_token(parts[-1], parts[-3] if len(parts) >= 3 else "", value, ext,
                                                     tokens, links, nodes, path in changed_paths or baseline is None)):
            changes[path] = token
        elif path in changed_paths:
            if kind == GFFFieldType.Binary:
                raise ValueError(f"{path}: binary field change requires a manual patch.")
            changes[path] = ("|".join(f"{getattr(value, axis):.6f}" for axis in "xyzw" if hasattr(value, axis))
                             if kind in {GFFFieldType.Vector3, GFFFieldType.Vector4} else _text(value))
    adds, sections = ([], {}) if after.keys() == before.keys() else _gff_additions(
        filename, ext, baseline if baseline is not None else data, data, tokens, links, nodes)
    if after.keys() != before.keys() and not adds:
        raise ValueError("new fields were found but no patch could be made for them; ship this file whole.")
    return {**{f"AddField{i}": name for i, name in enumerate(adds)}, **changes}, sections


def _rtf(text: str) -> bytes:
    escaped = []
    for char in text:
        if char in "\\{}":
            escaped.append("\\" + char)
        elif char == "\n":
            escaped.append("\\par\n")
        elif ord(char) <= 127:
            escaped.append(char)
        else:
            raw = char.encode("utf-16-le")
            for i in range(0, len(raw), 2):
                value = int.from_bytes(raw[i:i + 2], "little", signed=True)
                escaped.append(f"\\u{value}?")
    return ("{\\rtf1\\ansi\\deff0{\\fonttbl{\\f0 Arial;}}\\f0 " + "".join(escaped) + "}").encode("ascii")


def prepare_package(project: Project, manager: Any) -> PackagePlan:
    """Freeze the preview and payload together; never install or modify the source."""
    install = install_for(manager, project.game)
    if install is None:
        raise ValueError("Configure the target game first so patch diffs have a known baseline.")
    resources, errors = inventory(project.folder)
    if errors:
        raise ValueError("; ".join(issue.message for issue in errors))
    loose = [r for r in resources if r.member is None]
    archives = [path for path in project_files(project.folder) if path.suffix.casefold() in ARCHIVES]
    if not loose and not archives:
        raise ValueError("No game resources to package.")
    parser = _ini()
    parser["Settings"] = {
        "WindowCaption": _text(project.title),
        "ConfirmMessage": f"Install {_text(project.title)} for {project.game}?",
        "LogLevel": "3", "InstallerMode": "1", "BackupFiles": "1",
        "LookupGameFolder": "1", "LookupGameNumber": "2" if project.game == "K2" else "1",
    }
    for section in ("TLKList", "2DAList", "GFFList", "InstallList"):
        parser[section] = {}
    payload: dict[str, bytes] = {}
    identities = set()
    loose_names = [r.filename.casefold() for r in loose]
    if len(set(loose_names)) != len(loose_names):
        raise ValueError("Duplicate loose resource names; resolve these before packaging.")
    notes = ["Download HoloPatcher from https://github.com/OldRepublicDevs/PyKotor/releases (not bundled).",
             "Review all replacements and test the package on a clean backed-up installation.",
             "New dialogue lines and recognized references to new 2DA rows use 2DAMEMORY tokens. "
             "Review custom numeric references and script constants manually."]
    links = _Links(parser)
    proofs: list[tuple[str, bytes, bytes]] = []
    replacements: dict[str, list[str]] = {"Override": [], "Modules": []}
    additions: dict[str, list[str]] = {"Override": [], "Modules": []}

    def stage(filename: str, data: bytes):
        name = filename.casefold()
        if Path(filename).name != filename or not RESREF.fullmatch(Path(filename).stem):
            raise ValueError(f"Unsafe resource filename: {filename}")
        if name in identities:
            raise ValueError(f"Duplicate package filename: {filename}")
        identities.add(name)
        payload[filename] = data

    tokens: dict[int, str] = {}
    tlks = [r for r in loose if r.key[1] == "tlk"]
    if len(tlks) > 1:
        raise ValueError("Only one dialog.tlk can be used for an append patch.")
    if tlks:
        append, tokens = _tlk(install, tlks[0])
        if append is not None:
            stage("append.tlk", append)
            parser["TLKList"] = {token: str(i) for i, token in enumerate(tokens.values())}
            notes.append(f"{len(tokens)} TLK additions against the configured dialog.tlk; generated StrRef tokens for localized GFF and recognized 2DA columns. "
                         "Review any numeric StrRefs in scripts or other formats manually.")
        if tokens and archives:
            raise ValueError("TLK append plus complete module archives needs manual StrRef remapping inside those archives.")

    stock_modules = None
    for r in sorted(loose, key=lambda resource: (resource.key[1] != "2da", resource.key)):  # rows before links
        if r.key[1] == "tlk":
            continue
        filename = r.filename.casefold()
        if filename in identities:
            raise ValueError(f"Duplicate resource name: {filename}")
        if not RESREF.fullmatch(r.name):
            raise ValueError(f"Invalid ResRef: {r.filename}")
        data = r.data()
        if r.kind.is_gff():
            read_gff(data)
        elif r.key[1] == "2da":
            if any(issue.severity in {"blocking", "error"} for issue in TwoDADocument.load(data).validate()):
                raise ValueError(f"{filename}: invalid 2DA.")
        elif r.key[1] == "ncs":
            from pykotor.resource.formats.ncs import read_ncs
            read_ncs(data)
        elif r.key[1] == "tpc":
            from pykotor.resource.formats.tpc import read_tpc
            read_tpc(data)
        base = retail(install, r)
        if base is None and r.kind.is_gff():
            if stock_modules is None:
                stock_modules, incomplete = game_modules(install)
                if incomplete:
                    notes.append("Some installed modules were unreadable; their GFF baselines could not be checked.")
            matches = [item for item in stock_modules.get(r.key, []) if item.path.suffix.casefold() != ".mod"]
            if matches:
                base = matches[0].data()
                if any(item.data() != base for item in matches[1:]):
                    raise ValueError(f"{filename}: different stock module resources share this identity. Choose a module-specific patch manually.")
                notes.append(f"{filename}: diff against the common stock module resource, installed to Override.")
        if base is not None and base == data:
            continue
        try:
            if r.key[1] == "2da" and (base is not None or tokens):
                staged = _twoda_patch(parser, replace(r, name=r.name.casefold()), data, base, tokens, links)
                if staged is not None:
                    proofs.append((filename, staged, data))
                    stage(filename, staged)
                    continue
                if base is not None:
                    continue
            if r.kind.is_gff() and (base is not None or tokens or links.rows):
                edits, sections = _gff_patch(filename, data, base, tokens, links)
                if edits:
                    parser["GFFList"][f"File{len(parser['GFFList'])}"] = filename
                    parser[filename] = {"!Destination": "Override", "!ReplaceFile": "0", **edits}
                    for section, items in sections.items():
                        if parser.has_section(section):
                            raise ValueError(f"Duplicate patch section {section}; rename the conflicting resource.")
                        parser[section] = items
                    proofs.append((filename, base if base is not None else data, data))
                    stage(filename, base if base is not None else data)
                    continue
                if base is not None:
                    continue
        except ValueError as exc:
            raise ValueError(f"{filename}: {exc}") from exc
        stage(filename, data)
        destination = "Modules" if r.path.parent.name.casefold() == "modules" else "Override"
        (replacements if install.has(r.name, r.kind.type_id) else additions)[destination].append(filename)
    for path in archives:
        filename = path.name.casefold()
        stage(filename, path.read_bytes())
        # A complete archive intentionally replaces an identically named module, if present.
        replacements["Modules"].append(filename)
    if linked := _link_tables(links):
        notes.append(f"Linked {linked} references between 2DA rows using their installed indices.")
    for folder in ("Override", "Modules"):
        if not additions[folder] and not replacements[folder]:
            continue
        parser["InstallList"][f"install_folder{len(parser['InstallList'])}"] = folder
        parser[folder] = {**{f"File{i}": filename for i, filename in enumerate(additions[folder])},
                          **{f"Replace{i}": filename for i, filename in enumerate(replacements[folder])}}
    if replacements["Modules"]:
        notes.append("Complete module archives are installed as files, not merged with existing archives.")
    if not payload:
        notes.append("No changed resources to install.")
    output = io.StringIO()
    parser.write(output, space_around_delimiters=False)
    # Fail instead of producing a partially decoded legacy INI.
    output.getvalue().encode("cp1252")
    if proven := _prove(output.getvalue(), proofs, tokens, project.game):
        notes.append(f"Checked: replaying the {proven} 2DA and GFF patches on the game's own files rebuilt every one "
                     "of your files exactly.")
    return PackagePlan(project, output.getvalue(), tuple(payload.items()), tuple(notes))


def write_package(plan: PackagePlan, destination: Path, games: tuple[Path, ...] = ()) -> Path:
    destination = _external_output(plan.project.folder, destination, games)
    destination.mkdir()
    data = destination / "tslpatchdata"
    data.mkdir()
    for filename, blob in plan.payload:
        if Path(filename).name != filename or not RESREF.fullmatch(Path(filename).stem):
            raise ValueError(f"Unsafe package filename: {filename}")
        with (data / filename).open("xb") as stream:
            stream.write(blob)
    with (data / "changes.ini").open("x", encoding="cp1252") as stream:
        stream.write(plan.changes_ini)
    with (data / "info.rtf").open("xb") as stream:
        stream.write(_rtf(readme_text(plan.project) + "\n" + "\n".join(plan.notes)))
    with (destination / "README.txt").open("x", encoding="utf-8") as stream:
        stream.write(readme_text(plan.project) + "\n" + "\n".join(plan.notes) + "\n")
    return destination
