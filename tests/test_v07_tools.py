"""Stage 4: v0.7 MCP tools and CLI commands over the recorded real fixtures."""
import asyncio
import json
import pathlib
import re

import pytest

from ch_investors import server
from ch_investors.cli import main
from v07_realfake import RealFixtureCH, real_client, REAL
from test_v07_history import make_service

ROOT = pathlib.Path(__file__).resolve().parents[1]
NUM = "07931505"


@pytest.fixture
def svc(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    s = make_service(real_client(RealFixtureCH()))
    monkeypatch.setattr(server, "_svc", s)
    return s


def call(tool, args):
    out = asyncio.run(server.mcp.call_tool(tool, args))
    text = out[0][0].text if isinstance(out, tuple) else out[0].text
    return json.loads(text)


def test_tool_list_equals_readme_table():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    readme = (ROOT / "README.md").read_text()
    assert names == set(re.findall(r"^\| `(\w+)\(", readme, re.M))
    assert {"get_control_register", "get_charges"} <= names


def test_get_shareholders_has_source_age_situation_and_no_walk(svc):
    r = call("get_shareholders", {"company_number": NUM})
    assert r["source_form"] == "CS01" and r["age"] and "situation" in r
    assert "_walk" not in r


def test_get_control_register_tool(svc):
    r = call("get_control_register", {"company_number": NUM})
    assert r["company"] == NUM and "active" in r


def test_get_charges_tool_and_satisfied_flag(svc):
    r = call("get_charges", {"company_number": NUM})
    assert r["error"] is None  # R2: key always present, None when the register read cleanly
    r2 = call("get_charges", {"company_number": NUM, "include_satisfied": False})
    assert r2["error"] is None


def test_api_failure_is_json_error(svc, monkeypatch):
    from ch_investors.client import CompaniesHouseError

    def boom(*a, **k):
        raise CompaniesHouseError("boom")
    monkeypatch.setattr(server, "control_register", boom)
    monkeypatch.setattr(server, "charges_summary", boom)
    for tool in ("get_control_register", "get_charges"):
        assert call(tool, {"company_number": NUM}) == {"error": "boom"}


@pytest.fixture
def cli_real(monkeypatch):
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "k")
    monkeypatch.setattr("ch_investors.client.CompaniesHouseClient", lambda: real_client(RealFixtureCH()))


def test_cli_control_and_charges(cli_real, capsys):
    assert main(["control", NUM, "--include-individuals", "--max-hops", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["company"] == NUM
    assert main(["charges", NUM, "--outstanding-only"]) == 0
    assert isinstance(json.loads(capsys.readouterr().out), dict)


def test_cli_missing_key(monkeypatch, capsys):
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    for cmd in ("control", "charges"):
        assert main([cmd, NUM]) == 2
        assert "error" in capsys.readouterr().err
