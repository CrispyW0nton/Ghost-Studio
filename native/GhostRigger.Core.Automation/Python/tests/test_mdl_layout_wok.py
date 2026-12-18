"""kotor_check_mdl_mdx_layout on an explicitly named .wok: checked as a raw BWM, not misread as an MDL."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
for rel in ("native/GhostRigger.Core.Automation/Python/src", "native/GhostRigger.Core.Validation/Python",
            "native/GhostRigger.Core.Resources/Python", "native/GhostRigger.Core.Math/Python", "."):
    p = str((REPO / rel).resolve())
    if p not in sys.path:
        sys.path.insert(0, p)


def _square_wok(path: Path) -> Path:
    from src.core.modules.module_format import WOKData, WOKFace

    wok = WOKData(name=path.stem, verts=[(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (2.0, 2.0, 0.0), (0.0, 2.0, 0.0)],
                  faces=[WOKFace(0, 1, 2, 4), WOKFace(0, 2, 3, 4)])
    path.write_bytes(wok.to_bytes())
    return path


def test_valid_wok_passes_as_wok(tmp_path: Path) -> None:
    from kotormcp.tools.mdl_layout import check_paths

    r = check_paths([str(_square_wok(tmp_path / "grsquare.wok"))])
    row = r["models"][0]
    assert row["kind"] == "wok" and row["mdx"] is None
    assert row["ok"] is True, row["problems"]
    assert r["failed"] == 0


def test_truncated_wok_reports_problems(tmp_path: Path) -> None:
    from kotormcp.tools.mdl_layout import check_paths

    good = _square_wok(tmp_path / "grsquare.wok").read_bytes()
    bad = tmp_path / "grbroken.wok"
    bad.write_bytes(good[: len(good) // 2])
    r = check_paths([str(bad)])
    row = r["models"][0]
    assert row["kind"] == "wok"
    assert row["ok"] is False and row["problems"]
    assert r["failed"] == 1
