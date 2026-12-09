"""Round 2, Stage A: one or more failing tests per finding of REVIEW-1.md. See BUILD-SPEC-R2.md."""
import datetime
import json
import re

import httpx
import pytest

from conftest import make_cs01, blank_pdf
from test_v07_charges import charge
from test_v07_control import corp, indiv
from test_v07_fallback import make_svc, corp_psc, ind_psc, NUM as FNUM
from test_v07_history import make_service, item, install_extract, CS_UP, CS_NO, AR_FULL, DOCBASE, NUM
from v08_helpers import PdfServer, Renderer, client_for, pdf_pages, real_rp04

TODAY = datetime.date(2026, 12, 8)
PSC = "persons-with-significant-control"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from ch_investors import service
    monkeypatch.setattr(service, "_today", lambda: TODAY, raising=False)
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")


def control():
    from ch_investors import control as m
    return m


def charges_mod():
    from ch_investors import charges as m
    return m


def svc_run(server, **kw):
    return make_service(server.client()).shareholders(NUM, **kw)


# ============================================================ 1. corrections in `miscellaneous`
def test_f1_rp04cs01_in_miscellaneous_is_read_and_dated_by_corrected_statement(monkeypatch):
    rp = real_rp04("RPFIX")
    assert rp["category"] == "miscellaneous" and "dated 25/11/2019" in rp["description_values"]["description"]
    srv = PdfServer([rp, item("MISC", "MISC", "2020-08-01", "legacy", cat="miscellaneous")])
    install_extract(monkeypatch, {"RPFIX": [("CORRECTED LTD", 10)]})
    r = svc_run(srv)
    assert srv.doc_txs == ["RPFIX"]               # the correction is fetched; unrelated miscellaneous is not
    assert r["source_type"] == "RP04CS01" and r["transaction_id"] == "RPFIX"
    assert r["made_up_date"] == "2019-11-25" and r["filed"] == "2020-07-03"


def test_f1_correction_supersedes_the_statement_it_corrects(monkeypatch):
    srv = PdfServer([item("ORIG", "CS01", "2019-12-02", CS_UP, made_up="2019-11-25"), real_rp04("RPFIX")])
    install_extract(monkeypatch, {"ORIG": [("ERRONEOUS LTD", 99)], "RPFIX": [("CORRECTED LTD", 10)]})
    r = svc_run(srv)
    assert [h["raw_name"] for h in r["holdings"]] == ["CORRECTED LTD"]
    assert "ORIG" not in srv.doc_txs


# ============================================================ 2. partial lists
AR_HEAD = "Currency: GBP Total number of shares: 100\nFull details of Shareholders\n"
AR_80 = "Shareholding 1: 80 ORDINARY shares held as at the date of this return\nName: ALICE ONE\n"
AR_BAD = "Shareholding 2: twenty ORDINARY shares held as at the date of this return\nName: BOB TWO\nAuthorisation\n"


def test_f2_ar01_80_share_row_plus_unreadable_row_with_total_100_is_not_a_list():
    from ch_investors.extract import parse_ar01_text
    ex = parse_ar01_text(AR_HEAD + AR_80 + AR_BAD)
    assert ex.holdings == [] and "partial parse" in ex.note


def test_f2_one_missing_of_twelve_labelled_rows_is_not_accepted():
    from ch_investors.extract import parse_cs01_text
    rows = "".join(f"Shareholding {i}: 100 ORDINARY shares held as at the date of this confirmation statement\nName: HOLDER {i}\n"
                   for i in range(1, 12))
    rows += "Shareholding 12: many ORDINARY shares held as at the date of this confirmation statement\nName: HOLDER 12\n"
    ex = parse_cs01_text("Total number of shares: 1200\nFull details of Shareholders\n" + rows + "Authorisation\n")
    assert ex.holdings == []


def test_f2_rows_that_do_not_add_to_the_filed_total_are_not_a_full_list():
    from ch_investors.extract import parse_ar01_text
    text = (AR_HEAD + AR_80 + "Shareholding 2: 10 ORDINARY shares held as at the date of this return\nName: BOB TWO\nAuthorisation\n")
    ex = parse_ar01_text(text)                      # 90 of 100: ten shares unaccounted for
    assert len(ex.holdings) == 2 and "not the filed total" in ex.note   # kept, but flagged: the walk looks further


