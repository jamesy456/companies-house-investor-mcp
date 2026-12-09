"""Control register: PSC bands, statements, exemptions and the ownership chain. Imports only from .client."""
from __future__ import annotations

import re
from datetime import date
from typing import Optional

from .client import CompaniesHouseError, RequestBudget

OWNERSHIP_BANDS = ("25-to-50", "50-to-75", "75-to-100")
MAX_CHAIN_HOPS = 3
MAX_CONTROL_REQUESTS = 12
PSC_NOTE = ("From the PSC register, not a shareholder list: it shows only owners of 25% or more, "
            "as bands, never share counts.")
LISTED_EXEMPTION_KEYS = frozenset({
    "psc_exempt_as_trading_on_regulated_market", "psc_exempt_as_shares_admitted_on_market",
    "psc_exempt_as_trading_on_uk_regulated_market", "psc_exempt_as_trading_on_eu_regulated_market",
    "disclosure_transparency_rules_chapter_five_applies"})
_MAJORITY = ("50-to-75", "75-to-100")
_UK_RE = re.compile(r"(?i)companies house|england|wales|scotland|northern ireland|united kingdom|\buk\b|great britain")
_STATEMENT_TEXT = {
    "psc-exists-but-not-identified": "A person with significant control exists but has not been identified",
    "psc-details-not-confirmed": "The company has not yet confirmed the details of its person with significant control",
    "psc-contacted-but-no-response": "The company contacted a possible person with significant control but got no response",
    "restrictions-notice-issued-to-psc": "A restrictions notice has been issued to a person with significant control",
    "no-individual-or-entity-with-signficant-control": "The company has no individual or entity with significant control",
    "no-individual-or-entity-with-significant-control": "The company has no individual or entity with significant control",
    "steps-to-find-psc-not-yet-completed": "The company has not yet completed steps to find its person with significant control",
    "psc-exempt-as-trading-on-regulated-market": "Exempt from PSC rules: shares traded on a regulated market",
    "psc-exempt-as-shares-admitted-on-market": "Exempt from PSC rules: shares admitted to trading on a market",
}
_NUM_BAND = re.compile(r"(\d+)-to-(\d+)-percent")


def _list(v) -> list:
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def _band(natures, prefix: str) -> Optional[str]:
    best, rank = None, -1
    for n in _list(natures):
        if not n.startswith(prefix):
            continue
        rest = n[len(prefix):]
        m = _NUM_BAND.match(rest)
        if m and f"{m.group(1)}-to-{m.group(2)}" in OWNERSHIP_BANDS:
            b = f"{m.group(1)}-to-{m.group(2)}"
            r = OWNERSHIP_BANDS.index(b) + 1
        elif rest.startswith("more-than-25-percent"):
            b, r = "25-plus", 1
        else:
            continue
        if r > rank:
            best, rank = b, r
    return best


def ownership_band(natures: list) -> Optional[str]:
    return _band(natures, "ownership-of-shares-")


def voting_band(natures: list) -> Optional[str]:
    return _band(natures, "voting-rights-")


def psc_kind(kind_raw: str) -> str:
    k = kind_raw if isinstance(kind_raw, str) else ""
    for sub, name in (("individual", "individual"), ("corporate-entity", "corporate"),
                      ("legal-person", "legal_person"), ("super-secure", "super_secure")):
        if sub in k:
            return name
    return "other"


def _ident(item: dict) -> dict:
    i = item.get("identification")
    return i if isinstance(i, dict) else {}


def summarise_psc(item: dict, include_individuals: bool) -> dict:
    kind_raw = item.get("kind") if isinstance(item.get("kind"), str) else ""
    kind = psc_kind(kind_raw)
    nat = _list(item.get("natures_of_control"))
    ident = _ident(item)
    name = item.get("name") if isinstance(item.get("name"), str) else None
    if kind == "individual" and not include_individuals:
        name = None

    def g(k):
        v = ident.get(k)
        return v if isinstance(v, str) and v.strip() else None
    sb, vb = ownership_band(nat), voting_band(nat)
    infl = any(n.startswith("significant-influence-or-control") for n in nat)
    basis = ("mixed" if sb and vb else "shares" if sb else "voting" if vb else "influence" if infl else "mixed" if nat else None)
    return {"name": name, "kind": kind, "kind_raw": kind_raw, "natures_of_control": nat, "basis": basis,
            "ownership_band": sb, "voting_band": vb,
            "appoints_directors": any(n.startswith("right-to-appoint-and-remove-directors") for n in nat),
            "significant_influence": any(n.startswith("significant-influence-or-control") for n in nat),
            "notified_on": item.get("notified_on"), "registration_number": g("registration_number"),
            "legal_form": g("legal_form"), "country_registered": g("country_registered"),
            "place_registered": g("place_registered")}


def active_pscs(items: list) -> tuple:
    act, ceased = [], 0
    for i in items or []:
        if not isinstance(i, dict):
            continue
        if i.get("ceased_on") or i.get("ceased") is True:
            ceased += 1
        else:
            act.append(i)
    return act, ceased


