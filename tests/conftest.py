import io
import re

import httpx
import pytest
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

DOC = "https://document-api.company-information.service.gov.uk/document/"


def make_cs01(company: str, number: str, holders: list, totals: int = 1000, with_list: bool = True) -> bytes:
    """Build a PDF laid out like a real CS01 (invented data)."""
    lines = ["CS01", "Confirmation Statement", f"Company Name: {company}", f"Company Number: {number}", ""]
    if with_list:
        lines += ["Statement of Capital (Totals)", f"Currency: GBP Total number of shares: {totals}", "",
                  "Full details of Shareholders", "Shareholder information for a non-traded company as at the confirmation statement date is shown below"]
        for i, (name, shares, cls) in enumerate(holders, 1):
            lines += [f"Shareholding {i}: {shares} {cls} shares held as at the date of this confirmation", "statement", f"Name: {name}"]
            if i % 8 == 0:
                lines += [f"Electronically filed document for Company Number: {number}"]
        lines += ["Confirmation Statement", "I confirm that all information required has been delivered"]
    else:
        lines += ["The company confirms that its intended future activities are lawful."]
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for l in lines:
        if y < 60:
            c.showPage(); y = 800
        c.drawString(40, y, l); y -= 14
    c.save()
    return buf.getvalue()


def blank_pdf() -> bytes:
    buf = io.BytesIO(); c = canvas.Canvas(buf); c.showPage(); c.save(); return buf.getvalue()


# 10 invented sector companies. Holder tuples: (name, shares, class)
FOOD = [("BRIGHTSEED CAPITAL LIMITED", 500, "ORDINARY"), ("CROWDCUBE NOMINEES LIMITED", 20, "ORDINARY"), ("ADA OKAFOR", 100, "ORDINARY")]
COMPANIES = {
    "10000001": ("ALPHA DRINKS LIMITED", [("BRIGHTSEED CAPITAL LTD.", 300, "A ORDINARY"), ("NORTHSTAR VENTURES LIMITED", 100, "ORDINARY"), ("PRIYA SHAH", 50, "ORDINARY")]),
    "10000002": ("BETA SODA LIMITED", [("Brightseed Capital Limited", 250, "ORDINARY"), ("CROWDCUBE NOMINEES LIMITED", 5, "ORDINARY"), ("OWEN HART", 10, "ORDINARY")]),
    "10000003": ("GAMMA JUICE PLC", [("BRIGHTSEED CAPITAL LIMITED", 90, "ORDINARY"), ("NORTHSTAR VENTURES LTD", 60, "ORDINARY"), ("HOLLY GREEN LIMITED", 40, "ORDINARY")]),
    "10000004": ("DELTA TEA LIMITED", [("NORTHSTAR VENTURES LIMITED", 700, "ORDINARY"), ("SAM LEE", 3, "ORDINARY")]),
    "10000005": ("EPSILON WATER LIMITED", [("THE TRUSTEES OF THE ROE FAMILY TRUST", 200, "ORDINARY"), ("CROWDCUBE NOMINEES LIMITED", 9, "ORDINARY")]),
    "10000006": ("ZETA KOMBUCHA LIMITED", [("BRIGHTSEED CAPITAL LIMITED", 120, "ORDINARY")] + [(f"PERSON NUMBER {i}", i, "ORDINARY") for i in range(1, 20)]),
    "10000007": ("ETA COLD BREW LIMITED", []),          # latest CS01 has no list, older one does (see FILINGS)
    "10000008": ("THETA CIDER LIMITED", [("HOLLY GREEN LIMITED", 10, "ORDINARY")]),
    "10000009": ("IOTA GIN LIMITED", [("BRIGHTSEED CAPITAL LIMITED", 11, "ORDINARY")]),
    "10000010": ("KAPPA SCANNED LIMITED", None),         # scanned image only
    "10000011": ("OMEGA OPCO LIMITED", [("OMEGA HOLDINGS LIMITED", 1000, "ORDINARY")]),   # wholly owned by a holdco
    "10000012": ("OMEGA HOLDINGS LIMITED", [("DELTA GROWTH FUND LP", 600, "ORDINARY"), ("BRIGHTSEED CAPITAL LIMITED", 400, "ORDINARY")]),
    "10000013": ("PSI OPCO LIMITED", [("PSI MIDCO LIMITED", 10, "ORDINARY")]),     # two holdco levels above the investors
    "10000014": ("PSI MIDCO LIMITED", [("PSI TOPCO LIMITED", 10, "ORDINARY")]),
    "10000015": ("PSI TOPCO LIMITED", [("DELTA GROWTH FUND LP", 5, "ORDINARY"), ("NORTHSTAR VENTURES LIMITED", 5, "ORDINARY")]),
    "SC100001": ("SIGMA ALE LIMITED", [("BRIGHTSEED CAPITAL LIMITED", 40, "ORDINARY"), ("HOLLY GREEN LIMITED", 10, "ORDINARY")]),  # alphanumeric number, for lowercase-input tests
    "10000020": ("UPSILON OPCO LIMITED", [("OMEGA HOLDINGS LIMITED", 740, "ORDINARY"), ("PRIYA SHAH", 260, "ORDINARY")]),   # 74%: parent not followed
    "10000021": ("PHI OPCO LIMITED", [("OMEGA HOLDINGS LIMITED", 750, "ORDINARY"), ("PRIYA SHAH", 250, "ORDINARY")]),       # 75%: parent followed
    "10000022": ("CHI OPCO LIMITED", [("SODA", 1000, "ORDINARY")]),   # parent name only matches approximately: refused
    "10000016": ("TAU QUIET LIMITED", []),       # five no-list filings in a row (see FILINGS), for the checked-count note
}
SIC = {"11070": [f"100000{i:02d}" for i in range(1, 11)]}


