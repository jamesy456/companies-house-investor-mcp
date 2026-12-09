"""a12: round 14 fixes (security hardening, layout and matcher follow-ups)."""
import threading
import time

import httpx
import pytest

from ch_investors import analysis, contacts
from ch_investors.allotments import _list_sh01
from ch_investors.analysis import fit_score, pct_round, pct_text, pretty, summary
from ch_investors.contacts import (SiteError, _on_domain, _public_ip, clean_website, duplicate_rows, find_site, match_contacts, parse_page, sanitise_contacts)
from ch_investors.drafts import _ask_sentence, _first_name, build_drafts
from ch_investors.views import contacts_table, families_table, intros_table
from test_a11 import OK, NOSLEEP, _client, _fit, _invs, _row  # noqa: F401
from test_drafts import contact, em, inv, res  # noqa: F401
from test_v05 import ranked, v5, svc5, cli_env  # noqa: F401  (fixtures)


# 1 no connection is reused and every request asks the server to close it
def test_every_request_carries_connection_close_and_no_pool_is_kept():
    seen = []

    class Rec(httpx.BaseTransport):
        def handle_request(self, request):
            seen.append(dict(request.headers))
            return httpx.Response(200, content=b"ok")

        def close(self):
            pass

    t = contacts._PinnedTransport(OK, inner=Rec())
    c = httpx.Client(transport=t)
    c.get("http://acme.example/")
    assert seen and seen[0].get("connection") == "close" and seen[0].get("host") == "acme.example"
    t2 = contacts._PinnedTransport(OK)  # the default inner transport keeps no idle connections
    assert t2.inner._pool._max_keepalive_connections == 0


# 8 a redirect to the other host form reads that host's own robots.txt
def test_a_redirect_to_the_other_host_form_uses_its_own_robots():
    def h(req):
        if req.url.host == "www.acme.example" and req.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nDisallow: /\n")
        if req.url.host == "acme.example" and req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/":
            return httpx.Response(301, headers={"Location": "https://www.acme.example/"})
        return httpx.Response(200, content=b"<html></html>")
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    assert out["status"] == "not read" and "robots" in out["note"]


# 9 one page can publish at most MAX_PAGE_EMAILS addresses, and a huge page is still fast
def test_a_page_with_40000_addresses_is_capped_and_fast():
    body = "<html>" + "".join(f'<a href="mailto:u{i}@acme.example">x</a>' for i in range(40000)) + "</html>"
    t0 = time.monotonic()
    out = parse_page(body, "http://acme.example/")
    assert time.monotonic() - t0 < 10
    assert len(out["emails"]) == contacts.MAX_PAGE_EMAILS == 200
    assert len(set(out["emails"])) == 200


def test_the_same_address_twice_on_one_page_is_listed_once():
    out = parse_page('<a href="mailto:a@acme.example">1</a><a href="mailto:a@acme.example">2</a>', "http://acme.example/")
    assert out["emails"] == ["a@acme.example"]


# 10 a slow DNS answer is abandoned at the site deadline
def test_a_slow_resolver_cannot_hold_the_run():
    def slow(host):
        time.sleep(5)
        return ["93.184.216.34"]
    f = contacts._Fetcher(_client(lambda r: httpx.Response(404)), slow, NOSLEEP, "acme.example")
    f.deadline = time.monotonic() + 0.3
    t0 = time.monotonic()
    with pytest.raises(SiteError, match="too long"):
        f._bounded(slow, "acme.example")
    assert time.monotonic() - t0 < 3


# 11 more non-public ranges are refused, and NAT64 answers are unwrapped before the range checks
def test_more_ipv6_ranges_are_refused():
    for ip in ("3fff::1", "5f00::1", "::", "::1"):
        assert not _public_ip(ip), ip
    assert not _public_ip("64:ff9b::a00:1")  # NAT64 for 10.0.0.1, a private address
    assert not _public_ip("::ffff:10.0.0.1")  # v4-mapped private
    assert _public_ip("64:ff9b::5db8:d822")  # NAT64 for the public 93.184.216.34
    assert _public_ip("2606:4700:4700::1111")


