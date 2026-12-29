import base64
import io
import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from kroger_cli import config as cfg
from kroger_cli import public_api
from kroger_cli.api import KrogerAPI
from kroger_cli.coupons import CouponCatalog
from kroger_cli.errors import ConfigError, KrogerAuthError, KrogerError
from kroger_cli.public_api import KrogerPublicAPI
from tests.test_cli import invoke

SECRET = "s3cret-XYZ"
BASIC = base64.b64encode(f"app-id:{SECRET}".encode()).decode()
STORE = {"locationId": "01400943", "chain": "KROGER", "name": "Kroger Test", "phone": "555-0100",
         "address": {"addressLine1": "1 Main St", "city": "Anytown", "state": "OH", "zipCode": "45000"}}


def product(pid, description, brand, category, regular, promo, aisle, stock="HIGH"):
    return {"productId": pid, "upc": pid, "description": description, "brand": brand, "categories": [category],
            "aisleLocations": [aisle], "items": [{"size": "1 ct", "price": {"regular": regular, "promo": promo},
                                                  "inventory": {"stockLevel": stock},
                                                  "fulfillment": {"inStore": True, "delivery": False}}]}


MILK = product("0001", "Kroger 2% Milk", "Kroger", "Dairy", 2.99, 2.49, {"description": "Dairy", "number": "12"})
BACON = product("0002", "Thick Cut Bacon", "Oscar", "Meat & Seafood", 6.99, 0, {"number": "3"}, "LOW")
BANANAS = product("0003", "Bananas", "", "Produce", 0.59, 0, {"description": "Produce"})


class FakeKroger:
    """Stands in for ``urllib.request.urlopen``; no request ever leaves the process."""

    def __init__(self, token=None):
        self.calls, self.token = [], token or {"access_token": "tok-abc123", "expires_in": 1800}

    def __call__(self, request, timeout=None):
        url = urllib.parse.urlsplit(request.full_url)
        query = dict(urllib.parse.parse_qsl(url.query))
        self.calls.append((request.get_method(), url.path, query, request.headers, request.data))
        body = {"token": self.token, "locations": {"data": [STORE]},
                "products": {"data": [p for p in (MILK, BACON, BANANAS)
                                      if query.get("filter.term") in ("all", p["description"].lower().split()[-1])]}}
        body = body[url.path.rsplit("/", 1)[-1]]
        if isinstance(body, int):
            raise urllib.error.HTTPError(request.full_url, body, "Unauthorized", {},
                                         io.BytesIO(f'{{"error": "bad client {SECRET} {BASIC}"}}'.encode()))
        return io.BytesIO(json.dumps(body).encode())

    def paths(self):
        return [path for _, path, *_ in self.calls]


@pytest.fixture
def kroger(monkeypatch):
    fake = FakeKroger()
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setenv("KROGER_CLIENT_ID", "app-id")
    monkeypatch.setenv("KROGER_CLIENT_SECRET", SECRET)
    return fake


def test_settings_api_credentials_and_location(monkeypatch):
    cfg.write_private_file(cfg.config_file(), "[api]\nclient_id = cfg-id\nclient_secret = cfg-secret\n"
                                              "[main]\nlocation_id = 01400943\n")
    assert cfg.Settings().api_credentials() == ("cfg-id", "cfg-secret")
    monkeypatch.setenv("KROGER_CLIENT_ID", "other-id")
    assert cfg.Settings().api_credentials() == ("other-id", None)  # never mix apps
    monkeypatch.setenv("KROGER_CLIENT_SECRET", "env-secret")
    assert cfg.Settings().api_credentials() == ("other-id", "env-secret")
    settings = cfg.Settings()
    assert settings.location_id == "01400943"
    monkeypatch.setenv("KROGER_LOCATION_ID", "70100123")
    assert settings.location_id == "70100123"
    with pytest.raises(ConfigError):
        settings.set_location_id("not a store")
    settings.save()
    assert "env-secret" not in cfg.config_file().read_text()


def test_base_url_must_be_kroger_https(monkeypatch):
    assert public_api.api_base_url("https://api-ce.kroger.com/v1/") == "https://api-ce.kroger.com/v1"
    monkeypatch.setenv("KROGER_API_BASE", "http://api.kroger.com/v1")
    with pytest.raises(KrogerError, match="Refusing"):
        KrogerPublicAPI("app-id", SECRET)
    monkeypatch.setenv("KROGER_API_ALLOW_CUSTOM_BASE", "1")
    assert KrogerPublicAPI("app-id", SECRET).base_url == "http://api.kroger.com/v1"


def test_token_exchange_is_cached_and_auth_errors_redacted(kroger, monkeypatch):
    with pytest.raises(KrogerAuthError, match="KROGER_CLIENT_ID"):
        KrogerPublicAPI(None, None)._get_token()
    api = KrogerPublicAPI("app-id", SECRET)
    assert api._get_token() == api._get_token() == "tok-abc123"
    method, path, _, headers, data = kroger.calls[0]
    assert (method, path, len(kroger.calls)) == ("POST", "/v1/connect/oauth2/token", 1)
    assert headers["Authorization"] == f"Basic {BASIC}"
    assert urllib.parse.parse_qs(data.decode()) == {"grant_type": ["client_credentials"], "scope": ["product.compact"]}
    monkeypatch.setattr(public_api.time, "monotonic", lambda: 10**9)  # past expires_in - 60
    api._get_token()
    assert len(kroger.calls) == 2

    kroger.token = 401
    with pytest.raises(KrogerAuthError) as exc:
        KrogerPublicAPI("app-id", SECRET)._get_token()
    assert "HTTP 401" in str(exc.value) and SECRET not in str(exc.value) and BASIC not in str(exc.value)


