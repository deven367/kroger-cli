"""Click entry point for the Kroger Public API commands."""

from __future__ import annotations

import json
import os

import click

from kroger_cli.cli import KrogerCLI
from kroger_cli.diet import PROFILES
from kroger_cli.errors import KrogerError, sanitize


def _secrets(ctx=None):
    extra = ctx.obj.secrets() if ctx and ctx.obj else ()
    return (*extra, os.environ.get("KROGER_CLIENT_SECRET"))


def _sanitize_json(value, secrets):
    if isinstance(value, str):
        return sanitize(value, secrets)
    if isinstance(value, list):
        return [_sanitize_json(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: _sanitize_json(v, secrets) for k, v in value.items()}
    return value


def _fail(message, json_output, code=1, secrets=()):
    message = sanitize(message, (*secrets, os.environ.get("KROGER_CLIENT_SECRET")))
    if json_output:
        click.echo(json.dumps({"ok": False, "error": message}))
    else:
        click.secho(f"Error: {message}", fg="red", err=True)
    raise click.exceptions.Exit(code)


class KrogerGroup(click.Group):
    """Keep usage errors machine-readable during both global and command parsing."""

    def make_context(self, info_name, args, parent=None, **extra):
        json_output = "--json" in args
        try:
            return super().make_context(info_name, args, parent=parent, **extra)
        except click.UsageError as exc:
            if not json_output and exc.ctx is not None:
                click.echo(sanitize(exc.ctx.get_usage(), _secrets()), err=True)
            _fail(exc.format_message(), json_output, 2)

    def invoke(self, ctx):
        json_output = ctx.params["json_output"]
        try:
            result = super().invoke(ctx)
        except click.UsageError as exc:
            secrets = _secrets(ctx)
            if not json_output and exc.ctx is not None:
                click.echo(sanitize(exc.ctx.get_usage(), secrets), err=True)
            _fail(exc.format_message(), json_output, 2, secrets=secrets)
        except (KrogerError, OSError, UnicodeError) as exc:
            _fail(exc, json_output, secrets=_secrets(ctx))
        except KeyboardInterrupt:
            _fail("Interrupted", json_output, 130)
        if json_output:
            click.echo(json.dumps(_sanitize_json(result, _secrets(ctx))))


@click.group(cls=KrogerGroup, invoke_without_command=True, context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--json", "json_output", is_flag=True, help="Write machine-readable JSON to stdout.")
@click.pass_context
def cli(ctx, json_output):
    """Find stores, check prices and plan groceries with the Kroger Public API."""
    if ctx.invoked_subcommand is None:
        if json_output:
            raise click.UsageError("No command given. Run `kroger --help` for the list of commands.")
        click.echo(ctx.get_help())
        return
    ctx.obj = KrogerCLI(json_output)


def shopping_options(func):
    func = click.option("--diet-file", type=click.Path(dir_okay=False), help="Path to diet.toml.")(func)
    func = click.option("--diet", type=click.Choice(PROFILES, case_sensitive=False),
                        help="Override the diet profile (default lacto-vegetarian).")(func)
    return click.option("--location-id", metavar="ID", help="Override the default store for this command.")(func)


@cli.command()
@click.option("--zip", "zip_code", metavar="ZIP", help="Search near a 5-digit ZIP code.")
@click.option("--chain", help="Limit results to one chain, e.g. KROGER.")
@click.option("--radius", type=click.IntRange(1, 100), default=10, show_default=True, help="Search radius in miles.")
@click.option("--limit", type=click.IntRange(1, 200), default=10, show_default=True)
@click.option("--set-default", metavar="ID", help="Save a default store. Works offline without --zip.")
@click.pass_obj
def stores(app, **options):
    """Find nearby stores or save a default location."""
    return app.option_stores(**options)


@cli.command()
@click.argument("query")
@shopping_options
@click.option("--brand", help="Limit results to one brand.")
@click.option("--limit", type=click.IntRange(1, 50), default=10, show_default=True)
@click.pass_obj
def price(app, query, **options):
    """Show shelf prices, sales, aisles, stock and diet verdicts."""
    return app.option_price(query, **options)


@cli.command()
@click.argument("items", nargs=-1)
@click.option("--list", "list_file", type=click.Path(exists=True, dir_okay=False),
              help="Read one item per line. # starts a comment.")
@shopping_options
@click.option("--include-review", is_flag=True, help="Include items with uncertain diet status.")
@click.option("--credit/--no-credit", default=True, show_default=True, help="Use available DoorDash credit.")
@click.option("--dashpass-min-cents", type=click.IntRange(min=0), default=1200, show_default=True,
              help="DashPass subtotal target in cents.")
@click.option("--prices/--no-prices", default=True, show_default=True,
              help="Use --no-prices to plan offline without credentials. Live pricing is on by default.")
@click.pass_obj
def plan(app, items, **options):
    """Plan which groceries to buy in store, compare on DoorDash or skip."""
    return app.option_plan(items, **options)


if __name__ == "__main__":
    cli()
