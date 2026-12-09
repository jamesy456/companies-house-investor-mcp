"""Analysis on top of a rank_investors result: scorecard, peer-set quality, warm-intro lookup, run comparison, one-page summary.

Everything except `find_intros` is a pure function of the result dict, so it can be tested without the network.
"""
from __future__ import annotations

import datetime
import decimal
import re
from collections import Counter
from typing import Optional

from .client import CompaniesHouseError
from .normalise import LIMITED_PARTNERSHIP_FORM, nice_date, normalise_name

CH_COMPANY = "https://find-and-update.company-information.service.gov.uk/company/{n}"
_UPPER_TOKENS = {"LLP", "LP", "VCT", "EIS", "SEIS", "UK", "SARL", "PLC", "GP", "LLC", "II", "III", "IV", "VI", "VII", "VIII", "IX", "XI", "XII", "SPV", "PE", "VC", "AIV", "AFP", "EU", "USA", "NV", "BV", "AG", "SA"}
_SUFFIX_WORDS = {"LIMITED", "LTD", "PLC", "LLP"}


_SMALL_WORDS = {"IN", "THE", "OF", "AND", "FOR", "ON"}


def pretty(name) -> str:
    """Readable form of a name filed in capitals ("CROWDCUBE LIMITED" -> "Crowdcube Limited"). Mixed-case names are left alone."""
    name = " ".join(str(name or "").split())
    if not name:
        return name
    if not name.isupper():
        w = name.split(" ")
        if len(w) > 1 and w[0].isupper() and w[0].rstrip(".") in ("MR", "MRS", "MS", "MISS", "DR") and not all(x.isupper() for x in w[1:]):
            w[0] = w[0].capitalize()  # "MR John Smith" -> "Mr John Smith"
        return " ".join(w)
    out = []
    for pos, w in enumerate(name.split(" ")):
        bare = w.strip("().,&'")
        letters = re.sub(r"[^A-Za-z]", "", bare)
        if bare == "ST":
            out.append(w.replace("ST", "St"))
        elif bare == "LTD":
            out.append(w.replace("LTD", "Ltd"))
        elif bare in _UPPER_TOKENS or (any(ch.isdigit() for ch in bare) and letters) or (0 < len(letters) <= 5 and not re.search(r"[AEIOUYaeiouy]", letters)):
            out.append(re.sub(r"(?<!\w)(\d+)I(?!\w)", r"\1i", w))  # 3I -> 3i; roman numerals, codes such as 1GT and short vowel-less acronyms (PCHL, GPGP) stay in capitals
        elif w == "&":
            out.append(w)
        elif pos > 0 and w in _SMALL_WORDS:
            out.append(w.lower())  # Rubies in the Rubble
        else:
            t = re.sub(r"(^|[-(/])([A-Za-z])", lambda m: m[1] + m[2].upper(), w.lower()) if w.lower() != w.upper() else w
            t = re.sub(r"^(\W*)Mc([a-z]{3,})", lambda m: m[1] + "Mc" + m[2].capitalize(), t)  # McDonald
            t = re.sub(r"^(\W*)([OD])'([a-z]{3,})", lambda m: m[1] + m[2] + "'" + m[3].capitalize(), t)  # O'Brien
            out.append(t)
    if len(out) > 1 and out[0].rstrip(".") in ("MR", "MRS", "MS", "MISS", "DR"):
        out[0] = out[0].capitalize()
    return " ".join(out)


def short_company(name) -> str:
    """"CAWSTON PRESS LIMITED" -> "Cawston Press"; "PIP & NUT LTD." -> "Pip & Nut"."""
    words = pretty(name).split(" ")
    while len(words) > 1 and words[-1].strip(".,()").upper() in _SUFFIX_WORDS:
        words.pop()
    return " ".join(words).strip(" ,")


_PLATFORM = re.compile(r"\b(?:NOMINEE\w*|CUSTODIANS?\s+(?:NOMINEE\w*|SERVICES?)|CROWDCUBE|SEEDRS|CROWD\s?FUND\w*|ASSET\s?MATCH)\b", re.I)  # bare PLATFORM, CROWD and SYNDICATE match real investors, so they are not used
_TREASURY = re.compile(r"\bIN TREASURY\b|\bTREASURY SHARES\b", re.I)
KIND_INVESTOR, KIND_PLATFORM, KIND_TREASURY = "Investor", "Platform / nominee", "Own treasury shares"


def investor_kind(name: str) -> str:
    """Platforms and nominees hold on behalf of many small investors; treasury shares are the company's own. Neither is a target."""
    if _TREASURY.search(name or ""):
        return KIND_TREASURY
    return KIND_PLATFORM if _PLATFORM.search(name or "") else KIND_INVESTOR


TYPE_LABEL = {"investment_vehicle": "Investment vehicle", "company": "Company", "individual": "Individual", "trust": "Trust"}


def _peers(n) -> str:
    return f"{n} peer" if n == 1 else f"{n} peers"


def pct_round(p):
    """A percentage rounded once to 2 places, half up, as a float. Printed text and every comparison use this, so they cannot disagree at x.xx5."""
    if not _good_pct(p) or p < 0 or p > 1e6:
        return None  # the same values pct_text prints as blank
    try:
        return float(decimal.Decimal(repr(float(p))).quantize(decimal.Decimal("0.01"), decimal.ROUND_HALF_UP))
    except (decimal.InvalidOperation, OverflowError, ValueError, TypeError):
        try:
            return float(p) if float(p) == float(p) else None  # too large to round to 2 places: left as it is (not a valid percentage anyway)
        except (ValueError, TypeError, OverflowError):
            return None


def pct_text(p) -> str:
    """4.2 -> "4.20%"; anything that rounds to nothing -> "<0.01%"; unknown -> ""."""
    if not isinstance(p, (int, float)) or isinstance(p, bool) or p != p or p in (float("inf"), float("-inf")):
        return ""
    if p < 0 or p > 1e6:
        return ""  # not a percentage of shares
    if p != 0 and p >= 0.005:
        try:
            return f"{decimal.Decimal(repr(float(p))).quantize(decimal.Decimal('0.01'), decimal.ROUND_HALF_UP)}%"
        except decimal.InvalidOperation:
            return f"{float(p):.4g}%"
    return "0.00%" if p == 0 else "<0.01%"  # round once, half up, from the value itself


def showing_note(res: dict, cli: bool = False) -> str:
    """"Showing 25 of 29 investors ...", or "" when the whole list is shown."""
    total, shown = res.get("investors_total"), len(res.get("investors") or [])
    if not isinstance(total, int) or total <= shown:
        return ""
    top = (res.get("flags") or {}).get("top")
    extra = res.get("investors_extra") or 0
    return f"Showing {shown} of {total} investors (top {top}" + (f", plus {extra} added so that every peer with a list keeps its 3 biggest holders" if extra else "") + "). " + ("Use --top to show more." if cli else "Ask for a larger top number to show more.")


def price_text(p) -> str:
    """£0.52, but £0.523 when two decimals would hide part of the price the value was computed from (up to 4 decimals)."""
    t = f"{float(p):.4f}".rstrip("0")
    t = t + "0" * (2 - len(t.split(".")[1])) if "." in t else t + ".00"
    return "£" + t


def band(pct) -> str:
    if pct is None:
        return "Unknown"
    return "Under 1%" if pct < 1 else "1% to 5%" if pct < 5 else "5% to 20%" if pct < 20 else "Over 20%"


FAMILY_RULE = ("Fund families are a best-effort match on names only. Funds are grouped when they are investment vehicles whose names start with the same code that contains a digit (such as TSG7) "
               "or the same first two words (such as Highland Europe), and each name also looks like a fund (fund, LP, a Roman numeral or number, series, VCT). People, platforms and ordinary companies are never grouped. "
               "Some real families will be missed and a few matches may be wrong, so check it. Every fund stays listed on its own row.")