class FakeCH:
    """httpx MockTransport imitating the parts of the Companies House API the client uses."""

    def __init__(self):
        self.calls = []
        self.rate_limit_first = False
        self.sh01 = {}  # company number -> how many SH01 share allotments its capital filing history shows (none by default)
        self.pdfs = {}
        self.filings = {}
        for num, (name, holders) in COMPANIES.items():
            if num == "10000007":
                self.filings[num] = [("TX7NEW", False, "10000007"), ("TX7OLD", True, "10000007")]
                self.pdfs["TX7NEW"] = make_cs01(name, num, [], with_list=False)
                self.pdfs["TX7OLD"] = make_cs01(name, num, [("BRIGHTSEED CAPITAL LIMITED", 77, "ORDINARY")], 100)
            elif num == "10000016":
                self.filings[num] = [(f"TX16_{i}", False, num) for i in range(5)]
                for i in range(5):
                    self.pdfs[f"TX16_{i}"] = make_cs01(name, num, [], with_list=False)
            elif num == "SC100001":
                self.filings[num] = [("TXSC01", True, num)]
                self.pdfs["TXSC01"] = make_cs01(name, num, holders, totals=1000)
            elif holders is None:
                self.filings[num] = [("TX10", True, num)]
                self.pdfs["TX10"] = blank_pdf()
            else:
                tx = "TX" + num[-2:]
                self.filings[num] = [(tx, True, num)]
                self.pdfs[tx] = make_cs01(name, num, holders, totals=1000)

    def handler(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(str(req.url))
        assert req.headers["authorization"].startswith("Basic ")
        if self.rate_limit_first:
            self.rate_limit_first = False
            return httpx.Response(429, headers={"Retry-After": "1"})
        p, q = req.url.path, dict(req.url.params)
        if req.url.host.startswith("document-api"):
            tx = p.split("/")[2]
            assert p.endswith("/content") and req.headers["accept"] == "application/pdf"
            return httpx.Response(200, content=self.pdfs[tx], headers={"content-type": "application/pdf"})
        if p == "/search/companies":
            needle = q["q"].upper()
            hits = [{"company_number": n, "title": c[0], "company_status": "active"} for n, c in COMPANIES.items() if needle in c[0]]
            return httpx.Response(200, json={"items": hits})
        if p == "/advanced-search/companies":
            assert q["sic_codes"] in SIC and q["company_status"] == "active"
            return httpx.Response(200, json={"items": [{"company_number": n, "company_name": COMPANIES[n][0]} for n in SIC[q["sic_codes"]]][: int(q["size"])]})
        m = re.fullmatch(r"/company/([0-9A-Z]+)", p)
        if m:
            return httpx.Response(200, json={"company_number": m[1], "company_name": COMPANIES[m[1]][0], "sic_codes": ["11070"]})
        m = re.fullmatch(r"/company/([0-9A-Z]+)/filing-history", p)
        if m and q.get("category") == "capital":
            return httpx.Response(200, json={"items": [{"type": "SH01", "transaction_id": f"SH{m[1]}{i}"} for i in range(self.sh01.get(m[1], 0))]})
        if m and q.get("category") in ("annual-return", "incorporation", "miscellaneous"):
            return httpx.Response(200, json={"items": [], "total_count": 0})
        if m:
            assert q.get("category") == "confirmation-statement"
            items = [{"type": "CS01", "transaction_id": tx, "date": "2026-07-01",
                      "links": {"document_metadata": DOC + tx}} for tx, _, _ in self.filings[m[1]]]
            return httpx.Response(200, json={"items": items})
        return httpx.Response(404)


@pytest.fixture(autouse=True)
def _no_live_news(monkeypatch):
    """Tests never touch the network; funding-news tests pass their own fetcher."""
    monkeypatch.setenv("CH_INVESTORS_NEWS", "0")


@pytest.fixture
def fake():
    return FakeCH()


@pytest.fixture
def client(fake):
    from ch_investors.client import CompaniesHouseClient, RateLimiter
    return CompaniesHouseClient("test-key", transport=httpx.MockTransport(fake.handler), limiter=RateLimiter(10_000), sleep=lambda s: None)


@pytest.fixture
def svc(client):
    from ch_investors.db import Cache
    from ch_investors.service import InvestorService
    return InvestorService(client, Cache(":memory:"))


# The public repository leaves out the real Companies House filings the author
# tested against (they name individuals). A test that needs one is skipped, not failed.
import pytest as _pytest


@_pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if call.excinfo and call.excinfo.errisinstance(FileNotFoundError):
        path = str(getattr(call.excinfo.value, "filename", "") or call.excinfo.value)
        if "tests/fixtures" in path:
            rep.outcome = "skipped"
            rep.longrepr = (str(item.fspath), item.location[1], "Skipped: real filings are not in the public repository")
