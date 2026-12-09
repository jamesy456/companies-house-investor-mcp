"""Outreach drafts (v0.6.0 step f): text only, nothing is sent."""
import json
import re

import pytest

from ch_investors import cli, drafts
from ch_investors.drafts import build_drafts

CO = {"1": "HUEL LIMITED", "2": "BREWDOG PLC", "3": "NEW CO LIMITED", "4": "FOUR LIMITED", "5": "FIVE LIMITED"}


def inv(name, nums, typ="investment_vehicle", pct=10.0, method="text", filed="2025-03-04"):
    return {"investor": name, "normalised": name, "type": typ, "companies_held": len(nums),
            "holdings": [{"number": n, "company": CO[n], "shares": 10, "filed": filed, "percent_of_shares": pct, "method": method, "name_check": "unchecked"} for n in nums]}


def res(*invs, **kw):
    base = {"generated": "2026-12-05", "peers": [{"number": n, "name": c} for n, c in CO.items()], "investors": list(invs), "peers_with_shareholder_list": 5,
            "peer_profiles": {}, "share_issues": {}, "list_filed": {}, "flags": {}}
    return {**base, **kw}


FULL = {"name": "Sam Lee", "company": "Oat Co", "about": "We make oat drinks sold in 400 UK shops.", "ask": "Could we have a 20 minute call next week?", "contact": "sam@oat.example"}


def contact(investor, emails=(), **kw):
    return {"investor": investor, "website": "https://x.example/", "status": "found", "emails": list(emails), "contact_pages": [], "submission_pages": [], **kw}


def em(addr, kind="generic", src="https://x.example/contact"):
    return {"email": addr, "kind": kind, "same_domain": True, "source_url": src}


def test_placeholders_and_header_when_nothing_is_supplied():
    o = build_drafts(res(inv("A LP", ["1"])))
    t = o["text"]
    assert t.startswith("DRAFTS ONLY. NOTHING HAS BEEN SENT.") and o["count"] == 1
    assert o["open_placeholders"] == ["[YOUR NAME]", "[YOUR COMPANY]", "[ONE OR TWO SENTENCES ON WHAT YOUR COMPANY DOES]", "[YOUR ASK, for example a 20 minute call]", "[YOUR CONTACT DETAILS]"]
    assert "Still to fill in before you could use these: [YOUR NAME]; [YOUR COMPANY]" in t and "I am [YOUR NAME] at [YOUR COMPANY]." in t and "To: [NO ADDRESS FOUND]" in t
    assert "1 draft(s) have no recipient address yet." in t


def test_supplied_details_are_used_as_written_and_nothing_is_open():
    o = build_drafts(res(inv("A LP", ["1"])), sender=FULL)
    t = o["text"]
    assert o["open_placeholders"] == [] and "Still to fill in" not in t and "[YOUR" not in t
    assert "I am Sam Lee at Oat Co. We make oat drinks sold in 400 UK shops." in t and "Could we have a 20 minute call next week?" in t
    assert "Subject: Introduction from Oat Co" in t and t.rstrip().endswith("[NO ADDRESS FOUND]") is False
    one_missing = build_drafts(res(inv("A LP", ["1"])), sender={**FULL, "ask": "  "})
    assert one_missing["open_placeholders"] == ["[YOUR ASK, for example a 20 minute call]"]


def test_the_only_fact_claimed_is_a_dated_shareholder_listing_and_wording_is_plain():
    t = build_drafts(res(inv("A LP", ["1", "2"])), sender=FULL)["text"]
    assert "Companies House filings list A LP as a shareholder of Huel (list filed 4 Mar 2025) and Brewdog (list filed 4 Mar 2025), so I thought you might be a good person to ask." in t
    low = t.lower()
    for bad in ("invested in", "backed", "recently", "excited", "love what", "i noticed", "congratulat", "\u2014", "\u2013", "!"):
        assert bad not in low, bad
    assert "If this is not relevant, there is no need to reply." in t


