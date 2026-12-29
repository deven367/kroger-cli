import datetime
import inspect
import json
import subprocess
import sys
import time

import pytest
from click.testing import CliRunner

from kroger_cli import config as cfg
from kroger_cli.__main__ import cli
from kroger_cli.api import KrogerAPI
from kroger_cli.cli import KrogerCLI
from kroger_cli.coupons import Coupon, CouponCatalog
from kroger_cli.errors import KrogerAPIError, KrogerAuthError
from kroger_cli.store import KrogerStore

SUBCOMMANDS = ["account-info", "clip-coupons", "offers", "purchases-summary", "points-balance", "survey", "login",
               "logout", "rewards", "plan", "stores", "price"]


# Click < 8.2 (the Python 3.9 lock) mixes stderr into stdout unless asked not to; newer Click always separates them.
RUNNER_KWARGS = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}


def invoke(*args, **kwargs):
    return CliRunner(**RUNNER_KWARGS).invoke(cli, list(args), **kwargs)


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


@pytest.fixture
def no_browser(monkeypatch):
    async def boom(self, headless=None):
        raise AssertionError("offline commands must not launch Chromium")

    monkeypatch.setattr(KrogerAPI, "init", boom)


SURVEY = {"entry_id": "1234-5678-9012-3456-7890-12", "receipt_date": "2026-12-05", "receipt_time": "09:05 AM",
          "survey_url": "https://www.krogerstoresfeedback.com/Index.aspx?CN1=1234&InputHour=09"}


def test_survey_tracks_entry_ids_and_never_duplicates(monkeypatch):
    calls = []

    def fake_link(self):
        calls.append(1)
        return dict(SURVEY)

    monkeypatch.setattr(KrogerAPI, "get_latest_survey_link", fake_link)
    first = json.loads(invoke("--json", "survey").stdout)
    assert first["ok"] and first["status"] == "pending" and first["new"] is True
    assert first["survey_url"] == SURVEY["survey_url"] and first["entry_id"] == SURVEY["entry_id"]
    second = json.loads(invoke("--json", "survey").stdout)
    assert second["status"] == "pending" and second["new"] is False

    done = json.loads(invoke("--json", "survey", "--mark-done", SURVEY["entry_id"]).stdout)
    assert done["was_tracked"] is True and done["survey"]["status"] == "completed"
    third = json.loads(invoke("--json", "survey").stdout)
    assert third["already_completed"] is True and third["status"] == "completed"
    assert len(calls) == 3

    listing = json.loads(invoke("--json", "survey", "--list").stdout)
    assert listing["count"] == 1 and listing["surveys"][0]["status"] == "completed"
    with KrogerStore() as store:
        assert len(store.list_surveys("kroger.com", "default")) == 1


def test_survey_text_output_prints_link_and_next_step(monkeypatch):
    monkeypatch.setenv("COLUMNS", "60")  # the URL must not be hard-wrapped
    monkeypatch.setattr(KrogerAPI, "get_latest_survey_link", lambda self: dict(SURVEY))
    result = invoke("survey")
    assert result.exit_code == 0, result.output
    assert SURVEY["survey_url"] in result.stdout
    assert f"kroger survey --mark-done {SURVEY['entry_id']}" in result.stdout


def test_survey_mark_done_and_list_are_offline(no_browser):
    result = invoke("--json", "survey", "--mark-done", "9-9-9-9-9-9")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["was_tracked"] is False
    assert json.loads(invoke("--json", "survey", "--list").stdout)["count"] == 1
    assert invoke("survey", "--list").exit_code == 0
    assert invoke("survey", "--list", "--mark-done", "x").exit_code == 2


def test_survey_scoped_by_domain(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_latest_survey_link", lambda self: dict(SURVEY))
    invoke("--json", "survey", "--mark-done", SURVEY["entry_id"])
    other = json.loads(invoke("--json", "--domain", "ralphs.com", "survey").stdout)
    assert other["status"] == "pending" and other["new"] is True


# ------------------------------------------------------------------ rewards


def balance_payload():
    soon = (datetime.date.today() + datetime.timedelta(days=3)).isoformat()
    later = (datetime.date.today() + datetime.timedelta(days=40)).isoformat()
    return [
        {"programDisplayInfo": {"loyaltyProgramName": "Fuel Points"},
         "programBalance": {"balance": 1250, "balanceDescription": "1,250 points", "expirationDate": soon}},
        {"programDisplayInfo": {"loyaltyProgramName": "Next Fuel Points"},
         "programBalance": {"balance": 300, "balanceDescription": "300 points", "expirationDate": later}},
    ]


def test_rewards_online_json_and_snapshot(monkeypatch):
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: balance_payload())
    result = invoke("--json", "rewards", "--tank-gallons", "8", "--warn-days", "5")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["offline"] is False and data["recommendation"] == "grocery"
    assert data["total_points"] == 1550 and data["grocery_value_cents"] == 1000 and data["fuel_value_cents"] == 800
    assert [b["program_name"] for b in data["expiring_soon"]] == ["Fuel Points"]
    assert data["expiring_points"] == 1250 and data["expiring_value_cents"] == 1200
    with KrogerStore() as store:
        assert [r["points"] for r in store.latest_points("kroger.com", "default")] == [1250, 300]


