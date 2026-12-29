import os
import sqlite3
import stat

import pytest

from kroger_cli import config as cfg
from kroger_cli.coupons import Coupon
from kroger_cli.errors import StoreError
from kroger_cli.store import KrogerStore, receipt_identifier, to_cents

A = ("kroger.com", "acct-a")
B = ("kroger.com", "acct-b")
R = ("ralphs.com", "acct-a")


@pytest.fixture
def store():
    with KrogerStore() as st:
        yield st


def receipt(rid, items=(), when="2026-11-02T10:00:00", total=12.5, savings=1.25):
    return {"receiptId": rid, "transactionTime": when, "total": total, "totalSavings": savings, "items": list(items)}


def test_db_file_location_and_private_permissions():
    assert cfg.db_file() == cfg.data_dir() / "kroger.db"
    with KrogerStore():
        pass
    assert stat.S_IMODE(os.stat(cfg.db_file()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(cfg.data_dir()).st_mode) == 0o700


def test_reopen_keeps_data_and_permissions(store):
    store.record_survey(*A, "1-2-3-4-5-6")
    with KrogerStore() as again:
        assert again.get_survey(*A, "1-2-3-4-5-6")["status"] == "pending"
    assert stat.S_IMODE(os.stat(cfg.db_file()).st_mode) == 0o600


def test_unopenable_db_raises_store_error(tmp_path):
    target = tmp_path / "dir-not-db"
    target.mkdir()
    with pytest.raises(StoreError):
        KrogerStore(target)


def test_to_cents_and_receipt_identifier():
    assert to_cents(12.345) == 1235 and to_cents("$1,000.10") == 100010 and to_cents("x") is None
    assert to_cents(None) is None and to_cents(True) is None
    assert receipt_identifier({"receiptId": {"storeNumber": "1", "divisionNumber": "2"}}) == "2-1"
    assert receipt_identifier({"receiptId": "abc"}) == "abc"
    assert receipt_identifier({"transactionTime": "2026-01-01"}).startswith("t-")
    assert receipt_identifier({"total": 1}) is None


# ------------------------------------------------------------------ points


def test_points_latest_snapshot_and_isolation(store):
    store.record_points(*A, [{"program_name": "Old", "earning_month": "2026-10", "points": 5, "raw": {"x": 1}}],
                        captured_at="2026-11-01T00:00:00+00:00")
    store.record_points(*A, [{"program_name": "November Fuel Points", "earning_month": "2026-11", "points": 900,
                              "raw": {"p": "nov"}},
                             {"program_name": "December Fuel Points", "earning_month": "2026-12", "points": 300,
                              "raw": {"p": "dec"}}], captured_at="2026-12-20T00:00:00+00:00")
    latest = store.latest_points(*A)
    assert [r["program_name"] for r in latest] == ["November Fuel Points", "December Fuel Points"]
    assert latest[0]["raw"] == {"p": "nov"} and latest[0]["points"] == 900
    assert store.latest_points(*B) == [] and store.latest_points(*R) == []
    assert store.record_points(*A, []) == 0


# --------------------------------------------------------------- purchases


def test_record_purchases_is_idempotent_and_replaces_items(store):
    items = [{"description": "Organic Bananas", "brand": "Simple Truth", "quantity": 2, "pricePaid": 1.5},
             {"baseUpc": "0001", "itemDescription": "Greek Yogurt Cups", "brandName": "Chobani", "pricePaid": "4.99",
              "totalSavings": 1}]
    assert store.record_purchases(*A, [receipt("r1", items), {"no": "time"}, "junk"]) == 1
    assert store.record_purchases(*A, [receipt("r1", items[:1], total=20)]) == 1
    assert store.receipt_count(*A) == 1
    rows = store._rows("SELECT total_cents, savings_cents FROM receipts")
    assert rows == [{"total_cents": 2000, "savings_cents": 125}]
    assert store._rows("SELECT description, quantity, paid_cents FROM receipt_items") == [
        {"description": "Organic Bananas", "quantity": 2.0, "paid_cents": 150}]
    # Same receipt id under another account / chain is a separate row.
    store.record_purchases(*B, [receipt("r1")])
    store.record_purchases(*R, [receipt("r1")])
    assert store.receipt_count(*A) == store.receipt_count(*B) == store.receipt_count(*R) == 1


def test_summary_receipt_without_items_keeps_old_items(store):
    store.record_purchases(*A, [receipt("r1", [{"description": "Oat Milk"}])])
    store.record_purchases(*A, [receipt("r1")])  # summary payloads carry no line items
    assert store.history_terms(*A) == ["milk", "oat"]  # items survive a summary-only re-sync


# ----------------------------------------------------------------- coupons


def test_clipped_coupons_upsert_and_isolation(store):
    milk = Coupon("c1", "Save $1 on Milk", brand="Horizon", savings_cents=100, expiration_date="2027-01-10")
    assert store.record_clipped_coupons(*A, [milk, {"coupon_id": "c2", "title": "Bread"}, {"title": "no id"}],
                                        clipped_at="2026-12-01T00:00:00+00:00") == 2
    store.record_clipped_coupons(*A, [{"coupon_id": "c1", "title": None}], clipped_at="2026-12-05T00:00:00+00:00")
    rows = store.recent_clipped_coupons(*A)
    assert [r["coupon_id"] for r in rows] == ["c2", "c1"]  # same clipped_at: newest row first
    c1 = next(r for r in rows if r["coupon_id"] == "c1")
    assert c1["title"] == "Save $1 on Milk" and c1["brand"] == "Horizon"  # COALESCE keeps known fields
    assert c1["clipped_at"] == "2026-12-01T00:00:00+00:00"  # first clip time is kept
    assert store.recent_clipped_coupons(*B) == [] and store.recent_clipped_coupons(*R) == []
    assert len(store.recent_clipped_coupons(*A, limit=1)) == 1


def test_recent_clipped_coupons_newest_first(store):
    store.record_clipped_coupons(*A, [{"coupon_id": "old"}], clipped_at="2026-01-01T00:00:00+00:00")
    store.record_clipped_coupons(*A, [{"coupon_id": "new"}], clipped_at="2026-06-01T00:00:00+00:00")
    assert [r["coupon_id"] for r in store.recent_clipped_coupons(*A)] == ["new", "old"]


# ----------------------------------------------------------------- history


def test_history_terms_frequency_ordering(store):
    store.record_purchases(*A, [
        receipt("r1", [{"description": "Chobani Greek Yogurt 5.3 oz", "brand": "Chobani"},
                       {"description": "Kroger Whole Milk Gallon", "brand": "Kroger"}]),
        receipt("r2", [{"description": "Greek Yogurt Vanilla", "brand": "Chobani"},
                       {"description": "Bananas", "brand": None}]),
        receipt("r3", [{"description": "Plain Greek Yogurt", "brand": "Fage"}]),
    ])
    store.record_clipped_coupons(*A, [{"coupon_id": "x", "brand": "Fage"}, {"coupon_id": "y", "brand": "Kroger"}])
    terms = store.history_terms(*A)
    # greek/yogurt x3 tie (alphabetical), then chobani/fage x2, then single mentions.
    assert terms[:4] == ["greek", "yogurt", "chobani", "fage"]
    assert "kroger" not in terms  # chain name matches nearly every coupon: no signal
    assert "oz" not in terms and "gallon" not in terms and "whole" not in terms
    assert {"banana", "bananas"} & set(terms) and "milk" in terms
    assert store.history_terms(*A, limit=2) == ["greek", "yogurt"]
    assert store.history_terms(*B) == [] and store.history_terms(*R) == []


# ----------------------------------------------------------------- surveys


def test_survey_flow(store):
    first = store.record_survey(*A, "1-2-3-4-5-6", receipt_date="2026-12-05", survey_url="https://x/1",
                                created_at="2026-12-05T10:00:00+00:00")
    assert first["status"] == "pending" and first["completed_at"] is None
    # Re-recording never resets status or duplicates.
    again = store.record_survey(*A, "1-2-3-4-5-6", survey_url="https://other")
    assert again["survey_url"] == "https://x/1"
    done = store.mark_survey_completed(*A, "1-2-3-4-5-6", completed_at="2026-12-06T00:00:00+00:00")
    assert done["status"] == "completed" and done["completed_at"] == "2026-12-06T00:00:00+00:00"
    assert store.record_survey(*A, "1-2-3-4-5-6")["status"] == "completed"
    # Marking an unknown id tracks it as completed.
    assert store.mark_survey_completed(*A, "9-9-9-9-9-9")["status"] == "completed"
    store.record_survey(*A, "7-7-7-7-7-7", created_at="2027-01-01T00:00:00+00:00")
    assert [s["entry_id"] for s in store.list_surveys(*A, status="pending")] == ["7-7-7-7-7-7"]
    assert len(store.list_surveys(*A)) == 3
    assert store.list_surveys(*B) == [] and store.get_survey(*R, "1-2-3-4-5-6") is None
    with pytest.raises(ValueError):
        store.record_survey(*A, "x", status="bogus")


def test_unique_constraints_enforced(store):
    store.record_survey(*A, "e1")
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("INSERT INTO surveys (domain, account_key, entry_id, status, created_at) "
                           "VALUES (?, ?, 'e1', 'pending', 'now')", A)
