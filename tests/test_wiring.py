"""a9: contacts wired into rank (Contacts tab, summary line, drafts recipient), CLI summary vs failed writes, late-price value."""
import asyncio
import json

import pytest
from openpyxl import load_workbook

from ch_investors import analysis, contacts, server
from ch_investors.cli import main
from ch_investors.contacts import match_contacts, sanitise_contacts
from ch_investors.drafts import build_drafts
from ch_investors.service import InvestorService  # noqa: F401
from test_v05 import cli_env, v5, svc5  # noqa: F401
from test_drafts import inv, res, FULL


def _row(name, email="hello@acme.example", **kw):
    return {"investor": name, "website": "https://acme.example/", "status": "found", "emails": [{"email": email, "kind": "generic", "same_domain": True, "source_url": "https://acme.example/contact"}] if email else [],
            "phones": [], "contact_pages": ["https://acme.example/contact"], "submission_pages": [], "contact_form_pages": [], "linkedin_company": [], "x": [], **kw}


# -- sanitiser
def test_sanitise_keeps_known_fields_and_drops_bad_ones():
    out = sanitise_contacts({"contacts": [_row("A LP", extra="ignore me"), {"investor": ""}, "text", {"investor": "B", "emails": [{"email": "not an email"}, {"email": "x@y.example", "kind": "weird"}],
                                                                 "website": "javascript:alert(1)", "contact_pages": ["ftp://x", "https://ok.example/c", 5], "phones": [{"number": "<script>"}]}]})
    assert [r["investor"] for r in out] == ["A LP", "B"] and "extra" not in out[0]
    b = out[1]
    assert b["website"] is None and b["contact_pages"] == [] and b["phones"] == []
    assert [e["email"] for e in b["emails"]] == ["x@y.example"] and b["emails"][0]["kind"] == "named"  # kind is recomputed, the supplied "weird" is ignored


@pytest.mark.parametrize("bad", [None, [], "x", {}, {"contacts": "no"}, {"contacts": {"a": 1}}])
def test_sanitise_rejects_wrong_shape(bad):
    with pytest.raises(ValueError):
        sanitise_contacts(bad)


def test_sanitise_caps_rows_and_trims_text():
    out = sanitise_contacts({"contacts": [_row(f"N{i} LP") for i in range(500)]})
    assert len(out) == contacts.MAX_SUPPLIED
    long = sanitise_contacts({"contacts": [{"investor": "A  \n  LP", "note": "x" * 5000}]})[0]
    assert long["investor"] == "A LP" and len(long["note"]) == 400


def test_match_contacts_orders_by_rank_and_reports_unmatched():
    rows = sanitise_contacts({"contacts": [_row("Beta LP"), _row("Nobody Ltd"), _row("ALPHA L.P."), _row("beta lp", "dup@acme.example")]})
    kept, un = match_contacts(rows, [{"investor": "ALPHA LP"}, {"investor": "BETA LP"}, {"investor": "GAMMA LP"}])
    assert [k["investor"] for k in kept] == ["ALPHA LP", "BETA LP"] and kept[1]["emails"][0]["email"] == "hello@acme.example"  # first row wins
    assert un == ["Nobody Ltd"]


# -- service, tabs, summary
def test_rank_with_contacts_adds_tab_summary_fact_and_unmatched_note(svc5):
    base = svc5.rank_investors(peer_companies=["10000001", "10000002"])
    name = base["investors"][0]["investor"]
    r = svc5.rank_investors(peer_companies=["10000001", "10000002"], contacts={"contacts": [_row(name), _row("Unknown Fund LP")]})
    assert [c["investor"] for c in r["contacts"]] == [name] and r["contacts_unmatched"] == ["Unknown Fund LP"]
    sm = r["analysis"]["summary"]
    assert ("Investors with a published email", "1 of the 1 investors you supplied contacts for had a published email") in sm["facts"]
    assert any("1 supplied name matched no investor" in c for c in sm["checks"]) and any("nothing has been sent" in c for c in sm["checks"])
    from ch_investors.views import build_tables
    assert "Contacts" in [t.name for t in build_tables(r)]
    assert "Contacts" not in [t.name for t in build_tables(base)] and "contacts" not in base


def test_rank_rejects_bad_contacts_before_any_request(svc5):
    from ch_investors.client import CompaniesHouseError
    with pytest.raises(CompaniesHouseError, match="contacts"):
        svc5.rank_investors(peer_companies=["10000001"], contacts={"nope": 1})


def test_contacts_with_no_email_say_zero():
    r = res(inv("ALPHA LP", ["1"], filed="2026-11-01"))
    r["contacts"] = [_row("ALPHA LP", email=None)]
    assert ("Investors with a published email", "0 of the 1 investors you supplied contacts for had a published email") in analysis.summary(r)["facts"]


# -- drafts use the run's contacts
def test_drafts_take_the_recipient_from_the_run_and_explicit_contacts_win():
    r = res(inv("ALPHA LP", ["1"], filed="2026-11-01"))
    r["contacts"] = sanitise_contacts({"contacts": [_row("ALPHA LP", "run@acme.example")]})
    assert "run@acme.example" in build_drafts(r, None, FULL)["text"]
    assert "other@acme.example" in build_drafts(r, {"contacts": [_row("ALPHA LP", "other@acme.example")]}, FULL)["text"]
    assert "[NO ADDRESS FOUND]" in build_drafts(res(inv("ALPHA LP", ["1"], filed="2026-11-01")), None, FULL)["text"]


