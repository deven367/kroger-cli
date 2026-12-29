"""Business logic behind the ``kroger`` commands and the interactive menu.

Every ``option_*`` method returns a JSON-serialisable dict (``{"ok": True, ...}``)
and renders human-readable output only when ``json_output`` is off. Failures
raise :class:`~kroger_cli.errors.KrogerError` subclasses.
"""

from __future__ import annotations

import datetime
import sys
import time
from pathlib import Path

import click
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from kroger_cli import helper, rewards
from kroger_cli.api import COUPON_CACHE_TTL, KrogerAPI
from kroger_cli.config import Settings
from kroger_cli.coupons import Coupon, CouponCatalog, PlannedCoupon, load_shopping_list, parse_ids, select_coupons
from kroger_cli.diet import DietConfig, classify_item, load_diet_config
from kroger_cli.errors import ConfigError, KrogerAPIError, KrogerError, StoreError
from kroger_cli.planner import plan_shopping_list
from kroger_cli.public_api import KrogerPublicAPI, Product
from kroger_cli.store import KrogerStore


class KrogerCLI:
    def __init__(self, *, json_output: bool = False, no_cache: bool = False, domain: str | None = None,
                 headless: bool = True, interactive: bool | None = None, settings: Settings | None = None):
        self.settings = settings if settings is not None else Settings()
        if domain:
            self.settings.set_domain(domain, persist=False)
        else:
            self.settings.domain  # noqa: B018 - validate the stored domain early
        self.json_output = json_output
        if interactive is None:
            interactive = not json_output and sys.stdin.isatty()
        self.interactive = interactive
        # With --json, stdout is reserved for the JSON document.
        self.console = Console(stderr=json_output)
        self.api = KrogerAPI(self, headless=headless, no_cache=no_cache)
        self._store: KrogerStore | None = None
        self._public_api: KrogerPublicAPI | None = None

    # ------------------------------------------------------------- accessors

    @property
    def config(self):
        return self.settings.parser

    @property
    def domain(self) -> str:
        return self.settings.domain

    def credentials(self):
        return self.settings.credentials()

    @property
    def store(self) -> KrogerStore:
        """Local SQLite history, opened on first use."""
        if self._store is None:
            self._store = KrogerStore()
        return self._store

    @property
    def public_api(self) -> KrogerPublicAPI:
        """Official Public Developer API client (OAuth2 client credentials; no browser)."""
        if self._public_api is None:
            self._public_api = KrogerPublicAPI(*self.settings.api_credentials())
        return self._public_api

    @property
    def account_key(self) -> str:
        """History scope: the configured or verified account (read after any sign-in, which may bind it)."""
        return self.api.cache_key()[1]

    @property
    def profile_section(self) -> str:
        return f"profile:{self.domain}:{self.account_key}"

    def _persist(self, what: str, action) -> None:
        """Best-effort history write: a database problem warns but never fails the command."""
        try:
            action(self.store)
        except StoreError as exc:
            self.console.print(f"[yellow]Warning: could not save {what} to the history database: {exc}[/yellow]")

    def show(self, *renderables, **kwargs) -> None:
        """Human output (suppressed in JSON mode)."""
        if not self.json_output:
            self.console.print(*renderables, **kwargs)

    # ----------------------------------------------------------- interactive

    def prompt_store_selection(self) -> None:
        for store_key, store in helper.stores.items():
            self.console.print(f"[bold]{store_key}[/bold] - {store['label']} ({store['domain']})")
        while True:
            selected = click.prompt("Please select preferred store", type=int, default=1)
            if selected in helper.stores:
                self.settings.set_domain(helper.stores[selected]["domain"])
                self.settings.save()
                break
            self.console.print("[bold red]Incorrect entry, please try again.[/bold red]")
        self.console.rule()

    def prompt_credentials(self) -> None:
        self.console.print("Enter your email and password for the store website (only needed when the saved "
                           "browser session from `kroger login` has expired).")
        email = click.prompt("Username (email)")
        password = click.prompt("Password", hide_input=True)
        self.settings.set_credentials(email, password)
        self.settings.save()

    def prompt_options(self) -> None:
        if not self.settings.exists:
            self.prompt_store_selection()

        first_name = self.config.get(self.profile_section, "first_name", fallback="")
        if first_name:
            self.console.print(Panel(f"[bold]Welcome Back, {first_name}! :smiley:\n"
                                     "[dark_blue]Kroger[/dark_blue] CLI[/bold]", box=box.ASCII))
        else:
            self.console.print(Panel("[bold]Welcome to [dark_blue]Kroger[/dark_blue] CLI[/bold] (unofficial "
                                     "command line interface)", box=box.ASCII))

        actions = {
            1: ("Display account info", self.option_account_info),
            2: ("Clip recommended digital coupons (diet-filtered, best first)", self.option_clip_coupons),
            3: ("Purchases Summary", self.option_purchases_summary),
            4: ("Points Balance", self.option_points_balance),
            5: ("Get the receipt survey link (Kroger awards fuel points once you finish it)", self.option_survey),
            6: ("Sign in via browser window (saves the session)", self.option_login),
            7: ("Rewards: expiring points and grocery vs fuel", self.option_rewards),
            8: ("Re-Enter username/password", self.prompt_credentials),
        }
        while True:
            for key, (label, _) in actions.items():
                self.console.print(f"[bold]{key}[/bold] - {label}")
            self.console.print("[bold]9[/bold] - Exit")
            option = click.prompt("Please select from one of the options", type=int)
            self.console.rule()
            if option == 9:
                return
            if option in actions:
                try:
                    actions[option][1]()
                except KrogerError as exc:
                    self.console.print(f"[bold red]{exc}[/bold red]")
            self.console.rule()
            time.sleep(1)

    # ------------------------------------------------------------------ auth

    def option_login(self) -> dict:
        result = self.api.login()
        self.show(f"[bold]Signed in. Session saved to {result['storage_state']}[/bold]")
        return result

    def option_import_state(self, path) -> dict:
        result = self.api.import_storage_state(path)
        self.show(f"[bold]Imported {result['cookies']} cookies for {result['domain']}.[/bold]")
        return result

    def option_session_status(self) -> dict:
        status = self.api.session_status()
        if status["has_session"]:
            self.show(f"Saved session for [bold]{status['domain']}[/bold]: {status['live_cookies']} live cookies"
                      + (f" (earliest expiry {status['earliest_expiry']})" if status["earliest_expiry"] else ""))
        else:
            self.show(f"No saved session for [bold]{status['domain']}[/bold]. Run `kroger login`.")
        self.show("Email/password fallback: " + ("configured" if status["credentials_available"] else "not configured"))
        return status

    def option_logout(self) -> dict:
        result = self.api.logout()
        self.show("[bold]Signed out; saved session and browser profile removed.[/bold]")
        return result

    # ------------------------------------------------------------ operations

    def option_survey(self, *, mark_done: str | None = None, list_only: bool = False) -> dict:
        """Honest survey helper: hands you the pre-filled link and tracks which Entry IDs you finished."""
        domain = self.domain
        if list_only:
            surveys = self.store.list_surveys(domain, self.account_key)
            if surveys:
                table = Table("Entry ID", "Receipt date", "Status", "Completed", title="Tracked receipt surveys")
                for row in surveys:
                    table.add_row(escape(row["entry_id"]), row["receipt_date"] or "-", row["status"],
                                  (row["completed_at"] or "-")[:10])
                self.show(table)
            else:
                self.show("No surveys tracked yet. Run `kroger survey` after a shopping trip.")
            return {"ok": True, "count": len(surveys), "surveys": surveys}

        if mark_done:
            account, entry_id = self.account_key, mark_done.strip()
            was_tracked = self.store.get_survey(domain, account, entry_id) is not None
            row = self.store.mark_survey_completed(domain, account, entry_id)
            self.show(f"[bold]Marked survey {escape(entry_id)} as completed.[/bold]")
            return {"ok": True, "entry_id": entry_id, "was_tracked": was_tracked, "survey": row}

        info = self.api.get_latest_survey_link()
        account = self.account_key
        existing = self.store.get_survey(domain, account, info["entry_id"])
        if existing and existing["status"] == "completed":
            self.show(f"The survey for your latest receipt ({escape(info['entry_id'])}, {info['receipt_date']}) is "
                      "already marked completed. Nothing to do until your next trip.")
            return {"ok": True, "status": "completed", "already_completed": True, "new": False, **info,
                    "survey": existing}
        row = existing or self.store.record_survey(domain, account, info["entry_id"],
                                                   receipt_date=info["receipt_date"], survey_url=info["survey_url"])
        self.show(f"Latest receipt: {info['receipt_date']} {info['receipt_time']}, Entry ID "
                  f"[bold]{escape(info['entry_id'])}[/bold]")
        self.show("Open this pre-filled link and answer the survey yourself (Kroger awards the fuel points):")
        # soft_wrap keeps the URL and the command copy-pasteable (no inserted line breaks).
        self.show(info["survey_url"], soft_wrap=True, markup=False, highlight=False)
        self.show(f"When you are done, run: [bold]kroger survey --mark-done {escape(info['entry_id'])}[/bold]",
                  soft_wrap=True)
        return {"ok": True, "status": "pending", "already_completed": False, "new": existing is None, **info,
                "survey": row}

    def option_account_info(self) -> dict:
        info = self.api.get_account_info()
        if not info:
            raise KrogerAPIError("Couldn't retrieve the account info.")
        section = self.profile_section
        helper.map_account_info(self.config, info, section)
        self.settings.save()
        profile = self.settings.profile(section)
        self.show(list(profile.items()))
        return {"ok": True, "profile": profile}

    def _fetch_points(self) -> tuple[list, str]:
        """Live (or cached) points summary and its original fetch time; the snapshot is saved once."""
        balance = self.api.get_points_balance()
        if not balance:
            raise KrogerAPIError(f"Couldn't retrieve the points balance. See https://www.{self.domain}/account/dashboard")
        fetched = self.api.fetched_at.get("get_points_balance") or time.time()
        captured_at = datetime.datetime.fromtimestamp(fetched, datetime.timezone.utc).isoformat(timespec="microseconds")
        records = rewards.points_records(balance, today=datetime.date.fromtimestamp(fetched))
        if records:
            self._persist("the points snapshot", lambda st: st.record_points(self.domain, self.account_key, records,
                                                                             captured_at=captured_at))
        return balance, captured_at

    def option_points_balance(self) -> dict:
        balance, _ = self._fetch_points()
        programs = []
        for item in balance or []:
            if not isinstance(item, dict):
                continue
            display = item.get("programDisplayInfo") or {}
            prog = item.get("programBalance") or {}
            name = display.get("loyaltyProgramName")
            if name is None and not prog:
                continue
            programs.append({
                "name": name or "Unknown program",
                "balance": prog.get("balance"),
                "description": prog.get("balanceDescription") or str(prog.get("balance", "")),
            })
        if not programs:
            raise KrogerAPIError("Couldn't retrieve the points balance. See "
                                 f"https://www.{self.domain}/account/dashboard")
        for p in programs:
            self.show(f"{p['name']}: [bold]{p['description']}[/bold]")
        return {"ok": True, "programs": programs}

    def option_rewards(self, *, tank_gallons: float = 10.0, warn_days: int = 7, offline: bool = False) -> dict:
        """Points expiry warnings and the grocery-vs-fuel redemption recommendation."""
        if offline:
            rows = self.store.latest_points(self.domain, self.account_key)
            balance = [r["raw"] for r in rows if isinstance(r.get("raw"), dict)]
            if not balance:
                raise KrogerError("No saved points snapshot for this account yet; run `kroger rewards` (or "
                                  "`kroger points-balance`) online first.")
            captured_at = rows[0]["captured_at"]
        else:
            balance, captured_at = self._fetch_points()
        # Month inference is anchored to when the balance was fetched, so a cached or saved snapshot
        # read after month-end gives the same expiry online and offline.
        try:
            captured_on = datetime.datetime.fromisoformat(captured_at).astimezone().date()
        except ValueError:
            captured_on = None
        report = rewards.analyze_rewards(balance, tank_gallons=tank_gallons, warn_days=warn_days,
                                         captured_on=captured_on)
        if not report.buckets:
            raise KrogerAPIError("The points summary contained no points programs.")

        table = Table("Program", "Points", "Earned", "Expires", "Days left", "Grocery value", "Fuel value",
                      title=f"Fuel points (as of {report.as_of}, fetched {captured_at[:16]})")
        for b in report.buckets:
            days = f"[bold red]{b.days_until_expiry}[/bold red]" if b.expiring_soon else str(b.days_until_expiry)
            table.add_row(escape(b.program_name), f"{b.points:,}", b.earning_month, b.expires_on, days,
                          f"${b.grocery_value_cents / 100:.2f}", f"${b.fuel_value_cents / 100:.2f}")
        self.show(table)
        self.show(f"[bold]Recommendation: {report.recommendation}[/bold] - {report.rationale}")
        self.show(f"With {report.total_points:,} points: ${report.grocery_value_cents / 100:.2f} off groceries today, "
                  f"or ${report.fuel_value_cents / 100:.2f} off a {report.fuel_gallons_applied:g}-gallon fill-up.")
        if report.expiring_points:
            self.show(f"[bold red]{report.expiring_points:,} points (${report.expiring_value_cents / 100:.2f}) "
                      f"expire within {warn_days} days.[/bold red]")
        for note in report.notes:
            self.show(f"[dim]{escape(note)}[/dim]")
        return {"ok": True, "offline": offline, "snapshot_captured_at": captured_at if offline else None,
                "fetched_at": captured_at, **report.to_dict()}

    # --------------------------------------------------------------- coupons

    @staticmethod
    def _diet_config(diet: str | None, diet_file, include_review: bool) -> DietConfig:
        return load_diet_config(diet_file, profile=diet, include_review=True if include_review else None)

    @staticmethod
    def _offer_table(title: str, rows: list[tuple[PlannedCoupon, str]]) -> Table:
        table = Table(title=title, show_lines=False)
        for column, kwargs in (("#", {"justify": "right"}), ("Score", {"justify": "right"}), ("Type", {}),
                               ("Savings", {}), ("Coupon", {"ratio": 3}), ("Diet", {}), ("Why", {"ratio": 2}),
                               ("ID", {"overflow": "fold"})):
            table.add_column(column, **kwargs)
        colours = {"allow": "green", "review": "yellow", "deny": "red"}
        for i, (p, status) in enumerate(rows, 1):
            c = p.coupon
            coupon = f"[bold]{escape(c.title)}[/bold]" + (
                f"\n[dim]{escape(c.short_description)}[/dim]" if c.short_description else "")
            if status != "would_clip":
                coupon += f"\n[italic]{status.replace('_', ' ')}[/italic]"
            diet = f"[{colours[p.verdict.status]}]{p.verdict.status}[/{colours[p.verdict.status]}]"
            table.add_row(str(i), str(p.score), c.offer_type.replace("_", " "), escape(c.savings_label or "-"),
                          coupon, f"{diet}\n[dim]{escape(p.verdict.reason)}[/dim]",
                          escape("; ".join(p.reasons) or "-"), escape(c.coupon_id))
        return table

    def _history_terms(self, no_history: bool) -> list[str]:
        if no_history:
            return []
        try:
            return self.store.history_terms(self.domain, self.account_key)
        except StoreError as exc:
            self.console.print(f"[yellow]Warning: purchase history unavailable: {exc}[/yellow]")
            return []

    def _save_clipped(self, coupons) -> None:
        coupons = list(coupons)
        if coupons:
            self._persist("clipped coupons",
                          lambda st: st.record_clipped_coupons(self.domain, self.account_key, coupons))

    def option_offers(self, *, diet: str | None = None, diet_file=None, include_review: bool = False,
                      include_cashback: bool = False, list_file=None, limit: int | None = None,
                      unclipped_only: bool = False, no_history: bool = False) -> dict:
        """Read-only ranked view of available coupons (never clips anything)."""
        diet_config = self._diet_config(diet, diet_file, include_review)
        shopping = load_shopping_list(list_file) if list_file else []
        catalog = self.api.fetch_coupons(include_cashback)
        history = self._history_terms(no_history)
        self._save_clipped(c for c in catalog.coupons if c.is_clipped)
        plan = select_coupons(catalog, diet_config=diet_config, include_cashback=include_cashback,
                              shopping_list=shopping, history_terms=history)
        rows = [(p, "would_clip") for p in plan.selected] + [(p, "over_cap") for p in plan.skipped_cap]
        if not unclipped_only:
            rows += [(p, "clipped") for p in plan.already_clipped_items]
        rows.sort(key=lambda r: -r[0].score)
        if limit is not None:
            rows = rows[:limit]

        self.show(self._offer_table(f"Coupons ranked for {diet_config.profile}", rows))
        hidden = [f"{len(bucket)} {label}" for bucket, label in (
            (plan.skipped_diet, f"not {diet_config.profile}"),
            (plan.skipped_review, "uncertain (--include-review)"),
            (plan.skipped_cashback, "Cash Back (--include-cashback)")) if bucket]
        self.show(f"{len(rows)} shown; clip cap {plan.effective_cap}, {plan.already_clipped} already clipped, "
                  f"{plan.remaining_slots} slots left" + (f"; hidden: {', '.join(hidden)}" if hidden else ""))
        return {
            "ok": True,
            "diet": diet_config.to_dict(),
            "include_review": plan.include_review,
            "include_cashback": include_cashback,
            "history_terms": len(history),
            "effective_cap": plan.effective_cap,
            "already_clipped": plan.already_clipped,
            "remaining_slots": plan.remaining_slots,
            "count": len(rows),
            "offers": [{**p.to_dict(), "status": status} for p, status in rows],
            "hidden": {
                "diet": [p.to_dict() for p in plan.skipped_diet],
                "review": [p.to_dict() for p in plan.skipped_review],
                "cashback": [p.to_dict() for p in plan.skipped_cashback],
            },
            "counts": plan.counts(),
        }

    def option_clip_coupons(self, *, dry_run: bool = False, diet: str | None = None, diet_file=None,
                            include_review: bool = False, include_cashback: bool = False, list_file=None,
                            limit: int | None = None, cap: int | None = None, ids: str | None = None,
                            no_history: bool = False) -> dict:
        diet_config = self._diet_config(diet, diet_file, include_review)
        shopping = load_shopping_list(list_file) if list_file else []
        # A real clip run re-reads coupons so the cap math uses live clipped counts.
        catalog = self.api.fetch_coupons(include_cashback, fresh=not dry_run)
        history = self._history_terms(no_history)
        plan = select_coupons(catalog, diet_config=diet_config, include_cashback=include_cashback,
                              shopping_list=shopping, history_terms=history, limit=limit, cap=cap,
                              ids=parse_ids(ids))
        result = self.api.clip_selected_coupons(plan, dry_run=dry_run)
        if not isinstance(result, dict):
            raise KrogerAPIError("Couldn't clip the coupons.")
        if not dry_run:  # a preview never changes clip history (and therefore future rankings)
            self._save_clipped(c for c in catalog.coupons if c.is_clipped)
            by_id = {c.coupon_id: c for c in catalog.coupons}
            done = [by_id[e["coupon_id"]] for e in result["clipped_coupons"] + result["already_clipped_coupons"]
                    if e.get("coupon_id") in by_id]
            self._save_clipped(done)

        if dry_run:
            self.show(self._offer_table("Dry run: coupons that would be clipped",
                                        [(p, "would_clip") for p in plan.selected]))
            self.show(f"[bold]Dry run:[/bold] would clip {result['selected']} coupons "
                      f"(cap {result['effective_cap']}, {result['already_clipped']} already clipped, "
                      f"{result['remaining_slots']} slots left). Nothing was changed.")
        else:
            self.show(f"[bold]Clipped {result['clipped']} coupons[/bold] ({result['failed']} failed, "
                      f"{result['already_clipped']} already clipped, {result['remaining_slots_after']} slots left).")
            for item in result["failed_coupons"]:
                self.show(f"[red]Failed:[/red] {escape(item['title'])} ({escape(item['coupon_id'])}): "
                          f"{escape(item.get('error', ''))}")
        skipped = [f"{result[key]} {label}" for key, label in (
            ("skipped_diet", "diet"), ("skipped_review", "uncertain diet"), ("skipped_cap", "over cap"),
            ("skipped_limit", "over --limit"), ("skipped_cashback", "Cash Back")) if result.get(key)]
        if skipped:
            self.show("Skipped: " + ", ".join(skipped))
        if result["missing_ids"]:
            self.show("[yellow]Coupon ids not found:[/yellow] " + ", ".join(result["missing_ids"]))
        return result

    def option_purchases_summary(self) -> dict:
        purchases = self.api.get_purchases_summary()
        data = helper.process_purchases_summary(purchases) if purchases is not None else None
        if data is None:
            raise KrogerAPIError("Couldn't retrieve the purchases (or there are none).")
        self._persist("receipts", lambda st: st.record_purchases(self.domain, self.account_key, purchases))
        first = data["first_purchase"]["transactionTime"][:10]
        last = data["last_purchase"]["transactionTime"][:10]
        total = data["total"]

        table = Table("Year", "Store Visits", "Dollars Spent", "Dollars Saved",
                      title=f"Purchases Summary ({first} to {last})")
        for year, agg in data["years"].items():
            table.add_row(str(year), str(agg["store_visits"]), f"${agg['total']:.2f}", f"${agg['total_savings']:.2f}")
        table.add_row("Total", str(total["store_visits"]), f"${total['total']:.2f}", f"${total['total_savings']:.2f}")
        self.show(table)

        return {
            "ok": True,
            "first_purchase_date": first,
            "last_purchase_date": last,
            "years": {str(k): v for k, v in data["years"].items()},
            "total": total,
        }

    # -------------------------------------------------------- public API

    def option_stores(self, *, zip_code: str | None = None, chain: str | None = None, radius: int = 10,
                      limit: int = 10, set_default: str | None = None) -> dict:
        """Find nearby stores (Public API) and/or save the default ``location_id`` (offline)."""
        if not (zip_code or set_default):
            raise KrogerError("Pass --zip ZIP to search for stores, or --set-default LOCATION_ID.")
        if set_default:
            self.settings.set_location_id(set_default)
            self.settings.save()
            self.show(f"Default store location set to [bold]{escape(set_default.strip())}[/bold].")
        stores = self.public_api.search_locations(zip_code=zip_code, chain=chain, radius_miles=radius,
                                                  limit=limit) if zip_code else []
        default = self.settings.location_id
        if zip_code:
            table = Table("Location ID", "Chain", "Name", "Address", "Phone", title=f"Stores near {zip_code}")
            for s in stores:
                mark = " [green](default)[/green]" if s.location_id == default else ""
                table.add_row(escape(s.location_id) + mark, escape(s.chain), escape(s.name),
                              escape(f"{s.address}, {s.city}, {s.state} {s.zip_code}"), escape(s.phone))
            self.show(table)
            if stores and not default:
                self.show("Save one with: kroger stores --set-default LOCATION_ID")
        return {"ok": True, "location_id": default, "default_set": bool(set_default),
                "stores": [s.to_dict() for s in stores]}

    def _location(self, location_id: str | None) -> str:
        if location_id:
            return self.settings.set_location_id(location_id, persist=False)
        if not self.settings.location_id:
            raise ConfigError("No store selected: pass --location-id, set KROGER_LOCATION_ID, or run "
                              "`kroger stores --zip ZIP --set-default LOCATION_ID`.")
        return self.settings.location_id

    @staticmethod
    def _money(cents: int | None) -> str:
        return f"${cents / 100:.2f}" if cents is not None else "-"

    def option_price(self, query: str, *, location_id: str | None = None, brand: str | None = None,
                     diet: str | None = None, diet_file=None, limit: int = 10) -> dict:
        """Local regular/promo prices, aisles and stock for ``query`` (Public API), with diet verdicts."""
        location = self._location(location_id)
        diet_config = self._diet_config(diet, diet_file, False)
        products = self.public_api.search_products(query, location_id=location, brand=brand, limit=limit)
        rows = [(p, classify_item(p.description, "", p.brand, p.categories, config=diet_config)) for p in products]
        table = Table("Product", "Size", "Regular", "Promo", "Save", "Aisle", "Stock", "Diet",
                      title=f"Prices for {query!r} at store {location}")
        colours = {"allow": "green", "review": "yellow", "deny": "red"}
        for p, v in rows:
            table.add_row(escape(p.description), escape(p.size), self._money(p.regular_cents),
                          self._money(p.promo_cents) if p.on_sale else "-", self._money(p.savings_cents),
                          escape(", ".join(p.aisles) or "-"), escape(p.stock_level or "-"),
                          f"[{colours[v.status]}]{v.status}[/{colours[v.status]}]")
        self.show(table)
        return {"ok": True, "query": query, "location_id": location, "diet": diet_config.to_dict(),
                "products": [{**p.to_dict(), "diet": v.to_dict()} for p, v in rows],
                "counts": {"total": len(rows), "on_sale": sum(p.on_sale for p, _ in rows),
                           **{s: sum(v.status == s for _, v in rows) for s in colours}}}

    def _price_lookup(self, location: str, diet_config: DietConfig, include_review: bool):
        """Per-item lookup for the planner: best diet-compatible priced product, preferring one on sale."""
        ok = {"allow", "review"} if include_review else {"allow"}

        def lookup(item: str) -> dict | None:
            query = " ".join(item.split())
            if len(query) < 3:
                return None
            try:
                found = self.public_api.search_products(query, location_id=location, limit=5)
            except KrogerAPIError as exc:
                self.status(f"[yellow]Warning: price lookup failed for {query!r}: {exc}[/yellow]")
                return None
            products: list[Product] = [
                p for p in found
                if p.regular_cents is not None or p.promo_cents is not None
                if classify_item(p.description, "", p.brand, p.categories, config=diet_config).status in ok]
            best = min(products, key=lambda p: not p.on_sale, default=None)  # stable: relevance order otherwise
            return best.price_summary() if best else None

        return lookup

    # ---------------------------------------------------------------- planner

    def _offline_catalog(self, include_cashback: bool) -> tuple[CouponCatalog, str, float | None]:
        """Last known coupon catalog reconciled with SQLite clip history; never opens a browser.

        The catalog's explicit clip state wins over history observed before it was fetched; history wins
        only when a coupon was seen clipped after the catalog (e.g. by `kroger clip-coupons`).
        """
        history = self.store.recent_clipped_coupons(self.domain, self.account_key, limit=None)
        cached = self.api.cached_coupons(include_cashback)
        catalog, fetched = cached if cached else (CouponCatalog(), None)
        unclipped = {c.coupon_id for c in catalog.coupons if not c.is_clipped}
        updates = []
        for row in history:
            try:
                seen = datetime.datetime.fromisoformat(row["seen_at"]).timestamp()
            except (TypeError, ValueError):
                seen = None
            if fetched is not None and (seen is None or seen <= fetched):
                continue
            if row["coupon_id"] in unclipped and catalog.clipped_count is not None:
                catalog.clipped_count += 1
            fields = {k: v for k, v in {**(row["coupon"] or {}), **row}.items() if v is not None}
            fields.setdefault("title", row["coupon_id"])
            updates.append(Coupon.from_dict({**fields, "is_clipped": True, "source": "history"}))
        catalog = CouponCatalog(updates).merge(catalog)
        return catalog, ("cache" if cached else "history" if history else "none"), fetched

    def option_plan(self, items=(), *, list_file=None, offline: bool = False, diet: str | None = None,
                    diet_file=None, include_review: bool = False, include_cashback: bool = False,
                    credit: bool = True, dashpass_min_cents: int = 1200, prices: bool = False) -> dict:
        """Route a shopping list to in-store Kroger (with coupons) or a DoorDash credit order."""
        wanted = [i for i in items if i and i.strip()] + (load_shopping_list(list_file) if list_file else [])
        if not wanted:
            raise KrogerError("No items to plan; pass them as arguments or with --list FILE.")
        diet_config = self._diet_config(diet, diet_file, include_review)
        lookup = None
        if prices:  # fail fast on a missing store or bad credentials, before any browser work
            location = self._location(None)
            self.public_api._get_token()
            lookup = self._price_lookup(location, diet_config, include_review or diet_config.include_review)
        fetched = time.time()
        if offline:
            catalog, source, fetched = self._offline_catalog(include_cashback)
        else:
            catalog, source = self.api.fetch_coupons(include_cashback), "live"
            self._save_clipped(c for c in catalog.coupons if c.is_clipped)
        command = ["kroger", "--domain", self.domain, "clip-coupons"]
        command += ["--diet", diet] if diet else []
        command += ["--diet-file", str(Path(diet_file).expanduser().resolve())] if diet_file else []
        command += ["--include-review"] if include_review else []
        plan = plan_shopping_list(wanted, catalog=catalog, diet_config=diet_config, include_review=include_review,
                                  credit_available=credit, dashpass_min_cents=dashpass_min_cents,
                                  include_cashback=include_cashback, price_lookup=lookup, clip_command=command)
        stale = source != "live" and (fetched is None or time.time() - fetched > COUPON_CACHE_TTL)
        fetched_iso = (datetime.datetime.fromtimestamp(fetched, datetime.timezone.utc).isoformat(timespec="seconds")
                       if fetched else None)

        table = Table("Item", "Route", "Diet", "Why", "Coupons", *(["Price"] if prices else []),
                      title=f"Shopping plan ({diet_config.profile}, coupons: {source})")
        colours = {"in_store": "green", "doordash_credit_candidate": "cyan", "blocked_diet": "red"}
        for item in plan.items:
            coupons = ", ".join(f"{m.coupon_id}{'' if m.clipped else ' (clip)'}" for m in item.matches[:3]) or "-"
            route = f"[{colours[item.route]}]{item.route.replace('_', ' ')}[/{colours[item.route]}]"
            price = item.in_store_price or {}
            price_cell = [self._money(price.get("promo_cents") if price.get("on_sale") else price.get("regular_cents"))]
            table.add_row(escape(item.item), route, item.verdict.status, escape(item.reason), escape(coupons),
                          *(price_cell if prices else []))
        self.show(table)
        if offline and source == "none":
            self.show("[yellow]No cached coupons or clip history yet; run `kroger offers` online to fill the "
                      "cache.[/yellow]")
        elif stale:
            self.show(f"[yellow]Coupon data is stale (fetched {fetched_iso or 'at an unknown time'}); deals may have "
                      "changed. Run `kroger offers` online to refresh.[/yellow]")
        for note in plan.guidance:
            self.show(f"- {escape(note)}", soft_wrap=True)
        return {"ok": True, "offline": offline, "catalog_source": source, "catalog_fetched_at": fetched_iso,
                "catalog_stale": stale, "prices_location_id": self.settings.location_id if prices else None,
                "diet": diet_config.to_dict(), **plan.to_dict()}
