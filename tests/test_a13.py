"""a13: round 15 fixes."""
import datetime
import os
import re

import httpx
import pytest

from ch_investors import contacts
from ch_investors.allotments import _PAGE, _list_sh01, _real_date
from ch_investors.analysis import family_key, pct_round, pct_text
from ch_investors.contacts import (SiteError, _GP_WORDS, _is_press, best_email, clean_website, find_site, match_contacts, sanitise_contacts)
from ch_investors.drafts import _ask_sentence, _first_name, build_drafts
from ch_investors.views import _phone_text, contacts_table, share_issues_table
from test_a11 import OK, NOSLEEP, _client, _invs, _row  # noqa: F401
from test_drafts import contact, em, inv, res  # noqa: F401
from test_v05 import ranked, v5, svc5, cli_env  # noqa: F401  (fixtures)

ROOT = os.path.dirname(os.path.dirname(__file__))


# 10 robots recursion guard
def test_a_robots_read_inside_a_robots_read_fails_closed_without_a_request():
    calls = []
    f = contacts._Fetcher(_client(lambda r: calls.append(r) or httpx.Response(404)), OK, NOSLEEP, "acme.example")
    f._reading_robots = True
    assert f.read_robots("https://acme.example/") is False and calls == []


def test_a_robots_file_that_redirects_in_a_loop_ends_the_site_cleanly():
    calls = []

    def h(req):
        calls.append(str(req.url))
        if req.url.path == "/robots.txt":
            return httpx.Response(301, headers={"Location": "https://acme.example/robots.txt"})
        return httpx.Response(200, content=b"<html></html>")
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    assert out["status"] == "not read" and len(calls) <= contacts.MAX_REDIRECTS + 2


def test_the_reading_flag_is_reset_after_a_robots_read():
    f = contacts._Fetcher(_client(lambda r: httpx.Response(404)), OK, NOSLEEP, "acme.example")
    assert f.read_robots("https://acme.example/") is True and f._reading_robots is False


# 11 redirects with a login in them
def test_a_redirect_with_userinfo_is_refused_and_no_auth_header_is_sent():
    seen = []

    def h(req):
        seen.append(req)
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/":
            return httpx.Response(301, headers={"Location": "https://user:secret@acme.example/x"})
        return httpx.Response(200, content=b"<html></html>")
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    assert out["status"] == "not read" and "login" in out["note"]
    assert all("authorization" not in r.headers for r in seen) and all(r.url.path in ("/", "/robots.txt") for r in seen)


# 12 more shared public endings
@pytest.mark.parametrize("host", ["uk.com", "eu.com", "org.nz", "ac.jp", "com.tw", "co.nl", "de.com", "weebly.com", "squarespace.com"])
def test_more_public_suffixes_are_refused(host):
    with pytest.raises(SiteError, match="shared public domain"):
        clean_website(host)


def test_a_real_site_under_a_suffix_is_still_fine():
    assert clean_website("acme.org.nz")[1] == "acme.org.nz" and clean_website("acme.weebly.com")[1] == "acme.weebly.com"


# 13 httpx range
def test_httpx_is_bounded_in_both_packaging_files():
    assert '"httpx>=0.27,<0.29"' in open(os.path.join(ROOT, "pyproject.toml")).read()
    assert "httpx>=0.27,<0.29" in open(os.path.join(ROOT, "setup.cfg")).read()


# 14 greeting
@pytest.mark.parametrize("addr", ["info.team@a.example", "no.reply@a.example", "sales.team@a.example", "press.office@a.example", "hello.world@a.example"])
def test_generic_style_locals_get_no_first_name(addr):
    assert _first_name(addr) == ""


def test_a_real_first_dot_last_still_greets():
    assert _first_name("jane.doe@a.example") == "Jane"


def test_a_generic_style_named_address_greets_with_hello_only():
    c = contact("A LP", emails=[em("sales.team@x.example", kind="named")])
    t = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [c]})["text"]
    assert "Hello,\n" in t and "Hello Sales" not in t


def test_the_greeting_needs_the_address_on_the_investors_own_domain():
    e = {**em("jane.doe@other.example", kind="named"), "same_domain": False}
    t = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [contact("A LP", emails=[e])]})["text"]
    assert "Hello Jane" not in t


# 15 ask sentence
@pytest.mark.parametrize("ask,want", [
    ("A call", "I would like to ask for a call."), ("20 minute call", "I would like to ask for a 20 minute call."), ("a call?", "I would like to ask for a call."),
    ("a 15 minute call.", "I would like to ask for a 15 minute call."), ("I'd like a call", "I'd like a call."), ("i would like a call", "I would like a call."),
    ("Could we talk", "Could we talk?"), ("Could we talk next week?", "Could we talk next week?"), ("We would love a call", "We would love a call."),
    ("[YOUR ASK]", "[YOUR ASK]")])
def test_ask_sentence_cases(ask, want):
    assert _ask_sentence(ask) == want and "ask for I" not in _ask_sentence(ask)


