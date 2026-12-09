"""Listed-company shareholder history using invented filings and holders."""
import json
import sqlite3

import pytest

from ch_investors import extract, server
from ch_investors.db import Cache
from ch_investors.holders import classify_holder
from test_v07_history import CS_NO, CS_UP, NUM, Server, install_extract, item, make_service


DEPOSITORY = "EXAMPLE CENTRAL SECURITIES DEPOSITORY BV"
SETTLEMENT_NOMINEE = "NORTHWICK SETTLEMENT NOMINEES LIMITED"
INVESTOR = "BRINDLEFEN VENTURES LIMITED"
INDIVIDUAL = "ENID VELLACROFT"
ADDRESS_HOLDER = "EXAMPLE DEPOSITORY BV"
TRADED_HEADING = ("A full list of Shareholders who held at least 5% of the issued shares "
                  "in any class for a traded company")


def _service(monkeypatch, filings, lists):
    api = Server(filings)
    install_extract(monkeypatch, lists)
    return make_service(api.client()), api


def _cs01(*holders, heading="Full details of shareholders", total=None):
    lines = ["CS01", "Confirmation Statement"]
    if total is not None:
        lines.append(f"Total number of shares: {total}")
    lines.append(heading)
    for i, (name, shares) in enumerate(holders, 1):
        lines += [f"Shareholding {i}: {shares} Ordinary shares held as at the date of this confirmation statement",
                  f"Name: {name}"]
    return "\n".join(lines + ["Confirmation Statement", "Authorisation"])


def test_lookback_skips_99_percent_depository_and_bank(monkeypatch):
    service, api = _service(monkeypatch, [item("current", "CS01", "2026-11-01", CS_UP),
                                        item("older", "CS01", "2025-11-01", CS_UP),
                                        item("full", "CS01", "2024-11-01", CS_UP)],
                            {"current": [(DEPOSITORY, 100)],
                             "older": [(DEPOSITORY, 99), ("MALLOW BANK LIMITED", 1)],
                             "full": [(INVESTOR, 70), (INDIVIDUAL, 30)]})

    result = service.shareholders(NUM)

    assert api.doc_txs == ["current", "older", "full"]
    assert result["transaction_id"] == "current"
    assert result["last_full_list"]["date"] == "2024-11-01"


@pytest.mark.parametrize("total, pct_basis, pct", [(None, None, None), (100, "filed_total_partial", 60.0)])
def test_current_traded_5pct_list_reports_disclosure_and_percentage_basis(monkeypatch, total, pct_basis, pct):
    api = Server([item("current", "CS01", "2026-11-01", CS_UP), item("full", "CS01", "2025-11-01", CS_UP)])
    service = make_service(api.client())
    texts = {"current": _cs01((INVESTOR, 60), heading=TRADED_HEADING, total=total),
             "full": _cs01((INVESTOR, 70), (INDIVIDUAL, 30), total=100)}
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda data: [(texts[data.decode()], False)])
    monkeypatch.setattr(server, "_svc", service)

    result = json.loads(server.get_shareholders(NUM))

    assert result["transaction_id"] == "current"
    assert result["traded_5pct"] is True and result["basis"] == "partial"
    assert "only holders of 5% or more are listed" in result["note"]
    assert "only holders of 5% or more are listed" in result["verdict"]
    assert result["pct_basis"] == pct_basis
    assert result["holders"][0]["pct"] == pct
    assert result["holders"][0]["pct_of_class"] is None
    assert result["last_full_list"]["date"] == "2025-11-01"
    assert service.cache.filing(NUM, "current")["traded_5pct"] == 1
    assert json.loads(server.get_shareholders(NUM)) == result
    assert api.doc_txs == ["current", "full"]


def test_lookback_skips_older_traded_5pct_list_even_if_rows_reconcile(monkeypatch):
    api = Server([item("current", "CS01", "2026-11-01", CS_UP), item("older", "CS01", "2025-11-01", CS_UP),
                  item("full", "CS01", "2024-11-01", CS_UP)])
    texts = {"current": _cs01((DEPOSITORY, 100), total=100),
             "older": _cs01((INVESTOR, 100), heading=TRADED_HEADING, total=100),
             "full": _cs01((INVESTOR, 70), (INDIVIDUAL, 30), total=100)}
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda data: [(texts[data.decode()], False)])

    result = make_service(api.client()).shareholders(NUM)

    assert api.doc_txs == ["current", "older", "full"]
    assert result["last_full_list"]["date"] == "2024-11-01"


