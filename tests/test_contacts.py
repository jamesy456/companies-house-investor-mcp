"""Contact finder (v0.6.0 step e). No network: every site is a MockTransport."""
import csv
import io
import json

import httpx
import pytest

from ch_investors import contacts
from ch_investors.contacts import SiteError, clean_website, find_contacts, find_site, parse_page

PUBLIC = lambda h: ["93.184.216.34"]  # noqa: E731

HOME = """<html><head><title>Acme</title><style>.a{content:"x@style.com"}</style><script>var e="hidden@script.com";</script></head><body>
<a href="/contact-us">Contact us</a> <a href="/about">About</a> <a href="/pitch">Pitch to us</a> <a href="/blog/post-1">Blog</a>
<a href="https://www.linkedin.com/company/acme-capital/?trk=x">LinkedIn</a> <a href="https://www.linkedin.com/in/jane-doe">Jane</a>
<a href="https://twitter.com/acmecap">X</a> <a href="https://twitter.com/share?url=x">share</a>
<p>Phone: +44 20 7946 0958</p></body></html>"""
CONTACT = """<a href="mailto:Hello@acme.example?subject=hi">mail</a> <p>Jane Doe: jane.doe@acme.example</p> <p>press: info@other.example</p>
<img src="logo@2x.png"> <form><textarea name=m></textarea></form> <a href="tel:+442079460958">call</a>"""


class Site:
    def __init__(self, pages=None, robots=("404", ""), calls=None):
        self.pages = pages if pages is not None else {"/": HOME, "/contact-us": CONTACT, "/about": "<p>We back founders. team@acme.example</p>", "/pitch": "<p>Send your deck</p>"}
        self.robots, self.calls = robots, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append((req.url.host, req.url.path, req.headers.get("user-agent")))
        if req.url.path == "/robots.txt":
            st, body = self.robots
            return httpx.Response(int(st) if st.isdigit() else 200, text=body)
        if req.url.path in self.pages:
            v = self.pages[req.url.path]
            return v if isinstance(v, httpx.Response) else httpx.Response(200, text=v, headers={"content-type": "text/html; charset=utf-8"})
        return httpx.Response(404)


def run(site, url="https://acme.example/", resolve=PUBLIC, name="Acme Capital"):
    sleeps = []
    c = httpx.Client(transport=httpx.MockTransport(site))
    out = find_site(name, url, c, resolve, sleeps.append)
    return out, sleeps


# -- website validation ------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["", "  ", None, 5, "ftp://acme.example", "javascript:alert(1)", "http://127.0.0.1/", "http://10.0.0.5", "http://[::1]/", "localhost", "http://localhost:8080",
                                 "http://user:pw@acme.example", "https://acme.example:8443", "http://acme", "https://intranet.local", "http://a b.example", "https://-x.example",
                                 "http://" + "a" * 400 + ".com", "https://acme..example", "https://exa$mple.com", "file:///etc/passwd", "http://169.254.169.254/latest", "https://x.invalid"])
def test_clean_website_refuses(raw):
    with pytest.raises(SiteError):
        clean_website(raw)


def test_clean_website_accepts_and_normalises():
    assert clean_website("acme.example") == ("https://acme.example/", "acme.example")
    assert clean_website(" HTTP://WWW.Acme.Example/About?x=1#f ") == ("http://www.acme.example/About", "www.acme.example")
    assert clean_website("https://acme.example:443/")[1] == "acme.example"
    assert clean_website("https://acme.example./")[1] == "acme.example"


# -- page parsing -------------------------------------------------------------------------

def test_parse_page_emails_phones_links_and_junk():
    p = parse_page(HOME + CONTACT, "https://acme.example/")
    assert p["emails"] == ["hello@acme.example", "jane.doe@acme.example", "info@other.example"]
    assert "hidden@script.com" not in p["emails"] and "x@style.com" not in p["emails"] and not any("2x" in e for e in p["emails"])
    assert p["phones"] == ["+442079460958"] and p["form"] is True and p["protected_email"] is False
    assert p["linkedin"] == ["https://www.linkedin.com/company/acme-capital"] and p["x"] == ["https://x.com/acmecap"]
    assert ("https://acme.example/contact-us", "Contact us") in p["links"]


