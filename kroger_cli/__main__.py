"""``kroger`` command-line entry point.

Nothing heavy happens at import time: :class:`~kroger_cli.cli.KrogerCLI` (and
Playwright) are created lazily inside commands, so ``--help`` is instant and
never prompts.
"""

from __future__ import annotations

import json
import math
import sys

import click

from kroger_cli.diet import PROFILES  # light: no Playwright, no KrogerCLI
from kroger_cli.errors import KrogerError, sanitize


class AppState:
    def __init__(self, json_output: bool, no_cache: bool, domain: str | None, headed: bool):
        self.json_output = json_output
        self.no_cache = no_cache
        self.domain = domain
        self.headed = headed
        self._cli = None

    @property
    def cli(self):
        if self._cli is None:
            from kroger_cli.cli import KrogerCLI

            self._cli = KrogerCLI(json_output=self.json_output, no_cache=self.no_cache,
                                  domain=self.domain, headless=not self.headed)
        return self._cli


def _fail(state: AppState, message: str, code: int = 1):
    if state._cli is not None:  # last line of defence: never echo credentials
        message = sanitize(message, (*state._cli.credentials(), state._cli.settings.api_credentials()[1]))
    if state.json_output:
        click.echo(json.dumps({"ok": False, "error": message}))
    else:
        click.secho(f"Error: {message}", fg="red", bold=True, err=True)
    sys.exit(code)


def run(ctx: click.Context, action) -> None:
    """Run ``action(kroger_cli)``, emit JSON if requested, and set the exit code."""
    state: AppState = ctx.obj
    try:
        result = action(state.cli)
    except KrogerError as exc:
        _fail(state, str(exc))
    except KeyboardInterrupt:
        _fail(state, "Interrupted", code=130)
    if result is None:
        result = {"ok": True}
    if state.json_output:
        click.echo(json.dumps(result, default=str))
    if not result.get("ok", False):
        sys.exit(1)


class JsonUsageError(click.UsageError):
    """A usage error reported as one JSON document on stdout (``--json`` mode); exit code 2."""

    def show(self, file=None) -> None:
        click.echo(json.dumps({"ok": False, "error": self.format_message()}))


class KrogerGroup(click.Group):
    """Keeps stdout machine-readable for usage errors when ``--json`` is given; human mode is unchanged."""

    def make_context(self, info_name, args, parent=None, **extra):
        json_mode = "--json" in args
        try:
            return super().make_context(info_name, args, parent=parent, **extra)
        except click.UsageError as exc:
            if json_mode and not isinstance(exc, JsonUsageError):
                raise JsonUsageError(exc.format_message(), exc.ctx) from None
            raise

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except click.UsageError as exc:
            if ctx.params.get("json_output") and not isinstance(exc, JsonUsageError):
                raise JsonUsageError(exc.format_message(), exc.ctx) from None
            raise


def _finite(ctx, param, value):
    if value is not None and not math.isfinite(value):
        raise click.BadParameter(f"{value} is not a finite number.")
    return value