_FAMILY_WEAK_FIRST = {"THE", "NEW", "FIRST", "UK", "GLOBAL", "INTERNATIONAL", "CAPITAL", "EUROPEAN", "EUROPE", "BRITISH", "GREAT", "GENERAL", "NORTH", "SOUTH", "EAST", "WEST", "MR", "MRS", "MS", "DR"}
_FUND_SIGNAL = {"FUND", "FUNDS", "LP", "SCSP", "VCT", "VCTS", "EIS", "SICAV", "PCC", "AIV", "SERIES", "SPV", "CIV"}
_ROMAN_TOKEN = re.compile(r"^(?:II|III|IV|V|VI|VII|VIII|IX|X|XI|XII|XIII|XIV|XV|XVI|XVII|XVIII|XIX|XX)$")
_NAME_SUFFIX = {"LIMITED", "LTD", "PLC"}
_NUMBER_NOT_FUND = {"HOLDINGS", "HOLDING", "PROPERTIES", "PROPERTY", "SERVICES", "GROUP", "LIMITED", "LTD", "PLC", "COMPANY", "INVESTMENTS", "INVESTMENT", "MANAGEMENT", "PARTNERS", "TRUST", "CAPITAL PARTNERS"}


def _fund_tokens(name) -> list:
    up = re.sub(r"(?<=\b\w)\.(?=\w\b|\s|$)", "", str(name or "").upper()).replace(".", "").replace("'", "").replace("\u2019", "")  # O'Neill is one word
    return [w for w in re.sub(r"[^A-Z0-9 ]", " ", up).split() if w]


def fund_signal(name) -> bool:
    """True when the name itself looks like a fund: fund, LP, series, VCT, or a Roman numeral that does not follow a company word (Holdings II is not a fund). A plain number is not a signal."""
    toks = _fund_tokens(name)
    return bool(set(toks) & _FUND_SIGNAL or LIMITED_PARTNERSHIP_FORM.search(" ".join(toks)) or any(_ROMAN_TOKEN.match(w) and toks[i - 1] not in _NUMBER_NOT_FUND for i, w in enumerate(toks) if i >= 1))


def family_key(name) -> Optional[str]:
    """The name prefix two funds must share to be one family, or None. The name must also look like a fund."""
    w = _fund_tokens(name)
    if not w or w[0] in _FAMILY_WEAK_FIRST or (len(w[0]) < 3 and not (len(w[0]) == 2 and any(c.isdigit() for c in w[0]) and any(c.isalpha() for c in w[0]))) or w[0].isdigit() or not fund_signal(name):
        return None
    if any(c.isdigit() for c in w[0]) and any(c.isalpha() for c in w[0]):
        return w[0]
    body = [x for x in w if x not in _NAME_SUFFIX]
    if len(body) >= 2 and len(body[0]) >= 4 and body[0].isalpha() and ((body[1] in ("LP", "LLP") and "GENERAL" in body) or (re.fullmatch(r"(I{1,3}|IV|VI{0,3}|IX|X{1,3}|XI{0,3}|\d{1,2})", body[1]) and (len(body) == 2 or body[2] in ("LP", "LLP")))):
        return body[0]  # a one-word stem with a fund number or LP, such as Seedcamp IV LP, Seedcamp V LP and the general partner Seedcamp LLP
    if len(body) >= 3 and body[1].isalpha() and len(body[1]) >= 3:
        return f"{body[0]} {body[1]}"
    return None


def fund_families(investors: list) -> list:
    """Group related funds. Members stay listed; the family adds a total. Heuristic on names only, investment vehicles with a fund-like name."""
    groups = {}
    for inv in investors:
        if inv.get("type") != "investment_vehicle" or investor_kind(inv.get("investor", "")) != KIND_INVESTOR:
            continue
        k = family_key(inv.get("investor") or inv.get("normalised"))
        if k:
            groups.setdefault(k, []).append(inv)
    out = []
    for k, ms in groups.items():
        if len(ms) < 2:
            continue
        hs = [h for m in ms for h in m.get("holdings", [])]
        pcts = [h["percent_of_shares"] for h in hs if isinstance(h.get("percent_of_shares"), (int, float))]
        total = round(sum(pcts), 6) if pcts else None
        out.append({"family": pretty(k), "key": k, "members": [m["investor"] for m in ms], "member_keys": [m.get("normalised") or m["investor"] for m in ms], "member_count": len(ms),
                    "companies": sorted({h.get("company", "") for h in hs}), "combined_pct": total, "unknown_stakes": len(hs) - len(pcts), "over_100": bool(total and total > 100)})
    return sorted(out, key=lambda f: (-f["member_count"], f["family"]))


# -- fit score (v0.6.0 step d) -----------------------------------------------------------------

FIT_HIGH, FIT_MEDIUM = 70, 40
FIT_RULE = ("Fit score (0 to 100) is a ranking aid, not a prediction. It adds points for: how many of your peers the investor holds (3 or more 40, two 25, one 10); "
            "how recent its latest filing is (within 12 months 20, 24 months 12, 36 months 5); its largest stake (1% to 25% scores 20, over 25% up to 50% 12, under 1% 8, unknown 5, and over 50% scores 0 because a holder that big usually looks like a parent company, not an investor); "
            "and whether a peer it holds issued shares for a price or for non-cash reasons in the last 365 days (20 when the filing was opened, 10 when only its filing date is known, 0 for face-value issues that look like option exercises; only when share prices were read, otherwise the score is out of 80). "
            "The weights are the author's judgement, not learned from deal outcomes, and a peer's share issue does not show the investor took part. "
            "The score is scaled to 100 either way, so compare scores only within one run: a run with share prices and a run without use different bases. "
            "An investor with no holdings, or only one peer, is capped at Medium, because one holding is too little to call a strong fit. "
            "People, platforms, nominees and treasury shares are not scored. High is 70 or more, Medium 40 to 69, Low below 40.")


def _good_pct(p) -> bool:
    return isinstance(p, (int, float)) and not isinstance(p, bool) and p == p and p not in (float("inf"), float("-inf"))


def fit_score(sc: dict, res: dict, active_peers: Optional[set], date_only_peers: Optional[set] = None) -> dict:
    """{"score": int|None, "label": str, "why": str} for one scorecard entry. Every point comes from a field in the run; nothing is assumed."""
    if sc["kind"] != KIND_INVESTOR or sc["type"] == "individual":
        return {"score": None, "label": "", "why": "Not scored (person, platform, nominee or treasury shares)", "capped": False}
    n = sc["peers_held"] if isinstance(sc["peers_held"], int) and not isinstance(sc["peers_held"], bool) else 0
    if n <= 0:
        return {"score": None, "label": "", "why": "Not scored (no holdings)", "capped": False}
    breadth = 40 if n >= 3 else 25 if n == 2 else 10
    parts = [f"{n} peer{'s' if n != 1 else ''} held: {breadth} of 40"]
    got, top = breadth, 40
    months = _months_between(sc["last_filing"], res) if sc.get("last_filing") and res.get("generated") else None
    rec = 0 if months is None else 20 if months <= 12 else 12 if months <= 24 else 5 if months <= 36 else 0
    parts.append(("latest filing date unknown" if months is None else f"latest filing {months} months ago") + f": {rec} of 20")
    got, top = got + rec, top + 20
    raw = sc.get("largest_pct")
    p = pct_round(raw) if _good_pct(raw) else None  # compared on the value as printed (half up)
    stake = 5 if p is None else 8 if p < 1 else 20 if p <= 25 else 12 if p <= 50 else 0
    parts.append(("largest stake unknown" if p is None else f"largest stake {pct_text(raw)}") + f": {stake} of 20")
    got, top = got + stake, top + 20
    if active_peers is None:
        parts.append("peer share issues not read (no share prices), so out of 80")
    else:
        held = [h.get("number") for h in sc.get("_holdings", [])]
        opened = any(n in active_peers for n in held)
        dated = not opened and any(n in (date_only_peers or ()) for n in held)
        act = 20 if opened else 10 if dated else 0
        parts.append(("a peer they hold issued shares in the last 365 days" + (" (from the filing date only, the filing was not opened, so half marks)" if dated else "") if act
                      else "no peer they hold issued shares in the last 365 days") + f": {act} of 20")
        got, top = got + act, top + 20
    score = round(100 * got / top)
    capped = score >= FIT_HIGH and n < 2
    if capped:
        parts.append("capped at Medium because only 1 peer")
    return {"score": score, "label": "High" if score >= FIT_HIGH and not capped else "Medium" if score >= FIT_MEDIUM else "Low", "why": "; ".join(parts), "capped": capped}


