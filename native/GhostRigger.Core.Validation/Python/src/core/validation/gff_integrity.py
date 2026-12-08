"""GFF / DLG integrity gate for KOTOR I / II resources (Kotor Academy release + Override checks).

Why (Dec 8 2026): mod dialogue files reach releases through several hands (M4-78EP, TSLRCM, in-place edits). Two
failure classes cost playtests: a dialogue the engine refuses to load (Lt. Grenn, 202grenn.dlg: every click on the NPC
gives no conversation) and player-visible text in the wrong language (Russian lines left in the M4-78EP sources of
t3m4.dlg, lrn_form.dlg and 703KOR_dlg.erf). PyKotor is not a usable proxy for the engine here: it refuses the shipped
202grenn.dlg (a ResRef with a backslash) that the engine loads. This gate therefore reads the raw GFF V3.2 layout itself,
without PyKotor, and checks:

* ``structure`` every struct -> field index, field -> label index, field-data offset and length, list offset / length /
  struct index, and the CExoLocString sub-string sizes are inside their blocks; field types are known (0-17).
* ``links``     (DLG only) StartingList / RepliesList / EntriesList indices point at existing entries / replies.
* ``text``      inline CExoString / CExoLocString text holds no run of 4+ bytes in 0xC0-0xFF (cp1251 Cyrillic and
                similar non-English scripts; English, and the accents of French / German text, never make such runs).
                The strref (0xFFFFFFFF reads as 'яяяя' in cp1251) is not text and is skipped.

Optional: ``script_exists(name) -> bool`` resolves DLG conditional / action scripts; unresolved names are INFO only
(scripts that live in the module archive are normal). Callers supply bytes; nothing is written.
"""
from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from typing import Callable, Optional

SIMPLE_TYPES = {0, 1, 2, 3, 4, 5, 8}
COMPLEX_TYPES = {6, 7, 9, 10, 11, 12, 13, 16, 17}
FIXED_SIZES = {6: 8, 7: 8, 9: 8, 16: 16, 17: 12}
_NON_LATIN_RUN = re.compile(rb"[\xc0-\xff]{4,}")


@dataclass
class GffIntegrityReport:
    name: str
    file_type: str = ""
    size: int = 0
    counts: dict = field(default_factory=dict)
    structure_errors: list = field(default_factory=list)
    link_errors: list = field(default_factory=list)
    foreign_text: list = field(default_factory=list)
    unresolved_scripts: list = field(default_factory=list)
    dlg: dict = field(default_factory=dict)

    @property
    def verdict(self) -> dict:
        return {"structure": "PASS" if not self.structure_errors else "FAIL",
                "links": "PASS" if not self.link_errors else "FAIL",
                "text": "PASS" if not self.foreign_text else "FAIL"}

    @property
    def ok(self) -> bool:
        return all(v == "PASS" for v in self.verdict.values())

    def to_dict(self, cap: int = 50) -> dict:
        return {"name": self.name, "file_type": self.file_type, "size": self.size, "verdict": self.verdict,
                "ok": self.ok, "counts": self.counts, "dlg": self.dlg,
                "structure_errors": self.structure_errors[:cap], "structure_error_count": len(self.structure_errors),
                "link_errors": self.link_errors[:cap], "link_error_count": len(self.link_errors),
                "foreign_text": self.foreign_text[:cap], "foreign_text_count": len(self.foreign_text),
                "unresolved_scripts": self.unresolved_scripts[:cap]}


