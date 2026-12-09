"""Turns a rank_investors result into tidy tables (Summary, Investors, Holdings, Peers, ...). Each exporter (CSV, XLSX,
Google Sheet) draws the same tables, so what you see is the same wherever you open it.

Rules: one row per investor on the Investors tab and one row per holding on the Holdings tab; short readable columns;
links become friendly text ("Open filing"); percentages and money are numbers, not text; long notes wrap.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import NamedTuple, Optional

from .normalise import nice_date
from .analysis import (_ACTIVITY_ORDER, _peers, CH_COMPANY, KIND_INVESTOR, TYPE_LABEL, K_PRICED, co_investors, co_none_sentence, co_scope_note, pct_text, peer_quality, recent_activity, recent_item_text, top_activity, NEEDS_PRICES, price_text, pretty, scorecard, short_company, summary, why_they_matter)

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069\u061c\u2028\u2029\ufeff\u2060-\u2064\u00ad\u0085\u180e]")  # control and direction-changing characters
_URL_OK = re.compile(r"https?://[^\s\"'<>\\]{1,1900}", re.I)
CONTACT_STATES = ["Not yet", "Contacted", "Replied", "Meeting", "Not interested"]


class Link(NamedTuple):
    text: str
    url: str


@dataclass
class Col:
    header: str
    width: int = 14          # characters
    kind: str = "text"       # text | wrap | int | pct | money | price | date | id | link | verdict
    tracker: bool = False    # blank column for the user's own notes; left out of CSV
    blank_text: str = ""     # shown instead of an empty cell (xlsx and Sheets): "unknown"
    align: str = ""          # "center" for short counts that sit next to text


@dataclass
class Table:
    name: str
    cols: list
    rows: list
    freeze_cols: int = 0
    tab_color: str = "1F3864"
    row_styles: Optional[list] = None     # Summary tab only
    validations: dict = field(default_factory=dict)   # column index -> list of allowed values
    csv: bool = False                      # written to CSV too
    merges: list = field(default_factory=list)   # Summary tab: (row index, first col, last col, height in points)
    heights: dict = field(default_factory=dict)  # Summary tab: row index -> height in points, for wrapped text
    total_rows: set = field(default_factory=set)  # rows that are totals: shaded and bold, so they are not mistaken for data
    no_filter: bool = False                       # no sort and filter buttons (a total row would be sorted in with the data)
    print_cols: Optional[int] = None              # print only the first N columns (the tracker columns stay on screen only)


def clean(v):
    """Text safe for every exporter: no control characters, bounded length."""
    if not isinstance(v, str):
        return v
    v = _CTRL.sub(" ", v)[:32000]
    if v.isascii():
        return v
    return "".join(" " if unicodedata.category(c) == "Cc" and c not in "\n\t\r" else "" if unicodedata.category(c) in ("Cf", "Co", "Cs") or c == "\ufffd" else c for c in v)  # control, format, private-use and replacement characters draw as grey boxes


def url_ok(u) -> bool:
    return isinstance(u, str) and _URL_OK.fullmatch(u) is not None


def link(text: str, url) -> Optional[Link]:
    return Link(text, url) if url_ok(url) else None


_METHOD = {"text": "Read from filing text", "ocr": "Read from scan (check spelling)", "llm": "AI-read (check)", "vision": "AI-read (check)"}
_NAME_CHECK = {"confirmed": "Matches register", "possible_misread": "Possible misread", "unchecked": "Not checked"}


def display_ranks(sc: list) -> list:
    """1, 2, 3 ... over the investors (and people, when shown). Platforms and nominees sit below the list and take no number."""
    out, n = [], 0
    for x in sc:
        if x["kind"] == KIND_INVESTOR:
            n += 1
            out.append(n)
        else:
            out.append(None)
    return out


def _checks(sc: dict, inv: dict) -> str:
    out = []
    if isinstance(sc.get("combined_pct"), (int, float)) and sc["combined_pct"] > 100:
        out.append("sum is over 100% because stakes in different peers are added")
    if sc["ocr_holdings"]:
        out.append("name read from a scan")
    if any(h.get("name_check") == "possible_misread" for h in inv.get("holdings", [])):
        out.append("possible misread")
    if any(h.get("via_parent") for h in inv.get("holdings", [])):
        out.append("via holding company")
    if inv.get("holdings") and any(h.get("percent_of_shares") is None for h in inv["holdings"]):
        out.append("% unknown for some holdings (no filed share total)")
    if sc.get("late_round"):
        out.append("price is from a later funding round than the shareholder list, so the stake may have changed")
    if 0 < sc.get("values_known", 0) < sc.get("holdings", 0):
        out.append(f"value known for {sc['values_known']} of {sc['holdings']} holdings only, so no total")
    return "; ".join(out)


_FLAG_LABELS = {"include_individuals": "individuals included", "include_trusts": "trusts included", "min_companies": "minimum peers held", "share_prices": "share prices",
                "officers": "officers", "news": "funding news", "top": "number of investors kept"}


def _human_note(note: str) -> str:
    for k, v in _FLAG_LABELS.items():
        note = note.replace(k, v)
    return note


def investors_table(res: dict, sc: list, with_tracker: bool = True) -> Table:
    has_values = any(s["values_known"] for s in sc)
    cmp_ = (res.get("comparison") or {}).get("investors")
    cols = [Col("Rank", 6, "int"), Col("Investor", 38, "wrap"), Col("Kind", 21), Col("Type", 17), Col("Peers held", 11, "int", align="center"), Col("Companies held", 36, "wrap"),
            Col("Sum of stakes across peers (not one company's share)", 22, "pct", blank_text="unknown", align="center"), Col("Largest stake", 30, "wrap", blank_text="unknown")]
    if has_values:
        cols.append(Col("Indicative value (£)", 22, "money", blank_text="unknown"))
    cols += [Col("Latest filing", 13, "date")]
    scored = any(x.get("fit_score") is not None for x in sc)
    if scored:
        cols += [Col("Fit score (0-100)", 13, "int", blank_text="not scored", align="center"), Col("Fit", 26, "wrap")] + ([Col("How the score was built", 70, "wrap")] if with_tracker else [])  # the long text stays out of the short CSV
    if cmp_ is not None:
        cols.append(Col("Since last run", 13))
    if any(x.get("family") for x in sc):
        cols.append(Col("Fund family", 18, "wrap"))
    cols.append(Col("Check", 44, "wrap"))
    if with_tracker:
        cols += [Col("Contacted?", 14, tracker=True), Col("Date", 12, tracker=True), Col("Owner", 14, tracker=True), Col("Notes", 34, "wrap", tracker=True)]
    rows = []
    for s, inv, rk in zip(sc, res.get("investors", []), display_ranks(sc), strict=False):
        r = [rk, pretty(s["investor"]), s["kind"], TYPE_LABEL.get(s["type"], s["type"]) if s["kind"] == KIND_INVESTOR else "", s["peers_held"],
             ", ".join(short_company(c) for c in s["companies"]), s["combined_pct"],
             f"{short_company(s['largest_company'])}: {pct_text(s['largest_pct'])}" if s["largest_pct"] is not None else "unknown"]
        if has_values:
            r.append(s["indicative_value_gbp"])
        r.append(s["last_filing"])
        if scored:
            r += [s.get("fit_score"), (s.get("fit_label") or "") + (" (capped: only 1 peer, so it cannot be High)" if s.get("fit_capped") else "")] + ([s.get("fit_why") or ""] if with_tracker else [])
        if cmp_ is not None:
            r.append(cmp_.get(inv.get("normalised"), ""))
        if any(x.get("family") for x in sc):
            r.append(s.get("family") or "")
        r.append(_checks(s, inv))
        if with_tracker:
            r += ["Not yet", None, None, None]
        rows.append(r)
    t = Table("Investors", cols, rows, freeze_cols=2, csv=True)
    t.print_cols = next((i for i, c in enumerate(cols) if c.tracker), len(cols))
    if with_tracker:
        t.validations[next(i for i, c in enumerate(cols) if c.header == "Contacted?")] = CONTACT_STATES
    return t


def holdings_table(res: dict) -> Table:
    has_values = any("indicative_value_gbp" in h for i in res.get("investors", []) for h in i.get("holdings", []))
    cols = [Col("Rank", 6, "int"), Col("Investor", 34, "wrap"), Col("Company", 28, "wrap"), Col("Company no.", 14, "id"), Col("Shares", 14, "int", blank_text="unknown"), Col("% of shares", 13, "pct", blank_text="unknown")]
    if has_values:
        cols.append(Col("Indicative value (£)", 20, "money", blank_text="unknown"))
    cols += [Col("Filing date", 15, "date", align="center"), Col("Value basis", 36, "wrap"), Col("Held via", 26, "wrap"), Col("How read", 32), Col("Name check", 17), Col("Suggested spelling", 24, "wrap"), Col("Name as read", 34, "wrap"), Col("Filing", 13, "link")]  # the long filing link goes last
    rows = []
    tr = display_ranks((res.get("analysis") or {}).get("scorecard") or scorecard(res))  # platforms and nominees take no number
    for rank, inv in zip(tr, res.get("investors", []), strict=False):
        for h in sorted(inv.get("holdings", []), key=lambda h: h.get("company", "")):
            r = [rank, pretty(inv.get("investor", "")), short_company(h.get("company", "")), h.get("number"), h.get("shares"), h.get("percent_of_shares")]
            if has_values:
                r.append(h.get("indicative_value_gbp"))
            m = h.get("method")
            nc = h.get("name_check")
            r += [h.get("filed"), h.get("price_basis") or "", pretty(h.get("via_parent") or ""), _METHOD.get(m, m or ""),
                  _NAME_CHECK.get(nc, "") if m != "text" else "", pretty(h.get("name_suggestion") or "") if h.get("name_suggestion") else "", h.get("name_as_filed") or inv.get("investor", ""), link("Open filing", h.get("link"))]
            rows.append(r)
    return Table("Holdings", cols, rows, freeze_cols=2, csv=True)


def _class_prices(r: dict) -> str:
    return ", ".join(f"{k} {price_text(v['price'])}" for k, v in sorted((r.get("by_class") or {}).items()) if v.get("price") is not None)


def _price_text(r: dict) -> str:
    """"£1.20 a share", or each class's own price when the classes were priced differently (a blend would mislead)."""
    if r.get("mixed_prices") and r.get("by_class"):
        return f"different prices by class ({_class_prices(r)})"
    return f"{price_text(r['price_gbp'])} a share"


