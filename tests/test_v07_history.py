"""Stage 2a: history walk (CS01 -> AR01 -> incorporation), document budget, provenance keys, AR01 parsing."""
import datetime
import io
import json
import re

import httpx
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from v07_realfake import RealFixtureCH, real_client, REAL, DOC_HOST

TODAY = datetime.date(2026, 12, 8)
DOCBASE = "https://document-api.company-information.service.gov.uk/document/"
NUM = "12345678"


# ---------------------------------------------------------------- helpers
def _svc_mod():
    from ch_investors import service
    return service


def make_service(client):
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService
    return InvestorService(client, Cache(":memory:"))


def item(tx, typ, date, desc=None, cat=None, made_up=None, doc=True):
    cat = cat or {"CS01": "confirmation-statement", "RP04CS01": "confirmation-statement", "AR01": "annual-return",
                  "NEWINC": "incorporation"}[typ]
    it = {"transaction_id": tx, "type": typ, "date": date, "category": cat}
    if desc:
        it["description"] = desc
    if made_up:
        it["description_values"] = {"made_up_date": made_up}
    if doc:
        it["links"] = {"self": f"/company/{NUM}/filing-history/{tx}", "document_metadata": DOCBASE + tx}
    return it


CS_NO = "confirmation-statement-with-no-updates"
CS_UP = "confirmation-statement-with-updates"
AR_FULL = "annual-return-company-with-made-up-date-full-list-shareholders"
AR_BULK = "annual-return-company-with-made-up-date-bulk-list-shareholders"
AR_CHG = "annual-return-company-with-made-up-date-changes-to-shareholders"


class Server:
    """Mock Companies House: paged, category-filtered filing history plus documents (body = transaction id)."""

    def __init__(self, items):
        self.items = items
        self.history_calls = []   # (category, start_index)
        self.doc_txs = []

    def handler(self, req):
        p = req.url.path
        q = dict(req.url.params)
        if req.url.host == DOC_HOST:
            tx = p.split("/")[2]
            self.doc_txs.append(tx)
            return httpx.Response(200, content=tx.encode(), headers={"content-type": "application/pdf"})
        if p.endswith("/filing-history"):
            cat = q.get("category")
            self.history_calls.append((cat, int(q.get("start_index", 0))))
            its = [i for i in self.items if not cat or i["category"] == cat]
            its = sorted(its, key=lambda i: i["date"], reverse=True)
            n, s = int(q.get("items_per_page", 35)), int(q.get("start_index", 0))
            return httpx.Response(200, json={"items": its[s:s + n], "total_count": len(its)})
        return httpx.Response(404)

    def client(self):
        return real_client(self)

    def cats(self):
        return [c for c, _ in self.history_calls]


def holder(name, shares, cls="ORDINARY"):
    from ch_investors.extract import Holding
    from ch_investors.normalise import classify
    return Holding(name, name, name, classify(name), cls, shares)


def install_extract(monkeypatch, lists, log=None):
    """Replace service.extract_from_pdf. lists: tx -> [(name, shares)]; any other tx has no list."""
    from ch_investors.extract import Extraction

    def fake(data, form="CS01", llm_fallback=None, vision_fallback=None, max_ocr_pages=None):
        tx = data.decode()
        if log is not None:
            log.append((tx, form, max_ocr_pages))
        rows = lists.get(tx)
        if rows:
            return Extraction(holdings=[holder(n, s) for n, s in rows], total_shares=sum(s for _, s in rows), method="text")
        return Extraction(note="no shareholder list in this document (for example a statement with no updates)")
    monkeypatch.setattr(_svc_mod(), "extract_from_pdf", fake)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(_svc_mod(), "_today", lambda: TODAY, raising=False)


def run(server, **kw):
    svc = make_service(server.client())
    return svc.shareholders(NUM, **kw)


