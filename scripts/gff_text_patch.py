"""Apply CExoLocString text / strref edits to a GFF file or to GFF entries inside an ERF / MOD / SAV, without structural
change, then re-run the integrity gate on every patched resource.

    python scripts/gff_text_patch.py SPEC.json

SPEC.json:
    {"input": "703KOR_dlg.erf", "output": "out/703KOR_dlg.erf",
     "edits": [{"resource": "vash.dlg", "path": "EntryList[1].Text", "text": "[You find only an empty cage.]",
                "expect": {"EntryList[1].VO_ResRef": "702vash001"}},
               {"resource": "sion.dlg", "path": "EntryList[39].Text", "strref": 108975}]}
"resource" is ignored for a plain GFF input. "expect" guards node alignment: each ResRef / CExoString field named must
hold that value (case-insensitive) or nothing is written. With an archive, every entry that is not edited is written
back byte-identical (checked). Exit code 0 = written and every patched resource passes the gate.
"""
from __future__ import annotations

import json
from pathlib import Path
import struct
import sys

import importlib.util

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    """Load one stdlib-only core module by file path: the gate then runs from a sparse checkout (no src package imports)."""
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # dataclasses look the module up here
    spec.loader.exec_module(mod)
    return mod


_tp = _load("ghost_gff_text_patch", "src/core/resources/gff_text_patch.py")
read_locstring, resolve_field, set_locstring = _tp.read_locstring, _tp.resolve_field, _tp.set_locstring
validate_gff_bytes = _load("ghost_gff_integrity", "src/core/validation/gff_integrity.py").validate_gff_bytes

# Cyrillic FAIL lines must not crash a cp1252 console (UnicodeEncodeError -> exit 1 for the wrong reason).
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def field_value(data: bytes, path: str) -> str:
    fi = resolve_field(data, path)
    h = struct.unpack_from("<12I", data, 8)
    t, _li, v = struct.unpack_from("<3I", data, h[2] + 12 * fi)
    p = h[6] + v
    if t == 11:
        return data[p + 1: p + 1 + data[p]].decode("latin-1")
    if t == 10:
        return data[p + 4: p + 4 + struct.unpack_from("<I", data, p)[0]].decode("cp1252", "replace")
    raise ValueError(f"{path}: expect supports ResRef / CExoString only (type {t})")


def patch(data: bytes, edits: list, label: str) -> bytes:
    for e in edits:
        for path, want in (e.get("expect") or {}).items():
            got = field_value(data, path)
            if got.lower() != str(want).lower():
                raise SystemExit(f"{label} {path}: expected {want!r}, found {got!r}; nothing written")
    for e in edits:
        fi = resolve_field(data, e["path"])
        before = read_locstring(data, fi)
        data = set_locstring(data, fi, text=e.get("text"), strref=e.get("strref"))
        after = read_locstring(data, fi)
        print(f"  {label} {e['path']}: strref {before[0]} -> {after[0]}; "
              f"text {before[1][0][1][:40] if before[1] else b''!r} -> {after[1][0][1][:60] if after[1] else b''!r}")
    return data


def main() -> int:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    src, out = Path(spec["input"]), Path(spec["output"])
    raw = src.read_bytes()
    by_res: dict[str, list] = {}
    for e in spec["edits"]:
        by_res.setdefault(str(e.get("resource", src.name)).lower(), []).append(e)
    patched: dict[str, bytes] = {}
    if raw[:4] in (b"ERF ", b"MOD ", b"SAV "):
        from pykotor.resource.formats.erf import bytes_erf, read_erf
        erf = read_erf(raw)
        originals = {f"{r.resref.get().lower()}.{r.restype.extension.lower()}": bytes(r.data) for r in erf}
        for name, edits in by_res.items():
            if name not in originals:
                raise SystemExit(f"{name} not in {src}")
            resref, ext = name.rsplit(".", 1)
            patched[name] = patch(originals[name], edits, name)
            res = next(r for r in erf if r.resref.get().lower() == resref and r.restype.extension.lower() == ext)
            res.data = patched[name]
        new = bytes(bytes_erf(erf))
        back = {f"{r.resref.get().lower()}.{r.restype.extension.lower()}": bytes(r.data) for r in read_erf(new)}
        if set(back) != set(originals):
            raise SystemExit("repacked archive has a different resource list; nothing written")
        for name, data in back.items():
            if data != patched.get(name, originals[name]):
                raise SystemExit(f"{name} changed in the repack; nothing written")
    else:
        patched[src.name.lower()] = new = patch(raw, next(iter(by_res.values())), src.name)
    failed = 0
    for name, data in patched.items():
        r = validate_gff_bytes(data, name)
        failed += not r.ok
        print(f"  gate {name}: {r.verdict}")
    if failed:
        print("gate FAIL; nothing written")
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(new)
    print(f"wrote {out} ({len(new)} B); {len(spec['edits'])} edits in {len(patched)} resources")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
