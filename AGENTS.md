# kroger-cli Agent Notes

## Hard Boundaries

- **No Playwright or `www.kroger.com` scraping.** Kroger's Akamai Bot Manager rejects Playwright-launched browsers (`403` / `ERR_HTTP2_PROTOCOL_ERROR`) on sign-in and account pages. Do not re-add browser automation, login scraping, or coupon/receipt/points scraping, and never attempt to bypass anti-bot protections.
- **Official Public API only.** All network calls go through the official Kroger Public Developer API (`https://api.kroger.com/v1/`, or `https://api-ce.kroger.com/v1/` sandbox) using stdlib `urllib.request` with zero browser dependencies.
- **Keep LOC lean.** Prefer small, idiomatic modules and high-signal tests. Do not add boilerplate wrappers, unused abstractions, or overlapping mocked tests.
- **Public repo hygiene.** Never commit personal details (names, addresses, city names, store IDs, card numbers, or credentials) to code, tests, docs, or commit messages.

## Core Invariants

- **Auth & secret redaction:** Enforce HTTPS on `api.kroger.com` / `api-ce.kroger.com` unless `KROGER_API_ALLOW_CUSTOM_BASE=1`. Redact `KROGER_CLIENT_SECRET`, Basic-auth headers, and Bearer tokens from all errors, stderr, and `--json` output. Keep `config.ini` at `0600` using `RawConfigParser` (`%`-safe) and tolerate unknown legacy keys/sections.
- **Stable JSON contract:** `--json` emits one JSON document on stdout (progress/warnings on stderr) with non-zero exit codes on error (`{"ok": false, "error": "..."}`, exit code 2 for Click usage errors). Preserve `kroger --json price "<query>" --limit N` response fields (`ok`, `query`, `location_id`, `diet`, `products`, `counts`).
- **Diet rules (`kroger_cli/diet.py`):** Default profile is `lacto-vegetarian` (no meat/seafood, meat/bone broth, gelatin, lard, savory egg dishes, shell eggs, or anchovy/fish/oyster sauces; dairy and sweet baked goods allowed; Egg Beaters denied; JUST Egg allowed; generic vegetarian brands without vegan/egg-free labels marked `review`).
- **Promo price quirk:** Kroger's Products API returns `promo: 0` when an item is not on sale; treat `<= 0` as `None` and set `on_sale = promo_cents < regular_cents`.

## Workflow

- Python 3.9+ with `uv` (`uv.lock` kept in sync; `make sync`).
- Verify every change with `make check` (`uv run ruff check .` and `uv run pytest`).
- Keep changes to one clean PR per logical change and clean up merged branches.