def peers_table(res: dict, quality: list) -> Table:
    no_list = {p["company"]: p for p in res.get("peers_without_list", [])}
    same = {p["company"]: p for p in res.get("peers_same_list", [])}
    issues = res.get("share_issues") or {}
    news_on = any("funding_leads" in p for p in no_list.values())
    cols = [Col("Company", 28, "wrap"), Col("Company no.", 12, "id"), Col("List found?", 9), Col("Verdict", 31, "verdict"), Col("Flags", 52, "wrap"), Col("Investors found", 10, "int")]
    if issues:
        cols.append(Col("Newest priced issue", 36, "wrap"))
    if news_on:
        cols.append(Col("Funding headlines matched on legal name", 14, "int"))
    cols += [Col("Why no list", 40, "wrap"), Col("Companies House", 18, "link")]
    rows = []
    for q in quality:
        n = no_list.get(q["number"])
        r = [short_company(q["name"]), q["number"], ("Same list" if q.get("same_list_as") else "Partial" if q.get("partial") else "Yes") if q["has_list"] else "No", q["verdict"], "; ".join(q["flags"]), q["investors_found"]]
        if issues:
            iss1 = issues.get(q["number"]) or {}
            lt = iss1.get("latest")
            cell = f"£{lt['cash_total_gbp']:,.0f} raised on {nice_date(lt['date'])} at {_price_text(lt)}" if lt else iss1.get("note", "")
            if lt and iss1.get("verdict") and iss1["verdict"] != "can be used for values":
                cell += f" ({iss1['verdict']})"
            elif lt and iss1.get("unread_newer"):
                cell += f" (a newer issue filed {nice_date(iss1['unread_newer'])} could not be read)"
            r.append(cell)
        if news_on:
            r.append(len(n.get("funding_leads", [])) if n else None)  # 0 means the search ran and matched no headline for the legal name; blank means no search was needed
        r += [n.get("note", "") if n else (same[q["number"]]["note"] if q["number"] in same else ""), link("Open company page", CH_COMPANY.format(n=q["number"])) if re.fullmatch(r"[A-Za-z0-9]{1,10}", str(q["number"] or "")) else None]
        rows.append(r)
    for u in res.get("unresolved_peers", []):
        r = [str(u.get("input", "")), None, "No", "Not analysed", "", None]
        r += [""] * (len(cols) - len(r) - 2)
        r += [str(u.get("error", "")), None]
        rows.append(r)
    return Table("Peers", cols, rows, freeze_cols=1, csv=True)