@pytest.mark.parametrize("n,expected", [(1, "Huel (list filed"), (3, "Huel (list filed 4 Mar 2025), Brewdog (list filed 4 Mar 2025) and New Co (list filed 4 Mar 2025)"),
                                        (4, "Huel (list filed 4 Mar 2025), Brewdog (list filed 4 Mar 2025), New Co (list filed 4 Mar 2025) and 1 other in the same sector"),
                                        (5, "Huel (list filed 4 Mar 2025), Brewdog (list filed 4 Mar 2025), New Co (list filed 4 Mar 2025) and 2 others in the same sector")])
def test_peer_sentence_by_count(n, expected):
    t = build_drafts(res(inv("A LP", [str(i) for i in range(1, n + 1)])), sender=FULL)["text"]
    assert expected in t


def test_only_real_investors_are_drafted_and_top_is_respected():
    r = res(inv("JANE DOE", ["1"], typ="individual"), inv("CROWDCUBE LIMITED", ["1"]), inv("X NOMINEES LTD", ["1"]), inv("A LP", ["1", "2"]), inv("B LP", ["1"]), inv("C LP", ["2"]))
    o = build_drafts(r, sender=FULL, top=2)
    assert o["investors"] == ["A LP", "B LP"] and o["count"] == 2
    assert "Jane Doe" not in o["text"] and "Crowdcube" not in o["text"] and "Nominees" not in o["text"]
    assert build_drafts(r, sender=FULL, top=25)["count"] == 3


def test_top_and_run_are_validated():
    r = res(inv("A LP", ["1"]))
    for bad in (0, -1, 26, True, 1.5, "3", None):
        with pytest.raises(ValueError):
            build_drafts(r, top=bad)
    for bad in (None, [], "x", {}, {"investors": "x"}):
        with pytest.raises(ValueError):
            build_drafts(bad)
    assert build_drafts(r, top=25)["count"] == 1 and build_drafts(r, top=1)["count"] == 1


def test_no_investors_says_so():
    o = build_drafts(res())
    assert o["count"] == 0 and "No investor with a shareholder list entry was found to draft for." in o["text"]


def test_recipient_comes_from_the_contacts_result_and_is_labelled():
    r = res(inv("ALPHA CAPITAL LIMITED", ["1"]), inv("BETA LP", ["1"]), inv("GAMMA LP", ["1"]))
    ct = {"contacts": [contact("Alpha Capital Ltd", [em("pitch@alpha.example", src="https://alpha.example/contact"), em("jane@alpha.example", "named", "https://alpha.example/team")], website="https://alpha.example/"),
                       contact("Beta LP", [em("jane.b@beta.example", "named", "https://beta.example/team")], website="https://beta.example/"),
                       contact("Gamma LP", [], contact_pages=["https://gamma.example/contact"], website="https://gamma.example/")]}
    t = build_drafts(r, ct, FULL)["text"]
    assert "To: pitch@alpha.example  (generic address; found on https://alpha.example/contact)" in t
    assert "jane@alpha.example" not in t                          # only the best address, never the whole list
    assert "To: jane.b@beta.example  (NAMED PERSON, use only for what the site publishes it for; found on https://beta.example/team)" in t
    assert "To: [NO ADDRESS FOUND]" in t and "Try the page at https://gamma.example/contact." in t
    assert "1 draft(s) have no recipient address yet." in t


def test_contacts_input_that_is_the_wrong_shape_is_refused_or_ignored_not_trusted():
    r = res(inv("A LP", ["1"]))
    assert "To: [NO ADDRESS FOUND]" in build_drafts(r, None, FULL)["text"]
    for ct in ([], "x", {"contacts": "x"}, {"nope": 1}):
        with pytest.raises(ValueError, match="contacts"):
            build_drafts(r, ct, FULL)
    for ct in ({"contacts": [None, 5, {"investor": 3}, {"investor": "A LP", "emails": [None]}, {"investor": "A LP", "emails": [{"email": 5}]}, {"investor": "A LP", "emails": 5, "phones": {}, "x": 3}]},):
        assert "To: [NO ADDRESS FOUND]" in build_drafts(r, ct, FULL)["text"]


