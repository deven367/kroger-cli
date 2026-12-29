import json
import subprocess
import sys

import pytest
from click.testing import CliRunner

from kroger_cli import config as cfg
from kroger_cli.__main__ import cli
from kroger_cli.api import KrogerAPI
from kroger_cli.cli import KrogerCLI
from kroger_cli.coupons import Coupon, CouponCatalog
from kroger_cli.errors import KrogerAPIError, KrogerAuthError

SUBCOMMANDS = ["account-info", "clip-coupons", "offers", "purchases-summary", "points-balance", "survey", "login",
               "logout"]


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

    def fake(self, include_cashback=False, *, fresh=False):
        seen.update(no_cache=self.no_cache, headless=self.browser_options["headless"])
        return CouponCatalog([Coupon("1", "Milk")])

    monkeypatch.setattr(KrogerAPI, "fetch_coupons", fake)
    assert invoke("--no-cache", "--disable-headless", "clip-coupons", "--dry-run").exit_code == 0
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


# ------------------------------------------------------------ coupons


def sample_catalog():
    return CouponCatalog([
        Coupon("fuel", "4X Fuel Points", short_description="on gift cards", offer_type="fuel_points",
               savings_label="4X Fuel Points"),
        Coupon("milk", "Save $1.00 on Kroger Milk", savings_cents=100, savings_label="$1.00"),
        Coupon("bread", "Save $0.50 on Bread", savings_cents=50, savings_label="$0.50"),
        Coupon("bacon", "Save $2.00 on Bacon", savings_cents=200),
        Coupon("soup", "Save $1.00 on Tomato Soup", savings_cents=100),
        Coupon("eggs", "Save $1.00 on Large Eggs", savings_cents=100),
        Coupon("cb", "$1 Cash Back on Granola", offer_type="cash_back", savings_cents=100),
        Coupon("butter", "Save $1 on Butter", savings_cents=100, is_clipped=True),
    ], clipped_count=10, clip_cap=150)


@pytest.fixture
def fake_coupons(monkeypatch):
    calls = {"fetch": [], "clip": []}

    def fetch(self, include_cashback=False, *, fresh=False):
        calls["fetch"].append({"include_cashback": include_cashback, "fresh": fresh})
        return sample_catalog()

    async def clip(self, plan):
        calls["clip"].append([p.coupon.coupon_id for p in plan.selected])
        return {"clipped": [p.summary() | {"method": "dom"} for p in plan.selected], "failed": [], "already": []}

    monkeypatch.setattr(KrogerAPI, "fetch_coupons", fetch)
    monkeypatch.setattr(KrogerAPI, "_clip_selected", clip)
    return calls


def test_offers_json_ranked_with_diet_verdicts(fake_coupons):
    result = invoke("--json", "offers")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [o["coupon_id"] for o in data["offers"]] == ["fuel", "milk", "butter", "bread"]
    assert data["offers"][0]["diet"]["status"] == "allow" and data["offers"][0]["score"] >= 1000
    assert data["offers"][0]["status"] == "would_clip" and data["offers"][2]["status"] == "clipped"
    assert {o["coupon_id"] for o in data["hidden"]["diet"]} == {"bacon", "eggs"}
    assert [o["coupon_id"] for o in data["hidden"]["review"]] == ["soup"]
    assert [o["coupon_id"] for o in data["hidden"]["cashback"]] == ["cb"]
    assert data["diet"]["profile"] == "lacto-vegetarian"
    assert data["effective_cap"] == 150 and data["already_clipped"] == 10 and data["remaining_slots"] == 140
    assert fake_coupons["fetch"] == [{"include_cashback": False, "fresh": False}]
    assert fake_coupons["clip"] == []  # read-only


def test_offers_options(fake_coupons, tmp_path):
    shopping = tmp_path / "list.txt"
    shopping.write_text("bread\n")
    result = invoke("--json", "offers", "--diet", "vegetarian", "--include-review", "--include-cashback",
                    "--list", str(shopping), "--limit", "3", "--unclipped-only")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [o["coupon_id"] for o in data["offers"]] == ["fuel", "bread", "cb"]
    assert "shopping list: bread" in data["offers"][1]["reasons"]
    assert data["count"] == 3 and data["include_review"] is True
    assert fake_coupons["fetch"] == [{"include_cashback": True, "fresh": False}]


