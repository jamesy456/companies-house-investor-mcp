"""v0.4.1 regression tests (mutation-checked by hand when written; not re-run for later versions)."""
import csv
import io
import json

import httpx
import pytest

from ch_investors import export
from ch_investors.client import CompaniesHouseClient, CompaniesHouseError, _retry_after
from ch_investors.db import Cache
from ch_investors.export import SheetsError, _grid, create_google_sheet, to_csv
from ch_investors.funding import extract_investors, parse_feed
from ch_investors.names import match_name
from ch_investors.normalise import normalise_name
from ch_investors.service import InvestorService


# ---- 1. funding hedges -------------------------------------------------------------------------------
NEG = [
    "Oddbox has not been backed by Atomico",
    "Oddbox hasn't raised funding led by Atomico",
    "Oddbox never secured funding led by Atomico",
    "Atomico rejects Oddbox funding round led by Atomico",
    "Atomico turns down Oddbox, funding led by Atomico",
    "Oddbox funding round led by Atomico falls through",
    "Atomico backs out of Oddbox funding round led by Atomico",
    "Atomico walks away from Oddbox funding round backed by Atomico",
    "Oddbox hopes to close funding round led by Atomico",
    "Oddbox looking to raise funding led by Atomico",
    "Oddbox wants funding backed by Atomico",
    "Oddbox aims for funding led by Atomico",
    "Oddbox seeking funding led by Atomico",
    "Oddbox will close funding round led by Atomico",
    "Oddbox to raise funding led by Atomico",
    "Oddbox is raising funding led by Atomico",
    "Sources say Oddbox funding round led by Atomico",
    "Oddbox funding round led by Atomico, says report",
    "Oddbox funding led by Atomico pending",
    "Oddbox funding led by Atomico subject to approval",
    "Oddbox funding round was not led by Atomico",
    "Oddbox funding may be led by Atomico",
    "Oddbox funding round led by Atomico may follow soon",
    "Oddbox funding led by Atomico will follow",
    "Oddbox funding round May raise from Atomico, backed by Atomico",
]


@pytest.mark.parametrize("h", NEG)
def test_negative_future_and_hedged_headlines_name_no_investor(h):
    assert extract_investors(h, "Oddbox Limited") == []


@pytest.mark.parametrize("h", [
    "Oddbox raises £5m in funding round led by Atomico in May",
    "Oddbox raises £5m, May 2026 round led by Atomico",
    "Oddbox raises £5m funding led by May Capital",
])
def test_month_may_and_may_capital_are_not_hedges(h):
    assert extract_investors(h, "Oddbox Limited"), h


def test_capital_And_splits_two_investors():
    got = extract_investors("Oddbox raises £5m funding led by Atomico And Balderton", "Oddbox Limited")
    assert got == ["Atomico", "Balderton"]


def test_hedged_flag_set_for_new_hedges():
    xml = ('<rss><channel><item><title>Oddbox hopes to raise £5m funding led by Atomico - FT</title>'
           '<link>https://x.example/a</link></item></channel></rss>')
    leads = parse_feed(xml, "Oddbox Limited")
    assert leads and leads[0]["hedged"] is True and leads[0]["investors_named"] == []


# ---- 2. malformed JSON ------------------------------------------------------------------------------
def make_client(handler):
    return CompaniesHouseClient(api_key="k", transport=httpx.MockTransport(handler), sleep=lambda s: None)


def test_null_and_non_dict_items_are_dropped():
    c = make_client(lambda r: httpx.Response(200, json={"items": [None, 3, "x", {"title": "A", "company_number": "00000001"}]}))
    assert c.search_companies("a") == [{"title": "A", "company_number": "00000001"}]
    assert c.filing_history("00000001") == [{"title": "A", "company_number": "00000001"}]
    assert c.officers("00000001") == [{"title": "A", "company_number": "00000001"}] and len(c.pscs("00000001")) == 1
    assert c.advanced_search(["1"]) == [{"title": "A", "company_number": "00000001"}]


def test_items_not_a_list_gives_empty():
    c = make_client(lambda r: httpx.Response(200, json={"items": "oops"}))
    assert c.search_companies("a") == [] and c.officers("00000001") == []


