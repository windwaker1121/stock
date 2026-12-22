"""Offline PostgreSQL bootstrap and atomic partial upserts for stock tables.

Importing this module performs no I/O: it does not read the environment,
open connections or create cursors.  Every public function receives its
configuration explicitly.

Public API:
    connect_from_env(env, *, attempts=3, delay=0.1, connect_fn=None, sleep_fn=time.sleep)
    bootstrap(connect, stock_ids)
    write_batch(connect, rows)
    FIELD_NAMES
    InputError, ConnectionFailure, DatabaseFailure, SchemaMismatch

Exception messages never contain caller-supplied values, environment values
or raw database messages.
"""

import datetime
import math
import re
import time
from collections import Counter, namedtuple
from collections.abc import Mapping

import psycopg2
from psycopg2 import sql

__all__ = [
    "FIELD_NAMES",
    "IngestionError",
    "InputError",
    "ConnectionFailure",
    "DatabaseFailure",
    "SchemaMismatch",
    "connect_from_env",
    "bootstrap",
    "write_batch",
]

FIELD_NAMES = (
    "open",
    "high",
    "low",
    "close",
    "volume",
    "tick_number",
    "total_price",
    "last_buy",
    "last_sell",
    "rev",
    "pe",
    "pn",
    "dy",
)

MAX_STOCK_IDS = 10_000
MAX_BATCH_ROWS = 100_000

# `[0-9]` (not `\d`) so only ASCII digits match; always used with fullmatch.
_STOCK_ID_RE = re.compile(r"[0-9]{3,12}")
_PORT_RE = re.compile(r"[1-9][0-9]{0,4}")
_SQLSTATE_RE = re.compile(r"[0-9A-Z]{5}")

_ENV_KEYS = (
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
)
_CONNECT_TIMEOUT = 3
_APPLICATION_NAME = "stock-offline-ingestion"
_SESSION_OPTIONS = "-c statement_timeout=10000 -c lock_timeout=5000"

# Fixed advisory lock key for this tool ("STOCKING" as ASCII, fits in int8).
_ADVISORY_LOCK_KEY = 0x53544F434B494E47

# Rows per multi-row INSERT statement in write_batch.
_ROWS_PER_STATEMENT = 500

_ROW_KEYS = frozenset({"stock_id", "date", "values"})
_FIELD_SET = frozenset(FIELD_NAMES)


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class IngestionError(Exception):
    """Base class.  Messages never contain caller or database supplied values."""


class InputError(IngestionError, ValueError):
    """Invalid argument; raised before any connection is attempted."""


class ConnectionFailure(IngestionError):
    """A database connection could not be established."""


class DatabaseFailure(IngestionError):
    """A database operation or commit failed.

    Before raising, a rollback is attempted and the connection is closed.
    If the failure happened before COMMIT was sent, nothing was committed.
    If COMMIT itself failed (e.g. the connection dropped during commit),
    the server-side outcome is unknown: the transaction may or may not have
    been committed despite the rollback attempt.  Nothing is ever retried
    automatically; the caller decides whether to resubmit.
    """

    def __init__(self, message, sqlstate=None):
        super().__init__(message)
        self.sqlstate = sqlstate


class SchemaMismatch(IngestionError):
    """An existing table does not match the expected structure."""

    def __init__(self, table, category):
        super().__init__(f"schema mismatch in public.{table}: {category}")
        self.table = table
        self.category = category


# --------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------


