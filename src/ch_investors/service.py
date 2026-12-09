"""Investor discovery: find peer companies, pull shareholder lists, rank holders across them."""
from __future__ import annotations

import datetime
import os
import re
import shutil
import time
from collections import Counter, defaultdict
from typing import Callable, Optional

import httpx

from .normalise import ambiguous_individual
from .allotments import value_gbp, pick_round, share_issues
from .analysis import price_text, fund_families, investor_kind, changes_report, recent_activity, co_investors, compare_runs, find_intros, peer_quality, scorecard, summary
from .control import LISTED_EXEMPTION_KEYS, PSC_NOTE, active_exemptions, psc_control_evidence
from .client import MAX_DOCS_PER_COMPANY, MAX_OCR_PAGES_PER_COMPANY, CompaniesHouseClient, CompaniesHouseError, DocBudget, DocumentTooLarge
from .db import Cache
from .extract import EMPTY_TRADED_DISCLOSURE, _env_num, extract_from_pdf
from .funding import aggregate_news_investors, allotment_filings, funding_leads
from .names import clean_holdings
from .holders import (CORPORATE, TRADED_5PCT_NOTE, classify_holder, classify_holder_row, group_holdings,
                      holder_key, holder_name, holder_own_name, holder_row_visible, holder_visible, link_company_number, personal_nominee,
                      snapshot_empty_state, wanted_holder_types)
from .normalise import nice_date, normalise_name

FILING_URL = "https://find-and-update.company-information.service.gov.uk/company/{c}/filing-history/{t}/document?format=pdf&download=0"
ALLOWED_TYPES = {"investment_vehicle", "company"}
CS01_TYPES = ("CS01", "RP04CS01")  # RP04CS01 is a second-filed CS01 (same layout, newer information)
AR01_TYPES = ("AR01",)
IN01_TYPES = ("NEWINC", "IN01")
IN01_FROM = "2009-10-01"  # incorporation forms carry initial shareholdings from this date
# Newest first overall: CS01 replaced AR01 in June 2016, and incorporation is the oldest filing.
# "miscellaneous" carries second-filed confirmation statements (RP04CS01); only those items are ever read from it.
HISTORY_CATEGORIES = ("confirmation-statement", "miscellaneous", "annual-return", "incorporation")
CORRECTION_TYPES = ("RP04CS01",)
_DATED = re.compile(r"dated\s+(\d{1,2})/(\d{1,2})/(\d{4})", re.I)
STALE_DAYS = 400  # older than one filing cycle
_FORM_KIND = {"CS01": "confirmation statement", "AR01": "annual return", "IN01": "incorporation form"}


def filing_list_kind(item: dict) -> str:
    """What a filing-history item says about its shareholder list, from metadata only (no download).

    "candidate" (may carry a full list), "no_list" (CS01 with no updates), "bulk_list" (AR01 list lodged on disc),
    "partial_list" (AR01 with changes only) or "not_relevant"."""
    t = str(item.get("type") or "").upper()
    d = str(item.get("description") or "")
    if t in CS01_TYPES:
        return "no_list" if "with-no-updates" in d else "candidate"
    if t in AR01_TYPES:
        if "bulk-list-shareholders" in d:
            return "bulk_list"
        if "changes-to-shareholders" in d:
            return "partial_list"
        return "candidate"
    if t in IN01_TYPES:
        return "candidate" if str(item.get("date") or "") >= IN01_FROM else "not_relevant"
    return "not_relevant"


def statement_date(item: dict) -> Optional[str]:
    """The made-up date a filing carries: description_values.made_up_date, or for a correction (RP04CS01) the
    "... dated DD/MM/YYYY" in description_values.description (ISO). None when neither is there."""
    dv = item.get("description_values")
    if not isinstance(dv, dict):
        return None
    if dv.get("made_up_date"):
        return str(dv["made_up_date"])[:10]
    m = _DATED.search(str(dv.get("description") or ""))
    if m:
        try:
            return datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1))).isoformat()
        except ValueError:
            return None
    return None


_UNRECONCILED = "not the filed total"  # extract note: every row read, but they do not add up to the filed total
_UNREADABLE_NOTES = ("not recognised", "not trusted", "partial parse", "may have misread", "OCR stopped early", "not reconciled")


def extraction_unreadable(ex) -> bool:
    """The document has a shareholder section this run could not read (partial, untrusted, OCR mismatch)."""
    return bool(getattr(ex, "partial", False)) or any(k in (ex.note or "") for k in _UNREADABLE_NOTES)


def _partial_snapshot(cached, rows: list) -> bool:
    return bool(cached["traded_5pct"] or cached["unreadable"]) or "details are on a disc" in str(cached["note"] or "") or (
        cached["total_shares"] is not None and sum(h["shares"] for h in rows) != cached["total_shares"])


def _nominee_heavy(rows: list) -> bool:
    nominees = [h for h in rows if classify_holder_row(h) == "nominee"]
    return bool(nominees) and (len(nominees) == len(rows)
                               or sum(h["shares"] for h in nominees) * 10 >= sum(h["shares"] for h in rows) * 9)


def _canonical_form(typ: str) -> str:
    t = (typ or "").upper()
    return "AR01" if t in AR01_TYPES else "IN01" if t in IN01_TYPES else "CS01"


def _today() -> datetime.date:
    return datetime.date.today()


def age_text(made_up: str, today: datetime.date) -> tuple:
    """(days, "3 years 2 months old" | "45 days old") from an ISO date to today."""
    d = datetime.date.fromisoformat(str(made_up)[:10])
    days = (today - d).days
    months = (today.year - d.year) * 12 + today.month - d.month - (1 if today.day < d.day else 0)
    if months < 3:
        return days, f"{days} day{'s' if days != 1 else ''} old"
    y, m = divmod(months, 12)
    parts = ([f"{y} year{'s' if y != 1 else ''}"] if y else []) + ([f"{m} month{'s' if m != 1 else ''}"] if m else [])
    return days, " ".join(parts) + " old"


_FORMS = {"LIMITED": "LTD", "LTD": "LTD", "PLC": "PLC", "LLP": "LLP", "LLC": "LLC", "LP": "LP", "INC": "INC", "INCORPORATED": "INC", "GMBH": "GMBH",
          "SA": "SA", "AG": "AG", "BV": "BV", "NV": "NV", "SARL": "SARL", "PTE": "PTE", "CORP": "CORP", "CORPORATION": "CORP"}


def _legal_form(name: str) -> frozenset:
    """Legal-form words in a name ('Limited' and 'Ltd' count as one). Companies of different forms are different entities."""
    up = re.sub(r"(?<=\b\w)\.(?=\w\b|\s|$)", "", name.upper()).replace(".", "")
    return frozenset(_FORMS[w] for w in re.findall(r"[A-Z]+", up) if w in _FORMS)


def _plus_months(iso: str, months: int) -> str:
    try:
        y, m, d = (int(x) for x in iso[:10].split("-"))
    except ValueError:
        return "9999-12-31"
    m0 = m - 1 + months
    return f"{y + m0 // 12:04d}-{m0 % 12 + 1:02d}-{min(d, 28):02d}"


def _display_name(names) -> str:
    """One display name for the spellings seen: prefer 'Crowdcube Limited' over 'Limited Crowdcube', then alphabetical."""
    return sorted(names, key=lambda n: (bool(re.match(r'(?i)\s*(?:limited|ltd|plc)\b', n)), n))[0]


