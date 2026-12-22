#!/usr/bin/env python3
"""Unit tests for offline_ingest.py.

STATUS: written but NOT executed by the author.  No command or test was run
while writing this file; Codex runs it in the fixed runtime.  No pass result
is claimed here.

Two kinds of test inputs are used and are kept clearly apart:

* REAL pinned dependencies (archive.decode_legacy_string, quotes.parse_day,
  receipts.prepare_event) fed with tiny SYNTHETIC TWSE/TPEX texts written by
  hand from the quote-csv-profile/1 rules.  The texts are not real market
  data.  Because the pinned ingestion.py imports psycopg2, every test that
  loads the dependencies is marked ``needs_runtime`` and is skipped when
  psycopg2 is not importable.
* FAKE database functions (connect_from_env, bootstrap, submit_event,
  initialize_receipts) for sequencing and error mapping.  The fakes raise the
  REAL exception classes of the pinned modules.  No test opens a database
  connection or uses the network; real-database checks are done separately.

Run (in the fixed runtime, from this directory):
    python -m unittest -v test_offline_ingest
"""

import base64
import builtins
import contextlib
import copy
import datetime
import hashlib
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import offline_ingest as oi  # noqa: E402

try:
    import psycopg2  # noqa: F401
except ImportError:
    HAVE_PSYCOPG2 = False
else:
    HAVE_PSYCOPG2 = True

needs_runtime = unittest.skipUnless(
    HAVE_PSYCOPG2,
    "pinned ingestion.py imports psycopg2; run inside the fixed runtime",
)

# --------------------------------------------------------------------------
# Synthetic constants (no real credentials, ids or dates of record)
# --------------------------------------------------------------------------

DATE = "2024-01-02"
EVENT_ID = "11111111-2222-4333-8444-555555555555"
EVENT_ID_2 = "66666666-7777-4888-9999-aaaaaaaaaaaa"
OBSERVED = "2024-01-02T14:30:00.000000Z"
UNIVERSE = ["6488", "1101", "9999"]

SECRET = "S3cr3t-Pw-DO-NOT-PRINT"
SECRET_HOST = "db-secret-host.invalid"
SECRET_PATH = "/very/secret/input/path-" + SECRET

GOOD_ENV = {
    "POSTGRES_HOST": SECRET_HOST,
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "stock_test_db",
    "POSTGRES_USER": "ingest_test_user",
    "POSTGRES_PASSWORD": SECRET,
}

ERROR_KEYS = {
    "schema", "status", "command", "stage", "code",
    "database_outcome_may_be_unknown", "batches_completed", "sqlstate",
}
EVENT_RESULT_KEYS = {
    "schema", "command", "status", "manifest_sha256", "prepared",
    "parser_report", "claims",
}
INIT_RESULT_KEYS = {
    "schema", "command", "status", "universe_file_sha256", "universe_sha256",
    "universe_size", "batch_size", "batches_completed", "tables_created_count",
    "tables_checked_count", "receipt_schema", "claims",
}
FALSE_CLAIMS = {
    "historical_availability_verified": False,
    "source_authenticity_verified": False,
    "production_deployed": False,
}

# --------------------------------------------------------------------------
# Synthetic quote-csv-profile/1 texts
# --------------------------------------------------------------------------

TWSE_HEADER = [
    "證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價",
    "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差", "最後揭示買價",
    "最後揭示買量", "最後揭示賣價", "最後揭示賣量", "本益比", "",
]
TWSE_NOTES = [
    "漲跌(+/-)欄位符號說明:合成測試。",
    "當證券代號為認購(售)權證及認股權憑證時，合成測試。",
    "除境外指數股票型基金及外國股票第二上市外，合成測試。",
    "本統計資訊含一般、零股、盤後定價、鉅額交易，合成測試。",
]
# 1101 is in the universe (last_sell uses the TWSE missing marker -> NaN);
# 2330 is not in the universe (numeric fields not validated).
TWSE_ROWS = [
    ["1101", "合成甲", "1,000", "10", "35,000", "35.00", "35.50", "34.90",
     "35.10", "+", "0.10", "35.05", "5", "--", "0", "10.5", ""],
    ["2330", "合成乙", "5,000", "20", "3,000,000", "600.00", "605.00", "598.00",
     "600.00", "+", "1.00", "600.00", "1", "601.00", "1", "20.1", ""],
]

TPEX_TITLE = "上櫃股票行情(含等價、零股、盤後、鉅額交易)"
TPEX_HEADER = [
    "代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數",
    "成交金額(元)", "成交筆數", "最後買價", "最後買量(千股)", "最後賣價",
    "最後賣量(千股)", "發行股數", "次日參考價", "次日漲停價", "次日跌停價",
]
TPEX_ROW_6488 = [
    "6488", "合成丙", "500.00", "+1.00", "498.00", "502.00", "497.00", "500.10",
    "2,000", "1,000,200", "15", "499.50", "1", "500.00", "2", "435,000,000",
    "500.00", "550.00", "450.00",
]
TPEX_MANAGED_ROW = [
    "5555", "合成丁", "10.00", "0.00", "10.00", "10.00", "10.00", "10.00",
    "1,000", "10,000", "1", "---", "0", "---", "0", "1,000,000",
    "10.00", "11.00", "9.00",
]
TPEX_NOTE = "註：ETF證券代號第六碼為K、C者，合成測試。"
TPEX_STATS = [
    ["上櫃家數", "2", ""],
    ["總成交金額", "1,010,200", ""],
    ["總成交股數", "3,000", ""],
    ["總成交筆數", "16", ""],
]


def csv_line(cells):
    return ",".join('"' + cell.replace('"', '""') + '"' for cell in cells)


def roc_parts(iso):
    year, month, day = (int(part) for part in iso.split("-"))
    return year - 1911, month, day


def make_twse_text(iso=DATE, rows=None, bom=False, nl="\r\n", terminator=True):
    year, month, day = roc_parts(iso)
    lines = [
        csv_line(["%d年%02d月%02d日 價格指數(臺灣證券交易所)" % (year, month, day)]),
        csv_line(TWSE_HEADER),
    ]
    lines += [csv_line(row) for row in (TWSE_ROWS if rows is None else rows)]
    if terminator:
        lines.append(csv_line(["備註:"]))
        lines += [csv_line([note]) for note in TWSE_NOTES]
    text = nl.join(lines) + nl
    return "﻿" + text if bom else text


def make_tpex_text(iso=DATE, rows=None, nl="\r\n"):
    year, month, day = roc_parts(iso)
    lines = [
        csv_line([TPEX_TITLE]),
        csv_line(["資料日期:%d/%02d/%02d" % (year, month, day)]),
        csv_line(TPEX_HEADER),
    ]
    lines += [csv_line(row) for row in ([TPEX_ROW_6488] if rows is None else rows)]
    lines.append(csv_line(["管理股票"]))
    lines.append(csv_line(TPEX_HEADER))
    lines.append(csv_line(TPEX_MANAGED_ROW))
    lines.append(csv_line([TPEX_NOTE]))
    lines += [csv_line(row) for row in TPEX_STATS]
    return nl.join(lines) + nl


def legacy_archive(text, protocol=4):
    """Build the documented narrow legacy grammar by hand (no serializer used)."""
    payload = text.encode("utf-8")
    if protocol in (2, 3):
        raw = (bytes((0x80, protocol, 0x58)) + struct.pack("<I", len(payload))
               + payload + b"\x71\x00\x2e")
    else:
        raw = (bytes((0x80, protocol, 0x8D)) + struct.pack("<Q", len(payload))
               + payload + b"\x94\x2e")
    return base64.b64encode(raw)


# --------------------------------------------------------------------------
# Generic helpers
# --------------------------------------------------------------------------


def sha(data):
    return hashlib.sha256(data).hexdigest()


def semantic(ids):
    return sha(json.dumps(sorted(ids), separators=(",", ":")).encode("ascii"))


def write(root, name, data):
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, name)
    with open(path, "wb") as handle:
        handle.write(data)
    return path


def build_case(root, *, twse_text=None, tpex_text=None, universe=None,
               universe_bytes=None, twse_encoding="utf8", tpex_encoding="utf8",
               twse_protocol=4, tpex_protocol=2, bodies=None, event=None,
               mutate=None, manifest_bytes=None, manifest_name="manifest.json"):
    """Write universe, both market files and a manifest; return a namespace."""
    texts = {
        "twse": make_twse_text() if twse_text is None else twse_text,
        "tpex": make_tpex_text() if tpex_text is None else tpex_text,
    }
    encodings = {"twse": twse_encoding, "tpex": tpex_encoding}
    protocols = {"twse": twse_protocol, "tpex": tpex_protocol}
    if universe_bytes is None:
        universe_bytes = json.dumps(UNIVERSE if universe is None else universe).encode("utf-8")
    write(root, "universe.json", universe_bytes)
    markets = {}
    for market in ("twse", "tpex"):
        text_bytes = texts[market].encode("utf-8")
        if encodings[market] == "utf8":
            name = market + ".txt"
            body = text_bytes
        else:
            name = market + ".archive"
            body = legacy_archive(texts[market], protocols[market])
        if bodies and market in bodies:
            body = bodies[market]
        write(root, name, body)
        markets[market] = {
            "path": name,
            "encoding": encodings[market],
            "sha256": sha(body),
            "text_sha256": sha(text_bytes),
        }
    ev = {
        "event_id": EVENT_ID,
        "source_date": DATE,
        "revision": 1,
        "parent_event_id": None,
        "observed_at": OBSERVED,
    }
    if event:
        ev.update(event)
    doc = {
        "schema": "offline-quote-input/1",
        "event": ev,
        "universe": {"path": "universe.json", "sha256": sha(universe_bytes)},
        "markets": markets,
    }
    if mutate is not None:
        mutate(doc)
    if manifest_bytes is None:
        manifest_bytes = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    path = write(root, manifest_name, manifest_bytes)
    return types.SimpleNamespace(
        root=root, manifest=path, manifest_sha=sha(manifest_bytes), doc=doc,
        texts=texts, universe_bytes=universe_bytes,
    )


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = oi.main(argv)
    return code, out.getvalue(), err.getvalue()


