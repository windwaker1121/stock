"""unittest suite for quotes.py using compact synthetic fixtures.

Fixtures are built to the fixed profiles described in task.md and modelled on
the shapes in fixture-excerpts.json; they are not copies of full sources.
"""

import copy
import csv
import datetime
import hashlib
import io
import json
import math
import unittest

import quotes
from quotes import FIELD_NAMES, ParseError, parse_day, parse_prices

D = datetime.date(2024, 2, 29)

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

TWSE_TITLE = "113年02月29日 價格指數(臺灣證券交易所)"
TWSE_HEADER = [
    "證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價",
    "最高價", "最低價", "收盤價", "漲跌(+/-)", "漲跌價差", "最後揭示買價",
    "最後揭示買量", "最後揭示賣價", "最後揭示賣量", "本益比", "",
]
TWSE_PREAMBLE = [
    ["指數", "收盤指數", "漲跌(+/-)", "漲跌點數", "漲跌百分比(%)", "特殊處理註記", ""],
    ["寶島股價指數", "21,747.13", "+", "139.52", "0.65", "", ""],
]
TWSE_NOTES = [
    ["漲跌(+/-)欄位符號說明:+/-/X表示漲/跌/不比價。", ""],
    ["當證券代號為認購(售)權證及認股權憑證時本益比欄位置為結算價。", ""],
    ["除境外指數股票型基金及外國股票第二上市外，餘交易單位皆為千股。", ""],
    ["本統計資訊含一般、零股、盤後定價、鉅額交易，不含拍賣、標購。", ""],
]

TPEX_TITLE = "上櫃股票行情(含等價、零股、盤後、鉅額交易)"
TPEX_DATE = "資料日期:113/02/29"
TPEX_HEADER = [
    "代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數",
    "成交金額(元)", "成交筆數", "最後買價", "最後買量(千股)", "最後賣價",
    "最後賣量(千股)", "發行股數", "次日參考價", "次日漲停價", "次日跌停價",
]
TPEX_NOTE = (
    "註：ETF證券代號第六碼為K、C者，表示該ETF以外幣交易，"
    "其一交易單位(張)應為100受益權或其整倍數，請詳其公開說明書。"
)
TPEX_STATS = [
    ["上櫃家數", "816", ""],
    ["總成交金額", "111,371,924,013", ""],
    ["總成交股數", "1,193,217,993", ""],
    ["總成交筆數", "841,252", ""],
]

UNIVERSE = ["0050", "2330", "006201", "9951", "5555"]


def to_csv(records, newline="\r\n"):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator=newline)
    writer.writerows(records)
    return buf.getvalue()


def twse_row(code, name="測試股", *, volume="7,372,502", ticks="10,899",
             total="1,055,974,598", open_="143.00", high="143.95",
             low="142.70", close="143.30", buy="143.25", sell="143.30",
             pe="0.00", last=""):
    return [code, name, volume, ticks, total, open_, high, low, close, "-",
            "0.05", buy, "2", sell, "74", pe, last]


def default_twse_rows():
    return [
        twse_row('="0050"', "元大台灣50"),
        twse_row('="00400A"', "主動國泰"),
        twse_row("2330", "台積電", volume="1,000", ticks="5", total="600,000",
                 open_="600.00", high="601.00", low="599.00", close="600.00",
                 buy="599.00", sell="600.00", pe="20.00"),
        twse_row("9958", "世紀鋼"),
    ]


def twse_records(rows=None, *, title=TWSE_TITLE, preamble=None, header=None,
                 terminator=True, notes=None, tail=([],)):
    recs = [[title]]
    recs += [list(r) for r in (TWSE_PREAMBLE if preamble is None else preamble)]
    recs.append(list(TWSE_HEADER if header is None else header))
    recs += [list(r) for r in (default_twse_rows() if rows is None else rows)]
    if terminator:
        recs.append(["備註:"])
        recs += [list(r) for r in (TWSE_NOTES if notes is None else notes)]
    recs += [list(r) for r in tail]
    return recs


def twse_text(rows=None, newline="\r\n", **kw):
    return to_csv(twse_records(rows, **kw), newline)


def tpex_row(code, name="測試櫃", *, close="21.20", open_="21.08",
             high="21.20", low="21.08", volume="63,521", total="1,345,850",
             ticks="35", buy="21.24", sell="21.26"):
    return [code, name, close, "-0.03 ", open_, high, low, "21.19", volume,
            total, ticks, buy, "1", sell, "7", "15,946,000", "21.20", "23.32",
            "19.08"]


def default_tpex_rows():
    return [
        tpex_row("006201", "元大富櫃50"),
        tpex_row("00679B", "元大美債20年"),
        tpex_row("9951", "皇田", close="73.20", open_="73.50", high="73.90",
                 low="72.90", volume="181,739", total="13,320,138",
                 ticks="192", buy="73.20", sell="73.30"),
        tpex_row("9962", "有益"),
    ]


def tpex_records(ordinary=None, managed=(), *, title=TPEX_TITLE,
                 date_line=TPEX_DATE, header=None, managed_mark=True,
                 managed_header=None, include_managed_header=True,
                 include_note=True, stats=None, tail=()):
    recs = [[title], [date_line], list(TPEX_HEADER if header is None else header)]
    recs += [list(r) for r in (default_tpex_rows() if ordinary is None else ordinary)]
    recs.append([])
    if managed_mark:
        recs.append(["管理股票"])
    if include_managed_header:
        recs.append(list(TPEX_HEADER if managed_header is None else managed_header))
    recs += [list(r) for r in managed]
    recs.append([])
    if include_note:
        recs.append([TPEX_NOTE])
    recs += [list(r) for r in (TPEX_STATS if stats is None else stats)]
    recs += [list(r) for r in tail]
    return recs


def tpex_text(ordinary=None, managed=(), newline="\r\n", **kw):
    return to_csv(tpex_records(ordinary, managed, **kw), newline)


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Base(unittest.TestCase):
    def assertCode(self, code, fn, *args, **kwargs):
        with self.assertRaises(ParseError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code, str(cm.exception))
        self.assertIsInstance(cm.exception, ValueError)
        return cm.exception

    def twse(self, text, universe=UNIVERSE, date=D):
        return parse_prices(text, "twse", date, universe)

    def tpex(self, text, universe=UNIVERSE, date=D):
        return parse_prices(text, "tpex", date, universe)


# ---------------------------------------------------------------------------
# Basic parsing
# ---------------------------------------------------------------------------


