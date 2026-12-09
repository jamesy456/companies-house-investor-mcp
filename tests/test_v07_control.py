"""Stage 2b: control.py (PSC register, statements, ownership chain). Modules are imported inside tests so they FAIL, not skip."""
import json
from pathlib import Path

import pytest

from v07_realfake import RealFixtureCH, real_client, REAL

PSC = "/company/{}/persons-with-significant-control"
STM = "/company/{}/persons-with-significant-control-statements"
EXM = "/company/{}/exemptions"


def control():
    from ch_investors import control as m
    return m


def corp(name, reg, bands=("ownership-of-shares-75-to-100-percent",), country="England", kind="corporate-entity-person-with-significant-control", ceased=False, **ident):
    ident_d = {"registration_number": reg, "country_registered": country, "legal_form": "Limited by shares",
               "place_registered": "Companies House", **ident} if reg is not None else None
    d = {"kind": kind, "name": name, "natures_of_control": list(bands), "notified_on": "2020-01-01",
         "ceased": ceased, "address": {"address_line_1": "SECRET ST"},
         "links": {"self": f"/x/{name}"}}
    if ident_d is not None:
        d["identification"] = ident_d
    if ceased:
        d["ceased_on"] = "2021-01-01"
    return d


def indiv(name, bands=("ownership-of-shares-25-to-50-percent",), ceased=False):
    d = {"kind": "individual-person-with-significant-control", "name": name, "natures_of_control": list(bands),
         "notified_on": "2019-01-01", "ceased": ceased, "date_of_birth": {"month": 1, "year": 1970},
         "nationality": "Martian", "address": {"address_line_1": "SECRET ST"}, "links": {"self": f"/i/{name}"}}
    if ceased:
        d["ceased_on"] = "2022-02-02"
    return d


def reg(items):
    return {"items": items, "total_results": len(items), "active_count": sum(1 for i in items if not i.get("ceased")),
            "ceased_count": sum(1 for i in items if i.get("ceased"))}


def synth(registers, statements=None, exemptions=None):
    ov = {}
    for num, items in registers.items():
        ov[PSC.format(num)] = reg(items)
    for num, items in (statements or {}).items():
        ov[STM.format(num)] = {"items": items}
    for num, ex in (exemptions or {}).items():
        ov[EXM.format(num)] = {"exemptions": ex}
    fake = RealFixtureCH(ov)
    return fake, real_client(fake)


# ---------- pure helpers ----------

def test_ownership_band_highest_and_suffixes():
    m = control()
    assert m.OWNERSHIP_BANDS == ("25-to-50", "50-to-75", "75-to-100")
    assert m.ownership_band(["ownership-of-shares-25-to-50-percent"]) == "25-to-50"
    assert m.ownership_band(["ownership-of-shares-25-to-50-percent", "ownership-of-shares-75-to-100-percent"]) == "75-to-100"
    assert m.ownership_band(["ownership-of-shares-50-to-75-percent-as-trust"]) == "50-to-75"
    assert m.ownership_band(["ownership-of-shares-75-to-100-percent-as-firm"]) == "75-to-100"
    assert m.ownership_band(["ownership-of-shares-more-than-25-percent-registered-overseas-entity"]) == "25-plus"
    assert m.ownership_band(["significant-influence-or-control"]) is None
    assert m.ownership_band([]) is None
    assert m.ownership_band(["voting-rights-75-to-100-percent"]) is None


def test_voting_band():
    m = control()
    assert m.voting_band(["voting-rights-50-to-75-percent", "voting-rights-25-to-50-percent"]) == "50-to-75"
    assert m.voting_band(["voting-rights-25-to-50-percent-as-firm"]) == "25-to-50"
    assert m.voting_band(["ownership-of-shares-75-to-100-percent"]) is None


@pytest.mark.parametrize("raw,want", [
    ("individual-person-with-significant-control", "individual"),
    ("corporate-entity-person-with-significant-control", "corporate"),
    ("legal-person-person-with-significant-control", "legal_person"),
    ("super-secure-person-with-significant-control", "super_secure"),
    ("something-new", "other"),
    ("", "other"),
])
def test_psc_kind(raw, want):
    assert control().psc_kind(raw) == want


def test_active_pscs_ceased_by_either_marker():
    m = control()
    items = [{"name": "a"}, {"name": "b", "ceased_on": "2020-01-01"}, {"name": "c", "ceased": True},
             {"name": "d", "ceased": False}]
    act, ceased = m.active_pscs(items)
    assert [i["name"] for i in act] == ["a", "d"] and ceased == 2


