# Kroger CLI

[![CI](https://github.com/deven367/kroger-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/deven367/kroger-cli/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-green.svg)](LICENSE)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

Find nearby stores, check local shelf prices and sales, and plan a diet-filtered shopping list. This unofficial CLI uses the [Kroger Public Developer API](https://developer.kroger.com/) for all store and product data.

## Quick start

From the project directory, install with [uv](https://docs.astral.sh/uv/) and Python 3.9 or later. Try an offline plan right away.

```sh
uv tool install --editable .
kroger plan --no-prices milk "tomato soup" bananas
```

For live data, register an app with Kroger and export `KROGER_CLIENT_ID` and `KROGER_CLIENT_SECRET`. The CLI requests an OAuth client credentials token with the `product.compact` scope. You can also store `client_id` and `client_secret` under `[api]` in `~/.config/kroger-cli/config.ini`. Keep that file private (mode `0600`).

```sh
kroger stores --zip 45202 --chain KROGER --radius 10
kroger stores --set-default 12345678  # replace with an ID from the results
kroger price "oat milk" --limit 5
kroger plan milk bananas "oat milk"
```

Saving a default works offline. For a single command, `--location-id ID` overrides `KROGER_LOCATION_ID`, which overrides the saved default.

## Shopping plans

Live prices are on by default. Pass items on the command line, use `--list groceries.txt`, or combine both. List files take one item per line, with `#` starting a comment. The planner skips duplicates and assigns each item to one route.

- `blocked_diet` covers denied items and uncertain items unless you pass `--include-review`.
- `in_store` covers eligible items on sale. A sale requires a positive promo below the regular price. With `--no-credit`, all eligible items go here.
- `doordash_credit_candidate` covers remaining eligible items when credit is available. Compare the shelf price with your cart in `dd-cli`. The DashPass subtotal target defaults to 1,200 cents and can be changed with `--dashpass-min-cents`.

The planner considers up to five products per eligible item and prefers the first diet-compatible sale. Otherwise it uses the first compatible priced result. Check the description, size, UPC and stock before comparing prices. A missing match or `--no-prices` leaves `in_store_price` as `null`. The CLI never places an order.

## Diet settings

The default `lacto-vegetarian` profile allows dairy, flags uncertain dishes for review, and rejects meat and savory egg dishes. The filter uses product text, brand and category. Check the ingredient label when it matters.

Use `--diet` to select `lacto-vegetarian`, `vegetarian`, `vegan` or `none`. For persistent rules, create `~/.config/kroger-cli/diet.toml` or specify a file with `--diet-file` or `KROGER_DIET_FILE`.

```toml
profile = "lacto-vegetarian"
allow = ["example lentil soup"]
deny = ["anchovy"]
include_review = false
```

Custom rules match whole words and phrases. Deny rules take priority, even with the `none` profile.

## JSON output

```sh
kroger --json price "oat milk" --limit 3
kroger --json plan --list groceries.txt
```

`price` returns `ok`, `query`, `location_id`, `diet`, `products` and `counts`. Every product includes a diet verdict. In plans, `items[].in_store_price` includes regular and promo prices in cents, sale status, aisles, UPC, description, size and stock level when available.

Each command writes one JSON document to stdout in JSON mode. Errors return `{"ok": false, "error": "..."}` with exit code 1 for operational errors or 2 for command syntax errors.

## Development

Run `make sync` to install development dependencies and `make check` to lint and run the offline tests. Use `uv run kroger --help` to run from the checkout.

## License

[MIT + NO CLAUDE License (`MITNC-1.0`)](LICENSE) (`LicenseRef-MITNC-1.0`) — permissive MIT-style terms for everyone except Anthropic, PBC. Originally inspired by [Shmakov/kroger-cli](https://github.com/Shmakov/kroger-cli).
