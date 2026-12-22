"""Fixed-profile offline TWSE / TPEX daily quote CSV parser.

This module implements one narrow, versioned source profile
(``quote-csv-profile/1``) derived from archived TWSE and TPEX daily quote CSV
bodies.  It is deliberately *not* a general CSV reader.  The profile rules are
enumerated in README.md; input that violates them is rejected with
:class:`ParseError`.  Explicitly listed tolerances include: the TWSE preamble
before the stock header is not interpreted, TPEX stats records may be 3 or 19
cells wide, any legal CSV re-serialisation of a source is accepted, and the
two literal TWSE preamble note lines in ``TWSE_COMPAT_NOTE_LINES`` are
normalised to legal CSV before strict parsing (see ``_CompatLines``).

All public functions are pure: no file, environment, network or database
access.  Inputs are never mutated and every returned object is new.
Standard library only (Python 3.11+).
"""

from __future__ import annotations

import csv
import datetime
import hashlib
import io
import json
import math
import re

__all__ = [
    "FIELD_NAMES",
    "ParseError",
    "parse_prices",
    "parse_day",
]

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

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
)

PRICE_FIELDS = frozenset(("open", "high", "low", "close", "last_buy", "last_sell"))
COUNT_FIELDS = frozenset(("volume", "tick_number"))

SINGLE_SCHEMA = "quote-csv-profile/1"
DAY_SCHEMA = "quote-day-profile/1"

MAX_TEXT_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 25000
MAX_CELLS = 32
MAX_CELL_CHARS = 512
MAX_NUMERIC_CHARS = 64
MAX_UNIVERSE = 10000
MAX_COUNT_VALUE = 2 ** 53
TWSE_HEADER_SEARCH_RECORDS = 512

MISSING_MARKERS = {"twse": "--", "tpex": "---"}

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

ERROR_CODES = frozenset(
    (
        "input",      # wrong argument type / value
        "limit",      # size / count limits exceeded
        "format",     # malformed CSV syntax
        "header",     # title / header / section structure mismatch
        "date",       # source date invalid or not equal to requested_date
        "row",        # data record width / code / name problems, empty body
        "numeric",    # numeric grammar / range problems (selected rows only)
        "duplicate",  # duplicate stock code
        "truncated",  # required terminator / footer missing (EOF)
        "footer",     # footer / stats records do not match the profile
    )
)


class ParseError(ValueError):
    """Raised for every rejected input.

    ``code`` is one of :data:`ERROR_CODES`.  Messages contain only record
    indices, fixed field names and fixed profile wording; they never echo
    source text, stock names, codes or other source tokens.
    """

    def __init__(self, code: str, message: str) -> None:
        if code not in ERROR_CODES:  # pragma: no cover - internal guard
            code = "input"
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Profile constants
# ---------------------------------------------------------------------------

TWSE_HEADER = (
    "證券代號",
    "證券名稱",
    "成交股數",
    "成交筆數",
    "成交金額",
    "開盤價",
    "最高價",
    "最低價",
    "收盤價",
    "漲跌(+/-)",
    "漲跌價差",
    "最後揭示買價",
    "最後揭示買量",
    "最後揭示賣價",
    "最後揭示賣量",
    "本益比",
    "",
)
TWSE_COLUMNS = {
    "open": "開盤價",
    "high": "最高價",
    "low": "最低價",
    "close": "收盤價",
    "volume": "成交股數",
    "tick_number": "成交筆數",
    "total_price": "成交金額",
    "last_buy": "最後揭示買價",
    "last_sell": "最後揭示賣價",
}
TWSE_HEADER_FIRST = "證券代號"
TWSE_ALT_HEADER_FIRSTS = frozenset(("代號", "股票代號"))
TWSE_TERMINATOR = ("備註:",)
TWSE_NOTE_PREFIXES = (
    "漲跌(+/-)欄位符號說明:",
    "當證券代號為認購(售)權證及認股權憑證時",
    "除境外指數股票型基金及外國股票第二上市外",
    "本統計資訊含一般、零股、盤後定價、鉅額交易",
)