def test_summarise_psc_corporate_and_privacy():
    m = control()
    s = m.summarise_psc(corp("ACME HOLD LTD", "01234567", ("ownership-of-shares-75-to-100-percent", "voting-rights-75-to-100-percent",
                        "right-to-appoint-and-remove-directors", "significant-influence-or-control")), False)
    assert s["name"] == "ACME HOLD LTD" and s["kind"] == "corporate"
    assert s["kind_raw"] == "corporate-entity-person-with-significant-control"
    assert s["ownership_band"] == "75-to-100" and s["voting_band"] == "75-to-100"
    assert s["appoints_directors"] is True and s["significant_influence"] is True
    assert s["notified_on"] == "2020-01-01"
    assert (s["registration_number"], s["legal_form"], s["country_registered"], s["place_registered"]) == \
        ("01234567", "Limited by shares", "England", "Companies House")
    blob = json.dumps(s)
    assert "SECRET" not in blob


def test_summarise_psc_individual_name_hidden_unless_asked():
    m = control()
    it = indiv("Zed Zebra")
    s = m.summarise_psc(it, False)
    assert s["name"] is None and s["kind"] == "individual" and s["ownership_band"] == "25-to-50"
    assert s["registration_number"] is None and s["legal_form"] is None
    assert s["appoints_directors"] is False and s["significant_influence"] is False
    s2 = m.summarise_psc(it, True)
    assert s2["name"] == "Zed Zebra"
    blob = json.dumps(s2)
    for bad in ("SECRET", "Martian", "1970", "date_of_birth", "nationality", "address"):
        assert bad not in blob


# ---------- real fixtures ----------

def test_real_04019196_influence_only():
    fake = RealFixtureCH()
    c = real_client(fake)
    r = control().control_register(c, "04019196")
    assert r["company"] == "04019196"
    assert r["active_count"] == 3 and len(r["active"]) == 3 and r["ceased_excluded"] == 1
    assert all(a["ownership_band"] is None and a["significant_influence"] and a["kind"] == "individual" for a in r["active"])
    assert all(a["name"] is None for a in r["active"])
    assert r["statements"] == [] and r["exemptions"] == [] and r["listed_exemption"] is False
    assert r["ultimate_owner"] is None
    assert r["ultimate_owner_chain"] == [] or r["ultimate_owner_chain"][-1]["stop_reason"] == "no majority corporate owner"
    assert r["source"] == "Companies House PSC register"
    assert r["requests_used"] == c.request_count >= 1


def test_real_07907551_band_and_ceased():
    c = real_client(RealFixtureCH())
    r = control().control_register(c, "07907551")
    assert r["active_count"] == 1 and r["ceased_excluded"] == 1
    a = r["active"][0]
    assert a["ownership_band"] == "25-to-50" and a["voting_band"] == "25-to-50"
    assert a["notified_on"]


def test_real_include_individuals_shows_names():
    fake = RealFixtureCH()
    c = real_client(fake)
    src = json.loads((REAL / "SC311560" / "psc.json").read_text())
    want = {i["name"] for i in src["items"] if not i.get("ceased")}
    r = control().control_register(c, "SC311560", include_individuals=True)
    assert {a["name"] for a in r["active"]} == want and r["active_count"] == len(want)
    r0 = control().control_register(real_client(RealFixtureCH()), "SC311560")
    assert all(a["name"] is None for a in r0["active"])


def test_ceased_never_listed():
    fake, c = synth({"11111111": [corp("LIVE CO", "22222222", ("ownership-of-shares-25-to-50-percent",)),
                                  corp("GONE CO", "33333333", ceased=True)]})
    r = control().control_register(c, "11111111")
    assert r["active_count"] == 1 and r["ceased_excluded"] == 1
    assert "GONE CO" not in json.dumps(r)


# ---------- statements and exemptions ----------

def test_statements_active_only_plain_english_and_fallback():
    stm = [{"statement": "psc-exists-but-not-identified", "notified_on": "2020-05-05"},
           {"statement": "some-new-code-here", "notified_on": "2020-06-06"},
           {"statement": "no-individual-or-entity-with-signficant-control", "notified_on": "2018-01-01", "ceased_on": "2019-01-01"}]
    fake, c = synth({"11111111": []}, statements={"11111111": stm})
    r = control().control_register(c, "11111111")
    assert [s["statement"] for s in r["statements"]] == ["psc-exists-but-not-identified", "some-new-code-here"]
    assert r["statements"][0]["notified_on"] == "2020-05-05"
    assert r["statements"][0]["text"] and r["statements"][0]["text"] != "psc-exists-but-not-identified"
    assert r["statements"][1]["text"] == "some new code here"
    assert r["listed_exemption"] is False


