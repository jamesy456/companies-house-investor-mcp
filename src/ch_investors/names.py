"""Name cleanup: check OCR-read shareholder names against Companies House officer, PSC and company-name data.

Share counts from OCR are checksum-verified, names are not. A name is marked confirmed when it equals
an officer, person with significant control, or registered company name. A near miss is only SUGGESTED
(`name_suggestion`), never applied: in live testing the register's spelling of a real director
("McDowall") differed from the filing's own spelling ("McDowell", checked by eye on the page), so an
automatic rewrite would have introduced an error. Rules:

* only names read by OCR / LLM / vision are checked (text-layer names are exact);
* a suggestion needs a candidate within 1 edit (names under 12 letters) or 2 edits, at least 8 letters long,
  clearly better than every other officer's name; anything weaker is marked unchecked. A suggestion means
  "differs from the officer record", not "the filing is wrong";
* `raw_name` and `normalised` are never changed, so ranking and merging are unaffected.
"""
from __future__ import annotations

import re
import time
from typing import Iterable, Optional

from .normalise import normalise_name


CHECKED_METHODS = {"ocr", "llm", "vision"}
_TITLES = {"MR", "MRS", "MS", "MISS", "DR", "PROF", "SIR", "LORD", "LADY", "DAME", "REV", "MX"}
MAX_EDITS = 2
MIN_LETTERS = 8
MEMO_TTL = 3600.0
MAX_COMPANY_SEARCHES = 5  # each company holder checked costs one API call; keep big runs cheap


def _key(s: str) -> str:
    return "".join(ch for ch in s.upper() if ch.isalnum())


def _lead_titles(words: list) -> list:
    """Drop titles at the START only: a surname such as LORD or Dame in 'LORD, Michael' must survive."""
    while len(words) > 1 and words[0].rstrip(".") in _TITLES:
        words = words[1:]
    return words


def person_variants(name: str) -> list:
    """'SUMNER, Neil Peter' / 'Mr Neil Peter Sumner' -> ['NEIL PETER SUMNER', 'NEIL SUMNER']."""
    n = name.strip()
    if "," in n:
        last, _, rest = n.partition(",")
        rest_words = _lead_titles(re.sub(r"[^\w\s'-]", " ", rest.upper()).split())
        words = rest_words + re.sub(r"[^\w\s'-]", " ", last.upper()).split()
    else:
        words = _lead_titles(re.sub(r"[^\w\s'-]", " ", n.upper()).split())
    out = [" ".join(words)]
    if len(words) > 2:
        out.append(f"{words[0]} {words[-1]}")  # without middle names
    return [o for o in out if o]


