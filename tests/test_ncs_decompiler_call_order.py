from __future__ import annotations

from pathlib import Path

import pytest
from pykotor.resource.formats.ncs import read_ncs

from src.core.scripting.ncs_decompiler import NcsDecompileUnsupported, decompile_ncs_source
from src.core.scripting.studio import ScriptDocument, ScriptingStudioService

FIXTURES = Path(__file__).parent / "fixtures" / "ncs_call_order"

# Compiled by TSLPatcher nwnnsscomp (Bioware layout: main first, user-call arguments
# pushed last-first). Each .nss is the recovered source that nwnnsscomp rebuilds
# byte-identically; source: DXQ_EnterHub(string sWaypoint, int nLink).
BIOWARE_SCRIPTS = ["dxt_to111_t1", "dxt_to111_t2", "dxt_to111_t3"]

# Compiled by Ghost's own compiler (PyKotor layout: main last, arguments pushed in
# declaration order); a nested user call inside an ACTION argument list.
PROBE = 'object Anchor() { return GetFirstPC(); }\nvoid main() { ExecuteScript("dxf_party_sel", Anchor()); }'

# Native K2 compilation of an integer helper with one parameter and two returns.
# Each return pops its value, then jumps to the shared parameter pop before RETN.
RETURN_CLEANUP = bytes.fromhex(
    "4e43532056312e30420000009d02031e0000000008200002030403000000011e00000000220101fffffff80004"
    "1b00fffffffc1d000000000c1b00fffffffc20000301fffffffc00041f000000002c0403000000020101fffffff40004"
    "1b00fffffffc1d00000000321b00fffffffc1d00000000060403000000010101fffffff400041b00fffffffc"
    "1d000000000c1b00fffffffc1b00fffffffc2000"
)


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


def test_native_k2_return_jumps_to_shared_parameter_cleanup() -> None:
    recovered = decompile_ncs_source(read_ncs(RETURN_CLEANUP), game="K2")
    assert recovered == (
        "int sub1(int nParam1);\n\n"
        "int StartingConditional() {\n"
        "    return sub1(1);\n"
        "}\n\n"
        "int sub1(int nParam1) {\n"
        "    if (nParam1) {\n"
        "        return 2;\n"
        "    }\n"
        "    return 1;\n"
        "}\n"
    )


def test_native_k2_return_rejects_jump_to_non_epilogue_cleanup() -> None:
    ncs = read_ncs(RETURN_CLEANUP)
    ncs.instructions[16].jump = ncs.instructions[23]
    with pytest.raises(NcsDecompileUnsupported):
        decompile_ncs_source(ncs, game="K2")
