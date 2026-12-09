"""Tests for scanned and mixed-layout CS01s: tesseract word boxes, shareholding summaries, fallbacks."""
import io
import shutil

import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

import ch_investors.extract as extract
from ch_investors.extract import (_lines_from_tsv, extract_from_pdf, parse_cs01_text,
                                  parse_summary_text)
from ch_investors.service import InvestorService
from ch_investors.db import Cache
from conftest import FakeCH, make_cs01
import httpx
from ch_investors.client import CompaniesHouseClient, RateLimiter


def tsv(words):
    """Build tesseract TSV text. words: (left, top, width, height, text)."""
    rows = ["level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"]
    for i, (l, t, w, h, text) in enumerate(words):
        rows.append(f"5\t1\t1\t1\t{i}\t{i}\t{l}\t{t}\t{w}\t{h}\t95\t{text}")
    return "\n".join(rows)


def test_lines_from_tsv_rebuilds_two_column_rows():
    # "Shareholding 2:" label at x=61 and its value at x=313, same y: one visual row.
    text = _lines_from_tsv(tsv([(61, 407, 130, 20, "Shareholding"), (214, 407, 30, 20, "2:"),
                                (313, 407, 40, 20, "500"), (362, 407, 90, 20, "ORDINARY"), (500, 407, 60, 20, "shares"),
                                (62, 467, 60, 20, "Name:"), (313, 467, 90, 20, "AIMEE"), (401, 467, 100, 20, "CUMMINGS")]))
    assert text == ["Shareholding 2: 500 ORDINARY shares", "Name: AIMEE CUMMINGS"]


SUMMARY = """BREWDOG PLC
SHAREHOLDING SUMMARY - 25 NOVEMBER 2024
Ordinary A Shares # of Ordinary A Shares
ALEXANDER BREWER 16,140,637
HSBC Global Custody Nominee (UK) Limited 16,087
Hartfield Trustees and Peter Quill (as trustees of WPP-SJ
Quill) 14,285
Total Ordinary A Shares 16,171,009
Ordinary B Shares
Details on enclosed CD 14,592,223
Preferred C Shares
TSG7 A AIV II (Cayman) L.P. 14,408,897
TSG7 A Lassies and Laddies (Cayman) L.P. 1,712,946
16,121,843
46,885,075
URDP/RM/386720/75/UK MII 14637045.4
"""


def test_parse_summary_schedule_rows_classes_totals():
    ex = parse_summary_text(SUMMARY)
    assert ex.total_shares == 46885075 and len(ex.holdings) == 5 and ex.method == "text"
    a = [h for h in ex.holdings if h.share_class == "Ordinary A"]
    assert sum(h.shares for h in a) == 16171009
    assert a[2].raw_name == "Hartfield Trustees and Peter Quill (as trustees of WPP-SJ Quill)"
    assert sum(h.shares for h in ex.holdings if h.share_class == "Preferred C") == 16121843
    assert "on a disc" in ex.note and "14,592,223" in ex.note  # B class declared outside the document


def test_parse_summary_rejects_class_sum_mismatch():
    ex = parse_summary_text(SUMMARY.replace("16,171,009", "16,200,000"))
    assert ex.holdings == [] and "not trusted" in ex.note


def test_parse_summary_rejects_grand_total_mismatch():
    ex = parse_summary_text(SUMMARY.replace("46,885,075", "46,900,000"))
    assert ex.holdings == [] and "grand total" in ex.note


def test_parse_summary_rejects_stray_rows_and_dropped_counts():
    stray = SUMMARY.replace("ALEXANDER BREWER 16,140,637", "16,140,637")
    assert parse_summary_text(stray).holdings == []  # a nameless row is not guessed at
    dropped = SUMMARY.replace("Quill) 14,285\n", "")  # a wrapped name with no count left
    assert parse_summary_text(dropped).holdings == []
    rows_before_class = SUMMARY.replace("Ordinary A Shares # of Ordinary A Shares\n", "")
    assert parse_summary_text(rows_before_class).holdings == []


