import json

import httpx
import pytest

from ch_investors import __version__, names
from ch_investors.cli import main
from ch_investors.client import CompaniesHouseClient, CompaniesHouseError, RateLimiter, _retry_after
from ch_investors.db import Cache
from ch_investors.export import create_google_sheet, write_csv
from ch_investors.funding import extract_investors, funding_leads
from ch_investors.names import clean_holdings, match_name, person_variants
from ch_investors.service import InvestorService
from conftest import FakeCH, make_cs01


def mk(handler, **kw):
    return CompaniesHouseClient("k", transport=httpx.MockTransport(handler), limiter=RateLimiter(10_000), sleep=lambda s: None, **kw)


# 1. negation / hedge
@pytest.mark.parametrize("h", [
    "Acme did not raise £5m led by Northstar Ventures", "Acme fails to raise round backed by Northstar Ventures",
    "Acme won't raise £5m led by Northstar Ventures", "Acme cancels funding round led by Northstar Ventures",
    "Northstar Ventures pulls out of Acme round led by Northstar Ventures", "Northstar Ventures withdraws from Acme deal backed by Northstar Ventures",
    "Acme funding round collapses after Northstar Ventures backs out, led by Northstar Ventures",
    "Acme cannot close round led by Northstar Ventures", "Acme: no round led by Northstar Ventures after all",
    "Is Acme backed by Northstar Ventures?", "Acme cancelled the round backed by Northstar Ventures",
    "Acme may be backed by Northstar Ventures"])
def test_negated_hedged_or_question_headlines_name_no_investor(h):
    assert extract_investors(h, "Acme Ltd") == [], h


def test_may_the_month_is_not_a_hedge():
    assert extract_investors("Acme raises £5m in May, led by Northstar Ventures", "Acme Ltd") == ["Northstar Ventures"]


# 5. extraction details
def test_name_stops_at_sentence_end_and_amp_splits_only_multiword():
    assert extract_investors("Acme raises £5m led by Northstar Ventures. Beacon Capital said more", "Acme Ltd") == ["Northstar Ventures"]
    assert extract_investors("Acme raises £5m led by Northstar Ventures & Beacon Capital", "Acme Ltd") == ["Northstar Ventures", "Beacon Capital"]
    assert extract_investors("Acme raises £5m led by Johnson & Johnson", "Acme Ltd") == ["Johnson & Johnson"]
    assert extract_investors("Acme raises £5m led by J. P. Morgan", "Acme Ltd") == ["J. P. Morgan"]
    assert extract_investors("Acme raises £5m led by Founders Fund", "Acme Ltd") == ["Founders Fund"]


# 2. client robustness
def test_non_json_and_list_and_redirect_and_decoding_errors_are_clean():
    with pytest.raises(CompaniesHouseError, match="non-JSON"):
        mk(lambda r: httpx.Response(200, text="<html>maintenance</html>")).company("1")
    with pytest.raises(CompaniesHouseError, match="shape"):
        mk(lambda r: httpx.Response(200, json=[1, 2])).search_companies("x")
    for exc in (httpx.TooManyRedirects("r"), httpx.DecodingError("d")):
        def h(req, exc=exc):
            raise exc
        with pytest.raises(CompaniesHouseError, match="unusable response"):
            mk(h).company("1")


def test_other_httpx_errors_retry_like_transport_errors():
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        if state["n"] < 3:
            raise httpx.RemoteProtocolError("p")
        return httpx.Response(200, json={"ok": 1})
    assert mk(h).company("1") == {"ok": 1} and state["n"] == 3


def test_nan_and_inf_retry_after_use_default():
    assert _retry_after("nan", 7) == 7 and _retry_after("inf", 7) == 7 and _retry_after("-inf", 7) == 7


def test_per_peer_guard_catches_any_exception(monkeypatch):
    fake = FakeCH()
    s = InvestorService(mk(fake.handler), Cache(":memory:"))
    real = s.shareholders_via_parent

    def flaky(number, *a, **k):
        if number == "10000002":
            raise KeyError("boom")
        return real(number, *a, **k)
    monkeypatch.setattr(s, "shareholders_via_parent", flaky)
    out = s.rank_investors(peer_companies=["10000001", "10000002"])
    assert out["peers_with_shareholder_list"] == 1 and "KeyError" in out["peers_without_list"][0]["note"]