def psc_control_evidence(client, number: str, include_individuals: bool = False, budget=None) -> dict:
    out = {"entries": [], "individual_psc_count": 0, "complete": True, "error": None, "note": PSC_NOTE}
    try:
        r = client.psc_list(number, budget=budget) if budget is not None else client.psc_list(number)
    except CompaniesHouseError as e:
        out["error"], out["complete"] = str(e), False
        return out
    out["complete"] = r.get("complete", True) is not False
    act, _ = active_pscs(r.get("items", []))
    for i in act:
        s = summarise_psc(i, include_individuals)
        if s["kind"] == "individual":
            out["individual_psc_count"] += 1
        elif s["kind"] not in ("corporate", "legal_person"):
            continue
        if s["kind"] != "individual" and not (s["ownership_band"] or s["voting_band"]):
            continue
        out["entries"].append({"evidence": "psc_control", "kind": s["kind"], "name": s["name"],
                               "natures_of_control": s["natures_of_control"], "basis": s["basis"],
                               "share_band": s["ownership_band"], "voting_band": s["voting_band"],
                               "registration_number": s["registration_number"], "notified_on": s["notified_on"],
                               "source": "psc_register"})
    return out


def corporate_owners(client, number: str) -> dict:
    r = psc_control_evidence(client, number)
    owners = [{"name": e["name"], "kind": e["kind"], "natures_of_control": e["natures_of_control"],
               "ownership_band": e["share_band"], "voting_band": e["voting_band"], "basis": e["basis"],
               "notified_on": e["notified_on"], "registration_number": e["registration_number"]}
              for e in r["entries"] if e["kind"] in ("corporate", "legal_person")]
    return {"owners": owners, "individual_psc_count": r["individual_psc_count"], "source": "psc_register",
            "note": PSC_NOTE, "error": r["error"], "complete": r["complete"]}


def _parse_iso(v) -> Optional[date]:
    try:
        return date.fromisoformat(v[:10]) if isinstance(v, str) else None
    except ValueError:
        return None


def active_exemptions(ex: dict, today: date) -> tuple:
    """(active keys, historical keys). A period is active if exempt_from <= today and exempt_to is missing or >= today.
    No items/periods at all => active (cannot say otherwise)."""
    active, hist = [], []
    for k, v in (ex or {}).items():
        if v is None:
            continue
        periods = v.get("items") if isinstance(v, dict) else None
        periods = [p for p in periods if isinstance(p, dict)] if isinstance(periods, list) else []
        if not periods:
            active.append(k)
            continue
        on = False
        for p in periods:
            f, t = _parse_iso(p.get("exempt_from")), _parse_iso(p.get("exempt_to"))
            if (f is None or f <= today) and (t is None or t >= today):
                on = True
                break
        (active if on else hist).append(k)
    return active, hist


def _norm_number(n) -> str:
    s = "".join(str(n).split()).upper()
    return s.zfill(8) if s.isdigit() else s


def _statement_text(code: str) -> str:
    return _STATEMENT_TEXT.get(code) or code.replace("-", " ")


def _majority_corporates(act: list) -> list:
    out = []
    for i in act:
        s = summarise_psc(i, False)
        if s["kind"] in ("corporate", "legal_person") and (s["ownership_band"] in _MAJORITY or s["voting_band"] in _MAJORITY):
            out.append((i, s))
    return out


def _is_uk(item: dict, s: dict) -> bool:
    la = _ident(item).get("legal_authority")
    return any(isinstance(v, str) and _UK_RE.search(v) for v in (s["place_registered"], s["country_registered"], la))


def _entry(company, s, followed, reason, reg=None) -> dict:
    return {"company": company, "owner_name": s["name"], "owner_kind": s["kind"],
            "ownership_band": s["ownership_band"], "voting_band": s["voting_band"],
            "registration_number": reg if reg is not None else s["registration_number"],
            "country_registered": s["country_registered"], "followed": followed, "stop_reason": reason}


