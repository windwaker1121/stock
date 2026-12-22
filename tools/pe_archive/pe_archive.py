#!/usr/bin/env python3
"""Offline PE archive audit (stdlib only, read-only on inputs).

python pe_archive.py ARCHIVE_CSV PRICES_CSV UNIVERSE_CSV OUT
"""
import base64
import csv
import json
import math
import os
import pickletools
import re
import sys
from datetime import date

csv.field_size_limit(8 * 1024 * 1024)

DATE_MIN = date(2023, 12, 15)
DATE_MAX = date(2026, 9, 4)

STRING_OPS = {"BINUNICODE", "SHORT_BINUNICODE", "BINUNICODE8"}
HARMLESS_OPS = {"PROTO", "FRAME", "MEMOIZE", "BINPUT", "LONG_BINPUT"}
SOURCE_MARKERS = {"", "-", "--", "n/a", "nan"}
DB_NULL_TOKENS = {"", "\\N", "NaN", "nan"}


class ArchiveError(Exception):
    """Fatal input problem (whole run fails closed)."""


class ResponseError(Exception):
    """One response is untrusted and is skipped entirely."""


# ---------------------------------------------------------------- pickle

def decode_payload(b64text):
    """base64 -> pickle bytes -> str, without ever unpickling."""
    try:
        raw = base64.b64decode(b64text.strip(), validate=True)
    except Exception as exc:
        raise ResponseError("bad base64: %s" % exc)
    strings = []
    stop_end = None
    try:
        for op, arg, pos in pickletools.genops(raw):
            if stop_end is not None:
                raise ResponseError("opcode after STOP")
            name = op.name
            if name in STRING_OPS:
                if not isinstance(arg, str):
                    raise ResponseError("non-str literal")
                strings.append(arg)
            elif name == "STOP":
                stop_end = pos + 1
            elif name not in HARMLESS_OPS:
                raise ResponseError("forbidden opcode %s" % name)
    except ResponseError:
        raise
    except Exception as exc:
        raise ResponseError("malformed pickle: %s" % exc)
    if stop_end is None:
        raise ResponseError("missing STOP")
    if stop_end != len(raw):
        raise ResponseError("extra bytes after STOP")
    if len(strings) != 1:
        raise ResponseError("expected exactly one string literal")
    return strings[0]


# ---------------------------------------------------------------- values

def classify_source(text):
    """-> (kind, text); kind in num / marker / unknown."""
    t = (text or "").strip()
    if t.lower() in SOURCE_MARKERS:
        return "marker", t
    try:
        v = float(t.replace(",", ""))
    except ValueError:
        return "unknown", t
    if math.isnan(v) or math.isinf(v) or v <= 0:
        return "marker", t
    return "num", t.replace(",", "")


def classify_db(text):
    """-> (kind, value); kind in missing / num / nonnumeric."""
    t = (text or "").strip()
    if t in DB_NULL_TOKENS:
        return "missing", None
    try:
        v = float(t)
    except ValueError:
        return "nonnumeric", t
    if math.isnan(v):
        return "missing", None
    if math.isinf(v):
        return "nonnumeric", t
    return "num", v


def _key(kind, text):
    if kind == "num":
        return ("num", float(text))
    if kind == "marker":
        return ("marker",)
    return ("unknown", text)


# ---------------------------------------------------------------- parsing

def _roc_to_date(y, m, d):
    try:
        return date(int(y) + 1911, int(m), int(d))
    except ValueError:
        raise ResponseError("invalid embedded date")


def _rows(text):
    lines = text.lstrip("﻿").splitlines()
    return lines, list(csv.reader(lines))


def parse_twse(text, expected, universe):
    lines, rows = _rows(text)
    first = next((l for l in lines if l.strip()), "")
    m = re.search(r"(\d{2,3})年(\d{1,2})月(\d{1,2})日", first)
    if not m:
        raise ResponseError("TWSE title date missing")
    if _roc_to_date(*m.groups()) != expected:
        raise ResponseError("TWSE embedded date mismatch")
    return _extract(rows, "證券代號", "本益比", universe)


