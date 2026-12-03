"""Run Ghost's JKA-ready walkmesh gate on a KOTOR II module archive (.mod / .rim / .erf).

    python scripts/jka_walk_readiness.py <module.mod> [--out DIR] [--points pts.json] [--exceptions exc.json] [--strict]

--points:     [[kind, tag, x, y], ...]  extra clearance points (transition triggers, boarding points, ...)
--exceptions: [[code, x, y, reason], ...]  accepted findings, e.g. ["map.jka.walk.gap", 68.74, 63.35, "outer-edge dent"]
Writes <out>/jka_walk_readiness.json and, when matplotlib is installed, <out>/jka_walk_readiness_topdown.png.
Exit code 0 = ready (every check PASS), 1 = not ready.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
for rel in ("native/GhostRigger.Core.Validation/Python", ""):
    p = str(ROOT / rel) if rel else str(ROOT)
    if p not in sys.path:
        sys.path.insert(0, p)

from src.core.validation.jka_walk_readiness import JkaWalkReadinessRequest, validate_jka_walk_readiness  # noqa: E402


def load_archive(path: Path) -> tuple[str, dict[tuple[str, str], bytes]]:
    from pykotor.extract.capsule import Capsule
    resources = {}
    for res in Capsule(path):
        resources[(str(res.resname()).lower(), res.restype().extension.lower())] = res.data()
    module = path.stem.lower()
    lyt = [k[0] for k in resources if k[1] == "lyt"]
    if (module, "lyt") not in resources and len(lyt) == 1:
        module = lyt[0]
    return module, resources


def draw(report, path: Path, title: str) -> None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return
    g = report.geometry
    fig, ax = plt.subplots(figsize=(20, 20), dpi=100)
    for part in getattr(g["walk"], "geoms", [g["walk"]]):
        ax.fill(*part.exterior.xy, color="#c8c8c8", lw=0)
        for hole in part.interiors:
            ax.fill(*hole.xy, color="white", lw=0)
    for colour, key in (("red", "gaps"), ("orange", "slivers"), ("deepskyblue", "convex_corners")):
        for patch in g.get(key, []):
            for q in getattr(patch, "geoms", [patch]):
                ax.fill(*q.exterior.xy, color=colour, lw=0)
    for v in g["steep"]:
        ax.fill(v[:, 0], v[:, 1], color="purple", lw=0)
    for issue in report.validation.issues:
        d = issue.details
        if issue.code == "map.jka.walk.clearance" and "x" in d:
            ax.plot(d["x"], d["y"], marker="x", color="black" if issue.severity.value != "info" else "green", ms=12)
    ax.set_aspect("equal")
    ax.set_title(f"{title}  JKA walk readiness  {report.verdict}\nred gap < hull  orange sliver  blue convex corner (INFO)  purple steep  x clearance", fontsize=14)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("module")
    ap.add_argument("--out", default=None)
    ap.add_argument("--points")
    ap.add_argument("--exceptions")
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args(argv)
    path = Path(args.module)
    module, resources = load_archive(path)
    pts = tuple(tuple(p) for p in json.loads(Path(args.points).read_text(encoding="utf-8"))) if args.points else ()
    exc = tuple(tuple(e) for e in json.loads(Path(args.exceptions).read_text(encoding="utf-8"))) if args.exceptions else ()
    report = validate_jka_walk_readiness(JkaWalkReadinessRequest(module, resources, pts, exc, args.strict))
    out = Path(args.out) if args.out else path.with_suffix("").parent / f"{path.stem}_jka_walk"
    out.mkdir(parents=True, exist_ok=True)
    (out / "jka_walk_readiness.json").write_text(json.dumps(report.to_dict(), indent=1), encoding="utf-8")
    draw(report, out / "jka_walk_readiness_topdown.png", path.name)
    print(json.dumps({"module": module, "ready": report.ready, "verdict": report.verdict, "summary": report.summary}))
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
