"""Receipts and controlled revisions for parsed single-date quote batches.

Importing this module performs no I/O: it does not read the environment or
files, open connections or create cursors.  Every public function receives
its configuration explicitly.  Nothing is ever retried automatically.

Public API:
    initialize_receipts(connect)
    prepare_event(event, rows)
    submit_event(connect, event, rows)
    InputError, EventConflict, SchemaMismatch, DatabaseFailure

``InputError`` and ``DatabaseFailure`` are the very classes from the pinned
``ingestion`` module.  ``EventConflict`` and this module's ``SchemaMismatch``
derive from ``ingestion.IngestionError``.  ``SchemaMismatch`` here refers to
the dedicated ``stock_ingest`` tables only; it is deliberately *not* the
``ingestion.SchemaMismatch`` class (whose message names ``public`` tables).

This module relies on private helpers of the hash-pinned ``ingestion``
module (``_require_callable``, ``_validate_rows``, ``_plan_statements`` and
``_run_transaction``); see README.md for the full list of couplings.

Exception messages never contain caller-supplied values, environment values
or raw database messages.
"""

import datetime
import hashlib
import json
import math
import re
import uuid
from collections import Counter, namedtuple

import ingestion
from ingestion import DatabaseFailure, IngestionError, InputError

__all__ = [
    "InputError",
    "EventConflict",
    "SchemaMismatch",
    "DatabaseFailure",
    "initialize_receipts",
    "prepare_event",
    "submit_event",
]

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

PARSER_PROFILE = "quote-csv-profile/1"
PAYLOAD_SCHEMA = "quote-event-payload/1"
# The nine price fields (first nine of ingestion.FIELD_NAMES): open, high,
# low, close, volume, tick_number, total_price, last_buy, last_sell.
PRICE_FIELDS = ingestion.FIELD_NAMES[:9]
MAX_EVENT_ROWS = 10_000
MAX_REVISION = 2_147_483_647

_PRICE_FIELD_SET = frozenset(PRICE_FIELDS)
_NAN_ALLOWED_FIELDS = frozenset({"open", "high", "low", "close", "last_buy", "last_sell"})
_INTEGER_FIELDS = frozenset({"volume", "tick_number"})
_MAX_EXACT_INT = 2 ** 53

_EVENT_KEYS = frozenset({
    "event_id",
    "source_date",
    "revision",
    "parent_event_id",
    "observed_at",
    "parser_profile",
    "universe_sha256",
    "twse_sha256",
    "tpex_sha256",
})
_HASH_KEYS = ("universe_sha256", "twse_sha256", "tpex_sha256")

# `[0-9a-f]` (ASCII only); always used with fullmatch.
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ZERO_OFFSET = datetime.timedelta(0)

_SCHEMA = "stock_ingest"
_RECEIPTS = "quote_receipts_v1"
_HEADS = "quote_heads_v1"
_TABLE_ORDER = (_RECEIPTS, _HEADS)

# Fixed advisory lock key ("STOCKEVT" as ASCII, fits in int8).  Only writers
# going through this module take it.  ingestion.bootstrap takes a different
# advisory lock ("STOCKING") and ingestion.write_batch takes no advisory lock
# at all; neither honours STOCKEVT, so both can bypass this protocol.
_ADVISORY_LOCK_KEY = 0x53544F434B455654


# --------------------------------------------------------------------------
# Exceptions
# --------------------------------------------------------------------------


class EventConflict(IngestionError):
    """The event cannot be applied: id reused or parent/revision stale.

    ``kind`` is one of ``'event_id_reused'`` or ``'stale_or_missing_parent'``.
    Nothing has been written when this is raised.
    """

    _MESSAGES = {
        "event_id_reused": "event_id already has a receipt with different content",
        "stale_or_missing_parent": "revision/parent does not extend the current head for this date",
    }

    def __init__(self, kind):
        super().__init__(self._MESSAGES[kind])
        self.kind = kind