TPEX_TITLE = ("上櫃股票行情(含等價、零股、盤後、鉅額交易)",)
TPEX_HEADER = (
    "代號",
    "名稱",
    "收盤",
    "漲跌",
    "開盤",
    "最高",
    "最低",
    "均價",
    "成交股數",
    "成交金額(元)",
    "成交筆數",
    "最後買價",
    "最後買量(千股)",
    "最後賣價",
    "最後賣量(千股)",
    "發行股數",
    "次日參考價",
    "次日漲停價",
    "次日跌停價",
)
TPEX_COLUMNS = {
    "open": "開盤",
    "high": "最高",
    "low": "最低",
    "close": "收盤",
    "volume": "成交股數",
    "tick_number": "成交筆數",
    "total_price": "成交金額(元)",
    "last_buy": "最後買價",
    "last_sell": "最後賣價",
}
TPEX_MANAGED_MARK = ("管理股票",)
TPEX_NOTE_PREFIX = "註：ETF證券代號第六碼為K、C者，"
TPEX_STATS_LABELS = ("上櫃家數", "總成交金額", "總成交股數", "總成交筆數")
# Reviewed decision: the archived real sources show 3-cell stats records
# (label, value, "").  task.md's 19-cell width is accepted as a compatible
# range but is exercised only by synthetic tests; no real source is claimed
# to contain it.  Every cell after the value must be empty.  See README.
TPEX_STATS_WIDTHS = frozenset((3, 19))

# CSV compatibility rule (quote-csv-profile/1).  All three archived TWSE
# sources contain exactly these two non-standard physical lines (shown without
# CR/LF) in the preamble before the stock header; strict csv.reader rejects
# them ("',' expected after '\"'").  Only these exact literals, only for TWSE,
# only before the stock header, and only when the line is the first physical
# line read for a CSV record are replaced by the legal CSV record on the right
# (cells: the note text with its inner quotes, and one empty cell).  Each
# literal is normalised at most once per source.  See csv-compat-findings.json.
TWSE_COMPAT_NOTE_LINES = {
    '""漲跌價差"為當日收盤價與前一日收盤價比較。",':
        '"""漲跌價差""為當日收盤價與前一日收盤價比較。",',
    '""無比價"含前一日無收盤價、當日除權、除息、新上市、恢復交易者。",':
        '"""無比價""含前一日無收盤價、當日除權、除息、新上市、恢復交易者。",',
}

_HEADER_FIRST_CELLS = frozenset(("證券代號", "代號", "股票代號"))

_TWSE_COL_INDEX = {f: TWSE_HEADER.index(c) for f, c in TWSE_COLUMNS.items()}
_TPEX_COL_INDEX = {f: TPEX_HEADER.index(c) for f, c in TPEX_COLUMNS.items()}

# ---------------------------------------------------------------------------
# Regular expressions (explicit ASCII classes; always used with fullmatch)
# ---------------------------------------------------------------------------