def test_parse_page_edge_cases():
    assert parse_page("", "https://a.example/")["emails"] == []
    assert parse_page("<<<>>><a href='mailto:'>x</a><a>", "https://a.example/")["emails"] == []
    assert parse_page('<a data-cfemail="abc" href="/cdn-cgi/l/email-protection">[email&#160;protected]</a>', "https://a.example/")["protected_email"] is True
    assert parse_page("<p>write to a@b.co.uk, or x@y.example.</p>", "https://a.example/")["emails"] == ["a@b.co.uk", "x@y.example"]
    assert parse_page("<p>Call 20250101 or ref 123456789012345678</p>", "https://a.example/")["phones"] == []
    assert parse_page("<p>Tel: 020 7946 0958</p>", "https://a.example/")["phones"] == ["02079460958"]
    assert parse_page("<p>Tel: 12345</p>", "https://a.example/")["phones"] == []
    assert parse_page("<p>Tel: 1234 5678 9012 3456 78</p>", "https://a.example/")["phones"] == []
    assert parse_page("<p>Tel: 123 456 789</p>", "https://a.example/")["phones"] == ["123456789"]
    p = parse_page('<a href="mailto:a@b.example,c@d.example">m</a><a href="javascript:void(0)">j</a><a href="data:text/html,x">d</a>', "https://a.example/")
    assert p["emails"] == ["a@b.example", "c@d.example"] and p["links"] == []
    assert parse_page('<a href="https://x.com/home">h</a><a href="https://x.com/i/status/1">s</a>', "https://a.example/")["x"] == []
    assert parse_page('<a href="https://www.linkedin.com/company/">c</a>', "https://a.example/")["linkedin"] == []
    assert parse_page('<a href="https://www.linkedin.com/school/uni-x/">c</a>', "https://a.example/")["linkedin"] == ["https://www.linkedin.com/school/uni-x"]
    assert parse_page("<form><input></form>", "https://a.example/")["form"] is False


def test_named_and_generic_emails():
    assert contacts._kind("info") == "generic" and contacts._kind("Pitch") == "generic" and contacts._kind("info+vc") == "generic"
    assert contacts._kind("jane.doe") == "named" and contacts._kind("j") == "named"


# -- the crawl ---------------------------------------------------------------------------

def test_find_site_happy_path_provenance_and_order():
    s = Site()
    out, sleeps = run(s)
    assert out["status"] == "found" and out["website"] == "https://acme.example/"
    assert [e["email"] for e in out["emails"]] == ["hello@acme.example", "team@acme.example", "jane.doe@acme.example", "info@other.example"]
    by = {e["email"]: e for e in out["emails"]}
    assert by["hello@acme.example"]["source_url"] == "https://acme.example/contact-us" and by["hello@acme.example"]["kind"] == "generic" and by["hello@acme.example"]["same_domain"] is True
    assert by["jane.doe@acme.example"]["kind"] == "named" and by["info@other.example"]["same_domain"] is False
    assert [p["number"] for p in out["phones"]] == ["+442079460958"] and out["phones"][0]["source_url"] == "https://acme.example/"
    assert out["contact_pages"] == ["https://acme.example/contact-us"] and out["submission_pages"] == ["https://acme.example/pitch"]
    assert out["contact_form_pages"] == ["https://acme.example/contact-us"]
    assert out["linkedin_company"] == ["https://www.linkedin.com/company/acme-capital"] and out["x"] == ["https://x.com/acmecap"]
    assert "named addresses are a person's" in out["note"]
    assert all(p["status"] == "read" for p in out["pages_read"]) and len(out["pages_read"]) == 4  # home, contact, pitch, about (blog is not a candidate)
    assert all(h == "acme.example" and ua.startswith("ch-investors-contact-finder/") for h, _, ua in s.calls)
    assert not any(p == "/blog/post-1" for _, p, _ in s.calls)
    assert len(sleeps) == len(s.calls) - 1 and all(0 < x <= contacts.DELAY for x in sleeps)  # one polite pause between requests (robots.txt included)