def test_text_from_outside_is_cleaned_to_one_line():
    r = res(inv("EVIL LP\nSubject: Fake\r\nBcc: x@y.example\x00", ["1"]))
    ct = {"contacts": [contact(r["investors"][0]["investor"], [em("a@b.example", src="https://x.example/\nBcc: z@y.example")])]}
    t = build_drafts(r, ct, {**FULL, "about": "line one\nline two\x07", "name": "Sam\nLee"})["text"]
    assert "\nSubject: Fake" not in t and "\nBcc:" not in t and "\x00" not in t and "\x07" not in t and "\r" not in t
    assert "I am Sam Lee at Oat Co. line one line two" in t
    long = build_drafts(res(inv("A LP", ["1"])), sender={**FULL, "about": "x" * 2000})["text"]
    assert "x" * 601 not in long


def test_notes_for_you_flag_the_risks():
    r = res(inv("SCAN LP", ["1"], method="ocr"), inv("PARENT LTD", ["2"], pct=70.0), inv("TSG A LP", ["3"]), inv("TSG B LP", ["4"]))
    r["fund_families"] = [{"family": "TSG", "member_keys": ["TSG A LP", "TSG B LP"], "member_count": 2, "members": ["TSG A LP", "TSG B LP"], "combined_pct": None}]
    t = build_drafts(r, None, FULL)["text"]
    assert "read from a scanned filing and may be misspelt" in t
    assert "holds over 50% of a peer, so it may be a parent company" in t
    assert "Same fund family as TSG B LP, also drafted here: one manager" in t and "Same fund family as TSG A LP, also drafted here" in t
    assert t.count("It is listed on one peer only.") == 4
    assert all("For you (not part of the email):" in blk for blk in t.split("=" * 70)[2::2])


def test_notes_are_not_part_of_the_email_body():
    t = build_drafts(res(inv("A LP", ["1"], method="ocr")), sender=FULL)["text"]
    email, notes = t.split("For you (not part of the email):")
    body = email[email.index("Hello,"):]
    assert "scanned" not in body and "scanned" in notes
    assert t.count("For you: 1 draft(s) use an investor name read from a scanned filing") == 1  # one line in the file header


def test_saved_scorecard_is_used_when_present_and_rebuilt_when_not():
    r = res(inv("A LP", ["1", "2"]), inv("B LP", ["1"]))
    from ch_investors.analysis import scorecard
    r["analysis"] = {"scorecard": scorecard(r)}
    assert build_drafts(r, sender=FULL)["investors"] == ["A LP", "B LP"]
    r2 = res(inv("A LP", ["1", "2"]), inv("B LP", ["1"]))
    assert build_drafts(r2, sender=FULL)["investors"] == ["A LP", "B LP"]
    r3 = {**r2, "analysis": "junk"}
    assert build_drafts(r3, sender=FULL)["count"] == 2


def test_module_cannot_send_anything():
    src = open(drafts.__file__, encoding="utf-8").read()
    for word in ("smtplib", "httpx", "socket", "requests", "urllib", "subprocess", "gmail"):
        assert word not in src


