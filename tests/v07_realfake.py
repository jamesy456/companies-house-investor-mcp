"""Shared fake Companies House server serving the recorded fixtures in tests/fixtures/real/."""
import json
import re
from pathlib import Path

import httpx

from ch_investors.client import CompaniesHouseClient, RateLimiter

REAL = Path(__file__).parent / "fixtures" / "real"
API_HOST = "api.company-information.service.gov.uk"
DOC_HOST = "document-api.company-information.service.gov.uk"


def _page(data: dict, params) -> dict:
    items = data.get("items", [])
    n = int(params.get("items_per_page", 35))
    s = int(params.get("start_index", 0))
    return {**data, "items": items[s:s + n], "start_index": s, "items_per_page": n}


class RealFixtureCH:
    def __init__(self, overrides: dict | None = None):
        self.overrides = overrides or {}
        self.calls: list = []
        self.doc_calls: list = []
        self.data: dict = {}
        self.docs: dict = {}  # document id -> pdf path
        for d in sorted(p for p in REAL.iterdir() if p.is_dir()):
            f = {k: json.loads((d / f"{k}.json").read_text()) for k in ("profile", "filing-history", "psc", "charges")
                 if (d / f"{k}.json").exists()}
            self.data[d.name] = f
            files = {p.stem.rsplit("_", 1)[1]: p for p in d.glob("*.pdf")}
            for it in f.get("filing-history", {}).get("items", []):
                md = (it.get("links") or {}).get("document_metadata")
                if md and it.get("transaction_id") in files:
                    self.docs[md.rstrip("/").rsplit("/", 1)[1]] = files[it["transaction_id"]]

    def _json(self, obj, status=200):
        return httpx.Response(status, json=obj)

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        self.calls.append(url)
        path = req.url.path
        if path in self.overrides:
            o = self.overrides[path]
            return httpx.Response(200, content=o) if isinstance(o, bytes) else self._json(o)
        params = dict(req.url.params)
        if req.url.host == DOC_HOST:
            self.doc_calls.append(url)
            m = re.fullmatch(r"/document/([^/]+)/content", path)
            if m and m.group(1) in self.docs:
                return httpx.Response(200, content=self.docs[m.group(1)].read_bytes(),
                                      headers={"content-type": "application/pdf"})
            return httpx.Response(404)
        m = re.fullmatch(r"/company/([^/]+)(?:/([a-z-]+))?", path)
        if not m or m.group(1) not in self.data:
            return httpx.Response(404)
        d, sub = self.data[m.group(1)], m.group(2)
        if sub is None:
            return self._json(d["profile"])
        if sub == "filing-history":
            fh = d["filing-history"]
            items = fh["items"]
            if params.get("category"):
                items = [i for i in items if i.get("category") == params["category"]]
            return self._json(_page({**fh, "items": items, "total_count": len(items)}, params))
        if sub == "persons-with-significant-control":
            return self._json(_page(d["psc"], params))
        if sub == "charges" and "charges" in d:
            return self._json(_page(d["charges"], params))
        return httpx.Response(404)


def real_client(fake) -> CompaniesHouseClient:
    return CompaniesHouseClient("k", transport=httpx.MockTransport(fake.handler),
                                limiter=RateLimiter(10_000), sleep=lambda s: None)