def scorecard(res: dict) -> list:
    """One entry per ranked investor: breadth, size and recency of what they hold."""
    with_list = res.get("peers_with_shareholder_list") or 0
    out, target = [], 0
    fam_of = {k: f["family"] for f in res.get("fund_families") or [] for k in f["member_keys"]}
    fam_size = {f["family"]: f["member_count"] for f in res.get("fund_families") or []}
    shown_rank = 0
    ra = recent_activity(res)
    active = {i["number"] for i in ra["items"] if i["readable"] and i["kind"] in (K_PRICED, K_NONCASH)} if ra is not None else None  # a face-value issue (likely an option exercise) scores nothing
    date_only = {i["number"] for i in ra["items"] if not i["readable"] and i.get("date")} if ra is not None else None  # a dated filing that was listed but not opened
    for rank, inv in enumerate(res.get("investors", []), 1):
        hs = inv.get("holdings", [])
        pcts = [h["percent_of_shares"] for h in hs if _good_pct(h.get("percent_of_shares"))]
        largest = max((h for h in hs if _good_pct(h.get("percent_of_shares"))), key=lambda h: h["percent_of_shares"], default=None)
        values = [h["indicative_value_gbp"] for h in hs if isinstance(h.get("indicative_value_gbp"), (int, float))]
        kind = investor_kind(inv.get("investor", ""))
        is_target = kind == KIND_INVESTOR and inv.get("type") != "individual"  # people are not in the Top list, so they take no number in it
        if is_target:
            target += 1
        if kind == KIND_INVESTOR:
            shown_rank += 1  # the number on the Investors tab: people count, platforms do not
        n = inv.get("companies_held") or len(hs)
        fam = fam_of.get(inv.get("normalised") or inv.get("investor"))
        out.append({"family": fam, "family_size": fam_size.get(fam), "rank": rank, "target_rank": target if is_target else None, "display_rank": shown_rank if kind == KIND_INVESTOR else None, "investor": inv.get("investor", ""), "kind": kind,
                    "type": inv.get("type", ""), "peers_held": n, "peers_with_list": with_list,
                    "companies": [h.get("company", "") for h in hs], "combined_pct": round(sum(pcts), 6) if pcts else None,
                    "known_stakes": len(pcts), "largest_company": largest.get("company") if largest else None,
                    "largest_pct": largest["percent_of_shares"] if largest else None, "band": band(largest["percent_of_shares"] if largest else None),
                    "last_filing": max((h.get("filed") or "" for h in hs), default="") or None,
                    "signal": "Strong (3+ peers)" if n >= 3 else "Moderate (2 peers)" if n == 2 else "Single peer",
                    "indicative_value_gbp": round(sum(values)) if values and len(values) == len(hs) else None,  # a sum over only some holdings would mislead
                    "values_known": len(values),
                    "ocr_holdings": sum(1 for h in hs if h.get("method") == "ocr" and h.get("name_check") != "confirmed"),  # a name that matches the register needs no warning
                    "late_round": sum(1 for h in hs if "well after the shareholder list" in str(h.get("price_basis") or "")), "holdings": len(hs)})
        out[-1].update({"_holdings": hs})
        fs = fit_score(out[-1], res, active, date_only)
        out[-1].pop("_holdings")
        out[-1].update({"fit_score": fs["score"], "fit_label": fs["label"], "fit_why": fs["why"], "fit_capped": fs.get("capped", False)})
    return out


_HIGH_ACCOUNTS = {"dormant": "files dormant accounts"}


def peer_quality(res: dict) -> list:
    """Flag peers that are likely too big, too different, unusable or possibly the wrong company. Flags are prompts to check, not verdicts."""
    profiles = res.get("peer_profiles") or {}
    no_list = {p.get("company") for p in res.get("peers_without_list", [])}
    dup = {d.get("company"): d.get("same_as") for d in res.get("peers_same_list") or []}
    notes = res.get("list_notes") or {}
    sole = {h.get("number"): h for h in res.get("sole_holders") or []}
    def divisions(num):  # first two digits of a SIC code: 10 food, 11 drinks, 46 wholesale, 47 retail ...
        return {str(s)[:2] for s in (profiles.get(num) or {}).get("sic_codes") or []}
    sic_count = Counter(d for p in res.get("peers", []) for d in divisions(p.get("number")))
    known_sic = sum(1 for p in res.get("peers", []) if (profiles.get(p.get("number")) or {}).get("sic_codes"))
    held = Counter(res["investors_by_peer"]) if isinstance(res.get("investors_by_peer"), dict) else Counter(h.get("number") for inv in res.get("investors", []) for h in inv.get("holdings", []))  # the full list, not the cut list
    year = _year(res)
    out = []
    for p in res.get("peers", []):
        n = p.get("number")
        prof = profiles.get(n) or {}
        flags, high = [], False
        status = prof.get("status")
        if status and status != "active":
            flags.append(f"company status is {status}")
            high = True
        if prof.get("type") == "plc":
            flags.append("public limited company, usually much larger than a young start-up")
            high = True
        acc = prof.get("accounts_type")
        if acc in _HIGH_ACCOUNTS:
            flags.append(_HIGH_ACCOUNTS[acc])
            high = True
        if acc == "group":
            flags.append("files group accounts, so it has subsidiaries and may be larger than a single start-up")
        if n in no_list:
            flags.append("no shareholder list found, so it adds nothing to the ranking")
        if n in notes:
            flags.append("shareholder list may be incomplete: " + str(notes[n]))
        filed = (res.get("list_filed") or {}).get(n)
        mb = _months_between(filed, res) if filed else None
        if mb is not None and mb >= 24:
            flags.append(f"shareholder list is {mb} months old (filed {nice_date(filed)}), so holders may have changed")
        if filed and not (year and mb is not None):
            flags.append("shareholder list date is unreadable or after the run date, so its age cannot be checked")
        if mb is not None and 18 <= mb < 24:
            flags.append(f"shareholder list is {mb} months old (filed {nice_date(filed)}), so holders may have changed")
        if n in sole:
            flags.append(f"its only listed shareholder is {pretty(sole[n].get('holder'))}, probably a group parent, so it is not counted as an investor")
        if p.get("match") == "approximate":
            flags.append("name search match was only approximate: confirm this is the company you meant")
        sics = prof.get("sic_codes") or []
        if known_sic >= 4 and sics and all(sic_count[d] == 1 for d in divisions(n)):
            flags.append("industry codes (" + ", ".join(sics) + ") are in a different industry division from every other peer")
        born = prof.get("created")
        bm = _months_between(born, res) if born else None  # whole months, so 2 years means 24 months and not a calendar-year difference
        if bm is not None:
            if bm >= 360:
                flags.append(f"incorporated {born[:4]}: a long-established business")
            elif bm < 24:
                flags.append(f"incorporated {born[:4]}: under 2 years old")
        verdict = "Probably too big or different" if high else "Check" if flags else "OK"
        if n in dup:  # not a problem with the peer: its list is already counted under another peer
            flags.append(f"same shareholder list as {dup[n]}, so it is counted once")
        out.append({"number": n, "name": p.get("name", ""), "has_list": n not in no_list, "same_list_as": dup.get(n), "partial": n in notes and n not in no_list, "investors_found": held.get(n, 0), "verdict": verdict, "flags": flags})
    return out


def _ym(v):
    """(year, month, day or None) when v starts with a real date YYYY-MM or YYYY-MM-DD (2026-02-31 and month 13 are not real), else None."""
    m = re.match(r"(\d{4})-(\d{2})(?:-(\d{2}))?(?!\d)", str(v or ""))
    if not m or not 1 <= int(m[1]) or not 1 <= int(m[2]) <= 12:
        return None
    if m[3]:
        try:
            datetime.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    return m


