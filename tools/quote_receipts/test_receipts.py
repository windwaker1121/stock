"""Unit tests for receipts.py using only fake connections/cursors.

These tests never contact a real PostgreSQL server.  Real PG17 behaviour
(concurrency, catalog details, atomicity, commit-success-then-raise on a real
server) is verified separately during integration.  Full-source receipt
acceptance (three source dates, 6228 rows in total -- not one submission) is
not yet complete at this stage.
"""

import copy
import datetime
import hashlib
import json
import math
import struct
import unittest

import psycopg2
from psycopg2 import sql

import ingestion
import receipts

UTC = datetime.timezone.utc
DAY = datetime.date(2024, 1, 2)
DAY2 = datetime.date(2024, 1, 3)
EID_A = "12345678-1234-5678-9abc-def012345678"
EID_B = "00000000-0000-0000-0000-00000000000b"
EID_C = "ffffffff-ffff-4fff-8fff-ffffffffffff"
EID_D = "0f0f0f0f-1111-2222-3333-444444444444"
H_U = "a" * 64
H_T = "b" * 64
H_P = "c" * 64


def make_event(**overrides):
    event = {
        "event_id": EID_A,
        "source_date": DAY,
        "revision": 1,
        "parent_event_id": None,
        "observed_at": datetime.datetime(2024, 1, 2, 3, 4, 5, 6, tzinfo=UTC),
        "parser_profile": "quote-csv-profile/1",
        "universe_sha256": H_U,
        "twse_sha256": H_T,
        "tpex_sha256": H_P,
    }
    event.update(overrides)
    return event


def full_values(**overrides):
    values = {
        "open": 10.0,
        "high": 11.0,
        "low": 9.5,
        "close": 10.5,
        "volume": 1000,
        "tick_number": 10,
        "total_price": 10500.0,
        "last_buy": 10.4,
        "last_sell": 10.6,
    }
    values.update(overrides)
    return values


def make_row(stock_id="2330", day=DAY, **overrides):
    return {"stock_id": stock_id, "date": day, "values": full_values(**overrides)}


def make_rows(**overrides):
    return [make_row("2330", **overrides), make_row("0050", open=1, close=2)]


def nan_with_bits(hex_bits):
    return struct.unpack(">d", bytes.fromhex(hex_bits))[0]


# --------------------------------------------------------------------------
# Fake database
# --------------------------------------------------------------------------

RECEIPTS_OID = 1001
HEADS_OID = 1002


def good_catalog():
    return {
        "quote_receipts_v1": {
            "relation": (RECEIPTS_OID, "r", "p", False, False, False, False, False, False),
            "columns": [
                (1, "event_id", 2950, -1, True, False, 0, False),
                (2, "source_date", 1082, -1, True, False, 0, False),
                (3, "revision", 23, -1, True, False, 0, False),
                (4, "parent_event_id", 2950, -1, False, False, 0, False),
                (5, "payload_sha256", 25, -1, True, False, 950, False),
                (6, "metadata", 3802, -1, True, False, 0, False),
                (7, "submitted", 23, -1, True, False, 0, False),
                (8, "changed", 23, -1, True, False, 0, False),
            ],
            "constraints": [
                ("p", [1], False, False, 2001),
                ("u", [2, 3], False, False, 2002),
            ],
            "indexes": [
                (2001, True, True, True, True, False, False, False, 1, 1, [1]),
                (2002, True, True, True, True, False, False, False, 2, 2, [2, 3]),
            ],
        },
        "quote_heads_v1": {
            "relation": (HEADS_OID, "r", "p", False, False, False, False, False, False),
            "columns": [
                (1, "source_date", 1082, -1, True, False, 0, False),
                (2, "event_id", 2950, -1, True, False, 0, False),
                (3, "revision", 23, -1, True, False, 0, False),
            ],
            "constraints": [
                ("p", [1], False, False, 2003),
                ("u", [2], False, False, 2004),
            ],
            "indexes": [
                (2003, True, True, True, True, False, False, False, 1, 1, [1]),
                (2004, True, True, True, True, False, False, False, 1, 1, [2]),
            ],
        },
    }


SECRET = "secret-db-detail"

# Sentinel meaning "upsert_rowcount not overridden": the fake then reports the
# natural per-statement row count.  Distinct from None so that a test can
# inject a literal None rowcount.
_DEFAULT_ROWCOUNT = object()


class FakeDB:
    def __init__(self, initialized=True):
        catalog = good_catalog()
        self.state = {
            "schema": initialized,
            "tables": catalog if initialized else {name: None for name in catalog},
            "receipts": {},
            "heads": {},
            "prices": [],
        }
        self.connections = []
        self.fail_on = None
        self.upsert_rowcount = _DEFAULT_ROWCOUNT
        self.commit_mode = "ok"

    def connect(self):
        conn = FakeConn(self)
        self.connections.append(conn)
        return conn

    @property
    def last(self):
        return self.connections[-1]


