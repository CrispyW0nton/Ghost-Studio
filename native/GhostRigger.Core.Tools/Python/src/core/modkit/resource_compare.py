"""Decode, edit, compare and find references in resource copies without Qt."""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
from typing import Any, Callable, Iterator

from pykotor.common.language import Gender, Language
from pykotor.extract.talktable import TalkTable
from pykotor.resource.formats.gff import GFFFieldType, GFFStruct, bytes_gff, read_gff
from pykotor.resource.type import ResourceType

from src.core.modkit import save_game
from src.core.modkit.resource_index import ResourceCopy, ResourceEntry, ResourceIndex
from src.core.modkit.wave_audio import normalize_audio
from src.core.scripting.data_authoring import LipDocument, TalkTableDocument, TwoDADocument


def is_gff(extension: str) -> bool:
    return ResourceType.from_extension(extension).contents == "gff"


def _walk(struct: GFFStruct, path: tuple = ()) -> Iterator[tuple[tuple, GFFStruct, str, GFFFieldType, Any]]:
    for label, kind, value in struct:
        child = (*path, label)
        yield child, struct, label, kind, value
        if kind == GFFFieldType.Struct:
            yield from _walk(value, child)
        elif kind == GFFFieldType.List:
            for i, element in enumerate(value):
                yield from _walk(element, (*child, i))


def path_text(path: tuple) -> str:
    return ".".join(str(part) if not isinstance(part, int) else f"[{part}]" for part in path)


@dataclass(slots=True)
class FieldRow:
    path: tuple
    name: str
    type_name: str
    value: str
    edit: Callable[[str], str] | None = None
    detail: str = ""
    refresh: Callable[[], str] | None = None


def _display(value: Any) -> str:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"{len(value):,} bytes"
    return str(value)


def _edit_scalar(owner: GFFStruct, label: str, kind: GFFFieldType, text: str) -> str:
    field = save_game.Field((), owner, label, label)
    value = field.parse(text)
    save_game._set(owner, label, kind, value)
    return str(value)


def _edit_strref(owner: GFFStruct, label: str, text: str) -> str:
    ref = int(text)
    if not -1 <= ref <= 0xFFFFFFFE:
        raise ValueError("StrRef must be -1 or an unsigned 32-bit index.")
    value = deepcopy(owner.value(label))
    value.stringref = ref
    owner.set_locstring(label, value)
    return str(ref)


def _edit_localized(owner: GFFStruct, label: str, language, gender, text: str) -> str:
    if "\0" in text:
        raise ValueError("Text cannot contain a null character.")
    value = deepcopy(owner.value(label))
    value.set_data(language, gender, text)
    value.stringref = -1
    owner.set_locstring(label, value)
    return text