def test_nothing_is_guessed_when_a_site_publishes_no_email():
    s = Site(pages={"/": "<p>Welcome to Acme</p>"})
    out, _ = run(s)
    assert out["status"] == "nothing found" and out["emails"] == [] and out["phones"] == []
    assert "none published an email" in out["note"]
    # fallback paths were tried (and 404) because the homepage had no candidate links, within the page cap
    assert [p for _, p, _ in s.calls if p != "/robots.txt"][:2] == ["/", "/contact"]
    assert len([1 for _, p, _ in s.calls if p != "/robots.txt"]) <= contacts.MAX_PAGES


def test_page_cap_and_candidate_order():
    links = "".join(f'<a href="/contact-{i}">Contact {i}</a>' for i in range(12)) + '<a href="/about">About</a>'
    pages = {"/": links, **{f"/contact-{i}": f"<p>a{i}@acme.example</p>" for i in range(12)}, "/about": "<p>x@acme.example</p>"}
    s = Site(pages=pages)
    out, _ = run(s)
    fetched = [p for _, p, _ in s.calls if p != "/robots.txt"]
    assert len(fetched) == contacts.MAX_PAGES == 5 and "/about" not in fetched  # contact pages first, about last
    assert len(out["emails"]) == 4


def test_email_list_is_capped_and_says_so():
    body = "".join(f"<p>p{i}@acme.example</p>" for i in range(14))
    out, _ = run(Site(pages={"/": body}))
    assert len(out["emails"]) == contacts.MAX_EMAILS and "4 more address(es) not shown" in out["note"]


def test_robots_rules():
    # 404 means no rules; a disallowed page is skipped, an allowed one read
    s = Site(robots=("200", "User-agent: *\nDisallow: /contact-us\n"))
    out, _ = run(s)
    assert any(p["status"] == "skipped (robots.txt)" and p["url"].endswith("/contact-us") for p in out["pages_read"])
    assert not any(p == "/contact-us" for _, p, _ in s.calls) and "hello@acme.example" not in [e["email"] for e in out["emails"]]
    # homepage disallowed: nothing but robots.txt is fetched
    s = Site(robots=("200", "User-agent: *\nDisallow: /\n"))
    out, _ = run(s)
    assert out["status"] == "not read" and "robots.txt asks" in out["note"] and [p for _, p, _ in s.calls] == ["/robots.txt"]
    # a rule for our own agent name counts
    s = Site(robots=("200", "User-agent: ch-investors-contact-finder\nDisallow: /\n"))
    assert run(s)[0]["status"] == "not read"
    # 403 on robots.txt, 500 and a dropped connection: fetch nothing else
    for st, word in (("403", "refuses"), ("500", "could not be read"), ("503", "could not be read")):
        s = Site(robots=(st, ""))
        out, _ = run(s)
        assert out["status"] == "not read" and word in out["note"] and [p for _, p, _ in s.calls] == ["/robots.txt"]

    def boom(req):
        raise httpx.ConnectError("down")
    out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(boom)), PUBLIC, lambda s: None)
    assert out["status"] == "not read" and "robots.txt could not be read" in out["note"]


def test_homepage_failures():
    out, _ = run(Site(pages={"/": httpx.Response(500)}))
    assert out["status"] == "not read" and "HTTP 500" in out["note"]
    out, _ = run(Site(pages={}))
    assert out["status"] == "not read" and "HTTP 404" in out["note"]
    out, _ = run(Site(pages={"/": httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})}))
    assert out["status"] == "not read" and "not a web page" in out["note"]


