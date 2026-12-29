"""Playwright-driven client for Kroger-family websites."""

from __future__ import annotations

import asyncio
import copy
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
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse

from kroger_cli import config as cfg
from kroger_cli import helper
from kroger_cli.coupons import (
    CLIPPED_KEYS,
    SKIP_BUCKETS,
    CouponCatalog,
    SelectionPlan,
    coupons_from_dom,
    parse_coupons_payload,
)
from kroger_cli.errors import KrogerAPIError, KrogerAuthError, KrogerError, sanitize
from kroger_cli.memoize import JsonCache, memoized

__all__ = [
    "ClipEndpoint",
    "CouponCapture",
    "KrogerAPI",
    "KrogerAPIError",
    "KrogerAuthError",
    "KrogerError",
    "build_clip_result",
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


def no_display_message(domain: str = cfg.DEFAULT_DOMAIN) -> str:
    state = cfg.storage_state_file(domain)
    return (
        "No graphical display found (DISPLAY/WAYLAND_DISPLAY are unset), so an interactive "
        "browser login is impossible here. Either run `kroger login` on a machine with a display, "
        f"copy its {state.name} (stored at {state} there) to this host and run "
        "`kroger login --import-state <path>`, or set KROGER_EMAIL and KROGER_PASSWORD for "
        "headless email/password sign-in."
    )


# ------------------------------------------------------------------ coupons

COUPONS_PATH = "/cl/coupons/"
# Best-known Cash Back listing; Kroger has moved this before, so the DOM/API
# discovery below never depends on anything but the responses and cards it sees.
CASHBACK_PATH = "/cl/coupons/?tab=cashback"
COUPON_CACHE_TTL = 900

COUPON_DATA_URL_RE = re.compile(r"coupon|cash-?back|offers?", re.IGNORECASE)
CLIP_URL_RE = re.compile(r"clip|(?:coupons?|offers?|cash-?back)/(?:load|add)", re.IGNORECASE)
UNCLIP_URL_RE = re.compile(r"unclip|remove|delete", re.IGNORECASE)
# Analytics/tracking calls often mention "clip" and the coupon id; never learn or replay them.
BEACON_URL_RE = re.compile(r"analytic|beacon|telemetry|track|collect|metric|pixel|/log(?:s|ging)?\b|/events?\b",
                           re.IGNORECASE)
FORWARDED_HEADER_RE = re.compile(r"^(content-type|accept|x-[a-z0-9-]+)$", re.IGNORECASE)
COUPON_ID_PLACEHOLDER = "{{COUPON_ID}}"

CARD_SELECTOR = (
    '[data-coupon-id], [data-offer-id], [data-testid*="CouponCard" i], [data-qa*="coupon-card" i], '
    '.CouponCard, [class*="CouponCard"]'
)
CARD_ROOT_SELECTOR = '.CouponCard, [class*="CouponCard"], [data-testid*="CouponCard" i], [data-qa*="coupon-card" i]'

_JS_PRELUDE = """
    const CARD = __CARD__;
    const ROOT = __ROOT__;
    const text = (el) => (el && el.innerText ? el.innerText.trim() : '');
    const pick = (root, sels) => {
        for (const s of sels) { const t = text(root.querySelector(s)); if (t) return t; }
        return '';
    };
    const idOf = (el) => {
        if (!el) return '';
        const own = el.getAttribute('data-coupon-id') || el.getAttribute('data-offer-id');
        if (own) return own;
        const inner = el.querySelector('[data-coupon-id], [data-offer-id]');
        return inner ? (inner.getAttribute('data-coupon-id') || inner.getAttribute('data-offer-id')) : '';
    };
    const isClipped = (b) => /unclip|clipped|\\badded\\b|\\bloaded\\b/i.test(text(b))
        || (b && b.getAttribute('aria-pressed') === 'true');
    const findCard = (id) => {
        const q = (window.CSS && CSS.escape) ? CSS.escape(id) : String(id).replace(/["\\\\]/g, '\\\\$&');
        const target = document.querySelector(`[data-coupon-id="${q}"]`)
            || document.querySelector(`[data-offer-id="${q}"]`);
        if (!target) return null;
        return { target, root: target.closest(ROOT) || target };
    };
    const buttonsOf = (found) => [found.target, ...found.root.querySelectorAll('button')]
        .filter((b, i, all) => b.tagName === 'BUTTON' && all.indexOf(b) === i);
""".replace("__CARD__", json.dumps(CARD_SELECTOR)).replace("__ROOT__", json.dumps(CARD_ROOT_SELECTOR))

# Read-only: never clicks or mutates the page.
DOM_EXTRACT_JS = """
(opts) => {
""" + _JS_PRELUDE + """
    const rows = [];
    const seen = new Set();
    for (const card of document.querySelectorAll(CARD)) {
        const root = card.closest(ROOT) || card;
        const id = idOf(card) || idOf(root);
        if (!id || seen.has(id)) continue;
        seen.add(id);
        const button = root.querySelector('button');
        rows.push({
            id,
            title: pick(root, ['[data-testid*="title" i]', '[class*="heading" i]', '[class*="title" i]', 'h2', 'h3']),
            description: pick(root, ['[data-testid*="description" i]', '[class*="description" i]', 'p']),
            savings: pick(root, ['[data-testid*="savings" i]', '[class*="savings" i]', '[class*="value" i]']),
            brand: pick(root, ['[data-testid*="brand" i]', '[class*="brand" i]']),
            expiration: pick(root, ['[data-testid*="expir" i]', '[class*="expir" i]']),
            badge: pick(root, ['[data-testid*="badge" i]', '[class*="badge" i]', '[class*="tag" i]']),
            buttonText: text(button),
            clipped: button ? isClipped(button) : false,
            cashBack: !!(opts && opts.cashBack),
        });
    }
    return rows;
}
"""

# Clicks the Clip button of exactly one coupon, located by its id.
DOM_CLIP_JS = """
(id) => {
""" + _JS_PRELUDE + """
    const found = findCard(id);
    if (!found) return { status: 'not_found' };
    const buttons = buttonsOf(found);
    if (buttons.some(isClipped)) return { status: 'already' };
    const button = buttons.find((b) => /^\\s*(clip|load|add)/i.test(text(b))
        || /^clip/i.test(b.getAttribute('aria-label') || ''));
    if (!button) return { status: 'no_button' };
    if (button.disabled || button.getAttribute('aria-disabled') === 'true') return { status: 'disabled' };
    button.scrollIntoView({ block: 'center' });
    button.click();
    return { status: 'clicked' };
}
"""

DOM_STATE_JS = """
(id) => {
""" + _JS_PRELUDE + """
    const found = findCard(id);
    if (!found) return { found: false, clipped: false };
    return { found: true, clipped: buttonsOf(found).some(isClipped) };
}
"""

FETCH_CLIP_JS = """
async (req) => {
    try {
        const resp = await fetch(req.url, {
            method: req.method, headers: req.headers, body: req.body, credentials: 'include', redirect: 'manual',
        });
        const contentType = resp.headers.get('content-type') || '';
        let data = null;
        if (/json/i.test(contentType)) {
            try { data = await resp.json(); } catch (e) { data = null; }
        }
        const redirected = resp.redirected || resp.type === 'opaqueredirect';
        return { ok: resp.ok && !redirected, status: resp.status, redirected, contentType, data };
    } catch (e) {
        return { ok: false, status: 0, redirected: false, contentType: '', data: null, error: String(e) };
    }
}
"""


# Fields that may carry the coupon id in a clip request (``couponId``, ``offer_id``, ``couponIds``, ``id`` ...).
ID_FIELD_RE = re.compile(r"^(?:e?coupon|offer|krogercoupon)_?(?:id|number)s?$", re.IGNORECASE)


def _same_site(url: str, domain: str) -> bool:
    host = _hostname(url)
    return host == domain or host.endswith("." + domain)


def _is_id(value: Any, coupon_id: str) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool) and str(value) == coupon_id


