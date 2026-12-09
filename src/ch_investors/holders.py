"""Holder classification and the presentation layer for shareholder results. Pure: no I/O (the caller passes any search callable)."""
from __future__ import annotations

import re
from collections import Counter
from typing import Callable, Optional

from .normalise import AS_TRUSTEE_RE, LIMITED_PARTNERSHIP_FORM, classify, has_company_form, has_personal_title

CORPORATE = ("company", "fund")
TRADED_5PCT_NOTE = "only holders of 5% or more are listed"
_FILED_HOLDER_TYPES = {"company": "company", "investment_vehicle": "fund", "trust": "trust"}
_EMPLOYEE = re.compile(r"\b(EMPLOYEE\s+(BENEFIT|OWNERSHIP|SHARE)|EBT|SHARE\s+OPTION|ESOP)\b", re.I)
_NOMINEE = re.compile(r"\b(NOMINEES?|PLATFORMS?|CUSTODIANS?|CUSTODY)\b", re.I)
# Untitled names split only at specific phrases: bare "RE", "FOR", "AS" and "A/C" occur inside real company names
# ("SWISS RE CAPITAL MARKETS LIMITED", "I CARE FOR YOU LIMITED").
_AGENCY_CLAUSE = re.compile(r"\(|(?<=\s)(?:AS\s+(?:THE\s+)?NOMINEE|ACTING\s+(?:AS|FOR)|ON\s+BEHALF\s+OF|NOMINEE\s+(?:ACCOUNT|A/C|FOR)\b)", re.I)
# Titles for the agency rule only. They are not added to the shared classifier title list: a title there makes short legal
# suffixes read as initials, which would hide a registered company such as "Professor Joakim Sandberg AB".
_LONG_FORM = re.compile(r"\b(?:LIMITED|LTD|PLC|LLP|INC|LLC|GMBH|CORP|CORPORATION)\b", re.I)
_AGENCY_TITLE = re.compile(r"^(?:MR|MRS|MS|MISS|DR|PROF|PROFESSOR|SIR|DAME|LORD|LADY|MX|REV)\b\.?", re.I)
# A name that starts with a personal title and carries any agency word is a person acting for someone else.
_TITLED_AGENCY = re.compile(
    r"(?<![\w/])(?:NOMINEE|ACTING|A/C|ACCOUNT|RE|FOR|ON\s+BEHALF\s+OF|C/O|AS\s+TRUSTEES?|AS\s+GENERAL\s+PARTNER|GENERAL\s+PARTNER\s+OF|ATTORNEY|AGENT)(?!\w)", re.I)
_AS_GENERAL_PARTNER = re.compile(r"AS\s+GENERAL\s+PARTNER\s+OF\b", re.I)
_PARENTHESIS = re.compile(r"\(|\)\s*,?")
_COMPANY_NAME_QUALIFIER = re.compile(
    r"(?:NOMINEE\s*\((?P<qualifier>[^()]*)\)|AS|NOMINEE)\s+(?:COMPANY\s+)?(?P<form>\S+)", re.I,
)
_DEPOSITORY = re.compile(
    r"\b(?:(?:CENTRAL\s+|(?:SECURITIES|SETTLEMENT)\s+(?:[\w-]+\s+){0,2})DEPOSIT[AO]R(?:Y|IES)"
    r"|DEPOSIT[AO]R(?:Y|IES)\s+(?:FOR\s+)?(?:SECURITIES|SETTLEMENT)\b"
    r"|(?:SETTLEMENT|CLEARING)\s+(?:[\w-]+\s+){0,3}NOMINEES?"
    r"|INTERNATIONAL\s+DEPOSITARY|GIRAAL\s+EFFECTENVERKEER|GIRO\s+SECURITIES|CEDE\s*(?:&|AND)\s*CO(?:MPANY)?"
    r"|CRESTCO|EUROCLEAR|CLEARSTREAM|MONTE\s+TITOLI)\b"
    r"|\A\s*CREST(?=\s*(?:$|[.,(]|\b(?:CO|LTD|LIMITED|PLC|SECURITIES|SETTLEMENT|SYSTEM)\b))", re.I,
)
_FUND = re.compile(r"\b(VCT|VENTURE\s+CAPITAL\s+TRUSTS?|FUNDS?|INVESTMENT\s+TRUSTS?|EIS|CAPITAL\s+PARTNERS)(?=\W|$)", re.I)
_LLP_FUND = re.compile(r"\bLLP\b", re.I)
_FUND_WORDS = re.compile(r"\b(CAPITAL|PARTNERS)\b", re.I)
_LP_DOTTED = re.compile(r"\bL\.?P\.?\s*(\(|$)", re.I)  # "... FUND LP" / "L.P." at the end, not an individual's initials
# Family trusts, settlements and pensions: shown as "trust" (hidden unless asked for), never as an individual.
_TRUST_PRIORITY = re.compile(r"\b(TRUSTEES?|SETTLEMENT|SIPP|SSAS|PENSIONS?|FAMILY\s+TRUSTS?)\b", re.I)


