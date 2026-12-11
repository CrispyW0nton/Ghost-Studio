"""Let PyKotor read shipped KOTOR GFF files that the games themselves load.

PyKotor 2.3.1 aborts a whole GFF read in two cases where the game does not:

1. A LocalizedString substring with a language id PyKotor has no encoding for
   (``ValueError: No encoding defined for language: UNSET``). KotOR Tool and other
   editors leave such substrings in names and descriptions; the game reads only its
   own language and ignores the rest. Seen in many modded ``.uti`` items.
2. A ResRef field holding a character from PyKotor's Windows-filename blacklist
   (``<>:"/\|?*``), e.g. a ``\`` in a field of the TSLRCM ``202grenn.dlg``. The game
   stores ResRefs as raw bytes and does not validate them.

``ensure_pykotor_read_fix`` makes (1) decode an unknown language as cp1252, the
encoding of the English games, and makes the GFF reader keep the text of a ResRef
that fails (2) instead of raising. Known languages, valid ResRefs and every writer
are unchanged. The fix is idempotent and applied when this package is imported.
"""

from __future__ import annotations

FALLBACK_ENCODING = "cp1252"
_MARK = "_ghost_read_fix"


def _lenient_resref(resref_cls):
    def make(text: str):
        try:
            return resref_cls(text)
        except (resref_cls.InvalidFormatError, resref_cls.InvalidEncodingError):
            value = str(text).strip()[: resref_cls.MAX_LENGTH]
            instance = str.__new__(resref_cls, value)
            instance._value = value
            return instance

    setattr(make, _MARK, True)
    return make


def ensure_pykotor_read_fix() -> bool:
    """Apply both read fixes once; return True if PyKotor is present."""
    try:
        from pykotor.common.language import Language
        from pykotor.resource.formats.gff import io_gff
    except ImportError:
        return False

    original = Language.get_encoding
    if not getattr(original, _MARK, False):

        def get_encoding(self):  # noqa: ANN001 - mirrors PyKotor's signature
            try:
                return original(self)
            except ValueError:
                return FALLBACK_ENCODING

        setattr(get_encoding, _MARK, True)
        get_encoding.__doc__ = original.__doc__
        Language.get_encoding = get_encoding

    # io_gff uses its module-level ``ResRef`` only to build ResRef field values while reading.
    if not getattr(io_gff.ResRef, _MARK, False):
        io_gff.ResRef = _lenient_resref(io_gff.ResRef)
    return True
