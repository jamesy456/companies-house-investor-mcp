import os
import pytest

from ch_investors.client import CompaniesHouseClient, MissingApiKey, RateLimiter
from ch_investors.extract import extract_from_pdf, parse_cs01_text
from ch_investors.normalise import classify, normalise_name
from conftest import make_cs01, blank_pdf


def test_normalise_variants_match():
    names = ["Brightseed Capital Ltd.", "BRIGHTSEED CAPITAL LIMITED", "The Brightseed Capital Limited"]
    assert len({normalise_name(n) for n in names}) == 1 == len({"BRIGHTSEED CAPITAL" for _ in names})
    assert normalise_name("A & B Holdings PLC") == "A AND B HOLDINGS"


@pytest.mark.parametrize("name,kind", [
    ("CROWDCUBE NOMINEES LIMITED", "investment_vehicle"), ("NORTHSTAR VENTURES LTD", "investment_vehicle"),
    ("HOLLY GREEN LIMITED", "company"), ("THE TRUSTEES OF THE ROE FAMILY TRUST", "trust"), ("ADA OKAFOR", "individual")])
def test_classify(name, kind):
    assert classify(name) == kind


def test_extract_cs01_pdf_counts_and_names():
    pdf = make_cs01("X LIMITED", "1", [("ONE LIMITED", 5, "ORDINARY"), ("JANE DOE", 6, "A ORDINARY")], totals=11)
    ex = extract_from_pdf(pdf)
    assert ex.method == "text" and ex.total_shares == 11
    assert [(h.normalised, h.shares, h.share_class) for h in ex.holdings] == [("ONE", 5, "ORDINARY"), ("JANE DOE", 6, "A ORDINARY")]


def test_extract_ignores_page_footers_and_handles_wrapped_names():
    text = ("Full details of Shareholders\nShareholding 1: 10 B ORDINARY shares held as at the date of this confirmation\nstatement\n"
            "Name: ACME TRUSTEES AS TRUSTEE OF THE\nACME TRUST\nElectronically filed document for Company Number: 1\n"
            "Shareholding 2: 1,000 B ORDINARY shares held as at the date of this confirmation\nstatement\nName: PCHL LTD\n"
            "Confirmation Statement\nI confirm all")
    ex = parse_cs01_text(text)
    assert len(ex.holdings) == 2 and ex.holdings[1].shares == 1000 and ex.holdings[1].normalised == "PCHL"
    assert "Electronically" not in ex.holdings[0].raw_name


def test_no_list_and_scanned_are_reported_not_crashed():
    assert extract_from_pdf(make_cs01("X", "1", [], with_list=False)).note
    ex = extract_from_pdf(blank_pdf())
    assert ex.holdings == [] and ex.note


def test_llm_fallback_used_only_when_parser_finds_nothing():
    pdf = make_cs01("X", "1", [], with_list=False)
    pdf_text_marker = lambda t: [{"name": "FALLBACK FUND LP", "shares": 3}]
    ex = extract_from_pdf(pdf, llm_fallback=pdf_text_marker)
    assert ex.method == "llm" and ex.holdings[0].shares == 3


def test_missing_key_is_clear(monkeypatch):
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY", raising=False)
    with pytest.raises(MissingApiKey):
        CompaniesHouseClient()


