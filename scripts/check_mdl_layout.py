"""Check written MDL/MDX files with no PYTHONPATH set (any Python 3, standard library only).

    python scripts/check_mdl_layout.py <file.mdl | folder> [...]      (run from the Ghost-Studio folder; exit 1 on any problem)

Same check as the MCP tool kotor_check_mdl_mdx_layout: file header MDL/MDX sizes, the model header MDX size
(the engine's vertex buffer size), and every mesh's face indices, MDX range and element offsets.
`python -m kotormcp.tools.mdl_layout` needs GhostRigger's split import roots on the path, because the
kotormcp.tools package imports every tool; this entry loads mdl_layout.py on its own instead.
"""
import importlib.util
import sys
from pathlib import Path

_SOURCE = Path(__file__).resolve().parents[1] / "native/GhostRigger.Core.Automation/Python/src/kotormcp/tools/mdl_layout.py"
_spec = importlib.util.spec_from_file_location("ghost_mdl_layout", _SOURCE)
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

if __name__ == "__main__":
    raise SystemExit(_module.main(sys.argv[1:]))
