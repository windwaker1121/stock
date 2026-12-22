import hashlib
import unittest

import wire_encoding as we

SECRET = 'SECRETVALUE'


def sha(data):
    return hashlib.sha256(data).hexdigest()


class ParseContentTypeTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(we.PROFILE, 'quote-wire-codec/1')
        self.assertEqual(we.MAX_HEADER_CHARS, 256)
        self.assertEqual(we.MAX_WIRE_BYTES, 8 * 1024 * 1024)
        self.assertEqual(we.MAX_UTF8_BYTES, 8 * 1024 * 1024)

    def test_four_mimes_without_charset(self):
        for mime in ('text/csv', 'application/csv', 'text/plain',
                     'application/octet-stream'):
            ct = we.parse_content_type(mime)
            self.assertEqual(ct, (mime, mime, None, 'utf-8'))
            self.assertEqual(ct._fields, ('header', 'mime', 'charset', 'codec'))

    def test_case_whitespace_and_header_preserved(self):
        header = ' \tTeXt/CSV \t; \tCharSet \t=\t "MS950" \t'
        ct = we.parse_content_type(header)
        self.assertIs(ct.header, header)
        self.assertEqual(ct.header, header)
        self.assertEqual(ct.mime, 'text/csv')
        self.assertEqual((ct.charset, ct.codec), ('ms950', 'cp950'))

    def test_aliases_quoted_and_bare(self):
        expected = {
            'utf-8': ('utf-8', 'utf-8'), 'UTF8': ('utf-8', 'utf-8'),
            'ms950': ('ms950', 'cp950'), 'CP950': ('ms950', 'cp950'),
        }
        for alias, want in expected.items():
            for form in ('text/csv; charset=%s', 'text/csv;charset="%s"'):
                ct = we.parse_content_type(form % alias)
                self.assertEqual((ct.charset, ct.codec), want, form % alias)

    def test_immutable(self):
        ct = we.parse_content_type('text/csv')
        with self.assertRaises(AttributeError):
            ct.mime = 'text/plain'
        with self.assertRaises(TypeError):
            ct[0] = 'x'

    def test_type_and_size(self):
        for bad in (None, b'text/csv', 1, bytearray(b'text/csv')):
            with self.assertRaises(we.WireEncodingError) as cm:
                we.parse_content_type(bad)
            self.assertEqual((cm.exception.stage, cm.exception.code),
                             ('header', 'header_type_invalid'))

        class S(str):
            pass
        with self.assertRaises(we.WireEncodingError) as cm:
            we.parse_content_type(S('text/csv'))
        self.assertEqual(cm.exception.code, 'header_type_invalid')

        for bad in ('', 'text/csv' + ' ' * 249):
            with self.assertRaises(we.WireEncodingError) as cm:
                we.parse_content_type(bad)
            self.assertEqual(cm.exception.code, 'header_size_invalid')
        ok = 'text/csv' + ' ' * 248
        self.assertEqual(len(ok), 256)
        self.assertEqual(we.parse_content_type(ok).header, ok)

    def test_invalid_characters(self):
        for bad in ('text/csv\r\n', 'text/\ncsv', 'text/csv\x00', 'text/csv\x1f',
                    'text/csv\x7f', 'text/csv; charset=utf-8\x0b',
                    'text/csvé', 'text/csv；'):
            with self.assertRaises(we.WireEncodingError) as cm:
                we.parse_content_type(bad)
            self.assertEqual((cm.exception.stage, cm.exception.code),
                             ('header', 'header_character_invalid'), repr(bad))

    def test_rejected_structure(self):
        for bad in ('   ', 'text/html', 'text/csv2', 'text /csv', 'application/json',
                    'text/csv;', 'text/csv; ', 'text/csv;;', 'text/csv; charset=utf-8;',
                    'text/csv; charset=utf-8; charset=utf-8',
                    'text/csv; charset=utf-8; format=x',
                    'text/csv; boundary=x', 'text/csv; charset', 'text/csv; =utf-8',
                    'text/csv; char set=utf-8', 'text/csv charset=utf-8'):
            with self.assertRaises(we.WireEncodingError) as cm:
                we.parse_content_type(bad)
            self.assertEqual(cm.exception.stage, 'header', bad)
            self.assertIn(cm.exception.code,
                          ('content_type_rejected', 'charset_rejected'), bad)

    def test_rejected_charsets(self):
        for bad in ('big5', 'BIG5', '950', 'cp-950', 'ms-950', 'latin1', 'utf-16',
                    '', '""', "'utf-8'", '"utf-8', 'utf-8"', '"ut f-8"', '" utf-8"',
                    'utf-8 x', '"utf\\-8"', 'utf-8 (c)', 'utf-8,ms950'):
            with self.assertRaises(we.WireEncodingError) as cm:
                we.parse_content_type('text/csv; charset=' + bad)
            self.assertEqual(cm.exception.code, 'charset_rejected', bad)
        with self.assertRaises(we.WireEncodingError) as cm:
            we.parse_content_type("text/csv; charset*=utf-8''utf-8")
        self.assertEqual(cm.exception.stage, 'header')


