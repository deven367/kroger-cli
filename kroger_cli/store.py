"""Local SQLite history: points snapshots, receipts, clipped coupons and surveys.

Every table is scoped by ``(domain, account_key)`` (the same key the response
cache uses), so data from different store chains or accounts never mixes. The
database lives at :func:`kroger_cli.config.db_file` and is created with ``0600``
permissions inside a ``0700`` directory.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import sqlite3
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from kroger_cli import config as cfg
from kroger_cli import helper
from kroger_cli.diet import normalize
from kroger_cli.errors import StoreError
from kroger_cli.helper import first_value as _first

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS points_snapshots (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    account_key TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    program_name TEXT NOT NULL,
    earning_month TEXT,
    points INTEGER,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS points_snapshots_scope ON points_snapshots (domain, account_key, captured_at);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    account_key TEXT NOT NULL,
    receipt_id TEXT NOT NULL,
    transaction_time TEXT,
    total_cents INTEGER,
    savings_cents INTEGER,
    raw_json TEXT,
    UNIQUE (domain, account_key, receipt_id)
);

CREATE TABLE IF NOT EXISTS receipt_items (
    id INTEGER PRIMARY KEY,
    receipt_pk INTEGER NOT NULL REFERENCES receipts (id) ON DELETE CASCADE,
    upc TEXT,
    description TEXT,
    brand TEXT,
    quantity REAL,
    paid_cents INTEGER,
    savings_cents INTEGER
);
CREATE INDEX IF NOT EXISTS receipt_items_receipt ON receipt_items (receipt_pk);

CREATE TABLE IF NOT EXISTS clipped_coupons (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    account_key TEXT NOT NULL,
    coupon_id TEXT NOT NULL,
    title TEXT,
    brand TEXT,
    offer_type TEXT,
    savings_cents INTEGER,
    expiration_date TEXT,
    clipped_at TEXT NOT NULL,
    seen_at TEXT,
    coupon_json TEXT,
    UNIQUE (domain, account_key, coupon_id)
);

CREATE TABLE IF NOT EXISTS surveys (
    id INTEGER PRIMARY KEY,
    domain TEXT NOT NULL,
    account_key TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    receipt_date TEXT,
    survey_url TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    UNIQUE (domain, account_key, entry_id)
);
"""

# Columns added after version 1 (``ALTER TABLE`` on older databases).
MIGRATIONS = {"clipped_coupons": ("seen_at TEXT", "coupon_json TEXT")}
SURVEY_STATUSES = ("pending", "completed")

# Words that say nothing about *what* was bought (sizes, units, marketing fluff).
HISTORY_STOPWORDS = frozenset("""
    and the for with from per each pack pk pkg ct count oz fl lb lbs gal gallon gallons qt pt ltr liter ml
    size family value original classic fresh large small medium mini jumbo assorted variety select
    reduced fat free low lite light whole half new style brand item items save off bag box can jar bottle
""".split())
# Chain names appear on nearly every store-brand coupon, so they carry no signal.
CHAIN_TERMS = frozenset(normalize(store["label"]).strip() for store in helper.stores.values())


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")


def to_cents(value: Any) -> int | None:
    """``12.345`` / ``"12.34"`` -> cents (half-up); ``None`` for missing or garbage."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite():
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def receipt_identifier(purchase: Mapping) -> str | None:
    """Stable id for a receipt payload (Kroger's ``receiptId`` object, else time+total)."""
    rid = _first(purchase, ("receiptId", "receiptKey", "receipt_id", "transactionId", "id"))
    if isinstance(rid, Mapping):
        parts = [str(rid[k]) for k in sorted(rid) if rid[k] not in (None, "")]
        if parts:
            return "-".join(parts)
    elif isinstance(rid, (str, int)) and not isinstance(rid, bool) and str(rid).strip():
        return str(rid).strip()
    when = purchase.get("transactionTime")
    if isinstance(when, str) and when.strip():
        digest = hashlib.sha256(f"{when}|{purchase.get('total')}".encode()).hexdigest()[:16]
        return f"t-{digest}"
    return None


def _receipt_items(purchase: Mapping) -> list[dict]:
    items = _first(purchase, ("items", "lineItems", "receiptItems")) or []
    out = []
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, Mapping):
            continue
        detail = raw.get("item") or raw.get("detail") or {}
        merged = {**detail, **raw} if isinstance(detail, Mapping) else dict(raw)
        description = _first(merged, ("description", "itemDescription", "productName", "name", "displayName"))
        upc = _first(merged, ("baseUpc", "upc", "itemUpc", "gtin13"))
        if description is None and upc is None:
            continue
        quantity = _first(merged, ("quantity", "unitQuantity", "itemQuantity"))
        try:
            quantity = float(quantity) if quantity is not None else None
        except (TypeError, ValueError):
            quantity = None
        out.append({
            "upc": str(upc) if upc is not None else None,
            "description": str(description) if description is not None else None,
            "brand": (str(_first(merged, ("brand", "brandName"))) if _first(merged, ("brand", "brandName"))
                      else None),
            "quantity": quantity,
            "paid_cents": to_cents(_first(merged, ("pricePaid", "totalPrice", "extendedPrice", "price"))),
            "savings_cents": to_cents(_first(merged, ("totalSavings", "savings", "savingsAmount"))),
        })
    return out


