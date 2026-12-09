"""Round 18 fixes (a16)."""
import json
import os
import stat

import pytest

from ch_investors import cli, export
from ch_investors.contacts import _is_press, best_email
from ch_investors.drafts import _article, _ask_sentence
from ch_investors.export import _wrapped_lines, write_csv
from ch_investors.fileio import preflight, safe_write, safe_write_text
from test_drafts import inv, res


def _left_over(folder):
    return [n for n in os.listdir(folder) if n.startswith(".tmp-")]


# 1 temp file then move into place
def test_no_temp_file_is_left_and_mode_is_private(tmp_path):
    p = str(tmp_path / "a.txt")
    safe_write_text(p, "x")
    safe_write_text(p, "y", overwrite=True)
    assert _left_over(tmp_path) == [] and stat.S_IMODE(os.stat(p).st_mode) == 0o600 and open(p).read() == "y"


@pytest.mark.parametrize("overwrite", [False, True])
def test_a_failed_write_leaves_no_partial_file_and_no_temp(tmp_path, monkeypatch, overwrite):
    p = tmp_path / "a.txt"
    if overwrite:
        p.write_text("OLD")
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "disk")))
    with pytest.raises(OSError):
        safe_write_text(str(p), "new", overwrite=overwrite)
    assert _left_over(tmp_path) == [] and (p.read_text() == "OLD" if overwrite else not p.exists())


def test_no_overwrite_never_replaces_a_file_that_appears_late(tmp_path, monkeypatch):
    p = tmp_path / "a.txt"
    real = os.link
    def late(src, dst):
        p.write_text("OTHER")  # another process creates the name just before the link
        return real(src, dst)
    monkeypatch.setattr(os, "link", late)
    with pytest.raises(FileExistsError):
        safe_write_text(str(p), "new")
    assert p.read_text() == "OTHER" and _left_over(tmp_path) == []


def test_no_hard_links_fails_without_leaving_an_output(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "link", lambda s, d: (_ for _ in ()).throw(OSError(1, "not permitted")))
    p = str(tmp_path / "a.txt")
    with pytest.raises(OSError, match="not permitted"):
        safe_write_text(p, "x")
    assert not os.path.exists(p) and _left_over(tmp_path) == []


def test_failed_hard_link_preserves_a_name_that_appears_late(tmp_path, monkeypatch):
    p = tmp_path / "a.txt"
    def nolink(src, dst):
        p.write_text("OTHER")  # no hard links here, and someone creates the name first
        raise OSError(1, "not permitted")
    monkeypatch.setattr(os, "link", nolink)
    with pytest.raises(OSError, match="not permitted"):
        safe_write_text(str(p), "new")
    assert p.read_text() == "OTHER" and _left_over(tmp_path) == []


def test_overwrite_refuses_a_hard_linked_file_and_says_why(tmp_path):
    a = tmp_path / "a.txt"
    a.write_text("data")
    os.link(a, tmp_path / "b.txt")
    with pytest.raises(OSError, match="hard link"):
        safe_write_text(str(a), "new", overwrite=True)
    assert a.read_text() == "data" and (tmp_path / "b.txt").read_text() == "data"


def test_overwrite_refuses_a_fifo_and_a_folder(tmp_path):
    os.mkfifo(tmp_path / "f")
    (tmp_path / "d").mkdir()
    for name in ("f", "d"):
        with pytest.raises(OSError, match="not a regular file"):
            safe_write_text(str(tmp_path / name), "x", overwrite=True)


def test_preflight_reasons(tmp_path):
    (tmp_path / "a").write_text("x")
    os.symlink(tmp_path / "gone", tmp_path / "dang")
    assert preflight(str(tmp_path / "new")) is None and preflight(str(tmp_path / "new"), True) is None
    assert preflight(str(tmp_path / "a")) == "already exists" and preflight(str(tmp_path / "a"), True) is None
    for ow in (False, True):
        assert "symbolic link" in preflight(str(tmp_path / "dang"), ow)


def test_symlink_to_a_target_is_never_written_through(tmp_path):
    keep = tmp_path / "keep"
    keep.write_text("keep")
    os.symlink(keep, tmp_path / "l")
    for ow in (False, True):
        with pytest.raises(OSError):
            safe_write(str(tmp_path / "l"), b"x", ow)
    assert keep.read_text() == "keep" and os.path.islink(tmp_path / "l")


