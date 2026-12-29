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
from kroger_cli.errors import KrogerAPIError, KrogerAuthError
from kroger_cli.memoize import MISSING
from tests.fakes import FakeContext, FakePage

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

    api.init = fake_init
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


def test_clip_coupons_returns_structured_result():
    api = make_api()

    class Keyboard:
        async def press(self, key):
            pass

    page = FakePage(redirect=lambda url: "https://www.kroger.com/cl/coupons/", html="Coupons Clipped")
    page.keyboard = Keyboard()
    page.evaluate_result = 3
    attach(api, page)
    assert asyncio.run(api._clip_coupons()) == {"ok": True, "clipped": 18}
    assert page.closed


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
