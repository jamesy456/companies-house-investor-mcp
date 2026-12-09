"""Name normalisation and entity classification for shareholder names."""
from __future__ import annotations

import re

_SUFFIXES = r"(?:LIMITED|LTD|PLC|LLP|LP|INC|LLC|GMBH|SA|AG|BV|NV|CIC|CO|CORP|SARL)"
_PUNCT = re.compile(r"[^\w\s&]")
_WS = re.compile(r"\s+")

VEHICLE_WORDS = {
    "CAPITAL", "VENTURES", "VENTURE", "INVESTMENT", "INVESTMENTS", "INVESTORS", "FUND", "FUNDS",
    "EQUITY", "PARTNERS", "NOMINEES", "NOMINEE", "CROWDCUBE", "SEEDRS", "HOLDINGS", "ANGELS",
    "SYNDICATE", "GROWTH", "ASSET", "MANAGEMENT", "PRIVATE", "BANK", "SEED", "CORPORATION",
}
COMPANY_RE = re.compile(r"\b(?:LIMITED|LTD|PLC|LLP|LP|INC|LLC|GMBH|SARL|CORP|CORPORATION|AG|BV|NV|OYJ|SPA|SRL|PTY|PCC|SICAV|SCA|APS|ASA)\b", re.I)
_FOREIGN_SUFFIX = re.compile(r"\s(?:UG|SAS|PTE|KK)\b(?=\s*(?:\(|$))")
_TAIL_FORM = re.compile(r"\b(?:AB|AS|OY|KG)\s*$")
_TITLE = re.compile(r"^(?:MR|MRS|MS|MISS|DR|PROF|SIR|LORD|LADY|MX|REV)\b\.?", re.I)  # upper case and last word only, so "Maria As" and "ACTING AS ..." are not read as companies
# Words that mark a name as an organisation even with no legal suffix (the filing printed "DSG CONSUMER PARTNERS III").
COMPANY_WORDS = {"PARTNERS", "GROUP", "HOLDINGS", "CONSUMER", "PCC", "SICAV", "FUND", "FUNDS", "VENTURES", "CAPITAL", "NOMINEES", "CROWDCUBE", "SEEDRS", "INVESTMENTS", "INVESTMENT", "EQUITY"}
_ROMAN = re.compile(r"^(?:II|III|IV|V|VI|VII|VIII|IX|X|XI|XII)$")
# Public bodies, universities and charities hold shares but carry no legal-form suffix ("UNIVERSITY OF ...", "... ENTERPRISE").
# College and Council can be surnames. Require an institutional construction.
_INSTITUTION = re.compile(
    r"\b(?:UNIVERSITY|UNIVERSITIES|NHS|INSTITUTE|INSTITUTION|HOSPITALS?|SECRETARY OF STATE|MINISTRY|GOVERNMENT"
    r"|ENTERPRISE|AUTHORITY|COMMISSION|AGENCY|SOCIETY|ASSOCIATION|CHARITY)\b"
    r"|\b(?:COLLEGE|COUNCIL)\s+OF\s+\w|\b(?:COUNTY|CITY|BOROUGH|DISTRICT|TOWN|PARISH)\s+COUNCIL\b"
    r"|\b\w+\s+COLLEGE\s+[A-Z][\w-]*$|^THE\s+.+\bCOLLEGE$"
)
LIMITED_PARTNERSHIP_FORM = re.compile(r"\bLIMITED\s+PARTNERSHIP\.?\s*$", re.I)
_WEAK_WORDS = {"SERVICES", "INTERNATIONAL", "GLOBAL", "ASSETS", "TRADING", "ENTERPRISES", "INVEST", "LABS", "STUDIO", "FOUNDERS", "SYNDICATE", "FINANCE", "FAMILY", "OFFICE", "MANAGEMENT", "CO", "AND"}
AS_TRUSTEE_RE = re.compile(r"\bAS TRUSTEES?\b|\bTRUSTEES? OF\b", re.I)
TRUST_RE = re.compile(r"\b(TRUSTEES?|TRUST|SETTLEMENT|FOUNDATION|ESTATE OF)\b", re.I)
_TRUST_WORD = re.compile(r"\bTRUST(?:EE(?:S)?)?\b", re.I)
_PERSONAL_TRUST_RE = re.compile(r"\bSETTLEMENT\b|\bESTATE OF\b|\bFAMILY\b", re.I)


