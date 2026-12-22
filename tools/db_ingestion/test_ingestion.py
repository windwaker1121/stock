"""Unit tests for ingestion.py.  No database is needed: connections are fakes.

Real-database behaviour (catalog queries, concurrency, NaN/NULL round trips,
drift on a live server) is out of scope here and covered by separate
acceptance testing.
"""

import datetime
import importlib.util
import math
import re
import traceback
import unittest
from pathlib import Path
from unittest import mock

import psycopg2
import psycopg2.extensions
from psycopg2 import sql

import ingestion

SECRET = "Sentinel-S3cr3t-☃-pw"

EXPECTED_FIELDS = (
    "open", "high", "low", "close", "volume", "tick_number", "total_price",
    "last_buy", "last_sell", "rev", "pe", "pn", "dy",
)

INT4, BOOL, BYTEA, FLOAT8, VARCHAR, DATE, NUMERIC = 23, 16, 17, 701, 1043, 1082, 1700


def render(obj):
    """Render a psycopg2.sql object without a live connection (test only)."""
    if isinstance(obj, sql.Composed):
        return "".join(render(part) for part in obj.seq)
    if isinstance(obj, sql.Identifier):
        return ".".join('"%s"' % s.replace('"', '""') for s in obj.strings)
    if isinstance(obj, sql.Placeholder):
        return "%s" if obj.name is None else "%%(%s)s" % obj.name
    if isinstance(obj, sql.SQL):
        return obj.string
    return str(obj)


def full_text(exc):
    return "".join(traceback.format_exception(exc))


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.closed = False
        self.rowcount = -1
        self._rows = []

    def execute(self, query, params=None):
        self.conn.executed.append((query, params))
        rows, self.rowcount = self.conn.handler(query, params)
        self._rows = list(rows or [])

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, handler=None, commit_error=None):
        self.handler = handler or (lambda query, params: (None, 1))
        self.commit_error = commit_error
        self.executed = []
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
        if self.commit_error is not None:
            raise self.commit_error

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True

    def statements(self):
        """Executed queries except the leading SET LOCAL search_path."""
        return [(q, p) for q, p in self.executed if q != ingestion._SQL_SEARCH_PATH]


class UndefinedTableError(psycopg2.ProgrammingError):
    pgcode = "42P01"


def must_not_connect():
    raise AssertionError("connect must not be called")


# --------------------------------------------------------------------------
# A small fake catalog for bootstrap.  It models tables as described in
# task.md and answers the module's catalog queries.
# --------------------------------------------------------------------------


class FakeTable:
    def __init__(self, name, oid):
        self.name = name
        self.oid = oid
        self.relation = dict(relkind="r", persistence="p", partition=False, typed=False,
                             rls=False, inherits=False, triggers=False, rules=False)
        if name in ("date", "pe_date"):
            cols = [("serial", INT4, True, "nextval('public.%s_serial_seq'::regclass)" % name),
                    ("date", DATE, False, None), ("twse", BYTEA, False, None),
                    ("tpex", BYTEA, False, None), ("done", BOOL, False, "false")]
            pk, extra_unique = "serial", ["date"]
        elif name == "stock_name":
            cols = [("name", VARCHAR, True, None), ("stock_id", VARCHAR, False, None)]
            pk, extra_unique = "name", []
        else:
            cols = [("date", DATE, True, None)] + [(f, FLOAT8, False, None) for f in EXPECTED_FIELDS]
            pk, extra_unique = "date", []
        self.columns = [
            dict(name=n, type=t, typmod=-1, notnull=nn, special=False,
                 collation=100 if t == VARCHAR else 0, default=d)
            for n, t, nn, d in cols
        ]
        self.constraints = [dict(contype="p", cols=[pk], deferrable=False, deferred=False)]
        self.constraints += [dict(contype="u", cols=[c], deferrable=False, deferred=False)
                             for c in extra_unique]
        self.indexes = [dict(unique=True, valid=True, ready=True, immediate=True,
                             constraint=True, nnd=False) for _ in self.constraints]
        self.serial = (True, True, True, True)

    def add_column(self, name, type=FLOAT8, notnull=False, default=None, special=False):
        self.columns.append(dict(name=name, type=type, typmod=-1, notnull=notnull,
                                 special=special, collation=0, default=default))

    def attnum(self, column):
        return [c["name"] for c in self.columns].index(column) + 1


