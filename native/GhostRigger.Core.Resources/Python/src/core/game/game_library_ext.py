"""
KotOR Game Library – Extended Resource Type Support
Full resource-type registry with correct IDs for KotOR 1 & 2.
Adds 2DA listing/reading, TLK dialog strings, and GFF support.
"""

import struct
import os
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Complete KotOR Resource Type Registry
# Source: KotOR modding community docs + nwn/kotor source analysis
# ─────────────────────────────────────────────────────────────────────────────

# Wire IDs used by both KotOR campaigns.
RES_BMP   = 1
RES_TGA   = 3
RES_WAV   = 4
RES_PLT   = 6
RES_INI   = 7
RES_TXT   = 10
RES_MDL   = 2002
RES_MDX   = 3008
RES_TPC   = 3007
RES_UTC   = 2027
RES_UTI   = 2025
RES_UTS   = 2035
RES_UTT   = 2032
RES_UTW   = 2058
RES_UTD   = 2042
RES_UTP   = 2044
RES_DLG   = 2029
RES_2DA   = 2017
RES_UTM   = 2051
RES_IFO   = 2014
RES_ARE   = 2012
RES_GFF   = 2037
RES_FAC   = 2038
RES_BIC   = 2015
RES_WOK   = 2016
RES_TLK   = 2018
RES_JRL   = 2056
RES_SAV   = 2057
RES_UTR   = 20005
RES_UTE   = 2040
RES_NCS   = 2010
RES_NDB   = 2064
RES_PTM   = 2065
RES_PTT   = 2066
RES_SSF   = 2060
RES_TXI   = 2022
RES_GIT   = 2023
RES_LYT   = 3000
RES_VIS   = 3001
RES_ERF   = 9997

# Legacy public values, kept separate from the archive registry.
RES_MDL_K2 = 3008
RES_MDX_K2 = 3008

# Extension map (type ID → file extension)
RES_EXT = {
    RES_TGA:    '.tga',
    RES_WAV:    '.wav',
    RES_TPC:    '.tpc',
    RES_MDL:    '.mdl',
    RES_MDX:    '.mdx',
    RES_2DA:    '.2da',
    RES_UTC:    '.utc',
    RES_UTI:    '.uti',
    RES_UTS:    '.uts',
    RES_UTD:    '.utd',
    RES_UTP:    '.utp',
    RES_DLG:    '.dlg',
    RES_IFO:    '.ifo',
    RES_ARE:    '.are',
    RES_FAC:    '.fac',
    RES_WOK:    '.wok',
    RES_TLK:    '.tlk',
    RES_JRL:    '.jrl',
    RES_NCS:    '.ncs',
    RES_NDB:    '.ndb',
    RES_SSF:    '.ssf',
    RES_UTM:    '.utm',
    RES_UTR:    '.utr',
    RES_UTE:    '.ute',
    RES_UTT:    '.utt',
    RES_UTW:    '.utw',
    RES_PTM:    '.ptm',
    RES_PTT:    '.ptt',
    RES_PLT:    '.plt',
    RES_INI:    '.ini',
    RES_TXT:    '.txt',
    RES_BIC:    '.bic',
    RES_GFF:    '.gff',
    RES_SAV:    '.sav',
    RES_TXI:    '.txi',
    RES_GIT:    '.git',
    RES_LYT:    '.lyt',
    RES_VIS:    '.vis',
    RES_ERF:    '.erf',
}

# Human-readable type names
RES_NAMES = {
    RES_TGA:    'TGA Texture',
    RES_TPC:    'TPC Texture',
    RES_MDL:    'Binary MDL',
    RES_MDX:    'MDX Vertex Data',
    RES_2DA:    '2DA Table',
    RES_UTC:    'Creature Template',
    RES_UTI:    'Item Template',
    RES_UTS:    'Sound Template',
    RES_UTD:    'Door Template',
    RES_UTP:    'Placeable Template',
    RES_DLG:    'Dialog',
    RES_IFO:    'Module Info',
    RES_ARE:    'Area',
    RES_FAC:    'Faction',
    RES_WOK:    'Walkmesh',
    RES_TLK:    'Talk Table',
    RES_JRL:    'Journal',
    RES_NCS:    'Compiled Script',
    RES_SSF:    'Sound Set',
    RES_UTM:    'Merchant',
    RES_UTR:    'Random Encounter',
    RES_UTE:    'Encounter',
    RES_UTT:    'Trigger',
    RES_UTW:    'Waypoint',
    RES_WAV:    'WAV Audio',
    RES_TXI:    'Texture Info',
    RES_GIT:    'Area Instances',
    RES_LYT:    'Layout',
    RES_VIS:    'Visibility',
}