def test_cli_never_prints_a_traceback(monkeypatch, capsys):
    import ch_investors.service as sm
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.setenv("CH_INVESTORS_DB", ":memory:")

    def boom(self, *a, **k):
        raise RuntimeError("secret internals")
    monkeypatch.setattr(sm.InvestorService, "rank_investors", boom)
    assert main(["rank", "--peers", "10000001"]) == 2
    err = capsys.readouterr().err
    assert "RuntimeError" in err and "Traceback" not in err and "secret internals" not in err


# 3. a failed re-read must not silently drop to an older list
def _two_filing_service(fake):
    fake.filings["10000001"] = [("TXNEW", True, "10000001"), ("TX01", True, "10000001")]
    fake.pdfs["TXNEW"] = make_cs01("ALPHA DRINKS LIMITED", "10000001", [("NEWCO LIMITED", 1000, "ORDINARY")], 1000)
    return InvestorService(mk(fake.handler, max_retries=0), Cache(":memory:"))


def test_failed_reread_of_newest_filing_keeps_cached_result_and_says_so():
    fake = FakeCH()
    s = _two_filing_service(fake)
    first = s.shareholders("10000001")
    assert first["transaction_id"] == "TXNEW"
    inner = fake.handler

    def h(req):
        if req.url.host.startswith("document-api"):
            raise httpx.ConnectError("down")
        return inner(req)
    s.client = mk(h, max_retries=0)
    res = s.shareholders("10000001", force_refresh=True)
    assert res["transaction_id"] == "TXNEW" and res["holdings"][0]["normalised"] == "NEWCO"
    assert res["note"] == "re-reading this filing failed this time; showing the cached result"  # exactly this, no stale-list claim
    assert res["transaction_id"] != "TX01" and res["total_shares"] == first["total_shares"] and res["filed"] == first["filed"]
    assert [h["normalised"] for h in s.cache.holdings("10000001", "TXNEW")] == ["NEWCO"]  # the cached rows were not wiped by the failure


def test_unreadable_newest_filing_is_flagged_when_older_list_is_shown():
    fake = FakeCH()
    inner = fake.handler

    def h(req):
        if req.url.host.startswith("document-api") and req.url.path.split("/")[2] == "TXNEW":
            raise httpx.ConnectError("down")
        return inner(req)
    fake.filings["10000001"] = [("TXNEW", True, "10000001"), ("TX01", True, "10000001")]
    s = InvestorService(mk(h, max_retries=0), Cache(":memory:"))
    res = s.shareholders("10000001")
    assert res["transaction_id"] == "TX01" and "could not be read this time" in res["note"] and "may be out of date" in res["note"]


# 4. names
def test_match_name_never_confirms_on_empty_key():
    assert match_name("---", ["???", "!!!"])[0] == "unchecked"
    assert match_name("!!!", [""], titles=False)[0] == "unchecked"
    assert match_name("LIMITED", ["LTD"], titles=False)[0] == "unchecked"       # nothing left after suffix removal


def test_surname_that_is_a_title_word_survives():
    assert person_variants("LORD, Michael")[0] == "MICHAEL LORD"
    assert match_name("Michael Lord", [person_variants("LORD, Michael")])[0] == "confirmed"
    assert person_variants("Mr Neil Sumner")[0] == "NEIL SUMNER"
    assert person_variants("SMITH, Dr John")[0] == "JOHN SMITH"


def test_company_suffix_variants_match():
    assert match_name("ACME LTD.", ["Acme Limited"], titles=False)[0] == "confirmed"
    assert match_name("THE ACME PLC", ["ACME PLC"], titles=False)[0] == "confirmed"


def test_variant_grouping_gives_a_suggestion_not_ambiguity():
    assert match_name("NEIL P SUMNERS", [["NEIL P SUMNER", "NEIL SUMNER"]]) == ("corrected", "NEIL P SUMNER")
    # two different officers equally close: ambiguous
    assert match_name("NEIL P SUMNERS", [["NEIL P SUMNER"], ["NEIL P SUMNEE"]])[0] == "unchecked"