def gff_rows(root: GFFStruct, talk: TalkTable | None = None) -> list[FieldRow]:
    rows: list[FieldRow] = []
    resolved: dict[int, str] = {}

    def localized_display(value) -> str:
        ref = value.stringref
        if ref not in (-1, 0xFFFFFFFF) and ref not in resolved:
            try:
                resolved[ref] = talk.string(ref) if talk else ""
            except (OSError, ValueError, IndexError, KeyError):
                resolved[ref] = ""
        return resolved.get(ref, "") or str(value)

    def walk(struct: GFFStruct, path: tuple = ()) -> None:
        for label, kind, value in struct:
            child = (*path, label)
            if kind == GFFFieldType.Struct:
                rows.append(FieldRow(child, label, kind.name, f"Struct {value.struct_id}"))
                walk(value, child)
            elif kind == GFFFieldType.List:
                rows.append(FieldRow(child, label, kind.name, f"{len(value)} entries"))
                for i, element in enumerate(value):
                    element_path = (*child, i)
                    rows.append(FieldRow(element_path, f"[{i}]", "Struct", str(element.struct_id)))
                    walk(element, element_path)
            elif kind == GFFFieldType.LocalizedString:
                ref = value.stringref
                rows.append(FieldRow(child, label, kind.name, localized_display(value),
                                     detail="Edit the StrRef or a specific localized substring below.",
                                     refresh=lambda owner=struct, key=label: localized_display(owner.value(key))))
                rows.append(FieldRow((*child, "StrRef"), "StrRef", "UInt32", str(ref),
                                     lambda text, owner=struct, key=label: _edit_strref(owner, key, text),
                                     "Use -1 to store the text inline.",
                                     lambda owner=struct, key=label: str(owner.value(key).stringref)))
                variants = list(value)
                if not variants:
                    variants = [(Language.ENGLISH, Gender.MALE, "")]
                for language, gender, text in variants:
                    locale = f"{language.name} / {gender.name}"
                    rows.append(FieldRow((*child, locale), locale, "String", text,
                                         lambda text, owner=struct, key=label, lang=language, gen=gender:
                                         _edit_localized(owner, key, lang, gen, text),
                                         "Editing an inline substring detaches the shared TLK StrRef; other substrings are preserved.",
                                         lambda owner=struct, key=label, lang=language, gen=gender:
                                         owner.value(key).get(lang, gen) or ""))
            else:
                field = save_game.Field((), struct, label, label)
                edit = (lambda text, owner=struct, key=label, type_=kind: _edit_scalar(owner, key, type_, text)) if field.editable else None
                rows.append(FieldRow(child, label, kind.name, _display(value), edit))

    walk(root)
    return rows


def _json_value(value: Any, *, full_binary: bool = False) -> Any:
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        if full_binary:
            return {"base64": base64.b64encode(value).decode("ascii")}
        return {"size": len(value), "sha256": sha256(value).hexdigest()}
    if isinstance(value, (tuple, list)):
        return [_json_value(part, full_binary=full_binary) for part in value]
    return str(value)


def _gff_values(root: GFFStruct, *, full_binary: bool = False) -> dict[str, Any]:
    flat: dict[str, Any] = {"<root>": {"type": "Struct", "value": root.struct_id}}
    for path, _owner, _label, kind, value in _walk(root):
        if kind == GFFFieldType.Struct:
            value = value.struct_id
        elif kind == GFFFieldType.List:
            for index, element in enumerate(value):
                flat[path_text((*path, index))] = {"type": "Struct", "value": element.struct_id}
            value = len(value)
        elif kind == GFFFieldType.LocalizedString:
            value = {"strref": value.stringref, "strings": {f"{language.name}/{gender.name}": text for language, gender, text in value}}
        flat[path_text(path)] = {"type": kind.name, "value": _json_value(value, full_binary=full_binary) if not isinstance(value, dict) else value}
    return flat


@dataclass(slots=True)
class ResourceDocument:
    extension: str
    original: bytes
    kind: str
    value: Any
    detail: str = ""
    field_rows: list[FieldRow] | None = None
    encoding: str = "utf-8"
    dirty: bool = False

    @property
    def convert_extension(self) -> str:
        if self.kind == "image":
            return "png"
        if self.kind == "audio":
            return self.value.extension if self.value else ""
        if self.kind in {"gff", "2da", "tlk", "lip", "model"}:
            return "json"
        return ""

    def to_bytes(self, *, text_2da: bool = False) -> bytes:
        if self.kind == "2da" and (self.dirty or text_2da):
            # Save a loose copy in its original encoding unless text export was requested.
            # Installer diffs have their own format contract and never use this path.
            text = text_2da or self.original.startswith((b"2DA V2.0\r", b"2DA V2.0\n"))
            data = self.value.to_bytes(text=text)
            if TwoDADocument.load(data).snapshot() != self.value.snapshot():
                raise ValueError("The exported 2DA changes cell values or labels. No copy was written.")
            return data
        if not self.dirty:
            return self.original
        if self.kind == "gff":
            return bytes(bytes_gff(self.value))
        if self.kind in {"tlk", "lip"}:
            return self.value.to_bytes()
        if self.kind == "text":
            text = self.value
            if b"\r\n" in self.original:
                text = text.replace("\r\n", "\n").replace("\n", "\r\n")
            return text.encode(self.encoding)
        return self.original

    def converted_bytes(self) -> bytes:
        if self.kind == "image":
            return self.value
        if self.kind == "audio" and self.value:
            return self.value.data
        if self.kind == "gff":
            data = _gff_values(self.value.root, full_binary=True)
        elif self.kind == "2da":
            table = self.value.snapshot()
            data = {"headers": table.headers, "labels": table.labels, "rows": table.rows}
        elif self.kind == "tlk":
            data = [{"strref": row.strref, "text": row.text, "voiceover": row.voiceover,
                     "sound_length": row.sound_length, "flags": row.flags} for row in self.value.entries]
        elif self.kind == "lip":
            data = {"duration": self.value.duration, "keyframes":
                    [{"time": row.time, "shape": row.shape} for row in self.value.keyframes]}
        elif self.kind == "model":
            data = self.value
        else:
            raise ValueError("This resource has no converted export.")
        return json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")