def _json_ids(node: Any, path: tuple = ()):
    """Yield field paths and values, ignoring generic IDs in unrelated nested objects."""
    items = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for key, value in items:
        here = (*path, key)
        generic = key == "id" and (not path or path[-1] in ("coupon", "offer"))
        if generic or (isinstance(key, str) and ID_FIELD_RE.fullmatch(key)):
            if isinstance(value, list):
                for i, item in enumerate(value):
                    yield (*here, i), item
            else:
                yield here, value
        elif isinstance(value, (dict, list)):
            yield from _json_ids(value, here)


def _locations(fields, coupon_id: str) -> list | None:
    """Reject a batch or conflicting IDs instead of replaying unrelated coupons."""
    paths = []
    for path, value in fields:
        if not _is_id(value, coupon_id):
            return None
        paths.append(path)
    return paths


def _pair_ids(pairs):
    return ((i, v) for i, (k, v) in enumerate(pairs) if k == "id" or ID_FIELD_RE.fullmatch(k))


class ClipEndpoint:
    """A verified clip request, replayable for other coupon ids.

    Only validated locations are templated: a URL path segment equal to the id,
    ID-named query/form fields, or ID-named JSON fields. Every other field of the
    request (``qty: 1``, store ids, ...) is preserved. Requests that are not
    same-site HTTPS, that repeat the id in several path segments, that carry it
    in no validated location, or whose body mentions it without a parseable
    structure are rejected as ambiguous.
    """

    def __init__(self, request: dict, segments: list[int], query: list[int], body_kind: str | None, body: Any,
                 body_locations: list):
        self.method = request["method"]
        self.headers = {k: v for k, v in (request.get("headers") or {}).items() if FORWARDED_HEADER_RE.match(k)}
        self._parsed = urlparse(request["url"])
        self._segments, self._query, self._body_kind, self._body, self._body_locations = (
            segments, query, body_kind, body, body_locations)
        self.raw_body = request.get("body")
        self.url = self._url(COUPON_ID_PLACEHOLDER, encode=False)

    @classmethod
    def locate(cls, request: dict, coupon_id: str, domain: str) -> ClipEndpoint | None:
        url, body = request.get("url") or "", request.get("body")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not _same_site(url, domain) or not coupon_id:
            return None
        parts = parsed.path.split("/")
        segments = [i for i, part in enumerate(parts) if unquote(part) == coupon_id]
        if len(segments) > 1:
            return None
        if segments and parts[segments[0] - 1].lower() not in ("coupon", "coupons", "offer", "offers", "clip"):
            segments = []
        query = _locations(_pair_ids(parse_qsl(parsed.query, keep_blank_values=True)), coupon_id)
        body_kind, data, locations = None, body, []
        if body:
            try:
                parsed_body = json.loads(body)
            except ValueError:
                parsed_body = None
            if isinstance(parsed_body, (dict, list)):
                body_kind, data, locations = "json", parsed_body, _locations(_json_ids(parsed_body), coupon_id)
            elif "=" in body and not body.lstrip().startswith(("{", "[")):
                body_kind, data = "form", parse_qsl(body, keep_blank_values=True)
                locations = _locations(_pair_ids(data), coupon_id)
            elif coupon_id in body:
                return None
        if query is None or locations is None or not (segments or query or locations):
            return None
        return cls(request, segments, query, body_kind, data, locations)

    def _url(self, coupon_id: str, *, encode: bool = True) -> str:
        parsed = self._parsed
        if self._segments:
            parts = parsed.path.split("/")
            for i in self._segments:
                parts[i] = quote(coupon_id, safe="") if encode else coupon_id
            parsed = parsed._replace(path="/".join(parts))
        if self._query:
            pairs = parse_qsl(parsed.query, keep_blank_values=True)
            for i in self._query:
                pairs[i] = (pairs[i][0], coupon_id)
            parsed = parsed._replace(query=urlencode(pairs))
        return parsed.geturl()

    def request_for(self, coupon_id: str) -> dict:
        body = self.raw_body
        if self._body_kind == "json" and self._body_locations:
            data = copy.deepcopy(self._body)
            for path in self._body_locations:
                node = data
                for key in path[:-1]:
                    node = node[key]
                old = node[path[-1]]
                node[path[-1]] = int(coupon_id) if isinstance(old, int) and coupon_id.isdigit() else coupon_id
            body = json.dumps(data, separators=(",", ":"))
        elif self._body_kind == "form" and self._body_locations:
            pairs = list(self._body)
            for i in self._body_locations:
                pairs[i] = (pairs[i][0], coupon_id)
            body = urlencode(pairs)
        return {"url": self._url(coupon_id), "method": self.method, "headers": dict(self.headers), "body": body}

    def describe(self) -> dict:
        return {"url": self.url, "method": self.method}