def test_summary_schedule_not_invented_from_plain_cs01():
    ex = parse_summary_text("Full details of Shareholders\nShareholding 1: 5 ORDINARY shares held as at the date of this confirmation statement\nName: ONE LIMITED\n")
    assert ex.holdings == [] and "no shareholding summary" in ex.note


def test_ocr_holdings_must_sum_to_filed_total(monkeypatch):
    bad_ocr = ("Full details of Shareholders\nTotal number of shares: 100\n"
               "Shareholding 1: 60 ORDINARY shares held as at the date of this confirmation\nstatement\nName: ONE LIMITED\n"
               "Shareholding 2: 30 ORDINARY shares held as at the date of this confirmation\nstatement\nName: TWO LIMITED\n")
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda _data: [("", False)])  # force the OCR path
    monkeypatch.setattr(extract, "_ocr", lambda d: (bad_ocr, False))
    ex = extract_from_pdf(b"%PDF fake")
    assert ex.holdings == [] and ex.method == "none" and "may have misread" in ex.note


def test_vision_fallback_gets_images_when_ocr_fails(monkeypatch):
    seen = {}

    def vision(images, text):
        seen["images"] = images
        return [{"name": "FALLBACK FUND LP", "shares": 3}]

    monkeypatch.setattr(extract, "_ocr", lambda d: ("", False))
    monkeypatch.setattr(extract, "_page_images", lambda d: [b"png-bytes"])
    ex = extract_from_pdf(make_cs01("X", "1", [], with_list=False), vision_fallback=vision)
    assert ex.method == "vision" and ex.holdings[0].shares == 3
    assert seen["images"] == [b"png-bytes"]


def test_summary_grand_total_line_is_not_a_holder():
    # "Total Shares 150" is the grand total, not a holder called "Total Shares".
    text = ("ACME PLC\nSHAREHOLDING SUMMARY - 1 JANUARY 2025\nOrdinary Shares\n"
            "ALPHA CAPITAL LIMITED 100\nBETA VENTURES LIMITED 50\nTotal Shares 150\n")
    ex = parse_summary_text(text)
    assert [h.raw_name for h in ex.holdings] == ["ALPHA CAPITAL LIMITED", "BETA VENTURES LIMITED"]
    assert ex.total_shares == 150
    bad = parse_summary_text(text.replace("Total Shares 150", "Total Shares 999"))
    assert bad.holdings == [] and "grand total" in bad.note  # a wrong grand total still rejects


def test_fallbacks_run_after_ocr_checksum_rejection(monkeypatch):
    bad_ocr = ("Full details of Shareholders\nTotal number of shares: 100\n"
               "Shareholding 1: 60 ORDINARY shares held as at the date of this confirmation\nstatement\nName: ONE LIMITED\n"
               "Shareholding 2: 30 ORDINARY shares held as at the date of this confirmation\nstatement\nName: TWO LIMITED\n")
    monkeypatch.setattr(extract, "_read_pdf_pages", lambda _data: [("", False)])
    monkeypatch.setattr(extract, "_ocr", lambda d: (bad_ocr, False))
    rows = [{"name": "FALLBACK FUND LP", "shares": 100}]
    ex = extract_from_pdf(b"%PDF fake", llm_fallback=lambda text: rows)
    assert ex.method == "llm" and ex.holdings[0].normalised == "FALLBACK FUND"
    seen = {}

    def vision(images, text):
        seen["called"] = True
        return rows

    monkeypatch.setattr(extract, "_page_images", lambda d: [b"png-bytes"])
    ex = extract_from_pdf(b"%PDF fake", vision_fallback=vision)
    assert ex.method == "vision" and seen.get("called")
    # without callbacks the rejection still stands
    ex = extract_from_pdf(b"%PDF fake")
    assert ex.holdings == [] and "may have misread" in ex.note


