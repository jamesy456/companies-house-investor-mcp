"""Round 17 fixes (a15)."""
import os

import pytest

from ch_investors import cli
from ch_investors.analysis import why_they_matter
from ch_investors.contacts import best_email, match_contacts, sanitise_contacts
from ch_investors.drafts import HEADER, _ask_sentence, build_drafts
from ch_investors.export import write_csv, write_xlsx
from ch_investors.fileio import safe_write, safe_write_text
from test_a11 import _invs, _row
from test_drafts import contact, em, inv, res
from test_v05 import ranked, v5, svc5, cli_env  # noqa: F401  (fixtures)


# 1 every writer is exclusive and symlink safe
def test_safe_write_new_existing_and_overwrite(tmp_path):
    p = str(tmp_path / "a.txt")
    safe_write_text(p, "one")
    with pytest.raises(FileExistsError):
        safe_write_text(p, "two")
    assert open(p).read() == "one"
    safe_write_text(p, "three", overwrite=True)
    assert open(p).read() == "three"


def test_safe_write_bom_and_bytes_are_kept(tmp_path):
    p = str(tmp_path / "b.csv")
    safe_write_text(p, "a,b\r\n", bom=True)
    assert open(p, "rb").read() == b"\xef\xbb\xbfa,b\r\n"
    safe_write(str(tmp_path / "c.bin"), b"\x00\x01")
    assert open(tmp_path / "c.bin", "rb").read() == b"\x00\x01"


@pytest.mark.parametrize("overwrite", [False, True])
def test_safe_write_refuses_live_and_dangling_symlinks(tmp_path, overwrite):
    keep = tmp_path / "keep.txt"
    keep.write_text("keep")
    os.symlink(keep, tmp_path / "live")
    os.symlink(tmp_path / "nowhere", tmp_path / "dangling")
    for name in ("live", "dangling"):
        with pytest.raises(OSError):
            safe_write_text(str(tmp_path / name), "x", overwrite=overwrite)
    assert keep.read_text() == "keep" and not (tmp_path / "nowhere").exists()


def _res():
    return res(inv("A LP", ["1"]))


@pytest.mark.parametrize("sibling", [False, True])
def test_write_csv_refuses_symlinks_for_both_files(tmp_path, sibling):
    keep = tmp_path / "keep.txt"
    keep.write_text("keep")
    p = tmp_path / "o.csv"
    link = tmp_path / ("o-holdings.csv" if sibling else "o.csv")
    os.symlink(tmp_path / "nowhere", link)
    for ow in (False, True):
        with pytest.raises(OSError):
            write_csv(_res(), str(p), overwrite=ow)
    assert not (tmp_path / "nowhere").exists()


def test_write_csv_exclusive_without_overwrite_and_replaces_with_it(tmp_path):
    p = str(tmp_path / "o.csv")
    write_csv(_res(), p)
    with pytest.raises(FileExistsError):
        write_csv(_res(), p)
    (tmp_path / "o.csv").write_text("old")
    write_csv(_res(), p, overwrite=True)
    assert open(p, encoding="utf-8-sig").read() != "old"


def _cli_run(tmp_path, argv):
    return cli.main(argv)


def test_cli_text_writers_use_the_safe_writer(tmp_path):
    for fn in (cli._write_text, cli._write_text_bom):
        link = str(tmp_path / f"{fn.__name__}.l")
        os.symlink(str(tmp_path / "gone"), link)
        for ow in (False, True):
            with pytest.raises(OSError):
                fn(link, "x", ow)
        ex = str(tmp_path / f"{fn.__name__}.t")
        fn(ex, "x")
        with pytest.raises(FileExistsError):
            fn(ex, "y")
        fn(ex, "z", True)
        assert open(ex, encoding="utf-8-sig").read() == "z"
    assert not (tmp_path / "gone").exists()


def test_cli_drafts_out_refuses_a_symlink_even_with_overwrite(tmp_path, capsys):
    import json
    run = tmp_path / "run.json"
    run.write_text(json.dumps(res(inv("A LP", ["1"]))), encoding="utf-8")
    keep = tmp_path / "keep.txt"
    keep.write_text("keep")
    out = tmp_path / "d.txt"
    os.symlink(keep, out)
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(out), "--overwrite"]) == 2
    assert keep.read_text() == "keep"