# -- CLI
def test_cli_contacts_json_adds_tab_and_summary_without_fetching(cli_env, tmp_path):
    a = tmp_path / "base.json"
    assert main(["rank", "--peers", "10000001", "10000002", "--save-json", str(a)]) == 0
    name = json.load(open(a))["investors"][0]["investor"]
    (tmp_path / "c.json").write_text(json.dumps({"contacts": [_row(name)]}))
    assert main(["rank", "--peers", "10000001", "10000002", "--contacts-json", str(tmp_path / "c.json"), "--xlsx", str(tmp_path / "o.xlsx"), "--summary", str(tmp_path / "o.md"), "--save-json", str(tmp_path / "o.json")]) == 0
    wb = load_workbook(tmp_path / "o.xlsx")
    assert "Contacts" in wb.sheetnames and "hello@acme.example" in [c.value for row in wb["Contacts"].iter_rows() for c in row]
    assert "Investors with a published email: 1 of the 1 investors" in (tmp_path / "o.md").read_text()
    assert json.load(open(tmp_path / "o.json"))["contacts"][0]["emails"][0]["email"] == "hello@acme.example"


@pytest.mark.parametrize("content,msg", [("{not json", "not valid JSON"), ('{"contacts": 5}', "contacts")])
def test_cli_bad_contacts_file_stops_before_the_run(cli_env, tmp_path, capsys, content, msg):
    (tmp_path / "c.json").write_text(content)
    code = main(["rank", "--peers", "10000001", "--contacts-json", str(tmp_path / "c.json")])
    assert code == 2 and msg in capsys.readouterr().err


def test_cli_missing_contacts_file(cli_env, tmp_path, capsys):
    assert main(["rank", "--peers", "10000001", "--contacts-json", str(tmp_path / "nope.json")]) == 2
    assert "cannot read --contacts-json" in capsys.readouterr().err


def test_cli_summary_has_no_tab_pointers_without_a_workbook_and_when_it_fails(cli_env, tmp_path, monkeypatch):
    assert main(["rank", "--peers", "10000001", "10000002", "--summary", str(tmp_path / "plain.md")]) == 0
    assert "tab" not in (tmp_path / "plain.md").read_text().lower().replace("table", "")
    from ch_investors import export

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(export, "write_xlsx", boom)
    assert main(["rank", "--peers", "10000001", "10000002", "--xlsx", str(tmp_path / "x.xlsx"), "--summary", str(tmp_path / "failed.md")]) == 2
    assert "tab" not in (tmp_path / "failed.md").read_text().lower().replace("table", "")


def test_cli_summary_keeps_tab_pointers_when_the_workbook_is_written(cli_env, tmp_path):
    assert main(["rank", "--peers", "10000001", "10000002", "--xlsx", str(tmp_path / "x.xlsx"), "--summary", str(tmp_path / "ok.md")]) == 0
    assert "## Peer flags" not in (tmp_path / "ok.md").read_text()


# -- MCP
def test_mcp_contacts_json_is_validated_before_the_run(monkeypatch):
    class Boom:
        def rank_investors(self, *a, **k):
            raise AssertionError("must not run")
    monkeypatch.setattr(server, "_svc", Boom())
    for tool in ("rank_investors", "export_ranked_investors"):
        out = asyncio.run(server.mcp.call_tool(tool, {"peer_companies": ["10000001"], "contacts_json": "{bad"}))
        assert "not valid JSON" in json.dumps(out, default=str)


def test_mcp_passes_parsed_contacts(monkeypatch):
    seen = []

    class Fake:
        def rank_investors(self, *a, **k):
            seen.append(k["contacts"])
            return {"investors": [], "peers": [], "generated": "2026-12-05"}
    monkeypatch.setattr(server, "_svc", Fake())
    asyncio.run(server.mcp.call_tool("rank_investors", {"peer_companies": ["10000001"], "contacts_json": json.dumps({"contacts": []})}))
    asyncio.run(server.mcp.call_tool("rank_investors", {"peer_companies": ["10000001"]}))
    assert seen == [{"contacts": []}, None]


# -- late price (service level)
def test_service_shows_no_value_number_for_a_late_issue(svc5):
    r = svc5.rank_investors(peer_companies=["10000001", "10000002"], share_prices=True)
    for i in r["investors"]:
        for h in i["holdings"]:
            if "well after the shareholder list" in str(h.get("price_basis")):
                assert "indicative_value_gbp" not in h and h["indicative_value_late_gbp"] > 0 and "no value shown (about" in h["price_basis"]


def test_mcp_draft_outreach_accepts_contacts_text_through_the_real_transport():
    r = res(inv("ALPHA LP", ["1"], filed="2026-11-01"))
    ct = {"contacts": [_row("ALPHA LP", "z@acme.example")]}
    for rank_arg, ct_arg in ((json.dumps(r), json.dumps(ct)), (r, ct)):  # text, or the parsed object some clients send
        out = asyncio.run(server.mcp.call_tool("draft_outreach", {"rank_result_json": rank_arg, "contacts_json": ct_arg}))
        assert "z@acme.example" in json.dumps(out, default=str)
