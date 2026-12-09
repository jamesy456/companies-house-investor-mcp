"""Extract shareholders from Companies House confirmation statements (CS01), annual returns (AR01),
incorporation forms (IN01) and SH01 forms.

Scanned and mixed-layout filings are read with tesseract: word boxes (TSV output) are
rebuilt into visual lines, so two-column layouts ("Shareholding N:" labels in one column,
values in another) and attached shareholding-summary tables (name column + shares column)
survive OCR. Safety rule throughout: a filing we can only half read returns no holdings,
never a partial or unverified list.
"""
from __future__ import annotations

import csv
import glob
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .holders import visible_filed_holdings
from .normalise import classify, normalise_name

# Page footers. The loose form also catches OCR'd variants ("Electronical1y", split lines).
_FOOTER = re.compile(r"^.*(?:filed document for Company Number|Electronically filed document).*$", re.I | re.M)
_HOLDING = re.compile(
    r"Shareholding\s+(\d+)\s*:\s*(?:[\d,]+\s+transferred\s+on\s+\d{4}-\d{2}-\d{2}\s+)*([\d,]+)\s+(.+?)\s+shares\s+held\s+as\s+at\s+the\s+date\s+of\s+this\s+confirmation\s+statement\s*"
    r"Name\s*:\s*(.*?)(?=\n?Shareholding\s+\d+\s*:|\n?Confirmation\s+Statement\b|\n?Authorisation\b|\Z)",
    re.S | re.I,
)
_TOTAL_LABEL = r"\bTotal\s+number\s+of\s+shares\b"
_TOTAL = re.compile(rf"{_TOTAL_LABEL}\s*:\s*(\d[\d,]*)", re.I)
_CS01_TOTAL_LINE = re.compile(_TOTAL_LABEL, re.I)
_TRADED_5PCT = re.compile(
    r"\bshareholders?\b[^:\d]{0,75}?\bat\s+least\s+5\s*(?:%|per\s*cent\b)"
    r"[^:\d]{0,110}?\b(?:for|of|in)\s+(?:a\s+)?traded\s+compan(?:y|ies)\b", re.I,
)
_NO_QUALIFYING_HOLDERS = re.compile(
    r"\bno\s+(?:shareholders?|holders?|members?|persons?)\s+(?:who\s+)?(?:has\s+|have\s+)?"
    r"(?:(?:met|meet|meets)\s+(?:the\s+)?5\s*(?:%|per\s*cent)\s*threshold\b"
    r"|(?:held|holds?|holding|owns?|owned|with|of)\s+at\s+least\s+5\s*(?:%|per\s*cent\b)"
    r"|(?:(?:held|holds?|holding|owns?|owned|with|of)\s+)?5\s*(?:%|per\s*cent)\s+or\s+(?:more|above|greater)\b)", re.I,
)
_EMPTY_DISCLOSURE_QUALIFIER = re.compile(r"\b(?:other\s+than|except|attached|schedule|enclosed|listed)\b", re.I)
_SENTENCE_END = re.compile(r"\.(?!\d)|[!?]")
EMPTY_TRADED_DISCLOSURE = "The filing states that no holder met the 5% threshold."
_LABEL = re.compile(r"Shareholding\s+\d+\s*:")
# Annual returns (AR01) use the same layout with "...held as at the date of this return". OCR'd AR01s misread the
# label digit ("Shareholding vi - 85 ...") and split "Total number" / "of shares" over two lines.
_AR01_HOLDING = re.compile(
    r"Shareholding\s+(\S{1,4}?)\s*[:\-]\s*(?:[\d,]+\s+transferred\s+on\s+\d{4}-\d{2}-\d{2}\s+)*([\d,]+)\s+(.+?)\s+shares\s+held\s+as\s+at\s+the\s+date\s+of\s+this\s+return\s*"
    r"Name\s*:\s*(.*?)(?=\n?Shareholding\s+\S{1,4}?\s*[:\-]|\n?Authorisation\b|\n?Statement\s+of\s+Capital\b|\n?End\s+of\s+Electronically|\Z)",
    re.S | re.I,
)
_AR01_TOTAL_LINE = re.compile(rf"{_TOTAL_LABEL}|\bTotal\s+number\b(?=\s*(?::|\d))", re.I)
_AR01_TOTAL = re.compile(rf"(?:{_AR01_TOTAL_LINE.pattern})\s*:?\s*(\d[\d,]*)", re.I)
_AR01_LABEL = re.compile(r"Shareholding\s+\S{1,4}?\s*[:\-]")
_SH01_ALLOTTEE = re.compile(r"Name of allottee\s*:?\s*(.+?)\s+(?:Number allotted|Number of shares)\s*:?\s*([\d,]+)", re.I | re.S)


@dataclass
class Holding:
    raw_name: str
    name: str
    normalised: str
    entity_type: str
    share_class: str
    shares: int
    full_name: Optional[str] = None  # retained internally when the display name is shortened


@dataclass
class Extraction:
    holdings: list = field(default_factory=list)
    total_shares: Optional[int] = None
    unparsed: int = 0     # shareholdings skipped because their layout was not understood
    ceased: int = 0       # holders listed with 0 shares held (transferred out), not returned
    method: str = "none"  # text | ocr | llm | vision | none
    note: str = ""
    transient: bool = False  # the read failed for a reason that may not repeat (OCR out of time, callback error): do not cache as "no list"
    ocr_pages: int = 0       # pages actually rendered for OCR/vision (0 when the text layer was used)
    partial: bool = False    # a shareholder list was found but not every row could be read or it does not reconcile
    filed_totals_present: bool = False
    traded_5pct: bool = False
    ocr_budget_blocked: bool = False
    omitted_holdings: bool = False  # a class or attachment explicitly left out of the parsed schedule
    resource_limited: bool = False

    def to_dict(self, *, include_individuals: bool = True, include_trusts: bool = True):
        out = asdict(self)
        out.pop("filed_totals_present")
        out.pop("ocr_budget_blocked")
        out.pop("omitted_holdings")
        out.pop("resource_limited")
        out["holdings"] = visible_filed_holdings(out["holdings"], include_individuals, include_trusts)
        for holding in out["holdings"]:
            holding.pop("full_name", None)
        return out


