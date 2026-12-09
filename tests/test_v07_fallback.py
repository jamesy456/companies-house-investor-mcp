"""Stage 3: PSC register fallback when no complete shareholder list is found."""
import re

import httpx
import pytest

from conftest import make_cs01, DOC
from v07_realfake import DOC_HOST
from ch_investors.client import CompaniesHouseClient, RateLimiter

CORP = "corporate-entity-person-with-significant-control"
IND = "individual-person-with-significant-control"


def corp_psc(name="ACME HOLDINGS LIMITED", reg="01234567", band="75-to-100", ceased_on=None, kind=CORP):
    it = {"kind": kind, "name": name, "natures_of_control": [f"ownership-of-shares-{band}-percent"],
          "notified_on": "2020-01-01", "ceased": bool(ceased_on),
          "identification": {"legal_form": "Limited Company", "legal_authority": "Companies Act 2006",
                             "place_registered": "England and Wales", "country_registered": "England",
                             "registration_number": reg}}
    if ceased_on:
        it["ceased_on"] = ceased_on
    return it


def ind_psc(name="Jane Doe", band="75-to-100", ceased_on=None):
    it = {"kind": IND, "name": name, "natures_of_control": [f"ownership-of-shares-{band}-percent"],
          "notified_on": "2018-01-01", "ceased": bool(ceased_on)}
    if ceased_on:
        it["ceased_on"] = ceased_on
    return it


class Synth:
    """Fake CH. companies: number -> dict(name, type, psc (list|None for 404), statements, exemptions, holders)."""

    def __init__(self, companies):
        self.c = companies
        self.pdfs = {}
        self.filings = {}
        for n, d in companies.items():
            if d.get("holders"):
                tx = "TX" + n
                self.pdfs[tx] = make_cs01(d["name"], n, d["holders"], totals=sum(h[1] for h in d["holders"]))
                self.filings[n] = [{"transaction_id": tx, "type": "CS01", "category": "confirmation-statement",
                                    "date": "2026-07-01", "description": "confirmation-statement-with-updates",
                                    "links": {"document_metadata": DOC + tx}}]
            else:
                self.filings[n] = d.get("filings", [])

    def handler(self, req):
        p, q = req.url.path, dict(req.url.params)
        if req.url.host == DOC_HOST:
            tx = p.split("/")[2]
            return httpx.Response(200, content=self.pdfs[tx], headers={"content-type": "application/pdf"})
        if p == "/search/companies":
            hits = [{"company_number": n, "title": d["name"], "company_status": "active"}
                    for n, d in self.c.items() if q["q"].upper() in d["name"].upper()]
            return httpx.Response(200, json={"items": hits})
        m = re.fullmatch(r"/company/([^/]+)(?:/([a-z-]+))?", p)
        if not m or m.group(1) not in self.c:
            return httpx.Response(404)
        n, sub = m.group(1), m.group(2)
        d = self.c[n]
        if sub is None:
            return httpx.Response(200, json={"company_number": n, "company_name": d["name"], "type": d.get("type", "ltd"),
                                             "company_status": "active", "sic_codes": ["11070"]})
        if sub == "filing-history":
            its = [i for i in self.filings[n] if not q.get("category") or i["category"] == q["category"]]
            return httpx.Response(200, json={"items": its, "total_count": len(its)})
        if sub == "persons-with-significant-control":
            if d.get("psc") is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"items": d["psc"], "total_results": len(d["psc"])})
        if sub == "persons-with-significant-control-statements":
            if d.get("statements") is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"items": d["statements"]})
        if sub == "exemptions":
            if d.get("exemptions") is None:
                return httpx.Response(404)
            return httpx.Response(200, json={"exemptions": d["exemptions"]})
        return httpx.Response(404)


def make_svc(companies):
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService
    fake = Synth(companies)
    cl = CompaniesHouseClient("k", transport=httpx.MockTransport(fake.handler), limiter=RateLimiter(10_000), sleep=lambda s: None)
    return InvestorService(cl, Cache(":memory:")), fake


