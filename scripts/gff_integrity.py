"""Run Ghost's GFF / DLG / TLK integrity gate (structure, dialogue links, non-English text) on files or archive entries.

    python scripts/gff_integrity.py SPEC [SPEC ...] [--game-root DIR] [--json OUT] [--no-text]

Release text gate: run it on dialog.tlk and every shipped .dlg / *_dlg.erf; any Cyrillic run fails the release.
SPEC is a GFF or TLK file on disk (t3m4.dlg, dialog.tlk, ...), or ARCHIVE::RESREF.EXT, or ARCHIVE::*.EXT for every entry of
that type in a .erf / .mod / .rim / .sav. --game-root resolves DLG scripts against <root>/Override and chitin.key
(unresolved scripts are reported, not failed: module-local scripts are normal). Exit code 0 = every file PASS, 1 = not.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
from pathlib import Path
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


_gi = _load("ghost_gff_integrity", "src/core/validation/gff_integrity.py")
validate_gff_bytes, validate_tlk_bytes = _gi.validate_gff_bytes, _gi.validate_tlk_bytes

# Cyrillic FAIL lines must not crash a cp1252 console (UnicodeEncodeError -> exit 1 for the wrong reason).
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def expand(spec: str):
    if "::" not in spec:
        path = Path(spec)
        yield path.name, path.read_bytes()
        return
    arc, pattern = spec.split("::", 1)
    from pykotor.extract.capsule import Capsule
    pattern = pattern.lower()
    hits = 0
    for res in Capsule(arc):
        name = f"{str(res.resname()).lower()}.{res.restype().extension.lower()}"
        if fnmatch.fnmatchcase(name, pattern):
            hits += 1
            yield f"{Path(arc).name}::{name}", res.data()
    if not hits:
        raise SystemExit(f"{spec}: no entry matches")


def script_lookup(game_root: str | None):
    if not game_root:
        return None
    root = Path(game_root)
    override = {p.name.lower() for p in (root / "Override").iterdir()} if (root / "Override").is_dir() else set()
    chitin = set()
    if (root / "chitin.key").exists():
        from pykotor.extract.chitin import Chitin
        chitin = {str(r.resname()).lower() for r in Chitin(root / "chitin.key") if r.restype().extension.lower() == "ncs"}
    return lambda name: f"{name}.ncs" in override or name in chitin


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("specs", nargs="+")
    ap.add_argument("--game-root")
    ap.add_argument("--json")
    ap.add_argument("--no-text", action="store_true", help="skip the non-English text check")
    args = ap.parse_args()
    exists = script_lookup(args.game_root)
    reports, failed = [], 0
    for spec in args.specs:
        for name, data in expand(spec):
            if data[:4] == b"TLK ":
                r = validate_tlk_bytes(data, name, check_text=not args.no_text)
            else:
                r = validate_gff_bytes(data, name, script_exists=exists, check_text=not args.no_text)
            reports.append(r.to_dict())
            failed += not r.ok
            v = r.verdict
            dlg = f" E{r.dlg.get('entries')}/R{r.dlg.get('replies')} starts {r.dlg.get('starts')}" if r.dlg else ""
            print(f"{'PASS' if r.ok else 'FAIL'} {name} [{r.file_type} {r.size} B]{dlg} structure={v['structure']}"
                  f"({len(r.structure_errors)}) links={v['links']}({len(r.link_errors)}) text={v['text']}"
                  f"({len(r.foreign_text)})" + (f" unresolved_scripts={len(r.unresolved_scripts)}" if exists else ""))
            for e in (r.structure_errors + r.link_errors)[:3]:
                print("    ", e)
            for t in r.foreign_text[:3]:
                print(f"     text field {t['field']} {t['label']}: {t['text']}")
    if args.json:
        Path(args.json).write_text(json.dumps(reports, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"{len(reports)} checked, {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