def connect_from_env(env, *, attempts=3, delay=0.1, connect_fn=None, sleep_fn=time.sleep):
    """Open a connection from an explicit mapping of POSTGRES_* values.

    Only psycopg2.OperationalError raised while establishing the connection
    is retried, at most ``attempts`` calls with ``attempts - 1`` sleeps.
    The returned connection is owned by the caller.
    """
    params = _connection_params(env)
    if type(attempts) is not int or not 1 <= attempts <= 5:
        raise InputError("attempts must be an int between 1 and 5")
    # The range comparison comes first: it is exact for arbitrarily large ints
    # (math.isfinite(10**1000) would raise OverflowError) and is False for NaN.
    if (
        type(delay) not in (int, float)
        or not 0 <= delay <= 2
        or not math.isfinite(delay)
    ):
        raise InputError("delay must be a finite number between 0 and 2")
    if connect_fn is not None and not callable(connect_fn):
        raise InputError("connect_fn must be callable")
    if not callable(sleep_fn):
        raise InputError("sleep_fn must be callable")

    connect = psycopg2.connect if connect_fn is None else connect_fn
    for attempt in range(1, attempts + 1):
        unexpected = False
        try:
            return connect(**params)
        except psycopg2.OperationalError:
            pass
        except Exception:
            unexpected = True
        # Raised outside the except block so no original exception is chained.
        if unexpected:
            raise ConnectionFailure("database connection failed with an unexpected error") from None
        if attempt < attempts:
            sleep_fn(delay)
    raise ConnectionFailure(f"database connection failed after {attempts} attempt(s)") from None


def _connection_params(env):
    if not isinstance(env, Mapping):
        raise InputError("env must be a mapping")
    values = {}
    for key in _ENV_KEYS:
        if key not in env:
            raise InputError(f"{key} is missing")
        value = env[key]
        if not isinstance(value, str) or not value:
            raise InputError(f"{key} must be a nonempty string")
        if "\x00" in value:
            raise InputError(f"{key} must not contain NUL characters")
        values[key] = value
    port_text = values["POSTGRES_PORT"]
    if not _PORT_RE.fullmatch(port_text) or not 1 <= int(port_text) <= 65535:
        raise InputError("POSTGRES_PORT must be an integer string between 1 and 65535")
    # Every connection parameter that matters is passed explicitly, so libpq
    # does not fall back to PGHOST/PGPORT/PGDATABASE/PGUSER/PGPASSWORD/PGOPTIONS.
    return {
        "host": values["POSTGRES_HOST"],
        "port": int(port_text),
        "dbname": values["POSTGRES_DB"],
        "user": values["POSTGRES_USER"],
        "password": values["POSTGRES_PASSWORD"],
        "connect_timeout": _CONNECT_TIMEOUT,
        "application_name": _APPLICATION_NAME,
        "options": _SESSION_OPTIONS,
    }


# --------------------------------------------------------------------------
# Transaction handling shared by bootstrap and write_batch
# --------------------------------------------------------------------------

_SQL_SEARCH_PATH = "SET LOCAL search_path TO pg_catalog, pg_temp"


def _require_callable(connect):
    if not callable(connect):
        raise InputError("connect must be a callable returning a new connection")


def _open_connection(connect):
    failed = False
    try:
        conn = connect()
    except IngestionError:
        raise
    except Exception:
        failed = True
    if failed:
        raise ConnectionFailure("could not open database connection") from None
    return conn


def _rollback_quietly(conn):
    try:
        conn.rollback()
    except Exception:
        pass


def _close_quietly(resource):
    if resource is None:
        return
    try:
        resource.close()
    except Exception:
        pass


def _describe_failure(exc, committing):
    code = getattr(exc, "pgcode", None)
    if not (isinstance(code, str) and _SQLSTATE_RE.fullmatch(code)):
        code = None
    if committing:
        message = "commit failed; the transaction outcome may be unknown and was not retried"
    elif not isinstance(exc, psycopg2.Error):
        message = "unexpected error during database transaction"
    elif code == "42P01":
        message = "target table does not exist; run bootstrap first"
    elif code in ("55P03", "57014"):
        message = "lock or statement timeout"
    elif code == "40P01":
        message = "deadlock detected"
    else:
        message = "database operation failed"
    return message, code