def lev(a: str, b: str) -> int:
    """Levenshtein distance."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def strip_titles(name: str) -> str:
    return " ".join(_lead_titles(name.upper().split()))


def match_name(read: str, candidates: Iterable, titles: bool = True) -> tuple:
    """Return (status, name). status: confirmed | corrected | unchecked.

    `candidates` are groups of name variants for one officer/PSC/company (a plain string is a group of one).
    confirmed: the read name equals a variant (ignoring case, punctuation, a leading title).
    corrected: a near miss, returned as a SUGGESTION: 1 edit for names under 12 letters, 2 from 12 up, and
    clearly better than every other officer's name. Several close officers means unchecked.
    """
    groups = [[g] if isinstance(g, str) else list(g) for g in candidates]
    # Persons: compare letters only (a leading title is ignored). Companies: compare after dropping
    # LTD/LIMITED/PLC and "THE", so "ACME LTD." equals "ACME LIMITED".
    kf = (lambda x: _key(strip_titles(x))) if titles else (lambda x: _key(normalise_name(x)))
    rk = kf(read)
    if not rk:
        return "unchecked", read  # nothing but punctuation: never "confirmed" by an empty match
    for g in groups:
        if any(kf(v) == rk for v in g):
            return "confirmed", read
    if len(rk) < MIN_LETTERS:
        return "unchecked", read
    limit = 1 if len(rk) < 12 else MAX_EDITS
    scored = []
    for g in groups:  # best variant per officer, so one person's variants never count as a runner-up
        best = min(((lev(rk, kf(v)), v) for v in g if kf(v) and abs(len(kf(v)) - len(rk)) <= limit), default=None, key=lambda t: t[0])
        if best and best[0] <= limit:
            scored.append(best)
    scored.sort(key=lambda t: t[0])
    if not scored:
        return "unchecked", read
    if len(scored) > 1 and scored[1][0] <= scored[0][0] + 1:
        return "unchecked", read  # two plausible different officers: do not guess
    return "corrected", scored[0][1]


def officer_candidates(client, number: str) -> dict:
    """{'people': [variants], 'companies': [names]} from officers and PSCs (current and former)."""
    people, companies = [], []
    for fetch in (getattr(client, "officers", None), getattr(client, "pscs", None)):
        if fetch is None:
            continue
        try:
            items = fetch(number)
        except Exception:  # an unavailable endpoint must not break a run
            continue
        for it in items:
            try:  # one odd record (wrong types, missing keys) must not discard the rest
                nm = (it.get("name") or "").strip()
                if not nm:
                    continue
                kind = (it.get("kind") or it.get("officer_role") or "").lower()
                if "corporate" in kind or "legal-person" in kind or "legal_person" in kind:
                    companies.append(nm)
                elif re.search(r"\b(LIMITED|LTD|PLC|LLP|LP|INC|LLC)\b", nm.upper()):
                    companies.append(nm)
                else:
                    people.append(person_variants(nm))
            except (AttributeError, TypeError):
                continue
    uniq = {tuple(g): g for g in people}  # officer and PSC records of one person collapse to one group
    return {"people": list(uniq.values()), "companies": companies}


_NUMERAL_LOOKALIKE = re.compile(r"(?<![A-Za-z0-9])([I1][IJLl1|!]{1,2})(?![A-Za-z0-9])")


def numeral_misread(name: str) -> Optional[str]:
    """OCR often reads the Roman numeral II or III as IJ, IL, I1, 1I and the like. Return the name with such a token replaced, or None.
    A token that is already II or III, or plain digits (11), is left alone."""
    def fix(m):
        t = m[1]
        return t if set(t) <= {"I"} or t.isdigit() else "I" * len(t)
    new = _NUMERAL_LOOKALIKE.sub(fix, name)
    return new if new != name else None


def clean_holdings(client, number: str, holdings: list, method: str, memo: Optional[dict] = None) -> list:
    """Return holdings with OCR names checked. Adds name_check; adds name_suggestion for a near miss. Names are never rewritten."""
    if method not in CHECKED_METHODS:
        return holdings
    memo = memo if memo is not None else {}
    hit = memo.get(number)
    if hit is None or time.time() - hit[0] > MEMO_TTL:
        hit = memo[number] = (time.time(), officer_candidates(client, number))
    cand, searches, out = hit[1], 0, []
    for h in holdings:
        h = dict(h)
        read, new, status = h["raw_name"], h["raw_name"], "unchecked"
        if h["entity_type"] == "individual":
            status, new = match_name(read, cand["people"])
        else:
            status, new = match_name(read, cand["companies"], titles=False)
            if status == "unchecked" and h["entity_type"] in ("company", "investment_vehicle") and searches < MAX_COMPANY_SEARCHES:
                searches += 1
                try:
                    titles = [x.get("title") or x.get("company_name", "") for x in client.search_companies(read, limit=5)]
                except Exception:
                    titles = []
                status, new = match_name(read, titles, titles=False)
        if status not in ("confirmed", "corrected") and h["entity_type"] != "individual":
            guess = numeral_misread(read)
            if guess:
                status, new = "corrected", guess
        h["name_check"] = {"confirmed": "confirmed", "corrected": "possible_misread"}.get(status, "unchecked")
        if status == "corrected" and new != read:
            h["name_suggestion"] = new
        out.append(h)
    return out
