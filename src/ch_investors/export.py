"""Export a rank_investors result: CSV (two files), a formatted Excel workbook, or a new Google Sheet.

The tables come from views.py. CSV text with formula prefixes is prefixed with an apostrophe.
The XLSX and Google Sheet writers store text as text (never as a formula); the only formulas they write are the
HYPERLINK cells for filing links, built from URLs that passed a strict check.
"""
from __future__ import annotations

import csv
import datetime
import io
import os
import re
import time
from typing import Optional

import httpx

from .analysis import pct_text
from .client import _retry_after
from .views import Link, Table, build_tables, clean, url_ok

SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"
HEADER_FILL, TRACKER_FILL, BAND_FILL, LINK_BLUE = "1F3864", "375623", "F3F6FA", "0563C1"
VERDICT_FILL = {"OK": "D9EAD3", "Check": "FFF2CC", "Probably too big or different": "F4CCCC"}
FMT = {"pct": '[=0]0.00%_);[<0.00005]"<0.01%"_);0.00%_)', "money": "£#,##0_)", "money2": "£#,##0.00_)", "price": "£#,##0.00##_)", "date": "d mmm yyyy", "int": "#,##0_)"}  # the _) pads the right edge so numbers never touch the next column
_NUM_RE = re.compile(r"[A-Za-z0-9]{1,10}")
_EPOCH = datetime.date(1899, 12, 30)


def safe(v):
    """Neutralise spreadsheet formulas in text taken from filings or headlines (CSV only)."""
    if isinstance(v, str) and (v.startswith(("\t", "\r", "\n"))
                               or v.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))):
        return "'" + v
    return "" if v is None else v


def _date(v) -> Optional[datetime.date]:
    try:
        return datetime.date.fromisoformat(v[:10]) if isinstance(v, str) else None
    except ValueError:
        return None


# -- CSV ---------------------------------------------------------------------------------

def _csv_cell(col, v, plain_ids=False):
    v = clean(v)
    if col.kind == "link":
        return safe(v.url) if isinstance(v, Link) else ""
    if col.kind == "id":
        # ="04019196" keeps the leading zero when Excel or Google Sheets imports the file; the number is letters and digits only.
        if plain_ids:
            return v if isinstance(v, str) and _NUM_RE.fullmatch(v) else ""  # plain text; a program that reads numbers may drop leading zeros
        return f'="{v}"' if isinstance(v, str) and _NUM_RE.fullmatch(v) else ""
    if col.kind == "pct":
        return pct_text(v)
    return safe(v)


def to_csv(res: dict, view: str = "investors", plain_ids: bool = False) -> str:
    """CSV text of the Investors view (one row per investor) or the Holdings view (one row per holding)."""
    name = {"investors": "Investors", "holdings": "Holdings"}.get(view)
    if name is None:
        raise ValueError("view must be 'investors' or 'holdings'")
    t = next(t for t in build_tables(res, with_tracker=False) if t.name == name)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c.header for c in t.cols])
    for r in t.rows:
        w.writerow([_csv_cell(c, v, plain_ids) for c, v in zip(t.cols, r, strict=False)])
    return buf.getvalue()


def holdings_path(path: str) -> str:
    root, ext = os.path.splitext(path)
    return f"{root}-holdings{ext or '.csv'}"


def write_csv(res: dict, path: str, bom: bool = True, plain_ids: bool = False, overwrite: bool = False) -> list:
    """Write path (investors, one row each) and <path>-holdings.csv (one row per holding). A UTF-8 byte-order mark
    makes Excel show names such as "Müller" correctly. Returns both paths."""
    paths = [path, holdings_path(path)]
    from .fileio import preflight, safe_write_text
    for p in paths:  # check both names first, so one bad name does not leave the other file written
        why = preflight(p, overwrite)
        if why:
            raise (FileExistsError if why == "already exists" else OSError)(0, f"{p} {why}")
    for n, (p, view) in enumerate(zip(paths, ("investors", "holdings"), strict=True)):
        try:
            safe_write_text(p, to_csv(res, view, plain_ids), overwrite, bom)
        except OSError as e:
            if n:
                raise OSError(e.errno, f"{e.strerror or e}; {paths[0]} was already written") from e
            raise
    return paths


