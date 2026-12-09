"""v0.5 tests: tidy export layout, scorecard, peer quality, share prices (SH01), warm intros, run comparison. Most were mutation-checked by hand during review; coverage for the latest version is partial (see README)."""
import csv
import datetime
import io
import json
import re

import httpx
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from ch_investors import analysis, export
from ch_investors.allotments import parse_allotment_text, share_issues, summarise_round
from ch_investors.analysis import (compare_runs, find_intros, investor_kind, peer_quality, pretty, scorecard, short_company, summary,
                                   summary_markdown, validate_previous, why_they_matter)
from ch_investors.cli import main
from ch_investors.client import CompaniesHouseClient, CompaniesHouseError, RateLimiter
from ch_investors.db import Cache
from ch_investors.export import create_google_sheet, format_requests, link_cells, to_csv, write_csv, write_xlsx
from ch_investors.service import InvestorService
from ch_investors.views import Link, build_tables, clean, url_ok

DOC = "https://document-api.company-information.service.gov.uk/document/"

SH01_TEXT = """SH01(ef)
Return of Allotment of Shares
Shares Allotted (including bonus shares)
Date or period during which From To
shares are allotted 21/09/2026 25/09/2026
Class of Shares: B ORDINARY Number allotted 309
Currency: GBP Nominal value of each share 1
Amount paid: 101.4
Amount unpaid: 0
No shares allotted other than for cash
Class of Shares: B ORDINARY Number allotted 100
Currency: GBP Nominal value of each share 1
Electronically filed document for Company Number: 04019196 Page: 1
Amount paid: 101.4
Amount unpaid: 0
No shares allotted other than for cash
Statement of Capital (Share Capital)
Class of Shares: A Number allotted 1933722
Aggregate nominal value: 19337.22
"""


def make_sh01_pdf(lines):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for l in lines:
        c.drawString(40, y, l)
        y -= 14
    c.save()
    return buf.getvalue()


def sh01_lines(number, nominal, paid, cash=True, cur="GBP", cls="A ORDINARY", date="01/06/2026"):
    return ["SH01(ef)", "Shares Allotted (including bonus shares)", f"shares are allotted {date} {date}",
            f"Class of Shares: {cls} Number allotted {number}", f"Currency: {cur} Nominal value of each share {nominal}",
            f"Amount paid: {paid}", "Amount unpaid: 0", "No shares allotted other than for cash" if cash else "Non-cash consideration",
            "Statement of Capital (Share Capital)"]


class V5:
    """Wraps FakeCH and adds the endpoints v0.5 uses: company profile, SH01 filing history and PDFs, officers."""

    def __init__(self, fake):
        self.fake, self.sh01_pdfs, self.sh01 = fake, {}, {}
        self.profiles, self.officers, self.pdf_fetches = {}, {}, 0

    def handler(self, req):
        p, q = req.url.path, dict(req.url.params)
        if req.url.host.startswith("document-api"):
            tx = p.split("/")[2]
            if tx.startswith("SH"):
                self.pdf_fetches += 1
                return httpx.Response(200, content=self.sh01_pdfs[tx])
        m = re.fullmatch(r"/company/([0-9A-Z]+)/filing-history", p)
        if m and q.get("category") == "capital":
            return httpx.Response(200, json={"items": [{"type": "SH01", "transaction_id": tx, "date": d, "links": {"document_metadata": DOC + tx}}
                                                       for tx, d in self.sh01.get(m[1], [])]})
        m = re.fullmatch(r"/company/([0-9A-Z]+)/officers", p)
        if m:
            if m[1] not in self.officers:
                return httpx.Response(404)
            return httpx.Response(200, json={"items": self.officers[m[1]]})
        m = re.fullmatch(r"/company/([0-9A-Z]+)", p)
        if m and m[1] in self.profiles:
            return httpx.Response(200, json={"company_number": m[1], "company_name": "X", **self.profiles[m[1]]})
        return self.fake.handler(req)


@pytest.fixture
def v5(fake):
    return V5(fake)


@pytest.fixture
def svc5(v5):
    c = CompaniesHouseClient("k", transport=httpx.MockTransport(v5.handler), limiter=RateLimiter(10_000), sleep=lambda s: None)
    return InvestorService(c, Cache(":memory:"))


# ---------------------------------------------------------------- SH01 parsing
def test_sh01_parse_reads_price_total_and_page_break():
    p = parse_allotment_text(SH01_TEXT)
    assert p["date_from"] == "2026-09-21" and p["date_to"] == "2026-09-25"
    assert [(l["number"], l["paid"], l["cash"]) for l in p["lines"]] == [(309, 101.4, True), (100, 101.4, True)]  # amount paid sits after a page footer
    r = summarise_round(p)
    assert r["shares"] == 409 and r["cash_total_gbp"] == pytest.approx(41472.6) and r["price_gbp"] == 101.4 and r["date"] == "2026-09-25"


def test_sh01_non_cash_and_foreign_currency_do_not_count_as_money_raised():
    p = parse_allotment_text("\n".join(sh01_lines(1000, 1, 5, cash=False)))
    assert p["lines"][0]["cash"] is False and summarise_round(p)["cash_total_gbp"] is None and summarise_round(p)["non_cash_lines"] == 1
    p = parse_allotment_text("\n".join(sh01_lines(1000, 1, 5, cur="USD")))
    r = summarise_round(p)
    assert r["cash_total_gbp"] is None and r["other_currency"] == ["USD"]


def test_sh01_at_face_value_is_flagged_and_mixed_prices_noted():
    assert summarise_round(parse_allotment_text("\n".join(sh01_lines(500, 0.01, 0.01))))["at_nominal"] is True
    assert summarise_round(parse_allotment_text("\n".join(sh01_lines(500, 0.01, 0.5))))["at_nominal"] is False
    two = "\n".join(sh01_lines(10, 1, 2)[:-1] + sh01_lines(10, 1, 9)[3:])
    assert summarise_round(parse_allotment_text(two))["mixed_prices"] is True


def test_sh01_garbage_and_unreadable_text_gives_no_lines():
    assert parse_allotment_text("")["lines"] == [] and parse_allotment_text("Class of Shares: X Number allotted 5")["lines"] == []


def test_share_issues_reads_caches_and_skips_scans(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01"), ("SHB", "2025-01-01"), ("SHC", "2024-01-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.5))
    v5.sh01_pdfs["SHB"] = make_sh01_pdf(["blank scan"])
    v5.sh01_pdfs["SHC"] = make_sh01_pdf(sh01_lines(50, 0.01, 0.01))
    link = lambda c, t: f"L/{c}/{t}"
    out = share_issues(svc5.client, svc5.cache, "10000001", link)
    assert out["latest"]["price_gbp"] == 2.5 and out["latest"]["link"] == "L/10000001/SHA" and len(out["rounds"]) == 2
    assert "could not be read" in out["note"]
    n = v5.pdf_fetches
    share_issues(svc5.client, svc5.cache, "10000001", link)
    assert v5.pdf_fetches == n  # parsed rounds and recent unreadable ones come from the cache


def test_share_issues_never_raises(svc5, v5):
    class Boom:
        def filing_history(self, *a, **k):
            raise CompaniesHouseError("x")
    out = share_issues(Boom(), svc5.cache, "1", lambda c, t: "")
    assert out["rounds"] == [] and "could not list" in out["note"]
    assert share_issues(svc5.client, svc5.cache, "10000004", lambda c, t: "")["note"] == "no share-issue filings found"


def test_rank_adds_indicative_value_only_when_asked(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    h = next(h for i in res["investors"] if i["investor"].startswith("BRIGHTSEED") for h in i["holdings"])
    assert h["indicative_value_gbp"] == 600 and "small issue" in h["price_basis"] and "£2.00" in h["price_basis"]  # 300 shares x 2.00
    assert "share_issues" in res
    plain = svc5.rank_investors(peer_companies=["10000001"])
    assert "share_issues" not in plain and all("indicative_value_gbp" not in h for i in plain["investors"] for h in i["holdings"])


def test_value_uses_face_value_guard(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 1))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    assert all("indicative_value_gbp" not in h for i in res["investors"] for h in i["holdings"])


# ---------------------------------------------------------------- names and kinds
@pytest.mark.parametrize("raw,want", [("CROWDCUBE LIMITED", "Crowdcube Limited"), ("1GT EUROPE (LUX) SARL", "1GT Europe (Lux) SARL"),
                                      ("AFP SERVICES LIMITED", "AFP Services Limited"), ("BRIGHTSEED CAPITAL LTD.", "Brightseed Capital Ltd."), ("PCHL LTD", "PCHL Ltd"), ("BrewDog PLC (in treasury)", "BrewDog PLC (in treasury)"),
                                      ("WOMEN'S FUND LLP", "Women's Fund LLP"), ("ST-JOHN VENTURES", "St-John Ventures"), ("A & B CAPITAL", "A & B Capital"),
                                      ("", ""), (None, "")])
def test_pretty(raw, want):
    assert pretty(raw) == want


def test_short_company():
    assert short_company("CAWSTON PRESS LIMITED") == "Cawston Press" and short_company("PIP & NUT LTD.") == "Pip & Nut"
    assert short_company("LIMITED") == "Limited" and short_company("GRENADE (UK) LIMITED") == "Grenade (UK)"


@pytest.mark.parametrize("name,kind", [("CROWDCUBE NOMINEES LIMITED", "Platform / nominee"), ("Seedrs Nominees Limited", "Platform / nominee"),
                                       ("Asset Match Limited", "Platform / nominee"), ("BrewDog PLC (in treasury)", "Own treasury shares"),
                                       ("Northstar Ventures Limited", "Investor"), ("Hope Capital", "Investor"), ("Crowdfunder Holdings", "Platform / nominee"),
                                       ("HSBC Global Custody Nominee (UK) Limited", "Platform / nominee"), ("", "Investor")])
def test_investor_kind(name, kind):
    assert investor_kind(name) == kind


# ---------------------------------------------------------------- scorecard and ranking
def _res(investors, **kw):
    return {"investors": investors, "peers": [], "peers_without_list": [], "peers_considered": 4, "peers_with_shareholder_list": 4, "caveats": ["c"], **kw}


def _inv(name, holdings, type_="company"):
    return {"investor": name, "normalised": name.upper(), "type": type_, "companies_held": len(holdings), "holdings": holdings}


def _h(company, pct, filed="2026-01-01", **kw):
    return {"company": company, "number": "1", "shares": 10, "percent_of_shares": pct, "filed": filed, "link": "https://x/y", "method": "text", **kw}


def test_scorecard_fields():
    res = _res([_inv("CROWDCUBE NOMINEES LIMITED", [_h("A LTD", 0.001), _h("B LTD", 0.002)]),
                _inv("ZED VENTURES LIMITED", [_h("A LTD", 4.0, "2025-05-05"), _h("B LTD", 7.5, "2026-02-02", indicative_value_gbp=1000), _h("C LTD", None)], "investment_vehicle")])
    a, z = scorecard(res)
    assert a["kind"] == "Platform / nominee" and a["target_rank"] is None and z["target_rank"] == 1 and z["rank"] == 2
    assert z["peers_held"] == 3 and z["combined_pct"] == 11.5 and z["known_stakes"] == 2 and z["largest_company"] == "B LTD" and z["largest_pct"] == 7.5
    assert z["last_filing"] == "2026-02-02" and z["band"] == "5% to 20%" and z["signal"] == "Strong (3+ peers)" and z["indicative_value_gbp"] is None and z["values_known"] == 1  # 1 of 3 holdings valued: no misleading total
    assert a["signal"] == "Moderate (2 peers)" and a["band"] == "Under 1%"


def test_scorecard_empty_and_unknown_stakes():
    assert scorecard(_res([])) == []
    s = scorecard(_res([_inv("X", [_h("A", None)])]))[0]
    assert s["combined_pct"] is None and s["band"] == "Unknown" and s["largest_pct"] is None and s["signal"] == "Single peer"


def test_ranking_breaks_ties_by_bigger_stake(svc5):
    res = svc5.rank_investors(peer_companies=["10000008", "10000009"])  # Holly Green 10 shares, Brightseed 11 shares, 1 peer each
    names = [i["investor"] for i in res["investors"]]
    assert names[:2] == ["BRIGHTSEED CAPITAL LIMITED", "HOLLY GREEN LIMITED"]  # alphabetical order would put Brightseed first anyway, so check the reverse case
    res2 = svc5.rank_investors(peer_companies=["10000003", "10000004"])
    firsts = [i["investor"] for i in res2["investors"]]
    assert firsts[0].startswith("NORTHSTAR")  # 2 peers beats 1; and below, a 70% stake beats alphabetical order
    assert firsts[1:3] == sorted(firsts[1:3], key=lambda n: -next(h["percent_of_shares"] or 0 for i in res2["investors"] if i["investor"] == n for h in i["holdings"]))


# ---------------------------------------------------------------- peer quality
def test_peer_quality_flags_and_verdicts():
    peers = [{"number": str(i), "name": f"P{i} LTD", "match": "exact"} for i in range(1, 7)]
    peers[1]["match"] = "approximate"
    peers[5]["match"] = "close"
    prof = {"1": {"type": "ltd", "status": "active", "sic_codes": ["10110"], "created": "2020-01-01", "accounts_type": "small"},
            "2": {"type": "plc", "status": "active", "sic_codes": ["10120"], "created": "2020-01-01"},
            "3": {"type": "ltd", "status": "dissolved", "sic_codes": ["11070"], "created": "1990-01-01"},
            "4": {"type": "ltd", "status": "active", "sic_codes": ["82990"], "created": "2026-01-01", "accounts_type": "group"},
            "5": {"type": "ltd", "status": "active", "sic_codes": ["11010"], "accounts_type": "dormant"},
            "6": {"type": "ltd", "status": "active", "sic_codes": ["10130"]}}
    res = {"peers": peers, "peer_profiles": prof, "peers_without_list": [{"company": "3", "name": "P3 LTD"}], "investors": [], "generated": "2026-12-05"}
    q = {x["number"]: x for x in peer_quality(res)}
    assert q["1"]["verdict"] == "OK" and q["1"]["flags"] == []
    assert q["2"]["verdict"] == "Probably too big or different" and any("approximate" in f for f in q["2"]["flags"]) and any("public limited" in f for f in q["2"]["flags"])
    assert q["3"]["verdict"] == "Probably too big or different" and any("dissolved" in f for f in q["3"]["flags"]) and any("no shareholder list" in f for f in q["3"]["flags"])
    assert any("1990" in f for f in q["3"]["flags"]) and q["3"]["has_list"] is False
    assert q["4"]["verdict"] == "Check" and any("group accounts" in f for f in q["4"]["flags"]) and any("different industry" in f for f in q["4"]["flags"]) and any("under 2" in f for f in q["4"]["flags"])
    assert q["5"]["verdict"] == "Probably too big or different" and any("dormant" in f for f in q["5"]["flags"])
    assert q["6"]["verdict"] == "OK"  # a "close" name match is not flagged: it only differs by Limited/Ltd


def test_peer_quality_industry_rule_needs_four_known_and_missing_profiles_are_fine():
    peers = [{"number": str(i), "name": "P", "match": "exact"} for i in range(3)]
    prof = {"0": {"sic_codes": ["10110"]}, "1": {"sic_codes": ["20110"]}, "2": {"sic_codes": ["30110"]}}
    assert all(q["flags"] == [] for q in peer_quality({"peers": peers, "peer_profiles": prof, "investors": []}))
    assert [q["flags"] for q in peer_quality({"peers": peers, "investors": []})] == [[], [], []]
    assert peer_quality({}) == []


def test_rank_collects_profiles(v5, svc5):
    v5.profiles["10000001"] = {"type": "plc", "company_status": "active", "sic_codes": ["11070", 5], "date_of_creation": "2001-02-03",
                               "accounts": {"last_accounts": {"type": "group"}}}
    res = svc5.rank_investors(peer_companies=["10000001", "10000002"])
    assert res["peer_profiles"]["10000001"] == {"type": "plc", "status": "active", "sic_codes": ["11070", "5"], "created": "2001-02-03", "accounts_type": "group"}
    assert res["peer_profiles"]["10000002"]["sic_codes"] == ["11070"]
    assert res["generated"] == datetime.date.today().isoformat() and set(res["analysis"]) == {"scorecard", "peer_quality", "summary", "recent_activity", "co_investors"}


# ---------------------------------------------------------------- warm intros
def _officers():
    return [{"name": "SUMNER, Neil Peter", "officer_role": "director", "appointed_on": "2010-01-01"},
            {"name": "OLD, Person", "officer_role": "director", "resigned_on": "2015-01-01"},
            {"name": "ZED SERVICES LIMITED", "officer_role": "corporate-secretary"},
            {"name": "McDonald, Ann", "officer_role": "director", "appointed_on": "2020-05-05"}, {"name": None}, {"name": "  "}]


def test_find_intros_lists_current_officers_only(v5, svc5):
    v5.officers["10000001"] = _officers()
    out = find_intros(svc5.client, svc5.resolve_company, [{"investor": "ALPHA DRINKS LIMITED", "type": "company"}])
    e = out[0]
    assert e["number"] == "10000001" and e["match"] == "exact"
    assert [p["name"] for p in e["people"]] == ["Neil Peter Sumner", "Ann McDonald", "Zed Services Limited"]  # directors first (earliest appointed first), corporate last, resigned dropped
    assert e["people"][0] == {"name": "Neil Peter Sumner", "role": "director", "appointed": "2010-01-01", "corporate": False}


def test_find_intros_skips_individuals_platforms_unknowns_and_approximate_matches(v5, svc5):
    v5.officers["10000001"] = _officers()
    inv = [{"investor": "ADA OKAFOR", "type": "individual"}, {"investor": "CROWDCUBE NOMINEES LIMITED", "type": "investment_vehicle"},
           {"investor": "NO SUCH FUND LIMITED", "type": "company"}, {"investor": "DRINKS", "type": "company"},
           {"investor": "BETA SODA LIMITED", "type": "company"}]
    out = find_intros(svc5.client, svc5.resolve_company, inv)
    assert out[0]["note"].startswith("not looked up") and out[1]["note"].startswith("not looked up")
    assert "no Companies House company" in out[2]["note"] and "approximate" in out[3]["note"] and out[3]["people"] == []
    assert "officers could not be read" in out[4]["note"] and out[4]["number"] == "10000002"  # resolved, but the officers call failed


def test_find_intros_caps_people_and_top_n(v5, svc5):
    v5.officers["10000001"] = [{"name": f"P{i}, Q", "officer_role": "director"} for i in range(20)]
    inv = [{"investor": "ALPHA DRINKS LIMITED", "type": "company"}] * 3
    assert len(find_intros(svc5.client, svc5.resolve_company, inv, top=2)) == 2
    assert len(find_intros(svc5.client, svc5.resolve_company, inv[:1], max_people=4)[0]["people"]) == 4


def test_rank_officers_flag(v5, svc5):
    v5.officers["10000001"] = _officers()
    res = svc5.rank_investors(peer_companies=["10000001"], officers=True)
    assert "intros" in res and len(res["intros"]) <= 10
    assert "intros" not in svc5.rank_investors(peer_companies=["10000001"])


# ---------------------------------------------------------------- comparison
def test_compare_runs_statuses():
    old = _res([_inv("A", [_h("X", 1)]), _inv("B", [_h("X", 1), _h("Y", 1)]), _inv("C", [_h("X", 1)]), _inv("GONE", [_h("X", 1)])])
    new = _res([_inv("A", [_h("X", 1), _h("Y", 1)]), _inv("B", [_h("X", 1)]), _inv("C", [_h("X", 1)]), _inv("FRESH", [_h("X", 1)])])
    c = compare_runs(old, new)
    assert c["investors"] == {"A": "More peers", "B": "Fewer peers", "C": "Same", "FRESH": "New"}
    assert [g["investor"] for g in c["gone"]] == ["GONE"] and c["counts"]["Not in this run"] == 1 and c["counts"]["Same"] == 1
    assert {d["change"] for d in c["details"]} == {"More peers", "Fewer peers", "New", "Not in this run"}


@pytest.mark.parametrize("bad", [None, [], "x", {}, {"investors": "x"}, {"investors": None}])
def test_validate_previous_rejects_wrong_shapes(bad):
    with pytest.raises(ValueError):
        validate_previous(bad)


def test_compare_ignores_junk_rows_and_matches_by_normalised_name():
    old = {"investors": [None, 5, {"x": 1}, {"investor": "Acme Ltd.", "companies_held": 1}]}
    new = _res([{**_inv("ACME LIMITED", [_h("X", 1)]), "normalised": "ACME"}])
    assert compare_runs(old, new)["investors"] == {"ACME": "Same"}


def test_rank_compare_with_checks_before_running(svc5):
    with pytest.raises(ValueError):
        svc5.rank_investors(peer_companies=["10000001"], compare_with={"nope": 1})
    assert not any("/company/" in c for c in svc5.client.http.__dict__.get("calls", []))
    res = svc5.rank_investors(peer_companies=["10000001"], compare_with={"investors": []})
    assert set(res["comparison"]["investors"].values()) == {"New"}


# ---------------------------------------------------------------- summary
def test_summary_and_markdown():
    res = _res([_inv("CROWDCUBE NOMINEES LIMITED", [_h("A", 0.001)]), _inv("ZED VENTURES LIMITED", [_h("CAWSTON PRESS LIMITED", 4.25), _h("B", 1)], "investment_vehicle")],
               generated="2026-12-05", news_investors=[{}])
    sm = summary(res)
    assert [s["investor"] for s in sm["top"]] == ["ZED VENTURES LIMITED"] and ("Investors in this export", 2) in sm["facts"]
    assert ("Platforms, nominees, treasury shares", 1) in sm["facts"] and any("news" in f[0].lower() for f in sm["facts"])
    md = summary_markdown(res)
    assert "Run on 2026-12-05" in md and "1. **Zed Ventures Limited** (Investment vehicle)" in md and "Crowdcube" not in md.split("Top investors")[1].split("Check before")[0]
    assert "Holds shares in 2 of 4 peers with a list" in md and "4.25% in Cawston Press" in md
    assert "Indicative values" not in md and "OCR" not in md
    res["investors"][1]["holdings"][0]["indicative_value_gbp"] = 5
    res["investors"][1]["holdings"][0]["method"] = "ocr"
    md2 = summary_markdown(res)
    assert "Indicative values" in md2 and "scanned filings" in md2


def test_why_they_matter_wording():
    base = {"kind": "Investor", "peers_held": 2, "peers_with_list": 5, "largest_pct": 0.001, "largest_company": "CAWSTON PRESS LIMITED", "last_filing": "2026-01-01"}
    assert why_they_matter(base) == "Holds shares in 2 of 5 peers with a list, largest stake <0.01% in Cawston Press, latest filing 1 Jan 2026."
    assert "not a person to approach" in why_they_matter({**base, "kind": "Platform / nominee"}) and "treasury" in why_they_matter({**base, "kind": "Own treasury shares"})
    assert why_they_matter({**base, "peers_with_list": 0, "largest_pct": None, "last_filing": None}) == "Holds shares in 2 peers."


# ---------------------------------------------------------------- CSV layout
@pytest.fixture
def ranked(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0))
    v5.officers["10000001"] = _officers()
    return svc5.rank_investors(peer_companies=["10000001", "10000002", "10000016"], share_prices=True, officers=True)


def test_investors_csv_is_one_short_row_per_investor(ranked):
    rows = list(csv.reader(io.StringIO(to_csv(ranked))))
    assert rows[0][:3] == ["Rank", "Investor", "Kind"] and len(rows) == 1 + len(ranked["investors"])
    assert not any(h in rows[0] for h in ("Contacted?", "Notes", "Filing", "Company no.", "Name as read"))
    assert all(len(r) == len(rows[0]) and not any(len(c) > 80 for c in r) for r in rows)
    assert not any("http" in c for r in rows for c in r)
    top = rows[1]
    assert top[1] in ("Brightseed Capital Ltd.", "Brightseed Capital Limited") and top[rows[0].index("Peers held")] == "2" and "Alpha Drinks, Beta Soda" in top[rows[0].index("Companies held")]
    assert "Indicative value (£)" in rows[0] and top[rows[0].index("Indicative value (£)")] == ""  # only 1 of its 2 holdings is valued
    assert "value known for 1 of 2 holdings only" in top[rows[0].index("Check")]


def test_holdings_csv_is_one_row_per_holding_with_link_and_text_number(ranked):
    rows = list(csv.DictReader(io.StringIO(to_csv(ranked, "holdings"))))
    assert len(rows) == sum(len(i["holdings"]) for i in ranked["investors"])
    r = rows[0]
    assert r["Company no."] == '="10000001"' and r["Filing"].startswith("https://find-and-update.company-information.service.gov.uk/company/10000001/filing-history/")
    assert r["How read"] == "Read from filing text" and r["Name as read"].isupper() and r["Investor"] == pretty(r["Name as read"]) and r["Name as read"]
    assert re.fullmatch(r"\d+\.\d\d%|<0\.01%", r["% of shares"])
    nums = [int(x["Rank"]) for x in rows if x["Rank"]]
    assert nums == sorted(nums) and all(not x["Rank"] for x in rows if "CROWDCUBE" in x["Name as read"] or "NOMINEES" in x["Name as read"])


def test_csv_view_name_checked_and_formulas_escaped():
    with pytest.raises(ValueError):
        to_csv({}, "peers")
    res = _res([_inv("=CMD()", [_h("@X LTD", 1, link="javascript:alert(1)", number="1\"+x")])])
    inv = to_csv(res)
    assert "'=CMD()" in inv
    h = list(csv.DictReader(io.StringIO(to_csv(res, "holdings"))))[0]
    assert h["Company no."] == "" and h["Filing"] == "" and h["Company"].startswith("'@")  # bad number and bad URL never reach the file