@pytest.fixture(autouse=True)
def _noocr(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")


NUM = "12345678"


def nolist(psc, **kw):
    return {NUM: {"name": "WIDGETS LIMITED", "psc": psc, **kw}}


def test_fallback_returns_corporate_owner_labelled_psc():
    svc, _ = make_svc(nolist([corp_psc()]))
    res = svc.shareholders(NUM)
    assert res["holdings"] == []
    assert "psc_owners" not in res
    assert len(res["psc_control"]) == 1
    o = res["psc_control"][0]
    assert o["evidence"] == "psc_control" and o["kind"] == "corporate"
    assert o["source"] == "psc_register"
    assert o["name"] == "ACME HOLDINGS LIMITED"
    assert o["share_band"] == "75-to-100" and o["basis"] == "shares"
    assert o["registration_number"] == "01234567"
    assert "voting_band" in o and "natures_of_control" in o and o["notified_on"] == "2020-01-01"
    from ch_investors.control import PSC_NOTE
    assert res["psc_note"] == PSC_NOTE
    assert "25%" in res["psc_note"] and "not a shareholder list" in res["psc_note"]
    assert res["individual_psc_count"] == 0


def test_fallback_not_presented_as_shareholdings():
    svc, _ = make_svc(nolist([corp_psc()]))
    res = svc.shareholders(NUM)
    assert res["holdings"] == []
    assert res["source_form"] is None and res["source_type"] is None
    assert not res.get("total_shares")
    assert "psc_register" not in str(res["holdings"])


def test_ceased_psc_excluded():
    svc, _ = make_svc(nolist([corp_psc(name="OLD OWNER LIMITED", reg="00000001", ceased_on="2022-01-01"),
                              corp_psc(name="NEW OWNER LIMITED", reg="00000002", band="50-to-75")]))
    res = svc.shareholders(NUM)
    assert [o["name"] for o in res["psc_control"]] == ["NEW OWNER LIMITED"]


def test_all_ceased_gives_no_owners():
    svc, _ = make_svc(nolist([corp_psc(ceased_on="2022-01-01")]))
    res = svc.shareholders(NUM)
    assert res["holdings"] == []
    assert not res.get("psc_control")


def test_individuals_counted_not_named():
    svc, _ = make_svc(nolist([ind_psc("Jane Doe", "25-to-50"), ind_psc("John Roe", "25-to-50"),
                              ind_psc("Gone Person", ceased_on="2020-01-01"), corp_psc(band="25-to-50")]))
    res = svc.shareholders(NUM)
    assert res["individual_psc_count"] == 2
    # individuals appear as band-only control evidence, unnamed by default
    ind = [o for o in res["psc_control"] if o["kind"] == "individual"]
    assert len(ind) == 2 and all(o["name"] is None and o["share_band"] == "25-to-50" for o in ind)
    assert [o["name"] for o in res["psc_control"] if o["kind"] != "individual"] == ["ACME HOLDINGS LIMITED"]
    assert "Jane Doe" not in str(res) and "John Roe" not in str(res) and "Gone Person" not in str(res)


def test_below_25_percent_corporate_without_band_excluded():
    nobands = corp_psc(name="INFLUENCER LIMITED", reg="00000009")
    nobands["natures_of_control"] = ["significant-influence-or-control"]
    svc, _ = make_svc(nolist([nobands]))
    assert not svc.shareholders(NUM).get("psc_control")


def test_fallback_keeps_walk_info_and_budget_note():
    svc, _ = make_svc(nolist([corp_psc()]))
    res = svc.shareholders(NUM)
    for k in ("documents_read", "ocr_pages_read", "filings_skipped_no_updates", "filings_skipped_bulk_or_partial", "budget_note"):
        assert k in res
    assert "no confirmation statement to check" in res["note"] or "no shareholder list" in res["note"]


def test_walk_candidates_unread_kept_with_fallback(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_MAX_DOCS", "1")
    items = [{"transaction_id": f"T{i}", "type": "CS01", "category": "confirmation-statement", "date": f"2026-0{i}-01",
              "description": "confirmation-statement-with-updates",
              "links": {"document_metadata": DOC + f"T{i}"}} for i in range(1, 5)]
    svc, fake = make_svc(nolist([corp_psc()], filings=items))
    for it in items:
        fake.pdfs[it["transaction_id"]] = make_cs01("W", NUM, [], with_list=False)
    res = svc.shareholders(NUM)
    assert res["holdings"] == [] and res["psc_control"]
    assert res["budget_note"]
    assert res["documents_read"] == 1


def test_list_found_adds_no_fallback():
    svc, _ = make_svc({NUM: {"name": "WIDGETS LIMITED", "psc": [corp_psc()],
                             "holders": [("BRIGHTSEED CAPITAL LIMITED", 60, "ORDINARY"), ("ADA OKAFOR", 40, "ORDINARY")]}})
    res = svc.shareholders(NUM)
    assert len(res["holdings"]) == 2
    assert "psc_control" not in res and "psc_owners" not in res and "psc_note" not in res and "individual_psc_count" not in res


def test_psc_404_gives_note_and_no_crash():
    svc, _ = make_svc(nolist(None))
    res = svc.shareholders(NUM)
    assert res["holdings"] == []
    assert res["psc_note"]
    assert not res.get("psc_control")
    assert "individual_psc_count" not in res


def test_old_fakech_404_psc(svc):
    res = svc.shareholders("10000016")  # conftest FakeCH has no PSC endpoint
    assert res["holdings"] == [] and res["psc_note"]
    assert "4 newest confirmation statements checked" in res["note"]


def test_profile_kwarg_accepted():
    svc, fake = make_svc(nolist([corp_psc()], type="plc"))
    res = svc.shareholders(NUM, profile={"type": "ltd"})
    assert res["situation"]["code"] != "plc" and "profile.type=plc" not in res["situation"]["evidence"]


def _rank(companies, peers):
    svc, _ = make_svc(companies)
    return svc.rank_investors(peer_companies=peers, follow_parents=False)


def _mixed():
    return {
        "20000001": {"name": "ALPHA LIMITED", "psc": [], "holders": [("BRIGHTSEED CAPITAL LIMITED", 60, "ORDINARY"), ("ADA OKAFOR", 40, "ORDINARY")]},
        "20000002": {"name": "BETA LIMITED", "psc": [corp_psc("BRIGHTSEED CAPITAL LTD", "07654321", "25-to-50")]},
        "20000003": {"name": "GAMMA LIMITED", "psc": [corp_psc("PSC ONLY HOLDINGS LIMITED", "01111111")]},
    }


def test_rank_keeps_psc_control_separate():
    out = _rank(_mixed(), ["20000001", "20000002", "20000003"])
    names = {i["investor"] for i in out["investors"]}
    assert not any("PSC ONLY" in n for n in names)
    for i in out["investors"]:
        assert i["companies_held"] == 1  # BETA's PSC entry never adds to the count
    assert "psc_owners" not in out
    assert all("investor" not in e and e["evidence"] == "psc_control" for e in out["psc_control"])
    po = {e["name"]: e for e in out["psc_control"]}
    assert all(e["source"] == "psc_register" for e in out["psc_control"])
    assert "PSC ONLY HOLDINGS LIMITED" in po
    comp = po["PSC ONLY HOLDINGS LIMITED"]["companies"][0]
    assert comp["number"] == "20000003" and comp["share_band"] == "75-to-100" and comp["company"]
    assert comp["basis"] == "shares" and "voting_band" in comp
    assert "psc_control entries come from the PSC register (bands only) and are control evidence, not shareholdings or investors." in out["caveats"]


def test_rank_peers_without_list_carry_psc_control():
    out = _rank(_mixed(), ["20000001", "20000003"])
    entry = next(e for e in out["peers_without_list"] if e["company"] == "20000003")
    assert entry["psc_control"][0]["name"] == "PSC ONLY HOLDINGS LIMITED"
    assert entry["psc_control"][0]["source"] == "psc_register"


def test_rank_psc_aggregated_by_normalised_name():
    cs = {"20000002": {"name": "BETA LIMITED", "psc": [corp_psc("SHARED OWNER LIMITED", "07654321", "25-to-50")]},
          "20000003": {"name": "GAMMA LIMITED", "psc": [corp_psc("Shared Owner Ltd.", "07654321", "50-to-75")]}}
    out = _rank(cs, ["20000002", "20000003"])
    assert out["investors"] == []
    assert len(out["psc_control"]) == 1
    assert sorted(c["number"] for c in out["psc_control"][0]["companies"]) == ["20000002", "20000003"]


def test_rank_psc_not_in_scorecard_or_counts():
    out = _rank(_mixed(), ["20000001", "20000002", "20000003"])
    blob = str(out["analysis"]) + str(out.get("fund_families", "")) + str(out.get("investors_by_peer", ""))
    assert "PSC ONLY" not in blob


def test_rank_without_psc_control_has_empty_or_absent_key():
    cs = {"20000001": _mixed()["20000001"]}
    out = _rank(cs, ["20000001"])
    assert not out.get("psc_control")