def history_40():
    """30 CS01 (alternating with-updates / no-updates), 9 AR01 full-list, 1 NEWINC. List only in the oldest AR01."""
    items = []
    d = datetime.date(2026, 6, 1)
    for i in range(30):
        desc = CS_UP if i % 2 == 0 else CS_NO
        items.append(item(f"CS{i:02d}", "CS01", (d - datetime.timedelta(days=60 * i)).isoformat(), desc))
    d = datetime.date(2016, 5, 1)
    for i in range(9):
        items.append(item(f"AR{i}", "AR01", (d - datetime.timedelta(days=100 * i)).isoformat(), AR_FULL))
    items.append(item("INC", "NEWINC", "2010-02-01", "incorporation-company"))
    assert len(items) == 40
    return items


# ---------------------------------------------------------------- 1. 40-filing history, budget
def test_40_filing_history_respects_doc_cap(monkeypatch):
    from ch_investors.client import MAX_DOCS_PER_COMPANY, MAX_OCR_PAGES_PER_COMPANY
    srv = Server(history_40())
    install_extract(monkeypatch, {"AR8": [("OLD HOLDER LIMITED", 100)]})
    r = run(srv)
    assert len(srv.doc_txs) <= MAX_DOCS_PER_COMPANY
    assert len(srv.doc_txs) == MAX_DOCS_PER_COMPANY
    no_updates = {f"CS{i:02d}" for i in range(30) if i % 2}
    assert not (set(srv.doc_txs) & no_updates)
    assert r["holdings"] == []
    assert r["source_form"] is None
    assert r["documents_read"] == MAX_DOCS_PER_COMPANY
    assert r["filings_skipped_no_updates"] >= 1
    pat = (rf"budget reached: read {MAX_DOCS_PER_COMPANY} of at most {MAX_DOCS_PER_COMPANY} documents and 0 of at most "
           rf"{MAX_OCR_PAGES_PER_COMPANY} OCR pages for this company; \d+ older candidate filing\(s\) not read"
           r"(?:, oldest dated \d{4}-\d{2}-\d{2})? \(raise CH_INVESTORS_MAX_DOCS to look further\)")
    assert re.fullmatch(pat, r["budget_note"])
    assert r["budget_note"] in r["note"]
    assert r["note"].startswith(f"no shareholder list in the {MAX_DOCS_PER_COMPANY} newest confirmation statements checked")


def test_40_filing_history_with_bigger_budget_finds_old_ar01(monkeypatch):
    srv = Server(history_40())
    log = []
    install_extract(monkeypatch, {"AR8": [("OLD HOLDER LIMITED", 100)]}, log)
    r = run(srv, max_filings=50)
    no_updates = {f"CS{i:02d}" for i in range(30) if i % 2}
    assert not (set(srv.doc_txs) & no_updates)
    assert r["source_form"] == "AR01" and r["source_type"] == "AR01"
    assert r["transaction_id"] == "AR8"
    assert [h["raw_name"] for h in r["holdings"]] == ["OLD HOLDER LIMITED"]
    assert r["budget_note"] == ""
    assert "INC" not in srv.doc_txs          # stopped at the first complete list
    assert srv.doc_txs == [f"CS{i:02d}" for i in range(0, 30, 2)] + [f"AR{i}" for i in range(9)]  # newest first
    assert r["documents_read"] == 24
    assert r["filings_skipped_no_updates"] == 15
    forms = {tx: f for tx, f, _ in log}
    assert forms["CS00"] == "CS01" and forms["AR8"] == "AR01"


def test_explicit_docbudget_object(monkeypatch):
    from ch_investors.client import DocBudget
    srv = Server(history_40())
    install_extract(monkeypatch, {})
    b = DocBudget(max_docs=2)
    r = run(srv, budget=b)
    assert len(srv.doc_txs) == 2 and b.docs_used == 2 and b.reached == "documents"
    assert "budget reached: read 2 of at most 2 documents" in r["budget_note"]