def test_cli_contacts_files_refuse_a_symlink(tmp_path, capsys, monkeypatch):
    import ch_investors.cli as c
    keep = tmp_path / "keep.txt"
    keep.write_text("keep")
    for name in ("j.json", "c.csv"):
        os.symlink(keep, tmp_path / name)
    with pytest.raises(OSError):
        c._write_text(str(tmp_path / "j.json"), "{}", True)
    with pytest.raises(OSError):
        c._write_text_bom(str(tmp_path / "c.csv"), "x", True)
    assert keep.read_text() == "keep"


def test_xlsx_still_safe(tmp_path):
    os.symlink(tmp_path / "gone", tmp_path / "o.xlsx")
    with pytest.raises(OSError):
        write_xlsx(_res(), str(tmp_path / "o.xlsx"))


# 2 never suggest
@pytest.mark.parametrize("local", ["gdpr", "data-protection", "data.protection", "dataprotection", "security", "billing", "unsubscribe", "complaints", "donot-reply", "do-notreply", "do.notreply", "do_not_reply", "Do-Not-Reply", "no.reply"])
def test_more_mailboxes_are_never_suggested(local):
    assert best_email([{"email": f"{local}@a.example", "kind": "generic", "same_domain": True}]) is None


# 3 linkedin host
def test_finder_linkedin_needs_the_real_host():
    from ch_investors.contacts import parse_page
    html = '<a href="https://notlinkedin.com/company/acme">x</a><a href="https://uk.linkedin.com/company/acme2">y</a><a href="https://linkedin.com/company/acme3">z</a>'
    out = parse_page(html, "https://acme.example/")
    assert out["linkedin"] == ["https://www.linkedin.com/company/acme2", "https://www.linkedin.com/company/acme3"]


# 4 and 8 ask sentence
@pytest.mark.parametrize("ask,want", [
    ("Zoom", "I would like to ask for Zoom."), ("Teams", "I would like to ask for Teams."), ("Meet", "I would like to ask for Meet."),
    ("short call to discuss", "I would like to ask for a short call to discuss."),
    ("call about the round", "I would like to ask for a call about the round."),
    ("intro call next week", "I would like to ask for an intro call next week."),
    ("Zoom call", "I would like to ask for a Zoom call.")])
def test_ask_sentence_a15(ask, want):
    assert _ask_sentence(ask) == want


# 5 header
def test_header_has_a_gdpr_pecr_line():
    assert any("UK GDPR and PECR" in h and "not sent" in h for h in HEADER)
    assert "UK GDPR and PECR" in build_drafts(_res())["text"]


# 6 long names get enough height
def test_summary_top_row_is_tall_enough_for_a_long_unbroken_name():
    from ch_investors.views import summary_table
    from ch_investors.analysis import peer_quality, scorecard, summary
    name = "HIGHLAND EUROPE GPGP III LIMITED ACTING AS GENERAL PARTNER OF HIGHLAND EUROPE TECHNOLOGY GROWTH CO-INVEST 5 LP"
    r = res(inv(name, ["1"]))
    sm = summary(r, scorecard(r), peer_quality(r))
    t = summary_table(r, sm)
    i = next(i for i, row in enumerate(t.rows) if row[1] and "Highland" in str(row[1]))
    assert t.heights.get(i, 0) >= 14.5 * 3


# 7 wording
def _card(svc5):
    from test_v05 import _vehicles
    r = _vehicles(svc5, ["TSG7 A AIV II (CAYMAN) L.P.", "TSG7 A AIV III (CAYMAN) L.P.", "ZED VENTURES LLC"])
    return next(s for s in r["analysis"]["summary"]["top"] if s["family"])


def test_one_other_fund_reads_the_other_fund(svc5):
    a = why_they_matter(_card(svc5))
    assert "Same family as the other TSG7 fund in this export" in a and "other 1" not in a


def test_several_other_funds_are_counted(svc5):
    a = why_they_matter({**_card(svc5), "family_size": 4})
    assert "Same family as the other 3 TSG7 funds in this export" in a