def test_rewards_offline_uses_snapshot_without_browser(monkeypatch, no_browser):
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: balance_payload())
    # Populate the snapshot with points-balance (the API is faked, so init is never reached).
    assert invoke("points-balance").exit_code == 0
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: pytest.fail("offline must not fetch"))
    for gallons, expected in (("12", "fuel"), ("10", "tie")):
        result = invoke("--json", "rewards", "--offline", "--tank-gallons", gallons)
        assert result.exit_code == 0, result.output
        data = json.loads(result.stdout)
        assert data["offline"] is True and data["snapshot_captured_at"] and data["recommendation"] == expected
    text = invoke("rewards", "--offline")
    assert text.exit_code == 0 and "Recommendation: tie" in text.stdout


def test_rewards_offline_without_snapshot_fails(no_browser):
    result = invoke("--json", "rewards", "--offline")
    assert result.exit_code == 1
    assert "No saved points snapshot" in json.loads(result.stdout)["error"]
    assert invoke("rewards", "--tank-gallons", "-1").exit_code == 2


def test_rewards_offline_is_account_scoped(monkeypatch, no_browser):
    monkeypatch.setattr(KrogerAPI, "get_points_balance", lambda self: balance_payload())
    assert invoke("points-balance").exit_code == 0
    assert invoke("--json", "--domain", "ralphs.com", "rewards", "--offline").exit_code == 1
    monkeypatch.setenv("KROGER_EMAIL", "someone-else@example.com")
    assert invoke("--json", "rewards", "--offline").exit_code == 1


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


# ------------------------------------------------------------ history wiring


def test_purchase_history_boosts_offers_and_no_history_opts_out(monkeypatch, fake_coupons):
    monkeypatch.setattr(KrogerAPI, "get_purchases_summary", lambda self: [
        {"receiptId": "r1", "transactionTime": "2026-12-01T10:00:00", "total": 5, "totalSavings": 0,
         "items": [{"description": "Whole Wheat Bread", "brand": "Dave's"}]},
    ])
    assert invoke("purchases-summary").exit_code == 0
    boosted = json.loads(invoke("--json", "offers").stdout)
    bread = next(o for o in boosted["offers"] if o["coupon_id"] == "bread")
    assert any(r.startswith("bought before") for r in bread["reasons"]) and boosted["history_terms"] > 0
    assert [o["coupon_id"] for o in boosted["offers"]][:2] == ["fuel", "bread"]
    plain = json.loads(invoke("--json", "offers", "--no-history").stdout)
    assert plain["history_terms"] == 0
    assert [o["coupon_id"] for o in plain["offers"]] == ["fuel", "milk", "butter", "bread"]
    dry = json.loads(invoke("--json", "clip-coupons", "--dry-run", "--limit", "2").stdout)
    assert [c["coupon_id"] for c in dry["planned_coupons"]] == ["fuel", "bread"]


def test_clip_records_clipped_coupons(fake_coupons):
    assert invoke("--json", "clip-coupons", "--ids", "milk").exit_code == 0
    with KrogerStore() as store:
        ids = {r["coupon_id"] for r in store.recent_clipped_coupons("kroger.com", "default")}
    assert ids == {"milk", "butter"}  # the new clip plus the one Kroger already showed as clipped


# ----------------------------------------------------------------- planner


def test_plan_json_routes_and_coupon_matching(fake_coupons, tmp_path):
    shopping = tmp_path / "list.txt"
    shopping.write_text("bananas\n# comment\nbacon\n")
    result = invoke("--json", "plan", "milk", "butter", "tomato soup", "--list", str(shopping))
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    routes = {i["item"]: i["route"] for i in data["items"]}
    assert routes == {"milk": "in_store", "butter": "in_store", "tomato soup": "blocked_diet",
                      "bananas": "doordash_credit_candidate", "bacon": "blocked_diet"}
    assert data["unclipped_matching_coupon_ids"] == ["milk"]  # butter is already clipped
    assert data["catalog_source"] == "live" and data["offline"] is False
    assert data["counts"]["total"] == 5 and data["dashpass_min_cents"] == 1200
    assert fake_coupons["fetch"] == [{"include_cashback": False, "fresh": False}] and fake_coupons["clip"] == []