def test_redirects_stay_on_the_site_and_are_bounded():
    # http -> https and www on the same site are followed
    def h(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.host == "acme.example":
            return httpx.Response(301, headers={"location": "https://www.acme.example/"})
        return httpx.Response(200, text="<p>info@acme.example</p>", headers={"content-type": "text/html"})
    out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(h)), PUBLIC, lambda s: None)
    assert out["status"] == "found" and out["emails"][0]["email"] == "info@acme.example" and out["pages_read"][0]["url"] == "https://www.acme.example/"
    # a redirect to another website, to localhost, to a metadata address or to a non-web scheme is not followed
    for target in ("https://evil.example/", "http://localhost/", "http://169.254.169.254/", "ftp://acme.example/x", "https://acme.example:8080/"):
        hits = []

        def off(req, target=target):
            hits.append(str(req.url))
            return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(302, headers={"location": target})
        out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(off)), PUBLIC, lambda s: None)
        assert out["status"] == "not read" and hits == ["https://acme.example/robots.txt", "https://acme.example/"], target
    # an endless chain of redirects stops
    n = []

    def loop(req):
        n.append(1)
        return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(302, headers={"location": "/again"})
    out = find_site("A", "https://acme.example", httpx.Client(transport=httpx.MockTransport(loop)), PUBLIC, lambda s: None)
    assert out["status"] == "not read" and "too many redirects" in out["note"] and contacts.MAX_REDIRECTS == 3 and len(n) == 5  # robots.txt, then the homepage and 3 redirects


def test_hosts_that_resolve_to_private_addresses_are_refused_before_any_request():
    for ip in ("127.0.0.1", "10.1.2.3", "192.168.0.1", "169.254.169.254", "::1", "fc00::1", "0.0.0.0", "100.64.0.1"):
        s = Site()
        out, _ = run(s, resolve=lambda h, ip=ip: [ip])
        assert out["status"] == "not read" and "public internet address" in out["note"] and s.calls == [], ip
    s = Site()
    out, _ = run(s, resolve=lambda h: ["93.184.216.34", "10.0.0.1"])  # one private answer is enough to refuse
    assert out["status"] == "not read" and s.calls == []
    assert run(Site(), resolve=lambda h: [])[0]["status"] == "not read"


def test_oversized_pages_are_cut_not_loaded_whole():
    big = "<p>" + "x" * (contacts.MAX_BYTES * 3) + "</p><p>late@acme.example</p>"
    out, _ = run(Site(pages={"/": "<p>early@acme.example</p>" + big}))
    assert [e["email"] for e in out["emails"]] == ["early@acme.example"]


def test_streaming_stops_at_the_byte_cap():
    pulled = []

    def chunks():
        for i in range(10_000):
            pulled.append(i)
            yield b"x" * 10_000
    out, _ = run(Site(pages={"/": httpx.Response(200, content=chunks(), headers={"content-type": "text/html"})}))
    assert len(pulled) <= contacts.MAX_BYTES // 10_000 + 1 and out["status"] == "nothing found"


def test_junk_addresses_are_dropped():
    html = "<p>a@example.com b@sentry.io c@wixpress.com logo@2x.png sprite@icons.svg real@acme.example</p>"
    assert parse_page(html, "https://a.example/")["emails"] == ["real@acme.example"]


def test_robots_group_for_our_agent_name_beats_the_star_group():
    s = Site(robots=("200", "User-agent: *\nDisallow: /\n\nUser-agent: ch-investors-contact-finder\nAllow: /\n"))
    assert run(s)[0]["status"] == "found"


def test_protected_email_site_is_reported_not_decoded():
    out, _ = run(Site(pages={"/": '<a class="__cf_email__" data-cfemail="0a1b2c" href="/cdn-cgi/l/email-protection">[email protected]</a>'}))
    assert out["emails"] == [] and "hides its email" in out["note"]


def test_bad_site_does_not_stop_the_others_and_dedupes(monkeypatch):
    s = Site()
    c = httpx.Client(transport=httpx.MockTransport(s))
    res = find_contacts([{"investor": "Bad", "website": "http://127.0.0.1"}, {"investor": "Acme Capital", "website": "acme.example"}, {"investor": " acme   capital ", "website": "https://acme.example/"}], c, PUBLIC, lambda x: None)
    assert [e["status"] for e in res["contacts"]] == ["not read", "found"] and len(res["contacts"]) == 2
    assert res["contacts"][0]["website"] is None and len(res["caveats"]) == 4 and res["generated"][:2] == "20"


