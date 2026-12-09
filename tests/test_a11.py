"""a11: round 13 fixes."""
import json
import os
import threading
import time
import zlib

import httpx
import pytest

from ch_investors import analysis, contacts
from ch_investors.analysis import fit_score, pct_round, pct_text
from ch_investors.contacts import (SiteError, _public_ip, _kind, best_email, find_contacts, find_site, make_client, match_contacts, sanitise_contacts)
from ch_investors.drafts import build_drafts
from ch_investors.views import contacts_table
from test_drafts import inv, res, FULL
from test_v05 import ranked, v5, svc5, cli_env  # noqa: F401  (fixtures)

OK = lambda h: ["93.184.216.34"]  # noqa: E731
NOSLEEP = lambda s: None  # noqa: E731


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


# 1 header phase deadline
def test_waiting_for_response_headers_cannot_hold_the_fetch():
    request_started, release_response = threading.Event(), threading.Event()
    response = httpx.Response(200, stream=httpx.ByteStream(b"test"))

    def slow_headers(_request):
        request_started.set()
        release_response.wait(3)
        return response

    with _client(slow_headers) as client:
        f = contacts._Fetcher(client, None, NOSLEEP, "northwick.example")
        f.deadline = time.monotonic() + 0.25
        t0 = time.monotonic()
        try:
            with pytest.raises(SiteError, match="too long"):
                f._open("https://northwick.example/")
            assert request_started.is_set() and time.monotonic() - t0 < 2
        finally:
            release_response.set()


def test_the_whole_run_has_a_total_cap(monkeypatch):
    monkeypatch.setattr(contacts, "TOTAL_SECONDS", -1.0)
    out = find_contacts([{"investor": "A", "website": "a.example"}, {"investor": "B", "website": "b.example"}], client=_client(lambda r: httpx.Response(200)), resolve=OK, sleep=NOSLEEP)
    assert [c["status"] for c in out["contacts"]] == ["not read", "not read"] and "time limit" in out["contacts"][0]["note"]


# 2 bad redirect port
def test_a_redirect_with_a_bad_port_costs_only_that_site():
    def h(req):
        if req.url.host == "bad.example":
            return httpx.Response(302, headers={"location": "http://bad.example:99999/"}) if req.url.path != "/robots.txt" else httpx.Response(404)
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, text='<a href="mailto:hi@good.example">x</a>')
    out = find_contacts([{"investor": "Bad", "website": "bad.example"}, {"investor": "Good", "website": "good.example"}], client=_client(h), resolve=OK, sleep=NOSLEEP)
    bad, good = out["contacts"]
    assert bad["status"] == "not read" and good["emails"][0]["email"] == "hi@good.example"


def test_any_unexpected_error_in_one_site_is_contained(monkeypatch):
    real = contacts._Fetcher.get

    def boom(self, url, any_type=False):
        if "boom" in url:
            raise RuntimeError("x")
        return real(self, url, any_type)
    monkeypatch.setattr(contacts._Fetcher, "get", boom)
    out = find_contacts([{"investor": "A", "website": "boom.example"}, {"investor": "B", "website": "fine.example"}],
                        client=_client(lambda r: httpx.Response(404) if r.url.path == "/robots.txt" else httpx.Response(200, headers={"content-type": "text/html"}, text="<p>hi hello@fine.example</p>")), resolve=OK, sleep=NOSLEEP)
    assert out["contacts"][0]["status"] == "not read" and out["contacts"][1]["emails"]


# 3 same_domain and kind are recomputed
def _row(**kw):
    return {"investor": "Acme LP", "website": "https://acme.example/", "emails": [], **kw}


