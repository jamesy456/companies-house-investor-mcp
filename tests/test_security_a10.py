"""a10: round 12 security fixes (rebinding, proxies, robots, redirects, size and time caps, contact sanitising)."""
import gzip
import json
import os
import time

import httpx
import pytest

from ch_investors import contacts
from ch_investors.contacts import (_PinnedTransport, _Blocked, best_email, find_site, make_client, page_kind, sanitise_contacts, _phone_key, _kind)
from ch_investors.drafts import build_drafts
from test_contacts import Site, PUBLIC
from test_drafts import inv, res, FULL


# -- S1 pinned connection
def test_connection_goes_to_the_vetted_address_even_if_dns_changes_its_answer():
    answers = [["93.184.216.34"], ["127.0.0.1"], ["127.0.0.1"]]
    calls = []
    seen = []

    def resolve(host):
        calls.append(host)
        return answers[len(calls) - 1]

    def handler(req):
        seen.append((req.url.host, req.headers.get("host"), req.extensions.get("sni_hostname")))
        return httpx.Response(200, text="ok")
    c = httpx.Client(transport=_PinnedTransport(resolve, httpx.MockTransport(handler)), trust_env=False)
    assert c.get("https://acme.example/").status_code == 200
    assert seen == [("93.184.216.34", "acme.example", "acme.example")] and calls == ["acme.example"]  # resolved once, connected to that answer
    with pytest.raises(_Blocked):
        c.get("https://acme.example/")  # the next answer is loopback: refused at connection time, nothing sent
    assert len(seen) == 1


@pytest.mark.parametrize("bad", [["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["::1"], ["93.184.216.34", "192.168.1.1"], []])
def test_pinned_transport_refuses_any_non_public_answer(bad):
    t = _PinnedTransport(lambda h: bad, httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(_Blocked):
        httpx.Client(transport=t).get("http://acme.example/")


def test_rebinding_site_that_flips_after_the_first_check_reads_nothing_private():
    n = {"i": 0}

    def resolve(host):
        n["i"] += 1
        return ["93.184.216.34"] if n["i"] == 1 else ["127.0.0.1"]
    hits = []
    c = httpx.Client(transport=_PinnedTransport(resolve, httpx.MockTransport(lambda r: (hits.append(str(r.url)), httpx.Response(200, text="x"))[1])))
    out = find_site("A", "https://acme.example", c, None, lambda s: None)  # resolve=None: only the transport vets, as at connection time
    assert all("127.0.0.1" not in h for h in hits) and len(hits) <= 1


def test_default_client_ignores_proxy_environment_and_does_not_follow_redirects(monkeypatch):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(k, "http://127.0.0.1:9")
    c = make_client()
    assert c.trust_env is False and c.follow_redirects is False
    assert isinstance(c._transport, _PinnedTransport)
    assert not c._mounts or all(m is None for m in c._mounts.values())


# -- S3 robots of any content type
def test_robots_disallow_served_with_an_odd_content_type_is_still_obeyed():
    s = Site(robots=("200", "User-agent: *\nDisallow: /\n"))
    orig = s.__call__

    def odd(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nDisallow: /\n", headers={"content-type": "application/octet-stream"})
        return orig(req)
    out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(odd)), PUBLIC, lambda s_: None)
    assert out["status"] == "not read" and "robots" in out["note"]
    assert [p for p in s.calls if p[1] != "/robots.txt"] == []


# -- S9 robots on the redirect target
def test_redirect_to_a_path_robots_disallows_is_not_fetched():
    seen = []

    def h(req):
        seen.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n", headers={"content-type": "text/plain"})
        if req.url.path == "/":
            return httpx.Response(302, headers={"location": "/private/home"})
        return httpx.Response(200, text="<p>a@acme.example</p>", headers={"content-type": "text/html"})
    out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(h)), PUBLIC, lambda s: None)
    assert "/private/home" not in seen and out["status"] == "not read"


# -- S10 caps
def test_gzip_bomb_is_cut_at_the_size_cap():
    bomb = gzip.compress(b"a" * 50_000_000)
    assert len(bomb) < 100_000

    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html", "content-encoding": "gzip"}, stream=httpx.ByteStream(bomb))
    f = contacts._Fetcher(httpx.Client(transport=httpx.MockTransport(h)), None, lambda s: None, "acme.example")
    status, body, _ = f.get("https://acme.example/")
    assert status == 200 and len(body) <= contacts.MAX_BYTES


def test_unknown_content_encoding_and_corrupt_gzip_are_not_parsed():
    def mk(enc, data):
        return lambda req: httpx.Response(200, headers={"content-type": "text/html", "content-encoding": enc}, stream=httpx.ByteStream(data))
    for enc, data in (("br", b"abc"), ("gzip", b"not gzip at all")):
        f = contacts._Fetcher(httpx.Client(transport=httpx.MockTransport(mk(enc, data))), None, lambda s: None, "acme.example")
        assert f.get("https://acme.example/")[1] is None


def test_per_site_wall_clock_cap(monkeypatch):
    f = contacts._Fetcher(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="x", headers={"content-type": "text/html"}))), None, lambda s: None, "acme.example")
    f.deadline = time.monotonic() - 1
    with pytest.raises(contacts.SiteError, match="too long"):
        f.get("https://acme.example/")