# 2 preflight before the slow run
@pytest.fixture
def slow_run(monkeypatch):
    from ch_investors import service
    calls = []
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.setattr(service.InvestorService, "rank_investors", lambda self, *a, **k: calls.append(1) or {})
    return calls


@pytest.mark.parametrize("flag", ["--csv", "--xlsx", "--summary", "--save-json"])
@pytest.mark.parametrize("ow", [[], ["--overwrite"]])
def test_rank_refuses_a_dangling_symlink_output_before_the_run(tmp_path, capsys, slow_run, flag, ow):
    link = tmp_path / "out.x"
    os.symlink(tmp_path / "gone", link)
    assert cli.main(["rank", "--peers", "1", flag, str(link)] + ow) == 2
    assert slow_run == [] and "symbolic link" in capsys.readouterr().err and not (tmp_path / "gone").exists()


def test_rank_refuses_a_symlinked_holdings_sibling_before_the_run(tmp_path, capsys, slow_run):
    os.symlink(tmp_path / "gone", tmp_path / "o-holdings.csv")
    assert cli.main(["rank", "--peers", "1", "--csv", str(tmp_path / "o.csv"), "--overwrite"]) == 2
    assert slow_run == [] and "o-holdings.csv" in capsys.readouterr().err


def test_contacts_refuses_a_symlink_output_before_the_run(tmp_path, capsys, monkeypatch):
    from ch_investors import contacts
    seen = []
    monkeypatch.setattr(contacts, "find_contacts", lambda sites: seen.append(1) or {"contacts": []})
    sites = tmp_path / "s.txt"
    sites.write_text("Acme LP | https://acme.example\n")
    os.symlink(tmp_path / "gone", tmp_path / "c.json")
    for ow in ([], ["--overwrite"]):
        rc = cli.main(["contacts", "--sites-file", str(sites), "--save-json", str(tmp_path / "c.json")] + ow)
        assert rc == 2 and seen == []


def test_drafts_refuses_a_dangling_symlink_with_and_without_overwrite(tmp_path, capsys):
    run = tmp_path / "run.json"
    run.write_text(json.dumps(res(inv("A LP", ["1"]))), encoding="utf-8")
    os.symlink(tmp_path / "gone", tmp_path / "d.txt")
    for ow in ([], ["--overwrite"]):
        assert cli.main(["drafts", "--from-json", str(run), "--out", str(tmp_path / "d.txt")] + ow) == 2
    assert "symbolic link" in capsys.readouterr().err and not (tmp_path / "gone").exists()


def test_drafts_checks_the_output_before_reading_the_input(tmp_path, capsys):
    os.symlink(tmp_path / "gone", tmp_path / "d.txt")
    assert cli.main(["drafts", "--from-json", str(tmp_path / "missing.json"), "--out", str(tmp_path / "d.txt")]) == 2
    err = capsys.readouterr().err
    assert "symbolic link" in err and "missing.json" not in err


def test_server_xlsx_refuses_a_dangling_symlink_before_the_run(tmp_path, monkeypatch):
    from ch_investors import server
    called = []
    monkeypatch.setattr(server, "svc", lambda: called.append(1))
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    link = tmp_path / "o.xlsx"
    os.symlink(tmp_path / "gone", link)
    out = json.loads(server.export_ranked_investors(peer_companies=["x"], destination="xlsx", file_path=str(link)))
    assert "symbolic link" in out["error"] and not called


# 3 csv pair
def test_csv_pair_checks_both_names_before_writing_either(tmp_path):
    os.symlink(tmp_path / "gone", tmp_path / "o-holdings.csv")
    with pytest.raises(OSError, match="o-holdings.csv"):
        write_csv(res(inv("A LP", ["1"])), str(tmp_path / "o.csv"))
    assert not (tmp_path / "o.csv").exists()


def test_csv_pair_names_the_first_file_when_the_second_write_fails(tmp_path, monkeypatch):
    real = export.__dict__.get("to_csv")
    n = {"i": 0}
    import ch_investors.fileio as fio
    orig = fio.safe_write_text
    def second_fails(p, text, overwrite=False, bom=False):
        n["i"] += 1
        if n["i"] == 2:
            raise OSError(28, "No space left on device")
        return orig(p, text, overwrite, bom)
    monkeypatch.setattr(fio, "safe_write_text", second_fails)
    with pytest.raises(OSError) as e:
        write_csv(res(inv("A LP", ["1"])), str(tmp_path / "o.csv"))
    assert "o.csv was already written" in str(e.value) and (tmp_path / "o.csv").exists()