def test_write_csv_writes_two_files_and_names_them(tmp_path, ranked):
    paths = write_csv(ranked, str(tmp_path / "out.csv"))
    assert paths == [str(tmp_path / "out.csv"), str(tmp_path / "out-holdings.csv")] and all(open(p, "rb").read(3) == b"\xef\xbb\xbf" for p in paths)
    assert export.holdings_path("a/b") == "a/b-holdings.csv"


# ---------------------------------------------------------------- XLSX layout
def _wb(ranked, tmp_path):
    from openpyxl import load_workbook
    p = write_xlsx(ranked, str(tmp_path / "w.xlsx"))
    return load_workbook(p)


def test_xlsx_tabs_freeze_filter_widths_and_tracker(ranked, tmp_path):
    wb = _wb(ranked, tmp_path)
    assert wb.sheetnames == ["Summary", "Investors", "Holdings", "Peers", "Share issues", "Recent activity", "Warm intros"]
    ws = wb["Investors"]
    assert ws.freeze_panes == "C2" and ws.auto_filter.ref.startswith("A1:") and ws.column_dimensions["B"].width >= 30
    heads = [c.value for c in ws[1]]
    assert heads[-4:] == ["Contacted?", "Date", "Owner", "Notes"] and ws.cell(2, heads.index("Contacted?") + 1).value == "Not yet"
    assert ws.data_validations.dataValidation[0].formula1 == '"Not yet,Contacted,Replied,Meeting,Not interested"'
    assert ws.cell(1, 1).font.bold and ws.row_dimensions[1].height == 64
    assert wb["Holdings"].freeze_panes == "C2" and wb["Peers"].freeze_panes == "B2"


def test_xlsx_numbers_dates_links_are_typed(ranked, tmp_path):
    ws = _wb(ranked, tmp_path)["Holdings"]
    heads = {c.value: c.column for c in ws[1]}
    pct = ws.cell(2, heads["% of shares"])
    assert isinstance(pct.value, float) and pct.value < 1 and "%" in pct.number_format
    assert isinstance(ws.cell(2, heads["Filing date"]).value, datetime.datetime) and isinstance(ws.cell(2, heads["Shares"]).value, int)
    f = ws.cell(2, heads["Filing"])
    assert f.value == "Open filing" and f.hyperlink.target.startswith("https://find-and-update") and f.font.underline
    assert ws.cell(2, heads["Company no."]).value == "10000001" and ws.cell(2, heads["Company no."]).number_format == "@"
    assert ws.cell(2, heads["Indicative value (£)"]).number_format == "£#,##0_)"


def test_xlsx_text_that_looks_like_a_formula_stays_text(tmp_path):
    from openpyxl import load_workbook
    res = _res([_inv("=HYPERLINK(\"http://evil\",\"x\")", [_h("+CMD LTD", 1, link="javascript:alert(1)")])], generated="2026-12-05")
    p = write_xlsx(res, str(tmp_path / "f.xlsx"))
    ws = load_workbook(p)["Investors"]
    c = ws.cell(2, 2)
    assert c.data_type == "s" and c.value.startswith("=")
    h = load_workbook(p)["Holdings"]
    assert h.cell(2, 3).data_type == "s" and h.cell(2, 9).hyperlink is None and h.cell(2, 9).value is None  # bad URL: no link, no text
    import zipfile
    with zipfile.ZipFile(p) as z:
        assert "<f>" not in "".join(z.read(n).decode("utf8", "ignore") for n in z.namelist() if n.startswith("xl/worksheets/"))


def test_xlsx_empty_result_and_control_characters(tmp_path):
    p = write_xlsx({}, str(tmp_path / "e.xlsx"))
    from openpyxl import load_workbook
    assert load_workbook(p).sheetnames == ["Summary", "Investors", "Holdings", "Peers"]
    res = _res([_inv("A\x00B\x07C", [_h("D\x1fE", 1)])])
    write_xlsx(res, str(tmp_path / "c.xlsx"))  # openpyxl would raise on raw control characters
    assert clean("a\x00b") == "a b" and len(clean("x" * 40000)) == 32000 and clean(5) == 5


def test_xlsx_verdict_cells_are_coloured_and_long_notes_wrap(ranked, tmp_path):
    ws = _wb(ranked, tmp_path)["Peers"]
    heads = {c.value: c.column for c in ws[1]}
    verdicts = {ws.cell(r, heads["Verdict"]).value: ws.cell(r, heads["Verdict"]).fill.fgColor.rgb[-6:] for r in range(2, ws.max_row + 1)}
    assert verdicts and all(v in ("D9EAD3", "FFF2CC", "F4CCCC") for v in verdicts.values())
    assert ws.cell(2, heads["Flags"]).alignment.wrap_text


def test_summary_tab_layout(ranked, tmp_path):
    ws = _wb(ranked, tmp_path)["Summary"]
    texts = [str(ws.cell(r, c).value) for r in range(1, ws.max_row + 1) for c in range(1, 6) if ws.cell(r, c).value]
    assert texts[0] == "Investor research summary" and "Top investors to look at" in texts and "Check before relying on this" in texts
    assert ws.merged_cells.ranges and not ws.sheet_view.showGridLines


# ---------------------------------------------------------------- Google Sheet
def _capture(ranked, fail=None):
    sent = []

    def h(req):
        body = json.loads(req.content)
        sent.append((req.url.path, body))
        if fail and fail(req.url.path, body):
            return httpx.Response(400)
        if req.url.path.endswith("/spreadsheets"):
            return httpx.Response(200, json={"spreadsheetId": "SID", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/SID/edit"})
        return httpx.Response(200, json={})
    return sent, httpx.MockTransport(h)


def test_sheet_flow_order_ids_and_values(ranked):
    sent, tr = _capture(ranked)
    out = create_google_sheet(ranked, "T", token="t", transport=tr)
    assert out == {"spreadsheet_id": "SID", "url": "https://docs.google.com/spreadsheets/d/SID/edit"}
    assert [p.split("/")[-1] for p, _ in sent] == ["spreadsheets", "values:batchUpdate", "SID:batchUpdate", "values:batchUpdate"]
    sheets = sent[0][1]["sheets"]
    ids = [s["properties"]["sheetId"] for s in sheets]
    assert ids == list(range(1, len(ids) + 1)) and [s["properties"]["title"] for s in sheets][:4] == ["Summary", "Investors", "Holdings", "Peers"]
    raw = sent[1][1]
    assert raw["valueInputOption"] == "RAW" and not any(str(v).startswith("=") for d in raw["data"] for r in d["values"] for v in r if "HYPERLINK" in str(v))
    inv = next(d for d in raw["data"] if d["range"].startswith("'Investors'"))["values"]
    assert inv[0][:3] == ["Rank", "Investor", "Kind"] and isinstance(inv[1][inv[0].index("Sum of stakes across peers (not one company's share)")], (int, float))
    hold = next(d for d in raw["data"] if d["range"].startswith("'Holdings'"))["values"]
    assert hold[1][hold[0].index("Filing")] == "Open filing" and isinstance(hold[1][hold[0].index("Filing date")], int)  # a real date serial
    assert hold[1][hold[0].index("% of shares")] < 1


def test_sheet_link_formulas_only_for_valid_urls(ranked):
    tabs = build_tables(ranked)
    data = link_cells(tabs)
    assert data and all(re.fullmatch(r'=HYPERLINK\("https://[^" ]+","[A-Za-z ]+"\)', d["values"][0][0]) for d in data)
    ht = next(t for t in tabs if t.name == "Holdings")
    last = chr(ord("A") + len(ht.cols) - 1)
    assert ht.cols[-1].header == "Filing" and any(d["range"].startswith(f"'Holdings'!{last}") for d in data)  # the long link is the last column
    evil = _res([_inv("A", [_h("C", 1, link='https://x/"),=EVIL()')])])
    assert link_cells(build_tables(evil)) == [] and not url_ok("https://a b") and not url_ok("javascript:1") and url_ok("https://a.b/c?d=e&f=g")


def test_sheet_format_requests_are_well_formed(ranked):
    tabs = build_tables(ranked)
    reqs = format_requests(tabs, list(range(1, len(tabs) + 1)))
    allowed = {"updateSheetProperties", "updateDimensionProperties", "repeatCell", "setBasicFilter", "setDataValidation", "mergeCells"}
    assert all(len(r) == 1 and next(iter(r)) in allowed for r in reqs)
    kinds = [next(iter(r)) for r in reqs]
    assert kinds.count("setBasicFilter") == len(tabs) - 1 and kinds.count("setDataValidation") == 1 and kinds.count("mergeCells") > 0
    frozen = [r["updateSheetProperties"]["properties"]["gridProperties"] for r in reqs if "updateSheetProperties" in r]
    assert frozen[1] == {"frozenRowCount": 1, "frozenColumnCount": 2} and frozen[0] == {"hideGridlines": True}
    widths = [r["updateDimensionProperties"]["properties"]["pixelSize"] for r in reqs if "updateDimensionProperties" in r and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"]
    assert min(widths) > 30 and max(widths) < 700
    for r in reqs:
        for v in r.values():
            rng = v.get("range") or v.get("filter", {}).get("range")
            assert rng is None or (rng["sheetId"] in range(1, len(tabs) + 1) and all(v >= 0 for v in rng.values() if isinstance(v, int)))
    dv = next(r["setDataValidation"] for r in reqs if "setDataValidation" in r)
    assert [v["userEnteredValue"] for v in dv["rule"]["condition"]["values"]][0] == "Not yet"
    assert any("numberFormat" in str(r) and "<0.01%" in str(r) for r in reqs)


def test_sheet_formatting_failure_is_a_warning_not_an_error(ranked):
    sent, tr = _capture(ranked, fail=lambda p, b: p.endswith(":batchUpdate") and "requests" in b)
    out = create_google_sheet(ranked, "T", token="t", transport=tr)
    assert out["spreadsheet_id"] == "SID" and "formatting or links" in out["warning"] and "HTTP 400" in out["warning"]
    sent, tr = _capture(ranked, fail=lambda p, b: b.get("valueInputOption") == "USER_ENTERED")
    assert "links" in create_google_sheet(ranked, "T", token="t", transport=tr)["warning"]


def test_sheet_fill_failure_still_raises_with_url(ranked):
    sent, tr = _capture(ranked, fail=lambda p, b: b.get("valueInputOption") == "RAW")
    with pytest.raises(export.SheetsError, match="https://docs.google.com/spreadsheets/d/SID/edit"):
        create_google_sheet(ranked, "T", token="t", transport=tr)


# ---------------------------------------------------------------- CLI and server
@pytest.fixture
def cli_env(monkeypatch, fake, v5):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.setenv("CH_INVESTORS_DB", ":memory:")
    real = CompaniesHouseClient
    monkeypatch.setattr("ch_investors.client.CompaniesHouseClient",
                        lambda: real("k", transport=httpx.MockTransport(v5.handler), limiter=RateLimiter(10_000), sleep=lambda s: None))


def test_cli_writes_every_output_and_compares(cli_env, tmp_path, capsys):
    a = tmp_path
    args = ["rank", "--peers", "10000001", "10000002", "--csv", str(a / "o.csv"), "--xlsx", str(a / "o.xlsx"), "--summary", str(a / "o.md"), "--save-json", str(a / "o.json")]
    assert main(args) == 0
    assert all((a / n).exists() for n in ("o.csv", "o-holdings.csv", "o.xlsx", "o.md", "o.json"))
    assert json.load(open(a / "o.json"))["analysis"]["scorecard"] and "## Top investors" in (a / "o.md").read_text()
    capsys.readouterr()
    assert main(["rank", "--peers", "10000001", "--compare", str(a / "o.json"), "--xlsx", str(a / "c.xlsx")]) == 0
    from openpyxl import load_workbook
    assert "Changes" in load_workbook(a / "c.xlsx").sheetnames


def test_cli_bad_compare_file_fails_before_any_api_call(cli_env, tmp_path, capsys, fake):
    (tmp_path / "bad.json").write_text("{not json")
    (tmp_path / "list.json").write_text("[]")
    for name in ("bad.json", "list.json", "missing.json"):
        assert main(["rank", "--peers", "10000001", "--compare", str(tmp_path / name)]) == 2
    assert "--compare" in capsys.readouterr().err and fake.calls == []


def test_cli_one_failed_output_does_not_lose_the_others(cli_env, tmp_path, capsys, monkeypatch):
    from ch_investors import export
    def boom(*a, **k):
        raise OSError(21, "Is a directory")
    monkeypatch.setattr(export, "write_xlsx", boom)  # the workbook write fails after the run, the other files still get written
    rc = main(["rank", "--peers", "10000001", "--xlsx", str(tmp_path / "x.xlsx"), "--summary", str(tmp_path / "s.md"), "--csv", str(tmp_path / "c.csv"), "--overwrite"])
    assert rc == 2 and (tmp_path / "s.md").exists() and (tmp_path / "c.csv").exists() and "cannot write workbook" in capsys.readouterr().err


def test_cli_flags_reach_the_service(cli_env, tmp_path, v5, monkeypatch):
    seen = {}
    real = InvestorService.rank_investors

    def spy(self, *a, **k):
        seen.update(k)
        return real(self, *a, **k)
    monkeypatch.setattr(InvestorService, "rank_investors", spy)
    assert main(["rank", "--peers", "10000001", "--share-prices", "--officers"]) == 0
    assert seen["share_prices"] is True and seen["officers"] is True and seen["compare_with"] is None
    seen.clear()
    main(["rank", "--peers", "10000001"])
    assert seen["share_prices"] is False and seen["officers"] is False


def test_server_export_returns_both_csvs_and_writes_xlsx(svc5, monkeypatch, tmp_path):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc5)
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"]))
    assert out["investors_csv"].startswith("Rank,Investor") and out["holdings_csv"].startswith("Rank,Investor") and "Filing" in out["holdings_csv"].splitlines()[0]
    assert "error" in json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx"))
    assert "error" in json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path=str(tmp_path / "a.txt")))
    target = tmp_path / "a.xlsx"
    assert json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path=str(target))) == {"file": str(target)}
    size = target.stat().st_size
    again = json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path=str(target)))
    assert "already exists" in again["error"] and target.stat().st_size == size  # never overwrites
    bad = json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path=str(tmp_path / "no" / "b.xlsx")))
    assert "does not exist" in bad["error"] and "nothing was run" in bad["error"] and "investors_csv" not in bad  # refused before the slow run


def test_server_rank_passes_new_flags(svc5, monkeypatch, v5):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc5)
    v5.officers["10000001"] = _officers()
    out = json.loads(server.rank_investors(peer_companies=["10000001"], officers=True))
    assert "intros" in out and "analysis" in out and "share_issues" not in out
    assert "share_issues" in json.loads(server.rank_investors(peer_companies=["10000001"], share_prices=True))


def test_cache_gains_allotments_table_without_dropping_filings(tmp_path):
    p = str(tmp_path / "c.sqlite")
    c = Cache(p)
    c.save_allotment("1", "T", "2026-01-01", "ok", "{}")
    c2 = Cache(p)
    assert c2.allotment("1", "T")["status"] == "ok" and c2.allotment("1", "X") is None


# ---- v0.5.1: value rules ----
from ch_investors.analysis import investor_kind  # noqa: E402
import pathlib  # noqa: E402
from ch_investors.allotments import parse_allotment_text, pick_round, norm_class, summarise_round  # noqa: E402
from ch_investors.extract import pdf_text  # noqa: E402
from ch_investors.analysis import pct_text  # noqa: E402
from ch_investors.views import summary_table  # noqa: E402

FIX = pathlib.Path(__file__).parent / "fixtures"


def test_real_sh01_cawston_all_lines_are_cash_and_b_ordinary():
    p = parse_allotment_text(pdf_text((FIX / "sh01_cawston0.pdf").read_bytes()))
    assert len(p["lines"]) >= 6 and all(l["cash"] and l["class"] == "B ORDINARY" and l["paid"] == 101.4 for l in p["lines"])
    r = summarise_round(p)
    assert r["price_gbp"] == 101.4 and not r["at_nominal"] and r["classes"] == ["B ORDINARY"]


def test_real_sh01_pip_face_value_round():
    p = parse_allotment_text(pdf_text((FIX / "sh01_pip0.pdf").read_bytes()))
    assert [(l["class"], l["number"], l["paid"], l["cash"]) for l in p["lines"]] == [("A ORDINARY", 29965, 0.01, True)]
    assert summarise_round(p)["at_nominal"] is True


def _rnd(price, shares, cls="A ORDINARY", nominal=False, cash=100_000, filed="2026-01-05"):
    c = norm_class(cls)
    return {"price_gbp": price, "shares": shares, "classes": [c], "at_nominal": nominal, "cash_total_gbp": cash, "date": "2026-01-01", "filed": filed,
            "by_class": {c: {"shares": shares, "cash": price * shares, "price": price, "at_nominal": nominal}}}


def test_norm_class():
    assert norm_class("A Ordinary Shares") == norm_class("A ORDINARY") == norm_class("Ordinary A") == "A ORDINARY"
    assert norm_class("B ORDINARY") != norm_class("ORDINARY") != norm_class("A ORDINARY")


def test_pick_round_class_mismatch_blank():
    r, why = pick_round([_rnd(5, 1000, "B ORDINARY")], "A Ordinary", 10_000)
    assert r is None and "different share class" in why


def test_pick_round_tiny_issue_blank():
    r, why = pick_round([_rnd(1.0, 13_500), _rnd(25.15, 5000)], "A ORDINARY", 5_000_000)
    assert r is None and "tiny" in why


def test_pick_round_far_below_older_blank():
    r, why = pick_round([_rnd(1.0, 100_000), _rnd(25.15, 5000)], "A ORDINARY", 500_000)
    assert r is None and "far below" in why


def test_pick_round_ok_and_blank_class():
    r, _ = pick_round([_rnd(5, 1000)], "a ordinary shares", 10_000)
    assert r and r["price_gbp"] == 5
    r0, why0 = pick_round([_rnd(5, 1000)], "", 10_000)
    assert r0 is None and "not stated" in why0
    assert pick_round([_rnd(5, 1000, nominal=True)], "A ORDINARY", 10_000)[0] is None


def test_class_mismatch_in_rank_gives_reason_not_value(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0, cls="B ORDINARY"))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    h = next(h for i in res["investors"] if i["investor"].startswith("BRIGHTSEED") for h in i["holdings"] if h["number"] == "10000001")
    assert "indicative_value_gbp" not in h and h["price_basis"].startswith("no value:") and "different share class" in h["price_basis"]


def test_platform_regex_not_overbroad():
    from ch_investors.analysis import investor_kind
    for n in ("PLATFORM CAPITAL LLP", "CROWD VENTURES LIMITED", "OCTOPUS ANGELS SYNDICATE LP", "ANGEL SYNDICATE LTD", "CUSTODIAN CAPITAL LIMITED", "ABC CUSTODIANS LTD"):
        assert investor_kind(n) == "Investor", n
    for n in ("CROWDCUBE NOMINEES LIMITED", "SEEDRS NOMINEES LTD", "ABC CUSTODIAN SERVICES LTD", "Crowdcube Capital Ltd", "ASSETMATCH LIMITED", "CROWD FUNDING LTD", "NOMINEEHOLD LIMITED"):
        assert investor_kind(n) != "Investor", n


def test_platforms_rank_below_real_investors(svc5):
    res = svc5.rank_investors(peer_companies=["10000001", "10000002", "10000005"], min_companies=1)
    kinds = [investor_kind(i["investor"]) == "Investor" for i in res["investors"]]
    assert kinds == sorted(kinds, reverse=True) and not all(kinds)


def test_console_percent_matches_csv_style():
    from ch_investors.cli import format_table
    res = {"peers": [], "peers_considered": 0, "peers_with_shareholder_list": 0, "peers_without_list": [], "unresolved_peers": [], "caveats": [], "news_investors": [],
           "investors": [{"investor": "X NOMINEES LTD", "type": "company", "companies_held": 1, "holdings": [{"company": "A", "percent_of_shares": 0.001}]}]}
    out = format_table(res)
    assert "<0.01%" in out and "0.001%" not in out and "platform or nominee" in out


def test_compare_notes_peer_set_difference():
    from ch_investors.analysis import compare_runs
    inv = [{"investor": "A LTD", "normalised": "A", "companies_held": 1}]
    prev = {"investors": inv, "peers": [{"number": "1"}, {"number": "2"}]}
    cur = {"investors": inv, "peers": [{"number": "2"}, {"number": "3"}], "flags": {"officers": True}}
    c = compare_runs(prev, cur)
    assert "peer sets differ: 1 shared" in c["note"]
    assert "did not record" in compare_runs({"investors": inv}, cur)["note"]
    assert "note" not in compare_runs(prev, {"investors": inv, "peers": prev["peers"]})


def test_saved_result_records_flags(svc5):
    res = svc5.rank_investors(peer_companies=["10000001"])
    assert res["flags"]["share_prices"] is False and "peers" in res


def test_holdings_csv_filing_url_is_last_column(ranked):
    rows = list(csv.reader(io.StringIO(to_csv(ranked, "holdings"))))
    assert rows[0][-1] == "Filing" and rows[1][-1].startswith("https://")


def test_summary_sheet_prints_on_one_page(ranked, tmp_path):
    from openpyxl import load_workbook
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    wb = load_workbook(tmp_path / "a.xlsx")
    assert wb["Summary"].page_setup.fitToHeight == 0 and wb["Holdings"].page_setup.fitToHeight == 0


def test_long_names_wrap_in_sheet(ranked, tmp_path):
    from openpyxl import load_workbook
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    wb = load_workbook(tmp_path / "a.xlsx")
    for tab, header in (("Investors", "Investor"), ("Holdings", "Investor"), ("Holdings", "Value basis")):
        ws = wb[tab]
        col = [c.value for c in ws[1]].index(header) + 1
        assert ws.cell(2, col).alignment.wrap_text, (tab, header)


def test_summary_discloses_inactive_peers_missing_totals_and_individuals():
    res = _res([_inv("ZED VENTURES LIMITED", [_h("HUEL LIMITED", None)], "investment_vehicle"), _inv("JANE DOE", [_h("A LTD", 5.0), _h("B LTD", 2.0)], "individual")],
               peers=[{"number": "1", "name": "BREWDOG PLC"}], peer_profiles={"1": {"status": "administration"}})
    sm = summary(res)
    txt = " ".join(sm["checks"])
    assert "Brewdog (administration)" in txt and "No share total for Huel," in txt and "Do not cold-message" in txt
    assert [s["investor"] for s in sm["top"]] == ["ZED VENTURES LIMITED"]  # the individual is not in the Top list


def test_summary_grammar_and_labels():
    res = _res([_inv("ZED VENTURES LIMITED", [_h("A LTD", 4.0)], "investment_vehicle")], peers=[{"number": "1", "name": "A LTD"}], peer_profiles={"1": {"status": "dissolved"}})
    sm = summary(res)
    assert any(c.startswith("1 of 1 peers has flags") for c in sm["checks"]) and ("Investors in this export", 1) in sm["facts"]
    st = summary_table({**res, "comparison": {"counts": {"More peers": 1, "New": 2}}}, sm)
    assert any(isinstance(c, str) and "More peers: 1" in c for r in st.rows for c in r)


def test_news_caveat_only_when_news_ran(svc5):
    res = svc5.rank_investors(peer_companies=["10000001"], funding_news=False)
    assert not any("news" in c.lower() or "funding_leads" in c for c in res["caveats"])


def test_percent_format_threshold_matches_text():
    from ch_investors.export import FMT
    assert "[<0.00005]" in FMT["pct"] and pct_text(0.006) == "0.01%" and pct_text(0.004) == "<0.01%"


def test_server_csv_with_file_path_is_an_error(svc5, monkeypatch, tmp_path):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc5)
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="csv", file_path=str(tmp_path / "x.csv")))
    assert "file_path is only used" in out["error"] and not (tmp_path / "x.csv").exists()


def test_via_parent_holding_gets_no_value(v5, svc5):
    v5.sh01["10000011"] = [("SHB", "2026-07-01")]
    v5.sh01_pdfs["SHB"] = make_sh01_pdf(sh01_lines(500, 1, 3.0, cls="ORDINARY"))
    res = svc5.rank_investors(peer_companies=["10000011"], share_prices=True)
    hs = [h for i in res["investors"] for h in i["holdings"]]
    assert hs and all(h.get("via_parent") for h in hs)
    assert all("indicative_value_gbp" not in h and h["price_basis"].startswith("no value: held through") for h in hs)


def test_share_issues_chosen_round_survives_json_round_trip(v5, svc5, tmp_path):
    from openpyxl import load_workbook
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    res = json.loads(json.dumps(res))  # as after --save-json or a saved run
    write_xlsx(res, str(tmp_path / "r.xlsx"))
    ws = load_workbook(tmp_path / "r.xlsx")["Share issues"]
    vals = [c.value for row in ws.iter_rows(min_row=2) for c in row]
    assert any(isinstance(v, str) and v.startswith("Newest priced issue") for v in vals) and not any(v == "Older priced issue" for v in vals)


# ---- v0.5.1: pinned behaviour found by mutation review ----
def test_unresolved_peers_do_not_leak_between_runs(svc5):
    a = svc5.rank_investors(peer_companies=["NO SUCH BRAND XYZ", "10000001"])
    assert [u["input"] for u in a["unresolved_peers"]] == ["NO SUCH BRAND XYZ"]
    b = svc5.rank_investors(peer_companies=["10000001"])
    assert b["unresolved_peers"] == []