def test_plan_options(fake_coupons):
    data = json.loads(invoke("--json", "plan", "granola", "tomato soup", "bananas", "--include-review",
                             "--include-cashback", "--no-credit", "--diet", "vegan",
                             "--dashpass-min-cents", "1500").stdout)
    routes = {i["item"]: i["route"] for i in data["items"]}
    assert routes == {"granola": "in_store", "tomato soup": "in_store", "bananas": "in_store"}
    assert data["credit_available"] is False and data["diet"]["profile"] == "vegan"
    assert fake_coupons["fetch"] == [{"include_cashback": True, "fresh": False}]


def test_plan_offline_uses_cache_and_history_without_browser(monkeypatch, fake_coupons, no_browser):
    monkeypatch.setattr(KrogerAPI, "fetch_coupons", lambda *a, **k: pytest.fail("offline must not fetch"))
    empty = json.loads(invoke("--json", "plan", "--offline", "milk").stdout)
    assert empty["catalog_source"] == "none" and empty["items"][0]["route"] == "doordash_credit_candidate"

    with KrogerStore() as store:
        store.record_clipped_coupons("kroger.com", "default",
                                     [{"coupon_id": "m1", "title": "Save $1 on Milk", "offer_type": "digital_coupon"}])
    data = json.loads(invoke("--json", "plan", "--offline", "milk").stdout)
    assert data["catalog_source"] == "history"
    assert data["items"][0]["route"] == "in_store" and data["items"][0]["clipped_coupon_ids"] == ["m1"]

    from kroger_cli.memoize import JsonCache
    JsonCache().set(("kroger.com", "default", "last_coupon_catalog", False),
                    {"fetched_at": time.time() - 5, "catalog": sample_catalog().to_dict()})
    cached = json.loads(invoke("--json", "plan", "--offline", "milk", "bread").stdout)
    assert cached["catalog_source"] == "cache"
    assert {c["coupon_id"] for c in cached["items"][0]["matching_coupons"]} == {"milk", "m1"}
    # The live "milk" coupon outranks the clipped one (it has a dollar value), so it is still worth clipping.
    assert cached["unclipped_matching_coupon_ids"] == ["milk", "bread"]
    text = invoke("plan", "--offline", "milk")
    assert text.exit_code == 0 and "Shopping plan" in text.stdout


def test_plan_requires_items(no_browser):
    result = invoke("--json", "plan", "--offline")
    assert result.exit_code == 1 and "No items" in json.loads(result.stdout)["error"]


# ------------------------------------------------------------- audit fixes


def test_switching_accounts_keeps_profile_and_history_separate(monkeypatch, no_browser):
    from kroger_cli.api import account_key_for

    profiles = {"a@example.com": {"userId": "a", "firstName": "Ann", "emailAddress": "a@example.com",
                                  "address": {"city": "Springfield"}},
                "b@example.com": {"userId": "b", "firstName": "Bo", "emailAddress": "b@example.com"}}
    monkeypatch.setattr(KrogerAPI, "_get_account_info", lambda self: _async(profiles[self.cli.credentials()[0]]))
    monkeypatch.setattr(KrogerAPI, "_get_points_balance", lambda self: _async(balance_payload()))
    monkeypatch.setenv("KROGER_EMAIL", "a@example.com")
    assert json.loads(invoke("--json", "account-info").stdout)["profile"]["city"] == "Springfield"
    assert invoke("points-balance").exit_code == 0
    monkeypatch.setenv("KROGER_EMAIL", "b@example.com")
    other = KrogerCLI()
    assert not other.config.has_section(other.profile_section)
    profile_b = json.loads(invoke("--json", "account-info").stdout)["profile"]
    assert profile_b == {"first_name": "Bo", "email_address": "b@example.com"}  # A's city is gone
    saved = cfg.Settings()
    assert not saved.parser.has_section(KrogerCLI(domain="ralphs.com").profile_section)
    assert saved.profile(other.profile_section) == profile_b
    assert saved.profile(f"profile:kroger.com:{account_key_for('a@example.com')}")["city"] == "Springfield"
    assert invoke("--json", "rewards", "--offline").exit_code == 1  # B never inherits A's snapshot
    with KrogerStore() as store:
        assert store.latest_points("kroger.com", account_key_for("a@example.com"))
        assert not store.latest_points("kroger.com", account_key_for("b@example.com"))