def test_text_cs01_recognises_wrapped_traded_5pct_heading():
    heading = TRADED_HEADING.upper().replace("AT LEAST 5%", "AT LEAST\n5 %")
    result = extract.parse_cs01_text(_cs01((INVESTOR, 60), heading=heading, total=100))

    assert result.traded_5pct is True
    assert result.holdings[0].shares == 60


def test_non_traded_cs01_keeps_unreconciled_warning():
    heading = TRADED_HEADING.replace("a traded company", "a non-traded company")
    result = extract.parse_cs01_text(_cs01((INVESTOR, 60), heading=heading, total=100))

    assert result.traded_5pct is False
    assert "not the filed total" in result.note


@pytest.mark.parametrize("heading_in_text", [False, True], ids=["ocr-heading", "text-layer-heading"])
def test_ocr_cs01_keeps_traded_5pct_rows_below_filed_total(monkeypatch, heading_in_text):
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda _data: [(TRADED_HEADING if heading_in_text else "", False)])
    ocr = _cs01((INVESTOR, 60), heading="Shareholders" if heading_in_text else TRADED_HEADING, total=100)
    monkeypatch.setattr(extract, "_ocr", lambda _data: (ocr, False))

    result = extract.extract_from_pdf(b"mock scanned CS01")

    assert result.method == "ocr"
    assert result.traded_5pct is True
    assert result.holdings[0].shares == 60


def test_ocr_traded_5pct_list_uses_filed_total_from_text_layer(monkeypatch):
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda _data: [("Total number of shares: 100", False)])
    ocr = _cs01((INVESTOR, 60), heading=TRADED_HEADING)
    monkeypatch.setattr(extract, "_ocr", lambda _data: (ocr, False))

    result = extract.extract_from_pdf(b"mock scanned CS01")

    assert result.method == "ocr" and result.traded_5pct is True
    assert result.total_shares == 100


def test_traded_schedule_total_is_not_used_as_issued_shares(monkeypatch):
    schedule = f"SHAREHOLDING SUMMARY\nOrdinary Shares\n{INVESTOR} 60\nTotal Ordinary Shares: 60\n60"
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda _data: [(f"{TRADED_HEADING}\n{schedule}", False)])

    result = extract.extract_from_pdf(b"mock CS01 with schedule")

    assert result.traded_5pct is True
    assert result.holdings[0].shares == 60
    assert result.total_shares is None


@pytest.mark.parametrize("address", ["12 EXAMPLESTRAAT 1000 AA AMSTERDAM NETHERLANDS",
                                     "EXAMPLESTRAAT 12-14 1000 AA AMSTERDAM NETHERLANDS"])
def test_traded_cs01_strips_dutch_registered_address(address):
    result = extract.parse_cs01_text(_cs01((f"{ADDRESS_HOLDER} {address}", 100), heading=TRADED_HEADING))

    assert result.holdings[0].raw_name == ADDRESS_HOLDER
    assert result.holdings[0].name == ADDRESS_HOLDER