class TestBasicTwse(Base):
    def test_rows_and_values(self):
        rows, report = self.twse(twse_text())
        self.assertEqual([r["stock_id"] for r in rows], ["0050", "2330"])
        row = rows[0]
        self.assertEqual(set(row), {"stock_id", "date", "values"})
        self.assertIs(type(row["date"]), datetime.date)
        self.assertEqual(row["date"], D)
        self.assertEqual(tuple(row["values"]), FIELD_NAMES)
        self.assertEqual(row["values"], {
            "open": 143.0, "high": 143.95, "low": 142.70, "close": 143.30,
            "volume": 7372502.0, "tick_number": 10899.0,
            "total_price": 1055974598.0, "last_buy": 143.25,
            "last_sell": 143.30,
        })
        for value in row["values"].values():
            self.assertIs(type(value), float)

    def test_no_name_or_valuation_fields(self):
        rows, _ = self.twse(twse_text())
        for row in rows:
            dumped = repr(row)
            self.assertNotIn("台積電", dumped)
            self.assertNotIn("元大", dumped)
            for key in ("pe", "rev", "pn", "dy", "eps", "bps", "name"):
                self.assertNotIn(key, row)
                self.assertNotIn(key, row["values"])
        # PE 20.00 of 2330 must not appear as any value; no unit conversion.
        self.assertEqual(rows[1]["values"]["volume"], 1000.0)
        self.assertNotIn(20.0, rows[1]["values"].values())

    def test_report(self):
        text = twse_text()
        _, report = self.twse(text)
        self.assertEqual(report["schema"], "quote-csv-profile/1")
        self.assertEqual(report["market"], "twse")
        self.assertEqual(report["requested_date"], "2024-02-29")
        self.assertEqual(report["reported_date"], "2024-02-29")
        self.assertEqual(report["source_rows"], 4)
        self.assertEqual(report["selected_rows"], 2)
        self.assertEqual(report["skipped_rows"], 2)
        self.assertEqual(report["numeric_scope"], "selected_universe_only")
        self.assertIs(report["historical_availability_verified"], False)
        self.assertIs(report["skipped_rows_numeric_validated"], False)
        self.assertEqual(list(report["missing_by_field"]), list(FIELD_NAMES))
        self.assertEqual(set(report["missing_by_field"].values()), {0})
        self.assertEqual(report["sections"],
                         [{"name": "stocks", "source_rows": 4, "selected_rows": 2}])
        json.dumps(report, allow_nan=False)
        self.assertNotIn("done", report)
        self.assertNotIn("complete", report)

    def test_literal_unquoted_formula_ids(self):
        head = to_csv([[TWSE_TITLE]] + TWSE_PREAMBLE + [TWSE_HEADER])
        raw = (
            '="0050",元大台灣50,"7,372,502","10,899","1,055,974,598",143.00,'
            '143.95,142.70,143.30,-,0.05,143.25,2,143.30,74,0.00,\r\n'
            '="00400A",主動國泰動能高息,"40,967,762","7,174","617,618,687",'
            '15.26,15.27,14.89,15.17,+,0.29,15.16,"1,043",15.17,313,0.00,\r\n'
        )
        tail = to_csv([["備註:"]] + TWSE_NOTES + [[]])
        rows, report = self.twse(head + raw + tail)
        self.assertEqual([r["stock_id"] for r in rows], ["0050"])
        self.assertEqual(rows[0]["values"]["close"], 143.30)
        self.assertEqual(report["source_rows"], 2)

    def test_leading_zero_preserved(self):
        rows, _ = self.twse(twse_text(rows=[twse_row("0050"), twse_row("00050")]),
                            universe=["0050", "00050"])
        self.assertEqual([r["stock_id"] for r in rows], ["00050", "0050"])
        self.assertIs(type(rows[0]["stock_id"]), str)

    def test_invalid_codes(self):
        for bad in ['=0050', '="0050', '=="0050"', '="0050" ', ' 0050', '0050 ',
                    '="00 50"', '005a', '="005a"', '00', '1234567890123',
                    '="1234567890123"', '０', '0050\t', "'0050", '=("0050")']:
            with self.subTest(code=bad):
                self.assertCode("row", self.twse,
                                twse_text(rows=[twse_row("2330"), twse_row(bad)]))

    def test_name_required(self):
        for bad in ["", "   ", "\t"]:
            with self.subTest(name=bad):
                self.assertCode("row", self.twse,
                                twse_text(rows=[twse_row("9958", bad)]))

    def test_embedded_newline_in_quoted_name(self):
        rows, report = self.twse(twse_text(rows=[twse_row("2330", "台積\n電")]))
        self.assertEqual(len(rows), 1)
        self.assertEqual(report["source_rows"], 1)


class TestBasicTpex(Base):
    def test_rows_and_report(self):
        rows, report = self.tpex(tpex_text())
        self.assertEqual([r["stock_id"] for r in rows], ["006201", "9951"])
        self.assertEqual(rows[1]["values"], {
            "open": 73.50, "high": 73.90, "low": 72.90, "close": 73.20,
            "volume": 181739.0, "tick_number": 192.0,
            "total_price": 13320138.0, "last_buy": 73.20, "last_sell": 73.30,
        })
        self.assertEqual(report["market"], "tpex")
        self.assertEqual(report["source_rows"], 4)
        self.assertEqual(report["selected_rows"], 2)
        self.assertEqual(report["skipped_rows"], 2)
        self.assertEqual(report["sections"], [
            {"name": "ordinary", "source_rows": 4, "selected_rows": 2},
            {"name": "managed", "source_rows": 0, "selected_rows": 0},
        ])
        json.dumps(report, allow_nan=False)

    def test_managed_section_with_data(self):
        text = tpex_text(managed=[tpex_row("5555", "管理股"), tpex_row("6666")])
        rows, report = self.tpex(text)
        self.assertEqual([r["stock_id"] for r in rows], ["006201", "5555", "9951"])
        self.assertEqual(report["sections"], [
            {"name": "ordinary", "source_rows": 4, "selected_rows": 2},
            {"name": "managed", "source_rows": 2, "selected_rows": 1},
        ])
        self.assertEqual(report["source_rows"], 6)
        self.assertEqual(report["skipped_rows"], 3)

    def test_tpex_rejects_wrapped_code(self):
        self.assertCode("row", self.tpex,
                        tpex_text(ordinary=[tpex_row('="006201"')]))

    def test_stats_3_cells_accepted(self):
        # 3-cell stats records are the shape observed in the real sources.
        rows, _ = self.tpex(tpex_text(stats=TPEX_STATS))
        self.assertEqual(len(rows), 2)

    def test_stats_19_cells_accepted(self):
        # Synthetic only: the 19-cell width comes from task.md and is accepted
        # as a compatible range; no real source is claimed to contain it.
        stats = [r[:2] + [""] * 17 for r in TPEX_STATS]
        rows, _ = self.tpex(tpex_text(stats=stats))
        self.assertEqual(len(rows), 2)


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


