"""Command line: ch-investors rank --sic 11070 | rank --comparable "Fever-Tree" | extract FILE.pdf | control NUMBER | charges NUMBER"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .analysis import investor_kind, pct_text, showing_note
from .client import CompaniesHouseError, MissingApiKey
from .extract import extract_from_pdf


def read_peers_file(path: str) -> list:
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip()
            if line:
                out.append(line)
    return out


def format_table(res: dict) -> str:
    lines = ["Peers resolved (check these are the companies you meant):"]
    lines += [f"  {p['number']}  {p['name']}" + ("" if p.get("match", "exact") in ("exact", "close") else f"   [{p['match']} name match, check]") for p in res.get("peers", [])]
    for u in res.get("unresolved_peers", []):
        if str(u.get("error", "")).startswith("peer list capped"):
            lines.append(f"  NOT ANALYSED ({u['error']}): {u['input']}")
        else:
            lines.append(f"  NOT ANALYSED: {u['input']} ({u.get('error')})")
    if res.get("message"):
        lines.append("\n" + res["message"])
    lines.append(f"\nUsable shareholder list found for {res['peers_with_shareholder_list']} of {res['peers_considered']} peers.")
    for p in res["peers_without_list"]:
        lines.append(f"  no list: {p['name']} ({p['company']})")
    for p in res.get("peers_same_list", []):
        lines.append(f"  same list as {p['same_as']}, counted once: {p['name']} ({p['company']})")
    for p in res["peers_without_list"]:
        for l in p.get("funding_leads", [])[:3]:
            named = f" [names: {', '.join(l['investors_named'])}]" if l["investors_named"] else ""
            lines.append(f"  news lead (unverified) {p['name']}: {l['date']} {l['headline']}{named}")
    lines.append("\nRanked investors (individuals hidden unless --include-individuals):")
    if not res["investors"]:
        lines.append("  none found")
    for i, inv in enumerate(res["investors"], 1):
        held = ", ".join(f"{h['company']}" + (f" {pct_text(h['percent_of_shares'])}" if h.get("percent_of_shares") is not None else "") for h in inv["holdings"])
        kind = " (platform or nominee)" if investor_kind(inv["investor"]) != "Investor" else ""
        lines.append(f"{i:>3}. {inv['investor']} [{inv['type']}]{kind} in {inv['companies_held']}: {held}")
    if res.get("platforms_and_nominees"):
        lines.append("\nPlatforms and nominees in the peers (ranked below real investors above):")
        lines += [f"  {p['investor']} in {p['companies_held']}: {', '.join(p['companies'])}" for p in res["platforms_and_nominees"]]
    cmp_ = res.get("comparison")
    if cmp_:
        changed = {k: v for k, v in cmp_.get("counts", {}).items() if v and k != "Same"}
        lines.append("\nCompared with the earlier run: " + (", ".join(f"{k}: {v}" for k, v in changed.items()) if changed else "no changes") + (f". Careful: {cmp_['note']}" if cmp_.get("note") else ""))
    if showing_note(res, cli=True):
        lines.append("\n" + showing_note(res, cli=True))
    _SHOW = ("Shareholder list may", "Only one shareholder")
    checks = [c for c in ((res.get("analysis") or {}).get("summary") or {}).get("checks", []) if c.startswith(_SHOW) or " left out as " in c]
    if checks:
        lines.append("\nCheck before relying on this:")
        lines += [f"  - {c}" for c in checks]
    lines.append("\n" + " ".join(res["caveats"]))
    return "\n".join(lines)


def _at_least(n: int):
    def conv(v):
        try:
            i = int(v)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{v!r} is not a whole number") from None
        if i < n:
            raise argparse.ArgumentTypeError(f"must be {n} or more")
        return i
    return conv


def _write_text(path: str, text: str, overwrite: bool = False) -> str:
    from .fileio import safe_write_text
    return safe_write_text(path, text, overwrite)


def read_sites_file(path: str) -> list:
    out = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            name, sep, url = line.partition("|")
            if not sep or not name.strip() or not url.strip():
                raise ValueError(f"line {n} is not 'Investor name | website'")
            out.append({"investor": name.strip(), "website": url.strip()})
    return out


def format_contacts(res: dict) -> str:
    lines = []
    for c in res["contacts"]:
        lines.append(f"{c['investor']}: {c['status']}" + (f" ({c['website']})" if c.get("website") else ""))
        for e in c["emails"]:
            lines.append(f"  email {e['email']} [{'generic' if e['kind'] == 'generic' else 'named person'}{'' if e['same_domain'] else ', other domain'}] found on {e['source_url']}")
        for p in c["phones"]:
            lines.append(f"  phone {p['number']} found on {p['source_url']}")
        for label, key in (("contact page", "contact_pages"), ("pitch or apply page", "submission_pages"), ("contact form on", "contact_form_pages"), ("LinkedIn (company)", "linkedin_company"), ("X", "x")):
            for u in c[key]:
                lines.append(f"  {label} {u}")
        if c.get("note"):
            lines.append(f"  note: {c['note']}")
    lines.append("")
    lines += res["caveats"]
    return "\n".join(lines)


def _contacts_cmd(a, ap) -> int:
    sites = []
    for item in a.site:
        name, sep, url = item.partition("=")
        if not sep or not name.strip() or not url.strip():
            print(f"error: --site needs NAME=URL, got {item!r}", file=sys.stderr)
            return 2
        sites.append({"investor": name.strip(), "website": url.strip()})
    if a.sites_file:
        try:
            sites += read_sites_file(a.sites_file)
        except OSError as e:
            print(f"error: cannot read sites file {a.sites_file}: {e.strerror}", file=sys.stderr)
            return 2
        except ValueError as e:
            print(f"error: {a.sites_file}: {e}", file=sys.stderr)
            return 2
    if not sites:
        ap.error("give --site or --sites-file")
    outs = [(l, p) for l, p in (("--csv", a.csv), ("--xlsx", a.xlsx), ("--save-json", a.save_json)) if p]
    seen_paths = {}
    for label, p in outs:
        key = os.path.normcase(os.path.realpath(p))
        if key in seen_paths:
            print(f"error: {label} and {seen_paths[key]} are the same file ({p}); give each output its own name. Nothing was run", file=sys.stderr)
            return 2
        seen_paths[key] = label
        if not os.path.isdir(os.path.dirname(os.path.abspath(p))):
            print(f"error: the folder for {label} does not exist. Nothing was run", file=sys.stderr)
            return 2
        from .fileio import preflight
        why = preflight(p, a.overwrite)
        if why:
            print(f"error: {p} {why}" + ("; choose a new name or add --overwrite" if why == "already exists" else "") + ". Nothing was run", file=sys.stderr)
            return 2
    from .contacts import find_contacts
    from .export import contacts_to_csv, write_contacts_xlsx
    try:
        res = find_contacts(sites)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=1) if a.json else format_contacts(res))
    failed = False
    for label, p, fn in (("JSON", a.save_json, lambda: _write_text(a.save_json, json.dumps(res, indent=1), a.overwrite)),
                         ("CSV", a.csv, lambda: _write_text_bom(a.csv, contacts_to_csv(res), a.overwrite)),
                         ("workbook", a.xlsx, lambda: write_contacts_xlsx(res, a.xlsx, a.overwrite))):
        if not p:
            continue
        try:
            print(f"wrote {fn()}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 - one failed file must not lose the others
            print(f"error: cannot write {label} {p}: {getattr(e, 'strerror', None) or type(e).__name__}", file=sys.stderr)
            failed = True
    return 2 if failed else 0


def _drafts_cmd(a) -> int:
    from .drafts import MAX_DRAFTS, build_drafts

    def load(path, label):
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except OSError as e:
            print(f"error: cannot read {label} {path}: {e.strerror}", file=sys.stderr)
        except ValueError:
            print(f"error: {label} {path} is not valid JSON", file=sys.stderr)
        return None
    if a.top > MAX_DRAFTS:
        print(f"error: --top is at most {MAX_DRAFTS}", file=sys.stderr)
        return 2
    if not os.path.isdir(os.path.dirname(os.path.abspath(a.out))):
        print("error: the folder for --out does not exist", file=sys.stderr)
        return 2
    from .fileio import preflight
    why = preflight(a.out, a.overwrite)
    if why:
        print(f"error: {a.out} {why}" + ("; choose a new name or add --overwrite" if why == "already exists" else ""), file=sys.stderr)
        return 2
    if os.path.realpath(a.out) in {os.path.realpath(p) for p in (a.from_json, a.contacts_json) if p}:
        print("error: --out is one of the input files; give it its own name", file=sys.stderr)
        return 2
    res = load(a.from_json, "--from-json")
    if res is None:
        return 2
    contacts = None
    if a.contacts_json:
        contacts = load(a.contacts_json, "--contacts-json")
        if contacts is None:
            return 2
    try:
        out = build_drafts(res, contacts, {"name": a.name, "company": a.company, "about": a.about, "ask": a.ask, "contact": a.contact_details}, a.top)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        _write_text(a.out, out["text"], a.overwrite)
    except OSError as e:
        print(f"error: cannot write {a.out}: {e.strerror}", file=sys.stderr)
        return 2
    print(f"wrote {a.out}: {out['count']} draft(s). Nothing was sent." + (f" Still to fill in: {'; '.join(out['open_placeholders'])}" if out["open_placeholders"] else ""), file=sys.stderr)
    return 0


def _write_text_bom(path: str, text: str, overwrite: bool = False) -> str:
    from .fileio import safe_write_text
    return safe_write_text(path, text, overwrite, bom=True)


def _lookup_cmd(a) -> int:
    from .client import CompaniesHouseClient
    try:
        client = CompaniesHouseClient()
    except MissingApiKey as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    number = a.number.strip().upper()
    try:
        if a.cmd == "control":
            from .control import control_register
            res = control_register(client, number, a.include_individuals, a.max_hops)
        else:
            from .charges import charges_summary
            res = charges_summary(client, number, not a.outstanding_only)
    except CompaniesHouseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - never show a traceback to the user
        print(f"error: unexpected {type(e).__name__} while reading {number}", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=1))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ch-investors")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rank", help="rank investors across same-sector companies (needs COMPANIES_HOUSE_API_KEY)")
    r.add_argument("--sic", nargs="*")
    r.add_argument("--comparable")
    r.add_argument("--peers", nargs="*", help="company names or numbers to analyse")
    r.add_argument("--peers-file", help="text file, one company name or number per line (# comments allowed)")
    r.add_argument("--no-follow-parents", action="store_true", help="do not hop to a holding company that owns 75%%+")
    r.add_argument("--json", action="store_true", help="print full JSON instead of a table")
    r.add_argument("--companies", type=_at_least(1), default=15, help="how many peer companies to look up when searching by SIC code (default 15)")
    r.add_argument("--top", type=_at_least(0), default=25, help="how many investors to keep (default 25). 0 keeps only each peer's 3 biggest holders, which are always kept")
    r.add_argument("--co-min-shared", type=_at_least(1), default=2, help="co-investor map: pair two investors that hold at least this many of the same peers (default 2; 1 gives a much bigger, noisier map)")
    r.add_argument("--min-companies", type=_at_least(1), default=1, help="only list investors that hold shares in at least this many peers (default 1)")
    r.add_argument("--overwrite", action="store_true", help="replace output files that already exist (otherwise the run stops before it starts)")
    r.add_argument("--include-individuals", action="store_true")
    r.add_argument("--include-trusts", action="store_true")
    r.add_argument("--news", action="store_true", help="add funding-news leads (Google News RSS, personal use) for companies with no shareholder list")
    r.add_argument("--refresh", action="store_true", help="re-read cached filings instead of using the cache")
    r.add_argument("--csv-plain-numbers", action="store_true", help="write company numbers as plain text in the CSV (no =\"...\" wrapper; Excel may then drop a leading zero)")
    r.add_argument("--csv", metavar="FILE", help="also write a CSV with one row per investor, plus FILE-holdings.csv with one row per holding")
    r.add_argument("--xlsx", metavar="FILE", help="also write a formatted Excel workbook (Summary, Investors, Holdings, Peers and more)")
    r.add_argument("--summary", metavar="FILE", help="also write a one-page Markdown summary")
    r.add_argument("--changes", metavar="FILE", help="write a changes-only Markdown report (new investors, peers, share issues, newer lists); needs --compare")
    r.add_argument("--save-json", metavar="FILE", help="save the full result as JSON (use it later with --compare)")
    r.add_argument("--compare", metavar="FILE", help="compare with an earlier run saved by --save-json (or --json output)")
    r.add_argument("--share-prices", action="store_true", help="read share-allotment filings (SH01) for round sizes, prices and indicative holding values (extra downloads)")
    r.add_argument("--officers", action="store_true", help="list current officers of the top 10 investor companies, for warm-intro research")
    r.add_argument("--contacts-json", metavar="FILE", help="a result saved by the contacts command: adds a Contacts tab for the investors in this export and uses it as the suggested recipient in drafts. Nothing is fetched or sent")
    r.add_argument("--sheet", action="store_true", help="also create a new private Google Sheet (needs GOOGLE_SHEETS_ACCESS_TOKEN)")
    r.add_argument("--sheet-title", default="Ranked investors")
    e = sub.add_parser("extract", help="extract shareholders from a local CS01 PDF (no API key needed)")
    e.add_argument("pdf")
    e.add_argument("--include-individuals", action="store_true")
    e.add_argument("--include-trusts", action="store_true")
    c = sub.add_parser("contacts", help="read the public contact pages of investor websites you supply (no search, no key; nothing is sent)")
    c.add_argument("--site", action="append", default=[], metavar="NAME=URL", help="an investor name and its website, e.g. --site 'Acme Capital=https://acme.example'. Repeat for more")
    c.add_argument("--sites-file", metavar="FILE", help="text file, one 'Investor name | website' per line (# comments allowed)")
    c.add_argument("--json", action="store_true", help="print full JSON instead of a table")
    c.add_argument("--csv", metavar="FILE", help="also write a CSV")
    c.add_argument("--xlsx", metavar="FILE", help="also write a one-tab Excel workbook")
    c.add_argument("--save-json", metavar="FILE", help="save the full result as JSON")
    c.add_argument("--overwrite", action="store_true", help="replace output files that already exist")
    d = sub.add_parser("drafts", help="write short intro-email drafts for the top investors of a saved run into a text file (drafts only, nothing is sent)")
    d.add_argument("--from-json", required=True, metavar="FILE", help="a run saved by rank --save-json")
    d.add_argument("--contacts-json", metavar="FILE", help="a result saved by contacts --save-json, used for the suggested recipient")
    d.add_argument("--out", required=True, metavar="FILE", help="the text file to write")
    d.add_argument("--top", type=_at_least(1), default=5, help="how many investors to draft for (default 5, at most 25)")
    d.add_argument("--name", help="your name, used in the email")
    d.add_argument("--company", help="your company name")
    d.add_argument("--about", help="one or two sentences on what your company does, used as written")
    d.add_argument("--contact-details", help="how the investor can reach you (phone, site or address), used as written")
    d.add_argument("--ask", help="what you want from the investor, used as written (for example a short call)")
    d.add_argument("--overwrite", action="store_true", help="replace the output file if it exists")
    k = sub.add_parser("control", help="who controls a company: PSC register and the chain of UK corporate owners (needs COMPANIES_HOUSE_API_KEY)")
    k.add_argument("number")
    k.add_argument("--include-individuals", action="store_true", help="name individual PSCs (personal data)")
    k.add_argument("--max-hops", type=_at_least(0), default=3, help="how many corporate owner levels to follow (default 3)")
    g = sub.add_parser("charges", help="registered charges over a company (needs COMPANIES_HOUSE_API_KEY)")
    g.add_argument("number")
    g.add_argument("--outstanding-only", action="store_true", help="leave out satisfied charges")
    a = ap.parse_args(argv)
    if a.cmd in ("control", "charges"):
        return _lookup_cmd(a)
    if a.cmd == "drafts":
        return _drafts_cmd(a)
    if a.cmd == "contacts":
        return _contacts_cmd(a, ap)
    if a.cmd == "extract":
        try:
            with open(a.pdf, "rb") as fh:
                data = fh.read()
        except OSError as e:
            print(f"error: cannot read {a.pdf}: {e.strerror}", file=sys.stderr)
            return 2
        try:
            ex = extract_from_pdf(data).to_dict(include_individuals=a.include_individuals, include_trusts=a.include_trusts)
        except Exception as e:  # noqa: BLE001
            print(f"error: could not read {a.pdf} ({type(e).__name__})", file=sys.stderr)
            return 2
        print(json.dumps(ex, indent=1))
        if not ex["holdings"] and ex.get("transient"):  # corrupt, unreadable or half-read file: say so and fail. A valid PDF with no list exits 0.
            print(f"error: could not read {a.pdf}: {ex.get('note') or 'unreadable PDF'}", file=sys.stderr)
            return 2
        return 0
    from .client import CompaniesHouseClient
    from .service import InvestorService

    peers = list(a.peers or [])
    if a.peers_file:
        try:
            peers += read_peers_file(a.peers_file)
        except OSError as e:
            print(f"error: cannot read peers file {a.peers_file}: {e.strerror}", file=sys.stderr)
            return 2
    if a.peers_file and not (peers or a.sic or a.comparable):
        print(f"error: no peer companies given: {a.peers_file} has no peers (it is empty, or only blank lines and # comments). Nothing was run", file=sys.stderr)
        return 2
    if not (peers or a.sic or a.comparable):
        ap.error("give --peers-file, --peers, --sic or --comparable")
    from .export import holdings_path as _hp
    outs = [(label, p) for label, p in (("--csv", a.csv), ("--csv holdings file", _hp(a.csv) if a.csv else None), ("--xlsx", a.xlsx), ("--summary", a.summary), ("--save-json", a.save_json), ("--changes", a.changes)) if p]
    seen_paths = {}
    for label, p in outs:  # two outputs on one path would overwrite each other after the slow run
        key = os.path.normcase(os.path.realpath(p))
        if key in seen_paths:
            print(f"error: {label} and {seen_paths[key]} are the same file ({p}); give each output its own name. Nothing was run", file=sys.stderr)
            return 2
        seen_paths[key] = label
    for label, p in outs:
        folder = os.path.dirname(os.path.abspath(p))
        if not os.path.isdir(folder):
            print(f"error: the folder for {label} does not exist ({folder}). Nothing was run", file=sys.stderr)
            return 2
    if a.changes and not a.compare:
        print("error: --changes needs --compare (the earlier run to compare with). Nothing was run", file=sys.stderr)
        return 2
    from .export import holdings_path
    from .fileio import preflight  # same rule as the MCP export: never replace a file silently or write through a link, and say so before the slow run
    taken = [(p, preflight(p, a.overwrite)) for p in (a.csv, holdings_path(a.csv) if a.csv else None, a.xlsx, a.summary, a.save_json, a.changes) if p]
    taken = [(p, w) for p, w in taken if w]
    if taken:
        print("error: " + "; ".join(f"{p} {w}" for p, w in taken) + (". Choose a new name or add --overwrite" if any(w == "already exists" for _, w in taken) else "") + ". Nothing was run", file=sys.stderr)
        return 2
    if a.sheet and not os.environ.get("GOOGLE_SHEETS_ACCESS_TOKEN", "").strip():  # fail before the slow run, not after it
        print("error: --sheet needs GOOGLE_SHEETS_ACCESS_TOKEN (OAuth access token, spreadsheets scope); nothing was run", file=sys.stderr)
        return 2
    previous = None
    if a.compare:
        try:
            with open(a.compare, encoding="utf-8") as fh:
                previous = json.load(fh)
            from .analysis import validate_previous
            validate_previous(previous)
        except (OSError, ValueError) as e:
            print(f"error: cannot use --compare file {a.compare}: {getattr(e, 'strerror', None) or e}", file=sys.stderr)
            return 2
    try:
        svc = InvestorService(CompaniesHouseClient())
    except MissingApiKey as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    contacts = None
    if a.contacts_json:
        try:
            with open(a.contacts_json, encoding="utf-8") as fh:
                contacts = json.load(fh)
        except OSError as e:
            print(f"error: cannot read --contacts-json {a.contacts_json}: {e.strerror}. Nothing was run", file=sys.stderr)
            return 2
        except ValueError:
            print(f"error: --contacts-json {a.contacts_json} is not valid JSON. Nothing was run", file=sys.stderr)
            return 2
    try:
        res = svc.rank_investors(a.sic, a.comparable, max(a.companies, len(peers)), a.include_individuals, a.include_trusts,
                                 peer_companies=peers or None, top=a.top, min_companies=a.min_companies, follow_parents=not a.no_follow_parents,
                                 funding_news=True if a.news else None, force_refresh=a.refresh,
                                 share_prices=a.share_prices, officers=a.officers, compare_with=previous, co_min_shared=a.co_min_shared, contacts=contacts)
    except CompaniesHouseError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - never show a traceback to the user
        print(f"error: unexpected {type(e).__name__} while ranking; try again or re-run with fewer peers", file=sys.stderr)
        return 2
    print(json.dumps(res, indent=1) if a.json else format_table(res))
    if contacts is not None and isinstance(res.get("contacts"), list):
        print(f"contacts: matched {len(res['contacts'])} of the supplied names to ranked investors, {len(res.get('contacts_unmatched') or [])} unmatched", file=sys.stderr)
    from .analysis import summary_markdown
    from .export import SheetsError, create_google_sheet, write_csv, write_xlsx
    failed = False

    def attempt(label, path, fn):
        nonlocal failed
        try:
            print(f"wrote {fn()}", file=sys.stderr)
            return True
        except Exception as e:  # noqa: BLE001 - one failed file must not lose the others: the ranking run is expensive
            print(f"error: cannot write {label} {path}: {getattr(e, 'strerror', None) or type(e).__name__}", file=sys.stderr)
            failed = True
            return False
    if a.save_json:
        attempt("JSON", a.save_json, lambda: _write_text(a.save_json, json.dumps(res, indent=1), a.overwrite))
    if a.csv:
        attempt("CSV", a.csv, lambda: " and ".join(write_csv(res, a.csv, plain_ids=a.csv_plain_numbers, overwrite=a.overwrite)))
    tabs_ok = False  # the summary may point at tabs only if a workbook or sheet was really written
    if a.xlsx:
        tabs_ok = attempt("workbook", a.xlsx, lambda: write_xlsx(res, a.xlsx, a.overwrite)) or tabs_ok
    if a.sheet:
        try:
            made = create_google_sheet(res, a.sheet_title)
            print("Google Sheet: " + made["url"], file=sys.stderr)
            if made.get("warning"):
                print("warning: " + made["warning"], file=sys.stderr)
            tabs_ok = True
        except Exception as e:  # noqa: BLE001 - SheetsError or anything unexpected: message only, no traceback
            e = e if isinstance(e, SheetsError) else SheetsError(f"unexpected {type(e).__name__}")
            print(f"error: {e}", file=sys.stderr)
            failed = True
    if a.summary:
        attempt("summary", a.summary, lambda: _write_text(a.summary, summary_markdown(res, tabs=tabs_ok), a.overwrite))
    if a.changes:
        from .analysis import changes_markdown
        attempt("changes report", a.changes, lambda: _write_text(a.changes, changes_markdown(res), a.overwrite))
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