# -- S4 S5 S6 S7 S8 sanitiser and drafts
@pytest.mark.parametrize("bad", ["a@b.com\r\nBcc: v@v.com", "a@b.com, v@v.com", "a@b.com\n", "a@..b..com", "a@-x.com", "a b@c.com", "a@b.com;v@v.com", "<a@b.com>", "a@b.c", "\u202ea@b.com", "a@b.com\u202e", "a..b@c.com", "a@b_c.com"])
def test_only_one_plain_address_survives_sanitising(bad):
    row = {"investor": "A LP", "emails": [{"email": bad, "kind": "generic", "same_domain": True}]}
    assert sanitise_contacts({"contacts": [row]})[0]["emails"] == []


def test_good_addresses_pass():
    ok = ["hello@acme.example", "first.last+tag@sub.acme.co.uk", "o'brien@acme.example", "a@b.io"]
    out = sanitise_contacts({"contacts": [{"investor": "A", "emails": [{"email": e} for e in ok]}]})[0]["emails"]
    assert [e["email"] for e in out] == ok


def test_drafts_never_put_two_addresses_or_a_header_injection_in_the_to_line():
    r = res(inv("ALPHA LP", ["1"], filed="2026-11-01"))
    for evil in ("a@b.example\r\nBcc: v@v.example", "a@b.example, v@v.example"):
        t = build_drafts(r, {"contacts": [{"investor": "ALPHA LP", "emails": [{"email": evil, "kind": "generic", "same_domain": True}]}]}, FULL)["text"]
        assert "v@v.example" not in t and "Bcc" not in t and "To: [NO ADDRESS FOUND]" in t


def test_drafts_label_a_recipient_on_another_domain_and_prefer_the_own_domain():
    r = res(inv("ALPHA LP", ["1"], filed="2026-11-01"))
    other = {"email": "attacker@evil.example", "kind": "generic", "same_domain": False, "source_url": "https://acme.example/x"}
    own = {"email": "team@acme.example", "kind": "generic", "same_domain": True, "source_url": "https://acme.example/contact"}
    only = build_drafts(r, {"contacts": [{"investor": "ALPHA LP", "emails": [other]}]}, FULL)["text"]
    assert "OTHER DOMAIN, check it belongs to the investor" in only
    both = build_drafts(r, {"contacts": [{"investor": "ALPHA LP", "website": "https://acme.example/", "emails": [other, own]}]}, FULL)["text"]
    assert "To: team@acme.example" in both and "OTHER DOMAIN" not in both


