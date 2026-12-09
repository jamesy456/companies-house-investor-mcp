"""Holder sorting regressions with invented names and offline filing data."""
import pytest

from ch_investors import holders, normalise, server

from conftest import make_cs01
from test_v07_history import NUM, make_service
from test_v07_tools import call
from test_v08_items_4_5 import cs
from v08_helpers import PdfServer


@pytest.mark.parametrize("name, expected", [
    ("ACME GROWTH PARTNERS III", "fund"),
    ("NORTHWIND VENTURES UG", "company"),
    ("BLUEFIELD HOLDINGS GMBH", "company"),
    ("Mr John Example", "individual"),
    ("Jane Example", "individual"),
])
def test_holder_classification_preserves_non_person_evidence(name, expected):
    assert holders.classify_holder(name) == expected


@pytest.mark.parametrize("form", ["UG", "SAS", "Pte", "KK"])
def test_new_foreign_legal_forms_are_shared(form):
    name = f"SILVERMERE OPTICS {form}"
    assert normalise.classify(name) == "company"
    assert holders.classify_holder(name) == "company"


@pytest.mark.parametrize("name, entity_type, expected", [
    ("COPPERLEAF", "company", "company"),
    ("COPPERLEAF", "investment_vehicle", "fund"),
    ("COPPERLEAF", "trust", "trust"),
    ("COPPERLEAF CUSTODY", "investment_vehicle", "nominee"),
    ("COPPERLEAF EMPLOYEE OWNERSHIP", "trust", "employee_trust"),
    ("ACME GROWTH PARTNERS III", "individual", "fund"),
])
def test_holder_view_uses_parser_entity_type(name, entity_type, expected):
    result = holders.present({"holdings": [{"raw_name": name, "entity_type": entity_type, "shares": 1}]})
    row, = result["holders"]
    assert row["holder_type"] == expected


def test_grouped_holder_keeps_parser_evidence_from_later_share_class():
    result = holders.present({"holdings": [
        {"raw_name": "COPPERLEAF", "entity_type": "individual", "shares": 1, "share_class": "A"},
        {"raw_name": "COPPERLEAF", "entity_type": "company", "shares": 2, "share_class": "B"},
    ]}, holder_types=["corporate"])

    row, = result["holders"]
    assert (row["holder_type"], row["shares"]) == ("company", 3)


def test_get_shareholders_shows_partners_iii_fund_by_default(monkeypatch):
    fund = "ACME GROWTH PARTNERS III"
    pdf = make_cs01("BRACKENRIDGE OPTICS LIMITED", NUM, [
        (fund, 35, "ORDINARY"), ("Jane Example", 65, "ORDINARY"),
    ], totals=100)
    upstream = PdfServer([cs()], {"CS1": pdf})
    monkeypatch.setattr(server, "_svc", make_service(upstream.client()))

    result = call("get_shareholders", {"company_number": NUM})

    row, = result["holders"]
    assert (row["name"], row["holder_type"], row["pct"]) == (fund, "fund", 35)
    assert result["filtered_out_by_type"] == {"individual": 1}
