"""Unit tests for archive.decode_legacy_string.

Fixtures are either hand-built byte strings or produced with
``pickle.dumps`` applied to built-in ``str`` objects (and a few other
built-in values that must be rejected).  These tests never call
``pickle.loads``, ``pickle.Unpickler`` or any other deserializer, and they
perform no file or network I/O.
"""

import base64
import pickle  # used ONLY for pickle.dumps to generate benign fixtures
import struct
import unittest

import archive
from archive import ArchiveError, decode_legacy_string

MIB = 1024 * 1024
MAX_TEXT = 8 * MIB
MAX_ENCODED = 16 * MIB
MAX_DECODED = MAX_TEXT + 32

PROTOCOLS = (2, 3, 4, 5)
VALID_CODES = {
    "type", "size", "base64", "protocol", "frame",
    "opcode", "length", "memo", "terminator", "utf8",
}


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

def enc(raw):
    return base64.b64encode(raw)


def legacy(text, protocol):
    """Same bytes as the legacy helper, but kept as bytes (API input type)."""
    return base64.b64encode(pickle.dumps(text, protocol=protocol))


def v23(payload, proto=3, memo=b"q\x00", tail=b"."):
    return (
        b"\x80" + bytes([proto])
        + b"X" + struct.pack("<I", len(payload)) + payload
        + memo + tail
    )


def v45(payload, proto=4, op="short", frame=True, frame_delta=0,
        memo=b"\x94", tail=b"."):
    if op == "short":
        head = b"\x8c" + struct.pack("<B", len(payload))
    elif op == "bin":
        head = b"X" + struct.pack("<I", len(payload))
    elif op == "bin8":
        head = b"\x8d" + struct.pack("<Q", len(payload))
    else:
        raise AssertionError("bad op")
    body = head + payload + memo + tail
    out = b"\x80" + bytes([proto])
    if frame:
        out += b"\x95" + struct.pack("<Q", len(body) + frame_delta)
    return out + body


def framed(proto, body):
    return b"\x80" + bytes([proto]) + b"\x95" + struct.pack("<Q", len(body)) + body


SAMPLE_TEXTS = [
    "",
    "a",
    "hello, world",
    "繁體中文測試",
    "日本語 한국어 Ελληνικά العربية",
    "emoji 😀🚀 and astral 𝄞",
    "﻿BOM-prefixed",
    "﻿",
    "line1\nline2\r\nline3\rline4\n",
    "  leading and trailing whitespace \t ",
    "\x00",
    "nul\x00inside\x00",
    "é combining",
    "col1,col2\r\n1,2\r\n",
]


class _Base(unittest.TestCase):
    def assertRejected(self, data, code=None, codes=None):
        with self.assertRaises(ArchiveError) as cm:
            decode_legacy_string(data)
        err = cm.exception
        self.assertIsInstance(err, ValueError)
        self.assertIn(err.code, VALID_CODES)
        if code is not None:
            self.assertEqual(err.code, code)
        if codes is not None:
            self.assertIn(err.code, codes)
        return err


# ---------------------------------------------------------------------------
# Accepted inputs
# ---------------------------------------------------------------------------

