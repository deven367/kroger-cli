import inspect
import json
import urllib.error

import pytest
from click.testing import CliRunner

from kroger_cli import config as cfg
from kroger_cli.__main__ import cli

# Click 8.1 mixes stderr into stdout by default. Newer versions separate them.
RUNNER_KWARGS = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}


def invoke(*args):
    return CliRunner(**RUNNER_KWARGS).invoke(cli, list(args), terminal_width=150)


def success(*args):
    result = invoke("--json", *args)
    assert result.exit_code == 0, (result.exception, result.output)
    data = json.loads(result.stdout)
    assert data["ok"] is True
    return data


def product(name, regular, promo=0):
    return {"productId": "123", "upc": "0001", "description": name, "brand": "Example",
            "aisleLocations": [{"number": "12"}], "items": [{"size": "1 ct", "inventory": {"stockLevel": "HIGH"},
            "price": {"regular": regular, "promo": promo}, "fulfillment": {"inStore": True, "delivery": False}}]}


def test_help_and_commands():
    assert set(cli.commands) == {"stores", "price", "plan"}
    assert "Commands:" in invoke().stdout
    for name in cli.commands:
        assert invoke(name, "--help").exit_code == 0


@pytest.mark.parametrize("args", [(), ("unknown",), ("--bad",), ("price",), ("plan", "--diet", "invalid"),
                                  ("stores", "--limit", "0"), ("plan", "--bad")])
def test_json_usage_errors(args):
    result = invoke("--json", *args)
    assert result.exit_code == 2 and not result.stderr
    data = json.loads(result.stdout)
    assert data == {"ok": False, "error": data["error"]} and data["error"]


def test_human_errors_on_stderr():
    result = invoke("price", "milk")
    assert result.exit_code == 1 and not result.stdout and "No store selected" in result.stderr
    result = invoke("price")
    assert result.exit_code == 2 and not result.stdout and "Usage:" in result.stderr


def test_stores_set_default_offline_and_search(kroger):
    calls, _ = kroger
    data = success("stores", "--set-default", "01400943")
    assert data == {"ok": True, "location_id": "01400943", "default_set": True, "stores": []}
    assert not calls and cfg.Settings().location_id == "01400943"
    assert success("stores", "--zip", "45000")["stores"][0]["location_id"] == "01400943"
    assert invoke("--json", "stores", "--set-default", "bad").exit_code == 1
    text = invoke("stores", "--zip", "45000")
    assert text.exit_code == 0 and "Kroger Test" in text.stdout and "(default)" in text.stdout


def test_price_contract(kroger, monkeypatch):
    calls, responses = kroger
    monkeypatch.setenv("KROGER_LOCATION_ID", "01400943")
    responses["products"] = {"data": [product("2% Milk", 2.99, 2.49), product("Bacon", 6.99), product("Soup", 3)]}
    data = success("price", "milk", "--limit", "3")
    assert set(data) == {"ok", "query", "location_id", "diet", "products", "counts"}
    assert data["query"] == "milk" and data["location_id"] == "01400943"
    assert calls[-1][2]["filter.limit"] == "3" and data["diet"]["profile"] == "lacto-vegetarian"
    assert [(p["diet"]["status"], p["price_cents"]) for p in data["products"]] == [
        ("allow", 249), ("deny", 699), ("review", 300)]
    assert data["counts"] == {"total": 3, "on_sale": 1, "allow": 1, "review": 1, "deny": 1}
    text = invoke("price", "milk", "--brand", "Example", "--diet", "vegan")
    assert text.exit_code == 0 and "$2.49" in text.stdout and calls[-1][2]["filter.brand"] == "Example"


def test_default_plan_filters_results_and_preserves_comparison_prices(kroger, monkeypatch):
    calls, responses = kroger
    monkeypatch.setenv("KROGER_LOCATION_ID", "11111111")
    results = {"milk": [product("Milk", 2), product("Milk sale", 2.99, 2.49)],
               "chips": [product("Bacon chips", 4, 1), product("Chips", 2.39)], "apples": []}
    responses["products"] = lambda term: {"data": results[term]}
    data = success("plan", "milk", "chips", "bacon", "soup", "apples", "--location-id", "01400943")
    queries = [q for _, path, q in calls if path.endswith("products")]
    assert [q["filter.term"] for q in queries] == ["milk", "chips", "apples"]
    assert all(q["filter.locationId"] == data["prices_location_id"] == "01400943" for q in queries)
    assert data["routes"] == {"in_store": ["milk"], "doordash_credit_candidate": ["chips", "apples"],
                              "blocked_diet": ["bacon", "soup"]}
    milk, chips, *rest = data["items"]
    assert milk["in_store_price"]["promo_cents"] == 249
    assert chips["in_store_price"] == {"regular_cents": 239, "promo_cents": None, "on_sale": False,
                                       "aisles": ["12"], "upc": "0001", "description": "Chips",
                                       "size": "1 ct", "stock_level": "HIGH"}
    assert all(item["in_store_price"] is None for item in rest)