# 16 drafts carry the fund-family note
def test_a_draft_carries_the_fund_family_match_note():
    a, b = "HIGHLAND EUROPE TECHNOLOGY GROWTH III LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"
    c = contact("Highland Europe Technology Growth", emails=[em("hello@x.example")])
    t = build_drafts(res(inv(a, ["1"]), inv(b, ["2"])), contacts={"contacts": [c]}, top=2)["text"]
    assert "matched by fund family" in t and t.count("To: hello@x.example") == 1 and "To: [NO ADDRESS FOUND]" in t


# 17 family key for stems
def test_a_one_word_stem_with_a_fund_number_is_a_family():
    assert family_key("SEEDCAMP IV LP") == family_key("SEEDCAMP V LP") == "SEEDCAMP"
    assert family_key("SEEDCAMP LLP (ACTING AS GENERAL PARTNER OF) SEEDCAMP IV LP") == "SEEDCAMP"
    assert family_key("ACME LP") is None and family_key("EVOL (WALES) LIMITED") is None and family_key("ACME II LTD") == "ACME"


def test_a_manager_stem_matches_its_funds_and_prefers_a_plain_fund():
    rows = sanitise_contacts({"contacts": [_row(investor="Seedcamp")]})
    kept, un = match_contacts(rows, _invs("SEEDCAMP LLP (ACTING AS GENERAL PARTNER OF) SEEDCAMP IV LP", "SEEDCAMP V LP"))
    assert [k["investor"] for k in kept] == ["SEEDCAMP V LP"] and un == []


@pytest.mark.parametrize("word", ["GPGP", "GP", "GENERAL PARTNER", "ACTING AS", "NOMINEE", "NOMINEES", "TRUSTEE", "TRUSTEES", "MANAGER", "MANAGEMENT", "CARRY"])
def test_every_general_partner_word_is_passed_over_for_a_plain_fund(word):
    assert _GP_WORDS.search(word)
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe")]})
    gp, plain = f"HIGHLAND EUROPE {word} LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"
    kept, _ = match_contacts(rows, _invs(gp, plain))
    assert [k["investor"] for k in kept] == [plain]


def test_a_word_that_only_contains_a_gp_word_is_not_one():
    assert not _GP_WORDS.search("HIGHLAND EUROPE GPA LP") and not _GP_WORDS.search("HIGHLAND EUROPE MANAGERIAL LP")


# 18 filing list
class _FH:
    def __init__(self, pages):
        self.pages, self.calls = pages, 0

    def filing_history(self, number, category, limit, **kw):
        self.calls += 1
        return self.pages[min(self.calls - 1, len(self.pages) - 1)]


def _it(date, tx=None, allot=None):
    d = {"type": "SH01", "date": date}
    if tx:
        d["transaction_id"] = tx
    if allot:
        d["description_values"] = {"date": allot}
    return d


TODAY = datetime.date(2026, 12, 5)


def test_filings_without_an_id_are_not_merged():
    page = [_it("2026-11-01"), _it("2026-11-02")]
    _, recent = _list_sh01(_FH([page]), "1", lambda n, t: None, today=TODAY)
    assert len(recent) == 2


def test_impossible_dates_are_not_dates():
    assert not _real_date("2026-06-99") and not _real_date("2026-02-30") and not _real_date("2026-13-01") and _real_date("2026-02-28")
    page = [_it("2026-06-99", "a"), _it("2026-02-30", "b"), _it("2026-11-01", "c", allot="2026-02-30"), _it("2026-11-02", "d")]
    _, recent = _list_sh01(_FH([page]), "1", lambda n, t: None, today=TODAY)
    assert {r["tx"] for r in recent} == {"c", "d"} and [r["date"] for r in recent if r["tx"] == "c"] == [None]


def test_paging_stops_at_the_first_page_that_reaches_the_window_edge():
    full = [_it("2026-11-%02d" % (1 + i % 28), f"n{i}") for i in range(_PAGE)]
    old = [_it("2020-01-01", f"o{i}") for i in range(_PAGE)]
    fh = _FH([full, old, full])
    _list_sh01(fh, "1", lambda n, t: None, today=TODAY)
    assert fh.calls == 2


# 19 pct agreement
@pytest.mark.parametrize("v", [float("inf"), float("-inf"), float("nan"), 1e300, -1, 2e6, "5", "abc", True, None, 5.0, 0, 0.004, 100, 1e6])
def test_pct_round_and_pct_text_blank_out_the_same_values(v):
    assert (pct_round(v) is None) == (pct_text(v) == "")


# 4 phone label
@pytest.mark.parametrize("n,tag", [("02240436114", "(no country code, check)"), ("020 7946 0958", "(UK format, check)"), ("07700 900123", "(UK format, check)"),
                                   ("0113 496 0000", "(UK format, check)"), ("+442079460958", None), ("0224043611", "(no country code, check)")])
def test_phone_labels(n, tag):
    out = _phone_text(n)
    assert (out == n) if tag is None else out == f"{n} {tag}"