# 5 ask sentence
@pytest.mark.parametrize("ask,want", [
    ("8am call", "I would like to ask for an 8am call."), ("11 minute call", "I would like to ask for an 11 minute call."),
    ("18 minute call", "I would like to ask for an 18 minute call."), ("15 minute call", "I would like to ask for a 15 minute call."),
    ("80 minute call", "I would like to ask for an 80 minute call."), ("12 minute call", "I would like to ask for a 12 minute call."),
    ("hour-long call", "I would like to ask for an hour-long call."), ("one-hour call", "I would like to ask for a one-hour call."),
    ("uni call", "I would like to ask for a uni call."), ("user call", "I would like to ask for a user call."),
    ("HR call", "I would like to ask for an HR call."), ("IT call", "I would like to ask for an IT call."),
    ("MBA chat", "I would like to ask for an MBA chat."), ("UK call", "I would like to ask for a UK call."), ("VC call", "I would like to ask for a VC call."),
    ("Hour", "I would like to ask for an hour of your time."), ("half an hour", "I would like to ask for half an hour of your time."),
    ("Minute", "I would like to ask for a minute of your time."),
    ("Calendly link", "I would like to ask for a Calendly link."), ("Slack", "I would like to ask for Slack."),
    ("May 3pm call", "I would like to ask for a May 3pm call."), ("May I call you?", "May I call you?"), ("Will you call me", "Will you call me?"),
    ("a quick\r\ncall", "I would like to ask for a quick call."), ("Call me\nback", "Please call me back."), ("a call\x00\x07", "I would like to ask for a call.")])
def test_ask_sentence_a16(ask, want):
    assert _ask_sentence(ask) == want and "\n" not in _ask_sentence(ask)


@pytest.mark.parametrize("frag,art", [("HR call", "an"), ("IT call", "an"), ("FAQ call", "an"), ("UK call", "a"), ("US call", "a"), ("8 call", "an"), ("11 call", "an"), ("110 call", "a")])
def test_article_rule_for_acronyms_and_numbers(frag, art):
    assert _article(frag) == art


# 6 mailboxes
@pytest.mark.parametrize("local", ["postmaster", "mailer-daemon", "webmaster", "legal", "compliance", "careers", "jobs", "recruitment", "hr", "complaint", "complaints",
                                   "noreply-alerts", "no-reply.updates", "donotreply2", "dpo-office", "privacy-team", "privacyteam"])
def test_more_role_and_prefixed_mailboxes_are_never_suggested(local):
    assert best_email([{"email": f"{local}@a.example", "kind": "generic", "same_domain": True}]) is None


def test_a_name_that_only_looks_similar_is_still_suggested():
    for local in ("hrtom", "jane.doe", "legalist", "jobsworth", "privatejet"):
        got = best_email([{"email": f"{local}@a.example", "kind": "named", "same_domain": True}])
        assert got is not None and got["email"] == f"{local}@a.example"


@pytest.mark.parametrize("local", ["pressoffice", "press-office", "press.office", "pressteam", "Press.Office"])
def test_press_office_spellings_are_press(local):
    assert _is_press(f"{local}@a.example")


# 8 row height
def test_a_long_title_case_name_gets_four_lines_in_the_investor_column():
    name = "Highland Europe GPGP III Limited Acting As General Partner of Highland Europe Technology Growth Fund III Limited Partnership"
    assert _wrapped_lines(name, 38) >= 4


# 9 months
def test_list_age_is_in_months_even_for_many_years():
    import re
    from ch_investors import analysis
    from test_v05 import _run
    flags = " ".join(analysis.peer_quality(_run(generated="2026-12-05", list_filed={"1": "2020-03-01", "2": "2026-11-01"}))[0]["flags"])
    assert re.search(r"list is \d+ months old", flags) and "years old" not in flags


def test_investors_check_column_is_wide_enough_for_the_long_text():
    from ch_investors.analysis import scorecard
    from ch_investors.views import investors_table
    r = res(inv("A LP", ["1"]))
    t = investors_table(r, scorecard(r), True)
    assert {c.header: c.width for c in t.cols}["Check"] == 44


def test_user_call_still_takes_a():
    assert _article("user call") == "a" and _article("use case") == "a"