class FakeConn:
    def __init__(self, db):
        self.db = db
        self.work = copy.deepcopy(db.state)
        self.log = []
        self.cursors = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.autocommit = True

    def cursor(self):
        cursor = FakeCursor(self)
        self.cursors.append(cursor)
        return cursor

    def commit(self):
        self.commits += 1
        mode = self.db.commit_mode
        if mode == "fail_before":
            raise psycopg2.OperationalError(SECRET)
        self.db.state = copy.deepcopy(self.work)
        if mode == "fail_after":
            raise psycopg2.OperationalError(SECRET)

    def rollback(self):
        self.rollbacks += 1
        self.work = copy.deepcopy(self.db.state)

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.result = []
        self.rowcount = -1
        self.closed = False

    def _table_by_oid(self, oid):
        for table in self.conn.work["tables"].values():
            if table is not None and table["relation"][0] == oid:
                return table
        raise AssertionError("unknown oid")

    def execute(self, query, params=None):
        conn = self.conn
        db = conn.db
        st = conn.work
        conn.log.append((query, params))
        self.result = []
        self.rowcount = -1

        if isinstance(query, sql.Composable):
            if db.fail_on == "upsert":
                raise psycopg2.OperationalError(SECRET)
            st["prices"].append(list(params))
            if db.upsert_rowcount is _DEFAULT_ROWCOUNT:
                self.rowcount = len(params) // 10
            else:
                self.rowcount = db.upsert_rowcount  # may be 5, -1, None, 0, ...
            return
        if query in (ingestion._SQL_SEARCH_PATH, receipts._SQL_SET_ISOLATION):
            return
        if query == receipts._SQL_ADVISORY_LOCK:
            assert params == (0x53544F434B455654,)
            return
        if query == receipts._SQL_SCHEMA:
            self.result = [(2200,)] if st["schema"] else []
            return
        if query == receipts._SQL_CREATE_SCHEMA:
            assert not st["schema"]
            st["schema"] = True
            return
        for name, statement in receipts._CREATE_STATEMENTS.items():
            if query == statement:
                assert st["schema"] and st["tables"][name] is None
                st["tables"][name] = good_catalog()[name]
                return
        if query == receipts._SQL_RELATION:
            table = st["tables"].get(params[0]) if st["schema"] else None
            self.result = [table["relation"]] if table else []
            return
        catalog_keys = {
            receipts._SQL_COLUMNS: "columns",
            receipts._SQL_CONSTRAINTS: "constraints",
            receipts._SQL_INDEXES: "indexes",
        }
        if query in catalog_keys:
            self.result = list(self._table_by_oid(params[0])[catalog_keys[query]])
            return
        if query == receipts._SQL_SELECT_RECEIPT:
            row = st["receipts"].get(params[0])
            if row is not None:
                self.result = [(
                    row["event_id"], row["source_date"], row["revision"], row["parent_event_id"],
                    row["payload_sha256"], row["metadata"], row["submitted"], row["changed"],
                )]
            return
        if query == receipts._SQL_SELECT_HEAD:
            head = st["heads"].get(params[0])
            if head is not None:
                receipt = st["receipts"].get(head[0])
                self.result = [(
                    head[0], head[1], receipt is not None,
                    receipt["source_date"] if receipt else None,
                    receipt["revision"] if receipt else None,
                )]
            return
        if query == receipts._SQL_MAX_REVISION:
            revisions = [r["revision"] for r in st["receipts"].values() if r["source_date"] == params[0]]
            self.result = [(max(revisions) if revisions else None,)]
            return
        if query == receipts._SQL_INSERT_RECEIPT:
            if db.fail_on == "insert_receipt":
                raise psycopg2.OperationalError(SECRET)
            (event_id, source_date, revision, parent, payload, metadata, submitted, changed) = params
            for existing in st["receipts"].values():
                if existing["event_id"] == event_id or (
                    existing["source_date"] == source_date and existing["revision"] == revision
                ):
                    raise psycopg2.IntegrityError(SECRET)
            st["receipts"][event_id] = {
                "event_id": event_id, "source_date": source_date, "revision": revision,
                "parent_event_id": parent, "payload_sha256": payload, "metadata": metadata,
                "submitted": submitted, "changed": changed,
            }
            self.rowcount = 1
            return
        if query == receipts._SQL_UPSERT_HEAD:
            if db.fail_on == "upsert_head":
                raise psycopg2.OperationalError(SECRET)
            source_date, event_id, revision, old_id, old_revision = params
            existing = st["heads"].get(source_date)
            if existing is None:
                st["heads"][source_date] = [event_id, revision]
                self.rowcount = 1
            elif old_id is not None and existing == [old_id, old_revision]:
                st["heads"][source_date] = [event_id, revision]
                self.rowcount = 1
            else:
                self.rowcount = 0
            return
        raise AssertionError("unexpected query")

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return list(self.result)

    def close(self):
        self.closed = True


def dml_statements(conn):
    return [
        query for query, _params in conn.log
        if isinstance(query, sql.Composable)
        or query in (receipts._SQL_INSERT_RECEIPT, receipts._SQL_UPSERT_HEAD)
    ]


def ddl_statements(conn):
    ddl = (receipts._SQL_CREATE_SCHEMA,) + tuple(receipts._CREATE_STATEMENTS.values())
    return [query for query, _params in conn.log if not isinstance(query, sql.Composable) and query in ddl]


class NoConnect:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise AssertionError("connect must not be called")


# --------------------------------------------------------------------------
# prepare_event
# --------------------------------------------------------------------------


class HandComputedDigestTest(unittest.TestCase):
    def test_fixed_small_case(self):
        nan = math.nan
        rows = [
            {"stock_id": "2330", "date": DAY, "values": {
                "open": nan, "high": nan, "low": nan, "close": nan,
                "volume": 0, "tick_number": 0, "total_price": 0.0,
                "last_buy": 1, "last_sell": 2,
            }},
            {"stock_id": "0050", "date": DAY, "values": {
                "open": 1, "high": 2.0, "low": 0.5, "close": 1.5,
                "volume": 100, "tick_number": 10, "total_price": -0.0,
                "last_buy": nan, "last_sell": 1.0,
            }},
        ]
        # Written by hand (not produced by the code under test).
        expected = (
            '{"fields":["open","high","low","close","volume","tick_number",'
            '"total_price","last_buy","last_sell"],'
            '"metadata":{"event_id":"12345678-1234-5678-9abc-def012345678",'
            '"observed_at":"2024-01-02T03:04:05.000006Z",'
            '"parent_event_id":null,'
            '"parser_profile":"quote-csv-profile/1",'
            '"revision":1,'
            '"source_date":"2024-01-02",'
            '"tpex_sha256":"' + "c" * 64 + '",'
            '"twse_sha256":"' + "b" * 64 + '",'
            '"universe_sha256":"' + "a" * 64 + '"},'
            '"rows":['
            '["0050","2024-01-02",["0x1.0000000000000p+0","0x1.0000000000000p+1",'
            '"0x1.0000000000000p-1","0x1.8000000000000p+0","0x1.9000000000000p+6",'
            '"0x1.4000000000000p+3","-0x0.0p+0","nan","0x1.0000000000000p+0"]],'
            '["2330","2024-01-02",["nan","nan","nan","nan","0x0.0p+0","0x0.0p+0",'
            '"0x0.0p+0","0x1.0000000000000p+0","0x1.0000000000000p+1"]]'
            '],'
            '"schema":"quote-event-payload/1"}'
        )
        result = receipts.prepare_event(make_event(), rows)
        self.assertEqual(result["payload_sha256"], hashlib.sha256(expected.encode("ascii")).hexdigest())
        self.assertEqual(result["submitted"], 2)
        self.assertEqual(result["metadata"], {
            "event_id": EID_A,
            "source_date": "2024-01-02",
            "revision": 1,
            "parent_event_id": None,
            "observed_at": "2024-01-02T03:04:05.000006Z",
            "parser_profile": "quote-csv-profile/1",
            "universe_sha256": H_U,
            "twse_sha256": H_T,
            "tpex_sha256": H_P,
        })
        self.assertEqual(set(result), {"metadata", "payload_sha256", "submitted"})


