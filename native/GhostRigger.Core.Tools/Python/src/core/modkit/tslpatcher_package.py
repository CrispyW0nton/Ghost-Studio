"""Prepare an inspectable, source-preserving TSLPatcher/HoloPatcher package."""

from __future__ import annotations

import configparser
import io
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pykotor.resource.formats.gff import GFFFieldType, read_gff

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
    if "\n" in text or "\r" in text or "\x00" in text:
        raise ValueError("Multiline or binary values cannot be represented safely in changes.ini.")
    return text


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


def _twoda_patch(parser: configparser.ConfigParser, resource: Resource, data: bytes,
                 base: bytes | None, tokens: dict[int, str]) -> bytes | None:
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
    return base if base is not None else data


def _gff_patch(data: bytes, baseline: bytes | None, tokens: dict[int, str]) -> dict[str, str]:
    new = read_gff(data)
    old = read_gff(baseline if baseline is not None else data)
    before = {path: (kind, value) for path, kind, value in gff_fields(old.root)}
    after = {path: (kind, value) for path, kind, value in gff_fields(new.root)}
    if before.keys() != after.keys() or old.root.struct_id != new.root.struct_id or old.content != new.content:
        raise ValueError("GFF adds/removes fields or changes its root type; manual structural patch required.")
    changes = {}
    changed_paths = {path for path, _, _ in gff_diff(baseline if baseline is not None else data, data)}
    for path, (kind, value) in after.items():
        if any(char in path for char in ("=", ":", "[", "]", "\n", "\r")):
            raise ValueError(f"Unrepresentable GFF field path: {path}")
        old_kind, old_value = before[path]
        if kind != old_kind:
            raise ValueError(f"{path}: GFF field type changed; manual patch required.")
        if kind in {GFFFieldType.List, GFFFieldType.Struct}:
            if path in changed_paths:
                raise ValueError(f"{path}: GFF list/struct shape changed; manual structural patch required.")
        elif kind == GFFFieldType.LocalizedString:
            if value.stringref != old_value.stringref or value.stringref in tokens:
                changes[path + "(strref)"] = tokens.get(value.stringref, str(value.stringref))
            old_strings = old_value.to_dict()["substrings"]
            new_strings = value.to_dict()["substrings"]
            if old_strings.keys() - new_strings.keys():
                raise ValueError(f"{path}: deleting localized substrings requires a manual patch.")
            for language, text in new_strings.items():
                if old_strings.get(language) != text:
                    changes[f"{path}(lang{language})"] = _text(text)
        elif (path.rsplit("\\", 1)[-1].casefold() in {"strref", "stringref"} and
              isinstance(value, int) and value in tokens):
            changes[path] = tokens[value]
        elif path in changed_paths:
            if kind in {GFFFieldType.Binary, GFFFieldType.Vector3, GFFFieldType.Vector4}:
                raise ValueError(f"{path}: binary/vector field change requires a manual patch.")
            changes[path] = _text(value)
    return changes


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
             "Review references to appended 2DA rows: dependent numeric row indices are not automatically remapped."]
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
    for r in sorted(loose, key=lambda resource: resource.key):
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
                staged = _twoda_patch(parser, replace(r, name=r.name.casefold()), data, base, tokens)
                if staged is not None:
                    stage(filename, staged)
                    continue
                if base is not None:
                    continue
            if r.kind.is_gff() and (base is not None or tokens):
                edits = _gff_patch(data, base, tokens)
                if edits:
                    parser["GFFList"][f"File{len(parser['GFFList'])}"] = filename
                    parser[filename] = {"!Destination": "Override", "!ReplaceFile": "0", **edits}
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