async def _coro(value):
    return value


def _async(value):
    return _coro(value)


def test_credential_timeout_is_sanitized_in_json_and_text(monkeypatch):
    from tests.fakes import FakeContext, FakePage

    monkeypatch.setenv("KROGER_EMAIL", "shopper@example.com")
    monkeypatch.setenv("KROGER_PASSWORD", "hunter2-Secret")
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    class SlowForm(FakePage):
        async def fill(self, selector, value):
            raise PlaywrightTimeoutError(f'Timeout 30000ms exceeded.\nCall log:\n  - fill("{value}")')

        async def wait_for_selector(self, selector, timeout=None):
            return None

    async def fake_init(self, headless=None):
        self.page = SlowForm(redirect=lambda url: "https://login.kroger.com/b2c", present={"#signInName"})
        self.context = FakeContext()

    monkeypatch.setattr(KrogerAPI, "init", fake_init)
    for args in (["--json", "points-balance"], ["points-balance"]):
        result = invoke(*args)
        assert result.exit_code == 1
        streams = result.stdout + result.stderr
        assert "hunter2" not in streams and "shopper@" not in streams and "Call log" not in streams
        assert "#signInName" in streams
    assert json.loads(invoke("--json", "points-balance").stdout)["ok"] is False


def test_cached_points_keep_their_fetch_time_across_month_end(monkeypatch, no_browser):
    from kroger_cli.memoize import JsonCache

    fetched = datetime.datetime(2026, 11, 30, 12, 0).timestamp()  # local noon on the last day of November
    unnamed = [{"programDisplayInfo": {"loyaltyProgramName": "Fuel Points"},
                "programBalance": {"balance": 700, "balanceDescription": "700 points"}}]
    monkeypatch.setattr(KrogerAPI, "_get_points_balance", lambda self: _async(unnamed))
    monkeypatch.setattr("kroger_cli.api.JsonCache", lambda: JsonCache(clock=lambda: fetched))
    first = json.loads(invoke("--json", "rewards").stdout)
    monkeypatch.setattr(KrogerAPI, "_get_points_balance", lambda self: pytest.fail("expected a cache hit"))
    online = json.loads(invoke("--json", "rewards").stdout)  # cache hit, read in December or later
    assert first["fetched_at"] == online["fetched_at"]
    assert online["fetched_at"].startswith(datetime.datetime.fromtimestamp(
        fetched, datetime.timezone.utc).isoformat()[:16])
    offline = json.loads(invoke("--json", "rewards", "--offline").stdout)
    assert online["buckets"][0]["expires_on"] == offline["buckets"][0]["expires_on"] == "2026-12-31"
    assert offline["snapshot_captured_at"] == online["fetched_at"]
    assert invoke("points-balance").exit_code == 0  # another cache hit records no new snapshot
    with KrogerStore() as store:
        rows = store._rows("SELECT DISTINCT captured_at FROM points_snapshots")
        assert store.latest_points("kroger.com", "default")[0]["earning_month"] == "2026-11"
    assert len(rows) == 1


def test_offline_plan_keeps_coupon_evidence_freshness_and_newer_state(monkeypatch, no_browser):
    from kroger_cli.memoize import JsonCache

    with KrogerStore() as store:
        store.record_clipped_coupons("kroger.com", "default", [
            Coupon("cb1", "Cheese", short_description="and bacon"),  # dietary evidence lives in the description
            Coupon("milk", "Save $1.00 on Kroger Milk", savings_cents=100),
        ], clipped_at="2026-01-01T00:00:00+00:00")
    catalog = sample_catalog()
    catalog.coupons.append(Coupon("expired", "Save $5 on Oat Milk", savings_cents=500, expiration_date="2020-01-01"))
    JsonCache().set(("kroger.com", "default", "last_coupon_catalog", False),
                    {"fetched_at": time.time() - 3600, "catalog": catalog.to_dict()})  # beyond the 900 s live TTL
    data = json.loads(invoke("--json", "plan", "--offline", "cheese", "milk").stdout)
    items = {i["item"]: i for i in data["items"]}
    assert items["cheese"]["matching_coupons"] == []  # "Cheese ... and bacon" is denied offline as well
    assert data["catalog_source"] == "cache" and data["catalog_stale"] is True and data["catalog_fetched_at"]
    milk_ids = [c["coupon_id"] for c in items["milk"]["matching_coupons"]]
    assert "expired" not in milk_ids
    # The newer catalog says "milk" is not clipped: the January history row must not override it.
    assert items["milk"]["unclipped_coupon_ids"] == ["milk"] and "milk" in data["clip_coupon_ids"]
    text = invoke("plan", "--offline", "milk")
    assert "stale" in text.stdout

    with KrogerStore() as store:  # clipped after the catalog was fetched: history wins
        store.record_clipped_coupons("kroger.com", "default", [Coupon("milk", "Save $1.00 on Kroger Milk")])
    newer = json.loads(invoke("--json", "plan", "--offline", "milk").stdout)
    assert newer["items"][0]["clipped_coupon_ids"] == ["milk"] and newer["clip_coupon_ids"] == []
    assert newer["remaining_slots"] == data["remaining_slots"] - 1