class AcceptedTests(_Base):
    def test_pickle_dumps_observed_lengths_all_protocols(self):
        for proto in PROTOCOLS:
            for n in (0, 1, 255, 256, 65535, 65536, 100000):
                with self.subTest(proto=proto, n=n):
                    text = "a" * n
                    self.assertEqual(decode_legacy_string(legacy(text, proto)), text)

    def test_pickle_dumps_multibyte_lengths_all_protocols(self):
        for proto in PROTOCOLS:
            for text in ("中" * 85, "中" * 86, "😀" * 16384, "é" * 50000):
                with self.subTest(proto=proto, n=len(text)):
                    self.assertEqual(decode_legacy_string(legacy(text, proto)), text)

    def test_sample_texts_preserved_exactly(self):
        for proto in PROTOCOLS:
            for text in SAMPLE_TEXTS:
                with self.subTest(proto=proto, text=text):
                    out = decode_legacy_string(legacy(text, proto))
                    self.assertIs(type(out), str)
                    self.assertEqual(out, text)

    def test_bom_and_newlines_not_normalized(self):
        text = "﻿a\r\nb\rc\n"
        out = decode_legacy_string(legacy(text, 4))
        self.assertTrue(out.startswith("﻿"))
        self.assertEqual(out.count("\r\n"), 1)
        self.assertEqual(out, text)

    def test_hand_built_protocol_2_and_3(self):
        for proto in (2, 3):
            for text in ("", "x", "測試\x00\n"):
                with self.subTest(proto=proto, text=text):
                    data = enc(v23(text.encode("utf-8"), proto=proto))
                    self.assertEqual(decode_legacy_string(data), text)

    def test_hand_built_protocol_4_and_5_all_forms(self):
        for proto in (4, 5):
            for op in ("short", "bin", "bin8"):
                for frame in (True, False):
                    for text in ("", "ok", "中文😀"):
                        with self.subTest(proto=proto, op=op, frame=frame, text=text):
                            data = enc(v45(text.encode("utf-8"), proto=proto,
                                           op=op, frame=frame))
                            self.assertEqual(decode_legacy_string(data), text)

    def test_explicit_binunicode8_small_payload(self):
        raw = b"\x80\x04\x8d" + struct.pack("<Q", 2) + b"hi\x94."
        self.assertEqual(decode_legacy_string(enc(raw)), "hi")
        raw_framed = framed(5, b"\x8d" + struct.pack("<Q", 2) + b"hi\x94.")
        self.assertEqual(decode_legacy_string(enc(raw_framed)), "hi")

    def test_framed_and_unframed_pickle_outputs(self):
        small = pickle.dumps("small", protocol=4)
        self.assertEqual(small[2], 0x95)  # framed
        self.assertEqual(decode_legacy_string(enc(small)), "small")
        large_text = "b" * 70000
        large = pickle.dumps(large_text, protocol=4)
        self.assertNotEqual(large[2], 0x95)  # unframed
        self.assertEqual(decode_legacy_string(enc(large)), large_text)

    def test_max_text_size_accepted_protocol_5(self):
        payload = b"a" * MAX_TEXT
        data = enc(v45(payload, proto=5, op="bin8", frame=True))
        out = decode_legacy_string(data)
        self.assertEqual(len(out), MAX_TEXT)

    def test_max_text_size_accepted_protocol_3(self):
        payload = b"z" * MAX_TEXT
        out = decode_legacy_string(enc(v23(payload, proto=3)))
        self.assertEqual(len(out), MAX_TEXT)

    def test_module_does_not_bind_deserializers(self):
        for name in ("pickle", "pickletools", "importlib", "_pickle", "marshal"):
            self.assertNotIn(name, vars(archive))


# ---------------------------------------------------------------------------
# Input type
# ---------------------------------------------------------------------------

class TypeTests(_Base):
    def test_non_bytes_rejected(self):
        good = legacy("text", 3)

        class BytesSub(bytes):
            pass

        for value in (good.decode("ascii"), bytearray(good), memoryview(good),
                      BytesSub(good), None, 0, [good], {"a": good}):
            with self.subTest(type=type(value).__name__):
                self.assertRejected(value, code="type")


# ---------------------------------------------------------------------------
# Size limits
# ---------------------------------------------------------------------------

class SizeTests(_Base):
    def test_text_over_limit_protocol_4(self):
        data = enc(v45(b"a" * (MAX_TEXT + 1), op="bin", frame=False))
        self.assertRejected(data, code="size")

    def test_text_over_limit_protocol_2(self):
        data = enc(v23(b"a" * (MAX_TEXT + 1), proto=2))
        self.assertRejected(data, code="size")

    def test_encoded_over_limit(self):
        self.assertRejected(b"A" * (MAX_ENCODED + 4), code="size")
        self.assertRejected(b"A" * (MAX_ENCODED + 1), code="size")

    def test_decoded_over_limit(self):
        raw = b"\x80\x04" + b"\x00" * (MAX_DECODED - 1)
        self.assertGreater(len(raw), MAX_DECODED)
        self.assertRejected(enc(raw), code="size")

    def test_gigantic_declared_lengths(self):
        cases = [
            b"\x80\x04\x8d" + struct.pack("<Q", 2 ** 64 - 1) + b"abc\x94.",
            b"\x80\x05\x8d" + struct.pack("<Q", MAX_TEXT + 1) + b"abc\x94.",
            b"\x80\x04X" + struct.pack("<I", 2 ** 32 - 1) + b"abc\x94.",
            b"\x80\x03X" + struct.pack("<I", 2 ** 32 - 1) + b"abcq\x00.",
        ]
        for raw in cases:
            with self.subTest(raw=raw[:4]):
                self.assertRejected(enc(raw), code="size")

    def test_gigantic_frame_length(self):
        raw = b"\x80\x04\x95" + struct.pack("<Q", 2 ** 64 - 1) + b"\x8c\x01a\x94."
        self.assertRejected(enc(raw), code="frame")


