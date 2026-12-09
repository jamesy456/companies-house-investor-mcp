"""SQLite cache so each filing PDF is downloaded and parsed once."""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Optional

PARSER_VERSION = 16  # v0.8.5: recheck legacy schedule totals and empty disclosures.
# 15 (v0.8.5): remember whether a CS01 only discloses holders of 5% or more.
# 14 (v0.8.3): remember whether the filing contained share totals.
# 13 (v0.8.2): cached holdings retain full names.
# 12 (v0.8): filings gained `unreadable`; 11 (v0.5.5): the "enclosed disc" note changed wording.
# 10 (v0.5.4): classification rules tightened; 8 (v0.5.2): allotment rows gained per-class data.
# 7 (v0.4.1): name keys changed (normalise_name no longer leaves a dangling AND); drops older caches
SCHEMA = """
CREATE TABLE IF NOT EXISTS filings(
  company TEXT, transaction_id TEXT, form TEXT, filed TEXT, doc_url TEXT, method TEXT, note TEXT,
  total_shares INTEGER, fetched_at REAL, caps TEXT, unreadable INTEGER DEFAULT 0, filed_totals_present INTEGER DEFAULT 0,
  traded_5pct INTEGER, needs_recheck INTEGER DEFAULT 0,
  PRIMARY KEY(company, transaction_id));
CREATE TABLE IF NOT EXISTS holdings(
  company TEXT, transaction_id TEXT, raw_name TEXT, normalised TEXT, entity_type TEXT, share_class TEXT, shares INTEGER,
  full_name TEXT);
CREATE TABLE IF NOT EXISTS allotments(company TEXT, transaction_id TEXT, filed TEXT, status TEXT, data TEXT, fetched_at REAL, PRIMARY KEY(company, transaction_id));
CREATE INDEX IF NOT EXISTS ix_hold_norm ON holdings(normalised);
"""


class Cache:
    def __init__(self, path: Optional[str] = None):
        path = path or os.environ.get("CH_INVESTORS_DB") or os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache"), "ch-investors", "ch_investors.sqlite")  # per user, not relative to the current folder
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # Check again under a write lock in case another process is upgrading this cache.
        if self.db.execute("PRAGMA user_version").fetchone()[0] != PARSER_VERSION:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if version == 14:
                    # NULL marks an old filing whose disclosure heading has yet to be checked.
                    self.db.execute("ALTER TABLE filings ADD COLUMN traded_5pct INTEGER")
                if version in (14, 15):
                    # Old schedules are indistinguishable from ordinary lists in the cache.
                    self.db.execute("ALTER TABLE filings ADD COLUMN needs_recheck INTEGER DEFAULT 0")
                    self.db.execute("UPDATE filings SET needs_recheck=1")
                elif version != PARSER_VERSION:
                    # Results from still older parsers can be wrong and cannot be upgraded in place.
                    for table in ("holdings", "filings", "companies", "allotments"):
                        self.db.execute(f"DROP TABLE IF EXISTS {table}")
                for statement in SCHEMA.strip().rstrip(";").split(";"):
                    self.db.execute(statement)
                self.db.execute(f"PRAGMA user_version = {PARSER_VERSION}")

    def filing(self, company: str, tx: str):
        return self.db.execute("SELECT * FROM filings WHERE company=? AND transaction_id=?", (company, tx)).fetchone()

    def save_filing(self, company, tx, form, filed, doc_url, ex, caps: str = "", unreadable: bool = False):
        """unreadable: the document has a shareholder section that could not be read (partial, untrusted, OCR mismatch)."""
        with self.db:
            self.db.execute("DELETE FROM holdings WHERE company=? AND transaction_id=?", (company, tx))
            self.db.execute("INSERT OR REPLACE INTO filings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                            (company, tx, form, filed, doc_url, ex.method, ex.note, ex.total_shares, time.time(), caps,
                             int(bool(unreadable)), int(ex.filed_totals_present), int(ex.traded_5pct)))
            self.db.executemany("INSERT INTO holdings VALUES(?,?,?,?,?,?,?,?)",
                                [(company, tx, h.raw_name, h.normalised, h.entity_type, h.share_class, h.shares, h.full_name)
                                 for h in ex.holdings])

    def holdings(self, company: str, tx: str) -> list:
        return [dict(r) for r in self.db.execute("SELECT * FROM holdings WHERE company=? AND transaction_id=?", (company, tx))]

    def save_disclosure_flag(self, company: str, tx: str, traded_5pct: bool) -> None:
        with self.db:
            self.db.execute("UPDATE filings SET traded_5pct=? WHERE company=? AND transaction_id=? AND traded_5pct IS NULL",
                            (int(traded_5pct), company, tx))

    def allotment(self, company: str, tx: str):
        return self.db.execute("SELECT * FROM allotments WHERE company=? AND transaction_id=?", (company, tx)).fetchone()

    def save_allotment(self, company, tx, filed, status: str, data: str):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO allotments VALUES(?,?,?,?,?,?)", (company, tx, filed, status, data, time.time()))
