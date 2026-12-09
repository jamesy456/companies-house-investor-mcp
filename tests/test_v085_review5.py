"""Review-5 regressions using offline filings and invented holder names."""
import io
import json

import pytest
from PIL import Image, ImageDraw
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from ch_investors import extract, server
from ch_investors.analysis import fund_signal
from ch_investors.client import CompaniesHouseError, DocBudget
from ch_investors.db import Cache
from ch_investors.holders import classify_holder, group_holdings, present
from ch_investors.normalise import classify
from test_v07_history import CS_UP, NUM, Server, holder, item, make_service
from test_v085_depository_lists import TRADED_HEADING, _cs01


CUSTODY = "Grayspindle Central Securities Depository NV"
HOLDER = "Juniperawl Optics Limited"
OTHER = "Tamsin Quillwake"


def _lookup(monkeypatch, filings):
    api = Server([item(tx, "CS01", date, CS_UP) for tx, date, _text in filings])
    documents = {tx: text for tx, _date, text in filings}

    def pdf_text(data):
        text = documents[data.decode()]
        if text is None:
            raise ValueError("corrupt PDF")
        return text

    monkeypatch.setattr(extract, "_read_pdf_pages", lambda data: [(pdf_text(data), False)])
    monkeypatch.setenv("CH_INVESTORS_OCR", "0")
    monkeypatch.setenv("CH_INVESTORS_LOOKBACK_DOCS", "6")
    return make_service(api.client()), api


def _cached_before_disclosure_check(service, tx):
    ex = extract.Extraction(holdings=[holder(HOLDER, 60), holder(OTHER, 40)], total_shares=100,
                            method="text", filed_totals_present=True)
    service.cache.save_filing(NUM, tx, "CS01", "2026-10-01", "", ex)
    with service.cache.db:
        service.cache.db.execute("UPDATE filings SET traded_5pct=NULL WHERE company=? AND transaction_id=?", (NUM, tx))


def _open_v15_cache(tmp_path, tx, ex):
    path = tmp_path / "legacy.sqlite"
    old = Cache(path)
    old.save_filing(NUM, tx, "CS01", "2025-10-01", "", ex)
    with old.db:
        old.db.execute("ALTER TABLE filings DROP COLUMN needs_recheck")
        old.db.execute("PRAGMA user_version = 15")
    old.db.close()
    return Cache(path)


def _schedule(total=60):
    return f"SHAREHOLDING SUMMARY\nOrdinary Shares\n{HOLDER} {total}\nTotal Ordinary Shares: {total}\n{total}"


def test_unreconciled_nominee_list_stays_current(monkeypatch):
    service, _api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((CUSTODY, 95), total=100)),
        ("full", "2025-10-01", _cs01((HOLDER, 60), (OTHER, 40), total=100)),
    ])

    result = present(service.shareholders(NUM))

    assert result["transaction_id"] == "current"
    assert result["basis"] == "partial"
    assert result["holders"][0]["pct"] == 95
    assert result["last_full_list"]["date"] == "2025-10-01"
    assert result["newer_unreadable"] == []


