"""Round 16 fixes (a14)."""
import os

import pytest

from ch_investors.analysis import family_key
from ch_investors.contacts import (SiteError, _is_press, best_email, clean_website, match_contacts, sanitise_contacts)
from ch_investors.drafts import _ask_sentence, _first_name, build_drafts
from test_a11 import _invs, _row
from test_drafts import contact, em, inv, res


# 1 prefix match
def test_a_full_manager_name_matches_the_one_investor_it_starts():
    rows = sanitise_contacts({"contacts": [_row(investor="DSG Consumer Partners")]})
    kept, un = match_contacts(rows, _invs("OTHER LP", "DSG CONSUMER PARTNERS III LP"))
    assert [r["investor"] for r in kept] == ["DSG CONSUMER PARTNERS III LP"] and un == []


def test_a_one_word_stem_with_one_candidate_still_matches_nothing():
    rows = sanitise_contacts({"contacts": [_row(investor="Highland")]})
    kept, un = match_contacts(rows, _invs("HIGHLAND EUROPE III LP", "OTHER LP"))
    assert kept == [] and un == ["Highland"]


def test_two_candidates_without_a_family_do_not_match_by_prefix():
    rows = sanitise_contacts({"contacts": [_row(investor="Acme Capital")]})
    kept, un = match_contacts(rows, _invs("ACME CAPITAL ONE LTD", "ACME CAPITAL TWO LTD"))
    assert kept == [] and un == ["Acme Capital"]


def test_a_prefix_match_does_not_take_an_investor_an_exact_name_took():
    rows = sanitise_contacts({"contacts": [_row(investor="DSG Consumer Partners III LP"), _row(investor="DSG Consumer Partners")]})
    kept, un = match_contacts(rows, _invs("DSG CONSUMER PARTNERS III LP"))
    assert len(kept) == 1 and un == ["DSG Consumer Partners"]


# 2 press note in drafts
def test_a_draft_to_a_press_address_says_so_and_names_the_pitch_page():
    c = contact("A LP", emails=[em("press@x.example")], submission_pages=["https://x.example/pitch"])
    t = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [c]})["text"]
    assert "press or media address" in t and "https://x.example/pitch" in t


def test_a_draft_to_a_press_address_with_no_page_says_none_found():
    c = contact("A LP", emails=[em("news@x.example")])
    t = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [c]})["text"]
    assert "press or media address" in t and "No pitch or submission page was found" in t


def test_a_draft_to_a_normal_address_has_no_press_note():
    t = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [contact("A LP", emails=[em("hello@x.example")])]})["text"]
    assert "press or media" not in t


# 6 role mailboxes
@pytest.mark.parametrize("local", ["privacy", "dpo", "gdpr", "data-protection", "noreply", "no-reply", "donotreply", "abuse", "security", "billing", "unsubscribe", "complaints"])
def test_role_mailboxes_are_generic(local):
    rows = sanitise_contacts({"contacts": [_row(investor="A", emails=[{"email": f"{local}@acme.example"}])]})
    assert rows[0]["emails"][0]["kind"] == "generic"


@pytest.mark.parametrize("local", ["noreply", "no-reply", "abuse", "dpo", "privacy", "NoReply", "no.reply"])
def test_best_email_never_suggests_these(local):
    assert best_email([{"email": f"{local}@a.example", "kind": "generic", "same_domain": True}]) is None


def test_best_email_skips_a_no_reply_for_a_real_one():
    ems = [{"email": "noreply@a.example", "kind": "generic", "same_domain": True}, {"email": "info@a.example", "kind": "generic", "same_domain": True}]
    assert best_email(ems)["email"] == "info@a.example"


# 7 greeting stoplist
@pytest.mark.parametrize("addr", ["de.silva@a.example", "venture.partners@a.example", "early.stage@a.example", "data.protection@a.example", "van.dijk@a.example", "le.roux@a.example", "jane.privacy@a.example"])
def test_particles_and_common_words_give_no_first_name(addr):
    assert _first_name(addr) == ""


def test_ordinary_names_still_greet():
    assert _first_name("jane.doe@a.example") == "Jane" and _first_name("tom.stagg@a.example") == "Tom"


# 8 ask sentence
@pytest.mark.parametrize("ask,want", [
    ("Thursday 3pm call", "I would like to ask for a Thursday 3pm call."),
    ("Zoom call", "I would like to ask for a Zoom call."),
    ("IT call", "I would like to ask for an IT call."),
    ("Jane's intro", "I would like to ask for Jane's intro."),
    ("10 minutes", "I would like to ask for 10 minutes of your time."),
    ("10 minutes of your time", "I would like to ask for 10 minutes of your time."),
    ("Intro call", "I would like to ask for an intro call."),
    ("Call me", "Please call me."),
    ("15 minute call", "I would like to ask for a 15 minute call."),
    ("The chance to talk", "I would like to ask for the chance to talk."),
    ("A call", "I would like to ask for a call."),
    ("advice", "I would like to ask for advice.")])