# 12 a bare public suffix is not one organisation's website
def test_a_public_suffix_is_refused_as_a_website():
    for host in ("co.uk", "github.io", "wordpress.com", "com.au"):
        with pytest.raises(SiteError, match="shared public domain"):
            clean_website(host)
    assert clean_website("example.co.uk")[1] == "example.co.uk"


# 15 duplicate supplied rows are listed and the first one wins
def test_duplicate_supplied_names_are_listed_and_the_first_wins():
    rows = sanitise_contacts({"contacts": [_row(investor="Acme LP", note="first"), _row(investor="ACME  LP", note="second")]})
    kept, un = match_contacts(rows, _invs("ACME LP"))
    assert kept[0]["note"] == "first" and un == []
    assert duplicate_rows(rows) == ["ACME LP"]  # the sanitiser has already collapsed the spacing


# subdomain flag: recomputed, never trusted
def test_the_subdomain_flag_is_recomputed_from_the_rows_own_website():
    r = sanitise_contacts({"contacts": [_row(emails=[
        {"email": "a@mail.acme.example", "subdomain": False, "source_url": "https://www.acme.example/c"},
        {"email": "b@acme.example", "subdomain": True, "source_url": "https://www.acme.example/c"},
        {"email": "c@other.example", "subdomain": True, "source_url": "https://www.acme.example/c"}])]})[0]["emails"]
    assert (r[0]["same_domain"], r[0]["subdomain"]) == (True, True)
    assert (r[1]["same_domain"], r[1]["subdomain"]) == (True, False)
    assert (r[2]["same_domain"], r[2]["subdomain"]) == (False, False)
    kept, _ = match_contacts(sanitise_contacts({"contacts": [_row(emails=[{"email": "a@mail.acme.example", "source_url": "https://www.acme.example/c"}])]}), _invs("ACME LP"))
    t = contacts_table({"investors": [{"investor": "Acme LP"}], "contacts": kept})
    assert "subdomain of the investor's site" in t.rows[0][5]


# 2/15 over-matching: exact only for look-alike short names, longest supplied name first, a non-GP member is preferred
def test_a_short_name_with_no_real_family_matches_nothing():
    rows = sanitise_contacts({"contacts": [_row(investor="Pembroke")]})
    kept, un = match_contacts(rows, _invs("PEMBROKE VCT PLC", "OTHER LP"))
    assert kept == [] and un == ["Pembroke"]


def test_an_exact_name_still_matches_a_single_fund():
    rows = sanitise_contacts({"contacts": [_row(investor="Pembroke VCT PLC")]})
    kept, un = match_contacts(rows, _invs("PEMBROKE VCT PLC"))
    assert [k["investor"] for k in kept] == ["PEMBROKE VCT PLC"] and un == [] and "matched_by" not in kept[0]


def test_the_longest_supplied_name_is_tried_first():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland"), _row(investor="Highland Europe Technology Growth")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE TECHNOLOGY GROWTH III LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"))
    assert len(kept) == 2 and all(k["matched_by"] == "fund family" for k in kept) and un == []  # each supplied name goes to a different fund of the family
    assert '"Highland Europe Technology Growth"' in kept[0]["note"] and '"Highland"' in kept[1]["note"]  # the longest name is tried first, so it takes the top fund


def test_the_row_goes_to_a_non_general_partner_member_and_the_note_names_it():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe Technology Growth")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE TECHNOLOGY GROWTH GP LLP", "HIGHLAND EUROPE TECHNOLOGY GROWTH III LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"))
    assert len(kept) == 1 and "GP LLP" not in kept[0]["investor"] and un == []
    assert "went to " + pretty(kept[0]["investor"]) in kept[0]["note"]


def test_a_general_partner_with_a_family_key_is_passed_over_for_a_plain_fund():
    gp = "HIGHLAND EUROPE GPGP III LIMITED ACTING AS GENERAL PARTNER OF HIGHLAND EUROPE TECHNOLOGY GROWTH III LP"
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe")]})
    kept, un = match_contacts(rows, _invs(gp, "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"))
    assert [k["investor"] for k in kept] == ["HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"] and un == []


