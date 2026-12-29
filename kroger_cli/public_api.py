"""Store locations and local prices via the Kroger Public API (OAuth2 client credentials)."""

from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from http.client import HTTPException

from kroger_cli.errors import KrogerAPIError, KrogerAuthError, KrogerError, sanitize

DEFAULT_BASE_URL = "https://api.kroger.com/v1"
TRUSTED_HOSTS = frozenset({"api.kroger.com", "api-ce.kroger.com"})
TOKEN_MARGIN = 60  # refresh tokens this many seconds before they expire


def api_base_url(value: str | None = None) -> str:
    """``KROGER_API_BASE`` (or ``value``), which must be HTTPS on a Kroger API host.

    ``KROGER_API_ALLOW_CUSTOM_BASE=1`` lifts the check (mock servers, proxies):
    the client secret is sent to whatever host this names.
    """
    base = (value or os.environ.get("KROGER_API_BASE") or DEFAULT_BASE_URL).rstrip("/")
    try:
        parts = urllib.parse.urlsplit(base)
        if not parts.hostname or parts.username is not None or parts.port == 0:
            raise ValueError
    except ValueError:
        raise KrogerError("Invalid Kroger API base URL.") from None
    if os.environ.get("KROGER_API_ALLOW_CUSTOM_BASE") != "1" and (
            parts.scheme != "https" or parts.hostname not in TRUSTED_HOSTS):
        raise KrogerError(f"Refusing Kroger API base: expected https://{'|'.join(sorted(TRUSTED_HOSTS))}/v1 "
                          "(set KROGER_API_ALLOW_CUSTOM_BASE=1 to override).")
    if parts.scheme not in ("http", "https"):
        raise KrogerError("Unsupported Kroger API base scheme.")
    return base


def _cents(value) -> int | None:
    """Dollar float -> integer cents; Kroger reports a missing promo as 0, so non-positive means none."""
    try:
        cents = round(float(value) * 100)
    except (TypeError, ValueError, OverflowError):
        return None
    return cents if cents > 0 else None


@dataclass
class StoreLocation:
    location_id: str
    chain: str = ""
    name: str = ""
    address: str = ""
    city: str = ""
    state: str = ""
    zip_code: str = ""
    phone: str = ""

    @classmethod
    def from_api(cls, data: dict) -> StoreLocation:
        addr = data.get("address") or {}
        return cls(str(data.get("locationId") or ""), data.get("chain") or "", data.get("name") or "",
                   addr.get("addressLine1") or "", addr.get("city") or "", addr.get("state") or "",
                   addr.get("zipCode") or "", data.get("phone") or "")

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Product:
    product_id: str
    upc: str = ""
    description: str = ""
    brand: str = ""
    size: str = ""
    categories: list[str] = field(default_factory=list)
    regular_cents: int | None = None
    promo_cents: int | None = None
    on_sale: bool = False
    aisles: list[str] = field(default_factory=list)
    stock_level: str | None = None
    in_store: bool | None = None
    delivery: bool | None = None

    @classmethod
    def from_api(cls, data: dict) -> Product:
        item = next((i for i in data.get("items") or [] if isinstance(i, dict)), {})
        price = item.get("price") or {}
        fulfillment = item.get("fulfillment") or {}
        regular, promo = _cents(price.get("regular")), _cents(price.get("promo"))
        aisles = [str(a.get("description") or a.get("number") or "").strip()
                  for a in data.get("aisleLocations") or [] if isinstance(a, dict)]
        return cls(
            str(data.get("productId") or ""), str(data.get("upc") or ""), data.get("description") or "",
            data.get("brand") or "", item.get("size") or "", [str(c) for c in data.get("categories") or []],
            regular, promo, promo is not None and regular is not None and promo < regular,
            list(dict.fromkeys(a for a in aisles if a)), (item.get("inventory") or {}).get("stockLevel"),
            fulfillment.get("inStore"), fulfillment.get("delivery"))

    @property
    def price_cents(self) -> int | None:
        """What you pay at the shelf: the promo price when on sale, else the regular price."""
        return self.promo_cents if self.on_sale else self.regular_cents

    @property
    def savings_cents(self) -> int | None:
        return self.regular_cents - self.promo_cents if self.on_sale and self.regular_cents else None

    def price_summary(self) -> dict:
        """The in-store price facts the planner attaches to an item (for comparison with a dd-cli cart)."""
        return {"regular_cents": self.regular_cents, "promo_cents": self.promo_cents, "on_sale": self.on_sale,
                "aisles": list(self.aisles), "upc": self.upc, "description": self.description, "size": self.size,
                "stock_level": self.stock_level}

    def to_dict(self) -> dict:
        return {**asdict(self), "price_cents": self.price_cents, "savings_cents": self.savings_cents}