_ACTING = re.compile(r"\b(?:ACTING\s+(?:AS|FOR|ON\s+BEHALF\s+OF)|AS\s+(?:GENERAL\s+PARTNER|MANAGER|NOMINEE|TRUSTEE|CUSTODIAN)\s+(?:OF|FOR)|ON\s+BEHALF\s+OF)\b", re.I)
_DUTCH_STREET = r"[^\W\d_]*(?:straat|gracht|laan|weg|plein|kade|dreef|singel|markt|steeg|hof|wal|pad|boulevard|baan|dijk)"
_HOUSE_NUMBER = r"\d{1,5}(?:[-–]\d{1,5})?[A-Z]?\b"
_DUTCH_COUNTRY = re.compile(r"\bNETHERLANDS[.,]?$", re.I)
_DUTCH_REGISTERED_ADDRESS = re.compile(
    rf"(?P<name>.+\s(?:B\.?V\.?|N\.?V\.?))[\s,]+"
    rf"(?:{_DUTCH_STREET}\s+{_HOUSE_NUMBER}|{_HOUSE_NUMBER}\s+{_DUTCH_STREET})[\s,]+"
    r"[1-9]\d{3}\s*[A-Z]{2}\b[\s,]+[^\d]+?\b(?:THE\s+)?NETHERLANDS[.,]?", re.I,
)


def _int(s: str) -> int:
    return int(s.replace(",", ""))


def parse_cs01_text(text: str, *, traded_5pct: bool = False) -> Extraction:
    """Parse the text of a CS01 PDF. Pure function, no I/O."""
    return _parse_list_text(text, _HOLDING, _TOTAL, _CS01_TOTAL_LINE, _LABEL,
                            traded_5pct=traded_5pct or bool(_TRADED_5PCT.search(text)))


def parse_ar01_text(text: str) -> Extraction:
    """Parse the text of an annual return (AR01) with a full shareholder list. Pure function, no I/O.

    Same safety rules as parse_cs01_text: a half-read list returns no holdings, 0-share holders count as ceased,
    and only a single distinct, fully readable total is trusted."""
    return _parse_list_text(text, _AR01_HOLDING, _AR01_TOTAL, _AR01_TOTAL_LINE, _AR01_LABEL)


def _parse_list_text(text: str, holding_re, total_re, total_line_re, label_re, *, traded_5pct: bool = False) -> Extraction:
    clean = _FOOTER.sub("", text)
    totals = total_re.findall(clean)
    total_lines = len(total_line_re.findall(clean))
    # Repeated totals agree only when every total line is readable and has the same value.
    distinct_totals = {_int(total) for total in totals}
    ex = Extraction(total_shares=distinct_totals.pop() if total_lines == len(totals) and len(distinct_totals) == 1 else None,
                    filed_totals_present=total_lines > 0, traded_5pct=traded_5pct)
    idx = clean.lower().find("full details of shareholders")
    section = clean[max(idx, 0):]
    for _n, shares, cls, names in holding_re.findall(section):
        if re.search(r"transferred\s+on", cls):
            ex.unparsed += 1  # a layout we do not understand: do not guess the share count
            continue
        if _int(shares) == 0:
            # "N transferred on DATE ... 0 shares held": a past holder who no longer holds anything.
            ex.ceased += 1
            continue
        lines = [l.strip() for l in names.strip().splitlines() if l.strip()]
        raw = " ".join(lines)
        first = lines[0] if lines else raw
        if traded_5pct and _DUTCH_COUNTRY.search(raw) and not _ACTING.search(raw):
            address = _DUTCH_REGISTERED_ADDRESS.fullmatch(raw)
            raw = first = address["name"] if address else raw
        display = raw if len(raw) <= 160 else raw[:157] + "..."
        key_src = raw if _ACTING.search(raw) else first  # "X acting as general partner of FUND A" and "... FUND B" are different holders
        ex.holdings.append(Holding(display, first, normalise_name(key_src), classify(raw), cls.strip(), _int(shares),
                                   full_name=raw if display != raw else None))
    labelled = len(label_re.findall(section)) - ex.ceased
    held = sum(h.shares for h in ex.holdings)
    why = ""
    if ex.holdings or labelled > 0:
        # Every labelled row must be a holding or a ceased (0-share) row, and the rows must add up to a reliable total.
        if labelled != len(ex.holdings) or ex.unparsed:
            why = f"{len(ex.holdings)} of {labelled} shareholdings recognised"
        elif ex.total_shares is not None and held > ex.total_shares:
            why = f"holdings sum to {held:,}, more than the filed total {ex.total_shares:,} (a misread)"
        elif ex.total_shares is not None and held != ex.total_shares and not traded_5pct:
            # Every labelled row was read but they do not add up to the filed total: keep the rows, flag them, and let
            # the history walk prefer an older list that reconciles (it falls back to this one, labelled, if none does).
            ex.note = f"holdings sum to {held:,}, not the filed total {ex.total_shares:,}; list may be incomplete"
    if why:
        ex.note = f"partial parse: {why}; not returning a list that may be incomplete"
        ex.holdings, ex.partial = [], True
    if ex.holdings:
        ex.method = "text"
    elif traded_5pct and not ex.note and not labelled and not ex.ceased and _empty_threshold_statement(section):
        ex.method, ex.note = "text", EMPTY_TRADED_DISCLOSURE
    elif ex.note:
        pass
    elif ex.ceased:
        ex.note = f"only past holders listed ({ex.ceased} with 0 shares held)"
    elif "shareholder" not in clean.lower():
        ex.note = "no shareholder list in this document (for example a statement with no updates)"
    else:
        ex.note = "shareholder section present but format not recognised"
    return ex


def _empty_threshold_statement(section: str) -> bool:
    match = _NO_QUALIFYING_HOLDERS.search(section)
    if not match:
        return False
    before, after = section[:match.start()], section[match.end():]
    sentence = _SENTENCE_END.split(before)[-1] + _SENTENCE_END.split(after, maxsplit=1)[0]
    return not (_EMPTY_DISCLOSURE_QUALIFIER.search(sentence) or _SUMMARY_HEAD.search(after))