def _run_transaction(connect, work):
    """Run ``work(cursor)`` in one transaction on a fresh connection.

    Commits once on success.  On any failure rolls back.  Cursor and
    connection are always closed.  Nothing is retried.
    """
    conn = _open_connection(connect)
    cursor = None
    committing = False
    failure = None
    try:
        conn.autocommit = False
        cursor = conn.cursor()
        cursor.execute(_SQL_SEARCH_PATH)
        result = work(cursor)
        committing = True
        conn.commit()
        return result
    except IngestionError:
        _rollback_quietly(conn)
        raise
    except Exception as exc:
        _rollback_quietly(conn)
        failure = _describe_failure(exc, committing)
    except BaseException:
        _rollback_quietly(conn)
        raise
    finally:
        _close_quietly(cursor)
        _close_quietly(conn)
    # Raised outside the except block: no __cause__ and no __context__.
    raise DatabaseFailure(*failure) from None


# --------------------------------------------------------------------------
# Bootstrap
# --------------------------------------------------------------------------

# Built-in type OIDs (fixed in PostgreSQL's catalog).
_BOOL_OID = 16
_BYTEA_OID = 17
_INT4_OID = 23
_FLOAT8_OID = 701
_VARCHAR_OID = 1043
_DATE_OID = 1082
_DEFAULT_COLLATION_OID = 100

_Column = namedtuple("_Column", "name type_oid notnull default")
# optional_tail: trailing columns an existing table may have as a prefix
# (none, the first, the first two, ...).  Never created, never written.
_TableSpec = namedtuple("_TableSpec", "columns primary_key required_unique optional_tail")

# Legacy trailing columns found on existing stock tables (eps, or eps then bps).
_STOCK_EXTENSION_COLUMNS = ("eps", "bps")

_DATE_TABLE_SPEC = _TableSpec(
    columns=(
        _Column("serial", _INT4_OID, True, "serial"),
        _Column("date", _DATE_OID, False, None),
        _Column("twse", _BYTEA_OID, False, None),
        _Column("tpex", _BYTEA_OID, False, None),
        _Column("done", _BOOL_OID, False, "false"),
    ),
    primary_key="serial",
    required_unique="date",
    optional_tail=(),
)
_STOCK_NAME_SPEC = _TableSpec(
    columns=(
        _Column("name", _VARCHAR_OID, True, None),
        _Column("stock_id", _VARCHAR_OID, False, None),
    ),
    primary_key="name",
    required_unique=None,
    optional_tail=(),
)
_STOCK_TABLE_SPEC = _TableSpec(
    columns=(_Column("date", _DATE_OID, True, None),)
    + tuple(_Column(field, _FLOAT8_OID, False, None) for field in FIELD_NAMES),
    primary_key="date",
    required_unique=None,
    optional_tail=tuple(_Column(c, _FLOAT8_OID, False, None) for c in _STOCK_EXTENSION_COLUMNS),
)
_BASE_SPECS = {
    "date": _DATE_TABLE_SPEC,
    "pe_date": _DATE_TABLE_SPEC,
    "stock_name": _STOCK_NAME_SPEC,
}
_BASE_TABLES = ("date", "pe_date", "stock_name")

# Renderings of a boolean `false` default accepted from PostgreSQL 14/17.
_FALSE_DEFAULTS = frozenset({"false", "'false'::boolean", "'f'::boolean", "false::boolean"})
_NEXTVAL_RE = re.compile(r"nextval\('(?:[^']|'')+'::regclass\)")

_SQL_ADVISORY_LOCK = "SELECT pg_catalog.pg_advisory_xact_lock(%s::pg_catalog.int8)"

_SQL_RELATION = """
SELECT c.oid,
       c.relkind,
       c.relpersistence,
       c.relispartition,
       c.reloftype <> 0::pg_catalog.oid,
       c.relrowsecurity OR c.relforcerowsecurity,
       EXISTS (SELECT 1 FROM pg_catalog.pg_inherits inh
               WHERE inh.inhrelid = c.oid OR inh.inhparent = c.oid),
       EXISTS (SELECT 1 FROM pg_catalog.pg_trigger tg
               WHERE tg.tgrelid = c.oid AND NOT tg.tgisinternal),
       EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite rw
               WHERE rw.ev_class = c.oid)
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname = %s
"""

