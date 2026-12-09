"""Stage 3: hard-case statements (`situation`), detected only from API fields."""
import copy
import json

import pytest

from test_v07_fallback import (make_svc, corp_psc, ind_psc, Synth, CORP, NUM)
from v07_realfake import RealFixtureCH, real_client, REAL

SIT_KEYS = {"code", "statement", "evidence"}
NAME_BAIT = "ACME PLC"


@pytest.fixture(autouse=True)
def _noocr(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")


def sit(res):
    s = res["situation"]
    assert set(s) >= SIT_KEYS and isinstance(s["evidence"], list) and s["statement"]
    return s


def co(psc=None, **kw):
    return {NUM: {"name": kw.pop("name", "WIDGETS LIMITED"), "psc": psc, **kw}}


# ---------------------------------------------------------------- listed plc
def test_listed_plc_from_exemptions():
    svc, _ = make_svc(co([], type="plc", exemptions={"psc_exempt_as_trading_on_regulated_market": {"exemption_type": "x"}}))
    s = sit(svc.shareholders(NUM))
    assert s["code"] == "listed_plc"
    assert "profile.type=plc" in s["evidence"]
    assert "exemptions.psc_exempt_as_trading_on_regulated_market" in s["evidence"]
    assert "listing shareholders" in s["statement"] or "do not file" in s["statement"]
    assert "3%" in s["statement"]


def test_listed_plc_not_triggered_for_ltd_with_exemption():
    svc, _ = make_svc(co([], type="ltd", exemptions={"psc_exempt_as_trading_on_regulated_market": {}}))
    assert sit(svc.shareholders(NUM))["code"] != "listed_plc"


def test_plc_without_exemption_is_not_listed():
    svc, _ = make_svc(co([], type="plc", exemptions={}))
    s = sit(svc.shareholders(NUM))
    assert s["code"] in ("plc", "plc_bulk_list") and s["code"] != "listed_plc"
    assert "profile.type=plc" in s["evidence"]


def test_plc_with_list_found_is_plc():
    svc, _ = make_svc(co([], type="plc", exemptions=None,
                         holders=[("BRIGHTSEED CAPITAL LIMITED", 60, "ORDINARY"), ("ADA OKAFOR", 40, "ORDINARY")]))
    res = svc.shareholders(NUM)
    assert res["holdings"]
    assert sit(res)["code"] == "plc"


def test_plc_bulk_list_from_history():
    items = [{"transaction_id": "AR1", "type": "AR01", "category": "annual-return", "date": "2015-06-01",
              "description": "annual-return-company-with-made-up-date-bulk-list-shareholders",
              "links": {"document_metadata": "https://document-api.company-information.service.gov.uk/document/AR1"}}]
    svc, _ = make_svc(co([], type="plc", exemptions=None, filings=items))
    res = svc.shareholders(NUM)
    s = sit(res)
    assert s["code"] == "plc_bulk_list"
    assert "profile.type=plc" in s["evidence"]
    assert "CD" in s["statement"]


def test_real_plc_fixture_sc311560():
    fake = RealFixtureCH()
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService
    svc = InvestorService(real_client(fake), Cache(":memory:"))
    res = svc.shareholders("SC311560")
    s = sit(res)
    assert s["code"] in {"plc_bulk_list", "plc"}
    assert "profile.type=plc" in s["evidence"]
    assert res["budget_note"] is not None and "budget_note" in res


def test_real_plc_override_exemptions_listed():
    fake = RealFixtureCH(overrides={"/company/SC311560/exemptions": {
        "exemptions": {"psc_exempt_as_trading_on_regulated_market": {"exemption_type": "psc_exempt_as_trading_on_regulated_market"}}}})
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService
    svc = InvestorService(real_client(fake), Cache(":memory:"))
    assert sit(svc.shareholders("SC311560"))["code"] == "listed_plc"


# ---------------------------------------------------------------- wholly owned
def test_psc_company_75_100_names_parent_as_band():
    svc, _ = make_svc(co([corp_psc("PARENT HOLDINGS LIMITED", "09876543", "75-to-100")]))
    res = svc.shareholders(NUM)
    s = sit(res)
    assert s["code"] == "psc_company_75_100"
    assert "PARENT HOLDINGS LIMITED" in s["statement"] and "09876543" in s["statement"]
    assert "band, not a shareholder list" in s["statement"] and "other shareholders may exist" in s["statement"]
    assert res["holdings"] == [] and res["psc_control"][0]["name"] == "PARENT HOLDINGS LIMITED"


def test_not_wholly_owned_when_band_lower():
    svc, _ = make_svc(co([corp_psc(band="50-to-75")]))
    assert sit(svc.shareholders(NUM))["code"] not in ("wholly_owned_by_company", "psc_company_75_100")


def test_not_wholly_owned_when_ceased():
    svc, _ = make_svc(co([corp_psc(ceased_on="2022-01-01")]))
    assert sit(svc.shareholders(NUM))["code"] not in ("wholly_owned_by_company", "psc_company_75_100")


def test_psc_only_never_gives_strong_wholly_owned_or_single_owner():
    for psc in ([corp_psc()], [ind_psc()]):
        svc, _ = make_svc(co(psc))
        assert sit(svc.shareholders(NUM))["code"] not in ("wholly_owned_by_company", "single_owner")


def test_wholly_owned_by_company_needs_verified_list():
    svc, _ = make_svc(co([corp_psc("PARENT HOLDINGS LIMITED", "09876543")],
                         holders=[("PARENT HOLDINGS LIMITED", 100, "ORDINARY")]))
    res = svc.shareholders(NUM)
    assert res["holdings"] and sit(res)["code"] == "wholly_owned_by_company"


def test_legal_person_counts_as_company():
    svc, _ = make_svc(co([corp_psc("STATE BODY", "RC000001", "75-to-100",
                                   kind="legal-person-person-with-significant-control")]))
    assert sit(svc.shareholders(NUM))["code"] == "psc_company_75_100"


# ---------------------------------------------------------------- single owner
def test_single_individual_owner_no_list():
    svc, _ = make_svc(co([ind_psc("Jane Doe", "75-to-100")]))
    s = sit(svc.shareholders(NUM))
    assert s["code"] == "psc_individual_75_100"
    assert "Jane Doe" not in s["statement"]
    low = s["statement"].lower()
    assert "one owner" not in low and "no outside investors" not in low and "not a shareholder list" in low


def test_two_individuals_is_not_single_owner():
    svc, _ = make_svc(co([ind_psc("A One", "50-to-75"), ind_psc("B Two", "25-to-50")]))
    assert sit(svc.shareholders(NUM))["code"] not in ("single_owner", "psc_individual_75_100")


def test_single_individual_ignores_ceased_others():
    svc, _ = make_svc(co([ind_psc("Jane Doe", "75-to-100"), ind_psc("Old Pal", "25-to-50", ceased_on="2020-01-01")]))
    assert sit(svc.shareholders(NUM))["code"] == "psc_individual_75_100"


def test_single_individual_lower_band_not_single_owner():
    svc, _ = make_svc(co([ind_psc("Jane Doe", "50-to-75")]))
    assert sit(svc.shareholders(NUM))["code"] not in ("single_owner", "psc_individual_75_100")


def test_single_holder_list_is_single_owner():
    svc, _ = make_svc(co([], holders=[("ADA OKAFOR", 100, "ORDINARY")]))
    res = svc.shareholders(NUM)
    assert res["holdings"] and sit(res)["code"] == "single_owner"


def test_fallthrough_codes():
    svc, _ = make_svc(co(None))
    assert sit(svc.shareholders(NUM))["code"] in ("no_list", "no_list_psc_fallback")
    svc, _ = make_svc(co([corp_psc(band="25-to-50")]))
    assert sit(svc.shareholders(NUM))["code"] == "no_list_psc_fallback"
    svc, _ = make_svc(co([], holders=[("A ONE", 60, "ORDINARY"), ("B TWO", 40, "ORDINARY")]))
    assert sit(svc.shareholders(NUM))["code"] == "list_found"


# ---------------------------------------------------------------- no name-based logic
def _code(name, number, typ, psc=None, **kw):
    svc, _ = make_svc({number: {"name": name, "type": typ, "psc": psc, **kw}})
    return sit(svc.shareholders(number))["code"]


@pytest.mark.parametrize("typ,psc,kw,expected", [
    ("plc", [], {"exemptions": {"psc_exempt_as_trading_on_regulated_market": {}}}, "listed_plc"),
    ("ltd", [corp_psc("PARENT LIMITED", "09876543")], {}, "psc_company_75_100"),
    ("ltd", [ind_psc()], {}, "psc_individual_75_100"),
])
def test_renaming_does_not_change_detection(typ, psc, kw, expected):
    codes = {_code(n, num, typ, copy.deepcopy(psc), **kw)
             for n, num in (("WIDGETS LIMITED", "12345678"), ("ZZ TOTALLY DIFFERENT NAME", "SC999999"),
                            ("HOLDINGS PLC", "00000042"), ("A", "98765432"))}
    assert codes == {expected}


def test_plc_sounding_name_with_ltd_type_is_not_plc():
    for name in ("GREAT PUBLIC COMPANY PLC", "BIG LISTED P.L.C.", "Public Limited Company Holdings"):
        svc, _ = make_svc(co([], name=name, type="ltd",
                             exemptions={"psc_exempt_as_trading_on_regulated_market": {}}))
        s = sit(svc.shareholders(NUM))
        assert s["code"] not in ("listed_plc", "plc", "plc_bulk_list")
        assert "profile.type=plc" not in s["evidence"]


def test_plc_type_with_ltd_sounding_name_is_plc():
    svc, _ = make_svc(co([], name="SMALL FRIENDLY LIMITED", type="plc"))
    assert sit(svc.shareholders(NUM))["code"] in ("plc", "plc_bulk_list")


def test_situation_present_on_every_result_and_json_safe():
    svc, _ = make_svc(co(None))
    res = svc.shareholders(NUM)
    json.dumps(res["situation"])