def _months_between(filed, res: dict) -> Optional[int]:
    """Whole months from a filing date to the run date, counting a month only once its day has come round.
    None when either date is missing or unreadable, or the filing is dated after the run: age is then unknown, not zero."""
    a = _ym(filed)
    b = _ym(res.get("generated"))
    if not (a and b):
        return None
    months = (int(b[1]) - int(a[1])) * 12 + int(b[2]) - int(a[2])
    if a[3] and b[3] and int(b[3]) < int(a[3]):
        import calendar
        last = calendar.monthrange(int(b[1]), int(b[2]))[1]
        if not (int(b[3]) == last and int(a[3]) > last):  # the last day of a shorter month counts as reaching the day (31 Jan to 29 Feb is a month)
            months -= 1  # the last month is not complete until the day of the month comes round again
    return months if months >= 0 else None


STALE_MONTHS = 18


def _year(res: dict) -> Optional[int]:
    m = re.match(r"(\d{4})", str(res.get("generated") or ""))
    return int(m[1]) if m else None


# -- warm intros ---------------------------------------------------------------------------

def _person_name(raw: str) -> str:
    """'SUMNER, Neil Peter' -> 'Neil Peter Sumner'."""
    raw = " ".join(str(raw or "").split())
    if "," in raw:
        sur, _, rest = raw.partition(",")
        raw = f"{rest.strip()} {sur.strip()}".strip()
    return pretty(raw) if raw.isupper() else " ".join(w if not w.isupper() or len(w) == 1 else w.capitalize() for w in raw.split(" "))


def find_intros(client, resolve, investors: list, top: int = 10, max_people: int = 6) -> list:
    """For the top investors that are companies, list the people currently named as officers at Companies House.

    These are public-register names for you to look up yourself; nothing is sent to anyone. Only a company whose name matches
    the investor exactly (ignoring Limited/Ltd and punctuation) is used. Individuals are never looked up.
    """
    out = []
    for inv in investors[:top]:
        name = inv.get("investor", "")
        entry = {"investor": name, "company": None, "number": None, "match": None, "people": [], "note": ""}
        out.append(entry)
        if inv.get("type") not in ("company", "investment_vehicle") or investor_kind(name) != KIND_INVESTOR:
            entry["note"] = "not looked up (individual, trust, platform or nominee)"
            continue
        try:
            c = resolve(name)
        except CompaniesHouseError:
            entry["note"] = "no Companies House company with this name (it may be a foreign or unregistered fund)"
            continue
        if c.get("match") not in ("exact", "close"):
            entry["note"] = "only an approximate name match in the register, not used"
            continue
        entry.update(company=c["name"], number=c["number"], match=c["match"])
        try:
            items = client.officers(c["number"])
        except CompaniesHouseError as e:
            entry["note"] = f"officers could not be read ({str(e)[:60]})"
            continue
        people = []
        for o in items:
            if not isinstance(o, dict) or o.get("resigned_on"):
                continue
            nm = o.get("name")
            if not isinstance(nm, str) or not nm.strip():
                continue
            people.append({"name": _person_name(nm), "role": str(o.get("officer_role") or "").replace("-", " "),
                           "appointed": o.get("appointed_on"), "corporate": "corporate" in str(o.get("officer_role") or "")})
        # Sort first and cut afterwards, so a long officer list never drops the people who matter most.
        people.sort(key=lambda p: (p["corporate"], p["role"] != "director", p["appointed"] or "9999", p["name"]))
        entry["people"] = people[:max_people]
        if len(people) > max_people:
            entry["note"] = f"showing {max_people} of {len(people)} current officers"
        if not people:
            entry["note"] = "no current officers listed"
    return out


# -- comparison with an earlier run ------------------------------------------------------------

def validate_previous(prev) -> list:
    if not isinstance(prev, dict) or not isinstance(prev.get("investors"), list):
        raise ValueError("not a ch-investors result (expected a JSON file saved with --save-json or --json)")
    return [i for i in prev["investors"] if isinstance(i, dict) and isinstance(i.get("investor"), str)]


def _coerce_previous(prev) -> dict:
    """A copy of an earlier run with only the shapes compare_runs reads, so a hand-edited file cannot crash it."""
    inv = []
    for i in validate_previous(prev):
        i = dict(i)
        if not isinstance(i.get("normalised"), str) or not i["normalised"]:
            i.pop("normalised", None)
        inv.append(i)
    peers = prev.get("peers")
    flags = prev.get("flags")
    return {"investors": inv,
            "peers": [p for p in peers if isinstance(p, dict)] if isinstance(peers, list) else [],
            "flags": flags if isinstance(flags, dict) else {}}


def compare_runs(prev, cur: dict) -> dict:
    """Match investors by normalised name. Returns {"investors": {normalised: status}, "gone": [...], "details": [...]}."""
    prev = _coerce_previous(prev)
    old = {}
    for i in prev["investors"]:
        old[i.get("normalised") or normalise_name(i["investor"])] = i
    status, details, seen = {}, [], set()
    for inv in cur.get("investors", []):
        key = inv.get("normalised") or normalise_name(inv.get("investor", ""))
        seen.add(key)
        o = old.get(key)
        now = inv.get("companies_held")
        if o is None:
            status[key] = "New"
            details.append({"investor": inv["investor"], "change": "New", "before": "", "now": _peers(now)})
            continue
        before = o.get("companies_held")
        if isinstance(before, int) and isinstance(now, int) and now != before:
            status[key] = "More peers" if now > before else "Fewer peers"
            details.append({"investor": inv["investor"], "change": status[key], "before": _peers(before), "now": _peers(now)})
        else:
            status[key] = "Same"
    capped = isinstance((cur.get("flags") or {}).get("top"), int) and len(cur.get("investors", [])) >= cur["flags"]["top"]
    gone_label = "Not in this run's top list" if capped else "Not in this run"
    gone = [{"investor": i["investor"], "change": gone_label, "before": _peers(i.get('companies_held', '?')), "now": ""}
            for k, i in old.items() if k not in seen]
    now_peers = {p.get("number") for p in cur.get("peers", []) if isinstance(p, dict)}
    was_peers = {p.get("number") for p in prev["peers"] if isinstance(p, dict)}
    out = {"investors": status, "gone": gone, "details": details + gone,
           "counts": dict(Counter(status.values())) | {gone_label: len(gone)}}
    if not was_peers:
        out["note"] = "the earlier run did not record its peer list, so 'New' and 'Not in this run' may only reflect a different peer set"
    elif now_peers != was_peers:
        out["note"] = (f"peer sets differ: {len(now_peers & was_peers)} shared, {len(now_peers - was_peers)} only in this run, "
                       f"{len(was_peers - now_peers)} only in the earlier run, so 'New' and 'Not in this run' are partly caused by that")
    flags_now, flags_then = cur.get("flags") or {}, prev["flags"]
    diff = sorted(k for k in set(flags_now) | set(flags_then) if flags_now.get(k) != flags_then.get(k))
    if diff and flags_then:
        out["note"] = (out.get("note", "") + "; " if out.get("note") else "") + "options differ: " + ", ".join(diff)
    return out


# -- changes since the last run ----------------------------------------------------------------

def _dict(x) -> dict:
    return x if isinstance(x, dict) else {}


def _latest_issue(res: dict, num) -> Optional[dict]:
    lt = _dict(_dict(_dict(res.get("share_issues")).get(num)).get("latest"))
    return lt if isinstance(lt.get("date"), str) else None


def _num_set(res: dict) -> set:
    return {p["number"] for p in _list(res.get("peers")) if isinstance(p, dict) and isinstance(p.get("number"), str) and p["number"]}


def _held(inv) -> dict:
    """{company number: short name} for the peers an investor holds, from the holdings a run saved (empty when not saved)."""
    out = {}
    for h in _list(_dict(inv).get("holdings")):
        if isinstance(h, dict) and isinstance(h.get("number"), str) and h["number"]:
            out[h["number"]] = short_company(h.get("company") or h["number"])
    return out


def _names_text(d: dict) -> str:
    return ", ".join(sorted(d.values()))