@pytest.mark.parametrize("statement,read,verified", [
    ("No shareholder met the 5% threshold.", "text", True),
    ("No shareholder met the 5% threshold.", "ocr", True),
    ("No shareholders hold 5% or more of the shares.", "text", True),
    ("No shareholders hold at least 5% of the shares.", "ocr", True),
    ("No shareholders 5% or more.", "text", True),
    ("No shareholders hold 5% or more of any class\nother than those listed in the attached schedule.", "text", False),
    ("No shareholders hold 5% or more except for those disclosed separately.", "ocr", False),
    ("No shareholders hold 5% or more of the shares listed here.", "text", False),
    ("No shareholder held less than 5%.", "text", False),
    ("No shareholder exceeded the 5% threshold.", "text", False),
    ("No shareholder exceeded the 5% threshold.", "ocr", False),
    ("No qualifying holders.", "text", False),
])
def test_explicit_empty_traded_disclosure_stays_current(monkeypatch, statement, read, verified):
    empty = _cs01(heading=f"{TRADED_HEADING}\n{statement}", total=100)
    service, api = _lookup(monkeypatch, [
        ("current", "2026-10-01", empty if read == "text" else ""),
        ("full", "2025-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    if read == "ocr":
        monkeypatch.setattr(extract, "_ocr", lambda _data: (empty, False))
    else:
        monkeypatch.setattr(extract, "_has_unread_page_after_threshold", lambda _data: False)
    monkeypatch.setattr(server, "_svc", service)

    result = json.loads(server.get_shareholders(NUM))

    if not verified:
        assert result["transaction_id"] == "full"
        assert result["newer_unreadable"][0]["transaction_id"] == "current"
        assert "traded_5pct" not in result
    else:
        assert result["transaction_id"] == "current"
        assert result["as_of"] == "2026-10-01"
        assert result["basis"] == "partial" and result["traded_5pct"] is True
        assert result["empty_state"] == "no_qualifying_holders"
        assert result["holders"] == []
        assert "No holder met the 5% threshold" in result["verdict"]
        assert result["last_full_list"]["date"] == "2025-10-01"
        assert json.loads(server.get_shareholders(NUM)) == result
        assert api.doc_txs == ["current", "full"]


@pytest.mark.parametrize("image_schedule", [False, True])
def test_threshold_disclosure_with_following_image_schedule_stays_unknown(monkeypatch, image_schedule):
    cover = f"{TRADED_HEADING}\nNo shareholders hold 5% or more of the shares."
    pdf = io.BytesIO()
    doc = canvas.Canvas(pdf)
    for i, line in enumerate(cover.splitlines()):
        doc.drawString(50, 750 - i * 20, line)
    if image_schedule:
        doc.showPage()
        schedule = Image.new("RGB", (400, 80), "white")
        ImageDraw.Draw(schedule).text((10, 10), f"SHAREHOLDING SUMMARY\n{HOLDER} 60", fill="black")
        doc.drawImage(ImageReader(schedule), 50, 650)
    doc.save()
    ocr_calls = []

    def ocr(data):
        ocr_calls.append(data)
        return cover, False  # OCR could not read the schedule image.

    monkeypatch.setattr(extract, "_ocr", ocr)
    result = extract.extract_from_pdf(pdf.getvalue())

    assert ocr_calls == ([pdf.getvalue()] if image_schedule else [])
    assert not result.holdings
    assert (result.note == extract.EMPTY_TRADED_DISCLOSURE) == (not image_schedule)


def test_threshold_disclosure_with_following_zero_share_row_stays_unknown():
    text = _cs01((OTHER, 0), heading=f"{TRADED_HEADING}\nNo shareholders hold 5% or more.")

    result = extract.parse_cs01_text(text)

    assert result.ceased == 1
    assert result.note != extract.EMPTY_TRADED_DISCLOSURE


def test_v15_empty_disclosure_is_rechecked_before_taking_precedence(monkeypatch, tmp_path):
    service, api = _lookup(monkeypatch, [
        ("legacy", "2025-10-01", _cs01(heading=f"{TRADED_HEADING}\nNo shareholder exceeded the 5% threshold.")),
        ("full", "2024-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    service.cache = _open_v15_cache(tmp_path, "legacy", extract.Extraction(
        method="text", note=extract.EMPTY_TRADED_DISCLOSURE, traded_5pct=True,
    ))

    result = service.shareholders(NUM)

    assert result["transaction_id"] == "full"
    assert result["newer_unreadable"][0]["transaction_id"] == "legacy"
    assert api.doc_txs == ["legacy", "full"]


@pytest.mark.parametrize("schedule_layer", ["text", "ocr"])
def test_historical_schedule_subtotal_cannot_replace_issued_total(monkeypatch, schedule_layer):
    cover = "Total number of shares: 100"
    schedule = (f"SHAREHOLDING SUMMARY\nOrdinary Shares\n{HOLDER} 60\nTotal Ordinary Shares: 60\n60"
                "\nTotal number of shares: 60")
    document = cover + "\n" + schedule if schedule_layer == "text" else cover
    service, _api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((CUSTODY, 100), total=100)),
        ("subtotal", "2025-10-01", document),
        ("full", "2024-10-01", _cs01((HOLDER, 75), (OTHER, 25), total=100)),
    ])
    if schedule_layer == "ocr":
        monkeypatch.setattr(extract, "_ocr", lambda _data: (schedule, False))

    result = present(service.shareholders(NUM))

    assert service.cache.filing(NUM, "subtotal")["total_shares"] == 100
    assert result["last_full_list"]["date"] == "2024-10-01"
    assert result["last_full_list"]["holders"][0]["pct"] == 75


@pytest.mark.parametrize("schedule_layer", ["text", "ocr"])
@pytest.mark.parametrize("issued", [None, 60, 100])
def test_historical_schedule_reconciles_to_statement_of_capital(monkeypatch, schedule_layer, issued):
    schedule = _schedule()
    if issued is not None:
        schedule += f"\nStatement of Capital (Totals)\nTotal number of shares: {issued}"
    service, _api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((CUSTODY, 100), total=100)),
        ("schedule", "2025-10-01", schedule if schedule_layer == "text" else ""),
        ("full", "2024-10-01", _cs01((HOLDER, 75), (OTHER, 25), total=100)),
    ])
    if schedule_layer == "ocr":
        monkeypatch.setattr(extract, "_ocr", lambda _data: (schedule, False))

    result = present(service.shareholders(NUM))

    cached = service.cache.filing(NUM, "schedule")
    assert cached["total_shares"] == issued
    assert bool(cached["filed_totals_present"]) == (issued is not None)
    assert result["last_full_list"]["date"] == ("2025-10-01" if issued == 60 else "2024-10-01")


