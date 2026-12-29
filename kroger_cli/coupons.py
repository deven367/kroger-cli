"""Coupon model, payload parsing, priority scoring and clip selection.

Everything here is pure (no browser, no network) so it can be unit-tested and
reused by later features (e.g. purchase-history-aware planning).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from kroger_cli.diet import DietConfig, DietVerdict, classify_item, normalize
from kroger_cli.errors import ConfigError

OfferType = Literal["fuel_points", "free_item", "weekly_digital_deal", "best_customer", "cash_back", "digital_coupon"]
OFFER_TYPES = ("fuel_points", "free_item", "weekly_digital_deal", "best_customer", "cash_back", "digital_coupon")

DEFAULT_CLIP_CAP = 150

# Each tier is worth more than every lower tier combined (powers of two above the value bonus), so the order
# fuel > free > shopping list > history > Weekly Digital Deal > Best Customer > Cash Back > plain digital coupon
# is strict: e.g. a Weekly Digital Deal on the shopping list (16000 + 4000) never beats a free item (32000).
VALUE_BONUS_CAP = 999  # dollar value only breaks ties within a tier
SCORE_CASH_BACK = VALUE_BONUS_CAP + 1  # 1000
SCORE_BEST_CUSTOMER = SCORE_CASH_BACK * 2  # 2000
SCORE_WEEKLY_DIGITAL_DEAL = SCORE_CASH_BACK * 4  # 4000
SCORE_HISTORY = SCORE_CASH_BACK * 8  # 8000
SCORE_SHOPPING_LIST = SCORE_CASH_BACK * 16  # 16000
SCORE_FREE = SCORE_CASH_BACK * 32  # 32000
SCORE_FUEL = SCORE_CASH_BACK * 64  # 64000
TYPE_SCORES = {
    "fuel_points": (SCORE_FUEL, "fuel points / rewards multiplier"),
    "free_item": (SCORE_FREE, "free item"),
    "weekly_digital_deal": (SCORE_WEEKLY_DIGITAL_DEAL, "Weekly Digital Deal"),
    "best_customer": (SCORE_BEST_CUSTOMER, "personalized / Best Customer offer"),
    "cash_back": (SCORE_CASH_BACK, "Cash Back"),
}


@dataclass
class Coupon:
    coupon_id: str
    title: str
    short_description: str = ""
    brand: str = ""
    categories: list[str] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)
    savings_cents: int | None = None
    savings_label: str = ""
    offer_type: str = "digital_coupon"
    is_clipped: bool = False
    expiration_date: str | None = None
    source: str = "api"

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Coupon:
        known = {f: data[f] for f in cls.__dataclass_fields__ if f in data}
        return cls(**known)

    @property
    def search_text(self) -> str:
        return " ".join([self.title, self.short_description, self.brand, *self.categories, *self.departments])

    @property
    def is_cash_back(self) -> bool:
        return self.offer_type == "cash_back"


@dataclass
class CouponCatalog:
    coupons: list[Coupon] = field(default_factory=list)
    clipped_count: int | None = None
    clip_cap: int | None = None
    clip_endpoints: list[dict] = field(default_factory=list)  # observed during discovery (debug/info only)

    def to_dict(self) -> dict:
        return {"coupons": [c.to_dict() for c in self.coupons], "clipped_count": self.clipped_count,
                "clip_cap": self.clip_cap, "clip_endpoints": list(self.clip_endpoints)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CouponCatalog:
        return cls(coupons=[Coupon.from_dict(c) for c in data.get("coupons", [])],
                   clipped_count=data.get("clipped_count"), clip_cap=data.get("clip_cap"),
                   clip_endpoints=list(data.get("clip_endpoints") or []))

    def merge(self, other: CouponCatalog) -> CouponCatalog:
        """Union by coupon id; clipped state is sticky, counts keep the first known value."""
        by_id = {c.coupon_id: c for c in self.coupons}
        for coupon in other.coupons:
            existing = by_id.get(coupon.coupon_id)
            if existing is None:
                by_id[coupon.coupon_id] = coupon
                continue
            existing.is_clipped = existing.is_clipped or coupon.is_clipped
            if coupon.is_cash_back:
                existing.offer_type = "cash_back"
            for name in ("short_description", "brand", "savings_label", "expiration_date"):
                if not getattr(existing, name) and getattr(coupon, name):
                    setattr(existing, name, getattr(coupon, name))
            if existing.savings_cents is None:
                existing.savings_cents = coupon.savings_cents
        return CouponCatalog(
            coupons=list(by_id.values()),
            clipped_count=self.clipped_count if self.clipped_count is not None else other.clipped_count,
            clip_cap=self.clip_cap if self.clip_cap is not None else other.clip_cap,
            clip_endpoints=self.clip_endpoints + [e for e in other.clip_endpoints if e not in self.clip_endpoints],
        )


# ---------------------------------------------------------------------- parsing

ID_KEYS = ("couponId", "coupon_id", "id", "offerId", "offer_id", "krogerCouponNumber", "couponNumber", "ecouponId")
TITLE_KEYS = ("title", "displayTitle", "name", "headline", "shortDescription", "description", "brandName")
DESCRIPTION_KEYS = ("shortDescription", "short_description", "description", "displayDescription",
                    "requirementDescription", "longDescription", "summary")
BRAND_KEYS = ("brandName", "brand", "manufacturer")
LABEL_KEYS = ("savingsLabel", "savingsText", "displaySavings", "valueText", "offerText", "savingsDescription",
              "badgeText", "displayValue")
AMOUNT_KEYS = ("savings", "value", "amount", "savingsAmount", "discountAmount", "rewardAmount", "cashBackAmount")
CENTS_KEYS = ("savingsCents", "savings_cents", "valueInCents", "amountCents")
EXPIRY_KEYS = ("expirationDate", "expiration_date", "expiryDate", "endDate", "expiration", "expiresOn")
CLIPPED_KEYS = ("isClipped", "is_clipped", "clipped", "addedToCard", "isAddedToCard", "loaded", "isLoaded")
CLIPPED_COUNT_KEYS = ("clippedCount", "clipped_count", "clippedCouponsCount", "couponsClipped", "totalClipped",
                      "clippedCouponCount", "numberOfClippedCoupons")
CAP_KEYS = ("clipLimit", "clip_cap", "clipCap", "maxClipCount", "maximumClips", "maxClips",
            "couponClipLimit")
LIST_KEYS = ("coupons", "couponList", "offers", "items", "results", "cashBack", "cashback", "cashBackOffers",
             "cashbackOffers")
CASH_BACK_LIST_KEYS = {"cashback", "cashbackoffers"}

# Genuine free-item promos only; "free" as a product descriptor ("All Free Clear", "Free & Clear",
# "Free Range Eggs", "Cage Free", "Gluten Free", "Sugar Free", ...) never matches.
FREE_PROMO_RE = re.compile(
    r"^\s*free\b(?!\s*(?:[-&/]|and\b|range\b|clear\b|from\b|of\b|standing\b|style\b))"
    r"|\bfree\s*(?:items?|friday|downloads?|products?|gifts?)\b"
    r"|\bget\s+(?:\d+|one|two|a|an)\s+free\b"
    r"|\bsave\s+100\s*%",
    re.I,
)


def parse_savings(text: str) -> int | None:
    """``"Save $2.00"`` -> 200, ``"50¢ OFF"`` -> 50, ``"$1.25 off 2"`` -> 125; else ``None``."""
    if not text:
        return None
    match = re.search(r"\$\s*(\d+(?:\.\d{1,2})?)", text)
    if match:
        return round(float(match.group(1)) * 100)
    match = re.search(r"(\d+)\s*(?:¢|c\b|cents?\b)", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    return None


def is_free_text(text: str) -> bool:
    """True for free-item promos ("FREE Bread", "Buy 1 Get 1 Free", "Free Friday Download", "Save 100%").

    Never true for descriptors such as "Gluten Free", "Cage Free" or "All Free Clear".
    """
    return bool(text) and bool(FREE_PROMO_RE.search(text.replace("_", " ")))


FUEL_RE = re.compile(r"\b(\d+\s*x\s*(fuel\s*)?points?|fuel\s*points?|bonus\s*points?|points?\s*multiplier)\b", re.I)
WDD_RE = re.compile(r"\b(weekly\s*digital\s*deals?|wdd)\b", re.I)
BEST_CUSTOMER_RE = re.compile(r"\b(best\s*customer|personali[sz]ed|just\s*for\s*you|for\s*you|targeted|exclusive)\b",
                              re.I)
CASH_BACK_RE = re.compile(r"\bcash\s*back\b|\bcashback\b", re.I)


def savings_snippet(text: str) -> str:
    """Short savings label pulled out of free text: ``"4X Fuel Points"``, ``"$2.00 off"``, ``"FREE"``."""
    if not text:
        return ""
    match = FUEL_RE.search(text)
    if match:
        return match.group(0)
    match = re.search(r"\$\s*\d+(?:\.\d{1,2})?(?:\s*(?:off|cash\s*back))?|\d+\s*¢(?:\s*off)?", text, re.I)
    if match:
        return match.group(0)
    return "FREE" if is_free_text(text) else ""


def _first(item: Mapping, keys: Iterable[str]) -> Any:
    for key in keys:
        value = item.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        return str(_first(value, ("name", "displayName", "value", "text", "label")) or "")
    return str(value).strip()


def _names(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, Mapping)):
        value = [value]
    if not isinstance(value, list):
        return []
    return [name for name in (_text(v) for v in value) if name]


def _flags_text(item: Mapping) -> str:
    """Type/badge/special-savings strings used to classify the offer."""
    parts = []
    for key in ("type", "offerType", "couponType", "programType", "promotionType", "badge", "badges", "tags",
                "specialSavings", "specialOffers", "offerCategory", "cashbackCashoutType", "redemptionType"):
        parts.extend(_names(item.get(key)))
    for key, label in (("isWeeklyDigitalDeal", "weekly digital deal"), ("weeklyDigitalDeal", "weekly digital deal"),
                       ("isPersonalized", "personalized"), ("isBestCustomer", "best customer"),
                       ("isFree", "free item"), ("isFreeItem", "free item"), ("isCashBack", "cash back"),
                       ("isFuelPoints", "fuel points")):
        if item.get(key) is True:
            parts.append(label)
    return " ".join(parts)


def classify_offer(*, flags: str, label: str, title: str, description: str, cash_back: bool) -> str:
    if cash_back or CASH_BACK_RE.search(flags):
        return "cash_back"
    text = " ".join((flags, label, title, description))
    if FUEL_RE.search(text):
        return "fuel_points"
    if is_free_text(flags) or is_free_text(label) or is_free_text(title):
        return "free_item"
    if WDD_RE.search(text):
        return "weekly_digital_deal"
    if BEST_CUSTOMER_RE.search(flags) or BEST_CUSTOMER_RE.search(label):
        return "best_customer"
    return "digital_coupon"


def coupon_from_item(item: Mapping, *, cash_back: bool = False, source: str = "api") -> Coupon | None:
    coupon_id = _first(item, ID_KEYS)
    if coupon_id is None or isinstance(coupon_id, (Mapping, list)):
        return None
    title = _text(_first(item, TITLE_KEYS))
    description = _text(_first(item, DESCRIPTION_KEYS))
    if description == title:
        description = _text(_first(item, DESCRIPTION_KEYS[1:]))
        if description == title:
            description = ""
    brand = _text(_first(item, BRAND_KEYS))
    label = _text(_first(item, LABEL_KEYS))
    savings: int | None = None
    cents = _first(item, CENTS_KEYS)
    amount = _first(item, AMOUNT_KEYS)
    if isinstance(cents, (int, float)) and not isinstance(cents, bool):
        savings = int(round(cents))
    elif isinstance(amount, (int, float)) and not isinstance(amount, bool):
        savings = int(round(amount * 100))
    elif isinstance(amount, str):
        savings = parse_savings(amount) or parse_savings("$" + amount if re.fullmatch(r"\d+(\.\d+)?", amount) else "")
        label = label or amount
    if savings is None:
        savings = parse_savings(label) or parse_savings(title) or parse_savings(description)
    if not label:
        label = savings_snippet(title) or savings_snippet(description)
    if not label and savings is not None:
        label = f"${savings / 100:.2f}"
    clipped = _first(item, CLIPPED_KEYS)
    status = str(item.get("status") or item.get("clipStatus") or "").lower()
    is_clipped = bool(clipped is True or (isinstance(clipped, str) and clipped.lower() in ("true", "yes", "1"))
                      or status in ("clipped", "added", "loaded"))
    expiry = _first(item, EXPIRY_KEYS)
    offer_type = classify_offer(flags=_flags_text(item), label=label, title=title, description=description,
                                cash_back=cash_back)
    return Coupon(
        coupon_id=str(coupon_id),
        title=title or description or str(coupon_id),
        short_description=description,
        brand=brand,
        categories=_names(item.get("categories") or item.get("category")),
        departments=_names(item.get("departments") or item.get("department")),
        savings_cents=savings,
        savings_label=label,
        offer_type=offer_type,
        is_clipped=is_clipped,
        expiration_date=str(expiry) if expiry is not None else None,
        source=source,
    )


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _looks_like_coupon(item: Any) -> bool:
    return isinstance(item, Mapping) and _first(item, ID_KEYS) is not None and (
        _first(item, TITLE_KEYS) is not None or _first(item, DESCRIPTION_KEYS) is not None
    )


def parse_coupons_payload(payload: Any, *, cash_back: bool = False) -> CouponCatalog:
    """Normalise Kroger coupon JSON into a :class:`CouponCatalog`.

    Accepts ``{"data": {"coupons": [...]}}``, ``{"coupons": [...]}``, a bare list,
    coupons keyed by id (``{"coupons": {"123": {...}}}``), and ``cashBack`` lists.
    """
    catalog = CouponCatalog()
    seen: dict[str, Coupon] = {}

    def add(item: Any, is_cash_back: bool) -> None:
        coupon = coupon_from_item(item, cash_back=is_cash_back) if isinstance(item, Mapping) else None
        if coupon is None:
            return
        if coupon.coupon_id in seen:
            catalog_one = CouponCatalog([seen[coupon.coupon_id]]).merge(CouponCatalog([coupon]))
            seen[coupon.coupon_id] = catalog_one.coupons[0]
        else:
            seen[coupon.coupon_id] = coupon

    def walk(node: Any, is_cash_back: bool, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(node, list):
            for item in node:
                if _looks_like_coupon(item):
                    add(item, is_cash_back)
                elif isinstance(item, (Mapping, list)):
                    walk(item, is_cash_back, depth + 1)
            return
        if not isinstance(node, Mapping):
            return
        if catalog.clipped_count is None:
            catalog.clipped_count = _int(_first(node, CLIPPED_COUNT_KEYS))
        if catalog.clip_cap is None:
            catalog.clip_cap = _int(_first(node, CAP_KEYS))
        for key, value in node.items():
            child_cash_back = is_cash_back or key.lower() in CASH_BACK_LIST_KEYS
            if key in LIST_KEYS or key.lower() in CASH_BACK_LIST_KEYS:
                if isinstance(value, Mapping) and value and all(isinstance(v, Mapping) for v in value.values()):
                    value = [{"id": k, **v} if _first(v, ID_KEYS) is None else v for k, v in value.items()]
                walk(value, child_cash_back, depth + 1)
            elif key in ("data", "result", "response", "payload", "page") and isinstance(value, (Mapping, list)):
                walk(value, child_cash_back, depth + 1)

    if _looks_like_coupon(payload):
        add(payload, cash_back)
    else:
        walk(payload, cash_back, 0)
    catalog.coupons = list(seen.values())
    return catalog


def coupons_from_dom(rows: Iterable[Mapping[str, Any]]) -> CouponCatalog:
    """Coupons from the read-only DOM extractor (``id``/``title``/``description``/``savings``/``clipped``...)."""
    seen: dict[str, Coupon] = {}
    for row in rows:
        coupon_id = str(row.get("id") or "").strip()
        if not coupon_id or coupon_id in seen:
            continue
        title = str(row.get("title") or "").strip()
        description = str(row.get("description") or "").strip()
        label = str(row.get("savings") or "").strip()
        badge = str(row.get("badge") or "").strip()
        button = str(row.get("buttonText") or "")
        clipped = bool(row.get("clipped")) or bool(re.search(r"unclip|clipped|added|loaded", button, re.I))
        seen[coupon_id] = Coupon(
            coupon_id=coupon_id,
            title=title or description or coupon_id,
            short_description=description if description != title else "",
            brand=str(row.get("brand") or "").strip(),
            categories=_names(row.get("categories")),
            savings_cents=parse_savings(label) or parse_savings(title) or parse_savings(description),
            savings_label=label,
            offer_type=classify_offer(flags=badge, label=label, title=title, description=description,
                                      cash_back=bool(row.get("cashBack"))),
            is_clipped=clipped,
            expiration_date=(str(row["expiration"]).strip() or None) if row.get("expiration") else None,
            source="dom",
        )
    return CouponCatalog(coupons=list(seen.values()))


# ---------------------------------------------------------------------- scoring


def _tokens(text: str) -> set[str]:
    return {t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t
            for t in normalize(text).split()}


def _matches(term_tokens: set[str], coupon_tokens: set[str]) -> bool:
    return bool(term_tokens) and term_tokens <= coupon_tokens


def score_coupon(coupon: Coupon, *, shopping_list: Iterable[str] = (),
                 history_terms: Iterable[str] = ()) -> tuple[int, list[str]]:
    """Priority score (higher first) and human-readable reasons."""
    score = 0
    reasons: list[str] = []
    bonus = TYPE_SCORES.get(coupon.offer_type)
    if bonus:
        score += bonus[0]
        reasons.append(bonus[1])
    tokens = _tokens(coupon.search_text)
    for terms, points, label in ((shopping_list, SCORE_SHOPPING_LIST, "shopping list"),
                                 (history_terms, SCORE_HISTORY, "bought before")):
        for term in terms:
            if _matches(_tokens(term), tokens):
                score += points
                reasons.append(f"{label}: {term.strip()}")
                break
    if coupon.savings_cents:
        value = min(max(coupon.savings_cents, 0) // 10, VALUE_BONUS_CAP)
        if value:
            score += value
            reasons.append(f"saves ${coupon.savings_cents / 100:.2f}")
    return score, reasons


# -------------------------------------------------------------------- selection


@dataclass
class PlannedCoupon:
    coupon: Coupon
    verdict: DietVerdict
    score: int
    reasons: list[str]

    def to_dict(self) -> dict:
        return {**self.coupon.to_dict(), "diet": self.verdict.to_dict(), "score": self.score,
                "reasons": list(self.reasons)}

    def summary(self) -> dict:
        c = self.coupon
        return {"coupon_id": c.coupon_id, "title": c.title, "offer_type": c.offer_type,
                "savings_label": c.savings_label, "savings_cents": c.savings_cents, "score": self.score,
                "diet": self.verdict.status, "diet_reason": self.verdict.reason}


BUCKETS = ("selected", "already_clipped_items", "skipped_diet", "skipped_review", "skipped_cap", "skipped_limit",
           "skipped_cashback")


@dataclass
class SelectionPlan:
    diet_profile: str
    include_review: bool
    include_cashback: bool
    already_clipped: int
    effective_cap: int
    remaining_slots: int
    selected: list[PlannedCoupon] = field(default_factory=list)
    already_clipped_items: list[PlannedCoupon] = field(default_factory=list)
    skipped_diet: list[PlannedCoupon] = field(default_factory=list)
    skipped_review: list[PlannedCoupon] = field(default_factory=list)
    skipped_cap: list[PlannedCoupon] = field(default_factory=list)
    skipped_limit: list[PlannedCoupon] = field(default_factory=list)
    skipped_cashback: list[PlannedCoupon] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        return {
            "selected": len(self.selected),
            "already_clipped": self.already_clipped,
            "skipped_diet": len(self.skipped_diet),
            "skipped_review": len(self.skipped_review),
            "skipped_cap": len(self.skipped_cap),
            "skipped_limit": len(self.skipped_limit),
            "skipped_cashback": len(self.skipped_cashback),
            "missing_ids": len(self.missing_ids),
        }

    def skipped_samples(self, n: int = 5) -> dict[str, list[dict]]:
        out = {}
        for name in ("skipped_diet", "skipped_review", "skipped_cap", "skipped_limit", "skipped_cashback"):
            items = getattr(self, name)
            if items:
                out[name] = [p.summary() for p in items[:n]]
        return out


def select_coupons(catalog: CouponCatalog, *, diet_config: DietConfig, include_review: bool = False,
                   include_cashback: bool = False, shopping_list: Iterable[str] = (),
                   history_terms: Iterable[str] = (), limit: int | None = None, cap: int | None = None,
                   ids: Iterable[str] | None = None) -> SelectionPlan:
    """Decide which coupons to clip, best first, within the account's clip cap.

    ``cap`` can only lower a cap discovered from Kroger's payload (never raise
    it); with neither, :data:`DEFAULT_CLIP_CAP` applies. ``ids`` restricts the
    candidates to those coupon ids (explicitly requested Cash Back offers are
    allowed without ``include_cashback``); diet rules still apply.
    ``history_terms`` lets callers boost previously purchased items.
    """
    shopping_list = [t for t in shopping_list if t and t.strip()]
    history_terms = [t for t in history_terms if t and t.strip()]
    include_review = include_review or diet_config.include_review
    wanted = None
    missing: list[str] = []
    if ids is not None:
        wanted = list(dict.fromkeys(str(i).strip() for i in ids if str(i).strip()))
        known = {c.coupon_id for c in catalog.coupons}
        missing = [i for i in wanted if i not in known]

    visible_clipped = sum(1 for c in catalog.coupons if c.is_clipped)
    already = max(catalog.clipped_count or 0, visible_clipped)
    base_cap = catalog.clip_cap if catalog.clip_cap and catalog.clip_cap > 0 else DEFAULT_CLIP_CAP
    effective_cap = min(cap, base_cap) if cap is not None and cap > 0 else base_cap  # --cap only lowers
    remaining = max(0, effective_cap - already)
    plan = SelectionPlan(diet_profile=diet_config.profile, include_review=include_review,
                         include_cashback=include_cashback, already_clipped=already, effective_cap=effective_cap,
                         remaining_slots=remaining, missing_ids=missing)

    candidates: list[PlannedCoupon] = []
    wanted_set = set(wanted) if wanted is not None else None
    for coupon in catalog.coupons:
        if wanted_set is not None and coupon.coupon_id not in wanted_set:
            continue
        verdict = classify_item(coupon.title, coupon.short_description, coupon.brand, coupon.categories,
                                coupon.departments, config=diet_config)
        score, reasons = score_coupon(coupon, shopping_list=shopping_list, history_terms=history_terms)
        planned = PlannedCoupon(coupon, verdict, score, reasons)
        if coupon.is_clipped:
            plan.already_clipped_items.append(planned)
        elif coupon.is_cash_back and not include_cashback and wanted_set is None:
            plan.skipped_cashback.append(planned)
        elif verdict.status == "deny":
            plan.skipped_diet.append(planned)
        elif verdict.status == "review" and not include_review:
            plan.skipped_review.append(planned)
        else:
            candidates.append(planned)

    def order(p: PlannedCoupon):
        return (-p.score, -(p.coupon.savings_cents or 0), p.coupon.title.lower(), p.coupon.coupon_id)

    candidates.sort(key=order)
    for bucket in (plan.already_clipped_items, plan.skipped_diet, plan.skipped_review, plan.skipped_cashback):
        bucket.sort(key=order)
    if limit is not None and limit >= 0:
        candidates, plan.skipped_limit = candidates[:limit], candidates[limit:]
    plan.selected, plan.skipped_cap = candidates[:remaining], candidates[remaining:]
    return plan


def load_shopping_list(path: str | os.PathLike) -> list[str]:
    """Newline-separated terms; blank lines and ``#`` comments are ignored."""
    file = Path(path).expanduser()
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ConfigError(f"Could not read shopping list {file}: {exc}") from exc
    return [line.split("#", 1)[0].strip() for line in lines if line.split("#", 1)[0].strip()]


def parse_ids(value: str | None) -> list[str] | None:
    if value is None:
        return None
    return [part.strip() for part in value.split(",") if part.strip()]