_AMBIGUOUS_SUFFIX = {"SA", "AG", "CO", "BV", "NV"}
_PARTICLES = {"DE", "DA", "DI", "DEL", "DOS", "DAS", "DO", "VAN", "VON", "LA", "LE", "EL", "AL", "BEN", "BIN"}


def normalise_name(name: str) -> str:
    """Upper-case, strip punctuation and company suffixes so name variants match.

    "Crowdcube Ltd." and "CROWDCUBE LIMITED" both become "CROWDCUBE".
    """
    s = re.sub(r"(?<=\b\w)\.(?=\w\b|\s|$)", "", name.upper())
    s = s.replace("&", " AND ")
    s = _PUNCT.sub(" ", s)
    s = _WS.sub(" ", s).strip()
    s = re.sub(r"\bTHE\b", " ", s)
    s = _WS.sub(" ", s).strip()
    prev = None
    while prev != s:
        prev = s
        m = re.search(r"\s+" + _SUFFIXES + r"$", s)
        if m and not (m[0].strip() in _AMBIGUOUS_SUFFIX and s[:m.start()].split()[-1:] and s[:m.start()].split()[-1] in _PARTICLES):
            s = s[:m.start()].strip()  # "JOSE DE SA" keeps its surname: SA after a surname particle is not a company form
        s = re.sub(r"^(?:LIMITED|LTD|PLC)\s+(?=\S)", "", s).strip()  # Companies House sometimes lists "LIMITED CROWDCUBE"
        s = re.sub(r"\s+AND$", "", s).strip()  # "ACME & CO" -> "ACME AND CO" -> "ACME AND" -> "ACME"
    return s


def has_personal_title(name: str) -> bool:
    return bool(_TITLE.match(name.strip()))


def _personal_shape(name: str, up: str) -> bool:
    """A name written like a person: a title, "SURNAME, Forename", or initials first ("A.G. SMITH")."""
    return bool(has_personal_title(name) or "," in name or re.match(r"^(?:[A-Z]\.){2,}", name.strip().upper()))


def _company_form(name: str, up: str) -> bool:
    """True when the name carries a legal form. Short forms that are also initials or surnames (AG, AB, AS, OY, KG) need a second signal."""
    words = up.split()
    if _FOREIGN_SUFFIX.search(up) and not _personal_shape(name, up):
        return True
    for m in COMPANY_RE.finditer(up):
        tok = m[0].upper()
        if tok == "LP":
            if m.start() > 0 and not _personal_shape(name, up):
                return True
            continue
        if tok in ("LIMITED", "LTD", "PLC", "LLP", "INC", "LLC", "CORP", "CORPORATION", "GMBH", "SARL", "OYJ", "SPA", "SRL", "PTY", "PCC", "SICAV", "SCA", "APS", "ASA"):
            return True
        if tok in ("AG", "BV", "NV") and not (len(words) > 1 and words[0] == tok) and not _personal_shape(name, up):
            return True  # an initials-first name ("A.G. SMITH") is not "AG"
    if len(words) >= 2 and words[-1] == "SA" and words[-2] not in _PARTICLES and not _personal_shape(name, up):
        return True
    t = _TAIL_FORM.search(name.strip().rstrip("."))
    if t and not _personal_shape(name, up) and (len(words) >= 3 or "&" in name):
        return True  # "Ola AS" and "ANNA AS" are people; "Restarang Sorbonne Bromma AB" is a company
    return False


def has_company_form(name: str) -> bool:
    """Recognise legal forms with the same rules used by the filing classifier."""
    return _company_form(name, name.upper().replace(".", ""))