def test_one_fund_alone_is_not_a_family_and_never_takes_a_prefix_match():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE LP"))
    assert kept == [] and un == ["Highland"]  # a strict prefix needs a real family of two or more


def test_a_keyless_candidate_that_is_not_a_general_partner_vetoes_the_family_match():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe Technology Growth")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE TECHNOLOGY GROWTH III LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH ADVISORY LTD"))
    assert kept == [] and un == ["Highland Europe Technology Growth"]


def test_a_prefix_never_re_grabs_an_exactly_matched_investor():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe III LP"), _row(investor="Highland")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE III LP", "HIGHLAND EUROPE IV LP"))
    got = {k["investor"]: k for k in kept}
    assert set(got) == {"HIGHLAND EUROPE III LP", "HIGHLAND EUROPE IV LP"} and "matched_by" not in got["HIGHLAND EUROPE III LP"] and got["HIGHLAND EUROPE IV LP"].get("matched_by") == "fund family" and un == []


# 3/7 drafts: first-name greeting, fragment ask, company note, To line matches the rank order
def test_the_ask_sentence_wraps_only_fragments():
    assert _ask_sentence("a 15 minute call") == "I would like to ask for a 15 minute call."
    assert _ask_sentence("[YOUR ASK]") == "[YOUR ASK]"
    assert _ask_sentence("Could we talk next week?") == "Could we talk next week?"


def test_the_first_name_comes_only_from_a_first_dot_last_address():
    assert _first_name("jane.doe@acme.example") == "Jane"
    assert _first_name("info@acme.example") == "" and _first_name("j.doe@acme.example") == "" and _first_name("jane.kk.doe@acme.example") == ""


def test_a_named_same_domain_address_greets_the_first_name_with_a_check_note():
    c = contact("A LP", emails=[em("jane.doe@x.example", kind="named")])
    o = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [c]})
    assert "Hello Jane," in o["text"] and "Check it is right." in o["text"]


def test_an_ordinary_company_gets_the_trade_holder_note():
    o = build_drafts(res(inv("A LTD", ["1"], typ="company")))
    assert "ordinary company, not a fund" in o["text"]


def test_drafts_follow_the_rank_order():
    o = build_drafts(res(inv("A LP", ["1", "2"], pct=10.0), inv("B LP", ["1"], pct=5.0)), top=2)
    assert o["text"].index("1. A LP") < o["text"].index("2. B LP") and "To: " in o["text"]


# 6 the activity bonus is 20 for an opened filing, 10 for a filing date only, 0 otherwise
def test_the_activity_bonus_is_20_10_or_0():
    assert "issued shares in the last 365 days: 20 of 20" in _fit("1", {"1"}, set())["why"]
    assert "half marks): 10 of 20" in _fit("1", set(), {"1"})["why"]
    assert "no peer they hold issued shares in the last 365 days: 0 of 20" in _fit("1", set(), set())["why"]


# 13 percentage guards
def test_bad_percentages_are_blank_not_printed():
    assert pct_round(True) is None and pct_round(None) is None and pct_round("abc") is None
    assert pct_text(-1) == "" and pct_text(1e300) == "" and pct_text(2000000) == ""
    assert pct_text(5.0) and pct_round(5.0) == 5.0


# 14 recent filings keep only SH01s inside the window, with a readable date
class _FH:
    def __init__(self, page):
        self.page = page

    def filing_history(self, number, category, limit, **kw):
        return self.page


def _sh01(date, tx, allot_date=None):
    d = {"type": "SH01", "date": date, "transaction_id": tx, "links": {"self": f"/x/{tx}"}}
    if allot_date:
        d["description_values"] = {"date": allot_date, "capital": 1}
    return d


