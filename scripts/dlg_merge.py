"""Three-way .dlg merge: conflict view, then graft chosen THEIRS branches into OURS, then the integrity gate.

    python scripts/dlg_merge.py diff  BASE.dlg OURS.dlg THEIRS.dlg
    python scripts/dlg_merge.py graft BASE.dlg OURS.dlg THEIRS.dlg OUT.dlg --take E40>R501 [--take R12>E300 ...]

BASE = the common ancestor (e.g. TSLRCM English), OURS = the file we ship, THEIRS = a mod built on BASE (e.g. M4-78EP).
"diff" prints one line per node either side changed against BASE (CONFLICT rows first). "graft" copies each picked THEIRS
link plus every appended THEIRS node it reaches into OURS (remapped to the end of OURS' lists), writes OUT and runs the
GFF integrity gate (structure / links / non-English text) on it. Exit code 0 = written and the gate passes.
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


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("diff", "graft"))
    ap.add_argument("base")
    ap.add_argument("ours")
    ap.add_argument("theirs")
    ap.add_argument("out", nargs="?")
    ap.add_argument("--take", action="append", default=[], help="THEIRS link to graft, e.g. E40>R501")
    a = ap.parse_args()
    dm = _load("ghost_dlg_merge", "src/core/resources/dlg_merge.py")
    base, ours, theirs = (dm.load(Path(p).read_bytes()) for p in (a.base, a.ours, a.theirs))
    rows = dm.diff3(base, ours, theirs)
    if a.mode == "diff":
        print(dm.report(rows))
        print(f"{len(rows)} changed nodes, {sum(r['conflict'] for r in rows)} CONFLICT")
        return 0
    if not a.out or not a.take:
        ap.error("graft needs OUT and at least one --take")
    merged, mapping = dm.graft(base, ours, theirs, a.take)
    data = dm.dump(merged)
    Path(a.out).write_bytes(data)
    print("grafted", ", ".join(a.take), "| THEIRS -> OUT nodes:", " ".join(f"{k}->{v}" for k, v in mapping.items()))
    sys.stdout.flush()
    import subprocess
    return subprocess.call([sys.executable, str(ROOT / "scripts/gff_integrity.py"), a.out])


if __name__ == "__main__":
    sys.exit(main())
