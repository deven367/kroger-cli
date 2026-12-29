"""Diet- and coupon-aware shopping-list planner (in-store Kroger vs a DoorDash credit order).

Pure logic: callers pass the coupon catalog (live, cached or rebuilt from the
SQLite clip history). Each list item is diet-checked, matched against Kroger
offers, and routed to one of:

* ``blocked_diet``: denied by the diet rules (or uncertain without ``include_review``);
* ``in_store``: a Kroger coupon/deal applies (clip it before checkout), the
  local store has it on sale (optional Public API price lookup), or no DoorDash
  credit is available;
* ``doordash_credit_candidate``: allowed, no Kroger deal, and a monthly
  non-restaurant card credit can cover it through ``dd-cli``.
"""

from __future__ import annotations

import datetime
import shlex
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from itertools import takewhile

from kroger_cli.coupons import Coupon, CouponCatalog, _matches, _tokens, clip_capacity, score_coupon
from kroger_cli.diet import DietConfig, DietVerdict, classify_item

ROUTES = ("in_store", "doordash_credit_candidate", "blocked_diet")
DEAL_LABELS = {
    "fuel_points": "fuel-points multiplier",
    "free_item": "free item",
    "weekly_digital_deal": "Weekly Digital Deal",
    "best_customer": "Best Customer offer",
    "cash_back": "Cash Back offer",
    "digital_coupon": "digital coupon",
}


def coupon_is_active(coupon: Coupon, today: datetime.date) -> bool:
    """False only when the coupon has a parseable ISO expiration date before ``today``."""
    value = (coupon.expiration_date or "").strip()[:10]
    try:
        return len(value) < 10 or datetime.date.fromisoformat(value) >= today
    except ValueError:
        return True


@dataclass
class CouponMatch:
    coupon_id: str
    title: str
    offer_type: str
    savings_label: str
    savings_cents: int | None
    clipped: bool
    score: int
    diet_status: str = "allow"

    def to_dict(self) -> dict:
        return {**asdict(self), "deal": DEAL_LABELS.get(self.offer_type, self.offer_type)}


@dataclass
class PlannedItem:
    item: str
    verdict: DietVerdict
    route: str
    reason: str
    matches: list[CouponMatch] = field(default_factory=list)
    in_store_price: dict | None = None  # Product.price_summary() from the Public API, when looked up

    @property
    def clipped_coupon_ids(self) -> list[str]:
        return [m.coupon_id for m in self.matches if m.clipped]

    @property
    def unclipped_coupon_ids(self) -> list[str]:
        return [m.coupon_id for m in self.matches if not m.clipped]

    @property
    def coupons_to_clip(self) -> list[str]:
        """Unclipped matches ranked above the best already-clipped one (all of them if none is clipped)."""
        return [m.coupon_id for m in takewhile(lambda m: not m.clipped, self.matches)]

    def to_dict(self) -> dict:
        return {
            "item": self.item,
            "diet": self.verdict.to_dict(),
            "route": self.route,
            "reason": self.reason,
            "matching_coupons": [m.to_dict() for m in self.matches],
            "best_coupon": self.matches[0].to_dict() if self.matches else None,
            "clipped_coupon_ids": self.clipped_coupon_ids,
            "unclipped_coupon_ids": self.unclipped_coupon_ids,
            "coupons_to_clip": self.coupons_to_clip,
            "in_store_price": self.in_store_price,
        }