def _short_fund(name: str) -> str:
    """A shorter label for a fund row: a Companies House corporate-officer name like 'X LLP (GENERAL PARTNER OF) Y FUND LP' is shortened to the fund it manages ('Y FUND LP')."""
    m = re.search(r"GENERAL PARTNER OF\)?\s*(.+?)\)?\s*$", str(name), re.I)
    return pretty(m.group(1).strip()) if m else pretty(name)


def families_table(res: dict) -> Table:
    cols = [Col("Fund family", 18, "wrap"), Col("Fund", 44, "wrap"), Col("Fund (short)", 32, "wrap"), Col("Companies held", 36, "wrap"), Col("Combined % of the funds' stakes", 22, "pct", blank_text="unknown", align="center")]
    rows, totals = [], set()
    for f in res.get("fund_families") or []:
        n = f.get("unknown_stakes") or 0
        label = f"Family total, {f['member_count']} funds" + (f" ({n} stake{'s' if n != 1 else ''} with no % known)" if n else "") + ("; over 100% because stakes in different peers are added" if f.get("over_100") else "")
        totals.add(len(rows))
        rows.append([f["family"], label, None, ", ".join(short_company(c) for c in f["companies"]), f["combined_pct"]])
        for name, key in zip(f["members"], f["member_keys"]):
            inv = next((i for i in res.get("investors", []) if (i.get("normalised") or i.get("investor")) == key), None)
            hs = (inv or {}).get("holdings", [])
            pcts = [h["percent_of_shares"] for h in hs if isinstance(h.get("percent_of_shares"), (int, float))]
            rows.append([f["family"], pretty(name) + ("" if inv else " (not in the cut list)"), _short_fund(name), ", ".join(short_company(h.get("company", "")) for h in hs), round(sum(pcts), 6) if pcts else None])
    t = Table("Fund families", cols, rows, freeze_cols=1, csv=False)
    t.total_rows, t.no_filter = totals, True  # the total rows are shaded and the tab has no sort buttons, so a total is never summed with its funds
    return t