def test_statement_with_exempt_marks_listed():
    fake, c = synth({"11111111": []}, statements={"11111111": [{"statement": "psc-exempt-as-shares-admitted-on-market", "notified_on": "2020-05-05"}]})
    r = control().control_register(c, "11111111")
    assert r["listed_exemption"] is True


def test_ceased_exempt_statement_does_not_mark_listed():
    fake, c = synth({"11111111": []}, statements={"11111111": [
        {"statement": "psc-exempt-as-trading-on-regulated-market", "notified_on": "2020-05-05", "ceased_on": "2021-01-01"}]})
    r = control().control_register(c, "11111111")
    assert r["statements"] == [] and r["listed_exemption"] is False


def test_exemptions_object_listed():
    ex = {"psc_exempt_as_trading_on_regulated_market": {"exemption_type": "x", "items": []}}
    fake, c = synth({"11111111": []}, exemptions={"11111111": ex})
    r = control().control_register(c, "11111111")
    assert r["exemptions"] == ["psc_exempt_as_trading_on_regulated_market"]
    assert r["listed_exemption"] is True


@pytest.mark.parametrize("key", ["psc_exempt_as_shares_admitted_on_market", "psc_exempt_as_trading_on_uk_regulated_market",
                                 "psc_exempt_as_trading_on_eu_regulated_market", "disclosure_transparency_rules_chapter_five_applies"])
def test_each_listed_key(key):
    m = control()
    assert key in m.LISTED_EXEMPTION_KEYS
    fake, c = synth({"11111111": []}, exemptions={"11111111": {key: {}}})
    assert m.control_register(c, "11111111")["listed_exemption"] is True


def test_exemption_keys_only_present_values():
    ex = {"psc_exempt_as_trading_on_regulated_market": None, "disclosure_transparency_rules_chapter_five_applies": {"items": []}}
    fake, c = synth({"11111111": []}, exemptions={"11111111": ex})
    r = control().control_register(c, "11111111")
    assert r["exemptions"] == ["disclosure_transparency_rules_chapter_five_applies"]


# ---------- corporate PSCs and the chain ----------

def test_wholly_owned_note_and_one_hop_to_individual():
    fake, c = synth({
        "11111111": [corp("PARENT HOLD LTD", "22222222")],
        "22222222": [indiv("Top Person", ("ownership-of-shares-75-to-100-percent",))]})
    r = control().control_register(c, "11111111")
    assert r["active"][0]["name"] == "PARENT HOLD LTD" and r["active"][0]["kind"] == "corporate"
    assert "owned 75-100% by a company (PARENT HOLD LTD, 22222222): investors, if any, sit in that company" in r["notes"]
    ch = r["ultimate_owner_chain"]
    assert len(ch) >= 1
    e = ch[0]
    assert e["company"] == "11111111" and e["owner_name"] == "PARENT HOLD LTD" and e["owner_kind"] == "corporate"
    assert e["ownership_band"] == "75-to-100" and e["registration_number"] == "22222222" and e["followed"] is True
    assert ch[-1]["stop_reason"] == "no majority corporate owner"
    assert any(PSC.format("22222222") == __import__("urllib.parse", fromlist=["x"]).urlparse(u).path for u in fake.calls)
    assert r["requests_used"] == c.request_count


def test_no_wholly_owned_note_for_50_to_75():
    fake, c = synth({"11111111": [corp("PARENT HOLD LTD", "22222222", ("ownership-of-shares-50-to-75-percent",))],
                     "22222222": []})
    r = control().control_register(c, "11111111")
    assert not any("owned 75-100%" in n for n in r["notes"])
    assert r["ultimate_owner_chain"][0]["followed"] is True


def test_two_hop_chain():
    fake, c = synth({
        "11111111": [corp("MID LTD", "22222222")],
        "22222222": [corp("TOP LTD", "33333333", ("voting-rights-50-to-75-percent",))],
        "33333333": [indiv("Person", ("ownership-of-shares-25-to-50-percent",))]})
    r = control().control_register(c, "11111111")
    ch = r["ultimate_owner_chain"]
    assert [e["company"] for e in ch[:2]] == ["11111111", "22222222"]
    assert [e["owner_name"] for e in ch[:2]] == ["MID LTD", "TOP LTD"]
    assert all(e["followed"] for e in ch[:2])
    assert ch[-1]["stop_reason"] == "no majority corporate owner"


