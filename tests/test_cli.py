import json
import subprocess
import sys

import pytest
from click.testing import CliRunner

from kroger_cli import config as cfg
from kroger_cli.__main__ import cli
from kroger_cli.api import KrogerAPI
from kroger_cli.cli import KrogerCLI
from kroger_cli.errors import KrogerAuthError

SUBCOMMANDS = ["account-info", "clip-coupons", "purchases-summary", "points-balance", "survey", "login", "logout"]


def invoke(*args):
    return CliRunner().invoke(cli, list(args))


# ----------------------------------------------------------------- lazy init


@pytest.mark.parametrize("args", [["--help"]] + [[cmd, "--help"] for cmd in SUBCOMMANDS])
def test_help_never_instantiates(monkeypatch, args):
    def boom(*a, **k):
        raise AssertionError("KrogerCLI must not be created for --help")

    monkeypatch.setattr(KrogerCLI, "__init__", boom)
    result = invoke(*args)
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output
    assert not cfg.config_dir().exists()


def test_import_is_light():
    code = (
        "import sys, kroger_cli.__main__; "
        "assert 'playwright' not in sys.modules; assert 'kroger_cli.cli' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)  # noqa: S603


def test_no_command_non_interactive_prints_help():
    result = invoke()
    assert result.exit_code == 0 and "Commands:" in result.output


def test_no_command_json_is_error():
    result = invoke("--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["ok"] is False


# ---------------------------------------------------------- points balance


def test_points_balance_single_program_json(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: [
        {"programDisplayInfo": {"loyaltyProgramName": "Fuel Points"},
         "programBalance": {"balance": 120, "balanceDescription": "120 points"}},
    ])
    result = invoke("--json", "points-balance")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data == {"ok": True, "programs": [{"name": "Fuel Points", "balance": 120, "description": "120 points"}]}


def test_points_balance_many_programs_keeps_index_zero(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: [
        {"programDisplayInfo": {"loyaltyProgramName": "First"}, "programBalance": {"balance": 1}},
        {"programDisplayInfo": {"loyaltyProgramName": "Second"},
         "programBalance": {"balance": 2, "balanceDescription": "2 pts"}},
        {"programDisplayInfo": {"loyaltyProgramName": "Third"},
         "programBalance": {"balance": 3, "balanceDescription": "3 pts"}},
    ])
    result = invoke("points-balance")
    assert result.exit_code == 0
    assert "First" in result.output and "Second" in result.output and "Third: 3 pts" in result.output


def test_points_balance_empty_fails(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: [])
    result = invoke("--json", "points-balance")
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False and "points balance" in data["error"]


# ------------------------------------------------------------ json + exits


def test_auth_error_json_exit_code(monkeypatch):
    def fail(self):
        raise KrogerAuthError("Not signed in and no credentials available.")

    monkeypatch.setattr(KrogerAPI, "get_account_info", fail)
    result = invoke("--json", "account-info")
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"ok": False, "error": "Not signed in and no credentials available."}


def test_auth_error_human_goes_to_stderr(monkeypatch):
    def fail(self):
        raise KrogerAuthError("nope")

    monkeypatch.setattr(KrogerAPI, "get_account_info", fail)
    result = invoke("account-info")
    assert result.exit_code == 1
    assert result.stdout == "" and "nope" in result.stderr


def test_json_mode_status_on_stderr_only(monkeypatch):
    def fake_purchases(self):
        self.status("Loading your purchases..")
        return [
            {"transactionTime": "2022-02-01T00:00:00", "total": 20.5, "totalSavings": 1},
            {"transactionTime": "2021-01-01T00:00:00", "total": 10.25, "totalSavings": None},
        ]

    monkeypatch.setattr(KrogerAPI, "get_purchases_summary", fake_purchases)
    result = invoke("--json", "purchases-summary")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)  # stdout is pure JSON
    assert data["first_purchase_date"] == "2021-01-01"
    assert data["years"]["2022"] == {"total": 20.5, "total_savings": 1.0, "store_visits": 1}
    assert data["total"]["total"] == 30.75
    assert "Loading your purchases" in result.stderr


def test_purchases_summary_none_fails(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_purchases_summary", lambda self: None)
    assert invoke("purchases-summary").exit_code == 1


def test_clip_coupons_json(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "clip_coupons", lambda self: {"ok": True, "clipped": 7})
    result = invoke("--json", "clip-coupons")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"ok": True, "clipped": 7}


