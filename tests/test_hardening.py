import httpx
import pytest

from ch_investors import export, extract
from ch_investors.views import build_tables
from ch_investors.client import CompaniesHouseClient, CompaniesHouseError, RateLimiter, _retry_after
from ch_investors.db import Cache
from ch_investors.export import SheetsError, create_google_sheet, to_csv
from ch_investors.service import InvestorService
from conftest import FakeCH


def mk(handler, **kw):
    return CompaniesHouseClient("k", transport=httpx.MockTransport(handler), limiter=RateLimiter(10_000), sleep=kw.pop("sleep", lambda s: None), **kw)


# --- M1: transient extraction failures are not cached as "no list"
def test_failed_llm_fallback_is_not_cached_as_no_list(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    fake = FakeCH()

    def boom(text):
        raise RuntimeError("model down /secret/path")
    cache = Cache(":memory:")
    s = InvestorService(mk(fake.handler), cache, boom)
    res = s.shareholders("10000016")
    assert res["holdings"] == [] and "could not be read this time" in res["note"]
    assert cache.filing("10000016", "TX16_0") is None
    n = len([u for u in fake.calls if "document-api" in u])
    s.shareholders("10000016")
    assert len([u for u in fake.calls if "document-api" in u]) > n     # tried again, not served from cache


def test_llm_error_text_is_not_stored_only_type():
    ex = extract.extract_from_pdf(extract_pdf_no_list(), "CS01", llm_fallback=lambda t: (_ for _ in ()).throw(ValueError("secret detail")))
    assert "secret detail" not in ex.note and "ValueError" in ex.note and ex.transient


def extract_pdf_no_list():
    from conftest import make_cs01
    return make_cs01("X LIMITED", "1", [("A LTD", 1, "ORDINARY")], with_list=False).replace(b"intended future", b"intended future")


def test_ocr_out_of_time_is_transient(monkeypatch):
    from conftest import blank_pdf
    monkeypatch.setattr(extract, "_ocr", lambda d: ("", True))
    assert extract.extract_from_pdf(blank_pdf()).transient
    monkeypatch.setattr(extract, "_ocr", lambda d: ("", False))
    assert not extract.extract_from_pdf(blank_pdf()).transient


def test_corrupt_pdf_is_transient():
    assert extract.extract_from_pdf(b"not a pdf").transient


# --- M2: explicit peer lists are not cut to the default limit
def test_explicit_peer_list_not_truncated_to_limit(svc):
    nums = [f"100000{i:02d}" for i in range(1, 11)]
    out = svc.rank_investors(peer_companies=nums, limit_companies=3)
    assert out["peers_considered"] == 10


# --- M3: network errors
def test_transport_errors_retry_then_raise_clean_error():
    calls = []

    def h(req):
        calls.append(1)
        raise httpx.ConnectTimeout("t")
    c = mk(h, max_retries=2)
    with pytest.raises(CompaniesHouseError, match="network error"):
        c.company("12345678")
    assert len(calls) == 3


def test_transport_error_then_success_and_backoff_grows():
    sleeps, state = [], {"n": 0}

    def h(req):
        state["n"] += 1
        if state["n"] <= 2:
            raise httpx.ReadTimeout("t")
        return httpx.Response(200, json={"company_number": "1", "company_name": "X"})
    c = mk(h, sleep=sleeps.append)
    assert c.company("1")["company_name"] == "X" and sleeps == [2.0, 4.0]


@pytest.mark.parametrize("code", [400, 403, 410])
def test_other_4xx_become_company_house_errors(code):
    with pytest.raises(CompaniesHouseError, match=str(code)):
        mk(lambda r: httpx.Response(code)).company("1")


def test_retry_after_garbage_does_not_crash():
    assert _retry_after("1.2.3", 7) == 7 and _retry_after(None, 7) == 7 and _retry_after("abc", 7) == 7
    assert _retry_after("3", 7) == 3 and _retry_after("-5", 7) == 1.0 and _retry_after("0", 7) == 1.0 and _retry_after("9999", 7) == 120
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "1.2.3"}) if state["n"] == 1 else httpx.Response(200, json={})
    assert mk(h).company("1") == {}


def test_document_host_is_checked_before_sending_key():
    c = mk(lambda r: httpx.Response(200, content=b"%PDF"))
    for bad in ("https://evil.example/document/x", "http://document-api.company-information.service.gov.uk/document/x"):
        with pytest.raises(CompaniesHouseError, match="unexpected host"):
            c.document_pdf(bad)
    assert c.document_pdf("https://document-api.company-information.service.gov.uk/document/x") == b"%PDF"