def test_f2_partial_newest_annual_return_does_not_stop_the_walk():
    partial = pdf_pages([["AR01"] + (AR_HEAD + AR_80 + AR_BAD).splitlines()])
    full = pdf_pages([["AR01"] + (AR_HEAD + AR_80 + "Shareholding 2: 20 ORDINARY shares held as at the date of this return\n"
                                  "Name: BOB TWO\nAuthorisation\n").splitlines()])
    srv = PdfServer([item("ARNEW", "AR01", "2016-05-01", AR_FULL), item("AROLD", "AR01", "2015-05-01", AR_FULL)],
                    {"ARNEW": partial, "AROLD": full})
    r = svc_run(srv)
    assert srv.doc_txs == ["ARNEW", "AROLD"]
    assert r["transaction_id"] == "AROLD" and sum(h["shares"] for h in r["holdings"]) == 100
    assert [n["transaction_id"] for n in r["newer_unreadable"]] == ["ARNEW"]


def test_f2_ocr_that_stops_early_without_a_total_is_not_accepted(monkeypatch):
    from ch_investors import extract
    text = ("Full details of Shareholders\nShareholding 1: 80 ORDINARY shares held as at the date of this return\nName: ALICE ONE\n"
            "Shareholding 2: 20 ORDINARY shares held as at the date of this return\nName: BOB TWO\n")
    monkeypatch.delenv("CH_INVESTORS_OCR", raising=False)
    monkeypatch.setattr(extract, "_ocr_available", lambda: True)
    monkeypatch.setattr(extract, "_ocr", lambda *a, **k: (text, True))   # budget ran out part way: cannot prove it is the whole list
    ex = extract.extract_from_pdf(blank_pdf(), form="AR01")
    assert ex.holdings == []


# ============================================================ 3. IN01 subscriber table
IN01_TABLE = ["Subscribers", "Name Class of shares Number of shares", "JANE ROE ORDINARY 60", "JOHN SMITH PREFERENCE 40",
              "Statement of Capital (Totals)", "Currency: GBP Total number of shares: 100"]


def test_f3_in01_subscriber_table_text_layer_each_subscriber_keeps_own_class():
    from ch_investors.extract import parse_in01_text
    ex = parse_in01_text("\n".join(IN01_TABLE))
    assert [(h.raw_name, h.shares, h.share_class) for h in ex.holdings] == [("JANE ROE", 60, "ORDINARY"), ("JOHN SMITH", 40, "PREFERENCE")]
    assert ex.total_shares == 100


def test_f3_in01_table_not_adding_to_total_is_rejected():
    from ch_investors.extract import parse_in01_text
    ex = parse_in01_text("\n".join(IN01_TABLE).replace("PREFERENCE 40", "PREFERENCE 30"))
    assert ex.holdings == []


def test_f3_in01_through_real_parser_and_history_walk():
    """Replaces the stubbed positive test: real PDF bytes, real extract_from_pdf, no monkeypatching."""
    pdf = pdf_pages([["Incorporation cover page"]] * 2 + [IN01_TABLE])
    srv = PdfServer([item("C1", "CS01", "2026-03-01", CS_NO), item("INC", "NEWINC", "2012-03-01", "incorporation-company")],
                    {"INC": pdf})
    r = svc_run(srv)
    assert r["source_form"] == "IN01" and r["transaction_id"] == "INC"
    assert sorted((h["raw_name"], h["shares"], h["share_class"]) for h in r["holdings"]) == [
        ("JANE ROE", 60, "ORDINARY"), ("JOHN SMITH", 40, "PREFERENCE")]


def test_f3_in01_total_on_text_page_and_table_on_scanned_page_17(monkeypatch):
    from ch_investors.extract import extract_from_pdf
    cover = ["Certificate of incorporation cover sheet. Statement of Capital (Totals)",
             "Currency: GBP Total number of shares: 100"]
    data = pdf_pages([cover] + [[] for _ in range(19)])
    rend = Renderer(page_text={17: IN01_TABLE[:4]}).install(monkeypatch)     # table only, no total on the scan
    ex = extract_from_pdf(data, form="IN01")
    assert [(h.raw_name, h.shares) for h in ex.holdings] == [("JANE ROE", 60), ("JOHN SMITH", 40)]
    assert ex.total_shares == 100 and len(rend.rendered) <= 12