@pytest.mark.parametrize("capital", [100, 110])
def test_repeated_issued_total_keeps_schedule_ownership(monkeypatch, capital):
    document = (f"Total number of shares: 100\nSHAREHOLDING SUMMARY\nOrdinary Shares\n"
                f"{HOLDER} 60\n{OTHER} 40\nTotal Ordinary Shares: 100\n100\n"
                f"Statement of Capital\nTotal number of shares: {capital}")
    service, _api = _lookup(monkeypatch, [("current", "2026-10-01", document)])

    result = present(service.shareholders(NUM))

    if capital == 100:
        assert result["basis"] == "full"
        assert [row["pct"] for row in result["holders"]] == [60, 40]
    else:
        assert result["basis"] == "partial"
        assert [row["pct"] for row in result["holders"]] == [None, None]


@pytest.mark.parametrize("reread_failed", [False, True])
def test_v15_schedule_subtotal_requires_a_reread_before_it_can_be_full(monkeypatch, tmp_path, reread_failed):
    schedule = _schedule() + "\nStatement of Capital\nTotal number of shares: 100"
    service, api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((CUSTODY, 100), total=100)),
        ("legacy", "2025-10-01", schedule if not reread_failed else None),
        ("full", "2024-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    service.cache = _open_v15_cache(tmp_path, "legacy", extract.Extraction(
        holdings=[holder(HOLDER, 60)], total_shares=60, method="text", filed_totals_present=True,
    ))

    result = service.shareholders(NUM)

    assert api.doc_txs == ["current", "legacy", "full"]
    assert result["last_full_list"]["date"] == "2024-10-01"
    cached = service.cache.filing(NUM, "legacy")
    assert cached["total_shares"] == (60 if reread_failed else 100)
    assert bool(cached["needs_recheck"]) == reread_failed
    assert service.cache.holdings(NUM, "legacy")[0]["shares"] == 60
    api.doc_txs.clear()
    assert service.shareholders(NUM)["last_full_list"]["date"] == "2024-10-01"
    assert api.doc_txs == (["legacy"] if reread_failed else [])


