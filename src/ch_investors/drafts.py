"""Outreach drafts (v0.6.0 step f): one short, plain intro email per top investor, written to a text file. Drafts only.

Nothing is sent, and nothing here can send. Every fact in a draft comes from the run (which peers the investor is listed as a
shareholder of, and the date of that list) or from the sender details you supply. Anything you did not supply stays as a
[PLACEHOLDER] to fill in, and the file starts with the list of placeholders still open. The drafts never say an investor
"invested", "backed" or "recently did" anything: a shareholder list shows who held shares on its date, not why or when they
bought. No flattery, no claims about the investor's strategy, no invented mutual connections.

The recipient line comes from a contact-finder result when you give one. It is the best address the site published, marked as
generic or a named person, and it is a suggestion: you pick the recipient. Check the rules that apply to your recipient
(business email to a person can be personal data) before you send anything yourself.
"""
from __future__ import annotations

import re
from typing import Optional

from .contacts import _is_press, best_email, sanitise_contacts
from .analysis import pretty, scorecard, short_company, KIND_INVESTOR
from .normalise import nice_date, normalise_name
from .views import clean

MAX_DRAFTS = 25
PLACEHOLDERS = {"name": "[YOUR NAME]", "company": "[YOUR COMPANY]", "about": "[ONE OR TWO SENTENCES ON WHAT YOUR COMPANY DOES]", "ask": "[YOUR ASK, for example a 20 minute call]", "contact": "[YOUR CONTACT DETAILS]"}
HEADER = ["DRAFTS ONLY. NOTHING HAS BEEN SENT.",
          "",
          "Each draft uses only facts from the filings read in this run and the details you supplied. Notes marked 'For you' are not part of the email.",
          "A shareholder list shows who held shares on the day it was filed. It does not show who bought, when, or why, so no draft claims an investment.",
          "UK GDPR and PECR: use an address only for what the site publishes it for, a named person or a sole trader is an individual whose data is protected, and these drafts are not sent by this tool.",
          "You choose the recipient and whether to send. The suggested address is only what the investor's own site published."]


def _txt(v, limit: int = 300) -> str:
    return " ".join(str(clean(v) if isinstance(v, str) else "").replace("\r", " ").split())[:limit]


def _sender(sender: Optional[dict]) -> tuple:
    """(values, still_open) with a placeholder for every detail not supplied. Text is kept as given, only whitespace is tidied."""
    s = sender if isinstance(sender, dict) else {}
    vals, open_ = {}, []
    for k in ("name", "company", "about", "ask", "contact"):
        v = _txt(s.get(k), 600)
        if v:
            vals[k] = v
        else:
            vals[k] = PLACEHOLDERS[k]
            open_.append(PLACEHOLDERS[k])
    return vals, open_


def _contact_for(inv: str, contacts: Optional[dict]) -> Optional[dict]:
    if not isinstance(contacts, dict):
        return None
    key = normalise_name(inv)
    for c in contacts.get("contacts") or []:
        if isinstance(c, dict) and isinstance(c.get("investor"), str) and normalise_name(c["investor"]) == key:
            return c
    return None


_GENERIC_TOKENS = {"info", "team", "no", "noreply", "reply", "donotreply", "sales", "press", "office", "support", "hello", "contact", "admin", "enquiries", "enquiry", "general", "mail", "post", "desk", "service", "services", "help", "pitch", "pitches", "submissions", "submit", "apply", "invest", "investor", "investors", "relations", "media", "pr", "marketing", "accounts", "finance", "hr", "careers", "jobs", "legal", "compliance", "registrar", "registrars", "reception", "webmaster", "feedback", "bookings", "events", "partnerships", "deals", "dealflow", "ventures", "capital", "fund", "funds", "operations", "ops", "business", "bd", "hi", "hey", "new", "start", "founders", "founder", "startups", "enquire", "ask", "office", "sayhello", "welcome", "talk", "connect", "de", "van", "von", "der", "den", "di", "da", "del", "du", "le", "la", "el", "al", "bin", "ben", "st", "venture", "partners", "partner", "data", "protection", "stage", "early", "growth", "seed", "angels", "angel", "investments", "investment", "privacy", "dpo", "gdpr", "abuse", "security", "billing", "unsubscribe", "complaints", "news", "newsletter", "editor", "communications", "comms", "recruitment", "recruiting", "people", "talent", "technology", "tech", "digital", "innovation", "research", "analyst", "portfolio", "management", "advisors", "advisers", "advisory", "group", "holdings", "studio", "labs", "lab", "family", "office"}