def test_f2_rows_adding_to_more_than_the_filed_total_are_rejected():
    from ch_investors.extract import parse_ar01_text
    text = AR_HEAD + AR_80 + "Shareholding 2: 30 ORDINARY shares held as at the date of this return\nName: BOB TWO\nAuthorisation\n"
    ex = parse_ar01_text(text)
    assert ex.holdings == [] and "partial parse" in ex.note


def test_f10_influence_only_individual_psc_is_control_evidence():
    p = ind_psc()
    p["natures_of_control"] = ["significant-influence-or-control"]
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [p]}})
    res = svc.shareholders(FNUM)
    assert res["individual_psc_count"] == 1 and len(res["psc_control"]) == 1
    e = res["psc_control"][0]
    assert e["kind"] == "individual" and e["name"] is None and e["share_band"] is None and e["voting_band"] is None


def test_f3_in01_page_17_of_a_mixed_pdf_is_ocrd_within_the_budget(monkeypatch):
    from ch_investors.extract import extract_from_pdf
    cover = ["Certificate of incorporation cover sheet. Companies House paper form IN01 version 13, scanned copy follows."]
    assert len(cover[0]) > 50
    data = pdf_pages([cover] + [[] for _ in range(19)])        # page 1 has a text layer, pages 2-20 are image-only
    rend = Renderer(page_text={17: IN01_TABLE}).install(monkeypatch)
    ex = extract_from_pdf(data, form="IN01")
    assert 17 in rend.rendered and 17 in rend.ocr_started
    assert [(h.raw_name, h.shares, h.share_class) for h in ex.holdings] == [("JANE ROE", 60, "ORDINARY"), ("JOHN SMITH", 40, "PREFERENCE")]
    assert len(rend.ocr_started) <= 12 and len(rend.rendered) <= 12 and ex.ocr_pages <= 12


# ============================================================ 4. per-invocation request budget
def _psc_handler(counts, fail_first=4, parent_pages=None, parent_total=0):
    def h(req):
        p = req.url.path
        if p.endswith("/" + PSC) and parent_pages is not None and "/22222222/" in p:
            s = int(req.url.params.get("start_index", 0))
            n = int(req.url.params.get("items_per_page", 100))
            items = parent_pages[s:s + n]
            return httpx.Response(200, json={"items": items, "total_results": parent_total, "active_count": parent_total})
        key = p.rsplit("/", 1)[1]
        counts[key] = counts.get(key, 0) + 1
        if counts[key] <= fail_first:
            return httpx.Response(503)
        if key == PSC:
            return httpx.Response(200, json={"items": [], "total_results": 0})
        if key == "exemptions":
            return httpx.Response(200, json={"exemptions": {}})
        return httpx.Response(200, json={"items": []})
    return h


def test_f4_psc_statements_exemptions_each_succeeding_on_fifth_attempt_stay_within_12_requests():
    c = client_for(_psc_handler({}))
    r = control().control_register(c, "11111111")
    assert c.request_count <= 12 and r["requests_used"] <= 12
    assert r["budget"]["max"] == 12 and r["budget"]["exhausted"] is True
    assert "exemptions" in r["unread"] and r["complete"] is False


def test_f4_one_parent_lookup_cannot_cross_the_cap_through_paging(monkeypatch):
    m = control()
    monkeypatch.setattr(m, "MAX_CONTROL_REQUESTS", 5)
    top = [corp("PARENT LTD", "22222222")]
    parent_items = [indiv(f"P{i}", ("ownership-of-shares-25-to-50-percent",)) for i in range(450)]

    def h(req):
        p = req.url.path
        if "/22222222/" in p:
            s, n = int(req.url.params.get("start_index", 0)), int(req.url.params.get("items_per_page", 100))
            return httpx.Response(200, json={"items": parent_items[s:s + n], "total_results": 450})
        if p.endswith("/" + PSC):
            return httpx.Response(200, json={"items": top, "total_results": 1})
        return httpx.Response(404)
    c = client_for(h)
    r = m.control_register(c, "11111111", max_hops=3)
    assert c.request_count <= 5 and r["requests_used"] <= 5
    assert r["ultimate_owner_chain"][-1]["stop_reason"] == "request cap reached"
    assert any("22222222" in u for u in r["unread"])