class FakeCatalog:
    def __init__(self, existing=()):
        self.tables = {}
        self.creates = []
        self.fail_on = None  # query string constant that should raise
        self._next_oid = 16384
        for name in existing:
            self.add(name)

    def add(self, name):
        self._next_oid += 1
        table = FakeTable(name, self._next_oid)
        self.tables[name] = table
        return table

    def by_oid(self, oid):
        return next(t for t in self.tables.values() if t.oid == oid)

    def __call__(self, query, params):
        if self.fail_on is not None and query == self.fail_on:
            raise psycopg2.ProgrammingError("relation failure " + SECRET)
        if isinstance(query, sql.Composable):
            match = re.match(r'CREATE TABLE "public"\."([^"]+)" \(', render(query))
            assert match, render(query)
            self.creates.append(match.group(1))
            self.add(match.group(1))
            return None, -1
        if query in (ingestion._SQL_SEARCH_PATH, ingestion._SQL_ADVISORY_LOCK):
            return None, -1
        if query == ingestion._SQL_RELATION:
            table = self.tables.get(params[0])
            if table is None:
                return [], 0
            r = table.relation
            return [(table.oid, r["relkind"], r["persistence"], r["partition"], r["typed"],
                     r["rls"], r["inherits"], r["triggers"], r["rules"])], 1
        if query == ingestion._SQL_COLUMNS:
            table = self.by_oid(params[0])
            rows = []
            for attnum, c in enumerate(table.columns, start=1):
                adoid = table.oid * 100 + attnum if c["default"] is not None else None
                rows.append((attnum, c["name"], c["type"], c["typmod"], c["notnull"],
                             c["special"], c["collation"], adoid, c["default"]))
            return rows, len(rows)
        if query == ingestion._SQL_SERIAL:
            return [self.by_oid(params[2]).serial], 1
        if query == ingestion._SQL_CONSTRAINTS:
            table = self.by_oid(params[0])
            rows = [(c["contype"], [table.attnum(col) for col in c["cols"]],
                     c["deferrable"], c["deferred"]) for c in table.constraints]
            return rows, len(rows)
        if query == ingestion._SQL_INDEXES:
            table = self.by_oid(params[0])
            rows = [(i["unique"], i["valid"], i["ready"], i["immediate"], i["constraint"], i["nnd"])
                    for i in table.indexes]
            return rows, len(rows)
        raise AssertionError("unexpected query")


# --------------------------------------------------------------------------


class ImportTests(unittest.TestCase):
    def test_import_has_no_connection_or_cursor(self):
        path = Path(__file__).with_name("ingestion.py")
        spec = importlib.util.spec_from_file_location("ingestion_import_probe", path)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(psycopg2, "connect", side_effect=AssertionError("connected")) as connect:
            spec.loader.exec_module(module)
        connect.assert_not_called()
        for value in vars(module).values():
            self.assertNotIsInstance(value, (psycopg2.extensions.connection, psycopg2.extensions.cursor))

    def test_field_names_exact_order(self):
        self.assertEqual(ingestion.FIELD_NAMES, EXPECTED_FIELDS)
        self.assertIsInstance(ingestion.FIELD_NAMES, tuple)