def _without_parentheticals(name: str, start: int) -> str:
    parts = []
    depth = kept_from = 0
    for bracket in _PARENTHESIS.finditer(name, start):
        if bracket[0] == "(":
            if depth == 0:
                parts.append(name[kept_from:bracket.start()])
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                kept_from = bracket.end()
    if depth == 0:
        parts.append(name[kept_from:])
    return " ".join(" ".join(parts).split())


def holder_own_name(name: str) -> str:
    """Remove parenthetical clauses or split at the first text agency clause."""
    if _titled_agency(name):
        return name[:_TITLED_AGENCY.search(name).start()].rstrip(" ,(-:")
    clause = _AGENCY_CLAUSE.search(name)
    if clause and clause[0] == "(" and name[:clause.start()].strip():
        # A legal form can follow a parenthetical, including after a separating comma.
        name = _without_parentheticals(name, clause.start())
        clause = _AGENCY_CLAUSE.search(name)
    if clause is None:
        return name
    own_name = name[:clause.start()].rstrip()
    if not own_name:
        return name
    # A legal form can directly follow part of a registered name such as "(UK)" or "AS".
    qualifier = _COMPANY_NAME_QUALIFIER.match(name, clause.start())
    if (qualifier and not _AGENCY_CLAUSE.search(" " + (qualifier["qualifier"] or ""))
            and has_company_form(f"{own_name} {qualifier['form']}")):
        return name[:qualifier.end()]
    return own_name


def _titled_agency(name: str) -> bool:
    """A personal title plus an agency word anywhere (including inside brackets). The beneficiary's legal form never decides."""
    if not _AGENCY_TITLE.match(name.strip()):
        return False
    marker = _TITLED_AGENCY.search(name)
    if marker is None:
        return False
    own_name = name[:marker.start()].rstrip(" ,(-:")
    # A bare title ("MR Agent Real Estate Inc.") is a name word, not a person: the person needs a title and at least one more word.
    # Only long legal forms count here: a surname such as "Sa" or "Ab" must not read as a suffix when the title and an agency word are present.
    return len(own_name.split()) >= 2 and not _LONG_FORM.search(own_name)


def _personal_agency_holder(name: str, own_name: str) -> bool:
    if _titled_agency(name):
        return True
    if own_name == name or has_company_form(own_name):
        return False
    clause = _AGENCY_CLAUSE.search(name)
    parenthetical = clause is not None and clause[0] == "("
    legal_name = own_name.rstrip(" ,")
    if _LP_DOTTED.search(legal_name) and (parenthetical or has_company_form(legal_name)):
        return False
    if parenthetical and LIMITED_PARTNERSHIP_FORM.search(legal_name):
        return False
    # Trustee and general-partner designations carry their own filing classifications.
    start = clause.start() if parenthetical else len(own_name)
    designation = name[start:].lstrip(" (\t\r\n")
    if AS_TRUSTEE_RE.match(designation) or _AS_GENERAL_PARTNER.match(designation):
        return False
    return has_personal_title(own_name) or classify(own_name) == "individual"


def classify_holder(name: str, entity_type: Optional[str] = None) -> str:
    """Apply holder-specific patterns while retaining non-individual evidence from the filing classifier."""
    n = name or ""
    if _personal_agency_holder(n, holder_own_name(n)):
        return "individual"
    if _DEPOSITORY.search(n):
        return "nominee"
    # Cached rows marked individual can predate improvements to the filing classifier.
    if entity_type == "company" and re.search(r"\b(?:COLLEGE|COUNCIL)\.?\s*$", n, re.I):
        entity_type = None  # older cached classifications used these words alone as evidence
    base_type = _FILED_HOLDER_TYPES.get(entity_type) or _FILED_HOLDER_TYPES.get(classify(n), "individual")
    if _EMPLOYEE.search(n):
        return "employee_trust"
    if _TRUST_PRIORITY.search(n) or base_type == "trust":
        return "trust"
    if _NOMINEE.search(n):
        return "nominee"
    if _FUND.search(n) or _LP_DOTTED.search(n) or LIMITED_PARTNERSHIP_FORM.search(n) or (_LLP_FUND.search(n) and _FUND_WORDS.search(n)):
        return "fund"
    if has_company_form(n):
        return "company"
    return base_type


