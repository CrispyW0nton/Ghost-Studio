"""Three-way .dlg merge: conflict view, then graft chosen THEIRS branches into OURS, then the integrity gate.
Also: transplant a node chain from another .dlg, and add a second condition to a link.

    python scripts/dlg_merge.py diff  BASE.dlg OURS.dlg THEIRS.dlg
    python scripts/dlg_merge.py graft BASE.dlg OURS.dlg THEIRS.dlg OUT.dlg --take E40>R501 [--take R12>E300 ...]
    python scripts/dlg_merge.py transplant DST.dlg SRC.dlg OUT.dlg --root E239 --attach R21>E1 [--attach ...]
                                [--redirect E243=E7 ...] [--cut R321 ...]
    python scripts/dlg_merge.py condition DLG OUT.dlg --link E67>R279 --script c_glob_bool_set [--not] [--str NAME]
                                [--param N ...] [--link ...]
    python scripts/dlg_merge.py link DLG OUT.dlg --link R279>E242 [--script c_glob_bool_set] [--not] [--str NAME]
                                [--param N ...] [--pos 0]

BASE = the common ancestor (e.g. TSLRCM English), OURS = the file we ship, THEIRS = a mod built on BASE (e.g. M4-78EP).
"diff" prints one line per node either side changed against BASE (CONFLICT rows first). "graft" copies each picked THEIRS
link plus every appended THEIRS node it reaches into OURS (remapped to the end of OURS' lists), writes OUT and runs the
GFF integrity gate (structure / links / non-English text) on it. Exit code 0 = written and the gate passes.
"transplant" copies SRC node --root and every SRC node it reaches (another dialogue, no shared base) to the end of DST's
lists; each --attach DST link is re-pointed at the copy, --redirect sends SRC links into a node to an existing DST node
instead, --cut drops SRC links into a node (the copy then ends there). "condition" adds a second condition (AND) to each
--link. "link" adds a new link (first by default, with an optional condition): the engine takes the first entry link
whose condition passes. Each writes OUT and runs the same gate.
Follow-up adjustments (text, conditions) go through scripts/gff_text_patch.py or the dialogue editor.
"""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _gate(out: str) -> int:
    sys.stdout.flush()
    import subprocess
    return subprocess.call([sys.executable, str(ROOT / "scripts/gff_integrity.py"), out])


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("diff", "graft", "transplant", "condition", "link"))
    ap.add_argument("files", nargs="+")
    ap.add_argument("--take", action="append", default=[], help="THEIRS link to graft, e.g. E40>R501")
    ap.add_argument("--root", help="transplant: SRC node to copy, e.g. E239")
    ap.add_argument("--attach", action="append", default=[], help="transplant: DST link to re-point, e.g. R21>E1")
    ap.add_argument("--redirect", action="append", default=[], help="transplant: SRC=DST node, e.g. E243=E7")
    ap.add_argument("--cut", action="append", default=[], help="transplant: SRC node not to enter, e.g. R321")
    ap.add_argument("--link", action="append", default=[], help="condition: link to gate, e.g. E67>R279")
    ap.add_argument("--script", help="condition: condition script, e.g. c_glob_bool_set")
    ap.add_argument("--not", dest="negate", action="store_true", help="condition: negate it")
    ap.add_argument("--str", dest="param_str", default="", help="condition: string parameter")
    ap.add_argument("--param", action="append", default=[], type=int, help="condition: int parameters 1..5")
    ap.add_argument("--pos", type=int, default=0, help="link: position in the parent's link list (default first)")
    a = ap.parse_args()
    dm = _load("ghost_dlg_merge", "src/core/resources/dlg_merge.py")
    if a.mode in ("diff", "graft"):
        if len(a.files) not in (3, 4):
            ap.error(f"{a.mode} needs BASE OURS THEIRS [OUT]")
        base, ours, theirs = (dm.load(Path(p).read_bytes()) for p in a.files[:3])
        rows = dm.diff3(base, ours, theirs)
        if a.mode == "diff":
            print(dm.report(rows))
            print(f"{len(rows)} changed nodes, {sum(r['conflict'] for r in rows)} CONFLICT")
            return 0
        if len(a.files) != 4 or not a.take:
            ap.error("graft needs OUT and at least one --take")
        merged, mapping = dm.graft(base, ours, theirs, a.take)
        Path(a.files[3]).write_bytes(dm.dump(merged))
        print("grafted", ", ".join(a.take), "| THEIRS -> OUT nodes:", " ".join(f"{k}->{v}" for k, v in mapping.items()))
        return _gate(a.files[3])
    if a.mode == "transplant":
        if len(a.files) != 3 or not a.root or not a.attach:
            ap.error("transplant needs DST SRC OUT, --root and at least one --attach")
        dst, src = (dm.load(Path(p).read_bytes()) for p in a.files[:2])
        redirect = dict(r.split("=", 1) for r in a.redirect)
        merged, mapping = dm.transplant(dst, src, a.root, a.attach, redirect, a.cut)
        Path(a.files[2]).write_bytes(dm.dump(merged))
        print(f"transplanted {a.root} ({len(mapping)} nodes) at", ", ".join(a.attach),
              "| SRC -> OUT nodes:", " ".join(f"{k}->{v}" for k, v in mapping.items()))
        return _gate(a.files[2])
    if a.mode == "link":
        if len(a.files) != 2 or len(a.link) != 1:
            ap.error("link needs DLG OUT and one --link")
        gff = dm.load(Path(a.files[0]).read_bytes())
        print("linked", dm.add_link(gff, a.link[0], a.script or "", a.negate, tuple(a.param), a.param_str, a.pos))
        Path(a.files[1]).write_bytes(dm.dump(gff))
        return _gate(a.files[1])
    if len(a.files) != 2 or not a.link or not a.script:
        ap.error("condition needs DLG OUT, --link and --script")
    gff = dm.load(Path(a.files[0]).read_bytes())
    for link in a.link:
        print("gated", dm.add_condition(gff, link, a.script, a.negate, tuple(a.param), a.param_str))
    Path(a.files[1]).write_bytes(dm.dump(gff))
    return _gate(a.files[1])


if __name__ == "__main__":
    sys.exit(main())