def test_supplied_same_domain_and_kind_flags_are_ignored():
    r = sanitise_contacts({"contacts": [_row(emails=[
        {"email": "ceo@evil.example", "kind": "generic", "same_domain": True, "source_url": "https://evil.example/x"},
        {"email": "registrars@acme.example", "kind": "named", "same_domain": False, "source_url": "https://www.acme.example/c"}])]})[0]["emails"]
    assert r[0] == {"email": "ceo@evil.example", "kind": "named", "same_domain": False, "source_url": None, "subdomain": False}
    assert r[1]["same_domain"] is True and r[1]["kind"] == "generic" and r[1]["source_url"] == "https://www.acme.example/c"
    t = build_drafts(res(inv("ACME LP", ["1"])), {"contacts": [_row(emails=[{"email": "ceo@evil.example", "same_domain": True, "kind": "generic"}])]}, FULL)["text"]
    assert "OTHER DOMAIN" in t and "NAMED PERSON" in t and "page not recorded" in t


def test_no_website_means_no_address_counts_as_same_domain():
    r = sanitise_contacts({"contacts": [_row(website=None, emails=[{"email": "a@acme.example"}])]})[0]
    assert r["emails"][0]["same_domain"] is False


# 4 role mailboxes
@pytest.mark.parametrize("local", ["registrars", "mediarelations", "press", "media", "ir", "pr", "marketing", "admin", "support", "partnerships", "deals", "fund", "funds", "submissions", "applications",
                                   "enquiry", "general", "reception", "hr", "careers", "legal", "compliance", "accounts", "finance", "registrar", "Info+tag"])
def test_role_mailboxes_are_generic(local):
    assert _kind(local) == "generic"


def test_unknown_locals_stay_named():
    assert _kind("jane.doe") == "named" and _kind("jdoe") == "named"


# 6 manager name matching
def _invs(*names):
    return [{"investor": n} for n in names]


def test_a_manager_name_matches_one_family_and_says_so():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland Europe")]})
    kept, un = match_contacts(rows, _invs("OTHER LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH III LP", "HIGHLAND EUROPE TECHNOLOGY GROWTH IV LP"))
    assert [k["investor"] for k in kept] == ["HIGHLAND EUROPE TECHNOLOGY GROWTH III LP"] and un == []
    assert kept[0]["matched_by"] == "fund family" and "matched by fund family" in kept[0]["note"]


def test_an_ambiguous_short_name_matches_nothing():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE LP", "HIGHLAND CAPITAL PARTNERS LP"))
    assert kept == [] and un == ["Highland"]