def res_type_name(res_type: int) -> str:
    """Get human-readable name for a resource type ID."""
    return RES_NAMES.get(res_type, f'0x{res_type:04X}')


def res_type_ext(res_type: int) -> str:
    """Get file extension for a resource type ID."""
    return RES_EXT.get(res_type, f'.{res_type:04x}')


# ─────────────────────────────────────────────────────────────────────────────
# TLK Talk Table Reader
# ─────────────────────────────────────────────────────────────────────────────

class TLKReader:
    """
    Read KotOR dialog.tlk – the main string table.
    All in-game text references (StrRef integers) resolve through this file.
    """

    def __init__(self, tlk_path: str):
        self.path = tlk_path
        self._strings: List[str] = []
        self._loaded = False

    def load(self):
        if self._loaded:
            return
        try:
            with open(self.path, 'rb') as f:
                data = f.read()
            self._parse(data)
            self._loaded = True
        except Exception as e:
            log.warning(f"TLK load error {self.path}: {e}")

    def _parse(self, data: bytes):
        sig = data[:4]
        if sig not in (b'TLK ', b'TLK\x20'):
            log.warning(f"Not a valid TLK file: {sig!r}")
            return

        # TLK V3 header
        lang_id     = struct.unpack_from('<I', data, 8)[0]
        str_count   = struct.unpack_from('<I', data, 12)[0]
        str_off     = struct.unpack_from('<I', data, 16)[0]

        # String data table entries (40 bytes each)
        self._strings = [''] * str_count
        ENTRY_SIZE = 40
        for i in range(str_count):
            entry_off = 20 + i * ENTRY_SIZE
            if entry_off + ENTRY_SIZE > len(data):
                break
            flags     = struct.unpack_from('<I', data, entry_off)[0]
            # sound_res = data[entry_off+4:entry_off+20].rstrip(b'\x00').decode('ascii','r')
            vol       = struct.unpack_from('<I', data, entry_off+20)[0]
            pitch     = struct.unpack_from('<I', data, entry_off+24)[0]
            text_off  = struct.unpack_from('<I', data, entry_off+28)[0]
            text_len  = struct.unpack_from('<I', data, entry_off+32)[0]

            if flags & 0x01:  # has text
                abs_off = str_off + text_off
                if abs_off + text_len <= len(data):
                    raw = data[abs_off:abs_off+text_len]
                    try:
                        self._strings[i] = raw.decode('utf-8', errors='replace')
                    except Exception:
                        self._strings[i] = raw.decode('latin-1', errors='replace')

    def get(self, strref: int, default: str = '') -> str:
        """Get string by StrRef integer index."""
        if not self._loaded:
            self.load()
        if 0 <= strref < len(self._strings):
            return self._strings[strref] or default
        return default

    def __len__(self) -> int:
        if not self._loaded:
            self.load()
        return len(self._strings)

    def __repr__(self) -> str:
        return f"TLKReader({len(self._strings)} strings)"


# ─────────────────────────────────────────────────────────────────────────────
# GFF Reader (Generic File Format)
# ─────────────────────────────────────────────────────────────────────────────