class PrepareEventTest(unittest.TestCase):
    def digest(self, event=None, rows=None):
        return receipts.prepare_event(event or make_event(), rows or make_rows())["payload_sha256"]

    def test_price_fields_are_first_nine(self):
        self.assertEqual(receipts.PRICE_FIELDS, (
            "open", "high", "low", "close", "volume", "tick_number",
            "total_price", "last_buy", "last_sell",
        ))

    def test_deterministic_and_order_independent(self):
        base = self.digest()
        self.assertEqual(base, self.digest())
        self.assertEqual(base, self.digest(rows=list(reversed(make_rows()))))
        self.assertEqual(base, self.digest(rows=tuple(make_rows())))
        reordered_event = dict(reversed(list(make_event().items())))
        reordered_rows = []
        for row in make_rows():
            values = dict(reversed(list(row["values"].items())))
            reordered_rows.append({"values": values, "date": row["date"], "stock_id": row["stock_id"]})
        self.assertEqual(base, self.digest(event=reordered_event, rows=reordered_rows))

    def test_int_and_equal_float_are_same_value(self):
        self.assertEqual(self.digest(rows=make_rows(volume=1000)), self.digest(rows=make_rows(volume=1000.0)))

    def test_signed_zero_matters(self):
        self.assertNotEqual(
            self.digest(rows=make_rows(total_price=0.0)),
            self.digest(rows=make_rows(total_price=-0.0)),
        )
        self.assertNotEqual(self.digest(rows=make_rows(open=0.0)), self.digest(rows=make_rows(open=-0.0)))

    def test_nan_payload_and_sign_not_distinguished(self):
        variants = [math.nan, -math.nan, nan_with_bits("7ff8000000000001"), nan_with_bits("fff0000000000123")]
        digests = {self.digest(rows=make_rows(close=value, last_buy=value)) for value in variants}
        self.assertEqual(len(digests), 1)

    def test_metadata_affects_digest(self):
        base = self.digest()
        later = datetime.datetime(2024, 1, 2, 3, 4, 5, 7, tzinfo=UTC)
        for overrides in (
            {"observed_at": later},
            {"universe_sha256": "d" * 64},
            {"twse_sha256": "d" * 64},
            {"tpex_sha256": "d" * 64},
            {"event_id": EID_B},
            {"revision": 2, "parent_event_id": EID_B},
        ):
            with self.subTest(overrides=sorted(overrides)):
                self.assertNotEqual(base, self.digest(event=make_event(**overrides)))

    def test_values_affect_digest(self):
        self.assertNotEqual(self.digest(), self.digest(rows=make_rows(high=11.000000000000002)))

    def test_inputs_not_modified(self):
        event = make_event()
        rows = make_rows(close=math.nan, total_price=-0.0)
        event_before = repr(event)
        rows_before = repr(rows)
        receipts.prepare_event(event, rows)
        receipts.submit_event(FakeDB().connect, event, rows)
        self.assertEqual(repr(event), event_before)
        self.assertEqual(repr(rows), rows_before)
        self.assertIs(type(rows[0]["values"]["volume"]), int)

    def test_result_is_independent_copy(self):
        first = receipts.prepare_event(make_event(), make_rows())
        first["metadata"]["revision"] = 99
        second = receipts.prepare_event(make_event(), make_rows())
        self.assertEqual(second["metadata"]["revision"], 1)

    def test_observed_at_formats(self):
        zero = datetime.timezone(datetime.timedelta(0))
        named = datetime.timezone(datetime.timedelta(0), "Z")
        base = receipts.prepare_event(make_event(), make_rows())
        for tz in (zero, named):
            with self.subTest(tz=repr(tz)):
                result = receipts.prepare_event(
                    make_event(observed_at=datetime.datetime(2024, 1, 2, 3, 4, 5, 6, tzinfo=tz)), make_rows()
                )
                self.assertEqual(result, base)
        result = receipts.prepare_event(
            make_event(observed_at=datetime.datetime(1999, 12, 31, 23, 59, 59, tzinfo=UTC)), make_rows()
        )
        self.assertEqual(result["metadata"]["observed_at"], "1999-12-31T23:59:59.000000Z")

    def test_observed_at_not_compared_with_source_date(self):
        old = make_event(source_date=datetime.date(2010, 5, 6))
        rows = [make_row("2330", day=datetime.date(2010, 5, 6))]
        self.assertEqual(receipts.prepare_event(old, rows)["metadata"]["source_date"], "2010-05-06")

    def test_uuid_versions_not_restricted(self):
        for value in ("00000000-0000-0000-0000-000000000000", EID_C, EID_B):
            with self.subTest(value=value):
                receipts.prepare_event(make_event(event_id=value), make_rows())

    def test_limits_accepted(self):
        receipts.prepare_event(make_event(revision=2147483647, parent_event_id=EID_B), make_rows())
        receipts.prepare_event(make_event(), make_rows(volume=2 ** 53, tick_number=float(2 ** 53)))
        receipts.prepare_event(make_event(), make_rows(open=math.nan, high=math.nan, low=math.nan,
                                                       close=math.nan, last_buy=math.nan,
                                                       last_sell=math.nan))
        receipts.prepare_event(make_event(), make_rows(volume=0, tick_number=0.0, total_price=0))

    def test_max_rows_accepted(self):
        rows = [make_row(f"{i:05d}") for i in range(receipts.MAX_EVENT_ROWS)]
        self.assertEqual(receipts.prepare_event(make_event(), rows)["submitted"], 10_000)


