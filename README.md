# Kroger CLI

[![CI](https://github.com/deven367/kroger-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/deven367/kroger-cli/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/deven367/kroger-cli/blob/master/pyproject.toml)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

Unofficial CLI for Kroger-family grocery stores (Kroger, Ralphs, Fry's, Fred Meyer, Dillons, Smith's, King Soopers, QFC, Mariano's, Food 4 Less, and [more](https://en.wikipedia.org/wiki/Kroger#Chains)).

Check local store regular & promo prices, aisles, and stock via the official Kroger Public Developer API, filter items against dietary profiles, plan in-store vs. delivery-credit baskets (`--json`), and track rewards, receipt surveys, and coupons locally in SQLite.

## Quickstart

Requires Python 3.9+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone git@github.com:deven367/kroger-cli.git
cd kroger-cli
uv tool install --editable .   # puts `kroger` on PATH (or use `uv sync && uv run kroger`)
kroger --help
```

### Official Public API (Prices, Sales & Stores)

`kroger stores`, `kroger price`, and `kroger plan --offline --prices` use the official [Kroger Public Developer API](https://developer.kroger.com) (`api.kroger.com/v1/`): no browser, no sign-in, no bot blocks.

1. Register a free app at [developer.kroger.com](https://developer.kroger.com) (scope `product.compact`).
2. Export `KROGER_CLIENT_ID` and `KROGER_CLIENT_SECRET` (or save them under `[api]` in `~/.config/kroger-cli/config.ini`, mode `0600`).
3. Pick your local store and query live prices:

```bash
kroger stores --zip 12345                 # list nearby stores with 8-character location IDs
kroger stores --set-default 01234567      # save default store (KROGER_LOCATION_ID overrides it)
kroger price "tortilla chips"             # live regular/promo prices, aisle, stock, diet status
kroger plan --offline --prices milk chips # diet-check, check store sales, route in-store vs. delivery
```

## Commands

Run `kroger --help` for full option lists, or `kroger` with no arguments for the interactive menu.

| Command | Backend | Description |
| --- | --- | --- |
| `kroger stores [--zip ZIP] [--set-default ID]` | Public API / Offline | Find nearby stores and save a default location ID |
| `kroger price QUERY [--location-id ID]` | Public API | Live regular/promo prices, aisle, stock, and diet verdict |
| `kroger plan [ITEMS...] [--offline] [--prices]` | Public API / Cache / Browser | Diet-check a list, match deals/coupons, route in-store vs. delivery credit |
| `kroger rewards [--tank-gallons N] [--offline]` | Browser / SQLite | Expiring fuel points and grocery ($1/100 pts) vs. fuel (10¢/gal) optimizer |
| `kroger offers` | Browser | Read-only ranked list of available coupons with diet verdicts |
| `kroger clip-coupons [--dry-run] [--ids ...]` | Browser | Clip top diet-compatible coupons within the household clip cap |
| `kroger survey [--list \| --mark-done ID]` | Browser / SQLite | Extract pre-filled receipt survey link and track completion |
| `kroger login [--status \| --import-state FILE]` | Browser / Offline | Sign in interactively, check session status, or import `storage_state.json` |
| `kroger logout` | Offline | Remove saved session and persistent browser profile |
| `kroger points-balance` | Browser | Display loyalty point balances and snapshot to SQLite |
| `kroger purchases-summary` | Browser | Yearly visits, spend, and savings summary (saved to SQLite) |
| `kroger account-info` | Browser | Fetch account profile details |

**Global flags:**

- `--json` — Emit one JSON document to stdout (progress goes to stderr); failures (including exit code 2 usage errors) return `{"ok": false, "error": "..."}`.
- `--domain <domain>` — Target another Kroger-family chain, e.g. `ralphs.com` (or `KROGER_DOMAIN`).
- `--no-cache` — Bypass the on-disk response cache.
- `--headed` / `--disable-headless` — Show the browser window for debugging.

## Dietary Filter (`diet.toml`)

The default profile is `lacto-vegetarian` (excludes meat, poultry, fish/seafood, meat/bone broth, gelatin, lard, savory egg dishes, shell eggs, and anchovy/fish/oyster sauces; allows dairy and sweet baked goods). Other profiles: `vegetarian`, `vegan`, `none` (`--diet`).

Ambiguous dishes (soups, chili, ramen, fried rice, refried beans) are marked `review` and skipped unless `--include-review` is passed; under `lacto-vegetarian` and `vegan`, generic vegetarian brands without an explicit vegan or egg-free label are also marked `review` (they are allowed under `--diet vegetarian`). Customize rules in `~/.config/kroger-cli/diet.toml` (`KROGER_DIET_FILE` / `--diet-file`):

```toml
profile = "lacto-vegetarian"
allow = ["Turkey Hill"]   # whole words/brands always allowed
deny = ["Nestle"]         # whole words/brands always denied (wins over allow; "ham" won't match "graham")
include_review = false
```

## Browser Commands (Coupons, Points & Receipts)

Because the Public API does not expose digital coupons, Cash Back, fuel points, or receipts, those commands use Playwright with an auto-detected Chromium browser (`KROGER_BROWSER` to override, or `uv run playwright install chromium`).

> **Note:** Kroger's web sign-in uses Akamai bot protection that can reject Playwright-launched browsers (`403` / `ERR_HTTP2_PROTOCOL_ERROR`), especially headlessly or over VPNs. Browser commands fail cleanly rather than bypassing bot checks; Public API commands (`stores`, `price`, `plan --offline --prices`) are unaffected.

```bash
kroger login                          # sign in once in a visible window (per-store isolated session)
kroger login --import-state FILE      # import storage_state.json on a headless host
kroger offers                         # ranked coupons (fuel multipliers > freebies > list > history > deals)
kroger clip-coupons --dry-run         # preview clips within household cap (default 150)
kroger rewards --tank-gallons 12      # compare fuel (10c/gal) vs. grocery ($1/100 pts, $10/day cap)
```

Email/password Azure AD B2C fallback is supported via `KROGER_EMAIL` and `KROGER_PASSWORD`. Set `KROGER_NO_SANDBOX=1` only inside containers where Chromium's sandbox cannot start.

## Local Storage (XDG)

Override base directories with `KROGER_CONFIG_DIR`, `KROGER_DATA_DIR`, or `KROGER_CACHE_DIR`:

| Path | Permissions | Purpose |
| --- | --- | --- |
| `~/.config/kroger-cli/config.ini` | `0600` | Default store, domain, optional `[api]` / login credentials |
| `~/.config/kroger-cli/diet.toml` | user-created | Optional dietary profile and allow/deny overrides |
| `~/.local/share/kroger-cli/sessions/<domain>/` | `0700` / `0600` | `browser-profile/`, `storage_state.json`, `identity.json` |
| `~/.local/share/kroger-cli/kroger.db` | `0600` | SQLite history (points snapshots, receipts, clips, surveys) |
| `~/.cache/kroger-cli/cache.json` | `0600` | Response cache and last coupon catalog (`--no-cache` to bypass) |

## Development

```bash
make sync    # uv sync --dev
make check   # ruff check . && pytest
make help    # list all Makefile targets (stores, price, plan, offers, clip-dry, rewards, ...)
```

## License

MIT — originally created by [Nikolay Shmakov](https://github.com/Shmakov/kroger-cli) and modernized with the Kroger Public API, Playwright, dietary filtering, rewards optimization, and local SQLite history.