@dataclass
class ShoppingPlan:
    diet_profile: str
    include_review: bool
    credit_available: bool
    dashpass_min_cents: int
    items: list[PlannedItem]
    remaining_slots: int = 0
    clip_coupon_ids: list[str] = field(default_factory=list)  # actionable now: within the free clip slots
    clip_command: str | None = None
    guidance: list[str] = field(default_factory=list)

    def by_route(self, route: str) -> list[PlannedItem]:
        return [i for i in self.items if i.route == route]

    @property
    def unclipped_matching_coupon_ids(self) -> list[str]:
        return list(dict.fromkeys(cid for item in self.by_route("in_store") for cid in item.coupons_to_clip))

    def counts(self) -> dict[str, int]:
        counts = {route: len(self.by_route(route)) for route in ROUTES}
        counts["total"] = len(self.items)
        counts["unclipped_matching_coupons"] = len(self.unclipped_matching_coupon_ids)
        return counts

    def to_dict(self) -> dict:
        return {
            "diet_profile": self.diet_profile,
            "include_review": self.include_review,
            "credit_available": self.credit_available,
            "dashpass_min_cents": self.dashpass_min_cents,
            "items": [i.to_dict() for i in self.items],
            "routes": {route: [i.item for i in self.by_route(route)] for route in ROUTES},
            "unclipped_matching_coupon_ids": self.unclipped_matching_coupon_ids,
            "remaining_slots": self.remaining_slots,
            "clip_coupon_ids": list(self.clip_coupon_ids),
            "clip_command": self.clip_command,
            "counts": self.counts(),
            "guidance": list(self.guidance),
        }


def _match_coupons(item: str, coupons: list[Coupon], clipped: set[str], *, diet_config: DietConfig,
                   include_review: bool) -> list[CouponMatch]:
    item_tokens = _tokens(item)
    matches = []
    for coupon in coupons:
        if not _matches(item_tokens, _tokens(coupon.search_text)):
            continue
        verdict = classify_item(coupon.title, coupon.short_description, coupon.brand, coupon.categories,
                                coupon.departments, config=diet_config)
        if verdict.status == "deny" or (verdict.status == "review" and not include_review):
            continue  # e.g. "cheese" must not pull in a cheese-and-bacon coupon
        score, _ = score_coupon(coupon, shopping_list=[item])
        matches.append(CouponMatch(coupon.coupon_id, coupon.title, coupon.offer_type, coupon.savings_label,
                                   coupon.savings_cents, coupon.is_clipped or coupon.coupon_id in clipped, score,
                                   verdict.status))
    # Clipped coupons first within equal scores: they need no action before checkout.
    matches.sort(key=lambda m: (-m.score, not m.clipped, -(m.savings_cents or 0), m.title.lower(), m.coupon_id))
    return matches