def test_chain_ends_at_company_with_no_pscs():
    fake, c = synth({"11111111": [corp("MID LTD", "22222222")], "22222222": []})
    r = control().control_register(c, "11111111")
    assert r["ultimate_owner_chain"][-1]["stop_reason"] == "no majority corporate owner"


def test_chain_stops_when_next_register_404():
    fake, c = synth({"11111111": [corp("MID LTD", "22222222")]})  # 22222222 has no register -> 404
    r = control().control_register(c, "11111111")
    assert r["ultimate_owner_chain"][-1]["stop_reason"] == "PSC register not available (404)"
    assert r["error"] is None if "error" in r else True


def test_number_normalisation_pads_and_uppercases():
    fake, c = synth({"11111111": [corp("MID LTD", " 123 4567 ")], "01234567": []})
    r = control().control_register(c, "11111111")
    assert r["ultimate_owner_chain"][0]["followed"] is True
    assert any(u.split("?")[0].endswith("/company/01234567/persons-with-significant-control") for u in fake.calls)
    fake, c = synth({"11111111": [corp("MID LTD", "sc123456")], "SC123456": []})
    control().control_register(c, "11111111")
    assert any(u.split("?")[0].endswith("/company/SC123456/persons-with-significant-control") for u in fake.calls)


def test_loop_protection():
    fake, c = synth({
        "11111111": [corp("B LTD", "22222222")],
        "22222222": [corp("A LTD", "11111111")]})
    r = control().control_register(c, "11111111")
    ch = r["ultimate_owner_chain"]
    assert ch[-1]["stop_reason"] == "loop" and ch[-1]["followed"] is False
    assert len(ch) <= 3
    assert c.request_count < 12


def test_self_owned_loop():
    fake, c = synth({"11111111": [corp("SELF LTD", "11111111")]})
    r = control().control_register(c, "11111111")
    assert r["ultimate_owner_chain"][-1]["stop_reason"] == "loop"


def test_non_uk_owner_not_followed():
    fake, c = synth({"11111111": [corp("FOREIGN GMBH", "HRB123", country="Germany", place_registered="Amtsgericht")]})
    r = control().control_register(c, "11111111")
    e = r["ultimate_owner_chain"][-1]
    assert e["followed"] is False and e["stop_reason"] == "owner registered outside the UK: cannot follow"
    assert e["owner_name"] == "FOREIGN GMBH"
    assert r["ultimate_owner"] is not None and "FOREIGN GMBH" in json.dumps(r["ultimate_owner"])
    assert not any("/company/HRB123" in u for u in fake.calls)


@pytest.mark.parametrize("country", ["Scotland", "Wales", "Northern Ireland", "United Kingdom", "UK", "Great Britain", "england"])
def test_uk_country_variants_followed(country):
    fake, c = synth({"11111111": [corp("MID LTD", "22222222", country=country, place_registered="Registry")], "22222222": []})
    r = control().control_register(c, "11111111")
    assert r["ultimate_owner_chain"][0]["followed"] is True


def test_uk_via_place_registered_only():
    fake, c = synth({"11111111": [corp("MID LTD", "22222222", country=None, place_registered="Companies House")], "22222222": []})
    assert control().control_register(c, "11111111")["ultimate_owner_chain"][0]["followed"] is True


def test_owner_without_registration_number():
    fake, c = synth({"11111111": [corp("NO NUMBER LTD", None)]})
    r = control().control_register(c, "11111111")
    e = r["ultimate_owner_chain"][-1]
    assert e["followed"] is False and e["stop_reason"] == "owner has no UK registration number"
    assert e["owner_name"] == "NO NUMBER LTD"


def test_minority_corporate_not_followed():
    fake, c = synth({"11111111": [corp("SMALL LTD", "22222222", ("ownership-of-shares-25-to-50-percent",))], "22222222": []})
    r = control().control_register(c, "11111111")
    assert not any(e["followed"] for e in r["ultimate_owner_chain"])
    assert not any("/company/22222222" in u for u in fake.calls)


def test_two_majority_corporates_not_followed():
    fake, c = synth({"11111111": [corp("A LTD", "22222222", ("ownership-of-shares-50-to-75-percent",)),
                                  corp("B LTD", "33333333", ("voting-rights-50-to-75-percent",))],
                     "22222222": [], "33333333": []})
    r = control().control_register(c, "11111111")
    assert not any(e["followed"] for e in r["ultimate_owner_chain"])