class TestDates(Base):
    def twse_title(self, title, date=D):
        return self.twse(twse_text(title=title), date=date)

    def test_twse_leap_day(self):
        rows, report = self.twse_title("113年02月29日 價格指數(臺灣證券交易所)")
        self.assertEqual(report["reported_date"], "2024-02-29")

    def test_twse_mismatch(self):
        for title in ["113年03月29日 價格指數(臺灣證券交易所)",
                      "113年02月28日 價格指數(臺灣證券交易所)",
                      "112年02月28日 價格指數(臺灣證券交易所)"]:
            with self.subTest(title=title):
                self.assertCode("date", self.twse_title, title)

    def test_twse_invalid_calendar_and_roc(self):
        for title in ["112年02月29日 價格指數(臺灣證券交易所)",
                      "113年02月30日 價格指數(臺灣證券交易所)",
                      "113年13月01日 價格指數(臺灣證券交易所)",
                      "113年00月10日 價格指數(臺灣證券交易所)",
                      "0年02月29日 價格指數(臺灣證券交易所)",
                      "000年02月29日 價格指數(臺灣證券交易所)",
                      "013年02月29日 價格指數(臺灣證券交易所)"]:
            with self.subTest(title=title):
                self.assertCode("date", self.twse_title, title)

    def test_twse_malformed_title(self):
        for title in ["0113年02月29日 價格指數(臺灣證券交易所)",
                      "2024年02月29日 價格指數(臺灣證券交易所)",
                      "113年2月29日 價格指數(臺灣證券交易所)",
                      "113年02月9日 價格指數(臺灣證券交易所)",
                      "113年02月29日價格指數(臺灣證券交易所)",
                      "113年02月29日 價格指數(臺灣證券交易所) ",
                      "１１３年02月29日 價格指數(臺灣證券交易所)",
                      "113年02月29日 價格指數"]:
            with self.subTest(title=title):
                self.assertCode("header", self.twse_title, title)

    def test_twse_title_two_cells(self):
        recs = twse_records()
        recs[0] = [TWSE_TITLE, ""]
        self.assertCode("header", self.twse, to_csv(recs))

    def test_twse_other_year(self):
        text = twse_text(title="114年12月31日 價格指數(臺灣證券交易所)")
        _, report = self.twse(text, date=datetime.date(2025, 12, 31))
        self.assertEqual(report["reported_date"], "2025-12-31")

    def test_tpex_dates(self):
        ok = self.tpex(tpex_text(date_line="資料日期:113/02/29"))
        self.assertEqual(ok[1]["reported_date"], "2024-02-29")
        for line in ["資料日期:113/03/29", "資料日期:113/02/28",
                     "資料日期:112/02/29", "資料日期:113/02/30",
                     "資料日期:0/02/29", "資料日期:013/02/29"]:
            with self.subTest(line=line):
                self.assertCode("date", self.tpex, tpex_text(date_line=line))
        for line in ["資料日期:113/2/29", "資料日期：113/02/29",
                     "資料日期:2024/02/29", "資料日期: 113/02/29",
                     "資料日期:113-02-29"]:
            with self.subTest(line=line):
                self.assertCode("header", self.tpex, tpex_text(date_line=line))

    def test_requested_date_type(self):
        for bad in [datetime.datetime(2024, 2, 29), "2024-02-29", None, 20240229]:
            with self.subTest(date=bad):
                self.assertCode("input", parse_prices, twse_text(), "twse", bad, UNIVERSE)
                self.assertCode("input", parse_day, twse_text(), tpex_text(), bad, UNIVERSE)


# ---------------------------------------------------------------------------
# Headers and structure
# ---------------------------------------------------------------------------


class TestHeaders(Base):
    def test_twse_shuffled(self):
        header = list(TWSE_HEADER)
        header[5], header[8] = header[8], header[5]
        self.assertCode("header", self.twse, twse_text(header=header))

    def test_twse_shuffled_first_cell(self):
        header = list(reversed(TWSE_HEADER))
        self.assertCode("header", self.twse, twse_text(header=header))

    def test_twse_extra_missing(self):
        self.assertCode("header", self.twse, twse_text(header=TWSE_HEADER + ["X"]))
        self.assertCode("header", self.twse, twse_text(header=TWSE_HEADER[:-1]))
        self.assertCode("header", self.twse,
                        twse_text(header=TWSE_HEADER[:5] + TWSE_HEADER[6:]))

    def test_twse_duplicate_header(self):
        self.assertCode("header", self.twse,
                        twse_text(preamble=TWSE_PREAMBLE + [TWSE_HEADER]))
        recs = twse_records()
        recs.insert(len(recs) - 6, list(TWSE_HEADER))
        self.assertCode("header", self.twse, to_csv(recs))

    def test_twse_alternate_header(self):
        for first in ["代號", "股票代號"]:
            with self.subTest(first=first):
                alt = [first] + TWSE_HEADER[1:]
                self.assertCode("header", self.twse, twse_text(header=alt))
                self.assertCode("header", self.twse,
                                twse_text(preamble=TWSE_PREAMBLE + [alt]))

    def test_twse_header_missing(self):
        recs = [r for r in twse_records() if r != TWSE_HEADER]
        self.assertCode("header", self.twse, to_csv(recs))

    def test_twse_header_within_512(self):
        filler = [["統計", str(i)] for i in range(510)]  # header at index 511
        rows, _ = self.twse(twse_text(preamble=filler))
        self.assertEqual(len(rows), 2)
        filler.append(["統計", "x"])  # header at index 512
        self.assertCode("header", self.twse, twse_text(preamble=filler))

    def test_twse_preamble_with_unrelated_note(self):
        preamble = [["備註:"], ["某統計說明", ""]] + TWSE_PREAMBLE + [[]]
        rows, report = self.twse(twse_text(preamble=preamble))
        self.assertEqual(report["source_rows"], 4)
        self.assertEqual(len(rows), 2)

    def test_tpex_header_variants(self):
        shuffled = list(TPEX_HEADER)
        shuffled[2], shuffled[4] = shuffled[4], shuffled[2]
        for header in [shuffled, TPEX_HEADER + [""], TPEX_HEADER[:-1],
                       ["股票代號"] + TPEX_HEADER[1:]]:
            with self.subTest(header=len(header)):
                self.assertCode("header", self.tpex, tpex_text(header=header))
                self.assertCode("header", self.tpex,
                                tpex_text(managed_header=header))

    def test_tpex_title(self):
        self.assertCode("header", self.tpex, tpex_text(title="上櫃股票行情"))
        recs = tpex_records()
        recs[0] = [TPEX_TITLE, ""]
        self.assertCode("header", self.tpex, to_csv(recs))

    def test_tpex_extra_managed_section(self):
        managed = [tpex_row("5555"), ["管理股票"], TPEX_HEADER, tpex_row("6666")]
        self.assertCode("header", self.tpex, tpex_text(managed=managed))

    def test_tpex_repeated_header_in_ordinary(self):
        ordinary = default_tpex_rows() + [TPEX_HEADER, tpex_row("7777")]
        self.assertCode("header", self.tpex, tpex_text(ordinary=ordinary))

    def test_tpex_missing_managed_mark(self):
        self.assertCode("header", self.tpex, tpex_text(managed_mark=False))

    def test_tpex_missing_managed_header(self):
        self.assertCode("header", self.tpex, tpex_text(include_managed_header=False))
        self.assertCode("header", self.tpex,
                        tpex_text(managed=[tpex_row("5555")],
                                  include_managed_header=False))

    def test_wrong_market_text(self):
        self.assertCode("header", self.twse, tpex_text())
        self.assertCode("header", self.tpex, twse_text())


# ---------------------------------------------------------------------------
# Body / footer completeness
# ---------------------------------------------------------------------------