class ConnectFromEnvTests(unittest.TestCase):
    def env(self, **overrides):
        env = {
            "POSTGRES_HOST": "db.example.invalid",
            "POSTGRES_PORT": "5432",
            "POSTGRES_DB": "stocks",
            "POSTGRES_USER": "ingest",
            "POSTGRES_PASSWORD": SECRET,
        }
        env.update(overrides)
        return env

    def test_passes_explicit_parameters(self):
        conn = object()
        connect_fn = mock.Mock(return_value=conn)
        result = ingestion.connect_from_env(self.env(), connect_fn=connect_fn, sleep_fn=mock.Mock())
        self.assertIs(result, conn)
        connect_fn.assert_called_once_with(
            host="db.example.invalid", port=5432, dbname="stocks", user="ingest",
            password=SECRET, connect_timeout=3, application_name="stock-offline-ingestion",
            options="-c statement_timeout=10000 -c lock_timeout=5000",
        )

    def test_default_connect_fn_is_psycopg2_connect(self):
        with mock.patch.object(ingestion.psycopg2, "connect", return_value="conn") as connect:
            self.assertEqual(ingestion.connect_from_env(self.env()), "conn")
        connect.assert_called_once()
        self.assertEqual(connect.call_args.kwargs["dbname"], "stocks")

    def test_invalid_env_never_connects_and_does_not_echo(self):
        cases = {
            "not mapping": list(self.env().items()),
            "missing key": {k: v for k, v in self.env().items() if k != "POSTGRES_DB"},
            "empty host": self.env(POSTGRES_HOST=""),
            "empty password": self.env(POSTGRES_PASSWORD=""),
            "non-str user": self.env(POSTGRES_USER=123),
            "NUL in password": self.env(POSTGRES_PASSWORD=SECRET + "\x00"),
            "NUL in host": self.env(POSTGRES_HOST="h\x00" + SECRET),
            "port zero": self.env(POSTGRES_PORT="0"),
            "port too big": self.env(POSTGRES_PORT="65536"),
            "port sign": self.env(POSTGRES_PORT="+5432"),
            "port space": self.env(POSTGRES_PORT=" 5432"),
            "port newline": self.env(POSTGRES_PORT="5432\n"),
            "port non-ascii digits": self.env(POSTGRES_PORT="٥٤٣٢"),
            "port int": self.env(POSTGRES_PORT=5432),
            "port secret": self.env(POSTGRES_PORT=SECRET),
        }
        for label, env in cases.items():
            with self.subTest(label):
                connect_fn = mock.Mock()
                with self.assertRaises(ingestion.InputError) as ctx:
                    ingestion.connect_from_env(env, connect_fn=connect_fn)
                connect_fn.assert_not_called()
                self.assertNotIn(SECRET, full_text(ctx.exception))

    def test_invalid_attempts_and_delay(self):
        for kwargs in ({"attempts": 0}, {"attempts": 6}, {"attempts": True}, {"attempts": 2.0},
                       {"delay": -0.1}, {"delay": 2.01}, {"delay": math.nan}, {"delay": math.inf},
                       {"delay": True}, {"delay": "0.1"},
                       # Regression: math.isfinite(10**1000) raises OverflowError.
                       {"delay": 10 ** 1000}, {"delay": -(10 ** 1000)}, {"delay": 3}):
            with self.subTest(repr(kwargs)[:40]):
                connect_fn = mock.Mock()
                sleep_fn = mock.Mock()
                with self.assertRaises(ingestion.InputError):
                    ingestion.connect_from_env(self.env(), connect_fn=connect_fn,
                                               sleep_fn=sleep_fn, **kwargs)
                connect_fn.assert_not_called()
                sleep_fn.assert_not_called()

    def test_integer_delay_boundaries_accepted(self):
        for delay in (0, 2, 2.0):
            with self.subTest(delay=delay):
                connect_fn = mock.Mock(side_effect=[psycopg2.OperationalError("x"), "conn"])
                sleep_fn = mock.Mock()
                self.assertEqual(ingestion.connect_from_env(self.env(), attempts=2, delay=delay,
                                                            connect_fn=connect_fn, sleep_fn=sleep_fn),
                                 "conn")
                sleep_fn.assert_called_once_with(delay)

    def test_retries_operational_error_then_succeeds(self):
        connect_fn = mock.Mock(side_effect=[psycopg2.OperationalError("x"), psycopg2.OperationalError("y"), "conn"])
        sleep_fn = mock.Mock()
        result = ingestion.connect_from_env(self.env(), attempts=3, delay=0.25,
                                            connect_fn=connect_fn, sleep_fn=sleep_fn)
        self.assertEqual(result, "conn")
        self.assertEqual(connect_fn.call_count, 3)
        self.assertEqual(sleep_fn.call_args_list, [mock.call(0.25), mock.call(0.25)])

    def test_exhausted_retries_are_bounded_and_sanitized(self):
        for attempts in (1, 2, 5):
            with self.subTest(attempts=attempts):
                connect_fn = mock.Mock(side_effect=psycopg2.OperationalError("password=" + SECRET))
                sleep_fn = mock.Mock()
                with self.assertRaises(ingestion.ConnectionFailure) as ctx:
                    ingestion.connect_from_env(self.env(), attempts=attempts, delay=0,
                                               connect_fn=connect_fn, sleep_fn=sleep_fn)
                self.assertEqual(connect_fn.call_count, attempts)
                self.assertEqual(sleep_fn.call_count, attempts - 1)
                exc = ctx.exception
                self.assertIsNone(exc.__cause__)
                self.assertIsNone(exc.__context__)
                self.assertNotIn(SECRET, str(exc))
                self.assertNotIn(SECRET, full_text(exc))

    def test_unexpected_error_not_retried_and_sanitized(self):
        for error in (ValueError("bad " + SECRET), psycopg2.ProgrammingError(SECRET)):
            with self.subTest(type(error).__name__):
                connect_fn = mock.Mock(side_effect=error)
                sleep_fn = mock.Mock()
                with self.assertRaises(ingestion.ConnectionFailure) as ctx:
                    ingestion.connect_from_env(self.env(), connect_fn=connect_fn, sleep_fn=sleep_fn)
                self.assertEqual(connect_fn.call_count, 1)
                sleep_fn.assert_not_called()
                self.assertIsNone(ctx.exception.__context__)
                self.assertNotIn(SECRET, full_text(ctx.exception))