# ---------------------------------------------------------------------------
# Canonical base64
# ---------------------------------------------------------------------------

class Base64Tests(_Base):
    def test_whitespace_rejected(self):
        good = legacy("whitespace", 4)
        for bad in (good + b"\n", b" " + good, good[:4] + b"\n" + good[4:],
                    good[:8] + b" " + good[8:], good + b"\r\n"):
            with self.subTest(bad=bad[-4:]):
                self.assertRejected(bad, code="base64")

    def test_missing_padding_rejected(self):
        for raw in (v23(b"abc"), v23(b"abcd")):
            good = enc(raw)
            self.assertTrue(good.endswith(b"="))
            self.assertRejected(good.rstrip(b"="), code="base64")

    def test_excess_padding_rejected(self):
        good = enc(v23(b"abcd"))  # ends with a single '='
        self.assertRejected(good + b"=", code="base64")
        self.assertRejected(good + b"==", code="base64")
        self.assertRejected(good + b"====", code="base64")
        no_pad = enc(v23(b"ab"))  # 12 raw bytes, no padding
        self.assertFalse(no_pad.endswith(b"="))
        self.assertRejected(no_pad + b"====", code="base64")

    def test_nonzero_pad_bits_rejected(self):
        alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        for payload, pad, mask in ((b"abc", 2, 0x0F), (b"abcd", 1, 0x03)):
            good = enc(v23(payload))
            self.assertTrue(good.endswith(b"=" * pad))
            pos = len(good) - pad - 1
            idx = alphabet.index(good[pos])
            self.assertEqual(idx & mask, 0)
            bad = good[:pos] + bytes([alphabet[idx + 1]]) + good[pos + 1:]
            with self.subTest(pad=pad):
                self.assertRejected(bad, code="base64")

    def test_alternate_alphabet_rejected(self):
        found = None
        for cp in range(0x21, 0x800):
            text = chr(cp) * 3
            data = enc(v45(text.encode("utf-8")))
            if b"+" in data or b"/" in data:
                found = (text, data)
                break
        self.assertIsNotNone(found)
        text, data = found
        self.assertEqual(decode_legacy_string(data), text)
        urlsafe = data.replace(b"+", b"-").replace(b"/", b"_")
        self.assertRejected(urlsafe, code="base64")

    def test_non_alphabet_bytes_rejected(self):
        good = legacy("abc", 3)
        for bad in (b"\xff" + good[1:], good[:-1] + b"*", b"!!!!", b"====",
                    b"A===", good[:4] + b"=" + good[5:]):
            with self.subTest(bad=bad[:6]):
                self.assertRejected(bad, code="base64")

    def test_empty_input_rejected(self):
        self.assertRejected(b"", code="protocol")


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------

class ProtocolTests(_Base):
    def test_wrong_protocol_numbers(self):
        body = b"X\x01\x00\x00\x00aq\x00."
        for proto in (0, 1, 6, 7, 0x7F, 0xFF):
            with self.subTest(proto=proto):
                self.assertRejected(enc(b"\x80" + bytes([proto]) + body),
                                    code="protocol")

    def test_protocol_0_and_1_dumps_rejected(self):
        for proto in (0, 1):
            with self.subTest(proto=proto):
                self.assertRejected(legacy("text", proto), code="protocol")

    def test_missing_or_truncated_proto(self):
        for raw in (b"\x80", b"X\x01\x00\x00\x00a", b".", b"\x00\x03"):
            with self.subTest(raw=raw):
                self.assertRejected(enc(raw), code="protocol")


# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------

class FrameTests(_Base):
    def test_frame_length_under_and_over(self):
        for proto in (4, 5):
            for delta in (-1, 1, -5, 100):
                with self.subTest(proto=proto, delta=delta):
                    data = enc(v45(b"hello", proto=proto, frame_delta=delta))
                    self.assertRejected(data, code="frame")

    def test_frame_not_allowed_in_protocol_2_3(self):
        for proto in (2, 3):
            body = b"X\x01\x00\x00\x00aq\x00."
            self.assertRejected(enc(framed(proto, body)), code="frame")

    def test_nested_frame_rejected(self):
        inner_body = b"\x8c\x01a\x94."
        inner = b"\x95" + struct.pack("<Q", len(inner_body)) + inner_body
        self.assertRejected(enc(framed(4, inner)), code="frame")
        self.assertRejected(enc(framed(5, framed(5, inner)[2:])), code="frame")

    def test_multiple_frames_rejected(self):
        part1 = b"\x8c\x01a"
        part2 = b"\x94."
        raw = (b"\x80\x04\x95" + struct.pack("<Q", len(part1)) + part1
               + b"\x95" + struct.pack("<Q", len(part2)) + part2)
        self.assertRejected(enc(raw), code="frame")

    def test_frame_before_memoize_rejected(self):
        raw = b"\x80\x04\x8c\x01a\x95" + struct.pack("<Q", 2) + b"\x94."
        self.assertRejected(enc(raw), code="frame")

    def test_trailing_frame_rejected(self):
        trailer = b"\x95" + struct.pack("<Q", 0)
        self.assertRejected(enc(v45(b"a", frame=True) + trailer),
                            codes={"frame", "terminator"})
        self.assertRejected(enc(v45(b"a", frame=False) + trailer),
                            code="terminator")

    def test_truncated_frame_header(self):
        for raw in (b"\x80\x04\x95", b"\x80\x04\x95\x01\x00\x00"):
            with self.subTest(raw=raw):
                self.assertRejected(enc(raw), code="length")


# ---------------------------------------------------------------------------
# Structural / opcode / memo / terminator
# ---------------------------------------------------------------------------