_SQL_COLUMNS = """
SELECT a.attnum,
       a.attname,
       a.atttypid,
       a.atttypmod,
       a.attnotnull,
       a.attidentity <> '' OR a.attgenerated <> '',
       a.attcollation,
       d.oid,
       pg_catalog.pg_get_expr(d.adbin, d.adrelid)
FROM pg_catalog.pg_attribute a
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""

# Params: qualified table name, column name, table oid, attnum, attrdef oid, table oid.
_SQL_SERIAL = """
WITH seq AS (
    SELECT pg_catalog.pg_get_serial_sequence(%s, %s)::pg_catalog.regclass::pg_catalog.oid AS oid
)
SELECT
    seq.oid IS NOT NULL,
    EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class s
        JOIN pg_catalog.pg_sequence ps ON ps.seqrelid = s.oid
        WHERE s.oid = seq.oid
          AND s.relkind = 'S'
          AND ps.seqtypid = 'pg_catalog.int4'::pg_catalog.regtype::pg_catalog.oid
    ),
    EXISTS (
        SELECT 1
        FROM pg_catalog.pg_depend dep
        WHERE dep.classid = 'pg_catalog.pg_class'::pg_catalog.regclass
          AND dep.objid = seq.oid
          AND dep.objsubid = 0
          AND dep.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass
          AND dep.refobjid = %s
          AND dep.refobjsubid = %s
          AND dep.deptype = 'a'
    ),
    COALESCE((
        SELECT pg_catalog.array_agg(dep.refobjid ORDER BY dep.refobjid)
        FROM pg_catalog.pg_depend dep
        WHERE dep.classid = 'pg_catalog.pg_attrdef'::pg_catalog.regclass
          AND dep.objid = %s
          AND dep.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass
          AND dep.refobjid <> %s
    ) = ARRAY[seq.oid], false)
FROM seq
"""

_SQL_CONSTRAINTS = """
SELECT con.contype, con.conkey, con.condeferrable, con.condeferred
FROM pg_catalog.pg_constraint con
WHERE con.conrelid = %s
ORDER BY con.conname
"""

# indnullsnotdistinct only exists on PostgreSQL 15+; to_jsonb yields NULL before.
_SQL_INDEXES = """
SELECT i.indisunique,
       i.indisvalid,
       i.indisready,
       i.indimmediate,
       EXISTS (SELECT 1 FROM pg_catalog.pg_constraint con
               WHERE con.conrelid = i.indrelid
                 AND con.conindid = i.indexrelid
                 AND con.contype IN ('p', 'u')),
       COALESCE((pg_catalog.to_jsonb(i) ->> 'indnullsnotdistinct')::boolean, false)