def test_rate_limiter_blocks_when_window_full():
    t = [0.0]; slept = []
    rl = RateLimiter(2, 10, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    rl.wait(); rl.wait(); rl.wait()
    assert slept == [10.0]


def test_429_is_retried_with_retry_after(fake, client):
    waits = []
    client.sleep = waits.append
    fake.rate_limit_first = True
    assert client.company("10000001")["company_name"] == "ALPHA DRINKS LIMITED"
    assert waits == [1.0]


def test_shareholders_falls_back_to_older_statement_with_list(svc):
    res = svc.shareholders("10000007")
    assert res["transaction_id"] == "TX7OLD" and res["holdings"][0]["shares"] == 77
    assert res["link"].startswith("https://find-and-update.company-information.service.gov.uk/company/10000007/")


def test_cache_avoids_second_download(svc, fake):
    svc.shareholders("10000001")
    n = len(fake.calls)
    svc.shareholders("10000001")
    assert sum("document-api" in c for c in fake.calls) == 1
    second = fake.calls[n:]
    assert all("/filing-history" in c for c in second)  # only filing-history lists are re-read (statements, corrections, older forms)


def test_rank_investors_by_sic_merges_name_variants_and_hides_individuals(svc):
    out = svc.rank_investors(sic_codes=["11070"], limit_companies=10)
    top = out["investors"][0]
    assert top["normalised"] == "BRIGHTSEED CAPITAL" and top["companies_held"] == 6
    names = {i["normalised"] for i in out["investors"]}
    assert "NORTHSTAR VENTURES" in names and "PRIYA SHAH" not in names and not any(i["type"] in ("individual", "trust") for i in out["investors"])
    assert out["peers_considered"] == 10 and out["peers_with_shareholder_list"] == 9
    assert [p["company"] for p in out["peers_without_list"]] == ["10000010"]
    pct = {c["number"]: c["percent_of_shares"] for c in top["holdings"]}
    assert pct["10000001"] == 30.0


def test_rank_by_comparable_name_uses_its_sic_and_includes_it(svc):
    out = svc.rank_investors(comparable="BETA SODA", limit_companies=10)
    assert out["sic_codes"] == ["11070"]
    assert any(c["number"] == "10000002" for c in out["investors"][0]["holdings"])


def test_individuals_only_when_asked(svc):
    out = svc.rank_investors(sic_codes=["11070"], include_individuals=True, min_companies=1)
    assert any(i["type"] == "individual" for i in out["investors"])


def test_min_companies_filter(svc):
    out = svc.rank_investors(sic_codes=["11070"], min_companies=3)
    assert {i["normalised"] for i in out["investors"]} == {"BRIGHTSEED CAPITAL", "NORTHSTAR VENTURES"}


@pytest.mark.skipif(not os.environ.get("CH_REAL_CS01_PDF"), reason="set CH_REAL_CS01_PDF to a downloaded public CS01 to run")
def test_real_public_cs01():
    ex = extract_from_pdf(open(os.environ["CH_REAL_CS01_PDF"], "rb").read())
    assert ex.holdings and ex.total_shares


def test_partial_parse_is_rejected_not_returned():
    text = "Full details of Shareholders\n" + "".join(f"Shareholding {i}:\nName:\n" for i in range(1, 9))
    text += "Shareholding 9: 5 ORDINARY shares held as at the date of this confirmation\nstatement\nName: ONE LIMITED\n"
    ex = parse_cs01_text(text)
    assert ex.holdings == [] and "partial parse" in ex.note


def test_explicit_peer_list(svc):
    out = svc.rank_investors(peer_companies=["ALPHA DRINKS", "10000002", "GAMMA JUICE"])
    assert out["investors"][0]["normalised"] == "BRIGHTSEED CAPITAL" and out["investors"][0]["companies_held"] == 3
    assert out["peers_considered"] == 3


def test_normalise_handles_leading_suffix_seen_in_real_filing():
    assert normalise_name("LIMITED CROWDCUBE") == normalise_name("CROWDCUBE LIMITED") == "CROWDCUBE"


def test_failed_download_is_not_cached():
    import httpx
    from ch_investors.client import CompaniesHouseError
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService

    class C:
        n = 0

        def filing_history(self, *a, **k):
            return [{"type": "CS01", "transaction_id": "T1", "links": {"document_metadata": "x"}, "date": "2026-01-01"}]

        def document_pdf(self, m):
            self.n += 1
            if self.n == 1:
                raise CompaniesHouseError("HTTP 503")
            raise httpx.HTTPStatusError("403", request=httpx.Request("GET", "http://x"), response=httpx.Response(403))

    svc = InvestorService(C(), Cache(":memory:"))
    assert svc.shareholders("1")["holdings"] == []
    assert svc.shareholders("1")["holdings"] == []
    assert svc.client.n == 2  # retried, not served from a cached failure


def test_total_shares_none_when_multiple_currency_totals():
    base = "Full details of Shareholders\nShareholding 1: 5 ORDINARY shares held as at the date of this confirmation\nstatement\nName: ONE LIMITED\n"
    one = parse_cs01_text("Total number of shares: 100\n" + base)
    two = parse_cs01_text("Currency: GBP Total number of shares: 100\nCurrency: USD Total number of shares: 50\n" + base)
    assert one.total_shares == 100 and two.total_shares is None


def test_trusts_hidden_by_default_in_public_filter():
    from ch_investors.holders import visible_filed_holdings
    rows = [{"entity_type": t} for t in ("individual", "trust", "company", "investment_vehicle")]
    assert [r["entity_type"] for r in visible_filed_holdings(rows, False)] == ["company", "investment_vehicle"]
    assert [r["entity_type"] for r in visible_filed_holdings(rows, False, True)] == ["trust", "company", "investment_vehicle"]


def test_peers_file_parsing_and_table(tmp_path, svc):
    from ch_investors.cli import format_table, read_peers_file
    f = tmp_path / "p.txt"
    f.write_text("# comment\nALPHA DRINKS\n\n  10000002  \nGAMMA JUICE # trailing\n")
    assert read_peers_file(str(f)) == ["ALPHA DRINKS", "10000002", "GAMMA JUICE"]
    out = format_table(svc.rank_investors(peer_companies=["ALPHA DRINKS", "10000002", "GAMMA JUICE"]))
    assert "10000001  ALPHA DRINKS LIMITED" in out and "BRIGHTSEED CAPITAL" in out and "PRIYA SHAH" not in out


def test_unresolvable_peer_is_skipped_and_reported_and_duplicates_dropped(svc):
    out = svc.rank_investors(peer_companies=["ALPHA DRINKS", "NO SUCH BRAND XYZ", "10000001", "alpha drinks"])
    assert [p["number"] for p in out["peers"]] == ["10000001"]
    assert [u["input"] for u in out["unresolved_peers"]] == ["NO SUCH BRAND XYZ"]
    from ch_investors.cli import format_table
    assert "NOT ANALYSED: NO SUCH BRAND XYZ" in format_table(out)


def test_cli_errors_exit_2_with_one_line(monkeypatch, capsys, tmp_path):
    from ch_investors.cli import main
    monkeypatch.setenv("COMPANIES_HOUSE_API_KEY", "x")
    assert main(["rank", "--peers-file", str(tmp_path / "missing.txt")]) == 2
    assert capsys.readouterr().err.startswith("error: cannot read peers file")
    f = tmp_path / "p.txt"; f.write_text("ALPHA\n")
    monkeypatch.delenv("COMPANIES_HOUSE_API_KEY")
    assert main(["rank", "--peers-file", str(f)]) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: Set COMPANIES_HOUSE_API_KEY") and err.count("\n") == 1
    assert main(["extract", str(tmp_path / "nope.pdf")]) == 2


STARLING_STYLE = """Full details of Shareholders
Shareholding 1: 1168399160 £0.00001 ORDINARY shares held as at the date of this confirmation
statement
Name: PARENT HOLDINGS LIMITED
Shareholding 2: 119279 transferred on 2025-06-27
0 £0.00001 C ORDINARY (CANCELLED) shares held as at the date of
this confirmation statement
Name: OLD INVESTOR LIMITED
Shareholding 3: 42788539 transferred on 2025-06-27
0 £0.00001 ORDINARY shares held as at the date of this confirmation
statement
Name: JANE DOE
Confirmation Statement
I confirm all"""


def test_transferred_out_holders_with_zero_shares_are_not_current_holders():
    ex = parse_cs01_text(STARLING_STYLE)
    assert [(h.normalised, h.shares) for h in ex.holdings] == [("PARENT HOLDINGS", 1168399160)]
    assert ex.ceased == 2 and ex.method == "text"


def test_only_past_holders_gives_note_not_holdings():
    ex = parse_cs01_text(STARLING_STYLE.split("Shareholding 2")[0].split("Shareholding 1")[0]
                         + "Shareholding 2: 5 transferred on 2025-06-27\n0 ORDINARY shares held as at the date of this confirmation\nstatement\nName: GONE LTD\n")
    assert ex.holdings == [] and "past holders" in ex.note


@pytest.mark.parametrize("name,kind", [
    ("DELAWARE PROJECT 19 L.L.C.", "company"), ("ACME PARTNERS L.P.", "investment_vehicle"),
    ("OCORIAN LIMITED AS TRUSTEE OF THE STARLING FS EMPLOYEE BENEFIT TRUST", "trust"),
    ("RAILWAYS PENSION TRUSTEE COMPANY LIMITED", "trust"), ("QATAR HOLDING LLC", "company")])
def test_classify_real_world_names(name, kind):
    assert classify(name) == kind


def test_resolve_levels_and_no_confident_match(svc):
    assert svc.resolve_company("ALPHA DRINKS LIMITED")["match"] == "exact"
    assert svc.resolve_company("ALPHA DRINKS")["match"] == "close"
    assert svc.resolve_company("ALPHA")["match"] == "approximate"
    from ch_investors.client import CompaniesHouseError
    with pytest.raises(CompaniesHouseError):
        svc.resolve_company("ZZXQV NONEXISTENT")


def test_follow_parent_uses_holdco_investors(svc):
    out = svc.rank_investors(peer_companies=["10000011"])
    names = {i["normalised"] for i in out["investors"]}
    assert names == {"DELTA GROWTH FUND", "BRIGHTSEED CAPITAL"}
    assert out["investors"][0]["holdings"][0]["via_parent"] == "OMEGA HOLDINGS LIMITED"
    plain = svc.rank_investors(peer_companies=["10000011"], follow_parents=False)
    assert plain["investors"] == []  # the only shareholder is a group parent, not an investor
    assert [h["holder"] for h in plain["sole_holders"]] == ["OMEGA HOLDINGS LIMITED"]


def test_cache_dropped_when_parser_version_changes(tmp_path):
    from ch_investors.db import Cache
    p = str(tmp_path / "c.sqlite")
    c = Cache(p); c.db.execute("INSERT INTO filings(company,transaction_id,form,filed,doc_url,method,note,total_shares) VALUES('1','t','CS01','2026','u','text','',1)"); c.db.commit(); c.db.execute("PRAGMA user_version = 1"); c.db.commit(); c.db.close()
    assert Cache(p).filing("1", "t") is None


def test_follow_parent_goes_up_several_levels_and_stops_on_loops(svc):
    out = svc.rank_investors(peer_companies=["10000013"])
    assert {i["normalised"] for i in out["investors"]} == {"DELTA GROWTH FUND", "NORTHSTAR VENTURES"}
    assert out["investors"][0]["holdings"][0]["via_parent"] == "PSI TOPCO LIMITED"
    assert svc.shareholders_via_parent("10000013", max_hops=1)["via_parent"]["name"] == "PSI MIDCO LIMITED"


def test_multiple_transfers_before_zero_held_are_ceased_not_current():
    text = ("Full details of Shareholders\nShareholding 1: 7742 transferred on 2026-03-16\n2855558 transferred on 2026-06-12\n"
            "0 F ORDINARY shares held as at the date of this confirmation statement\nName: OLD NOMINEES LIMITED\n"
            "Shareholding 2: 166468331 A1 ORDINARY shares held as at the date of this confirmation\nstatement\nName: TOPCO LIMITED\n")
    ex = parse_cs01_text(text)
    assert [(h.normalised, h.shares) for h in ex.holdings] == [("TOPCO", 166468331)] and ex.ceased == 1 and ex.unparsed == 0


def test_corrupt_pdf_is_reported_not_raised():
    ex = extract_from_pdf(b"%PDF-1.4 this is not really a pdf")
    assert ex.holdings == [] and ex.method == "none" and ex.note


def test_corrupt_pdf_does_not_abort_rank():
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService

    class C:
        def company(self, number):
            return {"company_number": number, "company_name": f"CO {number} LIMITED", "sic_codes": ["11070"]}

        def search_companies(self, q, limit=10):
            return []

        def filing_history(self, number, category=None, limit=25):
            return [{"type": "CS01", "transaction_id": "TX" + number, "date": "2026-01-01",
                     "links": {"document_metadata": "mem://" + number}}]

        def document_pdf(self, meta):
            if meta.endswith("1"):
                return b"%PDF-1.4 corrupt"
            return make_cs01("TWO LIMITED", "2", [("BRIGHTSEED CAPITAL LIMITED", 60, "ORDINARY"), ("OTHER FUND LIMITED", 40, "ORDINARY")], totals=100)

    svc = InvestorService(C(), Cache(":memory:"))
    out = svc.rank_investors(peer_companies=["00000001", "00000002"])
    assert [i["normalised"] for i in out["investors"]] == ["BRIGHTSEED CAPITAL", "OTHER FUND"]
    assert [p["company"] for p in out["peers_without_list"]] == ["00000001"]


def test_classify_trust_with_company_suffix():
    assert classify("BREWDOG EMPLOYEE BENEFIT TRUST LIMITED") == "trust"
    assert classify("ACME TRUSTEES LTD") == "trust"
    assert classify("THE TRUST COMPANY LIMITED") == "trust"          # a trustee company: hidden by default
    assert classify("HOLLY GREEN LIMITED") == "company"


def test_classify_trust_word_boundaries():
    # FOUNDATION / ESTATE OF with a company suffix are not trusts
    assert classify("FOUNDATION CAPITAL LLP") == "investment_vehicle"
    assert classify("FOUNDATION MEDICINE INC") == "company"
    # ...but without a company suffix they still are
    assert classify("THE ROE FAMILY SETTLEMENT") == "trust"
    # listed investment trusts are vehicles, not trustee holdings
    assert classify("BAILLIE GIFFORD TRUST PLC") == "investment_vehicle"
    assert classify("SCOTTISH MORTGAGE INVESTMENT TRUST PLC") == "investment_vehicle"
    assert classify("F&C INVESTMENT TRUST PLC") == "investment_vehicle"
    # a settlement/estate/family name stays a trust even with an investment-trust shape
    assert classify("JOHN SMITH INVESTMENT TRUST SETTLEMENT") == "trust"
    assert classify("THE SMITH FAMILY INVESTMENT TRUST LIMITED") == "trust"


def test_shareholders_uppercases_and_strips_number(svc, fake):
    res = svc.shareholders("  sc100001  ")
    assert res["company"] == "SC100001" and res["holdings"]
    assert any("/company/SC100001/filing-history" in c for c in fake.calls)


def test_no_list_note_counts_only_checked_filings(svc):
    res = svc.shareholders("10000016")  # five no-list filings in a row, max_filings=4
    assert "4 newest confirmation statements checked" in res["note"]


def test_extract_pdf_tool_rejects_bad_base64():
    import json
    from ch_investors import server
    out = json.loads(server.extract_pdf("!!!not-base64!!!"))
    assert out["holdings"] == [] and "invalid base64" in out["note"]


def test_extract_pdf_tool_accepts_wrapped_base64():
    import base64, json
    from ch_investors import server
    pdf = make_cs01("X LIMITED", "1", [("ONE LIMITED", 5, "ORDINARY")], totals=5)
    b64 = base64.b64encode(pdf).decode()
    wrapped = "\n".join(b64[i:i + 76] for i in range(0, len(b64), 76)) + " \n "
    out = json.loads(server.extract_pdf(wrapped))
    assert out["method"] == "text" and [h["normalised"] for h in out["holdings"]] == ["ONE"]


@pytest.mark.parametrize("name", ["OCTOPUS TITAN VCT", "PEMBROKE VCT PLC", "Octopus Titan VCT 2 plc", "MERCIA EIS FUND", "FOUNDERS EIS LIMITED"])
def test_classify_vct_eis(name):
    assert classify(name) == "investment_vehicle"


def test_classify_vct_eis_leaves_others_alone():
    assert classify("HOLLY GREEN LIMITED") == "company"
    assert classify("ADA OKAFOR") == "individual"
    assert classify("BREWDOG EMPLOYEE BENEFIT TRUST LIMITED") == "trust"
    assert classify("J SMITH AS TRUSTEE OF X") == "trust"
    assert classify("JOHN SMITH INVESTMENT TRUST SETTLEMENT") == "trust"
