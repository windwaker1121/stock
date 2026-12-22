"""Pure wire-encoding contract for quote responses (profile quote-wire-codec/1).

Standard library only. No I/O, logging, network, environment, database or
project-module imports. Parses an explicit Content-Type header and strictly
decodes the wire bytes into UTF-8 bytes, keeping digests of both.
"""

import hashlib
from collections import namedtuple

PROFILE = 'quote-wire-codec/1'
MAX_HEADER_CHARS = 256
MAX_WIRE_BYTES = 8 * 1024 * 1024
MAX_UTF8_BYTES = 8 * 1024 * 1024

__all__ = (
    'PROFILE', 'MAX_HEADER_CHARS', 'MAX_WIRE_BYTES', 'MAX_UTF8_BYTES',
    'ContentType', 'DecodedBody', 'WireEncodingError',
    'parse_content_type', 'normalize_body',
)

ContentType = namedtuple('ContentType', 'header mime charset codec')
DecodedBody = namedtuple(
    'DecodedBody',
    'content_type wire_sha256 wire_bytes utf8_sha256 utf8_bytes utf8')

_WS = ' \t'


class WireEncodingError(Exception):
    """Fixed-vocabulary error; never carries input data."""

    def __init__(self, stage, code):
        Exception.__init__(self, stage, code)
        self.stage = stage
        self.code = code

    def __str__(self):
        return 'wire encoding error: %s/%s' % (self.stage, self.code)

    def __repr__(self):
        return 'WireEncodingError(%r, %r)' % (self.stage, self.code)


def _header_error(code):
    return WireEncodingError('header', code)


def _body_error(code):
    return WireEncodingError('body', code)


def _is_allowed_char(ch):
    o = ord(ch)
    return o == 9 or 32 <= o <= 126


def _mime(text):
    m = text.lower()
    if m == 'text/csv' or m == 'application/csv' or m == 'text/plain' \
            or m == 'application/octet-stream':
        return m
    return None


def _charset(alias):
    a = alias.lower()
    if a == 'utf-8' or a == 'utf8':
        return 'utf-8', 'utf-8'
    if a == 'ms950' or a == 'cp950':
        return 'ms950', 'cp950'
    return None


def parse_content_type(value):
    """Parse a Content-Type header string into a ContentType."""
    if type(value) is not str:
        raise _header_error('header_type_invalid')
    if not 1 <= len(value) <= MAX_HEADER_CHARS:
        raise _header_error('header_size_invalid')
    for ch in value:
        if not _is_allowed_char(ch):
            raise _header_error('header_character_invalid')

    parts = value.split(';')
    if len(parts) > 2:
        raise _header_error('content_type_rejected')
    mime = _mime(parts[0].strip(_WS))
    if mime is None:
        raise _header_error('content_type_rejected')

    if len(parts) == 1:
        return ContentType(value, mime, None, 'utf-8')

    param = parts[1].strip(_WS)
    name, eq, raw = param.partition('=')
    if not eq or name.strip(_WS).lower() != 'charset':
        raise _header_error('content_type_rejected')
    raw = raw.strip(_WS)
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1]
    result = _charset(raw)
    if result is None:
        raise _header_error('charset_rejected')
    return ContentType(value, mime, result[0], result[1])


def normalize_body(wire, content_type_header):
    """Strictly decode wire bytes per the header and re-encode as UTF-8."""
    content_type = parse_content_type(content_type_header)
    if type(wire) is not bytes:
        raise _body_error('body_type_invalid')
    if len(wire) == 0:
        raise _body_error('body_empty')
    if len(wire) > MAX_WIRE_BYTES:
        raise _body_error('wire_too_large')

    utf8 = None
    try:
        utf8 = wire.decode(content_type.codec, 'strict').encode('utf-8', 'strict')
    except UnicodeError:
        pass
    if utf8 is None:
        raise _body_error('decode_failed') from None
    if len(utf8) > MAX_UTF8_BYTES:
        raise _body_error('utf8_too_large')

    return DecodedBody(
        content_type,
        hashlib.sha256(wire).hexdigest(),
        len(wire),
        hashlib.sha256(utf8).hexdigest(),
        len(utf8),
        utf8,
    )