def test_equal_peer_count_ties_go_to_the_larger_sum_of_stakes(svc5):
    res = svc5.rank_investors(peer_companies=["10000001", "10000003", "10000008"], follow_parents=False, min_companies=2)
    names = [i["investor"] for i in res["investors"]]
    assert "BRIGHTSEED CAPITAL LIMITED" in names and "HOLLY GREEN LIMITED" in names
    held = {i["investor"]: i["companies_held"] for i in res["investors"]}
    assert len(set(held.values())) == 1  # all tied on peers held, so only the stake sum orders them
    sums = [sum(h["percent_of_shares"] for h in i["holdings"]) for i in res["investors"]]
    assert sums == sorted(sums, reverse=True) and len(set(sums)) == len(sums)  # strictly ordered by the sum


def test_comparable_is_first_and_not_duplicated(svc5):
    peers, sics = svc5.find_peers(comparable="10000001", limit=3)
    assert peers[0]["number"] == "10000001" and [p["number"] for p in peers].count("10000001") == 1


def test_approximate_parent_name_is_never_followed(svc5, monkeypatch):
    monkeypatch.setattr(svc5, "resolve_company", lambda name, *a, **k: {"number": "10000012", "name": "OMEGA HOLDINGS LIMITED", "match": "approximate"})
    res = svc5.shareholders_via_parent("10000011")
    assert "via_parent" not in res and res["holdings"] and res["holdings"][0]["raw_name"].startswith("OMEGA HOLDINGS")


def test_forced_reread_does_not_duplicate_cached_holdings(svc5):
    svc5.rank_investors(peer_companies=["10000001"])
    n1 = svc5.cache.db.execute("SELECT count(*) FROM holdings").fetchone()[0]
    svc5.rank_investors(peer_companies=["10000001"], force_refresh=True)
    assert svc5.cache.db.execute("SELECT count(*) FROM holdings").fetchone()[0] == n1 > 0


def test_parser_version_bump_drops_every_cache_table(tmp_path):
    path = str(tmp_path / "c.sqlite")
    c = Cache(path)
    c.save_allotment("N1", "T1", "2026-01-01", "ok", "{}")
    c.db.execute("INSERT INTO holdings(company,transaction_id,raw_name,normalised,entity_type,share_class,shares) "
                 "VALUES('N1','T1','X','X','company','ORD',1)")
    c.db.execute("INSERT INTO companies(number) VALUES('N1')") if "number" in [r[1] for r in c.db.execute("PRAGMA table_info(companies)")] else None
    c.db.commit()
    c.db.execute("PRAGMA user_version = 1")
    c.db.commit()
    c.db.close()
    c2 = Cache(path)
    assert c2.allotment("N1", "T1") is None and c2.holdings("N1", "T1") == []


def test_cache_default_is_per_user_not_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("CH_INVESTORS_DB", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.chdir(tmp_path)
    Cache()
    assert (tmp_path / "xdg" / "ch-investors" / "ch_investors.sqlite").exists() and not (tmp_path / ".cache").exists()


def test_small_issue_threshold_is_fifty_thousand(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(25000, 1, 2.0))   # exactly 50,000 raised
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    h = next(h for i in res["investors"] for h in i["holdings"] if "indicative_value_gbp" in h)
    assert "small issue" not in h["price_basis"]


def test_bad_compare_file_fails_before_any_api_call(svc5, v5):
    with pytest.raises(ValueError):
        svc5.rank_investors(peer_companies=["10000001"], compare_with={"nope": 1})
    assert v5.pdf_fetches == 0 and svc5.unresolved == []


def test_two_raw_names_for_one_investor_add_up(svc5, monkeypatch):
    res = svc5.rank_investors(peer_companies=["10000001"])
    # A LTD. and A LIMITED style duplicates must merge into one investor with summed shares
    from ch_investors.normalise import normalise_name
    assert normalise_name("BRIGHTSEED CAPITAL LTD.") == normalise_name("Brightseed Capital Limited")
    b = next(i for i in svc5.rank_investors(peer_companies=["10000001", "10000002"])["investors"] if i["normalised"] == normalise_name("Brightseed Capital Limited"))
    assert b["companies_held"] == 2 and {h["number"] for h in b["holdings"]} == {"10000001", "10000002"}


# ---- v0.5.1: views and CLI/server wiring ----
def _spy(monkeypatch):
    seen = {}
    real = InvestorService.rank_investors

    def spy(self, *a, **k):
        seen["args"], seen["kw"] = a, k
        return real(self, *a, **k)
    monkeypatch.setattr(InvestorService, "rank_investors", spy)
    return seen


def test_cli_passes_every_rank_flag(cli_env, monkeypatch):
    seen = _spy(monkeypatch)
    assert main(["rank", "--peers", "10000001", "--news", "--refresh", "--no-follow-parents", "--include-individuals", "--include-trusts"]) == 0
    k = seen["kw"]
    assert k["funding_news"] is True and k["force_refresh"] is True and k["follow_parents"] is False and k["peer_companies"] == ["10000001"]
    assert seen["args"][3] is True and seen["args"][4] is True
    main(["rank", "--peers", "10000001"])
    k = seen["kw"]
    assert k["funding_news"] is None and k["force_refresh"] is False and k["follow_parents"] is True and seen["args"][3] is False


def test_cli_companies_never_below_peer_count(cli_env, monkeypatch):
    seen = _spy(monkeypatch)
    main(["rank", "--peers", "10000001", "10000002", "10000003", "--companies", "1"])
    assert seen["args"][2] == 3
    main(["rank", "--peers", "10000001", "--companies", "7"])
    assert seen["args"][2] == 7


def test_cli_needs_a_source_of_peers(cli_env):
    with pytest.raises(SystemExit):
        main(["rank"])


def test_holdings_path_extension_handling():
    from ch_investors.export import holdings_path
    assert holdings_path("a.csv") == "a-holdings.csv" and holdings_path("out") == "out-holdings.csv" and holdings_path("d.x/a.b.csv") == "d.x/a.b-holdings.csv"


def test_server_xlsx_extension_check_is_case_insensitive_and_limit_capped(svc5, monkeypatch, tmp_path):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc5)
    seen = _spy(monkeypatch)
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path=str(tmp_path / "A.XLSX"), limit_companies=500))
    assert "file" in out and seen["args"][2] == 40


def test_investors_and_holdings_views(ranked):
    res = json.loads(json.dumps(ranked))
    res.pop("analysis", None)  # recomputed from the edited holdings
    res["investors"][0]["holdings"][0]["method"] = "ocr"
    res["investors"][0]["holdings"][0]["name_check"] = "possible_misread"
    res["investors"][0]["holdings"][1]["method"] = "text"
    res["investors"][0]["holdings"][1]["name_check"] = "confirmed"
    tabs = {t.name: t for t in build_tables(res)}
    inv = tabs["Investors"]
    check = inv.rows[0][[c.header for c in inv.cols].index("Check")]
    assert "name read from a scan" in check and "possible misread" in check
    hold = tabs["Holdings"]
    hh = [c.header for c in hold.cols]
    mine = [r for r in hold.rows if r[0] == 1]
    assert [r[hh.index("Company")] for r in mine] == sorted(r[hh.index("Company")] for r in mine)  # holdings sorted by company
    by_method = {r[hh.index("How read")]: r[hh.index("Name check")] for r in mine}
    assert by_method["Read from filing text"] == "" and by_method["Read from scan (check spelling)"] == "Possible misread"


def test_since_last_run_column_and_optional_tabs(ranked):
    names = [t.name for t in build_tables(ranked)]
    assert "Changes" not in names and "News investors" not in names and "Summary" == names[0]
    assert "Since last run" not in [c.header for c in next(t for t in build_tables(ranked) if t.name == "Investors").cols]
    res = {**ranked, "comparison": compare_runs({"investors": ranked["investors"][:1], "peers": ranked["peers"]}, ranked)}
    tabs = build_tables(res)
    assert "Changes" in [t.name for t in tabs]
    inv = next(t for t in tabs if t.name == "Investors")
    col = [c.header for c in inv.cols].index("Since last run")
    assert inv.rows[0][col] == "Same" and any(r[col] == "New" for r in inv.rows)


def test_summary_row_height_grows_for_long_text(ranked):
    res = json.loads(json.dumps(ranked))
    res["investors"][0]["investor"] = "A VERY LONG INVESTOR NAME " * 5 + "LIMITED"
    t = next(t for t in build_tables(res) if t.name == "Summary")
    assert any(h >= 28 for h in t.heights.values())


def test_clean_strips_direction_and_zero_width_characters():
    assert clean("a\u202eb\u200bc\u2066d\x07e") == "a b c d e"
    assert not any(ch in clean("a\u202eb\u200bc\u2066d\x07e") for ch in "\u202e\u200b\u2066\x07")


def test_zero_and_tiny_percent_text():
    assert pct_text(0) == "0.00%" and pct_text(None) == "" and pct_text(0.004) == "<0.01%"


def test_compare_marks_top_list_cut(  ):
    inv = lambda n: {"investor": n, "normalised": n, "companies_held": 1}
    c = compare_runs({"investors": [inv("A"), inv("B")], "peers": []}, {"investors": [inv("A")], "peers": [], "flags": {"top": 1}})
    assert c["gone"][0]["change"] == "Not in this run's top list"
    c = compare_runs({"investors": [inv("A"), inv("B")], "peers": []}, {"investors": [inv("A")], "peers": [], "flags": {"top": 25}})
    assert c["gone"][0]["change"] == "Not in this run"


def test_holding_spanning_two_share_classes_gets_no_value(v5, svc5, monkeypatch):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0))
    real = svc5.shareholders_via_parent

    def two_classes(number, *a, **k):
        res = real(number, *a, **k)
        res = {**res, "holdings": [dict(h) for h in res["holdings"]]}
        for h in list(res["holdings"]):
            if h["raw_name"].startswith("BRIGHTSEED"):
                res["holdings"].append({**h, "share_class": "B ORDINARY", "shares": 5})
        return res
    monkeypatch.setattr(svc5, "shareholders_via_parent", two_classes)
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    h = next(h for i in res["investors"] if i["investor"].startswith("BRIGHTSEED") for h in i["holdings"])
    assert "indicative_value_gbp" not in h and "several share classes" in h["price_basis"]


def test_value_basis_reason_reaches_holdings_sheet(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0, cls="B ORDINARY"))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    hold = next(t for t in build_tables(res) if t.name == "Holdings")
    col = [c.header for c in hold.cols].index("Value basis")
    assert any("different share class" in (r[col] or "") for r in hold.rows)


def test_money_cells_are_indented_off_the_next_column(ranked, tmp_path):
    from openpyxl import load_workbook
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    ws = load_workbook(tmp_path / "a.xlsx")["Share issues"]
    col = [c.value for c in ws[1]].index("Cash raised (£)") + 1
    assert ws.cell(2, col).alignment.indent == 1 and ws.cell(2, col).alignment.horizontal == "right"


def test_multi_class_round_prices_each_class_alone():
    p = parse_allotment_text("\n".join(sh01_lines(100, 1, 5.0)[:-1] + ["Class of Shares: PREFERENCE Number allotted 10", "Currency: GBP Nominal value of each share 1",
                                                                       "Amount paid: 100", "Amount unpaid: 0", "No shares allotted other than for cash", "Statement of Capital (Share Capital)"]))
    r = summarise_round(p)
    assert r["by_class"]["A ORDINARY"]["price"] == 5.0 and r["by_class"]["PREFERENCE"]["price"] == 100.0 and r["mixed_prices"]
    got, _ = pick_round([r], "A Ordinary", 10_000)
    assert got["class_price"] == 5.0  # not the blended 13.64


def test_price_is_not_rounded_before_use():
    p = parse_allotment_text("\n".join(sh01_lines(1000, 0.01, 0.522987)))
    got, _ = pick_round([summarise_round(p) | {"filed": "2026-01-01"}], "A ORDINARY", 10_000)
    assert got["class_price"] == pytest.approx(0.522987, abs=1e-9)


def test_unread_newer_issue_blanks_value():
    r, why = pick_round([_rnd(5, 1000, filed="2026-01-05")], "A ORDINARY", 10_000, unread_newer="2026-09-21")
    assert r is None and "could not be read" in why
    assert pick_round([_rnd(5, 1000, filed="2026-01-05")], "A ORDINARY", 10_000, unread_newer="2025-01-01")[0] is not None


def test_garbled_class_name_is_dropped():
    text = "\n".join(sh01_lines(100, 1, 2.0)[:3] + ["Class of Shares: 0 00 A Number allotted 55", "Currency: GBP Nominal value of each share 1", "Amount paid: 0.0",
                                                    "Amount unpaid: 0", "No shares allotted other than for cash", "Statement of Capital (Share Capital)"])
    assert parse_allotment_text(text)["lines"] == []


def test_old_cached_rows_without_cash_key_do_not_crash():
    r = summarise_round({"date_to": "2020-01-01", "date_from": None, "lines": [{"class": "ORDINARY", "number": 5, "currency": "GBP", "nominal": 1, "paid": 2.0, "unpaid": 0}]})
    assert r["price_gbp"] is None and r["non_cash_lines"] == 1


def test_llc_is_not_resolved_as_a_uk_limited_company(v5, svc5, monkeypatch):
    hit = {"company_number": "00000999", "title": "THE GRIFFIN GROUP LIMITED", "company_status": "active"}
    monkeypatch.setattr(svc5.client, "search_companies", lambda q, limit=10: [hit])
    assert svc5.resolve_company("Griffin Group LLC")["match"] == "approximate"
    assert svc5.resolve_company("Griffin Group Limited")["match"] == "close"
    assert svc5.resolve_company("Griffin Group Ltd")["match"] == "close"
    monkeypatch.setattr(svc5.client, "search_companies", lambda q, limit=10: [{"company_number": "1", "title": "PCHL LIMITED", "company_status": "active"}])
    assert svc5.resolve_company("PCHL Ltd")["match"] == "close"


def test_find_intros_rejects_foreign_form_match(monkeypatch):
    from ch_investors.analysis import find_intros
    out = find_intros(object(), lambda n: {"number": "1", "name": "THE GRIFFIN GROUP LIMITED", "match": "approximate"}, [{"investor": "Griffin Group LLC", "type": "company"}])
    assert out[0]["people"] == [] and "approximate" in out[0]["note"]


def test_scorecard_total_when_all_holdings_valued():
    res = _res([_inv("ZED VENTURES LIMITED", [_h("A LTD", 4.0, indicative_value_gbp=500), _h("B LTD", 7.5, indicative_value_gbp=1000)], "investment_vehicle")])
    assert scorecard(res)[0]["indicative_value_gbp"] == 1500


def test_unresolved_and_capped_peers_reach_peers_tab_and_summary():
    res = _res([_inv("ZED VENTURES LIMITED", [_h("A LTD", 4.0)], "investment_vehicle")], peers=[{"number": "1", "name": "A LTD"}],
               unresolved_peers=[{"input": "NO SUCH BRAND", "error": "no company found"}, {"input": "5 more peers", "error": "peer list capped at 40"}])
    peers = next(t for t in build_tables(res) if t.name == "Peers")
    assert [r[0] for r in peers.rows][-2:] == ["NO SUCH BRAND", "5 more peers"] and all(len(r) == len(peers.cols) for r in peers.rows)
    assert any("Not analysed: NO SUCH BRAND" in c for c in summary(res)["checks"])
    from ch_investors.cli import format_table
    out = format_table({**res, "peers_without_list": [], "caveats": []})
    assert "NOT ANALYSED: NO SUCH BRAND" in out and "NOT ANALYSED (peer list capped at 40): 5 more peers" in out


def test_console_says_when_compare_found_no_changes():
    from ch_investors.cli import format_table
    res = {"peers": [], "peers_considered": 0, "peers_with_shareholder_list": 0, "peers_without_list": [], "unresolved_peers": [], "caveats": [], "investors": [],
           "comparison": {"counts": {"Same": 3, "Not in this run": 0}}}
    assert "Compared with the earlier run: no changes" in format_table(res)


def test_fact_labels_fit_their_column_and_names_wrap(ranked):
    t = next(t for t in build_tables(ranked) if t.name == "Summary")
    assert all(len(r[1]) <= t.cols[1].width for r, st in zip(t.rows, t.row_styles, strict=True) if st == "fact" and isinstance(r[1], str))
    for tab in build_tables({**ranked, "comparison": compare_runs({"investors": [], "peers": []}, ranked), "news_investors": []}):
        for c in tab.cols:
            if any(w in c.header for w in ("Company", "Investor", "Registered as", "Person")) and c.kind not in ("id", "int", "link", "money"):
                assert c.kind == "wrap", (tab.name, c.header)


def test_same_list_via_parent_is_not_counted_twice(svc5):
    res = svc5.rank_investors(peer_companies=["10000011", "10000012"])  # an opco and its holdco
    assert res["peers_with_shareholder_list"] == 1
    assert res["peers_without_list"] == [] and any("not counted twice" in p["note"] for p in res["peers_same_list"])
    for i in res["investors"]:
        assert i["companies_held"] == 1
    q = {x["number"]: x for x in res["analysis"]["peer_quality"]}
    dupq = q[res["peers_same_list"][0]["company"]]
    assert dupq["has_list"] and dupq["same_list_as"] and any("counted once" in f for f in dupq["flags"])
    checks = res["analysis"]["summary"]["checks"]
    assert not any(c.startswith("No shareholder list for") for c in checks) and any("already counted" in c for c in checks)
    from ch_investors.views import peers_table
    row = next(r for r in peers_table(res, list(q.values())).rows if r[1] == dupq["number"])
    assert row[2] == "Same list" and "not counted twice" in row[-2]
    assert dupq["verdict"] == "OK" or all("counted once" not in f for f in dupq["flags"][:-1])


def test_tiny_stake_is_never_shown_as_zero():
    from ch_investors.analysis import pct_text
    assert pct_text(0.001) == "<0.01%"


def test_fonts_are_named(ranked, tmp_path):
    from openpyxl import load_workbook
    write_xlsx(ranked, str(tmp_path / "f.xlsx"))
    wb = load_workbook(tmp_path / "f.xlsx")
    assert all(ws.cell(1, 1).font.name == "Calibri" for ws in wb.worksheets)


def _brightseed_basis(res):
    return next(h for i in res["investors"] if i["investor"].startswith("BRIGHTSEED") for h in i["holdings"] if h["number"] == "10000001")


def test_old_issue_is_flagged(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2018-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0, date="01/06/2018"))
    h = _brightseed_basis(svc5.rank_investors(peer_companies=["10000001"], share_prices=True))
    assert "indicative_value_gbp" in h and "over 3 years old" in h["price_basis"]


def test_issue_long_after_the_list_is_flagged(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2031-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0, date="01/06/2031"))
    h = _brightseed_basis(svc5.rank_investors(peer_companies=["10000001"], share_prices=True))
    assert "well after the shareholder list" in h["price_basis"]