def share_issues_table(res: dict) -> Table:
    names = {p["number"]: p["name"] for p in res.get("peers", [])}
    cols = [Col("Company", 28, "wrap"), Col("Shares issued on", 13, "date"), Col("Filed", 13, "date"), Col("Shares issued", 13, "int"), Col("Price per share (£)", 13, "price"), Col("Cash raised (£)", 14, "money2"),
            Col("Used for values", 30, "wrap"), Col("Filing", 13, "link")]
    rows = []
    for num, iss in (res.get("share_issues") or {}).items():
        for r in iss.get("rounds", []):
            if r.get("chosen"):
                v = iss.get("verdict") or ""
                why = "Newest priced issue, " + v if v and v != "can be used for values" else "Newest priced issue, can be used for values"
            elif r.get("at_nominal"):
                why = "Face value (usually an option exercise, or the filing may be in pence), not a price"
            elif r.get("price_gbp"):
                why = "Older priced issue"
            else:
                why = "No cash price (non-cash or bonus issue)"
                if any(o is not r and o.get("date") == r.get("date") and o.get("price_gbp") for o in iss.get("rounds", [])):
                    why += ". A separate filing on the same date as the priced issue, not a duplicate"
            if r.get("mixed_prices") and r.get("by_class"):
                why = (why.strip() + f". Prices differ by class: {_class_prices(r)}").strip()
            rows.append([short_company(names.get(num, num)), r.get("date"), r.get("filed"), r.get("shares") or None, None if r.get("mixed_prices") and r.get("by_class") else r.get("price_gbp"), r.get("cash_total_gbp"), why.strip(), link("Open filing", r.get("link"))])
        if iss.get("unread_newer"):
            priced = any(r.get("price_gbp") for r in iss.get("rounds", []))
            rf = next((f for f in iss.get("recent_filings") or [] if isinstance(f, dict) and f.get("filed") == iss["unread_newer"] and _real_date(f.get("date"))), None)  # the issue date the filing list gives, as the Summary shows
            rows.append([short_company(names.get(num, num)), rf["date"] if rf else None, iss["unread_newer"], None, None, None, "Newer issue that could not be read (scan or odd layout), so the prices above may be out of date" if priced else "Issue that could not be read (scan or odd layout). No priced issue was found, so there are no prices for this company", link("Open filing", iss.get("unread_newer_link"))])
    return Table("Share issues", cols, rows, freeze_cols=1, csv=False)