_IN01_SECTION = re.compile(r"Initial\s+Shareholdings|Subscribers?\b", re.I)
_IN01_END = re.compile(r"\n\s*(?:Statement\s+of\s+Capital|Authorisation|Statement\s+of\s+Compliance)\b", re.I)
_IN01_ROW = re.compile(r"Name\s*:\s*([^\n]+?)\s*\n(?:(?!Name\s*:)[^\n]*\n){0,6}?[^\n]*?"
                       r"(?:Number\s+of\s+shares|Shares)(?:\s+(?:held|allotted|taken))?\s*:\s*([\d,]+)", re.I)
_IN01_CLASS = re.compile(r"Class\s+of\s+shares?\s*:\s*([^\n]+)", re.I)


def parse_in01_text(text: str) -> Extraction:
    """Parse the initial shareholdings (subscribers) of an incorporation form. Pure function, no I/O.

    The layout is unverified, so this is strict: rows are accepted only when their shares add up exactly to the
    single statement-of-capital total. Anything else returns no holdings, never a partial list."""
    bad = Extraction(note="incorporation form layout not recognised")
    clean = _FOOTER.sub("", text)
    totals = sorted({_int(m) for m in _TOTAL.findall(clean)})  # the same total read twice (text layer + OCR) is one total
    m = _IN01_SECTION.search(clean)
    if not m or len(totals) != 1:
        return bad
    section = clean[m.end():]
    end = _IN01_END.search(section)
    if end:
        section = section[:end.start()]
    rows = _IN01_ROW.findall(section)
    if not rows and not re.search(r"Name\s*:", section, re.I):
        return _parse_in01_table(clean, totals[0]) or bad
    if not rows or len(rows) != len(re.findall(r"Name\s*:", section, re.I)):
        return bad
    cm = _IN01_CLASS.search(section)
    cls = cm.group(1).strip() if cm else ""
    holdings = []
    for name, shares in rows:
        n = " ".join(name.split())
        if not n or _int(shares) <= 0:
            return bad
        holdings.append(Holding(n, n, normalise_name(n), classify(n), cls, _int(shares)))
    if sum(h.shares for h in holdings) != totals[0]:
        return bad
    return Extraction(holdings=holdings, total_shares=totals[0], method="text")


_IN01_TABLE_HEAD = re.compile(r"^(?=.*\bName\b)(?=.*Class\s+of\s+shares?)(?=.*Number\s+of\s+shares?).*$", re.I | re.M)
_IN01_TABLE_ROW = re.compile(r"^(.+?)\s+([\d,]+)$")
_IN01_TABLE_END = re.compile(r"^(?:Statement\s+of\s+Capital|Authorisation|Statement\s+of\s+Compliance|Total\b|Currency\b)", re.I)
# Words that make up share class names ("A ORDINARY", "SERIES SEED PREFERRED"); the class is the trailing run of these.
_CLASS_WORDS = {"ORDINARY", "PREFERENCE", "PREFERRED", "DEFERRED", "REDEEMABLE", "CUMULATIVE", "CONVERTIBLE", "PARTICIPATING",
                "NON-VOTING", "VOTING", "GROWTH", "SEED", "SERIES", "INVESTOR", "FOUNDER", "MANAGEMENT", "SHARES", "SHARE",
                "A", "B", "C", "D", "E", "A1", "B1"}


def _parse_in01_table(clean: str, total: int) -> Optional[Extraction]:
    """Subscriber table: heading, a header line (Name / Class of shares / Number of shares), then
    `<NAME> <CLASS> <INTEGER>` rows. Strict: any row that does not parse, or a sum that misses the total, => None."""
    m = _IN01_SECTION.search(clean)
    head = _IN01_TABLE_HEAD.search(clean, m.end()) if m else None
    if not head:
        return None
    holdings = []
    for line in clean[head.end():].splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        if _IN01_TABLE_END.match(line):
            break
        rm = _IN01_TABLE_ROW.match(line)
        if not rm:
            return None
        words = rm.group(1).split()
        k = len(words)
        while k > 1 and words[k - 1].upper() in _CLASS_WORDS:
            k -= 1
        if k == len(words):  # no recognised class word: the class is the last word
            k -= 1
        name, cls, shares = " ".join(words[:k]), " ".join(words[k:]), _int(rm.group(2))
        if not name or not cls or shares <= 0:
            return None
        holdings.append(Holding(name, name, normalise_name(name), classify(name), cls, shares))
    if not holdings or sum(h.shares for h in holdings) != total:
        return None
    return Extraction(holdings=holdings, total_shares=total, method="text")


def parse_sh01_text(text: str) -> Extraction:
    ex = Extraction()
    for name, shares in _SH01_ALLOTTEE.findall(text):
        n = " ".join(name.split())
        ex.holdings.append(Holding(n, n, normalise_name(n), classify(n), "", _int(shares)))
    if ex.holdings:
        ex.method = "text"
    else:
        ex.note = "no allottee table recognised in SH01"
    return ex


# --- shareholding summary schedules -----------------------------------------------------
# Some paper-filed CS01s attach a schedule ("SHAREHOLDING SUMMARY - <date>"): per class a
# two-column table of holder name and share count, class totals, sometimes a class whose
# details are "on enclosed CD", and a grand total. Reconstructed OCR lines keep each row
# together ("ALEXANDER BREWER 16,140,637"), so a line-based state machine can read it.

_SUMMARY_HEAD = re.compile(r"SHAREHOLDING\s+SUMMARY", re.I)
_SUMMARY_CAPITAL = re.compile(r"^[ \t]*Statement\s+of\s+Capital\b", re.I | re.M)
_SUM_COLHDR = re.compile(r"#\s*of\b.*?Shares\.?$", re.I)  # column header, sometimes sharing the class-heading line
_SUM_CLASS = re.compile(r"^([A-Za-z][A-Za-z0-9 &'.()\-]*?)\s+Shares\.?$", re.I)
_SUM_TOTAL = re.compile(r"^Total\s+(.+?)\s*Shares\.?\s*[:\-]?\s*([\d,]+)\.?$", re.I)
_SUM_EXTERNAL = re.compile(r"^Details\s+on\s+enclosed\s+CD\s*[:\-]?\s*([\d,]+)\.?$", re.I)
_SUM_ROW = re.compile(r"^(.+?)\s+([\d,]{1,15})\.?$")
_SUM_NUM = re.compile(r"^([\d,]+)\.?$")
_SUM_SKIP = re.compile(r"[/\\]")  # lawyer footer references like URDP/RM/386720/75/UK
_SUM_DATE = re.compile(r"^[-\u2013\u2014]?\s*\d{1,2}\s+(JANUARY|FEBRUARY|MARCH|APRIL|MAY|JUNE|JULY|AUGUST|SEPTEMBER|OCTOBER|NOVEMBER|DECEMBER)\s+\d{4}$", re.I)


