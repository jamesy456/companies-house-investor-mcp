"""v0.4.2 regression tests (mutation-checked by hand when written; not re-run for later versions)."""
import json

import httpx
import pytest

from conftest import make_cs01
from ch_investors import cli
from ch_investors.export import SheetsError, create_google_sheet, safe
from ch_investors.funding import extract_investors


# 1. extract CLI: a valid PDF with no list is not an error
def test_extract_cli_valid_pdf_without_list_exits_zero(tmp_path, capsys):
    f = tmp_path / "nolist.pdf"
    f.write_bytes(make_cs01("ALPHA DRINKS LIMITED", "10000001", [], 0, with_list=False))
    assert cli.main(["extract", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["holdings"] == []


def test_extract_cli_valid_pdf_with_list_exits_zero(tmp_path, capsys):
    f = tmp_path / "list.pdf"
    f.write_bytes(make_cs01("ALPHA DRINKS LIMITED", "10000001", [("NEWCO LIMITED", 1000, "ORDINARY")], 1000))
    assert cli.main(["extract", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["holdings"]


# 2. Title-case "Will"/"May" before a verb hedges; the names/months stay safe
@pytest.mark.parametrize("word", ["Will", "May", "WILL", "may"])
@pytest.mark.parametrize("verb", ["be", "raise", "close", "back", "lead", "invest", "seek"])
def test_capitalised_will_and_may_before_a_verb_hedge(word, verb):
    assert extract_investors(f"Oddbox funding led by Atomico. {word} {verb} more", "Oddbox Limited") == [], (word, verb)


@pytest.mark.parametrize("h", ["Oddbox raises £5m funding led by Will Capital", "Oddbox raises £5m funding led by May Capital",
                               "Oddbox raises £5m in May, funding led by Atomico"])
def test_will_and_may_as_names_or_months_do_not_hedge(h):
    assert extract_investors(h, "Oddbox Limited"), h


# 3. new hedge words (one cue per headline, so each phrase is tested alone)
NEW = {
    "would": "Oddbox funding led by Atomico would follow",
    "should": "Oddbox funding led by Atomico should follow",
    "expected to": "Oddbox funding led by Atomico expected to follow",
    "likely to": "Oddbox funding led by Atomico likely to follow",
    "close to": "Oddbox close to funding led by Atomico",
    "poised to": "Oddbox poised to land funding led by Atomico",
    "nears": "Oddbox nears funding led by Atomico",
    "weighs": "Oddbox weighs funding led by Atomico",
    "considers": "Oddbox considers funding led by Atomico",
    "declines": "Oddbox declines funding led by Atomico",
    "stalls": "Oddbox funding led by Atomico stalls",
    "delays": "Oddbox delays funding led by Atomico",
    "postpones": "Oddbox postpones funding led by Atomico",
    "shelved": "Oddbox funding led by Atomico shelved",
    "said to be": "Oddbox funding led by Atomico said to be done",
    "unconfirmed": "Unconfirmed: Oddbox funding led by Atomico",
    "looking to": "Oddbox looking to close funding round led by Atomico",
}


@pytest.mark.parametrize("phrase", sorted(NEW))
def test_each_new_hedge_phrase_alone_blocks_extraction(phrase):
    assert extract_investors(NEW[phrase], "Oddbox Limited") == []


def test_unhedged_control_headline_still_extracts():
    assert extract_investors("Oddbox raises £5m funding led by Atomico", "Oddbox Limited") == ["Atomico"]


def test_hedge_word_inside_an_investor_name_drops_the_lead():
    assert extract_investors("Oddbox raises £5m funding led by Hope Ventures", "Oddbox Limited") == []  # documented limit: hedge words inside a name drop the lead
    assert extract_investors("Oddbox raises £5m funding led by Aims Capital", "Oddbox Limited") == []


# 5. safe(): tab and carriage return prefixes are neutralised too
@pytest.mark.parametrize("v", ["\tcmd", "\rcmd", "=1+1", "+1", "-1", "@x"])
def test_safe_prefixes_formula_starters_including_tab_and_cr(v):
    assert safe(v) == "'" + v


def test_safe_leaves_plain_text_alone():
    assert safe("Atomico") == "Atomico" and safe(None) == "" and safe(5) == 5


# 6. a fill failure names the sheet URL so it can be found or deleted
def _fill_fails(status=None, exc=None, meta=None):
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(200, json=meta or {"spreadsheetId": "SID1"})
        if exc:
            raise exc
        return httpx.Response(status)
    return create_google_sheet({"investors": []}, token="t", transport=httpx.MockTransport(h), sleep=lambda s: None)


def test_fill_http_failure_error_contains_sheet_url():
    with pytest.raises(SheetsError) as e:
        _fill_fails(status=403)
    assert "https://docs.google.com/spreadsheets/d/SID1/edit" in str(e.value)


def test_fill_http_failure_uses_the_api_url_when_given():
    with pytest.raises(SheetsError) as e:
        _fill_fails(status=403, meta={"spreadsheetId": "SID1", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/SID1/edit#x"})
    assert "SID1/edit#x" in str(e.value)


def test_fill_network_failure_error_contains_sheet_url():
    with pytest.raises(SheetsError) as e:
        _fill_fails(exc=httpx.ReadTimeout("t"))
    assert "https://docs.google.com/spreadsheets/d/SID1/edit" in str(e.value) and "ReadTimeout" in str(e.value)


# 7. every alternative in _HEDGE must be needed by a test (an in-test mutation check)
import re

from ch_investors import funding

H = "Oddbox funding led by Atomico "
CUES = {
    "denies": "Oddbox denies funding led by Atomico", "denied": "Oddbox denied funding led by Atomico", "deny": "Oddbox to deny funding led by Atomico",
    "no longer": "Oddbox is no longer funded by Atomico", "rumou?rs?": "Rumours of Oddbox funding led by Atomico",
    "rumou?red": "Oddbox funding led by Atomico rumoured", "talks": "Oddbox talks funding led by Atomico",
    "could": "Oddbox funding led by Atomico could follow", "might": "Oddbox funding led by Atomico might follow",
    "reportedly": "Oddbox funding led by Atomico reportedly follows", 
    "plans? to": "Oddbox plans to land funding led by Atomico", "set to": "Oddbox set to land funding led by Atomico",
    "eyes": "Oddbox eyes funding led by Atomico", "seeks?": "Oddbox seeks funding led by Atomico", "targets?": "Oddbox targets funding led by Atomico",
    "drops?": "Oddbox drops funding led by Atomico", "dropped": "Oddbox dropped funding led by Atomico", "exits?": "Oddbox exits funding led by Atomico",
    "sells?": "Oddbox sells funding led by Atomico", "sold": "Oddbox sold funding led by Atomico", "divest\\w*": "Oddbox divestment funding led by Atomico",
    "fears?": "Oddbox fears funding led by Atomico", "alleged": "Oddbox alleged funding led by Atomico", "allegedly": "Oddbox allegedly got funding led by Atomico",
    "claims?": "Oddbox claims funding led by Atomico", "did not": "Oddbox did not land Atomico cash", "didn't": "Oddbox didn't land funding led by Atomico",
    "does not": "Oddbox does not land Atomico cash", "doesn't": "Oddbox doesn't land funding led by Atomico",
    "do not": "Oddbox do not land Atomico cash", "don't": "Oddbox don't land funding led by Atomico",
    "fails? to": "Oddbox fails to land funding led by Atomico", "failed to": "Oddbox failed to land funding led by Atomico",
    "won't": "Oddbox won't land funding led by Atomico", "will not": "Oddbox will not land Atomico cash",
    "cannot": "Oddbox cannot land funding led by Atomico", "can't": "Oddbox can't land funding led by Atomico",
    "unable to": "Oddbox unable to land funding led by Atomico", "cancel(?:s|led|ed)?": "Oddbox cancels funding led by Atomico",
    "pulls? out": "Oddbox pulls out of funding led by Atomico", "pulled out": "Oddbox pulled out of funding led by Atomico",
    "withdr(?:aws?|ew|awn)": "Oddbox withdraws funding led by Atomico", "collaps\\w+": "Oddbox funding led by Atomico collapses",
    "scrapp?(?:s|ed)": "Oddbox scrapped funding led by Atomico", "abandon\\w*": "Oddbox abandons funding led by Atomico",
    "halts?": "Oddbox halts funding led by Atomico", "halted": "Oddbox halted funding led by Atomico",
    "has not": "Oddbox has not landed Atomico cash", "hasn't": "Oddbox hasn't landed funding led by Atomico",
    "have not": "Oddbox have not landed Atomico cash", "haven't": "Oddbox haven't landed funding led by Atomico",
    "never": "Oddbox never landed funding led by Atomico", "reject\\w*": "Atomico rejects funding led by Atomico",
    "turns? down": "Oddbox turns down funding led by Atomico", "turned down": "Oddbox turned down funding led by Atomico",
    "falls? through": "Oddbox funding led by Atomico falls through", "fell through": "Oddbox funding led by Atomico fell through",
    "backs? out": "Atomico backs out of funding led by Atomico", "backed out": "Atomico backed out of funding led by Atomico",
    "walks? away": "Atomico walks away from funding led by Atomico", "walked away": "Atomico walked away from funding led by Atomico",
    "hopes?": "Oddbox hopes for funding led by Atomico", "hoping": "Oddbox hoping for funding led by Atomico",
    "looking to": "Oddbox looking to close funding led by Atomico", "wants?": "Oddbox wants funding led by Atomico",
    "aims?": "Oddbox aims for funding led by Atomico", "seeking": "Oddbox seeking funding led by Atomico", "to raise": "Oddbox to raise funding led by Atomico",
    "(?:is|are) raising": "Oddbox is raising funding led by Atomico", "sources? say": "Sources say Oddbox funding led by Atomico",
    "says? report": "Oddbox funding led by Atomico, says report", "pending": "Oddbox funding led by Atomico pending",
    "subject to": "Oddbox funding led by Atomico subject to terms",
    "would": NEW["would"], "should": NEW["should"], "expected to": NEW["expected to"], "likely to": NEW["likely to"],
    "close to": NEW["close to"], "poised to": NEW["poised to"], "nears": NEW["nears"], "weighs": NEW["weighs"], "considers": NEW["considers"],
    "declines": NEW["declines"], "stalls": NEW["stalls"], "delays": NEW["delays"], "postpones": NEW["postpones"], "shelved": NEW["shelved"],
    "said to be": NEW["said to be"], "unconfirmed": NEW["unconfirmed"],
}


def _alternatives():
    pat = funding._HEDGE.pattern
    inner = pat[pat.index("(?:") + 3: pat.index(")\\b|")]
    alts, depth, cur = [], 0, ""
    for ch in inner:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "|" and depth == 0:
            alts.append(cur)
            cur = ""
        else:
            cur += ch
    return alts + [cur]


def test_every_hedge_alternative_has_a_cue_headline_that_needs_it():
    alts = _alternatives()
    assert set(alts) == set(CUES), (set(alts) ^ set(CUES))
    for a in alts:
        pat = funding._HEDGE.pattern
        group = "|".join(alts)
        assert group in pat
        reduced = re.compile(pat.replace(group, "|".join(x for x in alts if x != a), 1), re.I)
        head = CUES[a]
        assert funding._HEDGE.search(head) and not reduced.search(head), a
        assert extract_investors(head, "Oddbox Limited") == [], a


def test_report_colon_prefix_hedges():  # was a dead alternative before v0.4.2: \b never matches between ":" and " "
    assert extract_investors("Report: Oddbox funding led by Atomico", "Oddbox Limited") == []
    assert extract_investors("REPORT: Oddbox funding led by Atomico", "Oddbox Limited") == []