def recent_activity_table(res: dict) -> Table:  # noqa: D103
    ra = recent_activity(res) or {"items": []}
    cols = [Col("Company", 28, "wrap"), Col("Shares issued on", 13, "date"), Col("Filed", 13, "date"), Col("What it is", 34, "wrap"), Col("Shares issued", 13, "int"), Col("Price per share (£)", 13, "price"),
            Col("Cash raised (£)", 14, "money2"), Col("Filing", 13, "link")]
    rows = [[i["company"], i["date"], i["filed"], i["kind"], i["shares"], i["price_gbp"], i["cash_total_gbp"] if i["kind"] == K_PRICED else None, link("Open filing", i["link"])]
            for i in sorted(ra["items"], key=lambda i: (_ACTIVITY_ORDER.get(i["kind"], 5), i["company"], -int(re.sub(r"\D", "", str(i["date"] or i["filed"] or "0")) or 0)))]  # priced issues first, grouped by company
    return Table("Recent activity", cols, rows, freeze_cols=1, csv=False)


def co_investors_table(res: dict) -> Table:
    co = co_investors(res) or {"pairs": []}
    if "investors_considered" in co and not co["pairs"]:
        # nothing to tabulate: one wide column with the two sentences, so no empty headers or stray cells
        return Table("Co-investors", [Col("Note", 90, "wrap")], [[co_none_sentence(co)], [co_scope_note(co)]], freeze_cols=0, csv=False)
    cols = [Col("Investor", 32, "wrap"), Col("Also holds with", 32, "wrap"), Col("Peers in common", 12, "int"), Col("Which peers", 44, "wrap"), Col("Their stakes in these peers, added (%)", 16, "pct"), Col("Note", 60, "wrap")]

    def note(p):
        bits = [f"Same fund family ({p['family']}), so one manager"] if p["same_family"] else []
        if p.get("combined_pct") is None:
            bits.append("Stakes not known")
        return ". ".join(bits)
    rows = [[pretty(p["a"]), pretty(p["b"]), p["shared"], ", ".join(p["peers"]), p.get("combined_pct"), note(p)] for p in co["pairs"]]
    if "investors_considered" in co:
        rows.append(["", "", None, "", None, co_scope_note(co)])
    return Table("Co-investors", cols, rows, freeze_cols=1, csv=False)


from .allotments import _real_date  # noqa: E402