class BootstrapTests(unittest.TestCase):
    def run_bootstrap(self, catalog, stock_ids=("0050",)):
        conn = FakeConnection(catalog)
        connect = mock.Mock(return_value=conn)
        return conn, connect, lambda: ingestion.bootstrap(connect, list(stock_ids))

    def assert_cleaned_up(self, conn, committed):
        self.assertTrue(conn.closed)
        self.assertTrue(conn.cursors and all(c.closed for c in conn.cursors))
        self.assertEqual(conn.commits, 1 if committed else 0)
        if not committed:
            self.assertGreaterEqual(conn.rollbacks, 1)

    def test_invalid_stock_ids_never_connect(self):
        cases = [
            None, "0050", {"0050"}, (s for s in ["0050"]),
            ["12"], ["1" * 13], ["00a0"], ["0050 "], ["0050\n"], [" 0050"], [""],
            ["٠١٢"], ["００５０"], [50], [b"0050"],
            ["0050", "0050"], ["%03d" % i for i in range(10001)],
        ]
        for stock_ids in cases:
            with self.subTest(repr(stock_ids)[:40]):
                with self.assertRaises(ingestion.InputError):
                    ingestion.bootstrap(must_not_connect, stock_ids)

    def test_fresh_database_creates_everything_in_one_transaction(self):
        catalog = FakeCatalog()
        conn, connect, call = self.run_bootstrap(catalog, ["2330", "0050", "006208"])
        result = call()
        expected = ["date", "pe_date", "stock_name", "s_0050", "s_006208", "s_2330"]
        self.assertEqual(result, {"tables_created": expected, "tables_checked": expected})
        self.assertEqual(catalog.creates, expected)
        connect.assert_called_once_with()
        self.assertFalse(conn.autocommit)
        self.assert_cleaned_up(conn, committed=True)

        queries = [q for q, _ in conn.executed]
        self.assertEqual(queries[0], ingestion._SQL_SEARCH_PATH)
        self.assertEqual(queries[1], ingestion._SQL_ADVISORY_LOCK)
        self.assertEqual(conn.executed[1][1], (ingestion._ADVISORY_LOCK_KEY,))
        self.assertNotIn(ingestion._SQL_ADVISORY_LOCK, queries[2:])

    def test_create_statements_are_qualified_and_preserve_leading_zero(self):
        catalog = FakeCatalog(existing=["date", "pe_date", "stock_name"])
        conn, _, call = self.run_bootstrap(catalog, ["0050"])
        call()
        ddl = [render(q) for q, _ in conn.executed if isinstance(q, sql.Composable)]
        self.assertEqual(len(ddl), 1)
        self.assertTrue(ddl[0].startswith('CREATE TABLE "public"."s_0050" ("date" DATE PRIMARY KEY'))
        for field in EXPECTED_FIELDS:
            self.assertIn('"%s" DOUBLE PRECISION' % field, ddl[0])
        self.assertNotRegex(ddl[0], r"\b(ALTER|DROP)\b")

    def test_second_bootstrap_does_no_ddl(self):
        catalog = FakeCatalog()
        self.run_bootstrap(catalog, ["0050", "2330"])[2]()
        conn, _, call = self.run_bootstrap(catalog, ["2330", "0050"])
        result = call()
        self.assertEqual(result["tables_created"], [])
        self.assertEqual(result["tables_checked"], ["date", "pe_date", "stock_name", "s_0050", "s_2330"])
        self.assertFalse(any(isinstance(q, sql.Composable) for q, _ in conn.executed))
        self.assert_cleaned_up(conn, committed=True)

    def test_empty_stock_ids_still_ensures_base_tables(self):
        catalog = FakeCatalog()
        _, _, call = self.run_bootstrap(catalog, [])
        self.assertEqual(call()["tables_created"], ["date", "pe_date", "stock_name"])

    def test_accepted_structural_variants(self):
        def redundant_pk_unique(c):
            t = c.tables["s_0050"]
            t.constraints.append(dict(contype="u", cols=["date"], deferrable=False, deferred=False))
            t.indexes.append(dict(unique=True, valid=True, ready=True, immediate=True, constraint=True, nnd=False))

        def plain_index(c):
            c.tables["s_0050"].indexes.append(
                dict(unique=False, valid=True, ready=True, immediate=True, constraint=False, nnd=False))

        def cast_false_default(c):
            c.tables["pe_date"].columns[4]["default"] = "'false'::boolean"

        def pg18_not_null(c):
            c.tables["s_0050"].constraints.append(dict(contype="n", cols=["date"], deferrable=False, deferred=False))

        for mutate in (redundant_pk_unique, plain_index, cast_false_default, pg18_not_null):
            with self.subTest(mutate.__name__):
                catalog = FakeCatalog(existing=["date", "pe_date", "stock_name", "s_0050"])
                mutate(catalog)
                conn, _, call = self.run_bootstrap(catalog)
                self.assertEqual(call()["tables_created"], [])
                self.assert_cleaned_up(conn, committed=True)

    def test_existing_stock_table_extension_variants_accepted_without_ddl(self):
        variants = {"base13": [], "eps": ["eps"], "eps_bps": ["eps", "bps"]}
        for label, extra in variants.items():
            with self.subTest(label):
                catalog = FakeCatalog(existing=["date", "pe_date", "stock_name", "s_0050"])
                for column in extra:
                    catalog.tables["s_0050"].add_column(column)
                before = [dict(c) for c in catalog.tables["s_0050"].columns]
                conn, _, call = self.run_bootstrap(catalog, ["0050"])
                result = call()
                self.assertEqual(result["tables_created"], [])
                self.assertFalse(any(isinstance(q, sql.Composable) for q, _ in conn.executed))
                self.assertEqual(catalog.tables["s_0050"].columns, before)
                self.assert_cleaned_up(conn, committed=True)

    def test_new_stock_table_has_no_extension_columns(self):
        catalog = FakeCatalog(existing=["date", "pe_date", "stock_name"])
        conn, _, call = self.run_bootstrap(catalog, ["2330"])
        call()
        [ddl] = [render(q) for q, _ in conn.executed if isinstance(q, sql.Composable)]
        self.assertNotIn('"eps"', ddl)
        self.assertNotIn('"bps"', ddl)
        self.assertEqual(ddl.count("DOUBLE PRECISION"), len(EXPECTED_FIELDS))

    def test_extension_column_drift_rejected(self):
        def tail(*specs):
            def mutate(t):
                for spec in specs:
                    name, kw = (spec, {}) if isinstance(spec, str) else spec
                    t.add_column(name, **kw)
            mutate.__name__ = "tail_" + "_".join(s if isinstance(s, str) else s[0] for s in specs)
            return mutate

        cases = [
            ("s_0050", tail("bps"), "columns"),                      # bps without eps
            ("s_0050", tail("bps", "eps"), "columns"),               # wrong order
            ("s_0050", tail("eps", "bps", "roe"), "columns"),        # arbitrary extra
            ("s_0050", tail("eps", "eps2"), "columns"),
            ("s_0050", tail(("eps", {"type": NUMERIC})), "columns"),
            ("s_0050", tail(("eps", {"notnull": True})), "columns"),
            ("s_0050", tail("eps", ("bps", {"default": "0"})), "column defaults"),
            ("s_0050", tail(("eps", {"special": True})), "column defaults"),
            ("stock_name", tail("eps"), "columns"),                  # not for base tables
            ("date", tail("eps"), "columns"),
        ]
        for table, mutate, category in cases:
            with self.subTest(table=table, mutate=mutate.__name__):
                catalog = FakeCatalog(existing=["date", "pe_date", "stock_name", "s_0050"])
                mutate(catalog.tables[table])
                conn, _, call = self.run_bootstrap(catalog)
                with self.assertRaises(ingestion.SchemaMismatch) as ctx:
                    call()
                self.assertEqual((ctx.exception.table, ctx.exception.category), (table, category))
                self.assertEqual(catalog.creates, [])
                self.assert_cleaned_up(conn, committed=False)

    def test_unique_constraint_on_extension_column_rejected(self):
        catalog = FakeCatalog(existing=["date", "pe_date", "stock_name", "s_0050"])
        table = catalog.tables["s_0050"]
        table.add_column("eps")
        table.constraints.append(dict(contype="u", cols=["eps"], deferrable=False, deferred=False))
        conn, _, call = self.run_bootstrap(catalog)
        with self.assertRaises(ingestion.SchemaMismatch) as ctx:
            call()
        self.assertEqual(ctx.exception.category, "constraints")

    def test_drift_is_rejected_without_repair(self):
        def rel(**kw):
            return lambda t: t.relation.update(kw)

        def col(index, **kw):
            return lambda t: t.columns[index].update(kw)

        def constraint(**kw):
            return lambda t: t.constraints.append(dict(dict(cols=["date"], deferrable=False, deferred=False), **kw))

        def unique_index(t):
            t.indexes.append(dict(unique=True, valid=True, ready=True, immediate=True, constraint=False, nnd=False))

        def swap_columns(t):
            t.columns[1], t.columns[2] = t.columns[2], t.columns[1]

        def extra_column(t):
            t.columns.append(dict(name="extra", type=FLOAT8, typmod=-1, notnull=False,
                                  special=False, collation=0, default=None))

        def deferrable_pk(t):
            t.constraints[0]["deferrable"] = True

        def drop_date_unique(t):
            del t.constraints[1]
            del t.indexes[1]

        def nulls_not_distinct(t):
            t.indexes[1]["nnd"] = True

        def serial_not_owned(t):
            t.serial = (True, True, False, True)

        cases = [
            ("s_0050", rel(relkind="v"), "relation kind"),
            ("s_0050", rel(relkind="p"), "relation kind"),
            ("s_0050", rel(typed=True), "relation kind"),
            ("s_0050", rel(persistence="u"), "persistence"),
            ("s_0050", rel(partition=True), "inheritance or partitioning"),
            ("s_0050", rel(inherits=True), "inheritance or partitioning"),
            ("s_0050", rel(rls=True), "row level security"),
            ("s_0050", rel(triggers=True), "triggers"),
            ("s_0050", rel(rules=True), "rules"),
            ("s_0050", col(4, type=NUMERIC), "columns"),
            ("s_0050", col(0, notnull=False), "columns"),
            ("s_0050", col(1, notnull=True), "columns"),
            ("s_0050", col(2, name="High"), "columns"),
            ("s_0050", swap_columns, "columns"),
            ("s_0050", extra_column, "columns"),
            ("s_0050", col(3, default="0"), "column defaults"),
            ("s_0050", col(3, special=True), "column defaults"),
            ("s_0050", constraint(contype="c"), "constraints"),
            ("s_0050", constraint(contype="f"), "constraints"),
            ("s_0050", constraint(contype="x"), "constraints"),
            ("s_0050", constraint(contype="u", cols=["open"]), "constraints"),
            ("s_0050", deferrable_pk, "constraints"),
            ("s_0050", unique_index, "indexes"),
            ("stock_name", col(0, typmod=24), "columns"),
            ("stock_name", col(1, collation=950), "columns"),
            ("stock_name", col(1, default="'" + SECRET + "'::character varying"), "column defaults"),
            ("date", col(4, default="true"), "column defaults"),
            ("date", col(0, default="1"), "column defaults"),
            ("date", col(0, type=20), "columns"),
            ("date", serial_not_owned, "serial sequence"),
            ("date", drop_date_unique, "constraints"),
            ("pe_date", nulls_not_distinct, "indexes"),
        ]
        for table, mutate, category in cases:
            with self.subTest(table=table, category=category, mutate=getattr(mutate, "__name__", "")):
                catalog = FakeCatalog(existing=["date", "pe_date", "stock_name", "s_0050"])
                mutate(catalog.tables[table])
                conn, _, call = self.run_bootstrap(catalog)
                with self.assertRaises(ingestion.SchemaMismatch) as ctx:
                    call()
                self.assertEqual(ctx.exception.table, table)
                self.assertEqual(ctx.exception.category, category)
                self.assertIn("public." + table, str(ctx.exception))
                self.assertNotIn(SECRET, full_text(ctx.exception))
                self.assertEqual(catalog.creates, [])
                self.assert_cleaned_up(conn, committed=False)

    def test_sql_error_is_sanitized_and_rolled_back(self):
        catalog = FakeCatalog()
        catalog.fail_on = ingestion._SQL_COLUMNS
        conn, _, call = self.run_bootstrap(catalog)
        with self.assertRaises(ingestion.DatabaseFailure) as ctx:
            call()
        exc = ctx.exception
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        self.assertNotIn(SECRET, full_text(exc))
        self.assert_cleaned_up(conn, committed=False)

    def test_commit_failure_is_sanitized(self):
        conn = FakeConnection(FakeCatalog(), commit_error=psycopg2.OperationalError(SECRET))
        with self.assertRaises(ingestion.DatabaseFailure) as ctx:
            ingestion.bootstrap(lambda: conn, ["0050"])
        self.assertIn("commit", str(ctx.exception))
        self.assertNotIn(SECRET, full_text(ctx.exception))
        self.assert_cleaned_up(conn, committed=True)  # commit attempted exactly once
        self.assertGreaterEqual(conn.rollbacks, 1)

    def test_connect_errors(self):
        def raising():
            raise psycopg2.OperationalError(SECRET)

        with self.assertRaises(ingestion.ConnectionFailure) as ctx:
            ingestion.bootstrap(raising, ["0050"])
        self.assertNotIn(SECRET, full_text(ctx.exception))

        original = ingestion.ConnectionFailure("database connection failed after 3 attempt(s)")

        def raising_own():
            raise original

        with self.assertRaises(ingestion.ConnectionFailure) as ctx:
            ingestion.bootstrap(raising_own, ["0050"])
        self.assertIs(ctx.exception, original)

    def test_cursor_failure_still_closes_connection(self):
        conn = FakeConnection()
        conn.cursor = mock.Mock(side_effect=psycopg2.InterfaceError(SECRET))
        with self.assertRaises(ingestion.DatabaseFailure):
            ingestion.bootstrap(lambda: conn, [])
        self.assertTrue(conn.closed)
        self.assertEqual(conn.rollbacks, 1)