class InvestorService:
    def __init__(self, client: CompaniesHouseClient, cache: Optional[Cache] = None, llm_fallback: Optional[Callable] = None,
                 news_fetch: Optional[Callable] = None, vision_fallback: Optional[Callable] = None):
        self.client, self.cache, self.llm, self.vision = client, cache or Cache(), llm_fallback, vision_fallback
        self.unresolved: list = []
        self._name_memo: dict = {}  # per-instance, not thread-safe: use one service per thread
        self.news_fetch = news_fetch  # (url, params) -> RSS text; default is a live Google News request

    # -- discovery -------------------------------------------------------
    def find_peers(self, sic_codes: Optional[list] = None, comparable: Optional[str] = None, limit: int = 15,
                   peers: Optional[list] = None) -> tuple:
        """Return (peer companies, SIC codes used). A comparable name or number resolves to its SIC codes.

        `peers` is an explicit list of company names or numbers (best quality: pick brands you know took investment).
        """
        if peers is not None:
            peers = [p for p in peers if isinstance(p, str) and p.strip()]
            if not peers and not (sic_codes or comparable):
                raise CompaniesHouseError("no peer companies given: every entry in the peer list was blank")
        if peers:
            cap = 40
            resolved, seen = [], set()
            for p in peers[:cap]:
                try:
                    c = self.resolve_company(p)
                except CompaniesHouseError as e:
                    if "API key rejected" in str(e):
                        raise  # a rejected key fails every peer: stop with one clear error, not a list of "not analysed"
                    self.unresolved.append({"input": p, "error": str(e)})
                    continue
                if c.get("match") == "approximate":  # a loose guess could be a different business entirely (Lucky Saint -> Lucky Saint Films)
                    self.unresolved.append({"input": p, "error": f"only an approximate match ({c['name']}, {c['number']}), so not analysed. Use its company number to include it"})
                    continue
                if c["number"] not in seen:  # de-duplicate: two lines can resolve to the same company
                    seen.add(c["number"])
                    resolved.append(c)
            if len(peers) > cap:
                self.unresolved.append({"input": f"{len(peers) - cap} more peers",
                                        "error": f"peer list capped at {cap} before resolution"})
            return resolved, sic_codes or []
        target = None
        if comparable:
            target = self.resolve_company(comparable)
            if target.get("match") == "approximate":
                raise CompaniesHouseError(f"comparable company {comparable!r} only matched approximately ({target['name']}, {target['number']}); use its company number")
            if not sic_codes:
                sic_codes = self.client.company(target["number"]).get("sic_codes") or []
                if not isinstance(sic_codes, list):
                    sic_codes = []
                sic_codes = [str(x) for x in sic_codes]
        if not sic_codes:
            raise CompaniesHouseError("need sic_codes or a comparable company with SIC codes on file")
        # Over-fetch: most companies in a SIC code are tiny and file no shareholder list, so pick the ones that raised money.
        items = self.client.advanced_search(sic_codes, limit=min(100, (limit + 1) * 5))
        peers = [{"number": i["company_number"], "name": i["company_name"]} for i in items
                 if isinstance(i, dict) and i.get("company_number") and i.get("company_name")]
        peers = self._funded_first(peers)
        if target:
            peers = [p for p in peers if p["number"] != target["number"]]
            peers.insert(0, target)  # always analyse the comparable itself first
        return peers[:limit], sic_codes

    def _funded_first(self, peers: list) -> list:
        """Order candidates by how many share allotments (SH01) they filed, most first. A company that issued shares to
        someone nearly always has a shareholder list (live check, SIC 11070: 9 of 10 SH01 filers had one, 0 of 10 random picks).
        The sort is stable, so companies with none keep their search order at the back. One filing-history call per candidate."""
        def sh01s(number):
            try:
                return sum(1 for f in self.client.filing_history(number, category="capital", limit=25)
                           if isinstance(f, dict) and f.get("type") == "SH01")
            except CompaniesHouseError:
                return 0
        counts = {p["number"]: sh01s(p["number"]) for p in peers}
        return sorted(peers, key=lambda p: -counts[p["number"]])

    def resolve_company(self, name_or_number: str) -> dict:
        """Resolve a name or 8-character number. Returns number, name and match: exact | close | approximate.

        Raises CompaniesHouseError when nothing in the top results contains all the words of the query.
        """
        s = name_or_number.strip()
        if len(s) == 8 and s.isalnum() and any(ch.isdigit() for ch in s):
            c = self.client.company(s.upper())
            if not isinstance(c, dict) or not c.get("company_number") or not c.get("company_name"):
                raise CompaniesHouseError(f"Companies House returned no usable record for {s.upper()}")
            return {"number": c["company_number"], "name": c["company_name"], "match": "exact"}
        hits = [h for h in self.client.search_companies(s, limit=10) if isinstance(h, dict) and h.get("company_number")]

        def title(h):
            return str(h.get("title") or h.get("company_name") or "")

        def key(t):
            return "".join(ch for ch in t.upper() if ch.isalnum())

        q_norm, tokens = normalise_name(s), set(normalise_name(s).split())
        q_form = _legal_form(s)
        active = [h for h in hits if h.get("company_status", "active") == "active"] or hits
        for level, ok in (("exact", lambda h: key(title(h)) == key(s)),
                          ("close", lambda h: normalise_name(title(h)) == q_norm and (not q_form or q_form == _legal_form(title(h)))),  # LLC is not Limited
                          ("approximate", lambda h: tokens and tokens <= set(normalise_name(title(h)).split()))):
            for h in active + [x for x in hits if x not in active]:
                if ok(h):
                    return {"number": h["company_number"], "name": title(h), "match": level}
        raise CompaniesHouseError(f"no company found whose name contains all the words of {s!r}")

    # -- cache freshness --------------------------------------------------
    def capabilities(self) -> str:
        """Extraction routes available right now ("ocr", "llm"). Stored with each parsed filing."""
        caps = []
        if os.environ.get("CH_INVESTORS_OCR") != "0" and shutil.which("tesseract") and shutil.which("pdftoppm"):
            caps.append("ocr")
        if self.llm:
            caps.append("llm")
        if self.vision:
            caps.append("vision")
        return ",".join(caps)

    def _retry_due(self, cached) -> bool:
        """A cached filing with no list is read again when a route that was missing then exists now
        (OCR installed, LLM callback supplied), or when the result is older than CH_INVESTORS_RETRY_DAYS (default 14)."""
        before = set((cached["caps"] or "").split(",")) - {""}
        if set(self.capabilities().split(",")) - {""} - before:
            return True
        days = _env_num("CH_INVESTORS_RETRY_DAYS", 14.0)
        return (time.time() - (cached["fetched_at"] or 0)) > days * 86400

    # -- shareholders ----------------------------------------------------
    def _history(self, number: str, category: str) -> tuple:
        """One category of filing history and its completion status."""
        walker = getattr(self.client, "filing_history_all", None)
        if walker:
            page = walker(number, category=category, tolerate=True)
            return page["items"], page["complete"], page["error"]
        raw = self.client.filing_history(number, category=category, limit=100)
        return [it for it in raw if isinstance(it, dict)], len(raw) < 100, None

    def shareholders(self, number: str, max_filings: Optional[int] = None, force_refresh: bool = False, clean_names: bool = True,
                     budget: Optional[DocBudget] = None, profile: Optional[dict] = None, include_individuals: bool = False,
                     look_through: bool = False, include_trusts: bool = False, holder_types: Optional[list] = None) -> dict:
        """Newest filing that carries a readable shareholder list: confirmation statements, then annual returns, then the
        incorporation form. Filings that cannot carry a list ("no updates" statements, bulk-list or changes-only annual
        returns) are skipped from their filing-history metadata, never downloaded. Downloads are capped per company
        (DocBudget: documents and OCR pages). A nominee-heavy or traded-5% list can carry a separate older full list."""
        number = number.strip().upper()  # the API's filing history silently returns nothing for lowercase numbers
        if budget is None:
            budget = DocBudget(max_docs=_env_num("CH_INVESTORS_MAX_DOCS", MAX_DOCS_PER_COMPANY, int),
                               max_ocr_pages=_env_num("CH_INVESTORS_MAX_OCR_PAGES_COMPANY", MAX_OCR_PAGES_PER_COMPANY, int))
        max_docs = budget.max_docs if max_filings is None else max_filings
        docs0, ocr0 = budget.docs_used, budget.ocr_pages_used
        budget.reached = ""
        cs_checked = other_checked = unread = 0
        oversized = 0
        skipped_no_updates = skipped_bulk_partial = no_document = 0
        walk = {"bulk_list_seen": False, "partial_list_seen": False, "candidates_unread": 0}
        unread_dates: list = []
        stopped = False  # document budget used up: the rest of the walk only counts candidates
        found = None
        last_full = None
        current_date = None
        nominee_heavy = False
        older_disclosure_unverified = False
        unreconciled = None  # (candidate, newer_unreadable length) of the newest list whose rows miss the filed total
        newer_unreadable: list = []  # candidates newer than the snapshot that could not be read, with the reason
        historical_unreadable: list = []

        def unreadable(it, reason):
            entry = {"date": it.get("date"), "type": it.get("type"), "transaction_id": it.get("transaction_id"), "reason": reason}
            if reason == "oversized":
                entry["note"] = "PDF too large to read within the configured resource limits."
            if found is None:
                newer_unreadable.append(entry)
            else:
                historical_unreadable.append((snapshot_order(it), entry))

        def budget_skipped(it, reason):
            walk["candidates_unread"] += 1
            unread_dates.append(str(it.get("date") or ""))
            unreadable(it, reason)

        history_checks = {}
        lookback_checks = {}

        def read_history(category):
            checks = history_checks if found is None else lookback_checks
            try:
                items, complete, error = self._history(number, category)
            except (CompaniesHouseError, httpx.HTTPError) as exc:
                if found is None and category != "miscellaneous" and isinstance(exc, CompaniesHouseError) and exc.status in (401, 404):
                    raise
                items, complete, error = [], False, exc
            checks[category] = {"complete": complete, "error": str(error) if error is not None else None}
            return items

        def snapshot_order(it):
            filed = str(it.get("date") or "")
            return statement_date(it) or filed, filed

        seen_tx = set()  # a server that ignores the category filter must not make one filing count twice
        # Corrections (RP04CS01, filed under "miscellaneous") supersede the statement whose made-up date they carry:
        # the correction is read, the original is not.
        corrections = [it for it in read_history("miscellaneous") if str(it.get("type") or "").upper() in CORRECTION_TYPES]
        corrected = {d for d in (statement_date(it) for it in corrections) if d}
        for category in HISTORY_CATEGORIES:
            if category == "miscellaneous":
                continue  # corrections are walked in the confirmation-statement stream
            items = read_history(category)
            if category == "confirmation-statement":
                items = items + corrections
            for it in sorted(items, key=snapshot_order, reverse=True):
                if it.get("transaction_id") in seen_tx:
                    continue
                seen_tx.add(it.get("transaction_id"))
                typ = it.get("type") or ("CS01" if category == "confirmation-statement" else None)
                if (category == "confirmation-statement" and str(typ).upper() not in CORRECTION_TYPES
                        and statement_date(it) in corrected):
                    continue  # superseded by a correction that is read instead
                if current_date is not None and not ("" < snapshot_order(it)[0] < current_date):
                    continue  # only strictly older, dated lists can provide historical context
                kind = filing_list_kind({**it, "type": typ})
                if kind == "no_list":
                    if found is None:
                        skipped_no_updates += 1
                    continue
                if kind in ("bulk_list", "partial_list"):
                    if found is None:
                        skipped_bulk_partial += 1
                        walk[f"{kind}_seen"] = True
                    continue
                if kind != "candidate":
                    continue
                tx = it.get("transaction_id")
                links = it.get("links")
                meta = links.get("document_metadata") if isinstance(links, dict) else None
                if not tx or not meta:
                    if found is None:
                        no_document += 1
                    unreadable(it, "no_document")
                    continue
                if stopped:
                    budget_skipped(it, "not_read_budget")
                    continue
                form = _canonical_form(typ)
                cached = self.cache.filing(number, tx)
                # Filings are always walked newest first, so a newer filing is picked up on the next run.
                # A cached "no list" is re-read when OCR/LLM became available or the result went stale.
                # A pre-upgrade CS01 also needs a fresh check for the traded-company heading.
                previous, reread_failed = cached, False
                previous_rows = self.cache.holdings(number, tx) if cached is not None else []
                refresh_disclosure = cached is not None and form == "CS01" and cached["traded_5pct"] is None
                refresh_legacy = cached is not None and cached["needs_recheck"] and (
                    (form in ("CS01", "AR01") and bool(previous_rows)) or cached["note"] == EMPTY_TRADED_DISCLOSURE)
                if cached is not None and (force_refresh or refresh_disclosure or refresh_legacy
                                           or (not previous_rows and self._retry_due(cached))):
                    cached = None
                # Every filing checked counts against the document cap, cached or not, so a warm cache gives the
                # same answer as a cold one (deliberate: matches v0.6 `tried` semantics; only downloads use OCR pages).
                if not budget.can_fetch(max_docs=max_docs):
                    stopped = True
                    budget_skipped(it, "not_read_budget")
                    continue
                budget.charge_doc()
                why = None
                if cached is None:
                    ocr_used = 0
                    try:
                        pdf = self.client.document_pdf(meta)
                        try:
                            ex = extract_from_pdf(pdf, form, self.llm, self.vision, max_ocr_pages=budget.ocr_pages_left())
                        except BaseException as e:
                            ocr_used = getattr(e, "ocr_pages", 0)
                            raise
                        ocr_used = ex.ocr_pages
                        if ex.ocr_budget_blocked and not budget.reached:
                            budget.reached = "ocr_pages"
                        failed = ex.transient
                        if previous_rows:
                            failed |= ex.omitted_holdings
                            held = sum(h.shares for h in ex.holdings)
                            smaller = len(ex.holdings) < len(previous_rows) or held < sum(h["shares"] for h in previous_rows)
                            unverified = (not ex.holdings or ex.method not in ("text", "ocr") or extraction_unreadable(ex)
                                          or (ex.total_shares is not None and held != ex.total_shares))
                            failed |= refresh_disclosure and (unverified or smaller)
                            failed |= smaller and (unverified or ex.traded_5pct or ex.total_shares is None)
                        if refresh_disclosure and failed and ex.traded_5pct:
                            # Positive evidence from the heading is independent of the completeness of the rows.
                            self.cache.save_disclosure_flag(number, tx, True)
                            previous = self.cache.filing(number, tx)
                        if failed:
                            why = ("oversized" if ex.resource_limited else
                                   "not_read_ocr_budget" if ex.ocr_budget_blocked else "unreadable")
                    except DocumentTooLarge:
                        failed, why = True, "oversized"  # nothing further was read; the walk carries on
                    except (CompaniesHouseError, httpx.HTTPError):
                        failed, why = True, "fetch_failed"  # transient or access failure: nothing new is cached, so a later run retries
                    finally:
                        if ocr_used:
                            budget.charge_ocr(ocr_used)  # charged even if extraction raised after OCR ran
                    if failed:
                        unread += 1
                        oversized += why == "oversized"
                if form == "CS01":
                    cs_checked += 1
                else:
                    other_checked += 1
                budget_skip_reported = why == "not_read_ocr_budget" and (previous is None or found is not None)
                if cached is None and failed:
                    if budget_skip_reported:
                        budget_skipped(it, why)
                    if previous is None:
                        if not budget_skip_reported:
                            unreadable(it, why)
                        continue
                    cached = previous  # keep the cached result for this filing rather than dropping to an older one
                    reread_failed = True
                rows = previous_rows
                if cached is None:
                    self.cache.save_filing(number, tx, typ or form, it.get("date"), meta, ex, self.capabilities(),
                                           unreadable=extraction_unreadable(ex))
                    cached = self.cache.filing(number, tx)
                    rows = self.cache.holdings(number, tx)
                if rows and clean_names:
                    rows = clean_holdings(self.client, number, rows, cached["method"], self._name_memo)
                legacy_unverified = refresh_legacy and reread_failed
                empty_disclosure = (cached["traded_5pct"] and not cached["unreadable"] and not legacy_unverified
                                    and cached["note"] == EMPTY_TRADED_DISCLOSURE)
                if rows or empty_disclosure:
                    cand = (it, typ, form, cached, rows, reread_failed)
                    disclosure_unknown = form == "CS01" and cached["traded_5pct"] is None
                    dominant_nominees = _nominee_heavy(rows)
                    if found is not None:
                        older_disclosure_unverified |= disclosure_unknown
                        if not (legacy_unverified or disclosure_unknown or _partial_snapshot(cached, rows) or dominant_nominees):
                            last_full = cand
                            break
                        if (not budget_skip_reported and not (cached["traded_5pct"] or dominant_nominees)
                                and (legacy_unverified or disclosure_unknown or cached["unreadable"])):
                            unreadable(it, why or "unreadable")
                        continue
                    qualifying_lookback = dominant_nominees or cached["traded_5pct"]
                    if not qualifying_lookback and _UNRECONCILED in str(cached["note"] or ""):
                        # Every row read, but they do not add up to the filed total: look for an older list that does,
                        # and fall back to this one (labelled partial) only if none is found.
                        if unreconciled is None:
                            unreconciled = (cand, len(newer_unreadable))
                        unreadable(it, "not_reconciled")
                        continue
                    found = cand
                    nominee_heavy = dominant_nominees
                    if qualifying_lookback or disclosure_unknown:
                        current_date = snapshot_order(it)[0] or None
                        if current_date is not None and qualifying_lookback:
                            # Listed companies file several 5%-only lists in a row; the look-back gets its own small allowance
                            # on top of the per-company cap so it can reach the last full list (text PDFs, one fetch each).
                            extra = os.environ.get("CH_INVESTORS_LOOKBACK_DOCS", "").strip()
                            max_docs += int(extra) if extra.isdigit() else 6  # 0 turns the allowance off
                    if current_date is None:
                        break
                    continue
                if (cached["unreadable"] or legacy_unverified) and not budget_skip_reported:
                    unreadable(it, why or "unreadable")
            if last_full is not None or (found is not None and current_date is None):
                break
        partial_list = False
        if not found and unreconciled is not None:
            found, keep = unreconciled
            del newer_unreadable[keep:]  # only filings newer than the snapshot stay listed
            partial_list = True
        res = {"company": number, "holdings": [], "allotments_since": None, "source_form": None, "source_type": None, "made_up_date": None,
               "age_days": None, "age": None, "source_statement": None, "stale": False,
               "documents_read": budget.docs_used - docs0, "ocr_pages_read": budget.ocr_pages_used - ocr0,
               "filings_skipped_no_updates": skipped_no_updates, "filings_skipped_bulk_or_partial": skipped_bulk_partial}
        dated = sorted(d for d in unread_dates if d)
        res["budget_note"] = budget.note(walk["candidates_unread"], dated[0] if dated else None, max_docs=max_docs)
        walk["no_document"] = no_document
        res["_walk"] = walk
        res["newer_unreadable"] = newer_unreadable
        res["history_checks"] = history_checks
        res["corrections_checked"] = history_checks["miscellaneous"]["complete"]
        res["history_complete"] = all(check["complete"] for check in history_checks.values())
        res["is_latest"] = not newer_unreadable if res["history_complete"] else None
        res["partial"] = partial_list
        notes = []
        if found:
            it, typ, form, cached, rows, reread_failed = found
            tx = it["transaction_id"]
            filed = cached["filed"] or it.get("date")
            made_up = statement_date(it) or filed
            res.update({"filed": filed, "transaction_id": tx, "total_shares": cached["total_shares"],
                        "_filed_totals_present": bool(cached["filed_totals_present"]),
                        "method": cached["method"], "holdings": rows, "link": FILING_URL.format(c=number, t=tx),
                        "source_form": form, "source_type": typ, "made_up_date": made_up})
            disclosure_unknown = form == "CS01" and cached["traded_5pct"] is None
            res["partial"] = (partial_list or disclosure_unknown or _partial_snapshot(cached, rows)
                              or bool(cached["needs_recheck"] and form in ("CS01", "AR01")))
            if cached["traded_5pct"]:
                res["traded_5pct"] = True
                notes.append(TRADED_5PCT_NOTE)
            elif disclosure_unknown:
                notes.append("the shareholder disclosure threshold could not be verified for this cached filing")
            try:
                days, age = age_text(made_up, _today())
            except (TypeError, ValueError):
                days, age = None, None
            if age:
                res.update({"age_days": days, "age": age, "stale": days > STALE_DAYS})
                label = "Partial shareholder list" if res["partial"] else "Shareholder list"
                res["source_statement"] = (f"{label} from the {form} {_FORM_KIND[form]} made up to {made_up} "
                                           f"(filed {filed}), {age}.")
            if cached["note"]:
                notes.append(cached["note"])  # e.g. a share class listed as held outside the document
            if res["_filed_totals_present"] and not cached["total_shares"]:
                notes.append("filed share totals could not be used to calculate overall ownership percentages")
            if newer_unreadable:
                dates = ", ".join(str(n["date"] or n["transaction_id"]) for n in newer_unreadable)
                notes.append(f"a newer filing dated {dates} could not be read this time; this list may be out of date")
            if reread_failed:
                notes.append("re-reading this filing failed this time; showing the cached result")
            if res["stale"]:
                notes.append(f"this list is {age}; holdings may have changed since")
            notes.extend(n for n in [self._allotments_since(number, made_up, res)] if n)
        else:
            if cs_checked or skipped_no_updates:
                note = f"no shareholder list in the {cs_checked} newest confirmation statements checked"
            else:
                note = "no confirmation statement to check (the company may be dissolved, new, or file none)"
            if unread:
                note += f" ({unread} could not be read this time and were not cached; a later run retries them)"
            if other_checked:
                note += f"; also checked {other_checked} annual returns / incorporation form"
            notes.append(note)
        if not res["corrections_checked"]:
            notes.append("the check for second-filed confirmation statements (corrections) was incomplete")
        for category, check in history_checks.items():
            if category != "miscellaneous" and not check["complete"]:
                error = check["error"]
                notes.append(f"error reading the {category} filing history: {error}" if error
                             else f"the {category} filing history was only partly checked")
        if last_full is not None:
            old_item, old_type, old_form, old_cached, old_rows, old_reread_failed = last_full
            old_date = snapshot_order(old_item)[0]
            if nominee_heavy:
                reason = "The current list is dominated by shares held through a settlement depository or nominee."
            elif res.get("traded_5pct"):
                reason = "The current list lists only holders of 5% or more."
            else:
                reason = "The current list's shareholder disclosure threshold could not be verified."
            unread_newer = [entry for order, entry in historical_unreadable if order > snapshot_order(old_item)]
            label = "most recent full list we could verify" if unread_newer else "last full list"
            note = f"{reason} The named investors come from the {label} on {old_date} and may have changed since."
            if unread_newer:
                dates = ", ".join(str(entry["date"] or entry["transaction_id"]) for entry in unread_newer)
                note += f" Newer historical filings could not be verified ({dates})."
            if old_reread_failed:
                note += " Re-reading the older filing failed, so this uses the cached list."
            res["last_full_list"] = {"date": old_date, "source_type": old_type, "source_form": old_form,
                                     "link": FILING_URL.format(c=number, t=old_item["transaction_id"]),
                                     "method": old_cached["method"], "total_shares": old_cached["total_shares"],
                                     "_filed_totals_present": bool(old_cached["filed_totals_present"]), "note": note,
                                     "holders": [dict(h, holder_type=classify_holder_row(h)) for h in old_rows]}
            if unread_newer:
                res["last_full_list"]["newer_unreadable"] = unread_newer
        if any(not check["complete"] for check in lookback_checks.values()):
            notes.append("some older filing history could not be checked for the last full list")
        if oversized:
            notes.append(f"{oversized} filing PDF(s) were too large to read within the configured resource limits")
        if older_disclosure_unverified:
            notes.append("an older cached confirmation statement was skipped for the last full list because its disclosure threshold could not be verified")
        if res["budget_note"]:
            context = "the search for the last full list: " if current_date and last_full is None else ""
            notes.append(context + res["budget_note"])
        if notes:
            res["note"] = "; ".join(notes)
        if profile is None:
            memo = self.__dict__.setdefault("_profile_memo", {})  # one profile call per company per service
            if number not in memo:
                try:
                    memo[number] = self.client.company(number)
                except Exception:  # noqa: BLE001 - context only, never fails the shareholder read
                    memo[number] = {}
            profile = memo[number]
        if not isinstance(profile, dict):
            profile = {}
        if found is None:
            try:  # PSC data: control evidence (bands only), labelled, never mixed into holdings
                ev = psc_control_evidence(self.client, number, include_individuals)
            except Exception as e:  # noqa: BLE001
                ev = {"error": str(e)}
            if ev.get("error"):
                res["psc_note"] = "The PSC register could not be read, so there is no control information beyond the filings checked."
            else:
                res["psc_control"] = [
                    {**e, "name": None} if e.get("name") and not holder_visible(
                        classify_holder(e["name"], "company"), include_individuals, include_trusts)
                    else e for e in ev["entries"]
                ]
                res["psc_note"] = PSC_NOTE if ev.get("complete", True) else PSC_NOTE + " The register was only partly read."
                res["individual_psc_count"] = ev["individual_psc_count"]
        res["basis"] = ("partial" if res["partial"] else "full") if found else ("fallback" if res.get("psc_control") else None)
        res["as_of"] = res["made_up_date"] if found else None
        res["situation"] = self._situation(number, res, profile, walk, nominee_heavy=nominee_heavy)
        if look_through and res["holdings"]:
            self._look_through(res, include_individuals=include_individuals, include_trusts=include_trusts,
                               holder_types=holder_types)
        return res

    def _allotments_since(self, number: str, made_up, res: dict) -> str:
        """SH01 allotments filed after the list's date, from capital filing-history metadata only (no PDFs).
        Sets res["allotments_since"] and returns a note ("" when there is nothing to say)."""
        try:
            items, complete, _error = self._history(number, "capital")
        except Exception:  # noqa: BLE001 - the list is still good; say the check failed
            res["capital_history_checked"] = False
            res["is_latest"] = None
            return "share allotments since the list could not be checked"
        dates = []
        for it in items:
            if str(it.get("type") or "").upper() != "SH01":
                continue
            vals = it.get("description_values")
            d = str((vals.get("date") if isinstance(vals, dict) else None) or it.get("date") or "")
            if d and made_up and d > str(made_up):
                dates.append(d)
        res["allotments_since"] = {"count": len(dates), "latest": max(dates) if dates else None}
        res["capital_history_checked"] = complete
        if not complete:
            res["is_latest"] = None
            res["allotments_since"].update(count=len(dates) or None, complete=False)
            return "capital filing history incomplete; the total number of allotments since the list date is unknown"
        return (f"{len(dates)} share allotment(s) since the list date; the list is likely incomplete" if dates else "")

    def _look_through(self, res: dict, top: int = 3, show: int = 10, *,
                      include_individuals: bool = False, include_trusts: bool = False,
                      holder_types: Optional[list] = None) -> None:
        """One hop: the shareholder lists of the largest company/fund holders (never recursive), attached as row["look_through"]."""
        rows = res["holdings"]
        for h in rows:
            h.setdefault("name", h.get("raw_name"))  # callers match look_through rows by name
        wanted = wanted_holder_types(holder_types)
        corporate_types = CORPORATE if wanted is None else wanted.intersection(CORPORATE)
        corp = [h for h in group_holdings(rows) if classify_holder_row(h) in corporate_types]
        corp = sorted(corp, key=lambda h: -(h.get("shares") or 0))[:top]
        nested = {}
        for h in link_company_number(corp, lambda q: self.client.search_companies(q, 5), as_of=res.get("as_of")):
            num = h.get("company_number")
            if not num:
                continue
            try:
                sub = self.shareholders(num, look_through=False)
                subs = sorted(group_holdings(sub["holdings"]), key=lambda r: -r["shares"])
                shown = []
                for r in subs:
                    kind = classify_holder_row(r)
                    if ((wanted is not None and kind not in wanted)
                            or not holder_row_visible(r, kind, include_individuals, include_trusts)):
                        continue
                    row = {"name": r["name"], "shares": r["shares"], "holder_type": kind}
                    if len(r["class_shares"]) > 1:
                        row["share_classes"] = [{"share_class": c, "shares": n} for c, n in r["class_shares"].items()]
                    shown.append(row)
                    if len(shown) >= show:
                        break
                detail = {k: sub[k] for k in ("basis", "as_of", "is_latest", "partial", "newer_unreadable", "note",
                                              "history_complete", "budget_note", "allotments_since") if k in sub}
                detail.update(company_number=num, holders=shown, omitted_holders=len(subs) - len(shown),
                              empty_state=snapshot_empty_state(sub))
                if not subs:
                    errors = [check["error"] for check in sub["history_checks"].values() if check["error"]]
                    if errors:
                        detail["error"] = errors[0]
            except Exception as e:  # noqa: BLE001 - one failing holder must not lose the others
                detail = {"company_number": num, "error": str(e) or type(e).__name__, "is_latest": None,
                          "empty_state": "history_incomplete", "holders": [], "omitted_holders": None}
            nested[holder_key(h)] = detail
        for h in rows:
            key = holder_key(h)
            if key in nested:
                h["look_through"] = nested.pop(key)

    def _situation(self, number: str, res: dict, profile: dict, walk: dict, nominee_heavy: bool = False) -> dict:
        """Which hard case this company is, from API fields only (profile type, exemptions, PSC kind and bands, filing types).
        Ownership claims ("wholly owned", "single owner") come only from a verified shareholder list; PSC bands are
        reported as bands."""
        def make(code, statement, evidence):
            return {"code": code, "statement": statement, "evidence": evidence}
        holdings = res["holdings"]
        is_plc = str(profile.get("type") or "").lower() == "plc"
        ev = ["profile.type=plc"] if is_plc else []
        if is_plc:
            try:
                ex = self.client.exemptions(number)
            except Exception:  # noqa: BLE001
                ex = {}
            act, hist = active_exemptions(ex if isinstance(ex, dict) else {}, _today())
            keys = sorted(k for k in act if k in LISTED_EXEMPTION_KEYS)
            if keys:
                if nominee_heavy:
                    return make("listed_plc", "This listed public company reports shares held through nominees or settlement depositories. "
                                "Check the company's regulatory announcements for disclosed interests.",
                                ev + [f"exemptions.{k}" for k in keys])
                if res.get("traded_5pct"):
                    return make("listed_plc", "This listed public company files a limited shareholder disclosure. "
                                "Check the company's regulatory announcements for disclosed interests.",
                                ev + [f"exemptions.{k}" for k in keys])
                return make("listed_plc", "Listed public companies do not file shareholder lists with Companies House; holders of 3%+ "
                            "are disclosed to the market, so check the company's regulatory announcements.",
                            ev + [f"exemptions.{k}" for k in keys])
            ev = ev + [f"exemptions_historical.{k}" for k in sorted(hist) if k in LISTED_EXEMPTION_KEYS]
            if not holdings and walk.get("bulk_list_seen"):
                return make("plc_bulk_list", "This public company lodged its full shareholder register on CD, which is not available "
                            "through the API.", ev + ["filing_history: annual return with bulk list of shareholders"])
            return make("plc", "Public company: check whether a shareholder list exists; many file none or lodge it on disc.", ev)
        if holdings:
            total = res.get("total_shares")
            distinct = {holder_key(h) for h in holdings}
            as_of = res.get("as_of")
            later_allotments = (res.get("allotments_since") or {}).get("count")
            if (not res["partial"] and as_of and not later_allotments and len(distinct) == 1
                    and isinstance(total, int) and not isinstance(total, bool) and total > 0
                    and sum(h["shares"] for h in holdings) == total):
                h = holdings[0]
                list_ev = ["shareholder_list: one distinct holder", f"held={total} == total_shares={total}"]
                if h["entity_type"] in ALLOWED_TYPES and holder_row_visible(h, classify_holder_row(h), False, False):
                    return make("wholly_owned_by_company", f"Wholly owned by {h['raw_name']} as of {as_of}, when it held all {total:,} shares "
                                "on the filed shareholder list.", list_ev)
                return make("single_owner", f"One holder held all the shares on the filed shareholder list as of {as_of}.", list_ev)
            if res["partial"]:
                return make("partial_list", "A partial shareholder list was found.", [f"source_form={res.get('source_form')}"])
            return make("list_found", "A shareholder list was found.", [f"source_form={res.get('source_form')}"])
        if res.get("traded_5pct"):
            return make("partial_list", EMPTY_TRADED_DISCLOSURE, [f"source_form={res.get('source_form')}"])
        entries = res.get("psc_control") or []
        for e in entries:
            if e.get("kind") in ("corporate", "legal_person") and e.get("name") and e.get("share_band") == "75-to-100":
                reg = e.get("registration_number") or "no registration number on file"
                return make("psc_company_75_100", f"The PSC register shows a company, {e.get('name')} ({reg}), holding 75-100% of the shares. "
                            "This is a band, not a shareholder list, and other shareholders may exist; the investors may sit in that company.",
                            [f"psc.kind={e.get('kind')}", "psc.share_band=75-to-100"])
        if (len(entries) == 1 and entries[0].get("kind") == "individual" and entries[0].get("share_band") == "75-to-100"
                and res.get("individual_psc_count") == 1):
            return make("psc_individual_75_100", "The PSC register shows a single registrable individual holding 75-100% of the shares. "
                        "This is a band, not a shareholder list, and other shareholders may exist.",
                        ["psc.active_count=1", "psc.kind=individual", "psc.share_band=75-to-100"])
        if not res["history_complete"]:
            statement = "The search for a filed shareholder list was incomplete."
            evidence = []
            if entries:
                statement += " The PSC register provides control bands."
                evidence.append("psc_control present")
            return make("history_incomplete", statement, evidence)
        if entries:
            return make("no_list_psc_fallback", "No shareholder list found; the PSC register shows control bands of 25% or more. "
                        "These are control evidence, not shareholdings.", ["psc_control present"])
        return make("no_list", "No shareholder list found in the filings checked.", [])

    def shareholders_via_parent(self, number: str, follow_parents: bool = True, max_hops: int = 3, force_refresh: bool = False,
                                include_individuals: bool = False, include_trusts: bool = False) -> dict:
        """Operating companies are often wholly owned by a holding company, and the real investors sit there.

        If one company holder has at least 75% of the shares, use that holder's own shareholder list instead,
        up to max_hops levels. Only done when the parent resolves to a company with an identical or
        near-identical name. A parent whose own list is missing leaves the last readable list in place.
        """
        res = self.shareholders(number, force_refresh=force_refresh, include_individuals=include_individuals,
                                include_trusts=include_trusts)
        seen = {number}
        via = None
        while follow_parents and res["holdings"] and max_hops > 0:
            total = sum(h["shares"] for h in res["holdings"])
            top = max(res["holdings"], key=lambda h: h["shares"])
            if (top["entity_type"] not in ALLOWED_TYPES or total == 0 or top["shares"] / total < 0.75
                    or not holder_row_visible(top, classify_holder_row(top), include_individuals, include_trusts)):
                break
            try:
                parent = self.resolve_company(top["raw_name"])
            except CompaniesHouseError:
                break
            if parent["match"] == "approximate" or parent["number"] in seen:
                break
            pres = self.shareholders(parent["number"], force_refresh=force_refresh, include_individuals=include_individuals,
                                    include_trusts=include_trusts)
            if not pres["holdings"]:
                break
            seen.add(parent["number"])
            res, max_hops = pres, max_hops - 1
            via = {"name": parent["name"], "number": parent["number"]}
        if via:
            res["via_parent"] = via
        return res

    def rank_investors(self, sic_codes: Optional[list] = None, comparable: Optional[str] = None, limit_companies: int = 15,
                       include_individuals: bool = False, include_trusts: bool = False, min_companies: int = 1,
                       top: int = 25, peer_companies: Optional[list] = None, follow_parents: bool = True,
                       funding_news: Optional[bool] = None, force_refresh: bool = False, share_prices: bool = False,
                       officers: bool = False, compare_with: Optional[dict] = None, co_min_shared: int = 2, contacts: Optional[dict] = None) -> dict:
        """share_prices reads each peer's newest share-allotment filings (SH01) to estimate round prices and indicative holding values.
        officers lists current officers of the top 10 investor companies. compare_with is an earlier result (dict) to compare against."""
        if compare_with is not None:
            from .analysis import validate_previous
            previous = validate_previous(compare_with)  # fail before the slow run, not after
            if not include_individuals:
                previous = [i for i in previous if not personal_nominee(i["investor"], i.get("type"))]
                compare_with = {**compare_with, "investors": previous}
        supplied = None
        if contacts is not None:
            from .contacts import sanitise_contacts
            try:
                supplied = sanitise_contacts(contacts)  # fail before the slow run, not after
            except ValueError as e:
                raise CompaniesHouseError(str(e)) from None
        if not isinstance(top, int) or top < 0:
            raise CompaniesHouseError("top must be 0 or more (0 keeps only each peer's 3 biggest holders)")
        if not isinstance(limit_companies, int) or limit_companies < 1:
            raise CompaniesHouseError("limit_companies must be 1 or more")
        if not isinstance(co_min_shared, int) or isinstance(co_min_shared, bool) or not 1 <= co_min_shared <= 100:
            raise CompaniesHouseError("co_min_shared must be a whole number from 1 to 100")
        if not isinstance(min_companies, int) or min_companies < 1:
            raise CompaniesHouseError("min_companies must be 1 or more")
        self.unresolved = []
        if funding_news is None:  # opt-in: off unless CH_INVESTORS_NEWS=1
            funding_news = os.environ.get("CH_INVESTORS_NEWS") == "1"
        peers, sics = self.find_peers(sic_codes, comparable, limit_companies, peer_companies)
        agg = defaultdict(lambda: {"names": set(), "type": "", "companies": {}})
        scanned, no_list, news, same_list = [], [], {}, []
        list_notes, sole_holders, hidden_maybe, list_filed = {}, [], set(), {}
        seen_lists = {}  # id of the company whose list was read -> the peer that used it first
        profiles, issues = {}, {}
        psc_agg = defaultdict(lambda: {"names": set(), "kind": None, "companies": {}})  # PSC control evidence of peers without a list: never mixed into agg
        for p in peers:
            profiles[p["number"]] = self._profile(p["number"])
            if share_prices:
                issues[p["number"]] = share_issues(self.client, self.cache, p["number"], lambda c, t: FILING_URL.format(c=c, t=t))
        for p in peers:
            try:
                res = self.shareholders_via_parent(p["number"], follow_parents, force_refresh=force_refresh,
                                                   include_individuals=include_individuals, include_trusts=include_trusts)
            except Exception as e:  # noqa: BLE001 - one failing peer must not lose the whole run
                res = {"holdings": [], "note": f"error reading this company: {e if isinstance(e, CompaniesHouseError) else type(e).__name__}"}
            if not res["holdings"]:
                entry = {"company": p["number"], "name": p["name"], "note": res.get("note", "")}
                if res.get("psc_control"):
                    entry["psc_control"] = res["psc_control"]
                    for o in res["psc_control"]:
                        key = normalise_name(o.get("name") or "")
                        if key:  # unnamed (hidden individual) entries stay on the peer only
                            psc_agg[key]["names"].add(o["name"])
                            psc_agg[key]["kind"] = psc_agg[key]["kind"] or o.get("kind")
                            psc_agg[key]["companies"][p["number"]] = {"company": p["name"], "number": p["number"], "share_band": o.get("share_band"),
                                                                      "voting_band": o.get("voting_band"), "basis": o.get("basis")}
                if funding_news:
                    fl = funding_leads(p["name"], self.news_fetch)
                    entry["funding_leads"] = fl["leads"]
                    if fl["note"]:
                        entry["funding_news_note"] = fl["note"]
                    allot = allotment_filings(self.client, p["number"])
                    if allot:
                        entry["share_allotment_filings"] = allot
                    news[p["name"]] = fl["leads"]
                no_list.append(entry)
                continue
            list_key = (res.get("via_parent") or {}).get("number") or p["number"]
            if list_key in seen_lists:  # the same list reached twice (an opco and its holdco, or two opcos of one holdco) must not count twice
                same_list.append({"company": p["number"], "name": p["name"], "same_as": seen_lists[list_key], "note": f"same shareholder list as {seen_lists[list_key]}, not counted twice"})
                continue
            seen_lists[list_key] = p["name"]
            total = res.get("total_shares")
            list_filed[p["number"]] = res.get("filed")
            if res.get("note"):
                list_notes[p["number"]] = res["note"]  # e.g. a share class "listed on an enclosed CD", so the list is partial
            distinct = {holder_key(h) for h in res["holdings"]}
            sole = None
            held_all = sum(h["shares"] for h in res["holdings"])
            if len(distinct) == 1 and (not isinstance(total, int) or held_all >= total):  # one holder with every share (or no share total to say otherwise)
                only = res["holdings"][0]
                kind = classify_holder_row(only)
                if kind != "individual" and holder_row_visible(only, kind, include_individuals, include_trusts):
                    sole = only
                    sole_holders.append({"company": p["name"], "number": p["number"], "holder": only["raw_name"],
                                         "note": "the only shareholder listed, so probably a group parent, not an outside investor"})
            iss0 = issues.get(p["number"])
            if iss0 is not None:
                priced = next((r for r in iss0.get("rounds", []) if r.get("price_gbp") and not r.get("at_nominal")), None)
                if priced is None:
                    iss0["verdict"] = "no priced issue to value from"
                else:
                    got, why0 = pick_round(iss0["rounds"], (priced.get("classes") or [""])[0], total if isinstance(total, int) else None, iss0.get("unread_newer"))
                    iss0["verdict"] = "can be used for values" if got else "not used for values: " + why0
            if sole is None:
                scanned.append(p["number"])  # a peer whose only shareholder is its parent adds no investors, so it is not counted as having a usable list
            for h in res["holdings"]:
                t = h["entity_type"]
                if sole is not None:
                    continue
                kind = classify_holder_row(h)
                if not holder_row_visible(h, kind, include_individuals, include_trusts):
                    if kind == "individual" and ambiguous_individual(holder_own_name(holder_name(h))):
                        hidden_maybe.add(holder_key(h))
                    continue
                suggestion = h.get("name_suggestion")
                if suggestion and not holder_row_visible({"name": suggestion}, classify_holder(suggestion),
                                                         include_individuals, include_trusts):
                    suggestion = None
                a = agg[h["normalised"]]
                a["names"].add(h["raw_name"])
                a["type"] = "individual" if kind == "individual" else t
                c = a["companies"].setdefault(p["number"], {"company": p["name"], "number": p["number"], "shares": 0,
                                                            "filed": res["filed"], "link": res["link"], "total_shares": total,
                                                            "via_parent": (res.get("via_parent") or {}).get("name"),
                                                            "transaction_id": res.get("transaction_id"), "method": res.get("method"), "classes": set(),
                                                            "name_check": h.get("name_check"), "name_suggestion": suggestion, "raw_names": set()})
                c["raw_names"].add(h["raw_name"])
                c["shares"] += h["shares"]
                c["classes"].add(h.get("share_class") or "")
        ranked = []
        for norm, a in agg.items():
            if len(a["companies"]) < min_companies:
                continue
            comps = []
            for c in a["companies"].values():
                pct = max(round(100 * c["shares"] / c["total_shares"], 6), 0.001) if c["total_shares"] and c["shares"] else (0.0 if c["total_shares"] else None)
                comps.append({**{k: c[k] for k in ("company", "number", "shares", "filed", "link", "transaction_id", "method")}, "percent_of_shares": pct,
                              **({"via_parent": c["via_parent"]} if c.get("via_parent") else {}),
                              "name_as_filed": "; ".join(sorted(n for n in c["raw_names"] if n)),
                              **({"name_check": c["name_check"]} if c.get("name_check") else {}),
                              **({"name_suggestion": c["name_suggestion"]} if c.get("name_suggestion") else {})})
            for c in comps:
                iss = issues.get(c["number"])
                if not iss or not isinstance(c.get("shares"), int):
                    continue
                src = a["companies"][c["number"]]
                if c.get("via_parent"):
                    c["price_basis"] = f"no value: held through {c['via_parent']}, and the share issue is the peer's own"
                    continue
                classes = {x for x in src["classes"] if x}
                if len(classes) != 1 or "" in src["classes"]:
                    c["price_basis"] = "no value: the holding spans several share classes or the class is not stated"
                    continue
                rnd, why = pick_round(iss.get("rounds") or [], next(iter(classes)), src.get("total_shares"), iss.get("unread_newer"))
                if rnd is None:
                    c["price_basis"] = "no value: " + why
                    continue
                price = rnd["class_price"]
                val = value_gbp(c["shares"], price)
                if val is None:
                    c["price_basis"] = f"no value: shares x {price_text(price)} is under £1"
                    continue
                flags = []
                if (rnd.get("class_shares") or 0) * price < 50_000:
                    flags.append("small issue, treat with care")
                today = datetime.date.today().isoformat()
                if rnd.get("date") and rnd["date"] < f"{int(today[:4]) - 3}{today[4:]}":
                    flags.append("issue over 3 years old")
                if rnd.get("date") and c.get("filed") and rnd["date"] > _plus_months(c["filed"], 6):
                    flags.append(f"issue is well after the shareholder list, so the holding may have changed; no value shown, about £{val:,} at that price")
                    c["indicative_value_late_gbp"] = val  # kept for reference, not shown as a number and not summed
                else:
                    c["indicative_value_gbp"] = val
                c["price_basis"] = f"{price_text(price)} a share, same class, shares issued {nice_date(rnd['date'])}" + (f" ({'; '.join(flags)})" if flags else "")
            ranked.append({"investor": _display_name(a["names"]), "normalised": norm, "type": a["type"],
                           "companies_held": len(comps), "holdings": comps})
        def stake(r):  # among investors in the same number of peers, a bigger sum of known stakes ranks first
            return sum(c["percent_of_shares"] for c in r["holdings"] if isinstance(c.get("percent_of_shares"), (int, float)))
        ranked.sort(key=lambda r: (investor_kind(r["investor"]) != "Investor", -r["companies_held"], -stake(r), r["investor"]))  # platforms and nominees below real investors
        # A peer whose holders all have an unknown % (no filed share total) sorts last and would be cut. Keep each peer's biggest holders.
        shown = ranked[:top]
        keep = {id(r) for r in shown}
        for num in scanned:
            holders = sorted(((r, h) for r in ranked for h in r["holdings"] if h["number"] == num),
                             key=lambda t: (t[1]["percent_of_shares"] if isinstance(t[1].get("percent_of_shares"), (int, float)) else -1, t[1].get("shares") or 0), reverse=True)
            keep |= {id(r) for r, _ in holders[:3]}
        shown = [r for r in ranked if id(r) in keep]
        out = {"sic_codes": sics, "peers": peers, "unresolved_peers": list(self.unresolved), "peers_considered": len(peers), "peers_with_shareholder_list": len(scanned),
                "peers_without_list": no_list, "peers_same_list": same_list, "include_individuals": include_individuals,
                "investors": shown, "investors_total": len(ranked), "investors_extra": len(shown) - len(ranked[:top]),
                "fund_families": fund_families(ranked), "investors_by_peer": dict(Counter(h["number"] for r in ranked for h in r["holdings"])),
                "list_filed": list_filed,
                "news_investors": aggregate_news_investors(news)[:top] if funding_news else [],
                "caveats": ["Shareholder lists only exist in company confirmation statements for companies that must file them (not all, not every year).",
                            "Names are matched by normalised text; different legal entities with similar names can merge.",
                            "Companies House data only. Check each result before contacting anyone (UK GDPR / PECR apply to individuals)."]}
        if psc_agg:
            out["psc_control"] = sorted(({"evidence": "psc_control", "name": _display_name(a["names"]), "source": "psc_register", "kind": a["kind"],
                                          "companies": list(a["companies"].values())} for a in psc_agg.values()),
                                        key=lambda e: (e["kind"] == "individual", -len(e["companies"]), e["name"]))
            out["caveats"].insert(-1, "psc_control entries come from the PSC register (bands only) and are control evidence, not shareholdings or investors.")
        if funding_news:
            out["caveats"].insert(-1, "Investors and funding items from news headlines are unverified leads and are not part of the filing-based ranking.")
        if not peers:
            out["message"] = "No peers could be resolved, so there is nothing to rank. See the Peers tab for the reason each one was not analysed."
        elif not ranked and agg:
            most = max(len(a["companies"]) for a in agg.values())
            out["message"] = f"No investor holds shares in {min_companies} or more of the peers (the most any one holds is {most}). Lower the minimum to see investors."
        elif not agg and scanned:
            out["message"] = "The peers have shareholder lists but no investor passed the filters (individuals and trusts are hidden unless included)."
        elif not scanned:
            out["message"] = (f"None of the {len(peers)} peers has a shareholder list in its recent confirmation statements (most small companies file none). "
                              "Try peer_companies with brands you know raised money.")
        out["list_notes"] = list_notes
        # Platforms and nominees rank below real investors, so list them on their own: which ones the peers used is a finding in itself.
        out["platforms_and_nominees"] = sorted(({"investor": r["investor"], "companies_held": r["companies_held"], "companies": [h["company"] for h in r["holdings"]]}
                                                for r in ranked if investor_kind(r["investor"]) != "Investor"), key=lambda x: (-x["companies_held"], x["investor"]))
        out["sole_holders"] = sole_holders
        out["hidden_maybe_companies"] = []
        out["hidden_maybe_companies_count"] = len(hidden_maybe)
        out["generated"] = datetime.date.today().isoformat()
        out["flags"] = {"include_individuals": include_individuals, "include_trusts": include_trusts, "min_companies": min_companies,
                        "share_prices": share_prices, "officers": officers, "news": bool(funding_news), "top": top}
        out["peer_profiles"] = profiles
        out["co_min_shared"] = co_min_shared
        if share_prices:
            out["share_issues"] = issues
        if officers:
            out["intros"] = find_intros(self.client, self.resolve_company, out["investors"])
        if compare_with is not None:
            out["comparison"] = compare_runs(compare_with, out)
            out["changes"] = changes_report(compare_with, out, out["comparison"])
        if supplied is not None:
            from .contacts import match_contacts
            from .contacts import duplicate_rows
            out["contacts"], out["contacts_unmatched"] = match_contacts(supplied, out["investors"])
            out["contacts_duplicates"] = duplicate_rows(supplied)
        out["analysis"] = {"recent_activity": recent_activity(out), "co_investors": co_investors(out)}  # computed once, read from here by the scorecard, summary and tabs
        sc, q = scorecard(out), peer_quality(out)
        out["analysis"].update({"scorecard": sc, "peer_quality": q})
        out["analysis"]["summary"] = summary(out, sc, q)
        return out

    def _profile(self, number: str) -> dict:
        """Company type, status, SIC codes, incorporation date and accounts type: used to flag peers that do not fit. Never raises."""
        try:
            c = self.client.company(number)
        except Exception:  # noqa: BLE001
            return {}
        acc = c.get("accounts") if isinstance(c.get("accounts"), dict) else {}
        last = acc.get("last_accounts") if isinstance(acc.get("last_accounts"), dict) else {}
        sics = c.get("sic_codes") if isinstance(c.get("sic_codes"), list) else []
        return {"type": c.get("type"), "status": c.get("company_status"), "sic_codes": [str(x) for x in sics],
                "created": c.get("date_of_creation"), "accounts_type": last.get("type")}