@click.group(cls=KrogerGroup, invoke_without_command=True, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--json", "json_output", is_flag=True, help="Emit machine-readable JSON on stdout (logs go to stderr).")
@click.option("--no-cache", is_flag=True, help="Bypass the on-disk response cache.")
@click.option("--domain", envvar="KROGER_DOMAIN", metavar="DOMAIN",
              help="Store domain to use, e.g. ralphs.com (env: KROGER_DOMAIN).")
@click.option("--headed", "--disable-headless", "headed", is_flag=True,
              help="Show the browser window instead of running headless (useful for debugging).")
@click.pass_context
def cli(ctx, json_output, no_cache, domain, headed):
    """Unofficial CLI for Kroger-family grocery stores."""
    ctx.obj = AppState(json_output, no_cache, domain, headed)
    if ctx.invoked_subcommand is not None:
        return
    if json_output or not sys.stdin.isatty():
        if json_output:
            _fail(ctx.obj, "No command given; run `kroger --help` for the list of commands.", code=2)
        click.echo(ctx.get_help())
        return
    try:
        ctx.obj.cli.prompt_options()
    except KrogerError as exc:
        _fail(ctx.obj, str(exc))


@cli.command("account-info", help="Display account info.")
@click.pass_context
def account_info(ctx):
    run(ctx, lambda k: k.option_account_info())


def _options(*options):
    def decorate(func):
        for option in reversed(options):
            func = option(func)
        return func

    return decorate


diet_options = _options(
    click.option("--diet", type=click.Choice(PROFILES, case_sensitive=False), default=None,
                 help="Dietary profile (default: diet.toml `profile`, else lacto-vegetarian)."),
    click.option("--diet-file", type=click.Path(dir_okay=False), default=None,
                 help="diet.toml with profile/allow/deny/include_review (env: KROGER_DIET_FILE; "
                      "default ~/.config/kroger-cli/diet.toml)."),
)


def list_option(help_text):
    return click.option("--list", "list_file", type=click.Path(exists=True, dir_okay=False), default=None,
                        help=help_text)


coupon_filter_options = _options(
    diet_options,
    click.option("--include-review", is_flag=True,
                 help="Also include coupons whose diet status is uncertain (soups, chili, ramen, ...)."),
    click.option("--include-cashback", is_flag=True, help="Also load and consider Cash Back offers."),
    list_option("Shopping list file (one item per line); matching coupons rank higher."),
    click.option("--limit", type=click.IntRange(min=1), default=None, help="Consider at most N coupons."),
    click.option("--no-history", is_flag=True,
                 help="Ignore local purchase/clip history when ranking (history boosts brands you buy)."),
)


@cli.command("offers")
@coupon_filter_options
@click.option("--unclipped-only", is_flag=True, help="Hide coupons that are already clipped.")
@click.pass_context
def offers(ctx, **options):
    """Show available coupons ranked by priority, with diet verdicts (read-only)."""
    run(ctx, lambda k: k.option_offers(**options))


@cli.command("clip-coupons")
@click.option("--dry-run", is_flag=True, help="Show what would be clipped without clipping anything.")
@coupon_filter_options
@click.option("--cap", type=click.IntRange(min=1), default=None,
              help="Clip cap to respect (can only lower the cap Kroger reports; default 150).")
@click.option("--ids", default=None, metavar="ID[,ID...]", help="Only clip these comma-separated coupon ids.")
@click.pass_context
def clip_coupons(ctx, **options):
    """Clip the best diet-compatible digital coupons, verifying each clip.

    Coupons are ranked: fuel-point multipliers, free items, shopping-list
    matches, brands/items from your local purchase history, Weekly Digital
    Deals, personalized offers, then Cash Back, with dollar value breaking
    ties. Uncertain items are skipped unless --include-review is given.
    """
    run(ctx, lambda k: k.option_clip_coupons(**options))


@cli.command("purchases-summary", help="Purchases Summary (receipts are saved to the local history database).")
@click.pass_context
def purchases_summary(ctx):
    run(ctx, lambda k: k.option_purchases_summary())


@cli.command("points-balance", help="Retrieve Points Balance (a snapshot is saved to the local history database).")
@click.pass_context
def points_balance(ctx):
    run(ctx, lambda k: k.option_points_balance())


@cli.command("rewards")
@click.option("--tank-gallons", type=click.FloatRange(min=0), default=10.0, show_default=True, callback=_finite,
              help="Gallons you expect to pump at your next fill-up.")
@click.option("--warn-days", type=click.IntRange(min=0), default=7, show_default=True,
              help="Flag points expiring within this many days.")
@click.option("--offline", is_flag=True, help="Use the latest saved points snapshot (no browser).")
@click.pass_context
def rewards_cmd(ctx, **options):
    """Expiring fuel points and whether to redeem them for groceries or fuel.

    100 points take $1.00 off groceries ($10/day cap, activate before checkout)
    or 10 cents/gal off fuel (1,000 points / $1.00 per gallon cap, up to 35
    gallons), so fuel only wins for fill-ups above 10 gallons. Points earned in
    a month expire at the end of the following month.
    """
    run(ctx, lambda k: k.option_rewards(**options))


@cli.command("survey")
@click.option("--mark-done", "mark_done", metavar="ENTRY_ID", default=None,
              help="Record that you finished the survey for this Entry ID (offline).")
@click.option("--list", "list_only", is_flag=True, help="List tracked surveys from the local database (offline).")
@click.pass_context
def survey(ctx, mark_done, list_only):
    """Get the pre-filled survey link for your latest receipt.

    Reads the Entry ID, date and time from your newest receipt and prints the
    krogerstoresfeedback.com link with them filled in. You answer the survey
    yourself (Kroger awards the fuel points); then run --mark-done so the same
    receipt is not offered again. Nothing is submitted on your behalf.
    """
    if mark_done and list_only:
        raise click.UsageError("--mark-done and --list are mutually exclusive.")
    run(ctx, lambda k: k.option_survey(mark_done=mark_done, list_only=list_only))


@cli.command("plan")
@click.argument("items", nargs=-1)
@list_option("Shopping list file (one item per line, # comments allowed).")
@click.option("--offline", is_flag=True,
              help="Use the last known coupon catalog and local clip history instead of opening the browser.")
@diet_options
@click.option("--include-review", is_flag=True, help="Plan items whose diet status is uncertain instead of blocking.")
@click.option("--include-cashback", is_flag=True, help="Also match Cash Back offers.")
@click.option("--credit/--no-credit", default=True, show_default=True,
              help="Whether a monthly non-restaurant DoorDash card credit is available for unmatched items.")
@click.option("--dashpass-min-cents", type=click.IntRange(min=0), default=1200, show_default=True,
              help="DashPass free-delivery subtotal threshold, in cents.")
@click.option("--prices/--no-prices", default=False, show_default=True,
              help="Look up local shelf prices via the Public API (needs KROGER_CLIENT_ID/SECRET and a default "
                   "store; works with --offline to skip browser coupons). Items on sale route in_store.")
@click.pass_context
def plan(ctx, items, **options):
    """Plan a shopping list: in-store Kroger with coupons vs a DoorDash credit order.

    Each item is diet-checked, matched against Kroger coupons and deals
    (showing which matching coupons still need clipping), and routed to
    in_store, doordash_credit_candidate (for dd-cli), or blocked_diet.
    """
    run(ctx, lambda k: k.option_plan(items, **options))


@cli.command("stores")
@click.option("--zip", "zip_code", metavar="ZIP", default=None, help="Search for stores near this 5-digit ZIP code.")
@click.option("--chain", default=None, help="Only this chain, e.g. KROGER, RALPHS, FRYS.")
@click.option("--radius", type=click.IntRange(1, 100), default=10, show_default=True, help="Search radius in miles.")
@click.option("--limit", type=click.IntRange(1, 200), default=10, show_default=True, help="Maximum stores to list.")
@click.option("--set-default", metavar="LOCATION_ID", default=None,
              help="Save this store as the default for `price` and `plan --prices` (offline).")
@click.pass_context
def stores(ctx, **options):
    """Find nearby stores via the official Kroger Public API and pick a default.

    Needs KROGER_CLIENT_ID and KROGER_CLIENT_SECRET (free app at
    developer.kroger.com) for searching; --set-default alone works offline.
    """
    run(ctx, lambda k: k.option_stores(**options))


@cli.command("price")
@click.argument("query")
@click.option("--location-id", metavar="LOCATION_ID", default=None,
              help="Store to price at (default: KROGER_LOCATION_ID or `kroger stores --set-default`).")
@click.option("--brand", default=None, help="Only products of this brand.")
@diet_options
@click.option("--limit", type=click.IntRange(1, 50), default=10, show_default=True, help="Maximum products to list.")
@click.pass_context
def price(ctx, query, **options):
    """Local regular and promo prices, aisle, stock and diet status for QUERY.

    Uses the official Kroger Public API (KROGER_CLIENT_ID/KROGER_CLIENT_SECRET);
    no browser or sign-in needed.
    """
    run(ctx, lambda k: k.option_price(query, **options))


@cli.command("login")
@click.option("--import-state", "import_state", type=click.Path(exists=True, dir_okay=False),
              help="Import a storage_state.json exported by `kroger login` on another machine.")
@click.option("--status", is_flag=True, help="Show the saved session status (offline, no browser).")
@click.pass_context
def login(ctx, import_state, status):
    """Sign in once in a browser window and save the session.

    Later commands reuse the saved session headlessly. On a host without a
    display, run this on another machine and use --import-state here.
    """
    if import_state and status:
        raise click.UsageError("--import-state and --status are mutually exclusive.")
    if status:
        run(ctx, lambda k: k.option_session_status())
    elif import_state:
        run(ctx, lambda k: k.option_import_state(import_state))
    else:
        run(ctx, lambda k: k.option_login())


@cli.command("logout")
@click.pass_context
def logout(ctx):
    """Delete the saved session and persistent browser profile."""
    run(ctx, lambda k: k.option_logout())


if __name__ == "__main__":
    cli()
