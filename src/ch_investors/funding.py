"""Funding-news leads for companies that file no shareholder list.

Source: Google News RSS search (no key). Google's feed notice says it is made available solely for rendering
results in a personal feed reader for personal, non-commercial use; automated parsing is a grey area, so this
feature is OFF unless the user turns it on (funding_news=True, --news, or CH_INVESTORS_NEWS=1).
Optional corroboration from Companies House: dates of share-allotment filings (SH01).

Everything here is a LEAD, not a fact. Headlines are matched to the company by name and a funding
word, and an investor is only extracted when a headline says "led by X", "backed by X", "X invests",
etc. Lead lists are returned separately from the verified, filing-based ranking and are never merged
into it. Every item carries its headline, source, date and link so it can be checked.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from email.utils import parsedate_to_datetime
from typing import Callable, Optional

import httpx

from . import __version__
from .normalise import normalise_name

NEWS_URL = "https://news.google.com/rss/search"
# A headline is a funding lead when it names the company and either uses an unambiguous funding phrase
# (STRONG) or uses a weaker word (WEAK) together with a money amount (so "seed oil", "valuation looks
# cheap" and "secures contract" do not count).
_STRONG = re.compile(
    r"\b(?:funding|funded|led by|backed by|-backed|backers?|invest(?:s|ed) in|series [a-e]|pre-seed|"
    r"(?:funding|seed|investment|bridge|equity|investor) round|round led|venture capital|crowdfund\w*)\b", re.I)
_WEAK = re.compile(r"\b(?:secures?|secured|invests?|invested|investments?|investors?|backs|backing|stake|valuation|seed)\b", re.I)
_MONEY = re.compile(r"[£$€]\s?\d")
_RAISE = re.compile(r"\braise[sd]?\W+(?:\w+\W+){0,3}?[£$€]\s?\d", re.I)
_HEDGE = re.compile(
    r"\b(?:denies|denied|deny|no longer|rumou?rs?|rumou?red|talks|could|might|reportedly|"
    r"plans? to|set to|eyes|seeks?|targets?|drops?|dropped|exits?|sells?|sold|divest\w*|fears?|alleged|allegedly|claims?|"
    r"did not|didn't|does not|doesn't|do not|don't|fails? to|failed to|won't|will not|cannot|can't|unable to|"
    r"cancel(?:s|led|ed)?|pulls? out|pulled out|withdr(?:aws?|ew|awn)|collaps\w+|scrapp?(?:s|ed)|abandon\w*|halts?|halted|"
    r"has not|hasn't|have not|haven't|never|reject\w*|turns? down|turned down|falls? through|fell through|"
    r"backs? out|backed out|walks? away|walked away|hopes?|hoping|looking to|wants?|aims?|seeking|to raise|(?:is|are) raising|"
    r"sources? say|says? report|pending|subject to|"
    r"would|should|expected to|likely to|close to|poised to|nears|weighs|considers|declines|stalls|delays|postpones|shelved|"
    r"said to be|unconfirmed)\b"
    r"|\breport:|\bno\b[^.]{0,40}\bled by|\bnot\b[^.]{0,40}\b(?:led|backed|funded)\b|\?", re.I)
# "may"/"will" hedge in lowercase anywhere ("in May", "May 2026", "May Capital" are not hedges); a capitalised
# "May"/"Will" hedges only directly before a verb ("May raise", "Will close").
_MAY = re.compile(r"\b(?:may|will)\b|(?i:\b(?:may|will)\s+(?:be|raise|close|back|lead|invest|seek)\b)")
MAX_HEADLINE = 200
_GENERIC_NAMES = {"government", "bank", "banks", "investors", "investor", "fund", "funds", "council", "authority", "ministry",
                  "company", "firm", "group", "venture", "ventures", "investment", "investments", "capital", "partners",
                  "management", "state", "city", "uk", "us"}


def is_funding_headline(head: str) -> bool:
    return bool(_STRONG.search(head) or _RAISE.search(head) or (_WEAK.search(head) and _MONEY.search(head)))


_NAME = r"([A-Z][\w&'’.\-]*(?:,?\s+(?:[A-Z][\w&'’.\-]*|&|and|of|de|von|van)){0,5})"
_PATTERNS = [
    re.compile(r"\b(?i:led|co-led|backed|funded|supported) (?i:by)\s+" + _NAME),
    re.compile(r"\b(?i:with (?:participation|backing|support) from)\s+" + _NAME),
    re.compile(_NAME + r"\s+(?i:invests?|invested|leads|led|backs|backed|acquires a stake)\b"),
    re.compile(r"\b" + _NAME + r"-(?i:backed)\b"),
]
_STOP = {"Raises", "Raise", "Secures", "In", "On", "To", "Series", "Funding", "Round", "Investment"}
_GENERIC = {"The", "A", "An", "UK", "British", "London", "Series", "Seed", "Funding", "New", "Existing", "Investors", "Investor"}


_TRAILING = {"GROUP", "HOLDINGS", "HOLDING", "TOPCO", "MIDCO", "BIDCO", "UK", "INTERNATIONAL"}


def _clean_company(name: str) -> str:
    """Normalised trading name: "MONEYBOX GROUP LIMITED" -> "MONEYBOX" (headlines say "Moneybox")."""
    words = normalise_name(name).split()
    while len(words) > 1 and words[-1] in _TRAILING:
        words.pop()
    return " ".join(words)


def _split_title(title: str) -> tuple:
    """Google News titles end ' - Publisher'."""
    head, sep, pub = title.rpartition(" - ")
    return (head, pub) if sep else (title, "")


def extract_investors(headline: str, company: str) -> list:
    """Investor names a headline states outright. Conservative: may return []."""
    own = _clean_company(company)
    out = []
    if _HEDGE.search(headline) or _MAY.search(headline):
        return out  # denials, rumours and "in talks" do not establish an investor
    pats = list(_PATTERNS)
    if own:  # "Revolut backer Glade Brook raises ..."
        pats.append(re.compile(r"(?i:\b" + re.escape(own.title()) + r"\W+backers?)\s+" + _NAME))
    for pat in pats:
        for m in pat.finditer(headline):
            raw = m.group(1).strip(" .,'’-")
            words = raw.split()
            while words and words[0] in _GENERIC:
                words = words[1:]
            for i, w in enumerate(words):  # cut at a verb the name pattern swallowed ("Glade Brook Raises")
                if w in _STOP:
                    words = words[:i]
                    break
            while words and words[-1].lower() in {"and", "&", "of", "de", "von", "van"}:
                words = words[:-1]
            joined = re.split(r"(?<=[A-Za-z]{3})\.\s+(?=[A-Z])", " ".join(words))[0]  # a name stops at a sentence end
            parts = re.split(r",\s*|\s+(?i:and)\s+", joined)  # "A and B" / "A, B" are two investors
            parts = [q for part in parts for q in (re.split(r"\s+&\s+", part) if all(len(x.split()) >= 2 for x in re.split(r"\s+&\s+", part)) else [part])]
            for name in parts:
                name = name.strip(" .,'’-")
                if not name or len(name) < 3 or normalise_name(name) in (own, ""):
                    continue
                if name.lower() in _GENERIC_NAMES or own and own in normalise_name(name):
                    continue  # a generic word, or the company itself ("Oddbox raises ...")
                if name not in out:
                    out.append(name)
    return out


def _safe_url(u) -> str:
    u = (u or "").strip()
    return u[:500] if re.match(r"https?://", u, re.I) else ""


_CONTEXT = re.compile(r"\b(?:ltd|limited|plc|startup|start-up|scale-?up|founders?|co-?founders?|ceo|brand|company|business|firm|"
                      r"raises?|raised|secures?|investment|stake|series [a-c]|valuation|drinks?|food|snacks?|nutrition|beverages?|brewery|investors?|backers?|venture)\b", re.I)


def parse_feed(xml_text: str, company: str, max_items: int = 8) -> list:
    """Keep items whose headline names the company and mentions funding."""
    own = _clean_company(company)
    if not own:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    items = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        head, pub = _split_title(title)
        norm_head = normalise_name(head)
        if not re.search(r"\b" + re.escape(own) + r"\b", norm_head) or not is_funding_headline(head):
            continue
        if len(own.split()) == 1 and not _CONTEXT.search(head):
            continue  # a one-word name with no business word in the headline is usually another thing (a military grenade, a weather front)
        head = head[:MAX_HEADLINE]  # third-party text: bounded
        try:
            date = parsedate_to_datetime(it.findtext("pubDate") or "").date().isoformat()
        except (TypeError, ValueError):
            date = None
        src = it.find("source")
        pub = ((src.text if src is not None else pub) or pub or "")[:80]
        single = len(own.split()) == 1
        items.append({"name_match": "single-word name, may be a different entity" if single else "full name in headline",
                      "headline": head, "publisher": pub, "date": date,
                      "url": _safe_url(it.findtext("link")), "hedged": bool(_HEDGE.search(head) or _MAY.search(head)),
                      "investors_named": [] if single else extract_investors(head, company)})
    # Full-name matches first, newest first; single-word-name matches are low confidence and name no investors.
    items.sort(key=lambda x: x["date"] or "", reverse=True)
    items.sort(key=lambda x: x["name_match"].startswith("single-word"))
    if items and items[0]["name_match"].startswith("single-word"):
        max_items = min(max_items, 5)  # all matches are low confidence: show a few, not a wall of noise
    return items[:max_items]


def default_fetch(url: str, params: dict) -> str:
    r = httpx.get(url, params=params, timeout=15, follow_redirects=True, headers={"User-Agent": f"ch-investors-mcp/{__version__} (personal research)"})
    r.raise_for_status()
    return r.text


def funding_leads(company_name: str, fetch: Optional[Callable] = None, max_items: int = 8) -> dict:
    """{'leads': [...], 'note': str}. Never raises: a failed lookup returns an empty list and a note."""
    fetch = fetch or default_fetch
    clean = _clean_company(company_name).title()
    if len(clean) < 3:
        return {"leads": [], "note": "company name too short to search news safely"}
    params = {"q": f'"{clean}" (raises OR funding OR investment OR backed OR "led by")', "hl": "en-GB", "gl": "GB", "ceid": "GB:en"}
    try:
        leads = parse_feed(fetch(NEWS_URL, params), company_name, max_items)
    except Exception as e:  # noqa: BLE001 - a news failure must never stop a ranking run
        return {"leads": [], "note": f"news lookup failed: {type(e).__name__}"}
    return {"leads": leads, "note": "" if leads else "no funding headlines naming this company"}


def allotment_filings(client, number: str, limit: int = 10) -> list:
    """Dates of share-allotment filings (SH01): evidence money came in, without investor names."""
    try:
        items = client.filing_history(number, category="capital", limit=limit)
    except Exception:
        return []
    return [{"date": i.get("date"), "type": i.get("type"), "description": i.get("description")}
            for i in items if i.get("type") == "SH01"]


def aggregate_news_investors(per_company: dict) -> list:
    """per_company: {company name: [lead, ...]}. Rank named investors by how many companies they appear for."""
    agg = defaultdict(lambda: {"names": set(), "companies": {}})
    for company, leads in per_company.items():
        for lead in leads:
            if lead.get("name_match", "").startswith("single-word"):
                continue  # too easily another entity: shown per company, not counted across companies
            for inv in lead["investors_named"]:
                a = agg[normalise_name(inv)]
                a["names"].add(inv)
                a["companies"].setdefault(company, []).append({"headline": lead["headline"], "date": lead["date"], "url": lead["url"]})
    out = [{"investor": sorted(a["names"])[0], "companies_mentioned": len(a["companies"]),
            "evidence": [{"company": c, **e} for c, es in a["companies"].items() for e in es], "status": "unverified news lead"}
           for a in agg.values()]
    out.sort(key=lambda r: (-r["companies_mentioned"], r["investor"]))
    return out
