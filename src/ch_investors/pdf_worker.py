"""Isolated PDF text and page metadata reader. Run by extract.py."""
from __future__ import annotations

import io
import itertools
import json
import math
import sys


def read_pages(data: bytes, max_pages: int, sizes_only: bool = False) -> list:
    import pdfplumber
    from pdfminer.pdfpage import PDFPage
    from pdfplumber.page import Page

    # pdf.pages builds the whole page list. Stop walking the tree at the first excess page.
    # The worker exits after this read, so no PDF context-manager cleanup rewalks the tree.
    pdf = pdfplumber.open(io.BytesIO(data))
    pages = list(itertools.islice(PDFPage.create_pages(pdf.doc), max_pages + 1))
    if len(pages) > max_pages:
        raise OverflowError
    if sizes_only:
        from pdfminer.pdftypes import resolve1

        sizes = []
        for page in pages:
            x0, y0, x1, y1 = page.mediabox  # pdftoppm defaults to the media box
            unit = float(resolve1(page.attrs.get("UserUnit", 1)))
            if not math.isfinite(unit) or unit <= 0:
                raise ValueError("invalid PDF page unit")
            width, height = abs(x1 - x0) * max(1, unit), abs(y1 - y0) * max(1, unit)
            sizes.append((height, width) if page.rotate % 180 else (width, height))
        return sizes
    result = []
    remaining = 8 * 1024 * 1024  # bound the decoded text sent back to the MCP process
    for i, raw_page in enumerate(pages, 1):
        page = Page(pdf, raw_page, page_number=i)
        try:
            text = page.extract_text() or ""
            remaining -= len(text.encode("utf-8"))
            if remaining < 0:
                raise OverflowError
            result.append((text, bool(page.images)))
        finally:
            page.close()
    return result


def main() -> int:
    try:
        import resource
    except ImportError:  # Windows still gets the worker deadline, page and output limits.
        pass
    else:
        cap = 1024 * 1024 * 1024
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        try:
            resource.setrlimit(resource.RLIMIT_AS, (cap if soft == resource.RLIM_INFINITY else min(soft, cap), hard))
        except (OSError, ValueError):  # some macOS versions refuse a lower address-space limit
            pass
    try:
        pages = read_pages(sys.stdin.buffer.read(), int(sys.argv[1]), sizes_only="--sizes" in sys.argv[2:])
        sys.stdout.buffer.write(json.dumps(pages, ensure_ascii=False).encode("utf-8"))
    except OverflowError:
        return 2
    except MemoryError:
        return 3
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
