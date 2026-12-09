"""Stage B (answer quality): holders.classify_holder / holders.present / tool descriptions. Imports inside tests."""
import asyncio
import json

import pytest

from test_v07_history import Server, item, NUM, CS_UP, install_extract, make_service, fixed_today  # noqa: F401


def H(name, shares, cls="ORDINARY"):
    return {"name": name, "shares": shares, "share_class": cls}


def result(rows, total=None, **kw):
    total = sum(r["shares"] for r in rows) if total is None else total
    r = {"company": NUM, "holdings": rows, "total_shares": total, "source_form": "CS01", "source_type": "CS01",
         "made_up_date": "2023-05-12", "filed": "2023-05-20", "link": "https://find-and-update.company-information.service.gov.uk/x",
         "method": "text", "newer_unreadable": []}
    r.update(kw)
    return r


MIXED = [H("ACME HOLDINGS LIMITED", 400), H("GREEN VENTURE CAPITAL TRUST PLC", 200), H("JANE SMITH", 100),
         H("JOHN DOE", 100), H("SHARE NOMINEES LIMITED", 100), H("STAFF EMPLOYEE BENEFIT TRUST", 100)]


# ---- B2 classification
@pytest.mark.parametrize("name,expected", [
    ("ACME WIDGETS LIMITED", "company"), ("Acme Widgets Ltd", "company"), ("BIG BANK PLC", "company"),
    ("SMITH & CO LLP", "company"), ("JANE ELIZABETH SMITH", "individual"), ("MR JOHN DOE", "individual"),
    ("GREEN VCT PLC", "fund"), ("NORTHERN GROWTH FUND LP", "fund"), ("ALPHA CAPITAL PARTNERS LLP", "fund"),
    ("CROWD NOMINEES LIMITED", "nominee"), ("INVESTOR PLATFORM NOMINEES LTD", "nominee"),
    ("ACME EMPLOYEE BENEFIT TRUST", "employee_trust"), ("ACME EMPLOYEE SHARE OPTION TRUST", "employee_trust"),
])
def test_classify_holder(name, expected):
    from ch_investors.holders import classify_holder
    assert classify_holder(name) == expected


def test_classify_is_case_insensitive_and_word_bounded():
    from ch_investors.holders import classify_holder
    assert classify_holder("acme limited") == "company"
    assert classify_holder("PLUMMER") == "individual"      # contains PLC-like letters, not the word
    assert classify_holder("FUNDERBURK SMITH") == "individual"


def test_link_company_number_exact_match_only():
    from ch_investors.holders import link_company_number
    rows = [{"name": "ACME HOLDINGS LIMITED", "holder_type": "company"}, {"name": "OTHER CO LTD", "holder_type": "company"},
            {"name": "JANE SMITH", "holder_type": "individual"}]
    seen = []

    def search(q):
        seen.append(q)
        if q.startswith("ACME"):
            return [{"company_number": "01234567", "title": "Acme Holdings Ltd", "date_of_creation": "2010-01-01"}]
        return [{"company_number": "09999999", "title": "OTHER COMPANY LIMITED"}]
    out = link_company_number(rows, search)
    assert out[0]["company_number"] == "01234567"
    assert "company_number" not in out[1] and "company_number" not in out[2]
    assert "JANE SMITH" not in seen                      # individuals are never searched


def test_link_company_number_survives_search_errors():
    from ch_investors.holders import link_company_number

    def boom(q):
        raise RuntimeError("down")
    out = link_company_number([{"name": "X LIMITED", "holder_type": "company"}], boom)
    assert "company_number" not in out[0]


# ---- B3 percentages and share class
def test_pct_of_total_and_share_class():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 750, "A"), H("B LIMITED", 250, "B")], total=1000))
    by = {h["name"]: h for h in out["holders"]}
    assert by["A LIMITED"]["pct"] == 75.0 and by["A LIMITED"]["share_class"] == "A"
    assert by["B LIMITED"]["pct"] == 25.0


def test_pct_of_class_uses_class_totals():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 50, "A"), H("B LIMITED", 100, "B")], total=1000, class_totals={"A": 200, "B": 800}))
    by = {h["name"]: h for h in out["holders"]}
    assert by["A LIMITED"]["pct_of_class"] == 25.0 and by["B LIMITED"]["pct_of_class"] == 12.5