def test_ask_sentence_keeps_names_and_reads_well(ask, want):
    assert _ask_sentence(ask) == want


# 9 per-key hosts in a contacts file
def test_contact_pages_must_be_on_the_investors_own_site():
    r = _row(investor="A", contact_pages=["https://acme.example/c", "https://evil.example/c"], submission_pages=["https://evil.example/s", "https://www.acme.example/s"],
             linkedin_company=["https://www.linkedin.com/company/acme", "https://evil.example/in"], x=["https://x.com/acme", "https://twitter.com/acme", "https://evil.example/x"])
    out = sanitise_contacts({"contacts": [r]})[0]
    assert out["contact_pages"] == ["https://acme.example/c"] and out["submission_pages"] == ["https://www.acme.example/s"]
    assert out["linkedin_company"] == ["https://www.linkedin.com/company/acme"] and out["x"] == ["https://x.com/acme", "https://twitter.com/acme"]


def test_a_look_alike_domain_is_not_linkedin():
    out = sanitise_contacts({"contacts": [_row(investor="A", linkedin_company=["https://notlinkedin.com/company/a", "https://linkedin.com.evil.example/company/a"])]})[0]
    assert out["linkedin_company"] == []


# 10 websites
@pytest.mark.parametrize("host", ["0x7f.1", "127.1", "a.b", "1.2.3.4", "0x7f000001", "10.1", "localhost", "a.1"])
def test_odd_hosts_are_refused_early(host):
    with pytest.raises(SiteError):
        clean_website(host)


@pytest.mark.parametrize("host", ["com.ng", "co.ke", "com.ar", "com.co", "pythonanywhere.com"])
def test_more_shared_endings_are_refused(host):
    with pytest.raises(SiteError, match="shared public domain"):
        clean_website(host)


def test_real_sites_under_those_endings_are_fine():
    assert clean_website("acme.com.ng")[1] == "acme.com.ng" and clean_website("acme.co.ke")[1] == "acme.co.ke"


# 12 transparency
def test_draft_has_a_contact_placeholder_and_source_line():
    c = contact("A LP", emails=[em("hello@x.example", src="https://x.example/contact")])
    o = build_drafts(res(inv("A LP", ["1"])), contacts={"contacts": [c]}, sender={"name": "S", "company": "C", "about": "A.", "ask": "A call"})
    assert "[YOUR CONTACT DETAILS]" in o["open_placeholders"] and "I found your address on https://x.example/contact." in o["text"]


def test_supplied_contact_details_close_the_placeholder():
    o = build_drafts(res(inv("A LP", ["1"])), sender={"name": "S", "company": "C", "about": "A.", "ask": "A call", "contact": "s@c.example"})
    assert o["open_placeholders"] == [] and "s@c.example" in o["text"]


def test_no_address_found_means_no_source_line():
    assert "I found your address" not in build_drafts(res(inv("A LP", ["1"])))["text"]


# 13 survivors from round 15
def test_arabic_numbered_fund_stem_is_a_family():
    assert family_key("SEEDCAMP 4 LP") == family_key("SEEDCAMP 5 LP") == "SEEDCAMP"


def test_news_is_a_press_local():
    assert _is_press("news@a.example") and _is_press("News@a.example")


def test_a_generic_press_address_loses_to_a_named_non_press_one():
    ems = [{"email": "press@a.example", "kind": "generic", "same_domain": True}, {"email": "jane.doe@a.example", "kind": "named", "same_domain": True}]
    assert best_email(ems)["email"] == "jane.doe@a.example"


def test_a_generic_press_address_beats_a_named_press_one_only_by_order():
    ems = [{"email": "info@a.example", "kind": "generic", "same_domain": True}, {"email": "press@a.example", "kind": "generic", "same_domain": True}]
    assert best_email(ems)["email"] == "info@a.example"


# 14 safe xlsx write
def _tiny(tmp_path, **kw):
    from ch_investors.export import write_xlsx
    return write_xlsx(res(inv("A LP", ["1"])), str(tmp_path / "o.xlsx"), **kw)


def test_xlsx_write_refuses_an_existing_file(tmp_path):
    (tmp_path / "o.xlsx").write_bytes(b"x")
    with pytest.raises(FileExistsError):
        _tiny(tmp_path)
    assert (tmp_path / "o.xlsx").read_bytes() == b"x"


def test_xlsx_write_refuses_a_symlink_even_with_overwrite(tmp_path):
    target = tmp_path / "secret.txt"
    target.write_text("keep")
    os.symlink(target, tmp_path / "o.xlsx")
    for kw in ({}, {"overwrite": True}):
        with pytest.raises(OSError):
            _tiny(tmp_path, **kw)
    assert target.read_text() == "keep"


def test_xlsx_write_refuses_a_dangling_symlink(tmp_path):
    os.symlink(tmp_path / "nowhere", tmp_path / "o.xlsx")
    with pytest.raises(OSError):
        _tiny(tmp_path)
    assert not (tmp_path / "nowhere").exists()