class WriteBatchTests(unittest.TestCase):
    D1 = datetime.date(2024, 1, 2)
    D2 = datetime.date(2024, 1, 3)

    def row(self, stock_id="0050", date=None, **values):
        return {"stock_id": stock_id, "date": date or self.D1, "values": values or {"close": 1.5}}

    def run_batch(self, rows, rowcounts=None, commit_error=None):
        counts = iter(rowcounts or [])

        def handler(query, params):
            if query == ingestion._SQL_SEARCH_PATH:
                return None, -1
            return None, next(counts, 1)

        conn = FakeConnection(handler, commit_error=commit_error)
        connect = mock.Mock(return_value=conn)
        return conn, connect, lambda: ingestion.write_batch(connect, rows)

    def test_empty_batch_does_not_connect(self):
        self.assertEqual(ingestion.write_batch(must_not_connect, []), {"submitted": 0, "changed": 0})
        self.assertEqual(ingestion.write_batch(must_not_connect, ()), {"submitted": 0, "changed": 0})

    def test_invalid_rows_never_connect_and_do_not_echo(self):
        good = self.row()
        bad_rows = {
            "rows not list": {"a": good},
            "row not dict": [("0050", self.D1, {"close": 1.0})],
            "extra key": [dict(good, extra=1)],
            "missing key": [{"stock_id": "0050", "date": self.D1}],
            "stock_id int": [dict(good, stock_id=50)],
            "stock_id short": [dict(good, stock_id="12")],
            "stock_id long": [dict(good, stock_id="1" * 13)],
            "stock_id secret": [dict(good, stock_id=SECRET)],
            "stock_id fullwidth": [dict(good, stock_id="００５０")],
            "stock_id newline": [dict(good, stock_id="0050\n")],
            "datetime": [dict(good, date=datetime.datetime(2024, 1, 2))],
            "date string": [dict(good, date="2024-01-02")],
            "values empty": [dict(good, values={})],
            "values not dict": [dict(good, values=[("close", 1.0)])],
            "unknown field": [dict(good, values={SECRET: 1.0})],
            "bool value": [dict(good, values={"close": True})],
            "str value": [dict(good, values={"close": SECRET})],
            "complex value": [dict(good, values={"close": complex(1, 0)})],
            "inf": [dict(good, values={"close": math.inf})],
            "-inf": [dict(good, values={"open": -math.inf})],
            "int overflow": [dict(good, values={"volume": 10 ** 400})],
            "duplicate": [self.row(close=1.0), self.row(open=2.0)],
            "too many": [self.row(date=datetime.date(2000, 1, 1))] * (ingestion.MAX_BATCH_ROWS + 1),
        }
        for label, rows in bad_rows.items():
            with self.subTest(label):
                with self.assertRaises(ingestion.InputError) as ctx:
                    ingestion.write_batch(must_not_connect, rows)
                self.assertNotIn(SECRET, full_text(ctx.exception))

    def test_numeric_conversion_nan_none_and_leading_zero(self):
        conn, _, call = self.run_batch([self.row(open=7, high=2 ** 53 + 1, low=-0.0, close=math.nan, volume=None)])
        result = call()
        self.assertEqual(result, {"submitted": 1, "changed": 1})
        [(query, params)] = conn.statements()
        text = render(query)
        self.assertIn('INSERT INTO "public"."s_0050" AS t ("date", "open", "high", "low", "close", "volume")', text)
        date, open_, high, low, close, volume = params
        self.assertIs(type(date), datetime.date)
        self.assertEqual((type(open_), open_), (float, 7.0))
        self.assertEqual(high, float(2 ** 53 + 1))
        self.assertEqual(math.copysign(1.0, low), -1.0)
        self.assertTrue(math.isnan(close))
        self.assertIsNone(volume)

    def test_value_placeholders_have_explicit_float8_cast(self):
        # Regression for -0.0 being stored as +0.0 (found on a real PG14 server).
        # This only checks the SQL text; the stored bit pattern can only be
        # proven against a real database.
        rows = [self.row(date=self.D1, open=-0.0, close=None, pe=math.nan),
                self.row(date=self.D2, open=1.0, close=2.0, pe=3.0)]
        conn, _, call = self.run_batch(rows)
        call()
        [(query, params)] = conn.statements()
        text = render(query)
        one_row = "(%s, %s::pg_catalog.float8, %s::pg_catalog.float8, %s::pg_catalog.float8)"
        self.assertIn("VALUES %s, %s ON CONFLICT" % (one_row, one_row), text)
        # Must not be parenthesised: `( -0.0)::float8` would cast numeric -0.0 (= 0).
        self.assertNotIn(")::pg_catalog.float8", text)
        self.assertEqual(text.count("%s"), len(params))
        self.assertEqual(math.copysign(1.0, params[1]), -1.0)

    def test_upsert_never_touches_extension_columns(self):
        conn, _, call = self.run_batch([self.row(**{f: 1.0 for f in EXPECTED_FIELDS})])
        call()
        [(query, _)] = conn.statements()
        text = render(query)
        self.assertNotIn("eps", text)
        self.assertNotIn("bps", text)

    def test_extension_fields_are_not_writable(self):
        for field in ("eps", "bps"):
            with self.subTest(field):
                with self.assertRaises(ingestion.InputError):
                    ingestion.write_batch(must_not_connect, [self.row(**{field: 1.0})])

    def test_only_provided_columns_with_distinct_guard(self):
        conn, _, call = self.run_batch([self.row(close=None, pe=3.25)])
        call()
        [(query, params)] = conn.statements()
        text = render(query)
        self.assertIn('ON CONFLICT ("date") DO UPDATE SET "close" = EXCLUDED."close", "pe" = EXCLUDED."pe"', text)
        self.assertIn('IS DISTINCT FROM pg_catalog.float8send(EXCLUDED."close")', text)
        self.assertIn('IS DISTINCT FROM pg_catalog.float8send(EXCLUDED."pe")', text)
        for omitted in set(EXPECTED_FIELDS) - {"close", "pe"}:
            self.assertNotIn('"%s"' % omitted, text)
        for legacy in ('"public"."date"', '"public"."pe_date"', '"public"."stock_name"', "done"):
            self.assertNotIn(legacy, text)
        self.assertEqual(params, [self.D1, None, 3.25])

    def test_rows_sorted_by_stock_then_date_and_grouped(self):
        rows = [
            self.row("2330", self.D2, close=2.0),
            self.row("2330", self.D1, close=1.0),
            self.row("0050", self.D2, close=4.0),
            self.row("0050", self.D1, open=3.0),
        ]
        conn, _, call = self.run_batch(rows, rowcounts=[1, 0, 2])
        result = call()
        self.assertEqual(result, {"submitted": 4, "changed": 3})
        statements = conn.statements()
        self.assertEqual([render(q).split(" AS t")[0] for q, _ in statements], [
            'INSERT INTO "public"."s_0050"',
            'INSERT INTO "public"."s_0050"',
            'INSERT INTO "public"."s_2330"',
        ])
        self.assertEqual(statements[0][1], [self.D1, 3.0])
        self.assertEqual(statements[1][1], [self.D2, 4.0])
        self.assertEqual(statements[2][1], [self.D1, 1.0, self.D2, 2.0])
        self.assertEqual(conn.commits, 1)
        self.assertTrue(conn.closed and all(c.closed for c in conn.cursors))

    def test_large_run_is_split_into_bounded_statements(self):
        size = ingestion._ROWS_PER_STATEMENT
        start = datetime.date(2000, 1, 1)
        rows = [self.row(date=start + datetime.timedelta(days=i), close=float(i)) for i in range(2 * size + 1)]
        conn, _, call = self.run_batch(rows, rowcounts=[size, 0, 1])
        self.assertEqual(call(), {"submitted": 2 * size + 1, "changed": size + 1})
        self.assertEqual([len(p) // 2 for _, p in conn.statements()], [size, size, 1])

    def test_statement_failure_rolls_back_and_is_sanitized(self):
        def handler(query, params):
            if query == ingestion._SQL_SEARCH_PATH:
                return None, -1
            raise UndefinedTableError("relation s_0050 " + SECRET)

        conn = FakeConnection(handler)
        connect = mock.Mock(return_value=conn)
        with self.assertRaises(ingestion.DatabaseFailure) as ctx:
            ingestion.write_batch(connect, [self.row()])
        exc = ctx.exception
        self.assertEqual(exc.sqlstate, "42P01")
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        self.assertNotIn(SECRET, full_text(exc))
        self.assertEqual(connect.call_count, 1)
        self.assertEqual((conn.commits, conn.rollbacks, conn.closed), (0, 1, True))

    def test_commit_failure_rolls_back_closes_and_does_not_retry(self):
        conn, connect, call = self.run_batch([self.row()], commit_error=psycopg2.OperationalError(SECRET))
        with self.assertRaises(ingestion.DatabaseFailure) as ctx:
            call()
        self.assertIn("commit", str(ctx.exception))
        self.assertNotIn(SECRET, full_text(ctx.exception))
        self.assertIsNone(ctx.exception.__context__)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(len(conn.statements()), 1)
        self.assertEqual((conn.commits, conn.rollbacks, conn.closed), (1, 1, True))
        self.assertTrue(all(c.closed for c in conn.cursors))

    def test_unexpected_rowcount_rolls_back(self):
        conn, _, call = self.run_batch([self.row()], rowcounts=[-1])
        with self.assertRaises(ingestion.DatabaseFailure):
            call()
        self.assertEqual((conn.commits, conn.rollbacks, conn.closed), (0, 1, True))

    def test_connect_failure_is_sanitized(self):
        def raising():
            raise RuntimeError(SECRET)

        with self.assertRaises(ingestion.ConnectionFailure) as ctx:
            ingestion.write_batch(raising, [self.row()])
        self.assertNotIn(SECRET, full_text(ctx.exception))


if __name__ == "__main__":
    unittest.main()
