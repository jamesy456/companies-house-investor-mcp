import time

import httpx

from ch_investors.client import CompaniesHouseClient, RateLimiter
from ch_investors.db import Cache
from ch_investors.service import InvestorService
from conftest import FakeCH, make_cs01


def _svc(fake, cache=None, llm=None):
    c = CompaniesHouseClient("k", transport=httpx.MockTransport(fake.handler), limiter=RateLimiter(10_000), sleep=lambda s: None)
    return InvestorService(c, cache or Cache(":memory:"), llm)


def test_newer_filing_is_picked_up_after_cached_no_list():
    fake = FakeCH()
    s = _svc(fake)
    assert s.shareholders("10000016")["holdings"] == []          # five no-list filings cached
    fake.filings["10000016"].insert(0, ("TX16_NEW", True, "10000016"))
    fake.pdfs["TX16_NEW"] = make_cs01("TAU QUIET LIMITED", "10000016", [("BRIGHTSEED CAPITAL LIMITED", 5, "ORDINARY")], 5)
    res = s.shareholders("10000016")
    assert res["transaction_id"] == "TX16_NEW" and res["holdings"][0]["normalised"] == "BRIGHTSEED CAPITAL"


def test_cached_no_list_is_not_refetched_when_nothing_changed():
    fake = FakeCH()
    s = _svc(fake)
    s.shareholders("10000007")
    n = len([u for u in fake.calls if "document-api" in u])
    s.shareholders("10000007")
    assert len([u for u in fake.calls if "document-api" in u]) == n


def test_no_list_retried_when_ocr_becomes_available(monkeypatch):
    fake = FakeCH()
    cache = Cache(":memory:")
    monkeypatch.setattr("ch_investors.service.shutil.which", lambda x: None)
    s = _svc(fake, cache)
    assert s.shareholders("10000016")["holdings"] == []
    assert s.capabilities() == ""
    before = len([u for u in fake.calls if "document-api" in u])
    monkeypatch.setattr("ch_investors.service.shutil.which", lambda x: "/usr/bin/" + x)
    assert s.capabilities() == "ocr"
    s.shareholders("10000016")
    assert len([u for u in fake.calls if "document-api" in u]) > before   # re-read now that OCR exists
    after = len([u for u in fake.calls if "document-api" in u])
    s.shareholders("10000016")                                           # caps now stored: no further refetch
    assert len([u for u in fake.calls if "document-api" in u]) == after


def test_no_list_retried_when_llm_callback_supplied(monkeypatch):
    fake = FakeCH()
    cache = Cache(":memory:")
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    _svc(fake, cache).shareholders("10000016")
    before = len([u for u in fake.calls if "document-api" in u])
    _svc(fake, cache, llm=lambda t: []).shareholders("10000016")
    assert len([u for u in fake.calls if "document-api" in u]) > before


def test_no_list_retried_when_stale(monkeypatch):
    fake = FakeCH()
    cache = Cache(":memory:")
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    s = _svc(fake, cache)
    s.shareholders("10000016")
    cache.db.execute("UPDATE filings SET fetched_at=?", (time.time() - 15 * 86400,))
    before = len([u for u in fake.calls if "document-api" in u])
    s.shareholders("10000016")
    assert len([u for u in fake.calls if "document-api" in u]) > before


def test_force_refresh_rereads_a_cached_list():
    fake = FakeCH()
    s = _svc(fake)
    s.shareholders("10000001")
    before = len([u for u in fake.calls if "document-api" in u])
    s.shareholders("10000001")
    assert len([u for u in fake.calls if "document-api" in u]) == before
    s.shareholders("10000001", force_refresh=True)
    assert len([u for u in fake.calls if "document-api" in u]) == before + 1
