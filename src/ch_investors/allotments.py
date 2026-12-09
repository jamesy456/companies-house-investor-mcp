"""Share-allotment (SH01) filings: what price new shares were issued at, and so roughly how much a round raised.

An SH01 is the form a company files after issuing new shares. It lists each class, the number allotted and the
amount paid per share (nominal value plus any premium). It never names who bought the shares, so this gives the
size and price of a round, not a particular investor's cheque. Only SH01s with a text layer are read (scans are skipped).
"""
from __future__ import annotations

import datetime
import json
import re
import time
from typing import Optional

from .client import DocumentTooLarge
from .extract import PDFResourceLimit, _env_num, pdf_text
from .normalise import nice_date

_FOOTER = re.compile(r"^.*Electronically filed document for Company Number.*$|^.*End of Electronically filed document.*$", re.M)
_CLASS = re.compile(r"Class of Shares:\s*(.+?)\s+Number allotted\s+([\d,]+)")
_DATES = re.compile(r"shares are allotted\s+(\d{2}/\d{2}/\d{4})(?:\s+(\d{2}/\d{2}/\d{4}))?", re.I)
_NUM = r"([\d,]*\.?\d+)"
_TOTALS_HEAD = re.compile(r"Statement of Capital", re.I)
MAX_LINES = 500


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def _iso(d: Optional[str]) -> Optional[str]:
    if not d:
        return None
    dd, mm, yy = d.split("/")
    return f"{yy}-{mm}-{dd}"


def parse_allotment_text(text: str) -> dict:
    """Pure function. Returns {"date_from", "date_to", "lines": [{class, number, currency, nominal, paid, unpaid, cash}]}.

    `cash` is False for a line the form marks as non-cash (bonus or conversion of a loan note); those do not count as money raised.
    """
    text = _FOOTER.sub("", text)
    cut = _TOTALS_HEAD.search(text)
    section = text[:cut.start()] if cut else text
    out = {"date_from": None, "date_to": None, "lines": []}
    m = _DATES.search(section)
    if m:
        out["date_from"], out["date_to"] = _iso(m[1]), _iso(m[2] or m[1])
    starts = list(_CLASS.finditer(section))
    for i, c in enumerate(starts[:MAX_LINES]):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(section)
        block = section[c.end():end]
        cur = re.search(r"Currency:\s*([A-Z]{3})", block)
        nom = re.search(r"Nominal value of each share\s+" + _NUM, block)
        paid = re.search(r"Amount paid:\s*" + _NUM, block)
        unpaid = re.search(r"Amount unpaid:\s*" + _NUM, block)
        if not (cur and paid):
            continue  # a line we cannot read fully is dropped rather than guessed
        if not re.match(r"[A-Za-z]", c[1].strip()) or not re.search(r"[A-Za-z]", c[1]):
            continue  # a class name such as "0 00 A" is garbled text, not a class: drop the line
        cash = bool(re.search(r"No shares allotted other than for cash", block, re.I))  # anything else is bonus or non-cash
        out["lines"].append({"class": " ".join(c[1].split()), "number": int(c[2].replace(",", "")), "currency": cur[1],
                             "nominal": _f(nom[1]) if nom else None, "paid": _f(paid[1]),
                             "unpaid": _f(unpaid[1]) if unpaid else None, "cash": cash})
    return out


def norm_class(name) -> str:
    """Share class name reduced for comparison: 'A Ordinary Shares' and 'A ORDINARY' match."""
    t = re.sub(r"[^A-Z0-9 ]", " ", str(name or "").upper())
    t = re.sub(r"\bSHARES?\b", " ", t)
    return " ".join(sorted(t.split()))  # "Ordinary A" and "A ORDINARY" are the same class


def pick_round(rounds: list, share_class, total_shares, unread_newer=None) -> tuple:
    """Choose the round used to value a holding of `share_class`, or say why none is used.

    Returns (round copy with class_price and class_shares, "") or (None, reason). A value is only given when the newest
    cash round at a real price included the holding's class, nothing newer is unreadable, the round is not tiny next to
    the shares in issue, and its price is not far below an older round of the class (signs of an option exercise). The
    price is the one paid for the holder's own class, never a blend of classes. The safer choice is a blank with a reason.
    """
    cls = norm_class(share_class)
    priced = [r for r in rounds if r.get("price_gbp") and not r.get("at_nominal")]
    if not priced:
        return None, "no share issue at a real price"
    r = priced[0]
    if unread_newer and unread_newer > (r.get("filed") or ""):
        return None, f"a newer share issue (filed {nice_date(unread_newer)}) could not be read, so the latest price is unknown"
    if not cls:
        return None, "share class of the holding not stated"
    b = (r.get("by_class") or {}).get(cls)
    if b and b.get("at_nominal"):
        return None, f"the holding's class ({share_class}) was in the latest issue only at face value, so there is no price"
    if not b:
        return None, f"latest issue was a different share class ({', '.join(r.get('classes') or ['unknown'])}) from the holding ({share_class})"
    older = [x["by_class"][cls]["price"] for x in priced[1:] if cls in (x.get("by_class") or {}) and not x["by_class"][cls].get("at_nominal")]
    if isinstance(total_shares, int) and total_shares > 0 and b["shares"] < 0.005 * total_shares:
        return None, f"latest issue ({b['shares']:,} shares) is tiny next to the {total_shares:,} shares in issue"
    if older and b["price"] < 0.25 * max(older):
        return None, f"latest issue price (£{b['price']:.2f}) is far below an older round (£{max(older):.2f})"
    return {**r, "class_price": b["price"], "class_shares": b["shares"]}, ""