_UNIVERSE_RE = re.compile(r"[0-9]{3,12}", re.ASCII)
_CODE_RE = re.compile(r"[0-9A-Z]{3,12}", re.ASCII)
_TWSE_WRAPPED_CODE_RE = re.compile(r'="([0-9A-Z]{3,12})"', re.ASCII)
_TWSE_TITLE_RE = re.compile(
    r"([0-9]{1,3})年([0-9]{2})月([0-9]{2})日 價格指數\(臺灣證券交易所\)"
)
_TPEX_DATE_RE = re.compile(r"資料日期:([0-9]{1,3})/([0-9]{2})/([0-9]{2})")
_NUMBER_RE = re.compile(
    r"([+-]?)([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.([0-9]+))?", re.ASCII
)
_STAT_INT_RE = re.compile(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+", re.ASCII)

# ---------------------------------------------------------------------------
# Argument validation
# ---------------------------------------------------------------------------


def _check_market(market: object) -> str:
    if type(market) is not str or market not in MISSING_MARKERS:
        raise ParseError("input", "market must be exactly 'twse' or 'tpex'")
    return market


def _check_date(requested_date: object) -> datetime.date:
    if type(requested_date) is not datetime.date:
        raise ParseError("input", "requested_date must be an exact datetime.date")
    return requested_date


def _check_universe(universe: object) -> tuple:
    if type(universe) not in (list, tuple):
        raise ParseError("input", "universe must be a list or tuple")
    items = tuple(universe)
    if not items:
        raise ParseError("input", "universe must be nonempty")
    if len(items) > MAX_UNIVERSE:
        raise ParseError("limit", f"universe exceeds {MAX_UNIVERSE} entries")
    seen = set()
    for pos, item in enumerate(items):
        if type(item) is not str or _UNIVERSE_RE.fullmatch(item) is None:
            raise ParseError(
                "input", f"universe entry {pos} must be an ASCII [0-9]{{3,12}} str"
            )
        if item in seen:
            raise ParseError("input", f"universe entry {pos} is a duplicate")
        seen.add(item)
    return items


def _check_text(text: object) -> bytes:
    if type(text) is not str:
        raise ParseError("input", "text must be an exact str")
    if len(text) > MAX_TEXT_BYTES:
        raise ParseError("limit", "text exceeds 8 MiB")
    if "\x00" in text:
        raise ParseError("input", "text contains NUL")
    encoded = None
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError:
        encoded = None
    # Raised outside the except block so no exception context (which would
    # reference the offending text) is chained.
    if encoded is None:
        raise ParseError("input", "text contains lone surrogate code points")
    if len(encoded) > MAX_TEXT_BYTES:
        raise ParseError("limit", "text exceeds 8 MiB when UTF-8 encoded")
    return encoded


def _universe_sha256(universe: tuple) -> str:
    payload = json.dumps(sorted(universe), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


# ---------------------------------------------------------------------------
# CSV reading
# ---------------------------------------------------------------------------


def _split_line_ending(line: str):
    """Split one physical line into (content, terminator)."""
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n") or line.endswith("\r"):
        return line[:-1], line[-1]
    return line, ""


class _CompatLines:
    """Physical-line iterator shared with csv.reader.

    csv.reader pulls physical lines lazily, one ``__next__`` per line, and
    only pulls further lines for the same record while inside a quoted field.
    The caller calls :meth:`begin_record` immediately before every
    ``next(reader)``; therefore the first line pulled after it is the line at
    the start of a CSV record, and every later line pulled during the same
    ``next(reader)`` is a quoted-field continuation line.  Continuation lines
    are never rewritten.

    Rewriting happens only while ``enabled`` (TWSE, before the stock header;
    the caller calls :meth:`disable` once a header record is seen), only for
    a record-start line whose content (without CR/LF) equals one of the exact
    keys of :data:`TWSE_COMPAT_NOTE_LINES`, and at most once per literal.  The
    original line terminator is preserved.
    """

    def __init__(self, body: str, enabled: bool) -> None:
        self._lines = iter(io.StringIO(body, newline=""))
        self._enabled = enabled
        self._record_start = False
        self._remaining = dict(TWSE_COMPAT_NOTE_LINES)
        self.normalized = 0

    def begin_record(self) -> None:
        self._record_start = True

    def disable(self) -> None:
        self._enabled = False

    def __iter__(self):
        return self

    def __next__(self) -> str:
        line = next(self._lines)
        at_record_start = self._record_start
        self._record_start = False
        if at_record_start and self._enabled:
            content, ending = _split_line_ending(line)
            replacement = self._remaining.pop(content, None)
            if replacement is not None:
                self.normalized += 1
                return replacement + ending
        return line


def _read_records(body: str, twse_compat: bool = False):
    """Read CSV records with csv.reader(strict=True), enforcing limits.

    ``io.StringIO(newline='')`` keeps line endings untranslated so csv.reader
    handles CRLF / LF and quoted embedded newlines itself.  The global
    csv.field_size_limit is never changed.  When ``twse_compat`` is true the
    narrow TWSE preamble rule of :class:`_CompatLines` applies until the first
    record whose first cell is a stock-header first cell.

    Returns ``(records, normalized_line_count)``.
    """
    lines = _CompatLines(body, twse_compat)
    reader = csv.reader(lines, strict=True)
    records: list = []
    failed_at = None
    try:
        while True:
            lines.begin_record()
            record = next(reader, None)
            if record is None:
                break
            if record and record[0] in _HEADER_FIRST_CELLS:
                lines.disable()
            index = len(records)
            if index >= MAX_RECORDS:
                raise ParseError("limit", f"more than {MAX_RECORDS} CSV records")
            if len(record) > MAX_CELLS:
                raise ParseError(
                    "limit", f"record {index}: more than {MAX_CELLS} cells"
                )
            for cell in record:
                if len(cell) > MAX_CELL_CHARS:
                    raise ParseError(
                        "limit",
                        f"record {index}: cell longer than {MAX_CELL_CHARS} chars",
                    )
            records.append(record)
    except csv.Error:
        failed_at = len(records)
    if failed_at is not None:
        raise ParseError("format", f"malformed CSV at record {failed_at}")
    return records, lines.normalized


# ---------------------------------------------------------------------------
# Value helpers
# ---------------------------------------------------------------------------


def _roc_date(roc_text: str, mm: str, dd: str) -> datetime.date:
    if roc_text.startswith("0"):
        raise ParseError("date", "ROC year must be 1..999 without leading zeros")
    year = int(roc_text) + 1911
    result = None
    try:
        result = datetime.date(year, int(mm), int(dd))
    except ValueError:
        result = None
    if result is None:
        raise ParseError("date", "source date is not a valid calendar date")
    return result


def _parse_value(cell: str, field: str, marker: str, index: int):
    """Return (float, is_missing) for one selected-row field.

    Order (quote-csv-profile/1, see README "缺值標記"):
      1. the raw cell length limit (MAX_NUMERIC_CHARS) is checked first;
      2. only outer ASCII space / tab are stripped (``strip(' \\t')``); Unicode
         whitespace, control characters etc. are *not* stripped;
      3. the stripped token is compared exactly with the market's missing
         marker, which is accepted only for the six PRICE_FIELDS (the real
         TPEX sources contain ``' ---'``; see missing-marker-findings.json);
      4. otherwise the stripped token must match the numeric grammar.
    Blank tokens, unknown markers and markers in count / amount fields are
    rejected.
    """
    where = f"record {index} field {field}"
    if len(cell) > MAX_NUMERIC_CHARS:
        raise ParseError("numeric", f"{where}: numeric cell too long")
    stripped = cell.strip(" \t")
    if stripped == marker:
        if field in PRICE_FIELDS:
            return math.nan, True
        raise ParseError("numeric", f"{where}: missing marker not allowed")
    match = _NUMBER_RE.fullmatch(stripped)
    if match is None:
        raise ParseError("numeric", f"{where}: invalid numeric token")
    sign, int_part, frac = match.group(1), match.group(2), match.group(3) or ""
    digits = int_part.replace(",", "")
    is_zero = digits.strip("0") == "" and frac.strip("0") == ""
    if sign == "-" and not is_zero:
        raise ParseError("numeric", f"{where}: negative value")
    if field in COUNT_FIELDS:
        if frac.strip("0") != "":
            raise ParseError("numeric", f"{where}: count is not an integer")
        if int(digits) > MAX_COUNT_VALUE:
            raise ParseError("numeric", f"{where}: count exceeds 2**53")
    plain = sign + digits + ("." + frac if frac else "")
    value = float(plain)
    if not math.isfinite(value):
        raise ParseError("numeric", f"{where}: value is not finite")
    return value, False


def _twse_code(cell: str):
    if _CODE_RE.fullmatch(cell) is not None:
        return cell
    match = _TWSE_WRAPPED_CODE_RE.fullmatch(cell)
    if match is not None:
        return match.group(1)
    return None


def _tpex_code(cell: str):
    if _CODE_RE.fullmatch(cell) is not None:
        return cell
    return None


# ---------------------------------------------------------------------------
# Row collection
# ---------------------------------------------------------------------------


class _Collector:
    def __init__(self, *, market, universe_set, requested_date):
        self.market = market
        self.universe_set = universe_set
        self.requested_date = requested_date
        self.marker = MISSING_MARKERS[market]
        if market == "twse":
            self.width = len(TWSE_HEADER)
            self.columns = _TWSE_COL_INDEX
            self.code_fn = _twse_code
            self.final_empty = True
        else:
            self.width = len(TPEX_HEADER)
            self.columns = _TPEX_COL_INDEX
            self.code_fn = _tpex_code
            self.final_empty = False
        self.seen: set = set()
        self.rows: list = []
        self.missing = {f: 0 for f in FIELD_NAMES}
        self.sections: list = []

    def start_section(self, name: str) -> None:
        self.sections.append({"name": name, "source_rows": 0, "selected_rows": 0})

    def add(self, index: int, record: list) -> None:
        if len(record) != self.width:
            raise ParseError(
                "row",
                f"record {index}: expected {self.width} cells, found {len(record)}",
            )
        if self.final_empty and record[-1] != "":
            raise ParseError("row", f"record {index}: final cell must be empty")
        code = self.code_fn(record[0])
        if code is None:
            raise ParseError("row", f"record {index}: invalid stock code")
        if not record[1].strip():
            raise ParseError("row", f"record {index}: empty stock name")
        if code in self.seen:
            raise ParseError("duplicate", f"record {index}: duplicate stock code")
        self.seen.add(code)
        section = self.sections[-1]
        section["source_rows"] += 1
        if code not in self.universe_set:
            return  # numeric fields deliberately not validated
        values = {}
        missing_fields = []
        for field in FIELD_NAMES:
            value, is_missing = _parse_value(
                record[self.columns[field]], field, self.marker, index
            )
            values[field] = value
            if is_missing:
                missing_fields.append(field)
        for field in missing_fields:
            self.missing[field] += 1
        self.rows.append(
            {"stock_id": code, "date": self.requested_date, "values": values}
        )
        section["selected_rows"] += 1


# ---------------------------------------------------------------------------
# TWSE profile
# ---------------------------------------------------------------------------


def _parse_twse(records: list, requested_date, collector: _Collector):
    n = len(records)
    if n == 0:
        raise ParseError("truncated", "empty source")
    first = records[0]
    if len(first) != 1:
        raise ParseError("header", "record 0: TWSE title must be one cell")
    match = _TWSE_TITLE_RE.fullmatch(first[0])
    if match is None:
        raise ParseError("header", "record 0: TWSE title does not match profile")
    reported = _roc_date(*match.groups())
    if reported != requested_date:
        raise ParseError("date", "record 0: source date differs from requested_date")

    header_index = None
    for i in range(1, n):
        record = records[i]
        if not record:
            continue
        if record[0] in TWSE_ALT_HEADER_FIRSTS:
            raise ParseError("header", f"record {i}: alternate stock header")
        if record[0] == TWSE_HEADER_FIRST:
            if header_index is not None:
                raise ParseError("header", f"record {i}: duplicate stock header")
            header_index = i
    if header_index is None:
        raise ParseError("header", "stock header not found")
    if header_index >= TWSE_HEADER_SEARCH_RECORDS:
        raise ParseError(
            "header",
            f"stock header not within first {TWSE_HEADER_SEARCH_RECORDS} records",
        )
    if tuple(records[header_index]) != TWSE_HEADER:
        raise ParseError("header", f"record {header_index}: stock header mismatch")

    collector.start_section("stocks")
    i = header_index + 1
    terminated = False
    while i < n:
        record = records[i]
        if not record:
            i += 1
            continue
        if tuple(record) == TWSE_TERMINATOR:
            terminated = True
            i += 1
            break
        collector.add(i, record)
        i += 1
    if not terminated:
        raise ParseError("truncated", "EOF before TWSE footer marker")
    if collector.sections[-1]["source_rows"] == 0:
        raise ParseError("row", "no TWSE data records")

    notes = [(j, records[j]) for j in range(i, n) if records[j]]
    for k, prefix in enumerate(TWSE_NOTE_PREFIXES):
        if k >= len(notes):
            raise ParseError("truncated", f"TWSE footer note {k + 1} missing")
        j, record = notes[k]
        if len(record) not in (1, 2) or (len(record) == 2 and record[1] != ""):
            raise ParseError("footer", f"record {j}: footer note shape mismatch")
        if not record[0].startswith(prefix):
            raise ParseError("footer", f"record {j}: footer note {k + 1} mismatch")
    if len(notes) > len(TWSE_NOTE_PREFIXES):
        raise ParseError(
            "footer", f"record {notes[len(TWSE_NOTE_PREFIXES)][0]}: extra footer record"
        )
    return reported


# ---------------------------------------------------------------------------
# TPEX profile
# ---------------------------------------------------------------------------


def _tpex_reject_structural(index: int, record: list, in_managed: bool) -> None:
    if record[0] in _HEADER_FIRST_CELLS:
        raise ParseError("header", f"record {index}: unexpected header record")
    if tuple(record) == TPEX_MANAGED_MARK:
        raise ParseError("header", f"record {index}: unexpected managed section")
    if len(record) == 1 and record[0].startswith(TPEX_NOTE_PREFIX) and not in_managed:
        raise ParseError("header", f"record {index}: managed section missing")
    if record[0] in TPEX_STATS_LABELS:
        raise ParseError("footer", f"record {index}: stats record out of place")


def _parse_tpex(records: list, requested_date, collector: _Collector):
    n = len(records)
    if n == 0:
        raise ParseError("truncated", "empty source")
    if tuple(records[0]) != TPEX_TITLE:
        raise ParseError("header", "record 0: TPEX title does not match profile")
    if n < 2:
        raise ParseError("truncated", "EOF before TPEX date record")
    date_record = records[1]
    if len(date_record) != 1:
        raise ParseError("header", "record 1: TPEX date record must be one cell")
    match = _TPEX_DATE_RE.fullmatch(date_record[0])
    if match is None:
        raise ParseError("header", "record 1: TPEX date record does not match profile")
    reported = _roc_date(*match.groups())
    if reported != requested_date:
        raise ParseError("date", "record 1: source date differs from requested_date")
    if n < 3:
        raise ParseError("truncated", "EOF before TPEX header")
    if tuple(records[2]) != TPEX_HEADER:
        raise ParseError("header", "record 2: TPEX header mismatch")

    collector.start_section("ordinary")
    i = 3
    found_managed = False
    while i < n:
        record = records[i]
        if not record:
            i += 1
            continue
        if tuple(record) == TPEX_MANAGED_MARK:
            found_managed = True
            i += 1
            break
        _tpex_reject_structural(i, record, in_managed=False)
        collector.add(i, record)
        i += 1
    if not found_managed:
        raise ParseError("truncated", "EOF before TPEX managed section")
    if collector.sections[-1]["source_rows"] == 0:
        raise ParseError("row", "no TPEX ordinary data records")

    while i < n and not records[i]:
        i += 1
    if i >= n:
        raise ParseError("truncated", "EOF before TPEX managed header")
    if tuple(records[i]) != TPEX_HEADER:
        raise ParseError("header", f"record {i}: TPEX managed header mismatch")
    i += 1

    collector.start_section("managed")
    found_note = False
    while i < n:
        record = records[i]
        if not record:
            i += 1
            continue
        if len(record) == 1 and record[0].startswith(TPEX_NOTE_PREFIX):
            found_note = True
            i += 1
            break
        _tpex_reject_structural(i, record, in_managed=True)
        collector.add(i, record)
        i += 1
    if not found_note:
        raise ParseError("truncated", "EOF before TPEX note record")

    stats = [(j, records[j]) for j in range(i, n) if records[j]]
    for k, label in enumerate(TPEX_STATS_LABELS):
        if k >= len(stats):
            raise ParseError("truncated", f"TPEX stats record {k + 1} missing")
        j, record = stats[k]
        if len(record) not in TPEX_STATS_WIDTHS:
            raise ParseError("footer", f"record {j}: stats record width mismatch")
        if record[0] != label:
            raise ParseError("footer", f"record {j}: stats record {k + 1} mismatch")
        if _STAT_INT_RE.fullmatch(record[1]) is None:
            raise ParseError("footer", f"record {j}: stats value is not an integer")
        if any(cell != "" for cell in record[2:]):
            raise ParseError("footer", f"record {j}: stats trailing cells not empty")
    if len(stats) > len(TPEX_STATS_LABELS):
        raise ParseError(
            "footer", f"record {stats[len(TPEX_STATS_LABELS)][0]}: extra record after stats"
        )
    return reported


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def parse_prices(text, market, requested_date, universe):
    """Parse one market's CSV body for ``requested_date``.

    Returns ``(rows, report)``.  ``rows`` is a new list sorted by stock_id
    containing only universe-selected rows.  Raises :class:`ParseError` on any
    violation of the profile rules; nothing partial is returned.
    """
    market = _check_market(market)
    requested_date = _check_date(requested_date)
    universe_items = _check_universe(universe)
    encoded = _check_text(text)

    bom_present = text.startswith("﻿")
    body = text[1:] if bom_present else text
    # The compat rule only ever sees the BOM-stripped body; the source hash
    # below is computed from ``encoded`` (original text incl. BOM).
    records, compat_lines = _read_records(body, twse_compat=(market == "twse"))

    collector = _Collector(
        market=market,
        universe_set=frozenset(universe_items),
        requested_date=requested_date,
    )
    if market == "twse":
        reported = _parse_twse(records, requested_date, collector)
    else:
        reported = _parse_tpex(records, requested_date, collector)

    rows = sorted(collector.rows, key=lambda row: row["stock_id"])
    source_rows = sum(s["source_rows"] for s in collector.sections)
    selected_rows = len(rows)
    report = {
        "schema": SINGLE_SCHEMA,
        "market": market,
        "requested_date": requested_date.isoformat(),
        "reported_date": reported.isoformat(),
        "source_text_sha256": hashlib.sha256(encoded).hexdigest(),
        "source_bom_present": bom_present,
        "csv_compat_normalized_lines": compat_lines,
        "universe_sha256": _universe_sha256(universe_items),
        "universe_size": len(universe_items),
        "source_rows": source_rows,
        "selected_rows": selected_rows,
        "skipped_rows": source_rows - selected_rows,
        "skipped_rows_numeric_validated": False,
        "no_universe_match": selected_rows == 0,
        "missing_by_field": {f: collector.missing[f] for f in FIELD_NAMES},
        "sections": [dict(s) for s in collector.sections],
        "numeric_scope": "selected_universe_only",
        "historical_availability_verified": False,
    }
    return rows, report


def parse_day(twse_text, tpex_text, requested_date, universe):
    """Parse both markets for one day; all-or-nothing.

    Both bodies are fully validated before anything is returned.  Duplicate
    selected stock_id values across markets are rejected.
    """
    requested_date = _check_date(requested_date)
    universe_items = _check_universe(universe)
    twse_rows, twse_report = parse_prices(twse_text, "twse", requested_date, universe_items)
    tpex_rows, tpex_report = parse_prices(tpex_text, "tpex", requested_date, universe_items)

    twse_ids = {row["stock_id"] for row in twse_rows}
    for row in tpex_rows:
        if row["stock_id"] in twse_ids:
            raise ParseError("duplicate", "selected stock code present in both markets")

    rows = sorted(twse_rows + tpex_rows, key=lambda row: row["stock_id"])
    report = {
        "schema": DAY_SCHEMA,
        "requested_date": requested_date.isoformat(),
        "universe_sha256": _universe_sha256(universe_items),
        "selected_rows": len(rows),
        "market_reports": {"twse": twse_report, "tpex": tpex_report},
        "historical_availability_verified": False,
    }
    return rows, report