def changes_report(prev, cur: dict, comparison: Optional[dict] = None) -> dict:
    """What is new since an earlier run, and nothing else: investor moves, peers added or removed, peers whose company status changed,
    new share issues and newer shareholder lists. Reads only fields both runs saved; a field one run lacks is skipped, not guessed."""
    prev = prev if isinstance(prev, dict) else {}
    cmp_ = comparison if comparison is not None else compare_runs(prev, cur)
    items, warnings = [], []
    prev_inv = [i for i in _list(prev.get("investors")) if isinstance(i, dict) and isinstance(i.get("investor"), str)]
    cur_inv = [i for i in _list(cur.get("investors")) if isinstance(i, dict) and isinstance(i.get("investor"), str)]
    by_prev = {i["investor"]: i for i in prev_inv}
    by_cur = {i["investor"]: i for i in cur_inv}
    if not prev_inv:
        warnings.append("The earlier run has no investors, so investors cannot be compared and none are listed as New.")
    elif not cur_inv:
        warnings.append("This run has no investors, so investors cannot be compared and none are listed as gone.")
    else:
        for d in cmp_.get("details", []):
            was, now = _held(by_prev.get(d["investor"])), _held(by_cur.get(d["investor"]))
            if d["change"] == "New":
                detail = f"in {_names_text(now)}" if now else f"in {d['now']}"
            elif d["change"].startswith("Not in this run"):
                detail = f"was in {_names_text(was)}" if was else f"was in {d['before']}"
            else:
                detail = f"{d['before']} to {d['now']}"
                if now and was:
                    added, dropped = {k: v for k, v in now.items() if k not in was}, {k: v for k, v in was.items() if k not in now}
                    if added:
                        detail += f"; now also in {_names_text(added)}"
                    if dropped:
                        detail += f"; no longer in {_names_text(dropped)}"
            items.append({"type": "Investor", "subject": d["investor"], "change": d["change"], "detail": detail})
    names = {p.get("number"): p.get("name") for p in list(_list(prev.get("peers"))) + list(_list(cur.get("peers"))) if isinstance(p, dict)}
    pnow, pthen = _num_set(cur), _num_set(prev)
    if pthen:
        items += [{"type": "Peer", "subject": short_company(names.get(n, n)), "change": "Added to the peer set", "detail": ""} for n in sorted(pnow - pthen)]
        items += [{"type": "Peer", "subject": short_company(names.get(n, n)), "change": "No longer in the peer set", "detail": ""} for n in sorted(pthen - pnow)]
    if prev_inv and cur_inv:
        if not pthen:
            warnings.append("The earlier run did not record its peer list, so some New and Not in this run investors may only differ because the peer lists differ.")
        elif pnow != pthen:
            warnings.append(f"The two runs used different peer lists ({len(pnow & pthen)} in both, {len(pnow - pthen)} added, {len(pthen - pnow)} removed), so some New investors may only be new because of that.")
    flags_now, flags_then = _dict(cur.get("flags")), _dict(prev.get("flags"))
    diff = sorted(k for k in set(flags_now) | set(flags_then) if flags_now.get(k) != flags_then.get(k))
    if diff and flags_then:
        warnings.append("The two runs used different options (" + _human(", ".join(diff)) + "), so the results are not fully comparable.")
    for n in sorted(pnow & pthen):
        a, b = _dict(_dict(prev.get("peer_profiles")).get(n)).get("status"), _dict(_dict(cur.get("peer_profiles")).get(n)).get("status")
        if isinstance(a, str) and isinstance(b, str) and a != b:
            items.append({"type": "Peer", "subject": short_company(names.get(n, n)), "change": "Company status changed", "detail": f"{a} to {b}"})
    prev_issues = _dict(prev.get("share_issues"))
    if isinstance(cur.get("share_issues"), dict) and not prev_issues:
        warnings.append("The earlier run did not read share issues (it was run without --share-prices), so new share issues cannot be listed.")
    for n in sorted(pnow & pthen):
        if n not in prev_issues:
            continue  # the earlier run has no entry for this peer (read failed or skipped): an old issue must not look new
        a, b = _latest_issue(prev, n), _latest_issue(cur, n)
        if b and (a is None or b["date"] > a["date"]):
            cash = b.get("cash_total_gbp")
            items.append({"type": "Share issue", "subject": short_company(names.get(n, n)), "change": "New share issue",
                          "detail": f"on {nice_date(b['date'])}" + (f", £{cash:,.0f} raised" if isinstance(cash, (int, float)) else "")})
    lf_then, lf_now = _dict(prev.get("list_filed")), _dict(cur.get("list_filed"))
    for n in sorted(pnow & pthen):
        a, b = lf_then.get(n), lf_now.get(n)
        if isinstance(a, str) and isinstance(b, str) and b > a:
            items.append({"type": "Shareholder list", "subject": short_company(names.get(n, n)), "change": "Newer shareholder list", "detail": f"filed {nice_date(b)} (earlier run: {nice_date(a)})"})
    return {"since": prev.get("generated") if isinstance(prev.get("generated"), str) else None, "items": items, "counts": dict(Counter(i["type"] for i in items)), "warnings": warnings}


def _list(x) -> list:
    return x if isinstance(x, list) else []


def changes_markdown(res: dict) -> str:
    """A changes-only report for a monthly re-run: nothing about investors or peers that did not change."""
    ch = res.get("changes")
    if ch is None:
        raise ValueError("no comparison in this run: give the earlier run with --compare")
    since = f" since {nice_date(ch['since'])}" if ch.get("since") else " since the earlier run"
    lines = [f"# Changes{since}", ""]
    if res.get("generated"):
        lines += [f"Run on {nice_date(res['generated'])}", ""]
    lines += ["Peers are the similar companies you listed. Investors are the shareholders found in them.", ""]
    for w in ch.get("warnings", []):
        lines += [f"**Read first:** {w}", ""]
    if not ch["items"]:
        lines.append("No changes since the earlier run." + (" Check the warnings above first." if ch.get("warnings") else ""))
    for t in ("Investor", "Peer", "Share issue", "Shareholder list"):
        its = [i for i in ch["items"] if i["type"] == t]
        if its:
            lines += ["", f"## {t}s ({len(its)})" if t != "Shareholder list" else f"## Shareholder lists ({len(its)})", ""]
            lines += [f"- {pretty(i['subject']) if t == 'Investor' else i['subject']}: {i['change']}" + (f" ({i['detail']})" if i["detail"] else "") for i in its]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)) + "\n"


def _human(note: str) -> str:
    for k, v in {"include_individuals": "individuals included", "include_trusts": "trusts included", "min_companies": "minimum peers held", "share_prices": "share prices",
                 "officers": "officers", "news": "funding news", "top": "number of investors kept"}.items():
        note = note.replace(k, v)
    return note


# -- recent activity (v0.6.0 step b) ----------------------------------------------------------

RECENT_DAYS = 365
K_PRICED = "Priced issue"
K_FACE = "Shares issued at face value, likely option exercise, so no price"
K_NONCASH = "No cash price (non-cash or bonus)"
K_UNOPENED = "Filing not read, so no shares or price"
K_BADDATE = "Could not read the issue date"
NEEDS_PRICES = "Not available: run with --share-prices to read share issues."


def _iso_date(x):
    try:
        return datetime.date.fromisoformat(str(x)[:10])
    except ValueError:
        return None


def _cached(res: dict, key: str):
    a = res.get("analysis")
    return a[key] if isinstance(a, dict) and key in a else False