class _Tz(datetime.tzinfo):
    def utcoffset(self, dt):
        return datetime.timedelta(0)

    def dst(self, dt):
        return datetime.timedelta(0)

    def tzname(self, dt):
        return "UTC"


class _DateTime(datetime.datetime):
    pass


class _Str(str):
    pass


class EventValidationTest(unittest.TestCase):
    def assert_invalid_event(self, event, rows=None):
        with self.assertRaises(receipts.InputError):
            receipts.prepare_event(event, rows or make_rows())
        connect = NoConnect()
        with self.assertRaises(receipts.InputError):
            receipts.submit_event(connect, event, rows or make_rows())
        self.assertEqual(connect.calls, 0)

    def test_event_shape(self):
        event = make_event()
        del event["tpex_sha256"]
        self.assert_invalid_event(event)
        self.assert_invalid_event(dict(make_event(), extra=1))
        self.assert_invalid_event(list(make_event().items()))

        class D(dict):
            pass

        self.assert_invalid_event(D(make_event()))

    def test_event_id(self):
        for value in (
            EID_A.upper(), "{" + EID_A + "}", EID_A.replace("-", ""), "urn:uuid:" + EID_A,
            "not-a-uuid", "", None, 1, __import__("uuid").UUID(EID_A), _Str(EID_A),
        ):
            with self.subTest(value=repr(value)):
                self.assert_invalid_event(make_event(event_id=value))

    def test_parent(self):
        self.assert_invalid_event(make_event(parent_event_id=EID_B))  # revision 1 with parent
        self.assert_invalid_event(make_event(revision=2))  # parent missing
        self.assert_invalid_event(make_event(revision=2, parent_event_id=EID_A))  # self parent
        self.assert_invalid_event(make_event(revision=2, parent_event_id=EID_B.upper()))

    def test_source_date(self):
        for value in (datetime.datetime(2024, 1, 2), "2024-01-02", None):
            with self.subTest(value=repr(value)):
                self.assert_invalid_event(make_event(source_date=value))

    def test_revision(self):
        for value in (0, -1, 2 ** 31, True, 1.0, "1", None):
            with self.subTest(value=repr(value)):
                self.assert_invalid_event(make_event(revision=value, parent_event_id=EID_B))

    def test_observed_at(self):
        bad = [
            datetime.datetime(2024, 1, 2, 3, 4, 5),
            datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=8))),
            datetime.datetime(2024, 1, 2, 3, 4, 5,
                              tzinfo=datetime.timezone(datetime.timedelta(microseconds=1))),
            datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=_Tz()),
            _DateTime(2024, 1, 2, 3, 4, 5, tzinfo=UTC),
            datetime.date(2024, 1, 2),
            "2024-01-02T03:04:05Z",
            1704164645.0,
        ]
        for value in bad:
            with self.subTest(value=repr(value)):
                self.assert_invalid_event(make_event(observed_at=value))

    def test_parser_profile(self):
        for value in ("quote-csv-profile/2", "Quote-csv-profile/1", _Str("quote-csv-profile/1"), None):
            with self.subTest(value=repr(value)):
                self.assert_invalid_event(make_event(parser_profile=value))

    def test_hashes(self):
        for key in ("universe_sha256", "twse_sha256", "tpex_sha256"):
            for value in ("A" * 64, "a" * 63, "a" * 65, "g" * 64, b"a" * 64, _Str("a" * 64), None,
                          "a" * 63 + "\n", "ａ" * 64):
                with self.subTest(key=key, value=repr(value)[:20]):
                    self.assert_invalid_event(make_event(**{key: value}))


class RowValidationTest(unittest.TestCase):
    def assert_invalid_rows(self, rows):
        with self.assertRaises(receipts.InputError):
            receipts.prepare_event(make_event(), rows)
        connect = NoConnect()
        with self.assertRaises(receipts.InputError):
            receipts.submit_event(connect, make_event(), rows)
        self.assertEqual(connect.calls, 0)

    def test_container(self):
        self.assert_invalid_rows([])
        self.assert_invalid_rows(())
        self.assert_invalid_rows(iter(make_rows()))
        self.assert_invalid_rows({"a": 1})
        self.assert_invalid_rows([make_row()] * (receipts.MAX_EVENT_ROWS + 1))

        class L(list):
            pass

        self.assert_invalid_rows(L(make_rows()))

    def test_row_structure(self):
        row = make_row()
        row["extra"] = 1
        self.assert_invalid_rows([row])
        self.assert_invalid_rows([make_row(), make_row()])  # duplicate stock_id
        self.assert_invalid_rows([make_row("12")])
        self.assert_invalid_rows([make_row(day=DAY2)])
        self.assert_invalid_rows([make_row(day=datetime.datetime(2024, 1, 2))])

    def test_complete_fields(self):
        for field in receipts.PRICE_FIELDS:
            row = make_row()
            del row["values"][field]
            with self.subTest(missing=field):
                self.assert_invalid_rows([row])
        for extra in ("rev", "pe", "pn", "dy", "unknown"):
            row = make_row()
            row["values"][extra] = 1.0
            with self.subTest(extra=extra):
                self.assert_invalid_rows([row])

    def test_value_types(self):
        for field in receipts.PRICE_FIELDS:
            for value in (None, True, False, "1", __import__("decimal").Decimal("1")):
                with self.subTest(field=field, value=repr(value)):
                    self.assert_invalid_rows(make_rows(**{field: value}))

    def test_non_finite_and_negative(self):
        for field in receipts.PRICE_FIELDS:
            for value in (math.inf, -math.inf, -1, -0.5, 10 ** 400, -(10 ** 400)):
                with self.subTest(field=field, value=repr(value)[:20]):
                    self.assert_invalid_rows(make_rows(**{field: value}))

    def test_nan_only_where_allowed(self):
        for field in ("volume", "tick_number", "total_price"):
            with self.subTest(field=field):
                self.assert_invalid_rows(make_rows(**{field: math.nan}))

    def test_integer_fields(self):
        for field in ("volume", "tick_number"):
            for value in (2 ** 53 + 1, 9007199254740993, 2 ** 64, 1.5, float(2 ** 53 + 2), -1):
                with self.subTest(field=field, value=repr(value)):
                    self.assert_invalid_rows(make_rows(**{field: value}))

    def test_negative_zero_preserved_and_allowed(self):
        result = receipts.prepare_event(make_event(), make_rows(open=-0.0, volume=-0.0))
        self.assertEqual(result["submitted"], 2)

    def test_connect_not_callable(self):
        with self.assertRaises(receipts.InputError):
            receipts.submit_event(None, make_event(), make_rows())
        with self.assertRaises(receipts.InputError):
            receipts.initialize_receipts("not callable")


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class ExceptionTest(unittest.TestCase):
    def test_classes(self):
        self.assertIs(receipts.InputError, ingestion.InputError)
        self.assertIs(receipts.DatabaseFailure, ingestion.DatabaseFailure)
        self.assertTrue(issubclass(receipts.EventConflict, ingestion.IngestionError))
        self.assertTrue(issubclass(receipts.SchemaMismatch, ingestion.IngestionError))
        self.assertFalse(issubclass(receipts.SchemaMismatch, ingestion.SchemaMismatch))

    def test_messages_fixed(self):
        for kind in ("event_id_reused", "stale_or_missing_parent"):
            exc = receipts.EventConflict(kind)
            self.assertEqual(exc.kind, kind)
        exc = receipts.SchemaMismatch("quote_heads_v1", "columns")
        self.assertEqual(str(exc), "schema mismatch in stock_ingest.quote_heads_v1: columns")
        self.assertNotIn("public", str(exc))