class TestCompleteness(Base):
    def test_twse_no_terminator(self):
        self.assertCode("truncated", self.twse, twse_text(terminator=False))

    def test_twse_truncated_body(self):
        full = to_csv(twse_records()[:-7])  # stop inside data rows
        self.assertCode("truncated", self.twse, full)

    def test_twse_incomplete_notes(self):
        for k in range(4):
            with self.subTest(k=k):
                self.assertCode("truncated", self.twse,
                                twse_text(notes=TWSE_NOTES[:k]))

    def test_twse_notes_wrong(self):
        self.assertCode("footer", self.twse, twse_text(notes=list(reversed(TWSE_NOTES))))
        notes = copy.deepcopy(TWSE_NOTES)
        notes[1][1] = "x"
        self.assertCode("footer", self.twse, twse_text(notes=notes))
        notes = copy.deepcopy(TWSE_NOTES)
        notes[2] = notes[2] + [""]
        self.assertCode("footer", self.twse, twse_text(notes=notes))
        notes = copy.deepcopy(TWSE_NOTES)
        notes[3][0] = "本統計資訊不含"
        self.assertCode("footer", self.twse, twse_text(notes=notes))

    def test_twse_one_cell_notes_and_blanks(self):
        notes = [[n[0]] for n in TWSE_NOTES]
        notes.insert(2, [])
        rows, _ = self.twse(twse_text(notes=notes, tail=([], [], [])))
        self.assertEqual(len(rows), 2)
        rows, _ = self.twse(twse_text(tail=()))
        self.assertEqual(len(rows), 2)

    def test_twse_extra_after_notes(self):
        self.assertCode("footer", self.twse,
                        twse_text(notes=TWSE_NOTES + [["額外說明"]]))
        self.assertCode("footer", self.twse,
                        twse_text(tail=([], twse_row("1101"))))

    def test_twse_blank_records_between_rows(self):
        rows_in = [twse_row("2330"), [], [], twse_row("9958"), []]
        rows, report = self.twse(twse_text(rows=rows_in))
        self.assertEqual(report["source_rows"], 2)

    def test_twse_no_data_is_not_holiday_success(self):
        self.assertCode("row", self.twse, twse_text(rows=[]))
        self.assertCode("row", self.twse, twse_text(rows=[[], []]))

    def test_empty_and_minimal_texts(self):
        self.assertCode("truncated", self.twse, "")
        self.assertCode("truncated", self.tpex, "")
        self.assertCode("header", self.twse, to_csv([[TWSE_TITLE]]))
        self.assertCode("truncated", self.tpex, to_csv([[TPEX_TITLE]]))
        self.assertCode("truncated", self.tpex, to_csv([[TPEX_TITLE], [TPEX_DATE]]))

    def test_tpex_truncations(self):
        recs = tpex_records()
        cut_points = {
            "after ordinary": 3 + 4,
            "after managed mark": 3 + 4 + 2,
            "after managed header": 3 + 4 + 3,
        }
        for label, cut in cut_points.items():
            with self.subTest(label=label):
                self.assertCode("truncated", self.tpex, to_csv(recs[:cut]))
        for k in range(4):
            with self.subTest(stats=k):
                self.assertCode("truncated", self.tpex,
                                tpex_text(stats=TPEX_STATS[:k]))

    def test_tpex_missing_note(self):
        self.assertCode("footer", self.tpex, tpex_text(include_note=False))
        recs = tpex_records(include_note=False, stats=[])
        self.assertCode("truncated", self.tpex, to_csv(recs))

    def test_tpex_stats_wrong(self):
        self.assertCode("footer", self.tpex, tpex_text(stats=list(reversed(TPEX_STATS))))
        for value in ["81,6", "-816", "+816", "816.0", "", " 816", "８１６", "1,0000"]:
            with self.subTest(value=value):
                stats = copy.deepcopy(TPEX_STATS)
                stats[0][1] = value
                self.assertCode("footer", self.tpex, tpex_text(stats=stats))
        stats = copy.deepcopy(TPEX_STATS)
        stats[1][2] = "x"
        self.assertCode("footer", self.tpex, tpex_text(stats=stats))
        stats = copy.deepcopy(TPEX_STATS)
        stats[2] = stats[2] + [""]
        self.assertCode("footer", self.tpex, tpex_text(stats=stats))
        stats = copy.deepcopy(TPEX_STATS)
        stats[3] = stats[3][:2]
        self.assertCode("footer", self.tpex, tpex_text(stats=stats))

    def test_tpex_extra_after_stats(self):
        self.assertCode("footer", self.tpex, tpex_text(tail=[TPEX_STATS[0]]))
        self.assertCode("footer", self.tpex,
                        tpex_text(tail=[[], ["管理股票"], TPEX_HEADER]))
        rows, _ = self.tpex(tpex_text(tail=[[], [], []]))
        self.assertEqual(len(rows), 2)

    def test_tpex_no_ordinary_rows(self):
        self.assertCode("row", self.tpex, tpex_text(ordinary=[]))
        self.assertCode("row", self.tpex,
                        tpex_text(ordinary=[], managed=[tpex_row("5555")]))

    def test_tpex_stats_not_compared(self):
        stats = copy.deepcopy(TPEX_STATS)
        stats[0][1] = "1"  # far below actual row count; no comparison is made
        rows, _ = self.tpex(tpex_text(stats=stats))
        self.assertEqual(len(rows), 2)


# ---------------------------------------------------------------------------
# Widths, duplicates, malformed CSV
# ---------------------------------------------------------------------------


class TestRowsAndDuplicates(Base):
    def test_twse_widths(self):
        good = twse_row("9958")
        for bad in [good[:-1], good + [""], good[:-1] + ["x"]]:
            with self.subTest(width=len(bad)):
                self.assertCode("row", self.twse,
                                twse_text(rows=[twse_row("2330"), bad]))

    def test_tpex_widths(self):
        good = tpex_row("9962")
        for bad in [good[:-1], good + [""]]:
            with self.subTest(width=len(bad)):
                self.assertCode("row", self.tpex,
                                tpex_text(ordinary=[tpex_row("9951"), bad]))
                self.assertCode("row", self.tpex,
                                tpex_text(managed=[bad]))

    def test_duplicate_within_twse(self):
        self.assertCode("duplicate", self.twse,
                        twse_text(rows=[twse_row("9958"), twse_row("9958")]))
        self.assertCode("duplicate", self.twse,
                        twse_text(rows=[twse_row('="0050"'), twse_row("0050")]))

    def test_duplicate_within_tpex_sections(self):
        self.assertCode("duplicate", self.tpex,
                        tpex_text(ordinary=[tpex_row("9962"), tpex_row("9962")]))
        self.assertCode("duplicate", self.tpex,
                        tpex_text(managed=[tpex_row("9962")]))

    def test_duplicate_across_markets(self):
        twse = twse_text(rows=[twse_row("2330")])
        tpex = tpex_text(ordinary=[tpex_row("2330")])
        self.assertCode("duplicate", parse_day, twse, tpex, D, ["2330"])
        # Unselected cross-market duplicates are outside the selected scope.
        rows, report = parse_day(twse, tpex, D, ["5555"])
        self.assertEqual(rows, [])
        self.assertEqual(report["selected_rows"], 0)

    def test_malformed_csv(self):
        head = to_csv([[TWSE_TITLE]] + TWSE_PREAMBLE + [TWSE_HEADER])
        tail = to_csv([["備註:"]] + TWSE_NOTES)
        for raw in ['"abc"x,1\r\n', '2330,"台積"電,1\r\n']:
            with self.subTest(raw=raw):
                exc = self.assertCode("format", self.twse, head + raw + tail)
                self.assertIsNone(exc.__context__)
                self.assertIsNone(exc.__cause__)
        self.assertCode("format", self.twse, head + tail + '"unterminated')

    def test_field_size_limit_untouched(self):
        before = csv.field_size_limit()
        self.twse(twse_text())
        self.tpex(tpex_text())
        self.assertEqual(csv.field_size_limit(), before)


