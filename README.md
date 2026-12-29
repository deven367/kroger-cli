Kroger CLI
==========

![Display Purchases Summary](images/Purchases-Summary.gif)

I got tired of manually applying the digital coupons while grocery shopping and decided to automate the process. While doing so I've added extra features, currently this python's cli can:

* Display basic information from your account (name, address, rewards card number, etc)
* [Complete the Kroger’s Survey on your behalf](images/Kroger-Survey.gif) (to earn 50 points and enter the sweepstake)
* [Clip Digital Coupons](#coupons-and-dietary-filter) (best diet-compatible coupons first, verified, within the clip cap)
* [Display Purchases Summary](#purchases-summary) (number of store visits and dollars spent)
* [Retrieve Points Balance](#fuel-points-balance)

The script works on kroger.com and other Kroger-owned grocery stores (Ralphs, Fry's, Fred Meyer, Dillons, Food 4 Less, [etc](https://en.wikipedia.org/wiki/Kroger#Chains)).

Install
-------

Requires Python 3.9+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Shmakov/kroger-cli.git && cd kroger-cli
uv sync
uv run kroger --help
```

A Chromium-family browser is auto-detected (`/usr/bin/chromium`, `google-chrome`, macOS Chrome). Set
`KROGER_BROWSER=/path/to/chrome` to pick one, or run `uv run playwright install chromium` to use Playwright's build.

Signing in
----------

Sign in once in a real browser window; later commands reuse the saved session headlessly:

```bash
kroger login            # opens a browser window, saves the session
kroger login --status   # offline check of the saved session
kroger logout           # deletes the saved session and browser profile
```

On a headless host (no `DISPLAY`/`WAYLAND_DISPLAY`), run `kroger login` on a machine with a display, copy its
`storage_state.json` over, and run `kroger login --import-state <path>`. Alternatively set `KROGER_EMAIL` and
`KROGER_PASSWORD` for an email/password fallback (MFA or bot challenges can still block headless sign-in).

Files live in XDG directories (override with `KROGER_CONFIG_DIR`, `KROGER_DATA_DIR`, `KROGER_CACHE_DIR`):

* `~/.config/kroger-cli/config.ini` (store domain, optional credentials, profile; mode `0600`)
* `~/.local/share/kroger-cli/browser-profile/` and `storage_state.json` (session; `0700`/`0600`)
* `~/.cache/kroger-cli/cache.json` (one-hour response cache; skip with `--no-cache`)

CLI Commands
------------

Run `kroger --help` for all commands, or run `kroger` without a command for the interactive menu. Global options:

* `--json`: print one JSON document on stdout (progress goes to stderr); failures print `{"ok": false, "error": ...}`
* `--domain ralphs.com`: choose the store (also `KROGER_DOMAIN`); unknown domains are rejected
* `--no-cache`, `--headed` (alias `--disable-headless`)

Every command exits non-zero on failure, so it is safe to script, e.g. `kroger --json points-balance`.

Set `KROGER_NO_SANDBOX=1` only if Chromium's sandbox cannot start (some containers).

Coupons and dietary filter
--------------------------

```bash
kroger offers                          # read-only ranked list with diet verdicts and reasons
kroger clip-coupons --dry-run          # show what would be clipped; changes nothing
kroger clip-coupons --list groceries.txt --limit 40
kroger clip-coupons --ids 123,456      # clip specific coupons (diet rules still apply)
```

Coupons are ranked by fuel-point multipliers, free items, shopping-list matches (`--list`, one item per line),
Weekly Digital Deals, personalized offers, then Cash Back (`--include-cashback`), with dollar value breaking ties.
Selection stays within the account's clip cap (Kroger's reported cap, else 150; `--cap` can only lower it). Each
clip is verified (a non-redirected 2xx JSON response or the button switching to "Unclip"; clips replayed through
Kroger's API are re-checked once after a reload); failures are reported and exit non-zero.

The default profile is `lacto-vegetarian` (no meat, fish, gelatin, lard or eggs; dairy and sweet baked goods are
fine). Other profiles: `vegetarian`, `vegan`, `none` (`--diet`). Items that often hide meat, broth or egg (soups,
chili, ramen, fried rice...), and generic "vegetarian"/MorningStar/Quorn products without an explicit vegan or
egg-free label, are skipped unless `--include-review` is given. Optional overrides go in
`~/.config/kroger-cli/diet.toml` (or `KROGER_DIET_FILE` / `--diet-file`):

```toml
profile = "lacto-vegetarian"
allow = ["Turkey Hill"]   # whole words/brands always allowed
deny = ["Nestle"]         # whole words/brands always denied (wins over allow; "ham" won't match "graham")
include_review = false
```

Development
-----------

```bash
uv sync --dev
uv run pytest
uv run ruff check .
```

Screenshots
-----------

### Main Interface

![Kroger CLI Screenshot](images/Home-Screen-Screenshot.png)

### Clip Digital Coupons

![Clip all Kroger's Digital Coupons](images/Clip-Digital-Coupons.png)

### Purchases Summary

![Display Purchases Summary](images/Purchases-Summary.gif)

### Fuel Points Balance

![Fuel Points Balance](images/Fuel-Points-Balance.png)

### Complete Kroger's Feedback Form

[Watch](images/Kroger-Survey.gif)

Side Notes
----------

The initial plan was to use plain HTTP (and `requests` package), however I couldn't sign in to the Kroger's website using it. Possibly had to do with csrf token validation and/or JavaScript-based protection. Because of that the CLI drives a real browser with Playwright.

### TODO

* Purchased items (receipt data) Excel export, which could be useful for budgeting/categorization/filtering
* Notification on when certain items go on sale