def _norm(name: str) -> str:
    s = (name or "").upper().replace("&", " AND ")
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    s = re.sub(r"\bLTD\b", "LIMITED", s)
    return " ".join(s.split())


def _row_name(r: dict) -> str:
    return str(r.get("name") or r.get("raw_name") or "")


def holder_name(row: dict) -> str:
    """Return the complete filed name when the display name was shortened."""
    return str(row.get("full_name") or row.get("raw_name") or row.get("name") or "")


def classify_holder_row(row: dict) -> str:
    return classify_holder(holder_name(row), row.get("entity_type"))


def holder_visible(kind: str, include_individuals: bool, include_trusts: bool) -> bool:
    return ((include_individuals or kind != "individual")
            and (include_trusts or kind not in ("trust", "employee_trust")))


def personal_nominee(name: str, entity_type: Optional[str], kind: Optional[str] = None) -> bool:
    if _titled_agency(name):
        return True
    own_name = holder_own_name(name)
    if own_name != name:
        return _personal_agency_holder(name, own_name)
    return (kind or classify_holder(name)) == "nominee" and (entity_type or classify(name)) == "individual"


def holder_row_visible(row: dict, kind: str, include_individuals: bool, include_trusts: bool) -> bool:
    return (holder_visible(kind, include_individuals, include_trusts)
            and (include_individuals or not personal_nominee(holder_name(row), row.get("entity_type"), kind)))


def visible_filed_holdings(holdings: list, include_individuals: bool, include_trusts: bool = False) -> list:
    """Apply visibility to raw extraction rows using their filing types."""
    return [h for h in holdings if holder_row_visible(h, h["entity_type"], include_individuals, include_trusts)]


def wanted_holder_types(holder_types: Optional[list]) -> Optional[set]:
    if holder_types is None:
        return None
    return {kind for t in holder_types for kind in (CORPORATE if t == "corporate" else (t,))}


def link_company_number(rows: list, search: Callable, cap: int = 10, as_of: Optional[str] = None) -> list:
    """Link a company/fund only if one exact title match could have existed on the snapshot date."""
    out, used = [], 0
    for r in rows:
        r = dict(r)
        name = holder_name(r)
        typ = r.get("holder_type") or classify_holder_row(r)
        if typ in CORPORATE and used < cap and not r.get("company_number"):
            used += 1
            try:
                want = _norm(name)
                matches = [h for h in (search(name) or [])
                           if h.get("company_number") and _norm(h.get("title") or h.get("company_name") or "") == want
                           and (not as_of or (h.get("date_of_creation") or "") <= as_of <= (h.get("date_of_cessation") or "9999"))]
                numbers = {h["company_number"] for h in matches}
                # Undated namesakes still count toward ambiguity, but cannot establish a link on their own.
                if len(numbers) == 1 and any(h.get("date_of_creation") for h in matches):
                    r["company_number"] = numbers.pop()
            except Exception:  # noqa: BLE001 - linking is best effort
                pass
        out.append(r)
    return out


# OCR misreads: a 0/1/5 between letters (J0HN, SM1TH) or a stray symbol. "3I GROUP" or "B2B HOLDINGS" are not flagged.
_ARTIFACT = re.compile(r"[A-Za-z][015][A-Za-z]|[^\w\s&.,'()/\-]")


def _low_conf(row: dict, name: str, method) -> bool:
    if row.get("low_confidence"):
        return True
    return method in ("ocr", "vision") and bool(_ARTIFACT.search(name))


def holder_key(row: dict) -> str:
    return " ".join(holder_name(row).split()).casefold()


def group_holdings(holdings: list, method=None) -> list:
    """Combine amounts by exact holder name (ignoring case and whitespace) and share class."""
    grouped = {}
    for h in holdings:
        name = _row_name(h)
        key = holder_key(h)
        if key not in grouped:
            grouped[key] = {**h, "name": name, "shares": 0, "class_shares": {}}
        row = grouped[key]
        if row.get("entity_type") not in _FILED_HOLDER_TYPES and h.get("entity_type") in _FILED_HOLDER_TYPES:
            row["entity_type"] = h["entity_type"]
        shares = h.get("shares") or 0
        cls = h.get("share_class")
        row["shares"] += shares
        row["class_shares"][cls] = row["class_shares"].get(cls, 0) + shares
        if _low_conf(h, name, method):
            row["low_confidence"] = True
        if h.get("look_through"):
            row["look_through"] = h["look_through"]
    return list(grouped.values())