def _model_summary(index: ResourceIndex, entry: ResourceEntry, source: ResourceCopy, data: bytes) -> dict[str, Any]:
    from src.core.game.kotor_loader import load_model_from_bytes

    mdx = b""
    companion = index.find(entry.resref, "mdx")
    if companion:
        pair = next((copy for copy in companion.copies if copy.path == source.path
                     or (copy.layer == source.layer and (copy.layer == "BIF" or
                         (copy.path.parent == source.path.parent and copy.path.stem == source.path.stem)))), None)
        if pair is not None:
            mdx = pair.read()
    model = load_model_from_bytes(data, mdx)
    if model is None:
        raise ValueError("Model could not be parsed")
    nodes = model.all_nodes()
    textures = sorted({texture for node in nodes for texture in (node.texture, node.lightmap, node.bump_map)
                       if texture and texture.upper() != "NULL"})
    return {"Name": model.name, "Supermodel": model.supermodel, "Nodes": len(nodes),
            "Triangles": sum(len(node.faces) for node in nodes), "Textures": textures,
            "Animations": [f"{animation.name} ({animation.length:.2f} s)" for animation in model.animations],
            "MDX": f"{len(mdx):,} bytes" if mdx else "Matching MDX not found"}


def load_document(index: ResourceIndex, entry: ResourceEntry, source: ResourceCopy) -> ResourceDocument:
    ext, data = entry.extension, source.read()
    try:
        if is_gff(ext) or data[4:8] == b"V3.2":
            gff = read_gff(data)
            talk = TalkTable(index.tlk_path) if index.tlk_path else None
            return ResourceDocument(ext, data, "gff", gff, "Edit scalar values and localized substrings in place.",
                                    gff_rows(gff.root, talk))
        if ext == "2da":
            return ResourceDocument(ext, data, "2da", TwoDADocument.load(data))
        if ext == "tlk":
            return ResourceDocument(ext, data, "tlk", TalkTableDocument.load(data))
        if ext == "lip":
            return ResourceDocument(ext, data, "lip", LipDocument.load(data))
        if ext in {"nss", "txi", "txt", "ini", "lyt", "vis"}:
            try:
                text, encoding = data.decode("utf-8"), "utf-8"
            except UnicodeDecodeError:
                text, encoding = data.decode("cp1252"), "cp1252"
            return ResourceDocument(ext, data, "text", text, encoding=encoding)
        if ext == "ncs":
            from pykotor.resource.formats.ncs import read_ncs
            from src.core.scripting.ncs_decompiler import decompile_ncs_source
            text = decompile_ncs_source(read_ncs(data), game=index.game)
            return ResourceDocument(ext, data, "readonly", text, "Decompiled NWScript · read-only")
        if ext in {"tpc", "tga", "dds", "bmp"}:
            from pykotor.resource.formats.tpc import TPCTextureFormat, read_tpc
            tpc = read_tpc(data)
            width, height = tpc.dimensions()
            detail = f"{width} × {height} · {tpc.format().name} · {len(tpc.layers[0].mipmaps)} mip levels"
            tpc.convert(TPCTextureFormat.RGBA)
            image = tpc.get().to_pil_image()
            out = BytesIO()
            image.save(out, format="PNG")
            return ResourceDocument(ext, data, "image", out.getvalue(), detail)
        if ext in {"wav", "mp3"}:
            clip = normalize_audio(data)
            if clip is None:
                raise ValueError("Unknown audio container")
            return ResourceDocument(ext, data, "audio", clip, f"Normalized {clip.extension.upper()} audio")
        if ext == "mdl":
            return ResourceDocument(ext, data, "model", _model_summary(index, entry, source, data))
    except Exception as exc:
        return ResourceDocument(ext, data, "hex", data, f"Preview unavailable: {type(exc).__name__}: {exc}")
    return ResourceDocument(ext, data, "hex", data, "Raw resource bytes")