@pytest.mark.parametrize("reread", ["heading-found", "unreadable", "no-ocr"])
def test_v14_cache_rereads_cs01_before_accepting_it_as_full(monkeypatch, tmp_path, reread):
    api = Server([item("current", "CS01", "2026-11-01", CS_UP), item("older", "CS01", "2025-11-01", CS_UP),
                  item("full", "CS01", "2024-11-01", CS_UP)])
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as legacy:
        legacy.executescript("""
            CREATE TABLE filings(company TEXT, transaction_id TEXT, form TEXT, filed TEXT, doc_url TEXT, method TEXT,
                                 note TEXT, total_shares INTEGER, fetched_at REAL, caps TEXT, unreadable INTEGER DEFAULT 0,
                                 filed_totals_present INTEGER DEFAULT 0, PRIMARY KEY(company, transaction_id));
            CREATE TABLE holdings(company TEXT, transaction_id TEXT, raw_name TEXT, normalised TEXT, entity_type TEXT,
                                  share_class TEXT, shares INTEGER, full_name TEXT);
            PRAGMA user_version = 14;
        """)
        legacy.execute("INSERT INTO filings VALUES(?, 'older', 'CS01', '2025-11-01', '', 'text', '', 100, 0, '', 0, 1)", (NUM,))
        legacy.execute("INSERT INTO holdings VALUES(?, 'older', ?, ?, 'company', 'Ordinary', 100, NULL)", (NUM, INVESTOR, INVESTOR))
    texts = {"current": _cs01((DEPOSITORY, 100), total=100),
             "older": _cs01((INVESTOR, 100), heading=TRADED_HEADING, total=100),
             "full": _cs01((INVESTOR, 70), (INDIVIDUAL, 30), total=100)}

    def pdf_text(data):
        tx = data.decode()
        if tx == "older":
            if reread == "unreadable":
                raise ValueError("unreadable PDF")
            if reread == "no-ocr":
                return ""
        return texts[tx]

    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda data: [(pdf_text(data), False)])
    service = make_service(api.client())
    service.cache = Cache(path)

    assert service.cache.holdings(NUM, "older")[0]["raw_name"] == INVESTOR
    result = service.shareholders(NUM)

    assert api.doc_txs == ["current", "older", "full"]
    assert result["last_full_list"]["date"] == "2024-11-01"
    assert service.cache.filing(NUM, "older")["traded_5pct"] == (1 if reread == "heading-found" else None)
    assert service.cache.holdings(NUM, "older")[0]["raw_name"] == INVESTOR
    if reread != "heading-found":
        assert "disclosure threshold could not be verified" in result["note"]


@pytest.mark.parametrize("name", [DEPOSITORY, SETTLEMENT_NOMINEE, "NORTHWICK CLEARING SERVICES NOMINEES LIMITED",
                                  "EXAMPLE INTERNATIONAL DEPOSITARY LIMITED"])
def test_depository_and_settlement_nominee_override_legal_form(name):
    assert classify_holder(name, entity_type="company") == "nominee"


def test_crest_in_an_unrelated_firm_name_stays_a_company():
    assert classify_holder("MALLOW CREST TECHNOLOGY LIMITED") == "company"


@pytest.mark.parametrize("current_rows", [
    [(DEPOSITORY, 100)],
    [(DEPOSITORY, 45), (SETTLEMENT_NOMINEE, 45), (INVESTOR, 10)],
], ids=["all-nominees", "90-percent-nominees"])
def test_depository_list_keeps_current_and_returns_newest_older_full_list(monkeypatch, current_rows):
    service, api = _service(monkeypatch, [
        item("current", "CS01", "2026-11-02", CS_UP, made_up="2026-11-01"),
        item("same-date", "CS01", "2026-11-01", CS_UP, made_up="2026-11-01"),
        item("no-update", "CS01", "2026-10-01", CS_NO),
        item("older-nominee", "CS01", "2026-09-01", CS_UP),
        item("corrected", "RP04CS01", "2026-11-10", cat="miscellaneous", made_up="2026-08-01"),
        item("original", "CS01", "2026-08-02", CS_UP, made_up="2026-08-01"),
        item("older-full", "CS01", "2026-07-01", CS_UP),
    ], {
        "current": current_rows,
        "same-date": [(INVESTOR, 100)],
        "older-nominee": [(SETTLEMENT_NOMINEE, 60)],
        "corrected": [(INVESTOR, 45), (INDIVIDUAL, 15)],
        "original": [(INVESTOR, 30), (INDIVIDUAL, 30)],
        "older-full": [(INVESTOR, 15), (INDIVIDUAL, 45)],
    })

    result = service.shareholders(NUM, max_filings=3)

    assert api.doc_txs == ["current", "older-nominee", "corrected"]
    assert result["transaction_id"] == "current"
    assert result["as_of"] == "2026-11-01"
    assert result["total_shares"] == 100
    assert [(row["raw_name"], row["shares"]) for row in result["holdings"]] == current_rows
    assert result["is_latest"] is True
    assert result["newer_unreadable"] == []
    historical = result["last_full_list"]
    assert historical["date"] == "2026-08-01"
    assert historical["source_type"] == "RP04CS01"
    assert [(h["raw_name"], h["shares"], h["holder_type"]) for h in historical["holders"]] == [
        (INVESTOR, 45, "company"), (INDIVIDUAL, 15, "individual"),
    ]
    assert "settlement depository" in historical["note"]
    assert "2026-08-01" in historical["note"] and "may have changed" in historical["note"]
    assert result["documents_read"] == 3
    assert service.shareholders(NUM, max_filings=3) == result
    assert api.doc_txs == ["current", "older-nominee", "corrected"]