def parse_tpex(text, expected, universe):
    lines, rows = _rows(text)
    found = None
    for l in lines[:10]:
        m = re.search(r"資料日期\s*[:：]\s*(\d{2,3})/(\d{1,2})/(\d{1,2})", l)
        if m:
            found = m
            break
    if not found:
        raise ResponseError("TPEX data date missing")
    if _roc_to_date(*found.groups()) != expected:
        raise ResponseError("TPEX embedded date mismatch")
    return _extract(rows, "股票代號", "本益比", universe)


def _extract(rows, code_name, pe_name, universe):
    """-> {code: (kind, text)}, or kind 'conflict' for duplicates that disagree."""
    out = {}
    ci = pi = None
    for row in rows:
        cells = [c.strip() for c in row]
        if ci is None:
            if code_name in cells and pe_name in cells:
                ci, pi = cells.index(code_name), cells.index(pe_name)
            continue
        if len(cells) <= max(ci, pi):
            continue
        code = cells[ci]
        if code not in universe:
            continue
        kind, val = classify_source(cells[pi])
        if code in out:
            old = out[code]
            if old[0] == "conflict" or _key(*old) != _key(kind, val):
                out[code] = ("conflict", "")
        else:
            out[code] = (kind, val)
    if ci is None:
        raise ResponseError("header not found")
    return out