class KrogerPublicAPI:
    def __init__(self, client_id: str | None, client_secret: str | None, *, base_url: str | None = None,
                 timeout: float = 15):
        self.client_id, self.client_secret = client_id, client_secret
        self.base_url = api_base_url(base_url)
        self.timeout = timeout
        self._tokens: dict[str, tuple[str, float]] = {}  # scope -> (access token, monotonic expiry)

    def secrets(self) -> list[str]:
        basic = f"{self.client_id}:{self.client_secret}"
        return [self.client_secret or "", base64.b64encode(basic.encode()).decode(),
                *(token for token, _ in self._tokens.values())]

    def _request(self, url: str, what: str, auth: str, data: bytes | None = None) -> dict:
        secrets = self.secrets()
        headers = {"Accept": "application/json", "User-Agent": "kroger-cli"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=data, headers=headers)  # noqa: S310 - base URL validated
        request.add_unredirected_header("Authorization", auth)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:  # noqa: S310
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            exc.close()
            error = KrogerAuthError if exc.code in (401, 403) else KrogerAPIError
            raise error(sanitize(f"Kroger API {what} failed: HTTP {exc.code} {exc.reason}", secrets)) from None
        except (HTTPException, OSError) as exc:
            raise KrogerAPIError(sanitize(f"Kroger API {what} failed: {exc}", secrets)) from None
        except ValueError:  # JSON or UTF-8 decoding
            raise KrogerAPIError(f"Kroger API {what} returned invalid JSON.") from None
        if not isinstance(data, dict):
            raise KrogerAPIError(f"Kroger API {what} returned an unexpected response.")
        return data

    def _get_token(self, scope: str = "product.compact") -> str:
        cached = self._tokens.get(scope)
        if cached and time.monotonic() < cached[1]:
            return cached[0]
        if not (self.client_id and self.client_secret):
            raise KrogerAuthError("Kroger Public API credentials are missing: set KROGER_CLIENT_ID and "
                                  "KROGER_CLIENT_SECRET (register an app at https://developer.kroger.com).")
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "scope": scope}).encode()
        data = self._request(f"{self.base_url}/connect/oauth2/token", "token request", f"Basic {basic}", body)
        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise KrogerAuthError("Kroger API token response had no access_token.")
        try:
            lifetime = float(data.get("expires_in") or 0)
        except (TypeError, ValueError):
            lifetime = 0.0
        self._tokens[scope] = (token, time.monotonic() + max(lifetime - TOKEN_MARGIN, 0))
        return token

    def _get(self, path: str, params: dict, parse) -> list:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
        token = self._get_token()
        items = self._request(f"{self.base_url}{path}?{query}", f"GET {path}", f"Bearer {token}").get("data")
        if not isinstance(items, list):
            raise KrogerAPIError(f"Kroger API GET {path} returned no data list.")
        try:
            return [parse(i) for i in items if isinstance(i, dict)]
        except (AttributeError, TypeError) as exc:
            raise KrogerAPIError(f"Kroger API GET {path} returned malformed records.") from exc

    def search_locations(self, *, zip_code: str | None = None, lat: float | None = None, lon: float | None = None,
                         chain: str | None = None, radius_miles: int = 10, limit: int = 10) -> list[StoreLocation]:
        if zip_code is not None and not re.fullmatch(r"\d{5}", str(zip_code).strip()):
            raise KrogerError(f"Invalid ZIP code {zip_code!r}: expected 5 digits.")
        if zip_code is None and (lat is None or lon is None):
            raise KrogerError("Pass a ZIP code or both latitude and longitude to search for stores.")
        params = {"filter.zipCode.near": str(zip_code).strip() if zip_code else None,
                  "filter.lat.near": None if zip_code else lat, "filter.lon.near": None if zip_code else lon,
                  "filter.radiusInMiles": radius_miles, "filter.chain": chain, "filter.limit": limit}
        return self._get("/locations", params, StoreLocation.from_api)

    def search_products(self, term: str, *, location_id: str | None = None, brand: str | None = None,
                        limit: int = 10) -> list[Product]:
        term = " ".join(str(term or "").split())
        if len(term) < 3:
            raise KrogerError("Product search terms must be at least 3 characters.")
        params = {"filter.term": term, "filter.locationId": location_id, "filter.brand": brand, "filter.limit": limit}
        return self._get("/products", params, Product.from_api)