def test_depository_list_with_no_older_list_keeps_current(monkeypatch):
    service, api = _service(monkeypatch, [item("current", "CS01", "2026-11-01", CS_UP)],
                            {"current": [(DEPOSITORY, 100)]})

    result = service.shareholders(NUM)

    assert "last_full_list" not in result
    assert result["holdings"][0]["raw_name"] == DEPOSITORY
    assert api.doc_txs == ["current"]


def test_normal_list_does_not_fetch_older_documents(monkeypatch):
    service, api = _service(monkeypatch, [item("current", "CS01", "2026-11-01", CS_UP),
                                        item("older", "AR01", "2016-03-01")],
                            {"current": [(DEPOSITORY, 89), (INVESTOR, 11)], "older": [(INDIVIDUAL, 60)]})

    result = service.shareholders(NUM)

    assert "last_full_list" not in result
    assert api.doc_txs == ["current"]
    assert "annual-return" not in api.cats()


def test_depository_lookback_reports_exhausted_budget(monkeypatch):
    monkeypatch.setenv("CH_INVESTORS_LOOKBACK_DOCS", "0")  # no extra look-back allowance, so the cap is hit
    service, api = _service(monkeypatch, [item("current", "CS01", "2026-11-01", CS_UP),
                                        item("unlisted-rows", "CS01", "2026-10-01", CS_UP),
                                        item("older", "AR01", "2016-03-01")],
                            {"current": [(DEPOSITORY, 100)], "older": [(INVESTOR, 60)]})

    result = service.shareholders(NUM, max_filings=2)

    assert "last_full_list" not in result
    assert api.doc_txs == ["current", "unlisted-rows"]
    assert "budget reached" in result["note"]
    assert "last full list" in result["note"]
    assert result["newer_unreadable"] == []
    assert result["is_latest"] is True


def test_tool_keeps_historical_rows_percentages_and_counts_separate(monkeypatch):
    investors = [(f"BRINDLEFEN VENTURES {i} LIMITED", 2) for i in range(51)]
    service, api = _service(monkeypatch, [item("current", "CS01", "2026-11-01", CS_UP),
                                        item("older", "AR01", "2016-03-01")],
                            {"current": [(DEPOSITORY, 100)], "older": investors + [(INDIVIDUAL, 98)]})
    monkeypatch.setattr(server, "_svc", service)

    result = json.loads(server.get_shareholders(NUM))

    assert api.doc_txs == ["current", "older"]
    assert result["total_rows"] == result["shown_rows"] == 1
    assert "1 nominee" in result["verdict"] and "corporate holder" not in result["verdict"]
    assert "last full list" in result["verdict"] and "2016-03-01" in result["verdict"]
    current, = result["holders"]
    assert (current["name"], current["pct"], current["holder_type"]) == (DEPOSITORY, 100.0, "nominee")
    historical = result["last_full_list"]
    assert len(historical["holders"]) == 50
    assert historical["tail_summary"]["count"] == 1
    assert all(row["pct"] == 1.0 and row["holder_type"] == "company" for row in historical["holders"])
    assert all(row.keys() == current.keys() and row["provenance"]["date"] == "2016-03-01"
               for row in historical["holders"])
    assert INDIVIDUAL not in json.dumps(result)


def test_lookback_allowance_reaches_full_list_past_the_cap(monkeypatch):
    monkeypatch.delenv("CH_INVESTORS_LOOKBACK_DOCS", raising=False)
    service, api = _service(monkeypatch, [item("current", "CS01", "2026-11-01", CS_UP),
                                        item("unlisted-rows", "CS01", "2026-10-01", CS_UP),
                                        item("older", "AR01", "2016-03-01")],
                            {"current": [(DEPOSITORY, 100)], "older": [(INVESTOR, 60)]})

    result = service.shareholders(NUM, max_filings=2)

    assert api.doc_txs == ["current", "unlisted-rows", "older"]
    assert result["last_full_list"]["holders"]


def test_limited_partnership_stays_a_fund():
    from ch_investors.holders import classify_holder
    assert classify_holder("NORTHWICK GROWTH III LIMITED PARTNERSHIP") == "fund"