def value_gbp(shares, price):
    """Shares x price in whole pounds, half rounded up (not to even). None when it would be under £1, which is too small to show."""
    from decimal import ROUND_HALF_UP, Decimal
    raw = Decimal(int(shares)) * Decimal(repr(float(price)))
    return int(raw.quantize(Decimal(1), rounding=ROUND_HALF_UP)) if raw >= 1 else None


def summarise_round(parsed: dict) -> dict:
    """Cash raised, shares issued and prices for one SH01, in total and per share class.

    price_gbp is the blend over all classes and is for display only; use by_class[<class>] to value a holding.
    """
    gbp = [l for l in parsed["lines"] if l["currency"] == "GBP" and l.get("cash", False) and l["paid"] > 0 and l["number"] > 0]
    shares = sum(l["number"] for l in gbp)
    total = round(sum(l["number"] * l["paid"] for l in gbp), 2)
    prices = [l["paid"] for l in gbp]
    at_nominal = bool(gbp) and all(l["nominal"] is not None and l["paid"] <= l["nominal"] for l in gbp)
    by_class = {}
    for l in gbp:
        b = by_class.setdefault(norm_class(l["class"]), {"shares": 0, "cash": 0.0, "at_nominal": True})
        b["shares"] += l["number"]
        b["cash"] += l["number"] * l["paid"]
        b["at_nominal"] = b["at_nominal"] and l["nominal"] is not None and l["paid"] <= l["nominal"]
    for b in by_class.values():
        b["price"] = b["cash"] / b["shares"]  # not rounded: rounding to 4 places changes values
    return {"date": parsed.get("date_to") or parsed.get("date_from"), "shares": shares, "cash_total_gbp": total if gbp else None,
            "price_gbp": round(total / shares, 4) if shares else None, "by_class": by_class,
            "at_nominal": at_nominal, "classes": sorted(by_class), "mixed_prices": bool(prices) and max(prices) > 1.5 * min(prices),
            "non_cash_lines": sum(1 for l in parsed["lines"] if not l.get("cash", False) or l["paid"] <= 0),
            "other_currency": sorted({l["currency"] for l in parsed["lines"] if l["currency"] != "GBP"})}


RECENT_WINDOW_DAYS = 365
_PAGE = 100
_MAX_PAGES = 6


def _allotment_date(it: dict):
    """The allotment date a filing-history entry carries in its own description values (no PDF needed), or None."""
    dv = it.get("description_values")
    d = dv.get("date") if isinstance(dv, dict) else None
    return d if _real_date(d) else None


def _real_date(d) -> bool:
    """True for a real calendar date written YYYY-MM-DD (2026-02-30 and 2026-06-99 are not)."""
    if not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        return False
    try:
        datetime.date.fromisoformat(d)
    except ValueError:
        return False
    return True


def _list_sh01(client, number: str, link_for, today=None, info: Optional[dict] = None):
    """All SH01 entries (newest first) covering the last RECENT_WINDOW_DAYS, read from the filing list alone, plus a short record of each recent one.
    Pages through the capital filings until one is older than the window, instead of trusting one fixed-size page."""
    today = today or datetime.date.today()
    cutoff = (today - datetime.timedelta(days=RECENT_WINDOW_DAYS)).isoformat()
    items, seen_tx, start = [], set(), 0
    stopped_early = True
    for _ in range(_MAX_PAGES):
        page = client.filing_history(number, category="capital", limit=_PAGE, **({"start_index": start} if start else {}))
        new = [i for i in page if isinstance(i, dict) and (i.get("transaction_id") or id(i)) not in seen_tx]
        for i in new:
            seen_tx.add(i.get("transaction_id") or id(i))
        items += [i for i in new if i.get("type") == "SH01"]
        dates = [i.get("date") for i in new if _real_date(i.get("date"))]
        if len(page) < _PAGE or not new or (dates and min(dates) < cutoff):
            stopped_early = False
            break
        start += len(page)
    if info is not None:
        info["paging_capped"] = stopped_early  # the last page read still reached into the window, so older filings in it may be missing
    recent, keys = [], set()
    for it in items:
        when, filed = _allotment_date(it), it.get("date") if _real_date(it.get("date")) else None
        ref = when or filed
        if not ref or ref < cutoff or ref > today.isoformat():
            continue
        tx = it.get("transaction_id") or (it.get("links") or {}).get("self", "").rsplit("/", 1)[-1] or None
        dv = it.get("description_values") if isinstance(it.get("description_values"), dict) else {}
        cap = dv.get("capital")
        key = (when, str(cap)) if when and cap else ("tx", tx) if tx else ("item", id(it))  # without a capital figure two same-day allotments cannot be told apart, so never merge them
        if key in keys:
            continue  # the same allotment filed twice
        keys.add(key)
        recent.append({"tx": tx, "date": when, "filed": filed, "link": link_for(number, tx) if tx else None})
    return items, recent