def test_one_failing_peer_does_not_lose_the_run():
    fake = FakeCH()
    inner = fake.handler

    def h(req):
        if "/company/10000002/filing-history" in req.url.path:
            raise httpx.ConnectError("down")
        return inner(req)
    s = InvestorService(mk(h, max_retries=0), Cache(":memory:"))
    out = s.rank_investors(peer_companies=["10000001", "10000002", "10000004"])
    assert out["peers_with_shareholder_list"] == 2
    bad = [p for p in out["peers_without_list"] if p["company"] == "10000002"][0]
    assert "error" in bad["note"] and "network error" in bad["note"]
    assert {i["normalised"] for i in out["investors"]} >= {"BRIGHTSEED CAPITAL", "NORTHSTAR VENTURES"}


def test_sheet_network_and_shape_errors_become_sheets_errors(svc):
    res = svc.rank_investors(peer_companies=["10000001"])

    def down(req):
        raise httpx.ConnectError("x")
    with pytest.raises(SheetsError, match="could not confirm"):
        create_google_sheet(res, token="t", transport=httpx.MockTransport(down))
    with pytest.raises(SheetsError, match="could not confirm"):                      # 200 without spreadsheetId
        create_google_sheet(res, token="t", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    state = {"n": 0}

    def second_fails(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(200, json={"spreadsheetId": "SID9"})
        raise httpx.ReadTimeout("t")
    with pytest.raises(SheetsError, match="SID9"):
        create_google_sheet(res, token="t", transport=httpx.MockTransport(second_fails))
    with pytest.raises(SheetsError):
        create_google_sheet(res, token="t", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"not json")))


# --- M5: sheet path writes names as raw values, csv path escapes
def test_sheet_values_are_raw_but_csv_is_escaped():
    res = {"investors": [{"investor": "=SUM(1)", "type": "company", "companies_held": 1,
                          "holdings": [{"company": "C", "number": "1", "shares": 1, "filed": "d", "link": "l"}]}]}
    assert "'=" in to_csv(res)
    sent = []

    def h(req):
        import json
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"spreadsheetId": "S"})
    create_google_sheet(res, token="t", transport=httpx.MockTransport(h))
    raw = next(b for b in sent if b.get("valueInputOption") == "RAW")
    investors = next(d for d in raw["data"] if d["range"].startswith("'Investors'"))
    assert investors["values"][1][1].startswith("=") and "'" not in investors["values"][1][1][:1]


def test_export_tolerates_missing_fields_and_bad_urls():
    res = {"investors": [{"holdings": [{}]}, {"investor": "X"}], "peers": [{}], "news_investors": [{"evidence": [{"url": "javascript:x"}]}]}
    assert len(to_csv(res).splitlines()) == 3 and len(to_csv(res, "holdings").splitlines()) == 2
    assert "javascript" not in str(build_tables(res))


# --- env parsing
def test_env_numbers_fall_back_on_garbage(monkeypatch):
    for bad in ("", "abc", "-3", "0", "1e999x"):
        monkeypatch.setenv("CH_INVESTORS_X", bad)
        assert extract._env_num("CH_INVESTORS_X", 5.0) == 5.0
    monkeypatch.setenv("CH_INVESTORS_X", "7")
    assert extract._env_num("CH_INVESTORS_X", 5.0) == 7.0 and extract._env_num("CH_INVESTORS_X", 5, int) == 7
    monkeypatch.setenv("CH_INVESTORS_RETRY_DAYS", "soon")
    fake = FakeCH()
    s = InvestorService(mk(fake.handler), Cache(":memory:"))
    s.shareholders("10000016")                      # must not raise
    s.shareholders("10000016")


# --- follow-parent rules
def test_parent_followed_at_75_percent_not_74(svc):
    assert svc.shareholders_via_parent("10000021").get("via_parent", {}).get("name") == "OMEGA HOLDINGS LIMITED"
    assert "via_parent" not in svc.shareholders_via_parent("10000020")


def test_approximate_name_parent_is_refused(svc):
    res = svc.shareholders_via_parent("10000022")
    assert "via_parent" not in res and res["holdings"][0]["normalised"] == "SODA"


# --- extract_pdf size limit
def test_extract_pdf_rejects_huge_input():
    import json
    from ch_investors import server
    out = json.loads(server.extract_pdf("A" * (server.MAX_PDF_BASE64 + 1)))
    assert "too large" in out["note"]