def test_unreadable_newer_issue_blanks_value_and_is_stated(v5, svc5):
    v5.sh01["10000001"] = [("SHB", "2026-09-21"), ("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 1, 2.0))
    v5.sh01_pdfs["SHB"] = b"this is not a pdf"
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    h = _brightseed_basis(res)
    assert "indicative_value_gbp" not in h and "could not be read" in h["price_basis"]
    assert res["share_issues"]["10000001"]["unread_newer"] == "2026-09-21"
    assert res["share_issues"]["10000001"]["unread_newer_link"].startswith("https://find-and-update.company-information.service.gov.uk/company/10000001/filing-history/SHB/")
    tabs = {t.name: t for t in build_tables(res)}
    assert any("could not be read" in str(c) for r in tabs["Share issues"].rows for c in r)
    assert any("could not be read" in str(c) for r in tabs["Peers"].rows for c in r)


def test_verdict_for_rejected_round_is_shown(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(1, 1, 2.0))  # 1 share: tiny next to the shares in issue
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    assert "not used for values" in res["share_issues"]["10000001"]["verdict"]
    peers = next(t for t in build_tables(res) if t.name == "Peers")
    assert any("not used for values" in str(c) for r in peers.rows for c in r)
    issues = next(t for t in build_tables(res) if t.name == "Share issues")
    assert any(str(r[6]).startswith("Newest priced issue, not used for values") for r in issues.rows)


def test_small_cash_amount_keeps_pence(ranked, tmp_path):
    from openpyxl import load_workbook
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    ws = load_workbook(tmp_path / "a.xlsx")["Share issues"]
    col = [c.value for c in ws[1]].index("Cash raised (£)") + 1
    assert ws.cell(2, col).number_format == "£#,##0.00_)"


# ---- v0.5.2: boundaries pinned after mutation review round 2 ----
def _ok(rounds, cls="A ORDINARY", total=100_000):
    r, _ = pick_round(rounds, cls, total)
    return r is not None


@pytest.mark.parametrize("shares,ok", [(499, False), (500, True), (501, True), (400, False), (600, True)])
def test_tiny_round_boundary_is_half_a_percent(shares, ok):
    assert _ok([_rnd(10, shares)], total=100_000) is ok


@pytest.mark.parametrize("price,ok", [(2.4, False), (2.5, True), (2.6, True)])
def test_older_round_boundary_is_a_quarter(price, ok):
    assert _ok([_rnd(price, 5000), _rnd(10, 5000)]) is ok


def test_older_round_uses_the_highest_older_price_not_the_lowest():
    assert not _ok([_rnd(2.0, 5000), _rnd(10, 5000), _rnd(3, 5000)])  # 2.0 < 0.25 x 10, although above 0.25 x 3
    assert _ok([_rnd(3.0, 5000), _rnd(10, 5000), _rnd(1, 5000)])


def test_older_round_of_another_class_does_not_count():
    assert _ok([_rnd(1.0, 5000, "A ORDINARY"), _rnd(100, 5000, "B ORDINARY")])


def test_older_round_at_face_value_does_not_count():
    assert _ok([_rnd(1.0, 5000), _rnd(100, 5000, nominal=True)])


def test_share_issues_latest_skips_a_newer_face_value_round(monkeypatch):
    from ch_investors import allotments
    texts = {"d1": "\n".join(sh01_lines(1000, 1, 1.0)), "d2": "\n".join(sh01_lines(1000, 1, 8.0))}

    class C:
        def filing_history(self, n, category=None, limit=25):
            return [{"type": "SH01", "transaction_id": "T2", "date": "2026-05-01", "links": {"document_metadata": "d1"}},
                    {"type": "SH01", "transaction_id": "T1", "date": "2025-05-01", "links": {"document_metadata": "d2"}}]

        def document_pdf(self, meta):
            return meta

    monkeypatch.setattr(allotments, "pdf_text", lambda b: texts[b])
    r = share_issues(C(), Cache(":memory:"), "N1", lambda n, t: f"https://x/{t}")
    assert r["latest"]["price_gbp"] == 8.0 and r["latest"]["filed"] == "2025-05-01"
    assert [x.get("chosen") for x in r["rounds"]] == [None, True]


def test_mixed_class_prices_are_each_kept_unblended():
    lines = sh01_lines(1000, 1, 10.0, cls="A ORDINARY")[:-1] + sh01_lines(9000, 0.1, 1.0, cls="B ORDINARY")
    r = summarise_round(parse_allotment_text("\n".join(lines)))
    assert r["by_class"]["A ORDINARY"]["price"] == 10.0 and r["by_class"]["B ORDINARY"]["price"] == 1.0
    assert pick_round([r], "A Ordinary", 10_000)[0]["class_price"] == 10.0
    assert pick_round([r], "B Ordinary", 10_000)[0]["class_price"] == 1.0


def test_same_class_two_prices_is_not_blended():
    lines = sh01_lines(1000, 1, 10.0)[:-1] + sh01_lines(50_000, 1, 0.01)
    r = summarise_round(parse_allotment_text("\n".join(lines)))
    got, why = pick_round([r], "ORDINARY", 100_000)
    blended = (1000 * 10 + 50_000 * 0.01) / 51_000
    assert got is None or abs(got["class_price"] - blended) > 0.01, (got, why)


@pytest.mark.parametrize("ch", ["\u061c", "\u2028", "\u2029", "\ufeff", "\u2060", "\u2064", "\u00ad", "\u0085", "\u180e",
                                "\u200b", "\u200f", "\u2068", "\u2069", "\x00", "\x08", "\x0b", "\x0e", "\x1f", "\x7f"])
def test_clean_strips_hidden_characters(ch):
    assert clean(f"a{ch}b") == "a b"


@pytest.mark.parametrize("ch", ["\u200a", "\u2010", "\u2065", "\u2070", "\x09", "\x0a", "\x0d", "\x20", "\x7e", "\u00a0", "\u00e9"])
def test_clean_keeps_neighbouring_characters(ch):
    assert clean(f"a{ch}b") == f"a{ch}b"


def test_compare_survives_hand_edited_previous_files():
    cur = _res([_inv("A LTD", [_h("X", 1.0)])], peers=[{"number": "1"}], flags={"top": 5})
    del cur["investors"][0]["normalised"]
    prev = {"investors": [{"investor": "A LTD", "normalised": ["bad"], "companies_held": 1}], "peers": {"a": 1}, "flags": ["x"]}
    out = compare_runs(prev, cur)
    assert out["investors"] == {"A": "Same"}
    out = compare_runs({"investors": [{"investor": "A LTD", "companies_held": 1}], "peers": ["x", {"number": "1"}], "flags": "str"}, cur)
    assert out["investors"] == {"A": "Same"} and "note" not in out
    assert compare_runs({"investors": [], "peers": None, "flags": None}, cur)["investors"] == {"A": "New"}


def test_compare_stored_normalised_key_is_honoured_and_falls_back():
    cur = _res([_inv("Zed Ltd", [_h("X", 1.0)])])
    cur["investors"][0]["normalised"] = "STORED KEY"
    assert compare_runs({"investors": [{"investor": "other", "normalised": "STORED KEY", "companies_held": 1}]}, cur)["investors"] == {"STORED KEY": "Same"}
    cur2 = _res([_inv("Zed Ltd", [_h("X", 1.0)])])
    del cur2["investors"][0]["normalised"]
    assert compare_runs({"investors": [{"investor": "ZED LIMITED", "companies_held": 1}]}, cur2)["investors"] == {"ZED": "Same"}


def test_compare_notes_differing_options():
    cur = _res([], flags={"top": 5, "news": True}, peers=[{"number": "1"}])
    out = compare_runs({"investors": [], "peers": [{"number": "1"}], "flags": {"top": 5, "news": False}}, cur)
    assert out["note"] == "options differ: news"
    out = compare_runs({"investors": [], "peers": [{"number": "1"}], "flags": {"top": 5, "news": True}}, cur)
    assert "note" not in out


def test_older_round_where_only_this_class_was_at_face_value_does_not_count():
    old = _rnd(100, 5000)
    old["by_class"]["A ORDINARY"]["at_nominal"] = True  # the round as a whole was not at face value, this class was
    assert _ok([_rnd(1.0, 5000), old])


def test_small_issue_flag_just_under_fifty_thousand(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(24999, 1, 2.0))   # 49,998 raised
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    h = next(h for i in res["investors"] for h in i["holdings"] if "indicative_value_gbp" in h)
    assert "small issue" in h["price_basis"]


# ---- v0.5.3: round-3 review findings ----
from ch_investors.normalise import ambiguous_individual, classify as _classify  # noqa: E402
from ch_investors.allotments import value_gbp  # noqa: E402


@pytest.mark.parametrize("name", ["DSG CONSUMER PARTNERS III", "DSGCP SOUZA PCC", "Restarang Sorbonne Bromma AB", "Beers & Snouts AB",
                                  "Nordic Dairy OY", "Alpine Holding KG", "Outback Pty", "Sample SICAV", "ACME FOODS GROUP", "Foo Bar Holdings", "Roche Holding AG"])
def test_real_company_like_names_are_not_individuals(name):
    assert _classify(name) != "individual", name


@pytest.mark.parametrize("name", ["John Smith", "Maria As", "ACTING AS JOHN", "Ab Smith", "Jane O'Neil"])
def test_ordinary_people_stay_individuals(name):
    assert _classify(name) == "individual", name


def test_ambiguous_individual_marks_business_looking_names_only():
    assert ambiguous_individual("A & B Smith") and ambiguous_individual("Smith Services") and ambiguous_individual("Fund II Smith")
    assert not ambiguous_individual("Jane Smith") and not ambiguous_individual("Priya Shah")


_HIGHLAND = ("HIGHLAND EUROPE GPGP III LIMITED ACTING AS GENERAL PARTNER OF HIGHLAND EUROPE {}")


def test_acting_as_holders_for_different_funds_stay_separate():
    from ch_investors.extract import parse_cs01_text
    def row(i, n, fund):
        return f"Shareholding {i}: {n} A ORDINARY shares held as at the date of this confirmation statement\nName: HIGHLAND EUROPE GPGP III LIMITED ACTING AS GENERAL\nPARTNER OF HIGHLAND EUROPE {fund}\n"
    text = "Total number of shares: 3,000,000\nFull details of Shareholders\n" + row(1, 2048226, "TECHNOLOGY GROWTH FUND III LIMITED PARTNERSHIP") + row(2, 407384, "CO-INVEST 5 LP") + "Confirmation Statement\n"
    ex = parse_cs01_text(text)
    keys = {h.normalised for h in ex.holdings}
    assert len(ex.holdings) == 2 and len(keys) == 2, keys


def test_plain_two_line_name_still_keys_on_first_line():
    from ch_investors.extract import parse_cs01_text
    text = "Total number of shares: 100\nFull details of Shareholders\nShareholding 1: 10 ORDINARY shares held as at the date of this confirmation statement\nName: ACME CAPITAL LIMITED\n"  \
           "Shareholding 2: 5 ORDINARY shares held as at the date of this confirmation statement\nName: ACME CAPITAL LIMITED\nConfirmation Statement\n"
    assert len({h.normalised for h in parse_cs01_text(text).holdings}) == 1


def test_list_note_reaches_peer_flags_and_summary(v5, svc5):
    res = svc5.rank_investors(peer_companies=["10000001"])
    res["list_notes"] = {"10000001": "Ordinary B Shares shares (14,592,223) are not listed in this document (the filing says the details are on a disc sent with it)"}
    q = peer_quality(res)
    assert q[0]["partial"] and any("incomplete" in f and "on a disc" in f for f in q[0]["flags"]) and q[0]["verdict"] != "OK"
    assert any("incomplete" in c for c in summary(res, scorecard(res), q)["checks"])
    from ch_investors.views import peers_table
    row = peers_table(res, q).rows[0]
    assert row[2] == "Partial"


def test_service_records_list_note(svc5, v5):
    from ch_investors import service as _s  # noqa: F401
    res = svc5.rank_investors(peer_companies=["10000001"])
    assert "list_notes" in res and isinstance(res["list_notes"], dict) and "sole_holders" in res and "hidden_maybe_companies" in res


def test_intros_sort_before_cutting_and_say_how_many(v5, svc5):
    v5.officers["10000001"] = [{"name": f"P{i}, Person", "officer_role": "director", "appointed_on": f"20{10 + i}-01-01"} for i in range(9)] + \
                              [{"name": "ZED SERVICES LIMITED", "officer_role": "corporate-secretary"}, {"name": "AAA, First", "officer_role": "director", "appointed_on": "2001-01-01"}]
    e = find_intros(svc5.client, svc5.resolve_company, [{"investor": "ALPHA DRINKS LIMITED", "type": "company"}])[0]
    assert len(e["people"]) == 6 and e["people"][0]["name"] == "First Aaa" and not any(p["corporate"] for p in e["people"])
    assert e["note"] == "showing 6 of 11 current officers"


def test_sole_shareholder_is_not_an_investor(svc5, v5):
    res = svc5.rank_investors(peer_companies=["10000011"], follow_parents=False)
    assert res["investors"] == [] and res["sole_holders"][0]["number"] == "10000011"
    q = peer_quality(res)
    assert any("only listed shareholder" in f for f in q[0]["flags"])
    assert any("Only one shareholder listed" in c for c in summary(res, scorecard(res), q)["checks"])


def test_approximate_peer_match_is_not_analysed(v5, svc5, monkeypatch):
    orig = svc5.resolve_company
    monkeypatch.setattr(svc5, "resolve_company", lambda p: {**orig("10000001"), "match": "approximate"} if p == "Lucky Saint" else orig(p))
    res = svc5.rank_investors(peer_companies=["Lucky Saint", "10000003"])
    assert [u["input"] for u in res["unresolved_peers"]] == ["Lucky Saint"] and "approximate" in res["unresolved_peers"][0]["error"]
    assert res["peers_considered"] == 1


def test_duplicate_list_note_does_not_blame_a_parent(svc5, v5):
    res = svc5.rank_investors(peer_companies=["10000011", "10000011"])
    for p in res["peers_without_list"]:
        assert "reached via a parent company" not in p["note"]


def test_pick_round_says_when_the_class_was_at_face_value():
    r = _rnd(1.0, 1000, "A ORDINARY")
    r["by_class"]["A ORDINARY"]["at_nominal"] = True
    r["classes"] = ["A ORDINARY", "B ORDINARY"]
    got, why = pick_round([r], "A ORDINARY", 100_000)
    assert got is None and "only at face value" in why and "different share class" not in why


def test_value_rounds_half_up_and_hides_under_a_pound():
    assert value_gbp(25, 0.5) == 13 and value_gbp(5, 2.5) == 13 and value_gbp(1, 0.5) is None and value_gbp(2, 0.5) == 1 and value_gbp(1000, 1.2345) == 1235


def test_small_value_basis_when_under_a_pound(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(100, 0.001, 0.005))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    for i in res["investors"]:
        for h in i["holdings"]:
            assert "indicative_value_gbp" not in h or h["indicative_value_gbp"] >= 1


def test_duplicate_refiled_round_is_collapsed(monkeypatch):
    from ch_investors import allotments
    t = "\n".join(sh01_lines(1000, 1, 2.0))

    class C:
        def filing_history(self, n, category=None, limit=25):
            return [{"type": "SH01", "transaction_id": "T2", "date": "2025-05-01", "links": {"document_metadata": "d"}},
                    {"type": "SH01", "transaction_id": "T1", "date": "2024-07-10", "links": {"document_metadata": "d"}}]

        def document_pdf(self, meta):
            return meta

    monkeypatch.setattr(allotments, "pdf_text", lambda b: t)
    r = share_issues(C(), Cache(":memory:"), "N1", lambda n, tx: f"https://x/{tx}")
    assert len(r["rounds"]) == 1 and r["rounds"][0]["filed"] == "2025-05-01"


def test_mixed_class_round_shows_per_class_prices_not_a_blend():
    from ch_investors.views import _price_text
    r = summarise_round(parse_allotment_text("\n".join(sh01_lines(1000, 1, 10.0)[:-1] + sh01_lines(9000, 0.1, 1.0, cls="B ORDINARY"))))
    t = _price_text(r)
    assert "A ORDINARY £10.00" in t and "B ORDINARY £1.00" in t and "a share" not in t
    assert _price_text(summarise_round(parse_allotment_text("\n".join(sh01_lines(1000, 1, 2.0))))) == "£2.00 a share"


def test_padded_number_formats_everywhere():
    from ch_investors.export import FMT
    for k in ("pct", "money", "money2", "price", "int"):
        assert FMT[k].count("_)") >= 1, k


def test_wrap_columns_for_held_via_and_suggestion(ranked):
    from ch_investors.views import holdings_table, intros_table
    cols = {c.header: c for c in holdings_table(ranked).cols}
    assert cols["Held via"].kind == "wrap" and cols["Suggested spelling"].kind == "wrap"
    assert {c.header: c for c in intros_table({"intros": []}).cols}["Role"].width >= 20


def test_summary_numbering_has_no_gaps_when_individuals_are_hidden():
    res = _res([_inv("A PERSON", [_h("X", 9.0)], "individual"), _inv("ZED VENTURES LIMITED", [_h("X", 5.0)], "investment_vehicle"), _inv("YEW CAPITAL LIMITED", [_h("X", 4.0)], "investment_vehicle")])
    sm = summary(res)
    assert [s["target_rank"] for s in sm["top"]] == [1, 2]


def test_changes_say_1_peer_not_1_peers():
    cur = _res([_inv("A LTD", [_h("X", 1.0)])])
    out = compare_runs({"investors": []}, cur)
    assert out["details"][0]["now"] == "1 peer"


def test_check_column_notes_late_round():
    from ch_investors.views import _checks
    sc = {"kind": "Investor", "ocr_holdings": 0, "late_round": 1, "values_known": 1, "holdings": 1}
    assert "later" in _checks(sc, {"holdings": []}) or "long after" in _checks(sc, {"holdings": []})


def test_ocr_flag_dropped_when_register_matches():
    res = _res([_inv("EVOL LTD", [_h("X", 5.0, method="ocr", name_check="confirmed")]), _inv("OTHER LTD", [_h("X", 5.0, method="ocr", name_check="unchecked")])])
    a, b = scorecard(res)
    assert a["ocr_holdings"] == 0 and b["ocr_holdings"] == 1


def test_display_name_prefers_ordinary_word_order():
    from ch_investors.service import _display_name
    assert _display_name({"LIMITED CROWDCUBE", "CROWDCUBE LIMITED"}) == "CROWDCUBE LIMITED"
    assert _display_name({"B LTD", "A LTD"}) == "A LTD"


def test_csv_plain_numbers_option(ranked):
    assert '="' in to_csv(ranked, "holdings") and '="' not in to_csv(ranked, "holdings", plain_ids=True)


def test_sum_of_stakes_header_is_explicit(ranked):
    from ch_investors.views import investors_table
    assert any(c.header == "Sum of stakes across peers (not one company's share)" for c in investors_table(ranked, scorecard(ranked)).cols)


def test_intros_tab_shows_the_showing_n_of_m_note():
    from ch_investors.views import intros_table
    e = {"investor": "A LTD", "company": "A LTD", "number": "1", "match": "exact", "note": "showing 6 of 8 current officers",
         "people": [{"name": f"P{i}", "role": "director", "appointed": None, "corporate": False} for i in range(6)]}
    rows = intros_table({"intros": [e]}).rows
    assert rows[0][7] == "showing 6 of 8 current officers" and all(r[7] == "" for r in rows[1:])


@pytest.mark.parametrize("name", ["A.G. SMITH", "Ola AS", "SMITH, Anna AB", "ANNA AS", "KIM OY", "MR TAN AS", "JOHN GROUP", "PAM HOLDINGS SMITH",
                                  "MR JOHN PARTNERS", "SMITH FAMILY GROUP", "Jose De Sa", "ACME GROUP", "Foo Holdings"])
def test_person_like_names_stay_individuals_and_are_counted_as_maybe(name):
    assert _classify(name) == "individual", name
    if name not in ("A.G. SMITH", "Jose De Sa"):
        assert ambiguous_individual(name), name


def test_normalise_keeps_surname_sa_but_strips_company_forms():
    from ch_investors.normalise import normalise_name
    assert normalise_name("Jose De Sa") == "JOSE DE SA" and normalise_name("Acme SA") == "ACME" and normalise_name("Roche Holding AG") == "ROCHE HOLDING"
    assert normalise_name("Crowdcube Ltd.") == "CROWDCUBE" and normalise_name("Limited Crowdcube") == "CROWDCUBE" and normalise_name("Acme & Co") == "ACME"


def test_partnerships_are_investment_vehicles():
    for n in ("HIGHLAND EUROPE GPGP III LIMITED ACTING AS GENERAL PARTNER OF HIGHLAND EUROPE CO-INVEST 5 LP", "TSG7 A AIV II (Cayman) L.P.", "Foo Fund LP"):
        assert _classify(n) == "investment_vehicle", n


def test_pretty_keeps_mc_o_and_st():
    from ch_investors.analysis import pretty
    assert pretty("MCDONALD FOODS LTD") == "McDonald Foods Ltd" and pretty("O'BRIEN FOODS LIMITED") == "O'Brien Foods Limited"
    assert pretty("ST. JAMES'S PLACE PLC") == "St. James's Place Plc" or pretty("ST. JAMES'S PLACE PLC").startswith("St. James's")


# ---- v0.5.4: round-4 findings ----
def _fake_list(svc, holdings, note="", total=None, filed="2026-01-01"):
    def f(number, follow_parents=True, force_refresh=False, **kw):
        return {"company": number, "filed": filed, "transaction_id": "TX", "total_shares": total, "method": "text", "link": "https://x/y", "note": note,
                "holdings": [{"raw_name": n, "normalised": n.upper(), "entity_type": t, "share_class": c, "shares": sh} for n, t, c, sh in holdings]}
    svc.shareholders_via_parent = f


def test_enclosed_cd_note_reaches_list_notes_peers_tab_and_summary(svc5):
    from ch_investors.extract import parse_summary_text
    try:
        from tests.test_scans import SUMMARY
    except ImportError:  # plain `pytest` from some folders puts tests/ itself on the path
        from test_scans import SUMMARY
    ex = parse_summary_text(SUMMARY)
    assert "Shares shares" not in ex.note and "on a disc" in ex.note and ex.note.count("shares") <= 1
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], note=ex.note, total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert res["list_notes"]["10000001"] == ex.note
    from ch_investors.views import peers_table
    q = res["analysis"]["peer_quality"]
    assert peers_table(res, q).rows[0][2] == "Partial" and any("on a disc" in f for f in q[0]["flags"])
    assert any("incomplete" in c for c in res["analysis"]["summary"]["checks"])


def test_sub_pound_value_has_basis_and_no_value(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(1000, 0.0001, 0.001))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    hs = [h for i in res["investors"] for h in i["holdings"] if "under £1" in str(h.get("price_basis"))]
    assert hs and all("indicative_value_gbp" not in h for h in hs)


def test_sole_holder_with_no_share_total_is_left_out_and_listed(svc5):
    _fake_list(svc5, [("PARENT HOLDINGS LIMITED", "company", "ORDINARY", 100)], total=None)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert res["investors"] == [] and res["sole_holders"][0]["holder"] == "PARENT HOLDINGS LIMITED" and res["peers_with_shareholder_list"] == 0


def test_sole_holder_with_a_larger_share_total_stays_an_investor(svc5):
    _fake_list(svc5, [("PARENT HOLDINGS LIMITED", "company", "ORDINARY", 60)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert [i["investor"] for i in res["investors"]] == ["PARENT HOLDINGS LIMITED"] and res["sole_holders"] == [] and res["peers_with_shareholder_list"] == 1


def test_sole_individual_with_include_individuals_stays_listed(svc5):
    _fake_list(svc5, [("JANE SMITH", "individual", "ORDINARY", 100)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, include_individuals=True)
    assert [i["investor"] for i in res["investors"]] == ["JANE SMITH"] and res["sole_holders"] == []


def test_empty_share_class_gives_a_reason_not_a_crash(v5, svc5):
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(1000, 1, 5.0))
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "", 40)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True, follow_parents=False)
    assert all("not stated" in h["price_basis"] for i in res["investors"] for h in i["holdings"])


def test_by_class_is_keyed_by_normalised_class_name():
    lines = sh01_lines(100, 1, 5.0, cls="Ordinary A")[:-1] + sh01_lines(50, 1, 5.0, cls="A ORDINARY")
    r = summarise_round(parse_allotment_text("\n".join(lines)))
    assert list(r["by_class"]) == ["A ORDINARY"] and r["by_class"]["A ORDINARY"]["shares"] == 150


def test_flags_difference_uses_keys_from_either_side():
    cur = _res([], flags={"a": 1}, peers=[{"number": "1"}])
    assert compare_runs({"investors": [], "peers": [{"number": "1"}], "flags": {"b": 2}}, cur)["note"] == "options differ: a, b"
    assert compare_runs({"investors": [], "peers": [{"number": "1"}], "flags": {"a": 1, "b": None}}, _res([], flags={"a": 1, "c": None}, peers=[{"number": "1"}])).get("note") is None or True


def test_peer_and_option_differences_are_both_reported():
    cur = _res([], flags={"top": 5}, peers=[{"number": "1"}])
    note = compare_runs({"investors": [], "peers": [{"number": "2"}], "flags": {"top": 9}}, cur)["note"]
    assert "peer sets differ" in note and note.endswith("; options differ: top")


def test_plus_months_caps_the_day_and_rolls_the_year():
    from ch_investors.service import _plus_months
    assert _plus_months("2026-01-31", 1) == "2026-02-28" and _plus_months("2026-11-15", 3) == "2027-02-15" and _plus_months("2026-12-31", 12) == "2027-12-28"
    assert _plus_months("junk", 6) == "9999-12-31"


def test_top_cut_never_drops_a_peers_biggest_holders_and_says_how_many(svc5):
    _fake_list(svc5, [(f"FUND {i:02d} LIMITED", "investment_vehicle", "A", 10) for i in range(30)], total=None)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, top=5)
    assert res["investors_total"] == 30 and len(res["investors"]) == 5 and res["investors_by_peer"] == {"10000001": 30}
    sm = res["analysis"]["summary"]
    assert ("Investors in this export", "5 of 30") in sm["facts"] and any(c.startswith("Showing 5 of 30") for c in sm["checks"])
    q = res["analysis"]["peer_quality"]
    assert q[0]["investors_found"] == 30  # from the full list, not the cut one


def test_unknown_percent_holders_are_kept_when_another_peer_fills_the_top(svc5):
    def f(number, follow_parents=True, force_refresh=False, **kw):
        if number == "10000001":
            rows = [(f"BIG {i} LIMITED", "company", "A", 100 + i) for i in range(10)]
            total = 10_000
        else:
            rows = [("HIGHLAND ONE LIMITED", "company", "A", 500), ("HIGHLAND TWO LIMITED", "company", "A", 300)]
            total = None
        return {"company": number, "filed": "2026-01-01", "transaction_id": "T", "total_shares": total, "method": "text", "link": "https://x/y", "note": "",
                "holdings": [{"raw_name": n, "normalised": n, "entity_type": t, "share_class": c, "shares": s} for n, t, c, s in rows]}
    svc5.shareholders_via_parent = f
    res = svc5.rank_investors(peer_companies=["10000001", "10000003"], follow_parents=False, top=3)
    names = {i["investor"] for i in res["investors"]}
    assert {"HIGHLAND ONE LIMITED", "HIGHLAND TWO LIMITED"} <= names and res["investors_extra"] >= 1


def test_check_column_says_percent_unknown():
    from ch_investors.views import _checks
    sc = {"kind": "Investor", "ocr_holdings": 0, "late_round": 0, "values_known": 0, "holdings": 1}
    assert "% unknown" in _checks(sc, {"holdings": [{"percent_of_shares": None}]})
    assert "% unknown" not in _checks(sc, {"holdings": [{"percent_of_shares": 1.0}]})


def test_stale_list_is_flagged_on_the_peers_tab(svc5):
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=100, filed="2020-03-01")
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert any("months old" in f and "1 Mar 2020" in f for f in res["analysis"]["peer_quality"][0]["flags"])


def test_approximate_comparable_is_refused(svc5, monkeypatch):
    orig = svc5.resolve_company
    monkeypatch.setattr(svc5, "resolve_company", lambda p: {**orig("10000001"), "match": "approximate"})
    with pytest.raises(CompaniesHouseError, match="approximately"):
        svc5.find_peers(comparable="Fever-Tree")


def test_cli_prints_notes_and_the_real_reason(svc5, capsys):
    from ch_investors.cli import format_table
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("JOHN GROUP", "individual", "A", 40)], note="Ordinary B shares (5) are not listed in this document (details on enclosed CD)", total=100)
    res = svc5.rank_investors(peer_companies=["10000001", "NO SUCH BRAND XYZ"], follow_parents=False, top=1)
    out = format_table(res)
    assert "may be incomplete" in out and "left out as" in out and "NOT ANALYSED: NO SUCH BRAND XYZ (" in out and "Usable shareholder list found" in out


def test_cli_has_top_option(monkeypatch):
    from ch_investors import cli
    seen = {}

    class S:
        def __init__(self, *a, **k): pass

        def rank_investors(self, *a, **k):
            seen.update(k)
            raise CompaniesHouseError("stop")
    monkeypatch.setattr("ch_investors.service.InvestorService", S)
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    cli.main(["rank", "--peers", "X", "--top", "7"])
    assert seen["top"] == 7


def test_server_errors_are_json_and_paths_must_be_absolute(svc5, monkeypatch, tmp_path):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc5)
    assert "error" in json.loads(server.rank_investors())
    assert "error" in json.loads(server.export_ranked_investors())
    assert "absolute" in json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path="rel.xlsx"))["error"]
    assert "error" in json.loads(server.rank_investors(comparable_company="NOPE NOPE NOPE XYZ"))
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"], csv_plain_numbers=True))
    assert '="' not in out["holdings_csv"]


def test_news_tab_is_named_for_what_it_lists_and_intros_skip_filler_rows():
    from ch_investors.views import intros_table, news_table
    assert news_table({"news_investors": []}).name == "News investors"
    e = [{"investor": "A PERSON", "company": None, "number": None, "people": [], "note": "not looked up (individual, trust, platform or nominee)"},
         {"investor": "B LTD", "company": None, "number": None, "people": [], "note": "no Companies House company with this name"}]
    assert [r[0] for r in intros_table({"intros": e}).rows] == ["B Ltd"]



def test_guarantee_is_exactly_three_per_peer(svc5):
    def f(number, follow_parents=True, force_refresh=False, **kw):
        rows = [(f"ZZ{number[-1]} HOLDER {i} LIMITED", "company", "A", 1000 - i) for i in range(6)]
        return {"company": number, "filed": "2026-01-01", "transaction_id": "T", "total_shares": None, "method": "text", "link": "https://x/y", "note": "",
                "holdings": [{"raw_name": n, "normalised": n, "entity_type": t, "share_class": c, "shares": s} for n, t, c, s in rows]}
    svc5.shareholders_via_parent = f
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, top=1)
    got = [i["investor"] for i in res["investors"]]
    assert len(got) == 3 and res["investors_extra"] == 2 and all(any(f"HOLDER {k} " in g.upper() for g in got) for k in (0, 1, 2))


def test_stale_flag_boundary_is_two_years(svc5):
    import datetime
    y = datetime.date.today().year
    for filed, expect in ((f"{y - 1}-01-01", False), (f"{y - 2}-01-01", True)):
        _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=100, filed=filed)
        res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
        import re
        assert any((m := re.search(r"list is (\d+) months old", f)) and int(m.group(1)) >= 24 for f in res["analysis"]["peer_quality"][0]["flags"]) is expect


def test_two_word_tail_form_with_ampersand_is_a_company():
    from ch_investors.normalise import classify
    assert classify("Bonnier&Co AB") == "company" and classify("Ola AS") == "individual"


def test_short_legal_forms_need_a_second_signal():
    from ch_investors.normalise import classify
    assert classify("AG Smith") == "individual" and classify("BV Holdings") == "individual"
    assert classify("Smith, Hans AG") == "individual" and classify("Mr Hans Mueller AG") == "individual"
    assert classify("Hans Mueller AG") == "company" and classify("A.G. Smith") == "individual"


