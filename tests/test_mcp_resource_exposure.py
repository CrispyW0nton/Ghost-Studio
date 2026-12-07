from __future__ import annotations

import pathlib
import sys
import asyncio

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def test_mcp_exposes_concrete_resources_and_templates() -> None:
    from kotormcp import mcp_resources

    async def _load():
        return (
            await mcp_resources.list_resources(),
            await mcp_resources.list_resource_templates(),
        )

    resources, templates = asyncio.run(_load())

    assert any(row["uri"] == "kotor://docs/capabilities" for row in resources)
    assert any(
        row["uriTemplate"] == "kotor://k1/resource/{resref}.{ext}"
        for row in templates
    )
    assert any(
        row["uriTemplate"] == "kotor://ghostrigger/model/{resref}"
        for row in templates
    )
    assert all("{" not in row["uri"] for row in resources)


def test_ghostrigger_tools_compat_module_exports_scan_helpers() -> None:
    from kotormcp.tools import ghostrigger_tools

    for name in (
        "_resource_pair",
        "compare_model_pipelines",
        "inspect_mdl",
        "inspect_mdl_ghostrigger",
        "inspect_skinning",
        "validate_textures",
    ):
        assert callable(getattr(ghostrigger_tools, name))


def test_walkmesh_diagram_works_with_bundled_pykotor(monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    from pykotor.resource.formats.bwm import BWM, BWMFace, bytes_bwm
    from utility.common.geometry import SurfaceMaterial, Vector3

    from kotormcp.tools import walkmesh

    mesh = BWM()
    face = BWMFace(Vector3(0, 0, 0), Vector3(4, 0, 0), Vector3(4, 2, 0))
    face.material = SurfaceMaterial.DIRT
    face.trans1 = 7
    mesh.faces.append(face)
    resource = SimpleNamespace(data=bytes_bwm(mesh))
    lookups = []

    def get_resource(resref, restype):
        lookups.append((resref, restype))
        return resource if restype == "BWM" else None

    monkeypatch.setattr(walkmesh, "load_installation", lambda _game: SimpleNamespace(get_resource=get_resource))
    args = {"game": "k2", "resref": " Fixture.BWM "}
    text = asyncio.run(walkmesh.handle_walkmesh_validation_diagram(args))["text"]
    assert text.startswith("# stats: 1 faces, 1 walkable, 3 perimeter edges"), text
    assert lookups == [("fixture", "WOK"), ("fixture", "BWM")]
    assert "Transition 7" in text and "T" in text and "\x1b[" not in text

    colored = asyncio.run(walkmesh.handle_walkmesh_validation_diagram({**args, "use_color": True}))["text"]
    assert "\x1b[" in colored

    monkeypatch.setattr(walkmesh, "load_installation", lambda _game: SimpleNamespace(get_resource=lambda *_args: None))
    missing = asyncio.run(walkmesh.handle_walkmesh_validation_diagram(args))["text"]
    assert "fixture.wok/.bwm not found" in json.loads(missing)["error"]
