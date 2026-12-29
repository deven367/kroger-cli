import datetime

import pytest

from kroger_cli import rewards
from kroger_cli.rewards import (
    analyze_rewards,
    expiry_for_earning_month,
    fuel_value_cents,
    grocery_value_cents,
    month_from_name,
    parse_points_buckets,
)

D = datetime.date


def program(name, points, **balance_extra):
    return {"programDisplayInfo": {"loyaltyProgramName": name},
            "programBalance": {"balance": points, "balanceDescription": f"{points} points", **balance_extra}}


@pytest.mark.parametrize("earned, expires", [
    (D(2026, 11, 1), D(2026, 12, 31)),  # Nov -> Dec 31
    (D(2026, 12, 1), D(2027, 1, 31)),  # Dec -> Jan 31 next year
    (D(2027, 1, 1), D(2027, 2, 28)),  # Jan -> Feb 28 (non-leap)
    (D(2028, 1, 1), D(2028, 2, 29)),  # Jan -> Feb 29 (leap year)
    (D(2100, 1, 1), D(2100, 2, 28)),  # century, not a leap year
    (D(2026, 3, 15), D(2026, 4, 30)),  # 30-day month
])
def test_expiry_month_end(earned, expires):
    assert expiry_for_earning_month(earned) == expires


def test_month_from_name_picks_most_recent_past_month():
    today = D(2027, 1, 5)
    assert month_from_name("December Fuel Points", today) == D(2026, 12, 1)
    assert month_from_name("January Fuel Points", today) == D(2027, 1, 1)
    assert month_from_name("Nov. Fuel Points", today) == D(2026, 11, 1)
    assert month_from_name("February 2028 Fuel Points", today) == D(2028, 2, 1)
    assert month_from_name("Fuel Points", today) is None


def test_buckets_from_program_names_and_fallbacks():
    today = D(2026, 12, 29)
    raw = [
        program("November Fuel Points", 1250),
        program("December Fuel Points", 340),
        program("Fuel Points", 50),  # no month -> today's month
        {"programDisplayInfo": {"loyaltyProgramName": "Annual Savings"},
         "programBalance": {"balance": 123.45, "balanceDescription": "$123.45"}},  # not points
        {"junk": True}, "nope",
    ]
    buckets = parse_points_buckets(raw, today=today)
    assert [b.program_name for b in buckets] == ["November Fuel Points", "December Fuel Points", "Fuel Points"]
    nov, dec, plain = buckets
    assert (nov.earning_month, nov.expires_on, nov.days_until_expiry) == ("2026-11", "2026-12-31", 2)
    assert nov.expiring_soon and nov.redeemable_blocks == 12
    assert nov.grocery_value_cents == 1000  # $10/day cap
    assert nov.fuel_value_cents == 1000  # 10 blocks (cap) x 10c x 10 gal
    assert (dec.expires_on, dec.days_until_expiry, dec.expiring_soon) == ("2027-01-31", 33, False)
    assert plain.earning_month == "2026-12" and not plain.expiring_soon  # < 100 points never flagged


def test_explicit_api_dates_win():
    today = D(2028, 2, 20)
    buckets = parse_points_buckets([
        program("Fuel Points", 500, expirationDate="2028-02-29T23:59:59"),
        program("Other Points", 200, earningMonth="2028-01"),
    ], today=today)
    by_name = {b.program_name: b for b in buckets}
    assert by_name["Fuel Points"].expires_on == "2028-02-29" and by_name["Fuel Points"].earning_month == "2028-01"
    assert by_name["Other Points"].expires_on == "2028-02-29" and by_name["Other Points"].days_until_expiry == 9


def test_points_parsed_from_description_string():
    raw = [{"programDisplayInfo": {"loyaltyProgramName": "Fuel Points"},
            "programBalance": {"balanceDescription": "1,234 points"}}]
    assert parse_points_buckets(raw, today=D(2026, 5, 1))[0].points == 1234


def test_value_helpers_caps():
    assert grocery_value_cents(3) == 300 and grocery_value_cents(25) == 1000 and grocery_value_cents(-1) == 0
    assert fuel_value_cents(3, 12) == 360  # 30c/gal x 12 gal
    assert fuel_value_cents(25, 12) == 1200  # 1,000-point cap -> $1/gal
    assert fuel_value_cents(10, 50) == 3500  # 35-gallon cap
    assert fuel_value_cents(10, 7.5) == 750