def test_company_returning_empty_object_raises_company_error_not_keyerror(tmp_path):
    c = make_client(lambda r: httpx.Response(200, json={}))
    svc = InvestorService(c, Cache(str(tmp_path / "d.sqlite")))
    with pytest.raises(CompaniesHouseError):
        svc.resolve_company("12345678")
    with pytest.raises(CompaniesHouseError):
        svc.find_peers(comparable="12345678")


def test_search_hits_without_number_are_skipped(tmp_path):
    def h(r):
        return httpx.Response(200, json={"items": [None, {"title": "ODDBOX LIMITED"}, {"title": "ODDBOX LIMITED", "company_number": "09999999"}]})
    svc = InvestorService(make_client(h), Cache(str(tmp_path / "d.sqlite")))
    assert svc.resolve_company("Oddbox Limited")["number"] == "09999999"


def test_advanced_search_items_missing_fields_do_not_crash(tmp_path):
    def h(r):
        return httpx.Response(200, json={"items": [{}, {"company_number": "1"}, {"company_number": "07000001", "company_name": "OK LTD"}]})
    svc = InvestorService(make_client(h), Cache(str(tmp_path / "d.sqlite")))
    peers, _ = svc.find_peers(sic_codes=["11070"])
    assert [p["number"] for p in peers] == ["07000001"]


# ---- 3. CSV leading zeros ---------------------------------------------------------------------------
def test_csv_has_text_safe_company_number_column():
    res = {"investors": [{"investor": "X", "type": "company", "companies_held": 1,
                          "holdings": [{"company": "C", "number": "04019196"}, {"company": "D", "number": "=1+1"}]}]}
    rows = list(csv.reader(io.StringIO(to_csv(res, "holdings"))))
    i = rows[0].index("Company no.")
    assert rows[1][i] == '="04019196"' and rows[2][i] == ""  # a non-number never becomes a formula


# ---- 4. cache ---------------------------------------------------------------------------------------
def test_v03_cache_without_current_version_is_rebuilt(tmp_path):
    import sqlite3
    p = str(tmp_path / "old.sqlite")
    db = sqlite3.connect(p)
    db.executescript("CREATE TABLE filings(company TEXT, transaction_id TEXT, form TEXT, filed TEXT, doc_url TEXT, method TEXT, note TEXT, total_shares INTEGER, fetched_at REAL);"
                     "CREATE TABLE holdings(company TEXT, transaction_id TEXT, raw_name TEXT, normalised TEXT, entity_type TEXT, share_class TEXT, shares INTEGER);"
                     "PRAGMA user_version = 6;")
    db.commit(); db.close()
    from ch_investors.db import PARSER_VERSION
    assert PARSER_VERSION >= 7
    c = Cache(p)
    cols = [r[1] for r in c.db.execute("PRAGMA table_info(filings)")]
    assert "caps" in cols


# ---- 6/7 misc ---------------------------------------------------------------------------------------
def test_create_is_not_retried_on_5xx_and_error_says_sheet_may_exist():
    calls = {"n": 0}

    def h(r):
        calls["n"] += 1
        return httpx.Response(503)
    with pytest.raises(SheetsError, match="may still have been created"):
        create_google_sheet({"investors": []}, token="t", transport=httpx.MockTransport(h), sleep=lambda s: None)
    assert calls["n"] == 1


def test_create_honours_retry_after_on_429():
    sleeps, state = [], {"n": 0}

    def h(r):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"spreadsheetId": "S"})
    create_google_sheet({"investors": []}, token="t", transport=httpx.MockTransport(h), sleep=sleeps.append)
    assert sleeps == [7.0]


def test_network_error_on_create_says_sheet_may_exist():
    def h(r):
        raise httpx.ReadTimeout("t")
    with pytest.raises(SheetsError, match="a sheet may exist"):
        create_google_sheet({"investors": []}, token="t", transport=httpx.MockTransport(h), sleep=lambda s: None)


def test_export_tool_rejects_bad_destination_before_ranking(monkeypatch):
    from ch_investors import server
    called = []
    monkeypatch.setattr(server, "svc", lambda: called.append(1))
    out = json.loads(server.export_ranked_investors(peer_companies=["x"], destination="pdf"))
    assert "destination" in out["error"] and not called