def _values(extension: str, data: bytes) -> dict[str, Any]:
    if is_gff(extension) or data[4:8] == b"V3.2":
        return _gff_values(read_gff(data).root)
    if extension == "2da":
        table = TwoDADocument.load(data).snapshot()
        return {f"Row {row} ({label}) / {column}": value
                for row, (label, cells) in enumerate(zip(table.labels, table.rows))
                for column, value in zip(table.headers, cells)}
    if extension == "tlk":
        return {f"{row.strref} / {field}": getattr(row, field)
                for row in TalkTableDocument.load(data).entries
                for field in ("text", "voiceover", "sound_length", "flags", "volume_variance", "pitch_variance")}
    if extension == "lip":
        lip = LipDocument.load(data)
        return {"Duration": lip.duration, **{f"Keyframe {i}": (row.time, row.shape)
                                              for i, row in enumerate(lip.keyframes)}}
    if extension in {"nss", "txi", "ini", "txt"}:
        return {f"Line {i + 1}": line.decode("utf-8", errors="replace") for i, line in enumerate(data.splitlines())}
    return {"Size": len(data), "SHA-256": sha256(data).hexdigest()}


def compare_copies(extension: str, original: bytes, other: bytes) -> list[tuple[str, str, str]]:
    if original == other:
        return []
    left, right = _values(extension, original), _values(extension, other)
    missing = object()
    differences = []
    for key in dict.fromkeys((*left, *right)):
        a, b = left.get(key, missing), right.get(key, missing)
        if a != b:
            differences.append((key, "— absent —" if a is missing else str(a), "— absent —" if b is missing else str(b)))
    return differences


def find_references(index: ResourceIndex, resref: str, cancelled: Callable[[], bool]) -> tuple[list[tuple[str, str, str]], int]:
    """Scan exact ResRef fields and 2DA cells, including shadowed module copies."""
    needle = resref.casefold()
    encoded = needle.encode("ascii", errors="ignore")
    rows: list[tuple[str, str, str]] = []
    skipped = 0
    for entry in index.entries:
        if cancelled():
            break
        gff = is_gff(entry.extension)
        if not gff and entry.extension != "2da":
            continue
        for source in entry.copies:
            if cancelled():
                return rows, skipped
            try:
                data = source.read()
                if encoded and encoded not in data.lower():
                    continue
                if gff:
                    for path, _owner, _label, kind, value in _walk(read_gff(data).root):
                        if cancelled():
                            return rows, skipped
                        if kind == GFFFieldType.ResRef and str(value).casefold() == needle:
                            rows.append((entry.filename, source.location, path_text(path)))
                else:
                    table = TwoDADocument.load(data).snapshot()
                    for i, cells in enumerate(table.rows):
                        if cancelled():
                            return rows, skipped
                        for column, cell in zip(table.headers, cells):
                            if cell.casefold() == needle:
                                rows.append((entry.filename, source.location, f"Row {i} / {column}"))
            except (OSError, ValueError, IndexError, KeyError, RuntimeError):
                skipped += 1
    return rows, skipped