# 9 press labelled and not counted
def test_press_only_contact_is_labelled_press_and_not_usable():
    from ch_investors.views import contacts_table
    from ch_investors.analysis import peer_quality, scorecard, summary
    c = {**contact("A LP", emails=[em("press@x.example")]), "matched_by": None}
    r = res(inv("A LP", ["1"]), inv("B LP", ["1"]), contacts=[c, contact("B LP", emails=[em("hello@x.example")])])
    row = contacts_table(r).rows[0]
    assert "Press" in row and "Generic" not in row
    facts = dict(summary(r, scorecard(r), peer_quality(r))["facts"])
    f = facts["Investors with a published email"]
    assert f.startswith("1 of the 2 investors") and "1 press only, not counted" in f


def test_a_never_suggested_address_is_not_usable():
    from ch_investors.analysis import peer_quality, scorecard, summary
    r = res(inv("A LP", ["1"]), contacts=[contact("A LP", emails=[em("noreply@x.example")])])
    f = dict(summary(r, scorecard(r), peer_quality(r))["facts"])["Investors with a published email"]
    assert f.startswith("0 of the 1 investors")


# 11 survivors from a14
def test_a_prefix_must_end_at_a_word():
    rows = sanitise_contacts({"contacts": [_row(investor="Acme Capital")]})
    kept, un = match_contacts(rows, _invs("ACME CAPITALISM FUND LP"))
    assert kept == [] and un == ["Acme Capital"]


def test_a_single_referent_is_not_labelled_a_fund_family():
    rows = sanitise_contacts({"contacts": [_row(investor="DSG Consumer Partners", note="found")]})
    kept, _ = match_contacts(rows, _invs("DSG CONSUMER PARTNERS III LP"))
    assert kept[0].get("matched_by") != "fund family" and "fund family" not in kept[0]["note"]


def test_one_exact_row_goes_to_one_investor_only():
    rows = sanitise_contacts({"contacts": [_row(investor="ACME LP")]})
    kept, un = match_contacts(rows, _invs("ACME LP", "ACME LP"))
    assert len(kept) == 1 and un == []


def test_overwrite_truncates_a_longer_old_file(tmp_path):
    p = str(tmp_path / "t.txt")
    safe_write_text(p, "a much longer first version")
    safe_write_text(p, "short", overwrite=True)
    assert open(p).read() == "short"


def test_rank_outputs_are_exclusive_even_if_the_early_check_is_skipped(cli_env, tmp_path, capsys, monkeypatch):
    """The up-front exists check can race; the writers themselves must still refuse an existing file without --overwrite, and replace it with it."""
    for name in ("o.csv", "o-holdings.csv", "o.md", "o.json"):
        (tmp_path / name).write_text("OLD")
    real_exists = os.path.exists
    monkeypatch.setattr(cli.os.path, "exists", lambda p: False if str(p).startswith(str(tmp_path)) else real_exists(p))
    args = ["rank", "--peers", "10000001", "--csv", str(tmp_path / "o.csv"), "--summary", str(tmp_path / "o.md"), "--save-json", str(tmp_path / "o.json")]
    cli.main(args)
    assert all((tmp_path / n).read_text() == "OLD" for n in ("o.csv", "o-holdings.csv", "o.md", "o.json"))
    assert cli.main(args + ["--overwrite"]) == 0
    assert all((tmp_path / n).read_text() != "OLD" for n in ("o.csv", "o-holdings.csv", "o.md", "o.json"))


def test_drafts_out_is_exclusive_even_if_the_early_check_is_skipped(tmp_path, monkeypatch, capsys):
    import json
    run = tmp_path / "run.json"
    run.write_text(json.dumps(res(inv("A LP", ["1"]))), encoding="utf-8")
    out = tmp_path / "d.txt"
    out.write_text("OLD")
    real_exists = os.path.exists
    monkeypatch.setattr(cli.os.path, "exists", lambda p: False if str(p) == str(out) else real_exists(p))
    assert cli.main(["drafts", "--from-json", str(run), "--out", str(out)]) == 2
    assert out.read_text() == "OLD"


def test_two_other_funds_use_the_plural(svc5):
    a = why_they_matter({**_card(svc5), "family_size": 3})
    assert "Same family as the other 2 TSG7 funds in this export" in a
