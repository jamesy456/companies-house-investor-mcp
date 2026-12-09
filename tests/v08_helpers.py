"""Helpers for tests/test_v08_review_fixes.py (Round 2, Stage A)."""
import io
import json
import subprocess
from pathlib import Path

import httpx
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from ch_investors.client import CompaniesHouseClient, RateLimiter
from test_v07_history import Server, DOC_HOST, DOCBASE, item, NUM  # noqa: F401
from v07_realfake import REAL


def client_for(handler, **kw) -> CompaniesHouseClient:
    return CompaniesHouseClient("k", transport=httpx.MockTransport(handler), limiter=RateLimiter(10_000),
                                sleep=lambda s: None, **kw)


def pdf_pages(pages) -> bytes:
    """pages: list of list-of-lines (empty list = blank page with no text layer)."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    for lines in pages:
        y = 800
        for l in lines:
            c.drawString(40, y, l)
            y -= 14
        c.showPage()
    c.save()
    return buf.getvalue()


def real_rp04(tx: str) -> dict:
    """The recorded RP04CS01 filing item (category `miscellaneous`), with its document link pointed at `tx`."""
    fh = json.loads((REAL / "SC311560" / "filing-history.json").read_text())
    it = next(i for i in fh["items"] if i["type"] == "RP04CS01")
    assert it["category"] == "miscellaneous"
    it = json.loads(json.dumps(it))
    it["transaction_id"] = tx
    it["links"]["document_metadata"] = DOCBASE + tx
    return it


class PdfServer(Server):
    """Server whose documents are real PDF bytes (pdfs: tx -> bytes); `big` txs stream 1 MB chunks forever-ish."""

    def __init__(self, items, pdfs=None, big=(), big_chunks=300):
        super().__init__(items)
        self.pdfs, self.big, self.big_chunks, self.chunks_sent = pdfs or {}, set(big), big_chunks, 0

    def _chunks(self):
        for _ in range(self.big_chunks):
            self.chunks_sent += 1
            yield b"x" * (1024 * 1024)

    def handler(self, req):
        if req.url.host == DOC_HOST:
            tx = req.url.path.split("/")[2]
            self.doc_txs.append(tx)
            if tx in self.big:
                return httpx.Response(200, content=self._chunks(), headers={"content-type": "application/pdf"})
            return httpx.Response(200, content=self.pdfs.get(tx, tx.encode()), headers={"content-type": "application/pdf"})
        return super().handler(req)


class Renderer:
    """Fake pdftoppm + tesseract at the subprocess boundary of ch_investors.extract.

    page_text: page number -> list of text lines the 'OCR' should return for that page (default: one filler word).
    Records every page rendered (pdftoppm) and every page OCR started (tesseract tsv call)."""

    def __init__(self, limit=None, page_text=None):
        self.limit, self.page_text = limit, page_text or {}
        self.rendered, self.ocr_started, self.calls_after_limit = [], [], 0

    def _over(self):
        if self.limit is not None and len(self.rendered) >= self.limit:
            self.calls_after_limit += 1

    def run(self, args, *a, **kw):
        prog = Path(args[0]).name
        if prog == "pdftoppm":
            self._over()
            f = int(args[args.index("-f") + 1]) if "-f" in args else 1
            pdf, prefix = args[-2], args[-1]
            import pdfplumber
            with pdfplumber.open(pdf) as doc:
                n = len(doc.pages)
            last = int(args[args.index("-l") + 1]) if "-l" in args else n
            for p in range(f, min(last, n) + 1):
                Path(f"{prefix}-{p:02d}.png").write_bytes(b"PAGE %d" % p)
                self.rendered.append(p)
            return subprocess.CompletedProcess(args, 0, b"", b"")
        if prog == "tesseract":
            png = args[1]
            page = int(Path(png).read_bytes().split()[1])
            tsv = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            if "tsv" in args:
                self.ocr_started.append(page)
                lines = self.page_text.get(page, [])
                for li, line in enumerate(lines):
                    for wi, w in enumerate(line.split()):
                        tsv += f"5\t1\t1\t1\t{li}\t{wi}\t{20 + wi * 70}\t{40 + li * 40}\t60\t20\t95\t{w}\n"
                return subprocess.CompletedProcess(args, 0, tsv, "")
            return subprocess.CompletedProcess(args, 0, "", "")
        raise AssertionError(f"unexpected subprocess {args!r}")

    def install(self, monkeypatch):
        from ch_investors import extract
        monkeypatch.delenv("CH_INVESTORS_OCR", raising=False)
        monkeypatch.setattr(extract.shutil, "which", lambda name: "/usr/bin/" + name)
        monkeypatch.setattr(extract.subprocess, "run", self.run)
        return self
