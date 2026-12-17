from __future__ import annotations

from pathlib import Path

import pytest
from pykotor.resource.formats.ncs import read_ncs

from src.core.scripting.ncs_decompiler import decompile_ncs_source
from src.core.scripting.studio import ScriptDocument, ScriptingStudioService

FIXTURES = Path(__file__).parent / "fixtures" / "ncs_call_order"

# Compiled by TSLPatcher nwnnsscomp (Bioware layout: main first, user-call arguments
# pushed last-first). Each .nss is the recovered source that nwnnsscomp rebuilds
# byte-identically; source: DXQ_EnterHub(string sWaypoint, int nLink).
BIOWARE_SCRIPTS = ["dxt_to111_t1", "dxt_to111_t2", "dxt_to111_t3"]

# Compiled by Ghost's own compiler (PyKotor layout: main last, arguments pushed in
# declaration order); a nested user call inside an ACTION argument list.
PROBE = 'object Anchor() { return GetFirstPC(); }\nvoid main() { ExecuteScript("dxf_party_sel", Anchor()); }'


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


@pytest.mark.parametrize("resref", BIOWARE_SCRIPTS)
def test_bioware_user_call_arguments_keep_declaration_order(resref: str) -> None:
    ncs = read_ncs((FIXTURES / f"{resref}.ncs").read_bytes())
    recovered = decompile_ncs_source(ncs, game="K2")
    assert "void sub1(string sParam1, int nParam2)" in recovered
    assert recovered == _text(FIXTURES / f"{resref}.nss")


@pytest.mark.parametrize("source", [PROBE, _text(FIXTURES / "dxt_to111_t1.nss")], ids=["probe", "mixed_args"])
def test_pykotor_compiled_user_calls_round_trip_exactly(source: str) -> None:
    service = ScriptingStudioService()
    compiled = service.compile_script(ScriptDocument(resref="call_order", game="K2", source=source))
    assert compiled.ok and compiled.ncs_bytes
    document, _ = service.decompile_ncs(compiled.ncs_bytes, game="K2", resref="call_order")
    assert document.recovered_source_exact, document.recovery_error
