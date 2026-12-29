"""Command implementations and human-readable tables."""

from __future__ import annotations

from functools import cached_property

from rich.console import Console
from rich.table import Table

from kroger_cli.config import Settings
from kroger_cli.diet import DietConfig, DietVerdict, classify_item, load_diet_config
from kroger_cli.errors import ConfigError, KrogerError
from kroger_cli.planner import load_shopping_list, plan_shopping_list
from kroger_cli.public_api import KrogerPublicAPI, Product


def _money(cents: int | None) -> str:
    return f"${cents / 100:.2f}" if cents is not None else "-"


def _verdict(product: Product, config: DietConfig) -> DietVerdict:
    return classify_item(product.description, brand=product.brand, categories=product.categories, config=config)


class KrogerCLI:
    def __init__(self, json_output: bool = False):
        self.console = Console(markup=False, highlight=False) if not json_output else None
        self._api: KrogerPublicAPI | None = None

    @cached_property
    def settings(self) -> Settings:
        return Settings()

    @property
    def public_api(self) -> KrogerPublicAPI:
        if self._api is None:
            self._api = KrogerPublicAPI(*self.settings.api_credentials())
        return self._api

    def secrets(self) -> list[str]:
        return self._api.secrets() if self._api else []

    def _location(self, location_id: str | None) -> str:
        if location_id is not None:
            return self.settings.set_location_id(location_id, persist=False)
        location = self.settings.location_id
        if not location:
            raise ConfigError("No store selected. Pass --location-id, set KROGER_LOCATION_ID, "
                              "or run `kroger stores --set-default ID`.")
        return location

    def option_stores(self, *, zip_code=None, chain=None, radius=10, limit=10, set_default=None) -> dict:
        if not (zip_code or set_default):
            raise KrogerError("Pass --zip ZIP to search for stores or --set-default ID to save a store.")
        if set_default:
            saved = self.settings.set_location_id(set_default)
            self.settings.save()
            if self.console:
                self.console.print(f"Saved default store {saved}.")
        stores = self.public_api.search_locations(zip_code=zip_code, chain=chain, radius_miles=radius,
                                                  limit=limit) if zip_code else []
        default = self.settings.location_id
        if zip_code and self.console:
            table = Table("Location ID", "Chain", "Name", "Address", "Phone", title=f"Stores near {zip_code}")
            for s in stores:
                mark = " (default)" if s.location_id == default else ""
                table.add_row(s.location_id + mark, s.chain, s.name, f"{s.address}, {s.city}, {s.state} {s.zip_code}",
                              s.phone)
            self.console.print(table)
        return {"ok": True, "location_id": default, "default_set": bool(set_default),
                "stores": [s.to_dict() for s in stores]}

    def option_price(self, query, *, location_id=None, brand=None, diet=None, diet_file=None, limit=10) -> dict:
        location = self._location(location_id)
        config = load_diet_config(diet_file, profile=diet)
        products = self.public_api.search_products(query, location_id=location, brand=brand, limit=limit)
        rows = [(p, _verdict(p, config)) for p in products]
        if self.console:
            table = Table("Product", "Size", "Regular", "Promo", "Save", "Aisle", "Stock", "Diet",
                          title=f"Prices for {query!r} at store {location}")
            for p, v in rows:
                promo = _money(p.promo_cents) if p.on_sale else "-"
                table.add_row(p.description, p.size, _money(p.regular_cents), promo,
                              _money(p.savings_cents), ", ".join(p.aisles) or "-", p.stock_level or "-", v.status)
            self.console.print(table)
        return {"ok": True, "query": query, "location_id": location, "diet": config.to_dict(),
                "products": [{**p.to_dict(), "diet": v.to_dict()} for p, v in rows],
                "counts": {"total": len(rows), "on_sale": sum(p.on_sale for p, _ in rows),
                           **{s: sum(v.status == s for _, v in rows) for s in ("allow", "review", "deny")}}}

    def _price_lookup(self, location: str, config: DietConfig):
        """Prefer a compatible sale, breaking ties in Kroger's relevance order."""
        allowed = {"allow", "review"} if config.include_review else {"allow"}

        def lookup(item: str) -> dict | None:
            if len(item) < 3:
                return None
            products = self.public_api.search_products(item, location_id=location, limit=5)
            candidates = (p for p in products if p.in_store is not False
                          if p.regular_cents is not None or p.promo_cents is not None
                          if _verdict(p, config).status in allowed)
            best = min(candidates, key=lambda p: (not p.on_sale, p.regular_cents is None), default=None)
            return best.price_summary() if best else None

        return lookup

    def option_plan(self, items=(), *, list_file=None, location_id=None, diet=None, diet_file=None,
                    include_review=False, credit=True, dashpass_min_cents=1200, prices=True) -> dict:
        wanted = [i for i in items if i.strip()]
        if list_file:
            wanted.extend(load_shopping_list(list_file))
        if not wanted:
            raise KrogerError("No items to plan. Pass items as arguments or with --list FILE.")
        config = load_diet_config(diet_file, profile=diet, include_review=include_review or None)
        location = self._location(location_id) if prices else None
        lookup = self._price_lookup(location, config) if prices else None
        plan = plan_shopping_list(wanted, diet_config=config, credit_available=credit,
                                  dashpass_min_cents=dashpass_min_cents, price_lookup=lookup)
        if self.console:
            table = Table("Item", "Route", "Diet", "Why", *(["Price", "Aisle"] if prices else []),
                          title=f"Shopping plan ({config.profile})")
            labels = {"in_store": "In store", "doordash_credit_candidate": "DoorDash credit", "blocked_diet": "Skip"}
            for item in plan.items:
                price = item.in_store_price or {}
                cents = price.get("promo_cents") if price.get("on_sale") else price.get("regular_cents")
                cells = [_money(cents), ", ".join(price.get("aisles", [])) or "-"] if prices else []
                table.add_row(item.item, labels[item.route], item.verdict.status, item.reason, *cells)
            self.console.print(table)
            for note in plan.guidance:
                self.console.print(note)
        return {"ok": True, "prices_location_id": location, "diet": config.to_dict(), **plan.to_dict()}