@pytest.mark.parametrize("schedule_layer", ["text", "ocr"])
@pytest.mark.parametrize("issued", [0, 50])
def test_schedule_above_issued_total_uses_partial_row_sum(monkeypatch, schedule_layer, issued):
    cover = f"Total number of shares: {issued}"
    schedule = _schedule()
    service, _api = _lookup(monkeypatch, [
        ("current", "2026-10-01", cover + "\n" + schedule if schedule_layer == "text" else cover),
    ])
    if schedule_layer == "ocr":
        monkeypatch.setattr(extract, "_ocr", lambda _data: (schedule, False))

    result = present(service.shareholders(NUM))

    assert result["basis"] == "partial" and result["pct_basis"] == "row_sum"
    assert result["holders"][0]["pct"] == 100
    assert result["holders"][0]["pct_of_class"] is None
    assert f"the filed issued total is {issued}" in result["note"]


@pytest.mark.parametrize("verified_heading", [False, True])
def test_migration_preserves_complete_rows_after_partial_vision_read(monkeypatch, verified_heading):
    heading = TRADED_HEADING if verified_heading else "Full details of shareholders"
    service, _api = _lookup(monkeypatch, [("cached", "2026-10-01", _cs01(heading=heading, total=100))])
    _cached_before_disclosure_check(service, "cached")
    monkeypatch.setattr(extract, "_page_images", lambda _data: [b"rendered scan"])
    service.vision = lambda _pages, _text: [{"name": HOLDER, "shares": 60}]
    before = service.cache.holdings(NUM, "cached")

    result = service.shareholders(NUM)

    assert result["holdings"] == before == service.cache.holdings(NUM, "cached")
    cached = service.cache.filing(NUM, "cached")
    assert cached["method"] == "text" and cached["total_shares"] == 100
    assert cached["traded_5pct"] == (1 if verified_heading else None)


def test_force_refresh_preserves_rows_after_traded_flag_was_saved(monkeypatch):
    service, api = _lookup(monkeypatch, [
        ("cached", "2026-10-01", _cs01(heading=TRADED_HEADING, total=100)),
    ])
    _cached_before_disclosure_check(service, "cached")
    monkeypatch.setattr(extract, "_page_images", lambda _data: [b"rendered scan"])
    service.vision = lambda _pages, _text: [{"name": HOLDER, "shares": 60}]
    rows = service.cache.holdings(NUM, "cached")

    assert service.shareholders(NUM)["holdings"] == rows
    assert service.cache.filing(NUM, "cached")["traded_5pct"] == 1
    result = service.shareholders(NUM, force_refresh=True)

    assert result["holdings"] == rows == service.cache.holdings(NUM, "cached")
    assert "showing the cached result" in result["note"]
    assert api.doc_txs == ["cached", "cached"]


@pytest.mark.parametrize("reread", [[(HOLDER, 100)], [(HOLDER, 55), (OTHER, 35)]])
def test_force_refresh_preserves_cached_ordinary_rows_or_shares_from_unverified_read(monkeypatch, reread):
    service, _api = _lookup(monkeypatch, [("cached", "2026-10-01", _cs01(*reread))])
    service.cache.save_filing(NUM, "cached", "CS01", "2026-10-01", "", extract.Extraction(
        holdings=[holder(HOLDER, 60), holder(OTHER, 40)], total_shares=100, method="text", filed_totals_present=True,
    ))
    rows = service.cache.holdings(NUM, "cached")

    result = service.shareholders(NUM, force_refresh=True)

    assert result["holdings"] == rows == service.cache.holdings(NUM, "cached")
    assert service.cache.filing(NUM, "cached")["traded_5pct"] == 0