# ============================================================ 5. pagination
def test_f5_short_pages_with_a_larger_total_are_followed():
    items = [indiv(f"P{i}") for i in range(150)]

    def h(req):                                  # server caps pages at 60 whatever items_per_page says
        s = int(req.url.params.get("start_index", 0))
        return httpx.Response(200, json={"items": items[s:s + 60], "total_results": 150, "active_count": 150})
    r = client_for(h).psc_list("11111111")
    assert len(r["items"]) == 150 and r["complete"] is True


def test_f5_total_larger_than_what_the_server_returns_is_flagged_incomplete():
    def h(req):
        s = int(req.url.params.get("start_index", 0))
        return httpx.Response(200, json={"items": [indiv(f"P{i}") for i in range(40)] if s == 0 else [], "total_results": 150})
    r = client_for(h).psc_list("11111111")
    assert len(r["items"]) == 40 and r["complete"] is False


def test_f5_page_cap_flag_reaches_control_register():
    items = [indiv(f"P{i}") for i in range(650)]

    def h(req):
        p = req.url.path
        if p.endswith("/" + PSC):
            s, n = int(req.url.params.get("start_index", 0)), int(req.url.params.get("items_per_page", 100))
            return httpx.Response(200, json={"items": items[s:s + n], "total_results": 650})
        return httpx.Response(404)
    r = control().control_register(client_for(h), "11111111")
    assert r["complete"] is False and r["active_count"] < 650


def test_f5_psc_statements_beyond_the_first_page_are_read():
    sts = [{"statement": "psc-exists-but-not-identified", "notified_on": "2020-01-01", "ceased_on": "2021-01-01"} for _ in range(100)]
    sts.append({"statement": "psc-details-not-confirmed", "notified_on": "2024-01-01"})

    def h(req):
        p = req.url.path
        if p.endswith("statements"):
            s, n = int(req.url.params.get("start_index", 0)), int(req.url.params.get("items_per_page", 100))
            return httpx.Response(200, json={"items": sts[s:s + n], "total_results": 101})
        if p.endswith("/" + PSC):
            return httpx.Response(200, json={"items": [], "total_results": 0})
        return httpx.Response(404)
    r = control().control_register(client_for(h), "11111111")
    assert [s["statement"] for s in r["statements"]] == ["psc-details-not-confirmed"]


def _charges_handler(items, total, satisfied, fail_from=None):
    def h(req):
        p = req.url.path
        if p.endswith("/charges"):
            s, n = int(req.url.params.get("start_index", 0)), int(req.url.params.get("items_per_page", 25))
            if fail_from is not None and s >= fail_from:
                return httpx.Response(404)
            return httpx.Response(200, json={"items": items[s:s + n], "total_count": total, "satisfied_count": satisfied,
                                             "part_satisfied_count": 0, "unfiltered_count": total})
        return httpx.Response(200, json={"company_number": "22222222", "company_name": "X LTD"})
    return h


def test_f5_outstanding_charge_on_page_six_is_not_reported_as_zero():
    items = [charge(i, "fully-satisfied", persons=("OLD LENDER",)) for i in range(1, 501)]
    items.append(charge(501, "outstanding", persons=("PAGE SIX LENDER",)))
    r = charges_mod().charges_summary(client_for(_charges_handler(items, 501, 500)), "22222222")
    names = {l["name"] for l in r["lenders"]}
    assert ("PAGE SIX LENDER" in names) or (r["complete"] is False and r["outstanding_count"] in (None, 1))
    assert r["outstanding_count"] != 0
    if r["complete"] is False:
        assert r["note"].startswith("incomplete") and r["counts_exact"] in (True, False)