def test_no_prices_skips_credentials_and_store(tmp_path, monkeypatch):
    monkeypatch.setenv("KROGER_LOCATION_ID", "invalid")
    items = tmp_path / "list.txt"
    items.write_text("milk # first\nsoup\n")
    diet = tmp_path / "diet.toml"
    diet.write_text('profile = "vegan"\ninclude_review = true\n')
    data = success("plan", "apples", "--list", str(items), "--no-prices", "--diet-file", str(diet), "--no-credit")
    assert data["routes"]["in_store"] == ["apples", "soup"] and data["routes"]["blocked_diet"] == ["milk"]
    assert data["prices_location_id"] is None and data["include_review"]
    text = invoke("plan", "soup", "--no-prices", "--include-review", "--dashpass-min-cents", "1500")
    assert text.exit_code == 0 and "$15.00" in text.stdout


def test_missing_store_credentials_and_items():
    for args, message in [(("plan", "milk"), "No store selected"), (("plan", "--no-prices"), "No items"),
                          (("price", "milk", "--location-id", "01400943"), "KROGER_CLIENT_SECRET")]:
        result = invoke("--json", *args)
        assert result.exit_code == 1 and message in json.loads(result.stdout)["error"]


def test_api_failure_is_redacted_json(kroger):
    _, responses = kroger
    responses["products"] = urllib.error.URLError("auth s3cret-XYZ tok-abc123 Bearer private-token")
    result = invoke("--json", "plan", "milk", "--location-id", "01400943")
    assert result.exit_code == 1 and not result.stderr
    data = json.loads(result.stdout)
    assert data["ok"] is False and "GET /products" in data["error"]
    assert all(secret not in result.stdout for secret in ("s3cret-XYZ", "tok-abc123", "private-token"))


@pytest.mark.parametrize("payload", [[], {}, {"data": [{"items": [{"price": "N/A"}]}]}])
def test_malformed_api_data_is_a_json_error(kroger, payload):
    _, responses = kroger
    responses["products"] = payload
    result = invoke("--json", "price", "milk", "--location-id", "01400943")
    assert result.exit_code == 1 and json.loads(result.stdout)["ok"] is False


def test_invalid_config_does_not_echo_credentials():
    cfg.write_private_file(cfg.config_file(), "client_secret=private-value")
    result = invoke("--json", "price", "milk")
    assert result.exit_code == 1 and "private-value" not in result.stdout
    assert "Could not read" in json.loads(result.stdout)["error"]
    assert success("plan", "milk", "--no-prices")["items"][0]["in_store_price"] is None


def test_secrets_redacted_in_usage_errors_and_json_output(monkeypatch):
    monkeypatch.setenv("KROGER_CLIENT_SECRET", "super-secret-val")
    usage = invoke("price", "--diet", "super-secret-val", "milk")
    assert usage.exit_code == 2 and "super-secret-val" not in (usage.stdout + usage.stderr)
    data = success("plan", "super-secret-val", "--no-prices")
    assert "super-secret-val" not in json.dumps(data) and "***" in data["items"][0]["item"]


def test_plan_skips_not_in_store_sale_products(kroger, monkeypatch):
    _, responses = kroger
    monkeypatch.setenv("KROGER_LOCATION_ID", "01400943")
    online_only = product("Online-Only Milk", 4.99, 1.99)
    online_only["upc"] = "0099"
    online_only["items"][0]["fulfillment"]["inStore"] = False
    in_store = product("In-Store Milk", 3.49)
    responses["products"]["data"] = [online_only, in_store]
    data = success("plan", "milk")
    assert data["items"][0]["in_store_price"]["upc"] == "0001"


def test_unknown_tilde_diet_file_returns_json_error():
    result = invoke("--json", "plan", "milk", "--no-prices", "--diet-file", "~no_such_kroger_user_xyz/diet.toml")
    assert result.exit_code == 1 and json.loads(result.stdout)["ok"] is False