def test_force_refresh_preserves_cached_rows_from_omitted_class(monkeypatch):
    document = (f"Total number of shares: 60\nSHAREHOLDING SUMMARY\nOrdinary Shares\n"
                f"{HOLDER} 60\nTotal Ordinary Shares: 60\nPreference Shares\nDetails on enclosed CD: 40\n100")
    service, api = _lookup(monkeypatch, [("cached", "2026-10-01", document)])
    service.cache.save_filing(NUM, "cached", "CS01", "2026-10-01", "", extract.Extraction(
        holdings=[holder(HOLDER, 60), holder(OTHER, 40, "PREFERENCE")],
        total_shares=100, method="text", filed_totals_present=True,
    ))
    rows = service.cache.holdings(NUM, "cached")

    result = service.shareholders(NUM, force_refresh=True)

    assert api.doc_txs == ["cached"]
    assert result["holdings"] == rows == service.cache.holdings(NUM, "cached")
    assert service.cache.filing(NUM, "cached")["total_shares"] == 100


def test_lookback_cap_is_local_to_each_lookup_with_shared_budget(monkeypatch):
    service, api = _lookup(monkeypatch, [
        ("first", "2026-10-01", _cs01((CUSTODY, 100), total=100)),
        ("full", "2025-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    budget = DocBudget(max_docs=4)
    assert service.shareholders(NUM, budget=budget)["documents_read"] == 2
    assert budget.max_docs == 4

    traded = _cs01((HOLDER, 60), heading=TRADED_HEADING, total=100)
    second, api2 = _lookup(monkeypatch, [(str(year), f"{year}-10-01", traded) for year in range(2026, 2016, -1)])
    result = second.shareholders(NUM, budget=budget)

    assert result["documents_read"] == len(api2.doc_txs) == 8
    assert "read 10 of at most 10 documents" in result["budget_note"]
    assert budget.max_docs == 4
    assert service.shareholders(NUM, budget=budget)["documents_read"] == 0
    assert api.doc_txs == ["first", "full"]


def test_unknown_migration_disclosure_does_not_grant_extra_documents(monkeypatch):
    service, api = _lookup(monkeypatch, [
        ("cached", "2026-10-01", ""),
        ("full", "2025-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    _cached_before_disclosure_check(service, "cached")

    result = service.shareholders(NUM, max_filings=1)

    assert result["transaction_id"] == "cached" and result["partial"]
    assert "last_full_list" not in result
    assert api.doc_txs == ["cached"]
    assert "read 1 of at most 1 documents" in result["budget_note"]


@pytest.mark.parametrize("cached", [False, True], ids=["uncached", "cached"])
def test_ocr_preflight_skip_counts_historical_candidate(monkeypatch, cached):
    service, _api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((CUSTODY, 100), total=100)),
        ("scan", "2025-10-01", ""),
        ("full", "2024-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    if cached:
        _cached_before_disclosure_check(service, "scan")
    monkeypatch.setattr(extract, "_ocr_available", lambda: True)
    read_pages = extract._read_pdf_pages
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda data: [("", True)] * 3 if data == b"scan" else read_pages(data))
    monkeypatch.setattr(extract, "_ocr", lambda *_args, **_kw: pytest.fail("scan should be skipped before OCR"))
    budget = DocBudget(max_ocr_pages=4, ocr_pages_used=2)

    result = service.shareholders(NUM, budget=budget)

    assert result["ocr_pages_read"] == 0
    assert budget.ocr_pages_used == 2 and budget.reached == "ocr_pages"
    assert "1 older candidate filing(s) not read" in result["budget_note"]
    assert "2025-10-01" in result["budget_note"]
    assert [entry["reason"] for entry in result["last_full_list"]["newer_unreadable"]] == ["not_read_ocr_budget"]


@pytest.mark.parametrize("pages_used", [2, 4])
def test_ocr_budget_note_does_not_carry_into_next_lookup(monkeypatch, pages_used):
    service, _api = _lookup(monkeypatch, [("scan", "2026-10-01", "")])
    monkeypatch.setattr(extract, "_ocr_available", lambda: True)
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda _data: [("", True)] * 3)
    monkeypatch.setattr(extract, "_ocr", lambda *_args, **_kw: pytest.fail("scan should be skipped before OCR"))
    budget = DocBudget(max_ocr_pages=4, ocr_pages_used=pages_used)
    assert service.shareholders(NUM, budget=budget)["budget_note"]
    assert budget.reached == "ocr_pages"

    service, _api = _lookup(monkeypatch, [("text", "2026-10-01", _cs01((HOLDER, 100), total=100))])
    result = service.shareholders(NUM, budget=budget)

    assert result["transaction_id"] == "text"
    assert result["budget_note"] == "" and budget.reached == ""
    assert budget.ocr_pages_used == pages_used


def test_historical_list_note_qualifies_newer_failed_download(monkeypatch):
    service, _api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((CUSTODY, 100), total=100)),
        ("missed", "2025-10-01", ""),
        ("full", "2024-10-01", _cs01((HOLDER, 100), total=100)),
    ])
    download = service.client.document_pdf

    def download_with_missing_candidate(meta):
        if meta.endswith("/missed"):
            raise CompaniesHouseError("test download failure")
        return download(meta)

    monkeypatch.setattr(service.client, "document_pdf", download_with_missing_candidate)

    result = present(service.shareholders(NUM))

    assert result["newer_unreadable"] == [] and result["is_latest"]
    historical = result["last_full_list"]
    assert historical["date"] == "2024-10-01"
    assert historical["newer_unreadable"][0]["reason"] == "fetch_failed"
    assert "2025-10-01" in historical["note"]
    assert "most recent full list we could verify" in historical["note"]
    assert "most recent full list we could verify" in result["verdict"]


def test_book_depository_company_does_not_trigger_lookback(monkeypatch):
    publisher = "The Mothwick Central Book Depository Limited"
    service, api = _lookup(monkeypatch, [
        ("current", "2026-10-01", _cs01((publisher, 90), (OTHER, 10), total=100)),
        ("full", "2025-10-01", _cs01((HOLDER, 100), total=100)),
    ])

    result = present(service.shareholders(NUM))

    assert result["holders"][0]["holder_type"] == "company"
    assert classify_holder(CUSTODY) == "nominee"
    assert api.doc_txs == ["current"]


def test_college_and_council_need_institutional_name_patterns():
    people = ["Leona Violet College", "Tessa Council", "Prof Edith Council"]
    bodies = ["Fallowstitch College Dunloe", "The Velvetfen College", "College of Fogbarrow",
              "Sedgeknoll District Council", "Council of Hartswold"]
    assert [classify(name) for name in people] == ["individual"] * len(people)
    assert [classify(name) for name in bodies] == ["company"] * len(bodies)
    cached_people = [{"raw_name": name, "entity_type": "company", "shares": 1} for name in people]
    view = present({"holdings": cached_people}, holder_types=["corporate"])
    assert view["holders"] == [] and view["filtered_out_by_type"] == {"individual": 3}


def test_limited_partnership_phrase_must_be_legal_suffix():
    name = "Ternwhistle Limited Partnership Services Limited"
    partnership = "Ternwhistle Limited Partnership"
    assert classify_holder(name) == "company" and not fund_signal(name)
    assert classify_holder(partnership) == "fund" and fund_signal(partnership)


def test_dutch_address_stripping_keeps_full_legal_name_or_filed_text():
    firm = "Rillknot BV Holdings NV"
    unrecognised_address = "Rillknot BV Holdings NV Complex Building 42 1015 AB NETHERLANDS"
    result = extract.parse_cs01_text(_cs01(
        (firm + " Fossielgracht 12 1015 AB AMSTERDAM NETHERLANDS", 60),
        ("Rillknot BV Fossielgracht 12 1015 AB AMSTERDAM NETHERLANDS", 25),
        (unrecognised_address.replace("BV ", "BV\n"), 15), heading=TRADED_HEADING, total=100,
    ))

    rows = group_holdings([{"raw_name": h.raw_name, "shares": h.shares} for h in result.holdings])
    assert [(row["name"], row["shares"]) for row in rows] == [
        (firm, 60), ("Rillknot BV", 25), (unrecognised_address, 15),
    ]
    assert len({h.normalised for h in result.holdings}) == 3