def test_offline_plan_uses_newer_clip_description(no_browser):
    from kroger_cli.memoize import JsonCache

    catalog = CouponCatalog([Coupon("c", "Cheese")])
    JsonCache().set(("kroger.com", "default", "last_coupon_catalog", False),
                    {"fetched_at": time.time() - 60, "catalog": catalog.to_dict()})
    with KrogerStore() as store:
        store.record_clipped_coupons("kroger.com", "default", [Coupon("c", "Cheese", short_description="and bacon")])
    plan = json.loads(invoke("--json", "plan", "--offline", "cheese").stdout)
    assert not plan["items"][0]["matching_coupons"]


def test_plan_clip_command_carries_options_and_respects_full_accounts(monkeypatch, tmp_path):
    diet = tmp_path / "my diet.toml"
    diet.write_text('profile = "vegetarian"\n')

    def fetch(self, include_cashback=False, *, fresh=False):
        catalog = sample_catalog()
        catalog.clipped_count = 140
        return catalog

    monkeypatch.setattr(KrogerAPI, "fetch_coupons", fetch)
    data = json.loads(invoke("--json", "--domain", "ralphs.com", "plan", "milk", "granola", "tomato soup",
                             "--include-cashback", "--include-review", "--diet-file", str(diet)).stdout)
    assert data["clip_command"] == (f"kroger --domain ralphs.com clip-coupons --diet-file '{diet.resolve()}' "
                                    "--include-review --include-cashback --ids milk,cb,soup")
    text = invoke("--domain", "ralphs.com", "plan", "milk", "--diet-file", str(diet))
    assert f"--diet-file '{diet.resolve()}'" in text.stdout and "--ids milk" in text.stdout

    def full(self, include_cashback=False, *, fresh=False):
        catalog = sample_catalog()
        catalog.clipped_count = 150
        return catalog

    monkeypatch.setattr(KrogerAPI, "fetch_coupons", full)
    data = json.loads(invoke("--json", "plan", "milk").stdout)
    assert data["clip_command"] is None and data["remaining_slots"] == 0
    assert any("clip limit is full" in note for note in data["guidance"])


def test_dry_run_leaves_clip_history_untouched(fake_coupons):
    with KrogerStore() as store:
        store.record_clipped_coupons("kroger.com", "default", [Coupon("old", "Old Coupon", brand="Acme")],
                                     clipped_at="2026-01-01T00:00:00+00:00")
        before = store.recent_clipped_coupons("kroger.com", "default")
    assert invoke("--json", "clip-coupons", "--dry-run").exit_code == 0
    assert invoke("clip-coupons", "--dry-run").exit_code == 0
    with KrogerStore() as store:
        assert store.recent_clipped_coupons("kroger.com", "default") == before  # "butter" was not recorded
    assert fake_coupons["clip"] == []


@pytest.mark.parametrize("args", [
    ["--json", "offers", "--diet", "keto"],
    ["--json", "survey", "--list", "--mark-done", "x"],
    ["--json", "login", "--status", "--import-state", __file__],
    ["--json", "--bogus"],
    ["--json", "rewards", "--tank-gallons", "nan"],
    ["--json", "rewards", "--tank-gallons", "inf"],
    ["--json", "plan", "--list", "/nonexistent/list.txt"],
])
def test_json_usage_errors_are_one_json_document(args, no_browser):
    result = invoke(*args)
    assert result.exit_code == 2
    payload = json.loads(result.stdout)  # exactly one valid JSON document
    assert payload["ok"] is False and payload["error"]
    assert result.stdout.count("\n") == 1 and "Usage:" not in result.stdout


def test_human_usage_errors_are_unchanged(no_browser):
    for args in (["offers", "--diet", "keto"], ["rewards", "--tank-gallons", "nan"]):
        result = invoke(*args)
        assert result.exit_code == 2 and result.stdout == ""
        assert "Usage:" in result.stderr and "Error:" in result.stderr
    assert "not a finite number" in invoke("rewards", "--tank-gallons", "inf").stderr
