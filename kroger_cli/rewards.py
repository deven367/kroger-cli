"""Fuel-points expiry tracking and the grocery-vs-fuel redemption optimizer.

Pure functions only (no browser, no network). The rules modelled here:

* Ordinary Kroger fuel points earned in month M expire on the last calendar day
  of month M+1 (November points -> December 31, December points -> January 31
  of the next year, January points -> February 28/29).
* Grocery redemption: every 100 points takes $1.00 off a grocery order, at most
  $10.00 (1,000 points) per day, and it must be activated before checkout.
* Fuel redemption: every 100 points takes 10 cents off each gallon, at most
  $1.00/gal (1,000 points) per fill-up and up to 35 gallons.

So 100 points are worth $1.00 at the register and ``10 cents x gallons`` at the
pump: fuel wins only for fill-ups above 10 gallons.

Conservative assumptions (stated, not guessed from Kroger's site):

* Only programs whose name or balance text says "points"/"pts" are points; dollar
  tallies such as "Annual Savings" are ignored even when their balance is numeric.
* Expired buckets are listed but carry no redeemable blocks or value.
* Redeemable 100-point blocks are counted per earning month, so 60 + 40 points
  from two different months make no block (a note reports such partial balances).
"""

from __future__ import annotations

import calendar
import datetime
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from kroger_cli.helper import first_value as _first

POINTS_PER_BLOCK = 100
GROCERY_CENTS_PER_BLOCK = 100  # $1.00 off groceries per 100 points
GROCERY_MAX_BLOCKS_PER_DAY = 10  # $10/day cap
FUEL_CENTS_PER_GALLON_PER_BLOCK = 10  # 10 cents/gal per 100 points
FUEL_MAX_BLOCKS_PER_FILL = 10  # 1,000 points = $1.00/gal cap
FUEL_MAX_GALLONS = 35.0
BREAK_EVEN_GALLONS = GROCERY_CENTS_PER_BLOCK / FUEL_CENTS_PER_GALLON_PER_BLOCK  # 10.0

MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
MONTHS["sept"] = 9
MONTH_RE = re.compile(r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\.?\b(?:\s+(\d{4}))?", re.I)

POINTS_WORD_RE = re.compile(r"\b(?:points?|pts?)\b", re.I)
EXPIRY_KEYS = ("expirationDate", "expiryDate", "expiresOn", "expireDate", "pointsExpirationDate",
               "expirationDt", "expiration")
EARNING_KEYS = ("earningMonth", "earnedMonth", "earningPeriodStartDate", "periodStartDate", "earningStartDate",
                "startDate")


# ------------------------------------------------------------------ dates


def last_day_of_month(year: int, month: int) -> datetime.date:
    return datetime.date(year, month, calendar.monthrange(year, month)[1])


def expiry_for_earning_month(earning_month: datetime.date) -> datetime.date:
    """Points earned in month M expire on the last day of month M+1 (Dec -> Jan 31 next year)."""
    year, month = earning_month.year, earning_month.month + 1
    if month == 13:
        year, month = year + 1, 1
    return last_day_of_month(year, month)


def _parse_date(value: Any) -> datetime.date | None:
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    match = re.match(r"(\d{4})-(\d{1,2})(?:-(\d{1,2}))?", text)
    if match:
        try:
            return datetime.date(int(match[1]), int(match[2]), int(match[3] or 1))
        except ValueError:
            return None
    match = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\b", text)
    if match:
        year = int(match[3]) + (2000 if len(match[3]) == 2 else 0)
        try:
            return datetime.date(year, int(match[1]), int(match[2]))
        except ValueError:
            return None
    return None


def month_from_name(name: str, today: datetime.date) -> datetime.date | None:
    """``"November Fuel Points"`` -> the most recent November not after ``today`` (first of month)."""
    match = MONTH_RE.search(name or "")
    if not match:
        return None
    month = MONTHS[match.group(1).lower()]
    if match.group(2):
        return datetime.date(int(match.group(2)), month, 1)
    year = today.year if month <= today.month else today.year - 1
    return datetime.date(year, month, 1)


def _points(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[,\s]|points?|pts?", "", value, flags=re.I)
        if re.fullmatch(r"-?\d+(\.\d+)?", digits):
            return int(float(digits))
    return None


# ------------------------------------------------------------------ models


@dataclass
class PointsBucket:
    program_name: str
    points: int
    earning_month: str  # YYYY-MM
    expires_on: str  # YYYY-MM-DD
    days_until_expiry: int
    redeemable_blocks: int
    grocery_value_cents: int
    fuel_value_cents: int
    expiring_soon: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RewardsReport:
    as_of: str
    tank_gallons: float
    warn_days: int
    buckets: list[PointsBucket]
    total_points: int
    redeemable_blocks: int
    grocery_value_cents: int
    fuel_value_cents: int
    fuel_gallons_applied: float
    break_even_gallons: float
    recommendation: str  # "grocery" | "fuel" | "tie"
    rationale: str
    expiring_points: int
    expiring_value_cents: int
    notes: list[str] = field(default_factory=list)

    @property
    def expiring_soon(self) -> list[PointsBucket]:
        return [b for b in self.buckets if b.expiring_soon]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["expiring_soon"] = [b.to_dict() for b in self.expiring_soon]
        return data


# ------------------------------------------------------------------ parsing


def grocery_value_cents(blocks: int) -> int:
    """Value of one single-day grocery redemption ($1 per 100 points, $10/day cap)."""
    return min(max(blocks, 0), GROCERY_MAX_BLOCKS_PER_DAY) * GROCERY_CENTS_PER_BLOCK


def fuel_value_cents(blocks: int, gallons: float) -> int:
    """Value of one fill-up (10 cents/gal per 100 points, 1,000-point cap, 35-gallon cap)."""
    per_gallon = min(max(blocks, 0), FUEL_MAX_BLOCKS_PER_FILL) * FUEL_CENTS_PER_GALLON_PER_BLOCK
    return int(round(per_gallon * min(max(gallons, 0.0), FUEL_MAX_GALLONS)))


def parse_points_buckets(raw_balance: Any, *, tank_gallons: float = 10.0, warn_days: int = 7,
                         today: datetime.date | None = None,
                         captured_on: datetime.date | None = None) -> list[PointsBucket]:
    """Turn a points-summary payload (list of programs) into :class:`PointsBucket` records.

    ``captured_on`` (when the payload was fetched) anchors month inference for
    offline snapshots; it defaults to ``today``.
    """
    today = today or datetime.date.today()
    anchor = captured_on or today
    buckets = []
    for item in raw_balance or []:
        if not isinstance(item, Mapping):
            continue
        display = item.get("programDisplayInfo") or {}
        balance = item.get("programBalance") or {}
        if not isinstance(display, Mapping) or not isinstance(balance, Mapping):
            continue
        name = str(display.get("loyaltyProgramName") or item.get("programName") or "").strip()
        description = str(balance.get("balanceDescription") or "")
        points = _points(balance.get("balance"))
        if points is None:
            points = _points(description)
        if points is None or description.strip().startswith("$") or not POINTS_WORD_RE.search(f"{name} {description}"):
            continue  # not a points program (e.g. a dollar savings tally)

        expires = None
        for node in (balance, display, item):
            expires = _parse_date(_first(node, EXPIRY_KEYS))
            if expires:
                break
        earning = None
        for node in (balance, display, item):
            earning = _parse_date(_first(node, EARNING_KEYS))
            if earning:
                earning = earning.replace(day=1)
                break
        if earning is None and expires is None:
            earning = month_from_name(name, anchor)
        if earning is None and expires is not None:
            prev = expires.replace(day=1) - datetime.timedelta(days=1)
            earning = prev.replace(day=1)
        if earning is None:
            earning = anchor.replace(day=1)
        if expires is None:
            expires = expiry_for_earning_month(earning)

        days = (expires - today).days
        blocks = max(points, 0) // POINTS_PER_BLOCK if days >= 0 else 0  # expired points redeem for nothing
        buckets.append(PointsBucket(
            program_name=name or "Fuel Points",
            points=points,
            earning_month=f"{earning:%Y-%m}",
            expires_on=expires.isoformat(),
            days_until_expiry=days,
            redeemable_blocks=blocks,
            grocery_value_cents=grocery_value_cents(blocks),
            fuel_value_cents=fuel_value_cents(blocks, tank_gallons),
            expiring_soon=0 <= days <= warn_days and points >= POINTS_PER_BLOCK,
        ))
    buckets.sort(key=lambda b: (b.expires_on, b.program_name))
    return buckets


def points_records(raw_balance: Any, *, today: datetime.date | None = None) -> list[dict]:
    """Rows for :meth:`KrogerStore.record_points` (one per program, raw payload kept)."""
    today = today or datetime.date.today()
    rows = []
    for item in raw_balance or []:
        if not isinstance(item, Mapping):
            continue
        parsed = parse_points_buckets([item], today=today)
        display = item.get("programDisplayInfo") or {}
        name = display.get("loyaltyProgramName") if isinstance(display, Mapping) else None
        if parsed:
            rows.append({"program_name": parsed[0].program_name, "earning_month": parsed[0].earning_month,
                         "points": parsed[0].points, "raw": item})
        elif name:
            rows.append({"program_name": str(name), "earning_month": None, "points": None, "raw": item})
    return rows


# ------------------------------------------------------------------ analysis


def recommend(tank_gallons: float) -> tuple[str, str]:
    fuel_per_block = FUEL_CENTS_PER_GALLON_PER_BLOCK * min(max(tank_gallons, 0.0), FUEL_MAX_GALLONS)
    if tank_gallons < BREAK_EVEN_GALLONS:
        return "grocery", (f"A {tank_gallons:g}-gallon fill-up makes 100 points worth {fuel_per_block:.0f}¢ at the "
                           f"pump vs $1.00 off groceries; fuel only wins above {BREAK_EVEN_GALLONS:g} gallons.")
    if tank_gallons > BREAK_EVEN_GALLONS:
        return "fuel", (f"A {tank_gallons:g}-gallon fill-up makes 100 points worth {fuel_per_block:.0f}¢ at the "
                        f"pump vs $1.00 off groceries (break-even is {BREAK_EVEN_GALLONS:g} gallons; the fuel "
                        f"discount stops growing at {FUEL_MAX_GALLONS:g} gallons).")
    return "tie", (f"At exactly {BREAK_EVEN_GALLONS:g} gallons, 100 points are worth $1.00 either way; pick "
                   "whichever you will use first.")


def analyze_rewards(raw_balance: Any, *, tank_gallons: float = 10.0, warn_days: int = 7,
                    today: datetime.date | None = None, captured_on: datetime.date | None = None) -> RewardsReport:
    """Expiry warnings plus the grocery-vs-fuel recommendation for a points-summary payload.

    ``expiring_value_cents`` is the face value of the points expiring within
    ``warn_days`` (``$1.00`` per 100 points), i.e. roughly what is lost if they
    are not redeemed in time.
    """
    today = today or datetime.date.today()
    buckets = parse_points_buckets(raw_balance, tank_gallons=tank_gallons, warn_days=warn_days, today=today,
                                   captured_on=captured_on)
    live = [b for b in buckets if b.days_until_expiry >= 0]
    total_points = sum(max(b.points, 0) for b in live)
    blocks = sum(b.redeemable_blocks for b in live)  # per earning month: partial balances are not pooled
    expiring = [b for b in buckets if b.expiring_soon]
    expiring_points = sum(b.points for b in expiring)
    partial = sum(max(b.points, 0) % POINTS_PER_BLOCK for b in live)
    recommendation, rationale = recommend(tank_gallons)
    notes = [
        "Grocery: 100 points = $1.00 off, at most $10.00 (1,000 points) per day; activate the redemption "
        "before checkout.",
        "Fuel: 100 points = 10¢/gal off, at most $1.00/gal (1,000 points) per fill-up, up to 35 gallons.",
    ]
    if blocks == 0:
        notes.append("You need at least 100 unexpired points before anything can be redeemed.")
    if partial and len(live) > 1:
        notes.append(f"{partial:,} points sit in partial (<100) balances from different earning months; they are not "
                     "combined into blocks here (conservative assumption).")
    if expiring:
        soonest = min(b.expires_on for b in expiring)
        notes.append(f"{expiring_points:,} points expire within {warn_days} days (first on {soonest}); redeem "
                     "them before they lapse.")
    return RewardsReport(
        as_of=today.isoformat(),
        tank_gallons=float(tank_gallons),
        warn_days=warn_days,
        buckets=buckets,
        total_points=total_points,
        redeemable_blocks=blocks,
        grocery_value_cents=grocery_value_cents(blocks),
        fuel_value_cents=fuel_value_cents(blocks, tank_gallons),
        fuel_gallons_applied=min(max(float(tank_gallons), 0.0), FUEL_MAX_GALLONS),
        break_even_gallons=BREAK_EVEN_GALLONS,
        recommendation=recommendation,
        rationale=rationale,
        expiring_points=expiring_points,
        expiring_value_cents=sum(b.redeemable_blocks for b in expiring) * GROCERY_CENTS_PER_BLOCK,
        notes=notes,
    )