class _Gff:
    """Bounds-checked raw reader for one GFF V3.2 buffer (no PyKotor)."""

    def __init__(self, data: bytes, report: GffIntegrityReport):
        self.b, self.r = data, report
        err = report.structure_errors
        if len(data) < 56:
            err.append("file shorter than the 56-byte GFF header")
            self.ok = False
            return
        report.file_type = data[:4].decode("latin-1").strip()
        if data[4:8] != b"V3.2":
            err.append(f"version {data[4:8]!r}, expected b'V3.2'")
        (self.so, self.sc, self.fo, self.fc, self.lo, self.lc, self.do, self.ds,
         self.fio, self.fis, self.lio, self.lis) = struct.unpack_from("<12I", data, 8)
        report.counts = {"structs": self.sc, "fields": self.fc, "labels": self.lc, "field_data": self.ds,
                         "field_indices": self.fis, "list_indices": self.lis}
        self.ok = True
        for name, off, size in (("struct", self.so, self.sc * 12), ("field", self.fo, self.fc * 12),
                                ("label", self.lo, self.lc * 16), ("field data", self.do, self.ds),
                                ("field index", self.fio, self.fis), ("list index", self.lio, self.lis)):
            if off + size > len(data):
                err.append(f"{name} block [{off}, {off + size}) runs past the end of the file ({len(data)} bytes)")
                self.ok = False

    def label(self, li: int) -> str:
        return self.b[self.lo + 16 * li: self.lo + 16 * li + 16].split(b"\0", 1)[0].decode("latin-1")

    def check(self) -> None:
        b, err = self.b, self.r.structure_errors
        for i in range(self.sc):
            _t, d, n = struct.unpack_from("<iII", b, self.so + 12 * i)
            if n == 1 and d >= self.fc:
                err.append(f"struct {i}: field {d} >= field count {self.fc}")
            elif n > 1:
                if d + 4 * n > self.fis:
                    err.append(f"struct {i}: {n} field indices at {d} run past the field index block")
                    continue
                for k in range(n):
                    fi = struct.unpack_from("<I", b, self.fio + d + 4 * k)[0]
                    if fi >= self.fc:
                        err.append(f"struct {i}: field index {fi} >= field count {self.fc}")
        for i in range(self.fc):
            t, li, v = struct.unpack_from("<3I", b, self.fo + 12 * i)
            if li >= self.lc:
                err.append(f"field {i}: label {li} >= label count {self.lc}")
                continue
            if t in SIMPLE_TYPES:
                continue
            lab = self.label(li)
            if t in COMPLEX_TYPES:
                if v >= self.ds:
                    err.append(f"field {i} {lab} (type {t}): data offset {v} >= field data size {self.ds}")
                    continue
                p = self.do + v
                if t == 11:
                    length = 1 + b[p]
                elif t in (10, 12, 13):
                    if v + 4 > self.ds:
                        err.append(f"field {i} {lab} (type {t}): length word past field data")
                        continue
                    length = 4 + struct.unpack_from("<I", b, p)[0]
                else:
                    length = FIXED_SIZES[t]
                if v + length > self.ds:
                    err.append(f"field {i} {lab} (type {t}): data [{v}, {v + length}) past field data size {self.ds}")
                    continue
                if t == 12:
                    self._check_locstring(i, lab, p, length)
            elif t == 14:
                if v >= self.sc:
                    err.append(f"field {i} {lab}: struct {v} >= struct count {self.sc}")
            elif t == 15:
                if v + 4 > self.lis:
                    err.append(f"field {i} {lab}: list offset {v} past the list index block")
                    continue
                n = struct.unpack_from("<I", b, self.lio + v)[0]
                if v + 4 + 4 * n > self.lis:
                    err.append(f"field {i} {lab}: list of {n} runs past the list index block")
                    continue
                for k in range(n):
                    si = struct.unpack_from("<I", b, self.lio + v + 4 + 4 * k)[0]
                    if si >= self.sc:
                        err.append(f"field {i} {lab}: list item struct {si} >= struct count {self.sc}")
            else:
                err.append(f"field {i} {lab}: unknown field type {t}")

    def _check_locstring(self, i: int, lab: str, p: int, length: int) -> None:
        b, end = self.b, p + length
        if length < 12:
            self.r.structure_errors.append(f"field {i} {lab}: CExoLocString shorter than its 12-byte header")
            return
        count = struct.unpack_from("<I", b, p + 8)[0]
        q = p + 12
        for _ in range(count):
            if q + 8 > end:
                self.r.structure_errors.append(f"field {i} {lab}: CExoLocString sub-string header past its size")
                return
            n = struct.unpack_from("<I", b, q + 4)[0]
            q += 8 + n
            if q > end:
                self.r.structure_errors.append(f"field {i} {lab}: CExoLocString sub-string text past its size")
                return

    # ── decoded access (only after check() passed) ──────────────────────────────

    def fields_of(self, si: int) -> dict:
        _t, d, n = struct.unpack_from("<iII", self.b, self.so + 12 * si)
        idx = [d] if n == 1 else [struct.unpack_from("<I", self.b, self.fio + d + 4 * k)[0] for k in range(n)]
        out = {}
        for fi in idx:
            t, li, v = struct.unpack_from("<3I", self.b, self.fo + 12 * fi)
            out[self.label(li)] = (t, v, fi)
        return out

    def value(self, t: int, v: int):
        b = self.b
        if t == 11:
            p = self.do + v
            return b[p + 1: p + 1 + b[p]].decode("latin-1")
        if t == 15:
            n = struct.unpack_from("<I", b, self.lio + v)[0]
            return [struct.unpack_from("<I", b, self.lio + v + 4 + 4 * k)[0] for k in range(n)]
        return v

    def text_fields(self):
        """Yield (field index, label, inline text bytes) for CExoString / CExoLocString sub-strings (strref skipped)."""
        b, seen = self.b, set()
        for i in range(self.fc):
            t, li, v = struct.unpack_from("<3I", b, self.fo + 12 * i)
            if t not in (10, 12) or v in seen:
                continue
            seen.add(v)
            p = self.do + v
            n = struct.unpack_from("<I", b, p)[0]
            if t == 10:
                yield i, self.label(li), b[p + 4: p + 4 + n]
                continue
            count, q = struct.unpack_from("<I", b, p + 8)[0], p + 12  # size, strref, count, then sub-strings
            for _ in range(count):
                m = struct.unpack_from("<I", b, q + 4)[0]
                yield i, self.label(li), b[q + 8: q + 8 + m]
                q += 8 + m


