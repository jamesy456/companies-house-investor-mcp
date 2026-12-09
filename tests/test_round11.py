"""Round 11 fixes (a9)."""
import asyncio
import datetime
import json

import pytest

from ch_investors import analysis, server
from ch_investors.analysis import (fit_score, pct_round, pct_text, pretty, recent_activity, scorecard, summary_markdown, top_activity, _months_between)
from ch_investors.views import build_tables, holdings_table, investors_table
from test_drafts import inv, res
from test_v05 import _ci, _ra_run, _rd, _ria, _run


# -- 5 casing
def test_small_words_stay_lower_case_inside_a_name():
    assert pretty("RUBIES IN THE RUBBLE LIMITED") == "Rubies in the Rubble Limited"
    assert pretty("BANK OF SCOTLAND PLC") == "Bank of Scotland PLC" or pretty("BANK OF SCOTLAND PLC").startswith("Bank of Scotland")
    assert pretty("THE GRAPE LIMITED") == "The Grape Limited"  # first word keeps its capital
    assert pretty("IN GOOD COMPANY LTD").startswith("In Good")
    assert pretty("BREWDOG PLC") == "Brewdog PLC" or pretty("BREWDOG PLC").startswith("Brewdog")  # filed as one word: cannot be known


# -- 10 months
def test_months_between_unknown_not_zero():
    r = {"generated": "2026-12-05"}
    assert _months_between("2027-01-01", r) is None  # future
    assert _months_between("garbage", r) is None and _months_between("2024-13-01", r) is None and _months_between("2024-00-01", r) is None and _months_between("2026-01-01", {}) is None
    assert _months_between("2026-12-05", r) == 0 and _months_between("2026-12-06", r) is None


def test_future_filing_gets_no_recency_points():
    sc = {"kind": analysis.KIND_INVESTOR, "type": "company", "peers_held": 3, "last_filing": "2030-01-01", "largest_pct": 10.0, "_holdings": []}
    out = fit_score(sc, {"generated": "2026-12-05"}, None)
    assert "latest filing date unknown: 0 of 20" in out["why"]
    ok = fit_score({**sc, "last_filing": "2026-11-01"}, {"generated": "2026-12-05"}, None)
    assert out["score"] < ok["score"]


def test_peer_with_future_list_date_is_not_stale_and_is_flagged_unknown():
    r = _run(generated="2026-12-05", list_filed={"1": "2030-01-01", "2": "2025-02-01"})
    q = {x["number"]: x for x in analysis.peer_quality(r)}
    assert any("unreadable or after the run date" in f for f in q["1"]["flags"])
    assert not any("months old" in f for f in q["1"]["flags"])
    assert "Huel" not in " ".join(c for c in analysis.summary(r)["checks"] if "months old" in c)


# -- 11 rounding
@pytest.mark.parametrize("p,txt", [(1.005, "1.01%"), (0.285, "0.29%"), (25.005, "25.01%"), (0.995, "1.00%"), (1.004999, "1.00%")])
def test_percent_rounds_half_up_once(p, txt):
    assert pct_text(p) == txt


def test_fit_compare_matches_printed_value_at_half_boundaries():
    base = {"kind": analysis.KIND_INVESTOR, "type": "company", "peers_held": 2, "last_filing": "2026-11-01", "_holdings": []}
    r = {"generated": "2026-12-05"}
    below = fit_score({**base, "largest_pct": 0.995}, r, None)  # prints 1.00%, so the 1% to 25% band
    assert "largest stake 1.00%: 20 of 20" in below["why"]
    top = fit_score({**base, "largest_pct": 25.004}, r, None)
    assert "largest stake 25.00%: 20 of 20" in top["why"]
    over = fit_score({**base, "largest_pct": 25.005}, r, None)  # prints 25.01%, over 25
    assert "largest stake 25.01%: 12 of 20" in over["why"]
    assert pct_round(25.005) == 25.01 and pct_round(0.285) == 0.29


def test_pct_text_rejects_nan_inf_bool():
    assert pct_text(float("nan")) == "" and pct_text(float("inf")) == "" and pct_text(True) == ""


# -- 13 dedup
def test_unopened_same_day_filing_with_other_tx_is_kept():
    ra = recent_activity(_ra_run(**{"1": _ria([_rd("2026-07-01", tx="a")], filings=[{"tx": "a", "date": "2026-07-01", "filed": "2026-07-02", "link": None},
                                                                                  {"tx": "b", "date": "2026-07-01", "filed": "2026-07-03", "link": None}])}))
    assert len(ra["items"]) == 2 and sorted(i["kind"] for i in ra["items"]).count(analysis.K_UNOPENED) == 1


def test_same_tx_is_still_deduplicated_even_with_a_different_date():
    ra = recent_activity(_ra_run(**{"1": _ria([_rd("2026-07-01", tx="a")], filings=[{"tx": "a", "date": "2026-07-09", "filed": "2026-07-10", "link": None}])}))
    assert len(ra["items"]) == 1