# -- XLSX --------------------------------------------------------------------------------

SUMMARY_SCALE = 62
WIDE_TAB_UNITS = 190  # column width units above which a tab prints two pages wide


def _row_height(t: Table, r: list) -> Optional[float]:
    lines = 1
    for c, v in zip(t.cols, r, strict=False):
        if c.kind == "wrap" and isinstance(v, str) and v:
            lines = max(lines, _wrapped_lines(v, c.width))
    return 13.8 * lines + 2 if lines > 1 else None


def _wrapped_lines(text: str, width: float) -> int:
    """Lines a cell needs when words wrap greedily. Capital letters are wider than lower case, so mostly capital text gets fewer characters per line."""
    letters = [ch for ch in text if ch.isalpha()]
    upper = bool(letters) and sum(ch.isupper() for ch in letters) / len(letters) > 0.6
    words = text.split()
    titled = bool(words) and sum(w[:1].isupper() for w in words) / len(words) > 0.5  # Title Case names are wider than prose
    cap = max(int(width * (0.85 if upper else 1.0 if titled else 1.2)), 1)  # measured against renders: lower-case prose fits about 1.25 characters per width unit
    lines, cur = 1, 0
    for w in text.split():
        while len(w) > cap:  # a word longer than the line is broken
            lines += 1 if cur else 0
            cur, w = 0, w[cap:]
            lines += 1
        if cur and cur + 1 + len(w) > cap:
            lines += 1
            cur = len(w)
        else:
            cur += (1 if cur else 0) + len(w)
    return lines


def _save_safely(wb, path: str, overwrite: bool) -> None:
    """Write the workbook through the shared safe writer (exclusive create, no symlinks)."""
    from .fileio import safe_write
    buf = io.BytesIO()
    wb.save(buf)
    safe_write(path, buf.getvalue(), overwrite)


def write_xlsx(res: dict, path: str, overwrite: bool = False) -> str:
    return _write_workbook(build_tables(res), path, overwrite=overwrite)


def write_contacts_xlsx(res: dict, path: str, overwrite: bool = False) -> str:
    """One-tab workbook for a contact-finder result (same look as the investor workbook)."""
    from .views import contacts_table
    return _write_workbook([contacts_table(res)], path, "Investor contacts", overwrite=overwrite)


def contacts_to_csv(res: dict) -> str:
    """CSV text of the Contacts table: links become plain URLs."""
    from .views import contacts_table
    t = contacts_table(res)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c.header for c in t.cols])
    for r in t.rows:
        w.writerow([_csv_cell(c, v, False) for c, v in zip(t.cols, r, strict=False)])
    return buf.getvalue()