def _first_name(addr: str) -> str:
    """A first name from first.last@ (letters only, 2 or more each), else empty. Only a guess from the address, so the draft says to check it."""
    parts = addr.split("@")[0].split(".")
    if len(parts) == 2 and all(p.isalpha() and p.isascii() and len(p) >= 2 for p in parts) and not any(p.lower() in _GENERIC_TOKENS for p in parts):
        return parts[0].capitalize()
    return ""


_ASK_FULL = re.compile(r"(I|I'd|I\u2019d|I'm|I\u2019m|I'll|We|We'd|We\u2019d|We'll|Could|Can|Would|Will|Do|Does|Are|Is|Please|Let|Let's|Let\u2019s|Might|May|Should)\b", re.I)
_ASK_QUESTION = re.compile(r"(Could|Can|Would|Will|Do|Does|Are|Is|Might|May|Should)\b", re.I)


_ASK_IMPERATIVE = re.compile(r"(call|email|phone|ring|text|message|reply|write)\s+(me|us|back)\b", re.I)
_ASK_PLAIN_FIRST = {"intro", "introduction", "call", "chat", "catch-up", "meeting", "quick", "short", "brief", "coffee", "demo", "phone", "video"}
_ASK_COUNTABLE = {"call", "chat", "meeting", "intro", "introduction", "conversation", "coffee", "catch-up", "catchup", "demo", "session", "video", "email", "note", "word", "look", "review", "walkthrough", "presentation", "pitch", "link", "slot", "time"}
_ASK_TAIL = {"to", "about", "for", "on", "with", "at", "next", "this", "tomorrow", "so", "and", "or", "in", "from", "before", "after", "when", "if"}


def _article(frag: str) -> str:
    """a or an for the first word of frag, by how it is said: an 8am call, an 11 minute call, an hour-long call, an HR call, a uni call, a user call, a one-hour call."""
    w = frag.split()[0]
    m = re.match(r"\d+", w)
    if m:
        n = m.group()
        return "an" if n[0] == "8" or n in ("11", "18") else "a"  # eight, eighty, eleven, eighteen
    letters = re.sub(r"[^A-Za-z]", "", w)
    if len(letters) > 1 and letters.isupper():
        return "an" if letters[0] in "AEFHILMNORSX" else "a"  # IT, HR, MBA, FAQ by the letter's name; UK, US, VC with a "you" or consonant sound
    lw = w.lower()
    if lw.startswith(("hour", "honest", "honor", "honour", "heir")):
        return "an"
    if lw.startswith(("one", "once", "uni", "use", "usu", "eu", "ubiq", "utilit")):
        return "a"
    return "an" if lw[0] in "aeiou" else "a"


_ASK_AMBIGUOUS = {"may", "will", "might", "can", "do", "does", "is", "are", "should", "could", "would"}
_ASK_BARE_UNIT = re.compile(r"(?:(an?|half an?) )?(hour|minute)", re.I)