def _reject_constant(_name):
    raise AssertionError("non-finite constant in output")


def inspect_argv(case):
    return ["inspect", "--manifest", case.manifest,
            "--expected-manifest-sha256", case.manifest_sha]


def apply_argv(case):
    return ["apply", "--manifest", case.manifest,
            "--expected-manifest-sha256", case.manifest_sha]


_REAL_DEPS = None


def real_deps():
    global _REAL_DEPS
    if _REAL_DEPS is None:
        _REAL_DEPS = oi.load_pinned_dependencies()
    return _REAL_DEPS


def copy_dependencies(dst):
    os.makedirs(dst, exist_ok=True)
    src = oi._dependency_dir()
    for name in oi.DEPENDENCY_ORDER:
        with open(os.path.join(src, name + ".py"), "rb") as handle:
            data = handle.read()
        write(dst, name + ".py", data)
    return dst


class BaseCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="offline-ingest-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    # ---- output assertions ----

    def assert_clean(self, *texts):
        for text in texts:
            for needle in (SECRET, SECRET_HOST, SECRET_PATH, self.tmp, "Traceback"):
                self.assertNotIn(needle, text)

    def assert_error(self, result, *, code, stage=None, exit_code=2, command="__any__",
                     unknown=None, batches=None, sqlstate="__any__"):
        rc, out, err = result
        self.assertEqual(rc, exit_code)
        self.assertEqual(out, "")
        self.assertTrue(err.endswith("\n"))
        self.assertEqual(err.count("\n"), 1)
        doc = json.loads(err, parse_constant=_reject_constant)
        self.assertEqual(set(doc), ERROR_KEYS)
        self.assertEqual(doc["schema"], "offline-quote-error/1")
        self.assertEqual(doc["status"], "error")
        self.assertEqual(doc["code"], code)
        self.assertIs(type(doc["database_outcome_may_be_unknown"]), bool)
        self.assertIs(type(doc["batches_completed"]), int)
        self.assertIn(doc["command"], ("inspect", "apply", "init", None))
        if doc["sqlstate"] is not None:
            self.assertRegex(doc["sqlstate"], r"\A[0-9A-Z]{5}\Z")
        if stage is not None:
            self.assertEqual(doc["stage"], stage)
        if command != "__any__":
            self.assertEqual(doc["command"], command)
        if unknown is not None:
            self.assertIs(doc["database_outcome_may_be_unknown"], unknown)
        if batches is not None:
            self.assertEqual(doc["batches_completed"], batches)
        if sqlstate != "__any__":
            self.assertEqual(doc["sqlstate"], sqlstate)
        self.assert_clean(out, err)
        return doc

    def assert_success(self, result):
        rc, out, err = result
        self.assertEqual(rc, 0, err)
        self.assertEqual(err, "")
        self.assertTrue(out.endswith("\n"))
        self.assertEqual(out.count("\n"), 1)
        self.assert_clean(out)
        return json.loads(out, parse_constant=_reject_constant)

    def assert_failure(self, ctx_manager, code, stage=None):
        exc = ctx_manager.exception
        self.assertEqual(exc.code, code)
        if stage is not None:
            self.assertEqual(exc.stage, stage)
        self.assertNotIn(SECRET, str(exc))


# --------------------------------------------------------------------------
# Fake database backend (real exception classes, fake operations)
# --------------------------------------------------------------------------


class FakeConnection:
    def close(self):
        return None


def fake_receipt(event, status):
    return {
        "status": status,
        "event_id": event["event_id"],
        "source_date": event["source_date"].isoformat(),
        "revision": event["revision"],
        "payload_sha256": "0" * 64,
        "submitted": 2,
        "changed": 2 if status == "applied" else 0,
        "original_changed": 2,
        "head_event_id": event["event_id"],
        "head_revision": event["revision"],
        "is_current_head": True,
    }


def raise_after_connect(exc):
    def hook(connect, *args):
        connect()
        raise exc
    return hook


class FakeBackend:
    def __init__(self):
        self.real = real_deps()
        self.calls = []
        self.receipt_status = "applied"
        self.submit_hook = None
        self.bootstrap_hooks = {}
        self.init_hook = None
        self.connect_error = None
        self.connect_impl = None
        self.fresh = True
        self.pg_env_at_connect = None
        self.submitted_event = None

    # ---- inspection ----

    def names(self):
        return [call[0] if isinstance(call, tuple) else call for call in self.calls]

    def batches(self):
        return [call[1] for call in self.calls if isinstance(call, tuple) and call[0] == "bootstrap"]

    # ---- ingestion fakes ----

    def connect_from_env(self, env, *, attempts, delay):
        self.calls.append(("connect", dict(env), attempts, delay))
        self.pg_env_at_connect = sorted(k for k in os.environ if k.startswith("PG"))
        if self.connect_impl is not None:
            return self.connect_impl(env, attempts=attempts, delay=delay)
        if self.connect_error is not None:
            raise self.connect_error
        return FakeConnection()

    def bootstrap(self, connect, batch):
        self.calls.append(("bootstrap", list(batch)))
        number = len(self.batches())
        hook = self.bootstrap_hooks.get(number)
        if hook is not None:
            return hook(connect, batch)
        connect()
        created = []
        if self.fresh:
            if number == 1:
                created += ["date", "pe_date", "stock_name"]
            created += ["s_" + stock_id for stock_id in batch]
        checked = ["date", "pe_date", "stock_name"] + ["s_" + stock_id for stock_id in batch]
        return {"tables_created": created, "tables_checked": checked}

    # ---- receipts fakes ----

    def prepare_event(self, event, rows):
        self.calls.append("prepare")
        return self.real.receipts.prepare_event(event, rows)

    def submit_event(self, connect, event, rows):
        self.calls.append("submit")
        self.submitted_event = dict(event)
        if self.submit_hook is not None:
            return self.submit_hook(connect, event, rows)
        connect()
        return fake_receipt(event, self.receipt_status)

    def initialize_receipts(self, connect):
        self.calls.append("initialize_receipts")
        if self.init_hook is not None:
            return self.init_hook(connect)
        connect()
        if self.fresh:
            return {
                "schema_created": True,
                "tables_created": ["stock_ingest.quote_heads_v1", "stock_ingest.quote_receipts_v1"],
            }
        return {"schema_created": False, "tables_created": []}

    def deps(self):
        real = self.real
        ingestion = types.SimpleNamespace(
            IngestionError=real.ingestion.IngestionError,
            InputError=real.ingestion.InputError,
            ConnectionFailure=real.ingestion.ConnectionFailure,
            DatabaseFailure=real.ingestion.DatabaseFailure,
            SchemaMismatch=real.ingestion.SchemaMismatch,
            connect_from_env=self.connect_from_env,
            bootstrap=self.bootstrap,
        )
        receipts = types.SimpleNamespace(
            EventConflict=real.receipts.EventConflict,
            SchemaMismatch=real.receipts.SchemaMismatch,
            prepare_event=self.prepare_event,
            submit_event=self.submit_event,
            initialize_receipts=self.initialize_receipts,
        )
        return real._replace(ingestion=ingestion, receipts=receipts)


# ==========================================================================
# Arguments / CLI surface (no dependencies needed)
# ==========================================================================