# ============================================================ 6. HTTP status as data
def test_f6_error_carries_status_not_message():
    c = client_for(lambda req: httpx.Response(404))
    with pytest.raises(Exception) as ei:
        c.company("12340456")
    assert getattr(ei.value, "status", None) == 404
    c2 = client_for(lambda req: httpx.Response(503))
    with pytest.raises(Exception) as ei2:
        c2.company("12340456")
    assert getattr(ei2.value, "status", None) == 503


@pytest.mark.parametrize("status", [429, 503])
def test_f6_exhausted_429_503_for_company_12340456_is_not_a_404(status):
    from ch_investors.client import CompaniesHouseError
    c = client_for(lambda req: httpx.Response(status))
    with pytest.raises(CompaniesHouseError) as ei:
        control().control_register(c, "12340456")
    assert ei.value.status == status


@pytest.mark.parametrize("status", [429, 503])
def test_f6_parent_register_429_503_is_an_error_not_404(status):
    def h(req):
        p = req.url.path
        if "/12340456/" in p:
            return httpx.Response(status)
        if p.endswith("/" + PSC):
            return httpx.Response(200, json={"items": [corp("PARENT LTD", "12340456")], "total_results": 1})
        return httpx.Response(404)
    r = control().control_register(client_for(h), "11111111")
    reason = r["ultimate_owner_chain"][0]["stop_reason"]
    assert "404" not in reason and "not available" not in reason and str(status) in reason


def test_f6_charges_for_an_unknown_company_is_an_error_not_an_empty_register():
    from ch_investors.client import CompaniesHouseError
    with pytest.raises(CompaniesHouseError) as ei:
        charges_mod().charges_summary(client_for(lambda req: httpx.Response(404)), "11111111")
    assert ei.value.status == 404


def test_f6_charges_404_on_page_two_after_data_is_partial_not_no_charges():
    items = [charge(i, "outstanding") for i in range(1, 151)]
    r = charges_mod().charges_summary(client_for(_charges_handler(items, 150, 0, fail_from=100)), "22222222")
    assert r["complete"] is False and "no charges registered" not in r["note"]
    assert r["total"] >= 100 and len(r["outstanding"]) == 100


# ============================================================ 7. bands are not ownership claims
def test_f7_80_percent_corporate_psc_is_not_wholly_owned():
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [corp_psc("PARENT LIMITED", "09876543", "75-to-100")]}})
    s = svc.shareholders(FNUM)["situation"]
    assert s["code"] != "wholly_owned_by_company" and "wholly" not in s["statement"].lower()
    assert "band" in s["statement"] and "09876543" in s["statement"]


def test_f7_sole_registrable_individual_does_not_mean_one_owner():
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [ind_psc("Jane Doe", "75-to-100")]}})
    s = svc.shareholders(FNUM)["situation"]
    low = s["statement"].lower()
    assert s["code"] != "single_owner" and "one owner" not in low and "no outside investors" not in low


def test_f7_voting_only_band_is_not_an_ownership_band():
    c = client_for(lambda req: httpx.Response(200, json={"items": [corp("VOTE LTD", "22222222", ("voting-rights-75-to-100-percent",))]
                                                         if req.url.path.endswith("/" + PSC) and "/11111111/" in req.url.path
                                                         else [], "total_results": 1})
                   if req.url.path.endswith("/" + PSC) else httpx.Response(404))
    r = control().control_register(c, "11111111")
    e = r["ultimate_owner_chain"][0]
    assert e["ownership_band"] is None and e["voting_band"] == "75-to-100"
    assert r["ultimate_owner"]["ownership_band"] is None and r["ultimate_owner"]["voting_band"] == "75-to-100"
    assert not any("owned 75-100%" in n for n in r["notes"])


def test_f7_voting_only_75_100_corporate_is_not_a_company_ownership_situation():
    vote = corp_psc("VOTE LIMITED", "01111111", "75-to-100")
    vote["natures_of_control"] = ["voting-rights-75-to-100-percent"]
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [vote]}})
    assert svc.shareholders(FNUM)["situation"]["code"] == "no_list_psc_fallback"