def _ask_sentence(ask: str) -> str:
    """The ask as a sentence. A placeholder is used as it is. A full sentence (it starts with I, We, Could, Please and so on) gets a capital and a final
    full stop or question mark if it has none. "Call me" becomes "Please call me.". A fragment such as "a 15 minute call", "Intro call", "10 minutes" or
    "Thursday 3pm call" is wrapped: "I would like to ask for a ...". Only a plain a, an, the, some or one is lowercased: names, days and acronyms keep their capitals."""
    a = " ".join(re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", " ", str(ask)).split())  # no line breaks or control characters in a one-line ask
    if not a or a.startswith("["):
        return ask if not a else a
    second = a.split()[1] if len(a.split()) > 1 else ""
    if _ASK_FULL.match(a) and not (a.split()[0].lower() in _ASK_AMBIGUOUS and second[:1].isdigit()):  # "May 3pm call" is a date, not a question
        a = a[0].upper() + a[1:]
        return a if a[-1] in ".?!" else a + ("?" if _ASK_QUESTION.match(a) else ".")
    frag = a.rstrip(".?! ").strip()
    if not frag:
        return ask
    if _ASK_IMPERATIVE.match(frag):
        return "Please " + frag[0].lower() + frag[1:] + "."
    bu = _ASK_BARE_UNIT.fullmatch(frag)
    if bu:
        return f"I would like to ask for {'half an ' if (bu.group(1) or '').lower().startswith('half') else ('an ' if bu.group(2).lower() == 'hour' else 'a ')}{bu.group(2).lower()} of your time."
    words = frag.split()
    if words[0].lower() in _ASK_PLAIN_FIRST:
        words[0] = words[0].lower()  # "Intro call" is a plain noun phrase; other capitals may be names and stay
        frag = " ".join(words)
    first = words[0]
    head = []
    for w in words:
        if w.lower() in _ASK_TAIL and head:
            break
        head.append(w)
    last = head[-1].lower()  # the noun of "short call to discuss" is "call"
    if first.lower() in ("a", "an", "the", "some", "one"):
        frag = first.lower() + frag[len(first):]
    elif first[0].isdigit():
        if re.fullmatch(r"\d+\s*(minutes|mins|hours|hrs)", frag, re.I):
            frag += " of your time"
        elif len(words) > 1 and words[1].lower() not in ("minutes", "mins", "hours", "hrs"):
            frag = f"{_article(frag)} {frag}"
    elif first.lower().endswith(("'s", "\u2019s")) or last not in _ASK_COUNTABLE:
        pass  # a possessive ("Jane's intro") or a mass noun ("advice") takes no article
    else:
        frag = f"{_article(frag)} {frag}"
    return f"I would like to ask for {frag}."


def _peers_sentence(holdings: list) -> str:
    """'Tiny Rebel (list filed 4 Mar 2025)' joined with 'and'. At most three, then a count."""
    parts = []
    for h in holdings[:3]:
        d = nice_date(h.get("filed")) if h.get("filed") else ""
        parts.append(f"{short_company(h.get('company'))}" + (f" (list filed {d})" if d else ""))
    more = len(holdings) - 3
    if more > 0:
        parts.append(f"{more} other{'s' if more != 1 else ''} in the same sector")
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]