class SchemaMismatch(IngestionError):
    """A stock_ingest receipt table is missing, malformed or inconsistent."""

    def __init__(self, table, category):
        target = _SCHEMA if table is None else f"{_SCHEMA}.{table}"
        super().__init__(f"schema mismatch in {target}: {category}")
        self.schema = _SCHEMA
        self.table = table
        self.category = category


# --------------------------------------------------------------------------
# Input validation and canonical payload
# --------------------------------------------------------------------------

_Prepared = namedtuple(
    "_Prepared",
    "metadata payload_sha256 rows source_date event_id revision parent_event_id submitted",
)


def _check_uuid(value, where):
    if type(value) is not str:
        raise InputError(f"{where} must be a canonical lowercase UUID string")
    parsed = None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        parsed = None
    # Raised outside the except block so no original exception is chained.
    if parsed is None or str(parsed) != value:
        raise InputError(f"{where} must be a canonical lowercase UUID string")


def _format_observed_at(value):
    if type(value) is not datetime.datetime:
        raise InputError("event.observed_at must be a datetime.datetime (not a subclass)")
    tz = value.tzinfo
    if tz is None:
        raise InputError("event.observed_at must be timezone-aware")
    if type(tz) is not datetime.timezone:
        raise InputError("event.observed_at tzinfo must be a datetime.timezone")
    if tz.utcoffset(None) != _ZERO_OFFSET:
        raise InputError("event.observed_at must have a zero UTC offset")
    return (
        f"{value.year:04d}-{value.month:02d}-{value.day:02d}"
        f"T{value.hour:02d}:{value.minute:02d}:{value.second:02d}"
        f".{value.microsecond:06d}Z"
    )


def _normalize_event(event):
    if type(event) is not dict or set(event) != _EVENT_KEYS:
        raise InputError("event must be a dict with exactly the nine event fields")

    event_id = event["event_id"]
    _check_uuid(event_id, "event.event_id")

    parent = event["parent_event_id"]
    if parent is not None:
        _check_uuid(parent, "event.parent_event_id")

    source_date = event["source_date"]
    if type(source_date) is not datetime.date:
        raise InputError("event.source_date must be a datetime.date (not datetime)")

    revision = event["revision"]
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
        raise InputError(f"event.revision must be an int between 1 and {MAX_REVISION}")
    if revision == 1:
        if parent is not None:
            raise InputError("event.parent_event_id must be None when revision is 1")
    else:
        if parent is None:
            raise InputError("event.parent_event_id is required when revision is above 1")
        if parent == event_id:
            raise InputError("event.parent_event_id must differ from event.event_id")

    observed_at = _format_observed_at(event["observed_at"])

    profile = event["parser_profile"]
    if type(profile) is not str or profile != PARSER_PROFILE:
        raise InputError("event.parser_profile is not the supported profile")

    for key in _HASH_KEYS:
        value = event[key]
        if type(value) is not str or not _SHA256_RE.fullmatch(value):
            raise InputError(f"event.{key} must be 64 lowercase hex characters")

    metadata = {
        "event_id": event_id,
        "source_date": source_date.isoformat(),
        "revision": revision,
        "parent_event_id": parent,
        "observed_at": observed_at,
        "parser_profile": profile,
        "universe_sha256": event["universe_sha256"],
        "twse_sha256": event["twse_sha256"],
        "tpex_sha256": event["tpex_sha256"],
    }
    return metadata, source_date