# ---------------------------------------------------------------------------
# Numeric rules
# ---------------------------------------------------------------------------


class TestNumeric(Base):
    def one_twse(self, **kw):
        rows, report = self.twse(twse_text(rows=[twse_row("2330", **kw)]))
        return rows[0]["values"], report

    def one_tpex(self, **kw):
        rows, report = self.tpex(tpex_text(ordinary=[tpex_row("9951", **kw)]))
        return rows[0]["values"], report

    def test_twse_missing_marker(self):
        values, report = self.one_twse(close="--", buy="--")
        self.assertTrue(math.isnan(values["close"]))
        self.assertTrue(math.isnan(values["last_buy"]))
        self.assertIsNotNone(values["close"])
        self.assertEqual(report["missing_by_field"]["close"], 1)
        self.assertEqual(report["missing_by_field"]["last_buy"], 1)
        self.assertEqual(report["missing_by_field"]["open"], 0)
        json.dumps(report, allow_nan=False)

    def test_tpex_missing_marker(self):
        values, report = self.one_tpex(open_="---", high="---", low="---",
                                       close="---", sell="---")
        for f in ("open", "high", "low", "close", "last_sell"):
            self.assertTrue(math.isnan(values[f]))
        self.assertEqual(report["missing_by_field"]["last_sell"], 1)
        json.dumps(report, allow_nan=False)

    # Builder keyword for each of the six price fields (same in both builders).
    PRICE_KW = {"open": "open_", "high": "high", "low": "low", "close": "close",
                "last_buy": "buy", "last_sell": "sell"}
    ASCII_PADS = [(" ", ""), ("", " "), ("\t", ""), ("", "\t"), (" \t", "\t "),
                  ("   ", "  ")]

    def test_ascii_padded_markers_accepted(self):
        # Revised rule: outer ASCII space/tab are stripped before marker
        # recognition (the real TPEX sources contain ' ---').
        for market, marker, one in (("twse", "--", self.one_twse),
                                    ("tpex", "---", self.one_tpex)):
            for field, kw in self.PRICE_KW.items():
                for left, right in self.ASCII_PADS:
                    token = left + marker + right
                    with self.subTest(market=market, field=field, token=token):
                        values, report = one(**{kw: token})
                        self.assertTrue(math.isnan(values[field]))
                        self.assertEqual(report["missing_by_field"][field], 1)
                        for other in FIELD_NAMES:
                            if other != field:
                                self.assertFalse(math.isnan(values[other]))
                                self.assertEqual(
                                    report["missing_by_field"][other], 0)
                        json.dumps(report, allow_nan=False)

    def test_tpex_real_leading_space_marker_row(self):
        # Shape of missing-marker-findings.json: '---' mixed with ' ---'.
        text = tpex_text(ordinary=[
            tpex_row("9951", close=" ---", open_="---", high="---", low="---",
                     buy=" ---", sell="---"),
            tpex_row("9962"),
        ])
        rows, report = self.tpex(text)
        for f in self.PRICE_KW:
            self.assertTrue(math.isnan(rows[0]["values"][f]))
            self.assertEqual(report["missing_by_field"][f], 1)
        self.assertEqual(rows[0]["values"]["volume"], 63521.0)
        # The source hash is still computed from the original, unstripped text.
        self.assertEqual(report["source_text_sha256"], sha(text.encode("utf-8")))
        stripped_text = tpex_text(ordinary=[
            tpex_row("9951", close="---", open_="---", high="---", low="---",
                     buy="---", sell="---"),
            tpex_row("9962"),
        ])
        s_rows, s_report = self.tpex(stripped_text)
        self.assertEqual(s_report["missing_by_field"], report["missing_by_field"])
        self.assertNotEqual(s_report["source_text_sha256"],
                            report["source_text_sha256"])

    def test_padded_marker_length_limit_checked_first(self):
        # The 64-char limit applies to the raw cell, before stripping.
        values, _ = self.one_tpex(close=" " * 61 + "---")
        self.assertTrue(math.isnan(values["close"]))
        self.assertCode("numeric", self.one_tpex, close=" " * 62 + "---")
        values, _ = self.one_twse(close="\t" * 62 + "--")
        self.assertTrue(math.isnan(values["close"]))
        self.assertCode("numeric", self.one_twse, close="\t" * 63 + "--")

    def test_wrong_or_unknown_markers(self):
        for bad in ["---", " ---", "-", "----", " ---- ", "- -", "", " ", "\t",
                    " \t ", "X", "N/A", "除息"]:
            with self.subTest(twse=bad):
                self.assertCode("numeric", self.one_twse, close=bad)
        for bad in ["--", " --", "-- ", "-", "----", " ----", "- --", "", " ",
                    "\t", "X"]:
            with self.subTest(tpex=bad):
                self.assertCode("numeric", self.one_tpex, close=bad)

    def test_unicode_or_control_padded_markers_rejected(self):
        pads = ["　", "\xa0", " ", "﻿", "\x0b", "\x0c", "\x1f",
                "\r", "\n", "\x85"]
        for market, marker, one in (("twse", "--", self.one_twse),
                                    ("tpex", "---", self.one_tpex)):
            for field, kw in self.PRICE_KW.items():
                for pad in pads:
                    for token in (pad + marker, marker + pad, " " + pad + marker):
                        with self.subTest(market=market, field=field,
                                          token=repr(token)):
                            self.assertCode("numeric", one, **{kw: token})

    def test_marker_not_allowed_for_counts(self):
        for kw in [{"volume": "--"}, {"ticks": "--"}, {"total": "--"}]:
            with self.subTest(**kw):
                self.assertCode("numeric", self.one_twse, **kw)
        for kw in [{"volume": "---"}, {"ticks": "---"}, {"total": "---"}]:
            with self.subTest(**kw):
                self.assertCode("numeric", self.one_tpex, **kw)

    def test_padded_marker_not_allowed_for_counts(self):
        for market, marker, one in (("twse", "--", self.one_twse),
                                    ("tpex", "---", self.one_tpex)):
            for kw in ("volume", "ticks", "total"):
                for left, right in self.ASCII_PADS:
                    token = left + marker + right
                    with self.subTest(market=market, kw=kw, token=repr(token)):
                        self.assertCode("numeric", one, **{kw: token})

    def test_valid_numbers(self):
        cases = {
            "1,234,567.5": 1234567.5, "123": 123.0, "007.10": 7.1,
            "+1.5": 1.5, " 12.5\t": 12.5, "\t12 ": 12.0, "0": 0.0,
            "1,000": 1000.0,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                values, _ = self.one_twse(close=text)
                self.assertEqual(values["close"], expected)

    def test_signed_zero(self):
        for text in ["-0", "-0.00", "+0", "-0,000"]:
            with self.subTest(text=text):
                values, _ = self.one_twse(close=text)
                self.assertEqual(values["close"], 0.0)
        values, _ = self.one_twse(close="-0")
        self.assertEqual(math.copysign(1.0, values["close"]), -1.0)
        values, _ = self.one_twse(volume="-0")
        self.assertEqual(values["volume"], 0.0)

    def test_invalid_numbers(self):
        for bad in ["-0.01", "-1", "1,23", "1234,567", ",123", "1,,234",
                    "1,234,", "1.2.3", ".5", "5.", "1e3", "1E3", "nan", "NaN",
                    "inf", "-inf", "Infinity", "0x10", "12 .5", "1_000",
                    "　12.5", "\xa012.5", "１２", "12\n", "++1", "--1"]:
            with self.subTest(bad=bad):
                self.assertCode("numeric", self.one_twse, close=bad)

    def test_numeric_length(self):
        self.assertCode("numeric", self.one_twse, total="1" * 65)
        values, _ = self.one_twse(total="1" * 30 + "." + "0" * 33)
        self.assertTrue(math.isfinite(values["total_price"]))

    def test_count_precision(self):
        values, _ = self.one_twse(volume="12.0", ticks="7.000")
        self.assertEqual(values["volume"], 12.0)
        self.assertEqual(values["tick_number"], 7.0)
        values, _ = self.one_twse(volume="9007199254740992",
                                  ticks="9,007,199,254,740,992")
        self.assertEqual(values["volume"], float(2 ** 53))
        self.assertEqual(values["tick_number"], float(2 ** 53))
        for kw in [{"volume": "12.5"}, {"ticks": "1.01"},
                   {"volume": "9007199254740993"},
                   {"ticks": "9,007,199,254,740,993"},
                   {"volume": "9007199254740992.5"}]:
            with self.subTest(**kw):
                self.assertCode("numeric", self.one_twse, **kw)

    def test_total_price_decimals(self):
        values, _ = self.one_tpex(total="12,345.67")
        self.assertEqual(values["total_price"], 12345.67)

    def test_unselected_numeric_skipped(self):
        bad = twse_row("9958", volume="garbage", close="", ticks="-5", total="1e9")
        rows, report = self.twse(twse_text(rows=[twse_row("2330"), bad]))
        self.assertEqual([r["stock_id"] for r in rows], ["2330"])
        self.assertEqual(report["skipped_rows"], 1)
        self.assertIs(report["skipped_rows_numeric_validated"], False)
        self.assertEqual(report["numeric_scope"], "selected_universe_only")
        # The same row selected must fail.
        self.assertCode("numeric", self.twse,
                        twse_text(rows=[twse_row("2330"), bad]), ["9958"])

    def test_unselected_still_structurally_checked(self):
        self.assertCode("row", self.twse,
                        twse_text(rows=[twse_row("2330"), twse_row("9958")[:-1]]))
        self.assertCode("row", self.tpex,
                        tpex_text(ordinary=[tpex_row("9951"), tpex_row("bad!")]))

    def test_no_universe_match(self):
        rows, report = self.twse(twse_text(), universe=["1111"])
        self.assertEqual(rows, [])
        self.assertEqual(report["selected_rows"], 0)
        self.assertEqual(report["skipped_rows"], report["source_rows"])
        self.assertIs(report["no_universe_match"], True)


# ---------------------------------------------------------------------------
# Ordering, purity, hashes, newlines
# ---------------------------------------------------------------------------


class TestDeterminism(Base):
    def test_row_permutation(self):
        base_rows, base_report = self.twse(twse_text())
        perm_rows, perm_report = self.twse(twse_text(rows=list(reversed(default_twse_rows()))))
        self.assertEqual(base_rows, perm_rows)
        for key in base_report:
            if key != "source_text_sha256":
                self.assertEqual(base_report[key], perm_report[key])
        t_rows, _ = self.tpex(tpex_text())
        t_perm, _ = self.tpex(tpex_text(ordinary=list(reversed(default_tpex_rows()))))
        self.assertEqual(t_rows, t_perm)

    def test_inputs_untouched_and_new_objects(self):
        universe = list(UNIVERSE)
        snapshot = list(universe)
        text = twse_text()
        text_copy = str(text)
        rows1, report1 = self.twse(text, universe=universe)
        rows2, report2 = self.twse(text, universe=universe)
        self.assertEqual(universe, snapshot)
        self.assertEqual(text, text_copy)
        self.assertEqual(rows1, rows2)
        self.assertIsNot(rows1, rows2)
        self.assertIsNot(rows1[0]["values"], rows2[0]["values"])
        rows1[0]["values"]["close"] = -1.0
        rows3, _ = self.twse(text, universe=tuple(universe))
        self.assertEqual(rows3, rows2)

    def test_source_hash_and_bom(self):
        text = twse_text()
        _, report = self.twse(text)
        self.assertEqual(report["source_text_sha256"], sha(text.encode("utf-8")))
        self.assertIs(report["source_bom_present"], False)
        bom_rows, bom_report = self.twse("﻿" + text)
        self.assertEqual(bom_report["source_text_sha256"],
                         sha(("﻿" + text).encode("utf-8")))
        self.assertNotEqual(bom_report["source_text_sha256"], report["source_text_sha256"])
        self.assertIs(bom_report["source_bom_present"], True)
        self.assertEqual(bom_rows, self.twse(text)[0])
        self.assertCode("header", self.twse, "﻿﻿" + text)
        self.tpex("﻿" + tpex_text())

    def test_universe_hash(self):
        expected = sha(json.dumps(sorted(UNIVERSE), ensure_ascii=True,
                                  separators=(",", ":")).encode())
        _, r1 = self.twse(twse_text(), universe=UNIVERSE)
        _, r2 = self.twse(twse_text(), universe=tuple(reversed(UNIVERSE)))
        self.assertEqual(r1["universe_sha256"], expected)
        self.assertEqual(r2["universe_sha256"], expected)
        _, r3 = self.twse(twse_text(), universe=["0050"])
        self.assertNotEqual(r3["universe_sha256"], expected)

    def test_newlines(self):
        crlf = self.twse(twse_text(newline="\r\n"))[0]
        lf = self.twse(twse_text(newline="\n"))[0]
        self.assertEqual(crlf, lf)
        mixed = twse_text(newline="\r\n")
        mixed = mixed.replace("\r\n", "\n", 3)
        self.assertEqual(self.twse(mixed)[0], crlf)
        self.assertEqual(self.tpex(tpex_text(newline="\n"))[0],
                         self.tpex(tpex_text())[0])


# ---------------------------------------------------------------------------
# Errors never echo input
# ---------------------------------------------------------------------------


class TestErrorHygiene(Base):
    # Lowercase so it can never be a valid stock code.
    TOKEN = "qzSecretTokenQz"

    def check_clean(self, exc):
        rendered = str(exc) + repr(exc.args) + exc.message
        self.assertNotIn(self.TOKEN, rendered)
        self.assertNotIn("台積電", rendered)
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)

    def test_no_echo(self):
        cases = [
            ("row", twse_text(rows=[twse_row(self.TOKEN, "台積電")])),
            ("numeric", twse_text(rows=[twse_row("2330", "台積電", close=self.TOKEN)])),
            ("header", twse_text(title=self.TOKEN)),
            ("footer", twse_text(notes=TWSE_NOTES + [[self.TOKEN]])),
            ("format", twse_text() + '"' + self.TOKEN + '"x'),
            ("date", twse_text(title="113年02月30日 價格指數(臺灣證券交易所)")),
        ]
        for code, text in cases:
            with self.subTest(code=code):
                exc = self.assertCode(code, self.twse, text)
                self.check_clean(exc)
        exc = self.assertCode("input", self.twse, self.TOKEN + "\ud800")
        self.check_clean(exc)
        exc = self.assertCode("input", self.twse, twse_text(), [self.TOKEN])
        self.check_clean(exc)

    def test_parse_error_shape(self):
        exc = ParseError("row", "x")
        self.assertIsInstance(exc, ValueError)
        self.assertEqual(exc.code, "row")
        for code in ("input", "limit", "format", "header", "date", "row",
                     "numeric", "duplicate", "truncated", "footer"):
            self.assertIn(code, quotes.ERROR_CODES)