def snapshot_empty_state(result: dict) -> Optional[str]:
    if result.get("holdings"):
        return None
    if result.get("traded_5pct"):
        return "no_qualifying_holders"
    if result.get("history_complete") is False or result.get("corrections_checked") is False:
        return "history_incomplete"
    note = str(result.get("note") or "").lower()
    if result.get("newer_unreadable") or "unreadable" in note or "partial" in note:
        return "list_unreadable"
    return "no_list_found"


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _pct(num, den):
    if isinstance(num, bool) or not isinstance(num, (int, float)) or isinstance(den, bool) or not isinstance(den, (int, float)) or den <= 0:
        return None
    return round(num / den * 100, 2)


def present(result: dict, max_rows: int = 50, holder_types: Optional[list] = None, search: Optional[Callable] = None,
            *, include_individuals: bool = True, include_trusts: bool = True) -> dict:
    method = result.get("method")
    holdings = group_holdings(result.get("holdings") or [], method)
    total = result.get("total_shares")
    rows = []
    for h in holdings:
        name = _row_name(h)
        rows.append((h, name, classify_holder_row(h)))
    class_totals = result.get("class_totals")
    if not isinstance(class_totals, dict):
        class_totals = {}
    sums: dict = {}
    for h, _n, _t in rows:
        for cls, shares in h["class_shares"].items():
            sums[cls] = sums.get(cls, 0) + shares
    counts = {"company": 0, "individual": 0, "nominee": 0, "employee_trust": 0, "trust": 0}
    for _h, _n, t in rows:
        counts["company" if t in CORPORATE else t] += 1

    wanted = wanted_holder_types(holder_types)
    kept, removed = [], []
    for row in rows:
        h, _, kind = row
        visible = (wanted is None or kind in wanted) and holder_row_visible(h, kind, include_individuals, include_trusts)
        (kept if visible else removed).append(row)
    kept.sort(key=lambda r: -(r[0].get("shares") or 0))

    traded_5pct = result.get("traded_5pct")
    partial = traded_5pct or result.get("partial") or result.get("basis") == "partial"
    basis = "partial" if partial else result.get("basis") or ("full" if holdings else "fallback" if result.get("psc_control") else None)
    pct_basis = "filed_total" if _pct(0, total) is not None else None
    if pct_basis and traded_5pct:
        pct_basis = "filed_total_partial"
    held = sum(h["shares"] for h in holdings)
    if (pct_basis or (total == 0 and result.get("_filed_totals_present"))) and total < held:
        partial = True
        basis, total, pct_basis = "partial", held, "row_sum"
    elif total is None and holdings and basis == "full" and not result.get("_filed_totals_present"):
        total = held
        if total > 0:
            pct_basis = "row_sum"

    def class_pct(cls, shares):
        if cls is None:
            return None
        den = class_totals.get(cls, None if partial else sums.get(cls))
        return _pct(shares, den)

    as_of = result.get("as_of") or result.get("made_up_date")
    shown, tail = kept[:max(0, max_rows)], kept[max(0, max_rows):]
    if search is not None:
        candidates = [dict(h, holder_type=t, company_number=(h.get("look_through") or {}).get("company_number"))
                      for h, _name, t in shown]
        linked = link_company_number(candidates, search, as_of=as_of)
        shown = [(h, name, t) for h, (_, name, t) in zip(linked, shown)]
    out_rows = []
    for h, name, t in shown:
        classes = h["class_shares"]
        cls = next(iter(classes)) if len(classes) == 1 else None
        row = {k: v for k, v in h.items() if k == "name_check"}
        suggestion = h.get("name_suggestion")
        if suggestion and holder_row_visible({"name": suggestion}, classify_holder(suggestion), include_individuals, include_trusts):
            row["name_suggestion"] = suggestion
        row.update({"name": name, "holder_type": t, "shares": h.get("shares"), "share_class": cls,
                    "pct": _pct(h.get("shares"), total), "pct_of_class": class_pct(cls, h.get("shares")),
                    "provenance": {"form": result.get("source_form"), "date": result.get("made_up_date"),
                                   "link": result.get("link"), "basis": basis}})
        if len(classes) > 1:
            row["share_classes"] = [{"share_class": c, "shares": n, "pct_of_class": class_pct(c, n)}
                                    for c, n in classes.items()]
        if _low_conf(h, name, method):
            row["low_confidence"] = True
        if h.get("look_through"):
            row["look_through"] = h["look_through"]
        number = h.get("company_number") or (h.get("look_through") or {}).get("company_number")
        if number:
            row["company_number"] = number
        out_rows.append(row)
    low = sum(1 for h, n, t in kept if _low_conf(h, n, method))

    tail_summary = None
    if tail:
        types: dict = {}
        for _h, _n, t in tail:
            types[t] = types.get(t, 0) + 1
        ts = sum(r[0].get("shares") or 0 for r in tail)
        tail_summary = {"count": len(tail), "shares": ts, "pct": _pct(ts, total), "holder_types": types}

    if kept:
        empty = None
    elif holdings:
        empty = "all_individuals" if all(r[2] == "individual" for r in removed) else None
    else:
        empty = snapshot_empty_state(result)

    parts = []
    if counts["company"]:
        parts.append(_plural(counts["company"], "corporate holder", "corporate holders"))
    if counts["individual"]:
        parts.append(_plural(counts["individual"], "individual", "individuals"))
    if counts["nominee"]:
        parts.append(_plural(counts["nominee"], "nominee", "nominees"))
    if counts["employee_trust"]:
        parts.append(_plural(counts["employee_trust"], "employee trust", "employee trusts"))
    if counts["trust"]:
        parts.append(_plural(counts["trust"], "family trust or pension", "family trusts or pensions"))
    label = {"partial": "partial list", "reconstructed": "list reconstructed"}.get(basis, "list")
    when = f"{label} as of {as_of}" if as_of else label if partial else None
    if parts:
        verdict = ", ".join(parts + ([when] if when else []))
    elif empty == "no_qualifying_holders":
        verdict = f"No holder met the 5% threshold as of {as_of}" if as_of else "No holder met the 5% threshold"
    elif empty == "list_unreadable":
        verdict = "No readable shareholder list; a newer filing could not be read"
    elif empty == "history_incomplete":
        verdict = "Shareholder filing search incomplete"
    elif basis == "fallback":
        verdict = "No shareholder list found; only PSC control evidence is available"
    else:
        verdict = "No shareholder list found"

    since = result.get("allotments_since")
    if isinstance(since, dict) and since.get("complete") is False:
        count = since.get("count")
        if count:
            verdict += f"; at least {_plural(count, 'allotment', 'allotments')} since, list likely incomplete"
        verdict += "; allotment history incomplete"
    elif isinstance(since, dict) and since.get("count"):
        verdict += f"; {_plural(since['count'], 'allotment', 'allotments')} since, list likely incomplete"
    elif result.get("capital_history_checked") is False:
        verdict += "; later allotments could not be checked"
    if holdings and result.get("history_complete") is False:
        verdict += "; shareholder filing search incomplete"
    if traded_5pct:
        verdict += f"; {TRADED_5PCT_NOTE}"

    historical = result.get("last_full_list")
    if historical:
        label = "most recent full list we could verify" if historical.get("newer_unreadable") else "last full list"
        verdict += f". Historical context uses the {label} on {historical['date']}"

    skip = {"holdings", "_walk", "_filed_totals_present", "basis", "as_of", "last_full_list"}
    out = {"verdict": verdict, "empty_state": empty, "basis": basis, "as_of": as_of, "holders": out_rows, "pct_basis": pct_basis,
           "total_rows": len(kept), "shown_rows": len(out_rows), "tail_summary": tail_summary,
           "filtered_out": len(removed), "filtered_out_by_type": dict(Counter(t for _h, _n, t in removed)),
           "low_confidence_count": low}
    if partial:
        out["partial"] = True
    if counts["nominee"]:
        out["nominee_note"] = "Shares held through a nominee or platform hide the underlying investors; the real holders are not on this list."
    if holdings and not kept and empty is None:
        cause = "holder_types" if holder_types is not None else "the holder filters"
        out["filter_note"] = f"all {len(removed)} holders were removed by {cause}"
    if historical:
        earlier = present({**historical, "holdings": historical["holders"], "made_up_date": historical["date"]},
                          max_rows=max_rows, holder_types=holder_types, include_individuals=include_individuals,
                          include_trusts=include_trusts)
        out["last_full_list"] = {k: historical[k] for k in ("date", "source_type", "note")}
        if historical.get("newer_unreadable"):
            out["last_full_list"]["newer_unreadable"] = historical["newer_unreadable"]
        out["last_full_list"].update({k: earlier[k] for k in ("holders", "pct_basis", "total_rows", "shown_rows",
                                                              "tail_summary", "filtered_out", "filtered_out_by_type")})
    for k, v in result.items():
        if k not in skip and k not in out:
            out[k] = v
    return out