def _check_price_value(raw, field, where):
    if raw is None:
        raise InputError(f"{where} must not be None")
    if type(raw) is int:
        # Exact bound check on the original int (ingestion._validate_rows has
        # already produced its converted copy), not on the possibly rounded
        # float, so that e.g. 2**53 + 1 cannot pass as 2**53.
        if field in _INTEGER_FIELDS and not 0 <= raw <= _MAX_EXACT_INT:
            raise InputError(f"{where} must be a non-negative integer not above 2**53")
        number = float(raw)  # overflow was already rejected by _validate_rows
    elif type(raw) is float:
        number = raw
    else:
        raise InputError(f"{where} must be int or float")
    if math.isnan(number):
        if field not in _NAN_ALLOWED_FIELDS:
            raise InputError(f"{where} must not be NaN")
        return
    # -0.0 < 0 is False, so a negative zero is accepted and preserved.
    if not math.isfinite(number) or number < 0:
        raise InputError(f"{where} must be a finite non-negative number")
    if field in _INTEGER_FIELDS and (not number.is_integer() or number > _MAX_EXACT_INT):
        raise InputError(f"{where} must be a non-negative integer not above 2**53")


def _normalize_rows(rows, source_date):
    if type(rows) is not list and type(rows) is not tuple:
        raise InputError("rows must be a list or tuple")
    if not rows:
        raise InputError("rows must not be empty")
    if len(rows) > MAX_EVENT_ROWS:
        raise InputError(f"rows must contain at most {MAX_EVENT_ROWS} items")
    # Structure, stock ids, date types, int/float types, infinities,
    # duplicates, float conversion and the fixed (stock_id, date) order.
    prepared = ingestion._validate_rows(rows)
    for index, row in enumerate(rows):
        where = f"rows[{index}]"
        if row["date"] != source_date:
            raise InputError(f"{where}.date must equal event.source_date")
        values = row["values"]
        if set(values) != _PRICE_FIELD_SET:
            raise InputError(f"{where}.values must contain exactly the nine price fields")
        for field in PRICE_FIELDS:
            _check_price_value(values[field], field, f"{where}.values[{field!r}]")
    for _stock_id, _day, columns, _values in prepared:
        if columns != PRICE_FIELDS:
            raise InputError("rows must contain exactly the nine price fields")
    return prepared


def _value_token(number):
    return "nan" if math.isnan(number) else float.hex(number)


def _canonical_json(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _payload_sha256(metadata, prepared):
    canonical = {
        "schema": PAYLOAD_SCHEMA,
        "metadata": metadata,
        "fields": list(PRICE_FIELDS),
        "rows": [
            [stock_id, day.isoformat(), [_value_token(number) for number in values]]
            for stock_id, day, _columns, values in prepared
        ],
    }
    return hashlib.sha256(_canonical_json(canonical).encode("utf-8")).hexdigest()


def _prepare(event, rows):
    metadata, source_date = _normalize_event(event)
    prepared = _normalize_rows(rows, source_date)
    return _Prepared(
        metadata=metadata,
        payload_sha256=_payload_sha256(metadata, prepared),
        rows=prepared,
        source_date=source_date,
        event_id=metadata["event_id"],
        revision=metadata["revision"],
        parent_event_id=metadata["parent_event_id"],
        submitted=len(prepared),
    )


def prepare_event(event, rows):
    """Validate and canonicalize an event without touching any database.

    Returns ``{'metadata': dict, 'payload_sha256': str, 'submitted': int}``.
    The inputs are not modified.
    """
    prepared = _prepare(event, rows)
    return {
        "metadata": dict(prepared.metadata),
        "payload_sha256": prepared.payload_sha256,
        "submitted": prepared.submitted,
    }


# --------------------------------------------------------------------------
# SQL (fixed text; identifiers are constants, never caller supplied)
# --------------------------------------------------------------------------

_SQL_SET_ISOLATION = "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
_SQL_ADVISORY_LOCK = "SELECT pg_catalog.pg_advisory_xact_lock(%s::pg_catalog.int8)"

_SQL_SCHEMA = "SELECT n.oid FROM pg_catalog.pg_namespace n WHERE n.nspname = 'stock_ingest'"
_SQL_CREATE_SCHEMA = "CREATE SCHEMA stock_ingest"

_SQL_CREATE_RECEIPTS = """
CREATE TABLE stock_ingest.quote_receipts_v1 (
    event_id pg_catalog.uuid NOT NULL PRIMARY KEY,
    source_date pg_catalog.date NOT NULL,
    revision pg_catalog.int4 NOT NULL,
    parent_event_id pg_catalog.uuid NULL,
    payload_sha256 pg_catalog.text COLLATE pg_catalog."C" NOT NULL,
    metadata pg_catalog.jsonb NOT NULL,
    submitted pg_catalog.int4 NOT NULL,
    changed pg_catalog.int4 NOT NULL,
    UNIQUE (source_date, revision)
)
"""

_SQL_CREATE_HEADS = """
CREATE TABLE stock_ingest.quote_heads_v1 (
    source_date pg_catalog.date NOT NULL PRIMARY KEY,
    event_id pg_catalog.uuid NOT NULL UNIQUE,
    revision pg_catalog.int4 NOT NULL
)
"""

_CREATE_STATEMENTS = {
    _RECEIPTS: _SQL_CREATE_RECEIPTS,
    _HEADS: _SQL_CREATE_HEADS,
}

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
               WHERE tg.tgrelid = c.oid),
       EXISTS (SELECT 1 FROM pg_catalog.pg_rewrite rw
               WHERE rw.ev_class = c.oid)
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'stock_ingest' AND c.relname = %s
"""

_SQL_COLUMNS = """
SELECT a.attnum,
       a.attname,
       a.atttypid,
       a.atttypmod,
       a.attnotnull,
       a.attidentity <> '' OR a.attgenerated <> '',
       a.attcollation,
       a.atthasdef OR EXISTS (SELECT 1 FROM pg_catalog.pg_attrdef d
                              WHERE d.adrelid = a.attrelid AND d.adnum = a.attnum)
