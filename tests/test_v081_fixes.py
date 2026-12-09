"""Regression cases from REVIEW-2, exercised without live requests."""
import json

import httpx
import pytest

from ch_investors import client, holders, server

from conftest import make_cs01
from test_v07_fallback import ind_psc, make_svc
from test_v07_history import AR_FULL, CS_UP, NUM, Server, install_extract, item, make_service
from test_v08_items_4_5 import Multi, corp_world, cs, sh01
from test_v08_review_fixes import AR_80, AR_HEAD
from v08_helpers import PdfServer, pdf_pages, real_rp04


@pytest.fixture(autouse=True)
def disable_ocr(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")


def public(monkeypatch, upstream, **kwargs):
    service = make_service(upstream.client())
    monkeypatch.setattr(server, "_svc", service)
    return json.loads(server.get_shareholders(NUM, **kwargs))


def test_trust_filter_preserves_denominators(monkeypatch):
    srv = PdfServer([cs()], {"CS1": make_cs01("TEST LIMITED", NUM, [
        ("ACME LIMITED", 40, "ORDINARY"), ("SMITH FAMILY TRUST", 60, "ORDINARY"),
    ], totals=100)})
    out = public(monkeypatch, srv)
    row, = out["holders"]
    assert (row["pct"], row["pct_of_class"]) == (40, 40)
    assert out["filtered_out"] == 1 and out["filtered_out_by_type"] == {"trust": 1}
    out = public(monkeypatch, srv, holder_types=["trust"], include_trusts=True)
    trust, = out["holders"]
    assert trust["name"] == "SMITH FAMILY TRUST" and trust["pct_of_class"] == 60
    assert out["filtered_out_by_type"] == {"company": 1}
    assert len(public(monkeypatch, srv, include_individuals=True)["holders"]) == 1


def test_legal_forms_and_pension_trustee_precedence(monkeypatch):
    srv = PdfServer([cs()], {"CS1": make_cs01("TEST LIMITED", NUM, [
        ("ACME VENTURES LLC", 100, "ORDINARY"),
    ], totals=100)})
    out = public(monkeypatch, srv)
    row, = out["holders"]
    assert row["holder_type"] in holders.CORPORATE and out["empty_state"] is None
    for name in ("ACME GMBH", "ACME SA", "ACME S.A.", "ACME INC", "ACME LP"):
        assert holders.classify_holder(name) in holders.CORPORATE, name
    for name in ("SMITH FAMILY PENSION FUND", "ACME FUND TRUSTEES LIMITED"):
        assert holders.classify_holder(name) == "trust", name


def test_group_holder_classes_before_counting_and_percentages(monkeypatch):
    srv = PdfServer([cs()], {"CS1": make_cs01("TEST LIMITED", NUM, [
        ("ACME LIMITED", 40, "A"), ("acme  limited", 30, "B"), ("BETA LIMITED", 30, "A"),
    ], totals=100)})
    out = public(monkeypatch, srv)
    assert out["total_rows"] == 2 and "2 corporate holders" in out["verdict"]
    acme, beta = out["holders"]
    assert (acme["shares"], acme["pct"], beta["pct_of_class"]) == (70, 70, 42.86)
    assert acme["share_class"] is None and acme["pct_of_class"] is None
    assert acme["share_classes"] == [
        {"share_class": "A", "shares": 40, "pct_of_class": 57.14},
        {"share_class": "B", "shares": 30, "pct_of_class": 100},
    ]


def test_legal_suffixes_do_not_merge_distinct_holders(monkeypatch):
    srv = PdfServer([cs()], {"CS1": make_cs01("TEST LIMITED", NUM, [
        ("ACME LIMITED", 80, "ORDINARY"), ("ACME GMBH", 20, "ORDINARY"),
    ], totals=100)})
    out = public(monkeypatch, srv)
    assert out["situation"]["code"] == "list_found"
    assert [row["pct"] for row in out["holders"]] == [80, 20]


def test_group_holder_before_selecting_look_through(monkeypatch):
    filings = {"P1": "ACME LIMITED", "P2": "BETA LIMITED", "P3": "GAMMA LIMITED"}
    titles = {name: f"0000000{i}" for i, name in enumerate(filings.values(), 1)}
    by_company = {NUM: [cs()], **{titles[name]: [cs(tx)] for tx, name in filings.items()}}
    srv = Multi(by_company, titles)
    from ch_investors.extract import Extraction
    from test_v07_history import holder

    def extract(data, *args, **kwargs):
        if data == b"CS1":
            return Extraction(holdings=[
                holder("ACME LIMITED", 40, "A"), holder("ACME LIMITED", 30, "B"),
                holder("ACME LIMITED", 20, "C"), holder("BETA LIMITED", 8),
                holder("GAMMA LIMITED", 2),
            ], total_shares=100, method="text")
        return Extraction(holdings=[holder("PARENT INVESTOR LIMITED", 100)], total_shares=100, method="text")

    monkeypatch.setattr("ch_investors.service.extract_from_pdf", extract)
    out = public(monkeypatch, srv, look_through=True)
    assert {r["name"] for r in out["holders"] if "look_through" in r} == set(titles)
    assert srv.doc_txs == ["CS1", "P1", "P2", "P3"]


def test_historical_namesake_is_rejected_in_tool_and_look_through(monkeypatch):
    class Namesakes(Multi):
        def handler(self, req):
            if req.url.path == "/search/companies":
                return httpx.Response(200, json={"items": [
                    {"title": "ACME LIMITED", "company_number": "00000001", "company_status": "dissolved",
                     "date_of_creation": "2010-01-01", "date_of_cessation": "2022-01-01"},
                    {"title": "ACME LIMITED", "company_number": "00000002", "company_status": "active",
                     "date_of_creation": "2024-01-01"},
                ]})
            return super().handler(req)

    snapshot = item("SNAP", "CS01", "2020-06-10", CS_UP, made_up="2020-06-01")
    srv = Namesakes({NUM: [snapshot], "00000001": [cs("OLD")], "00000002": [cs("NEW")]})
    install_extract(monkeypatch, {"SNAP": [("ACME LIMITED", 100)], "OLD": [("RIGHT LIMITED", 100)],
                                  "NEW": [("WRONG LIMITED", 100)]})
    out = public(monkeypatch, srv, look_through=True)
    row, = out["holders"]
    assert row["company_number"] == row["look_through"]["company_number"] == "00000001"
    assert "00000002" not in srv.fh_numbers


def test_90_of_100_list_is_partial_in_headline_and_rows(monkeypatch):
    ninety = pdf_pages([["AR01"] + (AR_HEAD + AR_80 + "Shareholding 2: 10 ORDINARY shares held as at the date "
                                    "of this return\nName: BOB TWO\nAuthorisation\n").splitlines()])
    srv = PdfServer([item("AR", "AR01", "2016-05-01", AR_FULL)], {"AR": ninety})
    out = public(monkeypatch, srv, include_individuals=True)
    assert out["partial"] is True and out["basis"] == "partial" and "partial" in out["verdict"].lower()
    assert {r["provenance"]["basis"] for r in out["holders"]} == {"partial"}
    assert {r["pct_of_class"] for r in out["holders"]} == {None}


@pytest.mark.parametrize("name", ["ACME LIMITED", "JANE SMITH"])
def test_sole_owner_is_dated_and_dropped_after_allotment(monkeypatch, name):
    pdf = make_cs01("TEST LIMITED", NUM, [(name, 100, "ORDINARY")], totals=100)
    out = public(monkeypatch, PdfServer([cs()], {"CS1": pdf}))
    assert out["situation"]["code"] in {"wholly_owned_by_company", "single_owner"}
    assert "as of 2025-06-30" in out["situation"]["statement"]
    srv = PdfServer([cs(), sh01("SH", "2025-08-01", "2025-07-31")], {"CS1": pdf})
    out = public(monkeypatch, srv)
    assert out["allotments_since"]["count"] == 1
    assert out["situation"]["code"] == "list_found"


@pytest.mark.parametrize("older_list", [False, True])
def test_look_through_reports_omissions_and_failed_newer_pdf(monkeypatch, older_list):
    by, titles, lists = corp_world(1)
    by["00000001"].insert(0, item("FAILED", "CS01", "2025-09-01", CS_UP))
    if not older_list:
        by["00000001"] = by["00000001"][:1]

    class FailedPDF(Multi):
        def handler(self, req):
            if "/document/FAILED/" in req.url.path:
                return httpx.Response(503)
            return super().handler(req)

    install_extract(monkeypatch, lists)
    out = public(monkeypatch, FailedPDF(by, titles), look_through=True)
    nested = out["holders"][0]["look_through"]
    assert len(nested["holders"]) == (10 if older_list else 0)
    assert nested["omitted_holders"] == (2 if older_list else 0)
    assert nested["is_latest"] is False
    assert nested["empty_state"] == (None if older_list else "list_unreadable")
    assert [r["transaction_id"] for r in nested["newer_unreadable"]] == ["FAILED"]
    assert "could not be read" in nested["note"]


@pytest.mark.parametrize("seen_allotments", [0, 1])
def test_capped_capital_history_reports_unknown_or_lower_bound(monkeypatch, seen_allotments):
    monkeypatch.setattr(client, "MAX_HISTORY_PAGES", 1)
    items = [sh01(f"C{i}", "2026-01-01") for i in range(100)]
    for it in items[seen_allotments:]:
        it["type"] = "SH02"
    items.append(sh01("HIDDEN", "2025-08-01"))
    srv = Server([cs(), *items])
    install_extract(monkeypatch, {"CS1": [("ACME LIMITED", 100)]})
    out = public(monkeypatch, srv)
    allotments = out["allotments_since"]
    assert ("capital", 100) not in srv.history_calls
    assert allotments["count"] == (seen_allotments or None)
    assert allotments["complete"] is False and out["is_latest"] is None
    assert "incomplete" in out["verdict"]


def test_failed_capital_history_makes_latest_unknown(monkeypatch):
    install_extract(monkeypatch, {"CS1": [("ACME LIMITED", 100)]})
    out = public(monkeypatch, Multi({NUM: [cs()]}, capital_fail=True))
    assert out["allotments_since"] is None and out["is_latest"] is None
    assert "could not be checked" in out["verdict"]


def test_failed_corrections_lookup_is_not_a_completed_empty_search(monkeypatch):
    class FailedCorrections(Server):
        def handler(self, req):
            if req.url.params.get("category") == "miscellaneous":
                return httpx.Response(503)
            return super().handler(req)

    out = public(monkeypatch, FailedCorrections([]))
    assert out["corrections_checked"] is False and out["is_latest"] is None
    assert out["empty_state"] == "history_incomplete"
    assert "incomplete" in out["verdict"]


def test_public_flag_exposes_requested_individual_psc(monkeypatch):
    svc, _ = make_svc({NUM: {"name": "TEST LIMITED", "psc": [ind_psc("Jane Doe", "25-to-50")]}})
    monkeypatch.setattr(server, "_svc", svc)
    hidden = json.loads(server.get_shareholders(NUM))
    shown = json.loads(server.get_shareholders(NUM, include_individuals=True))
    assert hidden["psc_control"][0]["name"] is None
    assert shown["psc_control"][0]["name"] == "Jane Doe"


def test_july_correction_to_november_does_not_beat_june_snapshot(monkeypatch):
    srv = PdfServer([real_rp04("CORRECTION"), item("JUNE", "CS01", "2020-06-10", CS_UP, made_up="2020-06-01")])
    install_extract(monkeypatch, {"CORRECTION": [("OLD LIMITED", 10)], "JUNE": [("NEW LIMITED", 20)]})
    out = public(monkeypatch, srv)
    assert out["transaction_id"] == "JUNE" and out["as_of"] == "2020-06-01"
    assert srv.doc_txs == ["JUNE"]