def test_ocr_budget_is_passed_and_charged(monkeypatch):
    from ch_investors.client import DocBudget
    from ch_investors.extract import Extraction
    seen = []

    def fake(data, form="CS01", llm_fallback=None, vision_fallback=None, max_ocr_pages=None):
        seen.append(max_ocr_pages)
        return Extraction(note="none", ocr_pages=min(10, max_ocr_pages))
    monkeypatch.setattr(_svc_mod(), "extract_from_pdf", fake)
    srv = Server([item(f"C{i}", "CS01", f"2026-0{i + 1}-01", CS_UP) for i in range(4)])
    b = DocBudget(max_docs=4, max_ocr_pages=24)
    r = run(srv, budget=b)
    assert seen == [24, 14, 4, 0]  # the last document may still have a usable text layer
    assert b.ocr_pages_used == 24 and b.reached == "ocr_pages"
    assert r["ocr_pages_read"] == b.ocr_pages_used
    assert "budget reached" in r["budget_note"]


# ---------------------------------------------------------------- 2. pagination
def test_paginates_past_100_entries_one_ar01(monkeypatch):
    items = [item(f"N{i:03d}", "CS01", (datetime.date(2026, 1, 1) - datetime.timedelta(days=i)).isoformat(), CS_NO)
             for i in range(150)]
    items.append(item("ARX", "AR01", "2015-06-01", AR_FULL))
    srv = Server(items)
    install_extract(monkeypatch, {"ARX": [("A LTD", 5)]})
    r = run(srv)
    cs_pages = [s for c, s in srv.history_calls if c == "confirmation-statement"]
    assert cs_pages == [0, 100]
    assert srv.doc_txs == ["ARX"]
    assert r["source_form"] == "AR01" and r["filings_skipped_no_updates"] == 150


def test_candidate_beyond_first_page_is_found(monkeypatch):
    items = [item(f"N{i:03d}", "CS01", (datetime.date(2026, 1, 1) - datetime.timedelta(days=i)).isoformat(), CS_NO)
             for i in range(120)]
    items.append(item("DEEP", "CS01", "2020-01-01", CS_UP))
    srv = Server(items)
    install_extract(monkeypatch, {"DEEP": [("DEEP HOLDER LTD", 7)]})
    r = run(srv)
    assert srv.doc_txs == ["DEEP"] and r["transaction_id"] == "DEEP" and r["source_form"] == "CS01"


# ---------------------------------------------------------------- walk-back behaviour
def test_walks_back_to_older_cs01_with_updates(monkeypatch):
    srv = Server([item("NEW", "CS01", "2026-03-01", CS_NO), item("MID", "CS01", "2025-03-01", CS_NO),
                  item("OLD", "CS01", "2024-03-01", CS_UP), item("OLDER", "CS01", "2023-03-01", CS_UP)])
    install_extract(monkeypatch, {"OLD": [("X LTD", 10)], "OLDER": [("Y LTD", 99)]})
    r = run(srv)
    assert r["transaction_id"] == "OLD" and srv.doc_txs == ["OLD"]   # newest-first, stops at first complete list
    assert r["filings_skipped_no_updates"] == 2
    assert "annual-return" not in srv.cats() and "incorporation" not in srv.cats()


def test_newest_with_list_wins_and_older_not_fetched(monkeypatch):
    srv = Server([item("A", "CS01", "2026-03-01", CS_UP), item("B", "CS01", "2025-03-01", CS_UP),
                  item("C", "AR01", "2015-03-01", AR_FULL)])
    install_extract(monkeypatch, {"A": [("A LTD", 1)], "B": [("B LTD", 2)], "C": [("C LTD", 3)]})
    r = run(srv)
    assert r["transaction_id"] == "A" and srv.doc_txs == ["A"]


def test_cs01_without_list_falls_back_to_ar01(monkeypatch):
    srv = Server([item("N1", "CS01", "2026-03-01", CS_NO), item("N2", "CS01", "2025-03-01", CS_UP),
                  item("AR1", "AR01", "2015-03-01", AR_FULL), item("AR0", "AR01", "2014-03-01", AR_FULL)])
    install_extract(monkeypatch, {"AR1": [("OLD CO LTD", 40)], "AR0": [("OLDER", 1)]})
    r = run(srv)
    assert srv.doc_txs == ["N2", "AR1"]
    assert r["source_form"] == "AR01" and r["transaction_id"] == "AR1"
    assert r["source_statement"].startswith("Shareholder list from the AR01 annual return made up to ")