def share_issues(client, cache, number: str, link_for, max_filings: int = 3) -> dict:
    """Read the newest SH01s of a company. Never raises: failures become a note.

    Returns {"rounds": [...newest first...], "latest": round-with-price-or-None, "note": str}.
    """
    number = number.strip().upper()
    try:
        info: dict = {}
        items, recent_filings = _list_sh01(client, number, link_for, info=info)
    except Exception as e:  # noqa: BLE001 - one company must not stop the run
        return {"rounds": [], "latest": None, "note": f"could not list share issues ({type(e).__name__})"}
    rounds, skipped, unread_dates, unread_links = [], 0, [], {}
    too_large = 0
    retry_days = _env_num("CH_INVESTORS_RETRY_DAYS", 14.0)
    for it in items[:max_filings]:
        tx = it.get("transaction_id") or (it.get("links") or {}).get("self", "").rsplit("/", 1)[-1]
        links = it.get("links")
        meta = links.get("document_metadata") if isinstance(links, dict) else None
        if not tx or not meta:
            skipped += 1
            unread_dates.append(it.get("date") or ""); unread_links[it.get("date") or ""] = link_for(number, tx) if tx else None
            continue
        cached = cache.allotment(number, tx)
        parsed = None
        if cached is not None:
            fresh = (time.time() - (cached["fetched_at"] or 0)) <= retry_days * 86400
            if cached["status"] == "ok":
                parsed = json.loads(cached["data"])
            elif fresh:
                skipped += 1
                unread_dates.append(it.get("date") or ""); unread_links[it.get("date") or ""] = link_for(number, tx) if tx else None
                continue
        if parsed is None:
            try:
                parsed = parse_allotment_text(pdf_text(client.document_pdf(meta)))
            except Exception as e:  # noqa: BLE001 - corrupt or unreachable document
                skipped += 1
                too_large += isinstance(e, (PDFResourceLimit, DocumentTooLarge))
                unread_dates.append(it.get("date") or ""); unread_links[it.get("date") or ""] = link_for(number, tx) if tx else None
                continue
            if not parsed["lines"]:
                cache.save_allotment(number, tx, it.get("date"), "unreadable", "{}")  # a scan or an odd layout
                skipped += 1
                unread_dates.append(it.get("date") or ""); unread_links[it.get("date") or ""] = link_for(number, tx) if tx else None
                continue
            cache.save_allotment(number, tx, it.get("date"), "ok", json.dumps(parsed))
        rnd = summarise_round(parsed)
        rnd.update({"filed": it.get("date"), "link": link_for(number, tx), "tx": tx})
        if any((r.get("date"), r.get("shares"), r.get("cash_total_gbp")) == (rnd.get("date"), rnd.get("shares"), rnd.get("cash_total_gbp")) and rnd.get("shares") for r in rounds):
            continue  # the same allotment filed again (a re-filing): count it once, the newest filing
        rounds.append(rnd)
    latest = next((r for r in rounds if r["price_gbp"] and not r["at_nominal"]), None)  # shares issued at face value are usually option exercises, not an investor round
    if latest:
        latest["chosen"] = True  # stable marker, survives a JSON round trip
    note = ""
    if not items:
        note = "no share-issue filings found"
    elif skipped:
        note = f"{skipped} share-issue filing(s) could not be read"
        note += f" ({too_large} PDF(s) too large)" if too_large else " (scanned or unusual layout)"
    if items and not latest and not note:
        note = "newest share issues were at face value or non-cash (option exercises or conversions), so no round price"
    unread_newer = max((d for d in unread_dates if d and d > ((rounds[0].get("filed") or "") if rounds else "")), default=None)
    if unread_newer and latest:  # only a priced round can be out of date
        note = (note + "; " if note else "") + f"a newer share issue filed {nice_date(unread_newer)} could not be read, so the latest price may be out of date"
    if info.get("paging_capped"):
        note = (note + "; " if note else "") + f"only the newest {_MAX_PAGES * _PAGE} capital filings were listed, so some share issues in the last 365 days may be missing"
    return {"rounds": rounds, "latest": latest, "note": note, "paging_capped": bool(info.get("paging_capped")), "unread_newer": unread_newer, "unread_newer_link": unread_links.get(unread_newer) if unread_newer else None,
            "recent_filings": recent_filings}