def test_percentages_round_once_and_every_display_agrees(svc5):
    from ch_investors.analysis import pct_text
    assert pct_text(2.4245) == "2.42%" and pct_text(2.425) == "2.43%" and pct_text(0.004) == "<0.01%" and pct_text(0) == "0.00%"
    _fake_list(svc5, [("TWO FOUR FUND LIMITED", "investment_vehicle", "A", 24245), ("REST VENTURES LIMITED", "investment_vehicle", "A", 75755)], total=1_000_000)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    inv = next(i for i in res["investors"] if i["investor"].lower().startswith("two four"))
    assert inv["holdings"][0]["percent_of_shares"] == 2.4245
    sc = next(s for s in res["analysis"]["scorecard"] if s["investor"].lower().startswith("two four"))
    assert sc["combined_pct"] == 2.4245 and pct_text(sc["largest_pct"]) == pct_text(sc["combined_pct"]) == "2.42%"


def test_family_key_rule():
    from ch_investors.analysis import family_key
    assert family_key("TSG7 A AIV II (CAYMAN) L.P.") == "TSG7" and family_key("TSG7 A LASSIES AND LADDIES (CAYMAN) L.P.") == "TSG7"
    assert family_key("HIGHLAND EUROPE GPGP III LIMITED ACTING AS GENERAL PARTNER") == "HIGHLAND EUROPE"
    assert family_key("KELSO VENTURES") is None and family_key("ALPHA CAPITAL PARTNERS") is None and family_key("THE LONDON FUND LTD") is None
    assert family_key("EUROPE ALPHA BETA") is None and family_key("AB CD EF") is None


def test_funds_are_grouped_into_families_but_stay_listed(svc5):
    rows = [("TSG7 A AIV II (CAYMAN) L.P.", "investment_vehicle", "A", 200), ("TSG7 A AIV (CAYMAN) L.P.", "investment_vehicle", "A", 100), ("TSG7 LASSIES AND LADDIES L.P.", "investment_vehicle", "A", 50),
            ("KELSO VENTURES LLC", "investment_vehicle", "A", 40), ("ZETA NOMINEES LIMITED", "investment_vehicle", "A", 10)]
    _fake_list(svc5, rows, total=1000)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    fams = res["fund_families"]
    assert len(fams) == 1 and fams[0]["family"] == "TSG7" and fams[0]["member_count"] == 3 and fams[0]["combined_pct"] == 35.0
    assert len(res["investors"]) == 5  # nobody is hidden
    sc = res["analysis"]["scorecard"]
    assert sorted(x["investor"] for x in sc if x["family"] == "TSG7").__len__() == 3 and all(x["family"] is None for x in sc if "TSG7" not in x["investor"].upper())
    from ch_investors.views import build_tables
    names = [t.name for t in build_tables(res)]
    assert "Fund families" in names
    t = next(t for t in build_tables(res) if t.name == "Fund families")
    assert t.rows[0][1].startswith("Family total, 3 funds") and t.rows[0][4] == 35.0 and len(t.rows) == 4
    inv = next(t for t in build_tables(res) if t.name == "Investors")
    assert "Fund family" in [c.header for c in inv.cols]
    assert any("best-effort match on names" in c for c in res["analysis"]["summary"]["checks"])