# --------------------------------------------------------------------------
# initialize_receipts
# --------------------------------------------------------------------------


class InitializeTest(unittest.TestCase):
    def assert_closed(self, db):
        for conn in db.connections:
            self.assertTrue(conn.closed)
            self.assertFalse(conn.autocommit)
            for cursor in conn.cursors:
                self.assertTrue(cursor.closed)

    def test_fresh_then_rerun(self):
        db = FakeDB(initialized=False)
        result = receipts.initialize_receipts(db.connect)
        self.assertEqual(result, {
            "schema_created": True,
            "tables_created": ["stock_ingest.quote_heads_v1", "stock_ingest.quote_receipts_v1"],
        })
        log = [query for query, _ in db.last.log]
        self.assertEqual(log[0], ingestion._SQL_SEARCH_PATH)
        self.assertEqual(log[1], receipts._SQL_SET_ISOLATION)
        self.assertEqual(log[2], receipts._SQL_ADVISORY_LOCK)
        self.assertEqual(db.last.commits, 1)
        self.assertEqual(receipts.initialize_receipts(db.connect),
                         {"schema_created": False, "tables_created": []})
        self.assertEqual(ddl_statements(db.last), [])
        self.assertEqual(len(db.connections), 2)
        self.assert_closed(db)

    def test_one_table_existing_is_verified_before_create(self):
        db = FakeDB()
        db.state["tables"]["quote_heads_v1"] = None
        result = receipts.initialize_receipts(db.connect)
        self.assertEqual(result, {"schema_created": False, "tables_created": ["stock_ingest.quote_heads_v1"]})
        log = db.last.log
        verify_index = next(i for i, (q, p) in enumerate(log)
                            if q == receipts._SQL_INDEXES and p == (RECEIPTS_OID,))
        create_index = next(i for i, (q, _p) in enumerate(log) if q == receipts._SQL_CREATE_HEADS)
        self.assertLess(verify_index, create_index)

    def test_bad_existing_table_blocks_creation(self):
        db = FakeDB()
        db.state["tables"]["quote_heads_v1"] = None
        db.state["tables"]["quote_receipts_v1"]["columns"][4] = (
            5, "payload_sha256", 25, -1, True, False, 100, False)
        with self.assertRaises(receipts.SchemaMismatch) as caught:
            receipts.initialize_receipts(db.connect)
        self.assertTrue(str(caught.exception).startswith("schema mismatch in stock_ingest.quote_receipts_v1"))
        self.assertEqual(ddl_statements(db.last), [])
        self.assertEqual(db.last.commits, 0)
        self.assertGreaterEqual(db.last.rollbacks, 1)
        self.assertIsNone(db.state["tables"]["quote_heads_v1"])
        self.assert_closed(db)

    def test_catalog_mismatches(self):
        def mutate(table, key, index, value):
            def apply(catalog):
                if index is None:
                    catalog[table][key] = value
                elif index == "append":
                    catalog[table][key].append(value)
                else:
                    catalog[table][key][index] = value
            return apply

        R, H = "quote_receipts_v1", "quote_heads_v1"
        ok_rel = (RECEIPTS_OID, "r", "p", False, False, False, False, False, False)

        def rel(**changes):
            fields = list(ok_rel)
            names = ["oid", "kind", "persist", "partition", "typed", "rls", "inherit", "trigger", "rule"]
            for name, value in changes.items():
                fields[names.index(name)] = value
            return tuple(fields)

        cases = {
            "view": mutate(R, "relation", None, rel(kind="v")),
            "partitioned": mutate(R, "relation", None, rel(kind="p")),
            "unlogged": mutate(R, "relation", None, rel(persist="u")),
            "partition": mutate(R, "relation", None, rel(partition=True)),
            "typed": mutate(R, "relation", None, rel(typed=True)),
            "rls": mutate(R, "relation", None, rel(rls=True)),
            "inheritance": mutate(R, "relation", None, rel(inherit=True)),
            "trigger": mutate(R, "relation", None, rel(trigger=True)),
            "rule": mutate(R, "relation", None, rel(rule=True)),
            "wrong type": mutate(R, "columns", 2, (3, "revision", 20, -1, True, False, 0, False)),
            "typmod": mutate(R, "columns", 4, (5, "payload_sha256", 25, 68, True, False, 950, False)),
            "nullable": mutate(R, "columns", 0, (1, "event_id", 2950, -1, False, False, 0, False)),
            "not null parent": mutate(R, "columns", 3, (4, "parent_event_id", 2950, -1, True, False, 0, False)),
            "collation": mutate(R, "columns", 4, (5, "payload_sha256", 25, -1, True, False, 100, False)),
            "default": mutate(R, "columns", 7, (8, "changed", 23, -1, True, False, 0, True)),
            "identity": mutate(R, "columns", 6, (7, "submitted", 23, -1, True, True, 0, False)),
            "renamed": mutate(R, "columns", 5, (6, "meta", 3802, -1, True, False, 0, False)),
            "json not jsonb": mutate(R, "columns", 5, (6, "metadata", 114, -1, True, False, 0, False)),
            "extra column": mutate(R, "columns", "append", (9, "x", 23, -1, False, False, 0, False)),
            "missing column": mutate(H, "columns", None, good_catalog()[H]["columns"][:2]),
            "order": mutate(H, "columns", None, [
                (1, "event_id", 2950, -1, True, False, 0, False),
                (2, "source_date", 1082, -1, True, False, 0, False),
                (3, "revision", 23, -1, True, False, 0, False),
            ]),
            "deferrable": mutate(R, "constraints", 1, ("u", [2, 3], True, False, 2002)),
            "check": mutate(R, "constraints", "append", ("c", [7], False, False, 0)),
            "foreign key": mutate(R, "constraints", "append", ("f", [4], False, False, 0)),
            "missing unique": mutate(R, "constraints", None, [("p", [1], False, False, 2001)]),
            "unique wrong cols": mutate(R, "constraints", 1, ("u", [2], False, False, 2002)),
            "pk wrong cols": mutate(H, "constraints", 0, ("p", [1, 3], False, False, 2003)),
            "extra unique": mutate(H, "constraints", "append", ("u", [3], False, False, 2005)),
            "extra index": mutate(R, "indexes", "append",
                                  (3000, False, True, True, True, False, False, False, 1, 1, [3])),
            "invalid index": mutate(R, "indexes", 0,
                                    (2001, True, False, True, True, False, False, False, 1, 1, [1])),
            "not ready": mutate(R, "indexes", 0,
                                (2001, True, True, False, True, False, False, False, 1, 1, [1])),
            "not immediate": mutate(R, "indexes", 0,
                                    (2001, True, True, True, False, False, False, False, 1, 1, [1])),
            "expression": mutate(R, "indexes", 0,
                                 (2001, True, True, True, True, True, False, False, 1, 1, [0])),
            "predicate": mutate(R, "indexes", 0,
                                (2001, True, True, True, True, False, True, False, 1, 1, [1])),
            "nulls not distinct": mutate(R, "indexes", 1,
                                         (2002, True, True, True, True, False, False, True, 2, 2, [2, 3])),
            "include": mutate(H, "indexes", 1,
                              (2004, True, True, True, True, False, False, False, 2, 1, [2, 3])),
            "index wrong cols": mutate(H, "indexes", 1,
                                       (2004, True, True, True, True, False, False, False, 1, 1, [3])),
        }
        for label, apply in cases.items():
            with self.subTest(case=label):
                db = FakeDB()
                apply(db.state["tables"])
                before = copy.deepcopy(db.state)
                with self.assertRaises(receipts.SchemaMismatch) as caught:
                    receipts.initialize_receipts(db.connect)
                self.assertTrue(str(caught.exception).startswith("schema mismatch in stock_ingest."))
                self.assertEqual(db.state, before)
                self.assertEqual(db.last.commits, 0)
                self.assertTrue(db.last.closed)

    def test_pg18_not_null_constraints_tolerated(self):
        db = FakeDB()
        db.state["tables"]["quote_heads_v1"]["constraints"].append(("n", [3], False, False, 0))
        self.assertEqual(receipts.initialize_receipts(db.connect),
                         {"schema_created": False, "tables_created": []})

    def test_unique_column_order_is_a_set(self):
        db = FakeDB()
        db.state["tables"]["quote_receipts_v1"]["constraints"][1] = ("u", [3, 2], False, False, 2002)
        db.state["tables"]["quote_receipts_v1"]["indexes"][1] = (
            2002, True, True, True, True, False, False, False, 2, 2, [3, 2])
        receipts.initialize_receipts(db.connect)