FROM pg_catalog.pg_attribute a
WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum
"""

_SQL_CONSTRAINTS = """
SELECT con.contype, con.conkey, con.condeferrable, con.condeferred, con.conindid
FROM pg_catalog.pg_constraint con
WHERE con.conrelid = %s
ORDER BY con.conname
"""

# indnullsnotdistinct only exists on PostgreSQL 15+; to_jsonb yields NULL before.
_SQL_INDEXES = """
SELECT i.indexrelid,
       i.indisunique,
       i.indisvalid,
       i.indisready,
       i.indimmediate,
       i.indexprs IS NOT NULL,
       i.indpred IS NOT NULL,
       COALESCE((pg_catalog.to_jsonb(i) ->> 'indnullsnotdistinct')::boolean, false),
       i.indnatts,
       i.indnkeyatts,
       i.indkey::pg_catalog.int2[]
FROM pg_catalog.pg_index i
WHERE i.indrelid = %s
ORDER BY i.indexrelid
"""

_SQL_SELECT_RECEIPT = """
SELECT r.event_id::pg_catalog.text,
       r.source_date,
       r.revision,
       r.parent_event_id::pg_catalog.text,
       r.payload_sha256,
       r.metadata::pg_catalog.text,
       r.submitted,
       r.changed
FROM stock_ingest.quote_receipts_v1 r
WHERE r.event_id = %s::pg_catalog.uuid
"""

_SQL_SELECT_HEAD = """
SELECT h.event_id::pg_catalog.text,
       h.revision,
       r.event_id IS NOT NULL,
       r.source_date,
       r.revision
FROM stock_ingest.quote_heads_v1 h
LEFT JOIN stock_ingest.quote_receipts_v1 r ON r.event_id = h.event_id
WHERE h.source_date = %s::pg_catalog.date
"""

_SQL_MAX_REVISION = """
SELECT pg_catalog.max(r.revision)
FROM stock_ingest.quote_receipts_v1 r
WHERE r.source_date = %s::pg_catalog.date
"""

_SQL_INSERT_RECEIPT = """
INSERT INTO stock_ingest.quote_receipts_v1
    (event_id, source_date, revision, parent_event_id,
     payload_sha256, metadata, submitted, changed)