def test_clip_coupons_failure_exit(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "clip_coupons", lambda self: None)
    assert invoke("clip-coupons").exit_code == 1


def test_account_info_saves_profile_privately(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_account_info", lambda self: {
        "userId": "u1", "firstName": "Ann", "address": {"city": "Springfield"}})
    result = invoke("--json", "account-info")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["profile"]["first_name"] == "Ann" and data["profile"]["city"] == "Springfield"
    assert oct(cfg.config_file().stat().st_mode & 0o777) == "0o600"


def test_survey_non_interactive_missing_fields_fails(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_account_info", lambda self: {"userId": "u1", "firstName": "Ann"})
    monkeypatch.setattr(KrogerAPI, "complete_survey", lambda self: pytest.fail("must not run"))
    result = invoke("--json", "survey")
    assert result.exit_code == 1
    assert "last_name" in json.loads(result.stdout)["error"]


def test_unknown_domain_flag_fails_cleanly():
    result = invoke("--json", "--domain", "evil.com", "login", "--status")
    assert result.exit_code == 1
    assert "Unknown store domain" in json.loads(result.stdout)["error"]


def test_domain_flag_used(monkeypatch):
    seen = {}

    def fake(self):
        seen["domain"] = self.domain
        return [{"programDisplayInfo": {"loyaltyProgramName": "P"}, "programBalance": {"balance": 1}}]

    monkeypatch.setattr(KrogerAPI, "get_points_balance", fake)
    assert invoke("--domain", "www.ralphs.com", "points-balance").exit_code == 0
    assert seen["domain"] == "ralphs.com"


def test_no_cache_and_headed_flags_reach_api(monkeypatch):
    seen = {}

    def fake(self):
        seen.update(no_cache=self.no_cache, headless=self.browser_options["headless"])
        return {"ok": True, "clipped": 0}

    monkeypatch.setattr(KrogerAPI, "clip_coupons", fake)
    assert invoke("--no-cache", "--disable-headless", "clip-coupons").exit_code == 0
    assert seen == {"no_cache": True, "headless": False}


# ------------------------------------------------------------- auth commands


def test_login_status_import_logout_flow(tmp_path):
    result = invoke("--json", "login", "--status")
    assert result.exit_code == 0
    assert json.loads(result.stdout)["has_session"] is False

    src = tmp_path / "state.json"
    src.write_text(json.dumps({"cookies": [{"name": "a", "value": "1", "domain": ".kroger.com",
                                            "path": "/", "expires": -1}], "origins": []}))
    result = invoke("--json", "login", "--import-state", str(src))
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["cookies"] == 1

    status = json.loads(invoke("--json", "login", "--status").stdout)
    assert status["has_session"] is True

    result = invoke("--json", "logout")
    assert result.exit_code == 0
    assert json.loads(invoke("--json", "login", "--status").stdout)["has_session"] is False


def test_login_import_bad_file_exit_code(tmp_path):
    src = tmp_path / "bad.json"
    src.write_text("{}")
    result = invoke("--json", "login", "--import-state", str(src))
    assert result.exit_code == 1 and json.loads(result.stdout)["ok"] is False


def test_login_no_display_json_error(monkeypatch):
    monkeypatch.setattr(cfg.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    result = invoke("--json", "login")
    assert result.exit_code == 1
    assert "KROGER_EMAIL" in json.loads(result.stdout)["error"]


def test_login_status_and_import_exclusive(tmp_path):
    src = tmp_path / "s.json"
    src.write_text("{}")
    assert invoke("login", "--status", "--import-state", str(src)).exit_code == 2


def test_playwright_timeout_wrapped_as_json_error(monkeypatch):
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    class BrokenPage:
        url = "about:blank"

        async def goto(self, *args, **kwargs):
            raise PlaywrightTimeoutError("Timeout 30000ms exceeded")

        async def close(self):
            pass

    class DummyContext:
        async def add_cookies(self, cookies):
            pass

        async def close(self):
            pass

    async def fake_init(self, headless=None):
        self.page = BrokenPage()
        self.context = DummyContext()

    monkeypatch.setattr(KrogerAPI, "init", fake_init)
    result = invoke("--json", "points-balance")
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "Timeout 30000ms exceeded" in payload["error"]
