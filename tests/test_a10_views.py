"""a10: wording, dates, peers grammar, large-holder note, contacts tab."""
import pytest
from ch_investors import analysis
from ch_investors.analysis import pct_round, pct_text, _peers, FIT_RULE
from ch_investors.views import contacts_table


def test_pct_round_rounds_once():
    assert pct_text(0.0049999996) == "<0.01%"
    assert pct_text(1.0049999) == "1.00%"
    assert pct_text(0.005) == "0.01%"


def test_peers_grammar():
    assert _peers(1) == "1 peer" and _peers(2) == "2 peers"


def test_fit_rule_has_no_float_example():
    assert "25.0000001" not in FIT_RULE and "capped at Medium" in FIT_RULE


def test_months_validate_real_dates():
    for bad in ("2026-02-31", "2026-00-10", "2026-13-01", "2026-01-32", "x"):
        assert analysis._ym(bad) is None
    assert analysis._ym("2026-02") is not None  # a run date with no day


def test_list_age_in_months_not_years():
    assert analysis._months_between("2024-12-31", {"generated": "2026-01-01"}) == 12
    assert analysis._months_between("2024-01-01", {"generated": "2026-01-01"}) == 24
    assert analysis._months_between("2024-01-01", {"generated": "2026-01"}) is not None


def _res(contacts, investors=()):
    return {"contacts": contacts, "investors": [{"investor": n} for n in investors]}


def test_contacts_tab_rank_other_domain_and_no_email():
    c = [{"investor": "ACME LTD", "website": "https://acme.example", "status": "found", "note": "",
          "emails": [{"email": "jane@acme.example", "kind": "named", "same_domain": True, "source_url": "https://acme.example/c"},
                     {"email": "info@third.example", "kind": "generic", "same_domain": False, "source_url": "https://acme.example/c"}]},
         {"investor": "BETA LTD", "website": "https://beta.example", "status": "found", "emails": []}]
    t = contacts_table(_res(c, ["Other", "ACME LTD", "BETA LTD"]))
    h = [x.header for x in t.cols]
    rows = [dict(zip(h, r)) for r in t.rows]
    assert h[0] == "Rank" and rows[0]["Rank"] == 2 and rows[1]["Rank"] == 3
    assert rows[0]["Best email"] == "jane@acme.example"  # same domain beats generic on another domain
    assert "info@third.example (generic, other domain)" in rows[0]["Other emails (kind, domain)"]
    assert rows[1]["Best email"] == "no email published" and rows[1]["Note"].startswith("No email published")
    t2 = contacts_table(_res([{**c[0], "emails": [c[0]["emails"][1]]}], ["ACME LTD"]))
    assert "other domain" in dict(zip(h, t2.rows[0]))["Email type"]


def test_dates_one_format():
    from ch_investors.export import FMT
    assert FMT["date"] == "d mmm yyyy"


def _flags(d, gen):
    from test_v05 import _run
    return " ".join(analysis.peer_quality(_run(generated=gen, list_filed={"1": d, "2": "2026-11-01"}))[0]["flags"])


def _age(flags):
    import re
    m = re.search(r"list is (\d+) months old", flags)
    return int(m.group(1)) if m else None


def test_age_flag_is_in_months_and_starts_at_eighteen():
    assert _age(_flags("2024-12-05", "2026-12-05")) == 24
    assert _age(_flags("2024-12-31", "2026-01-01")) is None   # 12 months
    assert _age(_flags("2025-01-06", "2026-12-05")) == 22
    assert _age(_flags("2024-12-06", "2026-12-05")) == 23
    assert _age(_flags("2025-06-05", "2026-12-05")) == 18 and _age(_flags("2025-06-06", "2026-12-05")) is None
    assert "years old" not in _flags("2020-01-01", "2026-12-05") and _age(_flags("2020-01-01", "2026-12-05")) == 83


def test_pct_round_direct_and_ym_month_13():
    assert pct_round(0.0049999996) == 0.0
    assert pct_round(1.0049999) == 1.0 and pct_round(1.005) == 1.01
    assert analysis._ym("2026-13") is None and analysis._ym("2026-00") is None


def test_site_deadline_is_bounded():
    import time
    from ch_investors import contacts
    f = contacts._Fetcher(None, None, lambda s: None, "x.example")
    assert 0 < f.deadline - time.monotonic() <= contacts.SITE_SECONDS


def test_isolate_bidi_characters_rejected_in_links():
    from ch_investors.contacts import _http
    assert _http("https://acme.example/a") and _http("https://acme.example/a\u2066b") is None and _http("https://acme.example/a\u202eb") is None


def test_contacts_tab_best_email_not_file_order():
    other = {"email": "info@third.example", "kind": "generic", "same_domain": False, "source_url": "https://a.example/c"}
    own = {"email": "jane@a.example", "kind": "named", "same_domain": True, "source_url": "https://a.example/c"}
    t = contacts_table({"contacts": [{"investor": "A LTD", "status": "found", "emails": [other, own]}]})
    h = [c.header for c in t.cols]
    assert dict(zip(h, t.rows[0]))["Best email"] == "jane@a.example"


def test_peer_flags_wording_says_above():
    s = str(analysis._TAB_PHRASES)
    assert "Peer flags above" in s and "Peer flags below" not in s
