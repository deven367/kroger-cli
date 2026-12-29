"""``kroger`` command-line entry point.

Nothing heavy happens at import time: :class:`~kroger_cli.cli.KrogerCLI` (and
Playwright) are created lazily inside commands, so ``--help`` is instant and
never prompts.
"""

from __future__ import annotations

import json
import sys

import click

from kroger_cli.diet import PROFILES  # light: no Playwright, no KrogerCLI
from kroger_cli.errors import KrogerError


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


@click.group(invoke_without_command=True, context_settings={"help_option_names": ["-h", "--help"]})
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


DIET_PROFILES = PROFILES


def coupon_filter_options(func):
    """Options shared by `offers` and `clip-coupons`."""
    options = [
        click.option("--diet", type=click.Choice(DIET_PROFILES, case_sensitive=False), default=None,
                     help="Dietary profile (default: diet.toml `profile`, else lacto-vegetarian)."),
        click.option("--diet-file", type=click.Path(dir_okay=False), default=None,
                     help="diet.toml with profile/allow/deny/include_review (env: KROGER_DIET_FILE; "
                          "default ~/.config/kroger-cli/diet.toml)."),
        click.option("--include-review", is_flag=True,
                     help="Also include coupons whose diet status is uncertain (soups, chili, ramen, ...)."),
        click.option("--include-cashback", is_flag=True, help="Also load and consider Cash Back offers."),
        click.option("--list", "list_file", type=click.Path(exists=True, dir_okay=False), default=None,
                     help="Shopping list file (one item per line); matching coupons rank higher."),
        click.option("--limit", type=click.IntRange(min=1), default=None, help="Consider at most N coupons."),
    ]
    for option in reversed(options):
        func = option(func)
    return func


@cli.command("offers")
@coupon_filter_options
@click.option("--unclipped-only", is_flag=True, help="Hide coupons that are already clipped.")
@click.pass_context
def offers(ctx, diet, diet_file, include_review, include_cashback, list_file, limit, unclipped_only):
    """Show available coupons ranked by priority, with diet verdicts (read-only)."""
    run(ctx, lambda k: k.option_offers(diet=diet, diet_file=diet_file, include_review=include_review,
                                       include_cashback=include_cashback, list_file=list_file, limit=limit,
                                       unclipped_only=unclipped_only))


@cli.command("clip-coupons")
@click.option("--dry-run", is_flag=True, help="Show what would be clipped without clipping anything.")
@coupon_filter_options
@click.option("--cap", type=click.IntRange(min=1), default=None,
              help="Clip cap to respect (can only lower the cap Kroger reports; default 150).")
@click.option("--ids", default=None, metavar="ID[,ID...]", help="Only clip these comma-separated coupon ids.")
@click.pass_context
def clip_coupons(ctx, dry_run, diet, diet_file, include_review, include_cashback, list_file, limit, cap, ids):
    """Clip the best diet-compatible digital coupons, verifying each clip.

    Coupons are ranked: fuel-point multipliers, free items, shopping-list
    matches, Weekly Digital Deals, personalized offers, then Cash Back, with
    dollar value breaking ties. Uncertain items are skipped unless
    --include-review is given.
    """
    run(ctx, lambda k: k.option_clip_coupons(dry_run=dry_run, diet=diet, diet_file=diet_file,
                                             include_review=include_review, include_cashback=include_cashback,
                                             list_file=list_file, limit=limit, cap=cap, ids=ids))


@cli.command("purchases-summary", help="Purchases Summary.")
@click.pass_context
def purchases_summary(ctx):
    run(ctx, lambda k: k.option_purchases_summary())


@cli.command("points-balance", help="Retrieve Points Balance.")
@click.pass_context
def points_balance(ctx):
    run(ctx, lambda k: k.option_points_balance())


@cli.command("survey", help="Complete Kroger’s Survey (to earn 50 points).")
@click.pass_context
def survey(ctx):
    run(ctx, lambda k: k.option_survey())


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