def recent_activity(res: dict, days: int = RECENT_DAYS) -> Optional[dict]:
    """Peers with a share issue in the last 365 days, newest first (needs --share-prices). Every SH01 in the window is listed from the filing list;
    only the newest few are opened, so the others show a date but no shares or price. A filing does not say who bought, so this is company activity, not investor activity."""
    if days == RECENT_DAYS:
        c = _cached(res, "recent_activity")
        if c is not False:
            return c
    iss = res.get("share_issues")
    run = _iso_date(res.get("generated"))
    if not isinstance(iss, dict) or not iss or run is None:
        return None
    names = {p.get("number"): p.get("name") for p in _list(res.get("peers")) if isinstance(p, dict)}
    items, quiet, date_only = [], 0, 0
    inside = lambda d: d is not None and 0 <= (run - d).days <= days  # noqa: E731
    for num, d in iss.items():
        d = _dict(d)
        company = short_company(names.get(num, num))
        mine = []
        read_tx, read_dates, notx_dates = set(), set(), set()
        for r in _list(d.get("rounds")):
            r = _dict(r)
            if r.get("tx"):
                read_tx.add(r["tx"])
            elif r.get("date"):
                notx_dates.add(r["date"])  # an opened round with no transaction id can only be matched by its date
            when, filed = _iso_date(r.get("date")), _iso_date(r.get("filed"))
            if when is not None:
                read_dates.add(r.get("date"))
            if when is None:
                if inside(filed):
                    mine.append({"number": num, "company": company, "date": None, "filed": r.get("filed"), "shares": None, "price_gbp": None, "cash_total_gbp": None, "kind": K_BADDATE, "link": r.get("link"), "readable": False, "date_from_filing": False})
                continue
            if not inside(when):
                continue
            mixed = bool(r.get("mixed_prices") and r.get("by_class"))
            kind = K_FACE if r.get("at_nominal") else K_PRICED if r.get("price_gbp") else K_NONCASH
            mine.append({"number": num, "company": company, "date": r.get("date"), "filed": r.get("filed"), "shares": r.get("shares") or None, "price_gbp": None if mixed or r.get("at_nominal") else r.get("price_gbp"),
                         "cash_total_gbp": r.get("cash_total_gbp"), "kind": kind, "link": r.get("link"), "readable": True, "date_from_filing": True})
        if "recent_filings" in d:
            for f in _list(d.get("recent_filings")):
                f = _dict(f)
                if (f.get("tx") and f["tx"] in read_tx) or (f.get("date") and (f["date"] in notx_dates or (not f.get("tx") and f["date"] in read_dates))):  # by transaction; date only where an id is missing on either side
                    continue  # already listed from its opened filing
                fwhen, ffiled = _iso_date(f.get("date")), _iso_date(f.get("filed"))
                if fwhen is not None and not inside(fwhen):
                    continue  # old, or dated after the run: outside the 365 days
                if fwhen is None and not inside(ffiled):
                    continue  # no usable issue date and not filed in the window either
                mine.append({"number": num, "company": company, "date": f.get("date") if fwhen is not None else None, "filed": f.get("filed"), "shares": None, "price_gbp": None, "cash_total_gbp": None, "kind": K_UNOPENED,
                             "link": f.get("link"), "readable": False, "date_from_filing": fwhen is not None})
        else:  # an earlier saved run with no filing list: the single unread newer filing is all there is
            newer = d.get("unread_newer")
            if inside(_iso_date(newer)):
                mine.append({"number": num, "company": company, "date": None, "filed": newer, "shares": None, "price_gbp": None, "cash_total_gbp": None, "kind": K_UNOPENED, "link": d.get("unread_newer_link"), "readable": False, "date_from_filing": False})
        if not mine:
            quiet += 1
        elif not any(m["date_from_filing"] for m in mine):
            date_only += 1
        items += mine
    items.sort(key=lambda i: str(i["date"] or i["filed"]), reverse=True)
    return {"days": days, "items": items, "companies_active": len({i["number"] for i in items}), "companies_checked": len(iss), "companies_quiet": quiet, "companies_filed_date_only": date_only}


def recent_item_text(i: dict) -> str:
    bits = [i["kind"], f"issued {nice_date(i['date'])}" if i["date"] else f"filed {nice_date(i['filed'])}"]
    if i["shares"]:
        bits.append(f"{i['shares']:,} shares")
    if isinstance(i["cash_total_gbp"], (int, float)) and i["kind"] == K_PRICED:
        bits.append(f"£{i['cash_total_gbp']:,.0f} raised")
    return ", ".join(bits)


_ACTIVITY_ORDER = {K_PRICED: 0, K_NONCASH: 1, K_UNOPENED: 2, K_BADDATE: 3, K_FACE: 4}


def top_activity(ra: Optional[dict], res: dict, n: int = 5) -> list:
    """The n items to feature on the summary: priced issues first, then other readable ones, face-value issues and unread filings after,
    and peers flagged as probably too big or listed last. Newest first within each group. The full list stays on the Recent activity tab."""
    if not ra:
        return []
    big = {q["number"] for q in (res.get("analysis", {}).get("peer_quality") or peer_quality(res)) if q["verdict"] == "Probably too big or different"}
    ranked = sorted(ra["items"], key=lambda i: (i["number"] in big, _ACTIVITY_ORDER.get(i["kind"], 5), -int(re.sub(r"\D", "", str(i["date"] or i["filed"] or "0")) or 0)))
    return ranked[:n]


def recent_activity_markdown(ra: Optional[dict], res: Optional[dict] = None, top: Optional[int] = None, tabs: bool = True) -> list:
    head = ["", "## Recent activity (share issues in the last 365 days)", ""]
    if ra is None:
        return head + [NEEDS_PRICES] if res is not None and not res.get("share_issues") else []
    lines = list(head)
    if not ra["items"]:
        lines.append(f"None of the {ra['companies_checked']} peers read show a share issue in the last 365 days.")
    shown = ra["items"] if top is None else top_activity(ra, res or {}, top)
    for i in shown:
        lines.append(f"- {i['company']}: {recent_item_text(i)}")
    if tabs and top is not None and len(ra["items"]) > top:
        lines.append(f"- {len(ra['items']) - top} more on the Recent activity tab")
    if ra.get("companies_filed_date_only"):
        n = ra["companies_filed_date_only"]
        lines += ["", f"{n} peer{'s' if n != 1 else ''} counted from the filing date only, because the issue date could not be read."]
    lines += ["", "This is what the peers filed, not what any investor did: a filing does not say who bought. Only the newest few share-issue filings per company are opened, so older ones in the window show a date but no shares or price."]
    return lines


# -- co-investor map (v0.6.0 step c) ------------------------------------------------------------

CO_MIN_SHARED = 2
CO_MAX_PAIRS = 25
CO_MAX_POOL = 300


def _pct_map(inv) -> dict:
    return {h["number"]: h["percent_of_shares"] for h in _list(_dict(inv).get("holdings"))
            if isinstance(h, dict) and isinstance(h.get("number"), str) and _good_pct(h.get("percent_of_shares"))}


def co_investors(res: dict, min_shared: Optional[int] = None, max_pairs: int = CO_MAX_PAIRS) -> Optional[dict]:
    """Pairs of investors that both hold shares in at least `min_shared` of the same peers, from the shareholder lists already read.
    People, platforms, nominees and treasury shares are left out, and only the investors kept in the export are compared (at most CO_MAX_POOL).
    Two funds of one family are marked, since they are one manager. Ties on peers shared go to the pair with the bigger combined stake in those peers."""
    if min_shared is not None and (isinstance(min_shared, bool) or not isinstance(min_shared, int) or min_shared < 1):
        raise ValueError("min_shared must be a whole number of 1 or more")
    default = min_shared is None and max_pairs == CO_MAX_PAIRS
    if min_shared is None:
        min_shared = res.get("co_min_shared") if isinstance(res.get("co_min_shared"), int) and not isinstance(res.get("co_min_shared"), bool) and res["co_min_shared"] >= 1 else CO_MIN_SHARED
        c = _cached(res, "co_investors") if default else False
        if c is not False and (c is None or c.get("min_shared") == min_shared):
            return c
    invs = [i for i in _list(res.get("investors")) if isinstance(i, dict) and isinstance(i.get("investor"), str)]
    if not invs:
        return None
    fam_of = {k: f.get("family") for f in _list(res.get("fund_families")) if isinstance(f, dict) for k in _list(f.get("member_keys"))}
    pool = []
    for i in invs:
        if i.get("type") == "individual" or investor_kind(i["investor"]) != KIND_INVESTOR:
            continue
        held = _held(i)
        if held:
            pool.append((i, held, fam_of.get(i.get("normalised") or i["investor"]), _pct_map(i)))
    truncated = len(pool) > CO_MAX_POOL
    pool = pool[:CO_MAX_POOL]
    pairs = []
    for x in range(len(pool)):
        for y in range(x + 1, len(pool)):
            (a, ha, fa, pa), (b, hb, fb, pb) = pool[x], pool[y]
            if a["investor"] == b["investor"]:
                continue
            shared = {k: ha[k] for k in ha if k in hb}
            if len(shared) >= min_shared:
                vals = [pa[k] for k in shared if k in pa] + [pb[k] for k in shared if k in pb]
                pairs.append({"a": a["investor"], "b": b["investor"], "shared": len(shared), "peers": sorted(shared.values()), "same_family": bool(fa and fa == fb), "family": fa if fa and fa == fb else None,
                              "combined_pct": round(sum(vals), 6) if vals else None})
    pairs.sort(key=lambda p: (-p["shared"], p["same_family"], -(p["combined_pct"] or 0), pretty(p["a"]), pretty(p["b"])))
    return {"pairs": pairs[:max_pairs], "pairs_total": len(pairs), "investors_considered": len(pool), "min_shared": min_shared, "truncated": truncated, "investors_in_export": len(invs)}