def build_drafts(res: dict, contacts: Optional[dict] = None, sender: Optional[dict] = None, top: int = 5) -> dict:
    """{"text": str, "count": int, "open_placeholders": [...], "investors": [names drafted]}. Raises ValueError on a bad run or count."""
    if not isinstance(res, dict) or not isinstance(res.get("investors"), list):
        raise ValueError("the run must be a rank result with an investors list")
    if isinstance(top, bool) or not isinstance(top, int) or not 1 <= top <= MAX_DRAFTS:
        raise ValueError(f"top must be a whole number from 1 to {MAX_DRAFTS}")
    cards = ((res.get("analysis") or {}).get("scorecard")) if isinstance(res.get("analysis"), dict) else None
    if not isinstance(cards, list):
        cards = scorecard(res)
    if contacts is None and isinstance(res.get("contacts"), list):
        contacts = {"contacts": res["contacts"]}  # supplied to the rank run and saved with it
    if contacts is not None:
        try:
            from .contacts import match_contacts
            rows = sanitise_contacts(contacts)  # a contacts file is outside data: one plain address per row, no line breaks or look-alike characters
            contacts = {"contacts": match_contacts(rows, [i for i in res["investors"] if isinstance(i, dict)])[0]}  # the same matching as rank --contacts-json
        except ValueError as e:
            raise ValueError(f"contacts: {e}") from None
    by_inv = {i.get("investor"): i for i in res["investors"] if isinstance(i, dict)}
    vals, open_ = _sender(sender)
    picked = [c for c in cards if isinstance(c, dict) and c.get("kind") == KIND_INVESTOR and c.get("type") != "individual" and c.get("target_rank") is not None][:top]
    fams = {}
    for c in picked:
        if c.get("family"):
            fams.setdefault(c["family"], []).append(_txt(pretty(c["investor"]), 200))
    blocks, names, missing_to, scans = [], [], 0, 0
    for c in picked:
        name = _txt(pretty(c["investor"]), 200)
        inv = by_inv.get(c["investor"]) or {}
        holds = [h for h in inv.get("holdings") or [] if isinstance(h, dict) and h.get("company")]
        if not holds:
            holds = [{"company": x} for x in c.get("companies") or []]
        if not holds:
            continue
        ct = _contact_for(c["investor"], contacts)
        em = best_email(ct.get("emails")) if ct else None
        if isinstance(em, dict) and isinstance(em.get("email"), str):
            kind = "generic address" if em.get("kind") == "generic" else "NAMED PERSON, use only for what the site publishes it for"
            if em.get("same_domain") is not True:
                kind = "OTHER DOMAIN, check it belongs to the investor; " + kind
            to = f"{_txt(em['email'], 120)}  ({kind}; {('found on ' + _txt(em.get('source_url'), 200)) if em.get('source_url') else 'page not recorded'})"
        else:
            em, to = None, "[NO ADDRESS FOUND]"
            missing_to += 1
        notes = []
        if ct and (ct.get("matched_by") == "fund family" or str(ct.get("note", "")).startswith("matched by fund family")):
            notes.append("The contact details were " + _txt(str(ct.get("note", "")).split(". ", 1)[0] if str(ct.get("note", "")).startswith("matched by fund family") else "matched by fund family", 400) + ". Check they suit this fund.")
        if em and _is_press(em["email"]):
            pitch = next(iter((ct or {}).get("submission_pages") or (ct or {}).get("contact_pages") or []), None)
            notes.append("This is a press or media address, and it was the best the site published. It is meant for journalists, so a pitch may not be read there." + (f" The site also has a page at {_txt(pitch, 200)}: try that first." if pitch else " No pitch or submission page was found."))
        if not em:
            page = next(iter((ct or {}).get("contact_pages") or (ct or {}).get("submission_pages") or []), None)
            notes.append("No email was published. " + (f"Try the page at {_txt(page, 200)}." if page else "Run the contacts command with the investor website, or find a route yourself."))
        if c.get("ocr_holdings"):
            notes.append("Its name was read from a scanned filing and may be misspelt. Check it against the register before sending.")
        if isinstance(c.get("largest_pct"), (int, float)) and not isinstance(c["largest_pct"], bool):
            if c["largest_pct"] > 50:
                notes.append("It holds over 50% of a peer, so it may be a parent company, not an investor.")
            elif c["largest_pct"] > 30:
                notes.append("Large holder (over 30% of a peer): it may be a founder or group company, not a financial investor.")
        others = [x for x in fams.get(c.get("family"), []) if x != name]
        if others:
            notes.append(f"Same fund family as {', '.join(others)}, also drafted here: one manager, so one email may be enough.")
        if c.get("peers_held") == 1:
            notes.append("It is listed on one peer only.")
        label = f"fit {c['fit_score']} {c.get('fit_label', '')}{', capped: only 1 peer' if c.get('fit_capped') else ''}".strip() if c.get("fit_score") is not None else "not scored"
        greet = "Hello,"
        if em and em.get("kind") == "named" and em.get("same_domain") is True:
            fn = _first_name(em["email"])
            if fn:
                greet = f"Hello {fn},"
                notes.append(f"The greeting uses the first name from the address ({em['email'].split('@')[0]}). Check it is right.")
        if c.get("type") == "company":
            notes.append("It is an ordinary company, not a fund: it may be a trade or group holder, not an investor.")
        body = [
            greet,
            "",
            f"I am {vals['name']} at {vals['company']}. {vals['about']}",
            "",
            f"Companies House filings list {name} as a shareholder of {_peers_sentence(holds)}, so I thought you might be a good person to ask.",
            "",
            _ask_sentence(vals["ask"]),
            "",
            *([f"I found your address on {_txt(em['source_url'], 200)}."] if em and em.get("source_url") else (["I found your address on [WHERE YOU FOUND IT]."] if em else [])),
            *([""] if em else []),
            "If this is not relevant, there is no need to reply.",
            "",
            "Thanks,",
            vals["name"],
            vals["contact"],
        ]
        n = len(names) + 1
        if c.get("ocr_holdings"):
            scans += 1
        blocks += ["", "=" * 70, f"{n}. {name}   ({label})", "=" * 70, f"To: {to}", f"Subject: Introduction from {vals['company']}", "", *body]
        if notes:
            blocks += ["", "For you (not part of the email):"] + [f"- {x}" for x in notes]
        names.append(name)
    lines = list(HEADER)
    if open_:
        lines += ["", "Still to fill in before you could use these: " + "; ".join(open_)]
    if scans:
        lines += ["", f"For you: {scans} draft(s) use an investor name read from a scanned filing, so check the spelling (each draft's notes say which)."]
    if missing_to:
        lines += ["", f"{missing_to} draft(s) have no recipient address yet."]
    if not names:
        lines += ["", "No investor with a shareholder list entry was found to draft for."]
    return {"text": "\n".join(lines + blocks) + "\n", "count": len(names), "open_placeholders": open_, "investors": names}