def _phone_text(n) -> str:
    from .contacts import strip_unsafe
    n = strip_unsafe(n, 40)
    if not re.fullmatch(r"0[1-9][\d\s().-]*", n):
        return n
    d = re.sub(r"\D", "", n)
    uk = len(d) in (10, 11) and re.match(r"0(1|2[03489]|3|7[1-57-9]|8)", d)  # 022 and similar are not UK area codes
    return n + (" (UK format, check)" if uk else " (no country code, check)")


def contacts_table(res: dict) -> Table:
    """One row per investor from a contact-finder result: the best email first, then what else the site published, each with its page."""
    from .contacts import _is_press, best_email, strip_unsafe
    from .normalise import normalise_name
    ranked = bool(res.get("investors"))  # a standalone contacts run has no ranking
    cols = [Col("Rank", 6, "int", align="center")] * ranked + [Col("Investor", 30, "wrap"), Col("Website", 16, "link"), Col("Status", 16, "wrap"), Col("Best email", 30, "wrap"), Col("Email type", 22, "wrap"), Col("Other emails (kind, domain)", 38, "wrap"),
            Col("Phone", 18, "wrap"), Col("Contact page", 16, "link"), Col("Pitch or apply page", 18, "link"), Col("Contact form on", 16, "link"), Col("LinkedIn (company)", 18, "link"), Col("X", 12, "link"),
            Col("Email found on", 16, "link"), Col("Note", 50, "wrap")]
    ranks = {normalise_name(i.get("investor") or ""): n for n, i in enumerate(res.get("investors") or [], 1)}
    rows = []
    for c in res.get("contacts") or []:
        ems = c.get("emails") or []
        best = best_email(ems)
        kind = {"generic": "Generic", "named": "Named person"}.get(best["kind"], "") if best else ""
        if best and _is_press(best["email"]):
            kind = "Press"  # for journalists, not a pitch address
        if best and not best.get("same_domain"):
            kind = (kind + ", other domain, check it belongs to the investor").lstrip(", ")
        elif best and best.get("subdomain"):
            kind = (kind + ", on a subdomain of the investor's site").lstrip(", ")
        others = [e for e in ems if e is not best]
        first = lambda k: (c.get(k) or [None])[0]  # noqa: E731
        note = c.get("note", "")
        cap1 = lambda t: t[:1].upper() + t[1:]  # noqa: E731
        if not ems:
            note = ("No email published" + (". " + cap1(note) if note else ""))
        elif best and _is_press(best["email"]):
            sub_page = first("submission_pages")
            note = ("The only email found is a press address, for journalists, not pitches" + (". The site has a pitch or apply page (see the Pitch or apply page column), which is the better route" if sub_page else ". Check the site for a pitch route before using it") + (". " + cap1(note) if note else ""))
        rows.append([ranks.get(normalise_name(c.get("investor", "")))] * ranked + [pretty(c.get("investor", "")), link("Open website", c.get("website")) if c.get("website") else None, c.get("status", ""),
                     best["email"] if best else "no email published", kind,
                     "; ".join(f"{e['email']} ({'generic' if e.get('kind') == 'generic' else 'named'}, {('same domain, subdomain' if e.get('subdomain') else 'same domain') if e.get('same_domain') else 'other domain'})" for e in others),
                     "; ".join(_phone_text(p.get("number")) for p in c.get("phones") or []),
                     link("Open page", first("contact_pages")), link("Open page", first("submission_pages")), link("Open page", first("contact_form_pages")),
                     link("Open LinkedIn", first("linkedin_company")), link("Open X", first("x")), (link("Open page", best["source_url"]) if best.get("source_url") else "page not recorded") if best else None, note])
    return Table("Contacts", cols, rows, freeze_cols=1 + ranked, csv=False)