def test_xlsx_overwrite_replaces_a_plain_file(tmp_path):
    (tmp_path / "o.xlsx").write_bytes(b"x")
    _tiny(tmp_path, overwrite=True)
    assert (tmp_path / "o.xlsx").read_bytes()[:2] == b"PK"


def test_xlsx_new_file_is_written(tmp_path):
    _tiny(tmp_path)
    assert (tmp_path / "o.xlsx").read_bytes()[:2] == b"PK"


# 5 the "newer issue could not be read" clause needs a priced round
def _issues(monkeypatch, filings, texts):
    from ch_investors import allotments
    from ch_investors.db import Cache
    class C:
        def filing_history(self, n, category=None, limit=25):
            return [{"type": "SH01", "transaction_id": t, "date": d, "links": {"document_metadata": m}} for t, d, m in filings]

        def document_pdf(self, meta):
            return meta

    monkeypatch.setattr(allotments, "pdf_text", lambda b: texts[b])
    return allotments.share_issues(C(), Cache(":memory:"), "N1", lambda n, t: f"https://x/{t}")


def _good(price):
    from test_v05 import sh01_lines
    return "\n".join(sh01_lines(1000, 1, price))


def test_a_newer_unreadable_issue_is_noted_when_a_priced_round_exists(monkeypatch):
    r = _issues(monkeypatch, [("T2", "2026-05-01", "bad"), ("T1", "2025-05-01", "ok")], {"bad": "", "ok": _good(8.0)})
    assert r["latest"] and "newer share issue filed" in r["note"] and r["note"].count("newer share issue") == 1


def test_no_newer_clause_when_there_is_no_priced_round(monkeypatch):
    r = _issues(monkeypatch, [("T2", "2026-05-01", "bad")], {"bad": ""})
    assert r["latest"] is None and "newer share issue filed" not in r["note"]


def test_no_newer_clause_when_the_unreadable_issue_is_older_than_the_priced_one(monkeypatch):
    r = _issues(monkeypatch, [("T2", "2026-05-01", "ok"), ("T1", "2011-05-01", "bad")], {"bad": "", "ok": _good(8.0)})
    assert r["latest"] and "newer share issue filed" not in r["note"]


# 3 summary bullets sit level with the first line of their text
def test_summary_bullets_are_top_aligned(tmp_path):
    from openpyxl import load_workbook
    from ch_investors.export import write_xlsx
    p = _tiny(tmp_path)
    ws = load_workbook(p)["Summary"]
    bullets = [c for c in ws["A"] if c.value == "•"]
    assert bullets and all(c.alignment.vertical == "top" for c in bullets)


def test_check_row_heights_follow_the_measured_width_rule(tmp_path):
    import math
    from ch_investors.export import build_tables
    s = build_tables(res(inv("A LP", ["1"])))[0]
    total = sum(c.width for c in s.cols[1:])
    cap = int((total - 4) * 1.3)
    checks = [(i, r[1]) for i, r in enumerate(s.rows) if s.row_styles[i] == "check"]
    assert checks
    heights = {i: h for (i, c0, c1, h) in s.merges}
    for i, text in checks:
        assert heights[i] == 15.0 * max(1, math.ceil(len(text) / cap))


def test_summary_check_height_uses_the_measured_characters_per_unit():
    from ch_investors.analysis import peer_quality, scorecard, summary
    from ch_investors.views import summary_table
    r = res(inv("A LP", ["1"]))
    sm = summary(r, scorecard(r), peer_quality(r))
    probe = summary_table(r, sm)
    cap = int((sum(c.width for c in probe.cols[1:]) - 4) * 1.3)
    sm["check_groups"] = [("", ["x" * cap, "x" * (cap + 1)])]
    t = summary_table(r, sm)
    hs = [h for (i, c0, c1, h) in t.merges if t.row_styles[i] == "check"]
    assert hs[-2:] == [15.0, 30.0]


def test_peers_cell_names_a_newer_unread_issue_after_a_priced_one():
    from ch_investors.views import peers_table
    lt = {"cash_total_gbp": 1000.0, "date": "2025-05-01", "price_gbp": 2.0}
    r = res(inv("A LP", ["1"]), share_issues={"1": {"latest": lt, "rounds": [lt], "unread_newer": "2026-09-21", "note": ""}})
    q = [{"number": "1", "name": "HUEL LIMITED", "has_list": True, "verdict": "OK", "flags": [], "investors_found": 1}]
    cells = [row for row in peers_table(r, q).rows][0]
    assert any("a newer issue filed" in str(c) and "could not be read" in str(c) for c in cells)


@pytest.mark.parametrize("host", ["0x7f.1", "127.1", "10.1", "1.2.3.4"])
def test_numeric_hosts_are_called_ip_addresses(host):
    with pytest.raises(SiteError, match="not an IP address"):
        clean_website(host)