class CouponCapture:
    """Playwright request/response listener for coupon JSON and clip calls."""

    def __init__(self, domain: str):
        self.domain = domain
        self.cash_back_context = False
        self.payloads: list[tuple[str, Any, bool]] = []
        self.clip_requests: list[dict] = []
        self.clip_responses: list[dict] = []
        self.endpoints: dict[str, ClipEndpoint] = {}
        self._tasks: set = set()

    def attach(self, page) -> None:
        page.on("request", self.on_request)
        page.on("response", self.on_response)

    def _same_site(self, url: str) -> bool:
        return _same_site(url, self.domain)

    @staticmethod
    def _is_clip_call(method: str, url: str) -> bool:
        return method.upper() in ("POST", "PUT", "PATCH") and bool(CLIP_URL_RE.search(url)) \
            and not UNCLIP_URL_RE.search(url) and not BEACON_URL_RE.search(url)

    def on_request(self, request) -> None:
        try:
            method, url = request.method, request.url
            if self._same_site(url) and self._is_clip_call(method, url):
                self.clip_requests.append({"url": url, "method": method, "headers": dict(request.headers or {}),
                                           "body": request.post_data})
        except Exception:  # noqa: BLE001,S110 - a listener must never break the page
            pass

    def on_response(self, response) -> None:
        try:
            url = response.url
            if not self._same_site(url):
                return
            request = response.request
            content_type = (response.headers or {}).get("content-type", "")
            if self._is_clip_call(request.method, url):
                record = {
                    "url": url, "method": request.method, "status": response.status, "content_type": content_type,
                    "redirected": getattr(request, "redirected_from", None) is not None,
                    "headers": dict(getattr(request, "headers", None) or {}), "body": request.post_data, "data": None,
                }
                self.clip_responses.append(record)
                if "json" in content_type.lower():
                    self._spawn(self._read(response, lambda data: record.__setitem__("data", data)))
                return
            if request.method.upper() == "GET" and "json" in content_type and COUPON_DATA_URL_RE.search(url):
                cash_back = self.cash_back_context or "cashback" in url.lower()
                self._spawn(self._read(response, lambda data: self.payloads.append((url, data, cash_back))))
        except Exception:  # noqa: BLE001,S110 - a listener must never break the page
            pass

    def _spawn(self, coro) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:  # no event loop (direct unit use): nothing can be read asynchronously
            coro.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _read(response, store) -> None:
        try:
            data = await response.json()
        except Exception:  # noqa: BLE001 - body gone / not JSON after all
            return
        store(data)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    def catalog(self, *, cash_back: bool | None = None) -> CouponCatalog:
        catalog = CouponCatalog()
        for _url, data, is_cash_back in self.payloads:
            if cash_back is not None and is_cash_back != cash_back:
                continue
            catalog = catalog.merge(parse_coupons_payload(data, cash_back=is_cash_back))
        catalog.clip_endpoints = [e.describe() for e in self.endpoints.values()]
        return catalog

    def learn_endpoint(self, coupon_id: str, kind: str) -> ClipEndpoint | None:
        """Learn a replayable clip call, only from a verified, non-rejected same-site HTTPS response."""
        record = self.response_record(coupon_id)
        if record is None or not response_verified(record) or payload_verdict(record["data"], coupon_id) == "failed":
            return None
        endpoint = ClipEndpoint.locate(record, coupon_id, self.domain)
        if endpoint is not None:
            self.endpoints.setdefault(kind, endpoint)
        return endpoint

    def response_record(self, coupon_id: str) -> dict | None:
        """Newest clip response whose request carries ``coupon_id`` in a validated id location."""
        for item in reversed(self.clip_responses):
            if ClipEndpoint.locate(item, coupon_id, self.domain) is not None:
                return item
        return None