class GFFReader:
    """
    Minimal GFF reader for KotOR GFF V3.2 files.
    Handles: UTC (creatures), UTI (items), DLG (dialogs), ARE (areas), etc.

    Returns a nested dict structure matching the GFF field hierarchy.
    """

    # GFF field types
    FIELD_TYPES = {
        0: 'BYTE', 1: 'CHAR', 2: 'WORD', 3: 'SHORT',
        4: 'DWORD', 5: 'INT', 6: 'DWORD64', 7: 'INT64',
        8: 'FLOAT', 9: 'DOUBLE', 10: 'CExoString',
        11: 'ResRef', 12: 'CExoLocString', 13: 'VOID',
        14: 'Struct', 15: 'List', 16: 'Vector4', 17: 'Vector3',
    }

    @classmethod
    def from_bytes(cls, data: bytes) -> Optional[Dict]:
        """Parse GFF bytes and return a nested dict."""
        if len(data) < 56:
            return None
        sig = data[:4].decode('ascii', errors='replace').strip()
        ver = data[4:8].decode('ascii', errors='replace').strip()
        if ver not in ('V3.2', 'V3.3'):
            return None

        reader = cls()
        return reader._parse(data)

    def _parse(self, data: bytes) -> Optional[Dict]:
        try:
            # GFF header (56 bytes)
            struct_off   = struct.unpack_from('<I', data,  8)[0]
            struct_count = struct.unpack_from('<I', data, 12)[0]
            field_off    = struct.unpack_from('<I', data, 16)[0]
            field_count  = struct.unpack_from('<I', data, 20)[0]
            label_off    = struct.unpack_from('<I', data, 24)[0]
            label_count  = struct.unpack_from('<I', data, 28)[0]
            fdata_off    = struct.unpack_from('<I', data, 32)[0]
            fdata_size   = struct.unpack_from('<I', data, 36)[0]
            findx_off    = struct.unpack_from('<I', data, 40)[0]
            findx_cnt    = struct.unpack_from('<I', data, 44)[0]
            listindx_off = struct.unpack_from('<I', data, 48)[0]
            listindx_cnt = struct.unpack_from('<I', data, 52)[0]

            # Read labels
            labels = []
            for i in range(label_count):
                lo = label_off + i * 16
                lbl = data[lo:lo+16].rstrip(b'\x00').decode('ascii', errors='replace')
                labels.append(lbl)

            # Read top-level struct (index 0)
            return self._read_struct(data, 0,
                struct_off, struct_count,
                field_off, field_count,
                labels, fdata_off, findx_off, listindx_off)
        except Exception as e:
            log.debug(f"GFF parse error: {e}")
            return None

    def _read_struct(self, data, struct_idx,
                     struct_off, struct_count,
                     field_off, field_count,
                     labels, fdata_off, findx_off, listindx_off) -> Dict:
        so = struct_off + struct_idx * 12
        struct_type  = struct.unpack_from('<I', data, so)[0]
        field_idx    = struct.unpack_from('<I', data, so+4)[0]
        field_count_ = struct.unpack_from('<I', data, so+8)[0]

        result = {'_type': struct_type}

        if field_count_ == 0:
            return result
        elif field_count_ == 1:
            field_indices = [field_idx]
        else:
            # field_idx points into field-indices array
            fi_off = findx_off + field_idx
            field_indices = list(struct.unpack_from(
                f'<{field_count_}I', data, fi_off))

        for fi in field_indices:
            fo = field_off + fi * 12
            ftype  = struct.unpack_from('<I', data, fo)[0]
            label_idx = struct.unpack_from('<I', data, fo+4)[0]
            fval   = struct.unpack_from('<I', data, fo+8)[0]

            label = labels[label_idx] if label_idx < len(labels) else f'field_{label_idx}'

            try:
                value = self._read_field(data, ftype, fval,
                                         struct_off, struct_count,
                                         field_off, field_count,
                                         labels, fdata_off, findx_off,
                                         listindx_off)
                result[label] = value
            except Exception:
                result[label] = None

        return result

    def _read_field(self, data, ftype, fval,
                    struct_off, struct_count,
                    field_off, field_count,
                    labels, fdata_off, findx_off, listindx_off):
        if ftype == 0:   return fval & 0xFF          # BYTE
        elif ftype == 1: return struct.unpack('<b', struct.pack('<B', fval&0xFF))[0]  # CHAR
        elif ftype == 2: return fval & 0xFFFF         # WORD
        elif ftype == 3: return struct.unpack('<h', struct.pack('<H', fval&0xFFFF))[0]  # SHORT
        elif ftype == 4: return fval                   # DWORD
        elif ftype == 5: return struct.unpack('<i', struct.pack('<I', fval))[0]   # INT
        elif ftype == 8: return struct.unpack('<f', struct.pack('<I', fval))[0]   # FLOAT
        elif ftype == 6:  # DWORD64
            raw = data[fdata_off+fval:fdata_off+fval+8]
            return struct.unpack('<Q', raw)[0] if len(raw) >= 8 else 0
        elif ftype == 7:  # INT64
            raw = data[fdata_off+fval:fdata_off+fval+8]
            return struct.unpack('<q', raw)[0] if len(raw) >= 8 else 0
        elif ftype == 9:  # DOUBLE
            raw = data[fdata_off+fval:fdata_off+fval+8]
            return struct.unpack('<d', raw)[0] if len(raw) >= 8 else 0.0
        elif ftype == 10:  # CExoString
            off = fdata_off + fval
            sz = struct.unpack_from('<I', data, off)[0]
            return data[off+4:off+4+sz].decode('latin-1', errors='replace')
        elif ftype == 11:  # ResRef
            off = fdata_off + fval
            sz = data[off]
            return data[off+1:off+1+sz].decode('ascii', errors='replace')
        elif ftype == 12:  # CExoLocString
            off = fdata_off + fval
            total_sz = struct.unpack_from('<I', data, off)[0]
            str_ref  = struct.unpack_from('<I', data, off+4)[0]
            str_cnt  = struct.unpack_from('<I', data, off+8)[0]
            result = {'strref': str_ref, 'strings': {}}
            p = off + 12
            for _ in range(str_cnt):
                lang_id = struct.unpack_from('<I', data, p)[0]; p+=4
                s_len   = struct.unpack_from('<I', data, p)[0]; p+=4
                s_text  = data[p:p+s_len].decode('latin-1', errors='replace'); p+=s_len
                result['strings'][lang_id] = s_text
            return result
        elif ftype == 13:  # VOID (raw bytes)
            off = fdata_off + fval
            sz = struct.unpack_from('<I', data, off)[0]
            return data[off+4:off+4+sz]
        elif ftype == 14:  # Struct
            return self._read_struct(data, fval,
                struct_off, struct_count,
                field_off, field_count,
                labels, fdata_off, findx_off, listindx_off)
        elif ftype == 15:  # List
            li_off = listindx_off + fval
            list_size = struct.unpack_from('<I', data, li_off)[0]
            items = []
            for j in range(list_size):
                sidx = struct.unpack_from('<I', data, li_off+4+j*4)[0]
                items.append(self._read_struct(data, sidx,
                    struct_off, struct_count,
                    field_off, field_count,
                    labels, fdata_off, findx_off, listindx_off))
            return items
        elif ftype == 16:  # Vector4
            raw = data[fdata_off+fval:fdata_off+fval+16]
            if len(raw) < 16:
                return {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 0.0}
            x, y, z, w = struct.unpack('<ffff', raw)
            return {'x': x, 'y': y, 'z': z, 'w': w}
        elif ftype == 17:  # Vector3
            raw = data[fdata_off+fval:fdata_off+fval+12]
            if len(raw) < 12:
                return {'x': 0.0, 'y': 0.0, 'z': 0.0}
            x, y, z = struct.unpack('<fff', raw)
            return {'x': x, 'y': y, 'z': z}
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Convenience functions
# ─────────────────────────────────────────────────────────────────────────────