class NormalizeBodyTests(unittest.TestCase):
    def check(self, wire, header, text_bytes, charset, codec):
        before = bytes(wire)
        result = we.normalize_body(wire, header)
        self.assertIsInstance(result, tuple)
        self.assertEqual(result._fields, ('content_type', 'wire_sha256', 'wire_bytes',
                                          'utf8_sha256', 'utf8_bytes', 'utf8'))
        self.assertIsInstance(result.content_type, we.ContentType)
        self.assertEqual(result.content_type.header, header)
        self.assertEqual(result.content_type.charset, charset)
        self.assertEqual(result.content_type.codec, codec)
        self.assertIs(type(result.utf8), bytes)
        self.assertEqual(result.utf8, text_bytes)
        self.assertIs(type(result.wire_bytes), int)
        self.assertIs(type(result.utf8_bytes), int)
        self.assertEqual(result.wire_bytes, len(wire))
        self.assertEqual(result.utf8_bytes, len(text_bytes))
        self.assertEqual(result.wire_sha256, sha(before))
        self.assertEqual(result.utf8_sha256, sha(text_bytes))
        self.assertEqual(wire, before)
        with self.assertRaises(AttributeError):
            result.utf8 = b''
        return result

    def test_utf8_preserves_bom_crlf_and_non_ascii(self):
        text = '﻿代號,名稱\r\n2330,台積電\n\r2317,鴻海\r\n'
        wire = text.encode('utf-8')
        self.check(wire, 'text/csv; charset=utf-8', wire, 'utf-8', 'utf-8')
        self.assertTrue(we.normalize_body(wire, 'text/csv').utf8.startswith(b'\xef\xbb\xbf'))
        self.check(wire, 'text/plain', wire, None, 'utf-8')

    def test_nul_is_accepted(self):
        wire = b'a\x00b\r\n'
        self.check(wire, 'text/csv', wire, None, 'utf-8')

    def test_cp950_traditional_chinese(self):
        text = '證券代號,證券名稱\r\n2330,台積電\r\n'
        wire = text.encode('cp950')
        want = text.encode('utf-8')
        self.assertNotEqual(wire, want)
        self.check(wire, 'text/csv; charset=MS950', want, 'ms950', 'cp950')
        self.check(wire, 'application/csv; charset="cp950"', want, 'ms950', 'cp950')

    def test_ascii_valid_under_both_reflects_declared_charset(self):
        wire = b'code,name\r\n1,A\r\n'
        a = self.check(wire, 'text/csv; charset=utf8', wire, 'utf-8', 'utf-8')
        b = self.check(wire, 'text/csv; charset=cp950', wire, 'ms950', 'cp950')
        self.assertEqual(a.utf8_sha256, b.utf8_sha256)
        self.assertNotEqual(a.content_type, b.content_type)

    def test_known_cp950_duplicate_encodings(self):
        w1 = bytes.fromhex('a2cc')
        w2 = bytes.fromhex('a451')
        r1 = self.check(w1, 'text/csv; charset=ms950', '十'.encode('utf-8'), 'ms950', 'cp950')
        r2 = self.check(w2, 'text/csv; charset=ms950', '十'.encode('utf-8'), 'ms950', 'cp950')
        self.assertEqual(r1.utf8_sha256, r2.utf8_sha256)
        self.assertNotEqual(r1.wire_sha256, r2.wire_sha256)
        self.assertEqual(r1.wire_sha256, sha(w1))
        self.assertEqual('十'.encode('cp950'), w2)
        self.assertNotEqual('十'.encode('cp950'), w1)

    def test_wire_type_and_empty(self):
        class B(bytes):
            pass
        for bad in ('abc', None, bytearray(b'abc'), memoryview(b'abc'), B(b'abc'), [97]):
            with self.assertRaises(we.WireEncodingError) as cm:
                we.normalize_body(bad, 'text/csv')
            self.assertEqual((cm.exception.stage, cm.exception.code),
                             ('body', 'body_type_invalid'))
        with self.assertRaises(we.WireEncodingError) as cm:
            we.normalize_body(b'', 'text/csv')
        self.assertEqual((cm.exception.stage, cm.exception.code), ('body', 'body_empty'))

    def test_header_checked_before_body(self):
        with self.assertRaises(we.WireEncodingError) as cm:
            we.normalize_body('not bytes', 'text/html')
        self.assertEqual(cm.exception.stage, 'header')
        with self.assertRaises(we.WireEncodingError) as cm:
            we.normalize_body(b'', None)
        self.assertEqual(cm.exception.code, 'header_type_invalid')

    def test_wire_size_boundary(self):
        wire = b'a' * we.MAX_WIRE_BYTES
        result = we.normalize_body(wire, 'text/plain')
        self.assertEqual(result.wire_bytes, we.MAX_WIRE_BYTES)
        self.assertEqual(result.utf8_bytes, we.MAX_UTF8_BYTES)
        self.assertEqual(result.utf8, wire)
        with self.assertRaises(we.WireEncodingError) as cm:
            we.normalize_body(wire + b'a', 'text/plain')
        self.assertEqual((cm.exception.stage, cm.exception.code), ('body', 'wire_too_large'))

    def test_utf8_expansion_boundary_with_wire_below_cap(self):
        one = '一'.encode('cp950')
        self.assertEqual(len(one), 2)
        ok_wire = one * 2796202 + b'ab'
        self.assertLess(len(ok_wire), we.MAX_WIRE_BYTES)
        result = we.normalize_body(ok_wire, 'text/csv; charset=cp950')
        self.assertEqual(result.utf8_bytes, we.MAX_UTF8_BYTES)
        self.assertEqual(len(result.utf8), we.MAX_UTF8_BYTES)

        over_wire = ok_wire + b'c'
        self.assertLess(len(over_wire), we.MAX_WIRE_BYTES)
        with self.assertRaises(we.WireEncodingError) as cm:
            we.normalize_body(over_wire, 'text/csv; charset=cp950')
        self.assertEqual((cm.exception.stage, cm.exception.code), ('body', 'utf8_too_large'))

    def test_strict_decode_failures_no_fallback(self):
        cp950_wire = '台積電'.encode('cp950')
        cases = (
            (b'ok\xff', 'text/csv'),
            (b'\xc3', 'text/csv; charset=utf-8'),
            (b'\xed\xa0\x80', 'text/csv; charset=utf8'),
            (cp950_wire, 'text/csv; charset=utf-8'),
            (cp950_wire, 'text/csv'),
            (b'\xff\xff', 'text/csv; charset=cp950'),
            (cp950_wire[:-1], 'text/csv; charset=ms950'),
            (b'ab\xa4', 'text/csv; charset=ms950'),
        )
        for wire, header in cases:
            with self.assertRaises(we.WireEncodingError) as cm:
                we.normalize_body(wire, header)
            self.assertEqual((cm.exception.stage, cm.exception.code),
                             ('body', 'decode_failed'), (wire, header))
            self.assertIsNone(cm.exception.__cause__)
            self.assertTrue(cm.exception.__suppress_context__)

    def test_errors_do_not_leak_input(self):
        body = SECRET.encode('ascii') + b'\xff'
        header_cases = (
            'text/csv; charset=' + SECRET,
            'text/' + SECRET,
            'text/csv; ' + SECRET + '=x',
            'text/csv\n' + SECRET,
            'text/csv; charset=utf-8; ' + SECRET,
        )
        errors = []
        for header in header_cases:
            with self.assertRaises(we.WireEncodingError) as cm:
                we.normalize_body(body, header)
            errors.append(cm.exception)
        with self.assertRaises(we.WireEncodingError) as cm:
            we.normalize_body(body, 'text/csv; charset=utf-8')
        errors.append(cm.exception)
        for err in errors:
            blob = ' '.join([str(err), repr(err), repr(err.args), err.stage, err.code])
            self.assertNotIn(SECRET, blob)
            self.assertNotIn(SECRET.encode().hex(), blob)
            self.assertIsInstance(err, Exception)


if __name__ == '__main__':
    unittest.main()