def test_f7_verified_list_with_one_company_holding_every_share_is_wholly_owned():
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [], "holders": [("PARENT HOLDINGS LIMITED", 100, "ORDINARY")]}})
    assert svc.shareholders(FNUM)["situation"]["code"] == "wholly_owned_by_company"


# ============================================================ 8. exemptions have periods
EXPIRED = {"psc_exempt_as_trading_on_regulated_market": {"exemption_type": "psc_exempt_as_trading_on_regulated_market",
                                                         "items": [{"exempt_from": "2016-04-06", "exempt_to": "2022-06-01"}]}}
ACTIVE = {"psc_exempt_as_trading_on_regulated_market": {"exemption_type": "psc_exempt_as_trading_on_regulated_market",
                                                        "items": [{"exempt_from": "2016-04-06"}]}}


def test_f8_active_exemptions_function_splits_active_and_historical():
    act, hist = control().active_exemptions({**EXPIRED, "disclosure_transparency_rules_chapter_five_applies": ACTIVE[
        "psc_exempt_as_trading_on_regulated_market"]}, TODAY)
    assert act == ["disclosure_transparency_rules_chapter_five_applies"] and hist == ["psc_exempt_as_trading_on_regulated_market"]


def test_f8_expired_exemption_is_not_listed_in_control_register():
    def h(req):
        if req.url.path.endswith("/exemptions"):
            return httpx.Response(200, json={"exemptions": EXPIRED})
        return httpx.Response(200, json={"items": [], "total_results": 0}) if req.url.path.endswith("/" + PSC) else httpx.Response(404)
    r = control().control_register(client_for(h), "11111111")
    assert r["listed_exemption"] is False
    assert r["exemptions_historical"] == ["psc_exempt_as_trading_on_regulated_market"] and r["exemptions_active"] == []


def test_f8_active_exemption_is_listed_in_control_register():
    def h(req):
        if req.url.path.endswith("/exemptions"):
            return httpx.Response(200, json={"exemptions": ACTIVE})
        return httpx.Response(200, json={"items": [], "total_results": 0}) if req.url.path.endswith("/" + PSC) else httpx.Response(404)
    r = control().control_register(client_for(h), "11111111")
    assert r["listed_exemption"] is True and r["exemptions_active"] == ["psc_exempt_as_trading_on_regulated_market"]


def test_f8_delisted_plc_with_exemption_ended_in_2022_is_not_listed_plc():
    svc, _ = make_svc({FNUM: {"name": "OLD PLC", "type": "plc", "psc": [], "exemptions": EXPIRED}})
    s = svc.shareholders(FNUM)["situation"]
    assert s["code"] != "listed_plc"
    assert "exemptions.psc_exempt_as_trading_on_regulated_market" not in s["evidence"]


def test_f8_plc_with_open_ended_exemption_is_listed_plc():
    svc, _ = make_svc({FNUM: {"name": "NEW PLC", "type": "plc", "psc": [], "exemptions": ACTIVE}})
    assert svc.shareholders(FNUM)["situation"]["code"] == "listed_plc"


# ============================================================ 9. newer unreadable filings
UNSUPPORTED = ["Confirmation Statement", "Full details of Shareholders",
               "Shareholder schedule is attached as a separate annexe in a layout that is not a standard table."]


def _two_cs01(june_pdf):
    jan = make_cs01("W", NUM, [("ALPHA INVESTMENTS LIMITED", 60, "ORDINARY"), ("BETA HOLDINGS LIMITED", 40, "ORDINARY")], totals=100)
    return PdfServer([item("JUNE", "CS01", "2026-06-10", CS_UP, made_up="2026-06-01"),
                      item("JAN", "CS01", "2026-01-15", CS_UP, made_up="2026-01-05")], {"JUNE": june_pdf, "JAN": jan})


def test_f9_unreadable_june_cs01_is_reported_next_to_the_january_snapshot():
    srv = _two_cs01(pdf_pages([UNSUPPORTED]))
    svc = make_service(srv.client())
    r = svc.shareholders(NUM)
    assert r["transaction_id"] == "JAN" and len(r["holdings"]) == 2 and r["stale"] is False
    assert r["is_latest"] is False
    assert [(n["transaction_id"], n["date"], n["reason"]) for n in r["newer_unreadable"]] == [("JUNE", "2026-06-10", "unreadable")]
    assert "2026-06-10" in r["note"]
    r2 = svc.shareholders(NUM)                       # second run answers from the cache and says the same
    assert r2["is_latest"] is False and [n["transaction_id"] for n in r2["newer_unreadable"]] == ["JUNE"]


