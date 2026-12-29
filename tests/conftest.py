import io
import json
import os
import urllib.request
from urllib.parse import parse_qsl, urlsplit

import pytest


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    for var in list(os.environ):
        if var.startswith("KROGER_"):
            monkeypatch.delenv(var)
    monkeypatch.setenv("KROGER_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: pytest.fail("Unexpected API call"))


@pytest.fixture
def kroger(monkeypatch):
    """Record real urllib requests and return configurable responses in memory."""
    calls = []
    responses = {
        "token": {"access_token": "tok-abc123", "expires_in": 1800},
        "locations": {"data": [{"locationId": "01400943", "chain": "KROGER", "name": "Kroger Test",
                                "address": {"city": "Anytown", "state": "OH", "zipCode": "45000"}}]},
        "products": {"data": []},
    }

    def respond(request, timeout):
        url = urlsplit(request.full_url)
        query = dict(parse_qsl(url.query))
        calls.append((request, url.path, query))
        body = responses[url.path.rsplit("/", 1)[-1]]
        if isinstance(body, Exception):
            raise body
        if callable(body):
            body = body(query["filter.term"])
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "urlopen", respond)
    monkeypatch.setenv("KROGER_CLIENT_ID", "app-id")
    monkeypatch.setenv("KROGER_CLIENT_SECRET", "s3cret-XYZ")
    return calls, responses
