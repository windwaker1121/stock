"""Strict decoder for one narrow legacy single-text archive format.

The legacy helper produced ``base64(serialize(text))`` using Python's
standard object-serialization format for a single built-in ``str``.  This
module does NOT deserialize that format and does not execute, import, or
look up anything.  It parses a tiny fixed byte grammar directly and rejects
every other byte sequence.

Accepted grammar (after strict canonical base64 decoding):

    Protocol 2 / 3:
        80 PP  58 <u32 LE n> <n UTF-8 bytes>  71 00  2E

    Protocol 4 / 5:
        80 PP  [95 <u64 LE f>]  U <n UTF-8 bytes>  94  2E
        where U is one of
            8C <u8 n> | 58 <u32 LE n> | 8D <u64 LE n>
        and f, when the optional single frame header is present, must equal
        the number of bytes that follow the 9-byte frame header (through
        and including the final 2E).

Nothing may precede, follow, or be interleaved with these elements.
"""

import base64
import struct

__all__ = ["ArchiveError", "decode_legacy_string"]

# Fixed limits; intentionally not caller-configurable.
_MAX_ENCODED_BYTES = 16 * 1024 * 1024
_MAX_TEXT_BYTES = 8 * 1024 * 1024
_MAX_DECODED_BYTES = _MAX_TEXT_BYTES + 32

# Opcode bytes of the accepted subset.
_PROTO = 0x80
_FRAME = 0x95
_BINUNICODE = 0x58
_SHORT_BINUNICODE = 0x8C
_BINUNICODE8 = 0x8D
_BINPUT = 0x71
_LONG_BINPUT = 0x72
_MEMOIZE = 0x94
_STOP = 0x2E

_UINT_FORMATS = {1: "<B", 4: "<I", 8: "<Q"}

_ERROR_CODES = frozenset(
    {
        "type",
        "size",
        "base64",
        "protocol",
        "frame",
        "opcode",
        "length",
        "memo",
        "terminator",
        "utf8",
    }
)


class ArchiveError(ValueError):
    """Raised for any rejected input.

    ``code`` is a stable, generic category string.  The message never
    contains any part of the input.
    """

    def __init__(self, code):
        if code not in _ERROR_CODES:
            code = "opcode"
        self.code = code
        super().__init__("legacy text archive rejected (%s)" % code)


def decode_legacy_string(data):
    """Decode one strictly-formed legacy text archive and return the text.

    ``data`` must be exactly of built-in type ``bytes`` containing canonical
    standard-alphabet base64.  Raises ``ArchiveError`` on any deviation.
    """
    if type(data) is not bytes:
        raise ArchiveError("type")
    if len(data) > _MAX_ENCODED_BYTES:
        raise ArchiveError("size")
    raw = _strict_b64decode(data)
    return _parse(raw)


def _strict_b64decode(data):
    if len(data) % 4 != 0:
        raise ArchiveError("base64")
    # Smallest possible decoded size for this encoded length.
    if (len(data) // 4) * 3 - 2 > _MAX_DECODED_BYTES:
        raise ArchiveError("size")
    raw = None
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:  # includes binascii.Error
        raw = None
    # Raised outside the except block so no exception context is chained.
    if raw is None:
        raise ArchiveError("base64")
    if base64.b64encode(raw) != data:
        # Non-canonical: nonzero pad bits, excess padding, etc.
        raise ArchiveError("base64")
    if len(raw) > _MAX_DECODED_BYTES:
        raise ArchiveError("size")
    return raw


def _parse(raw):
    end = len(raw)
    if end < 2 or raw[0] != _PROTO:
        raise ArchiveError("protocol")
    protocol = raw[1]
    if protocol in (2, 3):
        return _parse_protocol_2_3(raw, 2, end)
    if protocol in (4, 5):
        return _parse_protocol_4_5(raw, 2, end)
    raise ArchiveError("protocol")


def _read_uint(raw, pos, size, end):
    if end - pos < size:
        raise ArchiveError("length")
    (value,) = struct.unpack_from(_UINT_FORMATS[size], raw, pos)
    return value, pos + size


def _read_text_bytes(raw, pos, length, end):
    # Reject oversized declared lengths before any slicing or decoding.
    if length > _MAX_TEXT_BYTES:
        raise ArchiveError("size")
    if length > end - pos:
        raise ArchiveError("length")
    return raw[pos:pos + length], pos + length


def _expect_stop(raw, pos, end):
    if pos >= end:
        raise ArchiveError("terminator")
    if raw[pos] != _STOP:
        raise ArchiveError("opcode")
    if pos + 1 != end:
        raise ArchiveError("terminator")


def _parse_protocol_2_3(raw, pos, end):
    if pos >= end:
        raise ArchiveError("length")
    op = raw[pos]
    if op == _FRAME:
        raise ArchiveError("frame")
    if op != _BINUNICODE:
        raise ArchiveError("opcode")
    length, pos = _read_uint(raw, pos + 1, 4, end)
    payload, pos = _read_text_bytes(raw, pos, length, end)

    if pos >= end:
        raise ArchiveError("terminator")
    op = raw[pos]
    if op in (_LONG_BINPUT, _MEMOIZE, _STOP):
        raise ArchiveError("memo")
    if op != _BINPUT:
        raise ArchiveError("opcode")
    if pos + 1 >= end:
        raise ArchiveError("length")
    if raw[pos + 1] != 0:
        raise ArchiveError("memo")
    _expect_stop(raw, pos + 2, end)
    return _decode_utf8(payload)


def _parse_protocol_4_5(raw, pos, end):
    if pos < end and raw[pos] == _FRAME:
        frame_length, pos = _read_uint(raw, pos + 1, 8, end)
        if frame_length != end - pos:
            raise ArchiveError("frame")

    if pos >= end:
        raise ArchiveError("length")
    op = raw[pos]
    if op == _FRAME:
        raise ArchiveError("frame")
    if op == _SHORT_BINUNICODE:
        size = 1
    elif op == _BINUNICODE:
        size = 4
    elif op == _BINUNICODE8:
        size = 8
    else:
        raise ArchiveError("opcode")
    length, pos = _read_uint(raw, pos + 1, size, end)
    payload, pos = _read_text_bytes(raw, pos, length, end)

    if pos >= end:
        raise ArchiveError("terminator")
    op = raw[pos]
    if op in (_BINPUT, _LONG_BINPUT, _STOP):
        raise ArchiveError("memo")
    if op == _FRAME:
        raise ArchiveError("frame")
    if op != _MEMOIZE:
        raise ArchiveError("opcode")
    _expect_stop(raw, pos + 1, end)
    return _decode_utf8(payload)


def _decode_utf8(payload):
    text = None
    try:
        # Strict UTF-8 rejects malformed sequences, overlongs and encoded
        # surrogates (no surrogatepass).
        text = payload.decode("utf-8", "strict")
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise ArchiveError("utf8")
    return text