def load_universe(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        text = f.read()
    codes = [c.strip() for c in text.replace("\n", ",").split(",") if c.strip()]
    for c in codes:
        if not re.fullmatch(r"\d{4}", c):
            raise ArchiveError("bad universe code: %r" % c)
    return set(codes)


def load_archive(path, universe):
    """-> (sources, stats). sources: {iso: {code: (kind, text, market)}}."""
    sources = {}
    seen = set()
    stats = {"archive_rows": 0, "done_t": 0, "done_f": 0, "rejected_responses": []}
    with open(path, encoding="utf-8", newline="") as f:
        for lineno, row in enumerate(csv.reader(f), 1):
            if not row:
                continue
            if len(row) != 4:
                raise ArchiveError("line %d: expected 4 columns" % lineno)
            ds, done, twse, tpex = row
            try:
                d = date.fromisoformat(ds.strip())
            except ValueError:
                raise ArchiveError("line %d: bad date %r" % (lineno, ds))
            if not (DATE_MIN <= d <= DATE_MAX):
                raise ArchiveError("line %d: date %s out of range" % (lineno, d))
            if d in seen:
                raise ArchiveError("line %d: duplicate date %s" % (lineno, d))
            seen.add(d)
            stats["archive_rows"] += 1
            done = done.strip()
            if done == "f":
                stats["done_f"] += 1
                continue
            if done != "t":
                raise ArchiveError("line %d: bad done flag %r" % (lineno, done))
            stats["done_t"] += 1
            merged = {}
            for market, payload, parser in (("TWSE", twse, parse_twse),
                                            ("TPEX", tpex, parse_tpex)):
                try:
                    found = parser(decode_payload(payload), d, universe)
                except ResponseError as exc:
                    stats["rejected_responses"].append(
                        {"date": d.isoformat(), "market": market, "reason": str(exc)})
                    continue
                for code, (kind, val) in found.items():
                    if code in merged:
                        old = merged[code]
                        if old[0] == "conflict" or kind == "conflict" or \
                                _key(old[0], old[1]) != _key(kind, val):
                            merged[code] = ("conflict", "", old[2])
                    else:
                        merged[code] = (kind, val, market)
            sources[d.isoformat()] = merged
    return sources, stats


# ---------------------------------------------------------------- audit

COVERAGE_KEYS = ("candidate", "match", "mismatch", "db_nonnumeric_preserved",
                 "source_marker", "source_nonnumeric", "conflict", "no_source")


def audit(archive_path, prices_path, universe_path, out_dir):
    universe = load_universe(universe_path)
    sources, stats = load_archive(archive_path, universe)
    os.makedirs(out_dir, exist_ok=False)
    cand_path = os.path.join(out_dir, "candidates.csv")
    mis_path = os.path.join(out_dir, "mismatches.csv")
    sum_path = os.path.join(out_dir, "summary.json")
    coverage = {k: 0 for k in COVERAGE_KEYS}
    scanned = 0
    joined = set()
    seen = set()
    try:
        with open(cand_path, "w", encoding="utf-8", newline="") as cf, \
                open(mis_path, "w", encoding="utf-8", newline="") as mf, \
                open(prices_path, encoding="utf-8-sig", newline="") as pf:
            cw, mw = csv.writer(cf), csv.writer(mf)
            cw.writerow(["stock_id", "date", "old_pe", "source_pe", "market"])
            mw.writerow(["stock_id", "date", "db_pe", "source_pe", "market"])
            reader = csv.DictReader(pf)
            if not reader.fieldnames or not {"stock_id", "date", "pe"} <= set(reader.fieldnames):
                raise ArchiveError("prices csv missing stock_id/date/pe columns")
            for row in reader:
                sid = (row.get("stock_id") or "").strip()
                ds = (row.get("date") or "").strip()
                if sid not in universe:
                    continue
                try:
                    d = date.fromisoformat(ds)
                except ValueError:
                    continue
                if not (DATE_MIN <= d <= DATE_MAX):
                    continue
                if (sid, ds) in seen:
                    raise ArchiveError("duplicate price row %s %s" % (sid, ds))
                seen.add((sid, ds))
                scanned += 1
                raw_pe = row.get("pe") or ""
                src = sources.get(ds, {}).get(sid)
                if src is None:
                    coverage["no_source"] += 1
                    continue
                joined.add((sid, ds))
                kind, text, market = src
                if kind == "conflict":
                    coverage["conflict"] += 1
                elif kind == "marker":
                    coverage["source_marker"] += 1
                elif kind == "unknown":
                    coverage["source_nonnumeric"] += 1
                else:
                    dk, dv = classify_db(raw_pe)
                    if dk == "missing":
                        coverage["candidate"] += 1
                        cw.writerow([sid, ds, raw_pe, text, market])
                    elif dk == "nonnumeric":
                        coverage["db_nonnumeric_preserved"] += 1
                    elif abs(dv - float(text)) < 0.005 + 1e-9:
                        coverage["match"] += 1
                    else:
                        coverage["mismatch"] += 1
                        mw.writerow([sid, ds, raw_pe, text, market])
        total_src = sum(1 for ds in sources for c in sources[ds])
        summary = {
            "archive_rows": stats["archive_rows"],
            "done_t": stats["done_t"],
            "done_f_ignored": stats["done_f"],
            "rejected_responses": stats["rejected_responses"],
            "universe_size": len(universe),
            "price_rows_scanned": scanned,
            "candidates": coverage["candidate"],
            "mismatches": coverage["mismatch"],
            "coverage": dict(coverage, no_trading_row=total_src - len(joined)),
        }
        with open(sum_path, "w", encoding="utf-8") as sf:
            json.dump(summary, sf, ensure_ascii=False, indent=2)
    except BaseException:
        for p in (cand_path, mis_path, sum_path):
            if os.path.exists(p):
                os.remove(p)
        try:
            os.rmdir(out_dir)
        except OSError:
            pass
        raise
    return summary


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 4:
        print("usage: python pe_archive.py ARCHIVE_CSV PRICES_CSV UNIVERSE_CSV OUT",
              file=sys.stderr)
        return 2
    try:
        audit(*argv)
    except (ArchiveError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