# ---------------------------------------------------------------------------
# Types and limits
# ---------------------------------------------------------------------------


class StrSub(str):
    pass


class TestTypesAndLimits(Base):
    def test_market(self):
        for bad in ["TWSE", "otc", " twse", b"twse", None, StrSub("twse")]:
            with self.subTest(market=bad):
                self.assertCode("input", parse_prices, twse_text(), bad, D, UNIVERSE)

    def test_universe(self):
        bad_universes = [
            [], (), set(["0050"]), "0050", None, ["0050", "0050"], [50], ["50"],
            ["0050 "], ["００５０"], ["1234567890123"], ["00A0"], ["0050\n"],
            [StrSub("0050")], {"0050": 1},
        ]
        for bad in bad_universes:
            with self.subTest(universe=repr(bad)):
                self.assertCode("input", parse_prices, twse_text(), "twse", D, bad)
        self.assertCode("limit", parse_prices, twse_text(), "twse", D,
                        ["%06d" % i for i in range(10001)])
        rows, report = parse_prices(twse_text(), "twse", D,
                                    ["%04d" % i for i in range(10000)])
        self.assertEqual(report["universe_size"], 10000)
        self.assertEqual([r["stock_id"] for r in rows], ["0050", "2330", "9958"])

    def test_text_types(self):
        for bad in [None, b"abc", bytearray(b"abc"), StrSub(twse_text()), 1]:
            with self.subTest(text=type(bad).__name__):
                self.assertCode("input", parse_prices, bad, "twse", D, UNIVERSE)
        self.assertCode("input", self.twse, twse_text() + "\x00")
        self.assertCode("input", self.twse, "\ud800" + twse_text())

    def test_text_size(self):
        limit = 8 * 1024 * 1024
        self.assertCode("limit", self.twse, "a" * (limit + 1))
        self.assertCode("limit", self.twse, "價" * (limit // 3 + 1))

    def test_record_limits(self):
        self.assertCode("limit", self.twse, "\n" * 25001)
        wide = TWSE_PREAMBLE + [["x"] * 33]
        self.assertCode("limit", self.twse, twse_text(preamble=wide))
        long_cell = TWSE_PREAMBLE + [["y" * 513]]
        self.assertCode("limit", self.twse, twse_text(preamble=long_cell))
        ok_cell = TWSE_PREAMBLE + [["y" * 512], ["x"] * 32]
        self.assertEqual(len(self.twse(twse_text(preamble=ok_cell))[0]), 2)


# ---------------------------------------------------------------------------
# TWSE preamble CSV compatibility rule (csv-compat-findings.json)
# ---------------------------------------------------------------------------

# Independent copies of the two real literal physical lines (without CR/LF).
COMPAT_L1 = '""漲跌價差"為當日收盤價與前一日收盤價比較。",'
COMPAT_L2 = '""無比價"含前一日無收盤價、當日除權、除息、新上市、恢復交易者。",'
COMPAT_CELLS = {
    COMPAT_L1: ['"漲跌價差"為當日收盤價與前一日收盤價比較。', ""],
    COMPAT_L2: ['"無比價"含前一日無收盤價、當日除權、除息、新上市、恢復交易者。', ""],
}


def raw_lines(lines, newline):
    return "".join(line + newline for line in lines)


def compat_twse(pre=(COMPAT_L1, COMPAT_L2), in_rows=(), in_footer=(),
                newline="\r\n"):
    """TWSE text with raw physical lines spliced in at three positions.

    With all three tuples empty the result equals ``twse_text(newline=...)``.
    """
    rows = default_twse_rows()
    text = to_csv([[TWSE_TITLE]] + TWSE_PREAMBLE, newline)
    text += raw_lines(pre, newline)
    text += to_csv([TWSE_HEADER] + rows[:2], newline)
    text += raw_lines(in_rows, newline)
    text += to_csv(rows[2:] + [["備註:"]], newline)
    text += raw_lines(in_footer, newline)
    text += to_csv(TWSE_NOTES + [[]], newline)
    return text


class TestTwseCompatNoteLines(Base):
    def test_builder_baseline(self):
        self.assertEqual(compat_twse(pre=()), twse_text())

    def test_profile_literals(self):
        self.assertEqual(set(quotes.TWSE_COMPAT_NOTE_LINES), {COMPAT_L1, COMPAT_L2})
        for literal, normalized in quotes.TWSE_COMPAT_NOTE_LINES.items():
            with self.subTest(literal=literal):
                with self.assertRaises(csv.Error):
                    list(csv.reader(io.StringIO(literal), strict=True))
                parsed = list(csv.reader(io.StringIO(normalized), strict=True))
                self.assertEqual(parsed, [COMPAT_CELLS[literal]])

    def test_real_literal_lines_accepted(self):
        base_rows, base_report = self.twse(twse_text())
        self.assertEqual(base_report["csv_compat_normalized_lines"], 0)
        for newline in ("\r\n", "\n"):
            with self.subTest(newline=repr(newline)):
                rows, report = self.twse(compat_twse(newline=newline))
                self.assertEqual(rows, base_rows)
                self.assertEqual(report["csv_compat_normalized_lines"], 2)
                self.assertEqual(report["source_rows"], 4)
        # Not tied to fixed positions: other records may sit between them,
        # either one alone is accepted, and order is not fixed.
        for pre, count in [((COMPAT_L1, "某說明,", COMPAT_L2), 2),
                           ((COMPAT_L2,), 1), ((COMPAT_L2, COMPAT_L1), 2)]:
            with self.subTest(pre=len(pre), count=count):
                rows, report = self.twse(compat_twse(pre=pre))
                self.assertEqual(rows, base_rows)
                self.assertEqual(report["csv_compat_normalized_lines"], count)

    def test_source_hash_uses_original_text(self):
        text = "﻿" + compat_twse()
        rows, report = self.twse(text)
        self.assertEqual(report["source_text_sha256"], sha(text.encode("utf-8")))
        self.assertIs(report["source_bom_present"], True)
        normalized = text
        for literal, legal in quotes.TWSE_COMPAT_NOTE_LINES.items():
            normalized = normalized.replace(literal, legal)
        n_rows, n_report = self.twse(normalized)
        self.assertEqual(n_rows, rows)
        self.assertEqual(n_report["csv_compat_normalized_lines"], 0)
        self.assertNotEqual(n_report["source_text_sha256"],
                            report["source_text_sha256"])

    def test_near_literal_variants_rejected(self):
        variants = [
            COMPAT_L1[:-1], COMPAT_L1 + ",", COMPAT_L1 + " ", COMPAT_L1 + "　",
            COMPAT_L1.replace("前一日", "前二日"),
            COMPAT_L1.replace("漲跌價差", "漲跌價格"),
            COMPAT_L1.replace("。", "."),
            COMPAT_L1.replace('""漲', '"漲'),
            '"' + COMPAT_L1,
            COMPAT_L1 + COMPAT_L2,
            COMPAT_L2[:-1],
            COMPAT_L2.replace("恢復交易者", "恢復交易"),
            COMPAT_L2.replace("、", ","),
        ]
        for bad in variants:
            with self.subTest(bad=bad):
                self.assertCode("format", self.twse, compat_twse(pre=(bad,)))
                self.assertCode("format", self.twse,
                                compat_twse(pre=(COMPAT_L1, COMPAT_L2, bad)))

    def test_repeated_literal_rejected(self):
        self.assertCode("format", self.twse, compat_twse(pre=(COMPAT_L1, COMPAT_L1)))
        self.assertCode("format", self.twse,
                        compat_twse(pre=(COMPAT_L1, COMPAT_L2, COMPAT_L2)))

    def test_after_header_rejected(self):
        for line in (COMPAT_L1, COMPAT_L2):
            with self.subTest(line=line):
                self.assertCode("format", self.twse,
                                compat_twse(pre=(), in_rows=(line,)))
                self.assertCode("format", self.twse,
                                compat_twse(pre=(), in_footer=(line,)))
                self.assertCode("format", self.twse,
                                compat_twse(in_rows=(line,)))

    def test_tpex_not_applicable(self):
        base = tpex_records()
        for line in (COMPAT_L1, COMPAT_L2):
            with self.subTest(line=line):
                text = to_csv(base[:1]) + line + "\r\n" + to_csv(base[1:])
                self.assertCode("format", self.tpex, text)
                text = to_csv(base[:-4]) + line + "\r\n" + to_csv(base[-4:])
                self.assertCode("format", self.tpex, text)
        _, report = self.tpex(tpex_text())
        self.assertEqual(report["csv_compat_normalized_lines"], 0)

    def test_quoted_continuation_not_rewritten(self):
        # End to end: the literal as a quoted-field continuation line is not
        # normalised, so strict parsing rejects it.
        self.assertCode("format", self.twse,
                        compat_twse(pre=('"多行說明', COMPAT_L1, '",')))
        # Iterator level: only the first line pulled after begin_record() is
        # eligible; continuation lines are returned untouched.
        legal = quotes.TWSE_COMPAT_NOTE_LINES[COMPAT_L1]
        it = quotes._CompatLines('"多行說明\r\n' + COMPAT_L1 + "\r\n", True)
        it.begin_record()
        self.assertEqual(next(it), '"多行說明\r\n')
        self.assertEqual(next(it), COMPAT_L1 + "\r\n")
        self.assertEqual(it.normalized, 0)
        it = quotes._CompatLines(COMPAT_L1 + "\n", True)
        self.assertEqual(next(it), COMPAT_L1 + "\n")  # no begin_record()
        it = quotes._CompatLines(COMPAT_L1 + "\n", False)
        it.begin_record()
        self.assertEqual(next(it), COMPAT_L1 + "\n")  # disabled
        it = quotes._CompatLines(COMPAT_L1 + "\n", True)
        it.begin_record()
        self.assertEqual(next(it), legal + "\n")
        self.assertEqual(it.normalized, 1)
        # A legal quoted multiline record before the literals does not stop
        # the next record-start line from being eligible.
        rows, report = self.twse(compat_twse(pre=('"多行', '說明",', COMPAT_L1,
                                                  COMPAT_L2)))
        self.assertEqual(report["csv_compat_normalized_lines"], 2)
        self.assertEqual(rows, self.twse(twse_text())[0])

    def test_legal_reserialization_accepted(self):
        base_rows = self.twse(twse_text())[0]
        # Already-legal CSV forms of the notes need no compat rule.
        rows, report = self.twse(
            compat_twse(pre=tuple(quotes.TWSE_COMPAT_NOTE_LINES.values())))
        self.assertEqual(rows, base_rows)
        self.assertEqual(report["csv_compat_normalized_lines"], 0)
        # Non-strict read + csv.writer re-serialisation (as in the
        # independent acceptance check) is legal CSV and accepted.
        recs = list(csv.reader(io.StringIO(compat_twse(), newline="")))
        rows, report = self.twse(to_csv(recs))
        self.assertEqual(rows, base_rows)
        self.assertEqual(report["csv_compat_normalized_lines"], 0)


# ---------------------------------------------------------------------------
# parse_day
# ---------------------------------------------------------------------------


class TestParseDay(Base):
    def test_combined(self):
        twse, tpex = twse_text(), tpex_text(managed=[tpex_row("5555")])
        rows, report = parse_day(twse, tpex, D, UNIVERSE)
        self.assertEqual([r["stock_id"] for r in rows],
                         ["0050", "006201", "2330", "5555", "9951"])
        self.assertEqual(report["schema"], "quote-day-profile/1")
        self.assertEqual(report["requested_date"], "2024-02-29")
        self.assertEqual(report["selected_rows"], 5)
        self.assertIs(report["historical_availability_verified"], False)
        self.assertEqual(report["market_reports"]["twse"],
                         parse_prices(twse, "twse", D, UNIVERSE)[1])
        self.assertEqual(report["market_reports"]["tpex"],
                         parse_prices(tpex, "tpex", D, UNIVERSE)[1])
        json.dumps(report, allow_nan=False)

    def test_all_or_nothing(self):
        good_twse, good_tpex = twse_text(), tpex_text()
        self.assertCode("truncated", parse_day, good_twse,
                        tpex_text(stats=TPEX_STATS[:2]), D, UNIVERSE)
        self.assertCode("truncated", parse_day,
                        twse_text(terminator=False), good_tpex, D, UNIVERSE)
        self.assertCode("header", parse_day, good_tpex, good_twse, D, UNIVERSE)
        self.assertCode("date", parse_day, good_twse,
                        tpex_text(date_line="資料日期:113/02/28"), D, UNIVERSE)

    def test_day_input_validation(self):
        self.assertCode("input", parse_day, twse_text(), tpex_text(), D, [])
        self.assertCode("input", parse_day, None, tpex_text(), D, UNIVERSE)

    def test_day_with_missing_values_json_safe(self):
        twse = twse_text(rows=[twse_row("2330", close="--")])
        rows, report = parse_day(twse, tpex_text(), D, UNIVERSE)
        self.assertTrue(math.isnan(rows[1]["values"]["close"]))
        self.assertEqual(report["market_reports"]["twse"]["missing_by_field"]["close"], 1)
        json.dumps(report, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