def test_pct_is_none_without_total():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 5)], total=0))
    assert out["holders"][0]["pct"] is None


def test_pct_rounded_two_places():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 1)], total=3))
    assert out["holders"][0]["pct"] == 33.33


def test_rows_sorted_by_shares_desc():
    from ch_investors.holders import present
    out = present(result([H("S LTD", 1), H("L LTD", 9), H("M LTD", 5)]))
    assert [h["shares"] for h in out["holders"]] == [9, 5, 1]


# ---- B7 verdict, provenance, empty states
def test_verdict_first_key_and_counts():
    from ch_investors.holders import present
    out = present(result(MIXED))
    assert next(iter(out)) == "verdict"
    v = out["verdict"]
    assert "2 corporate" in v and "2 individuals" in v and "2023-05-12" in v and v.count(".") <= 1


def test_verdict_omits_zero_counts_and_singulars():
    from ch_investors.holders import present
    out = present(result([H("JANE SMITH", 1), H("ACME LIMITED", 9)]))
    assert "1 corporate holder" in out["verdict"] and "1 individual" in out["verdict"]
    assert "nominee" not in out["verdict"]


def test_row_provenance_and_basis_full():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 5)]))
    p = out["holders"][0]["provenance"]
    assert p["form"] == "CS01" and p["date"] == "2023-05-12" and p["link"].startswith("https://") and p["basis"] == "full"
    assert out["basis"] == "full" and out["as_of"] == "2023-05-12"


def test_basis_reconstructed_carries_note_and_verdict():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 5)], basis="reconstructed", as_of="2024-01-02"))
    assert out["basis"] == "reconstructed" and out["as_of"] == "2024-01-02"
    assert "reconstructed as of 2024-01-02" in json.dumps(out)
    assert out["holders"][0]["provenance"]["basis"] == "reconstructed"


def test_basis_fallback_when_only_psc():
    from ch_investors.holders import present
    out = present(result([], psc_control=[{"evidence": "psc_control", "name": "PARENT LTD", "kind": "corporate"}]))
    assert out["basis"] == "fallback" and out["holders"] == []


def test_empty_state_no_list_found():
    from ch_investors.holders import present
    out = present(result([], total=None))
    assert out["empty_state"] == "no_list_found" and out["holders"] == []


def test_empty_state_list_unreadable():
    from ch_investors.holders import present
    out = present(result([], newer_unreadable=[{"date": "2024-01-01", "type": "CS01", "transaction_id": "T", "reason": "unreadable"}]))
    assert out["empty_state"] == "list_unreadable"


def test_empty_state_all_individuals():
    from ch_investors.holders import present
    out = present(result([H("JANE SMITH", 5), H("JOHN DOE", 5)]), holder_types=["company", "fund"])
    assert out["empty_state"] == "all_individuals" and out["holders"] == [] and out["filtered_out"] == 2


def test_empty_states_are_three_distinct_values_and_none_when_rows():
    from ch_investors.holders import present
    assert present(result([H("A LIMITED", 5)]))["empty_state"] is None
    states = {present(result([]))["empty_state"],
              present(result([], newer_unreadable=[{"reason": "unreadable", "date": "2024-01-01"}]))["empty_state"],
              present(result([H("JANE SMITH", 5)]), holder_types=["company"])["empty_state"]}
    assert states == {"no_list_found", "list_unreadable", "all_individuals"}


# ---- B2 filter
def test_holder_types_filter_companies_and_funds():
    from ch_investors.holders import present
    out = present(result(MIXED), holder_types=["company", "fund"])
    assert {h["name"] for h in out["holders"]} == {"ACME HOLDINGS LIMITED", "GREEN VENTURE CAPITAL TRUST PLC"}
    assert out["filtered_out"] == 4


def test_holder_types_pct_still_of_total():
    from ch_investors.holders import present
    out = present(result(MIXED), holder_types=["fund"])
    assert out["holders"][0]["pct"] == pytest.approx(200 / 1000 * 100)


