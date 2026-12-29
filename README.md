# Kroger CLI

[![CI](https://github.com/deven367/kroger-cli/actions/workflows/ci.yml/badge.svg)](https://github.com/deven367/kroger-cli/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://github.com/deven367/kroger-cli/blob/master/pyproject.toml)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

Unofficial Playwright-powered CLI for Kroger-family grocery stores (Kroger, Ralphs, Fry's, Fred Meyer, Dillons, Smith's, King Soopers, QFC, Mariano's, Food 4 Less, and [more](https://en.wikipedia.org/wiki/Kroger#Chains)).

Automate diet-filtered coupon clipping, track expiring fuel points and grocery-vs-fuel redemptions, keep local purchase/clip history in SQLite, pull pre-filled receipt survey links, and plan shopping lists with machine-readable `--json` output.

![Display Purchases Summary](images/Purchases-Summary.gif)

## Features

- **One-time session auth (`kroger login`)** with isolated per-store browser profiles, headless session reuse, `--import-state` for headless servers, and an email/password Azure AD B2C fallback.
- **Diet-filtered, priority-ranked coupon & Cash Back clipping (`kroger offers`, `kroger clip-coupons`)** that protects your household clip cap by ranking fuel-point multipliers, freebies, shopping-list & purchase-history matches, Weekly Digital Deals, and personalized offers first—with `--dry-run` and clip verification.
- **Rewards & points optimizer (`kroger rewards`)** tracking month-end expiration and comparing grocery redemption ($1/100 pts, $10/day cap) vs. fuel redemption (10¢/gal, 10-gallon break-even).
- **Shopping-list planner (`kroger plan`)** that diet-checks items, matches active/unclipped coupons, and routes items between in-store trips and monthly delivery-credit baskets (e.g. `dd-cli`).
- **Honest receipt survey tracker (`kroger survey`)** that extracts your latest receipt's Entry ID, date, and time into a pre-filled `krogerstoresfeedback.com` link and tracks completed receipts in SQLite (no fabricated submissions).
- **Script & agent friendly:** `--json` emits one JSON document to stdout (progress on stderr) with proper non-zero exit codes on every command.

## Install

Requires Python 3.9+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/deven367/kroger-cli.git
cd kroger-cli
uv sync
uv run kroger --help
```

A Chromium-family browser is auto-detected (`/usr/bin/chromium`, `google-chrome`, macOS Chrome). Set `KROGER_BROWSER=/path/to/chrome` to pick one explicitly, or run `uv run playwright install chromium` to install Playwright's bundled browser.

## Signing In

Sign in once in a real browser window; subsequent runs reuse the saved session headlessly:

```bash
kroger login            # opens a browser window and saves the session
kroger login --status   # offline check of saved session state
kroger logout           # deletes the saved session and browser profile
```

**Headless servers:** run `kroger login` on a machine with a display, copy `storage_state.json` securely to your server, and run `kroger login --import-state <path>`. Alternatively, set `KROGER_EMAIL` and `KROGER_PASSWORD` for an email/password fallback (note that MFA or bot challenges may still block headless sign-in).

Sessions, caches, profiles, and SQLite records are isolated per store domain and verified account. If an online command detects a different signed-in account than configured, it stops without reading or modifying data—run `kroger logout` and sign in again.

### Local Storage (XDG)

Override base directories with `KROGER_CONFIG_DIR`, `KROGER_DATA_DIR`, or `KROGER_CACHE_DIR`:

| Path | Permissions | Purpose |
| --- | --- | --- |
| `~/.config/kroger-cli/config.ini` | `0600` | Store domain, optional credentials, profile |
| `~/.config/kroger-cli/diet.toml` | user-created | Optional dietary profile and allow/deny overrides |
| `~/.local/share/kroger-cli/sessions/<domain>/` | `0700` / `0600` | `browser-profile/`, `storage_state.json`, `identity.json` |
| `~/.local/share/kroger-cli/kroger.db` | `0600` | SQLite history (points snapshots, receipts, clips, surveys) |
| `~/.cache/kroger-cli/cache.json` | `0600` | Response cache and last coupon catalog (`--no-cache` to bypass) |

## Commands

Run `kroger --help` for full option lists, or `kroger` with no subcommand for the interactive menu.

| Command | Description |
| --- | --- |
| `kroger login [--status \| --import-state FILE]` | Sign in interactively, inspect session status, or import a saved session |
| `kroger logout` | Delete the saved session and persistent browser profile |
| `kroger offers` | Read-only ranked list of available coupons with diet verdicts and scores |
| `kroger clip-coupons` | Clip top diet-compatible coupons within the clip cap (supports `--dry-run`, `--ids`, `--list`, `--limit`, `--cap`) |
| `kroger rewards [--tank-gallons N] [--offline]` | Expiring fuel points and grocery-vs-fuel redemption recommendation |
| `kroger plan [ITEMS...] [--list FILE] [--offline]` | Diet-check a shopping list, match coupons, and route in-store vs. delivery-credit items |
| `kroger stores [--zip ZIP] [--set-default ID]` | Find nearby stores via the official Public API and save a default store |
| `kroger price QUERY [--location-id ID]` | Local regular/promo prices, aisle, stock, and diet status via the Public API |
| `kroger survey [--list \| --mark-done ID]` | Fetch pre-filled survey link for your latest receipt and track completion |
| `kroger points-balance` | Display loyalty point balances and record a snapshot in SQLite |
| `kroger purchases-summary` | Display yearly visit, spend, and savings totals (saved to SQLite) |
| `kroger account-info` | Fetch and display account profile details |

**Global flags:**

- `--json` — Emit one JSON object to stdout; logs go to stderr. Failures (including invalid CLI flags, exit code 2) return `{"ok": false, "error": "..."}`.
- `--domain <domain>` — Target another Kroger-family store, e.g. `ralphs.com` (or `KROGER_DOMAIN`). Unknown domains are rejected.
- `--no-cache` — Bypass the on-disk response cache.
- `--headed` / `--disable-headless` — Show the browser window for debugging.

Set `KROGER_NO_SANDBOX=1` only inside restricted containers where Chromium's sandbox cannot initialize.

## Coupons, Diet Filter & Ranking

```bash
kroger offers                                     # read-only ranked view
kroger clip-coupons --dry-run                     # preview without clipping
kroger clip-coupons --list groceries.txt --limit 40
kroger clip-coupons --include-cashback            # include Cash Back offers
kroger clip-coupons --ids 123,456                 # clip specific IDs (diet rules still apply)
```

Coupons are ranked strictly in priority order so limited household clip slots go to maximum value:

1. Fuel-point multipliers (e.g. 2× / 4× Fuel Points)
2. Free items
3. Shopping-list matches (`--list`, one item per line)
4. Purchase & clip history matches from SQLite (`--no-history` to disable)
5. Weekly Digital Deals
6. Personalized / Best Customer offers
7. Cash Back (`--include-cashback`)
8. Dollar savings value as tiebreaker

Selection respects Kroger's reported clip cap (default `150`; `--cap` can only lower it). Every clip is verified against a non-redirected 2xx JSON response or DOM state transition, with a post-batch reload check for API-replayed clips.

### Dietary Profiles (`diet.toml`)

The default profile is `lacto-vegetarian` (excludes meat, poultry, fish/seafood, meat/bone broth, gelatin, lard, savory egg dishes, shell eggs, and anchovy/fish/oyster sauces; allows dairy and sweet baked goods). Other profiles: `vegetarian`, `vegan`, `none` (`--diet`).

Ambiguous dishes (soups, chili, ramen, fried rice, refried beans) are marked `review` and skipped unless `--include-review` is passed; under `lacto-vegetarian` and `vegan`, generic vegetarian brands without an explicit vegan or egg-free label are also marked `review` (they are allowed under `--diet vegetarian`). Customize rules in `~/.config/kroger-cli/diet.toml` (or `KROGER_DIET_FILE` / `--diet-file`):

```toml
profile = "lacto-vegetarian"
allow = ["Turkey Hill"]   # whole words/brands always allowed
deny = ["Nestle"]         # whole words/brands always denied (wins over allow; "ham" won't match "graham")
include_review = false
```

## Rewards Optimizer & Shopping Planner

```bash
kroger rewards --tank-gallons 12       # compare fuel (10c/gal) vs grocery ($1/100 pts)
kroger rewards --offline --json        # check latest saved snapshot without launching Chromium
kroger plan --list groceries.txt       # diet-check, match coupons, suggest unclipped IDs & routing
kroger plan --offline milk chips       # offline plan using cached catalog + SQLite clip history
kroger plan --prices milk chips        # also look up local shelf prices; items on sale route in-store
```

## Official Public API (Prices & Stores)

`kroger stores` and `kroger price` (and `kroger plan --prices`) use the official [Kroger Public Developer API](https://developer.kroger.com) instead of the browser: no sign-in, no Playwright. Register a free app there (scope `product.compact`) and export its credentials, or put them under `[api]` (`client_id`, `client_secret`) in `config.ini`; env vars win and are never written to disk.

```bash
export KROGER_CLIENT_ID=... KROGER_CLIENT_SECRET=...
kroger stores --zip 12345                 # nearby stores with their 8-character location IDs
kroger stores --set-default 01234567      # save the default store (offline; KROGER_LOCATION_ID overrides it)
kroger price "greek yogurt" --json        # regular/promo cents, savings, aisle, stock, diet verdict
```

`kroger plan --prices` attaches `in_store_price` (regular/promo cents, sale flag, aisle, UPC, size) to each diet-allowed item for comparison with a `dd-cli` cart, and routes items on sale at your store to `in_store`.

## Scheduled Automation (Cron Example)

```cron
# Clip new Weekly Digital Deals every Wednesday morning
0 9 * * 3 kroger --json clip-coupons --include-cashback >> ~/.local/share/kroger-cli/cron.log 2>&1

# Clip Friday 4x fuel-point multipliers and check expiring points
0 9 * * 5 kroger --json clip-coupons >> ~/.local/share/kroger-cli/cron.log 2>&1
5 9 * * 5 kroger --json rewards --warn-days 7 >> ~/.local/share/kroger-cli/cron.log 2>&1
```

## Development

```bash
make sync    # uv sync --dev
make check   # ruff check . && pytest
make help    # list all Makefile targets (offers, clip-dry, clip, rewards, plan, ...)
```

## Screenshots

| Main Interface | Digital Coupons |
| --- | --- |
| ![Kroger CLI Screenshot](images/Home-Screen-Screenshot.png) | ![Clip Digital Coupons](images/Clip-Digital-Coupons.png) |

| Fuel Points Balance | Purchases Summary |
| --- | --- |
| ![Fuel Points Balance](images/Fuel-Points-Balance.png) | ![Purchases Summary](images/Purchases-Summary.gif) |

## License

MIT — originally created by [Nikolay Shmakov](https://github.com/Shmakov/kroger-cli) and modernized with Playwright, dietary filtering, rewards optimization, and local history tracking.