def classify(name: str) -> str:
    """Return 'investment_vehicle', 'company', 'trust' or 'individual' (heuristic)."""
    up = name.upper().replace(".", "")
    first_word = up.split()[0] if up.split() else ""
    if AS_TRUSTEE_RE.search(up):
        return "trust"
    words = set(_PUNCT.sub(" ", up).split())
    is_company = _company_form(name, up)
    if TRUST_RE.search(up):
        if is_company and not _TRUST_WORD.search(up):
            pass  # FOUNDATION / ESTATE OF / SETTLEMENT with a company suffix is not a trust ("FOUNDATION CAPITAL LLP")
        elif is_company:
            # "X EMPLOYEE BENEFIT TRUST LIMITED" is a trust despite the company suffix. But a listed
            # investment trust ("X TRUST PLC", "X INVESTMENT TRUST PLC/LIMITED") is a vehicle, not a
            # trustee holding - unless the name says settlement/estate of/family: then it is a personal trust.
            if not _PERSONAL_TRUST_RE.search(up) and (
                re.search(r"\bTRUST\s+PLC\b", up)
                or (re.search(r"\bINVESTMENT\s+TRUST\b", up) and re.search(r"\b(?:PLC|LIMITED|LTD)\b", up))
            ):
                return "investment_vehicle"
            return "trust"
        else:
            return "trust"
    if LIMITED_PARTNERSHIP_FORM.search(up) or re.search(r"\bLP$", up.strip()) or (re.search(r"\b(?:ACTING AS|GENERAL PARTNER OF)\b", up) and re.search(r"\b(?:LP|FUND|PARTNERS)\b", up)):
        return "investment_vehicle"  # a partnership or the general partner acting for one
    if words & {"VCT", "VCTS", "EIS"}:
        return "investment_vehicle"  # venture capital trusts / EIS funds ("OCTOPUS TITAN VCT"), with or without a suffix
    if is_company and (words & VEHICLE_WORDS or words & {"PCC", "SICAV"} or ("LLC" in words and "GROUP" in words)):
        return "investment_vehicle"  # "Griffin Group LLC" is treated like "Digby Holdings LLC": an LLC with a holding-style word
    if is_company:
        return "company"
    if words & {"NOMINEES", "CROWDCUBE", "SEEDRS", "FUND", "VENTURES", "CAPITAL", "PCC", "SICAV"}:
        return "investment_vehicle"
    toks = [w for w in _PUNCT.sub(" ", up).split()]
    while toks and (toks[-1].isdigit() or _ROMAN.match(toks[-1])):
        toks.pop()
    strong = bool(words & {"PCC", "SICAV"}) or (
        len(toks) >= 3 and toks[-1] in COMPANY_WORDS and not _personal_shape(name, up) and "FAMILY" not in words)  # "JOHN GROUP", "MR JOHN PARTNERS", "SMITH FAMILY GROUP" stay people
    if strong:
        return "investment_vehicle" if words & (VEHICLE_WORDS | {"PCC", "SICAV"}) else "company"  # "DSG CONSUMER PARTNERS III" is a fund, "JOHN SMITH GROUP" a company
    if not _personal_shape(name, up) and _INSTITUTION.search(" ".join(up.split())):
        return "company"
    return "individual"


def ambiguous_individual(name: str) -> bool:
    """True for a name classified as an individual that may be an organisation (digits, a roman numeral, "&", or a business word).

    Used only to say "N holders left hidden as individuals may be companies"; it never changes the classification.
    """
    words = set(_PUNCT.sub(" ", str(name).upper().replace("&", " AND ")).split())
    return bool(any(w.isdigit() for w in words) or any(_ROMAN.match(w) for w in words) or "&" in str(name) or words & _WEAK_WORDS
                or words & COMPANY_WORDS or _TAIL_FORM.search(str(name).strip()))


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def nice_date(iso) -> str:
    """"2025-03-04" -> "4 Mar 2025", the same form the spreadsheet date cells show. Anything else comes back unchanged."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(iso or "").strip())
    return f"{int(m[3])} {_MONTHS[int(m[2]) - 1]} {m[1]}" if m and 1 <= int(m[2]) <= 12 else str(iso or "")