def co_scope_note(co: dict) -> str:
    s = f"Only the {co['investors_considered']} company and fund investors kept in this export are compared (people, platforms and nominees are left out), not every shareholder of every peer."
    if co.get("truncated"):
        s += f" With more than {CO_MAX_POOL} investors only the first {CO_MAX_POOL} are compared."
    return s


def co_none_sentence(co: dict) -> str:
    return f"No two of the {co['investors_considered']} investors compared share {co['min_shared']} or more peers."


def co_investors_markdown(co: dict, top: int = 5, tabs: bool = True) -> list:
    lines = ["", "## Investors that hold the same peers (co-investor map)", ""]
    if not co["pairs"]:
        lines.append(co_none_sentence(co))
    other = [p for p in co["pairs"] if not p["same_family"]]
    fam = [p for p in co["pairs"] if p["same_family"]]
    for p in other[:top]:
        lines.append(f"- {pretty(p['a'])} and {pretty(p['b'])}: both hold {', '.join(p['peers'])} ({_peers(p['shared'])})")
    if tabs and len(other) > top:
        lines.append(f"- {len(other) - top} more pair{'s' if len(other) - top != 1 else ''} on the Co-investors tab")
    if tabs and co["pairs_total"] > len(co["pairs"]):
        lines.append(f"- The tab shows the top {len(co['pairs'])} of {co['pairs_total']} pairs")
    if fam:
        fams = sorted({p["family"] for p in fam})
        lines.append(f"- {len(fam)} more pair{'s' if len(fam) != 1 else ''} are funds of one family ({', '.join(fams)}), so one manager: left out here" + (", listed on the tab" if tabs else ""))
    lines += ["", co_scope_note(co), "", "Holding shares in the same companies does not mean two investors invested together or in the same round. It comes from shareholder lists dated at different times."]
    if co["min_shared"] == 1:
        lines += ["", "Pairs are shown at 1 shared peer, which is noisy: many funds sit in the same well known company. Use 2 or more for a tighter map."]
    return lines


# -- one-page summary -------------------------------------------------------------------------

def why_they_matter(sc: dict) -> str:
    if sc["kind"] == KIND_PLATFORM:
        return "Platform or nominee that holds for many small backers. Useful as a sign of crowdfunding, not a person to approach."
    if sc["kind"] == KIND_TREASURY:
        return "The company's own treasury shares, not an outside investor."
    bits = [f"Holds shares in {sc['peers_held']} of {sc['peers_with_list']} peers with a list" if sc["peers_with_list"] else f"Holds shares in {_peers(sc['peers_held'])}"]
    if sc["largest_pct"] is not None:
        bits.append(f"largest stake {pct_text(sc['largest_pct'])} in {short_company(sc['largest_company'])}")
    if sc["last_filing"]:
        bits.append(f"latest filing {nice_date(sc['last_filing'])}")
    text = ", ".join(bits) + "."
    if sc.get("family"):
        text += f" Same family as the other {sc['family']} fund in this export." if sc.get('family_size', 2) <= 2 else f" Same family as the other {sc.get('family_size', 2) - 1} {sc['family']} funds in this export."
    if isinstance(sc.get("largest_pct"), (int, float)) and sc["largest_pct"] > 30 and sc["largest_pct"] == sc["largest_pct"]:
        text += " Large holder (over 30% of a peer): it may be a founder or group company, not a financial investor."
    if sc.get("ocr_holdings"):
        text += " Name read from a scan, so check the spelling."
    return text


def fit_text(s: dict) -> str:
    """"Fit score 70 (Medium, capped because only 1 peer)." or "Fit score 85 (High)."; "" when not scored."""
    if s.get("fit_score") is None:
        return ""
    return f" Fit score {s['fit_score']} ({s['fit_label']}{', capped because only 1 peer' if s.get('fit_capped') else ''})."


