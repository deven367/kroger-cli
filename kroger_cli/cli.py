"""Business logic behind the ``kroger`` commands and the interactive menu.

Every ``option_*`` method returns a JSON-serialisable dict (``{"ok": True, ...}``)
and renders human-readable output only when ``json_output`` is off. Failures
raise :class:`~kroger_cli.errors.KrogerError` subclasses.
"""

from __future__ import annotations

import sys
import time

import click
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from kroger_cli import helper
from kroger_cli.api import KrogerAPI
from kroger_cli.config import Settings
from kroger_cli.errors import KrogerAPIError, KrogerError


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

    # ------------------------------------------------------------- accessors

    @property
    def config(self):
        return self.settings.parser

    @property
    def domain(self) -> str:
        return self.settings.domain

    def credentials(self):
        return self.settings.credentials()

    def show(self, *renderables) -> None:
        """Human output (suppressed in JSON mode)."""
        if not self.json_output:
            self.console.print(*renderables)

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

        first_name = self.config.get("profile", "first_name", fallback="")
        if first_name:
            self.console.print(Panel(f"[bold]Welcome Back, {first_name}! :smiley:\n"
                                     "[dark_blue]Kroger[/dark_blue] CLI[/bold]", box=box.ASCII))
        else:
            self.console.print(Panel("[bold]Welcome to [dark_blue]Kroger[/dark_blue] CLI[/bold] (unofficial "
                                     "command line interface)", box=box.ASCII))

        actions = {
            1: ("Display account info", self.option_account_info),
            2: ("Clip all digital coupons", self.option_clip_coupons),
            3: ("Purchases Summary", self.option_purchases_summary),
            4: ("Points Balance", self.option_points_balance),
            5: ("Complete Kroger’s Survey (to earn 50 points)", self.option_survey),
            6: ("Sign in via browser window (saves the session)", self.option_login),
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

    def _missing_survey_fields(self):
        profile = self.config["profile"]
        return [f for f in helper.survey_mandatory_fields if not profile.get(f, "")]

    def _get_details_for_survey(self) -> None:
        if not self.config.get("profile", "first_name", fallback=""):
            self.console.print("[bold]Retrieving the account info needed for the survey form. Please wait..[/bold]")
            self.option_account_info()

        missing = self._missing_survey_fields()
        if not missing:
            return
        if not self.interactive:
            raise KrogerError("The survey needs these profile fields in config.ini [profile]: "
                              + ", ".join(missing) + " (or run `kroger survey` interactively).")
        self.console.print("[bold]We need some extra information in order to fill out the feedback form.[/bold]")
        for field in missing:
            value = click.prompt(helper.survey_field_labels[field], type=int if field == "age" else str)
            self.config["profile"][field] = str(value)
        self.settings.save()

    def option_survey(self) -> dict:
        self._get_details_for_survey()
        if not self.api.complete_survey():
            raise KrogerAPIError("Couldn't complete the feedback form.")
        self.show("[bold]The feedback form has been completed successfully![/bold]")
        return {"ok": True, "survey_completed": True}

    def option_account_info(self) -> dict:
        info = self.api.get_account_info()
        if not info:
            raise KrogerAPIError("Couldn't retrieve the account info.")
        helper.map_account_info(self.config, info)
        self.settings.save()
        profile = self.settings.profile()
        self.show(list(profile.items()))
        return {"ok": True, "profile": profile}

    def option_points_balance(self) -> dict:
        balance = self.api.get_points_balance()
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

    def option_clip_coupons(self) -> dict:
        result = self.api.clip_coupons()
        if not isinstance(result, dict) or not result.get("ok"):
            raise KrogerAPIError("Couldn't clip the coupons.")
        self.show(f"[bold]Clicked {result.get('clipped', 0)} coupon buttons on your account! :thumbs_up:[/bold]")
        return result

    def option_purchases_summary(self) -> dict:
        purchases = self.api.get_purchases_summary()
        data = helper.process_purchases_summary(purchases) if purchases is not None else None
        if data is None:
            raise KrogerAPIError("Couldn't retrieve the purchases (or there are none).")
        first = data["first_purchase"]["transactionTime"][:10]
        last = data["last_purchase"]["transactionTime"][:10]
        total = data["total"]

        table = Table(title=f"Purchases Summary ({first} to {last})")
        for column in ("Year", "Store Visits", "Dollars Spent", "Dollars Saved"):
            table.add_column(column)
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
