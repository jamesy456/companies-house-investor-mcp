"""Stage 2b: charges.py. Modules are imported inside tests so they FAIL, not skip."""
import json

import pytest

from v07_realfake import RealFixtureCH, real_client, REAL

BASE = "https://find-and-update.company-information.service.gov.uk"


def ch():
    from ch_investors import charges as m
    return m


def charge(n, status="outstanding", created="2020-01-01", persons=("LENDER ONE",), **kw):
    d = {"charge_number": n, "status": status, "created_on": created, "delivered_on": created,
         "persons_entitled": [{"name": p} for p in persons],
         "classification": {"type": "charge-description", "description": "A registered charge"},
         "particulars": {"description": "X" * 500, "contains_fixed_charge": True, "contains_floating_charge": False,
                         "contains_negative_pledge": True, "floating_charge_covers_all": False},
         "links": {"self": f"/company/22222222/charges/id{n}"}, **kw}
    if status != "outstanding":
        d["satisfied_on"] = "2021-02-02"
    return d


def synth(items, **counts):
    body = {"items": items, "total_count": len(items), **counts}
    fake = RealFixtureCH({"/company/22222222/charges": body})
    return fake, real_client(fake)


def test_summarise_charge_fields():
    m = ch()
    it = charge(7, charge_code="0123456789")
    s = m.summarise_charge(it)
    assert s["charge_number"] == 7 and s["charge_code"] == "0123456789" and s["status"] == "outstanding"
    assert s["created_on"] == "2020-01-01" and s["delivered_on"] == "2020-01-01" and s["satisfied_on"] is None
    assert s["persons_entitled"] == ["LENDER ONE"]
    assert s["classification"] == "A registered charge"
    assert len(s["particulars"]) == 300
    assert s["contains_fixed_charge"] is True and s["contains_floating_charge"] is False
    assert s["contains_negative_pledge"] is True and s["floating_charge_covers_all"] is False
    assert s["link"] == BASE + "/company/22222222/charges/id7"


def test_summarise_charge_tolerant_of_missing():
    s = ch().summarise_charge({"charge_number": 1, "status": "fully-satisfied", "satisfied_on": "2020-01-18"})
    assert s["persons_entitled"] == [] and s["charge_code"] is None and s["particulars"] in (None, "")
    assert s["satisfied_on"] == "2020-01-18"
    assert s["classification"] is None


def test_satisfied_constant():
    assert ch().SATISFIED == {"fully-satisfied", "satisfied"}


def test_real_04019196_split():
    c = real_client(RealFixtureCH())
    r = ch().charges_summary(c, "04019196")
    assert r["company"] == "04019196" and r["total"] == 3 and r["outstanding_count"] == 2 and r["satisfied_count"] == 1
    assert r["part_satisfied_count"] == 0
    assert [x["created_on"] for x in r["outstanding"]] == ["2012-08-31", "2000-09-20"]
    assert len(r["satisfied"]) == 1 and r["satisfied"][0]["satisfied_on"] == "2020-01-18"
    assert r["satisfied"][0]["status"] == "fully-satisfied"
    assert r["source"] == "Companies House charges register"
    assert "persons entitled are lenders or security trustees, not shareholders" in r["note"]


def test_real_include_satisfied_false():
    c = real_client(RealFixtureCH())
    r = ch().charges_summary(c, "04019196", include_satisfied=False)
    assert r["satisfied"] == [] and r["satisfied_count"] == 1 and r["total"] == 3 and len(r["outstanding"]) == 2


def test_real_07907551_lenders_grouped():
    c = real_client(RealFixtureCH())
    r = ch().charges_summary(c, "07907551")
    assert r["total"] == 5 and r["outstanding_count"] == 5 and r["satisfied_count"] == 0 and r["satisfied"] == []
    assert len(r["lenders"]) == 2
    assert [(l["outstanding"], l["total"]) for l in r["lenders"]] == [(4, 4), (1, 1)]
    assert all(l["name"] for l in r["lenders"])