VALUES (%s::pg_catalog.uuid, %s::pg_catalog.date, %s::pg_catalog.int4, %s::pg_catalog.uuid,
        %s, %s::pg_catalog.jsonb, %s::pg_catalog.int4, %s::pg_catalog.int4)
"""

# Params: source_date, new event_id, new revision, expected old event_id,
# expected old revision.  For a first revision the expected values are NULL,
# so an (unexpected) existing head is never overwritten: rowcount is 0.
_SQL_UPSERT_HEAD = """
INSERT INTO stock_ingest.quote_heads_v1 AS h (source_date, event_id, revision)
VALUES (%s::pg_catalog.date, %s::pg_catalog.uuid, %s::pg_catalog.int4)
ON CONFLICT (source_date) DO UPDATE
SET event_id = EXCLUDED.event_id, revision = EXCLUDED.revision
WHERE h.event_id = %s::pg_catalog.uuid AND h.revision = %s::pg_catalog.int4
"""


# --------------------------------------------------------------------------
# Catalog verification of the two dedicated tables
# --------------------------------------------------------------------------

_UUID_OID = 2950
_DATE_OID = 1082
_INT4_OID = 23
_TEXT_OID = 25
_JSONB_OID = 3802
_C_COLLATION_OID = 950

_Column = namedtuple("_Column", "name type_oid notnull collation")
_TableSpec = namedtuple("_TableSpec", "columns constraints")

_TABLE_SPECS = {
    _RECEIPTS: _TableSpec(
        columns=(
            _Column("event_id", _UUID_OID, True, 0),
            _Column("source_date", _DATE_OID, True, 0),
            _Column("revision", _INT4_OID, True, 0),
            _Column("parent_event_id", _UUID_OID, False, 0),
            _Column("payload_sha256", _TEXT_OID, True, _C_COLLATION_OID),
            _Column("metadata", _JSONB_OID, True, 0),
            _Column("submitted", _INT4_OID, True, 0),
            _Column("changed", _INT4_OID, True, 0),
        ),
        constraints=Counter({
            ("p", frozenset({"event_id"})): 1,
            ("u", frozenset({"source_date", "revision"})): 1,
        }),
    ),
    _HEADS: _TableSpec(
        columns=(
            _Column("source_date", _DATE_OID, True, 0),
            _Column("event_id", _UUID_OID, True, 0),
            _Column("revision", _INT4_OID, True, 0),
        ),
        constraints=Counter({
            ("p", frozenset({"source_date"})): 1,
            ("u", frozenset({"event_id"})): 1,
        }),
    ),
}


def _fetch_relation(cursor, name):
    cursor.execute(_SQL_RELATION, (name,))
    return cursor.fetchone()


def _check_table(cursor, name, relation):
    if relation is None or len(relation) != 9:
        raise SchemaMismatch(name, "relation")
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
    spec = _TABLE_SPECS[name]
    attnames = _check_columns(cursor, name, oid, spec)
    index_targets = _check_constraints(cursor, name, oid, spec, attnames)
    _check_indexes(cursor, name, oid, attnames, index_targets)


def _check_columns(cursor, name, oid, spec):
    cursor.execute(_SQL_COLUMNS, (oid,))
    rows = cursor.fetchall()
    if len(rows) != len(spec.columns):
        raise SchemaMismatch(name, "columns")
    attnames = {}
    for row, expected in zip(rows, spec.columns):
        if len(row) != 8:
            raise SchemaMismatch(name, "columns")
        (attnum, attname, type_oid, typmod, notnull, identity_or_generated,
         collation, has_default) = row
        if (
            attname != expected.name
            or type_oid != expected.type_oid
            or typmod != -1
            or notnull is not expected.notnull
            or collation != expected.collation
            or attnum in attnames
        ):
            raise SchemaMismatch(name, "columns")
        if identity_or_generated is not False or has_default is not False:
            raise SchemaMismatch(name, "column defaults")
        attnames[attnum] = attname
    return attnames


def _check_constraints(cursor, name, oid, spec, attnames):
    cursor.execute(_SQL_CONSTRAINTS, (oid,))
    found = Counter()
    index_targets = {}
    for row in cursor.fetchall():
        if len(row) != 5:
            raise SchemaMismatch(name, "constraints")
        contype, conkey, deferrable, deferred, conindid = row
        if contype == "n":
            # PostgreSQL 18+ catalogs NOT NULL constraints; attnotnull is checked already.
            continue
        if contype not in ("p", "u") or deferrable is not False or deferred is not False:
            raise SchemaMismatch(name, "constraints")
        names = [attnames.get(attnum) for attnum in (conkey or ())]
        if not names or None in names or len(set(names)) != len(names):
            raise SchemaMismatch(name, "constraints")
        columns = frozenset(names)
        found[(contype, columns)] += 1
        if conindid in index_targets:
            raise SchemaMismatch(name, "constraints")
        index_targets[conindid] = columns
    if found != spec.constraints:
        raise SchemaMismatch(name, "constraints")
    return index_targets


def _check_indexes(cursor, name, oid, attnames, index_targets):
    cursor.execute(_SQL_INDEXES, (oid,))
    rows = cursor.fetchall()
    # Only the constraint-backed indexes of the expected PK/UNIQUE constraints.
    if len(rows) != len(index_targets):
        raise SchemaMismatch(name, "indexes")
    seen = set()
    for row in rows:
        if len(row) != 11:
            raise SchemaMismatch(name, "indexes")
        (index_oid, is_unique, valid, ready, immediate, has_expressions,
         has_predicate, nulls_not_distinct, natts, nkeyatts, indkey) = row
        target = index_targets.get(index_oid)
        if target is None or index_oid in seen:
            raise SchemaMismatch(name, "indexes")
        seen.add(index_oid)
        if not all(flag is True for flag in (is_unique, valid, ready, immediate)):
            raise SchemaMismatch(name, "indexes")
        if not all(flag is False for flag in (has_expressions, has_predicate, nulls_not_distinct)):
            raise SchemaMismatch(name, "indexes")
        keys = list(indkey or ())
        if natts != nkeyatts or natts != len(keys) or 0 in keys:
            raise SchemaMismatch(name, "indexes")
        names = [attnames.get(attnum) for attnum in keys]
        if None in names or len(set(names)) != len(names) or frozenset(names) != target:
            raise SchemaMismatch(name, "indexes")


def _ensure_schema(cursor, allow_create):
    """Verify (and, if allowed, create) the schema and both tables.

    Existing tables are verified before any missing table is created.
    Returns (schema_created, sorted qualified names of created tables).
    """
    cursor.execute(_SQL_SCHEMA)
    schema_created = False
    if cursor.fetchone() is None:
        if not allow_create:
            raise SchemaMismatch(None, "not initialized; run initialize_receipts")
        cursor.execute(_SQL_CREATE_SCHEMA)
        schema_created = True
        cursor.execute(_SQL_SCHEMA)
        if cursor.fetchone() is None:
            raise SchemaMismatch(None, "schema missing after create")

    missing = []
    for name in _TABLE_ORDER:
        relation = _fetch_relation(cursor, name)
        if relation is None:
            missing.append(name)
        else:
            _check_table(cursor, name, relation)
    if missing and not allow_create:
        raise SchemaMismatch(missing[0], "table missing; run initialize_receipts")

    created = []
    for name in missing:
        cursor.execute(_CREATE_STATEMENTS[name])
        relation = _fetch_relation(cursor, name)
        if relation is None:
            raise SchemaMismatch(name, "relation missing after create")
        _check_table(cursor, name, relation)
        created.append(f"{_SCHEMA}.{name}")
    return schema_created, sorted(created)


def _begin(cursor):
    # ingestion._run_transaction has already run SET LOCAL search_path; a SET
    # is not a "query" for the purpose of SET TRANSACTION.
    cursor.execute(_SQL_SET_ISOLATION)
    cursor.execute(_SQL_ADVISORY_LOCK, (_ADVISORY_LOCK_KEY,))


def initialize_receipts(connect):
    """Create or verify stock_ingest.quote_receipts_v1 / quote_heads_v1.

    One transaction on a fresh connection, READ COMMITTED, under the fixed
    advisory lock.  Never ALTERs or DROPs.  Returns
    ``{'schema_created': bool, 'tables_created': [qualified names, sorted]}``.
    """
    ingestion._require_callable(connect)

    def work(cursor):
        _begin(cursor)
        schema_created, tables_created = _ensure_schema(cursor, allow_create=True)
        return {"schema_created": schema_created, "tables_created": tables_created}

    return ingestion._run_transaction(connect, work)


# --------------------------------------------------------------------------
# Receipt / head reading
# --------------------------------------------------------------------------

_Receipt = namedtuple(
    "_Receipt",
    "event_id source_date revision parent_event_id payload_sha256 metadata submitted changed",
)
_Head = namedtuple("_Head", "event_id revision")


def _reject_constant(_name):
    raise ValueError("non-finite JSON constant")


def _parse_receipt(row):
    corrupt = False
    receipt = None
    if row is None or len(row) != 8:
        corrupt = True
    else:
        (event_id, source_date, revision, parent, payload, metadata_text,
         submitted, changed) = row
        metadata = None
        if type(metadata_text) is str:
            try:
                metadata = json.loads(metadata_text, parse_constant=_reject_constant)
            except (ValueError, TypeError, RecursionError):
                metadata = None
        corrupt = not (
            type(event_id) is str
            and type(source_date) is datetime.date
            and type(revision) is int
            and 1 <= revision <= MAX_REVISION
            and (parent is None or type(parent) is str)
            and (revision == 1) == (parent is None)
            and parent != event_id
            and type(payload) is str
            and _SHA256_RE.fullmatch(payload) is not None
            and type(submitted) is int
            and 0 < submitted <= MAX_EVENT_ROWS
            and type(changed) is int
            and 0 <= changed <= submitted
            and type(metadata) is dict
            and set(metadata) == _EVENT_KEYS
            and metadata["event_id"] == event_id
            and metadata["source_date"] == source_date.isoformat()
            and type(metadata["revision"]) is int
            and metadata["revision"] == revision
            and metadata["parent_event_id"] == parent
        )
        if not corrupt:
            receipt = _Receipt(event_id, source_date, revision, parent, payload,
                               metadata, submitted, changed)
    # Raised outside any except block so nothing is chained.
    if corrupt:
        raise SchemaMismatch(_RECEIPTS, "inconsistent receipt row")
    return receipt


def _fetch_receipt(cursor, event_id):
    cursor.execute(_SQL_SELECT_RECEIPT, (event_id,))
    row = cursor.fetchone()
    if row is None:
        return None
    return _parse_receipt(row)


def _load_head(cursor, source_date):
    """Return the validated head for ``source_date`` or None.

    A dangling or contradictory head, or receipts without a head, is never
    treated as "no head".
    """
    cursor.execute(_SQL_SELECT_HEAD, (source_date,))
    rows = cursor.fetchall()
    cursor.execute(_SQL_MAX_REVISION, (source_date,))
    max_row = cursor.fetchone()
    max_revision = None if max_row is None else max_row[0]
    if not rows:
        if max_revision is not None:
            raise SchemaMismatch(_HEADS, "receipts exist without a head")
        return None
    if len(rows) != 1 or len(rows[0]) != 5:
        raise SchemaMismatch(_HEADS, "head inconsistent with receipts")
    head_id, head_revision, has_receipt, receipt_date, receipt_revision = rows[0]
    if not (
        type(head_id) is str
        and type(head_revision) is int
        and has_receipt is True
        and receipt_date == source_date
        and receipt_revision == head_revision
        and max_revision == head_revision
    ):
        raise SchemaMismatch(_HEADS, "head inconsistent with receipts")
    return _Head(head_id, head_revision)


def _expect_rowcount(cursor, low, high):
    affected = cursor.rowcount
    if type(affected) is not int or not low <= affected <= high:
        raise DatabaseFailure("unexpected row count from database")
    return affected


def _result(status, prepared, changed, original_changed, head):
    return {
        "status": status,
        "event_id": prepared.event_id,
        "source_date": prepared.source_date.isoformat(),
        "revision": prepared.revision,
        "payload_sha256": prepared.payload_sha256,
        "submitted": prepared.submitted,
        "changed": changed,
        "original_changed": original_changed,
        "head_event_id": head.event_id,
        "head_revision": head.revision,
        "is_current_head": head.event_id == prepared.event_id,
    }


def _replay(cursor, prepared, receipt):
    if (
        receipt.payload_sha256 != prepared.payload_sha256
        or receipt.metadata != prepared.metadata
        or receipt.submitted != prepared.submitted
    ):
        raise EventConflict("event_id_reused")
    head = _load_head(cursor, receipt.source_date)
    if (
        head is None
        or head.revision < receipt.revision
        or (head.revision == receipt.revision and head.event_id != receipt.event_id)
    ):
        raise SchemaMismatch(_HEADS, "head inconsistent with receipt")
    return _result("already_applied", prepared, 0, receipt.changed, head)


def _check_parent(prepared, head):
    if head is None:
        ok = prepared.revision == 1 and prepared.parent_event_id is None
    else:
        ok = (
            prepared.revision == head.revision + 1
            and prepared.parent_event_id == head.event_id
        )
    if not ok:
        raise EventConflict("stale_or_missing_parent")


# --------------------------------------------------------------------------
# submit_event
# --------------------------------------------------------------------------


def submit_event(connect, event, rows):
    """Apply an event's prices, receipt and head in one transaction.

    Resubmitting an identical event (same event_id and content) performs no
    writes and returns ``status='already_applied'``.  Nothing is retried.
    """
    ingestion._require_callable(connect)
    prepared = _prepare(event, rows)
    statements = list(ingestion._plan_statements(prepared.rows))
    metadata_json = _canonical_json(prepared.metadata)

    def work(cursor):
        _begin(cursor)
        _ensure_schema(cursor, allow_create=False)

        receipt = _fetch_receipt(cursor, prepared.event_id)
        if receipt is not None:
            return _replay(cursor, prepared, receipt)

        head = _load_head(cursor, prepared.source_date)
        _check_parent(prepared, head)

        changed = 0
        for query, params, row_count in statements:
            cursor.execute(query, params)
            changed += _expect_rowcount(cursor, 0, row_count)
        if changed > prepared.submitted:
            raise DatabaseFailure("unexpected row count from database")

        cursor.execute(_SQL_INSERT_RECEIPT, (
            prepared.event_id,
            prepared.source_date,
            prepared.revision,
            prepared.parent_event_id,
            prepared.payload_sha256,
            metadata_json,
            prepared.submitted,
            changed,
        ))
        _expect_rowcount(cursor, 1, 1)

        old_id = None if head is None else head.event_id
        old_revision = None if head is None else head.revision
        cursor.execute(_SQL_UPSERT_HEAD, (
            prepared.source_date,
            prepared.event_id,
            prepared.revision,
            old_id,
            old_revision,
        ))
        _expect_rowcount(cursor, 1, 1)

        new_head = _Head(prepared.event_id, prepared.revision)
        return _result("applied", prepared, changed, changed, new_head)

    return ingestion._run_transaction(connect, work)
