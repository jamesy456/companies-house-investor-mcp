"""Stage B review fixes: classification edge cases, trusts, OCR flags, filter note, unique company-number match."""
from ch_investors.holders import classify_holder, link_company_number, present


def _res(rows, **kw):
    r = {"holdings": [{"raw_name": n, "shares": s, "share_class": "ORDINARY"} for n, s in rows], "total_shares": sum(s for _, s in rows),
         "source_form": "CS01", "made_up_date": "2024-01-01", "link": "L", "method": "text"}
    r.update(kw)
    return r


def test_plural_platforms_and_custody_are_nominees():
    assert classify_holder("A B PLATFORMS") == "nominee"
    assert classify_holder("BIG WEALTH CUSTODY") == "nominee"


def test_lp_initials_are_not_a_fund_but_trailing_lp_is():
    assert classify_holder("LP SMITH") == "individual" and classify_holder("SIR JOHN LP SMITH") == "individual"
    assert classify_holder("NORTHERN GROWTH FUND LP") == "fund" and classify_holder("ACME VENTURES L.P.") == "fund"


def test_family_trusts_and_pensions_are_trusts_not_individuals():
    for n in ("BOB SMITH 1999 SETTLEMENT TRUST", "SMITH SIPP", "THE TRUSTEES OF X SETTLEMENT", "SMITH FAMILY TRUST"):
        assert classify_holder(n) == "trust", n
    out = present(_res([("SMITH FAMILY TRUST", 10)]), holder_types=["corporate", "trust"])
    assert [h["name"] for h in out["holders"]] == ["SMITH FAMILY TRUST"]


def test_legit_digits_in_company_names_are_not_low_confidence():
    out = present(_res([("3I GROUP PLC", 5), ("B2B HOLDINGS LTD", 5), ("J0HN SM1TH LIMITED", 5)], method="ocr"))
    flags = {h["name"]: h.get("low_confidence", False) for h in out["holders"]}
    assert flags == {"3I GROUP PLC": False, "B2B HOLDINGS LTD": False, "J0HN SM1TH LIMITED": True}


def test_filter_that_removes_every_holder_says_so():
    out = present(_res([("A LIMITED", 5), ("B LIMITED", 5)]), holder_types=["fund"])
    assert out["holders"] == [] and out["empty_state"] is None and "removed by holder_types" in out["filter_note"]


def test_company_number_only_from_a_unique_exact_match():
    rows = [{"name": "ACME LIMITED", "holder_type": "company"}]
    two = lambda q: [{"title": "ACME LIMITED", "company_number": "1", "company_status": "active"},
                     {"title": "ACME LTD", "company_number": "2", "company_status": "active"}]
    assert "company_number" not in link_company_number(rows, two)[0]
    one_active = lambda q: [{"title": "ACME LIMITED", "company_number": "1", "company_status": "dissolved",
                            "date_of_creation": "2010-01-01", "date_of_cessation": "2022-01-01"},
                           {"title": "ACME LIMITED", "company_number": "2", "company_status": "active",
                            "date_of_creation": "2024-01-01"}]
    assert "company_number" not in link_company_number(rows, one_active)[0]
    assert link_company_number(rows, one_active, as_of="2020-01-01")[0]["company_number"] == "1"
    assert link_company_number(rows, one_active, as_of="2025-01-01")[0]["company_number"] == "2"