class StructureTests(_Base):
    def test_wrong_memo_index(self):
        self.assertRejected(enc(v23(b"a", memo=b"q\x01")), code="memo")
        self.assertRejected(enc(v23(b"a", memo=b"q\xff")), code="memo")
        self.assertRejected(enc(v23(b"a", memo=b"r\x00\x00\x00\x00")), code="memo")
        self.assertRejected(enc(v23(b"a", memo=b"\x94")), code="memo")
        self.assertRejected(enc(v23(b"a", memo=b"")), code="memo")
        for frame in (True, False):
            self.assertRejected(enc(v45(b"a", frame=frame, memo=b"q\x00")), code="memo")
            self.assertRejected(enc(v45(b"a", frame=frame, memo=b"r\x00\x00\x00\x00")),
                                code="memo")
            self.assertRejected(enc(v45(b"a", frame=frame, memo=b"")), code="memo")
            self.assertRejected(enc(v45(b"a", frame=frame, memo=b"\x94\x94")),
                                code="opcode")

    def test_extra_stop_and_trailing_bytes(self):
        self.assertRejected(enc(v23(b"a", tail=b"..")), code="terminator")
        self.assertRejected(enc(v23(b"a") + b"junk"), code="terminator")
        self.assertRejected(enc(v45(b"a", frame=False, tail=b"..")), code="terminator")
        self.assertRejected(enc(v45(b"a", frame=True, tail=b"..")), code="terminator")
        self.assertRejected(enc(v45(b"a", frame=False) + b"\x00"), code="terminator")
        self.assertRejected(enc(v45(b"a", frame=True) + b"\x00"),
                            codes={"frame", "terminator"})

    def test_missing_stop(self):
        self.assertRejected(enc(v23(b"a", tail=b"")), code="terminator")
        self.assertRejected(enc(v45(b"a", frame=False, tail=b"")), code="terminator")
        self.assertRejected(enc(v45(b"a", frame=True, tail=b"")), code="terminator")

    def test_prefix_before_unicode_opcode(self):
        self.assertRejected(enc(b"\x80\x03(" + v23(b"a")[2:]), code="opcode")
        self.assertRejected(enc(b"\x80\x04N" + v45(b"a", frame=False)[2:]),
                            code="opcode")

    def test_truncated_numeric_headers(self):
        cases = [
            b"\x80\x02",
            b"\x80\x03",
            b"\x80\x04",
            b"\x80\x03X",
            b"\x80\x03X\x01\x00",
            b"\x80\x04\x8c",
            b"\x80\x04X\x01",
            b"\x80\x05\x8d\x00\x00\x00",
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                self.assertRejected(enc(raw), code="length")

    def test_truncated_text(self):
        self.assertRejected(enc(b"\x80\x03X" + struct.pack("<I", 10) + b"abc"),
                            code="length")
        self.assertRejected(enc(b"\x80\x04\x8c\x0aabc"), code="length")
        self.assertRejected(enc(b"\x80\x04\x8d" + struct.pack("<Q", 10) + b"abc\x94."),
                            code="length")
        self.assertRejected(enc(v23(b"a", memo=b"q", tail=b"")), code="length")

    def test_unicode_opcode_not_allowed_for_protocol(self):
        # SHORT_BINUNICODE / BINUNICODE8 are not part of the protocol 2/3 grammar.
        self.assertRejected(enc(b"\x80\x03\x8c\x01aq\x00."), code="opcode")
        self.assertRejected(enc(b"\x80\x02\x8d" + struct.pack("<Q", 1) + b"aq\x00."),
                            code="opcode")
        # Text-mode UNICODE opcode 'V' is never accepted.
        self.assertRejected(enc(b"\x80\x03Vabc\nq\x00."), code="opcode")
        self.assertRejected(enc(b"\x80\x04Vabc\n\x94."), code="opcode")

    def test_non_str_payloads_rejected(self):
        values = [b"bytes", bytearray(b"ba"), ["a", "b"], {"k": "v"}, 5, 2 ** 70,
                  None, True, 1.5, ("t",), {"s"}, frozenset({"f"})]
        for proto in PROTOCOLS:
            for value in values:
                with self.subTest(proto=proto, type=type(value).__name__):
                    self.assertRejected(legacy(value, proto))

    def test_str_inside_container_rejected(self):
        for proto in PROTOCOLS:
            with self.subTest(proto=proto):
                self.assertRejected(legacy(["only"], proto))
                self.assertRejected(legacy(("only",), proto))

    def test_dangerous_opcodes_rejected(self):
        # Never executed: these byte strings are only fed to the strict parser.
        leading = {
            "GLOBAL": b"\x80\x02cbuiltins\nlen\nq\x00.",
            "STACK_GLOBAL": framed(4, b"\x8c\x08builtins\x94\x8c\x03len\x94\x93\x94."),
            "REDUCE": b"\x80\x03R.",
            "BUILD": b"\x80\x03b.",
            "PERSISTENT": b"\x80\x02Pid\n.",
            "BINPERSID": b"\x80\x04\x8c\x02id\x94Q.",
            "BINGET": b"\x80\x03h\x00.",
            "LONG_BINGET": b"\x80\x04j\x00\x00\x00\x00.",
            "INST": b"\x80\x02ibuiltins\nlen\n.",
            "OBJ": b"\x80\x02(o.",
            "NEWOBJ": b"\x80\x02)\x81.",
        }
        for name, raw in leading.items():
            with self.subTest(op=name, where="leading"):
                self.assertRejected(enc(raw))

        suffixes = {
            "GLOBAL": b"cbuiltins\nlen\n",
            "STACK_GLOBAL": b"\x93",
            "REDUCE": b")R",
            "BUILD": b"}b",
            "PERSISTENT": b"Pid\n",
            "BINPERSID": b"Q",
            "BINGET": b"h\x00",
            "LONG_BINGET": b"j\x00\x00\x00\x00",
        }
        for name, extra in suffixes.items():
            with self.subTest(op=name, where="before STOP p3"):
                self.assertRejected(enc(v23(b"a", tail=extra + b".")),
                                    codes={"opcode", "terminator"})
            with self.subTest(op=name, where="before STOP p4 framed"):
                self.assertRejected(enc(v45(b"a", tail=extra + b".")),
                                    codes={"opcode", "terminator"})
            with self.subTest(op=name, where="after STOP p5"):
                self.assertRejected(enc(v45(b"a", proto=5, frame=False) + extra + b"."),
                                    code="terminator")
            with self.subTest(op=name, where="replacing memo"):
                self.assertRejected(enc(v45(b"a", frame=False, memo=extra)),
                                    codes={"opcode", "memo"})


# ---------------------------------------------------------------------------
# UTF-8
# ---------------------------------------------------------------------------

class Utf8Tests(_Base):
    BAD = [
        b"\xff",
        b"\xc3",
        b"\xe4\xb8",
        b"\xc0\xaf",            # overlong
        b"\xe0\x80\xaf",        # overlong
        b"\xf4\x90\x80\x80",    # > U+10FFFF
        b"\xed\xa0\x80",        # lone high surrogate U+D800
        b"\xed\xbf\xbf",        # lone low surrogate U+DFFF
        b"\xed\xa0\xbd\xed\xb8\x80",  # surrogate pair encoded as CESU-8
        b"ok\x80",
    ]

    def test_malformed_utf8_rejected_all_forms(self):
        for payload in self.BAD:
            forms = [v23(payload, proto=2), v23(payload, proto=3)]
            for proto in (4, 5):
                for op in ("short", "bin", "bin8"):
                    for frame in (True, False):
                        forms.append(v45(payload, proto=proto, op=op, frame=frame))
            for raw in forms:
                with self.subTest(payload=payload, head=raw[:3]):
                    self.assertRejected(enc(raw), code="utf8")

    def test_pickle_surrogatepass_output_rejected(self):
        for proto in PROTOCOLS:
            for text in ("\ud800", "a\udfffb", "\udc80"):
                with self.subTest(proto=proto, text=repr(text)):
                    self.assertRejected(legacy(text, proto), code="utf8")


# ---------------------------------------------------------------------------
# Error hygiene
# ---------------------------------------------------------------------------

class ErrorMessageTests(_Base):
    SENTINEL = "SENTINEL_Zq7xK3"

    def _inputs(self):
        s = self.SENTINEL.encode("ascii")
        return [
            self.SENTINEL,                                     # type
            bytearray(enc(v23(s))),                            # type
            enc(v23(s + b"\xff")),                             # utf8
            enc(v23(s, memo=b"q\x07")),                        # memo
            enc(v45(s, frame_delta=3)),                        # frame
            enc(v45(s) + s),                                   # frame/terminator
            enc(v45(s, frame=False) + s),                      # terminator
            enc(v45(s, tail=s + b".")),                        # opcode
            enc(b"\x80\x09" + s),                              # protocol
            enc(b"\x80\x04\x8c\x40" + s),                      # length
            enc(v23(s)) + b"\n",                               # base64
            s + b"!",                                          # base64
            enc(pickle.dumps([self.SENTINEL], protocol=4)),    # opcode
            enc(pickle.dumps(self.SENTINEL + "\ud800", protocol=3)),  # utf8
        ]

    def test_errors_never_echo_input(self):
        s = self.SENTINEL
        s_b64 = base64.b64encode(s.encode("ascii")).decode("ascii")[:12]
        for i, data in enumerate(self._inputs()):
            with self.subTest(case=i):
                err = self.assertRejected(data)
                rendered = [str(err), repr(err)] + [str(a) for a in err.args]
                for text in rendered:
                    self.assertNotIn(s, text)
                    self.assertNotIn(s_b64, text)
                    self.assertNotIn("Zq7x", text)
                self.assertIsNone(err.__cause__)
                self.assertIsNone(err.__context__)

    def test_code_is_stable_and_message_generic(self):
        first = self.assertRejected(enc(v23(b"x\xff")))
        second = self.assertRejected(enc(v23(b"completely different\xfe")))
        self.assertEqual(first.code, "utf8")
        self.assertEqual(first.code, second.code)
        self.assertEqual(str(first), str(second))

    def test_archive_error_is_value_error(self):
        self.assertTrue(issubclass(ArchiveError, ValueError))


if __name__ == "__main__":
    unittest.main()