def test_real_SC311560_counts():
    c = real_client(RealFixtureCH())
    r = ch().charges_summary(c, "SC311560")
    assert r["total"] == 22 and r["outstanding_count"] == 18 and r["satisfied_count"] == 4
    assert len(r["outstanding"]) == 18 and len(r["satisfied"]) == 4
    keys = [(x["created_on"], x["charge_number"]) for x in r["outstanding"]]
    assert keys == sorted(keys, reverse=True)
    assert "scottish_alterations" not in json.dumps(r)
    assert sum(l["total"] for l in r["lenders"]) == 22


def test_called_even_when_profile_has_no_charges():
    fake = RealFixtureCH()
    prof = json.loads((REAL / "07931505" / "profile.json").read_text())
    assert prof.get("has_charges") is False and "charges" not in (prof.get("links") or {})
    r = ch().charges_summary(real_client(fake), "07931505")
    assert any(u.split("?")[0].endswith("/company/07931505/charges") for u in fake.calls)
    assert not any(u.split("?")[0].endswith("/company/07931505") for u in fake.calls)  # profile not consulted
    assert r["total"] == 0 and r["outstanding"] == [] and r["satisfied"] == [] and r["lenders"] == []
    assert "no charges registered" in r["note"]
    assert "not shareholders" not in r["note"]


def test_404_for_unknown_company_is_not_no_charges():
    # v0.8 (spec item 6): unknown company (company lookup also 404) raises, never "no charges registered"
    from ch_investors.client import CompanyNotFound
    fake = RealFixtureCH()
    with pytest.raises(CompanyNotFound):
        ch().charges_summary(real_client(fake), "11111111")


def test_part_satisfied_counts_as_outstanding():
    items = [charge(1, "outstanding"), charge(2, "part-satisfied"), charge(3, "satisfied"), charge(4, "fully-satisfied")]
    fake, c = synth(items, part_satisfied_count=1, satisfied_count=2)
    r = ch().charges_summary(c, "22222222")
    assert r["outstanding_count"] == 2 and {x["charge_number"] for x in r["outstanding"]} == {1, 2}
    assert r["part_satisfied_count"] == 1 and r["satisfied_count"] == 2 and r["total"] == 4
    assert {x["charge_number"] for x in r["satisfied"]} == {3, 4}


def test_sort_created_desc_then_number_desc():
    items = [charge(1, created="2019-01-01"), charge(3, created="2020-05-05"), charge(2, created="2020-05-05")]
    fake, c = synth(items)
    r = ch().charges_summary(c, "22222222")
    assert [x["charge_number"] for x in r["outstanding"]] == [3, 2, 1]


def test_lenders_grouping_case_whitespace_and_order():
    items = [charge(1, persons=("Big  Bank PLC",)), charge(2, persons=("BIG BANK plc",), status="fully-satisfied"),
             charge(3, persons=(" big bank plc ", "Small Lender")), charge(4, persons=("Small Lender",)),
             charge(5, persons=("Small Lender",)), charge(6, persons=("Small Lender",))]
    fake, c = synth(items)
    r = ch().charges_summary(c, "22222222")
    L = r["lenders"]
    assert len(L) == 2
    assert L[0]["outstanding"] >= L[1]["outstanding"]
    assert (L[0]["outstanding"], L[0]["total"]) == (4, 4)  # Small Lender
    assert (L[1]["outstanding"], L[1]["total"]) == (2, 3)  # big bank: 1 and 3 outstanding, 2 satisfied
    assert "small lender" in L[0]["name"].lower() and "big" in L[1]["name"].lower()


def test_empty_synthetic_and_all_satisfied():
    fake, c = synth([charge(1, "fully-satisfied")], satisfied_count=1)
    r = ch().charges_summary(c, "22222222")
    assert r["outstanding"] == [] and r["outstanding_count"] == 0 and r["satisfied_count"] == 1
    assert "not shareholders" in r["note"]
    r2 = ch().charges_summary(c, "22222222", include_satisfied=False)
    assert r2["satisfied"] == [] and r2["total"] == 1