# 5 press address
def test_a_press_address_is_the_last_choice_for_a_pitch():
    ems = [{"email": "press@a.example", "kind": "generic", "same_domain": True}, {"email": "hello@a.example", "kind": "generic", "same_domain": True}]
    assert best_email(ems)["email"] == "hello@a.example" and _is_press("Media@a.example") and not _is_press("hello@a.example")
    assert best_email(ems[:1])["email"] == "press@a.example"


def test_the_contacts_note_says_a_press_address_is_not_for_pitches_and_points_to_the_pitch_page():
    c = [{"investor": "A LP", "website": "https://a.example", "status": "found", "note": "", "emails": [{"email": "press@a.example", "kind": "generic", "same_domain": True, "source_url": None}],
          "submission_pages": ["https://a.example/pitch"]}]
    note = contacts_table({"contacts": c}).rows[0][-1]
    assert "press address" in note and "pitch or apply page" in note
    c[0]["submission_pages"] = []
    assert "pitch route" in contacts_table({"contacts": c}).rows[0][-1]


# 7 pages and capitals
def test_a_page_reached_by_a_redirect_is_listed_once():
    def h(req):
        p = req.url.path
        if p == "/robots.txt":
            return httpx.Response(404)
        if p == "/":
            return httpx.Response(200, content=b'<a href="/contact">Contact us</a> <a href="/about-us">About us</a>', headers={"content-type": "text/html"})
        if p == "/contact":
            return httpx.Response(301, headers={"Location": "/about-us/"})
        return httpx.Response(200, content=b"<html>x</html>", headers={"content-type": "text/html"})
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    urls = [p["url"].rstrip("/") for p in out["pages_read"]]
    assert len(urls) == len(set(urls)) and sum(u.endswith("about-us") for u in urls) == 1


def test_a_note_after_a_full_stop_starts_with_a_capital():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe", note="the site hides its email")]})
    kept, _ = match_contacts(rows, _invs("HIGHLAND EUROPE III LP", "HIGHLAND EUROPE IV LP"))
    assert ". The site hides its email" in kept[0]["note"]
    t = contacts_table({"contacts": [{"investor": "A", "emails": [], "note": "the site hides its email"}]})
    assert t.rows[0][-1] == "No email published. The site hides its email"


# 6 dates agree
def test_the_unread_share_issue_row_shows_the_issue_date_the_summary_shows():
    r = {"peers": [{"number": "1", "name": "HUEL LIMITED"}], "share_issues": {"1": {"rounds": [], "unread_newer": "2026-09-21", "unread_newer_link": None,
         "recent_filings": [{"tx": "a", "date": "2026-09-04", "filed": "2026-09-21", "link": None}]}}}
    row = share_issues_table(r).rows[0]
    assert row[1] == "2026-09-04" and row[2] == "2026-09-21"
    r["share_issues"]["1"]["recent_filings"][0]["date"] = "2026-09-99"
    assert share_issues_table(r).rows[0][1] is None


# 3 doubled bracket
def test_the_late_round_basis_has_no_doubled_bracket():
    src = open(os.path.join(ROOT, "src", "ch_investors", "service.py")).read()
    assert "at that price)\")" not in src and "about £{val:,} at that price\")" in src


# layout
def test_summary_prints_two_pages_with_a_fixed_scale_and_one_break(tmp_path, ranked):
    from openpyxl import load_workbook
    from ch_investors.export import SUMMARY_SCALE, write_xlsx
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    ws = load_workbook(tmp_path / "a.xlsx")["Summary"]
    assert ws.page_setup.scale == SUMMARY_SCALE and not ws.sheet_properties.pageSetUpPr.fitToPage and len(ws.row_breaks.brk) == 1


def test_tight_columns_were_widened(ranked):
    from ch_investors.views import build_tables
    t = {x.name: x for x in build_tables({**ranked, "fund_families": [{"family": "F", "member_count": 2, "unknown_stakes": 0, "companies": [], "combined_pct": None, "members": ["F A LP", "F B LP"], "member_keys": ["a", "b"]}]})}
    w = lambda tab, h: next(c.width for c in t[tab].cols if c.header == h)  # noqa: E731
    assert w("Fund families", "Fund (short)") >= 30 and w("Investors", "Peers held") >= 11 and w("Holdings", "Filing date") >= 15



@pytest.mark.parametrize("a", ["press-office@a.example", "media-team@a.example", "pr-uk@a.example"])
def test_press_prefixed_locals_are_press(a):
    assert _is_press(a)


def test_non_press_locals_are_not_press():
    assert not _is_press("prime@a.example") and not _is_press("mediate@a.example")


def test_fund_number_then_other_words_is_not_a_one_word_family():
    assert family_key("ACME II GROWTH FUND") is None


def test_impossible_old_date_does_not_stop_paging():
    full = [_it("2026-11-%02d" % (1 + i % 28), f"n{i}") for i in range(_PAGE - 1)] + [_it("1999-13-45", "bad")]
    fh = _FH([full, [_it("2026-11-01", "z")]])
    _list_sh01(fh, "1", lambda n, t: None, today=TODAY)
    assert fh.calls == 2