class TestArguments(BaseCase):
    def test_help_exit_zero_on_stdout(self):
        rc, out, err = run_cli(["--help"])
        self.assertEqual(rc, 0)
        self.assertIn("inspect", out)
        self.assertIn("init", out)
        self.assertEqual(err, "")

    def test_subcommand_help(self):
        for command in ("inspect", "apply", "init"):
            with self.subTest(command=command):
                rc, out, err = run_cli([command, "--help"])
                self.assertEqual(rc, 0)
                self.assertIn("--expected-", out)
                self.assertEqual(err, "")

    def test_main_argv_none_reads_sys_argv(self):
        with mock.patch.object(sys, "argv", ["offline_ingest.py", "--help"]):
            rc, out, _err = run_cli(None)
        self.assertEqual(rc, 0)
        self.assertIn("inspect", out)

    def test_no_arguments_is_usage_error(self):
        self.assert_error(run_cli([]), code="usage_error", stage="arguments", command=None)

    def test_unknown_option_and_values_not_echoed(self):
        argv = ["inspect", "--manifest", SECRET_PATH, "--expected-manifest-sha256",
                "0" * 64, "--password=" + SECRET]
        self.assert_error(run_cli(argv), code="usage_error", command="inspect")

    def test_unknown_command_not_echoed(self):
        self.assert_error(run_cli(["deploy-" + SECRET]), code="usage_error", command=None)

    def test_missing_required_option(self):
        self.assert_error(run_cli(["init", "--universe", SECRET_PATH]),
                          code="usage_error", command="init")

    def test_duplicate_option_rejected(self):
        argv = ["inspect", "--manifest", "a", "--manifest", SECRET_PATH,
                "--expected-manifest-sha256", "0" * 64]
        self.assert_error(run_cli(argv), code="usage_error")

    def test_abbreviation_rejected(self):
        argv = ["inspect", "--man", "x", "--expected-manifest-sha256", "0" * 64]
        self.assert_error(run_cli(argv), code="usage_error")

    def test_no_output_password_or_dsn_options(self):
        base = ["apply", "--manifest", "m", "--expected-manifest-sha256", "0" * 64]
        for extra in (["--output", SECRET_PATH], ["--password", SECRET],
                      ["--dsn", "postgresql://u:" + SECRET + "@" + SECRET_HOST + "/db"],
                      ["--env-file", SECRET_PATH]):
            with self.subTest(extra=extra[0]):
                self.assert_error(run_cli(base + extra), code="usage_error")

    def test_wrong_option_for_command(self):
        argv = ["init", "--manifest", "m", "--expected-manifest-sha256", "0" * 64]
        self.assert_error(run_cli(argv), code="usage_error", command="init")

    def test_expected_hash_format_checked_before_any_read(self):
        bad_values = ["A" * 64, "0" * 63, "0" * 65, "g" * 64, " " + "0" * 64, ""]
        for value in bad_values:
            for command, option in (("inspect", "--manifest"), ("apply", "--manifest"),
                                    ("init", "--universe")):
                flag = "--expected-universe-sha256" if command == "init" \
                    else "--expected-manifest-sha256"
                with self.subTest(value=value, command=command):
                    with mock.patch.object(oi, "read_bounded_file") as reader:
                        result = run_cli([command, option, SECRET_PATH, flag, value])
                    reader.assert_not_called()
                    self.assert_error(result, code="hash_format_invalid",
                                      stage="arguments", command=command)

    def test_missing_file_does_not_echo_path(self):
        argv = ["inspect", "--manifest", SECRET_PATH, "--expected-manifest-sha256", "0" * 64]
        self.assert_error(run_cli(argv), code="file_unreadable", stage="manifest",
                          command="inspect", unknown=False, batches=0, sqlstate=None)


# ==========================================================================
# Strict JSON
# ==========================================================================


class TestStrictJson(BaseCase):
    def test_valid_documents(self):
        self.assertEqual(oi.strict_json_loads(b'{"a": [1, 2.5, "x", null]}', "manifest"),
                         {"a": [1, 2.5, "x", None]})
        self.assertEqual(oi.strict_json_loads(b' ["1101"] \n', "universe"), ["1101"])

    def test_rejections(self):
        cases = {
            "duplicate_top": b'{"a": 1, "a": 1}',
            "duplicate_nested": b'{"a": {"b": 1, "b": 2}}',
            "nan": b'{"a": NaN}',
            "infinity": b'{"a": Infinity}',
            "neg_infinity": b'[-Infinity]',
            "float_overflow": b'[1e999]',
            "neg_float_overflow": b'[-1e999]',
            "trailing_garbage": b'{"a": 1} x',
            "two_documents": b'{"a": 1}{"b": 2}',
            "invalid_utf8": b'["\xff\xfe"]',
            "overlong_utf8": b'["\xc0\xaf"]',
            "utf8_bom": b'\xef\xbb\xbf["1101"]',
            "empty": b"",
            "single_quotes": b"{'a': 1}",
            "deep_nesting": b"[" * 200000,
            "secret_echo": ('{"' + SECRET + '": ').encode("ascii"),
        }
        for label, raw in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(oi.CliFailure) as ctx:
                    oi.strict_json_loads(raw, "manifest")
                self.assert_failure(ctx, "json_invalid", "manifest")

    def test_non_bytes_rejected(self):
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.strict_json_loads('{"a": 1}', "manifest")
        self.assert_failure(ctx, "json_invalid")


# ==========================================================================
# Bounded file reading
# ==========================================================================


class TestBoundedRead(BaseCase):
    def test_regular_file_and_exact_limit(self):
        path = write(self.tmp, "f.bin", b"x" * 10)
        self.assertEqual(oi.read_bounded_file(path, 10, "manifest"), b"x" * 10)

    def test_one_byte_over_limit(self):
        path = write(self.tmp, "f.bin", b"x" * 11)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.read_bounded_file(path, 10, "manifest")
        self.assert_failure(ctx, "file_too_large", "manifest")

    def test_growth_after_fstat_detected_by_bounded_read(self):
        path = write(self.tmp, "f.bin", b"x" * 20)
        real_fstat = os.fstat

        def lying_fstat(fd):
            fields = list(real_fstat(fd))
            fields[6] = 1  # st_size: pretend the file was small at fstat time
            return os.stat_result(fields)

        with mock.patch.object(oi.os, "fstat", side_effect=lying_fstat):
            with self.assertRaises(oi.CliFailure) as ctx:
                oi.read_bounded_file(path, 10, "twse")
        self.assert_failure(ctx, "file_too_large", "twse")

    def test_open_flags(self):
        path = write(self.tmp, "f.bin", b"abc")
        seen = []
        real_open = os.open

        def spy(p, flags, *args, **kwargs):
            seen.append(flags)
            return real_open(p, flags, *args, **kwargs)

        with mock.patch.object(oi.os, "open", side_effect=spy):
            oi.read_bounded_file(path, 10, "manifest")
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0] & os.O_NOFOLLOW)
        self.assertTrue(seen[0] & os.O_NONBLOCK)
        if hasattr(os, "O_CLOEXEC"):
            self.assertTrue(seen[0] & os.O_CLOEXEC)

    def test_symlink_rejected(self):
        target = write(self.tmp, "target.bin", b"abc")
        link = os.path.join(self.tmp, "link.bin")
        os.symlink(target, link)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.read_bounded_file(link, 10, "manifest")
        self.assert_failure(ctx, "file_unreadable")

    def test_symlink_to_directory_rejected(self):
        link = os.path.join(self.tmp, "dirlink")
        os.symlink(self.tmp, link)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.read_bounded_file(link, 10, "manifest")
        self.assert_failure(ctx, "file_unreadable")

    def test_directory_rejected(self):
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.read_bounded_file(self.tmp, 10, "manifest")
        self.assert_failure(ctx, "file_not_regular")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no mkfifo")
    def test_fifo_rejected_without_blocking(self):
        fifo = os.path.join(self.tmp, "fifo")
        os.mkfifo(fifo)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.read_bounded_file(fifo, 10, "manifest")
        self.assert_failure(ctx, "file_not_regular")

    def test_missing_and_bad_paths(self):
        for path in (os.path.join(self.tmp, "missing"), "", "a\x00b", None):
            with self.subTest(path=repr(path)):
                with self.assertRaises(oi.CliFailure) as ctx:
                    oi.read_bounded_file(path, 10, "manifest")
                self.assert_failure(ctx, "file_unreadable")

    def test_fixed_caps(self):
        self.assertEqual(oi.MANIFEST_MAX_BYTES, 64 * 1024)
        self.assertEqual(oi.UNIVERSE_MAX_BYTES, 256 * 1024)
        self.assertEqual(oi.DEPENDENCY_MAX_BYTES, 256 * 1024)
        self.assertEqual(oi.UTF8_BODY_MAX_BYTES, 8 * 1024 * 1024)
        self.assertEqual(oi.ARCHIVE_MAX_BYTES, 16 * 1024 * 1024)


# ==========================================================================
# Manifest validation
# ==========================================================================


def base_manifest_doc():
    return {
        "schema": "offline-quote-input/1",
        "event": {
            "event_id": EVENT_ID,
            "source_date": DATE,
            "revision": 1,
            "parent_event_id": None,
            "observed_at": OBSERVED,
        },
        "universe": {"path": "universe.json", "sha256": "a" * 64},
        "markets": {
            "twse": {"path": "twse.txt", "encoding": "utf8",
                     "sha256": "b" * 64, "text_sha256": "c" * 64},
            "tpex": {"path": "tpex.archive", "encoding": "legacy-string-base64",
                     "sha256": "d" * 64, "text_sha256": "e" * 64},
        },
    }


def _set(*path_and_value):
    *path, value = path_and_value

    def mutate(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return mutate


def _del(*path):
    def mutate(doc):
        target = doc
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]
    return mutate


def _event(**fields):
    def mutate(doc):
        doc["event"].update(fields)
    return mutate