def test_offers_text_table(fake_coupons, monkeypatch):
    monkeypatch.setenv("COLUMNS", "250")
    result = invoke("offers")
    assert result.exit_code == 0, result.output
    assert "4X Fuel Points" in result.stdout and "lacto-vegetarian" in result.stdout
    assert "Bacon" not in result.stdout
    assert "hidden: 2 not lacto-vegetarian, 1 uncertain (--include-review), 1 Cash Back" in result.stdout


def test_clip_coupons_dry_run_makes_no_mutations(fake_coupons):
    result = invoke("--json", "clip-coupons", "--dry-run", "--cap", "12")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["dry_run"] is True and data["clipped"] == 0 and data["effective_cap"] == 12
    assert data["remaining_slots"] == 2 and data["selected"] == 2 and data["skipped_cap"] == 1
    assert [c["coupon_id"] for c in data["planned_coupons"]] == ["fuel", "milk"]
    assert data["skipped_diet"] == 2 and data["skipped_review"] == 1 and data["skipped_cashback"] == 1
    assert fake_coupons["clip"] == []
    assert fake_coupons["fetch"] == [{"include_cashback": False, "fresh": False}]


def test_clip_coupons_cap_can_only_lower_the_cap(fake_coupons):
    result = invoke("--json", "clip-coupons", "--dry-run", "--cap", "200")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["effective_cap"] == 150 and data["remaining_slots"] == 140


def test_clip_coupons_json_clips_fresh_selection(fake_coupons):
    result = invoke("--json", "clip-coupons", "--limit", "2", "--include-review")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["ok"] and data["clipped"] == 2 and data["failed"] == 0 and not data["dry_run"]
    assert [c["coupon_id"] for c in data["clipped_coupons"]] == ["fuel", "milk"]
    assert data["skipped_limit"] == 2 and data["remaining_slots_after"] == 138
    assert fake_coupons["fetch"] == [{"include_cashback": False, "fresh": True}]
    assert fake_coupons["clip"] == [["fuel", "milk"]]


def test_clip_coupons_ids_and_missing_ids_fail(fake_coupons):
    result = invoke("--json", "clip-coupons", "--ids", "bread,nope")
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["ok"] is False and data["missing_ids"] == ["nope"] and data["clipped"] == 1
    assert fake_coupons["clip"] == [["bread"]]


def test_clip_coupons_text_output_and_diet_file(fake_coupons, tmp_path):
    diet = tmp_path / "diet.toml"
    diet.write_text('profile = "vegetarian"\ndeny = ["milk"]\n')
    result = invoke("clip-coupons", "--diet-file", str(diet))
    assert result.exit_code == 0, result.output
    assert "Clipped 3 coupons" in result.stdout
    assert fake_coupons["clip"] == [["fuel", "eggs", "bread"]]


def test_clip_coupons_failures_exit_nonzero(monkeypatch, fake_coupons):
    async def clip(self, plan):
        return {"clipped": [], "already": [],
                "failed": [p.summary() | {"error": "clip not confirmed"} for p in plan.selected]}

    monkeypatch.setattr(KrogerAPI, "_clip_selected", clip)
    result = invoke("clip-coupons", "--ids", "milk")
    assert result.exit_code == 1
    assert "Failed:" in result.stdout and "clip not confirmed" in result.stdout


def test_coupon_errors_are_clean_json(monkeypatch):
    def fail(self, include_cashback=False, *, fresh=False):
        raise KrogerAPIError("No coupons found")

    monkeypatch.setattr(KrogerAPI, "fetch_coupons", fail)
    for command in ("offers", "clip-coupons"):
        result = invoke("--json", command)
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {"ok": False, "error": "No coupons found"}


def test_bad_diet_file_is_clean_error(fake_coupons, tmp_path):
    result = invoke("--json", "offers", "--diet-file", str(tmp_path / "missing.toml"))
    assert result.exit_code == 1 and "Diet file not found" in json.loads(result.stdout)["error"]
    assert invoke("offers", "--diet", "keto").exit_code == 2
    assert invoke("clip-coupons", "--limit", "0").exit_code == 2