def test_f9_newer_filing_with_genuinely_no_list_does_not_make_the_snapshot_non_current():
    srv = _two_cs01(pdf_pages([["Confirmation Statement", "The company confirms its intended future activities are lawful."]]))
    r = svc_run(srv)
    assert r["transaction_id"] == "JAN" and r["is_latest"] is True and r["newer_unreadable"] == []


def test_f9_newer_statements_read_with_no_list_are_confirmed_not_unreadable(monkeypatch):
    """A newer 'with updates' CS01 that was read and carries no shareholder list (updates to other details) is a
    confirmed no-list filing: it does not make the older list look out of date. Unreadable ones do (tests above)."""
    srv = PdfServer([item("N1", "CS01", "2026-06-10", CS_UP), item("N2", "CS01", "2026-05-10", CS_UP),
                     item("OLD", "CS01", "2026-01-15", CS_UP)])
    install_extract(monkeypatch, {"OLD": [("OLD LTD", 5)]})
    r = svc_run(srv, max_filings=3)
    assert srv.doc_txs == ["N1", "N2", "OLD"]
    assert r["transaction_id"] == "OLD" and r["is_latest"] is True and r["newer_unreadable"] == []


def test_f2_unreconciled_list_prefers_an_older_reconciled_one_and_is_kept_labelled_otherwise():
    ninety = pdf_pages([["AR01"] + (AR_HEAD + AR_80 + "Shareholding 2: 10 ORDINARY shares held as at the date of this return\n"
                                    "Name: BOB TWO\nAuthorisation\n").splitlines()])
    full = pdf_pages([["AR01"] + (AR_HEAD + AR_80 + "Shareholding 2: 20 ORDINARY shares held as at the date of this return\n"
                                  "Name: BOB TWO\nAuthorisation\n").splitlines()])
    srv = PdfServer([item("ARNEW", "AR01", "2016-05-01", AR_FULL), item("AROLD", "AR01", "2015-05-01", AR_FULL)],
                    {"ARNEW": ninety, "AROLD": full})
    r = svc_run(srv)
    assert r["transaction_id"] == "AROLD" and r["partial"] is False
    assert [n["transaction_id"] for n in r["newer_unreadable"]] == ["ARNEW"]
    srv = PdfServer([item("ARNEW", "AR01", "2016-05-01", AR_FULL)], {"ARNEW": ninety})
    r = svc_run(srv)
    assert r["transaction_id"] == "ARNEW" and r["partial"] is True and r["newer_unreadable"] == []
    assert "not the filed total" in r["note"]


# ============================================================ 10. PSC fallback is control evidence
def test_f10_voting_only_corporate_psc_is_control_evidence_not_an_owner():
    vote = corp_psc("VOTE LIMITED", "01111111", "50-to-75")
    vote["natures_of_control"] = ["voting-rights-50-to-75-percent"]
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [vote]}})
    res = svc.shareholders(FNUM)
    assert "psc_owners" not in res and res["holdings"] == []
    e = res["psc_control"][0]
    assert e["name"] == "VOTE LIMITED" and e["source"] == "psc_register" and e["evidence"] == "psc_control"
    assert e["share_band"] is None and e["voting_band"] == "50-to-75" and e["basis"] == "voting"
    assert e["natures_of_control"] == ["voting-rights-50-to-75-percent"]
    assert "investor" not in json.dumps(e).lower() and "owner" not in json.dumps(e).lower()


def test_f10_individual_only_register_returns_bands_and_honours_include_individuals():
    svc, _ = make_svc({FNUM: {"name": "W LIMITED", "psc": [ind_psc("Jane Doe", "25-to-50")]}})
    res = svc.shareholders(FNUM, include_individuals=True)
    e = res["psc_control"][0]
    assert e["kind"] == "individual" and e["name"] == "Jane Doe" and e["share_band"] == "25-to-50"
    hidden = svc.shareholders(FNUM)
    assert hidden["psc_control"][0]["share_band"] == "25-to-50" and hidden["psc_control"][0]["name"] is None
    assert "Jane Doe" not in json.dumps(hidden) and hidden["individual_psc_count"] == 1


