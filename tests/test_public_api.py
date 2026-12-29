import base64
import io
import urllib.error
import urllib.parse

import pytest

from kroger_cli import public_api
from kroger_cli.errors import KrogerAPIError, KrogerAuthError, KrogerError
from kroger_cli.public_api import KrogerPublicAPI, Product

SECRET = "s3cret-XYZ"
BASIC = base64.b64encode(f"app-id:{SECRET}".encode()).decode()


@pytest.mark.parametrize("base", ["http://api.kroger.com/v1", "https://api.kroger.com.invalid/v1", "https://other"])
def test_base_url_must_be_kroger_https(monkeypatch, base):
    assert public_api.api_base_url("https://api-ce.kroger.com/v1/") == "https://api-ce.kroger.com/v1"
    monkeypatch.setenv("KROGER_API_BASE", base)
    with pytest.raises(KrogerError, match="Refusing"):
        KrogerPublicAPI("app-id", SECRET)
    monkeypatch.setenv("KROGER_API_ALLOW_CUSTOM_BASE", "1")
    assert KrogerPublicAPI("app-id", SECRET).base_url == base
    with pytest.raises(KrogerError):
        public_api.api_base_url("file:///tmp/test")


def test_token_cache_expiry_and_request_filters(kroger, monkeypatch):
    calls, _ = kroger
    api = KrogerPublicAPI("app-id", SECRET)
    [store] = api.search_locations(zip_code="45000", chain="KROGER", radius_miles=5, limit=3)
    api.search_products("  oat   milk ", location_id=store.location_id, brand="Example", limit=5)
    (auth, path, _), (stores, _, locations), (products, _, search) = calls
    assert (auth.get_method(), path) == ("POST", "/v1/connect/oauth2/token")
    assert auth.get_header("Authorization") == f"Basic {BASIC}"
    assert urllib.parse.parse_qs(auth.data.decode()) == {"grant_type": ["client_credentials"],
                                                        "scope": ["product.compact"]}
    assert stores.get_header("Authorization") == products.get_header("Authorization") == "Bearer tok-abc123"
    assert all("Authorization" in request.unredirected_hdrs for request, *_ in calls)
    assert store.city == "Anytown"
    assert locations == {"filter.zipCode.near": "45000", "filter.radiusInMiles": "5", "filter.chain": "KROGER",
                         "filter.limit": "3"}
    assert search == {"filter.term": "oat milk", "filter.locationId": "01400943", "filter.limit": "5",
                      "filter.brand": "Example"}
    monkeypatch.setattr(public_api.time, "monotonic", lambda: 10**9)
    api._get_token()
    assert len(calls) == 4


def test_bad_inputs_never_make_api_calls():
    api = KrogerPublicAPI("app-id", SECRET)
    with pytest.raises(KrogerError, match="ZIP"):
        api.search_locations(zip_code="4500")
    with pytest.raises(KrogerError, match="3 characters"):
        api.search_products("ab")


def test_http_and_transport_error_redaction(kroger):
    _, responses = kroger
    api = KrogerPublicAPI("app-id", SECRET)
    details = f"{SECRET} {BASIC} tok-abc123 Basic unknown Bearer unknown"
    responses["products"] = urllib.error.HTTPError("url", 401, details, {}, io.BytesIO(details.encode()))
    with pytest.raises(KrogerAuthError, match="HTTP 401") as exc:
        api.search_products("milk")
    assert all(s not in str(exc.value) for s in (SECRET, BASIC, "tok-abc123", "unknown"))
    responses["products"] = urllib.error.URLError(details)
    with pytest.raises(KrogerAPIError) as exc:
        api.search_products("milk")
    assert all(s not in str(exc.value) for s in (SECRET, BASIC, "tok-abc123", "unknown"))


@pytest.mark.parametrize("regular,promo,expected,sale", [
    (2.99, 2.49, 249, True), (2.99, 0, None, False), (2.99, -1, None, False),
    (2.99, 2.99, 299, False), (2.99, 3, 300, False), (None, 2.49, 249, False),
])
def test_only_positive_promos_below_regular_count_as_sales(regular, promo, expected, sale):
    product = Product.from_api({"items": [{"price": {"regular": regular, "promo": promo}}]})
    assert (product.promo_cents, product.on_sale) == (expected, sale)
    assert product.savings_cents == (50 if sale else None)
    assert product.price_cents == (expected if sale else product.regular_cents)