def parse_summary_text(text: str) -> Extraction:
    """Parse an attached shareholding-summary schedule. Pure function, no I/O.

    Verified, not best-effort: every printed class total must equal the sum of its parsed
    rows, and the printed grand total must equal all class totals plus shares held outside
    the document. Any mismatch, or any table line that does not parse cleanly, returns no
    holdings rather than a half-read or possibly misread list.
    """
    ex = Extraction()
    m = _SUMMARY_HEAD.search(text)
    if not m:
        ex.note = "no shareholding summary schedule in this document"
        return ex
    classes = []  # each: {name, rows: [(name, shares)], declared, external}
    cur = None
    pending = ""  # wrapped name fragment waiting for its share count
    grand = None
    anomalies = 0
    for line in _FOOTER.sub("", text[m.end():]).splitlines():
        line = " ".join(line.split())
        if _SUMMARY_CAPITAL.match(line):
            break
        if not line or grand is not None:
            continue  # nothing collectible after the grand total row
        line = _SUM_COLHDR.sub("", line).strip()
        if not line or _SUMMARY_HEAD.search(line) or _SUM_SKIP.search(line) or _SUM_DATE.match(line):
            continue
        tm = _SUM_TOTAL.match(line)
        if tm:  # "Total Ordinary A Shares 43,804,443"
            if pending or cur is None or cur["declared"] is not None or normalise_name(tm.group(1)) != normalise_name(cur["name"]):
                anomalies += 1
            else:
                cur["declared"] = _int(tm.group(2))
            pending = ""
            continue
        em = _SUM_EXTERNAL.match(line)
        if em:  # "Details on enclosed CD 14,592,223": the class list is not in this document
            if cur is None:
                anomalies += 1
            else:
                cur["external"] = _int(em.group(1))
            continue
        nm = _SUM_NUM.match(line)
        if nm:  # a bare number: the first one after a class's rows is that class's total, the next is the grand total
            if pending:
                anomalies += 1
                pending = ""
            elif cur is not None and cur["rows"] and cur["declared"] is None:
                cur["declared"] = _int(nm.group(1))
            else:
                grand = _int(nm.group(1))
            continue
        cm = _SUM_CLASS.match(line)
        if cm and not cm.group(1).strip().lower().startswith("total"):
            if pending:
                anomalies += 1
                pending = ""
            cur = {"name": cm.group(1).strip(), "rows": [], "declared": None, "external": None}
            classes.append(cur)
            continue
        rm = _SUM_ROW.match(line)
        if rm and re.search(r"[A-Za-z]", rm.group(1)):
            if rm.group(1).strip().lower().startswith("total"):
                # A grand total the class-total patterns above did not catch ("Total Shares 150").
                # Never let it become a holder row; verify it against the class totals below.
                if pending:
                    anomalies += 1
                    pending = ""
                elif grand is not None:
                    anomalies += 1
                else:
                    grand = _int(rm.group(2))
                continue
            if cur is None:
                anomalies += 1
            else:
                # A long name wraps: "Hartfield Trustees and Peter Quill (as trustees of WPP-SJ" then
                # "Quill) 14,285". Name-only lines wait in `pending` and join the next numbered row.
                name = (pending + " " + rm.group(1).strip()) if pending else rm.group(1).strip()
                pending = ""
                cur["rows"].append((name, _int(rm.group(2))))
            continue
        if re.search(r"[A-Za-z]", line):
            if cur is not None and cur["declared"] is None:
                pending = (pending + " " + line).strip()
            # anything else is schedule prose we can ignore
    if pending:
        anomalies += 1  # the schedule ends with a name whose share count never came
    if anomalies:
        ex.note = f"shareholding summary not trusted: {anomalies} table lines did not parse cleanly"
        return ex
    notes = []
    for c in classes:
        if c["external"] is not None and not c["rows"]:
            notes.append(f"{c['name'] if re.search(r'(?i)shares?$', c['name'].strip()) else c['name'] + ' shares'} ({c['external']:,}) are not listed in this document (the filing says the details are on a disc sent with it)")
            continue
        if c["external"] is not None:
            ex.note = f"shareholding summary not trusted: {c['name']} mixes listed rows with 'details on enclosed CD'"
            return ex
        rows_sum = sum(n for _, n in c["rows"])
        if c["declared"] is not None and rows_sum != c["declared"]:
            ex.note = (f"shareholding summary not trusted: parsed {c['name']} rows sum to {rows_sum:,} "
                       f"but the schedule prints {c['declared']:,}")
            return ex
        c["declared"] = rows_sum if c["declared"] is None else c["declared"]
        for raw, n in c["rows"]:
            ex.holdings.append(Holding(raw, raw, normalise_name(raw), classify(raw), c["name"], n))
    if not ex.holdings:
        ex.note = "shareholding summary found but no holder rows recognised"
        return ex
    if grand is not None:
        accounted = sum((c["declared"] or 0) + (c["external"] or 0) for c in classes)
        if accounted != grand:
            ex.holdings = []
            ex.note = (f"shareholding summary not trusted: class totals sum to {accounted:,} "
                       f"but the schedule prints a grand total of {grand:,}")
            return ex
    ex.total_shares = grand
    ex.method = "text"
    ex.note = "; ".join(notes)
    ex.omitted_holdings = bool(notes)
    return ex


def _env_num(name: str, default, cast=float):
    """Read a numeric env var; a missing, blank or malformed value falls back to the default."""
    try:
        v = cast(os.environ.get(name, "").strip())
        return v if v > 0 and v != float("inf") and v == v else default
    except ValueError:
        return default


