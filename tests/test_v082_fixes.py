"""Public-tool regressions for the fourth fix round, using offline fixtures."""
import json
from textwrap import wrap

import httpx

from ch_investors import extract, holders, server

from conftest import make_cs01
from test_v07_fallback import ind_psc, make_svc
from test_v07_history import CS_UP, NUM, install_extract, item, make_service
from test_v07_tools import call
from test_v08_items_4_5 import Multi, cs
from test_v081_fixes import disable_ocr, public  # noqa: F401  (fixture)
from v08_helpers import PdfServer, client_for, pdf_pages


def test_control_register_names_individual_pscs_by_default(monkeypatch):
    svc, _ = make_svc({NUM: {"name": "TEST LIMITED", "psc": [ind_psc("Jane Doe", "25-to-50")]}})
    monkeypatch.setattr(server, "_svc", svc)

    shown = call("get_control_register", {"company_number": NUM})
    counted = call("get_control_register", {"company_number": NUM, "include_individuals": False})

    assert shown["active"][0]["name"] == "Jane Doe"
    assert counted["active_count"] == shown["active_count"] == 1
    assert counted["active"][0]["name"] is None
    assert json.loads(server.get_shareholders(NUM))["psc_control"][0]["name"] is None


def test_long_acting_as_names_remain_distinct_holders(monkeypatch):
    prefix = ("ACME CAPITAL LLP ACTING AS GENERAL PARTNER OF THE INTERNATIONAL SUSTAINABLE "
              "INFRASTRUCTURE AND RENEWABLE ENERGY INVESTMENT PARTNERSHIP FOR EUROPEAN AND "
              "NORTH AMERICAN PROJECTS FUND")
    lines = ["CS01", "Total number of shares: 100", "Full details of Shareholders"]
    for i, (suffix, shares) in enumerate([("A LP", 60), ("B LP", 40)], 1):
        lines.extend([f"Shareholding {i}: {shares} ORDINARY shares held as at the date",
                      "of this confirmation statement", *wrap(f"Name: {prefix} {suffix}", width=66)])
    lines.append("Confirmation Statement")
    out = public(monkeypatch, PdfServer([cs()], {"CS1": pdf_pages([lines])}))

    assert out["situation"]["code"] == "list_found"
    assert out["total_rows"] == 2
    assert [row["pct"] for row in out["holders"]] == [60, 40]


def test_rank_sole_holders_use_exact_identity():
    svc, _ = make_svc({NUM: {"name": "TEST LIMITED", "holders": [
        ("ACME LIMITED", 80, "ORDINARY"), ("ACME GMBH", 20, "ORDINARY"),
    ]}})

    out = svc.rank_investors(peer_companies=[NUM], follow_parents=False)

    assert out["sole_holders"] == []


def test_trust_fund_is_hidden_by_default_and_selectable(monkeypatch):
    pdf = make_cs01("TEST LIMITED", NUM, [
        ("ACME LIMITED", 40, "ORDINARY"), ("SMITH TRUST FUND", 60, "ORDINARY"),
    ], totals=100)
    upstream = PdfServer([cs()], {"CS1": pdf})

    default = public(monkeypatch, upstream)
    trusts = public(monkeypatch, upstream, holder_types=["trust"], include_trusts=True)

    company, = default["holders"]
    assert (company["name"], company["pct"]) == ("ACME LIMITED", 40)
    assert default["filtered_out_by_type"] == {"trust": 1}
    trust, = trusts["holders"]
    assert (trust["name"], trust["holder_type"], trust["pct"]) == ("SMITH TRUST FUND", "trust", 60)


def test_complete_list_without_filed_total_uses_unfiltered_row_sum(monkeypatch):
    pdf = pdf_pages([["CS01", "Full details of Shareholders",
                      "Shareholding 1: 40 ORDINARY shares held as at the date of this confirmation",
                      "statement", "Name: ACME LIMITED",
                      "Shareholding 2: 60 ORDINARY shares held as at the date of this confirmation",
                      "statement", "Name: SMITH FAMILY TRUST", "Confirmation Statement"]])
    out = public(monkeypatch, PdfServer([cs()], {"CS1": pdf}))

    assert out["basis"] == "full" and out["total_shares"] is None
    assert out["holders"][0]["pct"] == 40
    assert out["pct_basis"] == "row_sum"
    partial = holders.present({"holdings": [{"raw_name": "ACME LIMITED", "shares": 40}], "basis": "partial"})
    assert partial["holders"][0]["pct"] is None


def test_incomplete_ocr_with_multiple_filed_totals_omits_percentages(monkeypatch):
    ocr_text = "\n".join([
        "CS01", "Currency: GBP", "Class of shares: ORDINARY", "Total number of shares: 100",
        "Currency: USD", "Class of shares: PREFERENCE", "Total number of shares: 60",
        "Full details of Shareholders",
        "Shareholding 1: 40 ORDINARY shares held as at the date of this confirmation",
        "statement", "Name: ACME LIMITED",
        "Shareholding 3: 60 PREFERENCE shares held as at the date of this confirmation",
        "statement", "Name: BETA LIMITED", "Confirmation Statement",
    ])
    monkeypatch.setattr(extract, "_ocr", lambda *_args, **_kwargs: (ocr_text, False))
    upstream = PdfServer([cs()], {"CS1": pdf_pages([["CS01"]])})
    out = public(monkeypatch, upstream)

    assert out["method"] == "ocr" and out["total_shares"] is None
    assert [(row["name"], row["shares"], row["pct"]) for row in out["holders"]] == [
        ("BETA LIMITED", 60, None), ("ACME LIMITED", 40, None),
    ]
    assert out["pct_basis"] is None
    assert "filed share totals could not be used" in out["note"]
    cached = json.loads(server.get_shareholders(NUM))
    assert upstream.doc_txs == ["CS1"]
    assert cached["holders"] == out["holders"]
    assert cached["note"] == out["note"]


def test_undated_single_company_hit_stays_unlinked(monkeypatch):
    snapshot = item("SNAP", "CS01", "2020-06-10", CS_UP, made_up="2020-06-01")
    upstream = Multi({NUM: [snapshot]}, {"ACME LIMITED": "00000001"})
    upstream.creation_date = None
    install_extract(monkeypatch, {"SNAP": [("ACME LIMITED", 100)]})

    out = public(monkeypatch, upstream, look_through=True)

    row, = out["holders"]
    assert set(upstream.searches) == {"ACME LIMITED"}
    assert "company_number" not in row and "look_through" not in row
    assert set(upstream.fh_numbers) == {NUM}


def test_incomplete_history_with_psc_fallback_says_search_incomplete(monkeypatch):
    _, upstream = make_svc({NUM: {"name": "TEST LIMITED", "psc": [ind_psc("Jane Doe", "25-to-50")]}})

    def failed_corrections(req):
        if req.url.params.get("category") == "miscellaneous":
            return httpx.Response(503)
        return upstream.handler(req)

    monkeypatch.setattr(server, "_svc", make_service(client_for(failed_corrections)))
    out = json.loads(server.get_shareholders(NUM))

    assert out["corrections_checked"] is False and out["is_latest"] is None
    assert out["empty_state"] == "history_incomplete"
    assert out["psc_control"][0]["share_band"] == "25-to-50"
    assert "incomplete" in out["situation"]["statement"].lower()
    assert "no shareholder list found" not in out["situation"]["statement"].lower()