def test_exact_name_wins_and_a_non_prefix_never_matches():
    rows = sanitise_contacts({"contacts": [_row(investor="Europe"), _row(investor="Highland Europe LP")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE LP", "HIGHLAND EUROPE II LP"))
    assert [k["investor"] for k in kept] == ["HIGHLAND EUROPE LP"] and un == ["Europe"] and "matched_by" not in kept[0]


# 7 later page error
def test_a_network_error_on_a_later_page_keeps_earlier_pages():
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/":
            return httpx.Response(200, headers={"content-type": "text/html"}, text='<a href="/contact">Contact us</a> hello@acme.example')
        raise httpx.ReadTimeout("slow")
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    assert out["emails"][0]["email"] == "hello@acme.example" and "later page" in out["note"] and out["status"] == "found"


# 8 addresses
@pytest.mark.parametrize("ip", ["64:ff9b::7f00:1", "64:ff9b::a00:1", "fec0::1", "192.88.99.1", "::ffff:127.0.0.1", "2002:7f00:1::1", "100.64.0.1"])
def test_more_non_public_ranges_refused(ip):
    assert not _public_ip(ip)


def test_public_addresses_still_pass_including_nat64_of_a_public_v4():
    assert _public_ip("93.184.216.34") and _public_ip("64:ff9b::5db8:d822")


# 9 trust_env on the inner transport
def test_a_bad_ssl_cert_env_does_not_break_make_client(monkeypatch):
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/x.pem")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    c = make_client(OK)
    assert c is not None
    c.close()


# 10 sanitiser
@pytest.mark.parametrize("bad", ["a%b@acme.example", "a@localhost.corp", "a@1.2.3.4.com", "a@1.2.3.4.foo.com", "a@xn--80ak6aa92e.com", "a@x.local", "a@b.internal"])
def test_more_unusable_addresses_are_dropped_and_counted(bad):
    r = sanitise_contacts({"contacts": [_row(emails=[{"email": bad}, {"email": "ok@acme.example"}])]})[0]
    assert [e["email"] for e in r["emails"]] == ["ok@acme.example"] and r["dropped"] == 1


def test_apostrophe_local_part_is_kept():
    assert sanitise_contacts({"contacts": [_row(emails=[{"email": "o'brien@acme.example"}])]})[0]["emails"][0]["email"] == "o'brien@acme.example"


@pytest.mark.parametrize("ch", ["\u200b", "\x7f", "\xad", "\ufeff", "\u061c", "\u180e"])
def test_invisible_characters_refuse_a_url(ch):
    r = sanitise_contacts({"contacts": [_row(website="https://acme.example/a" + ch + "b", contact_pages=["https://acme.example/c" + ch])]})[0]
    assert r["website"] is None and r["contact_pages"] == []


def test_summary_counts_dropped_addresses():
    r = _res_with([sanitise_contacts({"contacts": [_row(emails=[{"email": "a@xn--p1ai.com"}, {"email": "b@acme.example"}])]})[0]])
    assert any("1 supplied addresses were dropped as unusable" in c for c in analysis.summary(r)["checks"])


def _res_with(contacts_rows, unmatched=()):
    from test_v05 import _run, _ci
    r = _run(investors=[_ci("ACME LP", ["1"])], investors_total=1)
    r["contacts"], r["contacts_unmatched"] = contacts_rows, list(unmatched)
    return r


# 11 redirects and deflate
def test_https_to_http_downgrade_is_refused():
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": "http://acme.example/x"})
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    assert out["status"] == "not read" and "plain http" in out["note"]


def test_raw_deflate_is_read():
    body = b"<p>hello@acme.example</p>"
    co = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw = co.compress(body) + co.flush()

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html", "content-encoding": "deflate"}, stream=httpx.ByteStream(raw))
    f = contacts._Fetcher(_client(h), None, NOSLEEP, "acme.example")
    assert f.get("https://acme.example/")[1] == body.decode()
    zl = zlib.compress(body)
    f2 = contacts._Fetcher(_client(lambda r: httpx.Response(200, headers={"content-type": "text/html", "content-encoding": "deflate"}, stream=httpx.ByteStream(zl))), None, NOSLEEP, "acme.example")
    assert f2.get("https://acme.example/")[1] == body.decode()


def test_the_other_host_form_has_its_own_robots():
    seen = []

    def h(req):
        seen.append((req.url.host, req.url.path))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, headers={"content-type": "text/plain"}, text="User-agent: *\nDisallow: /\n" if req.url.host == "www.acme.example" else "")
        if req.url.host == "acme.example":
            return httpx.Response(302, headers={"location": "https://www.acme.example/"})
        return httpx.Response(200, headers={"content-type": "text/html"}, text="hello@acme.example")
    out = find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)
    assert out["status"] == "not read" and ("www.acme.example", "/robots.txt") in seen and ("www.acme.example", "/") not in seen


def test_draft_outreach_with_a_bad_contacts_type_gives_a_json_error():
    from ch_investors import server
    for bad in ([1, 2], 5, ["x"]):
        out = json.loads(server.draft_outreach(json.dumps({"investors": [], "generated": "2026-12-05"}), bad))
        assert "error" in out


# 12-14
def test_zero_matched_summary_names_the_unmatched():
    r = _res_with([], ["Highland", "Seedcamp"])
    fact = dict(analysis.summary(r)["facts"])["Investors with a published email"]
    assert fact.startswith("No contacts matched any ranked investor") and "Highland" in fact and "Seedcamp" in fact
    assert "0 of the 0" not in fact


def test_partial_match_names_the_unmatched_in_the_checks():
    r = _res_with([sanitise_contacts({"contacts": [_row(investor="ACME LP")]})[0]], ["Seedcamp"])
    assert any("1 supplied name matched no investor" in c and "Seedcamp" in c for c in analysis.summary(r)["checks"])


def test_pct_round_survives_huge_values():
    assert pct_round(1e300) is None and pct_text(1e300) == "" and pct_text(-1) == ""
    assert pct_round(None) is None and pct_round("abc") is None and pct_round(True) is None
    assert pct_round(float("1e-320")) == 0.0


def test_month_end_counts_as_the_day():
    mb = lambda a, b: analysis._months_between(a, {"generated": b})  # noqa: E731
    assert mb("2026-01-31", "2026-02-28") == 1 and mb("2024-01-31", "2024-02-29") == 1
    assert mb("2026-01-30", "2026-02-28") == 1 and mb("2026-01-29", "2026-02-28") == 1
    assert mb("2026-01-15", "2026-02-14") == 0 and mb("2026-03-31", "2026-04-29") == 0  # April has 30 days, 29 Apr is before the 30th


# 15
def test_contacts_tab_phone_and_source_text():
    c = [{"investor": "A LTD", "website": "https://a.example", "status": "found", "note": "",
          "emails": [{"email": "info@a.example", "kind": "generic", "same_domain": True, "source_url": None}], "phones": [{"number": "02240436114"}, {"number": "+442079460958"}]}]
    t = contacts_table({"contacts": c})
    row = dict(zip([x.header for x in t.cols], t.rows[0]))
    assert row["Phone"] == "02240436114 (no country code, check); +442079460958" and row["Email found on"] == "page not recorded"
    assert next(x for x in t.cols if x.header == "Email type").kind == "wrap"


def test_holdings_how_read_column_is_wide_enough():
    from ch_investors.views import holdings_table
    from test_v05 import _run, _ci
    t = holdings_table(_run(investors=[_ci("A LP", ["1"])], investors_total=1))
    w = next(c.width for c in t.cols if c.header == "How read")
    assert w >= len("Read from scan (check spelling)")


def test_row_height_counts_capital_names_and_word_wrap():
    from ch_investors.export import _wrapped_lines
    name = "HIGHLAND EUROPE TECHNOLOGY GROWTH FUND III LP"
    assert _wrapped_lines(name, 38) >= 2 and _wrapped_lines("a b c", 38) == 1 and _wrapped_lines("x" * 100, 20) >= 4


# 16
def _fit(held, active, date_only):
    sc = {"kind": analysis.KIND_INVESTOR, "type": "company", "peers_held": 2, "last_filing": "2026-11-01", "largest_pct": 5.0, "_holdings": [{"number": held}]}
    return fit_score(sc, {"generated": "2026-12-05"}, active, date_only)


def test_issue_bonus_only_for_an_opened_or_dated_issue_and_says_which():
    assert "from the filing date only" in _fit("1", set(), {"1"})["why"] and "from the filing date only, the filing was not opened, so half marks): 10 of 20" in _fit("1", set(), {"1"})["why"]
    assert "from the filing date only" not in _fit("1", {"1"}, {"1"})["why"]
    nb = _fit("1", set(), set())
    assert "no peer they hold issued shares" in nb["why"] and "0 of 20" in nb["why"]


def test_recent_activity_tab_puts_priced_issues_first_and_groups_by_company():
    from ch_investors.views import recent_activity_table
    from test_v05 import _ra_run, _ria, _rd
    r = _ra_run(**{"1": _ria([_rd("2026-06-01")], filings=[])})
    t = recent_activity_table(r)
    kinds = [row[3] for row in t.rows]
    assert kinds == sorted(kinds, key=lambda k: analysis._ACTIVITY_ORDER.get(k, 5))


# 17 18
def test_drafts_note_a_holder_over_30_percent_and_over_50():
    t = build_drafts(res(inv("ALPHA LP", ["1"], pct=35.0)), None, FULL)["text"]
    assert "Large holder (over 30% of a peer)" in t
    t2 = build_drafts(res(inv("ALPHA LP", ["1"], pct=55.0)), None, FULL)["text"]
    assert "over 50% of a peer" in t2 and "Large holder" not in t2
    assert "Large holder" not in build_drafts(res(inv("ALPHA LP", ["1"], pct=30.0)), None, FULL)["text"]


def test_summary_title_has_no_one_page_claim():
    assert analysis.summary(_res_with([]))["title"] == "Investor research summary"


# 19 survivors
def test_co_min_shared_bounds_are_exact():
    from ch_investors import server
    for ok in (1, 100):
        assert server._check_co_min(ok) is None
    for bad in (0, 101, True, "2", 2.0, None):
        assert server._check_co_min(bad) is not None


def test_summary_sheet_has_one_page_break_before_recent_activity(tmp_path, ranked):
    from openpyxl import load_workbook
    from ch_investors.export import write_xlsx
    write_xlsx(ranked, str(tmp_path / "a.xlsx"))
    ws = load_workbook(tmp_path / "a.xlsx")["Summary"]
    ids = [b.id for b in ws.row_breaks.brk]
    assert len(ids) == 1
    assert str(ws.cell(ids[0] + 1, 1).value).startswith("Recent activity")  # page 2 starts at the recent activity section


def test_packaging_metadata_is_consistent():
    import re
    from ch_investors import __version__
    root = os.path.dirname(os.path.dirname(__file__))
    assert f'version = "{__version__}"' in open(os.path.join(root, "pyproject.toml")).read()
    cfg = open(os.path.join(root, "setup.cfg")).read()
    assert "version = attr: ch_investors.__version__" in cfg and re.search(r"name = companies-house-investor-mcp", cfg)


def test_a_partial_word_is_not_a_prefix_match():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland")]})
    kept, un = match_contacts(rows, _invs("HIGHLANDS LP"))
    assert kept == [] and un == ["Highland"]


def test_the_run_deadline_reaches_the_site_fetcher():
    out = find_site("Acme", "acme.example", _client(lambda r: httpx.Response(404)), OK, NOSLEEP, until=time.monotonic() - 1)
    assert out["status"] == "not read" and "too long" in out["note"]


def test_bad_redirect_port_message():
    def h(req):
        return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(302, headers={"location": "http://acme.example:99999/"})
    assert "not valid" in find_site("Acme", "acme.example", _client(h), OK, NOSLEEP)["note"]


def test_large_holder_threshold_is_just_over_30():
    one = lambda p: "Large holder" in build_drafts(res(inv("ALPHA LP", ["1"], pct=p)), None, FULL)["text"]  # noqa: E731
    assert one(30.5) and one(30.01) and not one(30.0) and not one(29.9)


def test_parse_contacts_refuses_a_non_text_non_object():
    from ch_investors.server import _parse_contacts
    for bad in ([1, 2], 5, ["x"]):
        assert "error" in json.loads(_parse_contacts(bad)[1])
    assert _parse_contacts({"a": 1})[1] is None and _parse_contacts("")[1] is None


def test_recent_activity_tab_order_with_mixed_kinds(monkeypatch):
    from ch_investors import views
    items = [{"company": "Aaa", "date": "2026-06-01", "filed": "2026-06-02", "kind": analysis.K_UNOPENED, "shares": None, "price_gbp": None, "cash_total_gbp": None, "link": None},
             {"company": "Beta", "date": "2026-05-01", "filed": "2026-05-02", "kind": analysis.K_PRICED, "shares": 5, "price_gbp": 2.0, "cash_total_gbp": 10.0, "link": None},
             {"company": "Zed", "date": "2026-04-01", "filed": "2026-04-02", "kind": analysis.K_PRICED, "shares": 5, "price_gbp": 2.0, "cash_total_gbp": 10.0, "link": None}]
    monkeypatch.setattr(views, "recent_activity", lambda r: {"items": items})
    t = views.recent_activity_table({})
    assert [r[0] for r in t.rows] == ["Beta", "Zed", "Aaa"]


def test_capital_names_wrap_earlier_than_lower_case():
    from ch_investors.export import _wrapped_lines
    assert _wrapped_lines("HIGHLAND EUROPE TECHNOLOGY GROWTH", 38) == 2 and _wrapped_lines("Highland Europe Technology Growth", 38) == 1