FROM pg_catalog.pg_index i
WHERE i.indrelid = %s
"""

_CREATE_DATE_TABLE = (
    "CREATE TABLE {table} ("
    "serial SERIAL PRIMARY KEY, "
    "date DATE UNIQUE, "
    "twse BYTEA, "
    "tpex BYTEA, "
    "done BOOLEAN DEFAULT false)"
)
_CREATE_STOCK_NAME = (
    "CREATE TABLE {table} ("
    "name VARCHAR PRIMARY KEY UNIQUE, "
    "stock_id VARCHAR)"
)


def bootstrap(connect, stock_ids):
    """Ensure public.date, public.pe_date, public.stock_name and public.s_<id>.

    Missing tables are created; existing tables are verified and never
    altered.  Everything runs in one transaction under a fixed advisory lock.
    New stock tables get exactly date + FIELD_NAMES.  Existing stock tables
    may additionally end with ``eps`` or ``eps, bps`` (float8, nullable, no
    default); those columns and their data are left untouched.
    """
    ids = _validate_stock_ids(stock_ids)
    _require_callable(connect)
    names = list(_BASE_TABLES) + ["s_" + stock_id for stock_id in ids]

    def work(cursor):
        cursor.execute(_SQL_ADVISORY_LOCK, (_ADVISORY_LOCK_KEY,))
        created = []
        for name in names:
            relation = _fetch_relation(cursor, name)
            if relation is None:
                cursor.execute(_create_statement(name))
                created.append(name)
                relation = _fetch_relation(cursor, name)
                if relation is None:
                    raise SchemaMismatch(name, "relation missing after create")
            _check_table(cursor, name, relation)
        return {"tables_created": created, "tables_checked": list(names)}

    return _run_transaction(connect, work)


def _validate_stock_ids(stock_ids):
    if not isinstance(stock_ids, (list, tuple)):
        raise InputError("stock_ids must be a list or tuple")
    if len(stock_ids) > MAX_STOCK_IDS:
        raise InputError(f"stock_ids must contain at most {MAX_STOCK_IDS} items")
    seen = set()
    for index, stock_id in enumerate(stock_ids):
        _check_stock_id(stock_id, f"stock_ids[{index}]")
        if stock_id in seen:
            raise InputError(f"stock_ids[{index}] is a duplicate")
        seen.add(stock_id)
    return sorted(seen)


def _check_stock_id(stock_id, where):
    if type(stock_id) is not str or not _STOCK_ID_RE.fullmatch(stock_id):
        raise InputError(f"{where} must be a string of 3 to 12 ASCII digits")


def _table_spec(name):
    return _BASE_SPECS.get(name, _STOCK_TABLE_SPEC)


def _create_statement(name):
    table = sql.Identifier("public", name)
    if name in ("date", "pe_date"):
        return sql.SQL(_CREATE_DATE_TABLE).format(table=table)
    if name == "stock_name":
        return sql.SQL(_CREATE_STOCK_NAME).format(table=table)
    columns = sql.SQL(", ").join(
        sql.SQL("{} DOUBLE PRECISION").format(sql.Identifier(field)) for field in FIELD_NAMES
    )
    return sql.SQL("CREATE TABLE {table} ({date} DATE PRIMARY KEY UNIQUE, {columns})").format(
        table=table, date=sql.Identifier("date"), columns=columns
    )


def _fetch_relation(cursor, name):
    cursor.execute(_SQL_RELATION, (name,))
    return cursor.fetchone()


def _check_table(cursor, name, relation):
    (oid, relkind, persistence, is_partition, is_typed, has_rls,
     has_inheritance, has_triggers, has_rules) = relation
    if relkind != "r" or is_typed:
        raise SchemaMismatch(name, "relation kind")
    if persistence != "p":
        raise SchemaMismatch(name, "persistence")
    if is_partition or has_inheritance:
        raise SchemaMismatch(name, "inheritance or partitioning")
    if has_rls:
        raise SchemaMismatch(name, "row level security")
    if has_triggers:
        raise SchemaMismatch(name, "triggers")
    if has_rules:
        raise SchemaMismatch(name, "rules")
    spec = _table_spec(name)
    attnames = _check_columns(cursor, name, oid, spec)
    _check_constraints(cursor, name, oid, spec, attnames)
    _check_indexes(cursor, name, oid)


def _check_columns(cursor, name, oid, spec):
    cursor.execute(_SQL_COLUMNS, (oid,))
    rows = cursor.fetchall()
    # Accept the required columns followed by a prefix of the optional tail
    # (for stock tables: nothing, eps, or eps then bps).  Nothing else.
    extra = len(rows) - len(spec.columns)
    if not 0 <= extra <= len(spec.optional_tail):
        raise SchemaMismatch(name, "columns")
    expected_columns = spec.columns + spec.optional_tail[:extra]
    attnames = {}
    for row, expected in zip(rows, expected_columns):
        (attnum, attname, type_oid, typmod, notnull, identity_or_generated,
         collation, attrdef_oid, default_expr) = row
        expected_collation = _DEFAULT_COLLATION_OID if expected.type_oid == _VARCHAR_OID else 0
        if (
            attname != expected.name
            or type_oid != expected.type_oid
            or typmod != -1
            or bool(notnull) != expected.notnull
            or collation != expected_collation
        ):
            raise SchemaMismatch(name, "columns")
        if identity_or_generated:
            raise SchemaMismatch(name, "column defaults")
        if expected.default is None:
            default_ok = default_expr is None
        elif expected.default == "false":
            default_ok = default_expr in _FALSE_DEFAULTS
        else:
            default_ok = isinstance(default_expr, str) and bool(_NEXTVAL_RE.fullmatch(default_expr))
        if not default_ok:
            raise SchemaMismatch(name, "column defaults")
        if expected.default == "serial":
            _check_serial(cursor, name, oid, attnum, attname, attrdef_oid)
        attnames[attnum] = attname
    return attnames


def _check_serial(cursor, name, oid, attnum, attname, attrdef_oid):
    cursor.execute(_SQL_SERIAL, ("public." + name, attname, oid, attnum, attrdef_oid, oid))
    row = cursor.fetchone()
    if row is None or not all(value is True for value in row):
        raise SchemaMismatch(name, "serial sequence")


def _check_constraints(cursor, name, oid, spec, attnames):
    cursor.execute(_SQL_CONSTRAINTS, (oid,))
    primary = []
    unique = Counter()
    for contype, conkey, deferrable, deferred in cursor.fetchall():
        if contype == "n":
            # PostgreSQL 18+ catalogs NOT NULL constraints; attnotnull is checked already.
            continue
        if contype not in ("p", "u") or deferrable or deferred:
            raise SchemaMismatch(name, "constraints")
        columns = tuple(attnames.get(attnum) for attnum in (conkey or ()))
        if contype == "p":
            primary.append(columns)
        else:
            unique[columns] += 1
    primary_key = (spec.primary_key,)
    if primary != [primary_key]:
        raise SchemaMismatch(name, "constraints")
    # A redundant UNIQUE on the primary key column is tolerated, not required.
    allowed = {primary_key: 1}
    if spec.required_unique is not None:
        required = (spec.required_unique,)
        if unique.get(required, 0) != 1:
            raise SchemaMismatch(name, "constraints")
        allowed[required] = 1
    for columns, count in unique.items():
        if count > allowed.get(columns, 0):
            raise SchemaMismatch(name, "constraints")


def _check_indexes(cursor, name, oid):
    cursor.execute(_SQL_INDEXES, (oid,))
    for (is_unique, valid, ready, immediate, constraint_backed,
         nulls_not_distinct) in cursor.fetchall():
        if constraint_backed:
            if not (valid and ready and immediate) or nulls_not_distinct:
                raise SchemaMismatch(name, "indexes")
        elif is_unique:
            raise SchemaMismatch(name, "indexes")


# --------------------------------------------------------------------------
# write_batch
# --------------------------------------------------------------------------


def write_batch(connect, rows):
    """Atomically upsert a validated batch into existing public.s_<id> tables.

    Only fields present in ``values`` are written; None clears a field;
    omitted fields are preserved.  Repeated identical rows are no-ops.
    """
    _require_callable(connect)
    prepared = _validate_rows(rows)
    if not prepared:
        return {"submitted": 0, "changed": 0}
    statements = list(_plan_statements(prepared))

    def work(cursor):
        changed = 0
        for query, params, row_count in statements:
            cursor.execute(query, params)
            affected = cursor.rowcount
            if type(affected) is not int or not 0 <= affected <= row_count:
                raise DatabaseFailure("unexpected row count from database")
            changed += affected
        return {"submitted": len(prepared), "changed": changed}

    return _run_transaction(connect, work)


def _validate_rows(rows):
    if not isinstance(rows, (list, tuple)):
        raise InputError("rows must be a list or tuple")
    if len(rows) > MAX_BATCH_ROWS:
        raise InputError(f"rows must contain at most {MAX_BATCH_ROWS} items")
    prepared = []
    first_seen = {}
    for index, row in enumerate(rows):
        where = f"rows[{index}]"
        if type(row) is not dict or set(row) != _ROW_KEYS:
            raise InputError(f"{where} must be a dict with exactly stock_id, date and values")
        stock_id = row["stock_id"]
        _check_stock_id(stock_id, f"{where}.stock_id")
        day = row["date"]
        if type(day) is not datetime.date:
            raise InputError(f"{where}.date must be a datetime.date (not datetime)")
        values = row["values"]
        if type(values) is not dict or not values:
            raise InputError(f"{where}.values must be a nonempty dict")
        columns = tuple(field for field in FIELD_NAMES if field in values)
        if len(columns) != len(values):
            raise InputError(f"{where}.values contains an unknown field")
        converted = tuple(_convert_value(values[field], f"{where}.values[{field!r}]") for field in columns)
        key = (stock_id, day)
        if key in first_seen:
            raise InputError(f"{where} duplicates stock_id/date of rows[{first_seen[key]}]")
        first_seen[key] = index
        prepared.append((stock_id, day, columns, converted))
    prepared.sort(key=lambda item: (item[0], item[1]))
    return prepared


def _convert_value(value, where):
    if value is None:
        return None
    if type(value) is not int and type(value) is not float:
        raise InputError(f"{where} must be int, float or None")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if math.isinf(number):
        raise InputError(f"{where} must be finite or NaN")
    return number


def _plan_statements(prepared):
    """Group consecutive rows (already sorted) sharing stock and column set."""
    run = []
    run_key = None
    for stock_id, day, columns, values in prepared:
        key = (stock_id, columns)
        if run and (key != run_key or len(run) >= _ROWS_PER_STATEMENT):
            yield _upsert_statement(run_key[0], run_key[1], run)
            run = []
        run_key = key
        run.append((day,) + values)
    if run:
        yield _upsert_statement(run_key[0], run_key[1], run)


def _upsert_statement(stock_id, columns, run):
    date_column = sql.Identifier("date")
    identifiers = [sql.Identifier(column) for column in columns]
    # Every value column (including None/NaN) gets an explicit float8 cast so
    # the VALUES list is typed float8 before multi-row type inference and the
    # INSERT target coercion.  psycopg2 renders -0.0 as ` -0.0`; without the
    # cast it is a numeric literal and the sign of zero is lost.  With
    # `%s::pg_catalog.float8` it parses as -(0.0::float8), which is float8
    # -0.0.  The placeholder must therefore NOT be parenthesised.  The date
    # placeholder is left uncast.
    float8_placeholder = sql.SQL("{}::pg_catalog.float8").format(sql.Placeholder())
    row_placeholders = sql.SQL("({})").format(
        sql.SQL(", ").join([sql.Placeholder()] + [float8_placeholder] * len(columns))
    )
    assignments = sql.SQL(", ").join(
        sql.SQL("{0} = EXCLUDED.{0}").format(identifier) for identifier in identifiers
    )
    # No-op guard: compare the float8 bit patterns (float8send) rather than
    # float8 equality.  Deliberate semantic choice: -0.0 vs 0.0 counts as a
    # change, every NaN bit pattern equal to the stored one is a no-op, NULL
    # vs NULL is a no-op.  Columns not provided (and eps/bps) are untouched.
    changed = sql.SQL(" OR ").join(
        sql.SQL(
            "pg_catalog.float8send(t.{0}) IS DISTINCT FROM pg_catalog.float8send(EXCLUDED.{0})"
        ).format(identifier)
        for identifier in identifiers
    )
    query = sql.SQL(
        "INSERT INTO {table} AS t ({date}, {columns}) VALUES {rows} "
        "ON CONFLICT ({date}) DO UPDATE SET {assignments} WHERE {changed}"
    ).format(
        table=sql.Identifier("public", "s_" + stock_id),
        date=date_column,
        columns=sql.SQL(", ").join(identifiers),
        rows=sql.SQL(", ").join([row_placeholders] * len(run)),
        assignments=assignments,
        changed=changed,
    )
    params = [param for row in run for param in row]
    return query, params, len(run)