@pytest.mark.parametrize("field", ["emails", "phones", "contact_pages", "submission_pages", "contact_form_pages", "linkedin_company", "x"])
@pytest.mark.parametrize("val", [5, {"a": 1}, "text", None, [None, 3, [], {}]])
def test_wrong_typed_fields_never_raise(field, val):
    row = sanitise_contacts({"contacts": [{"investor": "A LP", field: val}]})[0]
    assert row["investor"] == "A LP" and row[field] == []


@pytest.mark.parametrize("url", ["http://user:pw@acme.example/", "https://127.0.0.1/", "https://localhost/", "http://10.0.0.1/x", "https://acme.example:8443/", "ftp://acme.example/", "javascript:alert(1)",
                                 "https://acme.example/\u202ex", "https://acme.example/a b", "https://printer.local/", "https://169.254.169.254/latest"])
def test_unsafe_links_are_dropped(url):
    row = sanitise_contacts({"contacts": [{"investor": "A", "website": url, "contact_pages": [url], "emails": [{"email": "a@b.example", "source_url": url}]}]})[0]
    assert row["website"] is None and row["contact_pages"] == [] and row["emails"][0]["source_url"] is None


def test_bidi_and_control_characters_are_removed_from_names_and_notes():
    row = sanitise_contacts({"contacts": [{"investor": "AC\u202eME\x00 LP\u200f", "note": "x\u2066y\r\nz"}]})[0]
    assert row["investor"] == "ACME LP" and row["note"] == "xy z"


# -- V1 best email
def test_best_email_is_own_domain_then_generic_not_the_first_in_the_file():
    a = {"email": "jane@acme.example", "kind": "named", "same_domain": True}
    b = {"email": "info@acme.example", "kind": "generic", "same_domain": True}
    c = {"email": "info@other.example", "kind": "generic", "same_domain": False}
    assert best_email([c, a, b])["email"] == "info@acme.example"
    assert best_email([c, a])["email"] == "jane@acme.example" and best_email([c])["email"] == "info@other.example"
    assert best_email([]) is None and best_email("x") is None and best_email([5, None]) is None


# -- V2
@pytest.mark.parametrize("local", ["investment", "investments", "enquiries", "info", "hello", "office", "team", "contact", "invest", "partnerships", "newbusiness"])
def test_role_addresses_are_generic(local):
    assert _kind(local) == "generic"


def test_a_person_is_still_named():
    assert _kind("jane.doe") == "named" and _kind("jdoe") == "named"


# -- V3
@pytest.mark.parametrize("url,text,kind", [
    ("https://a.example/contact", "", "contact"), ("https://a.example/get-in-touch/", "", "contact"), ("https://a.example/x", "Contact us", "contact"),
    ("https://a.example/pitch", "", "pitch"), ("https://a.example/apply", "", "pitch"), ("https://a.example/x", "Pitch to us", "pitch"), ("https://a.example/founders", "", "pitch"),
    ("https://a.example/news/press-release-we-apply-funding", "", None), ("https://a.example/", "", None), ("https://a.example/current-offers/", "", None),
    ("https://a.example/blog/how-to-contact-investors", "", None), ("https://a.example/portfolio/contact-lens-co", "", None),
    ("https://a.example/x", "Read our press release about contacting founders and how to apply for a long list of things", None),
    ("https://a.example/about/", "", "about"), ("https://a.example/team", "", "about")])
def test_page_kind_matches_whole_path_words_only(url, text, kind):
    assert page_kind(url, text) == kind


# -- V4
def test_phone_numbers_are_one_number_across_formats():
    keys = {_phone_key(x) for x in ("+44 20 7946 0958", "020 7946 0958", "+44 (0)20 7946 0958", "0044 20 7946 0958", "(020) 7946-0958")}
    assert keys == {"442079460958"}
    assert _phone_key("+1 415 555 0100") != _phone_key("+44 20 7946 0958")


def test_find_site_lists_a_phone_once():
    s = Site(pages={"/": '<p>Phone: +44 20 7946 0958</p><a href="/contact">Contact</a>', "/contact": "<p>Tel: 020 7946 0958</p>"})
    out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(s)), PUBLIC, lambda x: None)
    assert len(out["phones"]) == 1