def test_find_contacts_validates_input():
    for bad in (None, [], "x", [1], [{"website": "a.example"}], [{"investor": "", "website": "a.example"}], [{"investor": "x" * 201, "website": "a.example"}], [{"investor": 5}]):
        with pytest.raises(ValueError):
            find_contacts(bad)
    with pytest.raises(ValueError, match="at most 25"):
        find_contacts([{"investor": f"I{i}", "website": "a.example"} for i in range(26)])
    exactly = find_contacts([{"investor": f"I{i}", "website": "http://127.0.0.1"} for i in range(25)])
    assert len(exactly["contacts"]) == 25


# -- table, CSV, workbook, CLI, MCP -------------------------------------------------------

def _res():
    out, _ = run(Site())
    bad = {"investor": "=HYPERLINK(\"http://evil\")", "website": None, "status": "not read", "note": "robots.txt could not be read, so nothing was fetched", "pages_read": [], "emails": [], "phones": [],
           "linkedin_company": [], "x": [], "contact_pages": [], "submission_pages": [], "contact_form_pages": [], "protected_email_pages": []}
    return {"contacts": [out, bad], "generated": "2026-12-05", "caveats": contacts.CAVEATS}


def test_contacts_table_columns_and_rows():
    from ch_investors.views import contacts_table
    t = contacts_table(_res())
    heads = [c.header for c in t.cols]
    row = dict(zip(heads, t.rows[0], strict=True))
    assert row["Best email"] == "hello@acme.example" and row["Email type"] == "Generic" and row["Phone"] == "+442079460958"
    assert row["Other emails (kind, domain)"] == "team@acme.example (generic, same domain); jane.doe@acme.example (named, same domain); info@other.example (generic, other domain)"
    assert row["Contact page"].url == "https://acme.example/contact-us" and row["Email found on"].url == "https://acme.example/contact-us"
    assert row["Pitch or apply page"].url.endswith("/pitch") and row["LinkedIn (company)"].url.endswith("acme-capital") and row["X"].url == "https://x.com/acmecap"
    empty = dict(zip(heads, t.rows[1], strict=True))
    assert empty["Website"] is None and empty["Best email"] == "no email published" and empty["Status"] == "not read" and empty["Contact page"] is None
    res = _res()
    res["contacts"][0]["emails"] = [{"email": "a@other.example", "kind": "named", "same_domain": False, "source_url": "https://acme.example/"}]
    assert dict(zip(heads, contacts_table(res).rows[0], strict=True))["Email type"] == "Named person, other domain, check it belongs to the investor"


def test_contacts_csv_is_safe_and_has_plain_urls():
    from ch_investors.export import contacts_to_csv
    rows = list(csv.reader(io.StringIO(contacts_to_csv(_res()))))
    assert rows[0][0] == "Investor" and rows[1][1] == "https://acme.example/" and rows[1][3] == "hello@acme.example"
    assert rows[2][0] == "'=HYPERLINK(\"http://evil\")"  # a leading = is defanged so a spreadsheet never runs it


def test_contacts_workbook_opens_with_one_tab_links_and_no_formula(tmp_path):
    import openpyxl
    from ch_investors.export import write_contacts_xlsx
    p = write_contacts_xlsx(_res(), str(tmp_path / "c.xlsx"))
    wb = openpyxl.load_workbook(p)
    assert wb.sheetnames == ["Contacts"]
    ws = wb["Contacts"]
    assert ws["A1"].value == "Investor" and ws["D2"].value == "hello@acme.example" and ws["B2"].hyperlink.target == "https://acme.example/"
    assert ws["A3"].data_type == "s" and str(ws["A3"].value).startswith("=HYPERLINK") and ws.freeze_panes == "B2"
    assert wb.properties.title == "Investor contacts"