def _walk_chain(client, start: str, top_active: list, max_hops: int, budget: RequestBudget,
                top_reason: str = "no majority corporate owner") -> tuple:
    """Returns (chain, complete). budget caps every request including parent lookups."""
    chain: list = []
    complete = True
    visited = {_norm_number(start)}
    current, act, hops = _norm_number(start), top_active, 0
    while True:
        cands = _majority_corporates(act)
        if len(cands) != 1:
            chain.append({"company": current, "owner_name": None, "owner_kind": None, "ownership_band": None,
                          "voting_band": None, "registration_number": None, "country_registered": None,
                          "followed": False,
                          "stop_reason": top_reason if not chain else "no majority corporate owner"})
            return chain, complete
        item, s = cands[0]
        if not s["registration_number"]:
            chain.append(_entry(current, s, False, "owner has no UK registration number"))
            return chain, complete
        reg = _norm_number(s["registration_number"])
        if not _is_uk(item, s):
            chain.append(_entry(current, s, False, "owner registered outside the UK: cannot follow", reg))
            return chain, complete
        if reg in visited:
            chain.append(_entry(current, s, False, "loop", reg))
            return chain, complete
        if hops >= max_hops:
            chain.append(_entry(current, s, False, "max hops reached", reg))
            return chain, complete
        if budget.exhausted:
            chain.append(_entry(current, s, False, "request cap reached", reg))
            budget.unread.append(f"owner:{reg}")
            return chain, False
        visited.add(reg)
        try:
            r = client.psc_list(reg, budget=budget)
        except CompaniesHouseError as e:
            if e.status is None and budget.exhausted:
                reason = "request cap reached"
            elif e.status == 404:
                reason = "PSC register not available (404)"
            else:
                reason = f"PSC register error: HTTP {e.status}" if e.status else f"PSC register error: {str(e)[:80]}"
            if reason != "PSC register not available (404)":
                budget.unread.append(f"owner:{reg}")
                complete = False
            chain.append(_entry(current, s, False, reason, reg))
            return chain, complete
        if r.get("complete") is False:
            complete = False
            budget.unread.append(f"owner:{reg}")
            err = r.get("error")
            if budget.exhausted or getattr(err, "status", 0) is None and err is not None:
                chain.append(_entry(current, s, False, "request cap reached", reg))
                return chain, complete
        chain.append(_entry(current, s, True, None, reg))
        hops += 1
        current = reg
        act, _ = active_pscs(r.get("items", []))


def control_register(client, number: str, include_individuals: bool = False, max_hops: int = MAX_CHAIN_HOPS) -> dict:
    start = client.request_count
    budget = RequestBudget(MAX_CONTROL_REQUESTS)
    used = lambda: client.request_count - start  # noqa: E731
    notes: list = []
    complete = True
    top_reason = "no majority corporate owner"
    try:
        r = client.psc_list(number, budget=budget)
        items = r.get("items", [])
        if r.get("complete") is False:
            complete = False
            budget.unread.append("psc_list")
            notes.append("PSC list incomplete: not every person with significant control was read")
    except CompaniesHouseError as e:
        if e.status != 404:
            raise
        items = []
        notes.append("PSC register not available (404)")
        top_reason = "PSC register not available (404)"
    act, ceased = active_pscs(items)
    active = [summarise_psc(i, include_individuals) for i in act]

    statements = []
    try:
        sr = client.psc_statements(number, budget=budget)
        st_items = sr.get("items", [])
        if sr.get("complete") is False:
            complete = False
            budget.unread.append("psc_statements")
            notes.append("PSC statements incomplete")
    except CompaniesHouseError as e:
        st_items = []
        complete = False
        budget.unread.append("psc_statements")
        notes.append(f"PSC statements not available: {str(e)[:80]}")
    for st in st_items:
        code = st.get("statement") if isinstance(st, dict) else None
        if not isinstance(code, str) or st.get("ceased_on"):
            continue
        statements.append({"statement": code, "notified_on": st.get("notified_on"), "text": _statement_text(code)})

    try:
        ex = client.exemptions(number, budget=budget)
    except CompaniesHouseError as e:
        ex = {}
        complete = False
        budget.unread.append("exemptions")
        notes.append(f"exemptions not available: {str(e)[:80]}")
    ex_keys = [k for k, v in ex.items() if v is not None] if isinstance(ex, dict) else []
    ex_active, ex_hist = active_exemptions(ex if isinstance(ex, dict) else {}, date.today())
    listed = (any(k in LISTED_EXEMPTION_KEYS for k in ex_active)
              or any("exempt" in s["statement"] for s in statements))

    chain, chain_complete = _walk_chain(client, number, act, max_hops, budget, top_reason)
    if not chain_complete:
        complete = False
    owner = None
    for e in reversed(chain):
        if e["owner_name"] is not None:
            owner = {"name": e["owner_name"], "kind": e["owner_kind"], "registration_number": e["registration_number"],
                     "country_registered": e["country_registered"], "ownership_band": e["ownership_band"],
                     "voting_band": e["voting_band"], "stop_reason": chain[-1]["stop_reason"]}
            break
    for s in active:
        if s["kind"] in ("corporate", "legal_person") and s["ownership_band"] == "75-to-100":
            notes.append(f"owned 75-100% by a company ({s['name']}, {s['registration_number']}): "
                         "investors, if any, sit in that company")
            break
    return {"company": number, "active": active, "active_count": len(active), "ceased_excluded": ceased,
            "statements": statements, "exemptions": ex_keys, "exemptions_active": ex_active,
            "exemptions_historical": ex_hist, "listed_exemption": listed,
            "ultimate_owner_chain": chain, "ultimate_owner": owner, "notes": notes,
            "budget": {"max": budget.max_requests, "used": budget.used, "exhausted": budget.exhausted},
            "unread": budget.unread, "complete": complete,
            "source": "Companies House PSC register", "requests_used": used()}