def read_2da_from_library(library, name: str, game: str = "K1") -> Optional['TwoDA']:
    """Convenience wrapper: get a 2DA by name from a GameLibrary."""
    from ..templates.twoda import TwoDA
    reader = library._k1_key if game == "K1" else library._k2_key
    if reader is None:
        return None
    e = reader.get(name.lower(), RES_2DA)
    if e is None:
        return None
    try:
        raw = e.read()
        return TwoDA.from_bytes(raw, name=name.lower())
    except Exception as ex:
        log.warning(f"Failed to read 2DA {name!r}: {ex}")
        return None


def read_gff_from_library(library, resref: str, res_type: int,
                           game: str = "K1") -> Optional[Dict]:
    """Read and parse a GFF resource."""
    reader = library._k1_key if game == "K1" else library._k2_key
    if reader is None:
        return None
    e = reader.get(resref.lower(), res_type)
    if e is None:
        return None
    try:
        raw = e.read()
        return GFFReader.from_bytes(raw)
    except Exception as ex:
        log.warning(f"Failed to read GFF {resref!r}: {ex}")
        return None


def list_all_resources(library, game: str = "K1") -> Dict[int, List[str]]:
    """List all resources grouped by type."""
    reader = library._k1_key if game == "K1" else library._k2_key
    if reader is None:
        return {}

    result: Dict[int, List[str]] = {}
    for key, entry in reader._resources.items():
        t = entry.res_type
        if t not in result:
            result[t] = []
        result[t].append(entry.resref.lower())

    # Sort each list
    for t in result:
        result[t].sort()
    return result