def intros_table(res: dict) -> Table:
    cols = [Col("Investor", 32, "wrap"), Col("Registered as", 30, "wrap"), Col("Company no.", 12, "id"), Col("Person", 26, "wrap"), Col("Role", 20), Col("Appointed", 13, "date"),
            Col("Companies House", 18, "link"), Col("Note (public Companies House data about named individuals, UK GDPR applies)", 40, "wrap")]
    rows = []
    for e in res.get("intros") or []:
        if not e.get("people") and str(e.get("note", "")).startswith("not looked up"):
            continue  # individuals, platforms and nominees are never looked up: no filler row
        url = link("Open officer list", CH_COMPANY.format(n=e["number"]) + "/officers") if e.get("number") and re.fullmatch(r"[A-Za-z0-9]{1,10}", e["number"]) else None
        if not e.get("people"):
            rows.append([pretty(e["investor"]), pretty(e.get("company") or ""), e.get("number"), None, None, None, url, e.get("note", "")])
        for k, p in enumerate(e.get("people", [])):
            rows.append([pretty(e["investor"]), pretty(e.get("company") or ""), e.get("number"), p["name"], p["role"].capitalize(), p.get("appointed"), url, e.get("note", "") if k == 0 else ""])
    return Table("Warm intros", cols, rows, freeze_cols=1, csv=False)


def news_table(res: dict) -> Table:
    cols = [Col("Investor named", 28, "wrap"), Col("Companies mentioned", 11, "int"), Col("Company", 26, "wrap"), Col("Headline", 60, "wrap"), Col("Date", 13, "date"), Col("Story", 12, "link"), Col("Status", 20)]
    rows = []
    for inv in res.get("news_investors", []):
        for e in inv.get("evidence", []):
            rows.append([pretty(inv.get("investor", "")), inv.get("companies_mentioned"), short_company(e.get("company", "")), e.get("headline", ""), e.get("date"),
                         link("Read story", e.get("url")), inv.get("status", "")])
    return Table("News investors", cols, rows, freeze_cols=1, csv=False)


def changes_table(res: dict) -> Table:
    cols = [Col("Investor", 34, "wrap"), Col("Change", 26), Col("Before", 14), Col("Now", 14), Col("Note", 60, "wrap")]
    rows = [[pretty(d["investor"]), d["change"], d["before"], d["now"], ""] for d in (res.get("comparison") or {}).get("details", [])]
    rows += [[i["subject"], i["change"], "", "", i["detail"]] for i in (res.get("changes") or {}).get("items", []) if i["type"] != "Investor"]  # peers, share issues and lists
    warns = (res.get("changes") or {}).get("warnings")
    if warns:
        rows.insert(0, ["Read first", "", "", "", " ".join(warns)])  # one header row, so the caution is seen before any row
    elif res.get("changes") is None and (res.get("comparison") or {}).get("note"):
        rows.append(["", "", "", "", _human_note(res["comparison"]["note"])])
    return Table("Changes", cols, rows, freeze_cols=1, csv=False)


