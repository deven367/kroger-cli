"""``kroger`` command-line entry point.

Nothing heavy happens at import time: :class:`~kroger_cli.cli.KrogerCLI` (and
Playwright) are created lazily inside commands, so ``--help`` is instant and
never prompts.
"""

from __future__ import annotations

import json
import sys

import click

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


@cli.command("clip-coupons", help="Clip all digital coupons.")
@click.pass_context
def clip_coupons(ctx):
    run(ctx, lambda k: k.option_clip_coupons())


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
