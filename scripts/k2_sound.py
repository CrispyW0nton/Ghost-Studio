#!/usr/bin/env python
"""Convert audio to K1 / K2 sound-effect WAVs and gate WAVs before they ship.

  k2_sound.py check FILE.wav ...                      PASS / FAIL per file (exit 1 on any FAIL)
  k2_sound.py convert SRC DST.wav [--rate 44100] [--stereo]
  k2_sound.py batch SPEC.json                         {"out_dir": ..., "rate": 44100, "items": [{"src": ..., "resref": ...}]}
      converts every item, gates it, writes <out_dir>/MANIFEST.json (resref, source, sha256, rate, channels, duration)
--flat (check): allow stereo for non-positional sounds.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    """Load one stdlib-only core module by file path: the gate then runs from a sparse checkout (no src package imports)."""
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_ks = _load("ghost_k2_sound", "src/core/resources/k2_sound.py")

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def _line(path: Path, positional: bool) -> bool:
    data = path.read_bytes()
    bad = _ks.check_k2_sfx(data, path.name, positional)
    try:
        i = _ks.wav_info(data)
        desc = f"{i['channels']}ch {i['rate']} Hz {i['bits']}-bit {i['duration_s']:.2f}s"
    except ValueError:
        desc = "unreadable"
    print(f"{'FAIL' if bad else 'PASS'} {path.name} [{desc}]" + ("".join(f"\n     {b}" for b in bad)))
    return not bad


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check"); c.add_argument("files", nargs="+"); c.add_argument("--flat", action="store_true")
    v = sub.add_parser("convert"); v.add_argument("src"); v.add_argument("dst")
    v.add_argument("--rate", type=int, default=44100); v.add_argument("--stereo", action="store_true")
    b = sub.add_parser("batch"); b.add_argument("spec")
    a = ap.parse_args()
    if a.cmd == "check":
        ok = [_line(Path(f), not a.flat) for f in a.files]
        print(f"{len(ok)} checked, {ok.count(False)} FAIL")
        return 0 if all(ok) else 1
    if a.cmd == "convert":
        _ks.to_k2_sfx(a.src, a.dst, a.rate, not a.stereo)
        return 0 if _line(Path(a.dst), not a.stereo) else 1
    spec = json.loads(Path(a.spec).read_text(encoding="utf-8"))
    out = Path(spec["out_dir"]); rate = int(spec.get("rate", 44100)); man = []; ok = True
    for it in spec["items"]:
        dst = out / f"{it['resref']}.wav"
        i = _ks.to_k2_sfx(it["src"], dst, rate, not it.get("stereo", False))
        ok &= _line(dst, not it.get("stereo", False))
        man.append({"resref": it["resref"], "source": it["src"], "sha256": hashlib.sha256(dst.read_bytes()).hexdigest(),
                    "rate": i["rate"], "channels": i["channels"], "duration_s": round(i["duration_s"], 3),
                    **({"note": it["note"]} if "note" in it else {})})
    (out / "MANIFEST.json").write_text(json.dumps(man, indent=1), encoding="utf-8")
    print(f"{len(man)} converted, {'all PASS' if ok else 'FAIL present'} -> {out / 'MANIFEST.json'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