def _write_workbook(tables: list, path: str, title: str = "Investor research", overwrite: bool = False) -> str:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    wb.remove(wb.active)
    wb.properties.title = title
    wb.properties.creator = "companies-house-investor-mcp"
    thin = Side(style="thin", color="D9DEE7")
    for t in tables:
        ws = wb.create_sheet(t.name)
        ws.sheet_properties.tabColor = t.tab_color
        ws.sheet_view.showGridLines = t.row_styles is None
        n = len(t.cols)
        for i, c in enumerate(t.cols, 1):
            ws.column_dimensions[get_column_letter(i)].width = c.width
        summary_tab = t.row_styles is not None
        if not summary_tab:
            ws.append([c.header for c in t.cols])
            for i, c in enumerate(t.cols, 1):
                h = ws.cell(1, i)
                h.font = Font(name="Calibri", bold=True, color="FFFFFF")
                h.fill = PatternFill("solid", fgColor=TRACKER_FILL if c.tracker else HEADER_FILL)
                h.alignment = Alignment(wrap_text=True, vertical="center")
            ws.row_dimensions[1].height = max(30, 15 * (lambda n: n + 1 if n >= 3 else n)(max(-(-len(c.header) // max(int(c.width * 0.9), 1)) for c in t.cols)) + 4)  # tall enough for the longest header
            ws.freeze_panes = ws.cell(2, t.freeze_cols + 1)
        for ri, r in enumerate(t.rows):
            row = ri + (1 if summary_tab else 2)
            style = t.row_styles[ri] if summary_tab else "body"
            for ci, (c, v) in enumerate(zip(t.cols, r, strict=False), 1):
                cell = ws.cell(row, ci)
                v = clean(v)
                if c.kind == "link":
                    if isinstance(v, Link) and url_ok(v.url):
                        cell.value, cell.hyperlink = v.text, v.url
                        cell.font = Font(name="Calibri", color=LINK_BLUE, underline="single")
                elif c.kind == "pct":
                    cell.value = round(v / 100, 8) if isinstance(v, (int, float)) else (c.blank_text or None)  # no 0.0559999 floats in the file
                    cell.number_format = FMT["pct"]
                elif c.kind in ("money", "money2", "price", "int"):
                    cell.value = v if isinstance(v, (int, float)) and not isinstance(v, bool) else (c.blank_text or None)
                    cell.number_format = FMT[c.kind]
                elif c.kind == "date":
                    d = _date(v)
                    cell.value = d
                    cell.number_format = FMT["date"]
                    cell.alignment = Alignment(horizontal="left", indent=1, vertical="top")
                elif c.kind == "id":
                    cell.value = v if isinstance(v, str) else None
                    cell.number_format = "@"
                else:
                    cell.value = v if v not in (None, "") or not c.blank_text else c.blank_text
                if isinstance(cell.value, str):
                    cell.data_type = "s"  # text stays text: a name starting with "=" must not become a formula
                cell.alignment = Alignment(wrap_text=c.kind == "wrap", vertical="top", indent=cell.alignment.indent,
                                           horizontal="center" if summary_tab and ci in (1, 4) and style == "body" and isinstance(v, int) else cell.alignment.horizontal)
                if summary_tab and style == "fact" and isinstance(cell.value, (int, float)):
                    cell.alignment = Alignment(horizontal="left", vertical="top")  # a number, but it sits under the text labels
                if c.kind in ("money", "money2", "price", "int", "pct") and not summary_tab:
                    cell.alignment = Alignment(horizontal="center" if c.align == "center" else "right", indent=0 if c.align == "center" else 1, vertical="top")  # keeps figures off the next column's text
                if not summary_tab:
                    cell.border = Border(bottom=thin)
                    if ri % 2 == 1:
                        cell.fill = PatternFill("solid", fgColor=BAND_FILL)
                    if c.kind == "verdict" and v in VERDICT_FILL:
                        cell.fill = PatternFill("solid", fgColor=VERDICT_FILL[v])
                    if ri in t.total_rows:
                        cell.fill = PatternFill("solid", fgColor="DCE6F1")
                        cell.font = Font(name="Calibri", bold=True)
            if summary_tab:
                _summary_style(ws, row, style, n, Font, PatternFill, Alignment)
                for (mr, c0, c1, height) in t.merges:
                    if mr == ri:
                        ws.merge_cells(start_row=row, start_column=c0 + 1, end_row=row, end_column=c1 + 1)
                        ws.cell(row, c0 + 1).alignment = Alignment(wrap_text=True, vertical="top")
                        ws.row_dimensions[row].height = height
            h = t.heights.get(ri) if summary_tab else _row_height(t, r)
            if h:
                ws.row_dimensions[row].height = h
        if not summary_tab and t.rows and not t.no_filter:
            ws.auto_filter.ref = f"A1:{get_column_letter(n)}{len(t.rows) + 1}"
        for ci, allowed in t.validations.items():
            dv = DataValidation(type="list", formula1='"' + ",".join(allowed) + '"', allow_blank=True)
            ws.add_data_validation(dv)
            dv.add(f"{get_column_letter(ci + 1)}2:{get_column_letter(ci + 1)}{max(len(t.rows) + 1, 2)}")
        ws.page_setup.orientation = "landscape"
        ws.page_setup.paperSize = ws.PAPERSIZE_A4 if summary_tab or sum(c.width for c in t.cols) <= 150 else ws.PAPERSIZE_A3  # wide tabs print on A3 so the text stays readable
        ws.oddHeader.center.text = "&A"  # the sheet name
        ws.oddFooter.center.text = "Page &P of &N"
        if not summary_tab:
            for i, c in enumerate(t.cols, 1):  # a column with nothing in it (and not a tracker column) is hidden: it only wastes width
                if not c.tracker and t.rows and not any(isinstance(r[i - 1], (int, float)) or (r[i - 1] not in (None, "") if i - 1 < len(r) else False) for r in t.rows):
                    ws.column_dimensions[get_column_letter(i)].hidden = True
        if t.print_cols and t.rows:
            ws.print_area = f"A1:{get_column_letter(t.print_cols)}{len(t.rows) + 1}"  # tracker columns are for typing on screen, not for print
        from openpyxl.worksheet.page import PageMargins
        ws.page_margins = PageMargins(left=0.4, right=0.4, top=0.5, bottom=0.5)
        wide_tab = not summary_tab and sum(c.width for c in t.cols if not c.tracker) > WIDE_TAB_UNITS
        ws.page_setup.fitToWidth = 2 if wide_tab else 1  # a very wide tab prints two pages wide instead of shrinking to about 40%
        ws.page_setup.fitToHeight = 0  # as many pages as the rows need
        if wide_tab:
            ws.print_title_cols = "A:B"  # the rank and investor stay on the second page across
        if summary_tab:
            from openpyxl.worksheet.pagebreak import Break
            rec = next((i for i, r in enumerate(t.rows) if r and isinstance(r[0], str) and r[0].startswith("Recent activity")), None)
            if rec is None:
                rec = next((i for i, r in enumerate(t.rows) if r and isinstance(r[0], str) and r[0].startswith("Investors that hold the same peers")), None)
            if rec:  # page 1: at a glance and the top investors; page 2: recent activity, the co-investor map and the checks
                ws.row_breaks.append(Break(id=rec))
        ws.sheet_properties.pageSetUpPr.fitToPage = not summary_tab
        if summary_tab:
            ws.page_setup.scale = SUMMARY_SCALE  # a fixed scale keeps the manual break and fits the summary on 2 pages
        if not summary_tab:
            ws.print_title_rows = "1:1"
    _save_safely(wb, path, overwrite)
    return path


def _summary_style(ws, row, style, n, Font, PatternFill, Alignment):
    first = ws.cell(row, 1)
    if style == "title":
        first.font = Font(name="Calibri", bold=True, size=16, color=HEADER_FILL)
        ws.row_dimensions[row].height = 26
    elif style == "sub":
        first.font = Font(name="Calibri", italic=True, color="666666")
    elif style == "h2":
        for i in range(1, n + 1):
            ws.cell(row, i).fill = PatternFill("solid", fgColor="DCE6F1")
        first.font = Font(name="Calibri", bold=True, color=HEADER_FILL, size=12)
    elif style == "head":
        for i in range(1, n + 1):
            c = ws.cell(row, i)
            c.font, c.fill = Font(name="Calibri", bold=True, color="FFFFFF"), PatternFill("solid", fgColor=HEADER_FILL)
    elif style == "h3":
        ws.cell(row, 2).font = Font(name="Calibri", bold=True, color=HEADER_FILL)
    elif style == "fact":
        ws.cell(row, 2).font = Font(name="Calibri", bold=True)
        ws.cell(row, 3).alignment = Alignment(horizontal="left", vertical="top")


# -- Google Sheets -----------------------------------------------------------------------

class SheetsError(Exception):
    pass


def _rgb(h: str) -> dict:
    return {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255, "blue": int(h[4:6], 16) / 255}


def _grid(rows: list, ncols: int) -> dict:
    """Sheet size matched to the data, so more than the default 1000 rows fit."""
    return {"rowCount": max(len(rows), 2) + 10, "columnCount": max(ncols, 1)}


def _post(http, url: str, body: dict, sleep, retry_5xx: bool = True) -> httpx.Response:
    """POST with up to 3 retries on 429 (waiting Retry-After when it is a sane number) and, if retry_5xx, on 5xx.

    Creating a sheet is not retried on 5xx: the server may have made the sheet before failing, and a retry
    would leave an orphan duplicate in the user's Drive.
    """
    for attempt in range(4):
        r = http.post(url, json=body)
        if not (r.status_code == 429 or (retry_5xx and r.status_code >= 500)):
            return r
        if attempt < 3:
            sleep(_retry_after(r.headers.get("Retry-After"), 2.0 * (2 ** attempt)))
    return r


def _sheet_url(meta, sid) -> str:
    url = meta.get("spreadsheetUrl") if isinstance(meta, dict) else None
    return url if isinstance(url, str) and url.startswith("https://") else f"https://docs.google.com/spreadsheets/d/{sid}/edit"


def _cell_value(c, v):
    v = clean(v)
    if c.kind == "link":
        return v.text if isinstance(v, Link) and url_ok(v.url) else ""
    if c.kind == "pct":
        return round(v / 100, 8) if isinstance(v, (int, float)) else c.blank_text
    if c.kind in ("money", "money2", "price", "int"):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else c.blank_text
    if c.kind == "date":
        d = _date(v)
        return (d - _EPOCH).days if d else ""
    return "" if v is None else v


def _a1(col: int, row: int) -> str:
    s = ""
    col += 1
    while col:
        col, rem = divmod(col - 1, 26)
        s = chr(65 + rem) + s
    return f"{s}{row}"


def _hyperlink_formula(text: str, url: str) -> str:
    return '=HYPERLINK("' + url + '","' + text.replace('"', "") + '")'


def format_requests(tabs: list, ids: list) -> list:
    """batchUpdate requests: frozen header, widths, wrap, number formats, filter, header colours, tracker drop-downs."""
    reqs = []
    for t, sid in zip(tabs, ids, strict=True):
        n, nrows = len(t.cols), len(t.rows)
        summary_tab = t.row_styles is not None
        top = 0 if summary_tab else 1
        full = {"sheetId": sid, "startRowIndex": 0, "endRowIndex": nrows + top, "startColumnIndex": 0, "endColumnIndex": n}
        props = {"sheetId": sid, "tabColorStyle": {"rgbColor": _rgb(t.tab_color)}}
        fields = "tabColorStyle"
        if not summary_tab:
            props["gridProperties"] = {"frozenRowCount": 1, "frozenColumnCount": t.freeze_cols}
            fields += ",gridProperties.frozenRowCount,gridProperties.frozenColumnCount"
        else:
            props["gridProperties"] = {"hideGridlines": True}
            fields += ",gridProperties.hideGridlines"
        reqs.append({"updateSheetProperties": {"properties": props, "fields": fields}})
        for i, c in enumerate(t.cols):
            reqs.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
                                                       "properties": {"pixelSize": c.width * 7 + 12}, "fields": "pixelSize"}})
        reqs.append({"repeatCell": {"range": {**full, "startRowIndex": 0}, "cell": {"userEnteredFormat": {"verticalAlignment": "TOP"}},
                                    "fields": "userEnteredFormat.verticalAlignment"}})
        for i, c in enumerate(t.cols):
            body = {"sheetId": sid, "startRowIndex": top, "endRowIndex": max(nrows + top, top + 1), "startColumnIndex": i, "endColumnIndex": i + 1}
            fmt, fl = {}, []
            if c.kind == "wrap":
                fmt["wrapStrategy"] = "WRAP"
                fl.append("wrapStrategy")
            if c.kind in FMT:
                fmt["numberFormat"] = {"type": "DATE" if c.kind == "date" else "PERCENT" if c.kind == "pct" else "NUMBER" if c.kind == "int" else "CURRENCY",
                                       "pattern": FMT[c.kind]}
                fl.append("numberFormat")
                fmt["horizontalAlignment"] = "CENTER" if c.align == "center" else "RIGHT" if c.kind != "date" else "LEFT"
                fl.append("horizontalAlignment")
            if c.kind == "link":
                fmt["textFormat"] = {"foregroundColorStyle": {"rgbColor": _rgb(LINK_BLUE)}, "underline": True}
                fl.append("textFormat")
            if fmt and not summary_tab:
                reqs.append({"repeatCell": {"range": body, "cell": {"userEnteredFormat": fmt}, "fields": "userEnteredFormat(" + ",".join(fl) + ")"}})
            elif fmt and summary_tab and c.kind == "wrap":
                reqs.append({"repeatCell": {"range": body, "cell": {"userEnteredFormat": fmt}, "fields": "userEnteredFormat(" + ",".join(fl) + ")"}})
        if not summary_tab:
            for i, c in enumerate(t.cols):
                reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": i, "endColumnIndex": i + 1},
                                            "cell": {"userEnteredFormat": {"backgroundColor": _rgb(TRACKER_FILL if c.tracker else HEADER_FILL), "wrapStrategy": "WRAP",
                                                                          "verticalAlignment": "MIDDLE",
                                                                          "textFormat": {"bold": True, "foregroundColorStyle": {"rgbColor": _rgb("FFFFFF")}}}},
                                            "fields": "userEnteredFormat(backgroundColor,wrapStrategy,verticalAlignment,textFormat)"}})
            reqs.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
                                                       "properties": {"pixelSize": max(40, 20 * max(-(-len(c.header) // max(int(c.width * 0.9), 1)) for c in t.cols) + 6)}, "fields": "pixelSize"}})
            for tr in sorted(t.total_rows):
                reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": tr + 1, "endRowIndex": tr + 2, "startColumnIndex": 0, "endColumnIndex": n},
                                            "cell": {"userEnteredFormat": {"backgroundColor": _rgb("DCE6F1"), "textFormat": {"bold": True}}}, "fields": "userEnteredFormat(backgroundColor,textFormat)"}})
            if nrows and not t.no_filter:
                reqs.append({"setBasicFilter": {"filter": {"range": full}}})
            for ri, r in enumerate(t.rows):
                for ci, c in enumerate(t.cols):
                    if c.kind == "verdict" and r[ci] in VERDICT_FILL:
                        reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": ri + 1, "endRowIndex": ri + 2, "startColumnIndex": ci, "endColumnIndex": ci + 1},
                                                    "cell": {"userEnteredFormat": {"backgroundColor": _rgb(VERDICT_FILL[r[ci]])}}, "fields": "userEnteredFormat.backgroundColor"}})
            for ci, allowed in t.validations.items():
                reqs.append({"setDataValidation": {"range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": max(nrows + 1, 2), "startColumnIndex": ci, "endColumnIndex": ci + 1},
                                                   "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": a} for a in allowed]},
                                                            "showCustomUi": True, "strict": False}}})
        else:
            for (mr, c0, c1, height) in t.merges:
                reqs.append({"mergeCells": {"range": {"sheetId": sid, "startRowIndex": mr, "endRowIndex": mr + 1, "startColumnIndex": c0, "endColumnIndex": c1 + 1}, "mergeType": "MERGE_ALL"}})
                reqs.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": mr, "endIndex": mr + 1},
                                                           "properties": {"pixelSize": int(height * 4 / 3)}, "fields": "pixelSize"}})
                reqs.append({"repeatCell": {"range": {"sheetId": sid, "startRowIndex": mr, "endRowIndex": mr + 1, "startColumnIndex": c0, "endColumnIndex": c0 + 1},
                                            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}}, "fields": "userEnteredFormat.wrapStrategy"}})
            for hr, height in t.heights.items():
                reqs.append({"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "ROWS", "startIndex": hr, "endIndex": hr + 1},
                                                           "properties": {"pixelSize": int(height * 4 / 3)}, "fields": "pixelSize"}})
            for ri, style in enumerate(t.row_styles):
                rng = {"sheetId": sid, "startRowIndex": ri, "endRowIndex": ri + 1, "startColumnIndex": 0, "endColumnIndex": n}
                fmt = {"title": {"textFormat": {"bold": True, "fontSize": 16, "foregroundColorStyle": {"rgbColor": _rgb(HEADER_FILL)}}},
                       "sub": {"textFormat": {"italic": True}},
                       "h3": {"textFormat": {"bold": True, "foregroundColorStyle": {"rgbColor": _rgb(HEADER_FILL)}}},
                       "h2": {"backgroundColor": _rgb("DCE6F1"), "textFormat": {"bold": True, "foregroundColorStyle": {"rgbColor": _rgb(HEADER_FILL)}}},
                       "head": {"backgroundColor": _rgb(HEADER_FILL), "textFormat": {"bold": True, "foregroundColorStyle": {"rgbColor": _rgb("FFFFFF")}}},
                       "fact": {"textFormat": {"bold": False}}}.get(style)
                if fmt:
                    reqs.append({"repeatCell": {"range": rng, "cell": {"userEnteredFormat": fmt}, "fields": "userEnteredFormat(" + ",".join(fmt) + ")"}})
    return reqs