def test_odd_officer_record_does_not_discard_the_rest():
    class C:
        def officers(self, n):
            return [{"name": 5}, {"name": "SUMNER, Neil"}, None]

        def pscs(self, n):
            return []
    c = names.officer_candidates(C(), "X")
    assert ["NEIL SUMNER"] in c["people"]


def test_register_lookup_is_capped_at_five_searches():
    searches = []

    class C:
        def officers(self, n):
            return []

        def pscs(self, n):
            return []

        def search_companies(self, q, limit=5):
            searches.append(q)
            return []
    rows = [{"raw_name": f"UNKNOWN HOLDER NUMBER {i} LIMITED", "normalised": f"X{i}", "entity_type": "company", "share_class": "O", "shares": 1}
            for i in range(9)]
    out = clean_holdings(C(), "X", rows, "ocr")
    assert len(searches) == names.MAX_COMPANY_SEARCHES == 5 and all(h["name_check"] == "unchecked" for h in out)


# 6. export
def _ok_sheet(captured):
    def h(req):
        captured.append((str(req.url), json.loads(req.content)))
        return httpx.Response(200, json={"spreadsheetId": "S"})
    return httpx.MockTransport(h)


def test_sheet_tabs_are_sized_to_the_data():
    res = {"investors": [{"investor": f"I{i}", "type": "company", "companies_held": 1,
                          "holdings": [{"company": "C", "number": "1", "shares": 1, "filed": "d", "link": "l"}]} for i in range(1500)]}
    cap = []
    create_google_sheet(res, token="t", transport=_ok_sheet(cap))
    sizes = {s["properties"]["title"]: s["properties"]["gridProperties"] for s in cap[0][1]["sheets"]}
    assert sizes["Investors"]["rowCount"] >= 1501 and sizes["Investors"]["columnCount"] >= 14
    assert sizes["Peers"]["rowCount"] >= 2


def test_sheet_create_retries_429_but_fill_retries_429_and_5xx():
    state, sleeps = {"n": 0}, []

    def h(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429)
        if state["n"] == 3:  # the fill call
            return httpx.Response(503)
        return httpx.Response(200, json={"spreadsheetId": "S"})
    out = create_google_sheet({"investors": []}, token="t", transport=httpx.MockTransport(h), sleep=sleeps.append)
    assert out["spreadsheet_id"] == "S" and sleeps == [2.0, 2.0] and state["n"] == 5  # create, create retry, fill 503, fill retry, formatting


def test_csv_file_has_bom_by_default_and_can_drop_it(tmp_path):
    res = {"investors": [{"investor": "Müller Capital", "type": "company", "companies_held": 1, "holdings": [{"company": "C"}]}]}
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    write_csv(res, str(a))
    write_csv(res, str(b), bom=False)
    assert (tmp_path / "a-holdings.csv").exists() and (tmp_path / "b-holdings.csv").exists()
    assert a.read_bytes().startswith(b"\xef\xbb\xbf") and not b.read_bytes().startswith(b"\xef\xbb\xbf")
    assert "Müller Capital" in a.read_text(encoding="utf-8-sig")


def test_export_tool_accepts_force_refresh(svc, monkeypatch):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc)
    server.export_ranked_investors(peer_companies=["10000001"])
    seen = []
    real = svc.rank_investors
    monkeypatch.setattr(svc, "rank_investors", lambda *a, **k: seen.append(k.get("force_refresh")) or real(*a, **k))
    server.export_ranked_investors(peer_companies=["10000001"], force_refresh=True)
    assert seen == [True]


# 7. housekeeping
def test_version_matches_pyproject():
    import pathlib
    import re
    text = (pathlib.Path(__file__).parent.parent / "pyproject.toml").read_text()
    assert re.search(r'^version = "%s"' % re.escape(__version__), text, re.M)


def test_no_duplicate_dead_regexes_in_funding():
    import pathlib
    src = (pathlib.Path(__file__).parent.parent / "src/ch_investors/funding.py").read_text()
    assert src.count("_WEAK = re.compile") == 1 and src.count("_MONEY = re.compile") == 1


def test_funding_leads_never_raise_on_any_exception():
    def boom(url, params):
        raise ZeroDivisionError("x")
    assert "ZeroDivisionError" in funding_leads("Oddbox Limited", boom)["note"]