def test_legal_person_followed():
    fake, c = synth({"11111111": [corp("STATE BODY", "22222222", kind="legal-person-person-with-significant-control")], "22222222": []})
    r = control().control_register(c, "11111111")
    assert r["active"][0]["kind"] == "legal_person"
    assert r["ultimate_owner_chain"][0]["owner_kind"] == "legal_person" and r["ultimate_owner_chain"][0]["followed"]
    assert any("owned 75-100% by a company (STATE BODY, 22222222)" in n for n in r["notes"])


def test_max_hops_default_and_override():
    regs = {"10000001": [corp("L1", "10000002")], "10000002": [corp("L2", "10000003")],
            "10000003": [corp("L3", "10000004")], "10000004": [corp("L4", "10000005")],
            "10000005": [corp("L5", "10000006")], "10000006": []}
    fake, c = synth(regs)
    r = control().control_register(c, "10000001")
    ch = r["ultimate_owner_chain"]
    assert sum(1 for e in ch if e["followed"]) == 3 and ch[-1]["stop_reason"] == "max hops reached"
    assert r["ultimate_owner"] is not None
    fake, c = synth(regs)
    r = control().control_register(c, "10000001", max_hops=1)
    ch = r["ultimate_owner_chain"]
    assert sum(1 for e in ch if e["followed"]) == 1 and ch[-1]["stop_reason"] == "max hops reached"
    assert control().MAX_CHAIN_HOPS == 3 and control().MAX_CONTROL_REQUESTS == 12


def test_request_cap(monkeypatch):
    m = control()
    regs = {f"2000000{i}": [corp(f"L{i}", f"2000000{i+1}")] for i in range(1, 9)}
    regs["20000009"] = []
    fake, c = synth(regs)
    r = m.control_register(c, "20000001", max_hops=50)
    assert r["requests_used"] <= m.MAX_CONTROL_REQUESTS
    assert r["ultimate_owner_chain"][-1]["stop_reason"] in ("request cap reached", "max hops reached", "no majority corporate owner")
    # force a tiny cap: chain must stop with the cap reason
    monkeypatch.setattr(m, "MAX_CONTROL_REQUESTS", 4)
    fake, c = synth(regs)
    r = m.control_register(c, "20000001", max_hops=50)
    assert r["requests_used"] <= 4
    assert r["ultimate_owner_chain"][-1]["stop_reason"] == "request cap reached"


def test_requests_used_counts_only_this_call():
    fake, c = synth({"11111111": []})
    c.company("11111111") if False else None
    c.psc_list("11111111")
    before = c.request_count
    r = control().control_register(c, "11111111")
    assert r["requests_used"] == c.request_count - before


# ---------- corporate_owners (stage 3) ----------

def test_corporate_owners_shape():
    m = control()
    fake, c = synth({"11111111": [
        corp("BIG HOLD LTD", "22222222", ("ownership-of-shares-50-to-75-percent",)),
        corp("INFLUENCE ONLY LTD", "33333333", ("significant-influence-or-control",)),
        corp("OLD HOLD LTD", "44444444", ceased=True),
        corp("VOTE LTD", "55555555", ("voting-rights-25-to-50-percent",), kind="legal-person-person-with-significant-control"),
        indiv("Person A"), indiv("Person B", ("voting-rights-25-to-50-percent",))]})
    r = m.corporate_owners(c, "11111111")
    assert {o["name"] for o in r["owners"]} == {"BIG HOLD LTD", "VOTE LTD"}
    assert r["individual_psc_count"] == 2
    assert r["source"] == "psc_register" and r["note"] == m.PSC_NOTE and r["error"] is None
    assert m.PSC_NOTE == ("From the PSC register, not a shareholder list: it shows only owners of 25% or more, "
                          "as bands, never share counts.")
    big = [o for o in r["owners"] if o["name"] == "BIG HOLD LTD"][0]
    assert big["ownership_band"] == "50-to-75" and big["registration_number"] == "22222222"
    assert "Person A" not in json.dumps(r)


def test_corporate_owners_real_individuals_only():
    r = control().corporate_owners(real_client(RealFixtureCH()), "07907551")
    assert r["owners"] == [] and r["individual_psc_count"] == 1 and r["error"] is None


def test_corporate_owners_catches_error():
    fake = RealFixtureCH()
    r = control().corporate_owners(real_client(fake), "99999999")
    assert r["owners"] == [] and r["error"]
    assert r["source"] == "psc_register"