def test_walks_back_to_incorporation(monkeypatch):
    srv = Server([item("C1", "CS01", "2026-03-01", CS_NO), item("AR1", "AR01", "2015-03-01", AR_FULL),
                  item("INC", "NEWINC", "2012-03-01", "incorporation-company")])
    log = []
    install_extract(monkeypatch, {"INC": [("FOUNDER", 1)]}, log)
    r = run(srv)
    assert srv.doc_txs == ["AR1", "INC"]
    assert r["source_form"] == "IN01" and r["source_type"] == "NEWINC"
    assert ("INC", "IN01") in [(t, f) for t, f, _ in log]
    assert "incorporation form" in r["source_statement"]


def test_pre_2009_incorporation_not_read(monkeypatch):
    srv = Server([item("C1", "CS01", "2026-03-01", CS_NO), item("INC", "NEWINC", "2005-03-01", "incorporation-company")])
    install_extract(monkeypatch, {"INC": [("FOUNDER", 1)]})
    r = run(srv)
    assert srv.doc_txs == [] and r["holdings"] == []


def test_metadata_filtering_bulk_partial_legacy_and_missing_doc(monkeypatch):
    srv = Server([
        item("BULK", "AR01", "2015-03-01", AR_BULK), item("CHG", "AR01", "2014-03-01", AR_CHG),
        item("OLD363", "363a", "2008-03-01", "legacy", cat="annual-return"),
        item("NODOC", "AR01", "2013-03-01", AR_FULL, doc=False),
        item("FULL", "AR01", "2012-03-01", AR_FULL),
    ])
    install_extract(monkeypatch, {"FULL": [("F LTD", 3)], "BULK": [("NO", 1)], "CHG": [("NO", 1)], "NODOC": [("NO", 1)]})
    r = run(srv)
    assert srv.doc_txs == ["FULL"] and r["transaction_id"] == "FULL"
    assert r["filings_skipped_bulk_or_partial"] == 2


def test_no_updates_never_downloaded_even_if_alone(monkeypatch):
    srv = Server([item("N1", "CS01", "2026-03-01", CS_NO)])
    install_extract(monkeypatch, {"N1": [("SHOULD NOT", 1)]})
    r = run(srv)
    assert srv.doc_txs == [] and r["holdings"] == []
    assert r["filings_skipped_no_updates"] == 1 and r["documents_read"] == 0


def test_plain_and_rp04_cs01_are_candidates(monkeypatch):
    srv = Server([item("P1", "CS01", "2026-03-01", None), item("RP", "RP04CS01", "2025-03-01", None, cat="confirmation-statement")])
    install_extract(monkeypatch, {"RP": [("R LTD", 4)]})
    r = run(srv)
    assert srv.doc_txs == ["P1", "RP"] and r["source_form"] == "CS01" and r["source_type"] == "RP04CS01"


def test_unsorted_category_is_sorted_newest_first(monkeypatch):
    items = [item("OLDX", "CS01", "2020-03-01", CS_UP), item("NEWX", "CS01", "2025-03-01", CS_UP)]
    srv = Server(items)
    srv.handler_orig = srv.handler

    def unsorted(req):
        resp = srv.handler_orig(req)
        if req.url.host != DOC_HOST and req.url.path.endswith("/filing-history"):
            d = json.loads(resp.content)
            d["items"].sort(key=lambda i: i["date"])
            return httpx.Response(200, json=d)
        return resp
    srv.handler = unsorted
    install_extract(monkeypatch, {"OLDX": [("O", 1)], "NEWX": [("N", 2)]})
    r = run(srv)
    assert r["transaction_id"] == "NEWX"