# --------------------------------------------------------------------------
# submit_event
# --------------------------------------------------------------------------


def event_b(**overrides):
    base = dict(event_id=EID_B, revision=2, parent_event_id=EID_A,
                observed_at=datetime.datetime(2024, 1, 2, 9, 0, 0, tzinfo=UTC))
    base.update(overrides)
    return make_event(**base)


def rows_b():
    return make_rows(close=10.75)


class SubmitTest(unittest.TestCase):
    def setUp(self):
        self.db = FakeDB()

    def submit(self, event=None, rows=None):
        return receipts.submit_event(self.db.connect, event or make_event(), rows or make_rows())

    def assert_all_closed(self):
        for conn in self.db.connections:
            self.assertTrue(conn.closed)
            for cursor in conn.cursors:
                self.assertTrue(cursor.closed)

    def test_first_apply(self):
        result = self.submit()
        prepared = receipts.prepare_event(make_event(), make_rows())
        self.assertEqual(result, {
            "status": "applied",
            "event_id": EID_A,
            "source_date": "2024-01-02",
            "revision": 1,
            "payload_sha256": prepared["payload_sha256"],
            "submitted": 2,
            "changed": 2,
            "original_changed": 2,
            "head_event_id": EID_A,
            "head_revision": 1,
            "is_current_head": True,
        })
        conn = self.db.last
        log = [query for query, _ in conn.log]
        self.assertEqual(log[:3], [ingestion._SQL_SEARCH_PATH, receipts._SQL_SET_ISOLATION,
                                   receipts._SQL_ADVISORY_LOCK])
        self.assertEqual(conn.commits, 1)
        self.assertEqual(len(self.db.connections), 1)
        self.assertEqual(ddl_statements(conn), [])
        receipt = self.db.state["receipts"][EID_A]
        self.assertEqual(json.loads(receipt["metadata"]), prepared["metadata"])
        self.assertEqual((receipt["submitted"], receipt["changed"]), (2, 2))
        self.assertEqual(receipt["payload_sha256"], prepared["payload_sha256"])
        self.assertEqual(self.db.state["heads"][DAY], [EID_A, 1])
        self.assertEqual(len(self.db.state["prices"]), 2)
        # Order: prices, then receipt, then head.
        dml = dml_statements(conn)
        self.assertIsInstance(dml[0], sql.Composable)
        self.assertIsInstance(dml[1], sql.Composable)
        self.assertEqual(dml[2:], [receipts._SQL_INSERT_RECEIPT, receipts._SQL_UPSERT_HEAD])
        self.assert_all_closed()

    def test_noop_rows_counted_as_unchanged(self):
        self.db.upsert_rowcount = 0
        result = self.submit()
        self.assertEqual((result["changed"], result["original_changed"]), (0, 0))
        self.assertEqual(self.db.state["receipts"][EID_A]["changed"], 0)

    def test_retry_same_event_no_dml(self):
        self.submit()
        state = copy.deepcopy(self.db.state)
        result = self.submit()
        self.assertEqual(result["status"], "already_applied")
        self.assertEqual((result["changed"], result["original_changed"]), (0, 2))
        self.assertTrue(result["is_current_head"])
        self.assertEqual(dml_statements(self.db.last), [])
        self.assertEqual(self.db.state, state)
        # Retried with reordered rows: same canonical content.
        result2 = self.submit(rows=list(reversed(make_rows())))
        self.assertEqual(result2, result)

    def test_a_b_retry_a_keeps_b(self):
        self.submit()
        self.assertEqual(self.submit(event_b(), rows_b())["status"], "applied")
        state = copy.deepcopy(self.db.state)
        result = self.submit()
        self.assertEqual(result["status"], "already_applied")
        self.assertEqual(result["head_event_id"], EID_B)
        self.assertEqual(result["head_revision"], 2)
        self.assertFalse(result["is_current_head"])
        self.assertEqual(self.db.state, state)
        self.assertEqual(dml_statements(self.db.last), [])

    def test_a_b_then_new_c_with_a_content_applies(self):
        self.submit()
        self.submit(event_b(), rows_b())
        event_c = make_event(event_id=EID_C, revision=3, parent_event_id=EID_B,
                             observed_at=datetime.datetime(2024, 1, 2, 10, 0, 0, tzinfo=UTC))
        result = self.submit(event_c, make_rows())
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.db.state["heads"][DAY], [EID_C, 3])

    def test_same_id_different_content(self):
        self.submit()
        later = datetime.datetime(2024, 1, 2, 3, 4, 5, 7, tzinfo=UTC)
        for event, rows in (
            (make_event(), rows_b()),
            (make_event(observed_at=later), make_rows()),
            (make_event(twse_sha256="d" * 64), make_rows()),
            (make_event(), make_rows()[:1]),
            (make_event(source_date=DAY2), [make_row("2330", day=DAY2)]),
        ):
            with self.subTest():
                state = copy.deepcopy(self.db.state)
                with self.assertRaises(receipts.EventConflict) as caught:
                    self.submit(event, rows)
                self.assertEqual(caught.exception.kind, "event_id_reused")
                self.assertNotIn(EID_A, str(caught.exception))
                self.assertEqual(dml_statements(self.db.last), [])
                self.assertEqual(self.db.last.commits, 0)
                self.assertEqual(self.db.state, state)

    def test_stale_or_missing_parent(self):
        self.submit()
        cases = [
            make_event(event_id=EID_B),  # second revision 1
            make_event(event_id=EID_B, revision=3, parent_event_id=EID_A),  # skip
            make_event(event_id=EID_B, revision=2, parent_event_id=EID_C),  # wrong parent
        ]
        for event in cases:
            with self.subTest():
                state = copy.deepcopy(self.db.state)
                with self.assertRaises(receipts.EventConflict) as caught:
                    self.submit(event)
                self.assertEqual(caught.exception.kind, "stale_or_missing_parent")
                self.assertEqual(dml_statements(self.db.last), [])
                self.assertEqual(self.db.state, state)
        # Parent valid once, stale afterwards.
        self.submit(event_b(), rows_b())
        with self.assertRaises(receipts.EventConflict) as caught:
            self.submit(event_b(event_id=EID_C), rows_b())
        self.assertEqual(caught.exception.kind, "stale_or_missing_parent")

    def test_revision_two_without_head(self):
        with self.assertRaises(receipts.EventConflict) as caught:
            self.submit(event_b())
        self.assertEqual(caught.exception.kind, "stale_or_missing_parent")
        self.assertEqual(self.db.state["receipts"], {})

    def test_dates_isolated(self):
        self.submit()
        result = self.submit(make_event(event_id=EID_D, source_date=DAY2),
                             [make_row("2330", day=DAY2)])
        self.assertEqual(result["status"], "applied")
        self.assertEqual(self.db.state["heads"], {DAY: [EID_A, 1], DAY2: [EID_D, 1]})

    def test_not_initialized(self):
        for setup in ("no schema", "no heads"):
            with self.subTest(setup=setup):
                self.db = FakeDB(initialized=(setup != "no schema"))
                if setup == "no heads":
                    self.db.state["tables"]["quote_heads_v1"] = None
                with self.assertRaises(receipts.SchemaMismatch) as caught:
                    self.submit()
                self.assertIn("stock_ingest", str(caught.exception))
                self.assertIn("initialize_receipts", str(caught.exception))
                self.assertEqual(ddl_statements(self.db.last), [])
                self.assertEqual(dml_statements(self.db.last), [])
                self.assertEqual(self.db.last.commits, 0)

    def test_bad_schema_rejected_on_submit(self):
        self.db.state["tables"]["quote_heads_v1"]["relation"] = (
            HEADS_OID, "r", "p", False, False, False, False, True, False)
        with self.assertRaises(receipts.SchemaMismatch):
            self.submit()
        self.assertEqual(dml_statements(self.db.last), [])

    def assert_db_failure_rolls_back(self, expect_commit_message=False):
        state = copy.deepcopy(self.db.state)
        with self.assertRaises(receipts.DatabaseFailure) as caught:
            self.submit()
        exc = caught.exception
        self.assertNotIn(SECRET, str(exc))
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        if expect_commit_message:
            self.assertIn("commit failed", str(exc))
        else:
            self.assertEqual(self.db.last.commits, 0)
            self.assertEqual(self.db.state, state)
        self.assertGreaterEqual(self.db.last.rollbacks, 1)
        self.assert_all_closed()

    def test_failure_during_price_upsert(self):
        self.db.fail_on = "upsert"
        self.assert_db_failure_rolls_back()

    def test_failure_after_prices_before_receipt(self):
        self.db.fail_on = "insert_receipt"
        self.assert_db_failure_rolls_back()

    def test_failure_after_receipt_before_head(self):
        self.db.fail_on = "upsert_head"
        self.assert_db_failure_rolls_back()

    def test_unexpected_rowcount(self):
        for value in (5, -1, None):
            with self.subTest(value=value):
                self.db = FakeDB()
                self.db.upsert_rowcount = value
                self.assert_db_failure_rolls_back()

    def test_head_update_rowcount_zero_rolls_back(self):
        self.submit()
        state = copy.deepcopy(self.db.state)

        def connect():
            # Simulates a head that no longer matches the expected old value
            # by rewriting the expected-old parameters seen by the fake.
            conn = self.db.connect()
            real_cursor = conn.cursor

            def cursor():
                cur = real_cursor()
                real_execute = cur.execute

                def execute(query, params=None):
                    if query == receipts._SQL_UPSERT_HEAD:
                        params = params[:3] + (EID_C, 1)
                    return real_execute(query, params)

                cur.execute = execute
                return cur

            conn.cursor = cursor
            return conn

        with self.assertRaises(receipts.DatabaseFailure):
            receipts.submit_event(connect, event_b(), rows_b())
        self.assertEqual(self.db.state, state)

    def test_commit_failure_before_server_commit(self):
        self.db.commit_mode = "fail_before"
        self.assert_db_failure_rolls_back(expect_commit_message=True)
        self.assertEqual(self.db.state["receipts"], {})
        self.db.commit_mode = "ok"
        self.assertEqual(self.submit()["status"], "applied")

    def test_commit_success_then_client_error(self):
        self.db.commit_mode = "fail_after"
        self.assert_db_failure_rolls_back(expect_commit_message=True)
        self.assertIn(EID_A, self.db.state["receipts"])
        self.db.commit_mode = "ok"
        connections_before = len(self.db.connections)
        result = self.submit()
        self.assertEqual(len(self.db.connections), connections_before + 1)
        self.assertEqual(result["status"], "already_applied")
        self.assertEqual(result["changed"], 0)
        self.assertEqual(result["original_changed"], 2)

    def test_connect_failure(self):
        def connect():
            raise RuntimeError(SECRET)

        with self.assertRaises(ingestion.ConnectionFailure) as caught:
            receipts.submit_event(connect, make_event(), make_rows())
        self.assertNotIn(SECRET, str(caught.exception))

    # ---- corrupted ledger state -------------------------------------------

    def test_dangling_head(self):
        self.db.state["heads"][DAY] = [EID_B, 1]
        with self.assertRaises(receipts.SchemaMismatch):
            self.submit()
        self.assertEqual(dml_statements(self.db.last), [])

    def test_receipts_without_head(self):
        self.submit()
        del self.db.state["heads"][DAY]
        with self.assertRaises(receipts.SchemaMismatch):
            self.submit(make_event(event_id=EID_B))
        with self.assertRaises(receipts.SchemaMismatch):
            self.submit()  # retry also refuses: head missing

    def test_head_behind_newer_receipt(self):
        self.submit()
        self.submit(event_b(), rows_b())
        self.db.state["heads"][DAY] = [EID_A, 1]
        with self.assertRaises(receipts.SchemaMismatch):
            self.submit(event_b(event_id=EID_C), rows_b())

    def test_head_revision_contradicts_receipt(self):
        self.submit()
        self.db.state["heads"][DAY] = [EID_A, 2]
        with self.assertRaises(receipts.SchemaMismatch):
            self.submit()

    def test_corrupted_receipt_rows(self):
        def corrupt(field, value):
            def apply(receipt):
                receipt[field] = value
            return apply

        def corrupt_metadata(key, value):
            def apply(receipt):
                metadata = json.loads(receipt["metadata"])
                metadata[key] = value
                receipt["metadata"] = json.dumps(metadata)
            return apply

        cases = {
            "changed > submitted": corrupt("changed", 3),
            "negative changed": corrupt("changed", -1),
            "zero submitted": corrupt("submitted", 0),
            "bad payload": corrupt("payload_sha256", "x"),
            "bad json": corrupt("metadata", "{"),
            "nan json": corrupt("metadata", "NaN"),
            "parent on rev1": corrupt("parent_event_id", EID_B),
            "metadata id": corrupt_metadata("event_id", EID_B),
            "metadata date": corrupt_metadata("source_date", "2024-01-03"),
            "metadata revision float": corrupt_metadata("revision", 1.0),
            "metadata extra": corrupt_metadata("extra", 1),
        }
        for label, apply in cases.items():
            with self.subTest(case=label):
                self.db = FakeDB()
                self.submit()
                apply(self.db.state["receipts"][EID_A])
                state = copy.deepcopy(self.db.state)
                with self.assertRaises(receipts.SchemaMismatch) as caught:
                    self.submit()
                self.assertIn("stock_ingest.quote_receipts_v1", str(caught.exception))
                self.assertEqual(self.db.state, state)
                self.assertEqual(dml_statements(self.db.last), [])


if __name__ == "__main__":
    unittest.main()