@pytest.mark.parametrize("gallons, expected", [(6.0, "grocery"), (9.99, "grocery"), (10.0, "tie"),
                                               (10.01, "fuel"), (15.0, "fuel")])
def test_break_even_recommendation(gallons, expected):
    report = analyze_rewards([program("Fuel Points", 1000)], tank_gallons=gallons, today=D(2026, 6, 10))
    assert report.recommendation == expected
    assert report.break_even_gallons == 10.0
    assert report.rationale


def test_report_totals_caps_and_expiring_value():
    today = D(2026, 12, 29)
    report = analyze_rewards([program("November Fuel Points", 1250), program("December Fuel Points", 340),
                              program("October Fuel Points", 999)], tank_gallons=15, warn_days=7, today=today)
    # October points expired on Nov 30 and no longer count.
    assert report.total_points == 1590 and report.redeemable_blocks == 15
    assert report.grocery_value_cents == 1000  # $10/day cap
    assert report.fuel_value_cents == 1500  # $1/gal cap x 15 gal
    assert report.recommendation == "fuel"
    assert [b.program_name for b in report.expiring_soon] == ["November Fuel Points"]
    assert report.expiring_points == 1250 and report.expiring_value_cents == 1200
    data = report.to_dict()
    assert data["expiring_soon"][0]["expires_on"] == "2026-12-31"
    assert any("activate" in n for n in data["notes"])


def test_warn_days_window_and_no_points():
    raw = [program("November Fuel Points", 400)]
    assert not analyze_rewards(raw, warn_days=1, today=D(2026, 12, 29)).expiring_soon
    assert analyze_rewards(raw, warn_days=2, today=D(2026, 12, 29)).expiring_soon
    assert analyze_rewards(raw, warn_days=0, today=D(2026, 12, 31)).expiring_soon  # expires today
    empty = analyze_rewards([program("Fuel Points", 40)], today=D(2026, 12, 29))
    assert empty.redeemable_blocks == 0 and any("at least 100" in n for n in empty.notes)


def test_captured_on_anchors_offline_month_inference():
    # Snapshot taken in December, analysed in January: unnamed bucket belongs to December.
    report = analyze_rewards([program("Fuel Points", 500)], today=D(2027, 1, 3), captured_on=D(2026, 12, 20))
    assert report.buckets[0].earning_month == "2026-12" and report.buckets[0].expires_on == "2027-01-31"


def test_points_records_keep_raw():
    raw = [program("December Fuel Points", 300), {"programDisplayInfo": {"loyaltyProgramName": "X"}}]
    rows = rewards.points_records(raw, today=D(2026, 12, 29))
    assert rows[0] == {"program_name": "December Fuel Points", "earning_month": "2026-12", "points": 300,
                       "raw": raw[0]}
    assert rows[1]["points"] is None and rows[1]["program_name"] == "X"


def test_expired_buckets_and_non_points_programs_carry_no_value():
    today = D(2026, 12, 29)
    raw = [program("October Fuel Points", 900),  # expired Nov 30
           {"programDisplayInfo": {"loyaltyProgramName": "Annual Savings"},
            "programBalance": {"balance": 123.45, "balanceDescription": "123.45"}}]
    buckets = parse_points_buckets(raw, today=today)
    assert [b.program_name for b in buckets] == ["October Fuel Points"]
    expired = buckets[0]
    assert expired.days_until_expiry < 0 and expired.redeemable_blocks == 0
    assert expired.grocery_value_cents == expired.fuel_value_cents == 0
    report = analyze_rewards(raw, today=today)
    assert report.total_points == 0 and report.grocery_value_cents == 0 and report.expiring_value_cents == 0


def test_partial_balances_from_different_months_are_not_pooled():
    report = analyze_rewards([program("November Fuel Points", 60), program("December Fuel Points", 40)],
                             tank_gallons=12, today=D(2026, 12, 29))
    assert report.total_points == 100 and report.redeemable_blocks == 0
    assert report.grocery_value_cents == report.fuel_value_cents == 0
    assert any("not combined" in n for n in report.notes)
    # Single-day / single-fill caps still apply to large per-month balances.
    big = analyze_rewards([program("November Fuel Points", 1550), program("December Fuel Points", 950)],
                          tank_gallons=40, today=D(2026, 12, 29))
    assert big.redeemable_blocks == 24 and big.grocery_value_cents == 1000 and big.fuel_value_cents == 3500