def link_cells(tabs: list) -> list:
    """values.batchUpdate data (USER_ENTERED) that turns the link cells into HYPERLINK formulas. Only validated URLs get one."""
    data = []
    for t in tabs:
        top = 1 if t.row_styles is not None else 2
        for ri, r in enumerate(t.rows):
            for ci, c in enumerate(t.cols):
                v = r[ci]
                if c.kind == "link" and isinstance(v, Link) and url_ok(v.url):
                    data.append({"range": f"'{t.name}'!{_a1(ci, ri + top)}", "values": [[_hyperlink_formula(v.text, v.url)]]})
    return data


def create_google_sheet(res: dict, title: str = "Ranked investors", token: Optional[str] = None,
                        transport: Optional[httpx.BaseTransport] = None, sleep=time.sleep) -> dict:
    """Create a NEW private spreadsheet in the token owner's Drive. Needs an OAuth access token with the
    spreadsheets scope in GOOGLE_SHEETS_ACCESS_TOKEN (or `token`). Returns {"spreadsheet_id", "url"} and, if the
    formatting step failed but the data is in, a "warning". Never edits an existing sheet."""
    token = (token or os.environ.get("GOOGLE_SHEETS_ACCESS_TOKEN", "")).strip()
    if not token:
        raise SheetsError("set GOOGLE_SHEETS_ACCESS_TOKEN (OAuth access token, spreadsheets scope), or use the CSV or Excel export")
    tabs = build_tables(res)
    ids = list(range(1, len(tabs) + 1))
    sid, meta, warning = None, {}, None
    try:
        with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=60, transport=transport) as http:
            r = _post(http, SHEETS_API, {"properties": {"title": title},
                                         "sheets": [{"properties": {"sheetId": i, "title": t.name, "gridProperties": _grid(t.rows, len(t.cols)) | ({} if t.row_styles is None else {})}}
                                                    for t, i in zip(tabs, ids, strict=True)]}, sleep, retry_5xx=False)
            if r.status_code >= 400:
                maybe = " A sheet may still have been created: check your Google Drive before trying again." if r.status_code >= 500 else ""
                raise SheetsError(f"Google Sheets refused the request (HTTP {r.status_code}).{maybe}")
            meta = r.json()
            sid = meta["spreadsheetId"]
            data = []
            for t in tabs:
                head = [] if t.row_styles is not None else [[c.header for c in t.cols]]
                body = [[_cell_value(c, v) for c, v in zip(t.cols, row, strict=False)] for row in t.rows]
                data.append({"range": f"'{t.name}'!A1", "values": head + body})
            r = _post(http, f"{SHEETS_API}/{sid}/values:batchUpdate", {"valueInputOption": "RAW", "data": data}, sleep)
            if r.status_code >= 400:
                raise SheetsError(f"sheet {sid} was created but filling it failed (HTTP {r.status_code}): {_sheet_url(meta, sid)}")
            # Formatting and links are a polish step: if they fail the data is already in the sheet.
            fr = _post(http, f"{SHEETS_API}/{sid}:batchUpdate", {"requests": format_requests(tabs, ids)}, sleep)
            lk = link_cells(tabs)
            lr = _post(http, f"{SHEETS_API}/{sid}/values:batchUpdate", {"valueInputOption": "USER_ENTERED", "data": lk}, sleep) if lk else None
            if fr.status_code >= 400 or (lr is not None and lr.status_code >= 400):
                warning = "the data is in the sheet but formatting or links could not be applied (" + \
                          ", ".join(f"HTTP {x.status_code}" for x in (fr, lr) if x is not None and x.status_code >= 400) + ")"
    except SheetsError:
        raise
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        where = (f"sheet {sid} was created but filling it failed ({_sheet_url(meta, sid)})" if sid else
                 "could not confirm the sheet was created (a sheet may exist: check your Google Drive before trying again)")
        raise SheetsError(f"{where}: {type(e).__name__}") from None
    out = {"spreadsheet_id": sid, "url": meta.get("spreadsheetUrl") or f"https://docs.google.com/spreadsheets/d/{sid}/edit"}
    if warning:
        out["warning"] = warning
    return out
