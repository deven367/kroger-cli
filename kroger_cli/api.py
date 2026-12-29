"""Playwright-driven client for Kroger-family websites."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import html
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from kroger_cli import config as cfg
from kroger_cli import helper
from kroger_cli.errors import KrogerAPIError, KrogerAuthError, KrogerError
from kroger_cli.memoize import JsonCache, memoized

__all__ = [
    "KrogerAPI",
    "KrogerAPIError",
    "KrogerAuthError",
    "KrogerError",
    "detect_browser_executable",
    "extract_json_from_page_content",
    "is_allowed_auth_host",
    "is_signed_in_url",
]

BROWSER_CANDIDATES = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

SIGN_IN_FORM = "#signInName"


def detect_browser_executable() -> str | None:
    """``KROGER_BROWSER``, then common system paths, else ``None`` (Playwright's build)."""
    override = os.environ.get("KROGER_BROWSER")
    if override:
        return override
    for candidate in BROWSER_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _hostname(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_allowed_auth_host(url: str, domain: str) -> bool:
    """True only for ``https://www.<domain>`` or ``https://login.<domain>``.

    Checked right before typing credentials so they can never be sent to a
    look-alike or redirected host.
    """
    parsed = urlparse(url)
    return parsed.scheme == "https" and _hostname(url) in {f"www.{domain}", f"login.{domain}"}


def is_signed_in_url(url: str, domain: str) -> bool:
    """Back on ``www.<domain>`` and off the ``/signin`` page."""
    if _hostname(url) != f"www.{domain}":
        return False
    return not urlparse(url).path.lower().startswith("/signin")


def extract_json_from_page_content(content: str) -> Any:
    """Parse JSON that Chromium rendered as a page (``<pre>`` wrapper, HTML-escaped)."""
    match = re.search(r"<pre[^>]*>(.*?)</pre>", content, re.DOTALL | re.IGNORECASE)
    raw = match.group(1) if match else re.sub(r"<[^>]+>", "", content)
    return json.loads(html.unescape(raw).strip())


def no_display_message() -> str:
    state = cfg.storage_state_file()
    return (
        "No graphical display found (DISPLAY/WAYLAND_DISPLAY are unset), so an interactive "
        "browser login is impossible here. Either run `kroger login` on a machine with a display, "
        f"copy its {state.name} (stored at {state} there) to this host and run "
        "`kroger login --import-state <path>`, or set KROGER_EMAIL and KROGER_PASSWORD for "
        "headless email/password sign-in."
    )


class KrogerAPI:
    login_timeout_ms = 300_000
    sign_in_timeout_ms = 45_000
    settle_timeout_ms = 10_000
    poll_ms = 500

    def __init__(self, cli, *, headless: bool = True, no_cache: bool = False, cache: JsonCache | None = None):
        self.cli = cli
        self.no_cache = no_cache
        self.cache = cache if cache is not None else JsonCache()
        no_sandbox = os.environ.get("KROGER_NO_SANDBOX") == "1"
        # Instance state: never mutate shared class attributes.
        self.browser_options: dict[str, Any] = {
            "headless": headless,
            "executable_path": detect_browser_executable(),
            "user_data_dir": str(cfg.browser_profile_dir()),
            "args": ["--no-sandbox"] if no_sandbox else [],
            "chromium_sandbox": not no_sandbox,
            "user_agent": os.environ.get("KROGER_USER_AGENT") or None,
        }
        self._pw = None
        self.context = None
        self.page = None

    # ------------------------------------------------------------------ helpers

    @property
    def domain(self) -> str:
        return self.cli.domain

    def url(self, path: str = "/") -> str:
        return f"https://www.{self.domain}{path}"

    def cache_key(self) -> tuple[str, str]:
        email, _ = self.cli.credentials()
        account = hashlib.sha256(email.strip().lower().encode()).hexdigest()[:16] if email else "default"
        return self.domain, account

    def status(self, message: str) -> None:
        self.cli.console.print(message)

    # ----------------------------------------------------------- public sync API

    def complete_survey(self):
        # The survey site historically misbehaved in headless mode; go headed
        # when a display is available, but never force it on a headless host.
        headless = self.browser_options["headless"] and not cfg.has_display()
        return asyncio.run(self._complete_survey(headless=headless))

    @memoized
    def get_account_info(self):
        return asyncio.run(self._get_account_info())

    @memoized
    def get_points_balance(self):
        return asyncio.run(self._get_points_balance())

    def clip_coupons(self) -> dict:
        return asyncio.run(self._clip_coupons())

    @memoized
    def get_purchases_summary(self):
        return asyncio.run(self._get_purchases_summary())

    # ---------------------------------------------------------------- auth API

    def login(self) -> dict:
        """Interactive, headed login; persists the session for later headless runs."""
        if not cfg.has_display():
            raise KrogerAuthError(no_display_message())
        return asyncio.run(self._login())

    def import_storage_state(self, path) -> dict:
        source = Path(path).expanduser()
        try:
            state = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise KrogerAuthError(f"Could not read storage state from {source}: {exc}") from exc
        if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
            raise KrogerAuthError(f"{source} is not a Playwright storage_state.json (no 'cookies' list).")
        matching = self._domain_cookies(state)
        if not matching:
            raise KrogerAuthError(f"{source} contains no cookies for {self.domain}.")
        target = cfg.storage_state_file()
        cfg.write_private_file(target, json.dumps(state))
        self.cache.clear(self.domain)
        return {"ok": True, "imported": str(target), "domain": self.domain, "cookies": len(matching)}

    def session_status(self) -> dict:
        """Offline summary of the saved session (no network access)."""
        path = cfg.storage_state_file()
        state = self._read_storage_state()
        cookies = self._domain_cookies(state) if state else []
        now = time.time()
        live = [c for c in cookies if not (isinstance(c.get("expires"), (int, float)) and 0 < c["expires"] < now)]
        expiries = [c["expires"] for c in live if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0]
        email, password = self.cli.credentials()
        return {
            "ok": True,
            "domain": self.domain,
            "storage_state": str(path),
            "storage_state_exists": state is not None,
            "cookies": len(cookies),
            "live_cookies": len(live),
            "earliest_expiry": (
                datetime.datetime.fromtimestamp(min(expiries), datetime.timezone.utc).isoformat()
                if expiries else None
            ),
            "browser_profile": self.browser_options["user_data_dir"],
            "browser_profile_exists": os.path.isdir(self.browser_options["user_data_dir"]),
            "credentials_available": bool(email and password),
            "has_session": bool(live),
        }

    def logout(self) -> dict:
        removed = []
        path = cfg.storage_state_file()
        if path.exists():
            path.unlink()
            removed.append(str(path))
        profile = Path(self.browser_options["user_data_dir"])
        if profile.exists():
            shutil.rmtree(profile)
            removed.append(str(profile))
        cleared = self.cache.clear(self.domain)
        return {"ok": True, "removed": removed, "cache_entries_cleared": cleared}

    # ----------------------------------------------------------- storage state

    def _read_storage_state(self) -> dict | None:
        try:
            state = json.loads(cfg.storage_state_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) and isinstance(state.get("cookies"), list) else None

    def _domain_cookies(self, state: dict) -> list[dict]:
        suffix = self.domain
        out = []
        for cookie in state.get("cookies", []):
            if not isinstance(cookie, dict):
                continue
            host = str(cookie.get("domain", "")).lstrip(".").lower()
            if host == suffix or host.endswith("." + suffix):
                out.append(cookie)
        return out

    async def _load_storage_state(self) -> int:
        state = self._read_storage_state()
        if not state:
            return 0
        now = time.time()
        cookies = [
            c for c in self._domain_cookies(state)
            if not (isinstance(c.get("expires"), (int, float)) and 0 < c["expires"] < now)
        ]
        if cookies:
            try:
                await self.context.add_cookies(cookies)
            except Exception as exc:  # noqa: BLE001 - a bad cookie must not block sign-in
                self.status(f"[yellow]Warning: could not load saved session cookies: {exc}[/yellow]")
                return 0
        return len(cookies)

    async def _export_storage_state(self) -> None:
        state = await self.context.storage_state()
        cfg.write_private_file(cfg.storage_state_file(), json.dumps(state))

    # ------------------------------------------------------------- browser life

    async def init(self, headless: bool | None = None) -> None:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright  # lazy: keeps `--help` instant

        opts = self.browser_options
        headless = opts["headless"] if headless is None else headless
        cfg.ensure_private_dir(Path(opts["user_data_dir"]))
        kwargs: dict[str, Any] = {
            "headless": headless,
            "args": list(opts["args"]),
            "chromium_sandbox": opts["chromium_sandbox"],
            "viewport": {"width": 1280, "height": 900},
            "ignore_default_args": ["--enable-automation"],
            "extra_http_headers": {"Accept-Language": "en-US,en;q=0.9"},
        }
        if opts["executable_path"]:
            kwargs["executable_path"] = opts["executable_path"]
        if opts["user_agent"]:
            kwargs["user_agent"] = opts["user_agent"]
        try:
            self._pw = await async_playwright().start()
            self.context = await self._pw.chromium.launch_persistent_context(opts["user_data_dir"], **kwargs)
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        except (PlaywrightError, TimeoutError, OSError) as exc:
            await self.destroy()
            raise KrogerAPIError(f"Failed to launch Chromium browser: {exc}") from exc

    @staticmethod
    def _is_browser_error(exc: BaseException) -> bool:
        if isinstance(exc, TimeoutError):
            return True
        return type(exc).__module__.startswith("playwright.")

    async def destroy(self) -> None:
        page, context, pw = self.page, self.context, self._pw
        self.page = self.context = self._pw = None
        for closer in (getattr(page, "close", None), getattr(context, "close", None), getattr(pw, "stop", None)):
            if closer is None:
                continue
            try:
                await closer()
            except Exception:  # noqa: BLE001,S110 - best-effort cleanup
                pass

    async def _with_session(self, action, *, redirect_url="/account/update", contains=None, headless=None):
        await self.init(headless=headless)
        try:
            try:
                await self.sign_in_routine(redirect_url=redirect_url, contains=contains)
            except KrogerError:
                raise
            except Exception as exc:
                if self._is_browser_error(exc):
                    raise KrogerAuthError(f"Browser error during sign-in: {exc}") from exc
                raise
            try:
                return await action()
            except KrogerError:
                raise
            except Exception as exc:
                if self._is_browser_error(exc):
                    raise KrogerAPIError(f"Browser error during request: {exc}") from exc
                raise
        finally:
            await self.destroy()

    # ------------------------------------------------------------------ sign-in

    async def _login(self) -> dict:
        await self.init(headless=False)
        try:
            try:
                await self._load_storage_state()
                self.status(f"A browser window opened at {self.url('/signin')}. Sign in there; "
                            "this command finishes once you are back on the store site.")
                await self.page.goto(self.url("/signin"), wait_until="domcontentloaded")
                # Let the /signin -> login.<domain> redirect start before polling.
                await self.page.wait_for_timeout(2000)
                for _ in range(self.login_timeout_ms // self.poll_ms):
                    if is_signed_in_url(self.page.url, self.domain):
                        break
                    await self.page.wait_for_timeout(self.poll_ms)
                else:
                    raise KrogerAuthError("Timed out waiting for the browser login to finish.")
                await self.page.wait_for_timeout(2000)  # let post-login cookies settle
                await self._export_storage_state()
                self.cache.clear(self.domain)
                return {"ok": True, "domain": self.domain, "storage_state": str(cfg.storage_state_file())}
            except KrogerError:
                raise
            except Exception as exc:
                if self._is_browser_error(exc):
                    raise KrogerAuthError(f"Browser error during login: {exc}") from exc
                raise
        finally:
            await self.destroy()

    async def _needs_sign_in(self) -> bool:
        """Poll until we are clearly signed in or clearly on the sign-in form."""
        for _ in range(max(1, self.settle_timeout_ms // self.poll_ms)):
            url = self.page.url
            if _hostname(url) == f"login.{self.domain}":
                return True
            if await self.page.query_selector(SIGN_IN_FORM) is not None:
                return True
            if is_signed_in_url(url, self.domain):
                return False
            await self.page.wait_for_timeout(self.poll_ms)
        raise KrogerAuthError(f"Could not determine sign-in state (stuck at {self.page.url}).")

    async def _password_sign_in(self) -> None:
        email, password = self.cli.credentials()
        if not email or not password:
            raise KrogerAuthError(
                "Not signed in and no credentials available. Run `kroger login` once (or "
                "`kroger login --import-state <path>` on a headless host), or set KROGER_EMAIL "
                "and KROGER_PASSWORD."
            )
        await self.page.wait_for_selector(SIGN_IN_FORM, timeout=self.sign_in_timeout_ms)
        for selector, value in ((SIGN_IN_FORM, email), ("#password", password)):
            if not is_allowed_auth_host(self.page.url, self.domain):
                raise KrogerAuthError(
                    f"Refusing to enter credentials on unexpected host {_hostname(self.page.url)!r}."
                )
            await self.page.fill(selector, value)
        if not is_allowed_auth_host(self.page.url, self.domain):
            raise KrogerAuthError(f"Refusing to submit credentials on unexpected host {_hostname(self.page.url)!r}.")
        await self.page.click("#continue")

        for _ in range(self.sign_in_timeout_ms // self.poll_ms):
            if is_signed_in_url(self.page.url, self.domain):
                return
            await self.page.wait_for_timeout(self.poll_ms)
        raise KrogerAuthError(
            "Email/password sign-in did not complete: the credentials may be wrong, or Kroger showed "
            "an MFA/bot challenge that cannot be solved headlessly. Run `kroger login` on a machine "
            "with a display (then `kroger login --import-state <path>` here if needed)."
        )

    async def sign_in_routine(self, redirect_url: str = "/account/update", contains=None) -> bool:
        """Reuse the saved session; fall back to email/password only if required.

        Raises :class:`KrogerAuthError` on failure; returns ``True`` on success.
        """
        if contains is None and redirect_url == "/account/update":
            contains = ["Profile Information"]

        await self._load_storage_state()
        self.status("[italic]Signing in.. (please wait, it might take a while)[/italic]")
        await self.page.goto(self.url("/signin?redirectUrl=" + quote(redirect_url, safe="/")),
                             wait_until="domcontentloaded")

        if await self._needs_sign_in():
            self.status("Saved session not valid; signing in with email/password..")
            await self._password_sign_in()

        if contains:
            await self._wait_for_text(contains)
        await self._export_storage_state()
        return True

    async def _wait_for_text(self, needles) -> None:
        missing = list(needles)
        for _ in range(max(1, self.settle_timeout_ms // self.poll_ms)):
            content = await self.page.content()
            missing = [n for n in needles if n not in content]
            if not missing:
                return
            await self.page.wait_for_timeout(self.poll_ms)
        raise KrogerAuthError(f"Signed in, but the expected page did not load (missing: {', '.join(missing)}).")

    async def _get_page_json(self) -> Any:
        try:
            text = await self.page.evaluate("() => document.body.innerText")
            return json.loads(text)
        except Exception:  # noqa: BLE001,S110 - fall back to parsing the HTML
            pass
        try:
            return extract_json_from_page_content(await self.page.content())
        except (ValueError, TypeError) as exc:
            raise KrogerAPIError(f"Could not parse JSON from {self.page.url}") from exc

    async def _fetch_json(self, path: str, label: str) -> Any:
        self.status(f"Loading {label}..")
        await self.page.goto(self.url(path), wait_until="domcontentloaded")
        return await self._get_page_json()

    # ------------------------------------------------------------- operations

    async def _get_account_info(self):
        async def action():
            profile = await self._fetch_json("/accountmanagement/api/profile", "profile info")
            if not isinstance(profile, dict) or "userId" not in profile:
                raise KrogerAPIError("Profile response did not contain account details.")
            return profile

        return await self._with_session(action)

    async def _get_points_balance(self):
        async def action():
            balance = await self._fetch_json("/accountmanagement/api/points-summary", "points balance")
            if not isinstance(balance, list):
                raise KrogerAPIError("Points summary response was not a list of programs.")
            return balance

        return await self._with_session(action)

    async def _get_purchases_summary(self):
        async def action():
            data = await self._fetch_json("/mypurchases/api/v1/receipt/summary/by-user-id", "your purchases")
            if not isinstance(data, list):
                raise KrogerAPIError("Purchases response was not a list of receipts.")
            return data

        return await self._with_session(action)

    CLIP_JS = """
        () => {
            let clicked = 0;
            const buttons = Array.from(document.getElementsByClassName('kds-Button--favorable')).slice(0, 150);
            for (const el of buttons) {
                if (el.dataset.krogerCliClicked) continue;
                el.dataset.krogerCliClicked = '1';
                el.scrollIntoView();
                el.click();
                clicked++;
            }
            window.scrollTo(0, document.body.scrollHeight);
            return clicked;
        }
    """

    async def _clip_coupons(self) -> dict:
        async def action():
            self.status("[italic]Applying the coupons, please wait..[/italic]")
            await self.page.keyboard.press("Escape")
            clicked = 0
            for _ in range(6):
                clicked += int(await self.page.evaluate(self.CLIP_JS) or 0)
                await self.page.keyboard.press("End")
                await self.page.wait_for_timeout(1000)
            await self.page.wait_for_timeout(3000)
            return {"ok": True, "clipped": clicked}

        return await self._with_session(action, redirect_url="/cl/coupons/", contains=["Coupons Clipped"])

    async def _retrieve_feedback_url(self):
        self.status("Loading `My Purchases` page (to retrieve the Feedback’s Entry ID)")

        # Optional overlay that blocks the `Order Details` link.
        try:
            await self.page.wait_for_selector(".ModalitySelectorDynamicTooltip--Overlay", timeout=10000)
            await self.page.click(".ModalitySelectorDynamicTooltip--Overlay")
        except Exception:  # noqa: BLE001,S110 - overlay may not exist
            pass

        try:
            await self.page.wait_for_selector(".PurchaseCard-top-view-details-button", timeout=10000)
            await self.page.click(".PurchaseCard-top-view-details-button a")
            await self.page.wait_for_selector(".PurchaseCard-top-view-details-button a", timeout=10000)
            await self.page.click(".PurchaseCard-top-view-details-button a")
            content = await self.page.content()
        except Exception as exc:  # noqa: BLE001
            raise KrogerAPIError(
                f"Couldn’t retrieve the latest purchase, please make sure it exists: {self.url('/mypurchases')}"
            ) from exc

        entry_id = re.search(r"Entry ID: (.*?) ", content)
        entry_date = re.search(r"Date: (.*?) ", content)
        entry_time = re.search(r"Time: (.*?) ", content)
        if not (entry_id and entry_date and entry_time):
            raise KrogerAPIError(f"Couldn’t retrieve Entry ID from the receipt: {self.page.url}")
        entry_id, entry_date, entry_time = entry_id[1], entry_date[1], entry_time[1]
        self.status("Entry ID retrieved: " + entry_id)

        entry = entry_id.split("-")
        if len(entry) < 6:
            raise KrogerAPIError(f"Unexpected Entry ID format: {entry_id}")
        hour, minute, meridian = entry_time[0:2], entry_time[3:5], entry_time[5:7].upper()
        date = datetime.datetime.strptime(entry_date, "%m/%d/%y")
        url = (
            "https://www.krogerstoresfeedback.com/Index.aspx?"
            f"CN1={entry[0]}&CN2={entry[1]}&CN3={entry[2]}&CN4={entry[3]}&CN5={entry[4]}&CN6={entry[5]}&"
            f"Index_VisitDateDatePicker={date:%m}%2f{date:%d}%2f{date:%Y}&"
            f"InputHour={hour}&InputMeridian={meridian}&InputMinute={minute}"
        )
        return url, date.strftime("%m/%d/%Y")

    async def _complete_survey(self, headless: bool | None = None) -> bool:
        async def action():
            url, survey_date = await self._retrieve_feedback_url()
            await self.page.goto(url)
            await self.page.wait_for_selector("#Index_VisitDateDatePicker", timeout=10000)
            # The date must be set via the datepicker or validation fails.
            js = f"() => {{ $('#Index_VisitDateDatePicker').datepicker('setDate', {json.dumps(survey_date)}); }}"
            await self.page.evaluate(js)
            await self.page.click("#NextButton")

            for _ in range(35):
                try:
                    await self.page.wait_for_selector("#NextButton", timeout=5000)
                except Exception:  # noqa: BLE001
                    if "Finish" in self.page.url:
                        return True
                await self.page.evaluate(helper.get_survey_injection_js(self.cli.config))
                await self.page.click("#NextButton")
            return "Finish" in self.page.url

        return await self._with_session(action, redirect_url="/mypurchases", contains=["My Purchases"],
                                        headless=headless)
