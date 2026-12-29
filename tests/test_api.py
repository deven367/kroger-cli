import asyncio
import json
import os
import stat
import time

import pytest

from kroger_cli import api as api_mod
from kroger_cli import config as cfg
from kroger_cli.api import (
    KrogerAPI,
    detect_browser_executable,
    extract_json_from_page_content,
    is_allowed_auth_host,
    is_signed_in_url,
)
from kroger_cli.cli import KrogerCLI
from kroger_cli.coupons import Coupon, CouponCatalog, select_coupons
from kroger_cli.diet import DietConfig
from kroger_cli.errors import KrogerAPIError, KrogerAuthError
from kroger_cli.memoize import MISSING
from tests.fakes import FakeContext, FakePage, FakeRequest, FakeResponse

# ---------------------------------------------------------------- pure helpers


def test_extract_json_unescapes_and_multiline():
    content = '<html><body><pre style="x">{\n  "name": "Mac &amp; Cheese",\n  "n": [1,\n 2]\n}</pre></body></html>'
    assert extract_json_from_page_content(content) == {"name": "Mac & Cheese", "n": [1, 2]}


def test_extract_json_without_pre():
    assert extract_json_from_page_content('<html><body>[{"a": "&lt;b&gt;"}]</body></html>') == [{"a": "<b>"}]


def test_extract_json_garbage_raises():
    with pytest.raises(ValueError):
        extract_json_from_page_content("<html>Access denied</html>")


@pytest.mark.parametrize("url,ok", [
    ("https://www.kroger.com/signin", True),
    ("https://login.kroger.com/oauth2/authorize?x=1", True),
    ("http://login.kroger.com/", False),
    ("https://login.kroger.com.evil.com/", False),
    ("https://evil.com/?login.kroger.com", False),
    ("https://kroger.com/", False),
    ("https://login.ralphs.com/", False),
    ("about:blank", False),
])
def test_is_allowed_auth_host(url, ok):
    assert is_allowed_auth_host(url, "kroger.com") is ok


@pytest.mark.parametrize("url,ok", [
    ("https://www.kroger.com/", True),
    ("https://www.kroger.com/account/update", True),
    ("https://www.kroger.com/signin?redirectUrl=/x", False),
    ("https://login.kroger.com/", False),
    ("https://www.kroger.com.evil.com/", False),
])
def test_is_signed_in_url(url, ok):
    assert is_signed_in_url(url, "kroger.com") is ok


def test_detect_browser_env_override(monkeypatch):
    monkeypatch.setenv("KROGER_BROWSER", "/opt/my/chrome")
    assert detect_browser_executable() == "/opt/my/chrome"


def test_detect_browser_falls_back_to_none(monkeypatch):
    monkeypatch.setattr(api_mod, "BROWSER_CANDIDATES", ("/nonexistent/chromium",))
    assert detect_browser_executable() is None


def test_browser_options_are_per_instance_and_sandboxed(monkeypatch):
    a = KrogerAPI(make_cli(), headless=False)
    b = KrogerAPI(make_cli())
    assert a.browser_options is not b.browser_options
    assert a.browser_options["headless"] is False and b.browser_options["headless"] is True
    assert "browser_options" not in vars(KrogerAPI)
    assert b.browser_options["args"] == [] and b.browser_options["chromium_sandbox"] is True
    assert b.browser_options["user_data_dir"] == str(cfg.browser_profile_dir())
    monkeypatch.setenv("KROGER_NO_SANDBOX", "1")
    c = KrogerAPI(make_cli())
    assert c.browser_options["args"] == ["--no-sandbox"] and c.browser_options["chromium_sandbox"] is False


def test_no_legacy_event_loop_or_user_agent():
    src = open(api_mod.__file__).read()
    assert "get_event_loop" not in src
    assert "Chrome/81" not in src
    assert "_sync_edge_profile" not in src


# ------------------------------------------------------------------- auth flow


def make_cli(**kwargs):
    return KrogerCLI(interactive=False, **kwargs)


def make_api():
    api = KrogerAPI(make_cli())
    api.settle_timeout_ms = 2000
    api.sign_in_timeout_ms = 2000
    api.poll_ms = 500
    return api


def attach(api, page, context=None):
    context = context or FakeContext()

    async def fake_init(headless=None):
        api.page, api.context = page, context

    async def fake_profile():  # the signed-in account matches the configured one unless a test says otherwise
        email, _ = api.cli.credentials()
        return {"userId": "u1", "emailAddress": email or "shopper@example.com"}

    api.init = fake_init
    api._read_profile = fake_profile
    return context


def write_state(cookies):
    cfg.write_private_file(cfg.storage_state_file(), json.dumps({"cookies": cookies, "origins": []}))


PROFILE_HTML = "<html>Profile Information</html>"