PDF_MAX_PAGES = _env_num("CH_INVESTORS_PDF_MAX_PAGES", 60, int)
PDF_TEXT_BUDGET_SECONDS = _env_num("CH_INVESTORS_PDF_TEXT_BUDGET_SECONDS", 60.0)
OCR_MAX_PAGES = _env_num("CH_INVESTORS_OCR_MAX_PAGES", 12, int)
OCR_BUDGET_SECONDS = _env_num("CH_INVESTORS_OCR_BUDGET_SECONDS", 90.0)
OCR_DPI = _env_num("CH_INVESTORS_OCR_DPI", 300, int)
OCR_MAX_RASTER_PIXELS = _env_num("CH_INVESTORS_OCR_MAX_RASTER_PIXELS", 10_000_000, int)
OCR_MAX_IMAGE_BYTES = _env_num("CH_INVESTORS_OCR_MAX_IMAGE_BYTES", 16 * 1024 * 1024, int)
_OCR_MAX_TOTAL_IMAGE_BYTES = 64 * 1024 * 1024
_PDF_WORKER = Path(__file__).with_name("pdf_worker.py").resolve()


class PDFResourceLimit(ValueError):
    """The document exceeded a local extraction limit."""


def _run_pdf_worker(data: bytes, timeout: float, *options: str) -> list:
    # A deadline around a thread would leave the parser running after the request returns.
    with subprocess.Popen([sys.executable, "-IB", str(_PDF_WORKER), str(PDF_MAX_PAGES), *options],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as worker:
        try:
            output, _ = worker.communicate(input=data, timeout=timeout)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.communicate()
            raise
    if worker.returncode == 2:
        raise PDFResourceLimit(f"PDF too large: text extraction limit is {PDF_MAX_PAGES} pages or 8 MiB of text")
    if worker.returncode == 3:
        raise PDFResourceLimit("PDF too large for the text extraction memory limit")
    if worker.returncode:
        raise ValueError("could not read this PDF")
    return json.loads(output)


def _read_pdf_pages(data: bytes) -> list:
    try:
        return _run_pdf_worker(data, PDF_TEXT_BUDGET_SECONDS)
    except subprocess.TimeoutExpired:
        raise PDFResourceLimit(f"PDF too large to extract text within {PDF_TEXT_BUDGET_SECONDS:g} seconds") from None


def pdf_text(data: bytes) -> str:
    return "\n".join(text for text, _has_images in _read_pdf_pages(data))


def _lines_from_tsv(tsv: str) -> list:
    """Rebuild visual lines from tesseract TSV word boxes.

    Plain OCR reads a two-column layout block by block (every label, then every value);
    grouping words by vertical position instead keeps each table row on one line, so
    "Shareholding 2:" meets "500 ORDINARY shares held ..." again.
    """
    words = []
    for row in csv.reader(io.StringIO(tsv), delimiter="\t"):
        if len(row) != 12 or row[0] != "5":  # level 5 = word
            continue
        text = row[11].strip()
        if not text:
            continue
        try:
            top, left, height = int(row[7]), int(row[6]), int(row[9])
        except ValueError:
            continue
        words.append((top, left, height, text))
    words.sort()
    lines = []  # each: [[(left, text), ...], band_bottom]
    for top, left, height, text in words:
        if lines and top <= lines[-1][1]:
            lines[-1][0].append((left, text))
            lines[-1][1] = max(lines[-1][1], top + max(int(height * 0.6), 4))
        else:
            lines.append([[(left, text)], top + max(int(height * 0.6), 4)])
    return [" ".join(t for _l, t in sorted(ws)) for ws, _band in lines]


def _tsv_lines(png: str, timeout: float) -> list:
    # errors="replace": when tesseract fails it can echo raw image bytes into its messages; that must mean "no OCR", not a crash
    r = subprocess.run(["tesseract", png, "stdout", "--psm", "3", "tsv"],
                       capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    return _lines_from_tsv(r.stdout)


def ocr_text(data: bytes) -> str:
    return _ocr(data)[0]


def _ocr_available() -> bool:
    return os.environ.get("CH_INVESTORS_OCR") != "0" and bool(shutil.which("tesseract") and shutil.which("pdftoppm"))


_LAST_OCR = threading.local()  # pages, rendered images and per-page text from the last real OCR call


def _ocr_time_left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise PDFResourceLimit(f"PDF too large to process within the {OCR_BUDGET_SECONDS:g}-second OCR budget")
    return left


def _read_image(path: str, remaining: int) -> bytes:
    limit = min(OCR_MAX_IMAGE_BYTES, remaining)
    if os.path.getsize(path) > limit:
        raise PDFResourceLimit("PDF too large: rendered images exceed the OCR image-size limit")
    with open(path, "rb") as fh:
        image = fh.read(limit + 1)
    if len(image) > limit:
        raise PDFResourceLimit("PDF too large: rendered images exceed the OCR image-size limit")
    return image


def _raster_sizes(data: bytes, deadline: float) -> list:
    try:
        return _run_pdf_worker(data, _ocr_time_left(deadline), "--sizes")
    except PDFResourceLimit:
        raise
    except ValueError:
        raise PDFResourceLimit("PDF page dimensions could not be verified for safe rendering") from None


def _render(pdf: str, prefix: str, sizes: list, first: int, last: int, dpi: int, deadline: float) -> list:
    """Validate the requested pages before rendering and bound each Poppler output slice."""
    max_side = min(OCR_MAX_RASTER_PIXELS, 2**31 - 1)
    if dpi > 2**31 - 1:
        raise PDFResourceLimit("PDF too large: configured OCR DPI exceeds the renderer limit")
    pages = []
    for page in range(first, min(last, len(sizes)) + 1):
        width, height = (points * dpi / 72 for points in sizes[page - 1])
        if not (0 < width <= max_side and 0 < height <= max_side):
            raise PDFResourceLimit("PDF too large or invalid: page dimensions exceed the OCR raster limit")
        w, h = math.ceil(width), math.ceil(height)
        if w * h > OCR_MAX_RASTER_PIXELS:
            raise PDFResourceLimit(f"PDF too large: page {page} exceeds the {OCR_MAX_RASTER_PIXELS:,}-pixel OCR raster limit")
        pages.append((page, w, h))
    paths = []
    for page, width, height in pages:
        page_prefix = f"{prefix}-{page}"
        args = ["pdftoppm", "-r", str(dpi), "-f", str(page), "-l", str(page),
                "-W", str(width), "-H", str(height), "-png", pdf, page_prefix]
        subprocess.run(args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=_ocr_time_left(deadline))
        images = glob.glob(f"{glob.escape(page_prefix)}-*.png")
        if not images:
            break
        paths.append(images[0])
    return paths


def _ocr(data: bytes, max_pages: Optional[int] = None, pages: Optional[list] = None,
         until: Optional[Callable[[str], bool]] = None) -> tuple:
    """OCR scanned PDFs with the tesseract and pdftoppm binaries when present. Returns ('', False) if unavailable.

    Pages are rendered at OCR_DPI and read as word boxes rebuilt into visual lines, so
    two-column scans keep their rows. Bounded: at most max_pages (default OCR_MAX_PAGES) pages and
    OCR_BUDGET_SECONDS in total (CH_INVESTORS_OCR_MAX_PAGES / CH_INVESTORS_OCR_BUDGET_SECONDS
    / CH_INVESTORS_OCR_DPI override). Set CH_INVESTORS_OCR=0 to switch it off.
    `pages` (1-based) renders only those pages, one at a time in that order, stopping once `until(text)` is true.
    The pages rendered and their images are left in _LAST_OCR for the caller (page budget, vision fallback).
    """
    _LAST_OCR.stats = None
    if not _ocr_available():
        return "", False
    max_pages = OCR_MAX_PAGES if max_pages is None else max_pages
    if max_pages <= 0:
        return "", False
    texts = {}
    _LAST_OCR.stats = stats = {"pages": 0, "images": [], "texts": texts}
    remaining = _OCR_MAX_TOTAL_IMAGE_BYTES
    deadline = time.monotonic() + OCR_BUDGET_SECONDS
    with tempfile.TemporaryDirectory() as d:
        pdf = f"{d}/in.pdf"
        with open(pdf, "wb") as fh:
            fh.write(data)
        def read(png, key):
            nonlocal remaining
            _ocr_time_left(deadline)
            image = _read_image(png, remaining)
            stats["images"].append(image)
            remaining -= len(image)
            lines = _tsv_lines(png, _ocr_time_left(deadline))
            if lines:
                texts[key] = "\n".join(lines)
            else:  # TSV unsupported or empty page: plain OCR still gets prose
                r = subprocess.run(["tesseract", png, "-"], capture_output=True, encoding="utf-8", errors="replace",
                                   timeout=_ocr_time_left(deadline))
                texts[key] = r.stdout
            _ocr_time_left(deadline)

        def joined():
            return "\n".join(texts[k] for k in sorted(texts))

        try:
            sizes = _raster_sizes(data, deadline)
            if pages is not None:
                for p in pages[:max_pages]:
                    stats["pages"] += 1
                    pngs = _render(pdf, f"{d}/p", sizes, p, p, OCR_DPI, deadline)
                    if not pngs:
                        return joined(), True
                    read(pngs[0], p - 1)
                    if until is not None and until(joined()):
                        break
            else:
                stats["pages"] = max_pages  # charge the attempted render if it times out
                pngs = _render(pdf, f"{d}/p", sizes, 1, max_pages, OCR_DPI, deadline)
                stats["pages"] = len(pngs)
                for i, png in enumerate(pngs):
                    read(png, i)
            _ocr_time_left(deadline)
        except subprocess.TimeoutExpired:
            raise PDFResourceLimit(f"PDF too large to process within the {OCR_BUDGET_SECONDS:g}-second OCR budget") from None
        except (subprocess.CalledProcessError, OSError):
            return joined(), True  # renderer failed: OCR unavailable this time, not aborting the run
        return joined(), False


def _page_images(data: bytes, max_pages: int = OCR_MAX_PAGES) -> list:
    """Render the first pages of a PDF as PNG bytes, for a vision fallback.

    Shareholder schedules can sit several pages in, so this defaults to OCR_MAX_PAGES
    (12), not just the first few pages."""
    if not shutil.which("pdftoppm") or max_pages <= 0:
        return []
    deadline = time.monotonic() + OCR_BUDGET_SECONDS
    with tempfile.TemporaryDirectory() as d:
        pdf = f"{d}/in.pdf"
        with open(pdf, "wb") as fh:
            fh.write(data)
        _LAST_OCR.stats = stats = {"pages": max_pages}
        try:
            sizes = _raster_sizes(data, deadline)
            paths = _render(pdf, f"{d}/p", sizes, 1, max_pages, 200, deadline)
            stats["pages"] = len(paths)
        except subprocess.TimeoutExpired:
            raise PDFResourceLimit(f"PDF too large to process within the {OCR_BUDGET_SECONDS:g}-second OCR budget") from None
        except (subprocess.CalledProcessError, OSError):
            return []
        pages = []
        remaining = _OCR_MAX_TOTAL_IMAGE_BYTES
        for p in paths:
            _ocr_time_left(deadline)
            image = _read_image(p, remaining)
            pages.append(image)
            remaining -= len(image)
        _ocr_time_left(deadline)
        return pages


def _has_unread_page_after_threshold(pages: list, ocr_pages: Optional[dict] = None) -> bool:
    """Check whether a page after the threshold statement could contain unread rows."""
    preceding = ""
    saw_threshold = False
    for i, (text, has_images) in enumerate(pages):
        page_text = text if ocr_pages is None else ocr_pages.get(i, "")
        unread = (ocr_pages is not None and i not in ocr_pages) or (not page_text.strip() and has_images)
        if unread and saw_threshold:
            return True
        if not saw_threshold:
            preceding += "\n" + page_text
            saw_threshold = bool(_NO_QUALIFYING_HOLDERS.search(preceding))
    return False


IN01_TABLE_PAGE = 17  # the subscriber table of a paper IN01 sits around page 17


LLMFallback = Callable[[str], list]          # text -> [{"name":..., "shares":..., "share_class":...}]
VisionFallback = Callable[[list, str], list]  # (page PNG images, best-effort OCR/text) -> same rows


def extract_from_pdf(data: bytes, form: Optional[str] = "CS01", llm_fallback: Optional[LLMFallback] = None,
                     vision_fallback: Optional[VisionFallback] = None, max_ocr_pages: Optional[int] = None) -> Extraction:
    """Text layer first, then OCR, then optional fallback callbacks you supply.

    form: SH01* -> allotment table; AR01 -> annual return list; IN01/NEWINC -> incorporation subscribers;
    anything else (CS01, RP04CS01, None) -> confirmation statement. max_ocr_pages caps the pages OCR'd for this
    document (None = OCR_MAX_PAGES; 0 = skip OCR because the company's OCR page budget is used up).
    llm_fallback receives the best available text; vision_fallback receives page images
    plus that text. Both return [{"name", "shares", "share_class"}] rows. Neither is
    required, and neither runs when the free text/OCR path already read the list.
    If this raises, the pages already OCR'd/rendered are attached to the exception as .ocr_pages,
    so a caller can still charge its page budget.
    """
    used = [0]
    _LAST_OCR.stats = None
    try:
        ex = _extract(data, form, llm_fallback, vision_fallback, max_ocr_pages, used)
    except PDFResourceLimit as e:
        stats = _LAST_OCR.stats
        if stats is not None:
            used[0] = max(used[0], stats["pages"])
        ex = Extraction(note=str(e), transient=True, resource_limited=True)
    except BaseException as e:
        try:
            e.ocr_pages = used[0]
        except Exception:  # noqa: BLE001 - some exception types refuse new attributes
            pass
        raise
    finally:
        _LAST_OCR.stats = None
    ex.ocr_pages = used[0]
    return ex


def _extract(data, form, llm_fallback, vision_fallback, max_ocr_pages, used) -> Extraction:
    f = (form or "CS01").upper()
    if f.startswith("SH01"):
        parse = parse_sh01_text
    elif f.startswith("AR01"):
        parse = parse_ar01_text
    elif f.startswith("IN01") or f.startswith("NEWINC"):
        parse = parse_in01_text
    else:
        parse = parse_cs01_text
    is_cs01 = parse is parse_cs01_text or parse is parse_ar01_text  # both may carry a shareholding summary schedule
    try:
        pdf_pages = _read_pdf_pages(data)
    except PDFResourceLimit:
        raise
    except Exception:  # pdfminer raises several exception types on corrupt files; one bad filing must not abort a run
        return Extraction(method="none", note="could not read this PDF (corrupt or not a PDF file)", transient=True)
    text = "\n".join(page_text for page_text, _has_images in pdf_pages)
    ex = parse(text)
    filed_totals_present = ex.filed_totals_present
    traded_5pct = ex.traded_5pct
    if not ex.holdings and is_cs01:
        s = parse_summary_text(text)
        if s.holdings:
            _apply_schedule_total(s, _schedule_issued(parse, text), traded_5pct)
            return s
    text_has_unread_pages = False
    if ex.note == EMPTY_TRADED_DISCLOSURE:
        text_has_unread_pages = _has_unread_page_after_threshold(pdf_pages)
        if not text_has_unread_pages:
            return ex
        ex.method, ex.note = "none", "shareholder section present but image-only pages were not recognised"
    # OCR when there is no usable text layer, or the layer has a shareholder section/layout we cannot read
    # (a scan with a partial OCR text layer, for example). Genuine no-update statements skip OCR.
    ocr = ""
    images = None  # pages already rendered by OCR, reused by the vision fallback
    is_in01 = parse is parse_in01_text
    retryable = not ex.holdings and ("not recognised" in ex.note or "partial parse" in ex.note)
    want_ocr = not ex.holdings and (len(text.strip()) < 50 or retryable) and parse is not parse_sh01_text
    cap = OCR_MAX_PAGES if max_ocr_pages is None else min(OCR_MAX_PAGES, max(0, int(max_ocr_pages)))
    budget_skip = False
    if want_ocr and cap > 0 and not is_in01 and max_ocr_pages is not None and _ocr_available():
        # Do not start a document the company's page allowance cannot finish: a half-OCR'd list cannot be trusted.
        budget_skip = min(len(pdf_pages), OCR_MAX_PAGES) > cap
    if want_ocr and (cap <= 0 or budget_skip):
        ex.note = "OCR skipped: OCR page budget for this company used up"
        ex.transient = True  # not a genuine "no list": a later run with budget left reads it
        ex.ocr_budget_blocked = max_ocr_pages is not None
    elif want_ocr:
        ocr_capped = False
        if is_in01:
            # Target the subscriber table: image-only pages, nearest to page 17 first; stop when the table parses.
            pages = sorted((i + 1 for i, (t, _) in enumerate(pdf_pages) if not t.strip()),
                           key=lambda p: (abs(p - IN01_TABLE_PAGE), p))
            ocr, ocr_incomplete = _ocr(data, max_pages=cap, pages=pages,
                                       until=lambda t: bool(parse_in01_text(text + "\n" + t).holdings)) if pages else ("", False)
        else:
            ocr, ocr_incomplete = _ocr(data) if cap == OCR_MAX_PAGES else _ocr(data, max_pages=cap)
        stats = getattr(_LAST_OCR, "stats", None)
        if stats is not None:
            used[0], images = stats["pages"], stats["images"]
            if not is_in01:
                ocr_capped = len(pdf_pages) > cap
                ocr_incomplete |= used[0] < len(pdf_pages)
        if ocr_incomplete and not ocr.strip():
            ex.transient = True
        if ocr.strip():
            # IN01: the statement-of-capital total may sit on a text-layer page while the subscriber table is a scan.
            if parse is parse_cs01_text:
                oex = parse_cs01_text(ocr, traded_5pct=traded_5pct)
                traded_5pct = oex.traded_5pct
                if traded_5pct and not oex.filed_totals_present:
                    oex.total_shares = ex.total_shares
            else:
                oex = parse(text + "\n" + ocr) if is_in01 else parse(ocr)
            filed_totals_present |= oex.filed_totals_present
            sex = parse_summary_text(ocr) if is_cs01 and not oex.holdings else None
            summary = sex is not None and bool(sex.holdings)
            if summary:
                _apply_schedule_total(sex, _schedule_issued(parse, text, ocr), traded_5pct)
                filed_totals_present = sex.filed_totals_present
                oex = sex
            if oex.note == EMPTY_TRADED_DISCLOSURE:
                # OCR must not erase qualifiers, rows or an image-only attachment found in the text pass.
                blocked_by_text = (text_has_unread_pages or _LABEL.search(text) or _SUMMARY_HEAD.search(text)
                                   or (_NO_QUALIFYING_HOLDERS.search(text) and not _empty_threshold_statement(text)))
                unread_pages = stats is not None and _has_unread_page_after_threshold(pdf_pages, stats["texts"])
                if not (ocr_incomplete or blocked_by_text or unread_pages):
                    oex.method = "ocr"
                    oex.filed_totals_present = filed_totals_present
                    return oex
                oex.method, oex.note = "none", "empty disclosure not trusted after OCR"
                oex.transient = ocr_incomplete
            if not oex.holdings and sex is not None and "not trusted" in sex.note:
                ex = sex  # a real table we refused to half-read: report that, not the text layer's note
            elif not oex.holdings and oex.partial:
                ex = Extraction(method="none", total_shares=oex.total_shares, partial=True,
                                note=f"{oex.note} (OCR read; not returning a list it may have misread)")
            elif not oex.holdings and oex.note:
                ex = oex
            if oex.holdings:
                verified = True
                got = sum(h.shares for h in oex.holdings)
                # A traded disclosure may omit shares; other lists must reconcile, and schedules already reconcile internally.
                if not summary and oex.total_shares is not None and (got > oex.total_shares if traded_5pct else got != oex.total_shares):
                    verified = False
                    ex = Extraction(method="none", total_shares=oex.total_shares, partial=True,
                                    note=(f"OCR read {len(oex.holdings)} holdings but they sum to {got:,}, not the filed "
                                          f"total {oex.total_shares:,}; not returning a list it may have misread"))
                elif ocr_incomplete and (oex.partial or oex.total_shares is None or got != oex.total_shares):
                    # OCR stopped early: only a list that reconciles to a filed total can be the whole list.
                    verified = False
                    ex = Extraction(method="none", total_shares=oex.total_shares, transient=True,
                                    note="PDF too large for a complete OCR read; the rows do not reconcile to a filed total")
                if verified:
                    oex.method = "ocr"
                    oex.filed_totals_present = filed_totals_present
                    oex.traded_5pct = traded_5pct
                    return oex
                ex.transient = ex.transient or ocr_incomplete
                # a rejected OCR read still falls through to the optional fallback callbacks
        if ocr_capped:
            raise PDFResourceLimit(f"PDF too large for a complete OCR read within the {cap}-page limit")
    ex.filed_totals_present = filed_totals_present
    ex.traded_5pct = traded_5pct
    if not ex.holdings and llm_fallback is not None:
        try:
            rows = llm_fallback(ocr or text)
        except Exception as e:  # noqa: BLE001
            ex.note += f" (llm fallback failed: {type(e).__name__})"
            ex.transient = True
            return ex
        _rows_into(ex, rows, "llm")
    if not ex.holdings and vision_fallback is not None:
        try:
            if cap <= 0 or budget_skip:
                return ex  # OCR page budget used up: no pages may be rendered for a vision read either
            if not images:  # pages OCR already rendered are reused, never rendered twice
                if used[0]:
                    return ex
                if len(pdf_pages) > cap:
                    raise PDFResourceLimit(f"PDF too large for a complete vision read within the {cap}-page limit")
                try:
                    images = _page_images(data) if cap == OCR_MAX_PAGES else _page_images(data, max_pages=cap)
                finally:
                    vision_stats = _LAST_OCR.stats
                    used[0] = min(vision_stats["pages"] if vision_stats else len(images or []), cap)
            rows = vision_fallback(images, ocr or text)
        except PDFResourceLimit:
            raise
        except Exception as e:  # noqa: BLE001
            ex.note += f" (vision fallback failed: {type(e).__name__})"
            ex.transient = True
            return ex
        _rows_into(ex, rows, "vision")
    return ex


def _schedule_issued(parse, *layers):
    # An unlabelled total after the schedule heading may be the schedule's own subtotal.
    total_reads = set()
    for layer in layers:
        heading = _SUMMARY_HEAD.search(layer)
        if heading:
            capital = _SUMMARY_CAPITAL.search(layer, heading.end())
            layer = layer[:heading.start()] + ("\n" + layer[capital.start():] if capital else "")
        parsed = parse(layer)
        if parsed.filed_totals_present:
            total_reads.add(parsed.total_shares)
    return (next(iter(total_reads)) if len(total_reads) == 1 else None), bool(total_reads)


def _apply_schedule_total(schedule, filed, traded_5pct):
    issued, filed_totals_present = filed
    schedule.traded_5pct = traded_5pct
    schedule.filed_totals_present = filed_totals_present
    schedule.total_shares = issued
    held = sum(h.shares for h in schedule.holdings)
    if held != issued:
        schedule.partial = True
        note = ("Schedule rows could not be reconciled to an issued share total." if issued is None else
                f"Schedule rows sum to {held:,}; the filed issued total is {issued:,}.")
        schedule.note = " ".join(filter(None, (schedule.note, note)))


def _rows_into(ex: Extraction, rows, method: str) -> None:
    for r in rows or []:
        try:
            n, shares = str(r.get("name", "")).strip(), int(str(r.get("shares") or 0).replace(",", ""))
        except (AttributeError, ValueError, TypeError):
            continue  # a malformed row from a callback is skipped, not fatal
        if n and shares > 0:
            ex.holdings.append(Holding(n, n, normalise_name(n), classify(n), str(r.get("share_class", "")), shares))
    if ex.holdings:
        ex.method = method
        got = sum(h.shares for h in ex.holdings)
        if ex.total_shares is not None and got != ex.total_shares:
            ex.note = (ex.note + " " if ex.note else "") + (f"UNVERIFIED {method} read: holders sum to {got:,}, "
                                                           f"filed total is {ex.total_shares:,}; counts may be wrong or incomplete")