class TestManifestValidation(BaseCase):
    def test_valid_manifest_normalized(self):
        spec = oi.validate_manifest(base_manifest_doc())
        self.assertEqual(spec["event_id"], EVENT_ID)
        self.assertIs(type(spec["source_date"]), datetime.date)
        self.assertEqual(spec["source_date"], datetime.date(2024, 1, 2))
        self.assertIs(type(spec["observed_at"]), datetime.datetime)
        self.assertIs(spec["observed_at"].tzinfo, datetime.timezone.utc)
        self.assertEqual(spec["observed_at"],
                         datetime.datetime(2024, 1, 2, 14, 30, tzinfo=datetime.timezone.utc))
        self.assertEqual(spec["markets"]["tpex"]["path"], "tpex.archive")
        self.assertIsNone(spec["parent_event_id"])

    def test_valid_revision_two(self):
        doc = base_manifest_doc()
        doc["event"].update(revision=2, parent_event_id=EVENT_ID_2)
        spec = oi.validate_manifest(doc)
        self.assertEqual(spec["revision"], 2)
        self.assertEqual(spec["parent_event_id"], EVENT_ID_2)

    def test_uuid_case_is_significant(self):
        upper = EVENT_ID_2.upper()
        self.assertNotEqual(upper, EVENT_ID_2)
        doc = base_manifest_doc()
        doc["event"]["event_id"] = EVENT_ID_2
        self.assertEqual(oi.validate_manifest(doc)["event_id"], EVENT_ID_2)
        doc = base_manifest_doc()
        doc["event"]["event_id"] = upper
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.validate_manifest(doc)
        self.assert_failure(ctx, "schema_invalid", "manifest")

    def test_microseconds_kept(self):
        doc = base_manifest_doc()
        doc["event"]["observed_at"] = "2024-01-02T14:30:00.123456Z"
        self.assertEqual(oi.validate_manifest(doc)["observed_at"].microsecond, 123456)

    def test_rejections(self):
        cases = [
            ("not_dict", lambda d: d.clear()),
            ("extra_top_key", _set("extra", 1)),
            ("missing_markets", _del("markets")),
            ("schema_wrong", _set("schema", "offline-quote-input/2")),
            ("schema_type", _set("schema", ["offline-quote-input/1"])),
            ("event_extra", _set("event", "x", 1)),
            ("event_missing", _del("event", "observed_at")),
            ("event_not_dict", _set("event", [])),
            # EVENT_ID is all digits, so .upper() would be a no-op; use the
            # alphabetic EVENT_ID_2 so the uppercase form genuinely differs.
            ("uuid_upper", _event(event_id=EVENT_ID_2.upper())),
            ("uuid_braces", _event(event_id="{" + EVENT_ID + "}")),
            ("uuid_no_hyphen", _event(event_id=EVENT_ID.replace("-", ""))),
            ("uuid_int", _event(event_id=1)),
            ("date_invalid_day", _event(source_date="2024-02-30")),
            ("date_short", _event(source_date="2024-1-02")),
            ("date_compact", _event(source_date="20240102")),
            ("date_with_time", _event(source_date="2024-01-02T00:00:00")),
            ("date_int", _event(source_date=20240102)),
            ("date_year0", _event(source_date="0000-01-01")),
            ("date_fullwidth", _event(source_date="２０２４-01-02")),
            ("rev_zero", _event(revision=0)),
            ("rev_negative", _event(revision=-1)),
            ("rev_too_big", _event(revision=2147483648)),
            ("rev_bool", _event(revision=True)),
            ("rev_float", _event(revision=1.0)),
            ("rev_str", _event(revision="1")),
            ("rev_none", _event(revision=None)),
            ("rev1_with_parent", _event(parent_event_id=EVENT_ID_2)),
            ("rev2_without_parent", _event(revision=2)),
            ("rev2_parent_self", _event(revision=2, parent_event_id=EVENT_ID)),
            ("rev2_parent_upper", _event(revision=2, parent_event_id=EVENT_ID_2.upper())),
            ("observed_no_micro", _event(observed_at="2024-01-02T14:30:00Z")),
            ("observed_offset", _event(observed_at="2024-01-02T14:30:00.000000+00:00")),
            ("observed_5_digits", _event(observed_at="2024-01-02T14:30:00.00000Z")),
            ("observed_7_digits", _event(observed_at="2024-01-02T14:30:00.0000000Z")),
            ("observed_bad_month", _event(observed_at="2024-13-01T14:30:00.000000Z")),
            ("observed_hour_24", _event(observed_at="2024-01-02T24:00:00.000000Z")),
            ("observed_space", _event(observed_at="2024-01-02 14:30:00.000000Z")),
            ("observed_lower_z", _event(observed_at="2024-01-02T14:30:00.000000z")),
            ("observed_none", _event(observed_at=None)),
            ("universe_dot_path", _set("universe", "path", "./universe.json")),
            ("universe_traversal", _set("universe", "path", "../universe.json")),
            ("universe_abs", _set("universe", "path", "/tmp/universe.json")),
            ("universe_case", _set("universe", "path", "Universe.json")),
            ("universe_extra", _set("universe", "size", 3)),
            ("universe_sha_upper", _set("universe", "sha256", "A" * 64)),
            ("universe_sha_short", _set("universe", "sha256", "a" * 63)),
            ("markets_extra", _set("markets", "otc", {})),
            ("markets_missing", _del("markets", "tpex")),
            ("market_extra_key", _set("markets", "twse", "x", 1)),
            ("market_missing_key", _del("markets", "twse", "text_sha256")),
            ("encoding_dash", _set("markets", "twse", "encoding", "utf-8")),
            ("encoding_base64", _set("markets", "twse", "encoding", "base64")),
            ("path_wrong_suffix", _set("markets", "twse", "path", "twse.archive")),
            ("path_other_market", _set("markets", "twse", "path", "tpex.txt")),
            ("path_traversal", _set("markets", "twse", "path", "../twse.txt")),
            ("path_abs", _set("markets", "twse", "path", "/abs/twse.txt")),
            ("path_subdir", _set("markets", "twse", "path", "sub/twse.txt")),
            ("path_case", _set("markets", "twse", "path", "twse.TXT")),
            ("legacy_path_txt", _set("markets", "tpex", "path", "tpex.txt")),
            ("market_sha_upper", _set("markets", "tpex", "sha256", "D" * 64)),
            ("market_text_sha_none", _set("markets", "tpex", "text_sha256", None)),
        ]
        for label, mutate in cases:
            with self.subTest(label=label):
                doc = copy.deepcopy(base_manifest_doc())
                mutate(doc)
                with self.assertRaises(oi.CliFailure) as ctx:
                    oi.validate_manifest(doc)
                self.assert_failure(ctx, "schema_invalid", "manifest")

    def test_non_dict_documents(self):
        for doc in (None, [], "x", 1):
            with self.subTest(doc=repr(doc)):
                with self.assertRaises(oi.CliFailure):
                    oi.validate_manifest(doc)


# ==========================================================================
# Universe
# ==========================================================================


class TestUniverse(BaseCase):
    def test_sorted_and_semantic_hash_distinct_from_file_hash(self):
        raw = b'[\n  "6488",\n  "1101",\n  "9999"\n]\n'
        ids, digest = oi.parse_universe_bytes(raw)
        self.assertEqual(ids, ("1101", "6488", "9999"))
        self.assertEqual(digest, semantic(UNIVERSE))
        self.assertEqual(digest, oi.semantic_universe_sha256(ids))
        self.assertNotEqual(digest, sha(raw))

    def test_rejections(self):
        cases = {
            "empty_list": b"[]",
            "object": b'{"1101": true}',
            "string": b'"1101"',
            "int_item": b"[1101]",
            "bool_item": b"[true]",
            "null_item": b"[null]",
            "nested": b'[["1101"]]',
            "duplicate": b'["1101", "1101"]',
            "too_short": b'["12"]',
            "too_long": b'["1234567890123"]',
            "letters": b'["11a1"]',
            "space": b'[" 1101"]',
            "fullwidth_digits": b'["\\uff11\\uff11\\uff10\\uff11"]',
            "too_many": json.dumps([str(100000 + i) for i in range(10001)]).encode(),
        }
        for label, raw in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(oi.CliFailure) as ctx:
                    oi.parse_universe_bytes(raw)
                self.assertIn(ctx.exception.code, ("universe_invalid", "json_invalid"))
                self.assertEqual(ctx.exception.stage, "universe")

    def test_maximum_size_accepted(self):
        raw = json.dumps([str(100000 + i) for i in range(10000)]).encode()
        ids, _digest = oi.parse_universe_bytes(raw)
        self.assertEqual(len(ids), 10000)


# ==========================================================================
# Manifest input loading (hash-before-decode, all hashes before parsing)
# ==========================================================================