def test_cli_drafts(tmp_path, capsys):
    run = tmp_path / "run.json"
    run.write_text(json.dumps(res(inv("A LP", ["1", "2"]), inv("B LP", ["1"]))), encoding="utf-8")
    ct = tmp_path / "c.json"
    ct.write_text(json.dumps({"contacts": [contact("A LP", [em("info@a.example")])]}), encoding="utf-8")
    out = tmp_path / "d.txt"
    assert cli.main(["drafts", "--from-json", str(run), "--contacts-json", str(ct), "--out", str(out), "--top", "1", "--name", "Sam Lee", "--company", "Oat Co", "--about", "We make oat drinks.", "--ask", "A short call?", "--contact-details", "sam@oat.example"]) == 0
    err = capsys.readouterr().err
    assert "wrote" in err and "1 draft(s). Nothing was sent." in err and "Still to fill in" not in err
    t = out.read_text(encoding="utf-8")
    assert "To: info@a.example" in t and "I am Sam Lee at Oat Co. We make oat drinks." in t and "B LP" not in t
    # refuses to overwrite, and again with --overwrite; missing placeholders are reported
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(out)]) == 2 and "already exists" in capsys.readouterr().err
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(out), "--overwrite"]) == 0 and "Still to fill in: [YOUR NAME]" in capsys.readouterr().err
    # bad inputs
    assert cli.main(["drafts", "--from-json", str(tmp_path / "none.json"), "--out", str(tmp_path / "x.txt")]) == 2 and "cannot read --from-json" in capsys.readouterr().err
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert cli.main(["drafts", "--from-json", str(bad), "--out", str(tmp_path / "x.txt")]) == 2 and "not valid JSON" in capsys.readouterr().err
    assert cli.main(["drafts", "--from-json", str(run), "--contacts-json", str(bad), "--out", str(tmp_path / "x.txt")]) == 2 and "--contacts-json" in capsys.readouterr().err
    notrun = tmp_path / "n.json"
    notrun.write_text("[]", encoding="utf-8")
    assert cli.main(["drafts", "--from-json", str(notrun), "--out", str(tmp_path / "x.txt")]) == 2 and "rank result" in capsys.readouterr().err
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(tmp_path / "x.txt"), "--top", "26"]) == 2 and "at most 25" in capsys.readouterr().err
    with pytest.raises(SystemExit) as e:
        cli.main(["drafts", "--from-json", str(run), "--out", str(tmp_path / "x.txt"), "--top", "0"])
    assert e.value.code == 2
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(tmp_path / "no" / "x.txt")]) == 2 and "folder" in capsys.readouterr().err
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(run), "--overwrite"]) == 2 and "is one of the input files" in capsys.readouterr().err
    assert json.loads(run.read_text())["investors"], "the input run must be untouched"
    assert not (tmp_path / "x.txt").exists()


def test_mcp_tool(tmp_path):
    from ch_investors import server
    r = json.dumps(res(inv("A LP", ["1"])))
    out = json.loads(server.draft_outreach(r, sender_name="Sam Lee", company="Oat Co", about="We make oat drinks.", ask="A call?", contact_details="sam@oat.example"))
    assert out["count"] == 1 and out["open_placeholders"] == [] and "I am Sam Lee at Oat Co." in out["text"]
    ct = json.dumps({"contacts": [contact("A LP", [em("info@a.example")])]})
    assert "To: info@a.example" in json.loads(server.draft_outreach(r, ct))["text"]
    assert "error" in json.loads(server.draft_outreach("{bad"))
    assert "error" in json.loads(server.draft_outreach(r, "{bad"))
    assert "error" in json.loads(server.draft_outreach("[]"))
    assert "error" in json.loads(server.draft_outreach(r, top=0)) and "error" in json.loads(server.draft_outreach(r, top=26))
    assert "error" in json.loads(server.draft_outreach("x" * 20_000_001))


def test_a_hand_edited_saved_scorecard_is_still_filtered_and_used_as_saved():
    r = res(inv("A LP", ["1"]), inv("B LP", ["2"]))
    card = lambda **k: {"investor": "A LP", "kind": "Investor", "type": "investment_vehicle", "target_rank": 1, "family": None, "companies": ["HUEL LIMITED"], "peers_held": 1, "fit_score": 77, "fit_label": "High", **k}  # noqa: E731
    r["analysis"] = {"scorecard": [card(investor="JANE DOE", type="individual"), card(investor="NOM", kind="Platform / nominee"), card(investor="NOTARGET", target_rank=None),
                                   card(investor="B LP"), card(investor="GONE LP", companies=["BREWDOG PLC"]), card(investor="EMPTY LP", companies=[])]}
    o = build_drafts(r, sender=FULL)
    assert o["investors"] == ["B LP", "Gone LP"]                       # the saved order and values are used as saved; unlisted holdings fall back to the card's companies
    assert "fit 77 High" in o["text"] and "Brewdog" in o["text"] and "(list filed" not in o["text"].split("Gone LP")[1].split("For you")[0]
    assert "Jane Doe" not in o["text"] and "Nom" not in o["text"] and "Notarget" not in o["text"] and "Empty" not in o["text"]