def response_verified(record: dict) -> bool:
    """An observed clip response counts only if it was a non-redirected 2xx JSON response."""
    status = record.get("status")
    return (isinstance(status, int) and 200 <= status < 300 and not record.get("redirected")
            and "json" in str(record.get("content_type") or "").lower())


FAILURE_STATUSES = {"error", "failed", "failure", "fail", "rejected", "denied", "limit_reached"}


def _payload_failed(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("success") is False or data.get("ok") is False or data.get("error") or data.get("errors"):
        return True
    status = data.get("status")
    if isinstance(status, str) and status.strip().lower() in FAILURE_STATUSES:
        return True
    inner = data.get("data")
    return isinstance(inner, dict) and _payload_failed(inner)


def fetch_succeeded(result: Any) -> bool:
    """A replayed clip succeeded only on a non-redirected 2xx JSON response without an error flag.

    A redirected 200 (e.g. the HTML sign-in page) or a non-JSON 200 is a failure.
    """
    if not isinstance(result, dict) or not result.get("ok") or result.get("redirected") is not False:
        return False
    status = result.get("status")
    if not isinstance(status, int) or isinstance(status, bool) or not 200 <= status < 300:
        return False
    if "json" not in str(result.get("contentType") or "").lower():
        return False
    data = result.get("data")
    return data is not None and not _payload_failed(data)


def payload_verdict(data: Any, coupon_id: str) -> str:
    """What a clip response body says about ``coupon_id``.

    ``"failed"``: an explicit rejection, a listing that shows it unclipped or
    omits it, or a body naming a different coupon id. ``"confirmed"``: it is
    listed as clipped, or success is reported without naming another coupon.
    ``"unknown"``: no usable body.
    """
    if not isinstance(data, (dict, list)):
        return "unknown"
    if _payload_failed(data):
        return "failed"
    listed = parse_coupons_payload(data).coupons
    if listed:
        mine = next((c for c in listed if c.coupon_id == coupon_id), None)
        return "confirmed" if mine is not None and mine.is_clipped else "failed"
    if not isinstance(data, dict):
        return "unknown"
    # A top-level id alone can be the request ID. A coupon-specific ID must agree.
    if any(not _is_id(v, coupon_id) for path, v in _json_ids(data)
           if path != ("id",) or any(k in data for k in CLIPPED_KEYS)):
        return "failed"
    nodes = [n for n in (data, data.get("data")) if isinstance(n, dict)]
    nodes += [n[key] for n in nodes for key in ("coupon", "offer") if isinstance(n.get(key), dict)]
    if any(_payload_failed(n) or any(n.get(k) is False for k in CLIPPED_KEYS) for n in nodes):
        return "failed"
    for node in nodes:
        if node.get("success") is True or any(node.get(k) is True for k in CLIPPED_KEYS):
            return "confirmed"
        if str(node.get("status") or "").lower() in ("clipped", "added", "loaded", "success"):
            return "confirmed"
    return "unknown"


def build_clip_result(plan: SelectionPlan, outcome: dict, *, dry_run: bool) -> dict:
    clipped, failed, already = outcome.get("clipped", []), outcome.get("failed", []), outcome.get("already", [])
    counts = plan.counts()
    planned = len(plan.selected) if dry_run else len(clipped) + len(already)
    return {
        "ok": not failed and not plan.missing_ids,
        "dry_run": dry_run,
        "diet_profile": plan.diet_profile,
        "effective_cap": plan.effective_cap,
        "selected": counts["selected"],
        "clipped": len(clipped),
        "failed": len(failed),
        "already_clipped": plan.already_clipped + len(already),
        **{name: counts[name] for name in SKIP_BUCKETS},
        "missing_ids": list(plan.missing_ids),
        "remaining_slots": plan.remaining_slots,
        "remaining_slots_after": max(0, plan.remaining_slots - planned),
        "planned_coupons": [p.summary() for p in plan.selected] if dry_run else [],
        "clipped_coupons": clipped,
        "failed_coupons": failed,
        "already_clipped_coupons": already,
        "skipped_samples": plan.skipped_samples(),
    }


PROFILE_PATH = "/accountmanagement/api/profile"
UNVERIFIED_ACCOUNT = "default"  # scope used before any account is configured or verified; never written online
LAST_CATALOG_TTL = 90 * 86400  # the last known coupon catalog outlives the 15-minute live cache for offline plans


def account_key_for(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:16]


def profile_account_key(profile: Any) -> str | None:
    """Account key of a signed-in profile: its email (same key as configured credentials), else its user id."""
    if not isinstance(profile, dict):
        return None
    email = profile.get("emailAddress")
    if isinstance(email, str) and email.strip():
        return account_key_for(email)
    user = profile.get("userId")
    return "u-" + hashlib.sha256(str(user).encode()).hexdigest()[:16] if user not in (None, "") else None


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
            "user_data_dir": str(cfg.browser_profile_dir(self.domain)),
            "args": ["--no-sandbox"] if no_sandbox else [],
            "chromium_sandbox": not no_sandbox,
            "user_agent": os.environ.get("KROGER_USER_AGENT") or None,
        }
        self.fetched_at: dict[str, float | None] = {}
        self.verified_profile: dict | None = None
        self._pw = None
        self.context = None
        self.page = None

    # ------------------------------------------------------------------ helpers

    @property
    def domain(self) -> str:
        return self.cli.domain

    def url(self, path: str = "/") -> str:
        return f"https://www.{self.domain}{path}"

    def bound_account(self) -> str | None:
        """Account key the saved session for this store was last verified as."""
        try:
            data = json.loads(cfg.identity_file(self.domain).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        key = data.get("account_key") if isinstance(data, dict) else None
        return key if isinstance(key, str) and key else None

    def expected_account(self) -> str | None:
        """Configured email's account key, else the verified browser-only identity, else ``None``."""
        email, _ = self.cli.credentials()
        return account_key_for(email) if email else self.bound_account()

    def cache_key(self) -> tuple[str, str]:
        return self.domain, self.expected_account() or UNVERIFIED_ACCOUNT

    def status(self, message: str) -> None:
        self.cli.console.print(message)

    def _safe(self, message: object) -> str:
        return sanitize(message, self.cli.credentials())

    # ----------------------------------------------------------- public sync API

    def get_latest_survey_link(self) -> dict:
        """Entry ID, receipt date and pre-filled survey URL from the latest receipt (never submits anything)."""
        return asyncio.run(self._get_latest_survey_link())

    @memoized
    def get_account_info(self):
        return asyncio.run(self._get_account_info())

    @memoized
    def get_points_balance(self):
        return asyncio.run(self._get_points_balance())

    def fetch_coupons(self, include_cashback: bool = False, *, fresh: bool = False) -> CouponCatalog:
        """Discover available coupons (API responses first, DOM cards as fallback).

        Cached per account unless ``--no-cache``; ``fresh=True`` skips the cache
        read (used right before clipping so cap math uses live counts). The
        result is also kept as the last known catalog (with its fetch time) for
        offline planning.
        """
        flag = bool(include_cashback)
        if fresh:
            data, fetched = type(self)._coupon_snapshot.__wrapped__(self, flag), time.time()
        else:
            data = self._coupon_snapshot(flag)
            fetched = self.fetched_at.get("_coupon_snapshot") or time.time()
        if not self.no_cache:
            self.cache.set((*self.cache_key(), "last_coupon_catalog", flag), {"fetched_at": fetched, "catalog": data},
                           LAST_CATALOG_TTL)
        return CouponCatalog.from_dict(data)

    @memoized(ttl=COUPON_CACHE_TTL)
    def _coupon_snapshot(self, include_cashback):
        return asyncio.run(self._fetch_coupons(bool(include_cashback))).to_dict()

    def cached_coupons(self, include_cashback: bool = False) -> tuple[CouponCatalog, float | None] | None:
        """The last known coupon catalog and its fetch time (no browser, no network), else ``None``."""
        if self.no_cache:
            return None
        candidates = []
        for flag in (True,) if include_cashback else (False, True):
            hit = self.cache.get((*self.cache_key(), "last_coupon_catalog", flag))
            if isinstance(hit, dict) and isinstance(hit.get("catalog"), dict):
                fetched = hit.get("fetched_at")
                candidates.append((hit["catalog"], fetched if isinstance(fetched, (int, float)) else None))
        if candidates:
            data, fetched = max(candidates, key=lambda pair: pair[1] or 0)
            return CouponCatalog.from_dict(data), fetched
        return None

    def invalidate_coupon_cache(self) -> None:
        for flag in (False, True):
            self.cache.delete((*self.cache_key(), "_coupon_snapshot", flag))

    def clip_selected_coupons(self, plan: SelectionPlan, *, dry_run: bool = False) -> dict:
        """Clip ``plan.selected`` (verified one by one); ``dry_run`` touches nothing."""
        outcome = {"clipped": [], "failed": [], "already": []}
        if not dry_run and plan.selected:
            try:
                outcome = asyncio.run(self._clip_selected(plan))
            finally:
                self.invalidate_coupon_cache()
        return build_clip_result(plan, outcome, dry_run=dry_run)

    @memoized
    def get_purchases_summary(self):
        return asyncio.run(self._get_purchases_summary())

    # ---------------------------------------------------------------- auth API

    def login(self) -> dict:
        """Interactive, headed login; persists the session for later headless runs."""
        if not cfg.has_display():
            raise KrogerAuthError(no_display_message(self.domain))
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
        target = cfg.storage_state_file(self.domain)
        cfg.write_private_file(target, json.dumps(state))
        # The imported session may belong to anyone: verify it again on first use.
        cfg.identity_file(self.domain).unlink(missing_ok=True)
        self.cache.clear(self.domain)
        return {"ok": True, "imported": str(target), "domain": self.domain, "cookies": len(matching),
                "identity_verified": False}

    def session_status(self) -> dict:
        """Offline summary of the saved session (no network access)."""
        path = cfg.storage_state_file(self.domain)
        state = self._read_storage_state()
        cookies = self._domain_cookies(state) if state else []
        now = time.time()
        live = [c for c in cookies if not (isinstance(c.get("expires"), (int, float)) and 0 < c["expires"] < now)]
        expiries = [c["expires"] for c in live if isinstance(c.get("expires"), (int, float)) and c["expires"] > 0]
        email, password = self.cli.credentials()
        bound = self.bound_account()
        profile = cfg.browser_profile_dir(self.domain)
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
            "browser_profile": str(profile),
            "browser_profile_exists": profile.is_dir(),
            "credentials_available": bool(email and password),
            "identity_verified": bound is not None,
            "identity_matches_credentials": (bound == account_key_for(email)) if email and bound else None,
            "has_session": bool(live),
        }

    def logout(self) -> dict:
        removed = []
        for path in (cfg.storage_state_file(self.domain), cfg.browser_profile_dir(self.domain),
                     cfg.identity_file(self.domain), *cfg.legacy_session_paths()):
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
            else:
                continue
            if path.name != "identity.json":
                removed.append(str(path))
        cleared = self.cache.clear(self.domain)
        return {"ok": True, "removed": removed, "cache_entries_cleared": cleared}

    # ----------------------------------------------------------- storage state

    def _read_storage_state(self) -> dict | None:
        try:
            state = json.loads(cfg.storage_state_file(self.domain).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) and isinstance(state.get("cookies"), list) else None

    def _domain_cookies(self, state: dict) -> list[dict]:
        out = []
        for cookie in state.get("cookies", []):
            if isinstance(cookie, dict) and _same_site("https://" + str(cookie.get("domain", "")).lstrip("."),
                                                       self.domain):
                out.append(cookie)
        return out

    async def _load_storage_state(self) -> int:
        state = self._read_storage_state()
        if not state:
            return 0
        if self.bound_account() is None:
            # A newly imported session must not inherit the previous account's cookies.
            await self.context.clear_cookies()
        now = time.time()
        cookies = [
            c for c in self._domain_cookies(state)
            if not (isinstance(c.get("expires"), (int, float)) and 0 < c["expires"] < now)
        ]
        if cookies:
            try:
                await self.context.add_cookies(cookies)
            except Exception as exc:  # noqa: BLE001 - a bad cookie must not block sign-in
                self.status(f"[yellow]Warning: could not load saved session cookies: {self._safe(exc)}[/yellow]")
                return 0
        return len(cookies)

    async def _export_storage_state(self) -> None:
        state = await self.context.storage_state()
        cfg.write_private_file(cfg.storage_state_file(self.domain), json.dumps(state))

    # ------------------------------------------------------------- browser life

    async def init(self, headless: bool | None = None) -> None:
        from playwright.async_api import Error as PlaywrightError
        from playwright.async_api import async_playwright  # lazy: keeps `--help` instant

        opts = self.browser_options
        opts["user_data_dir"] = str(cfg.browser_profile_dir(self.domain))  # the store may change interactively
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
            raise KrogerAPIError(self._safe(f"Failed to launch Chromium browser: {exc}")) from None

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

    async def _guard(self, coro, error: type[KrogerError], what: str):
        """Await ``coro``; Playwright failures become ``error`` with a sanitized message (no call log, no secrets)."""
        try:
            return await coro
        except KrogerError:
            raise
        except Exception as exc:
            if self._is_browser_error(exc):
                raise error(self._safe(f"Browser error during {what}: {exc}")) from None
            raise

    async def _with_session(self, action, *, redirect_url="/account/update", contains=None, headless=None,
                            setup=None):
        await self.init(headless=headless)
        try:
            if setup is not None:
                setup(self.page)
            await self._guard(self.sign_in_routine(redirect_url=redirect_url, contains=contains), KrogerAuthError,
                              "sign-in")
            return await self._guard(action(), KrogerAPIError, "request")
        finally:
            await self.destroy()

    # ------------------------------------------------------------------ sign-in

    async def _login(self) -> dict:
        await self.init(headless=False)
        try:
            return await self._guard(self._login_flow(), KrogerAuthError, "login")
        finally:
            await self.destroy()

    async def _login_flow(self) -> dict:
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
        # An explicit login may switch accounts (unless credentials pin one): bind whoever signed in.
        cfg.identity_file(self.domain).unlink(missing_ok=True)
        await self._verify_identity()
        await self._export_storage_state()
        self.cache.clear(self.domain)
        return {"ok": True, "domain": self.domain, "storage_state": str(cfg.storage_state_file(self.domain))}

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
            try:
                await self.page.fill(selector, value)
            except Exception as exc:  # noqa: BLE001 - its message/call log can echo the typed value
                raise KrogerAuthError(f"Could not fill the sign-in field {selector} ({type(exc).__name__}); the "
                                      "sign-in page may have changed or is slow. Try `kroger login`.") from None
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

        The signed-in account is verified before anything else happens (see
        :meth:`_verify_identity`). Raises :class:`KrogerAuthError` on failure;
        returns ``True`` on success.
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

        before = self.page.url
        await self._verify_identity()
        if self.page.url != before:
            await self.page.goto(self.url(redirect_url), wait_until="domcontentloaded")
        if contains:
            await self._wait_for_text(contains)
        await self._export_storage_state()
        return True

    async def _verify_identity(self) -> dict:
        """Fail closed unless the browser is signed in to the expected account; then bind the session to it.

        Expected is the configured email, else the identity this store's session
        was last verified as; a first browser-only session binds whoever it is.
        """
        profile = await self._read_profile()
        actual, expected = profile_account_key(profile), self.expected_account()
        if actual is None or (expected is not None and actual != expected):
            raise KrogerAuthError(
                f"The saved {self.domain} browser session is signed in to a different account than the one "
                "configured (or its account could not be confirmed), so nothing was read or changed. Run "
                "`kroger logout` and sign in again, or fix KROGER_EMAIL / the config.ini username."
            )
        cfg.write_private_file(cfg.identity_file(self.domain), json.dumps({"account_key": actual}))
        self.verified_profile = profile
        return profile

    async def _read_profile(self) -> dict:
        profile = await self._fetch_json(PROFILE_PATH, "profile info")
        if not isinstance(profile, dict) or "userId" not in profile:
            raise KrogerAPIError("Profile response did not contain account details.")
        return profile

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
            return self.verified_profile  # read (and checked) while verifying the signed-in account

        return await self._with_session(action)

    async def _fetch_list(self, path: str, label: str, what: str):
        async def action():
            data = await self._fetch_json(path, label)
            if not isinstance(data, list):
                raise KrogerAPIError(f"{what} response was not a list.")
            return data

        return await self._with_session(action)

    async def _get_points_balance(self):
        return await self._fetch_list("/accountmanagement/api/points-summary", "points balance", "Points summary")

    async def _get_purchases_summary(self):
        return await self._fetch_list("/mypurchases/api/v1/receipt/summary/by-user-id", "your purchases", "Purchases")

    # ---------------------------------------------------------------- coupons

    scroll_rounds = 6
    find_rounds = 3
    verify_timeout_ms = 6000

    async def _scroll_feed(self, rounds: int) -> None:
        for _ in range(rounds):
            await self.page.keyboard.press("End")
            await self.page.wait_for_timeout(800)

    async def _discover(self, capture: CouponCapture, *, cash_back: bool) -> CouponCatalog:
        capture.cash_back_context = cash_back
        await self.page.keyboard.press("Escape")  # dismiss store/modality pop-ups
        await self._scroll_feed(self.scroll_rounds)
        await capture.drain()
        catalog = capture.catalog(cash_back=cash_back)
        if catalog.coupons:
            return catalog
        self.status("[italic]No coupon API responses seen; reading coupon cards from the page..[/italic]")
        rows = await self.page.evaluate(DOM_EXTRACT_JS, {"cashBack": cash_back})
        return coupons_from_dom(rows if isinstance(rows, list) else [])

    async def _fetch_coupons(self, include_cashback: bool) -> CouponCatalog:
        capture = CouponCapture(self.domain)

        async def action():
            self.status("Loading coupons..")
            catalog = await self._discover(capture, cash_back=False)
            if include_cashback:
                self.status("Loading Cash Back offers..")
                capture.cash_back_context = True  # offers can arrive before goto() returns
                await self.page.goto(self.url(CASHBACK_PATH), wait_until="domcontentloaded")
                catalog = catalog.merge(await self._discover(capture, cash_back=True))
            if not catalog.coupons:
                raise KrogerAPIError(f"No coupons found at {self.url(COUPONS_PATH)} (the page layout may have "
                                     "changed, or the session is not signed in).")
            return catalog

        return await self._with_session(action, redirect_url=COUPONS_PATH, contains=["Coupons"],
                                        setup=capture.attach)

    async def _clip_selected(self, plan: SelectionPlan) -> dict:
        capture = CouponCapture(self.domain)
        coupons = [p for p in plan.selected if not p.coupon.is_cash_back]
        cash_back = [p for p in plan.selected if p.coupon.is_cash_back]

        async def action():
            outcome = {"clipped": [], "failed": [], "already": []}
            self.status(f"[italic]Clipping {len(plan.selected)} coupons, please wait..[/italic]")
            await self.page.keyboard.press("Escape")
            for group, is_cash_back in ((coupons, False), (cash_back, True)):
                if not group:
                    continue
                if is_cash_back:
                    capture.cash_back_context = True
                    await self.page.goto(self.url(CASHBACK_PATH), wait_until="domcontentloaded")
                api_clipped: list[tuple[dict, bool]] = []
                for planned in group:
                    result = await self._clip_one(capture, planned.coupon)
                    status, payload_ok = result.pop("status"), result.pop("_payload_confirmed", False)
                    entry = {**planned.summary(), **result}
                    outcome[status].append(entry)
                    if status == "clipped" and result.get("method") == "api":
                        api_clipped.append((entry, payload_ok))
                if api_clipped:
                    await self._verify_api_clips(capture, api_clipped, outcome, cash_back=is_cash_back)
            return outcome

        return await self._with_session(action, redirect_url=COUPONS_PATH, contains=["Coupons"],
                                        setup=capture.attach)

    async def _clip_one(self, capture: CouponCapture, coupon) -> dict:
        kind = "cash_back" if coupon.is_cash_back else "coupon"
        endpoint = capture.endpoints.get(kind)
        api_note = None
        if endpoint is not None:
            result = await self.page.evaluate(FETCH_CLIP_JS, endpoint.request_for(coupon.coupon_id))
            verdict = payload_verdict(result.get("data"), coupon.coupon_id) if isinstance(result, dict) else "unknown"
            if fetch_succeeded(result) and verdict != "failed":
                return {"status": "clipped", "method": "api", "http_status": result.get("status"),
                        "_payload_confirmed": verdict == "confirmed"}
            api_note = f"API clip returned {result.get('status') if isinstance(result, dict) else result}"
            if isinstance(result, dict) and result.get("redirected"):
                api_note += " (redirected)"
            elif isinstance(result, dict) and "json" not in str(result.get("contentType") or "").lower():
                api_note += " (not JSON)"
            elif verdict == "failed":
                api_note += " (rejected)"

        state: dict = {}
        for attempt in range(self.find_rounds):
            state = await self.page.evaluate(DOM_CLIP_JS, coupon.coupon_id) or {}
            if state.get("status") != "not_found" or attempt == self.find_rounds - 1:
                break
            await self._scroll_feed(2)  # card may be lazy-loaded further down
        status = state.get("status")
        if status == "already":
            return {"status": "already", "method": "dom"}
        if status != "clicked":
            error = {"not_found": "coupon card not found on page", "no_button": "no Clip button on card",
                     "disabled": "Clip button disabled (clip limit reached?)"}.get(status, f"unexpected: {status}")
            return {"status": "failed", "method": "dom", "error": "; ".join(filter(None, [api_note, error]))}
        if await self._verify_dom_clip(capture, coupon.coupon_id):
            capture.learn_endpoint(coupon.coupon_id, kind)
            return {"status": "clipped", "method": "dom"}
        record = capture.response_record(coupon.coupon_id)
        error = "clip not confirmed" + (f" (HTTP {record['status']})" if record else "")
        if record and payload_verdict(record["data"], coupon.coupon_id) == "failed":
            error = f"clip rejected by Kroger (HTTP {record['status']})"
        return {"status": "failed", "method": "dom", "error": "; ".join(filter(None, [api_note, error]))}

    async def _verify_dom_clip(self, capture: CouponCapture, coupon_id: str) -> bool:
        """Clipped only if the card now shows clipped or the response body confirms this coupon.

        An error status, a redirect, or a body that rejects the clip (``success: false``, another coupon id)
        always fails, even with HTTP 200.
        """
        for _ in range(max(1, self.verify_timeout_ms // self.poll_ms)):
            await self.page.wait_for_timeout(self.poll_ms)
            await capture.drain()
            record = capture.response_record(coupon_id)
            verdict = payload_verdict(record["data"], coupon_id) if record else "unknown"
            if record is not None and (record["status"] >= 400 or record.get("redirected") or verdict == "failed"):
                return False
            state = await self.page.evaluate(DOM_STATE_JS, coupon_id) or {}
            if state.get("clipped") or (record is not None and response_verified(record) and verdict == "confirmed"):
                return True
        return False

    async def _verify_api_clips(self, capture: CouponCapture, items: list[tuple[dict, bool]], outcome: dict,
                                *, cash_back: bool) -> None:
        """One re-check after API replays: reload the listing and trust only coupons shown as clipped.

        Coupons the reloaded page does not list fall back to the clip response body; anything not
        confirmed either way moves from ``clipped`` to ``failed``.
        """
        self.status("[italic]Verifying API clips..[/italic]")
        fresh = None
        try:
            start = len(capture.payloads)
            capture.cash_back_context = cash_back
            await self.page.goto(self.url(CASHBACK_PATH if cash_back else COUPONS_PATH), wait_until="domcontentloaded")
            await self._scroll_feed(2)
            await capture.drain()
            fresh = CouponCatalog()
            for _url, data, is_cb in capture.payloads[start:]:
                fresh = fresh.merge(parse_coupons_payload(data, cash_back=is_cb))
            if not fresh.coupons:
                rows = await self.page.evaluate(DOM_EXTRACT_JS, {"cashBack": cash_back})
                fresh = coupons_from_dom(rows if isinstance(rows, list) else [])
        except Exception:  # noqa: BLE001 - best effort: keep the outcome, fall back to response bodies
            fresh = None
        seen = {c.coupon_id: c.is_clipped for c in fresh.coupons} if fresh else {}
        for entry, payload_ok in items:
            listed = seen.get(entry["coupon_id"])
            confirmed = listed if listed is not None else payload_ok
            entry["verified"] = "reload" if listed is not None else ("response" if payload_ok else "none")
            if confirmed:
                continue
            outcome["clipped"].remove(entry)
            reason = "shown as not clipped after reload" if listed is not None else "not confirmed after reload"
            outcome["failed"].append({**entry, "error": f"API clip {reason}"})

    async def _open_latest_receipt(self) -> None:
        """Open the newest receipt on `My Purchases`."""
        self.status("Loading `My Purchases` page (to read the survey Entry ID from your latest receipt)")
        # Optional overlay that blocks the `Order Details` link.
        try:
            await self.page.wait_for_selector(".ModalitySelectorDynamicTooltip--Overlay", timeout=5000)
            await self.page.click(".ModalitySelectorDynamicTooltip--Overlay")
        except Exception:  # noqa: BLE001,S110 - overlay may not exist
            pass
        try:
            await self.page.wait_for_selector(".PurchaseCard-top-view-details-button", timeout=10000)
            await self.page.click(".PurchaseCard-top-view-details-button a")
        except Exception as exc:  # noqa: BLE001
            raise KrogerAPIError(
                f"Couldn’t open the latest purchase, please make sure it exists: {self.url('/mypurchases')}"
            ) from exc

    async def _get_latest_survey_link(self) -> dict:
        async def action():
            await self._open_latest_receipt()
            error: ValueError | None = None
            # The receipt renders progressively: wait until Entry ID, date and time all parse from it.
            for _ in range(max(1, self.settle_timeout_ms // self.poll_ms)):
                try:
                    info = helper.parse_receipt_feedback_info(await self.page.content())
                    break
                except ValueError as exc:
                    error = exc
                    await self.page.wait_for_timeout(self.poll_ms)
            else:
                raise KrogerAPIError(f"Couldn’t read the survey Entry ID from the latest receipt ({error}): "
                                     f"{self.page.url}")
            self.status("Entry ID retrieved: " + info["entry_id"])
            return info

        return await self._with_session(action, redirect_url="/mypurchases", contains=["My Purchases"])