# -- 14
def test_pct_map_ignores_nan_and_inf():
    got = analysis._pct_map({"holdings": [{"number": "1", "percent_of_shares": float("nan")}, {"number": "2", "percent_of_shares": float("inf")}, {"number": "3", "percent_of_shares": 4.0}]})
    assert got == {"3": 4.0}


# -- 12 MCP strictness
@pytest.mark.parametrize("tool", ["rank_investors", "export_ranked_investors"])
@pytest.mark.parametrize("bad", [True, False, "2", 2.0, 2.5, None, 0, -1, 101, [2], {"a": 1}])
def test_mcp_bad_co_min_shared_is_a_json_error_and_nothing_runs(tool, bad, monkeypatch):
    class Boom:
        def rank_investors(self, *a, **k):
            raise AssertionError("must not run")
    monkeypatch.setattr(server, "_svc", Boom())
    out = asyncio.run(server.mcp.call_tool(tool, {"peer_companies": ["10000001"], "co_min_shared": bad}))
    text = json.dumps(out, default=str)
    assert "co_min_shared must be a whole number from 1 to 100" in text


def test_mcp_accepts_a_real_int(monkeypatch):
    seen = []

    class Fake:
        def rank_investors(self, *a, **kw):
            seen.append(kw["co_min_shared"])
            return {"investors": [], "peers": [], "generated": "2026-12-05"}
    monkeypatch.setattr(server, "_svc", Fake())
    asyncio.run(server.mcp.call_tool("rank_investors", {"peer_companies": ["10000001"], "co_min_shared": 3}))
    assert seen == [3]


# -- 6 one peer cap
def _one_peer_run():
    return res(inv("ALPHA LP", ["1"], pct=10.0, filed="2026-11-01"), inv("BETA LP", ["2"], pct=10.0, filed="2026-11-01"))


def _one_peer_run_with_issue():
    r = _one_peer_run()
    r["share_issues"] = {"1": {"rounds": [_rd("2026-11-01", tx="a")]}, "2": {"rounds": [_rd("2026-11-02", tx="b")]}}
    return r


def test_capped_fit_says_so_everywhere():
    r = _one_peer_run_with_issue()
    sc = scorecard(r)
    assert all(s["fit_capped"] and s["fit_label"] == "Medium" for s in sc)
    assert "capped at Medium because only 1 peer" in sc[0]["fit_why"]
    md = summary_markdown(r, tabs=False)
    assert f"Fit score {sc[0]['fit_score']} (Medium, capped because only 1 peer)." in md
    assert "Every investor here holds only one of your peers" in md
    t = investors_table(r, sc, True)
    i = [c.header for c in t.cols].index("Fit")
    assert t.rows[0][i] == "Medium (capped: only 1 peer, so it cannot be High)"


def test_not_capped_when_two_peers_and_no_plain_statement():
    r = res(inv("ALPHA LP", ["1", "2", "3"], filed="2026-11-01"), inv("BETA LP", ["2"], filed="2026-11-01"))
    sc = scorecard(r)
    a = next(s for s in sc if s["investor"] == "ALPHA LP")
    assert not a["fit_capped"] and "capped" not in a["fit_why"]
    assert "Every investor here holds only one" not in summary_markdown(r, tabs=False)


def test_low_one_peer_score_is_not_called_capped():
    r = res(inv("OLD LP", ["1"], pct=60.0, filed="2015-01-01"))
    s = scorecard(r)[0]
    assert s["fit_label"] == "Low" and not s["fit_capped"]


# -- 1 and 15 no tabs
def _flagged_run():
    r = _run(generated="2026-12-05", peer_profiles={"1": {"status": "dissolved"}, "2": {"status": "active", "type": "plc"}},
             investors=[_ci("A LP", ["1", "2"])], investors_total=1, share_issues={}, list_notes={"1": "odd"})
    r["peers_with_shareholder_list"] = 2
    return r


def test_summary_without_tabs_never_mentions_a_tab_and_inlines_flags():
    md = summary_markdown(_flagged_run(), tabs=False)
    assert "tab" not in md.lower().replace("table", "")
    assert "## Peer flags" in md and "company status is dissolved" in md


def test_summary_with_tabs_keeps_the_pointers():
    md = summary_markdown(_flagged_run(), tabs=True)
    assert "Peers tab" in md and "## Peer flags" not in md


# -- 7
def test_no_empty_co_investors_tab():
    r = _run(investors=[_ci("A LP", ["1"]), _ci("B LP", ["2"])], investors_total=2, share_issues={})
    assert "Co-investors" not in [t.name for t in build_tables(r)]
    r2 = _run(investors=[_ci("A LP", ["1", "2"]), _ci("B LP", ["1", "2"])], investors_total=2, share_issues={})
    assert "Co-investors" in [t.name for t in build_tables(r2)]