def _coupon_field(coupon: Any, name: str) -> Any:
    return coupon.get(name) if isinstance(coupon, Mapping) else getattr(coupon, name, None)


class KrogerStore:
    """Thin wrapper over one SQLite connection; all methods are scoped by domain/account."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path is not None else cfg.db_file()
        try:
            cfg.ensure_private_dir(self.path.parent)
            if not self.path.exists():
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, cfg.FILE_MODE)
                os.close(fd)
                if os.name == "posix":
                    os.chmod(self.path, cfg.FILE_MODE)
            self.conn = sqlite3.connect(str(self.path))
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")
            with self.conn:
                self.conn.executescript(SCHEMA)
                for table, columns in MIGRATIONS.items():
                    have = {row[1] for row in self.conn.execute(f"PRAGMA table_info({table})")}
                    for column in columns:
                        if column.split()[0] not in have:
                            self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        except (OSError, sqlite3.Error) as exc:
            raise StoreError(f"Could not open the history database {self.path}: {exc}") from exc

    # ---------------------------------------------------------------- plumbing

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> KrogerStore:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        try:
            with self.conn:
                yield self.conn
        except sqlite3.Error as exc:
            raise StoreError(f"History database error ({self.path}): {exc}") from exc

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        try:
            return [dict(row) for row in self.conn.execute(sql, tuple(params))]
        except sqlite3.Error as exc:
            raise StoreError(f"History database error ({self.path}): {exc}") from exc

    # ------------------------------------------------------------------ points

    def record_points(self, domain: str, account_key: str, programs: Iterable[Mapping], *,
                      captured_at: str | None = None) -> int:
        """Store one snapshot: ``programs`` are dicts with program_name/earning_month/points/raw.

        ``captured_at`` is when the balance was fetched; re-recording the same
        snapshot (e.g. a cache hit) is a no-op, so cached data is never re-timestamped.
        """
        captured_at = captured_at or utc_now()
        if self._rows("SELECT 1 FROM points_snapshots WHERE domain = ? AND account_key = ? AND captured_at = ? LIMIT 1",
                      (domain, account_key, captured_at)):
            return 0
        rows = [(domain, account_key, captured_at, str(p.get("program_name") or "Unknown program"),
                 p.get("earning_month"), p.get("points"), json.dumps(p.get("raw"), default=str))
                for p in programs]
        if not rows:
            return 0
        with self._tx() as conn:
            conn.executemany(
                "INSERT INTO points_snapshots (domain, account_key, captured_at, program_name, earning_month, "
                "points, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
        return len(rows)

    def latest_points(self, domain: str, account_key: str) -> list[dict]:
        """Programs from the most recent snapshot (``raw`` decoded), or ``[]``."""
        rows = self._rows(
            "SELECT captured_at, program_name, earning_month, points, raw_json FROM points_snapshots "
            "WHERE domain = ? AND account_key = ? AND captured_at = (SELECT MAX(captured_at) FROM points_snapshots "
            "WHERE domain = ? AND account_key = ?) ORDER BY id", (domain, account_key, domain, account_key))
        for row in rows:
            raw = row.pop("raw_json")
            try:
                row["raw"] = json.loads(raw) if raw else None
            except ValueError:
                row["raw"] = None
        return rows

    # --------------------------------------------------------------- purchases

    def record_purchases(self, domain: str, account_key: str, purchases: Iterable[Any]) -> int:
        """Upsert receipts (and replace their line items); returns how many receipts were stored."""
        stored = 0
        with self._tx() as conn:
            for purchase in purchases or []:
                if not isinstance(purchase, Mapping):
                    continue
                receipt_id = receipt_identifier(purchase)
                if receipt_id is None:
                    continue
                when = purchase.get("transactionTime")
                conn.execute(
                    "INSERT INTO receipts (domain, account_key, receipt_id, transaction_time, total_cents, "
                    "savings_cents, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (domain, account_key, receipt_id) DO UPDATE SET "
                    "transaction_time = excluded.transaction_time, total_cents = excluded.total_cents, "
                    "savings_cents = excluded.savings_cents, raw_json = excluded.raw_json",
                    (domain, account_key, receipt_id, when if isinstance(when, str) else None,
                     to_cents(purchase.get("total")), to_cents(purchase.get("totalSavings")),
                     json.dumps(purchase, default=str)))
                pk = conn.execute("SELECT id FROM receipts WHERE domain = ? AND account_key = ? AND receipt_id = ?",
                                  (domain, account_key, receipt_id)).fetchone()[0]
                items = _receipt_items(purchase)
                if items:
                    conn.execute("DELETE FROM receipt_items WHERE receipt_pk = ?", (pk,))
                    conn.executemany(
                        "INSERT INTO receipt_items (receipt_pk, upc, description, brand, quantity, paid_cents, "
                        "savings_cents) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [(pk, i["upc"], i["description"], i["brand"], i["quantity"], i["paid_cents"],
                          i["savings_cents"]) for i in items])
                stored += 1
        return stored

    def receipt_count(self, domain: str, account_key: str) -> int:
        return self._rows("SELECT COUNT(*) AS n FROM receipts WHERE domain = ? AND account_key = ?",
                          (domain, account_key))[0]["n"]

    # ----------------------------------------------------------------- coupons

    def record_clipped_coupons(self, domain: str, account_key: str, coupons: Iterable[Any], *,
                               clipped_at: str | None = None) -> int:
        """Upsert clipped coupons (``Coupon`` objects or dicts with ``coupon_id``/``title``/...).

        The full coupon (description, categories, departments) is kept so offline
        diet checks see the same evidence as online ones; ``seen_at`` records the
        latest time it was observed clipped.
        """
        clipped_at = clipped_at or utc_now()
        rows = []
        for coupon in coupons or []:
            coupon_id = _coupon_field(coupon, "coupon_id")
            if coupon_id in (None, ""):
                continue
            data = coupon.to_dict() if hasattr(coupon, "to_dict") else dict(coupon)
            rows.append((domain, account_key, str(coupon_id), _coupon_field(coupon, "title"),
                         _coupon_field(coupon, "brand") or None, _coupon_field(coupon, "offer_type"),
                         _coupon_field(coupon, "savings_cents"), _coupon_field(coupon, "expiration_date"),
                         clipped_at, clipped_at, json.dumps(data, default=str)))
        if not rows:
            return 0
        with self._tx() as conn:
            # Keep the first clipped_at: re-seeing a coupon as clipped is not a new clip.
            conn.executemany(
                "INSERT INTO clipped_coupons (domain, account_key, coupon_id, title, brand, offer_type, "
                "savings_cents, expiration_date, clipped_at, seen_at, coupon_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (domain, account_key, coupon_id) DO UPDATE SET seen_at = excluded.seen_at, "
                "coupon_json = COALESCE(excluded.coupon_json, clipped_coupons.coupon_json), "
                "title = COALESCE(excluded.title, clipped_coupons.title), "
                "brand = COALESCE(excluded.brand, clipped_coupons.brand), "
                "offer_type = COALESCE(excluded.offer_type, clipped_coupons.offer_type), "
                "savings_cents = COALESCE(excluded.savings_cents, clipped_coupons.savings_cents), "
                "expiration_date = COALESCE(excluded.expiration_date, clipped_coupons.expiration_date)", rows)
        return len(rows)

    def recent_clipped_coupons(self, domain: str, account_key: str, limit: int | None = 200) -> list[dict]:
        """Newest first; ``coupon`` is the stored coupon dict (or ``None`` for rows saved before version 2)."""
        sql = ("SELECT coupon_id, title, brand, offer_type, savings_cents, expiration_date, clipped_at, "
               "COALESCE(seen_at, clipped_at) AS seen_at, coupon_json FROM clipped_coupons "
               "WHERE domain = ? AND account_key = ? ORDER BY clipped_at DESC, id DESC")
        params: list[Any] = [domain, account_key]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self._rows(sql, params)
        for row in rows:
            try:
                row["coupon"] = json.loads(row.pop("coupon_json") or "null")
            except ValueError:
                row["coupon"] = None
        return rows

    # ----------------------------------------------------------------- history

    def history_terms(self, domain: str, account_key: str, limit: int = 50) -> list[str]:
        """Most frequent brands and item words from receipts and clipped coupons, most frequent first."""
        counts: Counter[str] = Counter()

        def brand_term(brand: str | None) -> set[str]:
            term = normalize(brand or "").strip()
            return {term} if term and term not in CHAIN_TERMS and term not in HISTORY_STOPWORDS else set()

        # Each line item / clipped coupon counts a term at most once (brand words often repeat in the title).
        for row in self._rows(
                "SELECT ri.brand, ri.description FROM receipt_items ri JOIN receipts r ON r.id = ri.receipt_pk "
                "WHERE r.domain = ? AND r.account_key = ?", (domain, account_key)):
            words = {w for w in normalize(row["description"] or "").split()
                     if len(w) >= 3 and w.isalpha() and w not in HISTORY_STOPWORDS and w not in CHAIN_TERMS}
            counts.update(words | brand_term(row["brand"]))
        for row in self._rows("SELECT brand FROM clipped_coupons WHERE domain = ? AND account_key = ?",
                              (domain, account_key)):
            counts.update(brand_term(row["brand"]))
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return [term for term, _ in ranked[: max(0, limit)]]

    # ----------------------------------------------------------------- surveys

    def record_survey(self, domain: str, account_key: str, entry_id: str, *, receipt_date: str | None = None,
                      survey_url: str | None = None, status: str = "pending", created_at: str | None = None) -> dict:
        """Track a survey entry; an existing row (and its status) is never overwritten."""
        if status not in SURVEY_STATUSES:
            raise ValueError(f"status must be one of {SURVEY_STATUSES}")
        now = created_at or utc_now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO surveys (domain, account_key, entry_id, receipt_date, survey_url, status, created_at, "
                "completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (domain, account_key, entry_id) DO UPDATE "
                "SET receipt_date = COALESCE(surveys.receipt_date, excluded.receipt_date), "
                "survey_url = COALESCE(surveys.survey_url, excluded.survey_url)",
                (domain, account_key, entry_id, receipt_date, survey_url, status, now,
                 now if status == "completed" else None))
        return self.get_survey(domain, account_key, entry_id)  # type: ignore[return-value]

    def get_survey(self, domain: str, account_key: str, entry_id: str) -> dict | None:
        rows = self._rows(
            "SELECT entry_id, receipt_date, survey_url, status, created_at, completed_at FROM surveys "
            "WHERE domain = ? AND account_key = ? AND entry_id = ?", (domain, account_key, entry_id))
        return rows[0] if rows else None

    def mark_survey_completed(self, domain: str, account_key: str, entry_id: str, *,
                              completed_at: str | None = None) -> dict:
        """Mark ``entry_id`` completed (tracking it first if it was never seen)."""
        now = completed_at or utc_now()
        self.record_survey(domain, account_key, entry_id, status="completed", created_at=now)
        with self._tx() as conn:
            conn.execute(
                "UPDATE surveys SET status = 'completed', completed_at = COALESCE(completed_at, ?) "
                "WHERE domain = ? AND account_key = ? AND entry_id = ?", (now, domain, account_key, entry_id))
        return self.get_survey(domain, account_key, entry_id)  # type: ignore[return-value]

    def list_surveys(self, domain: str, account_key: str, status: str | None = None) -> list[dict]:
        sql = ("SELECT entry_id, receipt_date, survey_url, status, created_at, completed_at FROM surveys "
               "WHERE domain = ? AND account_key = ?")
        params: list[Any] = [domain, account_key]
        if status is not None:
            sql += " AND status = ?"
            params.append(status)
        return self._rows(sql + " ORDER BY created_at DESC, id DESC", params)
