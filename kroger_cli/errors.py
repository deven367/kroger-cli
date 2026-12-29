"""Exception hierarchy shared by the config, API and CLI layers."""

import json
import re
from urllib.parse import quote, quote_plus


class KrogerError(Exception):
    """Base class for every expected, user-facing failure."""


class ConfigError(KrogerError):
    """Invalid or unreadable configuration (unknown domain, bad file, ...)."""


class KrogerAuthError(KrogerError):
    """Signing in failed or is impossible in the current environment."""


class KrogerAPIError(KrogerError):
    """Signed in, but Kroger returned something we could not use."""


class StoreError(KrogerError):
    """The local SQLite history database could not be read or written."""


def sanitize(message: object, secrets=()) -> str:
    """User-safe one-line message: drops Playwright call logs and redacts ``secrets`` (and encoded forms)."""
    text = re.split(r"Call log:|={3,}", str(message), maxsplit=1)[0]
    for secret in filter(None, secrets):
        for form in {secret, json.dumps(secret)[1:-1], quote(secret, safe=""), quote_plus(secret)}:
            text = text.replace(form, "***")
    text = " ".join(text.split())
    return text if len(text) <= 1000 else text[:997] + "..."
