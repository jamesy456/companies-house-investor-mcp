"""Thin Companies House REST client: auth, rate limiting, retries, document download."""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Iterator, Optional

import httpx

API = "https://api.company-information.service.gov.uk"
DOC_API = "https://document-api.company-information.service.gov.uk"


def _env_num(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if v > 0 else default


FH_PAGE_SIZE = 100
MAX_HISTORY_PAGES = _env_num("CH_INVESTORS_MAX_HISTORY_PAGES", 10)
MAX_DOCS_PER_COMPANY = _env_num("CH_INVESTORS_MAX_DOCS", 4)
MAX_OCR_PAGES_PER_COMPANY = _env_num("CH_INVESTORS_MAX_OCR_PAGES_COMPANY", 24)
MAX_LIST_PAGES = 5


class CompaniesHouseError(Exception):
    def __init__(self, msg: str = "", status: Optional[int] = None):
        super().__init__(msg)
        self.status = status


class MissingApiKey(CompaniesHouseError):
    pass


class CompanyNotFound(CompaniesHouseError):
    pass


class DocumentTooLarge(CompaniesHouseError):
    pass


class RequestBudgetExhausted(CompaniesHouseError):
    pass


@dataclass
class RequestBudget:
    """Per-invocation cap on HTTP requests actually attempted (retries and paging included)."""
    max_requests: int
    used: int = 0
    unread: list = field(default_factory=list)

    def left(self) -> int:
        return max(0, self.max_requests - self.used)

    @property
    def exhausted(self) -> bool:
        return self.used >= self.max_requests


def _retry_after(value: Optional[str], default: float) -> float:
    """Seconds to wait from a Retry-After header; anything unparseable falls back to the backoff delay."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return min(max(v, 1.0), 120.0) if math.isfinite(v) else default


class RateLimiter:
    """Sliding window. Companies House allows 600 requests per 5 minutes per key; stay under it."""

    def __init__(self, max_calls: int = 550, period: float = 300.0, clock=time.monotonic, sleep=time.sleep):
        self.max_calls, self.period, self.clock, self.sleep = max_calls, period, clock, sleep
        self.calls: deque = deque()
        self.lock = threading.Lock()

    def wait(self) -> float:
        waited = 0.0
        with self.lock:
            now = self.clock()
            while self.calls and now - self.calls[0] >= self.period:
                self.calls.popleft()
            if len(self.calls) >= self.max_calls:
                waited = self.period - (now - self.calls[0])
                self.sleep(waited)
                self.calls.popleft()
            self.calls.append(self.clock())
        return waited


def _json(r: httpx.Response) -> dict:
    """Parsed JSON object, or CompaniesHouseError (an HTML maintenance page or a list is not what we expect)."""
    try:
        data = r.json()
    except ValueError:
        raise CompaniesHouseError("unexpected non-JSON response from Companies House") from None
    if not isinstance(data, dict):
        raise CompaniesHouseError("unexpected response shape from Companies House")
    return data


def _items(data: dict) -> list:
    """The 'items' list with anything that is not an object dropped (null or odd entries must not crash a run)."""
    items = data.get("items")
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


_NUMBER_RE = re.compile(r"[A-Za-z0-9]{1,10}")


def _num(number) -> str:
    if not isinstance(number, str) or not _NUMBER_RE.fullmatch(number.strip()):
        raise CompaniesHouseError(f"not a valid company number: {str(number)[:20]!r}")
    return number.strip()


class CompaniesHouseClient:
    def __init__(self, api_key: Optional[str] = None, transport: Optional[httpx.BaseTransport] = None,
                 limiter: Optional[RateLimiter] = None, max_retries: int = 4, sleep=time.sleep):
        self.api_key = "".join((api_key or os.environ.get("COMPANIES_HOUSE_API_KEY", "")).split())  # strip stray whitespace from pasted keys
        if not self.api_key:
            raise MissingApiKey("Set COMPANIES_HOUSE_API_KEY (free key from developer.company-information.service.gov.uk)")
        # Key is the basic-auth username with an empty password. httpx drops the header on cross-origin
        # redirects, so the key is not sent to the storage host that serves PDF bytes.
        self.http = httpx.Client(auth=(self.api_key, ""), transport=transport, timeout=60, follow_redirects=True)
        self.limiter = limiter or RateLimiter()
        self.max_retries = max_retries
        self.sleep = sleep
        self.request_count = 0

    def _get(self, url: str, params: Optional[dict] = None, headers: Optional[dict] = None,
             budget: Optional[RequestBudget] = None) -> httpx.Response:
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            if budget is not None:
                if budget.exhausted:
                    raise RequestBudgetExhausted("request budget exhausted")
                budget.used += 1
            self.limiter.wait()
            self.request_count += 1
            try:
                r = self.http.get(url, params=params, headers=headers)
            except (httpx.TooManyRedirects, httpx.DecodingError) as e:  # retrying will not help
                raise CompaniesHouseError(f"unusable response: {type(e).__name__}") from None
            except httpx.HTTPError as e:  # timeouts, DNS, connection resets, protocol errors: retry like a 5xx
                if attempt == self.max_retries:
                    raise CompaniesHouseError(f"network error after retries: {type(e).__name__}") from None
                self.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == self.max_retries:
                    break
                self.sleep(_retry_after(r.headers.get("Retry-After"), delay))
                delay = min(delay * 2, 60)
                continue
            if r.status_code == 401:
                raise CompaniesHouseError("401 from Companies House: API key rejected", status=401)
            if r.status_code == 404:
                raise CompaniesHouseError(f"404 not found: {url}", status=404)
            if r.status_code >= 400:
                raise CompaniesHouseError(f"HTTP {r.status_code} from Companies House for {url}", status=r.status_code)
            return r
        raise CompaniesHouseError(f"gave up after retries: HTTP {r.status_code} for {url}", status=r.status_code)

    def search_companies(self, query: str, limit: int = 10) -> list:
        return _items(_json(self._get(f"{API}/search/companies", {"q": query, "items_per_page": limit})))

    def advanced_search(self, sic_codes: list, limit: int = 20, start_index: int = 0,
                        status: str = "active", incorporated_from: Optional[str] = None) -> list:
        params = {"sic_codes": ",".join(sic_codes), "company_status": status, "size": limit, "start_index": start_index}
        if incorporated_from:
            params["incorporated_from"] = incorporated_from
        r = self._get(f"{API}/advanced-search/companies", params)
        return _items(_json(r))

    def company(self, number: str, budget: Optional[RequestBudget] = None) -> dict:
        return _json(self._get(f"{API}/company/{_num(number)}", budget=budget))

    def filing_history(self, number: str, category: Optional[str] = None, limit: int = 25, start_index: int = 0) -> list:
        params = {"items_per_page": limit}
        if start_index:
            params["start_index"] = start_index
        if category:
            params["category"] = category
        return _items(_json(self._get(f"{API}/company/{_num(number)}/filing-history", params)))

    def officers(self, number: str) -> list:
        """Current and former officers (first 100). Names look like 'SUMNER, Neil Peter'."""
        return _items(_json(self._get(f"{API}/company/{_num(number)}/officers", {"items_per_page": 100})))

    def pscs(self, number: str) -> list:
        """Persons with significant control, current and ceased (first 100)."""
        return _items(_json(self._get(f"{API}/company/{_num(number)}/persons-with-significant-control", {"items_per_page": 100})))

    def document_pdf(self, metadata_url: str, max_bytes: Optional[int] = None, budget: Optional[RequestBudget] = None) -> bytes:
        """metadata_url is filing item links.document_metadata. Streams the PDF with a byte ceiling."""
        u = httpx.URL(metadata_url)
        if u.scheme != "https" or u.host != httpx.URL(DOC_API).host:  # never send the API key to another host
            raise CompaniesHouseError("refusing to fetch a document from an unexpected host")
        ceiling = max_bytes if max_bytes is not None else _env_num("CH_INVESTORS_MAX_DOC_BYTES", 50 * 1024 * 1024)
        content = metadata_url.rstrip("/") + "/content"
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            if budget is not None:
                if budget.exhausted:
                    raise RequestBudgetExhausted("request budget exhausted")
                budget.used += 1
            self.limiter.wait()
            self.request_count += 1
            try:
                with self.http.stream("GET", content, headers={"Accept": "application/pdf"}) as r:
                    code = r.status_code
                    if code == 429 or code >= 500:
                        if attempt == self.max_retries:
                            raise CompaniesHouseError(f"gave up after retries: HTTP {code} for {content}", status=code)
                        wait = _retry_after(r.headers.get("Retry-After"), delay)
                    elif code >= 400:
                        raise CompaniesHouseError(f"HTTP {code} from Companies House for {content}" if code != 404
                                                  else f"404 not found: {content}", status=code)
                    else:
                        try:
                            cl = int(r.headers.get("Content-Length", ""))
                        except ValueError:
                            cl = None
                        if cl is not None and cl > ceiling:
                            raise DocumentTooLarge(f"document is {cl} bytes, over the {ceiling} byte limit")
                        buf = bytearray()
                        for chunk in r.iter_bytes():
                            buf.extend(chunk)
                            if len(buf) > ceiling:
                                raise DocumentTooLarge(f"document is over the {ceiling} byte limit")
                        return bytes(buf)
            except (httpx.TooManyRedirects, httpx.DecodingError) as e:
                raise CompaniesHouseError(f"unusable response: {type(e).__name__}") from None
            except httpx.HTTPError as e:
                if attempt == self.max_retries:
                    raise CompaniesHouseError(f"network error after retries: {type(e).__name__}") from None
                wait = delay
            self.sleep(wait)
            delay = min(delay * 2, 60)
        raise CompaniesHouseError("gave up after retries")  # pragma: no cover

    # ---- v0.7 paged walkers ----
    def _walk(self, url: str, base: dict, page_size: int, max_pages: int, total_key: str, meta: dict,
              first: Optional[dict] = None, budget: Optional[RequestBudget] = None,
              tolerate: bool = False) -> Iterator[dict]:
        """Lazy page walker. Fills meta: total, pages_fetched, truncated, complete, error.
        With tolerate, a failure on page 2+ ends the walk (complete False, meta['error']); page 1 always raises."""
        seen: set = set()
        received = 0
        meta.update(total=None, pages_fetched=0, truncated=False, complete=False, error=None)
        for k in range(max_pages):
            params = dict(base, items_per_page=page_size)
            if received:
                params["start_index"] = received
            try:
                data = _json(self._get(url, params, budget=budget))
            except CompaniesHouseError as e:
                if k == 0 or not tolerate:
                    raise
                meta["error"] = e
                return
            meta["pages_fetched"] += 1
            if k == 0 and first is not None:
                first.update(data)
            t = data.get(total_key)
            if isinstance(t, int) and not isinstance(t, bool):
                meta["total"] = t
            raw = data.get("items")
            raw_n = len(raw) if isinstance(raw, list) else 0
            received += raw_n
            items = _items(data)
            new = 0
            for it in items:
                links = it.get("links") if isinstance(it.get("links"), dict) else {}
                key = it.get("transaction_id") or links.get("self")
                if key is None or key not in seen:
                    new += 1
                    if key is not None:
                        seen.add(key)
                    yield it
            total = meta["total"]
            if total is not None:
                if received >= total:
                    meta["complete"] = True
                    return
                if raw_n == 0 or new == 0:
                    return
            else:
                if raw_n < page_size or new == 0:
                    meta["complete"] = raw_n < page_size and raw_n >= 0
                    return
        meta["truncated"] = True

    def iter_filing_history(self, number: str, category: Optional[str] = None,
                            page_size: int = FH_PAGE_SIZE, max_pages: int = MAX_HISTORY_PAGES) -> Iterator[dict]:
        base = {"category": category} if category else {}
        yield from self._walk(f"{API}/company/{_num(number)}/filing-history", base, page_size, max_pages, "total_count", {})

    def filing_history_all(self, number: str, category: Optional[str] = None,
                           page_size: int = FH_PAGE_SIZE, max_pages: Optional[int] = None,
                           tolerate: bool = False) -> dict:
        meta: dict = {}
        base = {"category": category} if category else {}
        cap = MAX_HISTORY_PAGES if max_pages is None else max_pages
        items = list(self._walk(f"{API}/company/{_num(number)}/filing-history", base, page_size, cap, "total_count", meta,
                                tolerate=tolerate))
        return {"items": items, "total_count": meta["total"], "pages_fetched": meta["pages_fetched"],
                "truncated": meta["truncated"], "complete": meta["complete"], "error": meta["error"]}

    def psc_list(self, number: str, max_pages: int = MAX_LIST_PAGES, budget: Optional[RequestBudget] = None) -> dict:
        url = f"{API}/company/{_num(number)}/persons-with-significant-control"
        meta: dict = {}
        first: dict = {}
        items = list(self._walk(url, {}, 100, max_pages, "total_results", meta, first, budget, tolerate=True))

        def cnt(k):
            v = first.get(k)
            return v if isinstance(v, int) and not isinstance(v, bool) else None
        return {"items": items, "active_count": cnt("active_count"), "ceased_count": cnt("ceased_count"),
                "total_results": meta["total"], "complete": meta["complete"], "truncated": meta["truncated"],
                "error": meta["error"]}

    def psc_statements(self, number: str, max_pages: int = MAX_LIST_PAGES, budget: Optional[RequestBudget] = None) -> dict:
        url = f"{API}/company/{_num(number)}/persons-with-significant-control-statements"
        meta: dict = {}
        try:
            items = list(self._walk(url, {}, 100, max_pages, "total_results", meta, None, budget, tolerate=True))
        except CompaniesHouseError as e:
            if e.status == 404:
                return {"items": [], "missing": True}
            raise
        return {"items": items, "complete": meta["complete"], "truncated": meta["truncated"], "error": meta["error"]}

    def exemptions(self, number: str, budget: Optional[RequestBudget] = None) -> dict:
        try:
            data = _json(self._get(f"{API}/company/{_num(number)}/exemptions", budget=budget))
        except CompaniesHouseError as e:
            if e.status == 404:
                return {}
            raise
        ex = data.get("exemptions")
        return ex if isinstance(ex, dict) else {}

    def charges(self, number: str, max_pages: int = MAX_LIST_PAGES, budget: Optional[RequestBudget] = None) -> dict:
        keys = ("total_count", "satisfied_count", "part_satisfied_count", "unfiltered_count")
        first: dict = {}
        meta: dict = {}
        try:
            items = list(self._walk(f"{API}/company/{_num(number)}/charges", {}, 100, max_pages,
                                     "total_count", meta, first, budget, tolerate=True))
        except CompaniesHouseError as e:
            if e.status != 404:
                raise
            try:
                self.company(number, budget=budget)
            except CompaniesHouseError as e2:
                if e2.status == 404:
                    raise CompanyNotFound(f"company {number} not found", status=404) from None
                raise
            return {"items": [], **{k: 0 for k in keys}, "complete": True, "error": None, "counts_supplied": True}
        out = {"items": items, "complete": meta["complete"], "error": str(meta["error"]) if meta["error"] else None,
               "counts_supplied": all(isinstance(first.get(k), int) and not isinstance(first.get(k), bool)
                                      for k in ("total_count", "satisfied_count"))}
        for k in keys:
            v = first.get(k)
            out[k] = v if isinstance(v, int) and not isinstance(v, bool) else (len(items) if k == "total_count" else 0)
        return out


@dataclass
class DocBudget:
    max_docs: int = MAX_DOCS_PER_COMPANY
    max_ocr_pages: int = MAX_OCR_PAGES_PER_COMPANY
    docs_used: int = 0
    ocr_pages_used: int = 0
    reached: str = ""

    def can_fetch(self, *, max_docs: Optional[int] = None) -> bool:
        if self.docs_used >= (self.max_docs if max_docs is None else max_docs):
            self.reached = "documents"
            return False
        return True

    def charge_doc(self) -> None:
        self.docs_used += 1

    def ocr_pages_left(self) -> int:
        return max(0, self.max_ocr_pages - self.ocr_pages_used)

    def charge_ocr(self, pages: int) -> None:
        self.ocr_pages_used += max(0, int(pages))
        if self.ocr_pages_used >= self.max_ocr_pages and not self.reached:
            self.reached = "ocr_pages"

    def note(self, unread: int = 0, oldest_unread: Optional[str] = None, *, max_docs: Optional[int] = None) -> str:
        if not self.reached:
            return ""
        oldest = f", oldest dated {oldest_unread}" if oldest_unread else ""
        cap = self.max_docs if max_docs is None else max_docs
        return (f"budget reached: read {self.docs_used} of at most {cap} documents and "
                f"{self.ocr_pages_used} of at most {self.max_ocr_pages} OCR pages for this company; "
                f"{unread} older candidate filing(s) not read{oldest} (raise CH_INVESTORS_MAX_DOCS to look further)")