def plan_shopping_list(items: Iterable[str], *, catalog: CouponCatalog, diet_config: DietConfig,
                       include_review: bool = False, credit_available: bool = True, dashpass_min_cents: int = 1200,
                       clipped_ids: Iterable[str] = (), include_cashback: bool = True,
                       today: datetime.date | None = None,
                       price_lookup: Callable[[str], dict | None] | None = None,
                       clip_command: Sequence[str] = ("kroger", "clip-coupons")) -> ShoppingPlan:
    """Route every list item to ``in_store``, ``doordash_credit_candidate`` or ``blocked_diet``.

    ``clip_command`` is the shell command prefix for the suggested clip step
    (callers add the domain/diet options the plan was made with); the planner
    appends ``--include-review``/``--include-cashback`` when the chosen coupons
    need them and only the ids that fit the account's free clip slots.
    ``price_lookup(item)`` (called only for diet-allowed items) returns a
    local in-store price summary; an ``on_sale`` price counts as a Kroger deal.
    """
    today = today or datetime.date.today()
    include_review = include_review or diet_config.include_review
    clipped = {str(i) for i in clipped_ids}
    active = [c for c in catalog.coupons if coupon_is_active(c, today)]
    coupons = [c for c in active if include_cashback or not c.is_cash_back]
    seen: set[str] = set()
    planned: list[PlannedItem] = []
    for raw in items:
        item = " ".join(str(raw or "").split())
        if not item or item.lower() in seen:
            continue
        seen.add(item.lower())
        verdict = classify_item(item, config=diet_config)
        if verdict.status == "deny":
            planned.append(PlannedItem(item, verdict, "blocked_diet", f"not {diet_config.profile}: {verdict.reason}"))
            continue
        if verdict.status == "review" and not include_review:
            planned.append(PlannedItem(item, verdict, "blocked_diet",
                                       f"diet status uncertain ({verdict.reason}); use --include-review to plan it"))
            continue
        matches = _match_coupons(item, coupons, clipped, diet_config=diet_config, include_review=include_review)
        price = price_lookup(item) if price_lookup else None
        if matches:
            best = matches[0]
            state = "clipped" if best.clipped else "clip before checkout"
            reason = f"{DEAL_LABELS.get(best.offer_type, best.offer_type)}: {best.title} ({state})"
            planned.append(PlannedItem(item, verdict, "in_store", reason, matches, price))
        elif price and price.get("on_sale"):
            regular = f" (reg ${price['regular_cents'] / 100:.2f})" if price.get("regular_cents") else ""
            planned.append(PlannedItem(item, verdict, "in_store", f"on sale in store: {price['description']} "
                                       f"${price['promo_cents'] / 100:.2f}{regular}", matches, price))
        elif not credit_available:
            planned.append(PlannedItem(item, verdict, "in_store", "no Kroger deal; no DoorDash credit available",
                                       matches, price))
        else:
            planned.append(PlannedItem(item, verdict, "doordash_credit_candidate",
                                       "no Kroger coupon or deal; a good fit for the DoorDash card credit", matches,
                                       price))

    plan = ShoppingPlan(diet_config.profile, include_review, credit_available, dashpass_min_cents, planned)
    plan.remaining_slots = clip_capacity(CouponCatalog(active, catalog.clipped_count, catalog.clip_cap))[2]
    plan.clip_coupon_ids = plan.unclipped_matching_coupon_ids[:plan.remaining_slots]
    if plan.clip_coupon_ids:
        chosen = {m.coupon_id: m for item in plan.items for m in item.matches if m.coupon_id in plan.clip_coupon_ids}
        args = list(clip_command)
        if any(m.diet_status == "review" for m in chosen.values()) and "--include-review" not in args:
            args.append("--include-review")
        if any(m.offer_type == "cash_back" for m in chosen.values()):
            args.append("--include-cashback")
        plan.clip_command = shlex.join([*args, "--ids", ",".join(plan.clip_coupon_ids)])
    plan.guidance = _guidance(plan)
    return plan


def _guidance(plan: ShoppingPlan) -> list[str]:
    notes = []
    in_store = plan.by_route("in_store")
    dd = plan.by_route("doordash_credit_candidate")
    blocked = plan.by_route("blocked_diet")
    unclipped, actionable = plan.unclipped_matching_coupon_ids, plan.clip_coupon_ids
    if in_store:
        notes.append(f"Buy {len(in_store)} item(s) in person at Kroger.")
    if unclipped and not actionable:
        notes.append(f"{len(unclipped)} matching coupon(s) need clipping, but your clip limit is full; unclip "
                     "coupons you will not use first.")
    elif unclipped:
        room = (f" (only {plan.remaining_slots} clip slot(s) free; {len(unclipped) - len(actionable)} more matching "
                "coupon(s) do not fit)" if len(actionable) < len(unclipped) else "")
        notes.append(f"Clip {len(actionable)} matching coupon(s) before checkout{room}: {plan.clip_command}")
    if dd:
        notes.append(f"{len(dd)} item(s) have no Kroger deal; order them with the monthly non-restaurant DoorDash "
                     f"card credit via dd-cli, packed into one cart of at least ${plan.dashpass_min_cents / 100:.2f} "
                     "so DashPass waives the delivery fee.")
    if blocked:
        notes.append(f"Skipped {len(blocked)} item(s) that do not fit the {plan.diet_profile} diet (or are uncertain).")
    return notes