class TestInputLoading(BaseCase):
    def load(self, case, expected=None):
        return oi.load_manifest_inputs(
            case.manifest, case.manifest_sha if expected is None else expected, oi.Context())

    def test_valid_inputs(self):
        case = build_case(self.tmp)
        inputs = self.load(case)
        self.assertEqual(inputs.manifest_sha256, case.manifest_sha)
        self.assertEqual(inputs.universe, ("1101", "6488", "9999"))
        self.assertEqual(inputs.universe_sha256, semantic(UNIVERSE))
        self.assertEqual(inputs.universe_file_sha256, sha(case.universe_bytes))
        self.assertEqual(set(inputs.markets), {"twse", "tpex"})

    def test_any_regular_manifest_name(self):
        case = build_case(self.tmp, manifest_name="input-manifest.v1.json")
        self.assertEqual(self.load(case).manifest_sha256, case.manifest_sha)

    def test_relative_manifest_path_uses_its_directory(self):
        case = build_case(self.tmp)
        with contextlib.chdir(self.tmp):
            inputs = oi.load_manifest_inputs("manifest.json", case.manifest_sha, oi.Context())
        self.assertEqual(inputs.manifest_sha256, case.manifest_sha)

    def test_manifest_hash_checked_before_json_decode(self):
        raw = b"\xff\xfe not json"
        path = write(self.tmp, "manifest.json", raw)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_manifest_inputs(path, "0" * 64, oi.Context())
        self.assert_failure(ctx, "hash_mismatch", "manifest")
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_manifest_inputs(path, sha(raw), oi.Context())
        self.assert_failure(ctx, "json_invalid", "manifest")

    def test_manifest_oversize(self):
        raw = b" " * (64 * 1024 + 1)
        path = write(self.tmp, "manifest.json", raw)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_manifest_inputs(path, sha(raw), oi.Context())
        self.assert_failure(ctx, "file_too_large", "manifest")

    def test_manifest_symlink_rejected(self):
        case = build_case(self.tmp)
        link = os.path.join(self.tmp, "link.json")
        os.symlink(case.manifest, link)
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_manifest_inputs(link, case.manifest_sha, oi.Context())
        self.assert_failure(ctx, "file_unreadable", "manifest")

    def test_universe_hash_checked_before_decode(self):
        case = build_case(self.tmp, universe_bytes=b"\xff not json",
                          mutate=_set("universe", "sha256", "0" * 64))
        with self.assertRaises(oi.CliFailure) as ctx:
            self.load(case)
        self.assert_failure(ctx, "hash_mismatch", "universe")

    def test_universe_decoded_only_after_both_market_hashes(self):
        # Universe bytes are invalid JSON but hash-correct; tpex hash is wrong.
        case = build_case(self.tmp, universe_bytes=b"not json",
                          mutate=_set("markets", "tpex", "sha256", "0" * 64))
        with self.assertRaises(oi.CliFailure) as ctx:
            self.load(case)
        self.assert_failure(ctx, "hash_mismatch", "tpex")

    def test_market_bodies_not_decoded_before_all_hashes(self):
        case = build_case(self.tmp, bodies={"twse": b"\xff\xfe\xfd"},
                          mutate=_set("markets", "tpex", "sha256", "0" * 64))
        with self.assertRaises(oi.CliFailure) as ctx:
            self.load(case)
        self.assert_failure(ctx, "hash_mismatch", "tpex")

    def test_universe_oversize(self):
        raw = b" " * (256 * 1024) + b"[]"
        case = build_case(self.tmp, universe_bytes=raw)
        with self.assertRaises(oi.CliFailure) as ctx:
            self.load(case)
        self.assert_failure(ctx, "file_too_large", "universe")

    def test_market_caps(self):
        case = build_case(self.tmp)
        with mock.patch.dict(oi._MARKET_CAP, {"utf8": 64}):
            with self.assertRaises(oi.CliFailure) as ctx:
                self.load(case)
        self.assert_failure(ctx, "file_too_large", "twse")
        case = build_case(os.path.join(self.tmp, "legacy"), twse_encoding="legacy-string-base64")
        with mock.patch.dict(oi._MARKET_CAP, {"legacy-string-base64": 64}):
            with self.assertRaises(oi.CliFailure) as ctx:
                self.load(case)
        self.assert_failure(ctx, "file_too_large", "twse")

    def test_market_symlink_rejected(self):
        case = build_case(self.tmp)
        real = os.path.join(self.tmp, "real-twse.txt")
        os.rename(os.path.join(self.tmp, "twse.txt"), real)
        os.symlink(real, os.path.join(self.tmp, "twse.txt"))
        with self.assertRaises(oi.CliFailure) as ctx:
            self.load(case)
        self.assert_failure(ctx, "file_unreadable", "twse")

    def test_market_directory_rejected(self):
        case = build_case(self.tmp)
        os.remove(os.path.join(self.tmp, "tpex.txt"))
        os.mkdir(os.path.join(self.tmp, "tpex.txt"))
        with self.assertRaises(oi.CliFailure) as ctx:
            self.load(case)
        self.assert_failure(ctx, "file_not_regular", "tpex")

    def test_body_files_only_siblings_of_manifest(self):
        case = build_case(os.path.join(self.tmp, "a"))
        os.remove(os.path.join(case.root, "universe.json"))
        other = os.path.join(self.tmp, "cwd")
        write(other, "universe.json", case.universe_bytes)
        with contextlib.chdir(other):
            with self.assertRaises(oi.CliFailure) as ctx:
                self.load(case)
        self.assert_failure(ctx, "file_unreadable", "universe")

    def test_cli_input_failures_never_load_dependencies(self):
        case = build_case(self.tmp, mutate=_set("markets", "tpex", "sha256", "0" * 64))
        with mock.patch.object(oi, "load_pinned_dependencies") as loader:
            result = run_cli(inspect_argv(case))
        loader.assert_not_called()
        self.assert_error(result, code="hash_mismatch", stage="tpex", command="inspect")


# ==========================================================================
# Pinned dependencies
# ==========================================================================


class TestDependencies(BaseCase):
    def test_pinned_hash_constants(self):
        self.assertEqual(oi.DEPENDENCY_SHA256, {
            "archive": "ac63e269868c8ab50970f0cf29f9384cb4bf17616cd1c3507d6e9d390513ad48",
            "quotes": "c95657ce0e334023296f393055367eac9cd03ab3a2a7f085400ba92fe390a29f",
            "ingestion": "150049c81af18d760817ecff864d59a70fcabfd424d703d2118906a3dea4fedf",
            "receipts": "fe785398d794e288cf6458378b7b99c778ea1927c8f1c52a308e8bdaa0f8e5b8",
        })

    def test_shipped_sources_verify(self):
        sources = oi.read_dependency_sources()
        self.assertEqual(set(sources), set(oi.DEPENDENCY_ORDER))
        for name, data in sources.items():
            self.assertEqual(sha(data), oi.DEPENDENCY_SHA256[name])

    def test_tampered_first_file_never_executed(self):
        deps_dir = copy_dependencies(os.path.join(self.tmp, "deps"))
        path = os.path.join(deps_dir, "archive.py")
        with open(path, "rb") as handle:
            data = handle.read()
        marker = b"import builtins\nbuiltins.OFFLINE_INGEST_TAMPER_EXECUTED = True\n"
        write(deps_dir, "archive.py", marker + data)
        self.addCleanup(lambda: builtins.__dict__.pop("OFFLINE_INGEST_TAMPER_EXECUTED", None))
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_pinned_dependencies(deps_dir)
        self.assert_failure(ctx, "dependency_hash_mismatch", "dependencies")
        self.assertFalse(hasattr(builtins, "OFFLINE_INGEST_TAMPER_EXECUTED"))

    def test_tampered_last_file_blocks_all_execution(self):
        deps_dir = copy_dependencies(os.path.join(self.tmp, "deps"))
        with open(os.path.join(deps_dir, "receipts.py"), "ab") as handle:
            handle.write(b"\n# modified\n")
        with mock.patch.object(oi, "exec_dependencies") as executor:
            with self.assertRaises(oi.CliFailure) as ctx:
                oi.load_pinned_dependencies(deps_dir)
        executor.assert_not_called()
        self.assert_failure(ctx, "dependency_hash_mismatch", "dependencies")

    def test_missing_or_symlinked_dependency(self):
        deps_dir = copy_dependencies(os.path.join(self.tmp, "deps"))
        os.remove(os.path.join(deps_dir, "quotes.py"))
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_pinned_dependencies(deps_dir)
        self.assert_failure(ctx, "file_unreadable", "dependencies")
        os.symlink(os.path.join(oi._dependency_dir(), "quotes.py"),
                   os.path.join(deps_dir, "quotes.py"))
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_pinned_dependencies(deps_dir)
        self.assert_failure(ctx, "file_unreadable", "dependencies")

    def test_dependency_oversize(self):
        deps_dir = copy_dependencies(os.path.join(self.tmp, "deps"))
        write(deps_dir, "ingestion.py", b"#" * (256 * 1024 + 1))
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.load_pinned_dependencies(deps_dir)
        self.assert_failure(ctx, "file_too_large", "dependencies")

    def test_exec_rehashes_bytes(self):
        sources = oi.read_dependency_sources()
        sources["quotes"] = sources["quotes"] + b"\n"
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.exec_dependencies(sources)
        self.assert_failure(ctx, "dependency_hash_mismatch")
        with self.assertRaises(oi.CliFailure) as ctx:
            oi.exec_dependencies({"archive": b""})
        self.assert_failure(ctx, "dependency_load_failed")

    @needs_runtime
    def test_verified_modules_bound_and_cwd_modules_ignored(self):
        plant = os.path.join(self.tmp, "plant")
        marker = b"import builtins\nbuiltins.OFFLINE_INGEST_PLANTED = True\n"
        for name in oi.DEPENDENCY_ORDER:
            write(plant, name + ".py", marker)
        self.addCleanup(lambda: builtins.__dict__.pop("OFFLINE_INGEST_PLANTED", None))
        before = {name: sys.modules.get(name) for name in oi.DEPENDENCY_ORDER}
        saved_path = list(sys.path)
        try:
            sys.path.insert(0, plant)
            with contextlib.chdir(plant):
                deps = oi.load_pinned_dependencies()
        finally:
            sys.path[:] = saved_path
        self.assertFalse(hasattr(builtins, "OFFLINE_INGEST_PLANTED"))
        self.assertIs(deps.receipts.ingestion, deps.ingestion)
        self.assertIs(deps.receipts.InputError, deps.ingestion.InputError)
        self.assertEqual(deps.quotes.SINGLE_SCHEMA, "quote-csv-profile/1")
        self.assertEqual({name: sys.modules.get(name) for name in oi.DEPENDENCY_ORDER}, before)
        self.assertEqual(sys.path, saved_path)

    @needs_runtime
    def test_every_command_reverifies(self):
        case = build_case(os.path.join(self.tmp, "case"))
        deps_dir = copy_dependencies(os.path.join(self.tmp, "deps"))
        with mock.patch.object(oi, "DEPENDENCY_DIR", deps_dir), \
                mock.patch.object(oi, "read_dependency_sources",
                                  wraps=oi.read_dependency_sources) as spy:
            self.assert_success(run_cli(inspect_argv(case)))
            self.assert_success(run_cli(inspect_argv(case)))
            self.assertEqual(spy.call_count, 2)
            with open(os.path.join(deps_dir, "quotes.py"), "ab") as handle:
                handle.write(b"\n# changed after first run\n")
            result = run_cli(inspect_argv(case))
        self.assert_error(result, code="dependency_hash_mismatch",
                          stage="dependencies", exit_code=2, command="inspect")