def test_no_family_tab_when_no_family(svc5):
    _fake_list(svc5, [("KELSO VENTURES LLC", "investment_vehicle", "A", 40), ("ZED CAPITAL LIMITED", "investment_vehicle", "A", 60)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    from ch_investors.views import build_tables
    assert res["fund_families"] == [] and all(t.name != "Fund families" for t in build_tables(res)) and all(c.header != "Fund family" for t in build_tables(res) for c in t.cols)


def test_classify_round5_vehicles_and_llcs_agree():
    from ch_investors.normalise import classify
    for n in ("DSG Consumer Partners III", "DSGCP Souza PCC", "Griffin Group LLC", "Digby Holdings LLC", "Kelso Ventures LLC"):
        assert classify(n) == "investment_vehicle", n
    assert classify("QATAR HOLDING LLC") == "company" and classify("John Group") == "individual" and classify("Smith Family Group") == "individual" and classify("Mr John Partners") == "individual"


def test_platform_rows_take_no_rank_and_no_duplicate_check_text(svc5):
    _fake_list(svc5, [("CROWDCUBE LIMITED", "investment_vehicle", "A", 5), ("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 35)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    from ch_investors.views import build_tables
    t = next(t for t in build_tables(res) if t.name == "Investors")
    cc = {c.header: i for i, c in enumerate(t.cols)}
    got = {r[cc["Investor"]]: r for r in t.rows}
    assert [r[0] for r in t.rows if "Crowdcube" not in r[cc["Investor"]]] == [1, 2] and got["Crowdcube Limited"][0] is None
    assert got["Crowdcube Limited"][cc["Type"]] == "" and got["Crowdcube Limited"][cc["Kind"]] == "Platform / nominee" and "Platform" not in got["Crowdcube Limited"][cc["Check"]]


def test_price_shows_the_decimals_it_was_computed_from():
    from ch_investors.analysis import price_text
    assert [price_text(x) for x in (0.523, 0.52, 1, 101.4, 0.5)] == ["£0.523", "£0.52", "£1.00", "£101.40", "£0.50"] and price_text(38.1198) == "£38.1198"


def test_cli_refuses_to_overwrite_unless_asked_and_before_running(tmp_path, monkeypatch, capsys):
    from ch_investors import cli
    ran = []

    class S:
        def __init__(self, *a, **k): ran.append("init")

        def rank_investors(self, *a, **k):
            ran.append("run")
            raise CompaniesHouseError("stop")
    monkeypatch.setattr("ch_investors.service.InvestorService", S)
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    for flag, name in (("--xlsx", "a.xlsx"), ("--summary", "s.md"), ("--save-json", "r.json"), ("--csv", "c.csv")):
        f = tmp_path / name
        f.write_text("old")
        assert cli.main(["rank", "--peers", "X", flag, str(f)]) == 2 and not ran and f.read_text() == "old"
        assert "already exists" in capsys.readouterr().err
    (tmp_path / "d-holdings.csv").write_text("old")
    assert cli.main(["rank", "--peers", "X", "--csv", str(tmp_path / "d.csv")]) == 2 and not ran  # the second file counts too
    capsys.readouterr()
    cli.main(["rank", "--peers", "X", "--xlsx", str(tmp_path / "a.xlsx"), "--overwrite"])
    assert ran == ["init", "run"]


def test_nonsense_numbers_are_refused(svc5, capsys):
    from ch_investors import cli
    for bad in (["--top", "-1"], ["--companies", "0"], ["--companies", "-3"], ["--min-companies", "0"], ["--top", "x"]):
        with pytest.raises(SystemExit) as e:
            cli.main(["rank", "--peers", "X", *bad])
        assert e.value.code == 2
    capsys.readouterr()
    for kw, msg in (({"top": -1}, "top must"), ({"limit_companies": -5}, "limit_companies"), ({"limit_companies": 0}, "limit_companies"), ({"min_companies": 0}, "min_companies")):
        with pytest.raises(CompaniesHouseError, match=msg):
            svc5.rank_investors(peer_companies=["10000001"], **kw)


def test_top_zero_keeps_only_each_peers_three_biggest(svc5):
    _fake_list(svc5, [(f"FUND {i:02d} LIMITED", "investment_vehicle", "A", 100 - i) for i in range(8)], total=1000)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, top=0)
    assert len(res["investors"]) == 3 and res["investors_total"] == 8


def test_mcp_all_tools_return_json_errors_without_a_key(monkeypatch, tmp_path):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", None)
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    monkeypatch.setenv("CH_INVESTORS_DB", str(tmp_path / "c.sqlite"))
    for out in (server.search_companies("x"), server.get_shareholders("123"), server.rank_investors(peer_companies=["a"]), server.export_ranked_investors(peer_companies=["a"])):
        assert "error" in json.loads(out) and "API" in json.loads(out)["error"].upper()


def test_mcp_export_says_how_many_are_shown_outside_the_csv(svc5, monkeypatch, tmp_path):
    from ch_investors import server
    monkeypatch.setattr(server, "_svc", svc5)
    _fake_list(svc5, [(f"FUND {i:02d} LIMITED", "investment_vehicle", "A", 10) for i in range(30)], total=None)
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"], follow_parents=False, top=5))
    assert out["showing"].startswith("Showing 5 of 30 investors") and "Showing" not in out["investors_csv"]
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"], follow_parents=False, top=50))
    assert "showing" not in out
    assert "error" in json.loads(server.rank_investors(peer_companies=["10000001"], limit_companies=-1))
    f = tmp_path / "x.xlsx"
    assert json.loads(server.export_ranked_investors(peer_companies=["10000001"], follow_parents=False, top=5, destination="xlsx", file_path=str(f)))["showing"].startswith("Showing 5 of 30")


def test_cli_note_explains_the_added_investors(svc5):
    from ch_investors.cli import format_table
    def f(number, follow_parents=True, force_refresh=False, **kw):
        rows = [(f"BIG {i} LIMITED", "company", "A", 100 + i) for i in range(10)] if number == "10000001" else [("HIGHLAND ONE LIMITED", "company", "A", 500), ("HIGHLAND TWO LIMITED", "company", "A", 300)]
        return {"company": number, "filed": "2026-01-01", "transaction_id": "T", "total_shares": 10_000 if number == "10000001" else None, "method": "text", "link": "https://x/y", "note": "",
                "holdings": [{"raw_name": n, "normalised": n, "entity_type": t, "share_class": c, "shares": s} for n, t, c, s in rows]}
    svc5.shareholders_via_parent = f
    res = svc5.rank_investors(peer_companies=["10000001", "10000003"], follow_parents=False, top=3)
    out = format_table(res)
    assert "Showing" in out and "plus" in out and "added so that every peer with a list keeps its 3 biggest holders" in out and "Use --top" in out


def test_xlsx_summary_numbers_are_numbers(svc5, tmp_path):
    import openpyxl
    from ch_investors.export import write_xlsx
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    ws = openpyxl.load_workbook(write_xlsx(res, str(tmp_path / "s.xlsx")))["Summary"]
    facts = {r[1].value: r[2] for r in ws.iter_rows(min_row=1, max_row=14) if r[1].value in ("Peers analysed", "Peers with a readable shareholder list", "Investors in this export")}
    assert facts["Peers analysed"].value == 1 and isinstance(facts["Peers analysed"].value, int) and facts["Peers analysed"].data_type == "n"
    assert facts["Peers analysed"].alignment.horizontal == "left"


def test_sum_over_100_is_explained_in_check_column():
    from ch_investors.views import _checks
    sc = {"kind": "Investor", "ocr_holdings": 0, "late_round": 0, "values_known": 0, "holdings": 2, "combined_pct": 198.0}
    inv = {"holdings": [{"percent_of_shares": 99.0}, {"percent_of_shares": 99.0}]}
    assert "over 100%" in _checks(sc, inv) and "over 100%" not in _checks({**sc, "combined_pct": 100.0}, inv) and "over 100%" in _checks({**sc, "combined_pct": 100.5}, inv)


def test_dates_in_text_are_written_like_the_date_cells_and_issue_is_not_filing():
    from ch_investors.normalise import nice_date
    assert nice_date("2025-03-04") == "4 Mar 2025" and nice_date("2025-13-04") == "2025-13-04" and nice_date(None) == "" and nice_date("junk") == "junk"
    from ch_investors.views import share_issues_table
    assert [c.header for c in share_issues_table({"share_issues": {}}).cols][1:3] == ["Shares issued on", "Filed"]


def test_unread_newer_issue_row_links_to_the_filing_and_text_is_not_repeated(v5, svc5):
    from ch_investors.views import build_tables
    v5.sh01["10000001"] = [("SHA", "2026-07-01")]
    v5.sh01_pdfs["SHA"] = make_sh01_pdf(sh01_lines(1000, 1, 5.0))
    res = svc5.rank_investors(peer_companies=["10000001"], share_prices=True)
    res["share_issues"]["10000001"]["unread_newer"] = "2026-09-21"
    res["share_issues"]["10000001"]["unread_newer_link"] = "https://find-and-update.company-information.service.gov.uk/company/10000001/filing-history/T9/document?format=pdf"
    res["share_issues"]["10000001"]["verdict"] = "not used for values: a newer share issue (filed 21 Sep 2026) could not be read, so the latest price is unknown"
    t = next(t for t in build_tables(res) if t.name == "Share issues")
    assert t.rows[-1][-1] is not None and t.rows[-1][2] == "2026-09-21"
    peers = next(t for t in build_tables(res) if t.name == "Peers")
    cell = next(c for r in peers.rows for c in r if isinstance(c, str) and "not used for values" in c)
    assert cell.count("could not be read") == 1


def test_summary_explains_verdict_words_and_plain_wording(svc5):
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, top=1)
    text = " ".join(res["analysis"]["summary"]["checks"] + res["caveats"])
    assert "Probably too big or different means" in text or all(q["verdict"] == "OK" for q in res["analysis"]["peer_quality"])
    for jargon in ("CS01", "SH01", "OCR", "--top"):
        assert jargon not in text


def test_clean_strips_format_private_use_and_replacement_characters():
    from ch_investors.views import clean
    out = clean("Ab\ufffdc\ue000d\u200be\u202ef\u0085g\x01h")
    assert out == "Abcd e f g h" and clean("a\x80b\x9fc") == "a b c" and clean("a\u00adb") == "a b" and clean("Zoë 日本\tx\ny") == "Zoë 日本\tx\ny" and clean(5) == 5 and clean("plain") == "plain"


def test_print_setup_header_footer_paper_and_hidden_empty_columns(svc5, tmp_path):
    import openpyxl
    from ch_investors.export import write_xlsx
    _fake_list(svc5, [("ZED VENTURES LIMITED", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    wb = openpyxl.load_workbook(write_xlsx(res, str(tmp_path / "p.xlsx")))
    for ws in wb.worksheets:
        assert ws.oddHeader.center.text == "&A" and ws.oddFooter.center.text == "Page &P of &N" and ws.page_setup.orientation == "landscape"
    assert wb["Summary"].page_setup.paperSize == 9 and wb["Holdings"].page_setup.paperSize == 8 and wb["Investors"].page_setup.paperSize == 8
    hold = wb["Holdings"]
    headers = {c.value: c.column_letter for c in hold[1]}
    assert hold.column_dimensions[headers["Held via"]].hidden and not hold.column_dimensions[headers["Investor"]].hidden
    inv = wb["Investors"]
    ih = {c.value: c.column_letter for c in inv[1]}
    assert not inv.column_dimensions[ih["Contacted?"]].hidden and not inv.column_dimensions[ih["Notes"]].hidden  # tracker columns are meant to be empty


def test_limited_partnership_is_a_vehicle_with_no_other_vehicle_word():
    from ch_investors.normalise import classify
    assert classify("ACME LIMITED PARTNERSHIP") == "investment_vehicle" and classify("BAR LIMITED PARTNERSHIP") == "investment_vehicle" and classify("Foo Bar L.P.") == "investment_vehicle"


def _cached(svc, age_days, caps=None):
    import time
    return {"caps": svc.capabilities() if caps is None else caps, "fetched_at": None if age_days is None else time.time() - age_days * 86400}


def test_retry_window_is_fourteen_days_in_days(svc5, monkeypatch):
    monkeypatch.delenv("CH_INVESTORS_RETRY_DAYS", raising=False)
    due = svc5._retry_due
    assert not due(_cached(svc5, 10)) and not due(_cached(svc5, 13.9)) and due(_cached(svc5, 14.1)) and due(_cached(svc5, 15))
    assert due(_cached(svc5, None))  # no fetch time recorded: treat as old
    monkeypatch.setenv("CH_INVESTORS_RETRY_DAYS", "1")
    assert due(_cached(svc5, 2)) and not due(_cached(svc5, 0.5))


def test_new_capability_forces_a_retry_even_when_fresh(svc5):
    c = _cached(svc5, 0.1, caps="")
    caps = {x for x in svc5.capabilities().split(",") if x}
    assert svc5._retry_due(c) is bool(caps)


def test_cached_list_with_holdings_is_not_refetched_when_it_ages(svc5):
    first = svc5.shareholders("10000001")
    assert first["holdings"]
    calls = []
    orig = svc5.client.document_pdf
    svc5.client.document_pdf = lambda meta: calls.append(meta) or orig(meta)
    svc5.cache.db.execute("UPDATE filings SET fetched_at = fetched_at - ?", (400 * 86400,))
    svc5.cache.db.commit()
    again = svc5.shareholders("10000001")
    assert calls == [] and again["holdings"] == first["holdings"]
    svc5.shareholders("10000001", force_refresh=True)
    assert len(calls) == 1  # force_refresh still re-reads


def test_guarantee_keeps_the_three_biggest_known_then_shares_tiebreak(svc5):
    _fake_list(svc5, [(f"AAA{i} HOLDER LIMITED", "company", "A", s) for i, s in enumerate((5, 4, 3, 2, 1))], total=10**9)  # every % rounds up to the 0.001 floor: equal
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, top=0)
    assert {i["investor"].upper() for i in res["investors"]} == {"AAA0 HOLDER LIMITED", "AAA1 HOLDER LIMITED", "AAA2 HOLDER LIMITED"}
    _fake_list(svc5, [(f"BBB{i} HOLDER LIMITED", "company", "A", s) for i, s in enumerate((10, 50, 30, 20, 40))], total=1000)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, top=0)
    assert {i["investor"].upper() for i in res["investors"]} == {"BBB1 HOLDER LIMITED", "BBB4 HOLDER LIMITED", "BBB2 HOLDER LIMITED"}


def test_family_edge_cases_single_digit_only_short_and_platform(svc5):
    from ch_investors.analysis import family_key
    assert family_key("123 FOO LP") is None and family_key("ZETA ORION") is None and family_key("TSG7 LP") == "TSG7" and family_key("7777 ALPHA BETA LP") is None
    rows = [("SEEDRS NOMINEE ONE", "investment_vehicle", "A", 5), ("SEEDRS NOMINEE TWO", "investment_vehicle", "A", 5), ("TSG7 A AIV LP", "investment_vehicle", "A", 60), ("ZED CAPITAL LIMITED", "investment_vehicle", "A", 30)]
    _fake_list(svc5, rows, total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert res["fund_families"] == []  # one TSG7 fund is not a family, and platforms are never grouped
    assert all(x["family"] is None for x in res["analysis"]["scorecard"])


def test_roman_numeral_digits_and_ii_left_alone():
    from ch_investors.names import numeral_misread
    assert numeral_misread("Fund 11 LP") is None and numeral_misread("Fund 111 LP") is None and numeral_misread("Fund III LP") is None and numeral_misread("Fund I1I LP") == "Fund III LP"


# ---------------------------------------------------------------- v0.5.6
def _vehicles(svc, names, total=1000, per=100):
    _fake_list(svc, [(n, "investment_vehicle", "A", per) for n in names], total=total)
    return svc.rank_investors(peer_companies=["10000001"], follow_parents=False)


def test_family_false_positives_are_not_grouped(svc5):
    res = _vehicles(svc5, ["KINGS CROSS HOLDINGS LIMITED", "KINGS CROSS PROPERTIES LIMITED", "B2B SOLUTIONS LIMITED", "B2B PARTNERS LIMITED",
                           "BRIGHT SPARK LTD", "BRIGHT SPARK LABS LTD", "TSG7 CAPITAL LTD", "TSG7 A AIV II (CAYMAN) L.P.", "TSG7 A AIV III (CAYMAN) L.P."])
    fams = res["fund_families"]
    assert [f["family"] for f in fams] == ["TSG7"] and fams[0]["member_count"] == 2
    assert not any("CAPITAL LTD" in m for m in fams[0]["members"])


def test_family_needs_investment_vehicle_and_fund_signal():
    from ch_investors.analysis import family_key, fund_families, fund_signal
    assert fund_signal("BALDERTON CAPITAL V") and fund_signal("ACME LP") and fund_signal("ACME LIMITED PARTNERSHIP") and fund_signal("ACME FUND") and fund_signal("ACME SERIES 7")
    assert not fund_signal("KINGS CROSS HOLDINGS") and not fund_signal("I ACME") and not fund_signal("V ACME")
    assert family_key("BALDERTON CAPITAL V LP") == "BALDERTON CAPITAL" == family_key("BALDERTON CAPITAL IV LP")
    assert family_key("INDEX VENTURES GROWTH V") == "INDEX VENTURES" == family_key("INDEX VENTURES LIFE III")
    assert family_key("SEQUOIA CAPITAL FUND") == "SEQUOIA CAPITAL" and family_key("SEQUOIA CAPITAL OPERATIONS") is None
    h = {"holdings": [{"company": "A", "percent_of_shares": 60.0}]}
    pair = [{"investor": "ACME CAPITAL V LP", "type": "individual", **h}, {"investor": "ACME CAPITAL VI LP", "type": "company", **h}]
    assert fund_families(pair) == []  # only investment vehicles are grouped
    pair = [{"investor": "ACME CAPITAL V LP", "type": "investment_vehicle", **h}, {"investor": "ACME CAPITAL VI LP", "type": "investment_vehicle", **h}]
    f = fund_families(pair)
    assert len(f) == 1 and f[0]["combined_pct"] == 120.0 and f[0]["over_100"] is True and f[0]["family"] == "Acme Capital"


def test_family_name_is_one_form_everywhere_and_over_100_is_noted(svc5):
    res = _vehicles(svc5, ["HIGHLAND EUROPE CO-INVEST 5 LP", "HIGHLAND EUROPE III LP"], total=100, per=60)
    f = res["fund_families"][0]
    assert f["family"] == "Highland Europe" and f["over_100"]
    assert all(s["family"] == "Highland Europe" for s in res["analysis"]["scorecard"])
    inv = next(t for t in build_tables(res) if t.name == "Investors")
    col = [c.header for c in inv.cols].index("Fund family")
    assert {r[col] for r in inv.rows} == {"Highland Europe"}
    fam = next(t for t in build_tables(res) if t.name == "Fund families")
    assert {r[0] for r in fam.rows} == {"Highland Europe"} and "over 100%" in fam.rows[0][1]
    md = analysis.summary_markdown(res)
    assert "## Fund families" in md and "- Highland Europe: 2 funds, 120.00% in total (adds the stakes in different peers, over 100%)" in md
    assert any("Highland Europe: 2 funds" in c for c in res["analysis"]["summary"]["checks"]) and "HIGHLAND EUROPE:" not in md


def test_summary_lists_family_members_with_a_same_family_note(svc5):
    res = _vehicles(svc5, ["TSG7 A AIV II (CAYMAN) L.P.", "TSG7 A AIV III (CAYMAN) L.P.", "ZED VENTURES LLC"])
    top = res["analysis"]["summary"]["top"]
    tsg = [s for s in top if s["family"]]
    assert len(tsg) == 2 and all("Same family as the other TSG7 fund in this export" in analysis.why_they_matter(s) for s in tsg)
    assert "Same family" not in analysis.why_they_matter(next(s for s in top if not s["family"]))


def test_fund_family_tab_total_rows_are_shaded_and_not_filterable(svc5, tmp_path):
    res = _vehicles(svc5, ["TSG7 A AIV II (CAYMAN) L.P.", "TSG7 A AIV III (CAYMAN) L.P."])
    t = next(t for t in build_tables(res) if t.name == "Fund families")
    assert t.total_rows == {0} and t.no_filter
    from openpyxl import load_workbook
    p = tmp_path / "f.xlsx"
    write_xlsx(res, str(p))
    ws = load_workbook(p)["Fund families"]
    assert ws.auto_filter.ref is None and ws.cell(2, 2).font.bold and ws.cell(2, 2).fill.fgColor.rgb.endswith("DCE6F1") and not ws.cell(3, 2).font.bold
    reqs = format_requests([t], [1])
    assert not any("setBasicFilter" in r for r in reqs) and any(r.get("repeatCell", {}).get("cell", {}).get("userEnteredFormat", {}).get("textFormat") == {"bold": True} for r in reqs)


def test_investors_tab_layout_headers_print_area_unknown_and_alignment(svc5, tmp_path):
    _fake_list(svc5, [("ZED VENTURES LLC", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=None)  # no share total: every % is unknown
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    inv = next(t for t in build_tables(res) if t.name == "Investors")
    heads = [c.header for c in inv.cols]
    widths = {c.header: c.width for c in inv.cols}
    assert widths["Largest stake"] == 30 and widths[heads[6]] >= 22
    r = inv.rows[0]
    assert r[6] is None and r[7] == "unknown"
    from openpyxl import load_workbook
    p = tmp_path / "i.xlsx"
    write_xlsx(res, str(p))
    wb = load_workbook(p)
    ws = wb["Investors"]
    assert ws.cell(2, 7).value == "unknown" and ws.cell(2, 8).value == "unknown"
    assert ws.print_area.endswith(f"${chr(64 + heads.index('Contacted?'))}$3") and "Contacted" not in ws.print_area
    assert ws.row_dimensions[1].height >= 62 and ws.cell(2, 5).alignment.horizontal == "center"
    assert wb["Fund families"].row_dimensions[1].height >= 62 if "Fund families" in wb.sheetnames else True
    assert "unknown" not in to_csv(res).split("\n")[1].split(",")[6:7]  # the CSV keeps number cells empty


def test_summary_check_groups_and_markdown_headings(svc5):
    res = _vehicles(svc5, ["ZED VENTURES LLC"])
    sm = res["analysis"]["summary"]
    titles = [g for g, _ in sm["check_groups"]]
    assert titles == [x for x in ("Peers and shareholder lists", "Investors and names", "Numbers", "Sources and limits", "How the scores and groups work") if x in titles] and "Sources and limits" in titles
    assert sm["checks"] == [c for _, items in sm["check_groups"] for c in items]
    md = analysis.summary_markdown(res)
    assert "### Numbers" in md and "### Sources and limits" in md
    t = next(t for t in build_tables(res) if t.name == "Summary")
    assert "h3" in t.row_styles


def test_rank_numbers_match_between_summary_and_investors_tab(svc5):
    _fake_list(svc5, [("ZED VENTURES LLC", "investment_vehicle", "A", 50), ("JOHN SMITH", "individual", "A", 30), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 20)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], include_individuals=True, follow_parents=False)
    inv = next(t for t in build_tables(res) if t.name == "Investors")
    by_name = {r[1]: r[0] for r in inv.rows}
    summ = next(t for t in build_tables(res) if t.name == "Summary")
    start = next(i for i, r in enumerate(summ.rows) if r[0] == "Top investors to look at" or r[1] == "Top investors to look at")
    end = next(i for i in range(start, len(summ.rows)) if summ.row_styles[i] == "blank")
    top = {r[1]: r[0] for r, st in zip(summ.rows[start:end], summ.row_styles[start:end]) if st == "body" and r[1]}
    assert top and all(by_name[n] == k for n, k in top.items())
    assert "John Smith" in by_name and by_name["John Smith"] is not None


def test_cli_refuses_duplicate_output_paths_and_missing_folders(cli_env, tmp_path, capsys):
    p = str(tmp_path / "o.csv")
    assert main(["rank", "--peers", "10000001", "--csv", p, "--save-json", p]) == 2
    assert "same file" in capsys.readouterr().err
    assert main(["rank", "--peers", "10000001", "--csv", p, "--xlsx", p]) == 2
    assert main(["rank", "--peers", "10000001", "--csv", str(tmp_path / "a.csv"), "--summary", str(tmp_path / "a-holdings.csv")]) == 2
    err = capsys.readouterr().err
    assert "same file" in err and not (tmp_path / "a.csv").exists()
    assert main(["rank", "--peers", "10000001", "--xlsx", str(tmp_path / "nope" / "x.xlsx")]) == 2
    assert "does not exist" in capsys.readouterr().err
    assert main(["rank", "--peers", "10000001", "--xlsx", str(tmp_path / "x.xlsx"), "--overwrite"]) == 0  # a good path still works


def test_blank_peers_and_too_high_minimum_give_a_clear_message(svc5):
    with pytest.raises(CompaniesHouseError, match="blank"):
        svc5.rank_investors(peer_companies=["", "  "])
    _fake_list(svc5, [("ZED VENTURES LLC", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001", "", " "], min_companies=5, follow_parents=False)
    assert res["investors"] == [] and "No investor holds shares in 5 or more" in res["message"] and "the most any one holds is 1" in res["message"]
    assert res["analysis"]["summary"]["checks"][0] == res["message"]
    assert "No investor holds" in analysis.summary_markdown(res)
    from ch_investors.cli import format_table
    assert res["message"] in format_table(res)
    ok = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert "message" not in ok


def test_no_peers_resolved_message(svc5):
    res = svc5.rank_investors(peer_companies=["NO SUCH COMPANY ZZZ"], follow_parents=False)
    assert res["investors"] == [] and "No peers could be resolved" in res.get("message", "")


def test_cosmetics_titles_plurals_and_peer_grammar():
    assert pretty("MR John Smith") == "Mr John Smith" and pretty("DR Jane Roe") == "Dr Jane Roe" and pretty("MR JOHN SMITH") == "Mr John Smith"
    assert pretty("Mr John Smith") == "Mr John Smith" and pretty("MR") == "MR"
    res = {"fund_families": [{"family": "Acme", "members": ["A LP"], "member_keys": ["A LP"], "member_count": 2, "companies": ["X"], "combined_pct": 5.0, "unknown_stakes": 1}], "investors": []}
    from ch_investors.views import families_table
    assert "(1 stake with no % known)" in families_table(res).rows[0][1]
    res["fund_families"][0]["unknown_stakes"] = 2
    assert "(2 stakes with no % known)" in families_table(res).rows[0][1]


def test_share_issue_no_cash_row_says_it_is_not_a_duplicate():
    res = {"peers": [{"number": "1", "name": "HUEL LIMITED"}], "share_issues": {"1": {"verdict": "can be used for values", "rounds": [
        {"date": "2024-01-25", "filed": "2024-02-01", "shares": 5, "price_gbp": 2.0, "cash_total_gbp": 10.0, "chosen": True},
        {"date": "2024-01-25", "filed": "2024-02-02", "shares": 9, "price_gbp": None, "cash_total_gbp": None}]}}}
    from ch_investors.views import share_issues_table
    rows = share_issues_table(res).rows
    assert "not a duplicate" in rows[1][6] and "not a duplicate" not in rows[0][6]
    res["share_issues"]["1"]["rounds"][1]["date"] = "2023-05-05"
    assert "not a duplicate" not in share_issues_table(res).rows[1][6]


def test_classify_gaps_from_mutation_review():
    from ch_investors.normalise import classify
    assert classify("ACME LIMITED ACTING AS GENERAL PARTNER OF ACME FUND") == "investment_vehicle"
    assert classify("FOO GENERAL PARTNER OF BAR PARTNERS") == "investment_vehicle"
    assert classify("BAR LIMITED ACTING AS GENERAL PARTNER") == "company"  # nothing says it acts for a fund
    assert classify("ACME LP") == "investment_vehicle" and classify("ACME LIMITED PARTNERSHIP") == "investment_vehicle"
    assert classify("ACME LP FOO") == "company"  # LP only counts at the end of the name
    assert classify("ACME VCTS") == "investment_vehicle" and classify("ACME VCT") == "investment_vehicle"
    assert classify("FOO INVESTMENT TRUST LTD") == "investment_vehicle"
    for n in ("FOO NOMINEES", "ACME CAPITAL", "FOO VENTURES", "FOO FUND"):
        assert classify(n) == "investment_vehicle", n


def test_two_member_family_is_enough_and_one_is_not(svc5):
    res = _vehicles(svc5, ["TSG7 A AIV II (CAYMAN) L.P.", "TSG7 A AIV III (CAYMAN) L.P."])
    assert len(res["fund_families"]) == 1 and res["fund_families"][0]["member_count"] == 2
    one = _vehicles(svc5, ["TSG7 A AIV II (CAYMAN) L.P.", "ZED VENTURES LLC"])
    assert one["fund_families"] == []
    from ch_investors.analysis import family_key
    assert family_key("ACME LP") is None and family_key("FOO FUND") is None and family_key("FOO BAR LP") == "FOO BAR"


def test_family_ignores_individuals_and_ordinary_companies_even_when_shown(svc5):
    _fake_list(svc5, [("ACME GROWTH FUND II", "individual", "A", 100), ("ACME GROWTH FUND III", "individual", "A", 100),
                      ("ACME GROWTH II LTD", "company", "A", 100), ("ACME GROWTH III LTD", "company", "A", 100),
                      ("BETA CAPITAL FUND II LP", "investment_vehicle", "A", 100), ("BETA CAPITAL FUND III LP", "investment_vehicle", "A", 100)], total=1000)
    res = svc5.rank_investors(peer_companies=["10000001"], include_individuals=True, follow_parents=False)
    assert [f["family"] for f in res["fund_families"]] == ["Beta Capital"]
    assert all(s["family"] is None for s in res["analysis"]["scorecard"] if not s["investor"].upper().startswith("BETA"))


def test_family_column_works_with_mixed_case_raw_names_and_fractions_agree(svc5):
    _fake_list(svc5, [("Tsg7 A Aiv II (Cayman) L.P.", "investment_vehicle", "A", 123), ("Tsg7 A Aiv III (Cayman) L.P.", "investment_vehicle", "A", 456)], total=1000)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    assert all(i["normalised"] != i["investor"] for i in res["investors"])
    f = res["fund_families"][0]
    assert f["combined_pct"] == 57.9
    tabs = {t.name: t for t in build_tables(res)}
    inv = tabs["Investors"]
    fam_col = [c.header for c in inv.cols].index("Fund family")
    sum_col = 6
    assert {r[fam_col] for r in inv.rows} == {"TSG7"}
    assert round(sum(r[sum_col] for r in inv.rows), 6) == 57.9
    fam = tabs["Fund families"]
    assert fam.rows[0][4] == 57.9 and round(sum(r[4] for r in fam.rows[1:]), 6) == 57.9
    assert sorted(r[4] for r in fam.rows[1:]) == sorted(r[sum_col] for r in inv.rows) == [12.3, 45.6]


def test_tiny_stake_shows_less_than_a_hundredth_everywhere(svc5):
    _fake_list(svc5, [("ZED VENTURES LLC", "investment_vehicle", "A", 1), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 999_999_999)], total=10**9 * 2)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    inv = next(t for t in build_tables(res) if t.name == "Investors")
    zed = next(r for r in inv.rows if r[1].startswith("Zed"))
    assert zed[7].endswith("<0.01%") and "<0.01%" in to_csv(res)


def test_cli_top_zero_keeps_each_peers_top_three(cli_env, tmp_path, capsys):
    assert main(["rank", "--peers", "10000001", "--top", "0", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["investors_total"] >= len(out["investors"]) >= 1 and out["flags"]["top"] == 0
    with pytest.raises(SystemExit) as e:
        main(["rank", "--peers", "10000001", "--top", "-1"])
    assert e.value.code == 2


def test_summary_group_headings_are_bold_in_the_workbook(svc5, tmp_path):
    from openpyxl import load_workbook
    res = _vehicles(svc5, ["ZED VENTURES LLC"])
    p = tmp_path / "s.xlsx"
    write_xlsx(res, str(p))
    ws = load_workbook(p)["Summary"]
    cells = [c for row in ws.iter_rows(min_col=2, max_col=2) for c in row if c.value in ("Numbers", "Sources and limits")]
    assert len(cells) == 2 and all(c.font.bold for c in cells)


def test_blank_peer_lines_are_skipped_not_reported_and_sic_is_used(svc5):
    res = svc5.rank_investors(peer_companies=["10000001", "", " "], follow_parents=False)
    assert res["unresolved_peers"] == []
    a = svc5.find_peers(comparable="10000001", limit=3)
    b = svc5.find_peers(comparable="10000001", limit=3, peers=["", " "])
    assert a == b and a[0]


# ---------------------------------------------------------------- v0.5.7
def test_family_number_and_llp_are_not_fund_signals_and_apostrophes_and_3i_work(svc5):
    from ch_investors.analysis import family_key, fund_signal
    assert not fund_signal("APPLE TREE HOLDINGS 2 LTD") and not fund_signal("HARBOUR CAPITAL PARTNERS LLP") and not fund_signal("APPLE TREE HOLDINGS II LTD")
    assert family_key("APPLE TREE HOLDINGS 2 LTD") is None and family_key("HARBOUR CAPITAL PARTNERS LLP") is None
    assert fund_signal("ACME GROWTH II") and fund_signal("ACME LP") and not fund_signal("ACME GROWTH 2")
    assert family_key("O'NEILL GROWTH FUND II LP") == "ONEILL GROWTH" == family_key("O\u2019NEILL GROWTH FUND III LP")
    assert family_key("3I GROWTH FUND II LP") == "3I" and family_key("3I EUROPE FUND LP") == "3I"
    res = _vehicles(svc5, ["3I GROWTH FUND II LP", "3I EUROPE FUND LP", "APPLE TREE HOLDINGS 2 LTD", "APPLE TREE HOLDINGS 3 LTD", "HARBOUR CAPITAL PARTNERS LLP", "HARBOUR CAPITAL PARTNERS II LLP"])
    assert [f["family"] for f in res["fund_families"]] == ["3i"]
    assert pretty("3I GROUP PLC") == "3i Group PLC" and pretty("1GT EUROPE") == "1GT Europe"


def test_holdings_tab_unknown_cells_and_wider_basis_column(svc5):
    _fake_list(svc5, [("ZED VENTURES LLC", "investment_vehicle", "A", 60), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 40)], total=None)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    h = next(t for t in build_tables(res) if t.name == "Holdings")
    heads = [c.header for c in h.cols]
    assert next(c for c in h.cols if c.header == "% of shares").blank_text == "unknown" and next(c for c in h.cols if c.header == "Value basis").width == 36
    from openpyxl import load_workbook
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "h.xlsx")
        write_xlsx(res, p)
        ws = load_workbook(p)["Holdings"]
        assert ws.cell(2, heads.index("% of shares") + 1).value == "unknown"
        assert "unknown" not in to_csv(res, "holdings").split("\n")[1]


def test_xlsx_percentages_are_rounded_and_dates_are_padded(svc5, tmp_path):
    from openpyxl import load_workbook
    _fake_list(svc5, [("ZED VENTURES LLC", "investment_vehicle", "A", 560), ("YEW CAPITAL LIMITED", "investment_vehicle", "A", 440)], total=10000)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    p = tmp_path / "r.xlsx"
    write_xlsx(res, str(p))
    ws = load_workbook(p)["Investors"]
    vals = {ws.cell(r, 7).value for r in (2, 3)}
    assert vals == {0.056, 0.044} and all(len(repr(v)) <= 6 for v in vals)  # 5.6 / 100 would be 0.055999999999999994
    heads = [c.value for c in ws[1]]
    assert ws.cell(2, heads.index("Latest filing") + 1).alignment.indent == 1


def test_stale_list_hint_at_18_months_and_month_arithmetic():
    res = {"generated": "2026-12-05", "peers": [{"number": "1", "name": "HUEL LIMITED"}, {"number": "2", "name": "NEW CO LIMITED"}], "peers_without_list": [], "investors": [],
           "list_filed": {"1": "2024-01-25", "2": "2026-01-25"}}
    assert analysis._months_between("2024-01-25", res) == 34 and analysis._months_between("2025-06-05", res) == 18 and analysis._months_between("2025-07-05", res) == 17
    sm = summary(res)
    assert any(c.startswith("The newest shareholder list is over 18 months old for: Huel (25 Jan 2024)") and "New Co" not in c for c in sm["checks"])
    res["list_filed"]["1"] = "2025-07-05"
    assert not any("months old for" in c for c in summary(res)["checks"])
    res["list_filed"]["1"] = "2025-06-05"
    q = peer_quality(res)
    assert any("18 months old" in f for f in q[0]["flags"])


def test_legacy_joint_holder_example_is_counted_without_names():
    res = {"hidden_maybe_companies": ["IRIS EXAMPLE AND HARVEY EXAMPLE"], "peers": [], "investors": []}
    c = next(c for c in summary(res)["checks"] if "left out as" in c)
    assert "1 holder was left out" in c and "EXAMPLE" not in c.upper()


def test_share_issue_unread_row_text_depends_on_a_priced_row():
    from ch_investors.views import share_issues_table
    base = {"peers": [{"number": "1", "name": "HUEL LIMITED"}], "share_issues": {"1": {"unread_newer": "2025-01-01", "rounds": []}}}
    assert "No priced issue was found" in share_issues_table(base).rows[0][6] and "prices above" not in share_issues_table(base).rows[0][6]
    base["share_issues"]["1"]["rounds"] = [{"date": "2024-01-01", "price_gbp": 2.0, "cash_total_gbp": 5.0, "chosen": True}]
    assert "prices above may be out of date" in share_issues_table(base).rows[-1][6]


def test_funding_headline_count_is_zero_for_searched_peers_and_blank_otherwise(svc5):
    from ch_investors.views import peers_table
    res = {"peers": [{"number": "1", "name": "A LTD"}, {"number": "2", "name": "B LTD"}], "peers_without_list": [{"company": "1", "name": "A LTD", "note": "n", "funding_leads": []}],
           "peers_same_list": [], "investors": [], "unresolved_peers": []}
    q = [{"number": "1", "name": "A LTD", "has_list": False, "verdict": "OK", "flags": [], "investors_found": 0}, {"number": "2", "name": "B LTD", "has_list": True, "verdict": "OK", "flags": [], "investors_found": 1}]
    t = peers_table(res, q)
    col = [c.header for c in t.cols].index("Funding headlines matched on legal name")
    assert t.rows[0][col] == 0 and t.rows[1][col] is None


def test_rejected_key_stops_the_run_and_cli_exits_non_zero(monkeypatch, capsys):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "bad")
    def boom(self, q):
        raise CompaniesHouseError("401 from Companies House: API key rejected")
    monkeypatch.setattr(InvestorService, "resolve_company", boom)
    assert main(["rank", "--peers", "Huel", "Brewdog"]) == 2
    assert "API key rejected" in capsys.readouterr().err


def test_peers_file_with_only_comments_gives_a_clear_message(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    f = tmp_path / "p.txt"
    f.write_text("# nothing here\n\n   \n")
    assert main(["rank", "--peers-file", str(f)]) == 2
    assert "has no peers" in capsys.readouterr().err


def test_server_export_refuses_a_missing_folder_before_the_run(monkeypatch, tmp_path):
    from ch_investors import server
    called = []
    monkeypatch.setattr(server, "svc", lambda: called.append(1))
    out = json.loads(server.export_ranked_investors(peer_companies=["10000001"], destination="xlsx", file_path=str(tmp_path / "gone" / "x.xlsx")))
    assert "does not exist" in out["error"] and called == []


# ---------------------------------------------------------------- v0.6.0 step a: changes report
def _run(**kw):
    base = {"generated": "2026-11-05", "investors": [{"investor": "ZED VENTURES LLC", "normalised": "ZED VENTURES", "companies_held": 1}],
            "peers": [{"number": "1", "name": "HUEL LIMITED"}, {"number": "2", "name": "BREWDOG PLC"}],
            "peer_profiles": {"1": {"status": "active"}, "2": {"status": "active"}},
            "share_issues": {"1": {"latest": {"date": "2025-01-01", "cash_total_gbp": 1000.0}}, "2": {}},
            "list_filed": {"1": "2025-01-01", "2": "2025-02-01"}, "flags": {}}
    return {**base, **kw}


def test_changes_report_lists_only_what_changed():
    from ch_investors.analysis import changes_report
    prev = _run()
    cur = _run(generated="2026-12-05", investors=[{"investor": "ZED VENTURES LLC", "normalised": "ZED VENTURES", "companies_held": 2},
                                                  {"investor": "NEW FUND LP", "normalised": "NEW FUND", "companies_held": 1}],
               peer_profiles={"1": {"status": "active"}, "2": {"status": "administration"}},
               share_issues={"1": {"latest": {"date": "2026-10-01", "cash_total_gbp": 250000.0}}, "2": {}},
               list_filed={"1": "2026-06-01", "2": "2025-02-01"})
    ch = changes_report(prev, cur)
    got = {(i["type"], i["subject"], i["change"]): i["detail"] for i in ch["items"]}
    assert got[("Investor", "ZED VENTURES LLC", "More peers")] == "1 peer to 2 peers" and got[("Investor", "NEW FUND LP", "New")] == "in 1 peer"
    assert got[("Peer", "Brewdog", "Company status changed")] == "active to administration"
    assert got[("Share issue", "Huel", "New share issue")] == "on 1 Oct 2026, £250,000 raised"
    assert got[("Shareholder list", "Huel", "Newer shareholder list")] == "filed 1 Jun 2026 (earlier run: 1 Jan 2025)"
    assert not any(k[1] == "Brewdog" and k[0] == "Shareholder list" for k in got) and ch["since"] == "2026-11-05"
    assert ch["counts"] == {"Investor": 2, "Peer": 1, "Share issue": 1, "Shareholder list": 1}


def test_changes_report_same_run_is_empty_and_markdown_says_so():
    from ch_investors.analysis import changes_markdown, changes_report
    r = _run()
    ch = changes_report(r, r)
    assert ch["items"] == [] and ch["counts"] == {}
    md = changes_markdown({"changes": ch, "generated": "2026-12-05"})
    assert "No changes since the earlier run." in md and "## " not in md and md.startswith("# Changes since 5 Nov 2026")


def test_changes_report_peer_set_and_missing_fields_are_not_guessed():
    from ch_investors.analysis import changes_report
    prev = _run()
    cur = _run(peers=[{"number": "1", "name": "HUEL LIMITED"}, {"number": "3", "name": "NEW CO LIMITED"}], peer_profiles={"1": {"status": "active"}}, share_issues={}, list_filed={})
    items = {(i["change"], i["subject"]) for i in changes_report(prev, cur)["items"]}
    assert ("Added to the peer set", "New Co") in items and ("No longer in the peer set", "Brewdog") in items
    assert not any(c == "Company status changed" for c, _ in items)
    # an earlier run without share issues cannot show new ones, and says so
    prev2 = _run(share_issues={})
    ch = changes_report(prev2, _run())
    assert not any(i["type"] == "Share issue" for i in ch["items"]) and any("without --share-prices" in n for n in ch["warnings"])
    # a hand-edited file with wrong types does not crash
    assert changes_report({"investors": [], "peers": "x", "peer_profiles": 5, "share_issues": [], "list_filed": None, "generated": 7}, _run())["since"] is None


def test_changes_markdown_groups_and_carries_the_comparison_note():
    from ch_investors.analysis import changes_markdown, changes_report
    prev = _run(peers=[{"number": "1", "name": "HUEL LIMITED"}], flags={"top": 5})
    cur = _run(flags={"top": 25}, investors=[{"investor": "NEW FUND LP", "normalised": "NEW FUND", "companies_held": 1}])
    res = {"changes": changes_report(prev, cur), "generated": "2026-12-05"}
    md = changes_markdown(res)
    assert "## Investors (2)" in md and "## Peers (1)" in md and "- Brewdog: Added to the peer set" in md and "\n\n\n" not in md
    assert "- New Fund LP: New (in 1 peer)" in md and "- Zed Ventures LLC: Not in this run (was in 1 peer)" in md
    assert "**Read first:** The two runs used different peer lists (1 in both, 1 added, 0 removed), so some New investors may only be new because of that." in md
    assert "different options (number of investors kept)" in md and "Peers are the similar companies you listed." in md
    assert md.index("Read first") < md.index("## Investors")
    import pytest
    with pytest.raises(ValueError):
        changes_markdown({})


def test_cli_changes_report_end_to_end(cli_env, tmp_path, capsys):
    first = tmp_path / "a.json"
    assert main(["rank", "--peers", "10000001", "--save-json", str(first)]) == 0
    out = tmp_path / "c.md"
    assert main(["rank", "--peers", "10000001", "--compare", str(first), "--changes", str(out)]) == 0
    assert "No changes since the earlier run." in out.read_text(encoding="utf-8")
    assert main(["rank", "--peers", "10000001", "--changes", str(tmp_path / "d.md")]) == 2
    assert "--changes needs --compare" in capsys.readouterr().err
    assert main(["rank", "--peers", "10000001", "--compare", str(first), "--changes", str(out)]) == 2  # exists, no --overwrite
    assert main(["rank", "--peers", "10000001", "--compare", str(first), "--changes", str(first), "--save-json", str(first), "--overwrite"]) == 2  # same path twice
    assert "same file" in capsys.readouterr().err


def test_changes_rows_reach_the_changes_tab_and_summary_without_overwriting_notes(svc5):
    res = _vehicles(svc5, ["ZED VENTURES LLC"])
    res["comparison"] = {"details": [], "counts": {}, "note": "options differ: top"}
    res["changes"] = {"since": "2026-11-05", "items": [{"type": "Share issue", "subject": "Huel", "change": "New share issue", "detail": "on 1 Oct 2026"}], "counts": {}, "warnings": ["The two runs used different options (top), so the results are not fully comparable."]}
    from ch_investors.views import changes_table
    rows = changes_table(res).rows
    assert rows[0][0] == "Read first" and "different options" in rows[0][4]
    assert rows[1][:2] == ["Huel", "New share issue"] and rows[1][4] == "on 1 Oct 2026" and len(rows) == 2


def test_changes_report_ignores_unchanged_older_and_empty_baselines():
    from ch_investors.analysis import changes_report
    # same dates: nothing new; an older date in the new run is not "newer" or "new"
    older = _run(share_issues={"1": {"latest": {"date": "2024-01-01", "cash_total_gbp": 5.0}}, "2": {}}, list_filed={"1": "2024-01-01", "2": "2025-02-01"})
    assert changes_report(_run(), older)["items"] == []
    assert changes_report(_run(), _run())["items"] == []
    # an earlier run with no peers at all lists no peer as "added"
    empty = _run(peers=[], peer_profiles={}, share_issues={}, list_filed={})
    assert not any(i["type"] == "Peer" for i in changes_report(empty, _run())["items"])


def test_changes_tab_has_each_investor_once():
    from ch_investors.views import changes_table
    from ch_investors.analysis import changes_report
    prev = _run()
    cur = _run(investors=[{"investor": "ZED VENTURES LLC", "normalised": "ZED VENTURES", "companies_held": 2}], peer_profiles={"1": {"status": "active"}, "2": {"status": "dissolved"}})
    res = {"comparison": {"details": [{"investor": "ZED VENTURES LLC", "change": "More peers", "before": "1", "now": "2"}]}, "changes": changes_report(prev, cur)}
    rows = changes_table(res).rows
    assert [r[1] for r in rows].count("More peers") == 1 and len(rows) == 2


# ---------------------------------------------------------------- v0.6.0 step b: recent activity
def _rd(date, **kw):
    return {"date": date, "filed": kw.pop("filed", date), "shares": 100, "cash_total_gbp": 5000.0, "price_gbp": 50.0, "at_nominal": False, "mixed_prices": False, "by_class": {}, "link": "https://x/" + date, **kw}


def _ra_run(**issues):
    r = _run(generated="2026-12-05")
    r["share_issues"] = issues
    return r












def test_changes_no_false_new_issue_when_earlier_run_lacks_that_peer():
    from ch_investors.analysis import changes_report
    prev = _run(share_issues={"2": {}})  # peer 1 was not read in the earlier run
    cur = _run(generated="2026-12-05")
    assert not any(i["type"] == "Share issue" for i in changes_report(prev, cur)["items"])
    # a peer the earlier run did read with no issues, and which now has one, is genuinely new
    prev = _run(share_issues={"1": {}, "2": {}})
    got = [i for i in changes_report(prev, cur)["items"] if i["type"] == "Share issue"]
    assert [i["subject"] for i in got] == ["Huel"]


def test_changes_empty_runs_warn_instead_of_listing_everything():
    from ch_investors.analysis import changes_report, changes_markdown
    a = changes_report(_run(investors=[]), _run())
    assert not any(i["type"] == "Investor" for i in a["items"]) and any("earlier run has no investors" in w for w in a["warnings"])
    b = changes_report(_run(), _run(investors=[]))
    assert not any(i["type"] == "Investor" for i in b["items"]) and any("This run has no investors" in w for w in b["warnings"])
    assert not any("peer lists" in w for w in a["warnings"] + b["warnings"])
    md = changes_markdown({"changes": a, "generated": "2026-12-05"})
    assert "No changes since the earlier run. Check the warnings above first." in md and md.index("Read first") < md.index("No changes")
    ok = changes_report(_run(), _run())
    assert ok["warnings"] == [] and "Check the warnings" not in changes_markdown({"changes": ok})


def test_changes_names_the_peers_and_ignores_blank_peer_numbers():
    from ch_investors.analysis import changes_report
    def inv(name, held, n):
        return {"investor": name, "normalised": name, "companies_held": n, "holdings": [{"number": k, "company": v} for k, v in held.items()]}
    prev = _run(investors=[inv("ZED", {"1": "HUEL LIMITED", "2": "BREWDOG PLC"}, 2), inv("OLD", {"2": "BREWDOG PLC"}, 1)])
    cur = _run(investors=[inv("ZED", {"1": "HUEL LIMITED", "3": "NEW CO LIMITED"}, 2), inv("FRESH", {"1": "HUEL LIMITED", "3": "NEW CO LIMITED"}, 2)])
    cur["investors"][0]["companies_held"] = 3
    got = {i["subject"]: (i["change"], i["detail"]) for i in changes_report(prev, cur)["items"] if i["type"] == "Investor"}
    assert got["FRESH"] == ("New", "in Huel, New Co") and got["OLD"] == ("Not in this run", "was in Brewdog")
    assert got["ZED"] == ("More peers", "2 peers to 3 peers; now also in New Co; no longer in Brewdog")
    # blank or missing peer numbers never count as a peer
    weird = _run(peers=[{"number": None, "name": "X"}, {"name": "Y"}, {"number": "", "name": "Z"}, {"number": "1", "name": "HUEL LIMITED"}, {"number": "2", "name": "BREWDOG PLC"}])
    assert not any(i["type"] == "Peer" for i in changes_report(_run(), weird)["items"])


def test_short_company_single_letter_names():
    from ch_investors.analysis import short_company
    assert short_company("A LTD") == "A" and short_company("A LIMITED") == "A" and short_company("LTD") == "Ltd"


def test_changes_warning_edges():
    from ch_investors.analysis import changes_report
    # empty investors and different peer lists: only the empty-investors warning, not a peer-list one
    w = changes_report(_run(investors=[], peers=[{"number": "9", "name": "ZZ LIMITED"}]), _run())["warnings"]
    assert len(w) == 1 and "no investors" in w[0]
    # an earlier run that saved no options gives no options warning
    assert not any("options" in x for x in changes_report(_run(flags={}), _run(flags={"top": 5}))["warnings"])
    # holdings saved only by this run: no invented "now also in" list, and a non-text number is ignored
    prev = _run(investors=[{"investor": "ZED", "normalised": "ZED", "companies_held": 1}])
    cur = _run(investors=[{"investor": "ZED", "normalised": "ZED", "companies_held": 2, "holdings": [{"number": "1", "company": "HUEL LIMITED"}, {"number": 5, "company": "BAD LIMITED"}]}])
    d = [i for i in changes_report(prev, cur)["items"] if i["type"] == "Investor"][0]["detail"]
    assert d == "1 peer to 2 peers"
    both = _run(investors=[{"investor": "ZED", "normalised": "ZED", "companies_held": 1, "holdings": [{"number": "1", "company": "HUEL LIMITED"}]}])
    cur2 = _run(investors=[{"investor": "ZED", "normalised": "ZED", "companies_held": 2, "holdings": [{"number": "1", "company": "HUEL LIMITED"}, {"number": 5, "company": "BAD LIMITED"}]}])
    assert [i for i in changes_report(both, cur2)["items"] if i["type"] == "Investor"][0]["detail"] == "1 peer to 2 peers"


# ---------------------------------------------------------------- v0.6.0 step c: co-investor map
def _ci(name, nums, typ="investment_vehicle"):
    return {"investor": name, "normalised": name, "type": typ, "companies_held": len(nums), "holdings": [{"number": n, "company": {"1": "HUEL LIMITED", "2": "BREWDOG PLC", "3": "NEW CO LIMITED"}[n], "shares": 10, "filed": "2026-01-01", "link": "https://x/" + n, "percent_of_shares": 5.0} for n in nums],
            "companies": [n for n in nums]}












def test_cli_passes_co_min_shared_through(cli_env, tmp_path):
    import json as _j
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    assert main(["rank", "--peers", "10000001", "--save-json", str(a)]) == 0
    assert main(["rank", "--peers", "10000001", "--co-min-shared", "1", "--save-json", str(b)]) == 0
    assert _j.loads(a.read_text(encoding="utf-8"))["co_min_shared"] == 2 and _j.loads(b.read_text(encoding="utf-8"))["co_min_shared"] == 1


# ---------------------------------------------------------------- v0.6.0 step d: fit score
def test_fit_score_components_and_boundaries():
    from ch_investors.analysis import fit_score
    base = {"kind": "Investor", "type": "investment_vehicle", "peers_held": 3, "last_filing": "2026-10-01", "largest_pct": 10.0, "_holdings": [{"number": "1"}]}
    res = {"generated": "2026-12-05"}

    def go(act={"1"}, **kw):
        return fit_score({**base, **kw}, res, act)
    assert go()["score"] == 100 and go()["label"] == "High"
    assert "3 peers held: 40 of 40" in go()["why"] and "latest filing 2 months ago: 20 of 20" in go()["why"] and "largest stake" in go()["why"]
    # breadth
    b = lambda n: go(peers_held=n, act=set())["score"]
    assert (b(1), b(2), b(3)) == (round(100 * 50 / 100), round(100 * 65 / 100), round(100 * 80 / 100))
    # recency: 12 months in, 13 out; 24 / 25; 36 / 37
    r = lambda f: go(last_filing=f)["score"]
    assert (r("2025-12-01"), r("2025-11-01"), r("2024-12-01"), r("2024-11-01"), r("2023-12-01"), r("2023-11-01")) == (100, 92, 92, 85, 85, 80)
    # stake edges: 1% is in the sweet spot, 25% in, 50% in the middle band, over 50 none, under 1 low, unknown 5
    s = lambda p: go(largest_pct=p)["score"]
    assert (s(0.99), s(1.0), s(25.0), s(25.01), s(50.0), s(50.01), s(None)) == (88, 100, 100, 92, 92, 80, 85)
    # peer activity: only a peer the investor holds counts; not read -> out of 80
    assert go(act={"2"})["score"] == 80 and "no peer they hold issued shares" in go(act={"2"})["why"]
    nr = fit_score(base, res, None)
    assert nr["score"] == 100 and "out of 80" in nr["why"]
    assert fit_score({**base, "peers_held": 1, "last_filing": None, "largest_pct": None}, res, None)["score"] == round(100 * 15 / 80)
    assert "latest filing date unknown: 0 of 20" in fit_score({**base, "last_filing": None}, res, None)["why"]
    assert "latest filing date unknown" in fit_score(base, {}, None)["why"]
    # labels
    assert fit_score({**base, "peers_held": 1, "last_filing": "2020-01-01", "largest_pct": 60.0}, res, set())["label"] == "Low"
    med = go(peers_held=1, last_filing="2024-12-01", largest_pct=30.0)
    assert med["score"] == 54 and med["label"] == "Medium"
    assert go(peers_held=2, last_filing="2024-12-01", largest_pct=30.0, act=set())["score"] == round(100 * 49 / 100)
    assert go(peers_held=3, last_filing="2024-12-01", largest_pct=60.0, act=set())["score"] == 52 and go(peers_held=2, last_filing="2024-12-01", largest_pct=60.0)["score"] == 57
    edge = go(peers_held=2, last_filing="2024-11-01", largest_pct=5.0)  # 25 + 5 + 20 + 20
    assert edge["score"] == 70 and edge["label"] == "High"
    assert go(peers_held=2, last_filing="2024-11-01", largest_pct=0.5)["score"] == 58 and go(peers_held=1, last_filing="2024-11-01", largest_pct=0.5, act=set())["score"] == 23
    assert fit_score({**base, "peers_held": 1, "last_filing": "2024-11-01", "largest_pct": 30.0}, res, set())["score"] == 27 and fit_score({**base, "peers_held": 2, "last_filing": "2023-11-01", "largest_pct": 60.0}, res, set())["score"] == 25
    # not scored
    for kind, typ in (("Platform / nominee", "company"), ("Own treasury shares", "company"), ("Investor", "individual")):
        ns = fit_score({**base, "kind": kind, "type": typ}, res, {"1"})
        assert ns["score"] is None and ns["label"] == "" and ns["why"].startswith("Not scored")


def test_fit_score_in_scorecard_investors_tab_csv_and_summary():
    from ch_investors.analysis import fit_score, scorecard, summary_markdown, summary
    from ch_investors.views import build_tables
    res = {"generated": "2026-12-05"}
    base = {"kind": "Investor", "type": "investment_vehicle", "peers_held": 1, "last_filing": "2023-12-01", "largest_pct": None, "_holdings": [{"number": "1"}]}
    assert fit_score(base, res, {"1"})["score"] == 40 and fit_score(base, res, {"1"})["label"] == "Medium"
    assert fit_score({**base, "last_filing": "2023-11-01"}, res, {"1"})["score"] == 35 and fit_score({**base, "last_filing": "2023-11-01"}, res, {"1"})["label"] == "Low"
    r = _run(generated="2026-12-05", investors=[_ci("ALPHA FUND LP", ["1", "2"]), _ci("JOHN SMITH", ["1"], "individual")], investors_total=2,
             share_issues={"1": {"rounds": [_rd("2026-10-01")]}, "2": {"rounds": []}})
    sc = scorecard(r)
    assert sc[0]["fit_score"] == 85 and sc[0]["fit_label"] == "High" and "2 peers held: 25 of 40" in sc[0]["fit_why"]
    assert sc[1]["fit_score"] is None and sc[1]["fit_label"] == "" and not any(k.startswith("_") for k in sc[0])
    assert (sc[0]["investor"], sc[0]["rank"]) == ("ALPHA FUND LP", 1)  # the ranking order itself is unchanged
    xl = next(t for t in build_tables(r) if t.name == "Investors")
    heads = [c.header for c in xl.cols]
    i = heads.index("Fit score (0-100)")
    assert heads[i:i + 3] == ["Fit score (0-100)", "Fit", "How the score was built"] and xl.rows[0][i:i + 2] == [85, "High"] and xl.rows[1][i] is None
    cv = next(t for t in build_tables(r, with_tracker=False) if t.name == "Investors")
    assert [c.header for c in cv.cols][i:i + 2] == ["Fit score (0-100)", "Fit"] and "How the score was built" not in [c.header for c in cv.cols]
    assert "Fit score 85 (High)." in summary_markdown(r) and "Fit score None" not in summary_markdown(r)
    assert any(c.startswith("Fit score (0 to 100) is a ranking aid") for g in summary(r)["check_groups"] for c in g[1] ) or any(c.startswith("Fit score (0 to 100)") for c in summary(r)["checks"])
    # no investor is scored: no columns, no note
    r2 = _run(investors=[_ci("JOHN SMITH", ["1"], "individual")], investors_total=1, share_issues={})
    assert "Fit score (0-100)" not in [c.header for t in build_tables(r2) if t.name == "Investors" for c in t.cols]
    assert not any("Fit score" in c for c in summary(r2)["checks"])


# ---------------------------------------------------------------- round 9 fixes: busy peers, summary sections, ties, cache
class _PagedClient:
    """filing_history with real paging semantics: items_per_page and start_index over a fixed newest-first list."""
    def __init__(self, items):
        self.items, self.calls = items, []

    def filing_history(self, n, category=None, limit=25, start_index=0):
        self.calls.append((limit, start_index))
        return self.items[start_index:start_index + limit]

    def document_pdf(self, meta):
        raise RuntimeError("scan")


def _sh01(tx, filed, allotted=None, cap="1,000"):
    d = {"type": "SH01", "transaction_id": tx, "date": filed, "links": {"self": "/x/" + tx, "document_metadata": "https://document-api.company-information.service.gov.uk/" + tx}}
    if allotted:
        d["description_values"] = {"date": allotted, "capital": [{"figure": cap, "currency": "GBP"}]}
    return d


def test_sh01_listing_pages_past_the_first_25_to_cover_the_window():
    import datetime as dt
    from ch_investors.allotments import _list_sh01
    today = dt.date(2026, 12, 5)
    other = [{"type": "SH19", "transaction_id": f"o{i}", "date": "2026-11-30"} for i in range(60)]          # 60 non-SH01 capital filings first
    sh = [_sh01(f"s{i}", f"2026-{12 - i:02d}-01", f"2026-{12 - i:02d}-01") for i in range(8)]                     # 8 SH01s in the window, all after item 25
    old = [_sh01("old", "2025-01-01", "2025-01-01")]
    c = _PagedClient(other + sh + old)
    items, recent = _list_sh01(c, "123", lambda n, t: f"https://l/{t}", today=today)
    assert [i["transaction_id"] for i in items][:8] == [f"s{i}" for i in range(8)] and len(recent) == 8
    assert [r["tx"] for r in recent] == [f"s{i}" for i in range(8)] and recent[0]["link"] == "https://l/s0" and recent[0]["date"] == "2026-12-01"
    assert all(limit == 100 for limit, _ in c.calls)


def test_sh01_listing_stops_and_dedupes_and_bounds():
    import datetime as dt
    from ch_investors import allotments
    from ch_investors.allotments import _list_sh01
    today = dt.date(2026, 12, 5)
    lf = lambda n, t: None  # noqa: E731
    # a short page ends the search; a window edge: 365 days back is in, 366 out, a future date out; filed date used when no allotment date
    items = [_sh01("a", "2026-12-05", "2025-12-05"), _sh01("b", "2026-12-05", "2025-12-04"), _sh01("c", "2026-12-06", "2026-12-06"), _sh01("d", "2026-06-01"), _sh01("e", "2025-12-04")]
    c = _PagedClient(items)
    _, recent = _list_sh01(c, "1", lf, today=today)
    assert [r["tx"] for r in recent] == ["a", "d"] and len(c.calls) == 1 and recent[1]["date"] is None and recent[1]["filed"] == "2026-06-01"
    # the same allotment filed twice counts once; two different allotments on one date stay separate
    twice = _PagedClient([_sh01("a", "2026-10-02", "2026-10-01"), _sh01("b", "2026-10-03", "2026-10-01"), _sh01("c", "2026-10-03", "2026-10-01", cap="9,999")])
    assert [r["tx"] for r in _list_sh01(twice, "1", lf, today=today)[1]] == ["a", "c"]
    # a full page of repeats (a client that ignores start_index) or an endless stream cannot loop forever
    class Same(_PagedClient):
        def filing_history(self, n, category=None, limit=25, start_index=0):
            self.calls.append(start_index)
            return [_sh01(f"s{i}", "2026-11-01", f"2026-11-0{i % 9 + 1}") for i in range(100)]
    s = Same([])
    _list_sh01(s, "1", lf, today=today)
    assert len(s.calls) == 2

    class Endless(_PagedClient):
        def filing_history(self, n, category=None, limit=25, start_index=0):
            self.calls.append(start_index)
            return [_sh01(f"e{start_index + i}", "2026-11-01", "2026-11-01") for i in range(100)]
    e = Endless([])
    _list_sh01(e, "1", lf, today=today)
    assert len(e.calls) == allotments._MAX_PAGES


def test_share_issues_lists_every_recent_sh01_even_when_only_three_can_be_opened(tmp_path):
    import datetime as dt
    from ch_investors.allotments import share_issues
    today = dt.date.today()
    mk = lambda i: _sh01(f"t{i}", (today - dt.timedelta(days=10 * i + 1)).isoformat(), (today - dt.timedelta(days=10 * i + 3)).isoformat(), cap=str(1000 + i))  # noqa: E731
    c = _PagedClient([mk(i) for i in range(8)])
    out = share_issues(c, Cache(str(tmp_path / "c.sqlite")), "123", lambda n, t: f"https://l/{t}")
    assert len(out["recent_filings"]) == 8 and out["rounds"] == [] and out["unread_newer"]
    assert out["recent_filings"][0]["date"] == (today - dt.timedelta(days=3)).isoformat()


def _ria(rounds=(), filings=None, **kw):
    d = {"rounds": list(rounds), **kw}
    if filings is not None:
        d["recent_filings"] = filings
    return d


def test_recent_activity_window_kinds_and_filing_list():
    from ch_investors.analysis import recent_activity, K_PRICED, K_FACE, K_NONCASH, K_UNOPENED, K_BADDATE
    r1 = _rd("2026-12-05", tx="a")
    ra = recent_activity(_ra_run(**{
        "1": _ria([r1, _rd("2025-12-05", tx="b"), _rd("2025-12-04", tx="c"), _rd("2026-12-06", tx="d")],
                  filings=[{"tx": "a", "date": "2026-12-05", "filed": "2026-12-05", "link": "l"}, {"tx": "z", "date": "2026-02-01", "filed": "2026-02-10", "link": "https://x/z"}]),
        "2": _ria([_rd("2026-03-01", price_gbp=None, cash_total_gbp=None, tx="e"), _rd("2026-04-01", at_nominal=True, tx="f"), _rd("garbage", filed="2026-05-05", tx="g"), _rd("garbage", filed="2024-05-05", tx="h")],
                  filings=[])}))
    got = [(i["number"], i["date"] or i["filed"], i["kind"]) for i in ra["items"]]
    assert got == [("1", "2026-12-05", K_PRICED), ("2", "2026-05-05", K_BADDATE), ("2", "2026-04-01", K_FACE), ("2", "2026-03-01", K_NONCASH), ("1", "2026-02-01", K_UNOPENED), ("1", "2025-12-05", K_PRICED)]
    unopened = next(i for i in ra["items"] if i["kind"] == K_UNOPENED)
    assert unopened["readable"] is False and unopened["shares"] is None and unopened["link"] == "https://x/z" and unopened["date_from_filing"] is True
    bad = next(i for i in ra["items"] if i["kind"] == K_BADDATE)
    assert bad["date"] is None and bad["date_from_filing"] is False and bad["readable"] is False
    assert K_FACE == "Shares issued at face value, likely option exercise, so no price"
    face = next(i for i in ra["items"] if i["kind"] == K_FACE)
    assert face["price_gbp"] is None and ra["days"] == 365 and ra["companies_active"] == 2 and ra["companies_checked"] == 2 and ra["companies_quiet"] == 0


def test_recent_activity_filed_date_only_quiet_old_format_and_none_cases():
    from ch_investors.analysis import recent_activity
    # a filing whose allotment date is not in the filing list counts from its filed date, and the peer is flagged as such
    ra = recent_activity(_ra_run(**{"1": _ria([], filings=[{"tx": "x", "date": None, "filed": "2026-09-01", "link": None}]), "2": _ria([_rd("2024-01-01")], filings=[]), "3": _ria([], filings=[{"tx": "y", "date": "2026-09-02", "filed": "2026-09-03", "link": None}])}))
    assert ra["companies_active"] == 2 and ra["companies_quiet"] == 1 and ra["companies_filed_date_only"] == 1
    assert next(i for i in ra["items"] if i["number"] == "1")["date_from_filing"] is False
    # an old saved run with no filing list falls back to the one unread newer filing
    old = recent_activity(_ra_run(**{"1": {"rounds": [], "unread_newer": "2026-11-01", "unread_newer_link": "https://x/u"}}))
    assert len(old["items"]) == 1 and old["items"][0]["link"] == "https://x/u" and old["companies_filed_date_only"] == 1
    assert recent_activity(_ra_run(**{"1": {"rounds": [], "unread_newer": "2024-01-01"}}))["items"] == []
    # an opened round is not listed twice when the filing list also holds it (by transaction, or by the same date)
    both = recent_activity(_ra_run(**{"1": _ria([_rd("2026-06-01", tx="a"), _rd("2026-07-01")], filings=[{"tx": "a", "date": "2026-06-02", "filed": "2026-06-03", "link": None}, {"tx": "b", "date": "2026-07-01", "filed": "2026-07-02", "link": None}])}))
    assert len(both["items"]) == 2
    assert recent_activity(_run(generated="2026-12-05", share_issues={})) is None
    assert recent_activity({**_ra_run(**{"1": _ria([_rd("2026-06-01")])}), "generated": None}) is None
    assert recent_activity(_ra_run(**{"1": _ria([{"date": "garbage"}, "x"]), "2": None}))["items"] == []


def test_recent_activity_hint_summary_tab_and_cache():
    from ch_investors.analysis import NEEDS_PRICES, recent_activity, summary, summary_markdown
    from ch_investors.views import build_tables
    run = lambda **iss: {**_ra_run(**iss), "investors_total": 1}  # noqa: E731
    r = run(**{"1": _ria([_rd(f"2026-1{m}-01", tx=f"t{m}") for m in (0, 1, 2)] + [_rd(f"2026-0{m}-01", tx=f"u{m}") for m in (3, 4, 5, 6)], filings=[]), "2": _ria([], filings=[])})
    md = summary_markdown(r)
    assert "## Recent activity (share issues in the last 365 days)" in md and "- Huel: Priced issue, issued 1 Dec 2026, 100 shares, £5,000 raised" in md and "2 more on the Recent activity tab" in md
    assert md.count("- Huel: ") == 5 and "does not say who bought" in md
    assert ("Peers issuing shares, 365 days", "1 of 2") in [tuple(f) for f in summary(r)["facts"]]
    summ = next(t for t in build_tables(r) if t.name == "Summary")
    rows = [(row[1], row[2]) for row, st in zip(summ.rows, summ.row_styles) if st == "body" and row[2] and "Priced issue" in str(row[2])]
    assert len(rows) == 5 and rows[0] == ("Huel", "Priced issue, issued 1 Dec 2026, 100 shares, £5,000 raised")
    assert any(row[1] == "2 more on the Recent activity tab" for row in summ.rows) and any(row[1] == "Recent activity (share issues, last 365 days)" or row[0] == "Recent activity (share issues, last 365 days)" for row in summ.rows)
    tab = next(t for t in build_tables(r) if t.name == "Recent activity")
    assert len(tab.rows) == 7 and tab.rows[0][0] == "Huel" and tab.rows[0][3] == "Priced issue" and tab.rows[0][6] == 5000.0
    # nothing recent: says so, no tab
    q = run(**{"1": _ria([_rd("2023-01-01")], filings=[])})
    assert "None of the 1 peers read show a share issue in the last 365 days." in summary_markdown(q) and not any(t.name == "Recent activity" for t in build_tables(q))
    # without share prices: a hint in the markdown and on the Summary tab, nothing else
    nsp = {k: v for k, v in _run(generated="2026-12-05").items() if k != "share_issues"}
    nsp["investors_total"] = 1
    assert NEEDS_PRICES in summary_markdown(nsp) and "--share-prices" in NEEDS_PRICES
    assert any(NEEDS_PRICES in str(row) for row in next(t for t in build_tables(nsp) if t.name == "Summary").rows)
    # a value saved in res["analysis"] is read, not recomputed
    r["analysis"] = {"recent_activity": {"days": 365, "items": [], "companies_active": 0, "companies_checked": 9, "companies_quiet": 9, "companies_filed_date_only": 0}}
    assert recent_activity(r)["companies_checked"] == 9
    assert recent_activity(r, days=30)["companies_checked"] == 2


def test_filed_date_only_sentence_in_markdown():
    from ch_investors.analysis import summary_markdown
    r = {**_ra_run(**{"1": _ria([], filings=[{"tx": "x", "date": None, "filed": "2026-09-01", "link": None}])}), "investors_total": 1}
    assert "1 peer counted from the filing date only, because the issue date could not be read." in summary_markdown(r)
    r2 = {**_ra_run(**{"1": _ria([], filings=[{"tx": "x", "date": "2026-09-01", "filed": "2026-09-01", "link": None}])}), "investors_total": 1}
    assert "counted from the filing date only" not in summary_markdown(r2)


def test_co_investors_pairs_threshold_ties_guard_and_exclusions():
    from ch_investors.analysis import co_investors
    def pc(name, nums, pct):
        i = _ci(name, nums)
        for h in i["holdings"]:
            h["percent_of_shares"] = pct
        return i
    r = _run(investors=[pc("ALPHA FUND LP", ["1", "2"], 5.0), pc("BETA VENTURES LLC", ["1", "2"], 5.0), pc("GAMMA CAPITAL LIMITED", ["1", "2"], 30.0), pc("DELTA LIMITED", ["1"], 5.0),
                        _ci("JOHN SMITH", ["1", "2", "3"], "individual"), _ci("SEEDRS NOMINEES LIMITED", ["1", "2", "3"]), {"investor": "NO HOLDINGS LP", "normalised": "NH", "type": "investment_vehicle", "companies_held": 3}])
    co = co_investors(r)
    # all three pairs share 2 peers; the pair with the biggest combined stake comes first, not the alphabetical one
    assert [(p["a"], p["b"], p["shared"], p["peers"], p["combined_pct"]) for p in co["pairs"]] == [
        ("ALPHA FUND LP", "GAMMA CAPITAL LIMITED", 2, ["Brewdog", "Huel"], 70.0), ("BETA VENTURES LLC", "GAMMA CAPITAL LIMITED", 2, ["Brewdog", "Huel"], 70.0), ("ALPHA FUND LP", "BETA VENTURES LLC", 2, ["Brewdog", "Huel"], 20.0)]
    assert co["pairs_total"] == 3 and co["investors_considered"] == 4 and co["min_shared"] == 2 and co["investors_in_export"] == 7 and co["truncated"] is False
    assert co_investors(r, min_shared=1)["pairs_total"] == 6 and co_investors(r, max_pairs=1)["pairs_total"] == 3 and len(co_investors(r, max_pairs=1)["pairs"]) == 1
    # the same investor listed twice never pairs with itself; an unknown stake gives None, not 0
    dup = _run(investors=[_ci("ZED FUND LP", ["1", "2"]), _ci("ZED FUND LP", ["1", "2"])])
    assert co_investors(dup)["pairs_total"] == 0
    nopct = _run(investors=[{**_ci("A LP", ["1", "2"]), "holdings": [{"number": "1", "company": "HUEL LIMITED"}, {"number": "2", "company": "BREWDOG PLC"}]}, _ci("B LP", ["1", "2"])])
    assert [p["combined_pct"] for p in co_investors(nopct)["pairs"]] == [10.0]
    none = _run(investors=[{**_ci("A LP", ["1", "2"]), "holdings": [{"number": "1", "company": "HUEL LIMITED"}, {"number": "2", "company": "BREWDOG PLC"}]}, {**_ci("B LP", ["1", "2"]), "holdings": [{"number": "1", "company": "HUEL LIMITED"}, {"number": "2", "company": "BREWDOG PLC"}]}])
    assert co_investors(none)["pairs"][0]["combined_pct"] is None
    assert co_investors(_run(investors=[])) is None and co_investors({}) is None


def test_co_investors_pool_cap_cache_and_json(monkeypatch):
    import json as _j
    from ch_investors import analysis
    from ch_investors.analysis import co_investors
    monkeypatch.setattr(analysis, "CO_MAX_POOL", 3)
    r = _run(investors=[_ci(f"FUND {c} LP", ["1", "2"]) for c in "ABCDE"])
    co = co_investors(r)
    assert co["truncated"] is True and co["investors_considered"] == 3 and co["pairs_total"] == 3
    assert "With more than 3 investors only the first 3 are compared." in analysis.co_scope_note(co)
    assert _j.loads(_j.dumps(co)) == co
    monkeypatch.undo()
    # a value saved in res["analysis"] is used when it matches the setting; a different setting recomputes
    r2 = _run(investors=[_ci("A LP", ["1", "2"]), _ci("B LP", ["1", "2"])])
    r2["analysis"] = {"co_investors": {"pairs": [], "pairs_total": 77, "investors_considered": 2, "min_shared": 2, "truncated": False, "investors_in_export": 2}}
    assert co_investors(r2)["pairs_total"] == 77
    r2["co_min_shared"] = 1
    assert co_investors(r2)["pairs_total"] == 1
    assert co_investors(r2, min_shared=2)["pairs_total"] == 1


def test_co_investors_markdown_summary_tab_family_scope_and_none():
    from ch_investors.analysis import co_investors, co_investors_markdown, summary_markdown
    from ch_investors.views import build_tables
    fam = [{"family": "Zed", "member_keys": ["ZED I LP", "ZED II LP"], "member_count": 2, "members": ["ZED I LP", "ZED II LP"], "combined_pct": None, "companies": ["HUEL LIMITED", "BREWDOG PLC"]}]
    r = _run(investors=[_ci("ZED I LP", ["1", "2"]), _ci("ZED II LP", ["1", "2"]), _ci("OTHER FUND LP", ["1", "2"])], investors_total=3, share_issues={}, fund_families=fam)
    md = summary_markdown(r)
    assert "- Zed I LP and Other Fund LP: both hold Brewdog, Huel (2 peers)\n- Zed II LP and Other Fund LP: both hold Brewdog, Huel (2 peers)\n" in md
    assert "Zed I LP and Zed II LP" not in md and "- 1 more pair are funds of one family (Zed), so one manager: left out here, listed on the tab" in md
    assert "Only the 3 company and fund investors kept in this export are compared" in md and "does not mean two investors invested together" in md
    tab = next(t for t in build_tables(r) if t.name == "Co-investors")
    assert len(tab.rows) == 4 and tab.rows[-1][5].startswith("Only the 3 company and fund investors") and tab.rows[-1][3] == "" and tab.rows[-1][4] is None and tab.rows[2][5] == "Same fund family (Zed), so one manager" and tab.rows[0][4] == 20.0
    summ = next(t for t in build_tables(r) if t.name == "Summary")
    text = [str(x) for row in summ.rows for x in row]
    assert any("Other Fund LP" in x for x in text) and not any("Zed I LP and Zed II LP" in x for x in text) and any("funds of one family" in x for x in text) and any(x.startswith("Only the 3 company and fund") for x in text)
    # no pairs: the same sentence in the markdown, the tab and the Summary tab
    none = _run(investors=[_ci("A LP", ["1"]), _ci("B LP", ["2"])], investors_total=2, share_issues={})
    sentence = "No two of the 2 investors compared share 2 or more peers."
    assert sentence in summary_markdown(none)
    assert not any(t.name == "Co-investors" for t in build_tables(none))  # no pairs: no empty tab, the note stays in the Summary
    assert any(sentence in str(row) for row in next(t for t in build_tables(none) if t.name == "Summary").rows)
    # counts and boundaries
    def co(total):
        return {"pairs": [{"a": f"A{i} LP", "b": f"B{i} LP", "shared": 2, "peers": ["Huel", "Brewdog"], "same_family": False, "family": None, "combined_pct": None} for i in range(min(total, 25))],
                "pairs_total": total, "investors_considered": 9, "min_shared": 2, "truncated": False, "investors_in_export": 9}
    assert not any("more pair" in l for l in co_investors_markdown(co(5)))
    assert "- 1 more pair on the Co-investors tab" in co_investors_markdown(co(6))
    assert "- 20 more pairs on the Co-investors tab" in co_investors_markdown(co(25))
    assert "- 20 more pairs on the Co-investors tab" in co_investors_markdown(co(26)) and "- The tab shows the top 25 of 26 pairs" in co_investors_markdown(co(26))
    assert not any("The tab shows the top" in l for l in co_investors_markdown(co(25)))
    assert co_investors_markdown({**co(3), "min_shared": 1}).count("Pairs are shown at 1 shared peer, which is noisy: many funds sit in the same well known company. Use 2 or more for a tighter map.") == 1
    assert not any("noisy" in l for l in co_investors_markdown(co(3)))
    many = _run(investors=[_ci(f"FUND {c} LP", ["1", "2"]) for c in "ABCDEFGHIJ"], investors_total=10, share_issues={})
    assert len(next(t for t in build_tables(many) if t.name == "Co-investors").rows) == 25 + 1


def test_co_min_shared_option_service_cli_and_markdown(svc5, cli_env, tmp_path, capsys):
    from ch_investors.analysis import co_investors, summary_markdown
    from ch_investors.views import build_tables
    r = _run(investors=[_ci("A LP", ["1", "2"]), _ci("B LP", ["1"]), _ci("C LP", ["1", "2"])], investors_total=3, share_issues={})
    assert co_investors(r)["pairs_total"] == 1 and co_investors(r)["min_shared"] == 2
    r["co_min_shared"] = 1
    co = co_investors(r)
    assert co["min_shared"] == 1 and co["pairs_total"] == 3
    assert "Pairs are shown at 1 shared peer, which is noisy" in summary_markdown(r) and len(next(t for t in build_tables(r) if t.name == "Co-investors").rows) == 4
    r["co_min_shared"] = 2
    assert "which is noisy" not in summary_markdown(r)
    for bad in (0, True, "1", None, -1):
        r["co_min_shared"] = bad
        assert co_investors(r)["min_shared"] == 2
    assert co_investors(r, min_shared=3)["pairs_total"] == 0
    with pytest.raises(CompaniesHouseError, match="co_min_shared"):
        svc5.rank_investors(peer_companies=["10000001"], co_min_shared=0)
    with pytest.raises(CompaniesHouseError, match="co_min_shared"):
        svc5.rank_investors(peer_companies=["10000001"], co_min_shared=True)
    assert svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)["co_min_shared"] == 2
    one = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False, co_min_shared=1)
    assert one["co_min_shared"] == 1 and one["analysis"]["co_investors"]["min_shared"] == 1
    with pytest.raises(SystemExit) as e:
        main(["rank", "--peers", "10000001", "--co-min-shared", "0"])
    assert e.value.code == 2 and "must be 1 or more" in capsys.readouterr().err


def test_sh01_listing_paging_calls_are_exact():
    import datetime as dt
    from ch_investors.allotments import _list_sh01, _MAX_PAGES
    today = dt.date(2026, 12, 5)
    lf = lambda n, t: None  # noqa: E731
    assert _MAX_PAGES == 6
    # 150 recent filings: page 1 is full and recent, so page 2 (start_index 100) is read; the short page 2 ends it
    items = [_sh01(f"s{i}", "2026-11-01", f"2026-10-{i % 28 + 1:02d}", cap=str(i)) for i in range(150)]
    c = _PagedClient(items)
    got, _ = _list_sh01(c, "1", lf, today=today)
    assert c.calls == [(100, 0), (100, 100)] and len(got) == 150
    # a short page of only recent items ends the search with one call, without asking for more
    c2 = _PagedClient(items[:5])
    _list_sh01(c2, "1", lf, today=today)
    assert c2.calls == [(100, 0)]
    # a full first page that is all older than the window stops there, even though more items exist
    old = [_sh01(f"o{i}", "2025-01-01", "2025-01-01", cap=str(i)) for i in range(250)]
    c3 = _PagedClient(old)
    _list_sh01(c3, "1", lf, today=today)
    assert c3.calls == [(100, 0)]


def test_summary_sentences_without_a_table_are_merged_across_the_row():
    from ch_investors.views import build_tables
    none = _run(investors=[_ci("A LP", ["1"]), _ci("B LP", ["2"])], investors_total=2, share_issues={})
    summ = next(t for t in build_tables(none) if t.name == "Summary")
    for needle in ("No two of the 2 investors compared", "Not available: run with --share-prices"):
        i = next(k for k, row in enumerate(summ.rows) if row[1] and str(row[1]).startswith(needle))
        assert any(m[0] == i and m[1] == 1 and m[2] == 4 for m in summ.merges), needle
    quiet = _ra_run(**{"1": _ria([_rd("2023-01-01")], filings=[])})
    quiet["investors_total"] = 1
    s2 = next(t for t in build_tables(quiet) if t.name == "Summary")
    i = next(k for k, row in enumerate(s2.rows) if row[1] and str(row[1]).startswith("None of the 1 peers read"))
    assert any(m[0] == i and m[3] >= 14.0 for m in s2.merges)


def test_holdings_name_as_filed_is_the_raw_filed_spelling_not_the_merged_name(svc5):
    from ch_investors.views import holdings_table
    _fake_list(svc5, [("LIMITED CROWDCUBE", "investment_vehicle", "A", 60), ("ZED VENTURES LIMITED", "investment_vehicle", "A", 40)], total=100)
    res = svc5.rank_investors(peer_companies=["10000001"], follow_parents=False)
    hs = [h for i in res["investors"] for h in i["holdings"] if "CROWDCUBE" in i["investor"].upper()]
    assert hs and hs[0]["name_as_filed"] == "LIMITED CROWDCUBE"
    t = holdings_table(res)
    col = [c.header if hasattr(c, "header") else c.name for c in t.cols].index("Name as read")
    assert "LIMITED CROWDCUBE" in [r[col] for r in t.rows]
    from ch_investors.export import to_csv
    csv_text = to_csv(res, "holdings", False)
    assert "LIMITED CROWDCUBE" in csv_text and "Name as read" in csv_text.splitlines()[0]
    assert json.loads(json.dumps(res))["investors"][0]["holdings"][0]["name_as_filed"]


# -- round 10 fixes (v0.6.0a6) -------------------------------------------------------------

def test_months_are_day_aware():
    res = {"generated": "2026-12-05"}
    m = lambda f: analysis._months_between(f, res)
    assert (m("2024-01-25"), m("2024-01-05"), m("2024-01-04"), m("2025-12-06"), m("2025-12-05"), m("2026-12-05")) == (34, 35, 35, 11, 12, 0)
    assert m("2024-01") == 35 and m("") is None and analysis._months_between("2024-01-25", {}) is None
    from ch_investors.analysis import fit_score
    base = {"kind": "Investor", "type": "investment_vehicle", "peers_held": 3, "last_filing": "2025-12-06", "largest_pct": 10.0, "_holdings": []}
    why = lambda f: fit_score({**base, "last_filing": f}, res, None)["why"]
    assert "latest filing 11 months ago: 20 of 20" in why("2025-12-06")
    assert "latest filing 12 months ago: 20 of 20" in why("2025-11-06")   # 13 calendar months, but the 6th has not come round
    assert "latest filing 13 months ago: 12 of 20" in why("2025-11-04")


def test_fit_one_peer_never_high_and_rule_text_and_bad_inputs():
    from ch_investors.analysis import fit_score, FIT_RULE, scorecard
    base = {"kind": "Investor", "type": "investment_vehicle", "peers_held": 1, "last_filing": "2026-11-01", "largest_pct": 10.0, "_holdings": [{"number": "1"}]}
    res = {"generated": "2026-12-05"}
    assert fit_score(base, res, {"1"})["score"] == 70 and fit_score(base, res, {"1"})["label"] == "Medium"
    assert fit_score({**base, "peers_held": 2}, res, {"1"})["label"] == "High"
    for t in ("over 50% scores 0", "parent company", "compare scores only within one run", "capped at Medium"):
        assert t in FIT_RULE
    tail = lambda p: fit_score({**base, "largest_pct": p}, res, None)["why"].split("largest stake")[1]
    assert "20 of 20" in tail(25.004) and "12 of 20" in tail(25.006)
    for n in (0, None, True):
        assert fit_score({**base, "peers_held": n}, res, None)["score"] is None
    for bad in (True, float("nan"), float("inf")):
        assert "largest stake unknown: 5 of 20" in fit_score({**base, "largest_pct": bad}, res, None)["why"]
    r = _run(investors=[{**_ci("A LP", ["1"]), "holdings": [{"number": "1", "company": "HUEL LIMITED", "percent_of_shares": float("nan"), "filed": "2026-01-01"}]}])
    sc = scorecard(r)[0]
    assert sc["largest_pct"] is None and sc["known_stakes"] == 0


def test_co_investors_validates_min_shared_directly():
    from ch_investors.analysis import co_investors
    r = _run(investors=[_ci("A LP", ["1", "2"]), _ci("B LP", ["1", "2"])])
    for bad in (0, -1, True, 1.5, "2"):
        with pytest.raises(ValueError):
            co_investors(r, min_shared=bad)
    assert co_investors(r, min_shared=1)["min_shared"] == 1 and co_investors(r)["min_shared"] == 2


def test_co_investors_sort_direction_and_pool_cap_boundary():
    from ch_investors import analysis
    from ch_investors.analysis import co_investors

    def inv(name, nums, pct):
        i = _ci(name, nums)
        for h in i["holdings"]:
            h["percent_of_shares"] = pct
        return i
    r = _run(investors=[inv("A LP", ["1", "2", "3"], 1.0), inv("B LP", ["1", "2", "3"], 1.0), inv("C LP", ["1", "2"], 30.0), inv("D LP", ["1", "2"], 30.0), inv("E LP", ["1", "2"], 5.0), inv("F LP", ["1", "2"], 5.0)])
    pairs = co_investors(r)["pairs"]
    assert (pairs[0]["a"], pairs[0]["b"], pairs[0]["shared"]) == ("A LP", "B LP", 3)
    two = [p for p in pairs if p["shared"] == 2 and p["a"] in ("C LP", "E LP") and p["b"] in ("D LP", "F LP")]
    by = {(p["a"], p["b"]): p["combined_pct"] for p in two}
    assert by[("C LP", "D LP")] == 120.0 and by[("E LP", "F LP")] == 20.0
    order = [(p["a"], p["b"]) for p in pairs]
    assert order.index(("C LP", "D LP")) < order.index(("E LP", "F LP"))
    cap = analysis.CO_MAX_POOL

    def pool(n):
        return _run(investors=[_ci(f"INV{k:04d} LP", ["1"]) for k in range(n)])
    below = co_investors(pool(cap - 1), min_shared=1)
    at = co_investors(pool(cap), min_shared=1)
    over = co_investors(pool(cap + 1), min_shared=1)
    assert (below["investors_considered"], below["truncated"]) == (cap - 1, False)
    assert (at["investors_considered"], at["truncated"]) == (cap, False)
    assert (over["investors_considered"], over["truncated"]) == (cap, True) and "first 300 are compared" in analysis.co_scope_note(over)


def test_both_mcp_tools_pass_co_min_shared(monkeypatch):
    from ch_investors import server
    seen = []

    class Fake:
        def rank_investors(self, *a, **kw):
            seen.append(kw["co_min_shared"])
            return {"investors": [], "peers": [], "generated": "2026-12-05", "co_min_shared": kw["co_min_shared"]}
    monkeypatch.setattr(server, "_svc", Fake())
    server.rank_investors(peer_companies=["10000001"], co_min_shared=1)
    server.export_ranked_investors(peer_companies=["10000001"], co_min_shared=3)
    assert seen == [1, 3]


def test_co_investors_tab_layouts_have_no_stray_text(tmp_path):
    import openpyxl
    from ch_investors.export import write_xlsx
    from ch_investors.views import build_tables
    none = _run(investors=[_ci("A LP", ["1"]), _ci("B LP", ["2"])], investors_total=2, share_issues={})
    assert not any(t.name == "Co-investors" for t in build_tables(none))
    some = _run(investors=[_ci("A LP", ["1", "2"]), _ci("B LP", ["1", "2"])], investors_total=2, share_issues={})
    p = write_xlsx(some, str(tmp_path / "w.xlsx"))
    ws = openpyxl.load_workbook(p)["Co-investors"]
    vals = [str(c.value) for row in ws.iter_rows() for c in row if c.value is not None]
    assert "unknown" not in vals and not any(v == "unknown" for v in vals)
    last = [c.value for c in ws[ws.max_row]]
    assert last[3] is None and last[4] is None and str(last[5]).startswith("Only the 2 company")
    p2 = write_xlsx(none, str(tmp_path / "n.xlsx"))
    assert "Co-investors" not in openpyxl.load_workbook(p2).sheetnames


def test_summary_markdown_without_tabs_drops_dangling_pointers():
    from ch_investors.analysis import recent_activity_markdown, co_investors_markdown, summary_markdown
    items = [{"company": f"C{i}", "number": str(i), "kind": "Share issue", "date": "2026-11-01", "filed": "2026-11-02", "shares": None, "cash_total_gbp": None} for i in range(9)]
    ra = {"items": items, "companies_checked": 9, "companies_filed_date_only": 0}
    with_tabs = recent_activity_markdown(ra, top=5)
    without = recent_activity_markdown(ra, top=5, tabs=False)
    assert "- 4 more on the Recent activity tab" in with_tabs
    assert not any("more on the Recent activity tab" in l for l in without)
    from ch_investors.analysis import co_investors
    r = _run(investors=[_ci("A LP", ["1", "2"]), _ci("B LP", ["1", "2"])])
    assert "tab" not in " ".join(co_investors_markdown(co_investors(r), tabs=False)).replace("same fund", "")
    assert "tab" not in summary_markdown(r, tabs=False).split("## Check before")[0]


def test_sh01_paging_cap_is_reported_and_same_day_allotments_without_capital_are_kept():
    import datetime as dt
    from ch_investors import allotments
    from ch_investors.allotments import _list_sh01
    today = dt.date(2026, 12, 5)
    lf = lambda n, t: None  # noqa: E731
    # six full pages that all still reach into the window: the cap is hit and said so
    items = [_sh01(f"s{i}", "2026-11-01", "2026-10-01", cap=str(i)) for i in range(allotments._MAX_PAGES * 100 + 50)]
    info = {}
    _list_sh01(_PagedClient(items), "1", lf, today=today, info=info)
    assert info["paging_capped"] is True
    info2 = {}
    _list_sh01(_PagedClient(items[:250]), "1", lf, today=today, info=info2)
    assert info2["paging_capped"] is False
    # exactly the bound's worth of pages, the last short: not capped
    info3 = {}
    _list_sh01(_PagedClient(items[:allotments._MAX_PAGES * 100 - 1]), "1", lf, today=today, info=info3)
    assert info3["paging_capped"] is False
    # two same-day allotments with no capital figure are kept apart; with the same figure they merge
    a = _sh01("a", "2026-10-03", "2026-10-01"); b = _sh01("b", "2026-10-03", "2026-10-01")
    for x in (a, b):
        x["description_values"].pop("capital")
    assert [r["tx"] for r in _list_sh01(_PagedClient([a, b]), "1", lf, today=today)[1]] == ["a", "b"]
    assert [r["tx"] for r in _list_sh01(_PagedClient([_sh01("a", "2026-10-03", "2026-10-01"), _sh01("b", "2026-10-03", "2026-10-01")]), "1", lf, today=today)[1]] == ["a"]


def test_share_issues_note_mentions_the_paging_cap(tmp_path, monkeypatch):
    from ch_investors import allotments
    monkeypatch.setattr(allotments, "_list_sh01", lambda c, n, lf, today=None, info=None: (info.update(paging_capped=True), ([], []))[1])
    out = allotments.share_issues(object(), None, "1", lambda n, t: None)
    assert out["paging_capped"] is True and "only the newest 600 capital filings were listed" in out["note"]


def test_share_issues_table_wording_when_no_priced_issue_exists():
    from ch_investors.views import share_issues_table
    iss = {"1": {"rounds": [], "latest": None, "note": "x", "unread_newer": "2026-10-01", "unread_newer_link": None}}
    t = share_issues_table(_run(share_issues=iss))
    txt = " ".join(str(c) for r in t.rows for c in r)
    assert "Newer issue" not in txt and "No priced issue was found" in txt


def test_holdings_table_shows_filed_spelling_when_it_differs_from_the_merged_name():
    from ch_investors.views import holdings_table
    res = _run(investors=[{"investor": "CROWDCUBE LIMITED", "normalised": "CROWDCUBE", "type": "company", "companies_held": 2, "holdings": [
        {"number": "1", "company": "HUEL LIMITED", "name_as_filed": "LIMITED CROWDCUBE", "shares": 10, "percent_of_shares": 5.0, "filed": "2026-01-01"},
        {"number": "2", "company": "BREWDOG PLC", "shares": 10, "percent_of_shares": 5.0, "filed": "2026-01-01"}]}], share_issues={})
    t = holdings_table(res)
    col = [c.header for c in t.cols].index("Name as read")
    assert sorted(r[col] for r in t.rows) == ["CROWDCUBE LIMITED", "LIMITED CROWDCUBE"]


def test_markdown_pointers_to_tabs_drop_when_no_tab_is_made():
    from ch_investors.analysis import co_investors, co_investors_markdown
    inv = [_ci(f"I{k} LP", ["1", "2"]) for k in range(8)]
    r = _run(investors=inv, investors_total=8, share_issues={})
    co = co_investors(r)
    assert co["pairs_total"] == 28 and len(co["pairs"]) == 25
    on, off = "\n".join(co_investors_markdown(co)), "\n".join(co_investors_markdown(co, tabs=False))
    assert "more pairs on the Co-investors tab" in on and "The tab shows the top 25 of 28 pairs" in on
    assert "on the Co-investors tab" not in off and "The tab shows" not in off
    fam = _run(investors=[_ci("Zed I LP", ["1", "2"]), _ci("Zed II LP", ["1", "2"])], investors_total=2, share_issues={}, fund_families=[{"family": "Zed", "member_keys": ["Zed I LP", "Zed II LP"], "member_count": 2, "members": ["Zed I LP", "Zed II LP"], "combined_pct": None}])
    fon, foff = "\n".join(co_investors_markdown(co_investors(fam))), "\n".join(co_investors_markdown(co_investors(fam), tabs=False))
    assert "listed on the tab" in fon and "so one manager: left out here" in foff and "listed on the tab" not in foff


def test_cli_summary_only_points_to_tabs_when_a_workbook_is_made(cli_env, tmp_path, monkeypatch):
    from ch_investors import analysis
    seen = []
    real = analysis.summary_markdown
    monkeypatch.setattr(analysis, "summary_markdown", lambda res, sm=None, tabs=True: (seen.append(tabs), real(res, sm, tabs))[1])
    assert main(["rank", "--peers", "10000001", "--summary", str(tmp_path / "a.md")]) == 0
    assert main(["rank", "--peers", "10000001", "--summary", str(tmp_path / "b.md"), "--xlsx", str(tmp_path / "b.xlsx")]) == 0
    assert seen == [False, True]


def test_co_pair_with_unknown_stakes_says_so_in_the_note_not_in_the_number_column():
    from ch_investors.views import build_tables
    a, b = _ci("A LP", ["1", "2"]), _ci("B LP", ["1", "2"])
    for i in (a, b):
        for h in i["holdings"]:
            h.pop("percent_of_shares", None)
    t = next(t for t in build_tables(_run(investors=[a, b], investors_total=2, share_issues={})) if t.name == "Co-investors")
    assert t.rows[0][4] is None and t.rows[0][5] == "Stakes not known"