def test_f10_rank_investors_keeps_control_evidence_out_of_investors_and_keeps_voting_band():
    vote = corp_psc("VOTE LIMITED", "01111111", "50-to-75")
    vote["natures_of_control"] = ["voting-rights-50-to-75-percent"]
    svc, _ = make_svc({"20000001": {"name": "ALPHA LIMITED", "psc": [], "holders": [("BRIGHTSEED CAPITAL LIMITED", 60, "ORDINARY"), ("ADA OKAFOR", 40, "ORDINARY")]},
                       "20000002": {"name": "BETA LIMITED", "psc": [vote, ind_psc("Jane Doe", "25-to-50")]}})
    out = svc.rank_investors(peer_companies=["20000001", "20000002"], follow_parents=False, include_individuals=True)
    assert all("VOTE" not in i["investor"] for i in out["investors"])
    e = out["psc_control"][0]
    assert "investor" not in e and e["name"] == "VOTE LIMITED" and e["evidence"] == "psc_control"
    assert e["companies"][0]["voting_band"] == "50-to-75" and e["companies"][0]["share_band"] is None
    entry = next(p for p in out["peers_without_list"] if p["company"] == "20000002")
    assert {x["name"] for x in entry["psc_control"]} == {"VOTE LIMITED", "Jane Doe"}


# ============================================================ 11. streamed download with a byte ceiling
def test_f11_oversized_document_is_streamed_with_a_ceiling_not_buffered():
    from ch_investors.client import DocumentTooLarge
    srv = PdfServer([item("BIG", "CS01", "2026-03-01", CS_UP)], big=["BIG"])
    c = srv.client()
    with pytest.raises(DocumentTooLarge):
        c.document_pdf(DOCBASE + "BIG", max_bytes=5_000_000)
    assert srv.chunks_sent <= 8                      # 300 chunks of 1 MB were on offer; only about the ceiling was read
    assert c.request_count == 1


def test_f11_oversized_filing_is_reported_unreadable_and_the_walk_continues(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_MAX_DOC_BYTES", "5000000")
    jan = make_cs01("W", NUM, [("ALPHA INVESTMENTS LIMITED", 100, "ORDINARY")], totals=100)
    srv = PdfServer([item("BIG", "CS01", "2026-06-10", CS_UP), item("JAN", "CS01", "2026-01-15", CS_UP)], {"JAN": jan}, big=["BIG"])
    r = svc_run(srv)
    assert srv.chunks_sent <= 8
    assert r["transaction_id"] == "JAN"
    assert [(n["transaction_id"], n["reason"]) for n in r["newer_unreadable"]] == [("BIG", "oversized")]


# ============================================================ 12. OCR budget at the renderer boundary
def _blank_docs(vision):
    from ch_investors.client import DocBudget
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService
    blank10 = pdf_pages([[] for _ in range(10)])
    blank4 = pdf_pages([[] for _ in range(4)])
    srv = PdfServer([item(f"C{i}", "CS01", f"2026-0{i + 1}-01", CS_UP) for i in range(4)],
                    {"C3": blank10, "C2": blank10, "C1": blank4, "C0": blank10})
    svc = InvestorService(srv.client(), Cache(":memory:"), vision_fallback=(lambda images, text: []) if vision else None)
    return srv, svc, DocBudget(max_docs=4, max_ocr_pages=24)


@pytest.mark.parametrize("vision", [False, True])
def test_f12_pages_processed_never_exceed_24_and_nothing_starts_after_exhaustion(monkeypatch, vision):
    rend = Renderer(limit=24).install(monkeypatch)
    srv, svc, budget = _blank_docs(vision)
    r = svc.shareholders(NUM, budget=budget)
    assert len(rend.rendered) == 24
    assert len(rend.ocr_started) == 24
    assert rend.calls_after_limit == 0
    assert r["ocr_pages_read"] == budget.ocr_pages_used == 24