def summary_table(res: dict, sm: dict) -> Table:
    cols = [Col("", 5), Col("", 40, "wrap"), Col("", 70, "wrap"), Col("", 11), Col("", 14)]
    rows, st, merges, heights = [], [], [], {}

    def add(style, *cells):
        rows.append(list(cells) + [None] * (5 - len(cells)))
        st.append(style)
    def wide(text):  # one sentence across the table, tall enough to wrap, so it never runs into the row below
        merges.append((len(rows), 1, 4, 14.5 * max(1, -(-len(text) // 160))))
        add("body", None, text)
    add("title", sm["title"])
    add("sub", f"Run on {res['generated']}" if res.get("generated") else "")
    add("blank")
    add("h2", "At a glance")
    for k, v in sm["facts"]:
        add("fact", None, k, v if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v))
    cmp_ = (res.get("comparison") or {}).get("counts")
    if cmp_:
        add("fact", None, "Since the last run", ", ".join(f"{k}: {v}" for k, v in cmp_.items() if v))
        if (res.get("comparison") or {}).get("note"):
            merges.append((len(rows), 1, 4, 16.0 * max(1, -(-len(_human_note(res["comparison"]["note"])) // 120))))
            add("check", "•", "Careful: " + _human_note(res["comparison"]["note"]))
    add("blank")
    add("h2", "Top investors to look at")
    add("head", "Rank", "Investor", "Why they matter", "Peers held", "Largest stake")
    for s in sm["top"]:
        why = why_they_matter(s)
        from .export import _wrapped_lines
        nlines = max(_wrapped_lines(why, cols[2].width * 0.9), _wrapped_lines(pretty(s["investor"]), cols[1].width * 0.8))  # a long name is broken mid-word, so count it by words and breaks
        if nlines > 1:
            heights[len(rows)] = 14.5 * nlines + 2
        add("body", s["display_rank"], pretty(s["investor"]), why, s["peers_held"], pct_text(s["largest_pct"]))
    if not sm["top"]:
        add("body", None, "None found")
    ra, co = recent_activity(res), co_investors(res)
    if ra is not None or not res.get("share_issues"):
        add("blank")
        add("h2", "Recent activity (share issues, last 365 days)")
        if ra is None:
            wide(NEEDS_PRICES)
        for i in top_activity(ra, res, 5):
            txt = recent_item_text(i)
            if len(txt) > 66:
                heights[len(rows)] = 14.0 * -(-len(txt) // 86)
            add("body", None, i["company"], txt)
        if ra is not None and not ra["items"]:
            wide(f"None of the {ra['companies_checked']} peers read show a share issue in the last 365 days.")
        if ra is not None and len(ra["items"]) > 5:
            add("body", None, f"{len(ra['items']) - 5} more on the Recent activity tab")
    if co is not None:
        add("blank")
        add("h2", "Investors that hold the same peers (co-investor map)")
        shown = [p for p in co["pairs"] if not p["same_family"]]
        if not co["pairs"]:
            wide(co_none_sentence(co))
        for p in shown[:5]:
            txt = f"both hold {', '.join(p['peers'])} ({_peers(p['shared'])})"
            nm = f"{pretty(p['a'])} and {pretty(p['b'])}"
            if len(txt) > 66 or len(nm) > 38:
                heights[len(rows)] = 14.0 * max(-(-len(txt) // 86), -(-len(nm) // 46))
            add("body", None, nm, txt)
        if len(shown) > 5:
            add("body", None, f"{len(shown) - 5} more on the Co-investors tab")
        nfam = sum(1 for p in co["pairs"] if p["same_family"])
        if nfam:
            add("body", None, f"{nfam} more pair{'s' if nfam != 1 else ''} are funds of one family, so one manager: listed on the Co-investors tab")
        merges.append((len(rows), 1, 4, 15.0 * max(1, -(-len(co_scope_note(co)) // 160))))
        add("check", "•", co_scope_note(co))
    add("blank")
    add("h2", "Check before relying on this")
    total = sum(c.width for c in cols[1:])
    for title, items in sm.get("check_groups") or [("", sm["checks"])]:
        if title:
            add("h3", None, title)
        for c in items:
            merges.append((len(rows), 1, 4, 15.0 * max(1, -(-len(c) // int((total - 4) * 1.3)))))  # measured: about 1.25 characters per width unit
            add("check", "•", c)
    t = Table("Summary", cols, rows, tab_color="2E7D32")
    t.merges, t.heights = merges, heights
    t.row_styles = st
    return t


def build_tables(res: dict, with_tracker: bool = True) -> list:
    """All tabs, in display order. Empty optional tabs (news, intros, share issues, changes) are left out."""
    a = res.get("analysis") or {}
    sc = a.get("scorecard") or scorecard(res)
    q = a.get("peer_quality") or peer_quality(res)
    sm = a.get("summary") or summary(res, sc, q)
    tabs = [summary_table(res, sm), investors_table(res, sc, with_tracker), holdings_table(res), peers_table(res, q)]
    co = co_investors(res)
    for t in (families_table(res) if res.get("fund_families") else None, share_issues_table(res) if res.get("share_issues") else None, recent_activity_table(res) if res.get("share_issues") else None, co_investors_table(res) if co and co["pairs"] else None, intros_table(res) if res.get("intros") else None,
              contacts_table(res) if res.get("contacts") else None, news_table(res) if res.get("news_investors") else None, changes_table(res) if res.get("comparison") else None):
        if t is not None and t.rows:
            tabs.append(t)
    return tabs