def _dlg_checks(g: _Gff, report: GffIntegrityReport, script_exists: Optional[Callable[[str], bool]]) -> None:
    root = g.fields_of(0)

    def lst(fields: dict, name: str) -> list:
        t, v, _ = fields.get(name, (None, 0, 0))
        return g.value(15, v) if t == 15 else []

    entries, replies, starts = lst(root, "EntryList"), lst(root, "ReplyList"), lst(root, "StartingList")
    report.dlg = {"entries": len(entries), "replies": len(replies), "starts": len(starts), "unconditional_starts": 0}
    scripts: set[str] = set()

    def resref(fields: dict, name: str) -> str:
        t, v, _ = fields.get(name, (None, 0, 0))
        return g.value(11, v) if t == 11 else ""

    def link(fields: dict, where: str, target_len: int, target: str) -> None:
        t, v, _ = fields.get("Index", (None, 0, 0))
        if t is None:
            report.link_errors.append(f"{where}: no Index field")
        elif v >= target_len:
            report.link_errors.append(f"{where}: Index {v} >= {target} count {target_len}")
        for key in ("Active", "Active2"):
            if resref(fields, key):
                scripts.add(resref(fields, key).lower())

    for n, si in enumerate(starts):
        f = g.fields_of(si)
        link(f, f"StartingList[{n}]", len(entries), "entry")
        if not resref(f, "Active"):
            report.dlg["unconditional_starts"] += 1
    for kind, nodes, sub, target_len, target in (("EntryList", entries, "RepliesList", len(replies), "reply"),
                                                 ("ReplyList", replies, "EntriesList", len(entries), "entry")):
        for n, si in enumerate(nodes):
            f = g.fields_of(si)
            for key in ("Script", "Script2"):
                if resref(f, key):
                    scripts.add(resref(f, key).lower())
            for k, li in enumerate(lst(f, sub)):
                link(g.fields_of(li), f"{kind}[{n}].{sub}[{k}]", target_len, target)
    for key in ("EndConversation", "EndConverAbort"):
        if resref(root, key):
            scripts.add(resref(root, key).lower())
    report.dlg["scripts"] = len(scripts)
    if script_exists is not None:
        report.unresolved_scripts = sorted(s for s in scripts if not script_exists(s))


def validate_gff_bytes(data: bytes, name: str = "", *,
                       script_exists: Optional[Callable[[str], bool]] = None,
                       check_text: bool = True) -> GffIntegrityReport:
    """Run the structure, DLG link and text checks on one GFF buffer."""
    report = GffIntegrityReport(name=name, size=len(data))
    g = _Gff(bytes(data), report)
    if not g.ok:
        return report
    g.check()
    if report.structure_errors:
        return report
    if report.file_type.upper() == "DLG":
        _dlg_checks(g, report, script_exists)
    if check_text:
        for i, lab, text in g.text_fields():
            if _NON_LATIN_RUN.search(text):
                report.foreign_text.append({"field": i, "label": lab,
                                            "text": text.decode("cp1251", "replace")[:120]})
    return report


def validate_tlk_bytes(data: bytes, name: str = "", *, check_text: bool = True) -> GffIntegrityReport:
    """Release text gate for a TLK V3.0 talk table: entry table and string ranges in bounds, and no non-English
    (cp1251 Cyrillic) runs in any string. Foreign-text items carry the strref in ``field``."""
    b = bytes(data)
    report = GffIntegrityReport(name=name, size=len(b), file_type=b[:4].decode("latin-1").strip())
    err = report.structure_errors
    if len(b) < 20 or b[:8] != b"TLK V3.0":
        err.append(f"header {b[:8]!r}, expected b'TLK V3.0'")
        return report
    lang, count, strings_at = struct.unpack_from("<III", b, 8)
    report.counts = {"language": lang, "strings": count}
    if 20 + 40 * count > len(b) or strings_at > len(b):
        err.append(f"entry table of {count} or string block at {strings_at} runs past the end of the file")
        return report
    for i in range(count):
        off, size = struct.unpack_from("<II", b, 20 + 40 * i + 28)
        if not size:
            continue
        start = strings_at + off
        if start + size > len(b):
            err.append(f"strref {i}: text [{start}, {start + size}) past the end of the file")
            continue
        if check_text and _NON_LATIN_RUN.search(b[start:start + size]):
            report.foreign_text.append({"field": i, "label": "strref",
                                        "text": b[start:start + size].decode("cp1251", "replace")[:120]})
    return report


__all__ = ["GffIntegrityReport", "validate_gff_bytes", "validate_tlk_bytes"]