def test_search_locations_and_products(kroger):
    api = KrogerPublicAPI("app-id", SECRET)
    [store] = api.search_locations(zip_code="45000", chain="KROGER", radius_miles=5, limit=3)
    assert store.location_id == "01400943" and store.city == "Anytown"
    _, _, query, headers, _ = kroger.calls[-1]
    assert headers["Authorization"] == "Bearer tok-abc123"
    assert query == {"filter.zipCode.near": "45000", "filter.radiusInMiles": "5", "filter.chain": "KROGER",
                     "filter.limit": "3"}
    with pytest.raises(KrogerError, match="ZIP"):
        api.search_locations(zip_code="4500")

    [milk] = api.search_products("milk", location_id="01400943", limit=5)
    assert kroger.calls[-1][2] == {"filter.term": "milk", "filter.locationId": "01400943", "filter.limit": "5"}
    assert (milk.regular_cents, milk.promo_cents, milk.on_sale, milk.savings_cents) == (299, 249, True, 50)
    assert (milk.aisles, milk.stock_level, milk.in_store, milk.delivery) == (["Dairy"], "HIGH", True, False)
    [bacon] = api.search_products("bacon")
    assert (bacon.promo_cents, bacon.on_sale, bacon.aisles, bacon.price_cents) == (None, False, ["3"], 699)
    assert kroger.paths().count("/v1/connect/oauth2/token") == 1


def test_stores_set_default_offline_and_search(kroger):
    result = invoke("--json", "stores", "--set-default", "01400943")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"ok": True, "location_id": "01400943", "default_set": True, "stores": []}
    assert kroger.calls == [] and "location_id = 01400943" in cfg.config_file().read_text()

    data = json.loads(invoke("--json", "stores", "--zip", "45000").stdout)
    assert [s["location_id"] for s in data["stores"]] == ["01400943"]
    assert invoke("--json", "stores", "--set-default", "bad").exit_code == 1
    text = invoke("stores", "--zip", "45000")
    assert text.exit_code == 0 and "Kroger Test" in text.stdout and "(default)" in text.stdout


def test_price_json_with_diet_verdicts(kroger, monkeypatch):
    assert "No store selected" in json.loads(invoke("--json", "price", "milk").stdout)["error"]
    monkeypatch.delenv("KROGER_CLIENT_SECRET")
    missing = invoke("--json", "price", "milk", "--location-id", "01400943")
    assert missing.exit_code == 1 and "KROGER_CLIENT_SECRET" in json.loads(missing.stdout)["error"]
    monkeypatch.setenv("KROGER_CLIENT_SECRET", SECRET)

    monkeypatch.setenv("KROGER_LOCATION_ID", "01400943")
    data = json.loads(invoke("--json", "price", "all").stdout)  # "all" matches every fake product
    assert data["location_id"] == "01400943" and data["diet"]["profile"] == "lacto-vegetarian"
    verdicts = {p["description"]: (p["diet"]["status"], p["price_cents"]) for p in data["products"]}
    assert verdicts == {"Kroger 2% Milk": ("allow", 249), "Thick Cut Bacon": ("deny", 699), "Bananas": ("allow", 59)}
    assert data["counts"] == {"total": 3, "on_sale": 1, "allow": 2, "review": 0, "deny": 1}
    assert SECRET not in invoke("price", "milk", "--location-id", "01400943").output


def test_plan_prices_routes_sale_items_in_store(kroger, monkeypatch):
    monkeypatch.setattr(KrogerAPI, "fetch_coupons", lambda self, *a, **k: CouponCatalog([]))
    assert "No store selected" in json.loads(invoke("--json", "plan", "milk", "--prices").stdout)["error"]
    monkeypatch.setenv("KROGER_LOCATION_ID", "01400943")
    data = json.loads(invoke("--json", "plan", "milk", "bananas", "bacon", "--prices").stdout)
    items = {i["item"]: i for i in data["items"]}
    assert items["milk"]["route"] == "in_store" and "on sale in store" in items["milk"]["reason"]
    assert items["milk"]["in_store_price"] == {"regular_cents": 299, "promo_cents": 249, "on_sale": True,
                                               "aisles": ["Dairy"], "upc": "0001", "description": "Kroger 2% Milk",
                                               "size": "1 ct"}
    assert items["bananas"]["route"] == "doordash_credit_candidate"
    assert items["bananas"]["in_store_price"]["regular_cents"] == 59
    assert items["bacon"]["route"] == "blocked_diet" and items["bacon"]["in_store_price"] is None
    assert [q.get("filter.term") for _, p, q, *_ in kroger.calls if p.endswith("products")] == ["milk", "bananas"]

    kroger.calls.clear()
    offline_with_prices = json.loads(invoke("--json", "plan", "milk", "--prices", "--offline").stdout)
    assert offline_with_prices["items"][0]["in_store_price"]["promo_cents"] == 249
    assert offline_with_prices["items"][0]["route"] == "in_store"

    kroger.calls.clear()
    offline_only = json.loads(invoke("--json", "plan", "milk", "--offline").stdout)
    assert offline_only["items"][0]["in_store_price"] is None and kroger.calls == []
