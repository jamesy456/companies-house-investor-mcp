import httpx
import pytest

from ch_investors.client import (CompaniesHouseClient, CompaniesHouseError, DocBudget, RateLimiter)
from v07_realfake import RealFixtureCH, real_client


def synth(n, honour_start=True, total=True, calls=None):
    items = [{"transaction_id": f"t{i}", "type": "CS01", "category": "confirmation-statement"} for i in range(n)]

    def h(req):
        if calls is not None:
            calls.append(str(req.url))
        p = req.url.params
        size = int(p["items_per_page"])
        s = int(p.get("start_index", 0)) if honour_start else 0
        body = {"items": items[s:s + size]}
        if total:
            body["total_count"] = n
        return httpx.Response(200, json=body)
    return h


def client(h):
    return CompaniesHouseClient("k", transport=httpx.MockTransport(h), limiter=RateLimiter(10_000), sleep=lambda s: None)


def test_three_pages_250():
    c = client(synth(250))
    r = c.filing_history_all("12345678")
    assert len(r["items"]) == 250 and r["pages_fetched"] == 3 and r["total_count"] == 250 and not r["truncated"]
    assert c.request_count == 3


def test_stop_on_short_page_without_total():
    c = client(synth(130, total=False))
    r = c.filing_history_all("12345678")
    assert len(r["items"]) == 130 and r["pages_fetched"] == 2 and r["total_count"] is None


def test_stop_on_repeated_page():
    c = client(synth(250, honour_start=False, total=False))
    r = c.filing_history_all("12345678", page_size=100)
    assert len(r["items"]) == 100 and r["pages_fetched"] == 2 and not r["truncated"]


def test_max_pages_truncation():
    r = client(synth(250)).filing_history_all("12345678", max_pages=2)
    assert len(r["items"]) == 200 and r["truncated"] is True


def test_laziness():
    calls = []
    c = client(synth(250, calls=calls))
    for _ in c.iter_filing_history("12345678"):
        break
    assert len(calls) == 1 and c.request_count == 1
    assert "start_index" not in calls[0]


def test_start_index_params_and_category():
    calls = []
    client(synth(250, calls=calls)).filing_history_all("12345678", category="x")
    assert "start_index=100" in calls[1] and "category=x" in calls[1]


def test_request_count_counts_retries():
    n = {"i": 0}

    def h(req):
        n["i"] += 1
        return httpx.Response(503) if n["i"] < 3 else httpx.Response(200, json={"items": []})
    c = client(h)
    assert c.request_count == 0
    c.filing_history_all("12345678")
    assert c.request_count == 3


def test_404s():
    c = client(lambda r: httpx.Response(404))
    st = c.psc_statements("12345678")
    assert st["items"] == [] and st["missing"] is True
    assert c.exemptions("12345678") == {}
    # v0.8 (spec item 6): a 404 for charges AND for the company itself means the company is unknown
    from ch_investors.client import CompanyNotFound
    with pytest.raises(CompanyNotFound):
        c.charges("12345678")


def test_other_errors_propagate():
    c = client(lambda r: httpx.Response(403))
    for f in (c.psc_statements, c.exemptions, c.charges):
        with pytest.raises(CompaniesHouseError):
            f("12345678")


def test_exemptions_and_statements_shapes():
    def h(req):
        if req.url.path.endswith("/exemptions"):
            return httpx.Response(200, json={"exemptions": {"psc_exempt_as_trading_on_regulated_market": {}}})
        return httpx.Response(200, json={"items": [{"statement": "x"}, None, 3]})
    c = client(h)
    assert "psc_exempt_as_trading_on_regulated_market" in c.exemptions("12345678")
    st = c.psc_statements("12345678")
    assert st["items"] == [{"statement": "x"}] and st["complete"] is True


def test_docbudget_arithmetic_and_note():
    b = DocBudget(max_docs=2, max_ocr_pages=10)
    assert b.note() == "" and b.can_fetch()
    b.charge_doc(); b.charge_doc()
    assert b.reached == "" and not b.can_fetch() and b.reached == "documents"
    b.charge_ocr(7)
    assert b.ocr_pages_left() == 3
    b.charge_ocr(9)
    assert b.ocr_pages_left() == 0
    assert b.note(3, "2016-07-12") == (
        "budget reached: read 2 of at most 2 documents and 16 of at most 10 OCR pages for this company; "
        "3 older candidate filing(s) not read, oldest dated 2016-07-12 (raise CH_INVESTORS_MAX_DOCS to look further)")
    assert "oldest" not in b.note()


def test_ocr_cap_sets_reached():
    b = DocBudget(max_ocr_pages=5)
    b.charge_ocr(5)
    assert b.reached == "ocr_pages"


def test_defaults():
    b = DocBudget()
    assert (b.max_docs, b.max_ocr_pages) == (4, 24)


def test_real_roundtrip_history():
    c = real_client(RealFixtureCH())
    cs = c.filing_history_all("SC311560", category="confirmation-statement")
    assert len(cs["items"]) == 9 and cs["pages_fetched"] == 1 and cs["total_count"] == 9
    allh = c.filing_history_all("SC311560")
    assert len(allh["items"]) == 295 and allh["pages_fetched"] == 3 and allh["total_count"] == 295


def test_real_psc_and_charges():
    fake = RealFixtureCH()
    c = real_client(fake)
    for num in ("SC311560", "04019196", "07907551", "07931505"):
        p = c.psc_list(num)
        assert p["total_results"] == len(p["items"]) or p["total_results"] is None
        assert p["active_count"] is not None
        ch = c.charges(num)
        assert len(ch["items"]) == ch["total_count"]
    assert c.psc_statements("SC311560")["missing"] is True
    assert c.exemptions("SC311560") == {}


def test_real_overrides_and_docs():
    fake = RealFixtureCH({"/company/SC311560/exemptions": {"exemptions": {"a": {}}}})
    c = real_client(fake)
    assert c.exemptions("SC311560") == {"a": {}}
    it = next(i for i in c.iter_filing_history("SC311560", category="confirmation-statement")
              if i.get("links", {}).get("document_metadata"))
    pdf = c.document_pdf(it["links"]["document_metadata"])
    assert pdf.startswith(b"%PDF") and len(fake.doc_calls) == 1