def summary(res: dict, sc: Optional[list] = None, quality: Optional[list] = None) -> dict:
    """Structured one-page summary: headline numbers, top 10 investors to approach, things to check."""
    sc = sc if sc is not None else scorecard(res)
    quality = quality if quality is not None else peer_quality(res)
    targets = [s for s in sc if s["kind"] == KIND_INVESTOR and s["type"] != "individual"][:10]  # people are not cold-messaged, so they are not in the Top list
    facts = [("Peers analysed", res.get("peers_considered", 0)), ("Peers with a readable shareholder list", res.get("peers_with_shareholder_list", 0)),
             ("Investors in this export", f"{len(sc)} of {res['investors_total']}" if isinstance(res.get("investors_total"), int) and res["investors_total"] > len(sc) else len(sc)), ("Platforms, nominees, treasury shares", sum(1 for s in sc if s["kind"] != KIND_INVESTOR))]
    ra = recent_activity(res)
    if ra is not None:
        facts.append(("Peers issuing shares, 365 days", f"{ra['companies_active']} of {ra['companies_checked']}"))
    if isinstance(res.get("contacts"), list):
        from .contacts import _is_press, best_email
        bests = [best_email(c.get("emails")) for c in res["contacts"] if isinstance(c, dict)]
        withmail = sum(1 for b in bests if b and not _is_press(b["email"]))
        press_only = sum(1 for b in bests if b and _is_press(b["email"]))
        un0 = res.get("contacts_unmatched") or []
        if res["contacts"]:
            nr = sum(1 for c in res["contacts"] if isinstance(c, dict) and c.get("status") == "not read")
            facts.append(("Investors with a published email", f"{withmail} of the {len(res['contacts'])} investors you supplied contacts for had a published email" + (f" ({press_only} press only, not counted)" if press_only else "") + (f"; {nr} site{'s' if nr != 1 else ''} could not be read (refused automated access, or no answer)" if nr else "")))
        else:
            facts.append(("Investors with a published email", "No contacts matched any ranked investor" + (f" (names: {', '.join(pretty(str(x)) for x in un0[:5])})" if un0 else "")))
    if res.get("news_investors"):
        facts.append(("Investors named in news (unverified)", len(res["news_investors"])))
    raw = []

    def ck(group, text):
        raw.append((group, text))
    if res.get("message"):
        ck("P", res["message"])
    bad = [q for q in quality if q["verdict"] != "OK"]
    if bad:
        ck("P", f"{len(bad)} of {len(quality)} peers {'has' if len(bad) == 1 else 'have'} flags on the Peers tab (too big, different, unusable or a loose name match).")
    if bad:
        ck("P", "On the Peers tab, OK means nothing to check, Check means read the flags, and Probably too big or different means the company may not be a fair comparison (for example a large listed company or one that is not active).")
    odd = [(q["name"], (res.get("peer_profiles") or {}).get(q["number"], {}).get("status")) for q in quality]
    odd = [f"{short_company(n)} ({st})" for n, st in odd if st and st != "active"]
    if odd:
        ck("P", "Peers that are not active: " + ", ".join(odd) + ". Their shareholders may be out of date or the company may not be a useful comparison.")
    nototal = sorted({short_company(h.get("company", "")) for i in res.get("investors", []) for h in i.get("holdings", []) if h.get("percent_of_shares") is None})
    if nototal:
        ck("N", "No share total for " + ", ".join(nototal[:6]) + (" and more" if len(nototal) > 6 else "") + ", so their % stakes are blank and not in any sum.")
    if any(s["type"] == "individual" for s in sc):
        ck("I", "Individuals are in the ranking but not in the Top list. Do not cold-message private individuals (UK GDPR and PECR).")
    unres = res.get("unresolved_peers") or []
    if unres:
        ck("P", "Not analysed: " + "; ".join(f"{u.get('input')} ({u.get('error')})" for u in unres[:6]) + (" and more" if len(unres) > 6 else "") + ".")
    nolist = [q["name"] for q in quality if not q["has_list"]]
    if nolist:
        ck("P", f"No shareholder list for: {', '.join(short_company(n) for n in nolist[:6])}{' and more' if len(nolist) > 6 else ''}. Their investors are missing from the ranking.")
    if showing_note(res):
        ck("I", showing_note(res))
    dups = [f"{short_company(q['name'])} (same as {short_company(q['same_list_as'])})" for q in quality if q.get("same_list_as")]
    if dups:
        ck("P", "Peers sharing a list that is already counted: " + ", ".join(dups[:6]) + (" and more" if len(dups) > 6 else "") + ". Nothing is missing from the ranking.")
    fams = res.get("fund_families") or []
    if any(x.get("fit_score") is not None for x in sc):
        ck("R", FIT_RULE)
    scored = [x for x in sc if x.get("fit_score") is not None]
    if scored and all(x["peers_held"] == 1 for x in scored):
        ck("I", "Every investor here holds only one of your peers, so none can score above Medium and the fit scores say little. Add more peers to separate them.")
    if fams:
        ck("R", f"{len(fams)} fund {'family' if len(fams) == 1 else 'families'} found (" + ", ".join(f"{f['family']}: {f['member_count']} funds" for f in fams[:4]) + "). " + FAMILY_RULE)
    stale = [f"{short_company(q['name'])} ({nice_date(res['list_filed'][q['number']])})" for q in quality
             if q["has_list"] and (res.get("list_filed") or {}).get(q["number"]) and (_months_between(res["list_filed"][q["number"]], res) or 0) >= STALE_MONTHS]
    if stale:
        ck("P", f"The newest shareholder list is over {STALE_MONTHS} months old for: " + ", ".join(stale[:6]) + (" and more" if len(stale) > 6 else "") + ". Holders may have changed since.")
    partial = [short_company(q["name"]) for q in quality if q.get("partial")]
    if partial:
        ck("P", "Shareholder list may be incomplete or out of date for: " + ", ".join(partial[:6]) + (" and more" if len(partial) > 6 else "") + ". See the Peers tab for why.")
    sole = res.get("sole_holders") or []
    if sole:
        ck("P", "Only one shareholder listed (probably a group parent, so left out of the ranking): " + "; ".join(f"{pretty(h['holder'])} in {short_company(h['company'])}" for h in sole[:5]) + ".")
    maybe = res.get("hidden_maybe_companies_count", len(res.get("hidden_maybe_companies") or []))
    if maybe:
        ck("I", f"{maybe} holder{' was' if maybe == 1 else 's were'} left out as "
                f"{'an individual' if maybe == 1 else 'individuals'} because the name could not be confirmed as a company. "
                "Run with individuals included to see the names.")
    if isinstance(res.get("contacts"), list):
        un = res.get("contacts_unmatched") or []
        ck("I", "Contact details come from the websites you supplied for each investor, read by the contact finder: public pages only, suggestions, and nothing has been sent. "
                "A named email address is personal data (UK GDPR and PECR), so use it only for what the site publishes it for. The page match is automatic, so check each page before using it."
                + (f" {sum(int(c.get('dropped') or 0) for c in res['contacts'] if isinstance(c, dict))} supplied addresses were dropped as unusable." if any(isinstance(c, dict) and c.get('dropped') for c in res['contacts']) else "")
                + (f" {len(res.get('contacts_duplicates') or [])} duplicate supplied row{'s' if len(res.get('contacts_duplicates') or []) != 1 else ''} ignored, the first one was used: {', '.join(pretty(str(x)) for x in (res.get('contacts_duplicates') or [])[:5])}{' and more' if len(res.get('contacts_duplicates') or []) > 5 else ''}." if res.get("contacts_duplicates") else "")
                + (f" {len(un)} supplied name{'s' if len(un) != 1 else ''} matched no investor in this export and {'was' if len(un) == 1 else 'were'} left out: {', '.join(pretty(str(x)) for x in un[:5])}{' and more' if len(un) > 5 else ''}." if un else ""))
    if any(s["ocr_holdings"] for s in sc):
        ck("I", "Some names were read from scanned filings and can contain a misread letter. Check against the filing link.")
    ck("N", "Sum of stakes across peers adds an investor's % in each peer, so it can be over 100%. It is not a share of one company.")
    for c in res.get("caveats", []):
        ck("G", c)
    if any(s["values_known"] for s in sc):
        ck("N", "Indicative values are shares held times the latest investor-round issue price from a share-allotment filing. They are not what an investor paid and not a valuation.")
    titles = {"P": "Peers and shareholder lists", "I": "Investors and names", "N": "Numbers", "G": "Sources and limits", "R": "How the scores and groups work"}
    check_groups = [(titles[k], [t for g, t in raw if g == k]) for k in "PINGR" if any(g == k for g, _ in raw)]
    checks = [t for _, ts in check_groups for t in ts]
    return {"title": "Investor research summary", "facts": facts, "top": targets, "checks": checks, "check_groups": check_groups}


_TAB_PHRASES = [(" flags on the Peers tab (too big", " flags (listed under Peer flags above; too big"), ("On the Peers tab, OK means nothing to check, Check means", "Under Peer flags above, Check means"),
                (" See the Peers tab for why.", " The reasons are under Peer flags above.")]


def _no_tabs(text: str) -> str:
    for a, b in _TAB_PHRASES:
        text = text.replace(a, b)
    return text


def summary_markdown(res: dict, sm: Optional[dict] = None, tabs: bool = True) -> str:
    sm = sm or res.get("analysis", {}).get("summary") or summary(res)
    lines = [f"# {sm['title']}", ""]
    if res.get("generated"):
        lines += [f"Run on {res['generated']}", ""]
    lines += [f"- {k}: {v}" for k, v in sm["facts"]]
    lines += ["", "## Top investors to look at", ""]
    for s in sm["top"]:
        lines.append(f"{s['display_rank']}. **{pretty(s['investor'])}** ({TYPE_LABEL.get(s['type'], s['type'])}). {why_they_matter(s)}" + fit_text(s))
    if not sm["top"]:
        lines.append("None found.")
    fams = res.get("fund_families") or []
    if fams:
        lines += ["", "## Fund families (name match, best effort)", ""]
        for f in fams:
            tot = "total not known" if f["combined_pct"] is None else f"{pct_text(f['combined_pct'])} in total (adds the stakes in different peers" + (", over 100%" if f.get("over_100") else "") + ")"
            scans = {s["investor"] for s in (res.get("analysis", {}).get("scorecard") or scorecard(res)) if s.get("ocr_holdings")}
            lines.append(f"- {f['family']}: {f['member_count']} funds, {tot}. Funds: " + "; ".join(pretty(m) + (" (name read from a scan, check spelling)" if m in scans else "") for m in f["members"]) + ".")
    lines += recent_activity_markdown(recent_activity(res), res, top=5, tabs=tabs)
    co = co_investors(res)
    if co is not None:
        lines += co_investors_markdown(co, tabs=tabs)
    if not tabs:  # no workbook beside this file, so nothing here may point at a tab: say the flags in place
        flagged = [q for q in (res.get("analysis", {}).get("peer_quality") or peer_quality(res)) if q["verdict"] != "OK" and q["flags"]]
        if flagged:
            lines += ["", "## Peer flags", "", "Check means read the flags. Probably too big or different means the company may not be a fair comparison (for example a large listed company or one that is not active).", ""]
            lines += [f"- {short_company(q['name'])} ({q['verdict']}): " + "; ".join(q["flags"]) + "." for q in flagged]
    lines += ["", "## Check before relying on this"]
    for title, items in sm.get("check_groups") or [("", sm["checks"])]:
        lines += ["", f"### {title}", ""] if title else [""]
        lines += [f"- {c if tabs else _no_tabs(c)}" for c in items]
    return "\n".join(lines) + "\n"