def test_recent_filings_outside_the_window_or_dated_garbage_are_dropped():
    today = "2026-12-05"
    page = [_sh01("2026-12-01", "in"), _sh01("2020-01-01", "old"), _sh01("2027-06-01", "future"), _sh01("not-a-date", "junk"), {"type": "SH01", "transaction_id": "nodate"}]
    items, recent = _list_sh01(_FH(page), "00000001", lambda n, t: "http://x", today=__import__("datetime").date(2026, 12, 5))
    tx = {r.get("tx") for r in recent}
    assert tx == {"in"}, tx


def test_recent_filings_is_empty_when_nothing_is_recent():
    items, recent = _list_sh01(_FH([_sh01("2020-01-01", "old")]), "00000001", lambda n, t: "http://x", today=__import__("datetime").date(2026, 12, 5))
    assert recent == []


# _on_domain forms
def test_on_domain_treats_www_and_subdomains_right():
    assert _on_domain("example.com", "www.example.com") and _on_domain("www.example.com", "example.com")
    assert _on_domain("mail.example.com", "example.com")
    assert not _on_domain("badexample.com", "example.com") and not _on_domain("example.com.evil.example", "example.com")


# Summary contacts facts: published-email line, unreadable-site count, unmatched names capped at five
def _sm_res(**kw):
    base = {"generated": "2026-12-05", "peers_considered": 1, "peers_with_shareholder_list": 1, "peers": [], "investors": [],
            "peer_profiles": {}, "share_issues": {}, "list_filed": {}, "flags": {}}
    return {**base, **kw}


def test_the_summary_contacts_fact_reads_plainly():
    sm = summary(_sm_res(contacts=[{"investor": "A", "emails": [{"email": "a@b.example"}], "status": "found"}, {"investor": "B", "emails": [], "status": "not read"}]))
    facts = dict(sm["facts"])
    assert facts["Investors with a published email"] == "1 of the 2 investors you supplied contacts for had a published email; 1 site could not be read (refused automated access, or no answer)"


def test_unmatched_contact_names_are_capped_at_five_in_the_summary():
    sm = summary(_sm_res(contacts=[], contacts_unmatched=["N1", "N2", "N3", "N4", "N5", "N6", "N7"]))
    facts = dict(sm["facts"])
    assert facts["Investors with a published email"] == "No contacts matched any ranked investor (names: N1, N2, N3, N4, N5)"


# 16 layout: the a12 table shapes
def test_the_contacts_status_column_wraps_and_stays_narrow():
    t = contacts_table({"investors": [{"investor": "Acme LP"}], "contacts": []})
    c = next(c for c in t.cols if c.header == "Status")
    assert c.kind == "wrap" and c.width <= 16


def test_the_warm_intros_note_header_carries_the_gdpr_note():
    t = intros_table({"intros": []})
    assert any("UK GDPR applies" in c.header for c in t.cols)


def test_the_fund_families_tab_has_a_short_fund_column():
    t = families_table({"fund_families": [{"family": "Seedcamp", "member_count": 2, "unknown_stakes": 0, "companies": [], "combined_pct": None,
                                           "members": ["SEEDCAMP LLP (ACTING AS GENERAL PARTNER OF) SEEDCAMP IV LP", "SEEDCAMP V LP"], "member_keys": ["a", "b"]}]})
    assert [c.header for c in t.cols][:3] == ["Fund family", "Fund", "Fund (short)"]
    assert t.rows[1][2] == "Seedcamp IV LP" and t.rows[2][2] == "Seedcamp V LP" and t.rows[0][2] is None


def test_afp_stays_uppercase_in_pretty_names():
    assert pretty("AFP SERVICES LIMITED") == "AFP Services Limited"
    assert "AFP" in analysis._UPPER_TOKENS


def test_wide_tabs_print_two_pages_wide_with_the_key_columns_repeated(tmp_path, ranked):
    from openpyxl import load_workbook
    from ch_investors.export import write_xlsx
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    wb = load_workbook(tmp_path / "a.xlsx")
    ws = wb["Investors"]
    assert str(ws.page_setup.fitToWidth) == "2" and ws.print_title_cols in ("A:B", "$A:$B")
    assert str(wb["Summary"].page_setup.fitToWidth) == "1"  # only very wide tabs spread over two pages