def test_session_reuse_skips_password(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "e@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "pw")
    write_state([
        {"name": "sess", "value": "old", "domain": ".kroger.com", "path": "/", "expires": time.time() + 3600},
        {"name": "dead", "value": "x", "domain": ".kroger.com", "path": "/", "expires": time.time() - 10},
        {"name": "other", "value": "x", "domain": ".evil.com", "path": "/", "expires": -1},
    ])
    api = make_api()
    page = FakePage(redirect=lambda url: "https://www.kroger.com/account/update", html=PROFILE_HTML)
    context = attach(api, page)
    context.cookies.append({"name": "previous-account"})

    async def flow():
        await api.init()
        return await api.sign_in_routine()

    assert asyncio.run(flow()) is True
    assert page.filled == {}
    assert [c["name"] for c in context.cookies] == ["sess"]  # expired + foreign cookies dropped
    assert page.visited[0] == "https://www.kroger.com/signin?redirectUrl=/account/update"
    state = cfg.storage_state_file()
    assert json.loads(state.read_text())["cookies"][0]["value"] == "new"  # refreshed export
    assert stat.S_IMODE(os.stat(state).st_mode) == 0o600


def test_falls_back_to_email_password(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "e@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "p%w")

    def submit(page):
        page.url = "https://www.kroger.com/account/update"
        page.present.clear()
        page.html = PROFILE_HTML

    api = make_api()
    page = FakePage(redirect=lambda url: "https://login.kroger.com/b2c/authorize",
                    present={"#signInName"}, on_submit=submit)
    attach(api, page)

    async def flow():
        await api.init()
        return await api.sign_in_routine()

    assert asyncio.run(flow()) is True
    assert page.filled == {"#signInName": "e@example.com", "#password": "p%w"}
    assert page.clicked == ["#continue"]


def test_refuses_credentials_on_foreign_host(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "e@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "pw")
    api = make_api()
    page = FakePage(redirect=lambda url: "https://login.kroger.com.evil.com/", present={"#signInName"})
    attach(api, page)

    async def flow():
        await api.init()
        await api.sign_in_routine()

    with pytest.raises(KrogerAuthError, match="unexpected host"):
        asyncio.run(flow())
    assert page.filled == {}


def test_missing_credentials_raise_clear_error():
    api = make_api()
    page = FakePage(redirect=lambda url: "https://login.kroger.com/b2c", present={"#signInName"})
    attach(api, page)

    async def flow():
        await api.init()
        await api.sign_in_routine()

    with pytest.raises(KrogerAuthError, match="kroger login"):
        asyncio.run(flow())


def test_challenge_blocks_headless_sign_in_without_switching_to_headed(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "e@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "pw")
    api = make_api()
    page = FakePage(redirect=lambda url: "https://login.kroger.com/b2c", present={"#signInName"},
                    on_submit=lambda p: None)  # stays on login host (MFA / bot challenge)
    attach(api, page)
    inits = []
    orig = api.init

    async def counting_init(headless=None):
        inits.append(headless)
        await orig(headless)

    api.init = counting_init

    with pytest.raises(KrogerAuthError, match="MFA/bot challenge"):
        asyncio.run(api._get_account_info())
    assert inits == [None]  # no silent retry in headed mode
    assert page.closed


def test_with_session_always_cleans_up():
    api = make_api()
    page = FakePage(redirect=lambda url: "https://www.kroger.com/account/update", html=PROFILE_HTML)
    page.evaluate_result = "not json"
    context = attach(api, page)
    del api._read_profile  # the real profile read fails: not JSON
    with pytest.raises(KrogerAPIError):
        asyncio.run(api._get_account_info())
    assert page.closed and context.closed
    assert api.page is None and api.context is None


def test_get_page_json_prefers_inner_text_then_falls_back():
    api = make_api()
    page = FakePage(redirect=lambda u: u, html="<pre>{&quot;a&quot;: 1}</pre>")
    attach(api, page)
    api.page = page
    page.evaluate_result = '{"b": 2}'
    assert asyncio.run(api._get_page_json()) == {"b": 2}
    page.evaluate_result = RuntimeError("no body")
    assert asyncio.run(api._get_page_json()) == {"a": 1}


# ---------------------------------------------------------- login/session mgmt


def test_login_without_display_raises(monkeypatch):
    monkeypatch.setattr(cfg.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(KrogerAuthError, match="--import-state"):
        make_api().login()


def test_import_status_logout(tmp_path):
    api = make_api()
    status = api.session_status()
    assert status["has_session"] is False and status["storage_state_exists"] is False

    src = tmp_path / "exported.json"
    src.write_text(json.dumps({"cookies": [
        {"name": "a", "value": "1", "domain": ".kroger.com", "path": "/", "expires": time.time() + 7200},
        {"name": "b", "value": "2", "domain": "www.kroger.com", "path": "/", "expires": -1},
        {"name": "c", "value": "3", "domain": ".ralphs.com", "path": "/", "expires": -1},
    ], "origins": []}))
    api.cache.set(("kroger.com", "default", "get_account_info"), {"x": 1})
    result = api.import_storage_state(src)
    assert result["cookies"] == 2 and result["ok"]
    target = cfg.storage_state_file()
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert api.cache.get(("kroger.com", "default", "get_account_info")) is MISSING

    status = api.session_status()
    assert status["has_session"] and status["cookies"] == 2 and status["live_cookies"] == 2
    assert status["earliest_expiry"] is not None

    cfg.ensure_private_dir(cfg.browser_profile_dir())
    (cfg.browser_profile_dir() / "Cookies").write_text("x")
    out = api.logout()
    assert out["ok"] and len(out["removed"]) == 2
    assert not target.exists() and not cfg.browser_profile_dir().exists()


@pytest.mark.parametrize("payload,match", [
    ("not json", "Could not read"),
    ('{"origins": []}', "no 'cookies' list"),
    ('{"cookies": [{"name": "x", "domain": ".ralphs.com"}]}', "no cookies for kroger.com"),
])
def test_import_rejects_bad_state(tmp_path, payload, match):
    src = tmp_path / "bad.json"
    src.write_text(payload)
    with pytest.raises(KrogerAuthError, match=match):
        make_api().import_storage_state(src)
    assert not cfg.storage_state_file().exists()


# ------------------------------------------------------------------- coupons

COUPONS_URL = "https://www.kroger.com/cl/coupons/"
COUPON_API = "https://www.kroger.com/cl/api/coupons?count=500"
CLIP_API = "https://www.kroger.com/cl/api/coupons/clip"


def test_legacy_class_loop_is_gone():
    src = open(api_mod.__file__).read()
    assert "getElementsByClassName" not in src
    assert not hasattr(KrogerAPI, "CLIP_JS")


def test_capture_filters_and_reads_coupon_json():
    capture = api_mod.CouponCapture("kroger.com")

    async def flow():
        capture.on_response(FakeResponse(COUPON_API, {"data": {"coupons": [{"id": "1", "title": "Save $1"}]}}))
        capture.on_response(FakeResponse("https://evil.com/coupons", {"coupons": [{"id": "x", "title": "x"}]}))
        capture.on_response(FakeResponse("https://www.kroger.com/cl/api/coupons", "<html>", content_type="text/html"))
        other = {"coupons": [{"id": "p", "title": "p"}]}
        capture.on_response(FakeResponse("https://www.kroger.com/api/profile", other))
        capture.on_response(FakeResponse("https://www.kroger.com/cl/api/coupons/broken", ValueError("bad json")))
        capture.cash_back_context = True
        offers = {"offers": [{"id": "c", "title": "c"}]}
        capture.on_response(FakeResponse("https://www.kroger.com/cl/api/offers", offers))
        capture.on_response(object())  # garbage never raises out of a listener
        await capture.drain()

    asyncio.run(flow())
    assert [c.coupon_id for c in capture.catalog(cash_back=False).coupons] == ["1"]
    cash = capture.catalog(cash_back=True).coupons
    assert [c.coupon_id for c in cash] == ["c"] and cash[0].offer_type == "cash_back"
    assert {c.coupon_id for c in capture.catalog().coupons} == {"1", "c"}


def clip_call(capture, url, body, *, status=200, content_type="application/json", headers=None, redirected=False):
    request = FakeRequest(url, "POST", body, headers or {"content-type": "application/json"})
    if redirected:
        request.redirected_from = FakeRequest(url, "POST", body)
    capture.on_request(request)
    capture.on_response(FakeResponse(url, {}, status=status, content_type=content_type, request=request))


def test_capture_learns_replayable_clip_endpoint():
    capture = api_mod.CouponCapture("kroger.com")
    headers = {"content-type": "application/json", "x-csrf-token": "t", "cookie": "secret", "User-Agent": "ua"}
    capture.on_request(FakeRequest("https://www.kroger.com/cl/api/coupons/unclip", "POST", '{"id":"A1"}'))
    capture.on_request(FakeRequest(COUPON_API, "GET"))
    capture.on_request(FakeRequest("https://evil.com/clip", "POST", '{"id":"A1"}'))
    clip_call(capture, CLIP_API, '{"couponId":"A1","qty":1,"other":"A10"}', headers=headers)
    assert len(capture.clip_requests) == 1
    assert capture.learn_endpoint("ZZ", "coupon") is None
    endpoint = capture.learn_endpoint("A1", "coupon")
    request = endpoint.request_for("B2")
    assert request["body"] == '{"couponId":"B2","qty":1,"other":"A10"}'
    assert request["headers"] == {"content-type": "application/json", "x-csrf-token": "t"}
    assert request["url"] == CLIP_API and request["method"] == "POST"

    capture.on_request(FakeRequest("https://www.kroger.com/cl/api/coupons/A1/clip", "PUT"))
    path_endpoint = api_mod.ClipEndpoint.locate(capture.clip_requests[-1], "A1", "kroger.com")
    assert path_endpoint.request_for("B/2")["url"] == "https://www.kroger.com/cl/api/coupons/B%2F2/clip"


@pytest.mark.parametrize("url,kwargs", [
    (CLIP_API, {"status": 204, "content_type": ""}),  # no JSON body
    (CLIP_API, {"status": 302, "content_type": "text/html"}),  # redirect to sign-in
    (CLIP_API, {"status": 200, "content_type": "text/html", "redirected": True}),  # sign-in page after redirect
    (CLIP_API, {"status": 200, "content_type": "text/html"}),  # non-JSON 200
    (CLIP_API, {"status": 403}),
    ("https://www.kroger.com/analytics/coupon-clip", {"status": 200}),  # analytics beacon
    ("https://www.kroger.com/cl/api/track/clip", {"status": 200}),
    ("https://beacon.kroger.com/events/clip", {"status": 200}),
    ("https://kroger.com.evil.com/cl/api/coupons/clip", {"status": 200}),  # foreign host
])
def test_capture_never_learns_unverified_or_foreign_clip_calls(url, kwargs):
    capture = api_mod.CouponCapture("kroger.com")
    clip_call(capture, url, '{"couponId":"A1"}', **kwargs)
    assert capture.learn_endpoint("A1", "coupon") is None and capture.endpoints == {}


def test_capture_learn_rejects_foreign_host_even_if_recorded():
    capture = api_mod.CouponCapture("kroger.com")
    capture.clip_responses.append({"url": "https://evil.com/clip", "method": "POST", "status": 200,
                                   "content_type": "application/json", "redirected": False, "headers": {},
                                   "body": '{"couponId":"A1"}'})
    assert capture.learn_endpoint("A1", "coupon") is None
    clip_call(capture, "https://api.kroger.com/v1/coupons/clip", '{"couponId":"A1"}')
    assert capture.learn_endpoint("A1", "coupon").url == "https://api.kroger.com/v1/coupons/clip"


JSON = "application/json; charset=utf-8"


def test_fetch_succeeded():
    ok = {"ok": True, "status": 200, "redirected": False, "contentType": JSON, "data": {"success": True}}
    assert api_mod.fetch_succeeded(ok)
    assert api_mod.fetch_succeeded({**ok, "status": 201, "data": {"coupon": {"id": "1", "isClipped": True}}})
    assert not api_mod.fetch_succeeded({**ok, "status": 204, "data": None})  # nothing to inspect
    assert not api_mod.fetch_succeeded({**ok, "ok": False, "status": 409})
    assert not api_mod.fetch_succeeded({**ok, "data": {"success": False}})
    assert not api_mod.fetch_succeeded({**ok, "data": {"errors": ["limit"]}})
    assert not api_mod.fetch_succeeded({**ok, "data": {"status": "FAILED"}})
    assert not api_mod.fetch_succeeded({**ok, "data": {"data": {"error": "limit reached"}}})
    # Redirected to the HTML sign-in page: the browser reports 200 but this is not a clip.
    assert not api_mod.fetch_succeeded({**ok, "redirected": True, "contentType": "text/html", "data": None})
    assert not api_mod.fetch_succeeded({**ok, "redirected": True})
    assert not api_mod.fetch_succeeded({**ok, "contentType": "text/html"})  # non-JSON 200
    assert not api_mod.fetch_succeeded({**ok, "redirected": None})  # old/unknown shape
    assert not api_mod.fetch_succeeded({"ok": True, "status": 200, "data": {"success": True}})
    assert not api_mod.fetch_succeeded(None)


def test_payload_verdict():
    verdict = api_mod.payload_verdict
    assert verdict({"success": True}, "A1") == "confirmed"
    assert verdict({"data": {"coupons": [{"id": "A1", "title": "x", "isClipped": True}]}}, "A1") == "confirmed"
    assert verdict({"couponId": "A1", "status": "clipped"}, "A1") == "confirmed"
    assert verdict({"coupons": [{"id": "A1", "title": "x", "isClipped": False}]}, "A1") == "failed"
    assert verdict({"success": False}, "A1") == "failed"  # explicit rejection, even with HTTP 200
    assert verdict({"couponId": "B2", "success": True}, "A1") == "failed"  # a different coupon
    assert verdict({"success": True, "couponId": "A1", "isClipped": False}, "A1") == "failed"
    assert verdict({"success": True, "coupon": {"id": "B2", "isClipped": True}}, "A1") == "failed"
    assert verdict({"success": True, "data": {"offer": {"id": "A1", "clipped": False}}}, "A1") == "failed"
    assert verdict({"coupons": [{"id": "B2", "title": "x", "isClipped": True}]}, "A1") == "failed"
    assert verdict({"id": "request-7", "success": True}, "A1") == "confirmed"  # bare "id" is not a coupon id
    assert verdict({"message": "ok"}, "A1") == verdict(None, "A1") == "unknown"


def test_fetch_clip_js_reports_redirect_and_content_type():
    js = api_mod.FETCH_CLIP_JS
    assert "redirect: 'manual'" in js and "opaqueredirect" in js  # redirects are never followed
    assert "redirected," in js and "contentType" in js and "status: resp.status" in js


def coupons_page(on_goto=None, evaluate_handler=None):
    return FakePage(redirect=lambda url: COUPONS_URL if "/signin" in url else url, html="Coupons",
                    on_goto=on_goto, evaluate_handler=evaluate_handler)


def test_fetch_coupons_from_intercepted_xhr():
    api = make_api()
    payload = {"data": {"clippedCount": 5, "coupons": [{"id": "1", "title": "Save $1 on Milk"},
                                                       {"id": "2", "title": "4X Fuel Points"}]}}
    cash_payload = {"cashBack": [{"offerId": "cb", "title": "$1 Cash Back on Bread"}]}

    def on_goto(page, url):
        if "tab=cashback" in url:
            page.emit("response", FakeResponse("https://www.kroger.com/cl/api/cashback", cash_payload))
        else:
            page.emit("response", FakeResponse(COUPON_API, payload))

    def evaluate(script, arg):
        raise AssertionError("DOM fallback must not run when the API responded")

    page = coupons_page(on_goto, evaluate)
    attach(api, page)
    catalog = asyncio.run(api._fetch_coupons(False))
    assert [c.coupon_id for c in catalog.coupons] == ["1", "2"] and catalog.clipped_count == 5
    assert page.visited[0].endswith("redirectUrl=/cl/coupons/")
    assert page.closed

    page = coupons_page(on_goto, evaluate)
    attach(api, page)
    catalog = asyncio.run(api._fetch_coupons(True))
    assert {c.coupon_id: c.offer_type for c in catalog.coupons}["cb"] == "cash_back"


def test_fetch_coupons_dom_fallback_is_read_only():
    api = make_api()
    rows = [{"id": "d1", "title": "Save $1.00", "description": "on Oat Milk", "buttonText": "Clip"},
            {"id": "d2", "title": "FREE Cookie", "buttonText": "Unclip"}]

    def evaluate(script, arg):
        assert script == api_mod.DOM_EXTRACT_JS, "only the read-only extractor may run"
        assert arg == {"cashBack": False}
        return rows

    page = coupons_page(evaluate_handler=evaluate)
    attach(api, page)
    catalog = asyncio.run(api._fetch_coupons(False))
    assert [(c.coupon_id, c.source, c.is_clipped) for c in catalog.coupons] == [
        ("d1", "dom", False), ("d2", "dom", True)]
    assert "End" in page.keyboard.pressed


def test_fetch_coupons_empty_raises():
    api = make_api()
    attach(api, coupons_page(evaluate_handler=lambda s, a: []))
    with pytest.raises(KrogerAPIError, match="No coupons found"):
        asyncio.run(api._fetch_coupons(False))


def test_fetch_coupons_memoized_fresh_and_no_cache():
    api = make_api()
    calls = []

    async def fake_fetch(include_cashback):
        calls.append(include_cashback)
        return CouponCatalog([Coupon("1", f"Milk {len(calls)}")])

    api._fetch_coupons = fake_fetch
    assert api.fetch_coupons().coupons[0].title == "Milk 1"
    assert api.fetch_coupons().coupons[0].title == "Milk 1"  # cached
    assert api.fetch_coupons(True).coupons[0].title == "Milk 2"  # separate key
    assert api.fetch_coupons(fresh=True).coupons[0].title == "Milk 3"
    api.invalidate_coupon_cache()
    assert api.fetch_coupons().coupons[0].title == "Milk 4"
    api.no_cache = True
    assert api.fetch_coupons().coupons[0].title == "Milk 5"
    assert calls == [False, True, False, False, False]


def plan_for(*coupons, **kwargs):
    return select_coupons(CouponCatalog(list(coupons)), diet_config=DietConfig(profile="none"), **kwargs)


def test_dry_run_never_opens_browser():
    api = make_api()

    async def boom(headless=None):
        raise AssertionError("dry run must not launch a browser")

    api.init = boom
    plan = plan_for(Coupon("1", "Milk"), Coupon("2", "Bread", is_clipped=True))
    result = api.clip_selected_coupons(plan, dry_run=True)
    assert result["ok"] and result["dry_run"] and result["clipped"] == 0 and result["selected"] == 1
    assert result["already_clipped"] == 1 and result["planned_coupons"][0]["coupon_id"] == "1"
    assert result["remaining_slots"] == 149 and result["remaining_slots_after"] == 148


class CouponSite:
    """Simulated coupon page: clip buttons, network traffic and an optional replayable endpoint."""

    def __init__(self, page_ids, *, clipped=(), broken=(), http_status=200, fetch_status=200, lazy=(),
                 fetch_redirected=False, fetch_content_type=JSON, fetch_data=None, fake_clip=(), listing=True,
                 click_data=None, click_body=None):
        self.present = set(page_ids)
        self.lazy = set(lazy)  # appear after scrolling
        self.clipped = set(clipped)
        self.broken = set(broken)  # click does nothing
        self.http_status = http_status
        self.fetch_status = fetch_status
        self.fetch_redirected = fetch_redirected
        self.fetch_content_type = fetch_content_type
        self.fetch_data = fetch_data  # callable(ok) -> body; default {"success": ok}
        self.fake_clip = set(fake_clip)  # API says success but the coupon never gets clipped
        self.listing = listing  # emit a coupon listing payload on every navigation
        self.click_data = click_data  # callable(id) -> clip response body for a DOM click (default {})
        self.click_body = click_body  # callable(id) -> request body sent by a DOM click
        self.fetches = []
        self.clicks = []
        self.page = None

    def on_goto(self, page, url):
        if self.listing:
            coupons = [{"id": i, "title": i, "isClipped": i in self.clipped} for i in sorted(self.present)]
            page.emit("response", FakeResponse(COUPON_API, {"coupons": coupons}))

    def evaluate(self, script, arg):
        if script == api_mod.DOM_CLIP_JS:
            if arg not in self.present:
                return {"status": "not_found"}
            if arg in self.clipped:
                return {"status": "already"}
            self.clicks.append(arg)
            if arg not in self.broken or self.click_data:  # broken + click_data: answered, card unchanged
                body = self.click_body(arg) if self.click_body else f'{{"couponId":"{arg}"}}'
                request = FakeRequest(CLIP_API, "POST", body, {"content-type": "application/json"})
                self.page.emit("request", request)
                data = self.click_data(arg) if self.click_data else {}
                self.page.emit("response", FakeResponse(CLIP_API, data, status=self.http_status, request=request))
            if arg not in self.broken and self.http_status < 400:
                self.clipped.add(arg)
            return {"status": "clicked"}
        if script == api_mod.DOM_STATE_JS:
            return {"found": arg in self.present, "clipped": arg in self.clipped}
        if script == api_mod.FETCH_CLIP_JS:
            self.fetches.append(arg)
            ok = 200 <= self.fetch_status < 300
            cid = json.loads(arg["body"])["couponId"]
            real = ok and not self.fetch_redirected and "json" in self.fetch_content_type
            if real and cid not in self.fake_clip:
                self.clipped.add(cid)
            data = self.fetch_data(ok) if self.fetch_data else {"success": ok}
            if "json" not in self.fetch_content_type:
                data = None
            return {"ok": ok, "status": self.fetch_status, "redirected": self.fetch_redirected,
                    "contentType": self.fetch_content_type, "data": data}
        raise AssertionError(f"unexpected script {script[:40]}")

    def press(self):
        self.present |= self.lazy


def site_api(site):
    api = make_api()
    page = coupons_page(on_goto=site.on_goto, evaluate_handler=site.evaluate)
    site.page = page
    original_press = page.keyboard.press

    async def press(key):
        await original_press(key)
        if key == "End":
            site.press()

    page.keyboard.press = press
    attach(api, page)
    api.cache.set((*api.cache_key(), "_coupon_snapshot", False), {"coupons": []})
    return api, page


def test_clip_verifies_dom_then_replays_learned_endpoint():
    site = CouponSite(["A1", "B2", "C3"], lazy=["D4"])
    api, page = site_api(site)
    plan = plan_for(Coupon("A1", "4X Fuel Points", offer_type="fuel_points"), Coupon("B2", "Milk"),
                    Coupon("D4", "Bread"))
    result = api.clip_selected_coupons(plan)
    assert result["ok"] and result["clipped"] == 3 and result["failed"] == 0
    methods = {c["coupon_id"]: c["method"] for c in result["clipped_coupons"]}
    assert methods == {"A1": "dom", "B2": "api", "D4": "api"}
    assert {c["coupon_id"]: c.get("verified") for c in result["clipped_coupons"]} == {
        "A1": None, "B2": "reload", "D4": "response"}  # lazy D4 isn't in the reload listing
    assert page.visited[-1].endswith(api_mod.COUPONS_PATH)  # one verification reload
    assert site.clicks == ["A1"]
    assert sorted(f["body"] for f in site.fetches) == ['{"couponId":"B2"}', '{"couponId":"D4"}']
    assert api.cache.get((*api.cache_key(), "_coupon_snapshot", False)) is MISSING  # invalidated
    assert page.closed


def test_clip_failures_already_clipped_and_fallbacks():
    site = CouponSite(["A1", "B2", "C3", "E5"], clipped=["C3"], broken=["E5"], fetch_status=500, lazy=["L6"])
    api, _ = site_api(site)
    plan = plan_for(Coupon("A1", "1 One"), Coupon("B2", "2 Two"), Coupon("C3", "3 Three"), Coupon("E5", "4 Five"),
                    Coupon("Z9", "5 Missing"), Coupon("L6", "6 Lazy"))
    result = api.clip_selected_coupons(plan)
    assert result["ok"] is False
    assert sorted(c["coupon_id"] for c in result["clipped_coupons"]) == ["A1", "B2", "L6"]
    assert [c["coupon_id"] for c in result["already_clipped_coupons"]] == ["C3"]
    assert result["already_clipped"] == 1
    failed = {c["coupon_id"]: c["error"] for c in result["failed_coupons"]}
    assert set(failed) == {"E5", "Z9"}
    assert "API clip returned 500" in failed["E5"] and "clip not confirmed" in failed["E5"]
    assert "not found" in failed["Z9"]
    # B2 fell back from the failing replayed API call to a verified DOM click.
    assert "B2" in site.clicks and site.fetches


def test_clip_http_error_is_not_counted_as_clipped():
    site = CouponSite(["A1"], http_status=403)
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One")))
    assert result["clipped"] == 0 and result["failed"] == 1
    assert "HTTP 403" in result["failed_coupons"][0]["error"]


def test_clip_cash_back_navigates_to_cash_back_page():
    site = CouponSite(["A1", "CB"])
    api, page = site_api(site)
    plan = plan_for(Coupon("CB", "$1 Cash Back", offer_type="cash_back"), Coupon("A1", "One"),
                    include_cashback=True)
    result = api.clip_selected_coupons(plan)
    assert result["clipped"] == 2
    assert page.visited[-1].endswith(api_mod.CASHBACK_PATH)
    assert site.clicks == ["A1", "CB"]  # coupons first, then the Cash Back page; endpoints kept per kind


def test_clip_redirected_html_200_is_failure_then_dom_fallback():
    site = CouponSite(["A1", "B2"], fetch_redirected=True, fetch_content_type="text/html")
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    # B2's replay landed on the HTML sign-in page; it is not counted as an API clip.
    assert {c["coupon_id"]: c["method"] for c in result["clipped_coupons"]} == {"A1": "dom", "B2": "dom"}
    assert site.fetches and site.clicks == ["A1", "B2"]


def test_clip_redirected_200_fails_when_dom_fallback_cannot_clip():
    site = CouponSite(["A1", "B2"], broken=["B2"], fetch_redirected=True, fetch_content_type="text/html")
    api, _ = site_api(site)
    api.verify_timeout_ms = api.poll_ms
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert result["clipped"] == 1 and result["failed"] == 1 and result["ok"] is False
    error = result["failed_coupons"][0]["error"]
    assert "API clip returned 200 (redirected)" in error and "clip not confirmed" in error


def test_clip_non_json_200_is_failure():
    site = CouponSite(["A1", "B2"], broken=["B2"], fetch_content_type="text/plain")
    api, _ = site_api(site)
    api.verify_timeout_ms = api.poll_ms
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert [c["coupon_id"] for c in result["failed_coupons"]] == ["B2"]
    assert "(not JSON)" in result["failed_coupons"][0]["error"]


def test_api_clip_not_shown_clipped_after_reload_moves_to_failed():
    site = CouponSite(["A1", "B2", "C3"], fake_clip=["C3"])
    api, page = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two"), Coupon("C3", "Three")))
    assert sorted(c["coupon_id"] for c in result["clipped_coupons"]) == ["A1", "B2"]
    assert [c["coupon_id"] for c in result["failed_coupons"]] == ["C3"]
    assert result["failed_coupons"][0]["error"] == "API clip shown as not clipped after reload"
    assert result["ok"] is False


def test_api_clip_unlisted_after_reload_needs_confirming_payload():
    # No listing on reload and no cards: fall back to the clip response body.
    site = CouponSite(["A1", "B2"], listing=False)
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert {c["coupon_id"]: c.get("verified") for c in result["clipped_coupons"]} == {"A1": None, "B2": "response"}

    site = CouponSite(["A1", "B2"], listing=False, fetch_data=lambda ok: {"message": "done"})
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert [c["coupon_id"] for c in result["clipped_coupons"]] == ["A1"]
    assert [c["coupon_id"] for c in result["failed_coupons"]] == ["B2"]
    assert result["failed_coupons"][0]["error"] == "API clip not confirmed after reload"


def test_analytics_beacon_is_ignored_while_clipping():
    site = CouponSite(["A1", "B2"])
    api, page = site_api(site)
    original = site.evaluate

    def evaluate(script, arg):
        if script == api_mod.DOM_CLIP_JS and arg == "A1":
            beacon = FakeRequest("https://www.kroger.com/analytics/clip-event", "POST", '{"couponId":"A1"}')
            page.emit("request", beacon)
            page.emit("response", FakeResponse(beacon.url, {}, request=beacon))
        return original(script, arg)

    site.evaluate = evaluate
    page.evaluate_handler = evaluate
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert result["clipped"] == 2
    assert [f["url"] for f in site.fetches] == [CLIP_API]  # replayed the real clip API, never the beacon


# ------------------------------------------------------------------ survey link

RECEIPT_HTML = ("<html>My Purchases <div>Entry ID: 1234-5678-9012-3456-7890-12 Date: 12/05/26 Time: 9:05am</div>"
                "</html>")


def survey_page(html, present=(".PurchaseCard-top-view-details-button",)):
    return FakePage(redirect=lambda url: "https://www.kroger.com/mypurchases", html=html, present=present)


def test_latest_survey_link_reads_receipt_without_submitting():
    api = make_api()
    page = survey_page(RECEIPT_HTML)
    attach(api, page)
    info = asyncio.run(api._get_latest_survey_link())
    assert info["entry_id"] == "1234-5678-9012-3456-7890-12" and info["receipt_date"] == "2026-12-05"
    assert "InputHour=09" in info["survey_url"] and "InputMeridian=AM" in info["survey_url"]
    assert page.visited == ["https://www.kroger.com/signin?redirectUrl=/mypurchases"]  # never visits the survey
    assert page.evaluations == [] and page.filled == {}  # no JS injection, no form filling
    assert page.closed


def test_latest_survey_link_errors_are_clean():
    api = make_api()
    attach(api, survey_page("<html>My Purchases, no receipt text</html>"))
    with pytest.raises(KrogerAPIError, match="Entry ID"):
        asyncio.run(api._get_latest_survey_link())
    api = make_api()
    attach(api, survey_page(RECEIPT_HTML, present=()))
    with pytest.raises(KrogerAPIError, match="latest purchase"):
        asyncio.run(api._get_latest_survey_link())


def test_survey_automation_removed():
    assert not hasattr(KrogerAPI, "complete_survey") and not hasattr(KrogerAPI, "_complete_survey")


def test_cached_coupons_reads_cache_only(monkeypatch):
    api = make_api()
    monkeypatch.setattr(KrogerAPI, "_fetch_coupons", lambda self, flag: pytest.fail("must not open the browser"))
    assert api.cached_coupons() is None
    snapshot = CouponCatalog([Coupon("1", "Milk"), Coupon("2", "Granola", offer_type="cash_back")]).to_dict()
    api.cache.set((*api.cache_key(), "last_coupon_catalog", True), {"fetched_at": 1000.0, "catalog": snapshot})
    api.cache.set((*api.cache_key(), "last_coupon_catalog", False), {"fetched_at": 900.0, "catalog": {}})
    # A Cash Back-inclusive snapshot also serves a plain request (the planner filters Cash Back itself).
    catalog, fetched = api.cached_coupons(False)
    assert [c.coupon_id for c in catalog.coupons] == ["1", "2"] and fetched == 1000.0
    assert [c.coupon_id for c in api.cached_coupons(True)[0].coupons] == ["1", "2"]
    api.no_cache = True
    assert api.cached_coupons() is None


# ------------------------------------------------------------- audit fixes


def signed_in_page():
    return FakePage(redirect=lambda url: "https://www.kroger.com/account/update", html=PROFILE_HTML)


def run_session(api):
    async def flow():
        await api.init()
        return await api.sign_in_routine()

    return asyncio.run(flow())


def as_account(api, email):
    async def profile():
        return {"userId": email, "emailAddress": email}

    api._read_profile = profile


def test_session_is_bound_to_verified_account_and_fails_closed_on_switch(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "a@example.com")
    api = make_api()
    attach(api, signed_in_page())
    as_account(api, "a@example.com")
    assert run_session(api) is True
    key_a = api.cache_key()
    assert key_a == ("kroger.com", api_mod.account_key_for("a@example.com")) and api.bound_account() == key_a[1]

    monkeypatch.setenv("KROGER_EMAIL", "b@example.com")  # switched account, same store, same browser profile
    api = make_api()
    attach(api, signed_in_page())
    as_account(api, "a@example.com")
    state_before = cfg.storage_state_file().read_text()
    with pytest.raises(KrogerAuthError, match="different account"):
        run_session(api)
    assert api.cache_key()[1] != key_a[1] and api.bound_account() == key_a[1]  # binding untouched
    assert cfg.storage_state_file().read_text() == state_before  # nothing exported for the wrong account


def test_browser_only_identity_binds_then_import_and_logout_reset(monkeypatch, tmp_path):
    api = make_api()
    assert api.cache_key() == ("kroger.com", "default") and api.expected_account() is None
    attach(api, signed_in_page())
    as_account(api, "solo@example.com")
    run_session(api)
    assert api.cache_key()[1] == api_mod.account_key_for("solo@example.com")
    assert "solo" not in cfg.identity_file().read_text()  # only a hash is stored
    assert api.session_status()["identity_verified"] is True

    as_account(api, "intruder@example.com")  # another account appears in the browser-only session
    with pytest.raises(KrogerAuthError, match="different account"):
        run_session(api)

    src = tmp_path / "state.json"
    src.write_text(json.dumps({"cookies": [{"name": "a", "value": "1", "domain": ".kroger.com", "path": "/"}]}))
    assert api.import_storage_state(src)["identity_verified"] is False
    assert api.bound_account() is None  # the imported session is verified again on first use
    run_session(api)
    assert api.bound_account() == api_mod.account_key_for("intruder@example.com")
    api.logout()
    assert api.bound_account() is None and not cfg.identity_file().exists()


def test_profile_without_identity_fails_closed():
    api = make_api()
    attach(api, signed_in_page())

    async def anonymous():
        return {"userId": ""}

    api._read_profile = anonymous
    with pytest.raises(KrogerAuthError, match="could not be confirmed"):
        run_session(api)


def test_sessions_are_per_store(monkeypatch):
    kroger, ralphs = make_api(), KrogerAPI(make_cli(domain="ralphs.com"))
    assert kroger.browser_options["user_data_dir"] != ralphs.browser_options["user_data_dir"]
    assert cfg.storage_state_file("kroger.com") != cfg.storage_state_file("ralphs.com")


class PlaywrightLikeTimeout(Exception):
    pass


PlaywrightLikeTimeout.__module__ = "playwright._impl._errors"


def test_credential_fill_timeout_never_echoes_the_password(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "shopper@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "S3cret!pw")

    class SlowFormPage(FakePage):
        async def fill(self, selector, value):
            raise PlaywrightLikeTimeout(f'Timeout 30000ms exceeded.\nCall log:\n  - fill("{value}") on {selector}')

    api = make_api()
    attach(api, SlowFormPage(redirect=lambda url: "https://login.kroger.com/b2c", present={"#signInName"}))
    with pytest.raises(KrogerAuthError) as info:
        asyncio.run(api._get_account_info())
    message = str(info.value)
    assert "S3cret" not in message and "shopper@" not in message and "Call log" not in message
    assert "#signInName" in message and "PlaywrightLikeTimeout" in message  # still diagnosable


def test_browser_errors_are_sanitized(monkeypatch):
    monkeypatch.setenv("KROGER_EMAIL", "shopper@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "S3cret!pw")

    class LeakyPage(FakePage):
        async def goto(self, url, **kwargs):
            raise PlaywrightLikeTimeout("net::ERR_TIMED_OUT for S3cret%21pw\nCall log:\n  - password S3cret!pw")

    api = make_api()
    attach(api, LeakyPage(redirect=lambda u: u))
    with pytest.raises(KrogerAuthError) as info:
        asyncio.run(api._get_points_balance())
    assert str(info.value) == "Browser error during sign-in: net::ERR_TIMED_OUT for ***"


def test_rejected_clip_with_unchanged_card_is_not_counted_or_learned():
    site = CouponSite(["A1", "B2"], broken=["A1", "B2"], click_data=lambda cid: {"success": False})
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert result["clipped"] == 0 and result["failed"] == 2 and not result["ok"]
    assert result["failed_coupons"][0]["error"] == "clip rejected by Kroger (HTTP 200)"
    assert site.fetches == [] and site.clicks == ["A1", "B2"]  # nothing learned, nothing replayed


def test_clip_response_naming_another_coupon_is_rejected_but_matching_body_is_evidence():
    site = CouponSite(["A1"], broken=["A1"], click_data=lambda cid: {"couponId": "ZZ", "isClipped": True})
    api, _ = site_api(site)
    assert api.clip_selected_coupons(plan_for(Coupon("A1", "One")))["failed"] == 1

    site = CouponSite(["A1", "B2"], broken=["A1"], click_data=lambda cid: {"couponId": cid, "isClipped": True})
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert result["clipped"] == 2 and [f["body"] for f in site.fetches] == ['{"couponId":"B2"}']


def test_replay_only_rewrites_validated_id_fields():
    def locate(url, body, cid="1"):
        return api_mod.ClipEndpoint.locate({"url": url, "method": "POST", "headers": {}, "body": body}, cid,
                                           "kroger.com")

    endpoint = locate(CLIP_API, '{"couponId":"1","qty":1,"storeId":12,"items":[{"offerId":1,"count":1}]}')
    assert json.loads(endpoint.request_for("2")["body"]) == {
        "couponId": "2", "qty": 1, "storeId": 12, "items": [{"offerId": 2, "count": 1}]}  # int stays int
    form = locate(CLIP_API, "coupon_id=1&qty=1&note=x")
    assert form.request_for("2 3")["body"] == "coupon_id=2+3&qty=1&note=x"
    query = locate("https://www.kroger.com/cl/api/clip?couponId=1&qty=1", None)
    assert query.request_for("9")["url"] == "https://www.kroger.com/cl/api/clip?couponId=9&qty=1"
    ids_list = locate(CLIP_API, '{"couponIds":["1"],"qty":1}')
    assert ids_list.request_for("7")["body"] == '{"couponIds":["7"],"qty":1}'
    nested = locate(CLIP_API, '{"couponId":"1","store":{"id":"1","number":1}}')
    assert json.loads(nested.request_for("2")["body"]) == {"couponId": "2", "store": {"id": "1", "number": 1}}
    assert locate(CLIP_API, '{"couponIds":["1","3"]}') is None
    assert locate(CLIP_API, "couponId=1&couponId=3") is None
    assert locate(CLIP_API + "?offerId=3", '{"couponId":"1"}') is None
    store_url = "https://www.kroger.com/store/1/clip"
    assert locate(store_url, '{"couponId":"1"}').request_for("2")["url"] == store_url
    # Unrelated fields are preserved; ambiguous or untrusted templates are never learned.
    assert json.loads(locate(CLIP_API, '{"couponId":"1","ref":"1"}').request_for("2")["body"])["ref"] == "1"
    assert locate("https://www.kroger.com/c/1/clip/1", None) is None  # two path segments
    assert locate(CLIP_API, "clip 1 please") is None  # unstructured body
    assert locate(CLIP_API, '{"qty":1}') is None  # no id field at all
    assert locate("http://www.kroger.com/cl/api/coupons/1/clip", None) is None  # not HTTPS
    assert locate("https://kroger.com.evil.com/cl/api/coupons/1/clip", None) is None


def test_ambiguous_clip_request_falls_back_to_dom_clicks():
    site = CouponSite(["A1", "B2"], click_body=lambda cid: f"clip {cid} now")
    api, _ = site_api(site)
    result = api.clip_selected_coupons(plan_for(Coupon("A1", "One"), Coupon("B2", "Two")))
    assert result["clipped"] == 2 and site.fetches == [] and site.clicks == ["A1", "B2"]


def test_cash_back_offers_arriving_during_navigation_are_labelled():
    def on_goto(page, url):
        if url.endswith(api_mod.COUPONS_PATH) or "/signin" in url:
            page.emit("response", FakeResponse(COUPON_API, {"coupons": [{"id": "c1", "title": "Save $1 on Milk"}]}))
        if url.endswith(api_mod.CASHBACK_PATH):  # generic offers URL, answered before goto() returns
            page.emit("response", FakeResponse("https://www.kroger.com/api/offers",
                                               {"offers": [{"id": "o1", "title": "$2 back on Bread"}]}))

    api = make_api()
    attach(api, coupons_page(on_goto=on_goto))
    catalog = asyncio.run(api._fetch_coupons(True))
    types = {c.coupon_id: c.offer_type for c in catalog.coupons}
    assert types["o1"] == "cash_back" and types["c1"] != "cash_back"


def test_last_catalog_outlives_live_cache_with_original_fetch_time():
    now = [1_000_000.0]
    api = make_api()
    api.cache.clock = lambda: now[0]

    async def fake_fetch(include_cashback):
        return CouponCatalog([Coupon("1", "Milk")])

    api._fetch_coupons = fake_fetch
    api.fetch_coupons()
    fetched = api.cached_coupons()[1]
    now[0] += 3600  # the 15-minute live snapshot has expired
    assert api.cache.get((*api.cache_key(), "_coupon_snapshot", False)) is MISSING
    catalog, still = api.cached_coupons()
    assert [c.coupon_id for c in catalog.coupons] == ["1"] and still == fetched


def test_survey_waits_for_all_receipt_fields():
    class RenderingPage(FakePage):
        frames = ["My Purchases <div>Entry ID: 1234-5678-9012-3456-7890-12</div>",
                  "My Purchases <div>Entry ID: 1234-5678-9012-3456-7890-12 Date: 12/05/26</div>", RECEIPT_HTML]

        async def content(self):
            return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    api = make_api()
    attach(api, RenderingPage(redirect=lambda url: "https://www.kroger.com/mypurchases",
                              present=(".PurchaseCard-top-view-details-button",)))
    info = asyncio.run(api._get_latest_survey_link())
    assert info["receipt_time"] == "09:05 AM" and info["receipt_date"] == "2026-12-05"