def test_name_does_not_absorb_confirmation_boilerplate_ocr_variant():
    # OCR can read "I confirm" as "| confirm"; the name must still stop at the boundary.
    text = ("Full details of Shareholders\nShareholding 1: 4447 ORDINARY shares held as at the date of this confirmation\n"
            "statement\nName: EVOL (WALES) LIMITED\nConfirmation Statement\n| confirm that all information required\n")
    ex = parse_cs01_text(text)
    assert [h.raw_name for h in ex.holdings] == ["EVOL (WALES) LIMITED"]


def test_rp04cs01_second_filing_is_used():
    class Fake(FakeCH):
        def __init__(self):
            super().__init__()
            self.filings["10000016"] = [("TX16", True, "10000016")]
            self.pdfs["TX16"] = make_cs01("RHO REFILE LIMITED", "10000016", [("NORTHSTAR VENTURES LIMITED", 10, "ORDINARY")], 10)

        def handler(self, req):
            p = req.url.path
            if p.startswith("/company/10000016/filing-history"):
                items = [{"type": "RP04CS01", "transaction_id": "TX16", "date": "2026-07-01",
                          "links": {"document_metadata": "https://document-api.company-information.service.gov.uk/document/TX16"}}]
                return httpx.Response(200, json={"items": items})
            return super().handler(req)

    client = CompaniesHouseClient("test-key", transport=httpx.MockTransport(Fake().handler), limiter=RateLimiter(10_000))
    res = InvestorService(client, Cache(":memory:")).shareholders("10000016")
    assert res["holdings"] and res["holdings"][0]["normalised"] == "NORTHSTAR VENTURES"


@pytest.mark.skipif(not (shutil.which("tesseract") and shutil.which("pdftoppm")), reason="needs tesseract and pdftoppm")
def test_end_to_end_ocr_of_a_scanned_two_column_cs01():
    # A scan: text drawn in two columns (labels left, values right), then flattened to an image.
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for line in ["CS01 Confirmation Statement", "Statement of Capital (Totals)",
                 "Currency: GBP Total number of shares: 500", "Full details of Shareholders"]:
        c.drawString(40, y, line); y -= 16
    rows = [("Shareholding 1:", "300 ORDINARY shares held as at the date of this confirmation"),
            ("", "statement"),
            ("Name:", "BRIGHTSEED CAPITAL LIMITED"),
            ("Shareholding 2:", "200 ORDINARY shares held as at the date of this confirmation"),
            ("", "statement"),
            ("Name:", "NORTHSTAR VENTURES LIMITED")]
    for label, value in rows:
        if label:
            c.drawString(40, y, label)
        c.drawString(220, y, value)
        y -= 16
    c.save()
    import subprocess, tempfile
    from PIL import Image
    with tempfile.TemporaryDirectory() as d:
        pdf = f"{d}/in.pdf"
        open(pdf, "wb").write(buf.getvalue())
        subprocess.run(["pdftoppm", "-r", "200", "-png", pdf, f"{d}/p"], check=True, capture_output=True)
        img = Image.open(f"{d}/p-1.png")
        out = io.BytesIO()
        img.save(out, "PDF", resolution=200)  # image-only PDF, no text layer
        data = out.getvalue()
    ex = extract_from_pdf(data)
    assert ex.method == "ocr" and ex.total_shares == 500
    assert {h.normalised: h.shares for h in ex.holdings} == {"BRIGHTSEED CAPITAL": 300, "NORTHSTAR VENTURES": 200}


def test_callback_rows_are_sanity_checked():
    from ch_investors.extract import Extraction, _rows_into
    ex = Extraction(total_shares=100)
    _rows_into(ex, [{"name": "A LTD", "shares": "60"}, {"name": "B LTD", "shares": "1,0"}, {"name": "BAD", "shares": "x"},
                    {"name": "ZERO LTD", "shares": 0}, "junk", {"name": "", "shares": 5}], "llm")
    assert [h.raw_name for h in ex.holdings] == ["A LTD", "B LTD"] and ex.method == "llm"
    assert "UNVERIFIED llm read" in ex.note and "70" in ex.note
    ok = Extraction(total_shares=100)
    _rows_into(ok, [{"name": "A LTD", "shares": 60}, {"name": "B LTD", "shares": 40}], "vision")
    assert ok.note == ""