def test_cli_still_tries_sheet_when_csv_write_fails(monkeypatch, capsys, tmp_path):
    from ch_investors import cli, service
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.setenv("GOOGLE_SHEETS_ACCESS_TOKEN", "t")
    monkeypatch.setattr(service.InvestorService, "rank_investors", lambda self, *a, **k: {"investors": [], "peers": [], "peers_without_list": [], "peers_considered": 0, "peers_with_shareholder_list": 0, "caveats": []})
    seen = []
    monkeypatch.setattr(export, "create_google_sheet", lambda res, title: seen.append(1) or {"url": "https://s"})
    def boom(*a, **k):
        raise OSError(21, "Is a directory")
    monkeypatch.setattr(export, "write_csv", boom)  # the CSV write fails after the slow run (the up-front check cannot foresee every failure)
    rc = cli.main(["rank", "--peers", "x", "--csv", str(tmp_path / "f.csv"), "--sheet", "--overwrite"])
    assert seen == [1] and rc == 2


def test_retry_after_floor_is_one_second():
    assert _retry_after("0", 5) == 1.0 and _retry_after("-3", 5) == 1.0


@pytest.mark.parametrize("bad", ["../x", "123 456", "A" * 11, "", "12/34", "é1234567"])
def test_invalid_company_numbers_raise_company_error(bad):
    c = make_client(lambda r: httpx.Response(200, json={}))
    with pytest.raises(CompaniesHouseError):
        c.company(bad)
    with pytest.raises(CompaniesHouseError):
        c.filing_history(bad)


def test_grid_of_no_rows_does_not_crash():
    assert _grid([], 0)["columnCount"] == 1


def test_retry_days_inf_and_nan_fall_back(monkeypatch):
    from ch_investors.extract import _env_num
    for v in ("inf", "nan", "-inf", "1e999"):
        monkeypatch.setenv("X_DAYS", v)
        assert _env_num("X_DAYS", 14.0) == 14.0


def test_extract_cli_exits_nonzero_on_corrupt_pdf(tmp_path, capsys):
    from ch_investors import cli
    f = tmp_path / "bad.pdf"
    f.write_bytes(b"not a pdf at all")
    assert cli.main(["extract", str(f)]) == 2
    assert "could not read" in capsys.readouterr().err


@pytest.mark.parametrize("a,b", [("Michael Dame", "MICHAEL DAME"), ("Mr Michael Lord", "MICHAEL LORD"), ("Neil Sir", "NEIL SIR")])
def test_titles_only_stripped_at_start(a, b):
    assert match_name(a, [[b]]) == ("confirmed", a)
    from ch_investors.names import person_variants
    assert person_variants(a)[0] == b


def test_normalise_name_has_no_dangling_and():
    assert normalise_name("Acme & Co") == "ACME" == normalise_name("ACME AND CO")
    assert normalise_name("Smith & Jones Ltd") == "SMITH AND JONES"


@pytest.mark.parametrize("h", ["Denies Oddbox funding round led by Atomico", "DID NOT raise: Oddbox funding led by Atomico",
                               "Oddbox Cancels funding round led by Atomico", "Oddbox Funding Led By Atomico Cannot Close"])
def test_hedges_match_in_any_case(h):
    assert extract_investors(h, "Oddbox Limited") == []


def test_sheet_without_token_fails_before_ranking(monkeypatch, capsys):
    from ch_investors import cli, server
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.delenv("GOOGLE_SHEETS_ACCESS_TOKEN", raising=False)
    called = []
    monkeypatch.setattr(server, "svc", lambda: called.append(1))
    from ch_investors import service
    monkeypatch.setattr(service.InvestorService, "rank_investors", lambda self, *a, **k: called.append(2))
    assert cli.main(["rank", "--peers", "x", "--sheet"]) == 2 and "GOOGLE_SHEETS_ACCESS_TOKEN" in capsys.readouterr().err
    out = json.loads(server.export_ranked_investors(peer_companies=["x"], destination="sheet"))
    assert "GOOGLE_SHEETS_ACCESS_TOKEN" in out["error"] and called == []