# -- 8 close match
def test_close_match_not_tagged_but_approximate_is():
    from ch_investors.cli import format_table
    r = {"peers_with_shareholder_list": 0, "peers_considered": 3, "peers_without_list": [], "investors": [], "flags": {}, "sole_holders": [], "caveats": [], "peers": [{"number": "1", "name": "A LTD", "match": "close"}, {"number": "2", "name": "B LTD", "match": "approximate"}, {"number": "3", "name": "C", "match": "exact"}]}
    out = format_table(r)
    assert "close name match" not in out and "[approximate name match, check]" in out


# -- 9 recent top order
def _item(num, kind, date):
    return {"number": num, "company": "C" + num, "date": date, "filed": date, "kind": kind, "shares": None, "price_gbp": None, "cash_total_gbp": None}


def test_top_activity_puts_priced_first_and_big_peers_last():
    items = [_item("1", analysis.K_FACE, "2026-12-01"), _item("2", analysis.K_UNOPENED, "2026-11-30"), _item("3", analysis.K_PRICED, "2026-06-01"),
             _item("4", analysis.K_PRICED, "2026-11-01"), _item("5", analysis.K_NONCASH, "2026-10-01"), _item("6", analysis.K_PRICED, "2026-12-02")]
    r = _run(peers=[{"number": str(n), "name": f"P{n}"} for n in range(1, 7)], peer_profiles={"6": {"status": "active", "type": "plc"}})
    got = [i["number"] for i in top_activity({"items": items}, r, 5)]
    assert got == ["4", "3", "5", "2", "1"]  # priced newest first, then non-cash, unread, face value; the listed company is last overall and cut
    assert top_activity(None, r) == []


# -- 3 late price
def test_late_issue_value_is_text_only(tmp_path):
    from ch_investors.service import InvestorService  # noqa: F401
    r = res(inv("ALPHA LP", ["1"], filed="2026-11-01"))
    r["investors"][0]["holdings"][0].update({"price_basis": "£1.00 a share (issue is well after the shareholder list, so the holding may have changed; no value shown (about £10 at that price))"})
    s = scorecard(r)[0]
    assert s["indicative_value_gbp"] is None and s["late_round"] == 1 and s["values_known"] == 0


# -- 2 name as read
def test_scan_name_flagged_in_summary_families_and_header():
    r = res(inv("TSG7 AIV IJ", ["1"], method="ocr"), inv("TSG7 AIV II", ["2"], method="ocr"), inv("PLAIN LP", ["3"]))
    r["fund_families"] = [{"family": "TSG7", "key": "TSG7", "members": ["TSG7 AIV IJ", "TSG7 AIV II"], "member_keys": ["TSG7 AIV IJ", "TSG7 AIV II"], "member_count": 2,
                           "companies": [], "combined_pct": 20.0, "unknown_stakes": 0, "over_100": False}]
    md = summary_markdown(r, tabs=False)
    assert md.count("name read from a scan, check spelling") == 2
    assert "Name read from a scan, so check the spelling." in md
    assert "Name as read" in [c.header for c in holdings_table(r).cols]
    plain = res(inv("PLAIN LP", ["3"]))
    assert "read from a scan" not in summary_markdown(plain, tabs=False)


# -- 16 paging boundary
def test_paging_cutoff_boundary_at_a_page_edge():
    import datetime as dt
    from ch_investors.allotments import _list_sh01
    from test_v05 import _PagedClient, _sh01
    today = dt.date(2026, 12, 5)
    lf = lambda n, t: None  # noqa: E731
    recent = [_sh01(f"s{i}", "2026-11-01", f"2026-10-{i % 28 + 1:02d}", cap=str(i)) for i in range(99)]
    # the last item of a full page sits exactly on the 365-day cutoff: it is in, so the next page must be read
    on = _sh01("edge", "2025-12-05", "2025-12-05", cap="777")
    older = _sh01("older", "2025-12-04", "2025-12-04", cap="888")
    c = _PagedClient(recent + [on, older])
    _, rec = _list_sh01(c, "1", lf, today=today)
    assert c.calls == [(100, 0), (100, 100)] and "edge" in [r["tx"] for r in rec] and "older" not in [r["tx"] for r in rec]
    # one day past the cutoff at the page edge: out, and nothing more is read
    c2 = _PagedClient(recent + [older, _sh01("older2", "2025-12-03", "2025-12-03", cap="999")])
    _, rec2 = _list_sh01(c2, "1", lf, today=today)
    assert c2.calls == [(100, 0)] and "older" not in [r["tx"] for r in rec2]


def test_tiny_stake_prints_less_than_and_24_months_reads_in_months():
    sc = {"kind": analysis.KIND_INVESTOR, "type": "company", "peers_held": 2, "last_filing": "2026-11-01", "largest_pct": 0.001, "_holdings": []}
    assert "largest stake <0.01%: 8 of 20" in fit_score(sc, {"generated": "2026-12-05"}, None)["why"]
    flags = lambda d: " ".join(analysis.peer_quality(_run(generated="2026-12-05", list_filed={"1": d, "2": "2026-11-01"}))[0]["flags"])  # noqa: E731
    assert "23 months old" in flags("2025-01-05") and "22 months old" in flags("2025-01-06") and "24 months old" in flags("2024-12-05") and "years old" not in flags("2024-12-05")
