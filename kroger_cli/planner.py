"""Route a shopping list using dietary rules, local sale prices and available credit."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from kroger_cli.diet import DietConfig, DietVerdict, classify_item
from kroger_cli.errors import ConfigError

ROUTES = ("in_store", "doordash_credit_candidate", "blocked_diet")


def load_shopping_list(path: str | Path) -> list[str]:
    file = Path(path).expanduser()
    try:
        lines = file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"Could not read shopping list {file}: {exc}") from exc
    return [term for line in lines if (term := line.partition("#")[0].strip())]


@dataclass
class PlannedItem:
    item: str
    verdict: DietVerdict
    route: str
    reason: str
    in_store_price: dict | None = None

    def to_dict(self) -> dict:
        return {"item": self.item, "diet": self.verdict.to_dict(), "route": self.route,
                "reason": self.reason, "in_store_price": self.in_store_price}


@dataclass
class ShoppingPlan:
    diet_profile: str
    include_review: bool
    credit_available: bool
    dashpass_min_cents: int
    items: list[PlannedItem]

    def by_route(self, route: str) -> list[PlannedItem]:
        return [i for i in self.items if i.route == route]

    def counts(self) -> dict[str, int]:
        return {**{route: len(self.by_route(route)) for route in ROUTES}, "total": len(self.items)}

    @property
    def guidance(self) -> list[str]:
        if not self.by_route("doordash_credit_candidate"):
            return []
        return [f"Compare prices in dd-cli. The DashPass subtotal target is ${self.dashpass_min_cents / 100:.2f}."]

    def to_dict(self) -> dict:
        return {
            "diet_profile": self.diet_profile,
            "include_review": self.include_review,
            "credit_available": self.credit_available,
            "dashpass_min_cents": self.dashpass_min_cents,
            "items": [i.to_dict() for i in self.items],
            "routes": {route: [i.item for i in self.by_route(route)] for route in ROUTES},
            "counts": self.counts(),
            "guidance": self.guidance,
        }


def plan_shopping_list(items: Iterable[str], *, diet_config: DietConfig, include_review: bool = False,
                       credit_available: bool = True, dashpass_min_cents: int = 1200,
                       price_lookup: Callable[[str], dict | None] | None = None) -> ShoppingPlan:
    """Look up a price only once per eligible item, preserving shopping list order."""
    include_review = include_review or diet_config.include_review
    seen: set[str] = set()
    planned: list[PlannedItem] = []
    for raw in items:
        item = " ".join(raw.split())
        if not item or item.casefold() in seen:
            continue
        seen.add(item.casefold())
        verdict = classify_item(item, config=diet_config)
        if verdict.status == "deny" or (verdict.status == "review" and not include_review):
            hint = " (use --include-review to plan it)" if verdict.status == "review" else ""
            planned.append(PlannedItem(item, verdict, "blocked_diet", verdict.reason + hint))
            continue
        price = price_lookup(item) if price_lookup else None
        if price and price.get("on_sale"):
            route, reason = "in_store", "on sale in store"
        elif not credit_available:
            route, reason = "in_store", "no DoorDash credit available"
        else:
            route = "doordash_credit_candidate"
            reason = "no confirmed sale" if price else "no local price available"
        planned.append(PlannedItem(item, verdict, route, reason, price))
    return ShoppingPlan(diet_config.profile, include_review, credit_available, dashpass_min_cents, planned)