# ---------------------------------------------------------------- provenance keys
def test_result_provenance_keys_stale(monkeypatch):
    srv = Server([item("A", "CS01", "2025-07-10", CS_UP, made_up="2024-10-08")])
    install_extract(monkeypatch, {"A": [("A LTD", 1)]})
    r = run(srv)
    days = (TODAY - datetime.date(2024, 10, 8)).days
    assert r["source_form"] == "CS01" and r["source_type"] == "CS01"
    assert r["filed"] == "2025-07-10" and r["made_up_date"] == "2024-10-08"
    assert r["age_days"] == days and r["age"] == "2 years 2 months old"
    assert r["source_statement"] == ("Shareholder list from the CS01 confirmation statement made up to 2024-10-08 "
                                     "(filed 2025-07-10), 2 years 2 months old.")
    assert r["stale"] is True
    assert "this list is 2 years 2 months old; holdings may have changed since" in r["note"]
    for k in ("documents_read", "ocr_pages_read", "filings_skipped_no_updates", "filings_skipped_bulk_or_partial"):
        assert isinstance(r[k], int)
    assert r["documents_read"] == 1 and r["budget_note"] == ""
    for k in ("company", "filed", "transaction_id", "total_shares", "method", "holdings", "link"):
        assert k in r


def test_made_up_date_falls_back_to_filed_and_fresh_not_stale(monkeypatch):
    srv = Server([item("A", "CS01", "2026-11-26", CS_UP)])
    install_extract(monkeypatch, {"A": [("A LTD", 1)]})
    r = run(srv)
    assert r["made_up_date"] == "2026-11-26" and r["age_days"] == 12 and r["age"] == "12 days old"
    assert r["stale"] is False
    assert "holdings may have changed" not in (r.get("note") or "")


def test_no_list_result_has_all_keys_none(monkeypatch):
    srv = Server([item("A", "CS01", "2026-03-01", CS_UP), item("B", "CS01", "2025-03-01", CS_UP),
                  item("AR1", "AR01", "2015-03-01", AR_FULL)])
    install_extract(monkeypatch, {})
    r = run(srv)
    for k in ("source_form", "source_type", "made_up_date", "age_days", "age", "source_statement"):
        assert k in r and r[k] is None
    assert r["holdings"] == [] and r["budget_note"] == ""
    assert r["documents_read"] == 3
    assert r["note"].startswith("no shareholder list in the 2 newest confirmation statements checked")
    assert "; also checked 1 annual returns / incorporation form" in r["note"]


def test_age_text_and_today():
    s = _svc_mod()
    assert callable(s._today)
    assert s.age_text("2026-10-24", TODAY) == (45, "45 days old")
    d, t = s.age_text("2023-10-08", TODAY)
    assert d == (TODAY - datetime.date(2023, 10, 8)).days and t == "3 years 2 months old"


# ---------------------------------------------------------------- 3. goldens on real fixtures (v0.6 answers)
GOLDEN = {
    "04019196": dict(filed="2025-07-10", tx="MzQ3MzE5MDc1N2FkaXF6a2N4", total=246558, n=51, sum=246558,
                     top=[("MARK RICHARD PALMER", 38843), ("PCHL LTD", 38450)], top3=27322),
    "07907551": dict(filed="2024-01-25", tx="MzQwODg3OTE1M2FkaXF6a2N4", total=None, n=16, sum=10858650,
                     top=[("JULIAN RICHARD HEARN", 5100174), ("JOANNE BARBARA HEARN", 1582130)], top3=1050727),
    "07931505": dict(filed="2026-07-06", tx="MzUzMDcwNDE1N2FkaXF6a2N4", total=3248207, n=39, sum=3248207,
                     top=[("JENNIFER COSTA (NEE DAWSON)", 926318), ("TT NOMINEES LIMITED", 503851)], top3=445307),
}