def test_cli_contacts(tmp_path, monkeypatch, capsys):
    from ch_investors import cli
    seen = {}

    def fake(sites, *a, **k):
        seen["sites"] = sites
        return _res()
    monkeypatch.setattr(contacts, "find_contacts", fake)
    sf = tmp_path / "s.txt"
    sf.write_text("# comment\n\nAcme Capital | acme.example\nBeta | https://beta.example/x?a=b\n", encoding="utf-8")
    out = tmp_path / "o"
    out.mkdir()
    rc = cli.main(["contacts", "--site", "Gamma=https://g.example/?q=1", "--sites-file", str(sf), "--csv", str(out / "c.csv"), "--xlsx", str(out / "c.xlsx"), "--save-json", str(out / "c.json")])
    cap = capsys.readouterr()
    assert rc == 0 and seen["sites"] == [{"investor": "Gamma", "website": "https://g.example/?q=1"}, {"investor": "Acme Capital", "website": "acme.example"}, {"investor": "Beta", "website": "https://beta.example/x?a=b"}]
    assert "email hello@acme.example [generic] found on https://acme.example/contact-us" in cap.out and "Nothing has been sent to anyone." in cap.out
    assert (out / "c.csv").exists() and (out / "c.xlsx").exists() and json.loads((out / "c.json").read_text())["contacts"][0]["status"] == "found"
    # refuses to overwrite, same-file outputs, missing folder, bad lines, no sites
    assert cli.main(["contacts", "--site", "A=a.example", "--csv", str(out / "c.csv")]) == 2 and "already exists" in capsys.readouterr().err
    assert cli.main(["contacts", "--site", "A=a.example", "--csv", str(out / "c.csv"), "--overwrite"]) == 0
    capsys.readouterr()
    assert cli.main(["contacts", "--site", "A=a.example", "--csv", str(out / "x"), "--xlsx", str(out / "x")]) == 2 and "same file" in capsys.readouterr().err
    assert cli.main(["contacts", "--site", "A=a.example", "--csv", str(tmp_path / "no" / "x.csv")]) == 2 and "folder" in capsys.readouterr().err
    assert cli.main(["contacts", "--site", "nonsense"]) == 2 and "NAME=URL" in capsys.readouterr().err
    bad = tmp_path / "bad.txt"
    bad.write_text("no separator here\n", encoding="utf-8")
    assert cli.main(["contacts", "--sites-file", str(bad)]) == 2 and "line 1" in capsys.readouterr().err
    assert cli.main(["contacts", "--sites-file", str(tmp_path / "missing.txt")]) == 2
    with pytest.raises(SystemExit) as e:
        cli.main(["contacts"])
    assert e.value.code == 2
    assert cli.main(["contacts", "--site", "A=a.example", "--json"]) == 0 and json.loads(capsys.readouterr().out)["contacts"][0]["investor"] == "Acme Capital"


def test_cli_contacts_reports_too_many_sites(monkeypatch, capsys):
    from ch_investors import cli
    args = ["contacts"] + [x for i in range(26) for x in ("--site", f"I{i}=a.example")]
    assert cli.main(args) == 2 and "at most 25" in capsys.readouterr().err


def test_mcp_tool(monkeypatch):
    from ch_investors import server
    monkeypatch.setattr(contacts, "find_contacts", lambda sites, *a, **k: _res())
    out = json.loads(server.find_investor_contacts([{"investor": "Acme Capital", "website": "acme.example"}]))
    assert out["contacts"][0]["status"] == "found" and out["csv"].startswith("Investor,Website") and "Nothing has been sent" in " ".join(out["caveats"])
    monkeypatch.undo()
    assert "error" in json.loads(server.find_investor_contacts([]))
    assert "error" in json.loads(server.find_investor_contacts([{"investor": "", "website": "x.example"}]))


def test_contact_and_pitch_page_lists_are_capped_at_three():
    links = "".join(f'<a href="/contact-{i}">Contact</a><a href="/pitch-{i}">Pitch</a>' for i in range(6))
    out, _ = run(Site(pages={"/": links}))
    assert len(out["contact_pages"]) == 3 and len(out["submission_pages"]) == 3