def test_present_does_not_mutate_input():
    from ch_investors.holders import present
    r = result(MIXED)
    before = json.dumps(r, sort_keys=True)
    present(r, holder_types=["company"])
    assert json.dumps(r, sort_keys=True) == before


def test_passthrough_keys_survive():
    from ch_investors.holders import present
    out = present(result([H("A LIMITED", 5)], note="n1", situation={"code": "list_found"}))
    assert out["note"] == "n1" and out["situation"]["code"] == "list_found"


# ---- B7 cap and size
def big(n=200):
    return result([H(f"HOLDER NUMBER {i} LIMITED" if i % 2 else f"PERSON NUMBER {i} SMITH", 1000 - i) for i in range(n)])


def test_row_cap_and_tail_summary():
    from ch_investors.holders import present
    r = big()
    out = present(r, max_rows=50)
    assert len(out["holders"]) == 50 and out["total_rows"] == 200 and out["shown_rows"] == 50
    t = out["tail_summary"]
    assert t["count"] == 150 and t["shares"] == sum(h["shares"] for h in r["holdings"][50:])
    assert sum(t["holder_types"].values()) == 150


def test_no_tail_summary_when_under_cap():
    from ch_investors.holders import present
    assert present(result([H("A LIMITED", 5)]))["tail_summary"] is None


def test_default_cap_is_50():
    from ch_investors.holders import present
    assert len(present(big())["holders"]) == 50


def test_200_holder_response_under_6k_tokens():
    from ch_investors.holders import present
    assert len(json.dumps(present(big()))) < 24000


def test_low_confidence_flag_on_ocr_artifacts():
    from ch_investors.holders import present
    out = present(result([H("J0HN SM1TH", 5), H("JANE SMITH", 5)], method="ocr"))
    by = {h["name"]: h for h in out["holders"]}
    assert by["J0HN SM1TH"]["low_confidence"] is True
    assert not by["JANE SMITH"].get("low_confidence")
    assert out["low_confidence_count"] == 1


def test_no_low_confidence_for_text_method():
    from ch_investors.holders import present
    out = present(result([H("J0HN SM1TH", 5)], method="text"))
    assert not out["holders"][0].get("low_confidence") and out["low_confidence_count"] == 0


# ---- end to end through the service
def test_end_to_end_service_then_present(monkeypatch):
    from ch_investors.holders import present
    srv = Server([item("A", "CS01", "2026-03-01", CS_UP)])
    install_extract(monkeypatch, {"A": [("ACME LIMITED", 60), ("JANE SMITH", 40)]})
    raw = make_service(srv.client()).shareholders(NUM)
    out = present(raw)
    assert next(iter(out)) == "verdict"
    by = {h["name"]: h for h in out["holders"]}
    assert by["ACME LIMITED"]["holder_type"] == "company" and by["ACME LIMITED"]["pct"] == 60.0
    assert by["JANE SMITH"]["holder_type"] == "individual"
    assert by["ACME LIMITED"]["provenance"]["form"] == "CS01"


def test_end_to_end_no_list(monkeypatch):
    from ch_investors.holders import present
    srv = Server([item("A", "CS01", "2026-03-01", "confirmation-statement-with-no-updates")])
    install_extract(monkeypatch, {})
    out = present(make_service(srv.client()).shareholders(NUM))
    assert out["empty_state"] == "no_list_found"


# ---- B8 tool descriptions
def test_every_tool_description_has_when_cannot_next():
    from ch_investors import server
    tools = asyncio.run(server.mcp.list_tools())
    assert tools
    names = {t.name for t in tools}
    for t in tools:
        d = t.description or ""
        assert "use when" in d.lower(), f"{t.name}: missing 'Use when'"
        assert "cannot answer" in d.lower(), f"{t.name}: missing 'Cannot answer'"
        assert "next:" in d.lower(), f"{t.name}: missing 'Next:'"
        nxt = d.lower().split("next:")[1]
        assert any(n in nxt for n in names) or "none" in nxt, f"{t.name}: Next names no tool"


def test_get_shareholders_tool_accepts_holder_types():
    from ch_investors import server
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "holder_types" in tools["get_shareholders"].inputSchema["properties"]
