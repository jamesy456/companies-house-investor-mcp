# companies-house-investor-mcp

An MCP server that answers one question: **who has invested in UK companies like mine?**

Give it a SIC code (or a comparable company). It finds same-sector companies, reads the shareholder lists in their filed Companies House confirmation statements (CS01), and ranks shareholders by how many of those companies they appear in. Companies and investment vehicles by default. Individuals and trusts are hidden unless you ask (`include_individuals`, `include_trusts`).

Companies House's free API has no shareholder endpoint. Full shareholder lists exist only inside filed PDFs, so this tool downloads the PDFs through the Document API and extracts the names.

## Tools

| Tool | What it does |
|---|---|
| `search_companies(query)` | Name search, returns number, name, status |
| `get_shareholders(company_number)` | Shareholders from the newest readable filing, including the source form, date, age and ownership situation. Falls back to PSC control bands when no shareholder list is found. `holder_types` narrows the names allowed by `include_individuals` and `include_trusts`, including employee trusts. |
| `get_control_register(company_number)` | Active PSCs with ownership and voting bands of 25%+ and the chain of majority UK corporate owners (`max_hops` defaults to 3). Individuals are named by default. Set `include_individuals=false` to count them only. |
| `get_charges(company_number)` | Registered charges over a company, newest first, with status and charge holders (`include_satisfied`, default true). |
| `rank_investors(sic_codes / comparable_company, ...)` | The main tool: ranked investors with companies held, share counts, % of shares, filing links |
| `extract_pdf(pdf_base64)` | Parse a CS01 PDF you already have (no API key needed) |
| `export_ranked_investors(..., destination, file_path)` | Same arguments as `rank_investors` (including `force_refresh`, `share_prices`, `officers`) plus `destination` (`csv`, `sheet` or `xlsx`), `sheet_title` and `file_path`. `csv` returns JSON with two CSV texts, `investors_csv` (one row per investor) and `holdings_csv` (one row per holding, with the filing link last). `sheet` creates a new private Google Sheet with tabs Summary, Investors, Holdings, Peers and, when present, Share issues, Warm intros and News leads. `xlsx` writes a formatted workbook to `file_path` (must end in `.xlsx`, never overwrites). `file_path` with any other destination is an error. The Changes tab (comparison with an earlier run) is only available from the command line (`--compare`). |
| `find_investor_contacts(sites)` | Public contact points (emails, phones, contact and pitch pages, LinkedIn or X) from investor websites YOU supply, at most 25. Reads the homepage and up to four contact, about, team or pitch pages per site, obeys robots.txt, one request a second. If robots.txt is refused (often a site's bot protection), the note gives the HTTP status and nothing is fetched. Named emails are personal data (UK GDPR / PECR). |
| `draft_outreach(rank_result_json, contacts_json, ...)` | Short intro email drafts for the top investors of a `rank_investors` result. Text only, nothing is sent. Each draft says only that filings list the investor as a shareholder of a peer, never that they invested; missing details stay as `[PLACEHOLDERS]`. |

`get_shareholders`, `rank_investors` and `export_ranked_investors` default to 4 shareholder documents and 24 OCR pages per company, plus up to 6 more documents for a listed company's last-full-list look-back. Ranking and export can check up to 40 explicit peers regardless of `limit_companies`. The read-only filing research tools keep a local cache. Search, control and charges can initialise it.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env     # add your key, then: set -a; source .env; set +a
pytest
```

Get a free key: register at <https://developer.company-information.service.gov.uk/>, create an application, add a **REST** key. Keep it out of git (`.env` is ignored).

Claude Desktop / Claude Code config (use the absolute path to `ch-investors-mcp` inside the virtualenv you installed into, because those apps do not activate it; needs Python 3.10 or newer):

```json
{ "mcpServers": { "ch-investors": { "command": "/ABSOLUTE/PATH/TO/.venv/bin/ch-investors-mcp", "env": { "COMPANIES_HOUSE_API_KEY": "your-key" } } } }
```

Best flow, a hand-picked peer list (brands you know have raised money):

```bash
ch-investors rank --peers-file examples/peers_uk_drinks_food.txt
```

It prints which Companies House company each line resolved to (check them), which peers had a shareholder list, then investors ranked by how many peers they appear in. Add `--json` for full output with filing links. On a live run with an earlier 10-line version of the sample file, 4 had a readable shareholder list (Cawston Press, Pip & Nut, Huel, Rubies in the Rubble) and the ranking showed Crowdcube in two, plus funds such as Highland Europe, Pembroke VCT, Seedrs Nominees and Catena Capital. BrewDog's filings were not parsed (layout not recognised) and name search picked a wrong company for two lines, so the sample file now uses company numbers there. Ranking by SIC code now checks up to 5 times as many companies and puts those that filed share allotments (SH01, a sign they raised money) first, because most companies in a SIC code are tiny and file no list; a hand-picked peer list still gives the best results. Crowdfunding platforms and nominees rank below real investors and are also listed on their own (`platforms_and_nominees`). Other CLI forms: `ch-investors rank --sic 11070 --companies 15`, `ch-investors rank --comparable "Fever-Tree"`, `ch-investors extract some-cs01.pdf`.

## How it works

1. `advanced-search/companies` by SIC (active companies), or resolve a comparable company to its SIC codes.
2. `filing-history?category=confirmation-statement`, take the newest CS01s.
3. Download the PDF via the Document API (`.../document/{id}/content`, `Accept: application/pdf`).
4. Extract with `pdfplumber` (the "Shareholding N: X ORDINARY shares ... Name: Y" blocks). If the PDF is a scan and `tesseract` + `pdftoppm` are installed, pages are OCR'd as word boxes (TSV) and rebuilt into visual lines, so two-column scans (labels in one column, values in another) keep their rows, and attached "shareholding summary" schedules (a name column and a shares column per class) parse too. When the statement has a single readable filed total, OCR results are only returned when the holder shares add up to it (for schedules: every printed class total and the grand total must match), so a misread or half-read page yields no list. That check cannot run when no single total is readable (several currency totals, or the total itself did not survive OCR); then an OCR list comes back unverified, so treat its counts with care. Last, two optional callbacks you supply: an LLM text callback and a vision callback (see below).
5. Normalise names (`Crowdcube Ltd.` and `CROWDCUBE LIMITED` match), classify (investment vehicle / company / trust / individual), cache in SQLite so each filing is fetched once.
6. Rank across peers.

Network errors (timeouts, resets) are retried like 5xx responses, other HTTP errors become clean messages, and one failing peer is reported in `peers_without_list` instead of losing the run. An explicit peer list is never cut to `limit_companies` (cap 40, with a note). The API key is only ever sent to the Companies House API and document hosts. Rate limits: a sliding window stays under the API's 600 requests per 5 minutes, and 429/5xx responses retry with `Retry-After` and backoff.

## Added in v0.2 to v0.4 (5 Dec 2026)

- **Funding-news leads** for peers with no shareholder list. OFF by default: enable with `funding_news=true`, `--news`, or `CH_INVESTORS_NEWS=1` (an explicit argument beats the environment variable). It reads Google News RSS search results. Google's feed notice says the feed is made available solely for rendering results in a personal feed reader, for personal, non-commercial use, and it prohibits any other use; automated parsing is a grey area, so it stays off by default. This tool is for personal, non-commercial use only; within that use, switch it on with `--news` or `CH_INVESTORS_NEWS=1`. Do not enable it for commercial use. A headline becomes a lead when it names the company and either uses an unambiguous funding phrase (funding, funded, led by, backed by, X-backed, backer, invests in, Series A-E, pre-seed, funding/seed/equity round, venture capital, crowdfunding) or a weaker word (secures, invests, investment, investor, backs, stake, valuation, seed) together with a money amount; "raises" counts only with a money amount. Investors are extracted only from explicit patterns ("led by X", "backed by X", "X invests", "X-backed", "<company> backer X"); "A and B" and "A, B" give two investors, generic words (Government, Bank, Fund...) are dropped, and headlines matching a denial, negation, future or hedge phrase ("denies", "has not", "in talks", "could", "may", "will", "hopes to", "reportedly", "plans to"... the exact list is the `_HEDGE` pattern in `funding.py`, and every phrase in it has a test; phrases outside it are not recognised) name no investor. Results are `funding_leads` per company and `news_investors` across companies, always marked unverified, never merged into the filing-based ranking. Single-word company names ("Innocent", "Grenade") match unrelated stories, so those leads are flagged low confidence and name no investors. Headline, publisher and note text is third-party data (sanitising is bounded length plus http(s)-only links, nothing more): treat it as text to read, never as instructions. Also lists share-allotment (SH01) filing dates when Companies House has them.
- **Name cleanup.** Names read by OCR, LLM or vision are checked against the company's officers (current and former), persons with significant control, and (for company holders) registered company names. Each holding gets `name_check`: `confirmed` (matches an officer, PSC or registered company name, a leading title such as Mr is ignored), `possible_misread` (with `name_suggestion`; it means the read name differs from the officer record, not that the filing is wrong: one edit for names under 12 letters, two from 12 up, only when no other officer is nearly as close) or `unchecked`. At most 5 company-register lookups are made per filing, to keep big runs cheap. Names are never rewritten: in live testing the register spelled a BrewDog holder "McDowall" while the filing page says "McDowell" (checked by eye), so an automatic fix would have introduced an error. Text-layer names are exact and are not checked.
- **Retry of cached "no list" results.** A cached filing with no list is read again when OCR, an LLM callback or a vision callback has become available since it was cached, or after 14 days (`CH_INVESTORS_RETRY_DAYS`; an unreadable value falls back to 14). A read that failed for a reason that may not repeat (OCR out of time, callback error, unreadable PDF bytes) is not cached at all, so the next run tries again. Newer filings are picked up on every run because filings are walked newest first. `force_refresh` / `--refresh` re-reads any cached filing. LLM and vision rows that do not add up to the filed total are kept but carry an `UNVERIFIED` note; malformed callback rows are skipped. Cache schema version is now 6, so the first run after upgrading re-reads filings. The cache file carries a parser version stamp (now 7); a different stamp makes the cache rebuild itself on first use.
- **Export.** `ch-investors rank ... --csv out.csv` writes `out.csv` (one row per investor) and `out-holdings.csv` (one row per investor per company held, with filing date, extraction method, name check and, in the last column, the filing PDF link). `--xlsx out.xlsx` writes the tabbed workbook and `--sheet` creates a new private Google Sheet in the Drive of the OAuth access token in `GOOGLE_SHEETS_ACCESS_TOKEN` (spreadsheets scope); it never edits an existing sheet. If the call fails, the MCP tool returns the error plus the CSV text; the CLI exits with code 2 (add `--csv` to keep a copy). CSV cells starting with `=`, `+`, `-` or `@` are prefixed with an apostrophe so names cannot run as formulas; in the XLSX and Sheet they are stored as text. The Sheets HTTP code is covered by mock tests only and has never been run live; the CSV imports into Sheets directly.

## Added in v0.6.0 (analysis on top of the ranking)

- **Changes since the last run** (`--compare OLD.json --changes FILE`): only what is new. See "v0.6.0 step a" below.
- **Recent activity** (with `--share-prices`): peers that issued shares in the last 365 days, on the Summary, its own tab and the summary Markdown. See "step b".
- **Co-investor map** (always on, `--co-min-shared N`): investors that hold the same peers. See "step c".
- **Fit score** on every company or fund investor, with the working shown. See "step d".

## Optional fallbacks (not required)

When the text layer and OCR both fail, two callbacks can take over, in order:

```python
from ch_investors.extract import extract_from_pdf

ex = extract_from_pdf(
    pdf_bytes,
    llm_fallback=lambda text: your_llm(text),            # -> [{"name": ..., "shares": ..., "share_class": ...}]
    vision_fallback=lambda page_pngs, text: your_vlm(page_pngs, text),  # same rows; gets page images
)
```

Both are plain callables returning rows of `{"name", "shares", "share_class"}`. Neither runs when the free path already read the list, and neither is required: with no callbacks the extractor just reports the filing as unreadable. The vision callback receives the first 12 pages as PNG images at 200 dpi (shareholder schedules can sit several pages in; `CH_INVESTORS_OCR_MAX_PAGES` changes the cap), plus the best-effort text from the text layer or OCR.

## Checks run (the author's own results, not independently audited)

- Current suite (v0.8.5): 1,763 tests pass and 70 are skipped in this public repository. The skipped ones read real Companies House filings that are not included here because they name individuals; the author ran them locally (1,832 passed, 1 skipped, 9 Dec 2026).
- 1328 passing unit tests plus 1 skipped at v0.6.0a16 (87 in tests/test_a14.py, 46 in tests/test_a15.py, 86 in tests/test_a16.py) (tests/test_v05.py has 130 test functions (some parametrised); earlier versions are described as written then). No linter was run on v0.5.x, and the earlier "ruff clean" claim no longer applies, on invented fixtures (mock API, 20 fake companies in tests/conftest.py; later test files cover retry, name checks, news parsing, export and the v0.5 views): ranking, name merging, holdco hops, no-update fallback, scans, rate limit, 429 retry, cache, CLI errors, plus the scan handling below (word-box line rebuilding, summary schedules, OCR checksum rejection, vision fallback, second-filed RP04CS01 statements).
- Live case study (run on the v0.4 code, before the v0.5 layout; the v0.5.1 sample has its own live run), 25 inputs against the real API and real filings (4 Dec 2026). For every list found, the parsed holder count was compared with an independent count from `pdftotext` on the same PDF, every parsed name was searched for in that text, and share sums were compared with the filed total. One document was also checked by eye (Octopus: 7 classes summing to 198,575,078 = the filed total).
  - 20 inputs were real companies resolved correctly. 13 had a readable list (65%). Counting only lists with 5+ holders, 11 of 20 (55%). BrewDog and Tiny Rebel (tested by number) have lists the parser could not read (odd/scanned layout, rejected as "format not recognised" rather than half-read), so 13 of 15 existing lists were read (87%). 6 had no list (Revolut, Moneybox, Oddbox, Innocent, Oxford Nanopore, Fever-Tree: listed, exempt, or no-update filings only).
  - Holder counts matched the PDF on all 13 (Monzo 644, Zopa 348, Tide 229, Paddle 163, Starling 114, Pip & Nut 99, Cawston 51, Rubies 39, Huel 16, Octopus 7, Freetrade 5, GoCardless 1, Graphcore 1). Share sums equal the filed totals (100.0%) wherever a total was in the document.
  - Name search: 3 of 5 hard inputs came back wrong or unresolved (Gousto and Lucky Saint matched unrelated companies, flagged "approximate"; Deliveroo plc matched Deliveroo Limited; "Tiny Rebel Brewing" and a nonsense name were refused). Use company numbers for important lines.
- Bugs found by that study and fixed: historic holders who transferred out were counted as current (Starling double counted); multi-step transfer layouts; LLC/L.P. names classed as individuals; trustee holdings classed as companies; unbounded OCR time; wholly owned companies showed only their parent (now followed up to 3 levels); name search taking the top hit blindly; stale cache after parser changes.
- Bugs found by independent review and fixed (5 Dec 2026): lowercase company numbers silently returned "no list" outside the MCP tool (numbers are now uppercased before every API call); the "no list" note counted one filing more than were actually checked; `extract_pdf` raised a raw exception on invalid base64 (now a clean error message, and line-wrapped base64 is accepted); names containing "trust"/"trustees" with a company suffix ("BrewDog Employee Benefit Trust Limited") were classed as companies and shown even with trusts hidden (now classed as trusts, with exceptions for listed investment trusts and foundation/estate-of company names - see Limits).
- Follow-up study (4 Dec 2026) on the two companies that study could not read, re-tested live with the new scan pipeline and checked by eye against the rendered PDF pages:
  - Tiny Rebel (07582051): its newest full list is a second-filed statement (RP04CS01, 4 Mar 2025), a two-column scan. All 11 holders extracted; every name and count matches the page, and the shares sum to the filed total 13,473 (100%). RP04CS01 filings are now accepted alongside CS01.
  - BrewDog (SC311560, 17 Jan 2025 CS01): not a standard layout at all but an attached lawyer-prepared "SHAREHOLDING SUMMARY" schedule. All 49 listed holders extracted (46 Ordinary A, 3 Preferred C). Parsed rows sum to exactly the printed class totals (43,804,443 and 16,160,849) and the grand total 74,557,515. The Ordinary B class (14,592,223 shares) is listed in the schedule only as "Details on enclosed CD", so those holders are not in the document and are not returned; the extraction note says so. Two OCR letter errors were spotted by eye ("Neil Sumner" read as "Neit Sumner", and "TSG7 A AIV II Holdings" read as "TSG7 A AIV IJ Holdings"); share counts are checksum-verified, names are best-effort.
  - BrewDog's 24 Jan 2024 filing has the same schedule on a noisier scan: the parsed rows summed to 43,804,446 against the printed 43,804,443, so it was rejected rather than returned half-right. A vision fallback (above) is the intended route for that scan.

## What it reads, writes and connects to

- **Reads:** your `COMPANIES_HOUSE_API_KEY` (and, only if you set them, `GOOGLE_SHEETS_ACCESS_TOKEN` and the optional OCR/LLM settings) from the environment. Never from a tool argument.
- **Connects to:** the Companies House API and document API (and the storage host its documents redirect to, without your key); Google News RSS only when `funding_news` is on; Google Sheets only for `destination="sheet"`; and only the investor websites you pass to `find_investor_contacts` (public addresses only, robots.txt obeyed, private and local addresses refused).
- **Writes:** a local cache database (`CH_INVESTORS_DB`), and an `.xlsx` file or new Google Sheet only when you call `export_ranked_investors` with that destination. XLSX exports require a local path and hard-link support, and preserve existing files. Sheet exports always create a new workbook. `draft_outreach` writes text only: nothing is ever sent.
- **Runs:** `pdftoppm` and `tesseract` on downloaded PDFs for OCR, with fixed arguments (no shell).
- **Model-facing output:** holder names, headlines and web text are third-party data. The server tells clients to treat them as data, never as instructions. Every tool except `export_ranked_investors` is annotated read-only.
- **Local cache:** the cache path follows symlinks and uses ambient file permissions. Set `CH_INVESTORS_DB` to a file in a private cache directory.
- **Redirects:** Companies House and News redirects are not host-restricted beyond HTTPX defaults.

## Known limits
- A person is hidden as a personal nominee (when `include_individuals` is false) only if the filed name starts with a personal title (Mr, Mrs, Ms, Dr...) and carries a nominee or agency word, or uses a clear phrase such as "as nominee for" or "acting for". An untitled personal name with other wording, for example "John Example for Westwick Limited", is read as a company and may still show. Real company names containing "RE", "FOR" or "A/C" (for example "Swiss Re Capital Markets Limited") are never hidden for that reason. A titled name with a short company-style ending and an agency word, such as "Professor Joakim Sandberg AB (c/o Westwick Assets Limited)" or a titled person whose surname is "Sa" or "Ab", is ambiguous: it is read as a person and hidden, and this is the one case where a registered company can be hidden by mistake.

- Only companies that must list shareholders, and only statements "with updates" in the checked window, have lists. Many small companies have none.
- Most real investors sit in a holding company, not the trading company. By default a 75%+ company holder is followed up to 3 levels (`follow_parents`); a foreign parent can't be followed.
- Some filings are scans or have an odd layout. The extractor reports "partial parse" or "no list" rather than returning a half-read list. OCR share counts are checksum-verified against the filed total when a single readable total exists, but OCR names are always best-effort: an individual letter can still be misread (one seen in testing), so check a name against the filing before relying on it.
- Name matching is text-based. Similar names can merge, and one investor under two legal entities will not.
- Joint and trustee holdings are kept as one raw name. Names containing "trust" or "trustees" are classed as trusts, and hidden by default, even when they carry a company suffix such as Limited ("BrewDog Employee Benefit Trust Limited", "The Trust Company Limited"). VCT and EIS names ("Octopus Titan VCT", "Pembroke VCT plc", "Mercia EIS Fund") are classed as investment vehicles, with or without a company suffix. Three exceptions: "foundation"/"estate of" names with a company suffix are not trusts ("Foundation Capital LLP" stays a vehicle); a listed investment trust ("Baillie Gifford Trust PLC", "Scottish Mortgage Investment Trust PLC") is classed as an investment vehicle; and a settlement/estate-of/family name always stays a trust ("John Smith Investment Trust Settlement").
- Funding-news leads are headline text only: they can miss investors, mislabel a story, or name a fund that merely commented. Treat them as places to look, not findings.
- Funding-news hedge words also fire inside an investor's name, so a lead naming "Hope Ventures" or "Aims Capital" is dropped (a missed lead, not a wrong one). A capitalised word that follows a name in a headline can attach to it. Check every lead.
- Headlines such as "X secures investment from Y" are not extracted: investors are named only by "led by", "backed by", "X invests", "X-backed" and "<company> backer X". Such a headline can still appear as a lead with no investor named.
- Name checks only help where the person is an officer or PSC of that same company; most holders are neither and stay `unchecked`.
- Companies House data is a filed snapshot, up to a year stale.
- Filing budgets can be set with `CH_INVESTORS_MAX_DOCS`, `CH_INVESTORS_MAX_OCR_PAGES_COMPANY` and `CH_INVESTORS_LOOKBACK_DOCS` (0 turns off the extra look-back). `budget_note` says which older filings were left unread.
- PDF text extraction defaults to 60 pages and 60 seconds per document (`CH_INVESTORS_PDF_MAX_PAGES` and `CH_INVESTORS_PDF_TEXT_BUDGET_SECONDS`). OCR and vision rendering reject pages above 10 million pixels (`CH_INVESTORS_OCR_MAX_RASTER_PIXELS`) and share the OCR time budget (`CH_INVESTORS_OCR_BUDGET_SECONDS`, default 90 seconds). Rendered images are limited to 16 MiB each (`CH_INVESTORS_OCR_MAX_IMAGE_BYTES`) and 64 MiB total per read.
- XLSX export cannot detect Windows mapped network drive letters such as `Z:` in `file_path`. Use a local path.
- The contact finder excludes elements hidden by attributes or inline styles. Elements hidden only by a site's stylesheet classes can still appear in contact results.
- Read-only tools write to the local cache. Ranking is subject to the 40-peer cap and per-company document limits and has no ranking-wide request budget.
- Two-word foreign names whose legal form is also a common initial or name ("Northwind AB", "Ola AS") and company names with no legal form at all ("Acme Conseil") are classed as people and hidden by default. Pass `include_individuals` to see them.
- AR01 and incorporation forms are scans and need OCR, so names from them are best-effort.
- Bulk lists on CD are not available.
- The request budget counts attempts, retries, and pages. HTTP requests made by automatic redirects are outside that count.
- An identical page repeated by the API can be counted as progress and make a register look complete.
- The IN01 F3 parser can miss subscriber rows with share-payment columns or on continuation pages.
- A long scanned AR01 can exceed the OCR page budget and leave no verified list.
- An old PSC exemption statement without a cessation date can still be reported as active when the matching dated exemption has ended.
- A CS01 with a text cover and image-only shareholder schedules can skip OCR and leave an older list marked as the latest.
- A CS01 with readable shareholder rows and a traded-company heading on a scanned page can be mistaken for a full list.
- PSC data is bands of 25%+, not shareholdings; the PSC fallback is labelled and never mixed into holdings or rankings.
- The corporate PSC chain only follows UK-registered owners.
- A listed company's filed list may mainly show settlement depositories or nominees. When an older full list is readable within the filing budget, `get_shareholders` shows it separately. Its investors may have changed since that filing.
- Traded-company disclosures omit holders below 5% of a share class.
- A company name beginning with “Central Depository” can be classified as a nominee even without a securities context.
- A two-word institution name such as a place name followed by “College” can be classified as a person and hidden by default.
- A Dutch address after a legal form is stripped only when the street name is one word.
- A confirmation statement with share capital in two currencies whose blocks print the same total ("Total number of shares: 100" in each) can be rejected as unreconciled, so no list is returned for it.
- On a listed company, "No shareholders hold 5% or more of the listed ordinary shares" is not accepted as an empty 5% disclosure (the word "listed" is treated as a qualifier), so an older list may be shown as context instead.
- A forced re-read that reproduces a cached partial list exactly can still say the re-read failed; the cached rows are kept and correct.

## Data use

Company data is Crown copyright under the Open Government Licence. Shareholder names of individuals are personal data under UK GDPR. This tool hides them (and trusts) by default, and you should not scrape, bulk-export or cold-message individuals from it. Check each lead and the relevant rules (UK GDPR, PECR) before contacting anyone. No LinkedIn or other site automation is included on purpose.

## Licence

MIT. See `LICENSE`.

## Credits

- The original server was built by Instinct.
- James Oyemade (jamesy456) planned and managed the project, directed the testing and decisions, and ran the independent benchmark.
- Claude Code and Codex wrote fixes and improvements. Codex also did most of the independent review. A tool that wrote a change never approved it.

## Change history (v0.4 onward; features above, details here)

v0.7.0:
- `get_shareholders` walks the full filing history (CS01 with updates, AR01, incorporation) newest first, reports source form, date and age, and caps work per company at 4 documents and 24 OCR pages.
- PSC fallback when no list exists: labelled `psc_owners` (25%+ bands), kept out of holdings and rankings. `situation` explains listed plcs, wholly owned and single-owner companies.
- New tools `get_control_register` and `get_charges`, and CLI commands `control` and `charges`.

v0.4:
- Funding news: headlines with negation or hedges (did not / fails to / won't raise, cancels, cannot, cancelled, pulls out, withdraws, collapses, "no ... led by", a trailing "?") name no investor; lowercase "may" hedges; extraction stops at a sentence end, splits "&" only between multi-word names, and keeps "Founders Fund". When every match for a company is a single-word-name match, only the 5 newest low-confidence leads are shown (this caps displayed leads, not searches).
- Client: a non-JSON 200, a JSON list, too many redirects, decoding errors and a bad Retry-After become `CompaniesHouseError`; transport errors are retried; one failing peer is recorded by error type and never aborts a run; the CLI never prints a traceback.
- Refresh: if the newest filing cannot be re-read on `force_refresh` or a due retry, the cached result is kept and a note says so; it never silently falls back to an older list.
- Names: no confirmation on an empty key; titles are stripped only at the start of a name (never a surname); company suffixes are normalised; a bad officer record is skipped.
- Export: sheet grid sized to the data; CSV files are written UTF-8 with BOM by default; Sheets calls retry (narrowed in v0.4.1); `export_ranked_investors` accepts `force_refresh`.
- `__version__`, the User-Agent and pyproject carry one version number (0.6.0a16 now).

v0.4.1:
- Funding news: extraction now refuses a headline that matches any negation, future or hedge phrase. The covered phrases are exactly those in `_HEDGE` and `_MAY` in `funding.py`: has not / hasn't / have not / haven't / never, "not" within 40 characters before led/backed/funded, reject*, turns down, falls through, backs out / backed out, walks away, hopes, looking to, wants, aims, seeking, will, to raise, is/are raising, sources say, says report, pending, subject to, plus the v0.4 list. Phrases outside that list are not recognised, so a leads list is still unverified. A lowercase "may" always hedges; a capitalised "May" hedges only directly before be/raise/close/back/lead/invest/seek, so "in May", "May 2026" and "May Capital" are safe. Matching is case-insensitive (v0.4 missed capitalised hedges such as "Denies"). "A and B" and "A And B" both split into two investors.
- Malformed Companies House JSON: null or non-object items are dropped, and an empty company record or search hit without a number is skipped or raised as `CompaniesHouseError` instead of a `KeyError`.
- CSV (v0.4.1 only, replaced in v0.5.0): an extra text column held `="04019196"` to keep leading zeros. From v0.5.0 the Holdings CSV has one "Company no." column in that form, and the Investors CSV has none.
- Cache: the cache version became 7 (it is 11 from v0.5.5), so older cache files are rebuilt on first use (name keys changed).
- Sheets: creating the sheet is retried on HTTP 429 only (honouring Retry-After); a 5xx or network error on create says a sheet may exist in your Drive, because retrying could leave duplicates. Filling the sheet retries 429 and 5xx. `export_ranked_investors` checks `destination` before the ranking run. The CLI still tries `--sheet` if the `--csv` write fails, and exits 2 if either failed.
- Retry-After of 0 or less waits 1 second; company numbers must be 1 to 10 letters or digits; `CH_INVESTORS_RETRY_DAYS=inf` or nan uses the default 14; `ch-investors extract` exits 2 on a corrupt PDF; "Acme & Co" normalises to ACME.

v0.4.2:
- `ch-investors extract` exits 0 on a valid PDF with no shareholder list and 2 only when the file is corrupt or could not be fully read.
- A capitalised "Will" (like "May") hedges before be/raise/close/back/lead/invest/seek; lowercase "will" and "may" always hedge.
- New hedge words: would, should, expected to, likely to, close to, poised to, nears, weighs, considers, declines, stalls, delays, postpones, shelved, said to be, unconfirmed. Hedge words inside investor names (Hope Ventures, Aims Capital) drop the lead.
- Fixed a dead hedge: "Report: ..." never matched in v0.4.1 because a word boundary cannot sit between ":" and a space.
- A test now proves every hedge phrase is needed by a headline (it removes each in turn); redundant phrases "in talks" and "not backed" were dropped because other rules cover them.
- If filling a new sheet fails, the error includes the sheet's URL so it can be found and deleted.


## v0.5.0: readable export and analyst views

Layout. The old one-row-per-holding CSV is now two files. `--csv out.csv` writes a short investor summary (`out.csv`) and the detail (`out-holdings.csv`). `--xlsx out.xlsx` and `--sheet` write tabs: Summary, Investors, Holdings, Peers, Share issues, Warm intros, News leads, Changes. Header row frozen, set column widths, wrapped notes, filing links as friendly text ("Open filing"). Company numbers are one text column (`="04019196"` in the Holdings CSV) so leading zeros survive. The Investors tab has tracker columns (Contacted?, Date, Owner, Notes), XLSX/Sheet only. `--summary file.md` writes a one-page summary of the run.

New flags: `--xlsx`, `--summary`, `--save-json`, `--compare previous.json`, `--share-prices`, `--officers`. MCP: `rank_investors` and `export_ranked_investors` take `share_prices` and `officers`; `export_ranked_investors` also takes `file_path` and `destination` of csv, sheet or xlsx (xlsx never overwrites a file).

Analyst features: investor scorecard (stake band, peers held, verdict), warm-intro angle (current officers of the top investors that are companies, exact or close name matches only), indicative cheque size, peer-set quality flags, platform/nominee/own-treasury-share flag, run comparison, one-page summary.

Limits.
- The indicative value is shares held times the latest SH01 issue price. It is not what the investor paid and not a valuation. Rounds issued at face value are skipped. Scanned SH01s are skipped. Small issues (under 50,000 pounds) are marked.
- "Typical stage" cannot be derived from Companies House data, so stake band is shown.
- Platform/nominee flags are name heuristics.
- Names are title-cased for reading ("AFP" shows as "Afp"); "Name as filed" has the exact name.
- Officers are public-register names; UK GDPR applies to how you use them.
- Peers cost one extra company call each. Share issues read the newest 3 SH01s per peer.
- The Google Sheets HTTP code is tested with mocks only, not live.


## v0.5.1: fixes after independent review

Values. An indicative value is now blank, with the reason in "Value basis", when: the holding is reached through a parent holding company; the holding spans several share classes or has none stated; the latest cash round was for a different share class; the round is tiny (under 0.5% of the shares in issue); or the round price is under a quarter of an older round of the same class (usually an option exercise). Share splits and consolidations are not detected, so a price from before a split would be wrong. "Filing date" in the Holdings sheet is the date of the CS01 that lists the holder; the value basis can come from a later SH01. The SH01 reader was checked on two real filings (Cawston Press, Pip & Nut; kept in `tests/fixtures`). Other layouts are unverified, and a line it cannot read is dropped.
Ranking. "Combined stake" is now "Sum of stakes" (it adds percentages across different companies, so it is a rough size, not an ownership figure). Platform/nominee detection now needs NOMINEE(S), CUSTODIAN(S), Crowdcube, Seedrs, CROWDFUND* or Asset Match in the name; "Platform", "Crowd" and "Syndicate" alone no longer count. Platforms and nominees sort below real investors in every output. The console and CSV use the same "<0.01%" form.
Compare. Saved JSON records the peer list and options. `--compare` notes when peer sets or options differ, because "New" and "Not in this run" are then partly caused by that. Investors are matched by normalised name.
News. A one-word company name only matches a headline that also has a business or funding word (for example raises, investment, brand, startup, founder, Ltd). A military story that happens to use one of those words could still match.
Layout. Names wrap, Summary prints on one page, the filing link is the last Holdings column, the summary names inactive peers and peers with no share total, individuals are left out of the Top list with a warning.



## v0.5.2: second review round

Values. A holding is valued at the price paid for its own share class in the latest cash round, from the exact cash total over shares (not a blend over classes, and not rounded first). A value is blank, with the reason in "Value basis", when a newer share issue could not be read (a scan), so the latest price may be out of date. A value is flagged, not blanked, when the issue is over 3 years old or is more than 6 months after the shareholder list. The Investors tab shows a total only when every holding of that investor is valued; otherwise the Check column says "value for n of m holdings only". A class name that is garbled text (for example "0 00 A") is dropped. The Peers and Share issues tabs say whether the newest priced issue can be used for values, and why not when it cannot.
Names. "LLC", "LP", "Inc" and other foreign forms are no longer treated as the same company as a UK "Limited" with the same words. Warm intros only use an exact or Limited/Ltd match.
Peers. A peer whose shareholder list is the same list as an earlier peer (an operating company and its holding company both listed) is not counted twice, and says so. Peers that were not found or were cut by the peer-list cap appear on the Peers tab and in the summary checks.
Other. A stake that rounds to nothing is shown as "<0.01%". `--compare` prints a line even when nothing changed. `--sheet` and `destination="sheet"` check for the token before the slow run. The cache version is 8 (older caches are rebuilt). The XLSX uses Calibri throughout, indents every number column, and wraps every name column.

## Command line reference

`ch-investors rank` takes the peers from `--peers-file FILE`, `--peers NAME_OR_NUMBER ...`, `--sic CODE ...` or `--comparable NAME_OR_NUMBER` (at least one). Other options: `--no-follow-parents` (do not hop to a holding company that owns 75% or more), `--json`, `--companies N` (peer limit for SIC or comparable search, default 15; never below the number of listed peers), `--include-individuals`, `--include-trusts`, `--news`, `--refresh`, `--csv FILE`, `--xlsx FILE`, `--summary FILE`, `--save-json FILE`, `--compare FILE`, `--share-prices`, `--officers`, `--sheet`, `--sheet-title TITLE`. `ch-investors extract FILE.pdf` reads one CS01 PDF with no API key.

CSV note: the Holdings CSV writes company numbers as `="04019196"` so Excel and Google Sheets keep the leading zero. Some importers (pandas, some databases) show that text literally; use the XLSX or Sheet if that matters. Cells that start with `=`, `+`, `-` or `@` get a leading apostrophe in the CSV, which you will see as an apostrophe in some programs.

Added after the second review: `--compare` no longer crashes on a hand-edited earlier file (odd shapes are ignored); more hidden characters are stripped from text; the platform list matches "ASSETMATCH", "CROWD FUNDING" and "...NOMINEE..." compounds, and "Custodian" alone no longer marks an investor as a platform; boundary tests pin the tiny-issue (0.5%) and older-round (0.25x) thresholds.


## v0.5.3: third review round

Holders. Companies are no longer hidden as individuals just because the name has no "Limited": AB, AS, OY, KG (upper case, last word only), SPA, PTY, PCC, SICAV and the words PARTNERS, GROUP, HOLDINGS and CONSUMER now mark a company (for example "DSG CONSUMER PARTNERS III", "Beers & Snouts AB"). Names that still look like a business but stay hidden are counted in the Summary checks. A holder printed as "X acting as general partner of FUND A" and "... FUND B" are kept as two investors. If one holder owns every share of a peer, it is treated as a group parent and left out of the ranking (listed in the Summary and on the Peers tab).
Lists. A note that part of a shareholder list is not in the filing (for example a class "listed on an enclosed CD", as with BrewDog's Ordinary B shares) now shows on the Peers tab ("List found?" says Partial) and in the Summary. A peer that only matched by an approximate name is not analysed; it appears under "Not analysed" with the company number to use instead.
Values. Round half up, and a value under £1 is not shown. The Peers and Share issues tabs show each class's own price when the classes were priced differently. A holding whose class was in the latest issue only at face value gets its own reason. A re-filed copy of the same allotment is counted once. Face-value issues are labelled as possibly in pence.
Layout. Number cells are padded so they do not touch the next column. Held via, Suggested spelling and the Role column are wider or wrap. The Summary top list is numbered 1 to n without gaps. "Sum of stakes across peers" says what it is. `--csv-plain-numbers` writes company numbers without the `="..."` wrapper.
Warm intros. Officers are sorted (current directors first, earliest appointed first) before the list is cut, and the Note says "showing 6 of N current officers".
OCR needs the `tesseract` and `pdftoppm` programs on the PATH. BrewDog, Tiny Rebel and Grenade are scans and only read with them; without them they show as "no list".
Not done: a "Suggested spelling" for an OCR misread of a foreign fund ("AIV IJ" for "AIV II") needs a reference list of names, which Companies House does not have for funds outside the UK register.

## v0.5.4: fourth review round

Top list. `--top N` (MCP `top`) sets how many investors to keep (default 25). The cut is no longer silent: the CLI, the Summary and the Peers tab say "showing N of M". Every scanned peer keeps its 3 biggest holders even when that goes past N, so no peer disappears. "Investors found" on the Peers tab counts the full list. Holders with no known % (no filed share total) are ranked by shares, and the row says "% unknown". A list that is 2 or more years old is flagged on the Peers tab.
CLI output. It now prints the same cautions as the Summary (partial list, sole holders, names left out as individuals) and the real reason a peer was not analysed. An approximate name match is no longer reported as "not found".
Peers. "Peers with a readable list" counts peers that gave investors, not sole-holder peers. A `comparable` that only matches approximately is refused with an error: give the exact name or number.
Names. Tighter company detection: AB/AS/OY/KG need 3 or more words (or "&"), and "Smith Family Group", "Mr John Partners", "A.G. Smith", "Kim Oy" stay individuals. Two-word GROUP/HOLDINGS names are treated as individuals and counted in the "may be a company" note. LP names and "acting as ... partner" names are investment vehicles. "Jose De Sa" keeps "Sa". `pretty` keeps McDonald, O'Brien and St. James's.
MCP. `csv_plain_numbers` option, `file_path` must be absolute, both tools return `{"error": ...}` instead of raising. The tab "News investors" lists names found in funding news (it was "Investors").
Changes tab. It needs `--compare` (MCP `compare_with`) and is left out when nothing changed (the Summary still says "Same: N").
Tests. 540 passed in v0.5.4, 568 in v0.5.5, 589 in v0.5.6. v0.5.7 has 599 passed, 1 skipped (the OCR test when Tesseract is missing). v0.6.0a1 (step a) has 607 passed, 1 skipped. v0.6.0a2 (step b) 612. v0.6.0a3 has 617 passed, 1 skipped. v0.6.0a4 (step c) has 621 passed, 1 skipped. v0.6.0a5 (step d, --co-min-shared and round 9 fixes) has 628 passed, 1 skipped. v0.6.0a6 (round 10 fixes) has 643 passed, 1 skipped. v0.6.0a7 (step e) has 692 passed, 1 skipped. v0.6.0a8 (step f) has 712 passed, 1 skipped. v0.6.0a9 has 768 passed, 1 skipped.
Mutation coverage: see the v0.5.5 section.

## v0.5.5: fifth review round

Fund families. Funds are grouped into a family when they are not people or platforms and their names start with the same code that contains a digit (such as TSG7) or the same first two words (such as Highland Europe). It is a name match, so check it. Every fund stays listed on its own row. The Investors tab has a "Fund family" column and there is a "Fund families" tab with a family total and each fund under it. The Summary states the rule. A fund family total adds stakes in different companies, so it is a rough size, not an ownership figure.
Numbers. A percentage is rounded once, half up, from the exact value, so the Sum of stakes, Largest stake and Summary agree (2.4245% shows as 2.42% everywhere). A price shows its third or fourth decimal when two decimals would hide it (£0.523, not £0.52).
Same list. A peer whose shareholder list is the same as another peer's (a holding company hop) is no longer "no list". It has its own field (`peers_same_list`), its own Summary line and the Peers tab says "Same list". It does not count as a flagged peer.
Names. An OCR read of II or III as IJ, IL, I1 and similar is flagged "possible misread" with a suggested spelling (never applied). DSG Consumer Partners III and PCC/SICAV names are investment vehicles, and an LLC with GROUP in the name is treated like an LLC with HOLDINGS. Platforms show no Type (the Kind column says it) and take no rank number.
Command line. `--top` must be 0 or more (0 keeps only each peer's 3 biggest holders), `--companies` and `--min-companies` must be 1 or more (`--min-companies` is new on the CLI). The CLI now refuses to replace an existing output file, like the MCP export, unless you pass `--overwrite`; it checks before the slow run. The MCP export JSON carries a `showing` note ("Showing 25 of 29 ...") outside the CSV text. All MCP tools return `{"error": ...}` when the API key is missing or an argument is nonsense.
Spreadsheet. Summary "At a glance" counts are numbers. Printing: page header with the sheet name, "Page x of y", A3 for the wide tabs, columns with nothing in them are hidden, and row heights are tighter. Share issues has a "Shares issued on" column next to "Filed", and the "newer issue could not be read" row links to that filing. Dates in text read "4 Mar 2025". The Summary and Peers wording avoids CS01, SH01 and OCR, and explains OK / Check / Probably too big or different. Text with control, format, private-use or replacement characters is cleaned.
Cache version is 11.
Mutation coverage (hand-run, full suite per mutant): only the changed code was targeted. See the report for the results. Earlier versions were checked less.
Not done on purpose: nothing was uploaded to Drive.
Mutation results for v0.5.5 (29 hand-made mutants on the changed code, full suite per mutant, no skipping): all killed after tests were added for the ones that first survived (family size and name rules, the OCR numeral rule when the name already matches the register, the over-100% label, the unread-issue link). Two survivors are judged equivalent: the ASCII shortcut in `clean()` (speed only) and the left alignment of Summary numbers (the cell is already left aligned by an earlier rule). Not mutation-checked: the Summary and CLI wording, the print setup beyond paper size and hidden columns, and everything not changed in this version.

## v0.5.6: sixth review round

Fixes only, no new features. Layout: taller header rows and a wider "Sum of stakes" and "Largest stake" column, print area limited to the columns before the tracker columns, Fund families total rows shaded and bold with no sort buttons (so a total is never summed with its funds), one display form for a family name (for example "Highland Europe") everywhere, Peers held centred, "unknown" instead of blank for stakes and values that cannot be worked out, Summary checks grouped under four headings, same-family note in the Top list, rank numbers on the Summary match the Investors tab, a note on the no-cash Share issues row, fund family totals in the Markdown summary.
Fund families: only investment vehicles whose name looks like a fund (fund, LP, series, VCT, a Roman numeral or a number) are grouped, and the Summary says the grouping is a best-effort name match. Totals over 100% are labelled.
CLI: duplicate output paths and missing output folders are refused before the run. A blank peer list or a minimum that no investor reaches gives a plain message instead of an empty sheet. Cosmetics: "Mr John Smith", "1 stake", "1 of 10 peers has flags".
Tests. 589 passed, 1 skipped.
Mutation: 33 mutants on the changed code (new tests only, then the full suite for survivors); all killed after tests were added for the survivors.

## v0.5.7: seventh review round

Small polish. Holdings blank cells show "unknown". Value and filing date columns are padded. Percentages are stored rounded in the workbook (no 0.0559999). The Peers tab headline column says "matched on legal name" and shows 0 for a peer that was searched. The Share issues note says there are no prices when no priced issue exists. A list older than 18 months gets a Summary check (and a Peers flag at 18 to 23 months). Fund families: a plain number and LLP are no longer fund signals, a Roman numeral after "Holdings" does not count, O'Neill is one word, and short codes such as 3i group and show as "3i". The CLI stops with exit 2 when the API key is rejected, a peers file with only comments gives a clear message, and the MCP xlsx folder is checked before the run. The joint-holder example in the Summary is quoted and explained.
API key: the key is read with all whitespace removed, because a stored copy had a stray leading tab.
Tests. 599 passed, 1 skipped. Mutation: 18 mutants on the new code (new tests only per mutant, full suite once at the end); all killed after one test was tightened (rounding).

## v0.6.0 step a: changes-only report (version 0.6.0a1)

New `--changes FILE` (needs `--compare`) writes a short Markdown report of what is new since the earlier run: investors that are new, gone or hold more or fewer peers, peers added or removed, peers whose company status changed, new share issues, and newer shareholder lists. Nothing that did not change is listed. A field one run does not have is skipped, not guessed. If the earlier run was made without `--share-prices`, the report says new share issues cannot be listed. If the two runs used different peers or options, it says so, because "New" and "Not in this run" can then be caused by that. The Changes tab in the workbook also carries the non-investor rows. Nothing is sent to anyone.

Monthly re-run recipe (cron or any scheduler; keep the key out of the script file):

```
#!/bin/sh
cd /path/to/work && mkdir -p runs && rm -f runs/new.json
python -m ch_investors.cli rank --peers-file peers.txt --share-prices --officers \
  --compare runs/latest.json --changes runs/changes-$(date +%Y-%m).md \
  --xlsx runs/investors-$(date +%Y-%m).xlsx --save-json runs/new.json \
&& mv runs/new.json runs/latest.json
```

`rm -f runs/new.json` clears a file left by an earlier failed run, which would otherwise make every later run refuse. A rerun in the same month needs `--overwrite` or new file names. The new run is saved to a temporary name and only replaces `latest.json` when the run succeeds. The first month has no earlier run, so run it once without `--compare` and `--changes` to create `latest.json`. Set COMPANIES_HOUSE_API_KEY in the scheduler's environment (whitespace is stripped from the key).

Tests. 607 passed, 1 skipped. Mutation: 19 mutants on the new code (new tests only per mutant, full suite once at the end); 5 survived first, all killed after two tests were added; one mutant pattern did not apply and was skipped.

## v0.6.0 step b: recent activity (version 0.6.0a2)

Needs `--share-prices`. The Summary gets a line "Peers issuing shares, 12 months", the summary Markdown gets a "Recent activity" section, and the workbook gets a "Recent activity" tab: every share issue dated in the 365 days before the run, newest first, with shares, price and cash raised when a price is clear. A newer share-issue filing that could not be read is listed as such, not dropped. A filing does not say who bought, so this is company activity, not investor activity. Only the newest few share-issue filings per company are read, so a very busy company can have more than shown. Face-value issues (usually option exercises) show no cash figure. Nothing is sent to anyone.

Tests. 612 passed, 1 skipped. Mutation: 21 mutants on the new code (new tests only per mutant, full suite once at the end); 4 survived first (unread-filing window edges, cash shown for non-priced issues), all killed after one test was added.

## v0.6.0a3: review fixes for step a

The monthly recipe clears a leftover `runs/new.json`. A peer the earlier run did not read for share issues can no longer show an old issue as new. The Changes report names the peers (for example "New (in Huel, New Co)", "no longer in Brewdog"), has a one-line legend, and puts plain "Read first" warnings near the top (also as the first row of the Changes tab) for different peer lists, different options, or an earlier or current run with no investors, in which case investors are not compared at all. Blank peer numbers are ignored. Test tools (pytest, reportlab) are in the `dev` extra: `pip install -e ".[dev]"`. Tests: 617 passed, 1 skipped.

## v0.6.0 step c: co-investor map (version 0.6.0a4)

Always on, no extra fetch. It uses the shareholder lists already read. Two investors form a pair when both hold shares in at least 2 of the same peers. The Summary Markdown lists the top 5 pairs and the workbook gets a "Co-investors" tab with up to 25 pairs (most shared peers first). People, platforms, nominees and treasury shares are left out, as are investors with no saved holdings. Two funds of one family are marked "same fund family", since they are one manager, and sort after pairs between different managers. Holding shares in the same companies does not mean two investors invested together or in the same round: the lists are dated at different times. Only investors in the export (the top N kept) are compared. Nothing is sent to anyone.

Tests. 621 passed, 1 skipped. Mutation: 21 mutants on the new code (new tests only per mutant, full suite once at the end); 5 survived the first test set (family flag with no family, markdown count and boundary cases, tab note), all killed after two tests were added.

## v0.6.0 step d: fit score and --co-min-shared (version 0.6.0a5)

`--co-min-shared N` (CLI, and `co_min_shared` in the MCP tools) sets how many peers two investors must share to appear as a pair in the co-investor map. Default 2, minimum 1. At 1 the map is large and noisy (many funds sit in the same well known company) and the output says so.

Fit score: every investor that is a company or fund (not a person, platform, nominee or treasury holder) gets a score from 0 to 100, a High, Medium or Low label, and a plain line on how it was built. It is on the Investors tab (score, label, and the "How the score was built" column in the workbook only; the CSV has score and label), in the summary Markdown top list, and explained in the Summary tab's checks. Points: peers held (3 or more 40, two 25, one 10), latest filing age (within 12 months 20, 24 months 12, 36 months 5), largest stake (1% to 25% 20, over 25% to 50% 12, under 1% 8, over 50% 0, unknown 5), and whether a peer the investor holds issued shares in the last 12 months (20; only when `--share-prices` was used, otherwise the score is out of 80). High is 70 or more, Medium 40 to 69. The weights are the author's judgement, not learned from deal outcomes, and a peer's share issue does not show the investor took part. The ranking order is unchanged by the score. Nothing is sent to anyone.

Tests. 628 passed, 1 skipped. Mutation: 24 mutants on the fit score code (new tests only per mutant, full suite once at the end); 1 survived, a defensive guard in the summary text that the Top list cannot reach.

## v0.6.0a5: review fixes for steps b and c

Recent activity now pages through each peer's capital filings until it passes the 365-day window, instead of one page of 25 (a busy peer had most of its share issues cut off, so the "Peers issuing shares" count was low). Every share issue in the window is listed from the filing list with its issue date; only the newest few are opened for shares and price, so the rest say "Filing not read". A filing whose date could not be read is listed as such, and a peer counted from its filing date alone is said so. "Face value" issues now read "Shares issued at face value, likely option exercise, so no price". The Summary tab and Markdown carry the top 5 recent issues and top 5 co-investor pairs (funds of one family are collapsed to one line there). Pairs with equal peers in common are ordered by their combined stake in those peers. The map says it covers only the investors kept in the export, caps at 300 investors, and shows a sentence when there are no pairs. Recent activity and the co-investor map are computed once and saved in the JSON under `analysis`. Without `--share-prices` the Summary says how to get recent activity. `pytest` works from the project root or from `tests/`.

## v0.6.0a6: round 10 review fixes

- Holdings tab, CSV and JSON: "Name as filed" is now the spelling on the filing for that holding (for example "LIMITED CROWDCUBE"), not the merged investor name. Several spellings that merge into one investor show joined with "; ".
- Co-investors tab: with no pairs it is one wide "Note" column holding the two sentences, with no empty headers and no stray cells. With pairs, the scope note is in the Note column and a pair with no known stakes says "Stakes not known" there instead of "unknown" in the number column.
- "N months ago", the fit score recency bands and the stale-list flag now count a month only once its day of the month has come round (25 Jan 2024 is 34 months before 5 Dec 2026, not 35).
- Share issues tab: when no priced issue exists, an unread issue row says "Issue that could not be read", not "Newer issue".
- summary.md no longer says "more on the Recent activity tab", "more pairs on the Co-investors tab" or "listed on the tab" when no workbook or sheet is made in the same run.
- Fit score rule text now says: a holder over 50% scores 0 on stake because it looks like a parent company; the stake is compared as printed to 2 decimal places; scores are scaled to 100 so compare them only within one run (runs with and without share prices use different bases). My own judgement call, flagged: an investor holding only one peer is capped at Medium, because the share-issue bonus could otherwise lift a one-peer investor to High.
- Fit score: an investor with zero or missing holdings is unscored. True/False and NaN/infinite percentages count as unknown. `co_investors(min_shared=...)` rejects 0, negatives, booleans, floats and strings with a ValueError.
- SH01 listing: when the 6-page bound (600 capital filings) is reached while the last page still reaches into the 365-day window, the share issue note says some issues may be missing (`paging_capped` in the JSON). The filing list does not carry the share count, so the same-allotment key stays (allotment date, capital figure); two same-day filings with no capital figure are never merged.
- New tests: co-investor sort direction, the 300 pool cap at 299, 300 and 301, `co_min_shared` through both MCP tools, day-aware months, the fit-score edge cases, the two Co-investors layouts in the xlsx, the dangling-pointer cases, the CLI `tabs` flag, the paging cap and the same-day merge rule.

Tests. 643 passed, 1 skipped. Mutation: 32 mutants on the new code, all killed after tightening tests for 5 that first survived (filed spelling, three tab-pointer guards, the CLI flag, the unknown-stakes note).

## v0.6.0 step e: contact finder (version 0.6.0a7)

New command `ch-investors contacts` and MCP tool `find_investor_contacts`. You give it an investor name and its website (`--site "Acme Capital=https://acme.example"`, repeat it, or `--sites-file` with lines `Investor name | website`). It reads the homepage and up to four contact, about, team or pitch pages of that one site and lists what the site itself publishes: email addresses (marked generic or named person, and whether on the site's own domain), phone numbers, contact pages, pitch or apply pages, contact forms (a page with a form that has a message box) and company LinkedIn and X links. Every item names the page it came from. Output: a table on screen, `--json`, `--save-json`, `--csv`, `--xlsx` (one Contacts tab, links as "Open page"). At most 25 investors per run. Nothing is sent to anyone.

Limits, on purpose:
- No web search and no search key. It reads only the website it is given (the same host, with or without www). Nothing is guessed from name patterns such as first.last@. Personal LinkedIn pages are not collected.
- It obeys robots.txt (a rule for the agent name `ch-investors-contact-finder` wins over the `*` rule). If robots.txt answers 401, 403, a server error or nothing, it fetches nothing else from that site. 404 means no rules.
- One request a second to a host, 10 second timeout, 600 KB per page, 5 pages, 3 redirects, all on the same site. A redirect to another website, a non-standard port or a non-web scheme is not followed.
- Only public hosts: IP addresses, localhost, `.local` names, logins in the address and non-standard ports are refused, and a name that resolves to a private, loopback or link-local address is refused before any request.
- A site that hides its email behind its own protection script is reported as such, and the script is not decoded.
- Named addresses are a person's. The note says to use them only for what the site publishes them for.
- A missing item means it was not on the pages read. A pitch page is found by link wording (pitch, apply, submit, founders, entrepreneurs), so check it; some are tracking redirects.

Live check: Seedcamp (a contact page and two pitch or apply links, no email published), Crowdcube (robots.txt refused automated access, so nothing was fetched), `http://localhost` (refused). Tests: 692 passed, 1 skipped (48 are new, in `tests/test_contacts.py`, all on mocked sites, no network). Mutation: 42 mutants on the new code; 8 survived on the first pass, 7 fixed with tighter tests, 1 was an equivalent guard that I removed from the code.

## v0.6.0 step f: outreach drafts (version 0.6.0a8)

New command `ch-investors drafts` and MCP tool `draft_outreach`. It turns a saved run (`rank --save-json`) into one short intro email draft per top investor, written to a separate text file. Drafts only: the code has no way to send (no mail, network or process imports, and a test checks that).

```
ch-investors drafts --from-json run.json --contacts-json contacts.json --out drafts.txt --top 5 \
  --name "Sam Lee" --company "Oat Co" --about "We make oat drinks sold in 400 UK shops." --ask "Could we have a 20 minute call next week?"
```

Rules:
- The only fact a draft states about the investor is that Companies House filings list it as a shareholder of a peer, with the date the list was filed. It never says the investor invested, backed or recently did anything, because a shareholder list does not show who bought, when or why. No flattery, no guesses about strategy, no invented connections.
- Your name, company, about and ask are used exactly as you give them (whitespace tidied, 600 characters at most). Anything you leave out stays as a visible [PLACEHOLDER], and the file starts with the list of placeholders still open.
- Who is drafted: the top `--top` (1 to 25, default 5) company and fund investors by rank. People, platforms, nominees and treasury shares are skipped.
- The To line is a suggestion from a contacts result: the best address the investor's site published, marked generic or NAMED PERSON, with the page it came from. Only one address is shown. With none, it says [NO ADDRESS FOUND] and the notes point to a contact page if one was found.
- "For you (not part of the email)" notes warn about: a name read from a scan (may be misspelt), a holder over 50% of a peer (may be a parent), funds of one family drafted together (one email may do), and an investor listed on one peer only.
- Text from filings and websites is reduced to one line, so a name cannot add a header line or a second recipient.
- The file is not overwritten unless `--overwrite`, and `--out` cannot be one of the input files.

Tests. 712 passed, 1 skipped (20 new in `tests/test_drafts.py`). Mutation: 36 mutants on the new code; 8 survived on the first pass (the investor-type filter, empty-holdings fallback, the three-peer cut, a redundant name match, the saved-scorecard branch), fixed with tighter tests or by removing the redundant clause, all killed now.

## v0.6.0a9: round 11 fixes and contacts wired into rank

Contacts in rank. `rank --contacts-json FILE` (MCP `contacts_json` on `rank_investors` and `export_ranked_investors`) takes a result saved by the `contacts` command. Nothing is fetched or sent. The file is treated as outside data: only known fields are kept, emails must look like emails, links must be http(s). Rows are matched to the ranked investors by normalised name and put in rank order. A Contacts tab is added, the summary shows "Investors with a published email" and a plain note on personal data, supplied names that match no investor are counted and left out, and the contacts are saved in the run JSON so `drafts` uses them for the To line (an explicit contacts file still wins).

Round 11 fixes. summary.md no longer points at tabs when no workbook or sheet was written, or when that write failed (the peer flags are written out instead). The Holdings header is "Name as read", and a name read from a scan is flagged in the Top list, Fund families and drafts. An indicative value is not shown as a number when the issue price is well after the shareholder list (the text still says what it would be). Small words stay lower case in names ("Rubies in the Rubble"); Brewdog stays "Brewdog" because Companies House files "BREWDOG PLC". A one-peer investor shows "(Medium, capped because only 1 peer)", and the summary says so when every investor holds one peer. No empty Co-investors tab. A "close" name match is no longer tagged (it only means Ltd or punctuation differed). Recent activity top 5 puts priced issues first and peers flagged as too big last. Unreadable or future filing dates count as unknown, not as brand new. One half-up rounding is used for printing and for the fit score. `co_min_shared` is a strict integer over MCP. Recent activity is de-duplicated on the transaction, so a second same-day SH01 is kept. NaN and infinity are ignored in the co-investor map. A boundary test covers a filing exactly on the 365-day cutoff at a page edge.

Found while testing: over the real MCP transport `draft_outreach` rejected `contacts_json` (the transport hands over the parsed object, not the text). All three tools now accept text or an object.

Tests. 768 passed, 1 skipped. 37 mutants of the new code, all killed.

## v0.6.0a10: round 12 fixes

Security: the contact finder now resolves a host once, checks every answer, and connects to that vetted address (a resolver that changes its answer cannot redirect it). It ignores proxy environment variables, reads robots.txt whatever its content type, checks robots.txt again for a same-host redirect, stops after 90 seconds per site, and caps decoded gzip size. A contacts file or contacts argument is cleaned field by field: exactly one address per email, no line breaks, comma lists or direction-control characters, a stricter domain pattern, and the same website rules as the contact finder. A wrong-shaped contacts input now gives an error instead of being ignored.

Contacts and drafts: the best email is chosen by same domain first, then generic first, not by file order. A draft to an address on another domain says "OTHER DOMAIN, check it belongs to the investor". The Contacts tab has a Rank column, "no email published", kind and domain for other emails, and a "check each page" note. Unmatched supplied names are named on the Summary. Phone numbers are de-duplicated across UK formats. Pitch and contact page matching uses whole path segments.

Dates and wording: the list-age flag counts months (a list filed 2024-12-31 is not two years old on 2026-01-01), real dates only, a percentage is rounded once, "(1 peer)", "Peer flags above", one date format (d mmm yyyy), "Read from filing text" and "Read from scan". Large holders (over 30% of a peer) get a soft note. MCP co_min_shared accepts only a whole number from 1 to 100 and returns a JSON error otherwise.

Layout: the Summary prints on as many A4 pages as it needs, one page wide, with a page break before the checks. Row heights are tighter. Fit score header unclipped, Sum of stakes centred.

Known corner: two SH01 filings on the same day are both kept unless they carry the same transaction id.

Tests. 904 passed, 1 skipped in a10. Correction: the first a10 mutation run killed only 12 of 20 mutants. The survivors got tighter tests, but the claim of 'all killed' in the a10 notes was made after that, with a runner that did not include every test file.

## v0.6.0a11: round 13 fixes

Contact finder. The site time cap now also covers waiting for response headers (the request runs in a helper thread that is abandoned when the deadline passes, so a server that drips headers cannot hold a run), robots.txt included, and a whole run stops after 600 seconds. A redirect with an unusable port, an unexpected error or a network error on a later page costs only that page or site: pages already read are kept and the note says so. A redirect from https to http is refused. The other host form (www or not) gets its own robots.txt check. Raw deflate bodies are read. Non-public ranges now include NAT64, 6to4, fec0::/10 and 192.88.99.0/24, and the inner transport also ignores the environment (a bad SSL_CERT_FILE no longer breaks the client).

Supplied contacts. `same_domain` and `kind` in a contacts file are ignored: both are worked out again from the row's own website and the address. A source page on another site is dropped, and a missing one reads "page not recorded". Addresses with %, reserved or numeric-looking domains or punycode are dropped and counted on the Summary. Invisible and direction characters are removed from text and refuse a link. The generic mailbox list is wider (registrars, press, pr, marketing, legal and more). Anything unsure stays "named".

Matching. A supplied manager name such as "Highland Europe" matches a ranked investor when its name starts with those whole words and everything it could match is one fund family. The row goes to the top-ranked fund of that family and says "matched by fund family". An ambiguous name matches nothing and is listed as unmatched on the Summary.

Scores and wording. The "peer issued shares" bonus says "from the filing date only" when the filing was listed but not opened, and is not given for an issue with no date. The Recent activity tab lists priced issues first, grouped by company. Drafts note a holder over 30%. A huge percentage no longer raises an error. A filing on the 31st counts as reaching the last day of a shorter month. The Summary title is "Investor research summary". `rank --contacts-json` prints how many names matched. Drafts and `draft_outreach` give a JSON error for a contacts_json that is not text or an object.

Layout. A Summary table that would split across two pages now starts on a new page (so page 1 can be short). The Holdings "How read" column is wider, the Contacts Email type cell wraps, phone numbers with no country code read "(UK format, check)", and row heights use a word-wrap estimate that allows for capital letters.

Packaging. A setup.cfg and setup.py shim repeat the name, version and entry points, so an old setuptools no longer installs the project as "UNKNOWN 0.0.0". Checked with setuptools 59.6, 68 and 75 (pip install and pip install -e).

Tests. 990 passed, 1 skipped. 41 a11 mutants, tested in groups; survivors got tighter tests and one mutant (a message string) was equivalent.

## v0.6.0a13: round 14 fixes

Contact finder security. Connections are never reused and every request asks the server to close (the connection pool is keyed by address, so a second host on one address could otherwise ride the first host's TLS session). A redirect inside the hop loop no longer skips the robots.txt check, one page yields at most 200 addresses and an address repeated on a page is listed once (a page with tens of thousands of addresses is still fast), and a slow DNS answer is abandoned at the site deadline (the resolver runs in a helper thread). Non-public ranges now also refuse the documentation (3fff::/20) and segment-routing (5f00::/16) space and all of ::/8, after NAT64 answers are unwrapped, so a mapped private address is still caught. A bare shared public domain ending (co.uk, github.io and the like) is refused as a website: it is not one organisation's site. A contacts file that lists the same investor twice keeps the first row and the run result names the duplicates. An email on a subdomain of the investor's site is flagged "on a subdomain of the investor's site" on the Contacts tab.

Matching. A supplied manager name goes to a non-general-partner member of the fund family when there is one, and the note names the exact entity it went to. A family member with no family key of its own (a general partner or manager entity) no longer blocks the match. The longest supplied name is tried first, and a prefix never re-grabs an investor an exact name already took.

Drafts. A named same-domain address greets the first name from the address ("Hello Jane,") with a note to check it. An ask written as a fragment ("a 15 minute call") is wrapped into a sentence; a placeholder or a full sentence is left as it is. An ordinary company gets the "trade or group holder" note. Drafts follow the rank order.

Scores and wording. The "peer issued shares" bonus is 20 when the filing was opened and priced or non-cash, 10 ("half marks") when only its filing date is known, 0 otherwise, and the fit rule text says so. A percentage that is a flag or text, or below zero or above a million, prints blank instead of a number. The recent-filings record keeps only SH01s inside the 365-day window with a readable date. The Summary contacts line reads "N of the M investors you supplied contacts for had a published email" and names up to five unmatched names.

Layout. The Summary sheet breaks to a second page before "Recent activity" only. Wide tabs print at two pages wide with the first two columns repeated. Page margins are narrower. The Contacts Status column wraps. The Warm intros note column header carries the UK GDPR note. The Fund families tab has a "Fund (short)" column (the fund a general partner manages). AFP stays uppercase in names. The general "keep short all-caps words uppercase" idea was declined: words like ONE and THE would come out wrong.

Tests. 1020 passed, 1 skipped, including 30 a12 tests.

## v0.6.0a13: round 15 fixes

Layout. The Summary prints on two pages. Investors platform rows no longer overlap or spill onto an A3 page. The value basis line has one set of brackets. A phone number without a country code is labelled "(no country code, check)" and a UK-format number "(UK format, check)". Contacts prefers a submission or pitch page over a press address and says so. Issue dates read the same across tabs. A duplicate /about-us/ link is dropped, "The" is capitalised at the start of a Contacts note, long Summary lines wrap, tight columns are wider, and the "That is why I am writing to you" line is reworded.

Security. The robots.txt fetch has a recursion guard. A redirect to a URL that carries a user name or password is refused. Public-suffix gaps are closed. The httpx dependency is documented and pinned to a range.

Behaviour. A draft greeting skips the first name when the address is a generic local part (info, hello, team and the like). The ask line handles fragments and full sentences separately. Drafts carry the fund-family note when a contact matched by family. Family matching uses a stem rule: a one-word stem needs a fund number or LP, or a general partner entity. SH01 listing no longer merges filings without an id, ignores impossible dates (2026-02-30) and stops paging at the first page that reaches the 365-day edge. pct_round and pct_text blank out the same values.

Known limit. A supplied family name that is worded like a general partner (GP, GPGP, general partner) goes to the top-ranked member of that family, which can be a general partner entity with no published emails. Check the Contacts note, which names the exact entity.

Tests. Full suite passes, including 86 a13 tests. Mutation pass on the a13 changes: 33 mutants, 3 survived at first and were killed by added tests. Three more survivors were found in round 15 review (arabic-numbered stem, the news@ press local, best_email ordering) and are pinned in a14.

## v0.6.0a14: round 16 fixes

Matching. A supplied full manager name (two or more words) that starts exactly one ranked investor's name matches that investor, so "DSG Consumer Partners" finds DSG Consumer Partners III again. A one-word stem such as "Highland" still needs a real fund family of two or more ranked investors.

Drafts. A draft to a press or media address says so and names the site's pitch or submission page if it has one. The greeting skips first names for common words and particles (de, van, venture, partners, data, early, stage and more). The ask line keeps proper nouns and acronyms ("Thursday 3pm call", "IT call", "Jane's intro"), handles "10 minutes" and "Intro call", and turns "Call me" into "Please call me." Each draft ends with a [YOUR CONTACT DETAILS] placeholder (CLI --contact-details, MCP contact_details) and, when an address was found, an "I found your address on <page>" line. Drafts only, nothing is sent.

Contacts. privacy, dpo, gdpr, data-protection, noreply, no-reply, donotreply, abuse, security, billing, unsubscribe and complaints are generic mailboxes. noreply, abuse, dpo and privacy are never suggested as the best email. A contacts file keeps contact, submission and form pages only on the investor's own site, LinkedIn only on linkedin.com and X only on x.com or twitter.com. Websites such as 0x7f.1, 127.1 and a.b are refused early, and more shared endings are refused (com.ng, co.ke, com.ar, com.co, pythonanywhere.com and others).

Layout and notes. Summary check rows use a tighter height estimate so bullets sit level with their text. The Investors tab Fit and score columns are wider so rows are shorter. The "newer share issue could not be read" clause only appears when a priced round exists.

Files. Every output file (CSV and its -holdings file, JSON, summary, changes report, contacts CSV and JSON, drafts text, workbook) goes through one safe writer (see v0.6.0a16). Install the test extra with pip install -e ".[test]" (or .[dev]); both include reportlab.

Tests. See Checks run.

## v0.6.0a15: round 17 fixes

Files. All output writers now share one safe writer (see the a14 Files note, which now covers every output, not only the workbook).

Contacts. gdpr, data-protection, security, billing, unsubscribe and complaints join noreply, abuse, dpo and privacy as addresses that are never suggested (do-not-reply spelled with dots, dashes or underscores counts too). The live finder reads a LinkedIn company link only on linkedin.com or one of its subdomains, so notlinkedin.com is ignored. A press address is labelled "Press" in Email type, and the Summary line counts only usable addresses: "1 of the 2 investors ... had a published email (1 press only, not counted)".

Drafts. The file header has a UK GDPR and PECR line. The ask line gives bare product names ("Zoom", "Teams", "Meet") no article, and finds the noun in a longer phrase ("short call to discuss" becomes "a short call to discuss"). Limit: if the phrase has no common noun from the built-in list (call, chat, meeting, intro and so on) it is used with no article.

Layout and wording. Summary top-investor rows are tall enough for very long names. "Same family as the other fund" when there is one other fund, "the other 2 funds" when more.

Matching limit. A two-word supplied name that matches two sibling funds (for example Highland Europe) attaches to one row only: the fund-family rule picks one non-general-partner member (else the top-ranked) and the note names it. The other sibling gets no contact row. A full name that starts exactly one ranked investor's name matches that investor and is not labelled a fund family match.

Tests. See Checks run.

## v0.6.0a16: round 18 fixes

Files. Every output is written to a temporary file in the same folder (created exclusively, mode 0600, flushed and fsynced) and then moved into place: without --overwrite by a hard link, which fails if the name exists (a symlink, dangling or not, counts as existing); with --overwrite by os.replace, which replaces a symlink itself and never writes through it. A partial file is never left at the final name and the temporary file is removed on any error. Output files are created with mode 0600 (owner only), including a file that --overwrite replaces. Share a file by changing its mode yourself if you want that. A final path that is a symlink, is not a regular file (a folder, a FIFO), or has more than one hard link is refused with the reason. The same check runs before the slow run for rank, contacts and drafts (and the MCP xlsx tool), with and without --overwrite. The CSV pair is checked up front; if the second file fails to write, the error says the first was already written.

What this does not cover. Protection applies to the final path component only. A symlinked parent folder is followed. Windows junctions and reparse points are not detected. A hard-linked output file is refused rather than replaced. A file system with no hard links falls back to a rename after one more check that the name is free, which leaves a very small window.

Drafts and contacts. The ask line picks a or an by sound for numbers and words (an 8am call, an 11 minute call, an hour-long call, an HR call, a uni call, a one-hour call), a bare "Hour" becomes "an hour of your time", "May 3pm call" is a date and not a question, and line breaks and control characters in the ask are removed. Limit: a phrase with no listed noun still gets no article. These mailboxes are never suggested: postmaster, mailer-daemon, webmaster, legal, compliance, careers, jobs, recruitment, hr, complaint(s), and anything starting noreply, donotreply, dpo or privacy. press-office, press.office and pressoffice count as press.

Layout and wording. Title Case names get a more cautious line estimate, so the Highland GP name fits its row. The Check column on the Investors tab is wider, which trims tall rows. List age on the Peers tab is always in months ("22 months old", "83 months old").

Tests. See Checks run.