# ==========================================================================
# inspect (real archive/quotes/prepare_event, never a database)
# ==========================================================================


@needs_runtime
class TestInspect(BaseCase):
    def inspect(self, case, env=None, clear=False):
        with mock.patch.dict(os.environ, env or {}, clear=clear), \
                mock.patch.object(oi, "_ConnectionFactory",
                                  side_effect=AssertionError("no DB in inspect")), \
                mock.patch.object(oi, "read_postgres_env",
                                  side_effect=AssertionError("no env in inspect")):
            return run_cli(inspect_argv(case))

    def test_success_shape(self):
        case = build_case(self.tmp)
        doc = self.assert_success(self.inspect(case))
        self.assertEqual(set(doc), EVENT_RESULT_KEYS)
        self.assertEqual(doc["schema"], "offline-quote-result/1")
        self.assertEqual(doc["command"], "inspect")
        self.assertEqual(doc["status"], "prepared")
        self.assertEqual(doc["manifest_sha256"], case.manifest_sha)
        self.assertEqual(doc["claims"], FALSE_CLAIMS)
        prepared = doc["prepared"]
        self.assertEqual(set(prepared), {"metadata", "payload_sha256", "submitted"})
        self.assertEqual(prepared["submitted"], 2)
        self.assertRegex(prepared["payload_sha256"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(prepared["metadata"], {
            "event_id": EVENT_ID,
            "source_date": DATE,
            "revision": 1,
            "parent_event_id": None,
            "observed_at": OBSERVED,
            "parser_profile": "quote-csv-profile/1",
            "universe_sha256": semantic(UNIVERSE),
            "twse_sha256": case.doc["markets"]["twse"]["text_sha256"],
            "tpex_sha256": case.doc["markets"]["tpex"]["text_sha256"],
        })
        report = doc["parser_report"]
        self.assertEqual(report["schema"], "quote-day-profile/1")
        self.assertEqual(report["selected_rows"], 2)
        self.assertEqual(report["universe_sha256"], semantic(UNIVERSE))
        self.assertEqual(report["market_reports"]["twse"]["missing_by_field"]["last_sell"], 1)

    def test_no_raw_rows_or_nan_in_output(self):
        case = build_case(self.tmp)
        rc, out, _err = self.inspect(case)
        self.assertEqual(rc, 0)
        self.assertNotIn("NaN", out)
        self.assertNotIn("合成甲", out)
        self.assertNotIn('"values"', out)

    def test_missing_env_is_fine(self):
        self.assert_success(self.inspect(build_case(self.tmp), clear=True))

    def test_poison_env_never_used_or_printed(self):
        poison = {"POSTGRES_PASSWORD": SECRET, "POSTGRES_HOST": SECRET_HOST,
                  "POSTGRES_PORT": "not-a-port", "PGPASSWORD": SECRET, "PGHOST": SECRET_HOST}
        self.assert_success(self.inspect(build_case(self.tmp), env=poison))

    def test_revision_two_prepares_without_db(self):
        case = build_case(self.tmp, event={"revision": 2, "parent_event_id": EVENT_ID_2})
        doc = self.assert_success(self.inspect(case))
        self.assertEqual(doc["prepared"]["metadata"]["parent_event_id"], EVENT_ID_2)

    def test_archive_and_utf8_prepare_identically(self):
        plain = build_case(os.path.join(self.tmp, "utf8"))
        legacy = build_case(os.path.join(self.tmp, "legacy"),
                            twse_encoding="legacy-string-base64",
                            tpex_encoding="legacy-string-base64",
                            twse_protocol=4, tpex_protocol=2)
        mixed = build_case(os.path.join(self.tmp, "mixed"),
                           tpex_encoding="legacy-string-base64", tpex_protocol=5)
        docs = [self.assert_success(self.inspect(case)) for case in (plain, legacy, mixed)]
        for other in docs[1:]:
            self.assertEqual(other["prepared"], docs[0]["prepared"])
            self.assertEqual(other["parser_report"], docs[0]["parser_report"])
        self.assertNotEqual(docs[0]["manifest_sha256"], docs[1]["manifest_sha256"])

    def test_bom_is_part_of_text_hash(self):
        bom_text = make_twse_text(bom=True)
        case = build_case(self.tmp, twse_text=bom_text)
        doc = self.assert_success(self.inspect(case))
        self.assertTrue(doc["parser_report"]["market_reports"]["twse"]["source_bom_present"])
        wrong = build_case(os.path.join(self.tmp, "wrong"), twse_text=bom_text,
                           mutate=_set("markets", "twse", "text_sha256",
                                       sha(make_twse_text().encode("utf-8"))))
        self.assert_error(self.inspect(wrong), code="text_hash_mismatch", stage="twse")

    def test_newline_change_changes_text_hash(self):
        lf_text = make_tpex_text(nl="\n")
        case = build_case(self.tmp, tpex_text=lf_text,
                          mutate=_set("markets", "tpex", "text_sha256",
                                      sha(make_tpex_text().encode("utf-8"))))
        self.assert_error(self.inspect(case), code="text_hash_mismatch", stage="tpex")

    def test_wrong_decoded_hash_for_archive(self):
        case = build_case(self.tmp, tpex_encoding="legacy-string-base64",
                          mutate=_set("markets", "tpex", "text_sha256", "0" * 64))
        self.assert_error(self.inspect(case), code="text_hash_mismatch", stage="tpex")

    def test_invalid_utf8_body(self):
        body = b"\xef\xbb" + make_twse_text().encode("utf-8")[:-1] + b"\xff"
        case = build_case(self.tmp, bodies={"twse": body})
        self.assert_error(self.inspect(case), code="utf8_invalid", stage="twse")

    def test_bad_archives(self):
        good = base64.b64decode(legacy_archive(make_twse_text(), 4))
        cases = {
            "archive_base64": b"not base64!",
            "archive_protocol": base64.b64encode(b"\x80\x01" + good[2:]),
            "archive_terminator": base64.b64encode(good + b"."),
        }
        for code, body in cases.items():
            with self.subTest(code=code):
                case = build_case(os.path.join(self.tmp, code),
                                  twse_encoding="legacy-string-base64", bodies={"twse": body})
                self.assert_error(self.inspect(case), code=code, stage="twse")

    def test_wrong_market_date(self):
        case = build_case(self.tmp, event={"source_date": "2024-01-03",
                                           "observed_at": "2024-01-03T14:30:00.000000Z"})
        self.assert_error(self.inspect(case), code="parse_date", stage="parse")

    def test_tpex_date_differs(self):
        case = build_case(self.tmp, tpex_text=make_tpex_text(iso="2024-01-03"))
        self.assert_error(self.inspect(case), code="parse_date", stage="parse")

    def test_truncated_twse(self):
        case = build_case(self.tmp, twse_text=make_twse_text(terminator=False))
        self.assert_error(self.inspect(case), code="parse_truncated", stage="parse")

    def test_duplicate_across_markets(self):
        dup = list(TPEX_ROW_6488)
        dup[0] = "1101"
        case = build_case(self.tmp, tpex_text=make_tpex_text(rows=[TPEX_ROW_6488, dup]))
        self.assert_error(self.inspect(case), code="parse_duplicate", stage="parse")

    def test_zero_selected_rows_rejected(self):
        case = build_case(self.tmp, universe=["9999"])
        self.assert_error(self.inspect(case), code="no_selected_rows", stage="prepare")

    def test_parse_day_once_after_both_decodes(self):
        real = real_deps()
        order = []

        def decode(data):
            order.append("decode")
            return real.archive.decode_legacy_string(data)

        def parse_day(*args):
            order.append("parse_day")
            return real.quotes.parse_day(*args)

        archive = types.SimpleNamespace(decode_legacy_string=decode,
                                        ArchiveError=real.archive.ArchiveError)
        quotes = types.SimpleNamespace(parse_day=parse_day, ParseError=real.quotes.ParseError,
                                       SINGLE_SCHEMA=real.quotes.SINGLE_SCHEMA,
                                       DAY_SCHEMA=real.quotes.DAY_SCHEMA)
        deps = real._replace(archive=archive, quotes=quotes)
        case = build_case(self.tmp, twse_encoding="legacy-string-base64",
                          tpex_encoding="legacy-string-base64")
        with mock.patch.object(oi, "load_pinned_dependencies", return_value=deps):
            self.assert_success(run_cli(inspect_argv(case)))
        self.assertEqual(order, ["decode", "decode", "parse_day"])

        order.clear()
        bad = build_case(os.path.join(self.tmp, "bad"), twse_encoding="legacy-string-base64",
                         tpex_encoding="legacy-string-base64", bodies={"tpex": b"AAAA"})
        with mock.patch.object(oi, "load_pinned_dependencies", return_value=deps):
            result = run_cli(inspect_argv(bad))
        self.assertEqual(result[0], 2)
        self.assertNotIn("parse_day", order)


# ==========================================================================
# apply (fake database functions, real exception classes)
# ==========================================================================


@needs_runtime
class TestApply(BaseCase):
    def setUp(self):
        super().setUp()
        self.backend = FakeBackend()
        self.case = build_case(os.path.join(self.tmp, "case"))

    def apply(self, case=None, env=GOOD_ENV):
        backend = self.backend
        real_read_env = oi.read_postgres_env

        def env_spy(environ=None):
            backend.calls.append("env")
            return real_read_env(environ)

        with mock.patch.object(oi, "load_pinned_dependencies", return_value=backend.deps()), \
                mock.patch.object(oi, "read_postgres_env", side_effect=env_spy), \
                mock.patch.dict(os.environ, env, clear=True):
            return run_cli(apply_argv(case or self.case))

    def test_success_sequence_and_redaction(self):
        env = dict(GOOD_ENV, PGPASSWORD="pg-" + SECRET, PGHOST=SECRET_HOST)
        doc = self.assert_success(self.apply(env=env))
        self.assertEqual(set(doc), EVENT_RESULT_KEYS | {"receipt"})
        self.assertEqual(doc["command"], "apply")
        self.assertEqual(doc["status"], "applied")
        self.assertEqual(doc["receipt"]["status"], "applied")
        self.assertEqual(doc["claims"], FALSE_CLAIMS)
        self.assertEqual(self.backend.names(), ["prepare", "env", "submit", "connect"])
        connect_call = [c for c in self.backend.calls if isinstance(c, tuple)][0]
        self.assertEqual(connect_call, ("connect", GOOD_ENV, 1, 0))
        self.assertEqual(self.backend.pg_env_at_connect, [])
        event = self.backend.submitted_event
        self.assertIs(type(event["source_date"]), datetime.date)
        self.assertIs(event["observed_at"].tzinfo, datetime.timezone.utc)
        self.assertEqual(event["parser_profile"], "quote-csv-profile/1")
        self.assertEqual(event["universe_sha256"], doc["parser_report"]["universe_sha256"])
        self.assertEqual(event["twse_sha256"], self.case.doc["markets"]["twse"]["text_sha256"])

    def test_already_applied(self):
        self.backend.receipt_status = "already_applied"
        doc = self.assert_success(self.apply())
        self.assertEqual(doc["status"], "already_applied")
        self.assertEqual(self.backend.names().count("submit"), 1)

    def test_unknown_receipt_status(self):
        self.backend.receipt_status = "maybe-" + SECRET
        self.assert_error(self.apply(), code="unexpected_result", stage="submit",
                          exit_code=4, unknown=True, command="apply")

    def test_event_conflicts(self):
        conflict = self.backend.real.receipts.EventConflict
        for kind, code in (("event_id_reused", "event_conflict_event_id_reused"),
                           ("stale_or_missing_parent", "event_conflict_stale_or_missing_parent")):
            with self.subTest(kind=kind):
                self.backend.calls.clear()
                self.backend.submit_hook = raise_after_connect(conflict(kind))
                self.assert_error(self.apply(), code=code, stage="submit", exit_code=3,
                                  unknown=False, sqlstate=None)
                self.assertEqual(self.backend.names().count("submit"), 1)
        odd = conflict("event_id_reused")
        odd.kind = "evil-" + SECRET
        self.backend.submit_hook = raise_after_connect(odd)
        self.assert_error(self.apply(), code="event_conflict", exit_code=3, unknown=False)

    def test_database_failure_unknown_and_not_retried(self):
        failure = self.backend.real.ingestion.DatabaseFailure(
            "commit failed password=" + SECRET, sqlstate="40P01")
        self.backend.submit_hook = raise_after_connect(failure)
        self.assert_error(self.apply(), code="database_failure", stage="submit",
                          exit_code=3, unknown=True, sqlstate="40P01")
        self.assertEqual(self.backend.names().count("submit"), 1)
        self.assertEqual(self.backend.names().count("connect"), 1)

    def test_invalid_sqlstate_dropped(self):
        failure = self.backend.real.ingestion.DatabaseFailure("x", sqlstate="40p01;" + SECRET)
        self.backend.submit_hook = raise_after_connect(failure)
        self.assert_error(self.apply(), code="database_failure", exit_code=3, sqlstate=None)

    def test_receipt_schema_mismatch(self):
        mismatch = self.backend.real.receipts.SchemaMismatch(None, "not initialized")
        self.backend.submit_hook = raise_after_connect(mismatch)
        self.assert_error(self.apply(), code="schema_mismatch", exit_code=3, unknown=True)

    def test_connection_failure(self):
        self.backend.connect_error = self.backend.real.ingestion.ConnectionFailure(
            "could not reach " + SECRET_HOST)
        self.assert_error(self.apply(), code="connection_failed", stage="connect",
                          exit_code=3, unknown=False)

    def test_real_connection_validation_without_network(self):
        self.backend.connect_impl = self.backend.real.ingestion.connect_from_env
        env = dict(GOOD_ENV, POSTGRES_PORT="70000")
        self.assert_error(self.apply(env=env), code="connection_config_invalid",
                          stage="connect", exit_code=2, unknown=False)

    def test_input_error_inside_submit_before_connect(self):
        def hook(connect, event, rows):
            raise self.backend.real.ingestion.InputError("bad " + SECRET)
        self.backend.submit_hook = hook
        self.assert_error(self.apply(), code="input_rejected", exit_code=2, unknown=False)
        self.assertNotIn("connect", self.backend.names())

    def test_env_missing_or_empty(self):
        variants = {
            "none": {},
            "pg_only": {"PGHOST": SECRET_HOST, "PGPORT": "5432", "PGDATABASE": "d",
                        "PGUSER": "u", "PGPASSWORD": SECRET},
            "one_missing": {k: v for k, v in GOOD_ENV.items() if k != "POSTGRES_PASSWORD"},
            "one_empty": dict(GOOD_ENV, POSTGRES_USER=""),
        }
        for label, env in variants.items():
            with self.subTest(label=label):
                self.backend.calls.clear()
                self.assert_error(self.apply(env=env), code="env_missing", stage="environment",
                                  exit_code=2, unknown=False, command="apply")
                self.assertEqual(self.backend.names(), ["prepare", "env"])

    def test_dotenv_never_loaded(self):
        dotenv = "".join("%s=%s\n" % item for item in GOOD_ENV.items()).encode()
        write(self.case.root, ".env", dotenv)
        cwd = os.path.join(self.tmp, "cwd")
        write(cwd, ".env", dotenv)
        with contextlib.chdir(cwd):
            result = self.apply(env={})
        self.assert_error(result, code="env_missing", exit_code=2)
        self.assertNotIn("connect", self.backend.names())

    def test_bad_market_never_reaches_env_or_connect(self):
        for label, mutate in (("twse_text", _set("markets", "twse", "text_sha256", "0" * 64)),
                              ("tpex_raw", _set("markets", "tpex", "sha256", "0" * 64))):
            with self.subTest(label=label):
                self.backend.calls.clear()
                case = build_case(os.path.join(self.tmp, label), mutate=mutate)
                result = self.apply(case=case)
                self.assertEqual(result[0], 2)
                self.assertEqual(self.backend.names(), [])

    def test_zero_selected_never_connects(self):
        case = build_case(os.path.join(self.tmp, "zero"), universe=["9999"])
        self.assert_error(self.apply(case=case), code="no_selected_rows", exit_code=2)
        self.assertNotIn("env", self.backend.names())

    def test_unexpected_before_and_after_connect(self):
        def before(connect, event, rows):
            raise RuntimeError("leak " + SECRET)
        self.backend.submit_hook = before
        self.assert_error(self.apply(), code="unexpected", exit_code=4, unknown=False)
        self.backend.submit_hook = raise_after_connect(RuntimeError("leak " + SECRET))
        self.assert_error(self.apply(), code="unexpected", exit_code=4, unknown=True)

    def test_keyboard_interrupt_during_submit(self):
        self.backend.submit_hook = raise_after_connect(KeyboardInterrupt())
        self.assert_error(self.apply(), code="interrupted", stage="submit",
                          exit_code=130, unknown=True)


# ==========================================================================
# init (fake database functions, real exception classes)
# ==========================================================================


@needs_runtime
class TestInit(BaseCase):
    def setUp(self):
        super().setUp()
        self.backend = FakeBackend()

    def universe_file(self, ids, pretty=True):
        raw = json.dumps(ids, indent=2 if pretty else None).encode("utf-8")
        path = write(self.tmp, "universe.json", raw)
        return path, sha(raw), raw

    def init(self, path, digest, env=GOOD_ENV, deps=None):
        backend = self.backend
        real_read_env = oi.read_postgres_env

        def env_spy(environ=None):
            backend.calls.append("env")
            return real_read_env(environ)

        loader = mock.Mock(return_value=backend.deps() if deps is None else deps)
        with mock.patch.object(oi, "load_pinned_dependencies", loader), \
                mock.patch.object(oi, "read_postgres_env", side_effect=env_spy), \
                mock.patch.dict(os.environ, env, clear=True):
            result = run_cli(["init", "--universe", path, "--expected-universe-sha256", digest])
        return result, loader

    def test_success_batches_and_counts(self):
        ids = [str(100000 + i) for i in range(250)][::-1]
        path, digest, raw = self.universe_file(ids)
        result, _loader = self.init(path, digest)
        doc = self.assert_success(result)
        self.assertEqual(set(doc), INIT_RESULT_KEYS)
        self.assertEqual(doc["command"], "init")
        self.assertEqual(doc["status"], "initialized")
        self.assertEqual(doc["universe_file_sha256"], sha(raw))
        self.assertEqual(doc["universe_sha256"], semantic(ids))
        self.assertNotEqual(doc["universe_sha256"], doc["universe_file_sha256"])
        self.assertEqual(doc["universe_size"], 250)
        self.assertEqual(doc["batch_size"], 100)
        self.assertEqual(doc["batches_completed"], 3)
        self.assertEqual(doc["tables_created_count"], 3 + 250)
        self.assertEqual(doc["tables_checked_count"], 3 * 3 + 250)
        self.assertEqual(doc["receipt_schema"]["schema_created"], True)
        self.assertEqual(doc["claims"], FALSE_CLAIMS)
        ordered = sorted(ids)
        self.assertEqual(self.backend.batches(),
                         [ordered[:100], ordered[100:200], ordered[200:]])
        self.assertEqual(self.backend.names(),
                         ["env", "bootstrap", "connect", "bootstrap", "connect",
                          "bootstrap", "connect", "initialize_receipts", "connect"])
        for call in self.backend.calls:
            if isinstance(call, tuple) and call[0] == "connect":
                self.assertEqual(call[1:], (GOOD_ENV, 1, 0))

    def test_batch_boundaries(self):
        for size, batches in ((1, 1), (100, 1), (101, 2), (200, 2)):
            with self.subTest(size=size):
                self.backend = FakeBackend()
                path, digest, _raw = self.universe_file([str(100000 + i) for i in range(size)])
                result, _loader = self.init(path, digest)
                self.assertEqual(self.assert_success(result)["batches_completed"], batches)

    def test_repeat_is_safe(self):
        path, digest, _raw = self.universe_file([str(100000 + i) for i in range(150)])
        first, _ = self.init(path, digest)
        self.assertEqual(self.assert_success(first)["tables_created_count"], 153)
        self.backend = FakeBackend()
        self.backend.fresh = False
        second, _ = self.init(path, digest)
        doc = self.assert_success(second)
        self.assertEqual(doc["tables_created_count"], 0)
        self.assertEqual(doc["tables_checked_count"], 2 * 3 + 150)
        self.assertEqual(doc["receipt_schema"], {"schema_created": False, "tables_created": []})

    def test_partial_failure_reports_completed_batches(self):
        path, digest, _raw = self.universe_file([str(100000 + i) for i in range(250)])
        self.backend.bootstrap_hooks[2] = raise_after_connect(
            self.backend.real.ingestion.DatabaseFailure("boom " + SECRET, sqlstate="55P03"))
        result, _ = self.init(path, digest)
        self.assert_error(result, code="database_failure", stage="bootstrap", exit_code=3,
                          unknown=True, batches=1, command="init", sqlstate="55P03")
        self.assertEqual(len(self.backend.batches()), 2)
        self.assertNotIn("initialize_receipts", self.backend.names())

    def test_bootstrap_schema_mismatch(self):
        path, digest, _raw = self.universe_file(["1101", "2330"])
        self.backend.bootstrap_hooks[1] = raise_after_connect(
            self.backend.real.ingestion.SchemaMismatch("s_1101", "columns"))
        result, _ = self.init(path, digest)
        self.assert_error(result, code="schema_mismatch", stage="bootstrap", exit_code=3,
                          batches=0)

    def test_connection_failure_on_later_batch(self):
        path, digest, _raw = self.universe_file([str(100000 + i) for i in range(250)])
        backend = self.backend

        def hook(connect, batch):
            backend.connect_error = backend.real.ingestion.ConnectionFailure(SECRET_HOST)
            connect()

        backend.bootstrap_hooks[3] = hook
        result, _ = self.init(path, digest)
        self.assert_error(result, code="connection_failed", stage="connect", exit_code=3,
                          unknown=False, batches=2)

    def test_receipt_stage_failure_after_all_batches(self):
        path, digest, _raw = self.universe_file([str(100000 + i) for i in range(250)])
        self.backend.init_hook = raise_after_connect(
            self.backend.real.ingestion.DatabaseFailure("commit failed"))
        result, _ = self.init(path, digest)
        self.assert_error(result, code="database_failure", stage="receipts", exit_code=3,
                          unknown=True, batches=3)

    def test_unexpected_bootstrap_result(self):
        path, digest, _raw = self.universe_file(["1101"])
        self.backend.bootstrap_hooks[1] = lambda connect, batch: {"tables_created": None}
        result, _ = self.init(path, digest)
        self.assert_error(result, code="unexpected_result", stage="bootstrap",
                          exit_code=4, batches=1)

    def test_invalid_universe_rejected_before_dependencies_and_connection(self):
        for label, ids in (("bad_id", ["1101", "11a1"]), ("empty", []),
                           ("duplicate", ["1101", "1101"]), ("int", [1101])):
            with self.subTest(label=label):
                self.backend.calls.clear()
                path, digest, _raw = self.universe_file(ids)
                result, loader = self.init(path, digest)
                self.assert_error(result, stage="universe", exit_code=2, batches=0,
                                  code=json.loads(result[2])["code"])
                self.assertIn(json.loads(result[2])["code"], ("universe_invalid", "json_invalid"))
                loader.assert_not_called()
                self.assertEqual(self.backend.names(), [])

    def test_universe_hash_mismatch(self):
        path, _digest, _raw = self.universe_file(["1101"])
        result, loader = self.init(path, "0" * 64)
        self.assert_error(result, code="hash_mismatch", stage="universe", exit_code=2)
        loader.assert_not_called()

    def test_env_missing_no_bootstrap(self):
        path, digest, _raw = self.universe_file(["1101"])
        result, loader = self.init(path, digest, env={})
        self.assert_error(result, code="env_missing", stage="environment", batches=0)
        loader.assert_called_once()
        self.assertEqual(self.backend.names(), ["env"])


# ==========================================================================
# Unexpected failures, sanitising and static properties
# ==========================================================================


class TestUnexpected(BaseCase):
    # main() dispatches through oi._RUNNERS, so the runner is replaced there.

    def test_unexpected_exception_text_hidden(self):
        runner = mock.Mock(side_effect=RuntimeError("password=" + SECRET + " " + SECRET_PATH))
        with mock.patch.dict(oi._RUNNERS, {"inspect": runner}):
            result = run_cli(["inspect", "--manifest", "m", "--expected-manifest-sha256", "0" * 64])
        runner.assert_called_once()
        self.assert_error(result, code="unexpected", exit_code=4, command="inspect",
                          unknown=False)

    def test_keyboard_interrupt(self):
        runner = mock.Mock(side_effect=KeyboardInterrupt())
        with mock.patch.dict(oi._RUNNERS, {"init": runner}):
            result = run_cli(["init", "--universe", "u", "--expected-universe-sha256", "0" * 64])
        self.assert_error(result, code="interrupted", exit_code=130, command="init")

    def test_unserialisable_result_is_output_failure(self):
        runner = mock.Mock(return_value={"x": float("nan")})
        with mock.patch.dict(oi._RUNNERS, {"inspect": runner}):
            result = run_cli(["inspect", "--manifest", "m", "--expected-manifest-sha256", "0" * 64])
        self.assert_error(result, code="output_failed", stage="output", exit_code=4)

    def test_cli_failure_sanitises_labels(self):
        failure = oi.CliFailure("evil-" + SECRET, "code-" + SECRET, 99, sqlstate="x;" + SECRET)
        self.assertEqual(failure.stage, "internal")
        self.assertEqual(failure.code, "unexpected")
        self.assertEqual(failure.exit_code, 4)
        self.assertIsNone(failure.sqlstate)
        self.assertNotIn(SECRET, str(failure))


class TestStaticProperties(unittest.TestCase):
    def read_source(self):
        with open(oi.__file__, "rb") as handle:
            return handle.read()

    def test_no_object_deserialisation(self):
        source = self.read_source()
        self.assertNotIn(b"pickle", source)
        self.assertNotIn(b"Unpickler", source)
        self.assertNotIn(b"marshal", source)

    def test_import_performs_no_file_io(self):
        source = self.read_source()
        code = compile(source, "offline_ingest_import_probe", "exec")
        module = types.ModuleType("offline_ingest_import_probe")
        module.__file__ = oi.__file__
        with mock.patch.object(os, "open", side_effect=AssertionError("os.open at import")), \
                mock.patch.object(builtins, "open", side_effect=AssertionError("open at import")):
            exec(code, module.__dict__)
        self.assertTrue(callable(module.main))

    def test_public_api_names(self):
        for name in oi.__all__:
            self.assertTrue(hasattr(oi, name), name)


if __name__ == "__main__":
    unittest.main()