@pytest.mark.parametrize("number", sorted(GOLDEN))
def test_golden_real_fixture_matches_v06(number, monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    g = GOLDEN[number]
    fake = RealFixtureCH()
    svc = make_service(real_client(fake))
    r = svc.shareholders(number, clean_names=False)
    assert r["filed"] == g["filed"] and r["transaction_id"] == g["tx"]
    assert r["total_shares"] == g["total"]
    hs = sorted(r["holdings"], key=lambda h: -h["shares"])
    assert len(hs) == g["n"] and sum(h["shares"] for h in hs) == g["sum"]
    assert [(h["raw_name"], h["shares"]) for h in hs[:2]] == g["top"]
    assert hs[2]["shares"] == g["top3"]
    assert r["source_form"] == "CS01" and r["documents_read"] == 1
    # exactly one document was fetched: the golden filing, never a newer "no updates" statement
    md = [i for i in json.loads((REAL / number / "filing-history.json").read_text())["items"]
          if i["transaction_id"] == g["tx"]][0]["links"]["document_metadata"]
    assert len(fake.doc_calls) == 1 and fake.doc_calls[0].startswith(md.rstrip("/"))
    assert r["made_up_date"] and r["age_days"] > 0 and r["source_statement"].startswith("Shareholder list from the CS01 ")


# ---------------------------------------------------------------- 4. AR01 parsing
AR_A = """Annual Return
Currency: GBP Total number of shares: 100
Full details of Shareholders
Shareholding 1: 85 ORDINARY shares held as at the date of this return
Name: ALICE ONE
Shareholding 2: 15 ORDINARY shares held as at the date of this return
Name: BOB TWO
End of Electronically filed document
"""


def test_parse_ar01_two_holders():
    from ch_investors.extract import parse_ar01_text
    ex = parse_ar01_text(AR_A)
    assert [(h.raw_name, h.shares, h.share_class) for h in ex.holdings] == [("ALICE ONE", 85, "ORDINARY"), ("BOB TWO", 15, "ORDINARY")]
    assert ex.total_shares == 100 and ex.method == "text"


def test_parse_ar01_ocr_variant_layout():
    from ch_investors.extract import parse_ar01_text
    text = ("Total number 100\nof shares\nFull details of Shareholders\n"
            "Shareholding vi - 85 ORDINARY shares held as at the date of this return\nName: ALICE ONE\n"
            "Shareholding 2: 15 ORDINARY shares held as at the date of this return\nName: BOB TWO\nAuthorisation\n")
    ex = parse_ar01_text(text)
    assert [h.shares for h in ex.holdings] == [85, 15] and ex.total_shares == 100


def test_parse_ar01_zero_share_holder_is_ceased():
    from ch_investors.extract import parse_ar01_text
    text = AR_A.replace("End of", "Shareholding 3: 0 ORDINARY shares held as at the date of this return\nName: CAROL GONE\nEnd of")
    ex = parse_ar01_text(text)
    assert len(ex.holdings) == 2 and ex.ceased == 1


def test_parse_ar01_half_parsed_returns_nothing():
    from ch_investors.extract import parse_ar01_text
    text = ("Currency: GBP Total number of shares: 100\nFull details of Shareholders\n"
            "Shareholding 1: 85 ORDINARY shares held as at the date of this return\nName: ALICE ONE\n"
            "Shareholding 2:\nShareholding 3:\nShareholding 4:\nName: X\nName: Y\n")
    ex = parse_ar01_text(text)
    assert ex.holdings == [] and "partial parse" in ex.note


def test_parse_ar01_multiple_totals_not_trusted():
    from ch_investors.extract import parse_ar01_text
    text = AR_A.replace("Currency: GBP Total number of shares: 100",
                        "Currency: GBP Total number of shares: 100\nCurrency: USD Total number of shares: 5")
    assert parse_ar01_text(text).total_shares is None


def test_parse_ar01_not_parsed_by_cs01_phrase():
    from ch_investors.extract import parse_cs01_text
    assert parse_cs01_text(AR_A).holdings == []     # CS01 regex behaviour unchanged


def _ar01_pdf(holders, total):
    lines = ["AR01", "Annual Return", "Company Number: 12345678", "",
             f"Currency: GBP Total number of shares: {total}", "Full details of Shareholders"]
    for i, (n, s) in enumerate(holders, 1):
        lines += [f"Shareholding {i}: {s} ORDINARY shares held as at the date of this return", f"Name: {n}"]
    lines += ["Authorisation"]
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for l in lines:
        c.drawString(40, y, l)
        y -= 14
    c.save()
    return buf.getvalue()


def test_extract_from_pdf_dispatches_ar01(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    from ch_investors.extract import extract_from_pdf
    data = _ar01_pdf([("ALICE ONE", 70), ("BOB TWO", 30)], 100)
    ex = extract_from_pdf(data, form="AR01")
    assert [(h.raw_name, h.shares) for h in ex.holdings] == [("ALICE ONE", 70), ("BOB TWO", 30)]
    assert ex.total_shares == 100 and ex.ocr_pages == 0
    assert extract_from_pdf(data, form="CS01").holdings == []   # a CS01 reader does not accept the "return" phrase


def test_extract_max_ocr_pages_zero_skips_ocr():
    from ch_investors.extract import extract_from_pdf
    from conftest import blank_pdf
    ex = extract_from_pdf(blank_pdf(), form="CS01", max_ocr_pages=0)
    assert ex.holdings == [] and ex.transient is True and ex.ocr_pages == 0
    assert ex.note == "OCR skipped: OCR page budget for this company used up"


def test_parse_in01_never_partial():
    from ch_investors.extract import parse_in01_text
    ex = parse_in01_text("Initial Shareholdings\nName: SOMEONE\nShares: 5\nStatement of Capital\nTotal number of shares: 100\n")
    assert ex.holdings == [] and ex.note == "incorporation form layout not recognised"


# ---------------------------------------------------------------- 5. filing_list_kind
def _expected_kind(it):
    t, d, date = it.get("type"), it.get("description") or "", it.get("date") or ""
    if t in ("CS01", "RP04CS01"):
        return "no_list" if "with-no-updates" in d else "candidate"
    if t == "AR01":
        if "bulk-list-shareholders" in d:
            return "bulk_list"
        if "changes-to-shareholders" in d:
            return "partial_list"
        return "candidate"
    if t in ("NEWINC", "IN01"):
        return "candidate" if date >= "2009-10-01" else "not_relevant"
    return "not_relevant"


def test_filing_list_kind_over_real_history():
    from ch_investors.service import filing_list_kind
    seen = set()
    for f in REAL.glob("*/filing-history.json"):
        for it in json.loads(f.read_text())["items"]:
            key = (it.get("type"), it.get("description"), it.get("date", "")[:4] if it.get("type") == "NEWINC" else "")
            seen.add(key)
            assert filing_list_kind(it) == _expected_kind(it), it
    if not seen:
        pytest.skip('real filings are not in the public repository')
    assert len(seen) > 8


@pytest.mark.parametrize("it,kind", [
    ({"type": "CS01", "description": CS_NO}, "no_list"),
    ({"type": "CS01", "description": CS_UP}, "candidate"),
    ({"type": "CS01"}, "candidate"),
    ({"type": "RP04CS01", "description": CS_NO}, "no_list"),
    ({"type": "AR01", "description": AR_FULL}, "candidate"),
    ({"type": "AR01"}, "candidate"),
    ({"type": "AR01", "description": AR_BULK}, "bulk_list"),
    ({"type": "AR01", "description": AR_CHG}, "partial_list"),
    ({"type": "NEWINC", "date": "2009-10-01"}, "candidate"),
    ({"type": "NEWINC", "date": "2009-09-30"}, "not_relevant"),
    ({"type": "363a", "description": "legacy"}, "not_relevant"),
    ({"type": "SH01"}, "not_relevant"),
])
def test_filing_list_kind_table(it, kind):
    from ch_investors.service import filing_list_kind
    assert filing_list_kind(it) == kind
